"""Customer upload: reviewed fresh routes, permanent intents and the shared uploader."""

import hashlib
import json
import os
import sys
from collections import Counter, defaultdict
from contextlib import ExitStack, nullcontext, redirect_stdout
from types import SimpleNamespace

from sarex_loader import interaction
from sarex_loader.api_client import ApiSettings, SarexClient
from sarex_loader.api_models import ApiError
from sarex_loader.cooperative_stop import stop_after_file
from sarex_loader.customer_reports import FOLDER_FAILURES, load_totals, run_status
from sarex_loader.excel_commit import commit_urls
from sarex_loader.excel_copy import URLUpdate, make_url_copy
from sarex_loader.excel_io import PREVIEW_FILE_BYTES
from sarex_loader.file_safety import SnapshotGuard, read_snapshot
from sarex_loader.folder_resolver import FolderResolver, collision_key
from sarex_loader.gateway_retry import GetRetrier
from sarex_loader.gateway_tree import gateway_login
from sarex_loader.gateway_tree_policy import GatewayTreeReadPolicy
from sarex_loader.https_transport import ReadOnlyHTTPSTransport
from sarex_loader.journal import BATCH_CONFIRMATION_POLICY, Journal, fingerprint
from sarex_loader.load_plan import entry_for, write_visible_plan
from sarex_loader.local_moves import choose_moves, execute_moves
from sarex_loader.matching import NumberSuffixGuard, pdf_calendar_date, pdf_dates_may_match
from sarex_loader.messages import describe
from sarex_loader.pdf_route_guard import destination_check, filename_route_checks
from sarex_loader.pdf_scan import scan_pdfs
from sarex_loader.preview_messages import explain_file
from sarex_loader.production_scope import (
    PARTIAL_PHASES,
    ProductionScope,
    isolated_upload_intents,
    journal_path,
    operation_key,
    quarantine_conflicts,
    stored_identity_keys,
)
from sarex_loader.profile_auth import use_settings
from sarex_loader.read_only_policy import DOCUMENTATION_BASE, ReadOnlyPolicy
from sarex_loader.reports import _write_bundle, literal
from sarex_loader.safety import ValidationError
from sarex_loader.single_test_scope import TEST_DISK_ID
from sarex_loader.tree_acceptance import operational_tree
from sarex_loader.tree_source import add_response
from sarex_loader.upload_preview import preview_payloads
from sarex_loader.upload_workflow import _execute_batch


def check_pdf_permission(settings, root_id):
    """The documented GET grants evidence about the file type only, never a folder ACL."""
    try:
        with use_settings(settings), gateway_login() as provider:
            policy = ReadOnlyPolicy((root_id,), allow_document_types=True)
            client = SarexClient(ApiSettings(DOCUMENTATION_BASE, ('https://api.sarex.io',)),
                                 token_provider=provider, read_only_network_enabled=True,
                                 transport=ReadOnlyHTTPSTransport(policy, confirmed=True))
            types = client.get_document_types()
    except (ApiError, OSError, ValidationError):
        # A denied GET itself is not evidence that a specific write was denied.
        return 'PDF_TYPE_UNVERIFIED'
    pdf_types = [t for t in types if t.name == 'pdf']
    if len(pdf_types) != 1:
        return 'PDF_TYPE_UNVERIFIED'
    fields = [f for f in pdf_types[0].fields if f.key == 'pdf']
    if len(fields) == 1 and fields[0].file is True:
        if fields[0].can_upload is True:
            return 'PDF_TYPE_ALLOWED'
        if fields[0].can_upload is False:
            return 'PDF_TYPE_DENIED'
    return 'PDF_TYPE_UNVERIFIED'


def confirm(plan, path, *, ask=input, content=None):
    if (channel := interaction.current.get()) is not None:
        if not content or read_snapshot(path, 64 * 1024**2) != content:
            raise ValidationError('Содержимое плана изменилось. Повторите проверку.')
        return channel.ask('plan', (plan, path, content.decode('utf-8'))) is True
    # The normal worker output is redirected to the log. Consent stays on the terminal.
    with redirect_stdout(sys.__stdout__):
        print("План загрузки: " + str(path))
        print(
            f"PDF к обработке: {len(plan['operations'])}; "
            f"перемещений в «не найдено»: {len(plan['moves'])}."
        )
        print("SHA-256 плана: " + plan["sha256"])
        if plan.get('create_and_load'):
            print(f"Папок месяцев: {len(plan['folders'])}; PDF после их создания: "
                  f"{len(plan['deferred_files'])}.")
        if plan.get('quarantined'):
            print(f"Изолировано прежних неопределённых операций: {len(plan['quarantined'])}. "
                  'Они не будут повторены; список — в плане.')
        if plan.get('quarantined_folders'):
            print(f"Изолировано папок месяцев: {len(plan['quarantined_folders'])}. "
                  'Их PDF и создание исключены из отправки.')
        return (
            ask(
                "Разрешить этот план: загрузку PDF, запись URL в переданный Excel "
                "и указанные локальные перемещения"
                + (", включая создание перечисленных месяцев" if plan.get('create_and_load')
                   else "") + "? Введите «да»: "
            ).strip()
            == "да"
        )


def _update(candidate, identifier):
    return URLUpdate(
        candidate["sheet"],
        candidate["row"],
        candidate["id"],
        candidate["number"],
        f"https://lk.sarex.io/documentations/{identifier}",
    )


def _reason(file, reason):
    file["reasons"] = list(dict.fromkeys([*file["reasons"], reason]))
    file["status"] = "PDF_CONTENT_ERROR" if file.get("pdf_content_error") else "UPLOAD_SKIPPED"
    file["status_description"] = (describe("PDF_CONTENT_ERROR")
                                  if file.get("pdf_content_error") else "Пропущен")
    file["reason_description"] = explain_file(file) if file["reasons"] else ""


def prepare_operations(config, index, report, pdf, journal, *, contents=None, resume_entries=None):
    """No network or mutations. Hash one PDF at a time and retain every independent error."""
    if contents is None:
        filenames = (None if resume_entries is None else {
            f['filename'] for f in report['files']
            if f['status'] not in {'RESUME_ALREADY_HAS_URL', 'RESUME_PLAN_CHANGED'}})
        contents = {f["filename"]: f for f in scan_pdfs(pdf, filenames=filenames)}
    hashes = Counter(f["sha256"] for f in contents.values() if f["sha256"])
    checkpoints = journal.checkpoints()
    pending = isolated_upload_intents(journal)
    recorded = {key: journal.operation(key) for key in checkpoints}
    existing_keys = stored_identity_keys(recorded)
    history, remote_by_name = defaultdict(set), defaultdict(set)
    review = report.get('load_review')
    if review:
        for key, item in recorded.items():
            if checkpoints[key]['state'] != 'PLANNED':
                profile = item['registry_type']
                history[profile, collision_key(item['filename'])].add(key)
                history[profile, item['pdf_sha256']].add(key)
        for document in index.documents.values():
            if not document.is_folder:
                remote_by_name[collision_key(document.name)].add(document.path_ids[-2])
    operations, selected = {}, {}
    conflicting_keys = set()
    for file in report["files"]:
        if file['status'] in {'RESUME_ALREADY_HAS_URL', 'RESUME_PLAN_CHANGED'}:
            continue
        content = contents.get(file["filename"])
        if not content or content["reason"] or content["identity"] != file["identity"]:
            file['pdf_content_error'] = (content or {}).get('reason') or 'PDF_CHANGED'
            file['execution_error'] = True
            file['reasons'] = [r for r in file['reasons'] if r != 'PDF_CONTENT_NOT_VERIFIED']
            _reason(file, file['pdf_content_error'])
            continue
        file["reasons"] = [r for r in file["reasons"] if r != "PDF_CONTENT_NOT_VERIFIED"]
        file['pdf_sha256'] = content['sha256']
        if resume_entries is not None and content['sha256'] != resume_entries[
                file['filename']]['sha256']:
            _reason(file, 'RESUME_PLAN_CHANGED')
            continue
        if hashes[content["sha256"]] > 1:
            _reason(file, "DUPLICATE_SHA256")
        conflicts = quarantine_conflicts({**file, 'pdf_sha256': content['sha256']}, pending)
        if conflicts:
            _reason(file, 'OUTCOME_UNKNOWN_QUARANTINED')
            file.update(status='OUTCOME_UNKNOWN_QUARANTINED',
                        status_description=describe('OUTCOME_UNKNOWN_QUARANTINED'),
                        ready_to_upload=False, ready_by_metadata=False,
                        quarantined_operation_keys=conflicts)
            continue
        if (file['category'] == 'MATCHED' and len(file['excel_candidates']) == 1
                and file.get('folder_status') == 'MONTH_CREATION_REQUIRED'
                and set(file['reasons']) == {'MONTH_CREATION_REQUIRED'}):
            candidate = file['excel_candidates'][0]
            identity = operation_key({
                'registry_type': file['registry_type'], 'number': candidate['number'],
                'bundle_date': candidate['date']})
            previous = history[file['registry_type'], collision_key(file['filename'])] | history[
                file['registry_type'], content['sha256']]
            if (identity in existing_keys or previous
                    or remote_by_name[collision_key(file['filename'])]):
                _reason(file, 'DOCUMENT_EXISTS_OTHER_INTENT_OR_FOLDER')
        if (
            file["category"] != "MATCHED"
            or len(file["excel_candidates"]) != 1
            or not file["folder_id"]
            or set(file["reasons"]) - {"REMOTE_DOCUMENT_EXISTS"}
        ):
            continue
        candidate = file["excel_candidates"][0]
        if review:
            evidence = {**candidate, 'proposed_folder': {
                'discovered_route': candidate.get('discovered_route')}}
            target = index.documents[file['folder_id']]
            check = destination_check(config.tree.root_ids[0], evidence, target.path_ids)
            if check:
                _reason(file, check['code'])
                continue
            discrepancies = {c['code'] for c in filename_route_checks(
                file['filename'], evidence, config.tree.root_ids[0])}
            if ((candidate['match_level'] != 'STRICT' or discrepancies)
                    and (file.get('route_confirmation') != 'confirmed'
                         or not discrepancies <= set(file.get('confirmed_discrepancies', ())))):
                _reason(file, 'MANUAL_CONFIRMATION_REQUIRED')
                continue
        pdf_day = pdf_calendar_date(file['filename'])
        excel_day = candidate['date'][:10]
        if pdf_day != excel_day and (not review or file.get('date_confirmation') != 'confirmed'
                                     or pdf_day is None):
            _reason(file, 'PDF_EXCEL_DATE_CONFLICT')
            continue
        item = {
            "mode": "production-upload-v1",
            "status": "LOCAL_MATCH",
            "confirmation_policy": BATCH_CONFIRMATION_POLICY,
            "registry_type": file["registry_type"],
            "number": candidate["number"],
            "target_folder_id": str(config.tree.root_ids[0]),
            "disk_id": TEST_DISK_ID,
            "resolved_folder_id": file["folder_id"],
            "resolved_path_ids": list(index.documents[file["folder_id"]].path_ids),
            "filename": file["filename"],
            "pdf_sha256": content["sha256"],
            "document_type": "pdf",
            "file_key": "pdf",
            "bundle_date": candidate["date"][:10] + "T12:00:00+03:00",
        }
        if pdf_day != excel_day:
            item['approved_date_mismatch'] = {'pdf_date': pdf_day, 'excel_date': excel_day}
        identity = operation_key(item)
        key = existing_keys.get(identity, identity)
        if review:
            profile = item['registry_type']
            duplicates = (history[profile, collision_key(item['filename'])]
                          | history[profile, item['pdf_sha256']]) - {key}
            other_folders = remote_by_name[collision_key(item['filename'])] - {file['folder_id']}
            if duplicates or other_folders:
                _reason(file, 'DOCUMENT_EXISTS_OTHER_INTENT_OR_FOLDER')
                continue
            previous_item = recorded.get(key)
            if (previous_item is None or 'registry_row_sha256' in previous_item
                    or file['registry_selection'] == 'operator'
                    or file['route_confirmation'] == 'confirmed'):
                item['registry_row_sha256'] = fingerprint(
                    {'sheet': candidate['sheet'], 'sharepoint_id': candidate['id']})
        if key in operations or key in conflicting_keys:
            if key in operations:
                _reason(selected.pop(key), "Неоднозначная инспекция в плане загрузки.")
                del operations[key]
            conflicting_keys.add(key)
            _reason(file, "Неоднозначная инспекция в плане загрузки.")
            continue
        previous = checkpoints.get(key)
        if previous and recorded[key] != item:
            _reason(file, "Инспекция уже зарегистрирована с другим PDF или назначением.")
            continue
        remote = set(file["remote_document_ids"])
        own = {previous["document_id"]} if previous and previous["document_id"] else set()
        if remote - own:
            _reason(file, "REMOTE_DOCUMENT_EXISTS")
            continue
        if previous and previous["state"] != "PLANNED" and remote != own:
            _reason(file, "Ранее созданный документ не подтверждён свежим деревом.")
            continue
        operations[key], selected[key] = item, file
    return operations, selected


def fresh_children(config, index, folder, provider):
    metadata = {}
    raw = GetRetrier().fetch(
        GatewayTreeReadPolicy(config.tree.disk_id, folder, config.tree.max_response_bytes),
        provider,
        metadata,
    )
    if metadata.get("header_next_page_hint"):
        raise ValidationError("TREE_PAGINATION_UNSUPPORTED")
    fresh = FolderResolver()
    add_response(fresh, raw, config.tree.max_response_bytes, queried_folder=folder)
    if fresh.documents[folder] != index.documents[folder] or set(
        index.children.get(folder, {})
    ) - set(fresh.children.get(folder, {})):
        raise ValidationError("TREE_SNAPSHOT_CHANGED: изменилась папка или исчезли её дети.")
    return fresh.children.get(folder, {})


def _verify_month_pdfs(pdf, deferred, plan):
    """Recheck only the consented sources that justify this specific month."""
    expected = {f['filename']: f for f in deferred
                if (f.get('parent_id'), f['month']) == (plan['parent_id'], plan['month'])
                and f['status'] == 'MONTH_CREATION_REQUIRED'}
    if not expected:
        raise ValidationError('Нет подтверждённых PDF для этой папки.')
    current = {f['filename']: f for f in scan_pdfs(pdf, filenames=set(expected))}
    for name, file in expected.items():
        content = current.get(name)
        if (not content or content['reason'] or content['identity'] != file['identity']
                or content['sha256'] != file['pdf_sha256']):
            raise ValidationError('PDF изменился перед созданием папки.')


def run(config, index, report, pdf, excel, output, settings, *, no_move=False, ask=input,
        visible_plan=None, before_write=None, resume_plan=None, create_and_load=False,
        batch_run=None):
    from sarex_loader.folder_ledger import FolderLedger
    from sarex_loader.folder_ledger import journal_path as folder_journal_path
    from sarex_loader.production_folders import finish as finish_folders
    from sarex_loader.production_folders import observe_new_months, prepare_plans

    if not operational_tree(index):
        raise ValidationError("Нужен завершённый обход корня без ошибок GET и пропущенных веток.")
    protected = [excel.parent, pdf, journal_path()]
    snapshot = read_snapshot(excel, PREVIEW_FILE_BYTES)
    if hashlib.sha256(snapshot).hexdigest() != report["registry_sources"][0]["sha256"]:
        raise ValidationError("Excel изменился после расчёта маршрутов.")
    result = {
        "uploaded": 0,
        "already_confirmed": 0,
        "urls_written": 0,
        "errors": [],
        "stopped": False,
        "cancelled": False,
        "receipts": [],
        "moves": [],
        "folders": [],
        "quarantined": [],
        "new_unknown_operations": [],
        "new_partial_operations": [],
        "quarantined_folders": [],
        "resume_missing": [],
    }
    if batch_run is not None:
        report['run_id'] = result['run_id'] = batch_run.state['run_id']
    if create_and_load and not settings.allow_folder_creation:
        raise ValidationError('Для --create-and-load сначала включите -folders on.')
    resume_entries = resume_plan['entries'] if resume_plan is not None else None
    if resume_entries is not None:
        result['resume_missing'] = sorted(resume_entries.keys() - {
            f['filename'] for f in report['files']})
    attempted = set()
    kind, = (r.inspection_type for r in config.registries)
    number_guard = NumberSuffixGuard(report.get('compound_numbers', {}).get(kind, ()),
                                     config.separator)
    backup = output.parent / (output.name + "-backups")
    sheet_options = {}
    if 'preview_sheet' in report:
        from sarex_loader.dry_run_review import review_load

        with redirect_stdout(sys.__stdout__):
            selection = review_load(report, excel, pdf, ask=ask, resume_entries=resume_entries)
        sheet_options = {'selected_sheet': selection['sheet'], 'profile': selection['profile']}
    with Journal(journal_path(), [excel.parent, pdf]) as journal, ExitStack() as stack:
        folder_ledger = None

        def quarantine_folders():
            if folder_ledger is None:
                return
            result['quarantined_folders'] = []
            for key in sorted(folder_ledger.quarantined_keys):
                previous = folder_ledger.operation(key)
                if previous['root_id'] != config.tree.root_ids[0]:
                    continue
                checkpoint = folder_ledger.checkpoint(key)
                result['quarantined_folders'].append({**previous, **checkpoint})
                for file in report['files']:
                    if file['status'] in {'UPLOADED_AND_SAVED', 'UPLOADED_URL_SAVE_FAILED',
                                         'DOCUMENT_URL_PENDING', 'DOCUMENT_VERIFICATION_PENDING'}:
                        continue
                    folder = file.get('folder_id')
                    parent = (index.documents[folder].path_ids[-2] if folder
                              else file.get('parent_id'))
                    path = (index.documents[folder].path_ids if folder
                            else file.get('parent_path') or [])
                    if ((parent, file.get('month')) == (previous['parent_id'], previous['month'])
                            or checkpoint['document_id'] in path):
                        _reason(file, 'FOLDER_OUTCOME_UNKNOWN')
                        file.update(category='INVALID_REGISTRY_DATA',
                                    status='FOLDER_OUTCOME_UNKNOWN',
                                    status_description=describe('FOLDER_OUTCOME_UNKNOWN'),
                                    ready_by_metadata=False, ready_to_upload=False)
                        if batch_run is not None and batch_run.state['stage'] == 'PLAN_READY':
                            batch_run.file(file)

        def record_folder(outcome):
            if batch_run is not None:
                recorded = outcome
                if outcome['status'] == 'OUTCOME_UNKNOWN':
                    from sarex_loader.folder_ledger import operation_key as folder_key

                    planned = next(p for p in folder_plans if (p['parent_id'], p['month']) == (
                        outcome['parent_id'], outcome['month']))
                    recorded = {**outcome,
                                'checkpoint': folder_ledger.checkpoint(folder_key(planned))}
                batch_run.event('folders', outcomes=[recorded])
            status = outcome['status']
            if status in FOLDER_FAILURES:
                result['errors'].append({'stage': 'CREATE_MONTH',
                                         'reason': 'FOLDER_' + status,
                                         'folder': outcome['full_path']})
            if status in FOLDER_FAILURES or status == 'DECLINED':
                code = 'FOLDER_' + status
                for file in deferred:
                    if ((file.get('parent_id'), file['month']) != (
                            outcome['parent_id'], outcome['month'])
                            or file.get('quarantined_operation_keys')):
                        continue
                    file.update(status=code, status_description=describe(code),
                                reasons=[code, outcome['description']],
                                ready_to_upload=False, ready_by_metadata=False)
                    if batch_run is not None:
                        batch_run.file(file)

        if settings.allow_folder_creation or folder_journal_path().exists():
            folder_ledger = stack.enter_context(FolderLedger(
                [excel.parent, pdf], allow_isolation=True))
            quarantine_folders()
            if resume_entries is not None:
                # If this program previously created the month, its durable ID
                # must still agree with the freshly resolved destination.
                prior_created = {}
                for key, checkpoint in folder_ledger.checkpoints().items():
                    if checkpoint['state'] == 'CREATED':
                        previous = folder_ledger.operation(key)
                        prior_created[(previous['parent_id'], previous['month'])] = checkpoint[
                            'document_id']
                for file in report['files']:
                    saved = resume_entries[file['filename']]
                    if saved['folder_id'] is None and file.get('folder_id'):
                        expected = prior_created.get((saved['parent_path'][-1], file.get('month')))
                        if expected is not None and expected != file['folder_id']:
                            _reason(file, 'RESUME_PLAN_CHANGED')
                            file.update(status='RESUME_PLAN_CHANGED',
                                        category='INVALID_REGISTRY_DATA')
        # Preserve evidence and exclude incomplete intents from this fresh plan.
        # The operator explicitly reviews every isolated operation before new POSTs.
        journal.register_production({})
        pending = isolated_upload_intents(journal)
        result['quarantined'] = [
            {'operation_key': key, 'filename': item['filename'],
             'registry_type': item['registry_type'], 'number': item['number'],
             'folder_id': item['resolved_folder_id'], **journal.checkpoint(key),
             'response_candidates': list(journal.response_candidates(key))}
            for key, item in pending.items()]
        if resume_entries is None:
            operations, selected = prepare_operations(config, index, report, pdf, journal)
        else:
            # A trial plan can be loaded after new local files have arrived. Check
            # all content hashes for duplicate vetoes, while selecting only its files.
            contents = ({f['filename']: f for f in scan_pdfs(pdf)}
                        if resume_plan.get('origin') == 'dry_run' else None)
            operations, selected = prepare_operations(config, index, report, pdf, journal,
                                                      contents=contents,
                                                      resume_entries=resume_entries)
        folder_plans = (prepare_plans(config, index, report)
                        if settings.allow_folder_creation else [])
        eligible = {(p['parent_id'], p['month']): p for p in folder_plans}
        deferred = [file for file in report['files']
                    if (file.get('parent_id'), file.get('month')) in eligible
                    and file['category'] == 'MATCHED'
                    and set(file['reasons']) == {'MONTH_CREATION_REQUIRED'}
                    and file.get('pdf_sha256')]
        checkpoints = journal.checkpoints()
        new_keys = [k for k in operations if k not in checkpoints
                    or checkpoints[k]['state'] == 'PLANNED']
        access = []
        if new_keys or deferred:
            permission = check_pdf_permission(settings, config.tree.root_ids[0])
            access = [permission, 'FOLDER_WRITE_UNKNOWN']
            with redirect_stdout(sys.__stdout__):
                for code in access:
                    print(describe(code))
            if permission != 'PDF_TYPE_ALLOWED':
                # Read-only reconciliation of earlier successful uploads remains possible.
                for file in [*(selected.pop(k) for k in new_keys), *deferred]:
                    _reason(file, permission)
                    file.update(ready_by_metadata=False, ready_to_upload=False,
                                execution_error=True)
                for key in new_keys:
                    del operations[key]
                result['errors'].append({'stage': 'GET_TYPES', 'code': permission,
                                         'reason': describe(permission)})
                folder_plans, eligible, deferred = [], {}, []
        result['access_checks'] = access
        if settings.allow_folder_creation:
            for plan in report.get('planned_folders', []):
                plan['creation_blockers'] = [r for r in plan['creation_blockers']
                                             if r != 'FOLDER_CREATION_DISABLED']
                plan['creation_allowed'] = (plan['parent_id'], plan['month']) in eligible
                if not plan['creation_allowed']:
                    plan['creation_blockers'].append(
                        'Нет PDF, прошедших все проверки для создания.')
        moves = ([] if no_move or resume_entries is not None else
                 choose_moves(report['files'], report.get('local_move_plan', []), ask))
        continuation = {f['filename']: entry_for(f, f['pdf_sha256'], index)
                        for f in [*selected.values(), *deferred]}
        # A further continuation keeps unresolved/changed entries from the previous
        # plan as evidence, without adding newly appeared PDF to its scope.
        if resume_entries is not None:
            continuation = {**resume_entries, **continuation}
        plan = {
            "operations": dict(operations),
            "moves": moves,
            "access_checks": access,
            "excel": str(excel),
            "excel_sha256": hashlib.sha256(snapshot).hexdigest(),
            "quarantined": result['quarantined'],
            "quarantined_folders": result['quarantined_folders'],
            "folders": folder_plans,
            "deferred_files": [f['filename'] for f in deferred],
            "create_and_load": create_and_load,
            "resume": {'version': 1, 'profile': kind, 'root_id': config.tree.root_ids[0],
                       'pdf': str(pdf), 'sheet': (sheet_options.get('selected_sheet')
                                                   or next((e['row']['sheet']
                                                            for e in continuation.values()), '')),
                       'create_and_load': create_and_load, 'entries': continuation},
        }
        if sheet_options:
            plan['registry_review_sha256'] = selection['sha256']
            plan['sheet'] = selection['sheet']
            plan['rows'] = {key: {k: file['excel_candidates'][0][k]
                                 for k in ('sheet', 'row', 'id', 'number')}
                            for key, file in selected.items()}
        plan["sha256"] = fingerprint(plan)
        plan_dir = output.parent / (output.name + "-approved-plan")
        _write_bundle(
            plan_dir,
            {
                "plan.json": json.dumps(plan, ensure_ascii=False, indent=2).encode(),
                "ПЛАН.md": (content := (
                    "# План загрузки\n\n"
                    + ''.join(describe(code) + '\n\n' for code in access)
                    + "\n".join(
                        f"- {literal(f['filename'])} → {literal(f['full_path'])} "
                        + f"(ID {f['folder_id']})"
                        + (f"; лист {literal(f['sheet'])}, строка {f['row']}, "
                           f"SharePoint ID {f['excel_candidates'][0]['id']}"
                           + ('; спорный маршрут подтверждён' if
                              f['route_confirmation'] == 'confirmed' else '')
                           + (f"; подтверждены даты PDF {f['date_conflict']['pdf_date']} и Excel "
                              f"{f['date_conflict']['excel_date']}" if
                              f.get('date_confirmation') == 'confirmed' else '')
                           if sheet_options else '')
                        for f in selected.values()
                    )
                    + "\n\nЛокальные перемещения:\n"
                    + "\n".join(f"- {literal(m['source'])} → {literal(m['destination'])}"
                                for m in moves)
                    + '\n\nПапки месяцев по утверждённому плану:\n'
                    + '\n'.join(f"- {literal(p['full_path'])} (parent_id={p['parent_id']})"
                                for p in folder_plans)
                    + '\n\nPDF после создания месяца'
                    + (' в этом запуске:' if create_and_load else ' при повторном запуске:')
                    + '\n' + '\n'.join(
                        f"- {literal(f['filename'])} → {literal(f['full_path'])}; "
                        f"SharePoint ID {f['excel_candidates'][0]['id']}"
                        for f in deferred)
                    + '\n\nПапки с неопределённым исходом — исключены:\n'
                    + '\n'.join(f"- {literal(p['full_path'])} — {p['state']}"
                                for p in result['quarantined_folders'])
                    + '\n\nИзолированные операции: не отправляются повторно, '
                    'не перемещаются; требуется отдельная сверка.\n'
                    + '\n'.join(f"- {q['filename']} — {q['state']}, {q['phase']}; "
                                f"папка ID {q['folder_id']}" for q in result['quarantined'])
                ).encode()),
            },
            protected,
        )
        plan_path = plan_dir / 'ПЛАН.md'
        if visible_plan is not None:
            with visible_plan.open('xb') as stream:
                stream.write(plan_path.read_bytes())
            plan_path = visible_plan
            # Keep the audit copy even for a move-only run, but never offer an
            # empty list of PDF as a resumable upload.
            if continuation:
                write_visible_plan(visible_plan.with_suffix('.json'),
                                   json.dumps(plan, ensure_ascii=False, indent=2).encode())
                print('План для продолжения: ' + str(visible_plan.with_suffix('.json')))
        if batch_run is not None:
            batch_run.prepare(report, plan, selected, deferred)

        def record_file(file, key):
            if batch_run is not None:
                batch_run.file(file, checkpoint=journal.checkpoint(key),
                               candidates=journal.response_candidates(key))

        if operations or moves or create_and_load and deferred:
            result["cancelled"] = not confirm(plan, plan_path, ask=ask, content=content)
        if not result["cancelled"] and (operations or moves or create_and_load and deferred):

            source_guard = SnapshotGuard(excel)
            stack.callback(source_guard.close)
            source_guard.open(snapshot, PREVIEW_FILE_BYTES)

            def verify():
                source_guard.verify()
                if (
                    excel.with_name("~$" + excel.name).exists()
                    or not excel.stat().st_mode & 0o222
                    or not os.access(excel, os.W_OK)
                ):
                    raise ValidationError("Excel открыт, изменён или недоступен для записи.")

            verify()
            # Validate ALL destination cells before any resource POST. This throwaway
            # in-memory copy uses the existing isolated synthetic URL contract: document
            # IDs do not exist yet and must not be presented as server-approved IDs.
            validation_updates = []
            for position, file in enumerate(
                    [*selected.values(), *(deferred if create_and_load else [])], 1):
                candidate = file["excel_candidates"][0]
                validation_updates.append(URLUpdate(
                    candidate["sheet"], candidate["row"], candidate["id"], candidate["number"],
                    f"https://upload.example.invalid/documentations/{position}",
                ))
            if validation_updates:
                make_url_copy(snapshot, hashlib.sha256(snapshot).hexdigest(), validation_updates,
                              **sheet_options)
            if create_and_load and deferred:
                def verify_folder_sources(month_plan):
                    verify()
                    _verify_month_pdfs(pdf, deferred, month_plan)

                result['folders'] = finish_folders(
                    folder_plans, config, index, folder_ledger, settings,
                    verify_sources=verify_folder_sources, ask=ask, before_write=before_write,
                    load_after=True, on_outcome=record_folder)
                quarantine_folders()
                for key in list(operations):
                    if selected[key]['status'] == 'FOLDER_OUTCOME_UNKNOWN':
                        del operations[key]
                        del selected[key]
                uncertain_parents = {p['parent_id'] for p in result['quarantined_folders']}
                if not result['stopped']:
                    try:
                        observed = {}
                        safe_outcomes = [p for p in result['folders']
                                         if p['parent_id'] not in uncertain_parents]
                        if any(p['status'] in {'CREATED', 'ALREADY_EXISTS'}
                               for p in safe_outcomes):
                            with use_settings(settings), gateway_login() as provider:
                                observed = observe_new_months(config, index, safe_outcomes,
                                                              provider)
                        additional = []
                        for file in deferred:
                            expected = eligible[file['parent_id'], file['month']]
                            outcome = next((p for p in result['folders']
                                            if p['parent_id'] == expected['parent_id']
                                            and p['month'] == expected['month']), None)
                            if outcome is None or outcome.get('folder_id') not in observed:
                                continue
                            folder = outcome['folder_id']
                            target, _ = observed[folder]
                            if target.path_ids != (*expected['parent_path'], folder):
                                raise ValidationError('Новый месяц вне утверждённого плана.')
                            numbers = {collision_key(n) for n in (
                                file['number'], file.get('extracted_number')) if n}
                            duplicates = [d.id for node, children in observed.values()
                                          if node.path_ids[:-1] == target.path_ids[:-1]
                                          for d in children.values() if
                                          collision_key(d.name) == collision_key(file['filename'])
                                          or (numbers & {collision_key(n) for n in
                                              number_guard.possible_numbers(
                                                  d.name, config.numbers.get(kind, {}).get(d.name))}
                                              and pdf_dates_may_match(d.name, file['filename'],
                                                                     excel_date=file['excel_date']))]
                            if duplicates:
                                file['remote_document_ids'] = duplicates
                                _reason(file, 'REMOTE_DOCUMENT_EXISTS')
                                continue
                            file.update(folder_id=folder, parent_id=None,
                                        need_folder=False, folder_status='RESOLVED_IN_SNAPSHOT',
                                        status='READY_BY_METADATA', reasons=[])
                            additional.append(file)
                        if additional:
                            extra_report = {**report, 'files': additional}
                            extra, extra_selected = prepare_operations(
                                config, index, extra_report, pdf, journal,
                                resume_entries={f['filename']: continuation[f['filename']]
                                                for f in additional})
                            if operations.keys() & extra.keys():
                                raise ValidationError('Неоднозначная инспекция в общем плане.')
                            operations.update(extra)
                            selected.update(extra_selected)
                    except (ApiError, ValidationError, OSError) as exc:
                        result['stopped'] = True
                        result['errors'].append({'stage': 'MONTH_VERIFY', 'reason': str(exc)})
                # The approved symbolic plan already contains the source hash,
                # exact parent and month. Only verified concrete destinations enter
                # the durable upload journal.
            journal.register_production(operations)
            scope = ProductionScope(
                config.tree.root_ids[0],
                index.documents[config.tree.root_ids[0]].path_ids,
                operations,
                fingerprint(operations),
                quarantined_keys=frozenset(pending),
            )

            pending_urls = {}

            def save_urls(urls):
                nonlocal snapshot
                verify()
                # Windows holds a read-only handle denying replacement. Release only
                # at the atomic commit boundary, which rechecks the full snapshot.
                source_guard.close()
                backup.mkdir(mode=0o700, exist_ok=True)
                receipt = commit_urls(
                    excel,
                    snapshot,
                    [_update(selected[key]["excel_candidates"][0], identifier)
                     for key, identifier in urls.items()],
                    backup_dir=backup,
                    approved_document_ids=tuple(urls.values()),
                    **sheet_options,
                )
                if not receipt["disk_verified"]:
                    raise ValidationError("Сохранение URL в Excel не подтверждено.")
                result["receipts"].append(receipt)
                result["urls_written"] += receipt["urls_written"]
                snapshot = read_snapshot(excel, PREVIEW_FILE_BYTES)
                source_guard.open(snapshot, PREVIEW_FILE_BYTES)
                if batch_run is not None:
                    batch_run.event('urls_saved', urls={selected[k]['filename']: identifier
                                                       for k, identifier in urls.items()})

            def save(key, identifier):
                if sheet_options:
                    pending_urls[key] = identifier
                else:
                    save_urls({key: identifier})

            if before_write is not None and any(
                    journal.checkpoint(key)['state'] == 'PLANNED' for key in operations):
                before_write()
            with (use_settings(settings),
                  (gateway_login() if operations else nullcontext()) as provider,
                  stop_after_file() as stop):
                children, failures = {}, {}
                # Reconcile previously created documents before any independent new upload.
                ordered = sorted(
                    operations, key=lambda k: journal.checkpoint(k)["state"] == "PLANNED"
                )
                for key in ordered:
                    if result['stopped']:
                        break
                    if stop():
                        result["stopped"] = True
                        break
                    item, file = operations[key], selected[key]
                    interaction.progress('Обработка PDF · ' + file['filename'],
                                         len(attempted), len(ordered))
                    attempted.add(key)
                    folder = item["resolved_folder_id"]
                    conflicts = quarantine_conflicts(item, pending)
                    if key in scope.quarantined_keys or conflicts:
                        _reason(file, 'OUTCOME_UNKNOWN_QUARANTINED')
                        file.update(status='OUTCOME_UNKNOWN_QUARANTINED',
                                    status_description=describe('OUTCOME_UNKNOWN_QUARANTINED'),
                                    quarantined_operation_keys=conflicts)
                        record_file(file, key)
                        continue
                    if batch_run is not None:
                        batch_run.event('started', filename=file['filename'], item=item,
                                        previous_state=journal.checkpoint(key)['state'])
                    try:
                        if folder not in children and folder not in failures:
                            try:
                                children[folder] = fresh_children(config, index, folder, provider)
                            except (ApiError, ValidationError) as exc:
                                failures[folder] = describe(str(exc))
                        if folder in failures:
                            raise ValidationError(failures[folder])
                        own = journal.checkpoint(key)["document_id"]
                        if any(
                            d.id != own
                            and not d.is_folder
                            and (
                                collision_key(d.name) == collision_key(item["filename"])
                                or ({collision_key(n) for n in number_guard.possible_numbers(
                                    d.name, config.numbers.get(kind, {}).get(d.name))}
                                    & {collision_key(n) for n in (
                                        item["number"], file.get("extracted_number")) if n}
                                    and pdf_dates_may_match(d.name, item["filename"],
                                                            excel_date=item['bundle_date']))
                            )
                            for d in children[folder].values()
                        ):
                            raise ValidationError("REMOTE_DOCUMENT_EXISTS")
                    except (ApiError, ValidationError) as exc:
                        file['execution_error'] = True
                        _reason(file, describe(str(exc)))
                        result["errors"].append(
                            {"filename": item["filename"], "reason": describe(str(exc))}
                        )
                        record_file(file, key)
                        continue
                    sent = _execute_batch(
                        SimpleNamespace(input_root=pdf, pdf_dir=pdf),
                        {"max_documents": 1},
                        {},
                        {key: item},
                        journal,
                        False,
                        False,
                        provider,
                        production=scope,
                        verify_sources=verify,
                        on_confirm=save,
                    )
                    for field in ("uploaded", "already_confirmed"):
                        result[field] += sent[field]
                    result["errors"].extend(sent["errors"])
                    source_failed = sent.get('interrupted_source_key') == key
                    if key in sent['urls']:
                        file['remote_document_ids'] = [sent['urls'][key]]
                        file['upload_origin'] = ('recovered' if sent['already_confirmed']
                                                 else 'new')
                    if sent["errors"]:
                        file['upload_errors'] = sent['errors']
                        file['execution_error'] = key not in sent['urls']
                        _reason(file, "; ".join(describe(e["code"]) for e in sent["errors"]))
                        state = journal.checkpoint(key)['state']
                        if state == 'OUTCOME_UNKNOWN':
                            file.update(status='OUTCOME_UNKNOWN',
                                        status_description=describe('OUTCOME_UNKNOWN'))
                        elif state in PARTIAL_PHASES:
                            file.update(status='UPLOAD_INCOMPLETE',
                                        status_description=describe('UPLOAD_INCOMPLETE'),
                                        ready_to_upload=False, ready_by_metadata=False)
                        elif key in sent['urls']:
                            file.update(
                                status='UPLOADED_URL_SAVE_FAILED',
                                status_description='PDF подтверждён; запись URL не подтверждена')
                        elif state in {'DOCUMENT_CREATED', 'DOCUMENT_VERIFIED', 'ATTACHED'}:
                            file.update(status='DOCUMENT_VERIFICATION_PENDING',
                                        status_description=describe(
                                            'DOCUMENT_VERIFICATION_PENDING'))
                    elif not sheet_options:
                        file.update(
                            status="UPLOADED_AND_SAVED",
                            status_description="PDF подтверждён; URL сохранён",
                            reasons=[],
                            reason_description="",
                            ready_to_upload=False,
                        )
                    elif key in sent['urls']:
                        file.update(status='DOCUMENT_URL_PENDING', reasons=['DOCUMENT_URL_PENDING'],
                                    status_description=describe('DOCUMENT_URL_PENDING'),
                                    ready_to_upload=False)
                    record_file(file, key)
                    if sent["stopped"]:
                        if source_failed or journal.checkpoint(key)['state'] == 'OUTCOME_UNKNOWN':
                            scope, pending = scope.isolate_failed_upload(
                                journal, key, source_failed=source_failed)
                            # The uncertain document might now exist. Re-read its folder
                            # before any independent document in the same folder is sent.
                            children.pop(folder, None)
                            message = (f"PDF «{item['filename']}» изолирован. "
                                       'Продолжаются только независимые операции.')
                            print(message)
                            if batch_run is not None:
                                with redirect_stdout(sys.__stdout__):
                                    print(message)
                        else:
                            result["stopped"] = True
                            break
                if pending_urls:
                    try:
                        save_urls(pending_urls)
                    except (ValidationError, OSError) as exc:
                        result['stopped'] = True
                        for key in pending_urls:
                            file = selected[key]
                            _reason(file, str(exc))
                            file.update(status='UPLOADED_URL_SAVE_FAILED',
                                        status_description='PDF подтверждён; URL не сохранён')
                            result['errors'].append({'filename': file['filename'],
                                'reason': str(exc), 'stage': 'EXCEL_SAVE'})
                            record_file(file, key)
                    else:
                        for key in pending_urls:
                            selected[key].update(
                                status='UPLOADED_AND_SAVED',
                                status_description='PDF подтверждён; URL сохранён',
                                reasons=[], reason_description='', ready_to_upload=False)
                if interaction.stopping():
                    result["stopped"] = True
                if not result["stopped"] and moves:
                    verify()
                    result["moves"] = execute_moves(
                        moves, output.parent / (output.name + "-moves"), protected=protected
                    )
                    if len(result['moves']) != len(moves):
                        result['stopped'] = True
        result["checkpoints"] = journal.checkpoints()
        for key in sorted(attempted):
            checkpoint = result['checkpoints'][key]
            state = checkpoint['state']
            if state == 'OUTCOME_UNKNOWN' or state in PARTIAL_PHASES:
                field = ('new_unknown_operations' if state == 'OUTCOME_UNKNOWN'
                         else 'new_partial_operations')
                item = operations[key]
                result[field].append({
                    'operation_key': key, 'filename': item['filename'],
                    'folder_id': item['resolved_folder_id'], **checkpoint,
                    'response_candidates': list(journal.response_candidates(key))})
        if result['stopped'] or result['cancelled']:
            for key in operations.keys() - attempted:
                file = selected[key]
                code = 'PLAN_CANCELLED' if result['cancelled'] else 'NOT_PROCESSED'
                _reason(file, code)
                file.update(status=code, status_description=describe(code),
                            ready_by_metadata=False, ready_to_upload=False)
                if key in result['checkpoints']:
                    record_file(file, key)
        if (folder_plans and not create_and_load
                and not result['cancelled'] and not result['stopped']):
            independent_months = set()
            for file in deferred:
                conflicts = quarantine_conflicts(file, pending)
                if conflicts:
                    _reason(file, 'OUTCOME_UNKNOWN_QUARANTINED')
                    file.update(status='OUTCOME_UNKNOWN_QUARANTINED',
                                status_description=describe('OUTCOME_UNKNOWN_QUARANTINED'),
                                quarantined_operation_keys=conflicts)
                    if batch_run is not None:
                        batch_run.file(file)
                elif file['status'] != 'FOLDER_OUTCOME_UNKNOWN':
                    independent_months.add((file['parent_id'], file['month']))
            folder_plans = [p for p in folder_plans
                            if (p['parent_id'], p['month']) in independent_months]

            def verify_folder_sources(month_plan):
                if read_snapshot(excel, PREVIEW_FILE_BYTES) != snapshot:
                    raise ValidationError('Excel изменился перед созданием папок.')
                _verify_month_pdfs(pdf, deferred, month_plan)

            result['folders'] = finish_folders(folder_plans, config, index, folder_ledger, settings,
                                               verify_sources=verify_folder_sources, ask=ask,
                                               before_write=before_write, on_outcome=record_folder)
            quarantine_folders()
        if (result['folders'] and not attempted and not result['moves']
                and all(o['status'] == 'DECLINED' for o in result['folders'])):
            result['cancelled'] = True
        if result['cancelled'] or result['stopped']:
            for file in deferred:
                if file['status'] == 'MONTH_CREATION_REQUIRED':
                    code = 'PLAN_CANCELLED' if result['cancelled'] else 'NOT_PROCESSED'
                    file.update(status=code, reasons=[code], status_description=describe(code))
                    if batch_run is not None:
                        batch_run.file(file)
    for file in report["files"]:
        file["reason_description"] = explain_file(file) if file["reasons"] else ""
    result['pdf_content_errors'] = sum(bool(f.get('pdf_content_error')) for f in report['files'])
    result['run_status'] = run_status(result)
    result['pdf_totals'] = load_totals(report['files'],
                                       len(plan['operations']) + len(plan['deferred_files']),
                                       len(attempted), result['moves'])
    report.update(
        result,
        mode="PRODUCTION_UPLOAD",
        dry_run=False,
        pdf_contents_read=True,
        write_enabled=not result["cancelled"],
        output_directory=str(output),
        local_moves_enabled=bool(result["moves"]),
        local_move_plan=moves,
        folder_creation_enabled=settings.allow_folder_creation,
        local_moves_audit_directory=str(output.parent / (output.name + "-moves")),
        preview_plan_sha256=report['plan_sha256'],
        plan_sha256=plan['sha256'],
        summary=dict(Counter(f['status'] for f in report['files'])),
    )
    # Content/API/save failures occur after preview; do not publish its stale zero.
    report['counts']['problem_files'] = sum(
        f['category'] != 'MATCHED' or (bool(f['date_conflict'])
                                       and f.get('date_confirmation') != 'confirmed')
        or f['status'] in {'PDF_CONTENT_ERROR', 'UPLOAD_SKIPPED', 'UPLOADED_URL_SAVE_FAILED',
                           'OUTCOME_UNKNOWN_QUARANTINED', 'OUTCOME_UNKNOWN',
                           'DOCUMENT_VERIFICATION_PENDING', 'UPLOAD_INCOMPLETE',
                           'FOLDER_SKIPPED', 'FOLDER_FORBIDDEN', 'FOLDER_OUTCOME_UNKNOWN'}
        for f in report['files'])
    report['counts'].pop('ready_to_upload', None)
    report["counts"].update(
        pdf_content_errors=result['pdf_content_errors'],
        pdf_in_plan=len(plan['operations']) + len(plan['deferred_files']),
        pdf_attempted=len(attempted),
        uploaded=result["uploaded"],
        urls_written=result["urls_written"],
        already_confirmed=result["already_confirmed"],
        quarantined_operations=len(result['quarantined']),
        unprocessed=sum(f['status'] == 'NOT_PROCESSED' for f in report['files']),
        unknown_outcomes=sum(f['status'] == 'OUTCOME_UNKNOWN' for f in report['files']),
        incomplete_uploads=len(result['new_partial_operations']),
        verification_pending=sum(f['status'] == 'DOCUMENT_VERIFICATION_PENDING'
                                 for f in report['files']),
        quarantined_folders=len(result['quarantined_folders']),
        resume_missing=len(result['resume_missing']),
    )
    payloads = preview_payloads(report)
    if (result['quarantined'] or result['new_unknown_operations']
            or result['new_partial_operations'] or result['quarantined_folders']):
        payloads['ТРЕБУЕТ_СВЕРКИ.md'] = (
            '# Изолированные операции\n\n'
            'Для этих операций требуется сверить текущее состояние объекта в Sarex '
            'с сохранёнными фазами и идентификаторами SQLite. Документ или служебный '
            'объект мог быть создан. Повтор этих операций запрещён.\n\n'
            + '\n'.join(f"- {literal(q['filename'])} — {q['state']}, {q['phase']}; "
                        f"папка ID {q['folder_id']}" for q in (
                            result['quarantined'] + result['new_unknown_operations']
                            + result['new_partial_operations']))
            + '\n\nРазрешена только обработка независимых PDF по подтверждённому плану.\n'
            + '\nИзолированные папки месяцев:\n'
            + '\n'.join(f"- {literal(p['full_path'])}; кандидат ID {p['document_id']}"
                        for p in result['quarantined_folders'])
        ).encode()
    if result['folders']:
        payloads['ПАПКИ.md'] = ('# Создание папок месяцев\n\n'
            + '\n'.join(f"- {p['full_path']} (parent_id={p['parent_id']}): {p['description']}"
                        for p in result['folders'])
            + ('\n\nРезультаты PDF в общем отчёте загрузки.\n' if create_and_load else
               '\n\nВ новые папки PDF в этом запуске не загружались. '
               'После успешного создания повторите запуск.\n')).encode()
    payloads["upload-result.json"] = json.dumps(result, ensure_ascii=False, indent=2).encode()
    _write_bundle(output, payloads, protected)
    return report
