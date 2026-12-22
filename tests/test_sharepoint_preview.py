"""SharePoint workbook Preview through the normal CLI, without real network or writes."""

import csv
import json
from datetime import datetime
from pathlib import Path
from zipfile import ZipFile

import pytest
from openpyxl import Workbook, load_workbook

from sarex_loader import console, customer_launcher
from sarex_loader.audit import audit_preview_registry
from sarex_loader.config import RunConfig
from sarex_loader.excel_io import WorkbookRejected, preflight
from sarex_loader.folder_resolver import FolderResolver
from sarex_loader.preview_tree_cache import PreviewTreeCache
from sarex_loader.profile_workflow import profile_config
from sarex_loader.recursive_gateway import PROFILE_ROOTS
from sarex_loader.safety import ValidationError
from sarex_loader.synthetic_pdf import synthetic_pdf_bytes
from sarex_loader.tree_acceptance import completed_tree, operational_tree
from sarex_loader.tree_source import add_response
from sarex_loader.user_settings import UserSettings
from tests.test_https_transport import https_mock as https_mock
from tests.test_https_transport import wire


@pytest.fixture
def excel(tmp_path):
    root = tmp_path / 'Downloads'
    root.mkdir()
    path = root / 'Приложение А.xlsx'
    book = Workbook()
    book.remove(book.active)
    for label, number, url in [('СК', 'Insp_Num', 'URL'), ('ВК', 'ID_num', 'Sod_url')]:
        sheet = book.create_sheet(f'Реестр {label}')
        sheet.append([url, 'Extra', 'ProjectOffice', number, 'ID', 'Date', 'Contractor', 'Extra'])
        for i, inspection, month, day in [(1, 1, 10, 1), (2, '2', 10, 1), (3, '3', 10, 1),
                                          (4, '3', 10, 1), (5, '4', 11, 1), (6, '6', 10, 2),
                                          (7, '1', 10, 2)]:
            url_value = 'https://lk.sarex.io/documentations/77' if i == 7 else None
            sheet.append([url_value, '=1+2', 'ОФ', inspection, i, datetime(2026, month, day),
                          'ООО "РТ-Инжиниринг"', 'Дополнительный столбец'])
    book.save(path)
    book.close()
    # Just like a SharePoint export these parts are inert during Preview.
    with ZipFile(path, 'a') as z:
        z.writestr('xl/connections.xml', '<connections><connection id="1"/></connections>')
        z.writestr('xl/queryTables/queryTable1.xml', '<queryTable connectionId="1"/>')
    return path


def _wire_tree(profile, month='2026-10', *, documents=(), office='01-ОФ', branch=None):
    root, root_name = PROFILE_ROOTS[profile]
    nodes = []
    path = '1'
    if branch is None:
        branch = [(20, 'РТИ'), (30, 'Инспекции')] if profile == 'sk' else [(20, 'РТ-Инжиниринг')]
    for identifier, name in [(root, root_name), (10, office), *branch, (40, month)]:
        path += f'.{identifier}'
        nodes.append({'id': identifier, 'name': name, 'path': path, 'is_folder': True})
    pdfs = [{'id': identifier, 'name': name, 'path': f'{path}.{identifier}', 'is_folder': False}
            for identifier, name in documents]
    for node in nodes:
        ancestors = node['path'].split('.')
        selected = [n for n in [*nodes, *pdfs] if str(n['id']) in ancestors
                    or n['path'].rsplit('.', 1)[0] == node['path']]
        yield wire({'documents': selected})


def test_sfera_month_exceptions_do_not_hide_future_months_or_other_conflicts(excel):
    from dataclasses import replace

    root = PROFILE_ROOTS['sk'][0]
    rules = profile_config('sk', excel, f'https://lk.sarex.io/documentations/{root}').routes['sk']
    record = {'office': 'ИиТС (И)', 'contractor': 'ООО "Сфера"'}
    base = ['04-ИиТС (И)', 'СФЕРА', 'Инспекции']
    for month in ('2026-03', '2026-04', '2026-05', '2026-06', '2026-08',
                  '2026-07', '2026-09', '2026-10', '2026-11', '2026-12', '2027-03'):
        proposal, error = rules.propose({**record, 'month': month})
        archive = ['2026-09'] if month in {
            '2026-03', '2026-04', '2026-05', '2026-06', '2026-08'} else []
        assert not error and proposal['components'] == [*base, *archive, '{month:' + month + '}']

    dated, = [r for r in rules.layouts if r['contractor'] == 'СФЕРА' and 'months' in r]
    ordinary = {k: v for k, v in dated.items() if k != 'months'}
    march = {**record, 'month': '2026-03'}
    assert replace(rules, layouts=[dated]).propose(
        {**record, 'month': '2026-10'}) == (None, 'ROUTE_NOT_CONFIGURED')
    for other in (ordinary, dated):
        assert replace(rules, layouts=[dated, other]).propose(march) == (None, 'AMBIGUOUS_ROUTE')
    with pytest.raises(ValidationError, match='ROUTING_LAYOUTS_INVALID'):
        replace(rules, layouts=[{**dated, 'other_months': True}])


@pytest.mark.parametrize(('profile', 'company', 'body', 'month', 'branch'), [
    ('sk', 'ООО "Сфера"', 'Сфера', '2026-10', ['СФЕРА', 'Инспекции']),
    ('sk', 'ООО "Сфера"', 'Сфера', '2026-03', ['СФЕРА', 'Инспекции', '2026-09']),
    ('vk', 'ООО "Сфера"', 'Сфера', '2026-03', ['Сфера']),
    ('sk', 'ООО "ЕРСМ Сибири"', 'ЕРМС', '2026-10', ['ЕРМС Сибири', 'Инспекции']),
    ('vk', 'ООО "ЕРМС Сибири"', 'ЕРСМ', '2026-10', ['ЕРМС Сибири']),
    ('vk', 'ООО "ЕРСМ Сибири" (Общ. №1.1 и №1.2)', 'ЕРМС', '2026-10', ['ЕРМС Сибири']),
])
def test_sfera_and_erms_dry_run_and_fill(
        excel, tmp_path, monkeypatch, https_mock, profile, company, body, month, branch):
    from sarex_loader import recursive_gateway
    from sarex_loader.gateway_retry import GetRetrier

    monkeypatch.setattr(recursive_gateway, 'GetRetrier', lambda: GetRetrier(interval=0))
    sheet = 'Реестр СК' if profile == 'sk' else 'Реестр ВК'
    office = '04-ИиТС (И)' if profile == 'sk' else '04-ППИ/ИиТС(И)'
    book = load_workbook(excel)
    book[sheet].delete_rows(2, 7)
    book[sheet].append([None, '', 'ИиТС (И)', '123', 1, datetime.fromisoformat(month + '-01'),
                        company])
    book.save(excel)
    book.close()
    before = excel.read_bytes()
    pdf = tmp_path / 'Сканы'
    pdf.mkdir()
    name = f'{month}-01-ИиТС (И)-{body}-123.pdf'
    (pdf / name).write_bytes(synthetic_pdf_bytes())
    root = PROFILE_ROOTS[profile][0]
    monkeypatch.setattr(Path, 'home', lambda: tmp_path)
    monkeypatch.setattr('builtins.input', lambda prompt: pytest.fail(prompt))
    monkeypatch.setattr(customer_launcher, 'collect_inputs', lambda cmd, _: {
        'excel': excel, 'pdf': None if cmd == 'fill' else pdf,
        'root_url': f'https://lk.sarex.io/documentations/{root}',
        'preview_sheet': sheet})
    for command in ('-load', '-fill'):
        results = tmp_path / command
        monkeypatch.setattr(customer_launcher, 'require_settings', lambda dest=results:
                            UserSettings('synthetic', 'synthetic', results_dir=dest))
        docs = [(51, name)] if command == '-fill' else []
        https_mock.responses = [wire({'access': 'synthetic', 'refresh': 'synthetic'}),
                                *_wire_tree(profile, month, documents=docs, office=office,
                                            branch=list(enumerate(branch, 20)))]
        args = [command, profile, '--dry-run'] if command == '-load' else [command, profile]
        assert customer_launcher.main(args) == 0
        assert not https_mock.responses and excel.read_bytes() == before
        result, = results.iterdir()
        if command == '-load':
            with ZipFile(result / 'технические-данные.zip') as archive:
                report, = [n for n in archive.namelist() if n.endswith('dry_run_review.json')]
                item, = json.loads(archive.read(report))['decisions']
            assert item['status'] == 'METADATA_MATCH'
            assert item['selected']['match_level'] == 'STRICT'
            assert item['selected']['folder_id'] == 40
        else:
            copy = load_workbook(result / f'registry-{profile}.xlsx', read_only=True)
            try:
                assert copy[sheet]['A2'].value == 'https://lk.sarex.io/documentations/51'
            finally:
                copy.close()
    assert all(bytes(s.sent).startswith((b'POST /api/token/ ', b'GET /gateway/'))
               for s in https_mock.sockets)


def test_erms_spelling_does_not_override_another_office_company_or_duplicate(excel):
    from sarex_loader.pdf_route_guard import filename_route_checks

    root = PROFILE_ROOTS['sk'][0]
    rules = profile_config('sk', excel, f'https://lk.sarex.io/documentations/{root}').routes['sk']
    row = {'office': 'ИиТС (И)', 'contractor': 'ЕРСМ', 'month': '2026-10'}
    assert rules.propose({**row, 'office': 'МГ'}) == (None, 'ROUTE_NOT_CONFIGURED')
    assert rules.propose({**row, 'contractor': 'ЕРМС (ГТС)'})[0] is None
    conflict, = filename_route_checks('2026-10-01-Сфера-123.pdf', row, root)
    assert conflict['code'] == 'PDF_CONTRACTOR_MISMATCH'
    tree = FolderResolver()
    for payload in _wire_tree('sk', office='04-ИиТС (И)',
                              branch=[(20, 'ЕРМС Сибири'), (30, 'Инспекции')]):
        add_response(tree, payload.split(b'\r\n\r\n')[1], 1024**2)
    proposal, _ = rules.propose(row)
    assert tree.resolve(root, proposal['components']).folder_id == 40
    duplicate = {'id': 21, 'name': 'ЕРСМ Сибири', 'is_folder': True, 'path': f'1.{root}.10.21'}
    add_response(tree, json.dumps({'documents': [duplicate]}).encode(), 1024**2)
    assert tree.resolve(root, proposal['components']).status == 'AMBIGUOUS_FOLDER'


@pytest.mark.parametrize(('profile', 'choice', 'label'), [('sk', '1', 'СК'), ('vk', '2', 'ВК')])
def test_fill_sharepoint_keeps_original_and_other_sheet(
        excel, tmp_path, monkeypatch, capsys, https_mock, profile, choice, label):
    results = tmp_path / 'Результаты'
    root, _ = PROFILE_ROOTS[profile]
    answers = iter([str(excel), '2' if choice == '1' else '1', choice,
                    f'https://lk.sarex.io/documentations/{root}'])
    collect = customer_launcher.collect_inputs
    monkeypatch.setattr(customer_launcher, 'collect_inputs',
                        lambda *args: collect(*args, ask=lambda _: next(answers)))
    monkeypatch.setattr(customer_launcher, 'require_settings',
                        lambda: UserSettings('synthetic', 'synthetic', results_dir=results))
    https_mock.responses = [wire({'access': 'synthetic-access', 'refresh': 'synthetic'}),
                            *_wire_tree(profile, documents=[
                                (51, '2026-10-01-ОФ-РТИ-1.pdf'),
                                (52, '2026-10-01-ОФ-РТИ-3.pdf'),
                                (53, '2026-10-01-ОФ-РТИ-3.pdf')])]
    original = excel.read_bytes()
    assert customer_launcher.main(['-fill', profile]) == 0
    assert excel.read_bytes() == original
    assert not https_mock.responses
    calls = [bytes(sock.sent) for sock in https_mock.sockets]
    assert calls[0].startswith(b'POST /api/token/ ')
    assert all(call.startswith(b'GET /gateway/') for call in calls[1:])
    report, = results.iterdir()
    copy = report / f'registry-{profile}.xlsx'
    assert f'Копия Excel: {copy}' in capsys.readouterr().out
    assert f'Лист Excel: Реестр {label}.' in (report / 'ИТОГИ.md').read_text('utf-8')
    with ZipFile(excel) as source, ZipFile(copy) as result:
        assert source.namelist() == result.namelist()
        assert {n for n in source.namelist() if source.read(n) != result.read(n)} == {
            f'xl/worksheets/sheet{choice}.xml'}
    book = load_workbook(copy, read_only=True)
    try:
        sheet = book[f'Реестр {label}']
        assert sheet['A2'].value == 'https://lk.sarex.io/documentations/51'
        assert [sheet[f'A{row}'].value for row in (3, 4, 5)] == [None] * 3
        assert sheet['A8'].value == 'https://lk.sarex.io/documentations/77'
        assert sheet['B2'].value == '=1+2'
        assert sheet['D2'].value == 1 and sheet['D2'].data_type == 'n'
    finally:
        book.close()
    with (report / 'recovery_results.csv').open(encoding='utf-8-sig', newline='') as stream:
        rows = list(csv.DictReader(stream, delimiter=';'))
    assert [r['Строка Excel'] for r in rows] == list(map(str, range(2, 9)))
    assert [r['SharePoint ID'] for r in rows] == list(map(str, range(1, 8)))
    assert {r['Реестр'] for r in rows} == {profile}
    assert {r['Лист (номер)'] for r in rows} == {choice}
    assert [r['Код статуса'] for r in rows] == [
        'MATCHED', 'NOT_FOUND_IN_EXPORT', 'AMBIGUOUS', 'AMBIGUOUS',
        'NOT_COVERED_BY_EXPORT', 'NOT_FOUND_IN_EXPORT', 'EXISTING_URL']
    assert [r['Код записи URL'] for r in rows] == ['SAVED', *['NOT_WRITTEN'] * 5, 'UNCHANGED']
    assert rows[0]['PDF'] == '2026-10-01-ОФ-РТИ-1.pdf'
    assert rows[0]['ID PDF в Sarex'] == '51' and rows[0]['ID папки'] == '40'
    assert rows[0]['Папка или ожидаемый путь'].endswith('2026-10')
    assert rows[2]['ID кандидатов'] == '52, 53' and not rows[2]['ID PDF в Sarex']
    assert rows[6]['ID PDF в Sarex'] == '77' and not rows[6]['PDF']
    assert all(r['Причина'] for r in rows[1:6])
    run_id, = {r['Run ID'] for r in rows}
    assert run_id and run_id in (report / 'ИТОГИ.md').read_text('utf-8')
    with ZipFile(report / 'технические-данные.zip') as archive:
        assert run_id in archive.read('журнал.txt').decode()
        assert not any(n.endswith('.xlsx') for n in archive.namelist())
        name, = [n for n in archive.namelist() if n.endswith('/recovery.json')]
        assert json.loads(archive.read(name))['run_id'] == run_id
        assert any(n.endswith('/recovery_issues.csv') for n in archive.namelist())
    assert not (report / 'recovery_summary.csv').exists()
    assert not (report / 'recovery_issues.csv').exists()


def test_fill_failed_disk_check_does_not_claim_saved(excel, tmp_path, monkeypatch, https_mock):
    from sarex_loader import recovery

    original = excel.read_bytes()
    results = tmp_path / 'Результаты'
    root, _ = PROFILE_ROOTS['sk']
    answers = iter([str(excel), '1', f'https://lk.sarex.io/documentations/{root}'])
    collect = customer_launcher.collect_inputs
    monkeypatch.setattr(customer_launcher, 'collect_inputs',
                        lambda *args: collect(*args, ask=lambda _: next(answers)))
    monkeypatch.setattr(customer_launcher, 'require_settings',
                        lambda: UserSettings('synthetic', 'synthetic', results_dir=results))
    https_mock.responses = [wire({'access': 'synthetic-access', 'refresh': 'synthetic'}),
                            *_wire_tree('sk', documents=[(51, '2026-10-01-ОФ-РТИ-1.pdf')])]
    read = recovery.read_snapshot

    def damaged_copy(path, limit):
        data = read(path, limit)
        return data[:-1] if path.name == 'registry-sk.xlsx' else data

    monkeypatch.setattr(recovery, 'read_snapshot', damaged_copy)
    assert customer_launcher.main(['-fill', 'sk']) == 2
    assert excel.read_bytes() == original
    report, = results.iterdir()
    copy, = report.rglob('registry-sk.xlsx')
    assert not (copy.parent / 'COMPLETE.json').exists()
    assert not list(report.rglob('recovery_results.csv'))
    assert 'Новых URL записано' not in (report / 'ИТОГИ.md').read_text('utf-8')


@pytest.mark.parametrize(('profile', 'command', 'approve'), [
    ('sk', '-preview', False), ('vk', '-load', True), ('sk', '-load', False),
])
def test_cli_selects_sheet_and_reports_all_three_levels(
        excel, tmp_path, monkeypatch, capsys, https_mock, profile, command, approve):
    pdf = tmp_path / 'Сканы'
    pdf.mkdir()
    names = ['2026-10-01-ОФ-РТИ-1.pdf', '2026-10-01-МГ-БиДжи-2.pdf',
             '2026-10-01-ОФ-РТИ-3.pdf', '2026-11-01-ОФ-РТИ-4.pdf',
             '2026-10-01-ОФ-РТИ-5.pdf', '2026-10-01-ОФ-РТИ-6.pdf']
    for filename in names:
        (pdf / filename).write_bytes(synthetic_pdf_bytes() + f'\n% {filename}\n'.encode())
    before = excel.read_bytes()
    root, _ = PROFILE_ROOTS[profile]
    wrong, correct = ('2', '1') if profile == 'sk' else ('1', '2')
    answers = iter([str(excel), wrong, correct, str(pdf),
                    f'https://lk.sarex.io/documentations/{root}'])
    monkeypatch.setattr(Path, 'home', lambda: tmp_path)
    monkeypatch.setattr(customer_launcher, 'require_settings',
                        lambda: UserSettings('synthetic', 'synthetic', True))
    collect = customer_launcher.collect_inputs
    monkeypatch.setattr(customer_launcher, 'collect_inputs',
                        lambda *args: collect(*args, ask=lambda _: next(answers)))
    prompts = []
    review_answers = iter(['да', '98', '2', 'да'] if approve else ['', '', ''])

    def answer_review(prompt):
        prompts.append(prompt)
        return next(review_answers)

    monkeypatch.setattr('builtins.input', answer_review)
    monkeypatch.setattr(console, '_supports_color', lambda _: True)
    https_mock.responses = [wire({'access': 'synthetic-access', 'refresh': 'synthetic'}),
                            *_wire_tree(profile)]
    args = [command, profile, *(['--dry-run'] if command == '-load' else [])]
    assert customer_launcher.main(args) == 0
    assert excel.read_bytes() == before
    assert {p.name for p in pdf.iterdir()} == set(names)
    sent = [bytes(s.sent) for s in https_mock.sockets]
    assert sent[0].startswith(b'POST /api/token/ ')
    assert len(sent) == (6 if profile == 'sk' else 5)
    assert all(s.startswith(b'GET /gateway/') for s in sent[1:])
    assert not (tmp_path / '.sarex-loader-production-journal').exists()
    result, = (tmp_path / 'Sarex-отчёты').iterdir()
    with ZipFile(result / 'технические-данные.zip') as archive:
        name, = [name for name in archive.namelist() if name.endswith('pdf_upload_preview.json')]
        report = json.loads(archive.read(name))
        assert report['run_id'] in archive.read('журнал.txt').decode()
        assert report['run_id'] in (result / 'ИТОГИ.md').read_text('utf-8')
        reviews = [n for n in archive.namelist() if n.endswith('dry_run_review.json')]
        if command == '-load':
            plan = json.loads(archive.read(reviews[0]))
            decisions = {d['number']: d for d in plan['decisions']}
            assert plan['mode'] == 'DRY_RUN_REVIEW' and not plan['write_enabled']
            assert plan['preview_sha256'] == report['plan_sha256']
            assert prompts.count('Принять этот маршрут для пробного плана? '
                                 '[да/нет, Enter — нет]: ') == 1
            assert len(prompts) == (4 if approve else 3)
            assert sum(p.startswith('Подтвердить расхождение дат') for p in prompts) == 1
            assert decisions['1']['selection'] == 'unique'
            assert decisions['1']['status'] == 'METADATA_MATCH'
            assert decisions['4']['status'] == 'MONTH_REQUIRED'
            # SharePoint ID 5 belongs to inspection 4. No inspection 5 exists on either sheet.
            assert decisions['5']['status'] == 'NOT_FOUND'
            assert decisions['5']['selected'] is None
            assert decisions['6']['date_confirmation'] == ('confirmed' if approve else 'declined')
            assert decisions['6']['status'] == ('METADATA_MATCH' if approve else 'ROUTE_DECLINED')
            assert decisions['6']['selected']['date'][:10] == '2026-10-02'
            assert decisions['6']['selected']['pdf_date'] == '2026-10-01'
            assert ('DATE_MISMATCH' in decisions['6']['reasons']) == (not approve)
            if approve:
                assert decisions['2']['route_confirmation'] == 'confirmed'
                assert decisions['2']['status'] == decisions['3']['status'] == 'METADATA_MATCH'
                assert decisions['3']['selection'] == 'operator'
                assert {k: decisions['3']['selected'][k] for k in ('sheet', 'row', 'id')} == {
                    'sheet': 'Реестр ВК', 'row': 5, 'id': '4'}
            else:
                assert decisions['2']['status'] == 'ROUTE_DECLINED'
                assert decisions['3']['status'] == 'ROW_SKIPPED'
            assert 'ПРОБНЫЙ_ПЛАН.md' in (result / 'ИТОГИ.md').read_text(encoding='utf-8')
            from sarex_loader.load_plan import read_plan

            saved = read_plan(result / 'ПРОБНЫЙ_ПЛАН.json', profile)
            eligible = {d['filename'] for d in plan['decisions']
                        if d['status'] in {'METADATA_MATCH', 'MONTH_REQUIRED'}}
            assert set(saved['entries']) == eligible
            if approve:
                assert saved['entries'][names[2]]['row']['id'] == '4'
                assert saved['entries'][names[5]]['date_confirmation'] == 'confirmed'
        else:
            assert not reviews and not prompts
    assert report['matching_levels'] == {'STRICT': 3, 'NUMBER_DATE': 1,
                                         'NUMBER_ONLY': 1, 'NONE': 1}
    assert report['preview_sheet']['name'] == ('Реестр СК' if profile == 'sk' else 'Реестр ВК')
    assert report['preview_sheet']['field_columns']['Insp_Num' if profile == 'sk'
                                                    else 'ID_num'] == 'D'
    matches = {f['number']: f['preview_match'] for f in report['files']}
    assert [matches[str(i)]['color'] for i in range(1, 7)] == [
        'ok', 'review', 'review', 'ok', 'error', 'review']
    assert {c['id'] for c in matches['3']['candidates']} == {'3', '4'}
    assert {c['match_level'] for c in matches['1']['candidates']} == {'STRICT', 'NUMBER_ONLY'}
    assert report['counts']['ready_to_upload'] == 0
    assert report['pdf_contents_read'] is True
    assert report['counts']['pdf_contents_verified'] == len(names)
    assert all(f['sha256'] for f in report['files'])
    with (result / 'pdf_upload_preview.csv').open(encoding='utf-8-sig', newline='') as stream:
        records = list(csv.DictReader(stream, delimiter=';'))
    assert any('SharePoint ID 4' in r[
        'Кандидаты: лист, строка, SharePoint ID, дата, офис, подрядчик, путь'] for r in records)
    output = capsys.readouterr().out
    assert all(f'\x1b[{code}m' in output for code in (31, 32, 33))
    with ZipFile(result / 'технические-данные.zip') as archive:
        assert b'\x1b[' not in archive.read('журнал.txt')


@pytest.mark.parametrize(('profile', 'dry_run'), [('sk', False), ('vk', True)])
def test_preview_checks_pdf_bytes_and_blocks_content_duplicates(
        excel, tmp_path, monkeypatch, https_mock, profile, dry_run):
    pdf = tmp_path / 'Сканы'
    pdf.mkdir()
    good = '2026-10-01-ОФ-РТИ-1.pdf'
    invalid = '2026-10-01-ОФ-РТИ-2.pdf'
    duplicates = ['2026-10-01-ОФ-РТИ-3.pdf', '2026-10-01-ОФ-РТИ-6.pdf']
    (pdf / good).write_bytes(synthetic_pdf_bytes())
    (pdf / invalid).write_bytes(b'%PDF-damaged without EOF')
    for name in duplicates:
        (pdf / name).write_bytes(synthetic_pdf_bytes() + b'\n% identical copies\n')
    original = excel.read_bytes()
    results = tmp_path / 'Результаты'
    root, _ = PROFILE_ROOTS[profile]
    monkeypatch.setattr(Path, 'home', lambda: tmp_path)
    monkeypatch.setattr(customer_launcher, 'require_settings', lambda: UserSettings(
        'synthetic', 'synthetic', results_dir=results))
    monkeypatch.setattr(customer_launcher, 'collect_inputs', lambda *args: {
        'excel': excel, 'pdf': pdf, 'root_url': f'https://lk.sarex.io/documentations/{root}',
        'preview_sheet': 'Реестр СК' if profile == 'sk' else 'Реестр ВК'})
    monkeypatch.setattr('builtins.input', lambda prompt: pytest.fail(prompt))
    https_mock.responses = [wire({'access': 'synthetic', 'refresh': 'synthetic'}),
                            *_wire_tree(profile)]
    args = ['-load', profile, '--dry-run'] if dry_run else ['-preview', profile]
    assert customer_launcher.main(args) == 3
    assert excel.read_bytes() == original
    result, = results.iterdir()
    with ZipFile(result / 'технические-данные.zip') as archive:
        name, = [name for name in archive.namelist() if name.endswith('pdf_upload_preview.json')]
        report = json.loads(archive.read(name))
    files = {f['filename']: f for f in report['files']}
    assert report['counts']['pdf_contents_verified'] == 3
    assert report['counts']['pdf_content_errors'] == 1
    assert files[invalid]['category'] == 'INVALID_FILENAME' and not files[invalid]['sha256']
    assert files[invalid]['status'] == 'PDF_CONTENT_ERROR'
    with (result / 'pdf_upload_preview.csv').open(encoding='utf-8-sig', newline='') as stream:
        bad, = [r for r in csv.DictReader(stream, delimiter=';') if r['PDF'] == invalid]
    assert bad['Код статуса'] == 'PDF_CONTENT_ERROR' and bad['Результат'] == 'Ошибка чтения PDF'
    assert files[good]['sha256']
    assert all('DUPLICATE_SHA256' in files[name]['reasons'] for name in duplicates)
    assert all(files[name]['preview_match']['color'] == 'error' for name in duplicates + [invalid])
    assert not (tmp_path / '.sarex-loader-production-journal').exists()
    assert all(bytes(s.sent).startswith(b'GET /gateway/') for s in https_mock.sockets[1:])
    if dry_run:
        from sarex_loader.load_plan import read_plan

        assert set(read_plan(result / 'ПРОБНЫЙ_ПЛАН.json', profile)['entries']) == {good}


def test_connected_book_is_readable_only_in_preview(excel):
    config = RunConfig('audit', excel.parent, excel, 'sk')
    with pytest.raises(WorkbookRejected) as rejected:
        preflight(excel.read_bytes())
    assert rejected.value.code == 'ACTIVE_CONTENT_OR_CONNECTION'
    assert audit_preview_registry(config, 'Реестр СК')['summary']['validated_rows'] == 7
    with pytest.raises(ValidationError, match='REGISTRY_TYPE_MISMATCH'):
        audit_preview_registry(config, 'Реестр ВК')


def test_preview_still_rejects_xml_entities(excel):
    with ZipFile(excel, 'a') as z:
        z.writestr('xl/queryTables/queryTable2.xml',
                   '<!DOCTYPE r [<!ENTITY x SYSTEM "file:///test">]><r>&x;</r>')
    with pytest.raises(WorkbookRejected) as rejected:
        preflight(excel.read_bytes(), sharepoint_preview=True)
    assert rejected.value.code == 'XML_DTD_OR_ENTITY'


def test_preview_reuses_separate_caches_and_can_force_refresh(
        excel, tmp_path, monkeypatch, capsys, https_mock):
    pdf = tmp_path / 'Сканы'
    pdf.mkdir()
    (pdf / '2026-10-01-ОФ-РТИ-1.pdf').write_bytes(synthetic_pdf_bytes())
    monkeypatch.setattr(Path, 'home', lambda: tmp_path)
    monkeypatch.setattr(customer_launcher, 'require_settings',
                        lambda: UserSettings('synthetic', 'synthetic', True))
    cache_dir = tmp_path / '.sarex-loader-tree-cache'
    reports = tmp_path / 'Sarex-отчёты'

    def run(profile, *flags, responses=(), code=0):
        root, _ = PROFILE_ROOTS[profile]
        sheet = 'Реестр СК' if profile == 'sk' else 'Реестр ВК'
        monkeypatch.setattr(customer_launcher, 'collect_inputs', lambda *_: {
            'excel': excel, 'pdf': pdf, 'root_url': f'https://lk.sarex.io/documentations/{root}',
            'preview_sheet': sheet})
        https_mock.responses = list(responses)
        before = set(reports.iterdir()) if reports.exists() else set()
        calls = len(https_mock.sockets)
        args = ['-load', profile] if '--dry-run' in flags else ['-preview', profile]
        assert customer_launcher.main([*args, *flags]) == code
        assert len(https_mock.sockets) - calls == len(responses)
        requests = [bytes(s.sent) for s in https_mock.sockets[calls:]]
        if requests:
            assert requests[0].startswith(b'POST /api/token/ ')
            assert all(s.startswith(b'GET /gateway/') for s in requests[1:])
        if code:
            return None
        result, = set(reports.iterdir()) - before
        with ZipFile(result / 'технические-данные.zip') as archive:
            names = archive.namelist()
            name, = [name for name in names if name.endswith('pdf_upload_preview.json')]
            report = json.loads(archive.read(name))
            assert not any('tree-snapshot' in n or '-checkpoint/' in n for n in names)
            if '--dry-run' in flags:
                plan, = [n for n in names if n.endswith('dry_run_review.json')]
                assert json.loads(archive.read(plan))['decisions'][0]['status'] == 'METADATA_MATCH'
        assert not (result / 'технические данные').exists()
        assert 'Снимок дерева от ' in (result / 'ИТОГИ.md').read_text(encoding='utf-8')
        return report

    auth = wire({'access': 'synthetic-access', 'refresh': 'synthetic'})
    cold = run('sk', responses=[auth, *_wire_tree('sk')])
    assert not cold['tree']['preview_cache']['used']
    first = (cache_dir / 'sk.zip').read_bytes()
    warm = run('sk', '--dry-run')
    assert warm['files'][0]['status'] == cold['files'][0]['status'] == 'READY_BY_METADATA'
    assert warm['tree']['sha256'] == cold['tree']['sha256']
    assert warm['tree']['preview_cache']['used']
    assert warm['tree']['freshness'] == 'SAVED_SNAPSHOT' and not warm['tree']['network_enabled']
    assert not warm['tree']['operational_acceptance']['accepted_for_operational_checks']
    assert (cache_dir / 'sk.zip').read_bytes() == first

    run('vk', responses=[auth, *_wire_tree('vk')])
    vk = (cache_dir / 'vk.zip').read_bytes()
    assert (cache_dir / 'sk.zip').read_bytes() == first
    refreshed = run('sk', '--refresh-tree', responses=[auth, *_wire_tree('sk', month='2026-11')])
    assert refreshed['tree']['sha256'] != cold['tree']['sha256']
    assert refreshed['files'][0]['folder_id'] is None
    assert (cache_dir / 'vk.zip').read_bytes() == vk
    last = (cache_dir / 'sk.zip').read_bytes()
    assert last != first
    run('sk', '--refresh-tree', responses=[auth, wire(status=403)], code=2)
    assert (cache_dir / 'sk.zip').read_bytes() == last
    assert run('sk')['tree']['sha256'] == refreshed['tree']['sha256']
    assert set(p.name for p in cache_dir.iterdir()) == {
        'sk.zip', 'vk.zip', 'sk.lock', 'vk.lock'}
    assert 'Из локального кэша. Снимок дерева от ' in capsys.readouterr().out


@pytest.mark.parametrize('args', [
    ['-load', 'sk', '--refresh-tree'],
    ['-fill', 'vk', '--refresh-tree'],
    ['-preview', 'vk', '--refresh-tree', '--resume', 'old-checkpoint'],
])
def test_refresh_flag_cannot_start_resource_write(monkeypatch, args):
    def offline():
        pytest.fail('Некорректная комбинация должна быть отклонена до авторизации.')

    monkeypatch.setattr(customer_launcher, 'require_settings', offline)
    assert customer_launcher.main(args) == 2


def test_cache_restores_a_split_snapshot_and_checks_its_account(excel, tmp_path, monkeypatch):
    monkeypatch.setattr(Path, 'home', lambda: tmp_path)
    root, title = PROFILE_ROOTS['sk']
    source = profile_config('sk', excel, f'https://lk.sarex.io/documentations/{root}').tree
    index = FolderResolver()
    nodes = [{'id': root, 'name': title, 'path': f'1.{root}', 'is_folder': True}]
    nodes.extend({'id': i, 'name': f'test-{i}.pdf', 'path': f'1.{root}.{i}', 'is_folder': False}
                 for i in range(10, 5015))
    for offset in range(0, len(nodes), 500):
        add_response(index, json.dumps({'documents': nodes[offset:offset + 500]}).encode(),
                     source.max_response_bytes)
    stamp = '2026-12-10T12:00:00+00:00'
    index.queried_folders.add(root)
    index.observation = {
        'version': 3, 'source': 'gateway', 'disk_id': source.disk_id, 'root_ids': [root],
        'queried_at': {str(root): stamp}, 'failed_folders': {}, 'started_at': stamp,
        'finished_at': stamp, 'server_completeness': 'UNKNOWN', 'global_error': None,
        'unvisited_folder_ids': [], 'root_verified': True, 'context_names': {},
        'completeness_description': 'Тестовый снимок', 'blocked_mutations': 0,
        'coverage': 'TRAVERSED_OBSERVED_FOLDERS', 'traversal_status': 'COMPLETED_OBSERVED_TREE',
    }
    cache = PreviewTreeCache(source, 'sk', 'a' * 64, [excel.parent])
    assert cache.store(index)
    with ZipFile(cache.path) as archive:
        assert 'tree-snapshot-002.json' in archive.namelist()
    other = PreviewTreeCache(source, 'sk', 'b' * 64, [excel.parent])
    with pytest.raises(ValidationError, match='другой учётной записи'):
        other.load()
    restored = cache.load()
    assert restored.documents == index.documents
    assert completed_tree(restored) and not operational_tree(restored)
    cache.invalidate()
    assert cache.load() is None
    # A slow Preview begun before the write cannot publish its stale observation.
    assert not cache.store(index)
    assert cache.load() is None
    from datetime import UTC, timedelta

    refreshed_at = (datetime.now(UTC) + timedelta(seconds=1)).isoformat()
    index.observation.update(started_at=refreshed_at, finished_at=refreshed_at,
                             queried_at={str(root): refreshed_at})
    assert cache.store(index)
    assert cache.load().documents == index.documents
    cache.path.write_bytes(b'broken test archive')
    with pytest.raises(ValidationError, match='Снимок повреждён'):
        cache.load()


def test_match_levels_are_sequential_and_weaker_routes_need_individual_consent():
    from sarex_loader.dry_run_review import _choose_row, _decide

    base = {'sheet': 'Реестр СК', 'row': 2, 'id': '100', 'number': '42',
            'date': '2026-10-01', 'office': 'ОФ', 'contractor': 'Компания',
            'pdf_date': '2026-10-01', 'folder_id': 123, 'full_path': 'ОФ → Компания → 2026-10',
            'filename_route_checks': [], 'reasons': []}
    strict = {**base, 'match_level': 'STRICT'}
    weak = {**base, 'row': 3, 'match_level': 'NUMBER_DATE',
            'reasons': ['OFFICE_NOT_CONFIRMED_BY_FILENAME']}
    last = {**base, 'row': 4, 'date': '2026-10-02', 'match_level': 'NUMBER_ONLY',
            'reasons': ['DATE_MISMATCH']}
    file = {'filename': '2026-10-01-Компания-42.pdf', 'number': '42',
            'category': 'MATCHED', 'status': 'READY_BY_METADATA', 'duplicate_groups': [],
            'reasons': [], 'preview_match': {'level': 'STRICT', 'candidates': [weak, strict, last]}}
    assert _choose_row(file, file['preview_match'], lambda p: pytest.fail(p), working=True) == (
        strict, 'unique')
    file['preview_match'] = {'level': 'NUMBER_DATE', 'candidates': [weak, last]}
    for working in (False, True):
        declined = _decide(file, True, lambda _: 'нет', working=working)
        assert declined['status'] == 'ROUTE_DECLINED'
        approved = _decide(file, True, lambda _: 'да', working=working)
        assert approved['status'] == 'METADATA_MATCH'
    file['preview_match'] = {'level': 'NUMBER_ONLY', 'candidates': [last]}
    for working in (False, True):
        declined = _decide(file, True, lambda _: 'нет', working=working)
        assert declined['status'] == 'ROUTE_DECLINED'
        approved = _decide(file, True, lambda _: 'да', working=working)
        assert approved['status'] == 'METADATA_MATCH'
        assert approved['date_confirmation'] == 'confirmed'


@pytest.mark.parametrize(('office', 'contractor', 'body'), [
    ('ИиТС (ТС)', 'ООО "ДТК Ямал"', 'ОГР-ДТК Ямал-НК'),
    ('ИиТС (ТС)', 'ООО "Хедмайнер" (ОПВ, ПАД)', 'Хедмайнер-МАД-Строительный'),
    ('ИиТС (ТС)', 'ООО "Хедмайнер" (ОПВ, ПАД)', 'Хедмайнер-ВН-Инспекционный'),
    ('ИиТС (И)', 'ООО "СОЮЗМАШ-ИНЖИНИРИНГ"', 'ПИ-СМИ-Водозабор-Строительный'),
    ('ИиТС (И)', 'ЗАО "КРОК инкорпорейтед" (АСУ ГТК)', 'КРОК-АСУ ГТК'),
    ('МГ', 'РСУ. МГ (ЧГРК)', 'МГУ-РСУ'),
])
def test_customer_confirmed_filename_patterns_are_strict_only_in_confirmed_context(
        office, contractor, body):
    from sarex_loader.preview_matching import candidate_review

    row = {'office': office, 'contractor': contractor, 'date': '2026-10-05',
           'number': '123', 'sheet': 'Реестр СК', 'row': 2, 'id': '1',
           'routing_root_id': '2066367', 'reasons': []}
    name = f'2026-10-05-{body}-123.pdf'
    assert candidate_review(name, row)['match_level'] == 'STRICT'
    assert candidate_review(name, {**row, 'routing_root_id': '2067117'})[
        'confirmed_filename_pattern'] is False
    assert candidate_review(name, {**row, 'date': '2026-10-06'})['match_level'] == 'NUMBER_ONLY'
    assert candidate_review(name, {**row, 'office': 'ОФ'})['match_level'] != 'STRICT'


def test_actual_filename_conflicts_are_never_grouped():
    from sarex_loader.dry_run_review import _review_groups

    files = []
    for number in ('41', '42'):
        reason = 'PDF_CONTRACTOR_MISMATCH'
        row = {'id': number, 'number': number, 'match_level': 'NUMBER_DATE',
               'office': 'ОФ', 'contractor': 'ООО "Сфера"', 'folder_id': 44,
               'resolved_path_ids': [2066367, 33, 44],
               'reasons': [reason], 'filename_route_checks': [{'code': reason}]}
        files.append({'filename': f'2026-10-05-ОФ-РСУ-{number}.pdf',
                      'category': 'MATCHED', 'duplicate_groups': [], 'reasons': [reason],
                      'preview_match': {'level': 'NUMBER_DATE', 'count_at_level': 1,
                                        'candidates': [row]}})
    assert not _review_groups(files, True)


@pytest.mark.parametrize('level,conflict', [
    ('NUMBER_DATE', 'PDF_CONTRACTOR_MISMATCH'), ('NUMBER_DATE', 'PDF_PROJECT_SCOPE_MISMATCH'),
    ('NUMBER_DATE', 'PDF_OFFICE_MISMATCH'), ('NUMBER_DATE', 'PDF_MG_CONTEXT_UNVERIFIED'),
    ('NUMBER_ONLY', 'PDF_CONTRACTOR_MISMATCH'), ('NUMBER_ONLY', 'PDF_PROJECT_SCOPE_MISMATCH'),
])
def test_weak_matches_all_filename_conflicts_need_manual_excel_route(level, conflict):
    from sarex_loader.dry_run_review import _decide

    check = {'code': conflict, 'filename_offices': ['мг'], 'filename_contractors': ['БиДжи'],
             'filename_scopes': ['овн'], 'excel_office': 'ИиТС (И)',
             'excel_contractor': 'РСУ (ЧГРК)'}
    row = {'sheet': 'Реестр ВК', 'row': 2, 'id': '100', 'number': '42',
           'date': '2026-10-01', 'office': 'ИиТС (И)', 'contractor': 'РСУ (ЧГРК)',
           'pdf_date': '2026-09-01' if level == 'NUMBER_ONLY' else '2026-10-01',
           'folder_id': 123, 'folder_status': 'RESOLVED_IN_SNAPSHOT',
           'full_path': '04-ППИ/ИиТС(И) → РСУ (ЧГРК) → 2026-10',
           'filename_route_checks': [check], 'reasons': [conflict], 'match_level': level}
    if level == 'NUMBER_ONLY':
        row['reasons'].append('DATE_MISMATCH')
    file = {'filename': '2026-09-01-БиДжи-42.pdf', 'number': '42',
            'category': 'INVALID_REGISTRY_DATA', 'status': 'MANUAL_CONFIRMATION_REQUIRED',
            'duplicate_groups': [], 'reasons': row['reasons'],
            'preview_match': {'level': level, 'candidates': [row]}}
    for working in (False, True):
        declined = _decide(file, True, lambda _: 'нет', working=working)
        assert declined['status'] == 'ROUTE_DECLINED'
        approved = _decide(file, True, lambda _: 'да', working=working)
        assert approved['status'] == 'METADATA_MATCH'
        assert conflict in approved['confirmed_discrepancies']
        assert approved['selected']['folder_id'] == 123 and approved['reasons'] == []
        assert (approved['date_confirmation'] == 'confirmed') == (level == 'NUMBER_ONLY')
    # The same confirmation cannot waive a real destination, data or duplicate error.
    for hard in ('PDF_DESTINATION_BRANCH_MISMATCH', 'INVALID_ID', 'EXISTING_URL',
                 'ROUTE_NOT_CONFIGURED', 'DUPLICATE_ID'):
        bad = {**row, 'reasons': [*row['reasons'], hard]}
        rejected = _decide({**file, 'preview_match': {'level': level, 'candidates': [bad]}},
                           True, lambda p: pytest.fail(p), working=True)
        assert rejected['status'] == 'BLOCKED' and hard in rejected['reasons']
    assert _decide({**file, 'duplicate_groups': [0]}, True,
                   lambda p: pytest.fail(p), working=True)['status'] == 'BLOCKED'
    assert _decide(file, False, lambda p: pytest.fail(p), working=True)['status'] == 'BLOCKED'


@pytest.mark.parametrize('profile', ['sk', 'vk'])
@pytest.mark.parametrize('incomplete', [False, True])
def test_fill_ambiguous_prior_url_bad_cell_and_unverified_coverage(
        excel, tmp_path, profile, incomplete):
    from sarex_loader.customer_reports import run_status
    from sarex_loader.recovery import run_recovery

    sheet = 'Реестр СК' if profile == 'sk' else 'Реестр ВК'
    book = load_workbook(excel)
    book[sheet]['A8'] = 'https://lk.sarex.io/documentations/51/'
    book[sheet].append([None, '', 'ОФ', '999', 8, datetime(2026, 10, 5),
                        'ООО "РТ-Инжиниринг"'])
    book[sheet]['D7'] = 6.5  # A fraction must never be rounded into another inspection.
    book[sheet]['G7'] = '  +Подрядчик'
    book.save(excel)
    book.close()
    original = excel.read_bytes()
    root = PROFILE_ROOTS[profile][0]
    config = profile_config(profile, excel, f'https://lk.sarex.io/documentations/{root}')
    tree = FolderResolver()
    for payload in _wire_tree(profile, documents=[
            (51, '2026-10-01-ОФ-РТИ-1.pdf'), (52, '2026-10-01-ОФ-РТИ-2.pdf')]):
        add_response(tree, payload.split(b'\r\n\r\n')[1], 1024**2)
    tree.queried_folders = {d.id for d in tree.documents.values() if d.is_folder}
    tree.observation = {
        'version': 3, 'source': 'gateway', 'root_ids': [root], 'root_verified': True,
        'traversal_status': 'INCOMPLETE' if incomplete else 'COMPLETED_OBSERVED_TREE',
        'unvisited_folder_ids': [999] if incomplete else [], 'global_error': None,
        'failed_folders': {}, 'context_names': {}, 'completeness_description': 'Mock',
        'queried_at': {str(i): '2026-11-05T12:00:00+00:00' for i in tree.queried_folders}}
    output = tmp_path / 'fill'
    report = run_recovery(config, read_tree=True, tree_index=tree, write_copy=True,
                          output_dir=output, fill_sheet=sheet, require_complete_children=True,
                          include_tree_snapshot=False)
    assert excel.read_bytes() == original
    assert report['urls_written'] == (0 if incomplete else 1)
    assert run_status(report) == ('COMPLETED_WITH_ERRORS' if incomplete else 'COMPLETED')
    with (output / 'recovery_results.csv').open(encoding='utf-8-sig', newline='') as stream:
        rows = list(csv.DictReader(stream, delimiter=';'))
    assert rows[0]['Код причины'] == 'FILL_ALREADY_ASSIGNED'
    assert rows[1]['Код статуса'] == ('NOT_COVERED_BY_EXPORT' if incomplete else 'MATCHED')
    assert rows[1]['ID PDF в Sarex'] == ('' if incomplete else '52')
    assert rows[1]['ID кандидатов'] == ('52' if incomplete else '')
    assert rows[5]['Код статуса'] == 'INVALID_DATA'
    assert rows[5]['Подрядчик'].startswith("'")
    assert rows[-1]['Код статуса'] == (
        'NOT_COVERED_BY_EXPORT' if incomplete else 'NOT_FOUND_IN_EXPORT')
    if incomplete:
        assert 'уникальность' in rows[1]['Причина']
        assert 'Отсутствие PDF в Sarex не подтверждено' in rows[-1]['Причина']
        assert rows[1]['Код причины'] != rows[-1]['Код причины']
    assert rows[-2]['ID PDF в Sarex'] == '51' and rows[-2]['Код записи URL'] == 'UNCHANGED'
    assert rows[-2]['PDF'] == '2026-10-01-ОФ-РТИ-1.pdf'


@pytest.mark.parametrize('command', ['-preview', '-fill'])
@pytest.mark.parametrize('profile', ['sk', 'vk'])
def test_partial_results_after_interruption(command, profile, excel, tmp_path, monkeypatch,
                                            https_mock):
    from sarex_loader.read_progress import MANIFEST, PARTIAL, TECHNICAL, ReadProgress

    original = excel.read_bytes()
    root = PROFILE_ROOTS[profile][0]
    results = tmp_path / 'reports'
    pdf = tmp_path / 'PDF'
    pdf.mkdir()
    for i in (1, 2, 3):
        (pdf / f'2026-10-01-ОФ-РТИ-{i}.pdf').write_bytes(synthetic_pdf_bytes() + bytes([i]))
    monkeypatch.setattr(Path, 'home', lambda: tmp_path)
    monkeypatch.setattr(customer_launcher, 'require_settings',
                        lambda: UserSettings('fake', 'fake', results_dir=results))
    monkeypatch.setattr(customer_launcher, 'collect_inputs', lambda *_: {
        'excel': str(excel), 'root_url': f'https://lk.sarex.io/documentations/{root}',
        'preview_sheet': 'Реестр СК' if profile == 'sk' else 'Реестр ВК',
        'pdf': str(pdf) if command == '-preview' else None})
    https_mock.responses = [wire({'access': 'synthetic', 'refresh': 'synthetic'}),
                            *_wire_tree(profile, documents=[(51, '2026-10-01-ОФ-РТИ-1.pdf')])]
    original_record = ReadProgress.record

    def stop_after_two(self, item, *, inventory=False):
        original_record(self, item, inventory=inventory)
        if not inventory and self.rows == 2:
            raise KeyboardInterrupt

    monkeypatch.setattr(ReadProgress, 'record', stop_after_two)
    assert customer_launcher.main([command, profile]) == 130
    report, = results.iterdir()
    tech = report / TECHNICAL
    state = json.loads((tech / MANIFEST).read_bytes())
    assert state['status'] == 'INTERRUPTED'
    assert state['files'][PARTIAL]['rows'] == 2
    assert 'Сохранено записей: 2' in (report / 'ИТОГИ.md').read_text('utf-8')
    with (tech / PARTIAL).open(encoding='utf-8-sig', newline='') as stream:
        rows = list(csv.DictReader(stream, delimiter=';'))
    assert len(rows) == 2 and {row['Run ID'] for row in rows} == {state['run_id']}
    assert all(row['Код записи URL'] != 'SAVED' for row in rows)
    if command == '-fill':
        assert rows[0]['Код записи URL'] == 'UNCONFIRMED'
    assert not list(report.glob('*.xlsx'))
    assert excel.read_bytes() == original
    with (tech / PARTIAL).open('ab') as stream:
        stream.write(b'"incomplete')
    assert customer_launcher.main(['-diagnostics', str(report)]) == 0
    with ZipFile(next(report.glob('диагностика-*.zip'))) as archive:
        data = json.loads(archive.read('diagnostics.json'))
        assert data['partial'] and sum(data['rows']['statuses'].values()) == 2
    assert all(bytes(s.sent).startswith((b'GET ', b'POST /api/token/')) for s in https_mock.sockets)


@pytest.mark.parametrize(('value', 'fmt', 'expected'), [
    (123, 'General', '123'), (123.0, '0', '123'), (123, '000000', '000123'),
    ('00123', 'General', '00123'), ('123-А', 'General', '123-А'), (True, 'General', None),
    (0.25, 'General', None), (-1, '0', None), (1234567890123456, 'General', None),
    ('=1+2', 'General', None), (datetime(2026, 8, 2), 'yyyy-mm-dd', None),
])
def test_numeric_inspection_is_exact(value, fmt, expected):
    from sarex_loader.audit import inspection_number

    book = Workbook()
    cell = book.active['A1']
    cell.value, cell.number_format = value, fmt
    assert inspection_number(cell) == expected
    book.close()


def test_folder_dictionary_never_grants_consent_for_a_weak_match():
    from sarex_loader.dry_run_review import _decide
    from sarex_loader.load_plan import entry_for
    from sarex_loader.preview_matching import apply_review_status, summarize_candidates

    row = {'sheet': 'Реестр СК', 'row': 2, 'id': '100', 'number': '42',
           'date': '2026-10-01', 'office': 'ОФ', 'contractor': 'Компания',
           'pdf_date': '2026-10-01', 'folder_id': 123, 'full_path': 'ОФ → Компания → 2026-10',
           'resolved_path_ids': [1, 2, 123], 'resolved_folder_name': '2026-10',
           'filename_route_checks': [], 'discovered_route': {'mode': 'operator'},
           'match_level': 'NUMBER_DATE', 'reasons': ['OFFICE_NOT_CONFIRMED_BY_FILENAME']}
    file = {'filename': '2026-10-01-Компания-42.pdf', 'number': '42',
            'category': 'MATCHED', 'status': 'READY_BY_METADATA', 'duplicate_groups': [],
            'reasons': [], 'preview_match': summarize_candidates([row])}
    apply_review_status(file, file['preview_match'], accepted_tree=True)
    assert file['status'] == 'MANUAL_CONFIRMATION_REQUIRED' and not file['ready_by_metadata']
    for working in (False, True):
        refused = _decide(file, True, lambda _: '', working=working)
        assert refused['status'] == 'ROUTE_DECLINED'
        approved = _decide(file, True, lambda _: 'да', working=working)
        assert approved['confirmation_source'] == 'individual'
        saved = entry_for({**row, **approved, 'excel_candidates': [row]}, '0' * 64)
        resumed = _decide(file, True, pytest.fail, saved=saved, working=True)
        assert resumed['confirmation_source'] == 'saved_plan'
        saved.pop('confirmation_source')
        assert _decide(file, True, lambda _: '', saved=saved)['status'] == 'ROUTE_DECLINED'
