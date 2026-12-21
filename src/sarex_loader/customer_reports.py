"""Short customer-facing results; detailed evidence remains in the technical archive."""

import csv
import io
from collections import Counter

from sarex_loader.messages import LABELS, describe
from sarex_loader.preview_matching import LEVEL_LABELS
from sarex_loader.russian_reports import _csv_text

CONFIRMATIONS = {
    'individual': 'Подтверждён отдельно',
    'group': 'Подтверждён в группе',
    'dictionary': 'Ранее подтверждённый маршрут',
    'saved_plan': 'Из сохранённого плана',
}

RUN_LABELS = {'COMPLETED': 'Завершён', 'COMPLETED_WITH_ERRORS': 'Завершён с ошибками',
              'CANCELLED': 'Отменён', 'INTERRUPTED': 'Прерван'}
FOLDER_FAILURES = {'FORBIDDEN', 'SKIPPED', 'OUTCOME_UNKNOWN'}
TOTAL_LABELS = {
    'checked': 'Проверено PDF', 'planned': 'PDF в рабочем плане',
    'attempted': 'Начата обработка PDF', 'uploaded': 'Новые PDF подтверждены в Sarex',
    'existing': 'Уже существовали в Sarex', 'skipped': 'Пропущено',
    'declined': 'Отклонено пользователем', 'failed': 'Ошибки обработки PDF',
    'unknown': 'Неопределённый исход отправки PDF', 'unprocessed': 'Не обработано',
    'saved': 'Записано URL',
    'save_errors': 'PDF подтверждён, сохранение URL не подтверждено'}


def run_status(report):
    """Keep shell, summary, machine report and recovery state consistent."""
    if report.get('stopped'):
        return 'INTERRUPTED'
    if (report.get('errors') or report.get('incomplete_tree')
            or report.get('new_unknown_operations') or report.get('new_partial_operations')
            or any(p.get('status') in FOLDER_FAILURES for p in report.get('folders', []))
            or any(m.get('status') != 'MOVED' for m in report.get('moves', []))):
        return 'COMPLETED_WITH_ERRORS'
    if report.get('cancelled'):
        return 'CANCELLED'
    if report.get('pdf_content_errors') or report.get('counts', {}).get('pdf_content_errors'):
        return 'COMPLETED_WITH_ERRORS'
    return 'COMPLETED'


def load_totals(files, planned, attempted, moves):
    """PDF outcomes are mutually exclusive. GET confirmations and URL saves are separate."""
    totals = dict.fromkeys(TOTAL_LABELS, 0)
    totals.update(checked=len(files), planned=planned, attempted=attempted)
    move_errors = {m['source'] for m in moves if m['status'] != 'MOVED'}
    for file in files:
        status = file['status']
        if status == 'UPLOADED_AND_SAVED':
            totals['saved'] += 1
        elif status in {'UPLOADED_URL_SAVE_FAILED', 'DOCUMENT_URL_PENDING'}:
            totals['save_errors'] += 1
        if status in {'OUTCOME_UNKNOWN', 'RUN_INTERRUPTED_DURING_PDF'}:
            category = 'unknown'
        elif status in {'ROW_SKIPPED', 'ROUTE_DECLINED', 'FOLDER_DECLINED', 'PLAN_CANCELLED'}:
            category = 'declined'
        elif status == 'NOT_PROCESSED':
            category = 'unprocessed'
        elif (status in {'FOLDER_SKIPPED', 'FOLDER_FORBIDDEN', 'FOLDER_OUTCOME_UNKNOWN',
                         'UPLOAD_INCOMPLETE', 'DOCUMENT_VERIFICATION_PENDING'}
              or file.get('execution_error') or file.get('local_path') in move_errors):
            category = 'failed'
        elif status in {'UPLOADED_AND_SAVED', 'DOCUMENT_URL_PENDING',
                        'UPLOADED_URL_SAVE_FAILED'}:
            category = 'existing' if file.get('upload_origin') == 'recovered' else 'uploaded'
        elif (len(file.get('remote_document_ids', [])) == 1
              and 'REMOTE_DOCUMENT_EXISTS' in file['reasons']
              and 'DOCUMENT_EXISTS_OTHER_INTENT_OR_FOLDER' not in file['reasons']):
            category = 'existing'
        else:
            category = 'skipped'
        totals[category] += 1
    return totals


def total_lines(totals):
    return [f'- {label}: {totals[key]}' for key, label in TOTAL_LABELS.items()]


def action_for_status(status, reasons=()):
    codes = set(reasons) | {status}
    if status == 'PDF_CONTENT_ERROR':
        if 'CLOUD_PLACEHOLDER' in codes:
            return 'Ошибка чтения PDF', 'Скачайте PDF из OneDrive и повторите Preview.'
        return 'Ошибка чтения PDF', 'Проверить исходный файл и повторить Preview.'
    if 'PDF_TYPE_DENIED' in codes:
        return 'Нет разрешения на тип PDF', 'Проверить права учётной записи в Sarex.'
    if 'PDF_TYPE_UNVERIFIED' in codes:
        return 'Разрешение на тип PDF не проверено', 'Проверить доступ к Sarex и повторить план.'
    if status in {'UPLOADED_URL_SAVE_FAILED', 'DOCUMENT_URL_PENDING'}:
        return ('PDF подтверждён, проверьте URL в Excel',
                'Сохранить журнал, проверить Excel и продолжить по плану без повторной отправки.')
    if codes & {'OUTCOME_UNKNOWN', 'OUTCOME_UNKNOWN_QUARANTINED', 'FOLDER_OUTCOME_UNKNOWN',
                'DOCUMENT_VERIFICATION_PENDING', 'RUN_INTERRUPTED_DURING_PDF',
                'UPLOAD_INCOMPLETE'}:
        return ('Требуется сверка',
                'Сохранить журнал. Сверить состояние, неизвестный POST не повторять.')
    if status == 'UPLOADED_AND_SAVED':
        return 'Загружен, URL сохранён', 'Проверить документ и ссылку в Excel.'
    if status in {'EXISTING_URL', 'RESUME_ALREADY_HAS_URL'} or 'EXISTING_URL' in codes:
        return 'URL уже заполнен', 'Сохранить существующую ссылку.'
    if codes & {'REMOTE_DOCUMENT_EXISTS', 'DOCUMENT_EXISTS_OTHER_INTENT_OR_FOLDER'}:
        return 'Возможный дубль в Sarex', 'Сверить найденный документ и его расположение.'
    if status == 'NOT_PROCESSED':
        return 'Не отправлен', 'При необходимости продолжить по сохранённому плану.'
    if status in {'ROW_SKIPPED', 'ROUTE_DECLINED', 'PLAN_CANCELLED', 'FOLDER_DECLINED'}:
        return 'Отклонён пользователем', 'При необходимости повторить проверку.'
    if status == 'FOLDER_FORBIDDEN':
        return 'Нет прав на создание месяца', 'Проверить права на родительскую папку.'
    if status == 'FOLDER_SKIPPED':
        return 'Месяц не подтверждён', 'Проверить ПАПКИ.md и назначение PDF.'
    if codes & {'PDF_SIGNATURE_OR_EOF_MISSING', 'PDF_UNREADABLE_OR_CHANGED', 'PDF_CHANGED',
                'CLOUD_PLACEHOLDER', 'EMPTY_OR_OVERSIZED_PDF', 'INVALID_SOURCE'}:
        return 'Ошибка чтения PDF', 'Проверить исходный файл и повторить Preview.'
    if 'RESUME_PLAN_CHANGED' in codes:
        return 'Изменились данные плана', 'Повторить dry-run и сверить PDF, строку Excel и путь.'
    if codes & {'NUMBER_SEPARATOR_CONFLICT', 'INVALID_FILENAME'}:
        return 'Требуется исправление', 'Проверить имя, номер или состояние исходного PDF.'
    if status == 'NOT_FOUND' or 'REGISTRY_NOT_FOUND' in codes:
        return 'Номер отсутствует в Excel', 'Проверить номер инспекции и выбранный реестр.'
    if codes & {'OFFICE_MAPPING_MISSING', 'CONTRACTOR_MAPPING_MISSING', 'ROUTE_NOT_CONFIGURED',
                'FOLDER_NOT_RESOLVED_IN_SNAPSHOT', 'PDF_DESTINATION_BRANCH_MISMATCH',
                'AMBIGUOUS_FOLDER', 'AMBIGUOUS_ROUTE'}:
        return 'Маршрут требует проверки', 'Сверить офис, подрядчика и папку Sarex.'
    if codes & {'MONTH_NAMING_AMBIGUOUS', 'MONTH_NUMBERING_INCONSISTENT',
                'DUPLICATE_MONTH_PREFIX', 'MONTH_NAME_COLLISION', 'MONTH_EXCEPTION_CONFLICT'}:
        return 'Название месяца не определено', 'Проверить схему названий папок месяцев.'
    if status == 'AMBIGUOUS' or any(str(c).startswith('DUPLICATE_') for c in codes):
        return 'Неоднозначность или дубль', 'Сверить строки Excel и одинаковые PDF.'
    if codes & {'TREE_COMPLETENESS_UNVERIFIED', 'NOT_COVERED_BY_EXPORT',
                'TREE_METADATA_UNAVAILABLE', 'MONTH_ABSENCE_UNVERIFIED'}:
        return 'Дерево требует проверки', 'Обновить снимок дерева и повторить проверку.'
    if status == 'NOT_FOUND_IN_EXPORT':
        return 'PDF не найден в Sarex', 'Проверить документ в указанной папке.'
    if 'FOLDER_CREATION_DISABLED' in codes:
        return 'Требуется папка месяца', 'Проверить путь. Создание папок сейчас выключено.'
    if codes & {'MONTH_REQUIRED', 'MONTH_CREATION_REQUIRED'}:
        return 'Требуется папка месяца', 'Проверить родителя и название месяца.'
    if status in {'METADATA_MATCH', 'READY_BY_METADATA'}:
        return 'Готов к планированию', 'Проверить назначение и подтвердить рабочий план.'
    if status == 'MANUAL_CONFIRMATION_REQUIRED' or codes & {
            'DATE_MISMATCH', 'PDF_EXCEL_DATE_CONFLICT', 'PDF_OFFICE_MISMATCH',
            'PDF_CONTRACTOR_MISMATCH', 'PDF_PROJECT_SCOPE_MISMATCH'}:
        return 'Требуется подтверждение', 'Сверить данные PDF и Excel при dry-run.'
    if status == 'MATCHED':
        return 'Найдено совпадение', 'Проверить итоговый план.'
    return 'Требуется исправление', 'Проверить причину пропуска и исходные данные.'


def pdf_results(report):
    """Use the actual selected dry-run row and decision, when available."""
    decisions = {d['filename']: d for d in report.get('dry_run_review', {}).get('decisions', [])}
    moves = {m['source']: m for m in report.get('moves', [])}
    folders = {(p['parent_id'], p['month']): p for p in report.get('folders', [])}
    for file in report.get('files', []):
        decision = decisions.get(file['filename'])
        row = (decision or {}).get('selected')
        candidates = file.get('excel_candidates', [])
        if row is None and len(candidates) == 1:
            row = candidates[0]
        status = ('PDF_CONTENT_ERROR' if file.get('pdf_content_error') else
                  (decision or {}).get('status', file['status']))
        reasons = (decision or {}).get('reasons', file['reasons'])
        label, action = action_for_status(status, reasons)
        if status == 'UPLOADED_AND_SAVED' and file.get('upload_origin') == 'recovered':
            label, action = 'Ранее загружен, URL восстановлен', 'Проверить ссылку в Excel.'
        if move := moves.get(file.get('local_path')):
            if move['status'] == 'MOVED':
                label, action = 'Перемещён в «не найдено»', move['destination']
            else:
                status = move['status']
                label, action = 'Перемещение не выполнено', move['description']
        if status == 'MONTH_CREATION_REQUIRED' and (
                (file.get('naming') or {}).get('status') != 'MONTH_NAME_INFERRED'):
            label, action = 'Название месяца не определено', 'Проверить схему папок месяцев.'
        if status == 'MONTH_CREATION_REQUIRED' and (outcome := folders.get(
                (file.get('parent_id'), file.get('month')))):
            if outcome['status'] in {'CREATED', 'ALREADY_EXISTS'}:
                file = {**file, 'folder_id': outcome['folder_id']}
                label, action = ('Месяц существует, PDF ожидает отправки',
                                 'Повторить проверку и подтвердить загрузку PDF.')
                reasons = [outcome['description']]
            elif outcome['status'] == 'OUTCOME_UNKNOWN':
                label, action = action_for_status('FOLDER_OUTCOME_UNKNOWN')
                reasons = [outcome['description']]
        yield file, row or {}, decision or {}, status, reasons, label, action


def result_counts(report):
    counts = Counter(result[-2] for result in pdf_results(report))
    order = ['Требуется сверка', 'Ошибка чтения PDF', 'Не отправлен', 'Изменились данные плана',
             'Маршрут требует проверки',
             'Требуется исправление', 'Неоднозначность или дубль', 'Номер отсутствует в Excel',
             'Дерево требует проверки', 'Требуется подтверждение', 'Требуется папка месяца',
             'Название месяца не определено', 'Месяц существует, PDF ожидает отправки',
             'Возможный дубль в Sarex',
             'Отклонён пользователем', 'Перемещён в «не найдено»',
             'URL уже заполнен', 'Готов к планированию', 'Загружен, URL сохранён',
             'Ранее загружен, URL восстановлен']
    return {label: counts[label] for label in [*order, *(k for k in counts if k not in order)]
            if counts[label]}


def customer_pdf_csv(report):
    from sarex_loader.upload_preview import _candidate_label

    stream = io.StringIO(newline='')
    writer = csv.writer(stream, delimiter=';', quoting=csv.QUOTE_ALL)
    writer.writerow(['PDF', 'Результат', 'Что делать', 'Причина', 'Номер инспекции',
                     'Дата PDF', 'Дата Excel', 'Офис', 'Подрядчик', 'Лист Excel',
                     'Строка Excel', 'SharePoint ID', 'Полный путь в Sarex',
                     'ID папки', 'ID родителя', 'ID PDF в Sarex', 'Ссылки на найденные PDF',
                     'Уровень сопоставления',
                     'Подтверждение маршрута',
                     'Кандидаты: лист, строка, SharePoint ID, дата, офис, подрядчик, путь',
                     'Код статуса', 'Локальный PDF', 'Проверка содержимого PDF',
                     'Run ID', 'Реестр', 'Запись URL', 'Локальное перемещение', 'Код причины'])
    from sarex_loader.matching import pdf_calendar_date

    moved = {m['source']: m['status'] for m in report.get('moves', [])}
    for file, row, decision, status, reasons, label, action in pdf_results(report):
        movement = ''
        if file.get('local_path') in moved:
            movement = ('Перемещён' if moved[file['local_path']] == 'MOVED'
                        else 'Ошибка перемещения')
        elif 'move_selected' in file:
            movement = ('Выбран, перемещение не подтверждено' if file['move_selected']
                        else 'Оставлен на месте')
        match = file.get('preview_match') or {}
        selected = decision.get('selected') or row
        route = selected if decision.get('selected') else file
        candidates = match.get('candidates', [])
        source = decision.get('confirmation_source') or file.get('confirmation_source')
        # Keep every independent reason in the archived CSV/JSON; show only
        # distinct short descriptions and the actual candidate in this view.
        explanations = list(dict.fromkeys(describe(c) for c in reasons
                                          if c != 'PDF_CONTENT_NOT_VERIFIED'))
        missing = [label for key, label in (('office', 'офис'), ('contractor', 'подрядчик'),
                                            ('date', 'дата')) if selected and not selected.get(key)]
        if missing:
            explanations.append('Не заполнено в Excel: ' + ', '.join(missing))
        if file.get('missing_component'):
            explanations.append('Отсутствует: ' + file['missing_component'])
        if file.get('upload_errors'):
            explanations += [f"{e.get('stage')}: {describe(e.get('code'))}"
                             for e in file['upload_errors']]
        if not explanations:
            explanations = [label]
        candidate_text = '\n'.join(_candidate_label(c) for c in candidates[:12])
        if len(candidates) > 12:
            candidate_text += f'\nЕщё {len(candidates) - 12}: в техническом архиве.'
        checked = 'Не проводилась'
        if file.get('pdf_content_error'):
            checked = 'Ошибка'
        elif file.get('sha256') or file.get('pdf_sha256'):
            checked = 'Пройдена'
        elif file.get('reason') or (report.get('mode') == 'FULL_UPLOAD_PREVIEW'
                                    and report.get('pdf_contents_read')):
            checked = 'Ошибка'
        values = [file['filename'], label, action, '; '.join(dict.fromkeys(explanations)),
                  file.get('number'), pdf_calendar_date(file['filename']),
                  selected.get('date', file.get('excel_date')),
                  selected.get('office'), selected.get('contractor'), selected.get('sheet'),
                  selected.get('row', file.get('row')), selected.get('id'),
                  route.get('full_path'), route.get('folder_id'), route.get('parent_id'),
                  ', '.join(map(str, route.get('remote_document_ids', []))),
                  '\n'.join(f'https://lk.sarex.io/documentations/{i}'
                            for i in route.get('remote_document_ids', [])),
                  LEVEL_LABELS.get(selected.get('match_level', match.get('level')), ''),
                  CONFIRMATIONS.get(source, ''),
                  candidate_text if len(candidates) > 1 else '',
                  status, file['local_path'], checked, report.get('run_id'),
                  file.get('registry_type', report.get('profile')),
                  url_write_result(status, reasons), movement,
                  ','.join(dict.fromkeys(r for r in reasons if r in LABELS))]
        writer.writerow(map(_csv_text, values))
    return stream.getvalue().encode('utf-8-sig')


def url_write_result(status, reasons):
    if status == 'UPLOADED_AND_SAVED':
        return 'Записан'
    if status in {'UPLOADED_URL_SAVE_FAILED', 'DOCUMENT_URL_PENDING'}:
        return 'Запись не подтверждена'
    if status in {'EXISTING_URL', 'RESUME_ALREADY_HAS_URL'} or 'EXISTING_URL' in reasons:
        return 'Без изменений'
    return 'Не записан'
