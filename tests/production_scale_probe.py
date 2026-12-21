"""Explicit 3000-document production-chain probe; synthetic inputs and fake HTTPS only.

Run the full probe with: python -m pytest -q -s tests/production_scale_probe.py -k 3000
Use -k 20 for a short rehearsal of the same probe.
"""

import hashlib
import io
import os
import ssl
import sys
from collections import Counter
from pathlib import Path
from time import perf_counter

import pytest
from openpyxl import load_workbook

from sarex_loader import customer_launcher, profile_workflow
from sarex_loader import production_scope as scope
from sarex_loader import production_upload as flow
from sarex_loader.journal import Journal
from sarex_loader.multipart import MultipartPDF
from sarex_loader.user_settings import UserSettings
from tests.test_api_client import forbid_network as forbid_network
from tests.test_https_transport import https_mock as https_mock
from tests.test_production_batch import add_remote, batch, responses, urls
from tests.test_production_upload import post_count
from tests.test_production_upload import sample as sample


@pytest.mark.parametrize('sample', ['sk', 'vk'], indirect=True)
@pytest.mark.parametrize('count', [20, 3000])
def test_production_batch_scale(sample, https_mock, tmp_path, monkeypatch, count):
    _, preview, tree, _, _, excel, pdf = sample
    config = preview.config
    profile = config.registries[0].inspection_type
    root = config.tree.root_ids[0]
    sheet = 'Реестр СК' if profile == 'sk' else 'Реестр ВК'
    documents = batch(sample, count)
    book = load_workbook(excel)
    try:
        book.active.title = sheet
        from sarex_loader.audit import SHAREPOINT_HEADERS
        for col, header in enumerate(SHAREPOINT_HEADERS[profile], 1):
            book.active.cell(1, col).value = header
        for row in range(2, count + 2, 2):
            cell = book.active.cell(row, 5)
            cell.value = int(cell.value)
        book.save(excel)
    finally:
        book.close()
    before = {p.name: hashlib.sha256(p.read_bytes()).hexdigest() for p in pdf.iterdir()}
    home = tmp_path / 'home'
    home.mkdir()
    results = tmp_path / 'reports'
    monkeypatch.setattr(Path, 'home', lambda: home)
    monkeypatch.setattr(profile_workflow, 'profile_config', lambda *args: config)
    monkeypatch.setattr(profile_workflow, '_profile_tree', lambda *args, **kw: (tree, None))
    monkeypatch.setattr(customer_launcher, 'require_settings', lambda: UserSettings(
        'synthetic', 'synthetic', results_dir=results))
    monkeypatch.setattr(customer_launcher, 'collect_inputs', lambda *args: {
        'excel': str(excel), 'pdf': str(pdf), 'preview_sheet': sheet,
        'root_url': f'https://lk.sarex.io/documentations/{root}'})
    monkeypatch.setattr('builtins.input', lambda _: 'да')
    # Only for the large synthetic benchmark, reuse the real CA context across
    # fake sockets. Small probes and production still build fresh TLS contexts.
    if count == 3000:
        from sarex_loader import api_client, https_transport

        tls_context = api_client._tls_context()
        for module in (api_client, https_transport):
            monkeypatch.setattr(module, '_tls_context', lambda: tls_context)

    def wrap(context, sock, *, server_hostname, do_handshake_on_connect):
        assert context.verify_mode == ssl.CERT_REQUIRED and context.check_hostname
        assert context.minimum_version >= ssl.TLSVersion.TLSv1_2
        assert context.keylog_filename is None
        assert server_hostname == 'api.sarex.io' and not do_handshake_on_connect
        return sock

    monkeypatch.setattr(https_mock, 'wrap', wrap)
    monkeypatch.setattr(sys, '__stdout__', io.StringIO())
    https_mock.responses = [r for doc in sorted(documents, key=lambda d: d['name'])
                            for r in responses(sample, doc)]
    calls = Counter()
    # Windows also uses MultipartPDF during the initial locked scan. POSIX scans
    # through a directory fd. Both must open exactly one upload stream per PDF.
    scans, streams = Counter(), Counter()
    original_init = MultipartPDF.__init__

    def checked_pdf(self, root, path, **kwargs):
        original_init(self, root, path, **kwargs)
        if kwargs.get('keep_open'):
            streams[path.name, kwargs.get('expected_sha256')] += 1
        else:
            scans[path.name, self.sha256] += 1

    monkeypatch.setattr(MultipartPDF, '__init__', checked_pdf)
    for module, attribute, label in (
        (flow, 'read_snapshot', 'excel_snapshot_reads'),
        (scope, 'fingerprint', 'scope_fingerprints'),
        (Journal, 'checkpoints', 'full_checkpoint_reads'),
        (Journal, 'unfinished_states', 'unsafe_state_queries'),
        (Journal, 'identifier_used', 'duplicate_identifier_queries'),
    ):
        original = getattr(module, attribute)

        def counted(*args, original=original, label=label, **kwargs):
            calls[label] += 1
            if label == 'scope_fingerprints' and len(args[0]) == count:
                calls['full_approved_plan_hashes'] += 1
            return original(*args, **kwargs)

        monkeypatch.setattr(module, attribute, counted)
    actual = []
    original_run = flow.run

    def recorded(*args, **kwargs):
        started = perf_counter()
        report = original_run(*args, **kwargs)
        actual.append((report, perf_counter() - started))
        return report

    monkeypatch.setattr(flow, 'run', recorded)
    started = perf_counter()
    assert customer_launcher.main(['-load', profile, '--no-move']) == 0
    elapsed = perf_counter() - started
    report, execution = actual[0]
    assert report['uploaded'] == report['urls_written'] == count, report['errors'][:10]
    assert not report['errors'] and not report['stopped'] and not https_mock.responses
    assert post_count(https_mock) == 4 * count
    assert urls(excel) == [f"https://lk.sarex.io/documentations/{d['id']}" for d in documents]
    assert len(report['receipts']) == 1 and report['receipts'][0]['disk_verified']
    expected = Counter(before.items())
    assert streams == expected
    assert scans == (expected if os.name == 'nt' else Counter())
    calls.update(multipart_full_checks=streams.total(), initial_locked_scans=scans.total())
    with Journal(scope.journal_path(), [pdf.parent]) as journal:
        checkpoints = journal.checkpoints()
        assert len(checkpoints) == count
        assert {c['state'] for c in checkpoints.values()} == {'DOCUMENT_VERIFIED'}
        assert {c['document_id'] for c in checkpoints.values()} == {d['id'] for d in documents}
        assert not journal.unfinished_states()
    print(f'SCALE {profile} upload={count} post={4 * count} elapsed={elapsed:.2f}s '
          f'production={execution:.2f}s counters={dict(calls)}', flush=True)
    add_remote(tree, documents)
    started = perf_counter()
    assert customer_launcher.main(['-load', profile, '--no-move']) == 0
    repeat = perf_counter() - started
    report, _ = actual[1]
    assert report['uploaded'] == report['urls_written'] == 0
    assert not report['errors'] and not report['stopped']
    assert not https_mock.responses and post_count(https_mock) == 4 * count
    assert streams == expected
    assert {p.name: hashlib.sha256(p.read_bytes()).hexdigest() for p in pdf.iterdir()} == before
    assert urls(excel) == [f"https://lk.sarex.io/documentations/{d['id']}" for d in documents]
    print(f'SCALE {profile} repeat={repeat:.2f}s post=0; ALL CONFIRMED', flush=True)
