"""Report filename/Excel discrepancies and validate the actual destination branch.

Customer production roots only. These checks do not replace Excel, resolve aliases,
select another Excel row, or grant permission to upload/create anything.
"""

import re

VERSION = 'filename-context-v5'
ROOTS = {2066367, 2067117}
# Filename/Excel discrepancies are evidence. The short upload commands may accept
# only these codes after selecting an Excel row and confirming its verified route.
FILENAME_REVIEW_CODES = frozenset({
    'PDF_OFFICE_MISMATCH', 'PDF_CONTRACTOR_MISMATCH',
    'PDF_PROJECT_SCOPE_MISMATCH', 'PDF_MG_CONTEXT_UNVERIFIED',
})
SCOPES = {'овн', 'опв', 'пад', 'нк', 'вк', 'гтс', 'мост', 'мад',
          'ад', 'екпв', 'хе', 'пн', 'пе', 'пруд', 'накопитель'}


def words(value):
    return re.findall(r'[а-яёa-z0-9]+', str(value or '').casefold())


def families(value):
    tokens = words(value)
    found = set()
    for family, variants in {
        'Хедмайнер': {'хедмайнер'}, 'БиДжи': {'биджи', 'биджии', 'биджиинжиниринг'},
        'РСУ': {'рсу'}, 'ЮСР': {'юср'}, 'Сфера': {'сфера'}, 'НПО Процесс': {'процесс'},
        'ЕРМС Сибири': {'ермс', 'ерсм'},
        'СМИ': {'сми', 'союзмаш'}, 'НТГ': {'нтг', 'нерудтрейдгрупп'},
        'ИТЭ': {'итэ', 'интертехэлектро'}, 'Новолекс': {'новолекс'},
        'Энергосервис': {'энергосервис'}, 'ТСМ': {'тсм', 'таймырстроймонтаж'},
        'КРОК': {'крок'}, 'СиТЭК': {'ситэк'}, 'КСТ': {'кст'},
        'Телеком': {'телеком'}, 'НГМ': {'нгм', 'нефтегазмонтаж'},
    }.items():
        if set(tokens) & variants:
            found.add(family)
    joined = ' '.join(tokens)
    if 'дтк ямал' in joined:
        found.add('ДТК Ямал')
    if 'неруд трейд групп' in joined:
        found.add('НТГ')
    if 'фнс' in tokens or 'фнсервис' in tokens or 'фн сервис' in joined:
        found.add('ФН Сервис')
    if 'рти строй' in joined:
        found.add('РТИ-Строй')
    elif 'рти' in tokens or 'рт инжиниринг' in joined:
        found.add('РТ-Инжиниринг')
    return found


def routing_scope(record):
    scope = set(words(record.get('contractor'))) & SCOPES
    # Discovery can clarify an unqualified contractor after explicit selection of a
    # branch with the same scope as the PDF. An explicit Excel scope has priority.
    route = (record.get('proposed_folder') or {}).get('discovered_route') or {}
    return scope or (set(route.get('scope') or ()) & SCOPES
                     if route.get('mode') == 'operator' else set())


def krok_scopes(value):
    tokens = set(words(value))
    scopes = set()
    if {'асу', 'гтк'} <= tokens:
        scopes.add('АСУ ГТК')
    if tokens & {'сксиволс', 'итиисс'} or {'ит', 'сс'} <= tokens:
        scopes.add('ИТИиСС')
    return scopes


def filename_metadata(filename, number=None):
    """Exclude the entire exact inspection suffix, including a compound ID."""
    stem = filename[:-4]
    if isinstance(number, str) and number and stem.endswith(number):
        prefix = stem[:-len(number)].rstrip(' ')
        if prefix.endswith('-'):
            return prefix[:-1]
    return stem.rpartition('-')[0]


def confirmed_filename_context(filename, record, root_id):
    """Narrow customer-confirmed filename patterns, scoped to the exact SK row.

    The verified destination ID is still required by destination_check. An
    unrecognized abbreviation or an actual filename conflict never becomes strict.
    """
    if str(root_id) != '2066367':
        return False
    body = words(filename_metadata(filename, record.get('number')))[3:]
    stripped = [word for word in body if word not in {'инспекционный', 'строительный'}]
    parent = required_parent(root_id, record)
    if parent == 2066463:
        return stripped in (['огр', 'дтк', 'ямал', 'нк'], ['огр', 'дтк', 'ямал', 'мад', 'мгт'])
    if parent == 2066489:
        return body in (['хедмайнер', 'мад', 'строительный'],
                        ['хедмайнер', 'вн', 'инспекционный'])
    if parent == 2066683:
        return (body == ['пи', 'сми', 'водозабор', 'строительный']
                or stripped == ['пи', 'сми', 'водовод'])
    if parent == 7893029:
        return stripped == ['крок', 'асу', 'гтк']
    if parent == 7893036:
        return stripped in (['крок', 'сксиволс'], ['крок', 'итиисс'])
    if parent == 6239286:
        return body[:2] == ['мгу', 'рсу']
    return False


def filename_route_checks(filename, record, root_id):
    """Return all observed conflicts, independent of successful folder resolution."""
    if str(root_id) not in {str(r) for r in ROOTS}:
        return []
    # Exclude the suffix number (which can itself include an office designation).
    body = filename_metadata(filename, record.get('number'))
    tokens = set(words(body))
    observed, expected = families(body), families(record.get('contractor'))
    checks = []
    evidence = {'filename': filename, 'row': record.get('row'),
                'excel_office': record.get('office'),
                'excel_contractor': record.get('contractor'),
                'filename_contractors': sorted(observed),
                'filename_offices': sorted(tokens & {'оф', 'мг', 'тэц'}),
                'filename_scopes': sorted(tokens & (SCOPES | {'вжк', 'водозабор'}))}

    def reject(code):
        checks.append({'code': code, **evidence})

    # These two names share only their explicitly approved OVN/OPV branch;
    # project scopes are independently checked below.
    allowed = expected | ({'Хедмайнер', 'ФН Сервис'}
                          if expected & {'Хедмайнер', 'ФН Сервис'} else set())
    if observed and expected and not observed <= allowed:
        reject('PDF_CONTRACTOR_MISMATCH')
    office = str(record.get('office') or '').casefold()
    if tokens & {'оф', 'мг', 'тэц'} and tokens & {'оф', 'мг', 'тэц'} != {office}:
        reject('PDF_OFFICE_MISMATCH')
    scope = routing_scope(record)
    observed_scope = tokens & SCOPES
    name_words = words(body)[3:]
    sk = str(root_id) == '2066367'
    # The customer confirmed these particular SK filename patterns on 21.12.2026.
    head_mad = (sk and record.get('office') == 'ИиТС (ТС)'
                and record.get('contractor') == 'ООО \"Хедмайнер\" (ОПВ, ПАД)'
                and name_words == ['хедмайнер', 'мад', 'строительный'])
    smi_water = (sk and record.get('office') == 'ИиТС (И)'
                 and record.get('contractor') == 'ООО \"СОЮЗМАШ-ИНЖИНИРИНГ\"'
                 and name_words == ['пи', 'сми', 'водозабор', 'строительный'])
    rsu_mgu = (sk and office == 'мг' and record.get('contractor') == 'РСУ. МГ (ЧГРК)'
               and name_words[:2] == ['мгу', 'рсу'])
    if expected & {'Хедмайнер', 'ФН Сервис'}:
        if ('овн' in scope and observed_scope != {'овн'}
                or 'нк' in scope and observed_scope != {'нк'}
                or 'гтс' in scope and observed_scope != {'гтс'}
                or not scope & {'овн', 'нк'} and observed_scope & {'овн', 'нк'}):
            reject('PDF_PROJECT_SCOPE_MISMATCH')
        # MAD is authorized only for the precise, confirmed SK construction pattern.
        if (scope & {'опв', 'пад'} and observed_scope & {'гтс', 'мост', 'мад'}
                and not head_mad):
            reject('PDF_PROJECT_SCOPE_MISMATCH')
    if 'НТГ' in expected and tokens & {'мост', 'мад', 'пад'}:
        if tokens & {'мост', 'мад', 'пад'} != scope & {'мост', 'мад', 'пад'}:
            reject('PDF_PROJECT_SCOPE_MISMATCH')
    if 'БиДжи' in expected:
        expected_scope = set(words(record.get('contractor'))) & {'вжк', 'мг'}
        if tokens & {'вжк', 'мг'} and expected_scope and (
                tokens & {'вжк', 'мг'} != expected_scope):
            reject('PDF_PROJECT_SCOPE_MISMATCH')
    if 'водозабор' in tokens and 'водозабор' not in words(record.get('contractor')):
        if expected != {'КСТ'} and not smi_water:
            reject('PDF_PROJECT_SCOPE_MISMATCH')
    if 'КРОК' in expected:
        filename_scope, excel_scope = krok_scopes(body), krok_scopes(record.get('contractor'))
        if (len(filename_scope) > 1
                or filename_scope and excel_scope and filename_scope != excel_scope):
            reject('PDF_PROJECT_SCOPE_MISMATCH')
    if (office == 'мг' and expected & {'РСУ', 'ЮСР', 'БиДжи'}
            and 'мг' not in tokens and not rsu_mgu):
        reject('PDF_MG_CONTEXT_UNVERIFIED')
    return list({c['code']: c for c in checks}.values())


def required_parent(root_id, record):
    """Confirmed branch IDs; a month must be within this exact parent."""
    root = str(root_id)
    family = families(record.get('contractor'))
    scope = routing_scope(record)
    if root not in {str(r) for r in ROOTS}:
        return None
    if family & {'Хедмайнер', 'ФН Сервис'} and 'овн' in scope:
        return 4768006 if root == '2066367' else 4767813
    if root == '2066367':
        if 'Хедмайнер' in family and 'нк' in scope:
            return 7893025
        confirmed = {
            ('ИиТС (ТС)', 'ООО \"ДТК Ямал\"'): 2066463,
            ('ИиТС (ТС)', 'ООО \"Хедмайнер\" (ОПВ, ПАД)'): 2066489,
            ('ИиТС (И)', 'ЗАО \"КРОК инкорпорейтед\" (АСУ ГТК)'): 7893029,
            ('ИиТС (И)', 'ЗАО \"КРОК инкорпорейтед\" (ИТ и СС)'): 7893036,
            ('ИиТС (И)', 'ООО \"СОЮЗМАШ-ИНЖИНИРИНГ\"'): 2066683,
            ('МГ', 'РСУ. МГ (ЧГРК)'): 6239286,
        }
        if parent := confirmed.get((record.get('office'), record.get('contractor'))):
            return parent
    if root == '2067117' and record.get('office') == 'МГ':
        if record.get('contractor') == 'АО \"Нефтегазмонтаж\"':
            return 2067254
        return {'РСУ': 6108617, 'ЮСР': 6580754, 'БиДжи': 6641753}.get(
            next(iter(family)) if len(family) == 1 else None)
    return None


def destination_check(root_id, record, path_ids):
    expected = required_parent(root_id, record)
    if expected is not None and expected not in path_ids:
        return {'code': 'PDF_DESTINATION_BRANCH_MISMATCH', 'required_parent_id': expected,
                'observed_path_ids': list(path_ids), 'row': record.get('row')}
    return None
