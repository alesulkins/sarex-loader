"""General pre-PDF quarantine, using only fresh synthetic journals and mock HTTPS."""

import hashlib
import json
from dataclasses import replace
from pathlib import Path

import pytest
from openpyxl import load_workbook

from sarex_loader import production_scope as scope
from sarex_loader import production_upload as flow
from sarex_loader.journal import Journal, fingerprint
from sarex_loader.safety import ValidationError
from sarex_loader.single_test_transport import SingleTestHTTPSTransport
from tests.test_api_client import forbid_network as forbid_network
from tests.test_https_transport import https_mock as https_mock
from tests.test_production_batch import add_remote, batch, responses, urls
from tests.test_production_upload import post_count, sequence, wire
from tests.test_production_upload import sample as sample


def unresolved(sample, https_mock):
    https_mock.responses = sequence(sample)[:3] + [wire(status=500)]
    result = sample[0]('initial-unknown')
    assert result['stopped'] and post_count(https_mock) == 1
    with Journal(scope.journal_path(), [sample[-1].parent]) as journal:
        key, = journal.checkpoints()
        evidence = (journal.operation(key), journal.checkpoint(key),
                    journal.response_candidates(key))
    return key, evidence, result


def test_resume_independent_pdf_and_repeat_preserves_unknown(sample, https_mock):
    run, _, tree, _, _, excel, pdf = sample
    key, evidence, failed = unresolved(sample, https_mock)
    assert failed['errors'][0]['code'] == 'SERVER_ERROR'
    assert failed['errors'][0]['stage'] == 'CREATE_BUNDLE'
    assert failed['errors'][0]['http_status'] == 500
    assert 'HTTP 500' in failed['files'][0]['reason_description']
    documents = batch(sample, 3)
    https_mock.responses = [r for d in documents[1:] for r in responses(sample, d)]
    result = run('independent-batch')
    assert result['uploaded'] == result['urls_written'] == 2
    assert not result['stopped']
    assert result['counts']['quarantined_operations'] == 1
    assert urls(excel)[0] is None and all(urls(excel)[1:])
    assert post_count(https_mock) == 9
    out = Path(result['output_directory'])
    assert (out/'ТРЕБУЕТ_СВЕРКИ.md').exists()
    plan = json.loads((out.parent/(out.name+'-approved-plan')/'plan.json').read_text())
    assert plan['quarantined'][0]['operation_key'] == key
    assert key not in plan['operations']
    with Journal(scope.journal_path(), [pdf.parent]) as journal:
        assert (journal.operation(key), journal.checkpoint(key),
                journal.response_candidates(key)) == evidence
    add_remote(tree, documents[1:])
    result = run('independent-repeat')
    assert result['uploaded'] == 0 and post_count(https_mock) == 9
    assert not https_mock.responses


@pytest.mark.parametrize('change', ['rename', 'date', 'route', 'number', 'content', 'profile'])
def test_changed_identity_cannot_bypass_quarantine(sample, https_mock, change):
    key, evidence, _ = unresolved(sample, https_mock)
    item = json.loads(json.dumps(evidence[0]))
    if change == 'rename':
        item['filename'] = '2026-10-05-ДругоеИмя-123.pdf'
    elif change == 'date':
        item['bundle_date'] = '2026-10-06T12:00:00+03:00'
        item['filename'] = item['filename'].replace('10-05', '10-06')
        item['pdf_sha256'] = 'b'*64
    elif change == 'route':
        item['resolved_folder_id'] = 700
        item['resolved_path_ids'][-1] = 700
    elif change == 'number':
        item['number'] = '777'
        item['filename'] = item['filename'].replace('123', '777')
    elif change == 'content':
        item['pdf_sha256'] = 'b'*64
    else:
        other = 'vk' if item['registry_type'] == 'sk' else 'sk'
        old_root = int(item['target_folder_id'])
        root = scope.PROFILE_ROOTS[other][0]
        item.update(registry_type=other, target_folder_id=str(root),
                    resolved_path_ids=[root if i==old_root else i
                                       for i in item['resolved_path_ids']])
    with Journal(scope.journal_path(), [sample[-1].parent]) as journal:
        before = journal.checkpoints()
        with pytest.raises(ValidationError, match='OUTCOME_UNKNOWN'):
            journal.register_production({scope.operation_key(item): item})
        assert journal.checkpoints() == before
        assert (journal.operation(key), journal.checkpoint(key),
                journal.response_candidates(key)) == evidence


def test_unknown_file_cannot_move_when_removed_from_excel(sample, https_mock):
    run, _, _, _, _, excel, pdf = sample
    key, evidence, _ = unresolved(sample, https_mock)
    book = load_workbook(excel)
    book.active['E2'] = '999'
    book.save(excel)
    book.close()
    result = run('unknown-now-absent')
    assert result['files'][0]['status'] == 'OUTCOME_UNKNOWN_QUARANTINED'
    assert not result['moves'] and not (pdf/'не найдено').exists()
    assert post_count(https_mock) == 1


def test_unknown_only_repeat_leaves_database_bytes_unchanged(sample, https_mock):
    unresolved(sample, https_mock)
    database = scope.journal_path()/'journal.sqlite'
    before = hashlib.sha256(database.read_bytes()).hexdigest()
    result = sample[0]('unknown-only')
    assert not result['uploaded'] and not result['urls_written']
    assert hashlib.sha256(database.read_bytes()).hexdigest() == before
    assert post_count(https_mock) == 1


@pytest.mark.parametrize('phase,candidate', [
    ('CREATE_BUNDLE', True), ('UPLOAD_SINGLE', False), ('UPLOAD_FINISH', False),
    ('CREATE_DOCUMENT', False),
])
def test_later_or_identified_unknown_still_blocks_entire_run(sample, https_mock, phase, candidate):
    _, preview, tree, _, _, _, pdf = sample
    batch(sample, 2)
    report = preview('prepare')
    with Journal(scope.journal_path(), [pdf.parent]) as journal:
        operations, _ = flow.prepare_operations(sample_config(sample), tree, report, pdf, journal)
        journal.register_production(operations)
        key = next(iter(operations))
        for step in ['CREATE_BUNDLE', 'UPLOAD_SINGLE', 'UPLOAD_FINISH', 'CREATE_DOCUMENT']:
            journal.begin_request(key, step)
            if step == phase:
                if candidate:
                    journal.record_response_candidates(key, step, {'id':'synthetic-candidate'})
                journal.unknown_request(key)
                break
            journal.confirm_request(key, **({'bundle_id':'synthetic-bundle'}
                                           if step=='CREATE_BUNDLE' else {}))
        before = journal.checkpoints()
    with pytest.raises(ValidationError, match='OUTCOME_UNKNOWN'):
        sample[0]('still-blocked')
    assert post_count(https_mock) == 0
    with Journal(scope.journal_path(), [pdf.parent]) as journal:
        assert journal.checkpoints() == before


def sample_config(sample):
    # The fixture closes over its synthetic config; prepare_operations needs only
    # the chosen root. No customer config, account or live source is consulted.
    from types import SimpleNamespace
    root = sample[2].observation['root_ids'][0]
    return SimpleNamespace(tree=SimpleNamespace(root_ids=(root,)))


def test_transport_requires_reviewed_quarantine_and_rejects_own_unknown(sample, https_mock):
    key, evidence, _ = unresolved(sample, https_mock)
    documents = batch(sample, 2)
    _, preview, tree, _, _, _, pdf = sample
    report = preview('prepare-other')
    with Journal(scope.journal_path(), [pdf.parent]) as journal:
        operations, _ = flow.prepare_operations(sample_config(sample), tree, report, pdf, journal)
        journal.register_production(operations)
        root = tree.observation['root_ids'][0]
        scope_without_consent = scope.ProductionScope(root, tree.documents[root].path_ids,
                                                      operations, fingerprint(operations))
        other, = operations
        with pytest.raises(ValidationError, match='OUTCOME_UNKNOWN'):
            SingleTestHTTPSTransport.for_batch(journal, other, confirmed=True,
                                               production=scope_without_consent)
        approved = replace(scope_without_consent, quarantined_keys=frozenset({key}))
        SingleTestHTTPSTransport.for_batch(journal, other, confirmed=True, production=approved)
        own = replace(approved, approved={key:evidence[0]},
                      plan_sha256=fingerprint({key:evidence[0]}))
        with pytest.raises(ValidationError, match='OUTCOME_UNKNOWN'):
            SingleTestHTTPSTransport.for_batch(journal, key, confirmed=True, production=own)
    assert documents and post_count(https_mock) == 1


def test_declining_plan_never_sends_other_files(sample, https_mock):
    unresolved(sample, https_mock)
    batch(sample, 2)
    result = sample[0]('decline-isolated', 'нет')
    assert result['cancelled'] and result['uploaded'] == 0
    assert post_count(https_mock) == 1


def test_new_unknown_is_not_automatically_covered_by_old_consent(sample, https_mock):
    old_key, _, _ = unresolved(sample, https_mock)
    batch(sample, 3)
    _, preview, tree, _, _, _, pdf = sample
    report = preview('new-plan')
    with Journal(scope.journal_path(), [pdf.parent]) as journal:
        operations, _ = flow.prepare_operations(sample_config(sample), tree, report, pdf, journal)
        journal.register_production(operations)
        first, second = operations
        root = tree.observation['root_ids'][0]
        approved = scope.ProductionScope(root, tree.documents[root].path_ids, operations,
                                         fingerprint(operations), frozenset({old_key}))
        journal.begin_request(first, 'CREATE_BUNDLE')
        journal.unknown_request(first)
        with pytest.raises(ValidationError, match='OUTCOME_UNKNOWN'):
            SingleTestHTTPSTransport.for_batch(journal, second, confirmed=True,
                                               production=approved)
    assert post_count(https_mock) == 1


def test_fresh_error_log_has_safe_code_stage_and_http_status(sample, https_mock, capsys):
    _, _, result = unresolved(sample, https_mock)
    text = capsys.readouterr().out
    assert 'CREATE_BUNDLE' in text and 'HTTP 500' in text and 'SERVER_ERROR' in text
    assert result['files'][0]['filename'] in text
    assert 'SYNTHETIC-TOKEN' not in text and 'Authorization:' not in text
