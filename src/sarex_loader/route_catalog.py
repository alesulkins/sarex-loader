"""Read-only folder inventory and local route decisions shared with the loader."""

import hashlib
import json
import tomllib
from dataclasses import dataclass
from importlib.resources import files
from pathlib import Path

from sarex_loader import interaction
from sarex_loader.audit import audit_preview_registry
from sarex_loader.folder_resolver import FolderRules, calendar_folder, tree_component
from sarex_loader.preview_tree_cache import PreviewTreeCache, describe_snapshot
from sarex_loader.profile_auth import use_settings
from sarex_loader.profile_workflow import profile_config
from sarex_loader.recursive_gateway import PROFILE_ROOTS
from sarex_loader.route_discovery import (
    RouteOptions,
    RouteStore,
    _branches,
    pair_key,
    route_options,
)
from sarex_loader.safety import ValidationError
from sarex_loader.tree_source import parse_tree_source, read_tree


def _account(settings):
    return hashlib.sha256(settings.username.encode('utf-8')).hexdigest()


def _defaults(profile):
    data = tomllib.loads(files('sarex_loader').joinpath('profile-routes.toml').read_text('utf-8'))
    root = PROFILE_ROOTS[profile][0]
    entry, = [r for r in data['registries'] if r['inspection_type'] == profile
              and r['root_id'] == str(root)]
    rules = FolderRules(entry['root_id'], entry['office_folders'], entry['contractor_folders'],
                        entry.get('inspection_folder'), layouts=entry['folder_routes'])
    source = parse_tree_source({**data['tree'], 'root_ids': [root], 'traversal': 'recursive',
                                'max_folders': 2000}, Path.home())
    layouts = {(r['office'], r['contractor']) for r in rules.layouts}
    pairs = {(o, c) for o, folder in rules.offices.items()
             for c, name in rules.contractors.items() if (folder, name) in layouts}
    return rules, source, pairs


def _folders(index, root):
    """Ignore files, month folders and their contents, including historic day folders."""
    result = {}
    if index is not None:
        for folder in index.documents.values():
            if folder.id == root or not folder.is_folder:
                continue
            ids = folder.path_ids[folder.path_ids.index(root) + 1:]
            names = tuple(index.documents[i].name for i in ids)
            if not any(calendar_folder(n) for n in names):
                result[folder.id] = (ids, names)
    return result


def _progress(done, pending, objects):
    interaction.progress(f'Чтение папок Sarex · проверено {done} · в очереди {pending}',
                         safe_point=True)


def open_catalog(task, settings):
    profile = task['profile']
    root = PROFILE_ROOTS[profile][0]
    protected = []
    if task.get('excel'):
        config = profile_config(profile, task['excel'], f'https://lk.sarex.io/documentations/{root}')
        protected.append(config.registries[0].excel)
        registry = audit_preview_registry(config.registries[0], task['sheet'])
        if registry['status'] == 'REJECTED':
            raise ValidationError('Проверьте заголовки и лист реестра Excel.')
        rules, source = config.routes[profile], config.tree
        pairs = {(r['office'], r['contractor']) for r in registry['records']
                 if tree_component(r.get('office')) and tree_component(r.get('contractor'))}
    else:
        rules, source, pairs = _defaults(profile)
    account = _account(settings)
    cache = PreviewTreeCache(source, profile, account, protected)
    store = RouteStore(profile, source, account, protected)
    interaction.progress('Чтение локального снимка', safe_point=True)
    try:
        index = cache.load()
    except ValidationError:
        if not task.get('refresh'):
            raise
        index = None
    previous = None
    if task.get('refresh'):
        if index is not None:
            previous = _folders(index, root)
        with use_settings(settings):
            index = read_tree(source, set(), allow_browser=True, progress=_progress)
        interaction.progress('Проверка снимка', safe_point=True)
        if not cache.store(index):
            raise ValidationError('Не удалось подтвердить полный свежий снимок. '
                                  'Повторите обновление дерева.')
    if index is None:
        raise ValidationError('Снимка ещё нет. Нажмите «Обновить дерево» в разделе «Маршруты».')
    return RouteCatalog(rules, index, pairs, store, cache, previous)


@dataclass
class RouteRow:
    key: str
    office: str
    contractor: str
    pattern: str
    status: str
    names: tuple
    identifier: int | None
    options: RouteOptions
    saved: bool


class RouteCatalog:
    def __init__(self, rules, index, pairs, store, cache, previous):
        self.rules = rules
        self.index = index
        self.store = store
        self.cache = cache
        self.stamp = self._stamp()
        self.snapshot = describe_snapshot(index.preview_cache_info)
        self.root = int(rules.root_id)
        self.branches = _branches(index, self.root)
        self.folders = _folders(index, self.root)
        self.changes = {}
        if previous is not None:
            for i, (ids, names) in self.folders.items():
                if i not in previous:
                    self.changes[i] = 'Новая папка'
                elif previous[i][0] != ids:
                    self.changes[i] = 'Перемещена'
                elif previous[i][1] != names:
                    self.changes[i] = 'Переименована'
        with store.locked() as saved:
            self.saved = dict(saved)
        self.keys = {pair_key(o, c) for o, c in pairs}
        self.rows = {}
        for key in sorted(self.keys | self.saved.keys()):
            interaction.progress('Сопоставление папок с маршрутами', safe_point=True)
            self.rows[key] = self.row(key)

    def row(self, key):
        office, contractor, pattern = json.loads(key)
        if not tree_component(office) or not tree_component(contractor):
            raise ValidationError('Укажите офис и подрядчика точно как в Excel.')
        # Only the ordinary branch is editable. Dated exceptions retain priority.
        record = dict(office=office, contractor=contractor)
        options = route_options(self.index, self.rules, self.branches, record,
                                '' if pattern == '*' else pattern)
        entry = self.saved.get(key)
        identifier = options.current
        if entry:
            identifier = entry['ids'][-1]
            status = ('Подтверждён' if entry['mode'] == 'operator' else 'Автоматически')
            if not options.remembers(entry):
                status = 'Проверить заново'
                if (identifier not in self.folders
                        or tuple(entry['names']) != self.folders[identifier][1]
                        or tuple(entry['ids'][1:]) != self.folders[identifier][0]):
                    identifier = None
        elif options.fixed:
            status = 'Особое правило'
        elif len(options.choices) > 1:
            status = 'Нужен выбор'
        elif identifier:
            status = 'По правилам'
        elif options.choices:
            identifier, = options.choices
            status = 'Найден вариант'
        else:
            status = 'Нет маршрута'
        names = self.folders[identifier][1] if identifier in self.folders else ()
        return RouteRow(key, office, contractor, pattern, status, names,
                        identifier, options, entry is not None)

    def _stamp(self):
        info = self.cache.path.stat()
        return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns

    def update(self, row, identifier, settings):
        """Compare and swap. No remote resource changes, even on deletion."""
        if _account(settings) != self.store.scope['principal_sha256']:
            raise ValidationError('Учётная запись изменилась. Откройте маршруты заново.')
        if identifier is not None and self._stamp() != self.stamp:
            raise ValidationError('Снимок обновлён или устарел. Откройте свежий список.')
        current = self.row(row.key)
        if current.options != row.options or current.saved != row.saved:
            raise ValidationError('Маршрут изменился. Откройте список заново.')
        if identifier is not None:
            options = current.options
            branch = options.get(identifier)
            if options.fixed or not branch:
                raise ValidationError('Папка не подходит этому маршруту.')
            entry = {**branch[3], 'mode': 'operator', 'choices': options.fingerprint()}
        with self.store.locked() as saved:
            if saved != self.saved:
                raise ValidationError('Словарь изменился. Откройте список заново.')
            if identifier is None:
                saved.pop(row.key, None)
            else:
                saved[row.key] = entry
        self.saved = dict(saved)
        if identifier is None and row.key not in self.keys:
            self.rows.pop(row.key, None)
        else:
            self.rows[row.key] = self.row(row.key)
