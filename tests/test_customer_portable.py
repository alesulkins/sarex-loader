"""Native file handling + real customer 99-Test orchestration, fake HTTPS only."""
import json
from contextlib import contextmanager

import pytest

from sarex_loader import customer_test as flow
from sarex_loader import customer_test_scope as scope
from sarex_loader.api_transport import BearerToken
from sarex_loader.folder_resolver import FolderResolver
from sarex_loader.tree_source import add_response
from sarex_loader.user_settings import UserSettings
from tests.test_api_client import forbid_network as forbid_network
from tests.test_https_transport import https_mock as https_mock
from tests.test_https_transport import wire


@pytest.mark.parametrize("old_october", [False, True])
def test_customer_prepare_send_get_excel_and_repeat(tmp_path, monkeypatch, https_mock, capsys,
                                                   old_october):
    from zipfile import ZipFile

    from sarex_loader.cli import main

    monkeypatch.setattr(scope, 'state_path', lambda: tmp_path / 'тестовый PDF')
    path = scope.TARGET_PATHS[7915046]
    names = ('root', 'project', '99-Тест', '2026-10-Тест ПО (Автоматизация)',
             'ТЕСТ ЗАГРУЗКИ', '1-ОФ', 'РТ-Инжиниринг', 'Инспекции', '2026-10')
    nodes = [{'id': i, 'name': name, 'path': '.'.join(map(str, path[:n+1])), 'is_folder': True}
             for n, (i, name) in enumerate(zip(path, names, strict=True))]
    nodes.append({'id': 7915045, 'name': '2026-09', 'is_folder': True,
                  'path': '.'.join(map(str, scope.TARGET_PATHS[7915045]))})
    tree = FolderResolver()
    add_response(tree, json.dumps({'documents': nodes}).encode(), 1024**2)
    monkeypatch.setattr(flow, 'read_targets', lambda _: (tree, {}))
    monkeypatch.setattr(flow, 'require_settings', lambda: UserSettings('fake', 'fake'))
    @contextmanager
    def login():
        yield lambda: BearerToken('SYNTHETIC-TOKEN')
    monkeypatch.setattr(flow, 'gateway_login', login)

    def replies(i, repeat=False):
        target = nodes[-2+i]
        doc = {'id': 9000002+i, 'name': scope.manifest(target['id'])['item']['filename'],
               'is_folder': False,
               'type': 'pdf', 'path': target['path'] + '.' + str(9000002+i), 'bundles': None,
               'disk_id': scope.TEST_DISK_ID}
        prefix = [wire(target), wire(nodes[2])]
        if repeat:
            return [*prefix, wire(doc)]
        bundle = f'test-bundle-{i}'
        return [*prefix, wire({'types': [{'name': 'pdf', 'fields': [
            {'key': 'pdf', 'file': True, 'can_be_uploaded_by_user': True}]}]}),
            wire({'id': bundle, 'document_id': None, 'upload_status': 'created'}),
            wire(body=b''), wire({'id': bundle, 'upload_status': 'uploaded'}),
            wire(doc), wire(doc)]

    if old_october:
        # Simulate the former single-PDF workflow through the same HTTPS mock.
        from sarex_loader.upload_workflow import _execute_batch

        previous = flow.prepare(tree)
        assert not scope.directory(7915045).exists()
        config = flow.config_for(tmp_path / 'old-result', 7915046)
        report = flow.build_plan(config, check_existing_documents=False)
        https_mock.responses = replies(0)
        with flow.Journal(scope.journal_path(), [config.input_root]) as journal, login() as token:
            old = _execute_batch(config, {'max_documents': 1}, report,
                                 previous['context']['operations'], journal, False, False,
                                 token, customer_test=True)
            assert old['uploaded'] == 1 and not old['errors']
        assert not https_mock.responses
        https_mock.sockets.clear()
    preview = flow.run()
    if old_october:
        assert scope.manifest() == previous
    assert preview['dry_run'] and not https_mock.sockets
    capsys.readouterr()

    def approve(_):
        terminal = capsys.readouterr().out
        assert 'https://lk.sarex.io/documentations/2093037' in terminal
        assert 'https://lk.sarex.io/documentations/7915046' in terminal
        assert 'https://lk.sarex.io/documentations/7915045' in terminal
        assert 'parent_id=7915043' in terminal and ' → '.join(names) in terminal
        return 'да'

    https_mock.responses = replies(0, old_october) + replies(1)
    result = flow.run(expected_plan=preview['plan_sha256'], ask=approve)
    assert result['uploaded'] == (1 if old_october else 2) and not result['errors']
    assert result['already_confirmed'] == int(old_october)
    assert 'https://lk.sarex.io/documentations/9000002' in capsys.readouterr().out
    before = sum(bytes(s.sent).startswith(b'POST ') for s in https_mock.sockets)
    assert before == (4 if old_october else 8)
    https_mock.responses = replies(0, True) + replies(1, True)
    repeated = flow.run(expected_plan=preview['plan_sha256'], ask=lambda _: 'да')
    assert repeated['already_confirmed'] == 2 and repeated['uploaded'] == 0
    assert sum(bytes(s.sent).startswith(b'POST ') for s in https_mock.sockets) == before
    counts = []
    for report in scope.state_path().glob('result-*/result.json'):
        assert main(['-diagnostics', str(report)]) == 0
        with ZipFile(next(report.parent.glob('диагностика-*.zip'))) as archive:
            data = json.loads(archive.read('diagnostics.json'))
            counts.append((data.get('uploaded', 0), data.get('already_confirmed', 0)))
            assert 'folder_path' not in data and 'filename' not in data
    assert sorted(counts) == [(0, 0), (0, 2), (1, 1) if old_october else (2, 0)]
    from openpyxl import load_workbook

    outputs = list(scope.state_path().glob('result-*/registry.test.xlsx'))
    assert len(outputs) == 2
    for path in outputs:
        book = load_workbook(path, read_only=True)
        try:
            rows = list(book.active.values)[1:]
            assert [r[4] for r in rows] == [scope.manifest(f)['item']['number']
                                            for f in (7915046, 7915045)]
            assert [r[5] for r in rows] == [
                f'https://lk.sarex.io/documentations/{n}' for n in (9000002, 9000003)]
        finally:
            book.close()
    assert main(['-load', 'test', str(tmp_path)]) == 2
    assert sum(bytes(s.sent).startswith(b'POST ') for s in https_mock.sockets) == before


def test_report_archive_preserves_content_and_removes_source_after_sync(tmp_path):
    from zipfile import ZipFile

    from sarex_loader.run_results import pack_technical

    source = tmp_path / 'технические данные'
    source.mkdir()
    (source / 'данные.txt').write_text('проверка', encoding='utf-8')
    target = tmp_path / 'отчёт.zip'
    pack_technical(source, target)
    assert not source.exists()
    with ZipFile(target) as archive:
        assert archive.read('данные.txt').decode('utf-8') == 'проверка'


def test_report_archive_sync_failure_keeps_source(tmp_path, monkeypatch):
    from sarex_loader import run_results

    source = tmp_path / 'технические данные'
    source.mkdir()
    data = source / 'checkpoint.json'
    data.write_text('{}', encoding='utf-8')

    def fail_sync(fd):
        raise OSError('synthetic sync failure')

    monkeypatch.setattr(run_results.os, 'fsync', fail_sync)
    with pytest.raises(OSError, match='synthetic sync failure'):
        run_results.pack_technical(source, tmp_path / 'отчёт.zip')
    assert data.read_text(encoding='utf-8') == '{}'


@pytest.mark.parametrize('mode', ['preview', 'fill', 'load', 'interrupted'])
def test_local_report_actions(tmp_path, monkeypatch, mode, https_mock):
    from zipfile import ZipFile

    from sarex_loader import cli, customer_launcher, customer_start, report_commands

    def unexpected(*_):
        pytest.fail('A local action must not ask for credentials')

    monkeypatch.setattr(customer_launcher, 'require_settings', unexpected)
    paths = []
    monkeypatch.setattr(report_commands, '_open_directory', paths.append)
    root = tmp_path / 'отчет-2026-12-21-19-03-21-1'
    root.mkdir()
    summary = root / 'ИТОГИ.md'
    marker_text = 'private-input-123'
    header = ('# Итоги прерванной загрузки SK' if mode == 'interrupted'
              else f'# Итоги SK\n\nРежим: {mode}.\nСтатус запуска: Завершён')
    summary.write_text(header + '\n' + marker_text, encoding='utf-8')
    for name in ('account.toml', 'технические-данные.zip', 'журнал.txt', 'test.xlsx',
                 'test.pdf', 'СОСТОЯНИЕ.json'):
        (root / name).write_text(marker_text, encoding='utf-8')
    if mode != 'interrupted':
        table = 'recovery_results.csv' if mode == 'fill' else 'pdf_upload_preview.csv'
        (root / table).write_text('PDF;Код статуса;Код записи URL;Код причины;Запись URL\n'
                                  f'{marker_text};NOT_FOUND;;REGISTRY_NOT_FOUND;Не записан\n'
                                  f'{marker_text};{marker_text};{marker_text};{marker_text};\n',
                                  encoding='utf-8-sig')
    assert cli.main(['-open-report', str(summary)]) == 0
    assert paths == [root]
    monkeypatch.setattr('builtins.input', lambda _: str(root))
    assert customer_start.main([], ask=lambda _: '9') == 0
    assert cli.main(['-diagnostics', str(summary)]) == 0
    archives = list(root.glob('диагностика-*.zip'))
    assert len(archives) == 2 and not https_mock.sockets
    for archive in archives:
        with ZipFile(archive) as z:
            assert z.namelist() == ['diagnostics.json']
            payload = z.read('diagnostics.json')
            assert marker_text.encode() not in payload and str(tmp_path).encode() not in payload
        data = json.loads(payload)
        if mode == 'interrupted':
            assert data['status'] == 'INTERRUPTED' and not data['rows']['available']
        else:
            assert data['mode'] == mode
            assert data['rows']['statuses'] == {'NOT_FOUND': 1, 'OTHER': 1}
            assert data['rows']['url_results'] == {'NOT_WRITTEN': 1, 'OTHER': 1}
            assert data['rows']['reasons'] == {'REGISTRY_NOT_FOUND': 1, 'OTHER': 1}


def test_report_actions_require_valid_local_directory(tmp_path, monkeypatch):
    from sarex_loader import cli, report_commands

    def unexpected(*_):
        pytest.fail('Invalid report must not open')

    monkeypatch.setattr(report_commands, '_open_directory', unexpected)
    root = tmp_path / 'отчет-2026-12-21-19-03-21'
    root.mkdir()
    summary = root / 'ИТОГИ.md'
    summary.write_text('client-data', encoding='utf-8')
    assert cli.main(['-open-report', str(root)]) == 2
    assert cli.main(['-diagnostics', str(root)]) == 2
    summary.write_text('# Итоги VK', encoding='utf-8')
    assert cli.main(['-open-report', str(root / '..' / root.name)]) == 2
    assert cli.main(['-open-report', str(root / 'file.pdf')]) == 2
    assert cli.main(['-diagnostics', str(root), 'extra']) == 2
    assert not list(root.glob('*.zip'))


def test_report_rejects_symlink(tmp_path):
    import os

    from sarex_loader import cli

    if os.name == 'nt':
        return  # Non-admin machines can lack symlink privileges.
    root = tmp_path / 'отчет-2026-12-21-19-03-21'
    root.mkdir()
    (root / 'ИТОГИ.md').write_text('# Итоги SK', encoding='utf-8')
    (root / 'pdf_upload_preview.csv').symlink_to(tmp_path / 'marker_text')
    assert cli.main(['-diagnostics', str(root)]) == 2
    assert not list(root.glob('*.zip'))


def test_open_directory_uses_os_without_shell_or_file_execution(tmp_path, monkeypatch):
    from sarex_loader import report_commands

    seen = []
    root = tmp_path / 'results with spaces & commands'
    root.mkdir()
    if report_commands.os.name == 'nt':
        monkeypatch.setattr(report_commands.os, 'startfile', seen.append)
        report_commands._open_directory(root)
        assert seen == [str(root)]
    else:
        def record(argv, *, check, timeout):
            assert check and timeout > 0
            seen.append(argv)

        monkeypatch.setattr(report_commands.subprocess, 'run', record)
        for platform, path in [('linux', '/usr/bin/xdg-open'), ('darwin', '/usr/bin/open')]:
            monkeypatch.setattr(report_commands.sys, 'platform', platform)
            report_commands._open_directory(root)
            assert seen[-1] == [path, str(root)]
