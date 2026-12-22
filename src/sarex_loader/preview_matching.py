"""Compare Excel candidates for the report. These results grant no write permissions."""

from sarex_loader.matching import pdf_calendar_date
from sarex_loader.messages import describe
from sarex_loader.pdf_route_guard import (
    FILENAME_REVIEW_CODES,
    SCOPES,
    confirmed_filename_context,
    families,
    filename_metadata,
    filename_route_checks,
    words,
)

LEVEL_LABELS = {
    'STRICT': 'Полное совпадение (номер, дата, офис, подрядчик)',
    'NUMBER_DATE': 'Совпали номер и дата',
    'NUMBER_ONLY': 'Совпал только номер',
    'NONE': 'Совпадение не найдено',
}
LEVELS = tuple(LEVEL_LABELS)

UNCONFIRMED_FILENAME_CONTEXT = {
    'OFFICE_NOT_CONFIRMED_BY_FILENAME', 'CONTRACTOR_NOT_CONFIRMED_BY_FILENAME',
}


def reviewable_reasons(row):
    """Only discrepancies in the name, never an actual destination or data error."""
    if row['match_level'] not in {'NUMBER_DATE', 'NUMBER_ONLY'}:
        return set()
    observed = {c['code'] for c in row['filename_route_checks']}
    reasons = (observed & FILENAME_REVIEW_CODES) | UNCONFIRMED_FILENAME_CONTEXT
    if (row['match_level'] == 'NUMBER_ONLY' and row.get('pdf_date') and row.get('date')
            and row['pdf_date'] != row['date'][:10]):
        reasons.add('DATE_MISMATCH')
    return reasons


def candidate_readiness(row, *, accepted_tree):
    reasons = set(row['reasons']) | {c['code'] for c in row['filename_route_checks']}
    if not accepted_tree:
        reasons.add('TREE_COMPLETENESS_UNVERIFIED')
    if not row['id']:
        reasons.add('INVALID_ID')
    needs_month = row.get('folder_status') == 'MONTH_CREATION_REQUIRED' and (
        (row.get('naming') or {}).get('status') == 'MONTH_NAME_INFERRED')
    if not row.get('folder_id') and not needs_month:
        reasons.add((row.get('naming') or {}).get('status')
                    or row.get('folder_status') or 'ROUTE_NOT_CONFIGURED')
    return reasons, needs_month


def dictionary_confirmation(row):
    """A previously selected exact name pattern can supply missing context only."""
    route = row.get('discovered_route') or {}
    return (row.get('match_level') == 'NUMBER_DATE'
            and route.get('mode') == 'operator'
            and not route.get('pair_only')
            and not row.get('filename_route_checks'))


def _contains(words_in_filename, phrase):
    return bool(phrase) and any(words_in_filename[i:i + len(phrase)] == phrase
                                for i in range(len(words_in_filename) - len(phrase) + 1))


def _company_in_filename(tokens, value):
    phrase = words(value)
    if _contains(tokens, phrase):
        return True
    legal_forms = {'ооо', 'ао', 'пао', 'зао', 'ип'}
    if len(phrase) < 2 or phrase[0] not in legal_forms:
        return False
    # Organization form is normally omitted in PDFs. An explicitly different
    # form is evidence of a possible other company and must stay reviewable.
    form, name = phrase[0], phrase[1:]
    return any(tokens[i:i + len(name)] == name
               and (i == 0 or tokens[i - 1] not in legal_forms - {form})
               for i in range(len(tokens) - len(name) + 1))


def candidate_review(filename, row):
    day = pdf_calendar_date(filename)
    excel_day = (row['date'] or '')[:10] or None
    body = filename_metadata(filename, row.get('number'))
    tokens = words(body)
    office = _contains(tokens, words(row['office']))
    found, expected = families(body), families(row['contractor'])
    target_scope = set(words(row['contractor'])) & SCOPES
    observed_scope = set(tokens) & SCOPES
    family_matches = bool(found and found == expected) and (
        not target_scope or target_scope == observed_scope)
    company = _company_in_filename(tokens, row['contractor']) or family_matches
    verified_pattern = confirmed_filename_context(filename, row, row['routing_root_id'])
    if verified_pattern:
        office = company = True
    checks = filename_route_checks(filename, row, row['routing_root_id'])
    date_matches = bool(day and day == excel_day)
    learned = (row.get('proposed_folder') or {}).get('discovered_route')
    if not date_matches:
        level = 'NUMBER_ONLY'
    elif office and company and not checks and not (learned or {}).get('scope'):
        level = 'STRICT'
    else:
        level = 'NUMBER_DATE'
    reasons = [c['code'] for c in checks]
    if not date_matches:
        reasons.append('DATE_MISMATCH' if day and excel_day else 'DATE_NOT_VERIFIED')
    if not office:
        reasons.append('OFFICE_NOT_CONFIRMED_BY_FILENAME')
    if not company:
        reasons.append('CONTRACTOR_NOT_CONFIRMED_BY_FILENAME')
    return {**{k: row[k] for k in ('sheet', 'row', 'id', 'number', 'date', 'office', 'contractor')},
            'pdf_date': day, 'match_level': level,
            'confirmed_filename_pattern': verified_pattern,
            'reasons': list(dict.fromkeys([*reasons, *row['reasons']])),
            'filename_route_checks': checks,
            'discovered_route': learned}


def summarize_candidates(candidates):
    best = min((c['match_level'] for c in candidates), key=LEVELS.index, default='NONE')
    return {'level': best, 'count_at_level': sum(c['match_level'] == best for c in candidates),
            'candidates': candidates}


def apply_review_status(file, review, *, accepted_tree):
    """The selected-sheet preview exposes valid weak matches as pending a decision."""
    if (review['level'] not in {'NUMBER_DATE', 'NUMBER_ONLY'}
            or review['count_at_level'] != 1 or review.get('number_collision')
            or 'EXPLICIT_NUMBER_CONFLICT' in file['reasons']
            or file['duplicate_groups'] or file['category'] == 'INVALID_FILENAME'
            or file['status'] == 'PDF_DATE_INVALID'):
        return
    row = next(c for c in review['candidates'] if c['match_level'] == review['level'])
    reasons, _ = candidate_readiness(row, accepted_tree=accepted_tree)
    blockers = reasons - reviewable_reasons(row)
    file['ready_by_metadata'] = False
    if not blockers:
        file.update(category='MATCHED', status='MANUAL_CONFIRMATION_REQUIRED')
    else:
        # Prefer the actual reason which prevents even a manually reviewed action.
        for code in ('PDF_DESTINATION_BRANCH_MISMATCH', 'EXISTING_URL', 'REMOTE_DOCUMENT_EXISTS',
                     'OFFICE_MAPPING_MISSING', 'CONTRACTOR_MAPPING_MISSING',
                     'ROUTE_NOT_CONFIGURED', row.get('folder_status'),
                     'TREE_COMPLETENESS_UNVERIFIED'):
            if code in blockers:
                file['status'] = code
                break
    file['status_description'] = describe(file['status'])


def match_display(file, review):
    level = review['level']
    if (file.get('duplicate_groups') or review.get('number_collision')
            or 'EXPLICIT_NUMBER_CONFLICT' in file['reasons']
            or file['category'] == 'INVALID_FILENAME'
            or file['status'] == 'PDF_DATE_INVALID'):
        return 'error', file['status_description']
    if level == 'NONE':
        return 'error', file['status_description']
    if review['count_at_level'] > 1:
        return 'review', (f"{LEVEL_LABELS[level]}. Строк-кандидатов на этом уровне: "
                          f"{review['count_at_level']}")
    candidate = next(c for c in review['candidates'] if c['match_level'] == level)
    if not all(candidate[key] for key in ('id', 'date', 'office', 'contractor')):
        return 'error', 'Не хватает обязательных полей Excel'
    if file.get('missing_component'):
        return 'error', f"Не найдена папка «{file['missing_component']}»"
    if level != 'STRICT':
        reasons, _ = candidate_readiness(
            candidate, accepted_tree='TREE_COMPLETENESS_UNVERIFIED' not in file['reasons'])
        blockers = reasons - reviewable_reasons(candidate)
        if blockers:
            return 'error', ' / '.join(describe(code) for code in sorted(blockers))
        if dictionary_confirmation(candidate):
            return 'review', LEVEL_LABELS[level] + '. Папка известна. Подтвердите выбор PDF.'
        if level == 'NUMBER_ONLY' and candidate['pdf_date'] and candidate['date']:
            return 'review', (f"Совпал только номер. Дата PDF {candidate['pdf_date']}, "
                              f"дата Excel {candidate['date'][:10]}")
        if checks := candidate['filename_route_checks']:
            evidence = checks[0]
            observed = ', '.join(evidence['filename_offices'] + evidence['filename_contractors']
                                 + evidence['filename_scopes'])
            if observed:
                return 'review', (f"{LEVEL_LABELS[level]}. Имя PDF: {observed}. "
                                  f"Excel: {candidate['office']} / {candidate['contractor']}")
        if (candidate.get('discovered_route') or {}).get('scope'):
            return 'review', (LEVEL_LABELS[level] + '. Обозначение участка подтверждено '
                              'сохранённым маршрутом')
        detail = ('; ' + file['status_description']
                  if file['status'] not in {'MATCHED', 'READY_BY_METADATA'} else '')
        return 'review', LEVEL_LABELS[level] + detail
    state = file['status']
    if state in {'READY_BY_METADATA', 'REMOTE_DOCUMENT_EXISTS', 'EXISTING_URL'}:
        return 'ok', 'Полное совпадение. ' + file['status_description']
    if (state == 'MONTH_CREATION_REQUIRED'
            and (file.get('naming') or {}).get('status') == 'MONTH_NAME_INFERRED'
            and set(file['reasons']) <= {'MONTH_CREATION_REQUIRED', 'PDF_CONTENT_NOT_VERIFIED'}):
        return 'ok', 'Полное совпадение. Требуется папка месяца'
    if state == 'AMBIGUOUS':
        return 'review', file['status_description']
    return 'error', file['status_description']
