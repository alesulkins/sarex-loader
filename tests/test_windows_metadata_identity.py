"""Windows DirEntry zeros must never turn unrelated PDFs into hard-link duplicates."""
import os
from contextlib import nullcontext

from sarex_loader import windows_files


def test_scanner_uses_fresh_stat_not_direntry_cache(tmp_path, monkeypatch):
    names = ['2026-01-02-тест-001.pdf', '2026-01-02-тест-999.pdf']
    for name in names:
        (tmp_path / name).write_bytes(b'synthetic')
    real_scandir = os.scandir

    class Entry:
        def __init__(self, item):
            self.name, self.path = item.name, item.path

        def stat(self, **kwargs):
            raise AssertionError('Windows DirEntry stat cannot identify files')

    class Entries:
        def __enter__(self):
            with real_scandir(tmp_path) as entries:
                return iter([Entry(entry) for entry in entries])

        def __exit__(self, *args):
            pass

    monkeypatch.setattr(windows_files, 'locked_directory', lambda _: nullcontext())
    monkeypatch.setattr(windows_files.os, 'scandir', lambda _: Entries())
    entries = list(windows_files.scan_metadata(tmp_path, 100, 1024))
    assert all(entry['reason'] is None for entry in entries)
    assert len({tuple(entry['identity'][:2]) for entry in entries}) == 2


def test_real_hardlinks_keep_same_identity(tmp_path, monkeypatch):
    source = tmp_path / '2026-01-02-тест-001.pdf'
    source.write_bytes(b'synthetic')
    os.link(source, tmp_path / '2026-01-02-тест-002.pdf')
    monkeypatch.setattr(windows_files, 'locked_directory', lambda _: nullcontext())
    entries = list(windows_files.scan_metadata(tmp_path, 100, 1024))
    assert all(entry['reason'] is None for entry in entries)
    assert len({tuple(entry['identity'][:2]) for entry in entries}) == 1


def test_cloud_placeholder_cannot_be_submitted_even_when_tag_is_valid(tmp_path, monkeypatch):
    from types import SimpleNamespace

    from sarex_loader.pdf_scan import _windows_scan

    path = tmp_path / '2026-01-02-тест-001.pdf'
    path.write_bytes(b'placeholder')
    actual_stat = os.stat
    local = actual_stat(path)
    monkeypatch.setattr(windows_files, 'locked_directory', lambda _: nullcontext())

    def metadata(name, **kwargs):
        if str(name) != str(path):
            return actual_stat(name, **kwargs)
        return SimpleNamespace(
            st_mode=local.st_mode, st_ino=local.st_ino, st_size=local.st_size,
            st_mtime_ns=local.st_mtime_ns, st_ctime_ns=local.st_ctime_ns,
            st_dev=local.st_dev, st_reparse_tag=0x9000001A,
            st_file_attributes=windows_files.REPARSE | _attributes)

    monkeypatch.setattr(windows_files.os, 'stat', metadata)
    for _attributes in (windows_files.OFFLINE, 0x40000, 0x400000):
        item, = _windows_scan(tmp_path, 1, 4096, 4096)
        assert item['reason'] == 'CLOUD_PLACEHOLDER' and not item['sha256']
    _attributes = 0
    item, = windows_files.scan_metadata(tmp_path, 1, 4096)
    assert item['reason'] is None and item['identity'][1] == local.st_ino
