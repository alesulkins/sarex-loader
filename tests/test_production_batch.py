"""Current production entry point, synthetic multi-PDF batches, no real network/history."""

import json
from contextlib import contextmanager
from datetime import datetime

import pytest
from openpyxl import load_workbook

from sarex_loader import production_scope as scope
from sarex_loader import production_upload as flow
from sarex_loader.journal import Journal
from sarex_loader.safety import ValidationError
from sarex_loader.tree_source import add_response
from tests.test_api_client import forbid_network as forbid_network
from tests.test_https_transport import https_mock as https_mock
from tests.test_production_upload import post_count, sequence, wire
from tests.test_production_upload import sample as sample


def batch(sample, count):
    _, _, _, document, _, excel, pdf = sample
    template = (pdf / document['name']).read_bytes()
    documents = [document]
    book = load_workbook(excel)
    for i in range(1, count):
        number = str(123 + i)
        book.active.append([i + 1, datetime(2026, 10, 5), 'Синтетический офис',
                            'Синтетическая компания', number, None])
        name = f'2026-10-05-Синтетика-{number}.pdf'
        # Distinct inert comments, retaining valid xref offsets and EOF envelope.
        (pdf / name).write_bytes(template.replace(b'%%EOF', f'% Fixture {i}\n%%EOF'.encode()))
        identifier = document['id'] + i
        documents.append({**document, 'name': name, 'id': identifier,
                          'path': document['path'].rsplit('.', 1)[0] + f'.{identifier}'})
    book.save(excel)
    book.close()
    return documents


def responses(sample, document, *, repeat=False):
    local = list(sample)
    local[3] = document
    result = sequence(local, repeat=repeat)
    if not repeat:
        bundle = f"synthetic-bundle-{document['id']}"
        result[3] = wire({'id': bundle, 'document_id': None, 'upload_status': 'created'})
        result[5] = wire({'id': bundle, 'upload_status': 'uploaded'})
    return result


def add_remote(tree, documents):
    add_response(tree, json.dumps({'documents': documents}).encode(), 1024**2)


def urls(excel):
    book = load_workbook(excel)
    try:
        return [book.active.cell(r, 6).value for r in range(2, book.active.max_row + 1)]
    finally:
        book.close()


@pytest.mark.parametrize('count', [2, 9])
def test_batch_upload_all_urls_and_repeat_without_post(sample, https_mock, count):
    run, _, tree, _, _, excel, pdf = sample
    documents = batch(sample, count)
    before_pdf = {p.name: p.read_bytes() for p in pdf.iterdir()}
    https_mock.responses = [r for doc in documents for r in responses(sample, doc)]
    result = run('партия')
    assert result['uploaded'] == result['urls_written'] == count, result['errors']
    assert not result['stopped'] and not result['errors']
    assert post_count(https_mock) == 4 * count
    assert urls(excel) == [f"https://lk.sarex.io/documentations/{d['id']}" for d in documents]
    assert all(r['disk_verified'] for r in result['receipts'])
    assert all('upload.example.invalid' not in u for u in urls(excel))
    with Journal(scope.journal_path(), [pdf.parent]) as journal:
        assert len(journal.checkpoints()) == count
        assert {c['document_id'] for c in journal.checkpoints().values()} == {
            d['id'] for d in documents}
    add_remote(tree, documents)
    repeated = run('повтор-партии')
    assert repeated['uploaded'] == repeated['urls_written'] == 0
    assert post_count(https_mock) == 4 * count
    assert {p.name: p.read_bytes() for p in pdf.iterdir()} == before_pdf
    assert not https_mock.responses


def test_confirmed_create_get_failure_does_not_block_independent_pdf(sample, https_mock):
    run, _, tree, _, _, excel, pdf = sample
    documents = batch(sample, 2)
    https_mock.responses = (responses(sample, documents[0])[:-1] + [wire({}, status=503)]
                            + responses(sample, documents[1]))
    result = run('ошибка-проверки-первого')
    assert result['uploaded'] == result['urls_written'] == 1
    assert not result['stopped'] and post_count(https_mock) == 8
    assert result['counts']['verification_pending'] == 1
    assert urls(excel) == [None, f"https://lk.sarex.io/documentations/{documents[1]['id']}"]
    with Journal(scope.journal_path(), [pdf.parent]) as journal:
        assert 'DOCUMENT_CREATED' in {c['state'] for c in journal.checkpoints().values()}
    add_remote(tree, documents)
    https_mock.responses = responses(sample, documents[0], repeat=True)
    repeated = run('восстановление-после-get')
    assert repeated['already_confirmed'] == repeated['urls_written'] == 1
    assert post_count(https_mock) == 8
    assert urls(excel) == [f"https://lk.sarex.io/documentations/{d['id']}" for d in documents]
    assert not https_mock.responses


def test_identical_weak_patterns_approve_as_group_and_do_not_repeat_post(
        sample, https_mock, tmp_path):
    import csv
    import io

    from sarex_loader.audit import audit_preview_registry
    from sarex_loader.dry_run_review import review_preview
    from sarex_loader.upload_preview import run_full_preview
    from sarex_loader.user_settings import UserSettings

    _, preview, tree, _, _, excel, pdf = sample
    config = preview.config
    profile = config.registries[0].inspection_type
    sheet = f'Реестр {"СК" if profile == "sk" else "ВК"}'
    documents = batch(sample, 3)
    book = load_workbook(excel)
    book.active.title = sheet
    book.save(excel)
    book.close()
    report = run_full_preview(config, {profile: [pdf]}, tmp_path / 'group-preview',
                              flat=True, tree_index=tree,
                              preview_registry=audit_preview_registry(config.registries[0], sheet))
    prompts = []

    def approve(prompt):
        prompts.append(prompt)
        return 'да'

    trial = review_preview(report, excel, pdf, ask=approve)
    assert len(prompts) == 1 and 'все перечисленные маршруты' in prompts[0]
    assert trial['counts'] == {'METADATA_MATCH': 3}
    assert {d['confirmation_source'] for d in trial['decisions']} == {'group'}
    assert trial['confirmation_counts'] == {'group': 3, 'accepted_groups': 1}
    prompts.clear()
    declined = review_preview(
        report, excel, pdf,
        ask=lambda prompt: prompts.append(prompt) or 'нет')
    assert len(prompts) == 4 and declined['counts'] == {'ROUTE_DECLINED': 3}
    from sarex_loader.customer_reports import customer_pdf_csv

    table = list(csv.DictReader(io.StringIO(customer_pdf_csv(
        {**report, 'dry_run_review': trial}).decode('utf-8-sig')), delimiter=';'))
    assert list(table[0])[:4] == ['PDF', 'Результат', 'Что делать', 'Причина']
    assert {row['Результат'] for row in table} == {'Готов к планированию'}
    assert {row['Подтверждение маршрута'] for row in table} == {'Подтверждён в группе'}
    assert {row['SharePoint ID'] for row in table} == {'1', '2', '3'}
    prompts.clear()
    https_mock.responses = [r for d in documents for r in responses(sample, d)]
    result = flow.run(config, tree, report, pdf, excel, tmp_path / 'group-load',
                      UserSettings('synthetic', 'synthetic'), ask=approve)
    assert result['uploaded'] == result['urls_written'] == 3
    assert len(prompts) == 2 and 'все перечисленные маршруты' in prompts[0]
    assert post_count(https_mock) == 12
    actual = list(csv.DictReader(io.StringIO(customer_pdf_csv(result).decode('utf-8-sig')),
                                 delimiter=';'))
    assert {row['Результат'] for row in actual} == {'Загружен, URL сохранён'}
    assert {row['ID PDF в Sarex'] for row in actual} == {str(d['id']) for d in documents}
    add_remote(tree, documents)
    repeated = run_full_preview(
        config, {profile: [pdf]}, tmp_path / 'group-repeat-preview',
        flat=True, tree_index=tree,
        preview_registry=audit_preview_registry(config.registries[0], sheet))
    second = flow.run(config, tree, repeated, pdf, excel, tmp_path / 'group-repeat',
                      UserSettings('synthetic', 'synthetic'),
                      ask=lambda prompt: pytest.fail(prompt))
    assert not second['uploaded'] and post_count(https_mock) == 12
    assert not https_mock.responses


@pytest.mark.parametrize('changed', [None, 'pdf', 'excel'])
def test_cli_resume_saved_plan_keeps_choices_and_never_adds_new_pdf(
        sample, https_mock, tmp_path, monkeypatch, changed):
    from pathlib import Path

    from sarex_loader import customer_launcher, profile_workflow
    from sarex_loader.user_settings import UserSettings

    _, preview, tree, _, _, excel, pdf = sample
    config = preview.config
    profile = config.registries[0].inspection_type
    root = config.tree.root_ids[0]
    sheet = f'Реестр {"СК" if profile == "sk" else "ВК"}'
    documents = batch(sample, 3)
    book = load_workbook(excel)
    book.active.title = sheet
    book.save(excel)
    book.close()
    home = tmp_path / 'home'
    home.mkdir()
    monkeypatch.setattr(Path, 'home', lambda: home)
    results = tmp_path / 'reports'
    monkeypatch.setattr(profile_workflow, 'profile_config', lambda *args: config)
    monkeypatch.setattr(profile_workflow, '_profile_tree', lambda *args, **kwargs: (tree, None))
    monkeypatch.setattr(customer_launcher, 'require_settings', lambda: UserSettings(
        'synthetic', 'synthetic', results_dir=results))
    monkeypatch.setattr(customer_launcher, 'collect_inputs', lambda *args: {
        'excel': str(excel), 'pdf': str(pdf), 'preview_sheet': sheet,
        'root_url': f'https://lk.sarex.io/documentations/{root}'})
    prompts = []

    def approve(prompt):
        prompts.append(prompt)
        return 'да'

    monkeypatch.setattr('builtins.input', approve)
    original_stop = flow.stop_after_file

    @contextmanager
    def stop_after_second():
        calls = []

        def stop():
            calls.append(True)
            return len(calls) > 2
        yield stop

    monkeypatch.setattr(flow, 'stop_after_file', stop_after_second)
    https_mock.responses = (responses(sample, documents[0])
                            + responses(sample, documents[1])[:3] + [wire(status=500)])
    assert customer_launcher.main(['-load', profile, '--no-move']) == 3
    monkeypatch.setattr(flow, 'stop_after_file', original_stop)
    first, = results.iterdir()
    saved = first / 'ПЛАН.json'
    data = json.loads(saved.read_text('utf-8'))
    assert set(data['resume']['entries']) == {d['name'] for d in documents}
    assert post_count(https_mock) == 5
    from sarex_loader.load_plan import read_plan

    with pytest.raises(ValidationError, match='другому профилю'):
        read_plan(saved, 'vk' if profile == 'sk' else 'sk')
    damaged = tmp_path / 'повреждённый-план.json'
    data['resume']['entries'][documents[2]['name']]['row']['number'] = '999'
    damaged.write_text(json.dumps(data, ensure_ascii=False))
    with pytest.raises(ValidationError, match='повреждён'):
        read_plan(damaged, profile)
    add_remote(tree, [documents[0]])
    book = load_workbook(excel)
    book.active.append([4, datetime(2026, 10, 5), 'Синтетический офис',
                        'Синтетическая компания', '999', None])
    if changed == 'excel':
        book.active['B4'] = datetime(2026, 10, 6)
    book.save(excel)
    book.close()
    (pdf / '2026-10-05-Синтетика-999.pdf').write_bytes(
        (pdf / documents[0]['name']).read_bytes() + b'\n% New unrelated file')
    if changed == 'pdf':
        target = pdf / documents[2]['name']
        target.write_bytes(target.read_bytes() + b'\n% Edited after plan')
    with Journal(scope.journal_path(), [pdf.parent]) as journal:
        unknown, = [k for k, c in journal.checkpoints().items()
                    if c['state'] == 'OUTCOME_UNKNOWN']
        evidence = journal.operation(unknown), journal.checkpoint(unknown)
    prompts.clear()
    monkeypatch.setattr(customer_launcher, 'collect_inputs',
                        lambda *args: pytest.fail('Resume asked for the original inputs again'))
    https_mock.responses = []
    assert customer_launcher.main(['-load', profile, '--resume-plan', str(saved),
                                   '--dry-run']) == 0
    assert post_count(https_mock) == 5
    if not changed:
        # A cooperative stop packs the only remaining backup in the technical ZIP.
        assert (first / 'технические-данные.zip').exists()
        saved.rename(tmp_path / 'lost.json')
    https_mock.responses = [] if changed else responses(sample, documents[2])
    assert customer_launcher.main(['-load', profile, '--resume-plan', str(saved)]) == 0
    assert not https_mock.responses
    assert post_count(https_mock) == (5 if changed else 9)
    if not changed:
        assert saved.read_bytes() == (tmp_path / 'lost.json').read_bytes()
    assert all(p.startswith('Разрешить этот план') for p in prompts)
    assert urls(excel)[1] is None and urls(excel)[3] is None
    assert (urls(excel)[2] is None) == bool(changed)
    with Journal(scope.journal_path(), [pdf.parent]) as journal:
        assert (journal.operation(unknown), journal.checkpoint(unknown)) == evidence
    if not changed:
        add_remote(tree, [documents[2]])
        assert customer_launcher.main(['-load', profile, '--resume-plan', str(saved)]) == 0
        assert post_count(https_mock) == 9


@pytest.mark.parametrize('change', [
    None, 'pdf', 'excel', 'duplicate', 'remote', 'missing', 'cancel'])
def test_load_saved_dry_run_rechecks_and_reuses_all_operator_choices(
        sample, https_mock, tmp_path, monkeypatch, change):
    from pathlib import Path

    from sarex_loader import customer_launcher, profile_workflow
    from sarex_loader.load_plan import read_plan
    from sarex_loader.user_settings import UserSettings

    _, preview, tree, _, _, excel, pdf = sample
    config = preview.config
    profile = config.registries[0].inspection_type
    root = config.tree.root_ids[0]
    sheet = f'Реестр {"СК" if profile == "sk" else "ВК"}'
    documents = batch(sample, 4)
    book = load_workbook(excel)
    book.active.title = sheet
    book.active.append([5, datetime(2026, 10, 5), 'Синтетический офис',
                        'Синтетическая компания', '124', None])
    book.save(excel)
    book.close()
    for position, name in [(2, '2026-10-05-Отказ-125.pdf'),
                           (3, '2026-10-04-Синтетика-126.pdf')]:
        (pdf / documents[position]['name']).rename(pdf / name)
        documents[position]['name'] = name
    home = tmp_path / 'home'
    home.mkdir()
    monkeypatch.setattr(Path, 'home', lambda: home)
    results = tmp_path / 'reports'
    monkeypatch.setattr(profile_workflow, 'profile_config', lambda *args: config)
    monkeypatch.setattr(profile_workflow, '_profile_tree', lambda *args, **kwargs: (tree, None))
    monkeypatch.setattr(customer_launcher, 'require_settings', lambda: UserSettings(
        'synthetic', 'synthetic', results_dir=results))
    monkeypatch.setattr(customer_launcher, 'collect_inputs', lambda *args: {
        'excel': str(excel), 'pdf': str(pdf), 'preview_sheet': sheet,
        'root_url': f'https://lk.sarex.io/documentations/{root}'})
    answers = iter(['да', 'нет', 'да', '2', 'да'])
    monkeypatch.setattr('builtins.input', lambda _: next(answers))
    original = excel.read_bytes()
    assert customer_launcher.main(['-load', profile, '--dry-run']) == 0
    assert excel.read_bytes() == original and not https_mock.sockets
    assert not scope.journal_path().exists()
    folder, = results.iterdir()
    saved = folder / 'ПРОБНЫЙ_ПЛАН.json'
    plan_bytes = saved.read_bytes()
    plan = read_plan(saved, profile)
    if change is None:
        from sarex_loader.batch_state import TECHNICAL, BatchRun
        from sarex_loader.load_plan import interrupted_plan

        early = tmp_path / 'early'
        (early / TECHNICAL).mkdir(parents=True)
        started = BatchRun(early, profile, excel, pdf, sheet,
                           f'https://lk.sarex.io/documentations/{root}',
                           customer_launcher.require_settings(), create_and_load=False,
                           source_plan=plan, no_move=True)
        started.close()
        state = {**started.state, 'directory': early}
        assert interrupted_plan(state, profile) == plan
        with pytest.raises(ValidationError, match='Исходный план изменился'):
            interrupted_plan({**state, 'source_sha256': '0' * 64}, profile)
    with pytest.raises(ValidationError, match='другому профилю'):
        read_plan(saved, 'vk' if profile == 'sk' else 'sk')
    assert set(plan['entries']) == {documents[i]['name'] for i in (0, 1, 3)}
    assert plan['entries'][documents[1]['name']]['row']['id'] == '5'
    assert plan['entries'][documents[3]['name']]['date_confirmation'] == 'confirmed'
    # A new file has a valid Excel row, but was never selected in the trial plan.
    extra = pdf / '2026-10-05-Синтетика-999.pdf'
    original_target = (pdf / documents[1]['name']).read_bytes()
    extra.write_bytes(original_target if change == 'duplicate' else
                      original_target + b'\n% new independent PDF')
    book = load_workbook(excel)
    book.active.append([6, datetime(2026, 10, 5), 'Синтетический офис',
                        'Синтетическая компания', '999', None])
    if change == 'excel':
        book.active['B6'] = datetime(2026, 10, 6)
    book.save(excel)
    book.close()
    if change == 'pdf':
        (pdf / documents[1]['name']).write_bytes(original_target + b'\n% changed PDF')
    if change == 'missing':
        (pdf / documents[1]['name']).unlink()
    if change == 'remote':
        duplicate = {**documents[1], 'id': 990001,
                     'path': documents[1]['path'].rsplit('.', 1)[0] + '.990001'}
        add_remote(tree, [duplicate])
    accepted = [documents[i] for i in ([3, 0, 1] if change is None else [3, 0])]
    if change == 'cancel':
        accepted = []
    prompts = []

    def final_consent(prompt):
        assert prompt.startswith('Разрешить этот план'), prompt
        prompts.append(prompt)
        return 'нет' if change == 'cancel' else 'да'

    monkeypatch.setattr('builtins.input', final_consent)
    monkeypatch.setattr(customer_launcher, 'collect_inputs', lambda *args: pytest.fail(args))
    https_mock.responses = [r for d in accepted for r in responses(sample, d)]
    assert customer_launcher.main(['-load', profile, '--resume-plan', str(saved)]) == 0
    assert len(prompts) == 1 and not https_mock.responses
    assert post_count(https_mock) == 4 * len(accepted)
    written = urls(excel)
    assert written[1:3] == [None, None] and written[-1] is None
    assert written[0] == (f"https://lk.sarex.io/documentations/{documents[0]['id']}"
                          if accepted else None)
    assert written[3] == (f"https://lk.sarex.io/documentations/{documents[3]['id']}"
                          if accepted else None)
    assert written[4] == (f"https://lk.sarex.io/documentations/{documents[1]['id']}"
                          if change is None else None)
    assert saved.read_bytes() == plan_bytes and len(list(pdf.iterdir())) == (
        4 if change == 'missing' else 5)
    if change is None:
        add_remote(tree, accepted)
        monkeypatch.setattr('builtins.input', lambda prompt: pytest.fail(prompt))
        assert customer_launcher.main(['-load', profile, '--resume-plan', str(saved)]) == 0
        assert post_count(https_mock) == 12


def test_trial_plan_blocks_two_pdfs_selected_for_the_same_excel_inspection(sample, tmp_path):
    from sarex_loader.audit import audit_preview_registry
    from sarex_loader.dry_run_review import review_preview
    from sarex_loader.load_plan import trial_plan
    from sarex_loader.upload_preview import run_full_preview

    _, preview, tree, document, _, excel, pdf = sample
    config = preview.config
    profile = config.registries[0].inspection_type
    sheet = 'Тест'
    (pdf / '2026-10-04-Синтетика-123.pdf').write_bytes(
        (pdf / document['name']).read_bytes() + b'\n% second inspection\n')
    report = run_full_preview(config, {profile: [pdf]}, tmp_path / 'duplicate-review',
                              flat=True, tree_index=tree, verify_contents=True,
                              preview_registry=audit_preview_registry(config.registries[0], sheet))
    review = review_preview(report, excel, pdf, ask=lambda _: 'да')
    assert review['counts'] == {'BLOCKED': 2}
    assert all(d['reasons'] == ['DUPLICATE_SELECTED_INSPECTION'] for d in review['decisions'])
    assert trial_plan(report, review, excel, pdf, profile) is None


def test_resume_requires_same_confirmed_destination_and_sharepoint_row():
    from sarex_loader.load_plan import same_row_and_route

    fields = {'sheet': 'Реестр СК', 'row': 2, 'id': '123', 'number': '42',
              'office': 'ОФ', 'contractor': 'Компания', 'date': '2026-10-05'}
    saved = {'row': fields, 'match_level': 'STRICT', 'folder_id': 44,
             'parent_path': [2066367, 33], 'folder_name': '2026-10',
             'full_path': 'ОФ → Компания → 2026-10'}
    row = {**fields, 'match_level': 'STRICT', 'folder_id': 44,
           'resolved_path_ids': [2066367, 33, 44], 'full_path': saved['full_path']}
    assert same_row_and_route(row, saved)
    assert same_row_and_route({**row, 'row': 9}, saved)
    assert not same_row_and_route({**row, 'id': '124'}, saved)
    assert not same_row_and_route({**row, 'date': '2026-10-06'}, saved)
    assert not same_row_and_route({**row, 'folder_id': 45,
                                   'resolved_path_ids': [2066367, 33, 45]}, saved)
    assert same_row_and_route(row, {**saved, 'folder_id': None})
    assert not same_row_and_route({**row, 'resolved_path_ids': [2066367, 34, 44]}, saved)


def test_batch_excel_failure_reconciles_then_continues(sample, https_mock, monkeypatch):
    run, _, tree, _, _, excel, _ = sample
    documents = batch(sample, 3)
    commit = flow.commit_urls
    calls = []

    def fail_second(*args, **kwargs):
        calls.append(True)
        if len(calls) == 2:
            raise ValidationError('Синтетический отказ записи Excel второго PDF')
        return commit(*args, **kwargs)

    monkeypatch.setattr(flow, 'commit_urls', fail_second)
    https_mock.responses = [r for d in documents[:2] for r in responses(sample, d)]
    result = run('сбой-второй-ссылки')
    assert result['stopped'] and result['urls_written'] == 1
    assert result['pdf_totals']['uploaded'] == 2
    assert result['pdf_totals']['saved'] == result['pdf_totals']['save_errors'] == 1
    assert result['pdf_totals']['unknown'] == 0
    assert result['errors'][0]['stage'] == 'EXCEL_SAVE'
    assert result['errors'][0]['http_status'] is None
    assert result['counts']['problem_files'] == 1
    assert result['counts']['unprocessed'] == 1
    assert next(f for f in result['files'] if f['row'] == 4)['status'] == 'NOT_PROCESSED'
    failed = next(f for f in result['files'] if f['row'] == 3)
    assert failed['status'] == 'UPLOADED_URL_SAVE_FAILED'
    assert failed['remote_document_ids'] == [documents[1]['id']]
    assert post_count(https_mock) == 8
    assert urls(excel) == [f"https://lk.sarex.io/documentations/{documents[0]['id']}", None, None]
    add_remote(tree, documents[:2])
    monkeypatch.setattr(flow, 'commit_urls', commit)
    https_mock.responses = (responses(sample, documents[1], repeat=True)
                            + responses(sample, documents[2]))
    result = run('продолжение-после-сбоя')
    assert result['already_confirmed'] == 1 and result['uploaded'] == 1, result['errors']
    assert result['urls_written'] == 2 and not result['stopped']
    assert post_count(https_mock) == 12
    assert urls(excel) == [f"https://lk.sarex.io/documentations/{d['id']}" for d in documents]


def test_batch_unknown_second_post_never_replayed(sample, https_mock):
    run, _, tree, _, _, excel, pdf = sample
    documents = batch(sample, 3)
    https_mock.responses = (responses(sample, documents[0])
                            + responses(sample, documents[1])[:3] + [wire(status=500)]
                            + responses(sample, documents[2]))
    result = run('неопределенный-второй')
    assert not result['stopped'] and result['new_unknown_operations']
    assert post_count(https_mock) == 9
    assert result['uploaded'] == result['urls_written'] == 2
    assert urls(excel) == [f"https://lk.sarex.io/documentations/{documents[0]['id']}", None,
                           f"https://lk.sarex.io/documentations/{documents[2]['id']}"]
    with Journal(scope.journal_path(), [pdf.parent]) as journal:
        before = journal.checkpoints()
        assert sum(c['state'] == 'OUTCOME_UNKNOWN' for c in before.values()) == 1
        unknown_key, = [k for k,c in before.items() if c['state'] == 'OUTCOME_UNKNOWN']
        evidence = journal.response_candidates(unknown_key)
    add_remote(tree, [documents[0], documents[2]])
    https_mock.responses = []
    repeated = run('повтор-неопределенного')
    assert repeated['uploaded'] == repeated['urls_written'] == 0
    assert len(repeated['quarantined']) == 1
    assert post_count(https_mock) == 9
    assert urls(excel)[1] is None
    with Journal(scope.journal_path(), [pdf.parent]) as journal:
        assert journal.checkpoint(unknown_key) == before[unknown_key]
        assert journal.response_candidates(unknown_key) == evidence


def test_batch_invalid_later_excel_target_blocks_before_first_post(sample, https_mock, monkeypatch):
    run, _, _, _, _, excel, _ = sample
    batch(sample, 2)
    before = excel.read_bytes()
    prepare = flow.prepare_operations

    def invalid_later_target(*args):
        operations, selected = prepare(*args)
        list(selected.values())[-1]['excel_candidates'][0]['id'] = 'incorrect-row-id'
        return operations, selected

    monkeypatch.setattr(flow, 'prepare_operations', invalid_later_target)
    with pytest.raises(ValidationError, match='Строка изменена'):
        run('неверная-вторая-строка')
    assert not post_count(https_mock)
    assert excel.read_bytes() == before


def test_zero_uploads_move_only_preserves_excel(sample, https_mock):
    run, _, _, document, _, excel, pdf = sample
    source = pdf / document['name']
    missing = source.with_name('2026-10-05-Синтетика-999.pdf')
    source.rename(missing)
    before = excel.read_bytes()
    result = run('только-перемещение')
    assert result['uploaded'] == result['urls_written'] == 0
    assert len(result['moves']) == 1 and not post_count(https_mock)
    assert (pdf / 'не найдено' / missing.name).exists() and not missing.exists()
    assert excel.read_bytes() == before


@pytest.mark.parametrize('interrupt', [False, True])
def test_empty_load_keeps_report_without_offering_an_unreadable_plan(
        sample, tmp_path, monkeypatch, https_mock, interrupt):
    from sarex_loader import customer_launcher, profile_workflow
    from sarex_loader.batch_state import STATE, BatchRun, show_interrupted
    from sarex_loader.user_settings import UserSettings

    _, preview, tree, document, _, excel, pdf = sample
    profile = preview.config.registries[0].inspection_type
    root = preview.config.tree.root_ids[0]
    missing = pdf / '2026-10-05-Синтетика-999.pdf'
    (pdf / document['name']).rename(missing)
    original = excel.read_bytes()
    results = tmp_path / 'reports'
    settings = UserSettings('synthetic', 'synthetic', results_dir=results)
    monkeypatch.setattr(profile_workflow, 'profile_config', lambda *args: preview.config)
    monkeypatch.setattr(profile_workflow, '_profile_tree', lambda *a, **k: (tree, None))
    monkeypatch.setattr(customer_launcher, 'require_settings', lambda: settings)
    monkeypatch.setattr(customer_launcher, 'collect_inputs', lambda *args: {
        'excel': excel, 'pdf': pdf, 'preview_sheet': 'Тест',
        'root_url': f'https://lk.sarex.io/documentations/{root}'})
    if interrupt:
        prepare = BatchRun.prepare

        def stop_after_plan(*args, **kwargs):
            prepare(*args, **kwargs)
            raise KeyboardInterrupt

        monkeypatch.setattr(BatchRun, 'prepare', stop_after_plan)
    assert customer_launcher.main(['-load', profile, '--no-move']) == (130 if interrupt else 0)
    report, = results.iterdir()
    assert (report / 'ПЛАН.md').is_file() and (report / 'pdf_upload_preview.csv').is_file()
    assert not (report / 'ПЛАН.json').exists()
    assert 'ПЛАН.json' not in (report / 'ИТОГИ.md').read_text('utf-8')
    assert json.loads((report / STATE).read_bytes())['has_resume_entries'] is False
    assert show_interrupted(settings, profile, ask=pytest.fail) is None
    assert not https_mock.sockets and missing.is_file() and original == excel.read_bytes()


def test_batch_cooperative_stop_and_resume(sample, https_mock, monkeypatch):
    run, _, tree, _, _, excel, _ = sample
    documents = batch(sample, 3)

    @contextmanager
    def stop_after_first():
        calls = []

        def stopped():
            calls.append(True)
            return len(calls) > 1
        yield stopped

    original = flow.stop_after_file
    monkeypatch.setattr(flow, 'stop_after_file', stop_after_first)
    https_mock.responses = responses(sample, documents[0])
    result = run('штатная-остановка')
    assert result['stopped'] and result['uploaded'] == result['urls_written'] == 1
    assert post_count(https_mock) == 4
    add_remote(tree, documents[:1])
    monkeypatch.setattr(flow, 'stop_after_file', original)
    https_mock.responses = [r for d in documents[1:] for r in responses(sample, d)]
    result = run('возобновление')
    assert not result['stopped'] and result['uploaded'] == result['urls_written'] == 2
    assert post_count(https_mock) == 12
    assert urls(excel) == [f"https://lk.sarex.io/documentations/{d['id']}" for d in documents]


def test_interrupted_cli_recovers_full_report_and_offers_saved_plan(
        sample, https_mock, tmp_path, monkeypatch):
    import csv
    from pathlib import Path

    from sarex_loader import customer_launcher, profile_workflow
    from sarex_loader.batch_state import STATE
    from sarex_loader.user_settings import UserSettings

    _, preview, tree, _, _, excel, pdf = sample
    config = preview.config
    profile = config.registries[0].inspection_type
    sheet = f'Реестр {"СК" if profile == "sk" else "ВК"}'
    documents = batch(sample, 3)
    book = load_workbook(excel)
    book.active.title = sheet
    book.save(excel)
    book.close()
    results = tmp_path / 'reports'
    home = tmp_path / 'home'
    home.mkdir()
    monkeypatch.setattr(Path, 'home', lambda: home)
    monkeypatch.setattr(profile_workflow, 'profile_config', lambda *args: config)
    monkeypatch.setattr(profile_workflow, '_profile_tree', lambda *args, **kwargs: (tree, None))
    monkeypatch.setattr(customer_launcher, 'require_settings', lambda: UserSettings(
        'synthetic', 'synthetic', results_dir=results))
    monkeypatch.setattr(customer_launcher, 'collect_inputs', lambda *args: {
        'excel': str(excel), 'pdf': str(pdf), 'preview_sheet': sheet,
        'root_url': f'https://lk.sarex.io/documentations/{config.tree.root_ids[0]}'})
    monkeypatch.setattr('builtins.input', lambda _: 'да')
    execute = flow._execute_batch
    calls = []

    def interrupt_second(*args, **kwargs):
        calls.append(True)
        if len(calls) == 2:
            key, = args[3]
            journal = args[4]
            journal.begin_request(key, 'CREATE_BUNDLE')
            journal.unknown_request(key)
            raise KeyboardInterrupt
        return execute(*args, **kwargs)

    monkeypatch.setattr(flow, '_execute_batch', interrupt_second)
    https_mock.responses = responses(sample, documents[0])
    assert customer_launcher.main(['-load', profile]) == 130
    assert post_count(https_mock) == 4 and urls(excel) == [None] * 3
    old, = results.iterdir()
    assert json.loads((old / STATE).read_text('utf-8'))['status'] == 'INTERRUPTED'
    with (old / 'pdf_upload_preview.csv').open(encoding='utf-8-sig', newline='') as stream:
        rows = {r['PDF']: r for r in csv.DictReader(stream, delimiter=';')}
    assert set(rows) == {d['name'] for d in documents}
    assert rows[documents[0]['name']]['Код статуса'] == 'DOCUMENT_URL_PENDING'
    assert rows[documents[1]['name']]['Код статуса'] == 'OUTCOME_UNKNOWN'
    assert rows[documents[2]['name']]['Код статуса'] == 'NOT_PROCESSED'
    assert all(r['Run ID'] for r in rows.values())
    with Journal(scope.journal_path(), [pdf.parent]) as journal:
        key, = [k for k, c in journal.checkpoints().items() if c['state'] == 'OUTCOME_UNKNOWN']
        evidence = journal.operation(key), journal.checkpoint(key), journal.response_candidates(key)
    # Only the user's visible plan was lost. Keep the original journal untouched.
    original_plan = (old / 'ПЛАН.json').read_bytes()
    (old / 'ПЛАН.json').rename(tmp_path / 'lost.json')
    (pdf / '2026-10-05-Другой-900.pdf').write_bytes(b'%PDF-1.7\n%%EOF')
    monkeypatch.setattr(flow, '_execute_batch', execute)
    add_remote(tree, [documents[0]])
    https_mock.responses = responses(sample, documents[0], repeat=True) + responses(
        sample, documents[2])
    prompts = []

    def choose(prompt):
        prompts.append(prompt)
        return '1' if prompt.startswith('Номер партии') else 'да'

    monkeypatch.setattr('builtins.input', choose)
    monkeypatch.setattr(customer_launcher, 'collect_inputs', lambda *args: pytest.fail(args))
    assert customer_launcher.main(['-load', profile]) == 0
    assert (old / 'ПЛАН.json').read_bytes() == original_plan
    current, = [d for d in results.iterdir() if d != old]
    assert 'Другой-900' not in (current / 'pdf_upload_preview.csv').read_text('utf-8-sig')
    assert len(prompts) == 2 and prompts[1].startswith('Разрешить этот план')
    assert post_count(https_mock) == 8 and not https_mock.responses
    assert urls(excel) == [f"https://lk.sarex.io/documentations/{documents[0]['id']}", None,
                           f"https://lk.sarex.io/documentations/{documents[2]['id']}"]
    assert json.loads((old / STATE).read_text('utf-8'))['status'] == 'CONTINUED'
    with Journal(scope.journal_path(), [pdf.parent]) as journal:
        assert (journal.operation(key), journal.checkpoint(key),
                journal.response_candidates(key)) == evidence


def same_number_batch(sample, *, second_day=6):
    documents = batch(sample, 2)
    *_, excel, pdf = sample
    book = load_workbook(excel)
    book.active['B3'] = datetime(2026, 10, second_day)
    book.active['E3'] = '123'
    book.save(excel)
    book.close()
    name = f'2026-10-{second_day:02d}-Синтетика-Б-123.pdf'
    (pdf / documents[1]['name']).rename(pdf / name)
    documents[1]['name'] = name
    return documents


def test_two_dates_same_number_upload_and_repeat(sample, https_mock):
    run, preview, tree, _, _, excel, _ = sample
    documents = same_number_batch(sample)
    before = preview('даты-превью')
    assert [f['category'] for f in before['files']] == ['MATCHED', 'MATCHED']
    https_mock.responses = [r for d in documents for r in responses(sample, d)]
    result = run('разные-даты')
    assert result['uploaded'] == result['urls_written'] == 2, result['errors']
    assert len(result['checkpoints']) == 2
    assert urls(excel) == [f"https://lk.sarex.io/documentations/{d['id']}" for d in documents]
    add_remote(tree, documents)
    repeated = run('повтор-дат')
    assert repeated['uploaded'] == repeated['urls_written'] == 0
    assert post_count(https_mock) == 8


def test_new_unknown_blocks_related_number_in_same_batch(sample, https_mock):
    run = sample[0]
    documents = same_number_batch(sample)
    https_mock.responses = responses(sample, documents[0])[:3] + [wire(status=500)]
    result = run('изолированный-номер-в-той-же-партии')
    assert not result['stopped'] and not result['uploaded'] and post_count(https_mock) == 1
    assert result['files'][0]['status'] == 'OUTCOME_UNKNOWN'
    assert result['files'][1]['status'] == 'OUTCOME_UNKNOWN_QUARANTINED'
    assert not https_mock.responses


def test_remote_other_day_does_not_block_independent_inspection(sample, https_mock):
    run, _, tree, _, _, excel, _ = sample
    documents = same_number_batch(sample)
    add_remote(tree, documents[:1])
    https_mock.responses = responses(sample, documents[1])
    result = run('один-уже-есть')
    assert result['uploaded'] == result['urls_written'] == 1
    assert urls(excel) == [None, f"https://lk.sarex.io/documentations/{documents[1]['id']}"]
    assert post_count(https_mock) == 4


def test_undated_remote_number_still_blocks_upload(sample, https_mock):
    run, _, tree, _, _, _, _ = sample
    documents = same_number_batch(sample)
    add_remote(tree, [{**documents[0], 'name': 'Синтетика-123.pdf'}])
    result = run('неизвестная-дата-сервера')
    assert result['uploaded'] == 0 and not post_count(https_mock)
    assert all('REMOTE_DOCUMENT_EXISTS' in f['reasons'] for f in result['files'])


def test_same_day_same_number_still_blocks_all(sample, https_mock):
    run = sample[0]
    same_number_batch(sample, second_day=5)
    result = run('одинаковая-дата')
    assert result['uploaded'] == 0 and not post_count(https_mock)
    assert all(f['category'] == 'AMBIGUOUS' for f in result['files'])


def test_legacy_key_recovers_url_and_accepts_another_day(sample, https_mock, monkeypatch):
    run, _, tree, document, _, excel, pdf = sample
    with monkeypatch.context() as old:
        # Simulate rc.9 writing its original key into a NEW disposable journal.
        old.setattr(scope, 'operation_key', scope.legacy_operation_key)
        old.setattr(flow, 'operation_key', scope.legacy_operation_key)

        def cannot_save(*args, **kwargs):
            raise ValidationError('Синтетический отказ сохранения ссылки')
        old.setattr(flow, 'commit_urls', cannot_save)
        https_mock.responses = responses(sample, document)
        first = run('старый-ключ')
        assert first['uploaded'] == 1 and first['urls_written'] == 0
    with Journal(scope.journal_path(), [pdf.parent]) as journal:
        old_key, = journal.checkpoints()
        old_payload = journal.operation(old_key)
    documents = same_number_batch(sample)
    add_remote(tree, documents[:1])
    https_mock.responses = (responses(sample, documents[0], repeat=True)
                            + responses(sample, documents[1]))
    result = run('старый-и-новый-ключи')
    assert result['already_confirmed'] == result['uploaded'] == 1, result['errors']
    assert result['urls_written'] == 2 and post_count(https_mock) == 8
    with Journal(scope.journal_path(), [pdf.parent]) as journal:
        assert len(journal.checkpoints()) == 2
        assert journal.operation(old_key) == old_payload
        assert scope.operation_key(old_payload) not in journal.checkpoints()
    assert urls(excel) == [f"https://lk.sarex.io/documentations/{d['id']}" for d in documents]
    add_remote(tree, documents)
    assert run('повтор-старого-и-нового')['uploaded'] == 0
    assert post_count(https_mock) == 8


def test_new_key_cannot_bypass_existing_legacy_intent(sample, https_mock, monkeypatch):
    run, _, _, document, _, _, pdf = sample
    with monkeypatch.context() as old:
        old.setattr(scope, 'operation_key', scope.legacy_operation_key)
        old.setattr(flow, 'operation_key', scope.legacy_operation_key)
        https_mock.responses = responses(sample, document)[:2] + [wire(status=403)]
        run('старое-намерение')
    with Journal(scope.journal_path(), [pdf.parent]) as journal:
        key, = journal.checkpoints()
        item = journal.operation(key)
        before = journal.checkpoints()
        with pytest.raises(ValidationError, match='ключ'):
            journal.register_production({scope.operation_key(item): item})
        assert journal.checkpoints() == before
    assert not post_count(https_mock)


def test_legacy_unknown_blocks_even_a_different_date(sample, https_mock, monkeypatch):
    run, _, _, document, _, _, pdf = sample
    with monkeypatch.context() as old:
        old.setattr(scope, 'operation_key', scope.legacy_operation_key)
        old.setattr(flow, 'operation_key', scope.legacy_operation_key)
        https_mock.responses = responses(sample, document)[:3] + [wire(status=500)]
        assert run('старый-unknown')['new_unknown_operations']
    with Journal(scope.journal_path(), [pdf.parent]) as journal:
        before = journal.checkpoints()
        key, = before
        evidence = journal.response_candidates(key)
    same_number_batch(sample)
    repeated = run('другие-даты-при-unknown')
    assert repeated['uploaded'] == 0
    assert all(f['status'] == 'OUTCOME_UNKNOWN_QUARANTINED' for f in repeated['files'])
    with Journal(scope.journal_path(), [pdf.parent]) as journal:
        assert journal.checkpoints() == before
        assert journal.response_candidates(key) == evidence
    assert post_count(https_mock) == 1


def test_fill_two_dates_saves_exact_ids_and_repeat_is_empty(sample, tmp_path):
    from sarex_loader.recovery import run_recovery

    _, preview, tree, _, _, excel, _ = sample
    documents = same_number_batch(sample)
    add_remote(tree, documents)
    config = preview.config
    options = dict(tree_index=tree, read_tree=True, require_complete_children=True)
    plan = run_recovery(config, **options)
    assert plan['summary']['MATCHED'] == 2
    backups = tmp_path / 'резервные копии'
    backups.mkdir()
    result = run_recovery(config, **options, output_dir=tmp_path / 'fill-result',
                          write_original=True, backup_dir=backups,
                          expected_plan_sha256=plan['plan_sha256'])
    assert result['urls_written'] == 2
    assert urls(excel) == [f"https://lk.sarex.io/documentations/{d['id']}" for d in documents]
    repeat = run_recovery(config, **options)
    assert repeat['summary']['EXISTING_URL'] == 2 and not repeat['candidates']


@pytest.mark.parametrize('conflict', ['unknown_pdf_date', 'same_excel_day', 'duplicate_remote_day'])
def test_fill_dates_never_hide_unknown_or_ambiguous_candidates(sample, conflict):
    from sarex_loader.recovery import run_recovery

    _, preview, tree, _, _, _, _ = sample
    documents = same_number_batch(sample, second_day=5 if conflict == 'same_excel_day' else 6)
    if conflict == 'unknown_pdf_date':
        documents[0]['name'] = 'Синтетика-123.pdf'
    if conflict == 'duplicate_remote_day':
        documents.append({**documents[0], 'id': 9000010,
                          'path': documents[0]['path'].rsplit('.', 1)[0] + '.9000010',
                          'name': '2026-10-05-Синтетика-Копия-123.pdf'})
    add_remote(tree, documents)
    result = run_recovery(preview.config, tree_index=tree, read_tree=True,
                          require_complete_children=True)
    expected_ambiguous = 1 if conflict == 'duplicate_remote_day' else 2
    assert result['summary']['AMBIGUOUS'] == expected_ambiguous
    assert result['summary']['MATCHED'] == 2 - expected_ambiguous


def test_production_summary_and_plan_hash_reflect_content_error(sample, https_mock):
    run, _, _, _, _, _, pdf = sample
    documents = batch(sample, 2)
    (pdf / documents[1]['name']).write_bytes(b'%PDF-1.7\nMissing EOF\n')
    https_mock.responses = responses(sample, documents[0])
    result = run('ошибка-содержимого')
    assert result['uploaded'] == result['urls_written'] == 1
    assert result['counts']['problem_files'] == 1
    assert result['pdf_totals']['failed'] == 1 and not result['pdf_totals']['skipped']
    assert result['run_status'] == 'COMPLETED_WITH_ERRORS'
    assert result['summary'] == {'UPLOADED_AND_SAVED': 1, 'PDF_CONTENT_ERROR': 1}
    assert result['pdf_content_errors'] == result['counts']['pdf_content_errors'] == 1
    assert 'ready_to_upload' not in result['counts']
    approved = json.loads((pdf.parent.parent / 'ошибка-содержимого-approved-plan'
                           / 'plan.json').read_text())
    assert result['plan_sha256'] == approved['sha256']
    assert result['preview_plan_sha256'] != result['plan_sha256']
    successful = next(f for f in result['files'] if f['status'] == 'UPLOADED_AND_SAVED')
    assert successful['remote_document_ids'] == [documents[0]['id']]
    text = (pdf.parent.parent / 'ошибка-содержимого' / 'PDF_UPLOAD_PREVIEW.md').read_text()
    assert '| Проблемные файлы | 1 |' in text
    assert approved['sha256'] in text


def test_lost_batch_plan_never_expands_to_entire_directory(tmp_path, monkeypatch, https_mock):
    from sarex_loader import batch_state, customer_launcher
    from sarex_loader.user_settings import UserSettings

    monkeypatch.setattr(customer_launcher, 'require_settings', lambda: UserSettings('fake', 'fake'))
    monkeypatch.setattr(batch_state, 'show_interrupted', lambda *args, **kwargs: {
        'directory': tmp_path, 'stage': 'PLAN_READY', 'has_resume_entries': True,
        'plan_sha256': 'a' * 64})
    monkeypatch.setattr(customer_launcher, 'run_profile', lambda *_a, **_kw: pytest.fail())
    assert customer_launcher.main(['-load', 'sk']) == 2
    assert not https_mock.sockets


def test_equal_numeric_and_text_number_cannot_hide_ambiguity(sample, https_mock):
    run, preview, _, _, _, excel, pdf = sample
    book = load_workbook(excel)
    second = [c.value for c in book.active[2]]
    second[0], second[4] = 2, 123
    book.active.append(second)
    book.save(excel)
    book.close()
    report = preview('mixed')
    assert report['files'][0]['category'] == 'AMBIGUOUS'
    assert not report['local_move_plan']
    assert not run('conflict')['uploaded']
    assert not https_mock.sockets and len(list(pdf.iterdir())) == 1
