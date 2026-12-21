"""One bounded, compressed metadata snapshot per profile, for inspection only."""

import hashlib
import io
import json
import os
import re
import stat
import time
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path
from uuid import uuid4
from zipfile import ZIP_DEFLATED, BadZipFile, ZipFile
from zlib import error as ZlibError

from sarex_loader.api_models import ApiError
from sarex_loader.config import checked_path
from sarex_loader.file_safety import directory_fd, pinned_directory, read_snapshot
from sarex_loader.folder_resolver import FolderResolver
from sarex_loader.process_lock import lock_file
from sarex_loader.recursive_gateway import PROFILE_ROOTS
from sarex_loader.safety import ValidationError
from sarex_loader.tree_acceptance import completed_tree, operational_tree
from sarex_loader.tree_source import (
    load_tree_payloads,
    observation_time,
    snapshot_payloads,
    tree_snapshot,
)

MAX_BYTES = 128 * 1024**2
MANIFEST_LIMIT = 65536
SNAPSHOT_NAME = re.compile(r'tree-snapshot(?:-[0-9]{3})?\.json')
INVALIDATED = b'SAREX-CACHE-INVALIDATED\n'


def describe_snapshot(info):
    def local(value):
        return observation_time(value).astimezone().strftime('%d.%m.%Y %H:%M:%S %Z')

    mode = 'Из локального кэша' if info['used'] else 'Обновлён в этом запуске'
    return (f"{mode}. Снимок дерева от {local(info['finished_at'])} "
            f"(начало обхода: {local(info['started_at'])}).")


class PreviewTreeCache:
    def __init__(self, source, profile, principal, protected):
        root, self.root_name = PROFILE_ROOTS[profile]
        if source.root_ids != (root,) or source.source != 'gateway':
            raise ValidationError('Кэш не соответствует профилю Sarex.')
        self.source = source
        self.header = {'version': 1, 'profile': profile, 'root_id': root,
                       'disk_id': source.disk_id, 'principal_sha256': principal}
        self.path = Path.home() / '.sarex-loader-tree-cache' / (profile + '.zip')
        folder = self.path.parent
        if any(folder.is_relative_to(p) or p.is_relative_to(folder) for p in protected):
            raise ValidationError('Каталог кэша пересекается с входными файлами или отчётом.')

    def _directory(self, *, create=False):
        folder = self.path.parent
        if create:
            checked_path(folder.parent, directory=True)
            try:
                folder.mkdir(mode=0o700)
            except FileExistsError:
                pass
        checked_path(folder, directory=True)
        if os.name != 'nt':
            mode = folder.lstat()
            if mode.st_uid != os.getuid() or stat.S_IMODE(mode.st_mode) & 0o077:
                raise ValidationError('Каталог кэша принадлежит другому пользователю '
                                      'или доступен другим пользователям.')
        elif create:
            from sarex_loader.user_settings import _windows_private_folder

            _windows_private_folder(folder)
        return folder

    def load(self):
        if not self.path.exists() and not self.path.is_symlink():
            return None
        self._directory()
        try:
            raw = read_snapshot(self.path, MAX_BYTES + MANIFEST_LIMIT)
            if not raw or raw.startswith(INVALIDATED):
                # The working uploader invalidated the previous observation.
                return None
            with ZipFile(io.BytesIO(raw)) as archive:
                infos = archive.infolist()
                entries = {item.filename: item for item in infos}
                if (len(entries) != len(infos) or not 2 <= len(entries) <= 257
                        or entries['manifest.json'].file_size > MANIFEST_LIMIT
                        or sum(e.file_size for e in infos) > MAX_BYTES + MANIFEST_LIMIT):
                    raise ValueError
                manifest = json.loads(archive.read('manifest.json'))
                hashes = manifest['sha256']
                if (manifest['scope'] != self.header or not isinstance(hashes, dict)
                        or set(hashes) != entries.keys() - {'manifest.json'}
                        or any(not SNAPSHOT_NAME.fullmatch(name)
                               or entries[name].file_size > self.source.max_response_bytes
                               for name in hashes)):
                    raise ValueError
                index = FolderResolver()
                load_tree_payloads(self.source, index, (
                    (archive.read(name), digest) for name, digest in hashes.items()))
            root = self.header['root_id']
            if (not completed_tree(index) or index.observation['root_ids'] != [root]
                    or index.documents[root].name != self.root_name):
                raise ValueError
        except (ApiError, BadZipFile, EOFError, KeyError, OSError, RuntimeError, TypeError,
                ValueError, ZlibError):
            raise ValidationError(
                'Снимок повреждён или относится к другой учётной записи.') from None
        index.cached_preview_only = True
        index.preview_cache_info = self.info(index, used=True)
        return index

    def invalidate(self):
        """Atomically discard the saved observation before a possible server effect."""
        with self._locked():
            if self.path.exists() or self.path.is_symlink():
                checked_path(self.path, directory=False)
            self._replace(INVALIDATED + datetime.now(UTC).isoformat().encode('ascii'))

    @contextmanager
    def _locked(self):
        directory = self._directory(create=True)
        name = self.path.with_suffix('.lock').name
        with pinned_directory(directory) as pinned:
            lock = directory / name
            if lock.exists() or lock.is_symlink():
                checked_path(lock, directory=False)
            parent = None if isinstance(pinned, Path) else pinned
            fd = os.open(lock if parent is None else name,
                         os.O_CREAT | os.O_RDWR | getattr(os, 'O_NOFOLLOW', 0),
                         0o600, dir_fd=parent)
            try:
                info = os.fstat(fd)
                if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                    raise ValidationError('Небезопасный файл блокировки кэша.')
                deadline = time.monotonic() + 5
                while True:
                    try:
                        lock_file(fd)
                        break
                    except OSError:
                        if time.monotonic() >= deadline:
                            raise
                        time.sleep(0.05)
                yield
            finally:
                os.close(fd)

    def _latest_observation(self):
        if not self.path.exists():
            return None
        try:
            raw = read_snapshot(self.path, MAX_BYTES + MANIFEST_LIMIT)
            if raw.startswith(INVALIDATED):
                return observation_time(raw[len(INVALIDATED):].decode('ascii'))
            with ZipFile(io.BytesIO(raw)) as archive:
                if archive.getinfo('manifest.json').file_size > MANIFEST_LIMIT:
                    return None
                manifest = json.loads(archive.read('manifest.json'))
                if manifest['scope'] == self.header and 'started_at' in manifest:
                    return observation_time(manifest['started_at'])
        except (BadZipFile, EOFError, KeyError, TypeError, ValueError, OSError, RuntimeError,
                ValidationError, ZlibError):
            return None

    def store(self, index):
        root = self.header['root_id']
        if (not operational_tree(index) or index.observation['root_ids'] != [root]
                or index.documents[root].name != self.root_name):
            return False
        payloads = snapshot_payloads(tree_snapshot(self.source, index),
                                     self.source.max_response_bytes)
        started = index.observation['started_at']
        manifest = {'scope': self.header, 'started_at': started, 'sha256': {
            name: hashlib.sha256(raw).hexdigest() for name, raw in payloads.items()}}
        data = io.BytesIO()
        with ZipFile(data, 'w', compression=ZIP_DEFLATED) as archive:
            archive.writestr('manifest.json', json.dumps(manifest, sort_keys=True))
            for name, raw in payloads.items():
                archive.writestr(name, raw)
        with self._locked():
            latest = self._latest_observation()
            if latest is not None and observation_time(started) < latest:
                # Another run invalidated or refreshed the cache while we were reading.
                return False
            self._replace(data.getbuffer())
        index.preview_cache_info = self.info(index, used=False)
        return True

    def info(self, index, *, used):
        return {'used': used, 'path': str(self.path),
                'started_at': index.observation['started_at'],
                'finished_at': index.observation['finished_at']}

    def _replace(self, raw):
        directory = self._directory(create=True)
        temp = '.snapshot-' + uuid4().hex + '.tmp'
        if os.name == 'nt':
            from sarex_loader.windows_files import _handle, locked_directory

            with locked_directory(directory):
                self._write_then_replace(
                    _handle(directory / temp, create=True), raw, directory / temp, self.path)
        else:
            with directory_fd(directory) as parent:
                fd = os.open(temp, os.O_CREAT | os.O_EXCL | os.O_WRONLY | os.O_NOFOLLOW,
                             0o600, dir_fd=parent)
                self._write_then_replace(fd, raw, temp, self.path.name, parent)
                os.fsync(parent)

    @staticmethod
    def _write_then_replace(fd, raw, temp, target, parent=None):
        replaced = False
        try:
            with os.fdopen(fd, 'wb') as stream:
                stream.write(raw)
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temp, target, src_dir_fd=parent, dst_dir_fd=parent)
            replaced = True
        finally:
            if not replaced:
                os.unlink(temp, dir_fd=parent)
