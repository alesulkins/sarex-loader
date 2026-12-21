"""One persistent operation per approved 99-Тест target, including the original journal."""

import hashlib
import json
import re
from pathlib import Path

from sarex_loader.acceptance_scope import TARGET_PATHS
from sarex_loader.file_safety import read_snapshot
from sarex_loader.journal import fingerprint
from sarex_loader.safety import ValidationError
from sarex_loader.single_test_scope import TEST_DISK_ID, TEST_PARENT_ID, TEST_ROOT_ID
from sarex_loader.synthetic_pdf import synthetic_pdf_bytes

DATES = {TEST_PARENT_ID: '2026-10-05', 7915045: '2026-09-05'}


def state_path():
    return Path.home() / '.sarex-loader-synthetic-test'


def directory(folder):
    if folder not in DATES:
        raise ValidationError('Папка вне тестовой области.')
    # Never change the existing October identity or substitute a fresh ledger.
    return state_path() if folder == TEST_PARENT_ID else state_path() / 'september'


def journal_path(folder=TEST_PARENT_ID):
    return directory(folder) / 'journal'


def pdf_bytes(folder):
    raw = synthetic_pdf_bytes()
    if folder == TEST_PARENT_ID:
        return raw
    # Distinct fixed content, without changing the PDF cross-reference offsets.
    return raw.replace(b'%%EOF', b'% September 2026\n%%EOF')


def manifest(folder=TEST_PARENT_ID):
    try:
        data = json.loads(read_snapshot(directory(folder) / 'manifest.json', 16384))
        if (not isinstance(data, dict) or set(data) != {
                'context', 'operation_key', 'item', 'plan_sha256', 'excel_sha256'}
                or not isinstance(data['item'], dict)
                or data['context'] != {'mode': 'customer-synthetic-test-v1',
                                       'operations': {data['operation_key']: data['item']}}
                or fingerprint(data['context']) != data['plan_sha256']):
            raise ValueError
        return data
    except (ValueError, TypeError, OSError):
        raise ValidationError('Тестовый план недоступен или повреждён. Сброс запрещён.') from None


def validate_item(item):
    folder = item.get('resolved_folder_id')
    if type(folder) is not int or folder not in DATES:
        raise ValidationError('Папка вне тестовой области.')
    day = DATES[folder]
    data = manifest(folder)
    if (item != data['item']
            or tuple(item.get('resolved_path_ids', ())) != TARGET_PATHS[folder]
            or item.get('target_folder_id') != str(TEST_ROOT_ID)
            or item.get('disk_id') != TEST_DISK_ID
            or item.get('status') != 'LOCAL_MATCH'
            or item.get('document_type') != 'pdf' or item.get('file_key') != 'pdf'
            or item.get('customer_test') is not True
            or not re.fullmatch(r'[0-9]{12}', str(item.get('number')))
            or item.get('filename') != f"{day}-SAREX-TEST-{item['number']}.pdf"
            or item.get('bundle_date') != day + 'T12:00:00+03:00'
            or fingerprint(item) != data['operation_key']):
        raise ValidationError('Тестовый документ или цель вне разрешённого плана.')
    pdf = directory(folder) / 'input' / 'pdf' / item['filename']
    raw = read_snapshot(pdf, 8192)
    if raw != pdf_bytes(folder) or hashlib.sha256(raw).hexdigest() != item['pdf_sha256']:
        raise ValidationError('Тестовый PDF изменён.')
    return folder, TARGET_PATHS[folder]


def validate_journal(journal):
    checkpoints = journal.checkpoints()
    if len(checkpoints) != 1:
        raise ValidationError('Нужен неизменный журнал одного тестового PDF.')
    key, = checkpoints
    folder, _ = validate_item(journal.operation(key))
    if journal.path != journal_path(folder) or key != manifest(folder)['operation_key']:
        raise ValidationError('Изменён журнал или ключ тестовой операции.')
