"""Console choices for working and trial upload plans."""

import hashlib
import json
from collections import Counter, defaultdict
from pathlib import Path

from sarex_loader.console import printable_console_text
from sarex_loader.excel_io import PREVIEW_FILE_BYTES
from sarex_loader.file_safety import read_snapshot
from sarex_loader.journal import fingerprint
from sarex_loader.load_plan import same_row_and_route
from sarex_loader.messages import describe
from sarex_loader.pdf_route_guard import filename_metadata
from sarex_loader.pdf_scan import identity, scan_pdfs
from sarex_loader.preview_matching import (
    UNCONFIRMED_FILENAME_CONTEXT,
    candidate_readiness,
    dictionary_confirmation,
    reviewable_reasons,
)
from sarex_loader.reports import literal
from sarex_loader.safety import ValidationError

RESULT_LABELS = {
    'METADATA_MATCH': 'В пробном плане',
    'MONTH_REQUIRED': 'Требуется папка месяца',
    'BLOCKED': 'Пропущен по результатам проверки',
    'NOT_FOUND': 'Номер отсутствует в Excel',
    'ROW_SKIPPED': 'Строка не выбрана',
    'ROUTE_DECLINED': 'Маршрут не подтверждён',
    'RESUME_ALREADY_HAS_URL': 'В Excel уже заполнен URL',
    'RESUME_PLAN_CHANGED': 'Данные или маршрут изменились со времени плана',
}


def _row_address(row):
    return f"«{row['sheet']}», строка {row['row']}, SharePoint ID {row['id'] or '—'}"


def _choose_row(file, match, ask, *, working=False):
    # Search levels are sequential. A weaker candidate must never compete with a
    # stricter one. The number-only level requires explicit date confirmation.
    level = match['level']
    candidates = [c for c in match['candidates'] if c['match_level'] == level]
    if len(candidates) <= 1:
        return (candidates[0], 'unique') if candidates else (None, 'unavailable')
    print('\n' + printable_console_text(
        f"{file['filename']} — выберите строку Excel."))
    choices = {str(i): row for i, row in enumerate(candidates, 1)}
    for key, row in choices.items():
        print(printable_console_text(
            f"  {key}. {_row_address(row)} | {row['date'] or '—'} | "
            f"{row['office'] or '—'} / {row['contractor'] or '—'}"))
        print('     ' + printable_console_text(row.get('full_path') or 'Маршрут не определён'))
    while True:
        answer = ask('Номер варианта (Enter — пропустить): ').strip()
        if not answer:
            return None, 'skipped'
        if answer in choices:
            return choices[answer], 'operator'
        print('Введите номер из списка или нажмите Enter.')


def _confirm_route(file, row, ask, *, working=False):
    checks = row['filename_route_checks']
    if checks:
        evidence = checks[0]
        name_hints = ', '.join(evidence['filename_offices'] + evidence['filename_contractors']
                               + evidence['filename_scopes'])
        observed = f" ({name_hints})" if name_hints else ''
        explanation = f"Данные в имени PDF{observed} расходятся с Excel."
    else:
        explanation = 'Совпали номер и дата. Полный контекст имени PDF не подтверждён.'
    if row['match_level'] == 'NUMBER_ONLY':
        explanation = (f"Совпал только номер. Дата PDF {row['pdf_date']}, "
                       f"дата Excel {row['date'][:10]}. Месяц назначения берётся из Excel. "
                       + (explanation if checks else ''))
    print()
    for line in (f"Спорный маршрут для {file['filename']}",
                 f"  {explanation}",
                 f"  {_row_address(row)} | {row['office']} / {row['contractor']}",
                 f"  Маршрут из Excel: {row['full_path']}"):
        print(printable_console_text(line))
    for code in sorted(set(row['reasons']) & reviewable_reasons(row)):
        print('  ' + printable_console_text(describe(code)))
    if row.get('remote_document_ids'):
        print('  Документ с совпадающими признаками уже есть в Sarex. '
              'Рабочий режим дополнительно сверит постоянный журнал.')
    while True:
        plan = 'рабочего' if working else 'пробного'
        question = ('Подтвердить расхождение дат и маршрут' if row['match_level'] == 'NUMBER_ONLY'
                    else 'Принять этот маршрут')
        answer = ask(f'{question} для {plan} плана? [да/нет, Enter — нет]: ')
        answer = answer.strip().casefold()
        if answer in {'да', 'нет', ''}:
            return answer == 'да'
        print('Введите «да», «нет» или нажмите Enter.')


def _decide(file, accepted_tree, ask, *, working=False, saved=None, group_approved=False,
            choices=None):
    result = {'filename': file['filename'], 'number': file['number'], 'selected': None,
              'selection': 'unavailable', 'route_confirmation': 'not_requested',
              'date_confirmation': 'not_requested', 'confirmed_discrepancies': [],
              'confirmation_source': 'none',
              'status': 'BLOCKED', 'reasons': list(file['reasons'])}
    match = file['preview_match']
    if file['category'] == 'NOT_FOUND' and not match['candidates']:
        result['status'] = 'NOT_FOUND'
        return result
    if (file['category'] == 'INVALID_FILENAME' or file['status'] == 'PDF_DATE_INVALID'
            or file['duplicate_groups'] or 'EXPLICIT_NUMBER_CONFLICT' in file['reasons']):
        return result
    if match.get('number_collision'):
        result['reasons'].append('DUPLICATE_NORMALIZATION_COLLISION')
        return result
    if saved is not None:
        at_level = [c for c in match['candidates'] if c['match_level'] == match['level']]
        matching = [c for c in at_level if same_row_and_route(c, saved)]
        if (len(matching) != 1
                or len(at_level) > 1 and saved['selection'] != 'operator'):
            result.update(status='RESUME_PLAN_CHANGED', reasons=['RESUME_PLAN_CHANGED'])
            return result
        row, selection = matching[0], saved['selection']
        if row['row'] != saved['row']['row']:
            print(printable_console_text(
                f"{file['filename']}: строка Excel перемещена "
                f"с {saved['row']['row']} на {row['row']}; SharePoint ID совпадает."))
    elif choices is not None and file['filename'] in choices:
        # Only the actual candidate object can be selected. Always recheck readiness below.
        selected = choices[file['filename']]
        at_level = [c for c in match['candidates'] if c['match_level'] == match['level']]
        if len(at_level) == 1:
            row, selection = at_level[0], 'unique'
        else:
            row = next((c for c in at_level if c is selected), None)
            selection = 'operator' if row else 'skipped'
    else:
        row, selection = _choose_row(file, match, ask, working=working)
    result.update(selected=row, selection=selection)
    if row is None:
        if selection == 'skipped':
            result.update(status='ROW_SKIPPED', reasons=[])
        elif working and match['candidates']:
            result['reasons'] = sorted(set(result['reasons']) | (
                {r for c in match['candidates'] for r in c['reasons']}
                & {'DATE_MISMATCH', 'DATE_NOT_VERIFIED'}))
        return result
    reasons, needs_month = candidate_readiness(row, accepted_tree=accepted_tree)
    if saved is not None and 'EXISTING_URL' in reasons:
        result.update(status='RESUME_ALREADY_HAS_URL', reasons=['EXISTING_URL'])
        return result
    route_review_reasons = reviewable_reasons(row)
    date_mismatch = 'DATE_MISMATCH' in reasons & route_review_reasons
    remote = reasons & {'REMOTE_DOCUMENT_EXISTS'} if working and row.get('folder_id') else set()
    reasons -= remote
    if ((row['match_level'] == 'NUMBER_DATE' or date_mismatch)
            and reasons <= route_review_reasons):
        remembered = (saved is not None and saved['route_confirmation'] == 'confirmed'
                      and (not date_mismatch or saved['date_confirmation'] == 'confirmed')
                      and reasons & route_review_reasons == set(saved['discrepancies']))
        if saved is not None and not remembered:
            result.update(status='RESUME_PLAN_CHANGED', reasons=['RESUME_PLAN_CHANGED'])
            return result
        # Old plans could derive consent solely from a folder dictionary.
        if remembered and saved.get('confirmation_source') not in {
                'individual', 'group', 'saved_plan'}:
            remembered = False
        grouped = (saved is None and group_approved and row['match_level'] == 'NUMBER_DATE'
                   and not requires_individual_review(row, reasons))
        if not (remembered or grouped) and not (
                choices.get(file['filename']) is row if choices is not None
                else _confirm_route(file, row, ask, working=working)):
            result.update(route_confirmation='declined', status='ROUTE_DECLINED',
                          date_confirmation='declined' if date_mismatch else 'not_requested',
                          reasons=sorted(reasons))
            return result
        result['route_confirmation'] = 'confirmed'
        result['confirmation_source'] = ('saved_plan' if remembered else
                                         'group' if grouped else 'individual')
        result['confirmed_discrepancies'] = sorted(reasons & route_review_reasons)
        if date_mismatch:
            result['date_confirmation'] = 'confirmed'
        reasons -= route_review_reasons
    if (row['match_level'] != 'STRICT' and not reasons
            and result['route_confirmation'] != 'confirmed'):
        reasons.add('MANUAL_CONFIRMATION_REQUIRED')
    result['reasons'] = sorted(reasons | remote)
    if not reasons:
        result['status'] = 'MONTH_REQUIRED' if needs_month else 'METADATA_MATCH'
    return result


def requires_individual_review(row, reasons):
    """A real discrepancy, existing document, or blocker always requires its own check."""
    return (bool(row.get('filename_route_checks')) or bool(row.get('remote_document_ids'))
            or bool(reasons - UNCONFIRMED_FILENAME_CONTEXT))


def _review_groups(files, accepted):
    groups = defaultdict(list)
    for file in files:
        match = file['preview_match']
        if (match['level'] != 'NUMBER_DATE' or match['count_at_level'] != 1
                or match.get('number_collision') or file['duplicate_groups']
                or file['category'] == 'INVALID_FILENAME'
                or 'EXPLICIT_NUMBER_CONFLICT' in file['reasons']):
            continue
        row = next(c for c in match['candidates'] if c['match_level'] == 'NUMBER_DATE')
        reasons, _ = candidate_readiness(row, accepted_tree=accepted)
        if requires_individual_review(row, reasons) or dictionary_confirmation(row):
            continue
        parent = (row.get('resolved_path_ids') or [])[:-1] if row.get('folder_id') else (
            row.get('parent_path') or [])
        if not parent:
            continue
        pattern = filename_metadata(file['filename'], row['number'])[11:]
        key = (pattern, row['office'], row['contractor'], tuple(parent),
               tuple(sorted(reasons)))
        groups[key].append((file, row))
    by_name = {}
    for members in groups.values():
        # Every PDF is displayed for consent, with a bounded screen-sized group.
        for offset in range(0, len(members), 30):
            chunk = members[offset:offset + 30]
            if len(chunk) > 1:
                by_name.update((file['filename'], chunk) for file, _ in chunk)
    return by_name


def _confirm_group(members, ask, *, working):
    _, first = members[0]
    print(f"Одинаковое сопоставление по номеру и дате: {len(members)} PDF.")
    print(printable_console_text(f"Excel: {first['office']} / {first['contractor']}"))
    for file, row in members:
        print(printable_console_text(
            f"  {file['filename']} | {_row_address(row)} | {row['full_path']}"))
    print('В имени не хватает одинаковых сведений об офисе или подрядчике.')
    plan = 'рабочего' if working else 'пробного'
    while True:
        answer = ask(f'Принять все перечисленные маршруты для {plan} плана? '
                     '[да — группа, нет/Enter — по одному]: ').strip().casefold()
        if answer in ('да', 'нет', ''):
            return answer == 'да'
        print('Введите «да», «нет» или нажмите Enter.')


def review_preview(report, excel, pdf, *, ask, working=False, resume_entries=None):
    if (report.get('mode') != 'FULL_UPLOAD_PREVIEW' or report.get('dry_run') is not True
            or report.get('write_enabled') is not False or 'preview_sheet' not in report):
        raise ValidationError('Для выбора строк нужен план по выбранному листу.')
    source, = report['registry_sources']
    pdf = Path(pdf)
    start = identity(pdf.lstat())
    if working:
        print('Рабочий план. Проверяются ранее принятые решения.' if resume_entries is not None
              else 'Рабочий план. Проверьте неоднозначные строки и спорные маршруты.')
    else:
        print('Пробный план. Выбор строк и подтверждения сохраняются для последующей загрузки.')
    key = 'accepted_for_operational_checks' if working else 'accepted_for_preview_checks'
    accepted = report['tree']['operational_acceptance'][key]
    from sarex_loader import interaction

    choices = None
    if (channel := interaction.current.get()) is not None:
        interaction.progress('Проверка спорных соответствий', safe_point=True)
        choices = (channel.review(report['files'], accepted, working)
                   if resume_entries is None else {})
        interaction.progress('Формирование плана', safe_point=True)
    groups = (_review_groups(report['files'], accepted)
              if resume_entries is None and choices is None else {})
    group_choices = {}
    decisions = []
    for file in report['files']:
        members = groups.get(file['filename'])
        approved = False
        if members:
            first = members[0][0]['filename']
            if first not in group_choices:
                group_choices[first] = _confirm_group(members, ask, working=working)
            approved = group_choices[first]
        decisions.append(_decide(file, accepted, ask, working=working,
                                 saved=(resume_entries or {}).get(file['filename']),
                                 group_approved=approved, choices=choices))
    selected_inspections = defaultdict(list)
    for decision in decisions:
        if decision['status'] in {'METADATA_MATCH', 'MONTH_REQUIRED'}:
            row = decision['selected']
            selected_inspections[row['number'], row['date'][:10]].append(decision)
    for matches in selected_inspections.values():
        if len(matches) > 1:
            for decision in matches:
                decision.update(status='BLOCKED', reasons=['DUPLICATE_SELECTED_INSPECTION'])
    if resume_entries is not None and not working:
        eligible = {d['filename'] for d in decisions
                    if d['status'] in {'METADATA_MATCH', 'MONTH_REQUIRED'}}
        scanned = (report['files'] if report.get('pdf_contents_read')
                   else scan_pdfs(pdf, filenames=eligible))
        contents = {f['filename']: f for f in scanned}
        for decision in decisions:
            name = decision['filename']
            if name in eligible and contents.get(name, {}).get('sha256') != resume_entries[
                    name]['sha256']:
                decision.update(status='RESUME_PLAN_CHANGED', reasons=['RESUME_PLAN_CHANGED'])
    if hashlib.sha256(read_snapshot(excel, PREVIEW_FILE_BYTES)).hexdigest() != source['sha256']:
        raise ValidationError('Excel изменился во время выбора строк. Повторите команду.')
    if (identity(pdf.lstat()) != start
            or any(f['identity'] and list(identity(Path(f['local_path']).lstat())) != f['identity']
                   for f in report['files'])):
        raise ValidationError('Локальные PDF изменились во время выбора строк. Повторите команду.')
    plan = {'mode': 'LOAD_REVIEW' if working else 'DRY_RUN_REVIEW', 'write_enabled': False,
            'preview_sha256': report['plan_sha256'], 'excel_sha256': source['sha256'],
            'sheet': report['preview_sheet']['name'], 'profile': source['registry_type'],
            'decisions': decisions, 'counts': dict(Counter(d['status'] for d in decisions)),
            'confirmation_counts': {
                **dict(Counter(d['confirmation_source'] for d in decisions
                               if d['route_confirmation'] == 'confirmed')),
                'accepted_groups': sum(group_choices.values()),
            }}
    return {**plan, 'sha256': fingerprint(plan)}


def review_payloads(plan):
    lines = ['# Пробный план загрузки', '',
             'Подтверждения выбранных маршрутов можно использовать при повторной проверке '
             'сохранённого плана. Для отправки требуется отдельное общее подтверждение. '
             'PDF и Excel остались '
             'на месте. Документы и папки Sarex не создавались.', '',
             'Лист Excel: ' + literal(plan['sheet']) + '.', '',
             *[f"- {label}: {plan['counts'].get(key, 0)}" for key, label in RESULT_LABELS.items()],
             '- Расхождений дат подтверждено: ' + str(sum(
                 d['date_confirmation'] == 'confirmed' for d in plan['decisions'])),
             '', '| PDF | Выбранная строка | Папка Sarex | Решение | Причины |',
             '|---|---|---|---|---|']
    for entry in plan['decisions']:
        row = entry['selected']
        address = _row_address(row) if row else '—'
        route = (row.get('full_path') or '—') if row else '—'
        label = RESULT_LABELS[entry['status']]
        if entry['date_confirmation'] == 'confirmed':
            label += (f". Даты подтверждены: PDF {row['pdf_date']}, Excel {row['date'][:10]}")
        elif entry['route_confirmation'] == 'confirmed':
            from sarex_loader.customer_reports import CONFIRMATIONS

            label += '. ' + CONFIRMATIONS.get(entry.get('confirmation_source'),
                                             'Маршрут принят для dry-run')
        explanations = [describe(reason) for reason in entry['reasons']]
        explanations += ['Подтверждено: ' + describe(code)
                         for code in entry['confirmed_discrepancies']]
        reasons = ', '.join(explanations) or '—'
        values = (entry['filename'], address, route, label, reasons)
        lines.append('| ' + ' | '.join(literal(value) for value in values) + ' |')
    lines += ['', 'SHA-256 пробного плана: ' + plan['sha256'], '']
    return {'ПРОБНЫЙ_ПЛАН.md': '\n'.join(lines).encode('utf-8'),
            'dry_run_review.json': json.dumps(plan, ensure_ascii=True, indent=2).encode('utf-8')}


def review_load(report, excel, pdf, *, ask, resume_entries=None):
    """Apply current console choices within a working run before the final plan."""
    from sarex_loader.upload_preview import planned_months

    plan = review_preview(report, excel, pdf, ask=ask, working=True,
                          resume_entries=resume_entries)
    for file, decision in zip(report['files'], plan['decisions'], strict=True):
        state = decision['status']
        if state not in {'METADATA_MATCH', 'MONTH_REQUIRED'}:
            file['date_confirmation'] = decision['date_confirmation']
            file['route_confirmation'] = decision['route_confirmation']
            if file['category'] not in {'NOT_FOUND', 'INVALID_FILENAME'}:
                status = state if state != 'BLOCKED' else 'UPLOAD_SKIPPED'
                file.update(status=status, category='INVALID_REGISTRY_DATA',
                            status_description=describe(status), ready_by_metadata=False,
                            reasons=decision['reasons'] or [status])
                if state == 'RESUME_ALREADY_HAS_URL':
                    file['category'] = 'MATCHED'
            continue
        row = decision['selected']
        reasons = [*decision['reasons'], 'PDF_CONTENT_NOT_VERIFIED']
        status = ('MONTH_CREATION_REQUIRED' if state == 'MONTH_REQUIRED' else
                  'REMOTE_DOCUMENT_EXISTS' if row['remote_document_ids'] else 'READY_BY_METADATA')
        if state == 'MONTH_REQUIRED':
            reasons.append(status)
        route_fields = ('full_path', 'folder_id', 'parent_id', 'folder_status', 'month', 'naming',
                        'resolved_path_ids',
                        'parent_path', 'parent_full_path', 'need_folder', 'creation_allowed',
                        'creation_blockers', 'absence_confirmed_manually')
        file.update({key: row.get(key) for key in route_fields if key != 'month'})
        date_conflict = ({'code': 'PDF_EXCEL_DATE_CONFLICT', 'approved': True,
                          'pdf_date': row['pdf_date'], 'excel_date': row['date'][:10],
                          'row': row['row'], 'filename': file['filename'],
                          'excel_destination': row['full_path']}
                         if decision['date_confirmation'] == 'confirmed' else None)
        file.update(row=row['row'], sheet=row['sheet'], month=row['date'][:7],
                    excel_date=row['date'], excel_candidates=[row], reasons=reasons,
                    filename_route_checks=row['filename_route_checks'],
                    candidate_date_checks=[], date_conflict=date_conflict, category='MATCHED',
                    date_confirmation=decision['date_confirmation'],
                    missing_component=None, missing_level=None,
                    remote_document_ids=row['remote_document_ids'], status=status,
                    status_description=describe(status),
                    ready_by_metadata=status == 'READY_BY_METADATA',
                    registry_selection=decision['selection'],
                    route_confirmation=decision['route_confirmation'],
                    confirmation_source=decision['confirmation_source'],
                    confirmed_discrepancies=decision['confirmed_discrepancies'])
    report['load_review'] = plan
    report['confirmation_counts'] = plan['confirmation_counts']
    report['planned_folders'] = planned_months(report['files'])
    report['counts'].update(
        matched_excel=sum(f['category'] == 'MATCHED' for f in report['files']),
        ready_by_metadata=sum(bool(f['ready_by_metadata']) for f in report['files']),
        already_in_sarex=sum(bool(f['remote_document_ids']) for f in report['files']),
        requires_folder=sum(bool(f['need_folder']) for f in report['files']),
        approved_date_conflicts=sum(f.get('date_confirmation') == 'confirmed'
                                    for f in report['files']),
        manual_review_required=sum(f['status'] == 'MANUAL_CONFIRMATION_REQUIRED'
                                   for f in report['files']),
        approved_weak_matches=sum(d['route_confirmation'] == 'confirmed'
                                  for d in plan['decisions']),
    )
    return plan
