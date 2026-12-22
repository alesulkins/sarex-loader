"""Both production profiles over fake HTTPS; never contacts Sarex or customer inputs."""

import json
import shutil
from contextlib import contextmanager
from datetime import datetime
from zipfile import ZipFile

import pytest
from openpyxl import Workbook, load_workbook

from sarex_loader import customer_launcher, folder_ledger, profile_workflow
from sarex_loader import production_scope as scope
from sarex_loader import production_upload as flow
from sarex_loader.api_transport import BearerToken
from sarex_loader.audit import HEADERS
from sarex_loader.folder_resolver import FolderResolver
from sarex_loader.journal import Journal
from sarex_loader.production_upload import check_pdf_permission as actual_pdf_permission
from sarex_loader.recovery_config import parse_recovery_config
from sarex_loader.recursive_gateway import PROFILE_ROOTS
from sarex_loader.safety import ValidationError
from sarex_loader.synthetic_pdf import synthetic_pdf_bytes
from sarex_loader.tree_source import add_response
from sarex_loader.upload_preview import run_full_preview
from sarex_loader.user_settings import UserSettings
from tests.test_api_client import forbid_network as forbid_network
from tests.test_https_transport import https_mock as https_mock
from tests.test_https_transport import wire


@pytest.fixture(params=["sk", "vk"])
def sample(tmp_path, monkeypatch, request):
    kind = request.param
    source = tmp_path / "исходные"
    source.mkdir()
    pdf = source / "PDF"
    pdf.mkdir()
    excel = source / "реестр.xlsx"
    book = Workbook()
    book.active.title = "Тест"
    book.active.append(HEADERS)
    book.active.append(
        [1, datetime(2026, 10, 5), "Синтетический офис", "Синтетическая компания", "123", None]
    )
    book.save(excel)
    book.close()
    name = "2026-10-05-Синтетика-123.pdf"
    (pdf / name).write_bytes(synthetic_pdf_bytes())
    root, root_name = PROFILE_ROOTS[kind]
    path = [1600045, 2062798, root, 500, 501, 502, 503]
    names = [root_name, "Офис", "Компания", "Инспекции", "2026-10"]
    nodes = [
        {"id": i, "name": n, "is_folder": True, "path": ".".join(map(str, path[: p + 3]))}
        for p, (i, n) in enumerate(zip(path[2:], names, strict=True))
    ]
    tree = FolderResolver()
    raw = json.dumps({"documents": nodes}).encode()
    for n in nodes:
        add_response(tree, raw, 1024**2, queried_folder=n["id"])
    tree.observation = {
        "version": 3,
        "source": "gateway",
        "root_ids": [root],
        "traversal_status": "COMPLETED_OBSERVED_TREE",
        "root_verified": True,
        "unvisited_folder_ids": [],
        "global_error": None,
        "failed_folders": {},
        "context_names": {},
        "completeness_description": "Синтетический обход",
        "queried_at": {str(i): "2026-10-05T12:00:00+00:00" for i in tree.queried_folders},
    }
    config = parse_recovery_config(
        {
            "mode": "tree-recovery",
            "input_root": str(source),
            "filename_separator": "-",
            "url_contract_confirmed": True,
            "tree": {
                "source": "gateway",
                "disk_id": scope.TEST_DISK_ID,
                "root_ids": [root],
                "traversal": "recursive",
            },
            "registries": [
                {
                    "excel": excel.name,
                    "inspection_type": kind,
                    "root_id": str(root),
                    "office_folders": {"Синтетический офис": "Офис"},
                    "contractor_folders": {"Синтетическая компания": "Компания"},
                    "inspection_folder": "Инспекции",
                }
            ],
        }
    )
    monkeypatch.setattr(scope, "journal_path", lambda: tmp_path / "постоянный журнал")
    monkeypatch.setattr(flow, "journal_path", scope.journal_path)
    monkeypatch.setattr(folder_ledger, "journal_path", lambda: tmp_path / "журнал папок")

    @contextmanager
    def login():
        yield lambda: BearerToken("SYNTHETIC-TOKEN")

    monkeypatch.setattr(flow, "gateway_login", login)
    monkeypatch.setattr(flow, 'check_pdf_permission', lambda settings, root: 'PDF_TYPE_ALLOWED')
    monkeypatch.setattr(flow, "fresh_children", lambda *args: tree.children[503])

    def preview(label):
        return run_full_preview(
            config,
            {kind: [pdf]},
            tmp_path / (label + "-preview"),
            flat=True,
            plan_moves=True,
            tree_index=tree,
        )

    def run(label, answer="да"):
        return flow.run(
            config,
            tree,
            preview(label),
            pdf,
            excel,
            tmp_path / label,
            UserSettings("synthetic", "synthetic"),
            ask=answer if callable(answer) else lambda _: answer,
        )

    preview.config = config
    payload = {
        "id": 9000001,
        "name": name,
        "is_folder": False,
        "path": ".".join(map(str, [*path, 9000001])),
        "disk_id": scope.TEST_DISK_ID,
        "bundles": None,
        "type": "pdf",
    }
    return run, preview, tree, payload, nodes, excel, pdf


def sequence(sample, *, repeat=False, bundle='synthetic-bundle'):
    _, _, _, doc, nodes, _, _ = sample
    prefix = [wire(nodes[-1]), wire(nodes[0])]
    if repeat:
        return [*prefix, wire(doc)]
    return [
        *prefix,
        wire(
            {
                "types": [
                    {
                        "name": "pdf",
                        "fields": [{"key": "pdf", "file": True, "can_be_uploaded_by_user": True}],
                    }
                ]
            }
        ),
        wire({"id": bundle, "document_id": None, "upload_status": "created"}),
        wire(body=b""),
        wire({"id": bundle, "upload_status": "uploaded"}),
        wire(doc),
        wire(doc),
    ]


def post_count(https_mock):
    return sum(bytes(s.sent).startswith(b"POST ") for s in https_mock.sockets)


def test_load_save_original_repeat_no_post(sample, https_mock):
    run, _, _, _, _, excel, _ = sample
    https_mock.responses = sequence(sample)
    result = run("первый")
    assert result["uploaded"] == result["urls_written"] == 1, result["errors"]
    assert not result["stopped"] and post_count(https_mock) == 4
    book = load_workbook(excel)
    assert book.active["F2"].value.endswith("/9000001")
    book.close()
    repeated = run("повторный")
    assert repeated["uploaded"] == repeated["urls_written"] == 0
    assert post_count(https_mock) == 4


@pytest.mark.parametrize('save_fails', [False, True])
def test_sharepoint_load_chooses_row_reviews_dispute_and_saves_batch(
        sample, https_mock, tmp_path, monkeypatch, save_fails):
    _, preview, tree, first_doc, nodes, excel, pdf = sample
    config = preview.config
    profile = config.registries[0].inspection_type
    root = config.tree.root_ids[0]
    choice, sheet_label = ('1', 'СК') if profile == 'sk' else ('2', 'ВК')
    original = tmp_path / 'Приложение А.xlsx'
    workbook = Workbook()
    workbook.remove(workbook.active)
    day = datetime(2026, 10, 5)
    office, contractor = 'Синтетический офис', 'Синтетическая компания'
    for label, number, url in [('СК', 'Insp_Num', 'URL'), ('ВК', 'ID_num', 'Sod_url')]:
        sheet = workbook.create_sheet(f'Реестр {label}')
        sheet.append([url, 'Extra', 'ProjectOffice', number, 'ID', 'Date', 'Contractor'])
        for i, insp in enumerate(['123', '123', '124', '125', '126', '127'], 1):
            sheet.append([None, '=1+2', office, insp, i, day, contractor])
    workbook.save(original)
    workbook.close()
    with ZipFile(original, 'a') as archive:
        archive.writestr('xl/connections.xml', '<connections/>')
    shutil.copyfile(original, excel)
    before = original.read_bytes()
    name = '2026-10-05-Я-МГ-Синтетика-124.pdf'
    second_doc = {**first_doc, 'id': 9000002, 'name': name,
                  'path': first_doc['path'].rsplit('.', 1)[0] + '.9000002'}
    (pdf / name).write_bytes(synthetic_pdf_bytes() + b'\n% second')
    (pdf / '2026-10-06-Синтетика-125.pdf').write_bytes(synthetic_pdf_bytes() + b'\n% third')
    (pdf / '2026-10-05-Я-МГ-Синтетика-126.pdf').write_bytes(synthetic_pdf_bytes() + b'\n% fourth')
    (pdf / '2026-10-05-Я-МГ-Хедмайнер-ОВН-127.pdf').write_bytes(
        synthetic_pdf_bytes() + b'\n% protected scope')

    results = tmp_path / 'отчёты'
    monkeypatch.setattr(profile_workflow, 'profile_config', lambda *args: config)
    monkeypatch.setattr(profile_workflow, '_profile_tree', lambda *args, **kwargs: (tree, None))
    monkeypatch.setattr(customer_launcher, 'require_settings',
                        lambda: UserSettings('synthetic', 'synthetic', results_dir=results))
    collect = customer_launcher.collect_inputs
    inputs = [str(excel), '2' if choice == '1' else '1', choice, str(pdf),
              f'https://lk.sarex.io/documentations/{root}']
    prompts = []

    def launch(replies):
        answers = iter(inputs)
        monkeypatch.setattr(customer_launcher, 'collect_inputs',
                            lambda *args: collect(*args, ask=lambda _: next(answers)))
        choices = iter(replies)

        def ask(prompt):
            prompts.append(prompt)
            return next(choices)

        monkeypatch.setattr('builtins.input', ask)
        return customer_launcher.main(['-load', profile, '--no-move'])

    altered_sample = (*sample[:3], second_doc, nodes, excel, pdf)
    https_mock.responses = [*sequence(sample), *sequence(altered_sample, bundle='synthetic-next')]
    commit = flow.commit_urls
    if save_fails:
        def fail(*args, **kwargs):
            raise ValidationError('Синтетический отказ записи Excel')

        monkeypatch.setattr(flow, 'commit_urls', fail)
    assert launch(['2', 'да', 'да', 'нет', 'нет', 'нет', 'да']) == (3 if save_fails else 0)
    assert not https_mock.responses and post_count(https_mock) == 8
    assert prompts[0].startswith('Номер варианта')
    assert sum('для рабочего плана?' in p for p in prompts) == 5
    assert prompts[-1].startswith('Разрешить этот план')
    assert original.read_bytes() == before
    add_response(tree, json.dumps({'documents': [first_doc, second_doc]}).encode(), 1024**2)
    if save_fails:
        assert excel.read_bytes() == before
        monkeypatch.setattr(flow, 'commit_urls', commit)
        https_mock.responses = [*sequence(sample, repeat=True),
                                *sequence(altered_sample, repeat=True)]
        assert launch(['1', 'да']) == 0
        assert not https_mock.responses and post_count(https_mock) == 8
    actual = load_workbook(excel, read_only=True)
    try:
        chosen = actual[f'Реестр {sheet_label}']
        assert [chosen[f'A{r}'].value for r in range(2, 8)] == [
            None, 'https://lk.sarex.io/documentations/9000001',
            'https://lk.sarex.io/documentations/9000002', None, None, None]
        assert chosen['B3'].value == '=1+2'
    finally:
        actual.close()
    with ZipFile(original) as source, ZipFile(excel) as target:
        assert {n for n in source.namelist() if source.read(n) != target.read(n)} == {
            f'xl/worksheets/sheet{choice}.xml'}
    report = sorted(results.iterdir())[-1]
    assert 'SharePoint ID 2' in (report / 'ПЛАН.md').read_text('utf-8')
    assert len(list((report / 'резервные копии Excel').glob('*.xlsx'))) == 1
    assert not (report / 'PDF_UPLOAD_PREVIEW.md').exists()
    with Journal(scope.journal_path(), [pdf.parent]) as journal:
        assert all(journal.operation(key)['registry_row_sha256'] for key in journal.checkpoints())

    saved = excel.read_bytes()
    assert launch(['1', 'нет', 'нет', 'нет', 'нет']) == 0
    assert post_count(https_mock) == 8 and excel.read_bytes() == saved


def test_decline_no_post_no_original_change(sample, https_mock):
    run, _, _, _, _, excel, _ = sample
    before = excel.read_bytes()
    result = run("отмена", "нет")
    assert result["cancelled"] and not post_count(https_mock)
    assert excel.read_bytes() == before


def test_unknown_never_replays(sample, https_mock):
    run = sample[0]
    https_mock.responses = sequence(sample)[:3] + [wire(status=500)]
    result = run("сбой")
    assert result['new_unknown_operations'] and not result['stopped']
    assert post_count(https_mock) == 1
    repeated = run("повтор")
    assert repeated['uploaded'] == 0 and len(repeated['quarantined']) == 1
    assert repeated['files'][0]['status'] == 'OUTCOME_UNKNOWN_QUARANTINED'
    assert post_count(https_mock) == 1


def test_excel_failure_recovers_url_without_upload(sample, https_mock, monkeypatch):
    run, _, tree, doc, _, _, _ = sample
    original = flow.commit_urls

    def fail(*args, **kwargs):
        raise ValidationError("Синтетический отказ записи Excel")

    monkeypatch.setattr(flow, "commit_urls", fail)
    https_mock.responses = sequence(sample)
    result = run("без-ссылки")
    assert result["stopped"] and result["urls_written"] == 0 and post_count(https_mock) == 4
    add_response(tree, json.dumps({"documents": [doc]}).encode(), 1024**2)
    monkeypatch.setattr(flow, "commit_urls", original)
    monkeypatch.setattr(flow, 'check_pdf_permission',
                        lambda *_: pytest.fail('Recovery must not require new upload permission'))
    https_mock.responses = sequence(sample, repeat=True)
    result = run("восстановление")
    assert result["already_confirmed"] == result["urls_written"] == 1, result["errors"]
    assert post_count(https_mock) == 4


def test_missing_number_only_moves_after_consent(sample, https_mock):
    run, _, _, _, _, _, pdf = sample
    missing = pdf / "2026-10-05-Синтетика-999.pdf"
    missing.write_bytes(synthetic_pdf_bytes() + b"\n% another PDF\n")
    run("отмена", "нет")
    assert missing.exists() and not (pdf / "не найдено").exists()
    https_mock.responses = sequence(sample)
    result = run("отправка")
    assert result["uploaded"] == 1, result["errors"]
    assert not missing.exists() and (pdf / "не найдено" / missing.name).exists()


def test_changed_intent_cannot_use_new_key(sample, https_mock):
    run, _, _, _, _, _, pdf = sample
    https_mock.responses = sequence(sample)[:2] + [wire(status=403)]
    run("первый")  # blocked GET, PLANNED intent is retained
    (file,) = pdf.iterdir()
    file.write_bytes(synthetic_pdf_bytes() + b"\n% changed\n")
    result = run("изменённый")
    assert result["uploaded"] == 0 and not post_count(https_mock)
    with Journal(scope.journal_path(), [pdf.parent]) as journal:
        assert len(journal.checkpoints()) == 1


def test_repeated_number_different_dates_uses_correct_excel_row(sample):
    _, preview, _, _, _, excel, _ = sample
    book = load_workbook(excel)
    book.active.append([2, datetime(2026, 9, 22), 'Другой офис', 'Другой подрядчик', '123', None])
    book.save(excel)
    book.close()
    report = preview('повтор-номера-разные-даты')
    file = report['files'][0]
    assert file['category'] == 'MATCHED'
    assert file['row'] == 2
    assert file['folder_id'] == 503
    assert file['ready_by_metadata']
    assert not file['candidate_date_checks']
    assert not file['filename_route_checks']


def test_repeated_number_same_day_different_time_stays_blocked(sample):
    _, preview, _, _, _, excel, _ = sample
    book = load_workbook(excel)
    book.active.append([2, datetime(2026, 10, 5, 19),
                        'Другой офис', 'Другой подрядчик', '123', None])
    book.save(excel)
    book.close()
    file = preview('повтор-номера-одинаковый-день')['files'][0]
    assert file['category'] == 'AMBIGUOUS'
    assert file['folder_id'] is None
    assert not file['ready_by_metadata']


@pytest.mark.parametrize('scoped', [False, True])
def test_discovered_route_preview_dry_run_load_repeat_and_fill(sample, https_mock, tmp_path,
                                                               monkeypatch, scoped):
    """The actual short commands share new routing rules; all writes are synthetic."""
    from pathlib import Path

    _, _, tree, old_doc, nodes, excel, pdf = sample
    profile = next(k for k, (root, _) in PROFILE_ROOTS.items() if root == nodes[0]['id'])
    root = nodes[0]['id']
    label = 'СК' if profile == 'sk' else 'ВК'
    sheet_name = f'Реестр {label}'
    company = 'Компания'
    name = '2026-10-05-Офис-Компания-123.pdf'
    if scoped:
        company = 'ООО "НЕРУД ТРЕЙД ГРУПП"'
        name = '2026-10-05-Офис-НТГ-ПАД-123.pdf'
        nodes = [{**n, 'name': 'Неруд Трейд Групп (ПАД)'} if n['id'] == 501 else n
                 for n in nodes]
        observed = tree.observation
        tree = FolderResolver()
        for node in nodes:
            add_response(tree, json.dumps({'documents': nodes}).encode(), 1024**2,
                         queried_folder=node['id'])
        tree.observation = observed
        monkeypatch.setattr(flow, 'fresh_children', lambda *args: tree.children[503])
    (pdf / old_doc['name']).rename(pdf / name)
    doc = {**old_doc, 'name': name}
    book = Workbook()
    book.active.title = sheet_name
    book.active.append(HEADERS)
    book.active.append([1, datetime(2026, 10, 5), 'Офис', company, '123', None])
    book.save(excel)
    book.close()
    original = excel.read_bytes()
    home = tmp_path / 'home'
    home.mkdir()
    monkeypatch.setattr(Path, 'home', lambda: home)
    results = tmp_path / 'отчёты'
    settings = UserSettings('synthetic', 'synthetic', results_dir=results)
    monkeypatch.setattr(customer_launcher, 'require_settings', lambda: settings)
    monkeypatch.setattr(customer_launcher, 'collect_inputs', lambda command, profile: {
        'excel': str(excel), 'root_url': f'https://lk.sarex.io/documentations/{root}',
        'preview_sheet': sheet_name, **({} if command == 'fill' else {'pdf': str(pdf)})})
    monkeypatch.setattr(profile_workflow, '_profile_tree', lambda *args, **kwargs: (tree, None))
    monkeypatch.setattr('builtins.input', lambda prompt: ('502' if scoped
                                                        else pytest.fail(prompt)))
    assert customer_launcher.main(['-preview', profile]) == 0
    assert excel.read_bytes() == original and not https_mock.sockets
    dictionary, = (home / '.sarex-loader-routes').glob('*.json')
    entry, = json.loads(dictionary.read_text('utf-8'))['routes'].values()
    assert entry['ids'][-1] == 502 and entry['mode'] == ('operator' if scoped else 'automatic')
    monkeypatch.setattr('builtins.input', lambda prompt: ('да' if scoped
                                                        and 'пробного плана?' in prompt
                                                        else pytest.fail(prompt)))
    assert customer_launcher.main(['-load', profile, '--dry-run']) == 0
    assert excel.read_bytes() == original and not https_mock.sockets
    assert 'В пробном плане: 1' in next(
        results.glob('*/ПРОБНЫЙ_ПЛАН.md')).read_text('utf-8')

    monkeypatch.setattr('builtins.input', lambda _: 'да')
    https_mock.responses = sequence((*sample[:3], doc, nodes, excel, pdf))
    assert customer_launcher.main(['-load', profile, '--no-move']) == 0
    assert not https_mock.responses and post_count(https_mock) == 4
    book = load_workbook(excel, read_only=True)
    try:
        assert book.active['F2'].value.endswith('/9000001')
    finally:
        book.close()
    add_response(tree, json.dumps({'documents': [doc]}).encode(), 1024**2)
    assert customer_launcher.main(['-load', profile, '--no-move']) == 0
    assert post_count(https_mock) == 4

    # Simulate the customer selecting another copy of the original registry for Fill.
    excel.write_bytes(original)
    monkeypatch.setattr('builtins.input', lambda prompt: pytest.fail(prompt))
    assert customer_launcher.main(['-fill', profile]) == 0
    assert excel.read_bytes() == original and post_count(https_mock) == 4
    copy, = results.glob(f'*/registry-{profile}.xlsx')
    book = load_workbook(copy, read_only=True)
    try:
        assert book.active['F2'].value.endswith('/9000001')
    finally:
        book.close()


def test_discovery_remembers_designations_and_rechecks_parent(sample):
    from sarex_loader.route_discovery import discover
    from sarex_loader.tree_acceptance import completed_tree

    _, _, tree, _, nodes, excel, _ = sample
    root = nodes[0]['id']
    profile = next(k for k, (i, _) in PROFILE_ROOTS.items() if i == root)
    config = profile_workflow.profile_config(profile, excel,
                                             f'https://lk.sarex.io/documentations/{root}')
    office_path = nodes[1]['path']

    def add(parent, name, identifier, month_id):
        branch = {'id': identifier, 'name': name, 'is_folder': True,
                  'path': f'{parent}.{identifier}'}
        month = {'id': month_id, 'name': '2026-10', 'is_folder': True,
                 'path': f'{branch["path"]}.{month_id}'}
        for node in (branch, month):
            add_response(tree, json.dumps({'documents': [branch, month]}).encode(), 1024**2,
                         queried_folder=node['id'])
            tree.observation['queried_at'][str(node['id'])] = '2026-10-05T12:00:00+00:00'

    add(office_path, 'Компания (МАД)', 600, 601)
    add(office_path, 'Компания (ПАД)', 602, 603)
    assert completed_tree(tree)
    record = {'office': 'Офис', 'contractor': 'ООО "Компания"', 'sheet': 'Реестр',
              'row': 2, 'id_key': '1', 'number': '123', 'date': '2026-10-05',
              'month': '2026-10', 'url_class': 'EMPTY'}
    registry = {'registry_type': profile, 'records': [record], 'status': 'CLEAN', 'issues': []}
    saved, prompts = {}, []

    def choose(prompt):
        prompts.append(prompt)
        return 'https://lk.sarex.io/documentations/600'

    filename = '2026-10-05-Офис-Компания-МАД-123.pdf'
    result, log = discover(config, registry, tree, [(filename, None)], saved, choose)
    proposal, error = result.routes[profile].propose(record)
    assert not error and proposal['discovered_route']['parent_id'] == 600
    assert log[0]['mode'] == 'operator' and len(prompts) == len(saved) == 1
    repeat, log = discover(config, registry, tree, [(filename, None)], saved,
                           lambda prompt: pytest.fail(prompt))
    assert repeat.routes[profile].propose(record) == (proposal, None)
    assert log[0]['mode'] == 'remembered'
    other = filename.replace('МАД', 'ПАД')
    declined, log = discover(config, registry, tree, [(other, None)], saved, lambda _: '')
    assert declined.routes[profile].propose(record)[0] is None
    assert log[0]['mode'] == 'unresolved' and len(saved) == 1
    other_result, _ = discover(config, registry, tree, [(other, None)], saved, lambda _: '602')
    assert other_result.routes[profile].propose(record)[0]['discovered_route']['parent_id'] == 602
    assert len(saved) == 2
    # A user-confirmed ID/path from an old snapshot must not be used if the branch
    # has moved or been deleted. Simulate a changed name in the saved decision.
    for key in saved:
        if 'мад' in key:
            saved[key]['names'][-1] = 'Другая папка'
    changed, log = discover(config, registry, tree, [(filename, None)], saved, lambda _: '')
    assert changed.routes[profile].propose(record)[0] is None and log[0]['mode'] == 'unresolved'
    # A partially read tree can never supply a new working route.
    tree.observation['traversal_status'] = 'INCOMPLETE'
    partial, log = discover(config, registry, tree, [(filename, None)], saved,
                            lambda prompt: pytest.fail(prompt))
    assert partial.routes[profile].propose(record)[0] is None and not log


def test_discovery_can_confirm_scope_for_unqualified_contractor_only(sample):
    from sarex_loader.pdf_route_guard import filename_route_checks
    from sarex_loader.route_discovery import discover

    _, _, tree, _, nodes, excel, _ = sample
    root = nodes[0]['id']
    profile = next(k for k, (i, _) in PROFILE_ROOTS.items() if i == root)
    config = profile_workflow.profile_config(profile, excel,
                                             f'https://lk.sarex.io/documentations/{root}')
    for identifier, scope_name in ((610, 'ПАД'), (620, 'МОСТ')):
        parent = {'id': identifier, 'name': f'Неруд Трейд Групп ({scope_name})',
                  'path': nodes[1]['path'] + f'.{identifier}', 'is_folder': True}
        month = {'id': identifier + 1, 'name': '2026-10', 'path': parent['path'] +
                 f'.{identifier + 1}', 'is_folder': True}
        for node in (parent, month):
            add_response(tree, json.dumps({'documents': [parent, month]}).encode(), 1024**2,
                         queried_folder=node['id'])
            tree.observation['queried_at'][str(node['id'])] = '2026-10-05T12:00:00+00:00'
    row = {'office': 'Офис', 'contractor': 'ООО "НЕРУД ТРЕЙД ГРУПП"', 'sheet': 'Реестр',
           'row': 2, 'id_key': '1', 'number': '123', 'date': '2026-10-05',
           'month': '2026-10', 'url_class': 'EMPTY'}
    registry = {'registry_type': profile, 'records': [row], 'status': 'CLEAN', 'issues': []}
    filename = '2026-10-05-Офис-НТГ-ПАД-123.pdf'
    saved = {}
    assert filename_route_checks(filename, row, root)[0]['code'] == 'PDF_PROJECT_SCOPE_MISMATCH'
    # Even though there is only one matching scoped contractor, the missing scope in
    # Excel must be established by the operator. A different scope cannot be selected.
    replies = iter(['620', '610'])
    chosen, log = discover(config, registry, tree, [(filename, None)], saved,
                           lambda _: next(replies))
    proposal, error = chosen.routes[profile].propose(row)
    assert not error and proposal['discovered_route']['parent_id'] == 610
    assert proposal['discovered_route']['scope'] == ('пад',) and log[0]['mode'] == 'operator'
    assert not filename_route_checks(filename, {**row, 'proposed_folder': proposal}, root)
    assert filename_route_checks(filename.replace('ПАД', 'МОСТ'),
                                 {**row, 'proposed_folder': proposal}, root)
    wrong_row = {**row, 'contractor': 'ООО "НерудТрейдГрупп" (МОСТ)'}
    wrong, _ = discover(config, {**registry, 'records': [wrong_row]}, tree,
                        [(filename, None)], saved, lambda p: pytest.fail(p))
    # The explicitly scoped Excel contractor controls the actual route. The opposing
    # filename still requires separate confirmation on the second level.
    excel_route, error = wrong.routes[profile].propose(wrong_row)
    assert not error and excel_route['discovered_route']['parent_id'] == 620
    assert filename_route_checks(filename, {**wrong_row, 'proposed_folder': excel_route}, root)


def test_discovery_shared_office_accepts_month_link_only_with_confirmation(sample):
    from sarex_loader.route_discovery import discover

    _, _, tree, _, nodes, excel, _ = sample
    root = nodes[0]['id']
    profile = next(k for k, (i, _) in PROFILE_ROOTS.items() if i == root)
    config = profile_workflow.profile_config(profile, excel,
                                             f'https://lk.sarex.io/documentations/{root}')
    path = nodes[0]['path']
    branch = []
    for identifier, name in ((700, '17-Новый офис'), (701, 'Инспекции'), (702, '2026-10')):
        path += f'.{identifier}'
        branch.append({'id': identifier, 'name': name, 'path': path, 'is_folder': True})
    for node in branch:
        add_response(tree, json.dumps({'documents': branch}).encode(), 1024**2,
                     queried_folder=node['id'])
        tree.observation['queried_at'][str(node['id'])] = '2026-10-05T12:00:00+00:00'
    row = {'office': 'Новый офис', 'contractor': 'ООО "Новый подрядчик"', 'sheet': 'Реестр',
           'row': 2, 'id_key': '1', 'number': '123', 'date': '2026-10-05',
           'month': '2026-10', 'url_class': 'EMPTY'}
    registry = {'registry_type': profile, 'records': [row], 'status': 'CLEAN', 'issues': []}
    filename = '2026-10-05-Новый подрядчик-123.pdf'
    saved = {}
    automatic, log = discover(config, registry, tree, [(filename, None)], saved, None)
    assert automatic.routes[profile].propose(row)[0] is None
    assert log[0]['mode'] == 'unresolved' and not saved
    answers = iter(['https://lk.sarex.io/documentations/702', 'да'])
    selected, log = discover(config, registry, tree, [(filename, None)], saved,
                             lambda _: next(answers))
    proposal, error = selected.routes[profile].propose(row)
    assert not error and proposal['discovered_route']['parent_id'] == 701
    assert log[0]['mode'] == 'operator'
    filled, log = discover(config, registry, tree, [(filename, 702)], saved,
                           lambda prompt: pytest.fail(prompt))
    assert filled.routes[profile].propose(row) == (proposal, None)
    assert log[0]['mode'] == 'remembered'


def test_discovery_finds_empty_new_contractor_and_deeper_inspection_branch(sample):
    from sarex_loader.route_discovery import discover
    from sarex_loader.upload_preview import route_details

    _, _, tree, _, nodes, excel, _ = sample
    root = nodes[0]['id']
    profile = next(k for k, (i, _) in PROFILE_ROOTS.items() if i == root)
    config = profile_workflow.profile_config(profile, excel,
                                             f'https://lk.sarex.io/documentations/{root}')

    def add(parent, name, identifier):
        path = f'{parent}.{identifier}'
        node = {'id': identifier, 'name': name, 'path': path, 'is_folder': True}
        add_response(tree, json.dumps({'documents': [node]}).encode(),
                     1024**2, queried_folder=identifier)
        tree.observation['queried_at'][str(identifier)] = '2026-10-05T12:00:00+00:00'
        return path

    office = nodes[1]['path']
    add(office, 'Новый подрядчик', 700)
    grouping = add(office, 'Подрядчики', 701)
    section = add(grouping, 'Раздел', 702)
    company = add(section, 'Глубокая компания', 703)
    inspections = add(company, 'Инспекции', 704)
    add(inspections, '2026-10', 705)
    records = [
        {'office': 'Офис', 'contractor': 'ООО "Новый подрядчик"', 'sheet': 'Реестр',
         'row': 2, 'id_key': '1', 'number': '123', 'date': '2026-10-05',
         'month': '2026-10', 'url_class': 'EMPTY'},
        {'office': 'Офис', 'contractor': 'ООО "Глубокая компания"', 'sheet': 'Реестр',
         'row': 3, 'id_key': '2', 'number': '124', 'date': '2026-10-05',
         'month': '2026-10', 'url_class': 'EMPTY'}]
    registry = {'registry_type': profile, 'records': records, 'status': 'CLEAN', 'issues': []}
    entries = [('2026-10-05-Офис-Новый подрядчик-123.pdf', None),
               ('2026-10-05-Офис-Глубокая компания-124.pdf', None)]
    saved, prompts = {}, []

    def choose(prompt):
        prompts.append(prompt)
        return '704'

    result, log = discover(config, registry, tree, entries, saved, choose)
    assert len(prompts) == 1
    assert [d['mode'] for d in log] == ['automatic', 'operator']
    first = result.routes[profile].propose(records[0])[0]
    detail = route_details(tree, root, first['components'], set())
    assert detail['parent_id'] == 700
    assert detail['naming']['status'] == 'MONTH_NAME_INFERRED'
    assert detail['naming']['name'] == '2026-10'
    assert detail['naming']['anchors_checked'] == 0
    assert result.routes[profile].propose(records[1])[0]['discovered_route']['parent_id'] == 704
    repeated, log = discover(config, registry, tree, entries, saved,
                             lambda prompt: pytest.fail(prompt))
    assert [d['mode'] for d in log] == ['remembered', 'remembered']
    assert repeated.routes[profile].propose(records[1])[0]['components'][-1] == '{month:2026-10}'


def test_missing_static_parent_can_be_replaced_by_confirmed_observed_branch(sample):
    from dataclasses import replace

    from sarex_loader.folder_resolver import FolderRules
    from sarex_loader.route_discovery import prepare

    _, preview, tree, _, _, _, _ = sample
    config = preview.config
    profile = config.registries[0].inspection_type
    root = config.tree.root_ids[0]
    rules = FolderRules(str(root), {'Офис': 'Офис'}, {'Компания': 'Компания'}, 'Инспекции',
                        layouts=({'office': 'Офис', 'contractor': 'Компания',
                                  'components': ['{office}', '{contractor}', 'Старый раздел',
                                                 'Инспекции', '{month}']},))
    config = replace(config, routes={profile: rules})
    record = {'office': 'Офис', 'contractor': 'Компания', 'sheet': 'Реестр',
              'row': 2, 'id_key': '1', 'number': '123', 'date': '2026-10-05',
              'month': '2026-10', 'url_class': 'EMPTY'}
    registry = {'registry_type': profile, 'records': [record], 'status': 'CLEAN', 'issues': []}
    entries = [('2026-10-05-Офис-Компания-123.pdf', None)]
    saved = {}

    class Store:
        @contextmanager
        def locked(self):
            yield saved

    store = Store()
    refused, _ = prepare(config, registry, tree, entries, store, lambda _: '')
    assert 'Старый раздел' in refused.routes[profile].propose(record)[0]['components']
    accepted, log = prepare(config, registry, tree, entries, store, lambda _: '502')
    assert log[0]['mode'] == 'operator'
    proposal = accepted.routes[profile].propose(record)[0]
    assert proposal['components'] == ['Офис', 'Компания', 'Инспекции', '{month:2026-10}']
    assert proposal['discovered_route']['replaces_missing_parent']
    repeated, log = prepare(config, registry, tree, entries, store, lambda p: pytest.fail(p))
    assert log[0]['mode'] == 'remembered'
    assert repeated.routes[profile].propose(record)[0] == proposal


@pytest.mark.parametrize('duplicate', [None, 'excel_month', 'pdf_month'])
def test_third_level_confirmed_date_difference_uses_excel_month_and_no_duplicate(
        sample, https_mock, tmp_path, monkeypatch, duplicate):
    _, preview, tree, old_doc, nodes, excel, pdf = sample
    config = preview.config
    profile = config.registries[0].inspection_type
    root = config.tree.root_ids[0]
    label = 'СК' if profile == 'sk' else 'ВК'
    sheet_name = f'Реестр {label}'
    book = load_workbook(excel)
    book.active.title = sheet_name
    book.save(excel)
    book.close()
    original = excel.read_bytes()
    name = '2026-09-05-Синтетика-123.pdf'
    (pdf / old_doc['name']).rename(pdf / name)
    doc = {**old_doc, 'name': name}
    if duplicate:
        https_mock.responses = []
        if duplicate == 'pdf_month':
            previous_month = {'id': 504, 'name': '2026-09', 'is_folder': True,
                              'path': nodes[-1]['path'].rsplit('.', 1)[0] + '.504'}
            already = {**doc, 'id': 9000002, 'name': '2026-09-05-Другой скан-123.pdf',
                       'path': previous_month['path'] + '.9000002'}
            add_response(tree, json.dumps({'documents': [previous_month, already]}).encode(),
                         1024**2, queried_folder=504)
            tree.observation['queried_at']['504'] = '2026-10-05T12:00:00+00:00'
        else:
            already = {**doc, 'id': 9000002, 'name': '2026-10-05-Другой скан-123.pdf',
                       'path': doc['path'].rsplit('.', 1)[0] + '.9000002'}
            add_response(tree, json.dumps({'documents': [already]}).encode(), 1024**2)
    results = tmp_path / 'реестр-отчёты'
    settings = UserSettings('synthetic', 'synthetic', results_dir=results)
    monkeypatch.setattr(customer_launcher, 'require_settings', lambda: settings)
    monkeypatch.setattr(customer_launcher, 'collect_inputs', lambda *args: {
        'excel': str(excel), 'root_url': f'https://lk.sarex.io/documentations/{root}',
        'pdf': str(pdf), 'preview_sheet': sheet_name})
    monkeypatch.setattr(profile_workflow, 'profile_config', lambda *args: config)
    monkeypatch.setattr(profile_workflow, '_profile_tree', lambda *args, **kwargs: (tree, None))
    prompts = []

    def reply(prompt):
        prompts.append(prompt)
        return 'нет'

    monkeypatch.setattr('builtins.input', reply)
    assert customer_launcher.main(['-load', profile, '--dry-run']) == 0
    assert excel.read_bytes() == original and not https_mock.sockets
    if not duplicate:
        assert any(p.startswith('Подтвердить расхождение дат') for p in prompts)
    prompts.clear()
    # Declining the date discrepancy during a working invocation creates no resource POST.
    assert customer_launcher.main(['-load', profile, '--no-move']) == 0
    assert not https_mock.sockets and excel.read_bytes() == original

    def approve(prompt):
        prompts.append(prompt)
        return 'да'

    monkeypatch.setattr('builtins.input', approve)
    if not duplicate:
        https_mock.responses = sequence((*sample[:3], doc, nodes, excel, pdf))
    assert customer_launcher.main(['-load', profile, '--no-move']) == 0
    assert not https_mock.responses
    if duplicate:
        assert post_count(https_mock) == 0 and excel.read_bytes() == original
        return
    assert post_count(https_mock) == 4
    book = load_workbook(excel, read_only=True)
    try:
        assert book.active['F2'].value.endswith('/9000001')
    finally:
        book.close()
    with Journal(scope.journal_path(), [pdf.parent]) as journal:
        key, = journal.checkpoints()
        operation = journal.operation(key)
        assert operation['bundle_date'].startswith('2026-10-05')
        assert operation['resolved_folder_id'] == 503
        assert operation['approved_date_mismatch'] == {
            'pdf_date': '2026-09-05', 'excel_date': '2026-10-05'}
    last = sorted(results.iterdir())[-1]
    plan_text = (last / 'ПЛАН.md').read_text('utf-8')
    assert 'подтверждены даты PDF 2026-09-05 и Excel 2026-10-05' in plan_text
    add_response(tree, json.dumps({'documents': [doc]}).encode(), 1024**2)
    assert customer_launcher.main(['-load', profile, '--no-move']) == 0
    assert post_count(https_mock) == 4


@pytest.mark.parametrize('same_day', [True, False])
def test_neighbouring_month_duplicate_checks_actual_date(sample, tmp_path, https_mock, same_day):
    _, preview, tree, document, nodes, excel, pdf = sample
    config = preview.config
    profile = config.registries[0].inspection_type
    label = 'СК' if profile == 'sk' else 'ВК'
    sheet = f'Реестр {label}'
    book = load_workbook(excel)
    book.active.title = sheet
    book.save(excel)
    book.close()
    before = excel.read_bytes()
    https_mock.responses = []
    previous_month = {'id': 504, 'name': '2026-09', 'is_folder': True,
                      'path': nodes[-1]['path'].rsplit('.', 1)[0] + '.504'}
    day = '2026-10-05' if same_day else '2026-09-05'
    existing = {**document, 'id': 9000002, 'name': day + '-Другой скан-123.pdf',
                'path': previous_month['path'] + '.9000002'}
    add_response(tree, json.dumps({'documents': [previous_month, existing]}).encode(),
                 1024**2, queried_folder=504)
    tree.observation['queried_at']['504'] = '2026-10-05T12:00:00+00:00'
    from sarex_loader.audit import audit_preview_registry

    report = run_full_preview(config, {profile: [pdf]}, tmp_path / 'соседний-месяц',
                              flat=True, tree_index=tree,
                              preview_registry=audit_preview_registry(config.registries[0], sheet))
    file, = report['files']
    if same_day:
        assert file['remote_document_ids'] == [existing['id']]
        assert 'DOCUMENT_EXISTS_OTHER_INTENT_OR_FOLDER' in file['reasons']
    else:
        assert not file['remote_document_ids']
        https_mock.responses = sequence(sample)
    result = flow.run(config, tree, report, pdf, excel, tmp_path / 'проверка-соседнего',
                      UserSettings('synthetic', 'synthetic'), ask=lambda _: 'да')
    if same_day:
        assert result['uploaded'] == 0 and post_count(https_mock) == 0
        assert excel.read_bytes() == before
    else:
        assert result['uploaded'] == result['urls_written'] == 1
        assert post_count(https_mock) == 4
    assert not https_mock.responses


@pytest.mark.parametrize('send', [True, False])
def test_working_cli_invalidates_only_approved_write(sample, https_mock, tmp_path,
                                                     monkeypatch, send):
    from pathlib import Path
    from types import SimpleNamespace

    _, preview, tree, _, _, excel, pdf = sample
    config = preview.config
    profile = config.registries[0].inspection_type
    root = config.tree.root_ids[0]
    sheet = f'Реестр {"СК" if profile == "sk" else "ВК"}'
    book = load_workbook(excel)
    book.active.title = sheet
    book.save(excel)
    book.close()
    invalidations = []
    tree.cache_to_invalidate = SimpleNamespace(
        invalidate=lambda: invalidations.append(post_count(https_mock)))
    monkeypatch.setattr(profile_workflow, 'profile_config', lambda *args: config)
    monkeypatch.setattr(profile_workflow, '_profile_tree', lambda *args, **kwargs: (tree, None))
    home = tmp_path / 'home'
    home.mkdir()
    monkeypatch.setattr(Path, 'home', lambda: home)
    monkeypatch.setattr(customer_launcher, 'require_settings', lambda: UserSettings(
        'synthetic', 'synthetic', results_dir=tmp_path / 'отчёты'))
    monkeypatch.setattr(customer_launcher, 'collect_inputs', lambda *args: {
        'excel': str(excel), 'pdf': str(pdf), 'preview_sheet': sheet,
        'root_url': f'https://lk.sarex.io/documentations/{root}'})
    monkeypatch.setattr('builtins.input', lambda _: 'да' if send else 'нет')
    https_mock.responses = sequence(sample) if send else []
    assert customer_launcher.main(['-load', profile, '--no-move']) == 0
    assert invalidations == ([0, 4] if send else [])
    assert not https_mock.responses


@pytest.mark.parametrize(('company', 'body', 'conflict'), [
    ('РСУ (ЧГРК)', 'БиДжи-КОС', 'PDF_CONTRACTOR_MISMATCH'),
    ('ООО "Хедмайнер" (ОПВ, ПАД)', 'Хедмайнер-ОВН', 'PDF_PROJECT_SCOPE_MISMATCH'),
])
def test_approved_formerly_protected_discrepancy_uploads_excel_target(
        sample, https_mock, tmp_path, monkeypatch, company, body, conflict):
    from dataclasses import replace

    _, preview, tree, old_doc, nodes, excel, pdf = sample
    config = preview.config
    profile = config.registries[0].inspection_type
    root = config.tree.root_ids[0]
    rules = replace(config.routes[profile], contractors={company: 'Компания'})
    config = replace(config, routes={profile: rules})
    sheet_name = f'Реестр {"СК" if profile == "sk" else "ВК"}'
    book = load_workbook(excel)
    book.active.title = sheet_name
    book.active['D2'] = company
    book.save(excel)
    book.close()
    original = excel.read_bytes()
    filename = f'2026-10-05-{body}-123.pdf'
    (pdf / old_doc['name']).rename(pdf / filename)
    doc = {**old_doc, 'name': filename}
    results = tmp_path / 'approved-discrepancies'
    settings = UserSettings('synthetic', 'synthetic', results_dir=results)
    monkeypatch.setattr(customer_launcher, 'require_settings', lambda: settings)
    monkeypatch.setattr(customer_launcher, 'collect_inputs', lambda *args: {
        'excel': str(excel), 'root_url': f'https://lk.sarex.io/documentations/{root}',
        'pdf': str(pdf), 'preview_sheet': sheet_name})
    monkeypatch.setattr(profile_workflow, 'profile_config', lambda *args: config)
    monkeypatch.setattr(profile_workflow, '_profile_tree', lambda *args, **kwargs: (tree, None))
    https_mock.responses = []
    prompts = []

    def decline(prompt):
        prompts.append(prompt)
        return 'нет'

    monkeypatch.setattr('builtins.input', decline)
    assert customer_launcher.main(['-load', profile, '--no-move']) == 0
    assert any('Принять этот маршрут' in p for p in prompts)
    assert excel.read_bytes() == original and post_count(https_mock) == 0

    monkeypatch.setattr('builtins.input', lambda _: 'да')
    https_mock.responses = sequence((*sample[:3], doc, nodes, excel, pdf))
    assert customer_launcher.main(['-load', profile, '--no-move']) == 0
    assert not https_mock.responses and post_count(https_mock) == 4
    report = sorted(results.iterdir())[-1]
    with ZipFile(report / 'технические-данные.zip') as archive:
        json_name, = [name for name in archive.namelist()
                      if name.endswith('pdf_upload_preview.json') and '-preview/' not in name]
        final = json.loads(archive.read(json_name))
    decision, = final['load_review']['decisions']
    assert conflict in decision['confirmed_discrepancies']
    assert decision['selected']['folder_id'] == 503
    assert decision['selected']['contractor'] == company
    book = load_workbook(excel, read_only=True)
    try:
        assert book.active['F2'].value.endswith('/9000001')
    finally:
        book.close()
    add_response(tree, json.dumps({'documents': [doc]}).encode(), 1024**2)
    assert customer_launcher.main(['-load', profile, '--no-move']) == 0
    assert post_count(https_mock) == 4


@pytest.mark.parametrize('permission', [True, False, None, 'forbidden'])
def test_permission_before_consent(sample, monkeypatch, https_mock, tmp_path, permission):
    run, _, _, _, _, excel, _ = sample
    monkeypatch.setattr(flow, 'check_pdf_permission', actual_pdf_permission)
    before = excel.read_bytes()
    field = {'key': 'pdf', 'file': True, 'can_be_uploaded_by_user': permission}
    https_mock.responses = ([wire(status=403)] if permission == 'forbidden' else
                            [wire({'types': [{'name': 'pdf', 'fields': [field]}]})])
    if permission is True:
        https_mock.responses += sequence(sample)
    prompts = []
    result = run('access', lambda p: prompts.append(p) or 'да')
    assert b'/v1/documents/types' in bytes(https_mock.sockets[0].sent)
    plan = (tmp_path / 'access-approved-plan' / 'ПЛАН.md').read_text(encoding='utf-8')
    assert 'Право записи в конкретную папку' in plan
    if permission is True:
        assert prompts and result['uploaded'] == 1 and post_count(https_mock) == 4
        assert result['access_checks'][0] == 'PDF_TYPE_ALLOWED'
    else:
        code = 'PDF_TYPE_DENIED' if permission is False else 'PDF_TYPE_UNVERIFIED'
        assert not prompts and not post_count(https_mock) and excel.read_bytes() == before
        assert result['errors'][0]['code'] == code
        assert result['run_status'] == 'COMPLETED_WITH_ERRORS'
        assert result['pdf_totals']['failed'] == 1


@pytest.mark.parametrize(('choice', 'approval'), [('2', 'да'), ('все', 'нет'), ('', None)])
def test_choose_only_verified_moves(sample, https_mock, tmp_path, choice, approval):
    from sarex_loader.customer_reports import customer_pdf_csv

    run, _, _, _, _, excel, pdf = sample
    original, = list(pdf.iterdir())
    first = pdf / '2026-10-05-тест-998.pdf'
    original.rename(first)
    second = pdf / '2026-10-05-тест-999.pdf'
    second.write_bytes(synthetic_pdf_bytes() + b'\n% second\n')
    before = excel.read_bytes()
    replies = iter(['0,1', choice] + ([approval] if approval else []))
    result = run('moves', lambda _: next(replies))
    assert next(replies, None) is None
    assert not https_mock.sockets and before == excel.read_bytes()
    plan = json.loads((tmp_path / 'moves-approved-plan' / 'plan.json').read_bytes())
    assert len(plan['moves']) == {'2': 1, 'все': 2, '': 0}[choice]
    assert first.exists()
    if approval == 'да':
        assert not second.exists() and (pdf / 'не найдено' / second.name).exists()
        csv = customer_pdf_csv(result).decode('utf-8-sig')
        assert 'Оставлен на месте' in csv and 'Перемещён' in csv
    else:
        assert second.exists() and not (pdf / 'не найдено').exists()


def test_no_move_suppresses_question_and_keeps_source(sample, tmp_path, https_mock):
    _, preview, tree, _, _, excel, pdf = sample
    missing = pdf / '2026-10-05-тест-999.pdf'
    next(pdf.iterdir()).rename(missing)
    result = flow.run(preview.config, tree, preview('без-переноса'), pdf, excel,
                      tmp_path / 'без-переноса', UserSettings('synthetic', 'synthetic'),
                      no_move=True, ask=lambda _: pytest.fail('No consent needed'))
    assert missing.exists() and not (pdf / 'не найдено').exists()
    assert not result['moves'] and not result['local_move_plan']
    assert not https_mock.sockets


def test_new_parent_does_not_silently_replace_a_configured_route(sample, tmp_path):
    from sarex_loader.route_discovery import discover

    _, preview, tree, old_document, nodes, _, pdf = sample
    config = preview.config
    kind = config.registries[0].inspection_type

    def add(parent, name, identifier):
        path = f'{parent}.{identifier}'
        item = {'id': identifier, 'name': name, 'path': path, 'is_folder': True}
        add_response(tree, json.dumps({'documents': [item]}).encode(),
                     1024**2, queried_folder=identifier)
        tree.observation['queried_at'][str(identifier)] = '2026-10-05T12:00:00+00:00'
        return path

    saved = {}

    def check(label, ask=None):
        def routes(cfg, registry, index, entries):
            return discover(cfg, registry, index, entries, saved, ask)
        report = run_full_preview(config, {kind: [pdf]}, tmp_path / label, flat=True,
                                  tree_index=tree, route_discovery=routes)
        return report['files'][0]

    assert check('old')['folder_id'] == 503
    branch = add(nodes[1]['path'], 'ООО Компания', 710)
    declined = check('decline', lambda prompt: '')
    assert not declined['ready_by_metadata'] and not declined['folder_id'] and not saved
    assert 'AMBIGUOUS_ROUTE' in declined['reasons']
    assert not check('resume')['folder_id']
    questions = []
    chosen = check('new', lambda prompt: questions.append(prompt) or '710')
    assert len(questions) == 1 and '502' in questions[0] and '710' in questions[0]
    assert chosen['parent_id'] == 710 and chosen['naming']['name'] == '2026-10'
    add(branch, '2026-10', 711)
    repeated = check('month', lambda _: pytest.fail('A month is not a new route'))
    assert repeated['folder_id'] == 711 and len(saved) == 1
    add_response(tree, json.dumps({'documents': [old_document]}).encode(), 1024**2)
    duplicate = check('duplicate')
    assert duplicate['remote_document_ids'] == [old_document['id']]
    assert not duplicate['ready_by_metadata']
    add(nodes[1]['path'], 'АО Компания', 720)
    assert 'AMBIGUOUS_ROUTE' in check('third')['reasons']
    assert check('keep', lambda _: '710')['folder_id'] == 711
    assert check('again')['folder_id'] == 711


def test_new_office_using_excel_name_beside_configured_alias(sample):
    from sarex_loader.route_discovery import discover

    _, preview, tree, _, nodes, _, _ = sample
    config = preview.config
    kind = config.registries[0].inspection_type
    path = nodes[0]['path']
    for identifier, name in [(810, '08-Синтетический офис'), (811, 'Компания')]:
        path += f'.{identifier}'
        item = {'id': identifier, 'name': name, 'path': path, 'is_folder': True}
        add_response(tree, json.dumps({'documents': [item]}).encode(),
                     1024**2, queried_folder=identifier)
        tree.observation['queried_at'][str(identifier)] = '2026-10-05T12:00:00+00:00'
    row = {'office': 'Синтетический офис', 'contractor': 'Синтетическая компания',
           'sheet': 'Реестр', 'row': 2, 'id_key': '1', 'number': '123', 'date': '2026-10-05',
           'month': '2026-10', 'url_class': 'EMPTY'}
    registry = {'registry_type': kind, 'records': [row], 'status': 'CLEAN', 'issues': []}
    entries = [('2026-10-05-Синтетика-123.pdf', None)]
    saved = {}
    blocked, _ = discover(config, registry, tree, entries, saved, None)
    assert blocked.routes[kind].propose(row) == (None, 'AMBIGUOUS_ROUTE')
    chosen, _ = discover(config, registry, tree, entries, saved, lambda _: '811')
    assert chosen.routes[kind].propose(row)[0]['components'] == [
        '08-Синтетический офис', 'Компания', '{month:2026-10}']
    repeat, _ = discover(config, registry, tree, entries, saved, None)
    assert repeat.routes[kind].propose(row) == chosen.routes[kind].propose(row)
