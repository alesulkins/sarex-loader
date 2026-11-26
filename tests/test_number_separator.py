"""Individual number errors must never abort a batch or select a truncated number."""

import json
from datetime import datetime
from pathlib import Path

import pytest
from openpyxl import load_workbook

from sarex_loader.folder_resolver import FolderRules
from sarex_loader.gateway_import import GatewaySearchIndex
from sarex_loader.gateway_models import parse_gateway_search_documents
from sarex_loader.local_moves import move_plan
from sarex_loader.matching import InspectionIndex, NumberSuffixGuard, build_match_report
from sarex_loader.messages import describe
from sarex_loader.recovery import run_recovery
from sarex_loader.run_results import execute_with_reports
from sarex_loader.user_settings import UserSettings
from tests.test_api_client import forbid_network as forbid_network
from tests.test_https_transport import https_mock as https_mock
from tests.test_production_batch import add_remote, batch, responses, urls
from tests.test_production_upload import post_count
from tests.test_production_upload import sample as sample


def matching(numbers, filenames, *, kind='sk', separator='-', other_numbers=(), explicit=None):
    def registry(values, profile):
        return dict(file='synthetic.xlsx', registry_type=profile, status='CLEAN',
                    sha256='synthetic', issues=[], records=[
                        dict(sheet='Тест', row=i + 2, id_key=str(i + 1), number=n,
                             office='Офис', contractor='Компания', date='2026-10-05',
                             month='2026-10', url_class='EMPTY') for i, n in enumerate(values)])

    rules = FolderRules('1', {'Офис': 'Офис'}, {'Компания': 'Компания'}, 'Инспекции')
    other = 'vk' if kind == 'sk' else 'sk'
    index = InspectionIndex([registry(numbers, kind), registry(other_numbers, other)],
                            {kind: rules, other: rules})
    entries = [dict(filename=name, reason=None, identity=[1, i + 1, 24, 0, 0],
                    local_path='/synthetic/' + name, sha256=None, size=24)
               for i, name in enumerate(filenames)]
    return build_match_report(index, entries, kind, separator, explicit)


@pytest.mark.parametrize('kind', ['sk', 'vk'])
@pytest.mark.parametrize('suffix', ['12-34', ' 12-34', '12- 34', '12-   34'])
def test_compound_number_is_skipped_not_truncated_or_moved(kind, suffix):
    bad = '2026-10-05-Синтетика-' + suffix + '.pdf'
    good = '2026-10-05-Синтетика-34.pdf'
    absent = '2026-10-05-Синтетика-999.pdf'
    report = matching(['12-34', '34'], [bad, good, absent], kind=kind)
    rejected, matched, missing = report['files']
    assert rejected['category'] == 'INVALID_FILENAME'
    assert rejected['number'] is rejected['candidate_group'] is rejected['proposed_path'] is None
    assert 'NUMBER_SEPARATOR_CONFLICT' in rejected['reasons']
    assert matched['category'] == 'MATCHED' and matched['number'] == '34'
    assert missing['category'] == 'NOT_FOUND'
    assert [m['filename'] for m in move_plan(report['files'])] == [absent]


@pytest.mark.parametrize('number', ['12.34', '12_34', '12–34', '0012'])
def test_supported_punctuation_and_leading_zeros_keep_exact_match(number):
    report = matching(['broken-number', '7/1', number], [f'scan-{number}.pdf'])
    assert report['files'][0]['category'] == 'MATCHED'
    assert report['files'][0]['number'] == number


def test_slash_is_never_guessed_as_underscore_or_dot():
    report = matching(['7/1'], ['scan-7_1.pdf', 'scan-7.1.pdf'])
    assert all(f['category'] == 'NOT_FOUND' for f in report['files'])
    assert move_plan(report['files']) == []


def test_other_registry_does_not_block_current_profile():
    report = matching(['34'], ['scan-12-34.pdf'], other_numbers=['12-34'])
    assert report['files'][0]['category'] == 'MATCHED'


@pytest.mark.parametrize('separator,number,name', [
    ('_', '12_34', 'scan_12_34.pdf'),
    (' - №', '12 - №34', 'scan - №12 - №34.pdf'),
    ('--', '12--34', 'scan--12--34.pdf'),
])
def test_configured_separator_still_rejects_only_affected_pdf(separator, number, name):
    report = matching([number, '34'], [name, 'scan' + separator + '34.pdf'],
                      separator=separator)
    assert report['files'][0]['category'] == 'INVALID_FILENAME'
    assert report['files'][1]['category'] == 'MATCHED'


@pytest.mark.parametrize('number,name', [
    ('A-34', 'scan-a-34.pdf'),
    ('12-34', 'scan-１２-34.pdf'),
])
def test_normalization_can_only_block_a_compound_suffix(number, name):
    assert NumberSuffixGuard([number], '-').matches(name)
    assert not NumberSuffixGuard([number], '-').matches('scan-34.pdf')


def test_explicit_mapping_cannot_silently_allow_separator_conflict():
    report = matching(['12-34'], ['scan-34.pdf'], explicit={'scan-34.pdf': '12-34'})
    assert report['files'][0]['category'] == 'INVALID_FILENAME'
    assert 'NUMBER_SEPARATOR_CONFLICT' in report['files'][0]['reasons']


def append_rows(excel, numbers):
    book = load_workbook(excel)
    try:
        for number in numbers:
            book.active.append([book.active.max_row, datetime(2026, 10, 5),
                                'Синтетический офис', 'Синтетическая компания', number, None])
        book.save(excel)
    finally:
        book.close()


def test_real_upload_entry_point_skips_compound_continues_batch_and_replays(sample, https_mock):
    run, preview, tree, _, _, excel, pdf = sample
    documents = batch(sample, 2)
    append_rows(excel, ['12-34', '34', '7/1'])
    bad = pdf / '2026-10-05-Синтетика-12-34.pdf'
    data = (pdf / documents[0]['name']).read_bytes().replace(b'%%EOF', b'% Rejected\n%%EOF')
    bad.write_bytes(data)
    before = {p.name: p.read_bytes() for p in pdf.iterdir()}
    result = preview('разделитель')
    assert result['counts']['ready_by_metadata'] == 2
    assert result['local_move_plan'] == []
    blocked = next(f for f in result['files'] if f['filename'] == bad.name)
    assert blocked['category'] == 'INVALID_FILENAME' and blocked['folder_id'] is None
    assert blocked['status'] == 'NUMBER_SEPARATOR_CONFLICT'
    assert result['counts']['number_format_conflicts'] == 1
    assert describe('NUMBER_SEPARATOR_CONFLICT') in blocked['reason_description']
    https_mock.responses = [r for doc in documents for r in responses(sample, doc)]
    uploaded = run('партия-с-разделителем')
    assert uploaded['uploaded'] == uploaded['urls_written'] == 2
    assert post_count(https_mock) == 8
    assert urls(excel)[2:] == [None, None, None]
    assert not (pdf / 'не найдено').exists()
    add_remote(tree, documents)
    repeated = run('повтор-партии-с-разделителем')
    assert repeated['uploaded'] == 0 and post_count(https_mock) == 8
    assert {p.name: p.read_bytes() for p in pdf.iterdir()} == before
    assert not https_mock.responses


def test_fill_continues_and_never_uses_compound_document_for_short_number(sample, tmp_path):
    _, preview, tree, document, _, excel, _ = sample
    append_rows(excel, ['12-34', '34'])
    compound = {**document, 'id': 9000002, 'name': '2026-10-05-Синтетика-12-34.pdf',
                'path': document['path'].rsplit('.', 1)[0] + '.9000002'}
    add_remote(tree, [document, compound])
    report = run_recovery(preview.config, read_tree=True, tree_index=tree,
                          require_complete_children=True)
    assert report['summary']['MATCHED'] == 1
    assert report['summary']['NUMBER_SEPARATOR_CONFLICT'] == 2
    assert {r['reason'] for r in report['row_issues']} == {'NUMBER_SEPARATOR_CONFLICT'}
    backup = tmp_path / 'резервные копии'
    backup.mkdir()
    applied = run_recovery(preview.config, read_tree=True, tree_index=tree,
                           require_complete_children=True, write_original=True,
                           backup_dir=backup, output_dir=tmp_path / 'fill-результат',
                           expected_plan_sha256=report['plan_sha256'])
    assert applied['urls_written'] == 1
    assert urls(excel) == [f"https://lk.sarex.io/documentations/{document['id']}", None, None]
    issues = (tmp_path / 'fill-результат' / 'recovery_issues.csv').read_text('utf-8-sig')
    assert describe('NUMBER_SEPARATOR_CONFLICT') in issues
    repeated = run_recovery(preview.config, read_tree=True, tree_index=tree)
    assert repeated['summary']['EXISTING_URL'] == 1 and not repeated['candidates']
    assert 'NUMBER_SEPARATOR_CONFLICT' in json.dumps(repeated)


def test_legacy_gateway_candidates_never_accept_truncated_number(sample):
    _, preview, _, document, nodes, _, _ = sample
    compound = {**document, 'id': 9000002, 'name': '2026-10-05-Синтетика-12-34.pdf',
                'path': document['path'].rsplit('.', 1)[0] + '.9000002'}
    parsed = parse_gateway_search_documents(json.dumps({'documents': [
        *nodes, document, compound]}).encode())
    kind = preview.config.registries[0].inspection_type
    index = GatewaySearchIndex(parsed, kind, preview.config.tree.root_ids[0], '-', {},
                               registry_numbers=['123', '12-34', '34'])
    assert not index.document_groups[index.lookup(kind, 503, '123')]['ambiguous']
    assert index.document_groups[index.lookup(kind, 503, '34')]['ambiguous']
    assert index.issues == [{'document_id': 9000002, 'code': 'NUMBER_SEPARATOR_CONFLICT'}]


def test_customer_reports_expose_separate_status_count_and_reason(sample, tmp_path):
    _, preview, tree, document, _, excel, pdf = sample
    append_rows(excel, ['12-34'])
    bad = pdf / '2026-10-05-Синтетика-12-34.pdf'
    bad.write_bytes((pdf / document['name']).read_bytes())

    def worker(command, profile, excel, root_url, results, settings, **kwargs):
        from sarex_loader.upload_preview import run_full_preview

        output = results / 'preview'
        report = run_full_preview(preview.config, {profile: [pdf]}, output,
                                  flat=True, plan_moves=True, tree_index=tree)
        for file in report['files']:
            print(file['filename'] + ': ' + file['reason_description'])
        report['output_directory'] = str(output)
        return report

    kind = preview.config.registries[0].inspection_type
    report = execute_with_reports(worker, 'preview', kind, excel, 'synthetic',
                                  tmp_path / 'reports', UserSettings('synthetic', 'synthetic'),
                                  pdf=pdf)
    root = Path(report['output_directory'])
    assert 'Нестандартный номер инспекции: 1' in (root / 'ИТОГИ.md').read_text()
    assert describe('NUMBER_SEPARATOR_CONFLICT') in (root / 'PDF_UPLOAD_PREVIEW.md').read_text()
    assert 'NUMBER_SEPARATOR_CONFLICT' in (root / 'pdf_upload_preview.csv').read_text('utf-8-sig')
    assert 'Файл пропущен и остаётся на месте.' in (root / 'журнал.txt').read_text()
