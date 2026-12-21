"""Customer command: two pinned synthetic documents, preview first, explicit plan consent."""

import hashlib
import json
import os
import secrets
from contextlib import ExitStack
from datetime import datetime
from io import BytesIO

from openpyxl import Workbook

from sarex_loader import customer_test_scope as scope
from sarex_loader.acceptance_upload import (
    check_duplicates,
    read_targets,
    show_target,
    target_details,
)
from sarex_loader.audit import HEADERS
from sarex_loader.config import RunConfig, checked_path
from sarex_loader.excel_copy import URLUpdate, make_url_copy
from sarex_loader.file_safety import read_snapshot, write_new_file
from sarex_loader.gateway_tree import gateway_login
from sarex_loader.journal import (
    BATCH_CONFIRMATION_POLICY,
    BATCH_DOCUMENT_STATES,
    Journal,
    fingerprint,
)
from sarex_loader.pipeline import build_plan
from sarex_loader.profile_auth import use_settings
from sarex_loader.reports import _write_bundle
from sarex_loader.safety import ValidationError
from sarex_loader.single_test_scope import TEST_DISK_ID, TEST_PARENT_ID, TEST_ROOT_ID
from sarex_loader.user_settings import require_settings


def config_for(output, folder):
    inputs = scope.directory(folder) / 'input'
    tree = inputs / 'tree.json'
    return RunConfig(
        command='upload', input_root=inputs, excel='registry.xlsx', pdf_dir='pdf',
        inspection_type='sk', target_folder_id=str(TEST_ROOT_ID),
        journal_dir=scope.journal_path(folder), output_dir=output, filename_separator='-',
        office_folders={'Synthetic office': '1-ОФ'},
        contractor_folders={'Synthetic company': 'РТ-Инжиниринг'}, inspection_folder='Инспекции',
        folder_prefix=('2026-10-Тест ПО (Автоматизация)', 'ТЕСТ ЗАГРУЗКИ'),
        tree={'source': 'json', 'disk_id': TEST_DISK_ID,
              'exports': [{'path': 'tree.json',
                           'sha256': hashlib.sha256(read_snapshot(tree, 65536)).hexdigest()}]})


def prepare(index, folder=TEST_PARENT_ID, *, existing_only=False):
    day = scope.DATES[folder]
    root = scope.directory(folder)
    # A missing journal in an existing state is never treated as a fresh start.
    if root.exists() or root.is_symlink():
        checked_path(root, directory=True)
        data = scope.manifest(folder)
        checked_path(scope.journal_path(folder), directory=True)
        context, operations, checkpoints = Journal.peek(scope.journal_path(folder))
        if (context != fingerprint(data['context']) or operations != {
                data['operation_key']: data['item']}):
            raise ValidationError('Журнал теста не соответствует плану; сброс запрещён.')
        if scope.validate_item(data['item'])[0] != folder:
            raise ValidationError('Папка в тестовом плане изменилась.')
        return data
    if existing_only:
        raise ValidationError('Отсутствуют исходные данные теста. Повтор запрещён.')
    ids = set(scope.TARGET_PATHS[folder])
    if not ids <= index.documents.keys():
        raise ValidationError('Не подтверждена полная цепочка 99-Тест.')
    checked_path(root.parent, directory=True)
    root.mkdir(mode=0o700)  # Concurrent preparation must fail, never overwrite.
    inputs = root / 'input'
    inputs.mkdir()
    (inputs / 'pdf').mkdir()
    number = str(100000000000 + secrets.randbelow(900000000000))
    filename = day + '-SAREX-TEST-' + number + '.pdf'
    (inputs / 'pdf' / filename).write_bytes(scope.pdf_bytes(folder))
    workbook = Workbook()
    workbook.active.title = 'Тест'
    workbook.active.append(HEADERS)
    workbook.active.append([1, datetime.fromisoformat(day + 'T13:00:00'),
                            'Synthetic office', 'Synthetic company', number, None])
    workbook.save(inputs / 'registry.xlsx')
    workbook.close()
    raw = {'documents': [
        {'id': i, 'name': index.documents[i].name, 'is_folder': index.documents[i].is_folder,
         'path': '.'.join(map(str, index.documents[i].path_ids))} for i in sorted(ids)]}
    (inputs / 'tree.json').write_text(json.dumps(raw, ensure_ascii=False), encoding='utf-8')
    report = build_plan(config_for(root / 'unused-output', folder), check_existing_documents=False)
    if len(report['operations']) != 1 or report['matching']['blocked_registry_types']:
        raise ValidationError('Синтетический PDF не прошёл проверки плана.')
    original, = report['operations'].values()
    item = {**original, 'mode': 'batch-test-v2', 'customer_test': True,
            'confirmation_policy': BATCH_CONFIRMATION_POLICY,
            'document_type': 'pdf', 'file_key': 'pdf', 'bundle_date': day + 'T12:00:00+03:00'}
    if item['resolved_folder_id'] != folder:
        raise ValidationError('Назначение тестового PDF не совпадает с планом.')
    key = fingerprint(item)
    context = {'mode': 'customer-synthetic-test-v1', 'operations': {key: item}}
    data = {'context': context, 'operation_key': key, 'item': item,
            'plan_sha256': fingerprint(context), 'excel_sha256': report['registry']['sha256']}
    with (root / 'manifest.json').open('x', encoding='utf-8') as stream:
        json.dump(data, stream, ensure_ascii=False)
        stream.flush()
        os.fsync(stream.fileno())
    scope.validate_item(item)
    with Journal(scope.journal_path(folder), [inputs]) as journal:
        journal.register(context, {key: item})
    return data


def _result_book(operations, urls):
    book = Workbook()
    sheet = book.active
    sheet.title = 'Тест'
    sheet.append(HEADERS)
    updates = []
    for i, (key, item) in enumerate(operations.items(), 1):
        day = scope.DATES[item['resolved_folder_id']]
        sheet.append([i, datetime.fromisoformat(day + 'T13:00:00'), 'Synthetic office',
                      'Synthetic company', item['number'], None])
        if key in urls:
            updates.append(URLUpdate(sheet.title, i + 1, str(i), item['number'],
                                     f'https://lk.sarex.io/documentations/{urls[key]}'))
    buffer = BytesIO()
    book.save(buffer)
    book.close()
    raw = buffer.getvalue()
    return make_url_copy(raw, hashlib.sha256(raw).hexdigest(), updates,
                         approved_document_ids=tuple(urls.values()))


def run(*, expected_plan=None, ask=input):
    from sarex_loader import interaction
    from sarex_loader.upload_workflow import _execute_batch

    settings = require_settings()
    with use_settings(settings), gateway_login() as provider, ExitStack() as stack:
        index, evidence = read_targets(provider)
        targets = [target_details(index, folder) for folder in scope.DATES]
        output = scope.state_path() / ('result-' + secrets.token_hex(8))
        seal = scope.state_path() / 'pair.sha256'
        existing = seal.exists() or seal.is_symlink()
        if expected_plan is not None and not existing:
            raise ValidationError('Сначала подготовьте две цели командой -test-pdf.')
        tasks, operations, protected = {}, {}, []
        for folder in scope.DATES:
            data = prepare(index, folder, existing_only=existing)
            key, item = data['operation_key'], data['item']
            config = config_for(output, folder)
            report = build_plan(config, check_existing_documents=False)
            if (report['registry']['sha256'] != data['excel_sha256']
                    or len(report['operations']) != 1):
                raise ValidationError('Тестовый комплект изменён.')
            original, = report['operations'].values()
            if any(original.get(k) != item[k] for k in (
                    'sheet', 'row', 'row_id', 'number', 'filename', 'pdf_sha256',
                    'resolved_folder_id', 'resolved_path_ids', 'status')):
                raise ValidationError('Не удалось подтвердить PDF и строку тестового Excel.')
            ledger = scope.journal_path(folder)
            journal = stack.enter_context(Journal(ledger, [config.input_root]))
            scope.validate_journal(journal)
            if journal.checkpoint(key)['state'] not in {
                    'PLANNED', 'ATTACHED', *BATCH_DOCUMENT_STATES}:
                raise ValidationError('OUTCOME_UNKNOWN: тест остановлен. Повтор POST запрещён.')
            tasks[key] = (config, report, journal)
            protected.extend((config.input_root, ledger))
            operations[key] = item
        if len({item['number'] for item in operations.values()}) != 2:
            raise ValidationError('Требуются два разных тестовых номера.')

        def checkpoints():
            return {key: journal.checkpoint(key) for key, (_, _, journal) in tasks.items()}

        digest = fingerprint({'mode': 'customer-pair-v2', 'operations': operations})
        if existing:
            if read_snapshot(seal, 64) != digest.encode():
                raise ValidationError('Состав тестовой пары изменён. Отправка запрещена.')
        else:
            write_new_file(seal, digest.encode())
        check_duplicates(index, operations, checkpoints())
        for target, item in zip(targets, operations.values(), strict=True):
            show_target(target)
            print('Тестовый PDF: ' + item['filename'])
        summary = {'plan_sha256': digest, 'destinations': targets,
                   'dry_run': expected_plan is None, 'targets': evidence,
                   'filenames': [item['filename'] for item in operations.values()],
                   'server_completeness': 'UNKNOWN', 'max_documents': 2,
                   'exception': 'ONLY_TWO_PINNED_SYNTHETIC_DOCUMENTS'}
        payloads = {}
        if expected_plan is not None:
            if expected_plan != digest:
                raise ValidationError('SHA-256 плана не совпадает. Отправка запрещена.')
            allowed = ask('Разрешить по одному тестовому PDF в эти две папки? Введите «да»: '
                          ).strip() == 'да'
            if not allowed:
                raise ValidationError('Отправка отменена. Документы не создавались.')
            fresh, _ = read_targets(provider)
            if [target_details(fresh, f) for f in scope.DATES] != targets:
                raise ValidationError('Тестовый путь изменился. Отправка отменена.')
            check_duplicates(fresh, operations, checkpoints())
            summary.update(uploaded=0, already_confirmed=0, errors=[], urls={}, stopped=False)
            # Verify known documents before issuing any new request for another target.
            for key in sorted(tasks, key=lambda k: tasks[k][2].checkpoint(k)['state'] == 'PLANNED'):
                if interaction.stopping():
                    summary['stopped'] = True
                    break
                config, report, journal = tasks[key]
                result = _execute_batch(config, {'max_documents': 1}, report,
                                        {key: operations[key]}, journal, False, False,
                                        provider, customer_test=True)
                for field in ('uploaded', 'already_confirmed'):
                    summary[field] += result[field]
                summary['errors'].extend(result['errors'])
                summary['urls'].update(result['urls'])
                if result['stopped'] or result['errors'] or key not in result['urls']:
                    summary['stopped'] = True
                    break
            payloads['registry.test.xlsx'] = _result_book(operations, summary['urls'])
        summary['checkpoints'] = checkpoints()
        payloads['result.json'] = json.dumps(summary, ensure_ascii=False, indent=2).encode()
        _write_bundle(output, payloads, protected)
    print('План SHA-256: ' + digest)
    print('Результаты: ' + str(output))
    if expected_plan is None:
        print('Только GET. Для отдельного подтверждения: -test-pdf --send ' + digest)
    else:
        print(f"Загружено: {summary['uploaded']}. Ранее подтверждено: "
              f"{summary['already_confirmed']}. Ошибок: {len(summary['errors'])}.")
        for key, identifier in summary['urls'].items():
            print(f"{operations[key]['filename']} (ID {identifier}): "
                  f'https://lk.sarex.io/documentations/{identifier}')
    summary['output_directory'] = str(output)
    return summary


def command(argv):
    if argv and (len(argv) != 2 or argv[0] != '--send'):
        raise ValidationError('Команда: -test-pdf или -test-pdf --send SHA256.')
    from sarex_loader.api_models import ApiError

    try:
        result = run(expected_plan=argv[1] if argv else None)
    except ApiError as exc:
        raise ValidationError(
            'Тест остановлен: ошибка API ' + exc.code.value
            + '. Не сбрасывайте журнал и не повторяйте неопределённый POST.') from None
    return 3 if result.get('stopped') else 0
