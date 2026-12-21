"""Discover inspection branches in an observed tree; keep decisions scoped locally."""

import hashlib
import json
import os
import re
import stat
import subprocess
from collections import Counter, defaultdict
from contextlib import contextmanager
from dataclasses import replace
from pathlib import Path
from uuid import uuid4

from sarex_loader.api_models import valid_id
from sarex_loader.config import checked_path
from sarex_loader.console import printable_console_text
from sarex_loader.file_safety import pinned_directory, read_snapshot
from sarex_loader.folder_resolver import calendar_month, company_key, tree_component
from sarex_loader.matching import NumberSuffixGuard, pdf_calendar_date
from sarex_loader.pdf_route_guard import (
    SCOPES,
    destination_check,
    families,
    filename_metadata,
    required_parent,
    words,
)
from sarex_loader.process_lock import lock_file
from sarex_loader.safety import ValidationError
from sarex_loader.tree_acceptance import completed_tree
from sarex_loader.tree_source import resolve_observed_path

LIMIT = 8 * 1024**2
MAX_BRANCH_DEPTH = 6
MISSING_RULES = {'OFFICE_MAPPING_MISSING', 'CONTRACTOR_MAPPING_MISSING', 'ROUTE_NOT_CONFIGURED'}
DESIGNATIONS = SCOPES | {'вжк', 'водозабор', 'кос', 'лос', 'вн', 'офн', 'мгт', 'уту', 'св', 'лэп'}


def _company(value):
    # Full name, including every project qualifier; remove only organization form.
    return company_key(re.sub(r'^(?:зао|пао|ао|ооо)\s+', '', value, flags=re.I))


def _office(value):
    return re.sub(r'\s+', '', re.sub(r'^\d+\s*[-.]\s*', '', value)).casefold()


def _pattern(filename, number=None):
    # Retain unknown designations too, so confirming one filename pattern never
    # implicitly approves a different one. Dates and inspection numbers are excluded.
    body = filename_metadata(filename, number)[11:]
    return ' '.join(word for word in words(body)
                    if word not in {'инспекционный', 'строительный'})


def _key(record, filename):
    return json.dumps([record['office'], record['contractor'],
                       _pattern(filename, record['number'])],
                      ensure_ascii=False, separators=(',', ':'))


class RouteStore:
    """One small private JSON dictionary per user/account/profile; exclusive writer."""

    def __init__(self, profile, source, principal, protected):
        self.scope = {'version': 1, 'profile': profile, 'root_id': source.root_ids[0],
                      'disk_id': source.disk_id, 'principal_sha256': principal}
        account = hashlib.sha256(principal.encode()).hexdigest()[:16]
        self.path = Path.home() / '.sarex-loader-routes' / f'{profile}-{account}.json'
        self.folder = self.path.parent
        if any(self.folder.is_relative_to(p) or p.is_relative_to(self.folder) for p in protected):
            raise ValidationError('Словарь маршрутов пересекается с входными файлами.')

    @contextmanager
    def locked(self):
        checked_path(self.folder.parent, directory=True)
        self.folder.mkdir(mode=0o700, exist_ok=True)
        checked_path(self.folder, directory=True)
        if os.name == 'nt':
            from sarex_loader.user_settings import _windows_private_folder

            _windows_private_folder(self.folder)
        else:
            info = self.folder.stat()
            if info.st_uid != os.getuid() or stat.S_IMODE(info.st_mode) & 0o077:
                raise ValidationError('Словарь маршрутов должен быть в приватной папке.')
        with pinned_directory(self.folder) as directory:
            lock = self.path.with_suffix('.lock')
            if lock.exists() or lock.is_symlink():
                checked_path(lock, directory=False)
            pinned = None if isinstance(directory, Path) else directory
            fd = os.open(lock if pinned is None else lock.name,
                         os.O_CREAT | os.O_RDWR | getattr(os, 'O_NOFOLLOW', 0),
                         0o600, dir_fd=pinned)
            try:
                info = os.fstat(fd)
                if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                    raise ValidationError('Небезопасный файл блокировки словаря маршрутов.')
                lock_file(fd)
                original = self.load()
                decisions = dict(original)
                yield decisions
                if decisions != original:
                    self.save(decisions, directory)
            finally:
                os.close(fd)

    def load(self):
        if not self.path.exists() and not self.path.is_symlink():
            return {}
        try:
            data = json.loads(read_snapshot(self.path, LIMIT))
            if data['scope'] != self.scope or type(data['routes']) is not dict:
                raise ValueError
            for key, entry in data['routes'].items():
                fields = json.loads(key)
                if (type(fields) is not list or len(fields) != 3
                        or any(type(v) is not str for v in fields)
                        or type(entry) is not dict or set(entry) != {'ids', 'names', 'mode'}
                        or entry['mode'] not in {'automatic', 'operator'}
                        or type(entry['ids']) is not list or type(entry['names']) is not list
                        or len(entry['ids']) != len(entry['names']) + 1
                        or not 2 <= len(entry['ids']) <= MAX_BRANCH_DEPTH + 1
                        or not all(valid_id(i) for i in entry['ids'])
                        or not all(tree_component(n) for n in entry['names'])):
                    raise ValueError
            return data['routes']
        except (KeyError, TypeError, ValueError, ValidationError):
            raise ValidationError(
                'Локальный словарь маршрутов повреждён; сохранение запрещено.') from None

    def save(self, decisions, directory):
        raw = json.dumps({'scope': self.scope, 'routes': decisions},
                         ensure_ascii=False, indent=2).encode('utf-8')
        if len(raw) > LIMIT:
            raise ValidationError('Превышен размер локального словаря маршрутов.')
        temp = '.routes-' + uuid4().hex + '.tmp'
        if isinstance(directory, Path):
            from sarex_loader.windows_files import _handle

            fd = _handle(directory / temp, create=True)
            source, target, parent = directory / temp, self.path, None
        else:
            fd = os.open(temp, os.O_CREAT | os.O_EXCL | os.O_WRONLY | os.O_NOFOLLOW,
                         0o600, dir_fd=directory)
            source, target, parent = temp, self.path.name, directory
        try:
            with os.fdopen(fd, 'wb') as stream:
                stream.write(raw)
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(source, target, src_dir_fd=parent, dst_dir_fd=parent)
            if parent is not None:
                os.fsync(parent)
        finally:
            try:
                os.unlink(source, dir_fd=parent)
            except FileNotFoundError:
                pass


def _branches(index, root):
    """Find standard layouts and explicit deeper inspection folders."""
    found = []
    seen = set()

    def has_months(parent):
        return any(d.is_folder and calendar_month(d.name)
                   for d in index.children[parent.id].values())

    def append(office, company, parent):
        ids = list(parent.path_ids[parent.path_ids.index(root):])
        names = [index.documents[i].name for i in ids[1:]]
        key = (company.id, parent.id)
        if (key not in seen and len(names) <= MAX_BRANCH_DEPTH
                and not any('{' in n or '}' in n for n in names)):
            seen.add(key)
            found.append((office, company, parent, {'ids': ids, 'names': names}))

    for office in index.children[root].values():
        if not office.is_folder or calendar_month(office.name):
            continue
        # No contractor folder: this layout always requires explicit confirmation.
        if has_months(office):
            append(office, office, office)
        for child in index.children[office.id].values():
            if not child.is_folder or calendar_month(child.name):
                continue
            if child.name.casefold() == 'инспекции':
                if has_months(child):
                    append(office, office, child)
                pairs = [(company, company) for company in index.children[child.id].values()
                         if company.is_folder and not calendar_month(company.name)]
            else:
                pairs = [(child, child)] + [
                    (child, sub) for sub in index.children[child.id].values()
                    if sub.is_folder and sub.name.casefold() == 'инспекции']
            for company, parent in pairs:
                explicit = child.name.casefold() == 'инспекции' or parent.id != child.id
                # An exact, empty contractor leaf is evidence of a parent, but
                # month naming remains blocked until there is a calendar anchor.
                empty_leaf = not index.children[parent.id]
                if has_months(parent) or explicit or empty_leaf:
                    append(office, company, parent)
        # Additional levels can contain an explicit inspections folder. Offer
        # the contractor ancestors for review, never infer a month below a month.
        pending = [d for d in index.children[office.id].values()
                   if d.is_folder and not calendar_month(d.name)]
        for node in pending:
            relative = node.path_ids[node.path_ids.index(root) + 1:]
            if len(relative) > MAX_BRANCH_DEPTH:
                continue
            explicit = node.name.casefold() == 'инспекции'
            if len(relative) >= 3 and (explicit or has_months(node)):
                for identifier in relative[1:-1] if explicit else relative[1:]:
                    company = index.documents[identifier]
                    if company.name.casefold() != 'инспекции':
                        append(office, company, node)
            if len(relative) < MAX_BRANCH_DEPTH:
                pending.extend(d for d in index.children[node.id].values()
                               if d.is_folder and not calendar_month(d.name))
    return found


def _standard_branch(branch):
    office, company, parent, _ = branch
    if company.id == office.id:
        return False
    relative = parent.path_ids[parent.path_ids.index(office.id):]
    return (relative == (office.id, company.id)
            or len(relative) == 3 and (
                relative[-1] == company.id and branch[3]['names'][-2].casefold() == 'инспекции'
                or relative[1] == company.id and parent.name.casefold() == 'инспекции'))


def _company_context(branch):
    ids, names = branch[3]['ids'], branch[3]['names']
    return ' '.join(names[ids.index(branch[1].id) - 1:])


def _scope_for(record, filename, branch):
    """An explicit branch can clarify a previously unqualified contractor only."""
    expected = families(record['contractor'])
    if set(words(record['contractor'])) & SCOPES or not expected & families(branch[1].name):
        return ()
    target = set(words(_company_context(branch))) & SCOPES
    observed = set(words(_pattern(filename, record['number']))) & SCOPES
    if expected & {'Хедмайнер', 'ФН Сервис'}:
        if target in ({'овн'}, {'нк'}, {'гтс'}) and observed == target:
            return tuple(sorted(target))
        if target and target <= {'опв', 'пад'} and observed and observed <= target:
            return tuple(sorted(target))
    if 'НТГ' in expected:
        scope = target & {'мост', 'мад', 'пад'}
        if scope and scope == observed & {'мост', 'мад', 'пад'}:
            return tuple(sorted(scope))
    return ()


def _compatible(record, filename, branch, rules):
    office, company, parent, entry = branch
    expected_office = rules.offices.get(record['office'])
    if expected_office is not None and _office(office.name) != _office(expected_office):
        return False
    expected = families(record['contractor'])
    observed = families(_company_context(branch))
    allowed_families = expected | ({'Хедмайнер', 'ФН Сервис'}
                                   if expected & {'Хедмайнер', 'ФН Сервис'} else set())
    if expected and observed and not observed <= allowed_families:
        return False
    # A specific Excel designation may never become another one through discovery.
    scope = set(words(record['contractor'])) & DESIGNATIONS
    target = (set(words(_company_context(branch))) & DESIGNATIONS
              if company.id != office.id else set())
    protected_scope = {'овн', 'нк', 'опв', 'пад', 'гтс', 'мост', 'мад', 'вжк', 'водозабор'}
    if scope & protected_scope and scope & protected_scope != target & protected_scope:
        return False
    if scope and target and scope != target:
        return False
    filename_scope = set(words(_pattern(filename, record['number']))) & DESIGNATIONS
    # Filename evidence can help locate a scoped branch for an unqualified Excel
    # contractor. If Excel already specifies the scope, only Excel may select it.
    if not scope:
        target_scope = target & protected_scope
        if target_scope and not target_scope & filename_scope:
            return False
        if target_scope & {'овн', 'нк', 'гтс'} and filename_scope & SCOPES != target_scope:
            return False
    scope_extension = {'scope': _scope_for(record, filename, branch), 'mode': 'operator'}
    scoped = {**record, 'proposed_folder': {'discovered_route': scope_extension}}
    return destination_check(rules.root_id, scoped, parent.path_ids) is None


def _verified(index, root, branch):
    entry = branch[3]
    return resolve_observed_path(index, root, entry['names']).folder_id == branch[2].id


def _company_base(value):
    # Used only to suggest alternatives for human review, never automatic assignment.
    return _company(re.sub(r'\s*\([^)]*\)', '', value))


def _missing_parent(index, root, proposal, month):
    parts = proposal['components']
    if not parts or parts[-1] not in {month, '{month:' + month + '}'}:
        return False
    return resolve_observed_path(index, root, parts[:-1]).status == (
        'FOLDER_NOT_RESOLVED_IN_SNAPSHOT')


def _choose(record, filename, candidates, ask, *, index, root, manual=()):
    if ask is None or not (candidates or manual):
        return None
    from sarex_loader import interaction

    channel = interaction.current.get()
    lines = [f'Новый или спорный маршрут: {filename}',
             f"Excel: лист {record['sheet']}, строка {record['row']}, "
             f"SharePoint ID {record['id_key']}",
             f"{record['office']} / {record['contractor']}; дата {record['date'][:10]}, "
             f"месяц {record['month']}",
             f"Корень: {index.documents[root].name} (ID {root})"]
    for i, branch in enumerate(candidates, 1):
        entry = branch[3]
        note = '' if _verified(index, root, branch) else ' — неоднозначный путь'
        if branch[0].id == branch[1].id:
            note += ' — общая папка офиса, подрядчик в названии отсутствует'
        lines.append(f"{i}. {' → '.join(entry['names'])} (ID {entry['ids'][-1]})" + note)
    if not candidates:
        lines.append('Совпадения по названию подрядчика отсутствуют. Можно указать папку вручную.')
    available = {b[2].id: b for b in [*candidates, *manual]}
    while True:
        if channel is not None:
            options = [(i, ' → '.join(b[3]['names']) + f' (ID {b[2].id})')
                       for i, b in enumerate(candidates, 1) if _verified(index, root, b)]
            prompt = (lines[:4], options, len(lines) > 4 + max(1, len(candidates)))
            raw = (channel.ask('route', prompt) or '').strip()
        else:
            raw = ask(printable_console_text('\n'.join(lines))
                      + '\nВыберите вариант, ID или ссылку на папку (Enter — пропустить): ').strip()
        if not raw:
            return None
        if (raw.isascii() and raw.isdecimal() and len(raw) <= 19
                and 1 <= int(raw) <= len(candidates)):
            selected = candidates[int(raw) - 1]
            if _verified(index, root, selected):
                return selected
        match = re.fullmatch(r'(?:https://lk\.sarex\.io/documentations/)?([1-9][0-9]{0,18})', raw)
        if match:
            identifier = int(match[1])
            selected = available.get(identifier)
            if selected is None:
                # The operator may have copied a link to a contractor or one of its months.
                matches = [b for b in available.values() if b[1].id == identifier or (
                    identifier in index.children[b[2].id]
                    and index.documents[identifier].is_folder
                    and calendar_month(index.documents[identifier].name))]
                if len(matches) == 1:
                    selected = matches[0]
            if selected is not None and _verified(index, root, selected):
                if identifier == selected[2].id and selected in candidates:
                    return selected
                entry = selected[3]
                prompt = ('Запомнить родительскую папку: ' + ' → '.join(entry['names'])
                          + f" (ID {entry['ids'][-1]})? [да/нет]: ")
                if channel is not None:
                    return selected if channel.ask('remember', prompt) is True else None
                if ask(printable_console_text(prompt)).strip().casefold() == 'да':
                    return selected
                return None
        lines.append('Выбранный путь не подтверждён. Выберите другой вариант или Enter.')


def discover(config, registry, index, entries, saved, ask):
    """Bind only verified row identities to discovered paths, once per pattern."""
    kind = registry['registry_type']
    rules = config.routes[kind]
    if not completed_tree(index) or registry['status'] == 'REJECTED':
        return config, []
    root = int(rules.root_id)
    branches = _branches(index, root)
    if not branches:
        return config, []
    records = registry['records']
    guard = NumberSuffixGuard((r['number'] for r in records), config.separator)
    evidence, local_numbers = defaultdict(list), defaultdict(list)
    number_counts = Counter(r['number'] for r in records if isinstance(r['number'], str))
    dated_counts = Counter((r['number'], r['date'][:10]) for r in records
                           if isinstance(r['number'], str) and isinstance(r['date'], str))
    for filename, folder in entries:
        number, conflict = guard.resolve(filename, config.numbers.get(kind, {}).get(filename))
        day = pdf_calendar_date(filename)
        if number and day and not conflict:
            evidence[number, day].append((filename, folder))
            if folder is None:
                local_numbers[number].append((filename, folder))
    duplicate_codes = {'DUPLICATE_NUMBER', 'DUPLICATE_FOLDER_NUMBER',
                       'DUPLICATE_EXACT_DATE_NUMBER'}
    invalid = {(loc.get('sheet'), loc.get('row')) for issue in registry['issues']
               if issue['severity'] == 'error' and issue['code'] not in duplicate_codes
               for loc in issue.get('locations') or [issue]}
    decisions, chosen_branches, learned, log = {}, {}, {}, []
    for record in records:
        if (not record.get('id_key')
                or (record['sheet'], record['row']) in invalid
                or not all(isinstance(record.get(k), str) and record[k]
                           for k in ('office', 'contractor', 'number', 'date', 'month'))):
            continue
        proposal, error = rules.propose(record)
        replacing = False
        if proposal:
            if not _missing_parent(index, root, proposal, record['month']):
                continue
            replacing = True
        elif error not in MISSING_RULES:
            continue
        # A known layout restricted to explicit months is still a known routing policy.
        if not replacing and any(layout['office'] == rules.offices.get(record['office'])
               and layout['contractor'] == rules.contractors.get(record['contractor'])
               for layout in rules.layouts):
            continue
        date_key = record['number'], record['date'][:10]
        names = evidence[date_key]
        can_ask = dated_counts[date_key] == 1
        if not names and number_counts[record['number']] == 1:
            # Third-level upload candidates may still resolve the Excel route. The
            # date discrepancy is separately confirmed before any working plan.
            names = local_numbers[record['number']]
            can_ask = True
        if len(names) != 1:
            continue
        filename, observed_folder = names[0]
        key = _key(record, filename)
        if record['url_class'] != 'EMPTY' and key not in saved:
            continue
        if key not in decisions:
            allowed = [b for b in branches if _compatible(record, filename, b, rules)]
            expected_office = rules.offices.get(record['office'], record['office'])
            expected_company = rules.contractors.get(record['contractor'], record['contractor'])
            company_keys = {_company(expected_company), _company(record['contractor'])}
            exact = [b for b in allowed if b[0].id != b[1].id
                     and _office(b[0].name) == _office(expected_office)
                     and _company(b[1].name) in company_keys]
            exact = list({b[2].id: b for b in exact}.values())
            related = [b for b in allowed if (
                _office(b[0].name) == _office(expected_office)
                and (families(record['contractor']) & families(b[1].name)
                     or _company_base(expected_company) == _company_base(b[1].name)
                     or observed_folder in index.children[b[2].id]))]
            if record['office'] not in rules.offices:
                related.extend(b for b in allowed if b not in related
                               and b[0].id != b[1].id and _company(b[1].name) in company_keys)
            if not exact:
                related.extend(b for b in allowed if b not in related and b[0].id == b[1].id
                               and _office(b[0].name) == _office(expected_office)
                               and (observed_folder is None
                                    or observed_folder in index.children[b[2].id]))
            # A matching general folder and a more specific branch require a decision
            # if the file carries a designation beyond the Excel contractor.
            filename_scope = set(words(_pattern(filename, record['number']))) & DESIGNATIONS
            excel_scope = set(words(record['contractor'])) & DESIGNATIONS
            ambiguous_scope = any(
                b not in exact and filename_scope & set(words(_company_context(b)))
                for b in related) and bool(filename_scope - excel_scope)
            previous = saved.get(key)
            # The previously approved exclusive HED OVN/NK branch may clarify an
            # unqualified Excel contractor when the office and filename agree.
            confirmed = []
            for branch in related:
                if _office(branch[0].name) != _office(expected_office):
                    continue
                scope = _scope_for(record, filename, branch)
                if scope not in {('овн',), ('нк',)}:
                    continue
                scoped = {**record, 'proposed_folder': {'discovered_route': {
                    'scope': scope, 'mode': 'operator'}}}
                parent = required_parent(root, scoped)
                if parent and parent == branch[2].id and _verified(index, root, branch):
                    confirmed.append(branch)
            confirmed = list({b[2].id: b for b in confirmed}.values())
            reused = [b for b in allowed if previous and b[3]['ids'] == previous['ids']
                      and b[3]['names'] == previous['names']]
            # A deeper branch can expose several contractor ancestors. Prefer
            # matching the actual Excel company, then require a unique parent.
            reused = list({b[2].id: b for b in sorted(
                reused, key=lambda b: _company(b[1].name) in company_keys)}.values())
            selected, mode = None, 'unresolved'
            if (len(reused) == 1 and _verified(index, root, reused[0])
                    and (previous['mode'] == 'operator'
                         or not replacing and exact == reused and not ambiguous_scope
                         and not _scope_for(record, filename, reused[0]))):
                selected, mode = reused[0], 'remembered'
            elif len(confirmed) == 1 and not previous and not replacing:
                selected, mode = confirmed[0], 'operator'
            elif (len(exact) == 1 and not previous and not replacing and not ambiguous_scope
                  and _standard_branch(exact[0])
                  and not _scope_for(record, filename, exact[0])
                  and _verified(index, root, exact[0])):
                selected, mode = exact[0], 'automatic'
            else:
                candidates = sorted({b[2].id: b for b in [*related, *exact]}.values(),
                                    key=lambda b: b[3]['names'])
                if record['url_class'] == 'EMPTY' and can_ask:
                    manual = []
                    if (record['contractor'] not in rules.contractors
                            and not families(record['contractor']) and observed_folder is None):
                        manual = [b for b in allowed if
                                  _office(b[0].name) == _office(expected_office)]
                    selected = _choose(record, filename, candidates, ask, index=index, root=root,
                                       manual=[b for b in manual
                                               if b[2].id not in {c[2].id for c in candidates}])
                if selected:
                    mode = 'operator'
            entry = None
            if selected:
                entry = {**selected[3], 'mode': previous['mode'] if mode == 'remembered' else mode}
                saved[key] = entry
                chosen_branches[key] = selected
            decisions[key] = entry
            log.append({'office': record['office'], 'contractor': record['contractor'],
                        'filename': filename, 'mode': mode, 'route': entry})
        if (entry := decisions[key]) is not None:
            # Fill must use the observed PDF in the selected branch. A remote document
            # under a different branch is never an implicit route approval.
            if observed_folder is not None:
                target = index.child(entry['ids'][-1], '{month:' + record['month'] + '}')
                if target.folder_id != observed_folder:
                    continue
            learned[rules.record_key(record)] = {'root_id': rules.root_id,
                'components': [*entry['names'], '{month:' + record['month'] + '}'],
                'verified_in_sarex': False, 'discovered_route': {
                    'pattern': _pattern(filename, record['number']),
                    'parent_id': entry['ids'][-1], 'mode': entry['mode'],
                    'scope': _scope_for(record, filename, chosen_branches[key]),
                    'replaces_missing_parent': replacing}}
    return replace(config, routes={**config.routes, kind: replace(rules, discovered=learned)}), log


def prepare(config, registry, index, entries, store, ask):
    if not completed_tree(index):
        return config, []
    rules = config.routes[registry['registry_type']]
    root = int(rules.root_id)
    candidates = (record for record in registry['records'] if record.get('url_class') == 'EMPTY')
    for record in candidates:
        proposal, error = rules.propose(record)
        if error in MISSING_RULES or (proposal and _missing_parent(
                index, root, proposal, record['month'])):
            break
    else:
        return config, []
    try:
        with store.locked() as saved:
            result, log = discover(config, registry, index, entries, saved, ask)
    except (OSError, ValidationError, subprocess.SubprocessError):
        print('Локальный словарь маршрутов недоступен. Используются согласованные правила.')
        return config, []
    return result, log
