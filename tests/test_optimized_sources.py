"""Regression checks for the optimized repeated production safety checks."""

import hashlib
import os
from dataclasses import replace

import pytest

from sarex_loader.api_models import ApiError
from sarex_loader.file_safety import SnapshotGuard
from sarex_loader.journal import fingerprint
from sarex_loader.multipart import MultipartPDF
from sarex_loader.production_scope import ProductionScope
from sarex_loader.safety import ValidationError
from sarex_loader.synthetic_pdf import synthetic_pdf_bytes


def test_approved_plan_is_immutable_and_preserves_exact_hash():
    operations = {'key': {'resolved_path_ids': [1, 2, 3], 'filename': 'sample.pdf'}}
    digest = fingerprint(operations)
    scope = ProductionScope(1, (1,), operations, digest)
    operations['key']['resolved_path_ids'][-1] = 4
    scope.approved['key']['resolved_path_ids'][-1] = 5
    assert scope.approved['key']['resolved_path_ids'] == [1, 2, 3]
    with pytest.raises(TypeError):
        scope.approved.entries['key'] = '{}'
    with pytest.raises(ValidationError, match='план изменён'):
        replace(scope, approved=operations)
    assert replace(scope, quarantined_keys=frozenset({'key'})).approved['key'] == (
        scope.approved['key'])


def test_excel_guard_detects_same_size_change_with_restored_mtime(tmp_path):
    excel = tmp_path / 'реестр.xlsx'
    snapshot = b'original workbook bytes'
    excel.write_bytes(snapshot)
    guard = SnapshotGuard(excel)
    guard.open(snapshot, 1024)
    try:
        guard.verify()
        if os.name == 'nt':
            with pytest.raises(OSError), excel.open('r+b'):
                pass
            guard.verify()
        else:
            info = excel.stat()
            excel.write_bytes(b'changed! workbook bytes')
            os.utime(excel, ns=(info.st_atime_ns, info.st_mtime_ns))
            assert excel.stat().st_size == info.st_size
            with pytest.raises(ValidationError, match='изменился'):
                guard.verify()
    finally:
        guard.close()
    excel.write_bytes(snapshot)
    guard.open(snapshot, 1024)
    try:
        guard.verify()
    finally:
        guard.close()


def test_retained_pdf_verifies_after_stream_and_never_resends(tmp_path):
    pdf = tmp_path / '2026-10-05-тест-123.pdf'
    content = synthetic_pdf_bytes()
    pdf.write_bytes(content)
    with MultipartPDF(tmp_path, pdf, expected_sha256=hashlib.sha256(content).hexdigest(),
                      keep_open=True) as body:
        assert content in b''.join(body.iter_chunks()) and body.complete
        body.finish_stream()
        body.verify_source()
        with pytest.raises(ApiError):
            next(body.iter_chunks())
        if os.name == 'nt':
            with pytest.raises(OSError), pdf.open('r+b'):
                pass
            body.verify_source()
        else:
            info = pdf.stat()
            pdf.write_bytes(content.replace(b'%PDF', b'%pdf', 1))
            os.utime(pdf, ns=(info.st_atime_ns, info.st_mtime_ns))
            with pytest.raises(ApiError):
                body.verify_source()
    pdf.write_bytes(content)


@pytest.mark.skipif(os.name == 'nt', reason='Windows blocks renames of held directories')
def test_guards_detect_parent_replacement(tmp_path):
    parent = tmp_path / 'sources'
    parent.mkdir()
    excel = parent / 'registry.xlsx'
    excel.write_bytes(b'workbook')
    pdf = parent / '2026-10-05-test-1.pdf'
    pdf.write_bytes(synthetic_pdf_bytes())
    guard = SnapshotGuard(excel)
    guard.open(b'workbook', 1024)
    try:
        with MultipartPDF(parent, pdf, keep_open=True) as body:
            parent.rename(tmp_path / 'old')
            parent.mkdir()
            excel.write_bytes(b'workbook')
            pdf.write_bytes(synthetic_pdf_bytes())
            with pytest.raises(ValidationError):
                guard.verify()
            with pytest.raises(ApiError):
                body.verify_source()
    finally:
        guard.close()


def test_pdf_stream_caps_separate_large_file_and_incomplete_batch(tmp_path):
    from sarex_loader.pdf_scan import MAX_PDF_BYTES, MAX_TOTAL_BYTES, scan_pdfs

    assert MAX_PDF_BYTES == 512 * 1024**2
    assert MAX_TOTAL_BYTES == 32 * 1024**3
    content = synthetic_pdf_bytes()
    (tmp_path / '1.pdf').write_bytes(content)
    (tmp_path / '2.pdf').write_bytes(content + b'\n')
    results = {r['filename']: r for r in scan_pdfs(tmp_path, max_pdf_bytes=len(content))}
    assert results['1.pdf']['sha256'] == hashlib.sha256(content).hexdigest()
    assert results['2.pdf']['reason'] == 'EMPTY_OR_OVERSIZED_PDF'
    with pytest.raises(ValidationError, match='общий лимит'):
        list(scan_pdfs(tmp_path, max_total_bytes=2 * len(content)))
    with pytest.raises(ValidationError, match='лимит'):
        list(scan_pdfs(tmp_path, max_pdf_bytes=MAX_PDF_BYTES + 1))
