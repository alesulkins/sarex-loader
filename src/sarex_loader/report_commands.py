"""Local report actions. Diagnostics are rebuilt from allowlisted values, never attachments."""

import csv
import hashlib
import io
import json
import os
import re
import subprocess
import sys
from collections import Counter
from uuid import uuid4
from zipfile import ZIP_DEFLATED, ZipFile

from sarex_loader.config import checked_path, local_path
from sarex_loader.customer_reports import RUN_LABELS
from sarex_loader.file_safety import read_snapshot, write_new_file
from sarex_loader.messages import LABELS
from sarex_loader.safety import ValidationError

SUMMARY = 'ИТОГИ.md'
TEST = 'result.json'
KNOWN_CODES = set(LABELS) | {
    'UPLOADED_AND_SAVED', 'UPLOAD_SKIPPED', 'EXISTING_URL', 'INVALID_REGISTRY_DATA',
    'SAVED', 'UNCHANGED', 'NOT_WRITTEN', 'REMOTE_DOCUMENT_EXISTS', 'MOVED',
    'ROUTE_CONFLICT', 'ROUTE_UNRESOLVED', 'APPROVED', 'SKIPPED', 'METADATA_MATCH',
    'MONTH_REQUIRED', 'BLOCKED', 'MOVE_FAILED', 'MOVE_SKIPPED', 'UNCONFIRMED',
}
URL_CODES = {'Записан': 'SAVED', 'Запись не подтверждена': 'UNCONFIRMED',
             'Без изменений': 'UNCHANGED', 'Не записан': 'NOT_WRITTEN'}
MODES = {'проверка PDF без загрузки': 'preview', 'загрузка по подтверждённому плану': 'load',
         'восстановление URL в копии Excel': 'fill', 'preview.': 'preview',
         'load.': 'load', 'fill.': 'fill'}
STATUSES = {**{label: key for key, label in RUN_LABELS.items()},
            'Прерван пользователем.': 'INTERRUPTED', 'Завершён с ошибкой.': 'FAILED',
            'Не завершён': 'UNFINISHED'}


def _report(value):
    path = local_path(value)
    root = checked_path(path.parent if path.name in (SUMMARY, TEST) else path, directory=True)
    if re.fullmatch(r'отчет-[0-9]{4}(?:-[0-9]{2}){5}(?:-[0-9]{1,3})?', root.name):
        marker = SUMMARY
    elif re.fullmatch(r'result-[a-f0-9]{16}', root.name):
        marker = TEST
    else:
        raise ValidationError('Укажите папку отчёта Sarex Loader или файл ИТОГИ.md.')
    if path.name in (SUMMARY, TEST) and path.name != marker:
        raise ValidationError('Файл не соответствует типу отчёта.')
    data = read_snapshot(checked_path(root / marker, directory=False), 8 * 1024**2)
    if marker == TEST:
        try:
            test = json.loads(data)
        except (ValueError, RecursionError) as exc:
            raise ValidationError('Повреждён JSON с результатом теста.') from exc
        if not isinstance(test, dict) or type(test.get('dry_run')) is not bool:
            raise ValidationError('Не удалось определить результат теста.')
        info = {'mode': 'test_preview' if test['dry_run'] else 'test_send'}
        for key in ('uploaded', 'already_confirmed'):
            if type(test.get(key)) is int and test[key] in (0, 1, 2):
                info[key] = test[key]
        if isinstance(test.get('errors'), list):
            info['error_count'] = len(test['errors'])
        return root, info
    lines = data.decode('utf-8-sig').splitlines()[:12]
    title = re.fullmatch(r'# Итоги( прерванно(?:й загрузки|го запуска))? (SK|VK)',
                         lines[0] if lines else '')
    if not title:
        raise ValidationError('Файл ИТОГИ.md не содержит заголовка отчёта Sarex Loader.')
    mode, status = ('load', 'INTERRUPTED') if title[1] else ('UNKNOWN', 'UNKNOWN')
    for line in lines:
        if line.startswith('Режим: '):
            mode = MODES.get(line.removeprefix('Режим: '), 'UNKNOWN')
        if line.startswith('Статус запуска: '):
            status = STATUSES.get(line.removeprefix('Статус запуска: '), 'UNKNOWN')
    if mode == 'preview' and (root / 'ПРОБНЫЙ_ПЛАН.md').is_file():
        mode = 'dry_run'
    return root, {'profile': title[2], 'mode': mode, 'status': status,
                  'access_checks': [key for key in ('PDF_TYPE_ALLOWED', 'PDF_TYPE_DENIED',
                                                     'PDF_TYPE_UNVERIFIED', 'FOLDER_WRITE_UNKNOWN')
                                    if LABELS[key] in lines]}


def _counts(path, *, seal=None):
    if not path.exists() and not path.is_symlink():
        return {'available': False}
    data = read_snapshot(checked_path(path, directory=False), 128 * 1024**2)
    if seal is not None:
        size = seal.get('bytes')
        if (type(size) is not int or not 0 < size <= len(data)
                or hashlib.sha256(data[:size]).hexdigest() != seal.get('sha256')):
            raise ValidationError('Промежуточный CSV не соответствует контрольной сумме.')
        data = data[:size]  # Ignore any incomplete last block after a power loss.
    counts = {'statuses': Counter(), 'url_results': Counter(), 'reasons': Counter()}
    with io.TextIOWrapper(io.BytesIO(data), encoding='utf-8-sig', newline='') as stream:
        rows = csv.DictReader(stream, delimiter=';', strict=True)
        if not rows.fieldnames or 'Код статуса' not in rows.fieldnames:
            raise ValidationError('Не найден столбец «Код статуса» в отчёте.')
        def count(key, code):
            if code:
                counts[key][code if code in KNOWN_CODES else 'OTHER'] += 1

        for row in rows:
            count('statuses', row.get('Код статуса'))
            count('url_results', row.get('Код записи URL') or URL_CODES.get(row.get('Запись URL')))
            for code in (row.get('Код причины') or '').split(','):
                count('reasons', code)
    return {'available': True, **counts}


def _diagnostics(root, info):
    if 'profile' in info:
        filename = 'recovery_results.csv' if info['mode'] == 'fill' else 'pdf_upload_preview.csv'
        info['rows'] = _counts(root / filename)
        if not info['rows']['available'] and info['mode'] in ('preview', 'fill', 'dry_run'):
            from sarex_loader.read_progress import INVENTORY, MANIFEST, PARTIAL, TECHNICAL

            base = root / TECHNICAL
            if (base / MANIFEST).is_file():
                try:
                    state = json.loads(read_snapshot(base / MANIFEST, 65536))
                    for name in (PARTIAL, INVENTORY):
                        seal = state['files'].get(name)
                        if seal is not None:
                            info['rows'] = _counts(base / name, seal=seal)
                            info['partial'] = True
                            break
                except (ValueError, KeyError, TypeError, AttributeError) as exc:
                    raise ValidationError('Неверные данные прерванной проверки.') from exc
    info.update(schema=1, python=list(sys.version_info[:3]), platform=sys.platform)
    payload = json.dumps(info, ensure_ascii=False, indent=2).encode()
    buffer = io.BytesIO()
    with ZipFile(buffer, 'w', compression=ZIP_DEFLATED) as archive:
        archive.writestr('diagnostics.json', payload)
    output = root / ('диагностика-' + uuid4().hex[:12] + '.zip')
    write_new_file(output, buffer.getvalue())
    if read_snapshot(output, 1024**2) != buffer.getvalue():
        raise ValidationError('Не удалось подтвердить запись диагностики.')
    print('Диагностика без исходных файлов, имён и путей: ' + str(output))


def _open_directory(root):
    # Only open an existing directory. Never execute a file supplied by the caller.
    try:
        if os.name == 'nt':
            os.startfile(str(root))  # noqa: S606
        else:
            opener = '/usr/bin/open' if sys.platform == 'darwin' else '/usr/bin/xdg-open'
            subprocess.run([opener, str(root)], check=True, timeout=15)  # noqa: S603
    except (OSError, subprocess.SubprocessError) as exc:
        raise ValidationError('Не удалось открыть папку автоматически. Откройте её вручную: '
                              + str(root)) from exc
    print('Папка результатов: ' + str(root))


def command(argv):
    if len(argv) > 2:
        raise ValidationError('Укажите один путь к папке отчёта в двойных кавычках.')
    path = argv[1] if len(argv) == 2 else input('Папка отчёта или путь к ИТОГИ.md: ')
    try:
        root, info = _report(path.strip().strip('"'))
        if argv[0] == '-open-report':
            _open_directory(root)
        elif argv[0] == '-diagnostics':
            _diagnostics(root, info)
    except (UnicodeError, csv.Error) as exc:
        raise ValidationError('Неверный формат отчёта. Проверьте файлы запуска.') from exc
    return 0
