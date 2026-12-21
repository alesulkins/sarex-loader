"""Human-readable recovery sidecars, without modifying customer Excel schemas."""

import csv
import io

from sarex_loader.messages import describe


def _check_description(check):
    description = describe(check['code'])
    if 'pdf_date' in check:
        return (f"{description}: дата PDF {check['pdf_date']}; "
                f"дата Excel {check['excel_date']}")
    if 'filename_scopes' in check:
        hints = (check['filename_offices'] + check['filename_contractors']
                 + check['filename_scopes'])
        return description + '. В имени PDF: ' + (', '.join(hints) or 'обозначения отсутствуют')
    return description


def _csv_text(value):
    text = '' if value is None else str(value)
    return "'" + text if text.lstrip().startswith(('=', '+', '-', '@')) else text


def recovery_csv(report, *, fill_rows=()):
    summary = io.StringIO(newline='')
    writer = csv.writer(summary, delimiter=';', quoting=csv.QUOTE_ALL)
    writer.writerow(['Код', 'Описание', 'Количество строк'])
    for code, count in report['summary'].items():
        writer.writerow([code, describe(code), count])
    issues = io.StringIO(newline='')
    writer = csv.writer(issues, delimiter=';', quoting=csv.QUOTE_ALL)
    columns = ['Статус', 'Причина', 'Что проверить', 'Реестр', 'Лист (номер)', 'Строка Excel']
    if 'fill_sheet' in report:
        columns += ['Лист Excel', 'Номер инспекции', 'Дата Excel', 'Офис', 'Подрядчик',
                    'Найденные PDF', 'Папка или ожидаемый путь', 'Детали проверки']
    writer.writerow(columns)
    from sarex_loader.customer_reports import action_for_status

    for item in report.get('row_issues', []):
        kind = report['registries'][item['registry_index']]['inspection_type']
        label, action = action_for_status(item['status'], [item['reason']])
        values = [label, describe(item['reason']), action,
                  {'sk': 'СК', 'vk': 'ВК'}.get(kind, kind), item['sheet_index'], item['row']]
        if 'fill_sheet' in report:
            values += [item[k] for k in ('sheet', 'number', 'date', 'office', 'contractor')]
            details = [item['route_detail'], *map(_check_description, item['checks'])]
            values += ['; '.join(item['pdfs']), item['path'], '; '.join(filter(None, details))]
        writer.writerow(map(_csv_text, values))
    payloads = {'recovery_summary.csv': summary.getvalue().encode('utf-8-sig'),
                'recovery_issues.csv': issues.getvalue().encode('utf-8-sig')}
    if 'fill_sheet' in report:
        payloads['recovery_results.csv'] = _fill_results(report, fill_rows)
    return payloads


def _fill_results(report, rows):
    """One line per nonblank source row, including untouched links and skipped rows."""
    from sarex_loader.customer_reports import action_for_status

    stream = io.StringIO(newline='')
    writer = csv.writer(stream, delimiter=';', quoting=csv.QUOTE_ALL)
    writer.writerow(['Результат', 'Запись URL', 'Причина', 'Что проверить',
                     'Реестр', 'Лист Excel', 'Лист (номер)', 'Строка Excel', 'SharePoint ID',
                     'Номер инспекции', 'Дата Excel', 'Офис', 'Подрядчик', 'PDF',
                     'Папка или ожидаемый путь', 'ID папки', 'ID PDF в Sarex',
                     'PDF-кандидаты', 'ID кандидатов', 'Детали проверки',
                     'Код статуса', 'Код записи URL', 'Код причины', 'Run ID'])
    results = {'UNCHANGED': 'Без изменений', 'SAVED': 'Записан в копию',
               'NOT_WRITTEN': 'Не записан'}
    for row in rows:
        status = row['status']
        label, action = action_for_status(status, [row['reason']])
        reason = describe(row['reason'])
        if status == 'MATCHED':
            label, action, reason = 'Ссылка восстановлена', 'Проверить URL в копии Excel.', ''
        elif status == 'EXISTING_URL':
            reason = 'Ячейка уже заполнена.'
            if row['url_class'] not in {'DOCUMENT', 'WORKSPACE'}:
                label, action = 'Ячейка URL занята', 'Проверить формат ссылки вручную.'
        elif status == 'INVALID_DATA':
            label, action = 'Ошибка в данных', 'Сверить строку Excel и имя PDF.'
        elif status == 'NOT_COVERED_BY_EXPORT' and row['reason'] == 'NOT_FOUND_IN_EXPORT':
            reason = 'В неполном индексе совпадений нет. Отсутствие PDF в Sarex не подтверждено.'
        elif status == 'NOT_COVERED_BY_EXPORT' and row['candidate_ids']:
            reason = 'PDF найден, но из-за неполной выдачи нельзя подтвердить его уникальность.'
        details = [row['route_detail'], *map(_check_description, row['checks'])]
        kind = report['registries'][row['registry_index']]['inspection_type']
        values = [label, results[row['url_result']], reason, action, kind, row['sheet'],
                  row['sheet_index'], row['row'], row['sharepoint_id'], row['number'],
                  row['date'], row['office'], row['contractor'], row['pdf_name'], row['path'],
                  row['folder_id'], row['document_id'],
                  '\n'.join(row['pdfs']) if row['candidate_ids'] else '',
                  ', '.join(map(str, row['candidate_ids'])), '; '.join(filter(None, details)),
                  status, row['url_result'], row['reason'], report['run_id']]
        writer.writerow(map(_csv_text, values))
    return stream.getvalue().encode('utf-8-sig')
