"""POSIX descriptor-based access; do not follow links in any path component."""

import os
import stat
from contextlib import ExitStack, contextmanager
from pathlib import Path

from sarex_loader.config import local_path
from sarex_loader.safety import ValidationError


@contextmanager
def directory_fd(path: Path):
    if not hasattr(os, "O_NOFOLLOW") or os.open not in os.supports_dir_fd:
        raise ValidationError("Безопасный доступ через dir_fd недоступен на этой ОС.")
    path = local_path(path).absolute()
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    fd = os.open(path.anchor, flags)
    try:
        for part in path.parts[1:]:
            child = os.open(part, flags, dir_fd=fd)
            os.close(fd)
            fd = child
        yield fd
    finally:
        os.close(fd)


def _file_identity(info: os.stat_result) -> tuple[int, ...]:
    return (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns)


def read_snapshot(path: Path, limit: int) -> bytes:
    """Read bounded bytes from a regular file and detect concurrent modification."""
    try:
        if os.name == 'nt':
            from sarex_loader.windows_files import read_snapshot as windows_read

            return windows_read(path, limit)
        with directory_fd(path.parent) as parent:
            fd = os.open(path.name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=parent)
            with os.fdopen(fd, "rb") as stream:
                before = os.fstat(stream.fileno())
                if not stat.S_ISREG(before.st_mode) or before.st_size > limit:
                    raise ValidationError("Вход не является обычным файлом в пределах лимита.")
                data = stream.read(limit + 1)
                after = os.fstat(stream.fileno())
                if len(data) > limit or _file_identity(before) != _file_identity(after):
                    raise ValidationError("Вход превышает лимит или изменился при чтении.")
                return data
    except OSError:
        raise ValidationError("Не удалось безопасно прочитать локальный файл.") from None


@contextmanager
def pinned_directory(path):
    """Hold the directory/ancestors against replacement on the native platform."""
    if os.name == 'nt':
        from sarex_loader.windows_files import locked_directory

        with locked_directory(path) as pinned:
            yield pinned
    else:
        with directory_fd(path) as fd:
            yield fd


def write_new_file(path: Path, payload: bytes):
    """Publish a new, private file in the pinned directory, without replacing anything."""
    with pinned_directory(path.parent) as parent:
        if isinstance(parent, Path):
            from sarex_loader.windows_files import _handle

            fd = _handle(parent / path.name, create=True)
        else:
            fd = os.open(path.name, os.O_CREAT | os.O_EXCL | os.O_WRONLY | os.O_NOFOLLOW,
                         0o600, dir_fd=parent)
        with os.fdopen(fd, 'wb') as stream:
            stream.write(payload)
            stream.flush()
            os.fsync(stream.fileno())
        if not isinstance(parent, Path):
            os.fsync(parent)


def directory_stat(pinned):
    return pinned.stat() if isinstance(pinned, Path) else os.fstat(pinned)


def child_stat(pinned, name):
    return (os.stat(pinned / name, follow_symlinks=False) if isinstance(pinned, Path)
            else os.stat(name, dir_fd=pinned, follow_symlinks=False))


class SnapshotGuard:
    """Verify expected bytes once and pin the source through repeated read checks."""

    def __init__(self, path):
        self.path = path
        self._stack = ExitStack()
        self._stream = None

    def open(self, expected, limit):
        self.close()
        try:
            self._parent = self._stack.enter_context(pinned_directory(self.path.parent))
            if os.name == 'nt':
                from sarex_loader.windows_files import _handle

                fd = _handle(self.path)
            else:
                fd = os.open(self.path.name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK,
                             dir_fd=self._parent)
            self._stream = self._stack.enter_context(os.fdopen(fd, 'rb'))
            info = os.fstat(self._stream.fileno())
            if not stat.S_ISREG(info.st_mode) or info.st_size > limit:
                raise ValidationError('Недопустимый исходный файл.')
            self._descriptor = _file_identity(info)
            self._identity = self._descriptor
            if os.name == 'nt':
                self._identity = (*self._descriptor[:-1],
                                  getattr(info, 'st_birthtime_ns', info.st_ctime_ns))
            if self._stream.read(limit + 1) != expected:
                raise ValidationError('Исходный файл изменился после проверки.')
            self.verify()
        except OSError:
            self.close()
            raise ValidationError('Исходный файл недоступен или изменился.') from None
        except BaseException:
            self.close()
            raise

    def verify(self):
        try:
            # On POSIX, the pinned descriptor may outlive a renamed parent. Check
            # the current path as well, including every ancestor without links.
            if (self._stream is None
                    or _file_identity(os.fstat(self._stream.fileno())) != self._descriptor
                    or _file_identity(child_stat(self._parent, self.path.name)) != self._identity):
                raise ValidationError('Исходный файл изменился после проверки.')
            if os.name != 'nt':
                with directory_fd(self.path.parent) as current:
                    if _file_identity(child_stat(current, self.path.name)) != self._identity:
                        raise ValidationError('Исходный файл изменился после проверки.')
        except OSError:
            raise ValidationError('Исходный файл недоступен или изменился.') from None

    def close(self):
        self._stack.close()
        self._stream = None
