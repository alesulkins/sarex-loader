"""Desktop inputs, row selection and report data, independent of the window toolkit."""

import csv
import io
from pathlib import Path

from sarex_loader import customer_launcher, interaction, report_commands
from sarex_loader.audit import SHEET_PROFILES
from sarex_loader.batch_state import interrupted_batches
from sarex_loader.config import checked_path, local_path
from sarex_loader.excel_io import PREVIEW_FILE_BYTES, preview_sheet_names
from sarex_loader.file_safety import read_snapshot
from sarex_loader.load_plan import interrupted_plan
from sarex_loader.messages import describe
from sarex_loader.preview_matching import (
    candidate_readiness,
    reviewable_reasons,
)
from sarex_loader.recursive_gateway import PROFILE_ROOTS
from sarex_loader.safety import ValidationError
from sarex_loader.user_settings import require_settings


def root_url(profile):
    return f'https://lk.sarex.io/documentations/{PROFILE_ROOTS[profile][0]}'


def workbook_sheets(value, profile):
    path = checked_path(local_path(value), directory=False)
    if path.name.startswith('~$') or path.suffix.casefold() != '.xlsx':
        raise ValidationError('Выберите сам реестр Excel в формате .xlsx.')
    names = preview_sheet_names(read_snapshot(path, PREVIEW_FILE_BYTES))
    available = [n for n in names if SHEET_PROFILES.get(n, profile) == profile]
    if not available:
        raise ValidationError('В книге нет листа для выбранного раздела. Проверьте СК и ВК.')
    return sorted(available, key=lambda n: SHEET_PROFILES.get(n) != profile)


def review_reason(reasons):
    """Keep distinct explanations in the dialog without changing any blocking codes."""
    visible = set(reasons)
    for field in ('OFFICE', 'CONTRACTOR'):
        if f'PDF_{field}_MISMATCH' in visible:
            visible.discard(f'{field}_NOT_CONFIRMED_BY_FILENAME')
    return ' · '.join(describe(code) for code in sorted(visible))


def review_rows(files, accepted, working):
    """Offer only the strongest level. The engine rechecks every chosen row."""
    for file in files:
        match = file['preview_match']
        if (file['category'] == 'INVALID_FILENAME' or file['status'] == 'PDF_DATE_INVALID'
                or file['duplicate_groups'] or 'EXPLICIT_NUMBER_CONFLICT' in file['reasons']
                or match.get('number_collision')):
            continue
        rows = [r for r in match['candidates'] if r['match_level'] == match['level']]
        if len(rows) <= 1 and match['level'] == 'STRICT':
            continue
        for row in rows:
            reasons, month = candidate_readiness(row, accepted_tree=accepted)
            explanation = review_reason(reasons)
            if working and row.get('folder_id'):
                reasons.discard('REMOTE_DOCUMENT_EXISTS')
            blockers = reasons - reviewable_reasons(row)
            if len(rows) == 1 and blockers:
                continue
            data = {
                'PDF': file['filename'],
                'Совпадение': ('1 · Несколько строк' if row['match_level'] == 'STRICT'
                               else '2 · Номер и дата' if row['match_level'] == 'NUMBER_DATE'
                               else '3 · Только номер'),
                'Строка': str(row['row']), 'SharePoint ID': str(row['id'] or '—'),
                'Офис': row['office'] or '—', 'Подрядчик': row['contractor'] or '—',
                'Дата PDF': row.get('pdf_date') or '—', 'Дата Excel': (row['date'] or '—')[:10],
                'Лист': row['sheet'], 'Маршрут': row.get('full_path') or 'Не определён',
                'ID папки': 'Требуется папка месяца' if month else str(row.get('folder_id') or '—'),
                'ID PDF в Sarex': ', '.join(map(str, row.get('remote_document_ids') or [])),
                'Причина': explanation,
            }
            yield data, row, not blockers


def _unexpected(_):
    raise ValidationError('Неизвестный запрос подтверждения. Операция остановлена.')


def execute(task, channel):
    action = task['action']
    if action == 'report':
        return read_report(task['path'])
    if action == 'diagnostics':
        return report_commands.command(['-diagnostics', str(task['path'])])
    if action not in ('preview', 'trial', 'fill', 'load', 'batches', 'routes'):
        raise ValidationError('Неизвестный режим запуска.')
    profile = task['profile']
    settings = require_settings()
    if action == 'routes':
        from sarex_loader.route_catalog import open_catalog

        if task.get('excel') and task['sheet'] not in workbook_sheets(task['excel'], profile):
            raise ValidationError('Проверьте выбранный лист Excel.')
        return open_catalog(task, settings)
    if action == 'batches':
        return [b for b in interrupted_batches(settings, profile)
                if b.get('has_resume_entries') is not False]
    if ('folders_enabled' in task
            and task['folders_enabled'] != settings.allow_folder_creation):
        raise ValidationError('Настройка папок месяцев изменилась. Откройте раздел заново.')
    create = task.get('create', False)
    if create and not settings.allow_folder_creation:
        raise ValidationError('Включите создание папок месяцев в разделе загрузки.')
    command = 'preview' if action == 'trial' else action
    options = dict(no_move=not task.get('moves'), refresh_tree=task.get('refresh', False),
                   route_ask=_unexpected)
    if action in ('trial', 'load'):
        options['review_ask'] = _unexpected
    plan = task.get('plan')
    interrupted = saved = inputs = None
    if task.get('checkpoint'):
        options['resume'] = checked_path(local_path(task['checkpoint']), directory=True)
    selected = task.get('batch')
    if action == 'load' and not plan and not task.get('checkpoint'):
        batches = [b for b in interrupted_batches(settings, profile)
                   if b.get('has_resume_entries') is not False]
        if not selected and batches:
            selected = channel.ask('interrupted', batches)
            if selected is None:
                raise KeyboardInterrupt
    else:
        batches = []
    if selected:
        interrupted = next((b for b in batches if b['run_id'] == selected
                            and b.get('has_resume_entries') is not False), None)
        if not interrupted:
            raise ValidationError('Партия уже продолжена или недоступна. Обновите список.')
        saved = interrupted_plan(interrupted, profile)
        create = bool(interrupted.get('create_and_load') and settings.allow_folder_creation)
        options['no_move'] = True
    if not interrupted and not plan:
        if task['sheet'] not in workbook_sheets(task['excel'], profile):
            raise ValidationError('Лист в Excel изменился. Выберите книгу заново.')
        inputs = dict(excel=task['excel'], pdf=task.get('pdf'), preview_sheet=task['sheet'],
                      root_url=root_url(profile))
    interaction.progress('Проверка исходных данных', safe_point=True)
    return customer_launcher.run_prepared(
        command, profile, settings, options, inputs=inputs, interrupted=interrupted, saved=saved,
        resume_path=plan, create_and_load=create)


def read_report(path):
    root, info = report_commands._report(str(path))
    if info['mode'].startswith('test_'):
        raise ValidationError('Выберите отчёт проверки, загрузки или восстановления ссылок.')
    text = read_snapshot(root / 'ИТОГИ.md', 8 * 1024**2).decode('utf-8-sig')
    rows = []
    for name in ('pdf_upload_preview.csv', 'recovery_results.csv'):
        if (root / name).is_file():
            raw = read_snapshot(checked_path(root / name, directory=False), 128 * 1024**2)
            reader = csv.DictReader(io.StringIO(raw.decode('utf-8-sig')), delimiter=';')
            if not reader.fieldnames or 'Результат' not in reader.fieldnames:
                raise ValidationError('Не удалось прочитать таблицу результатов.')
            for row in reader:
                if None in row or None in row.values():
                    raise ValidationError('Повреждена строка отчёта.')
                rows.append(row)
            break
    return Path(root), info, text, rows
