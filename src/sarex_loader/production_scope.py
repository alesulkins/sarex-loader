"""Explicit SK/VK upload scope, separate from every historical 99-Test exception."""

import json
import re
from collections.abc import Mapping
from dataclasses import dataclass, replace
from datetime import date
from pathlib import Path
from types import MappingProxyType

from sarex_loader.api_models import parse_document
from sarex_loader.folder_resolver import collision_key, safe_component
from sarex_loader.journal import BATCH_CONFIRMATION_POLICY, canonical, fingerprint
from sarex_loader.recursive_gateway import PROFILE_ROOTS
from sarex_loader.safety import ValidationError
from sarex_loader.single_test_scope import TEST_DISK_ID

CONTEXT = {"mode": "production-ledger-v1", "disk_id": TEST_DISK_ID}
PARTIAL_PHASES = {'BUNDLE_CREATED': 'CREATE_BUNDLE', 'FILE_SENT': 'UPLOAD_SINGLE',
                  'FINISHED': 'UPLOAD_FINISH'}


def journal_path():
    # Independent of account, current workbook/path, extraction directory and tree hash.
    # Never fall back to a new path on a lock, malformed file or unknown result.
    return Path.home() / ".sarex-loader-production-journal"


def legacy_operation_key(item):
    """Read compatibility only: never rewrite or re-key existing journal rows."""
    return fingerprint(
        {
            "profile": item["registry_type"],
            "number": item["number"],
            "disk_id": TEST_DISK_ID,
            "mode": CONTEXT["mode"],
        }
    )


def operation_key(item):
    try:
        day = date.fromisoformat(item["bundle_date"][:10]).isoformat()
    except (KeyError, TypeError, ValueError):
        raise ValidationError("Для ключа инспекции нужна корректная дата Excel.") from None
    return fingerprint({"inspection": legacy_operation_key(item), "date": day, "version": 2})


def stored_identity_keys(operations):
    """Index old/new keys without changing any persisted payload or checkpoint."""
    identities = {}
    for key, item in operations.items():
        validate_item(item)
        identity = operation_key(item)
        if key not in {identity, legacy_operation_key(item)} or identity in identities:
            raise ValidationError("Неоднозначные ключи рабочего журнала; нужна ручная сверка.")
        identities[identity] = key
    return identities


def validate_item(item):
    profile = item.get("registry_type")
    root = PROFILE_ROOTS.get(profile, (None,))[0]
    path = item.get("resolved_path_ids", [])
    if (
        item.get("mode") != "production-upload-v1"
        or item.get("status") != "LOCAL_MATCH"
        or item.get("confirmation_policy") != BATCH_CONFIRMATION_POLICY
        or root is None
        or item.get("target_folder_id") != str(root)
        or item.get("disk_id") != TEST_DISK_ID
        or type(path) is not list
        or not path
        or any(type(i) is not int or i < 1 for i in path)
        or len(path) != len(set(path))
        or root not in path
        or path[-1] == root
        or any(
            i in path for i in {2093037, *[r[0] for p, r in PROFILE_ROOTS.items() if p != profile]}
        )
        or path[-1] != item.get("resolved_folder_id")
        or not safe_component(item.get("filename", ""))
        or not item["filename"].lower().endswith(".pdf")
        or not isinstance(item.get("number"), str)
        or not item["number"]
        or not re.fullmatch("[0-9a-f]{64}", item.get("pdf_sha256", ""))
        or item.get("document_type") != "pdf"
        or item.get("file_key") != "pdf"
        or ("registry_row_sha256" in item and (
            not isinstance(item["registry_row_sha256"], str)
            or not re.fullmatch("[0-9a-f]{64}", item["registry_row_sha256"])))
    ):
        raise ValidationError("Рабочий PDF или назначение не прошли проверку области загрузки.")
    if 'approved_date_mismatch' in item:
        from sarex_loader.matching import pdf_calendar_date

        pdf_day = pdf_calendar_date(item['filename'])
        try:
            excel_day = date.fromisoformat(item['bundle_date'][:10]).isoformat()
        except (KeyError, TypeError, ValueError):
            raise ValidationError('Некорректная подтверждённая дата Excel.') from None
        if (pdf_day is None or pdf_day == excel_day or item['approved_date_mismatch'] != {
                'pdf_date': pdf_day, 'excel_date': excel_day}):
            raise ValidationError('Подтверждённое расхождение дат не соответствует PDF и Excel.')
    return root, tuple(path)


def isolated_upload_intents(journal, *, active_key=None):
    """Keep incomplete operations immutable and exclude them from a new plan.

    Every isolated entry must have a valid permanent production identity.
    The currently executing intent alone may progress within its transport.
    A fresh plan may send independent documents after reviewing the quarantine.
    """
    pending = {}
    for key, state in journal.unfinished_states().items():
        if key == active_key and (state == 'IN_FLIGHT' or state in PARTIAL_PHASES):
            continue
        if state != 'OUTCOME_UNKNOWN' and state not in PARTIAL_PHASES:
            raise ValidationError('OUTCOME_UNKNOWN_OR_INCOMPLETE: нужна сверка журнала; '
                                  'POST запрещён.')
        item = journal.operation(key)
        validate_item(item)
        if key not in {operation_key(item), legacy_operation_key(item)}:
            raise ValidationError('Неоднозначный ключ неопределённой операции.')
        pending[key] = item
    return pending


def quarantine_conflicts(item, pending):
    """Block renamed/copied PDFs and changed dates/routes, not only the old key.

    Name and checksum vetoes span profiles. The number veto spans every date
    within its registry. Normalization can only prohibit an operation.
    """
    def text(value):
        return collision_key(value) if isinstance(value, str) else None

    return [key for key, previous in pending.items() if (
        item.get('pdf_sha256') and item['pdf_sha256'] == previous['pdf_sha256']
        or text(item.get('filename')) == text(previous['filename'])
        or item.get('registry_type') == previous['registry_type']
        and (text(previous['number']) in {
            text(item.get('number')), text(item.get('extracted_number'))}
            or isinstance(item.get('number'), str)
            and text(previous['filename']).endswith('-' + text(item['number']) + '.pdf')))]


@dataclass(frozen=True)
class ApprovedOperations(Mapping):
    """Immutable serialized plan; returned operations are independent copies."""

    entries: Mapping

    def __getitem__(self, key):
        return json.loads(self.entries[key])

    def __iter__(self):
        return iter(self.entries)

    def __len__(self):
        return len(self.entries)


@dataclass(frozen=True)
class ProductionScope:
    root_id: int
    root_path: tuple
    approved: Mapping
    plan_sha256: str
    quarantined_keys: frozenset = frozenset()

    def __post_init__(self):
        snapshot = json.loads(canonical(dict(self.approved)))
        if fingerprint(snapshot) != self.plan_sha256:
            raise ValidationError('Рабочий план изменён после подтверждения.')
        object.__setattr__(self, 'approved', ApprovedOperations(
            MappingProxyType({key: canonical(item) for key, item in snapshot.items()})))

    def isolate_failed_upload(self, journal, key, *, source_failed=False):
        """Only isolate one new durable unknown or a locally interrupted PDF."""
        journal._check_writable()
        checkpoint = journal.checkpoint(key)
        state = checkpoint['state']
        partial = (source_failed and state in PARTIAL_PHASES
                   and checkpoint['phase'] == PARTIAL_PHASES[state]
                   and checkpoint['bundle_id'] and checkpoint['document_id'] is None)
        if (journal.path != journal_path()
                or key not in self.approved or journal.operation(key) != self.approved[key]
                or not (state == 'OUTCOME_UNKNOWN' or partial)):
            raise ValidationError('Нельзя подтвердить изоляцию новой операции.')
        pending = isolated_upload_intents(journal)
        if key in self.quarantined_keys or pending.keys() != self.quarantined_keys | {key}:
            raise ValidationError('Появилось другое неопределённое состояние журнала.')
        return replace(self, quarantined_keys=frozenset(pending)), pending

    def validate(self, journal, key):
        if (
            journal.path != journal_path()
            or key not in self.approved
        ):
            raise ValidationError("Рабочий план или журнал изменён после подтверждения.")
        item = journal.operation(key)
        if item != self.approved[key]:
            raise ValidationError("Рабочий план или журнал изменён после подтверждения.")
        root, path = validate_item(item)
        if root != self.root_id or path[: len(self.root_path)] != self.root_path:
            raise ValidationError("Папка находится вне выбранного корня.")
        pending = isolated_upload_intents(journal, active_key=key)
        if (key in self.quarantined_keys or pending.keys() - self.quarantined_keys
                or quarantine_conflicts(item, pending)):
            raise ValidationError('OUTCOME_UNKNOWN: эта отправка запрещена; нужна сверка.')
        return path[-1], path

    def verify_root(self, value):
        doc = parse_document(value)
        if (
            doc.id != self.root_id
            or not doc.is_folder
            or doc.path != ".".join(map(str, self.root_path))
            or doc.name
            != next(name for root, name in PROFILE_ROOTS.values() if root == self.root_id)
        ):
            raise ValidationError("GET не подтвердил выбранный рабочий корень.")
        from sarex_loader.single_test_scope import check_disk

        check_disk(doc.disk_id)
