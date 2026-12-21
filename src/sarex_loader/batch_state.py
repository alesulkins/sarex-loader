"""Durable, diagnostic state of a single customer run. Never authorizes a POST."""

import hashlib
import json
import os
import sqlite3
from collections import Counter
from datetime import UTC, datetime
from pathlib import Path
from uuid import uuid4

from sarex_loader.config import checked_path, local_path
from sarex_loader.file_safety import pinned_directory, read_snapshot
from sarex_loader.messages import describe
from sarex_loader.process_lock import lock_file
from sarex_loader.safety import ValidationError

STATE = 'СОСТОЯНИЕ.json'
TECHNICAL = 'технические данные'
INITIAL = 'партия-исходное-состояние.json'
EVENTS = 'партия-события.jsonl'
LOCK = '.run.lock'
MAX_REPORT = 256 * 1024**2
ACTIVE = {'RUNNING', 'INTERRUPTED'}


def _json(value):
    return json.dumps(value, ensure_ascii=True, separators=(',', ':'), allow_nan=False).encode()


def _atomic(path, data):
    """Publish a new version of an owned diagnostic file atomically."""
    temp = '.batch-' + uuid4().hex + '.tmp'
    with pinned_directory(path.parent) as directory:
        if isinstance(directory, Path):
            from sarex_loader.windows_files import _handle

            fd = _handle(directory / temp, create=True)
            source, target, parent = directory / temp, path, None
        else:
            fd = os.open(temp, os.O_CREAT | os.O_EXCL | os.O_WRONLY | os.O_NOFOLLOW,
                         0o600, dir_fd=directory)
            source, target, parent = temp, path.name, directory
        try:
            with os.fdopen(fd, 'wb') as stream:
                stream.write(data)
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(source, target, src_dir_fd=parent, dst_dir_fd=parent)
            if parent is not None:
                os.fsync(parent)
        finally:
            try:
                os.unlink(source, dir_fd=parent)
            except FileNotFoundError:
                pass


def _lock(root, *, create=False):
    path = root / LOCK
    flags = os.O_RDWR | getattr(os, 'O_NOFOLLOW', 0)
    if create:
        flags |= os.O_CREAT | os.O_EXCL
    else:
        checked_path(path, directory=False)
    fd = os.open(path, flags, 0o600)
    try:
        lock_file(fd)
    except BaseException:
        os.close(fd)
        raise
    return fd


def _principal(settings):
    return hashlib.sha256(settings.username.encode('utf-8')).hexdigest()


def _report_bases(settings):
    return [local_path(settings.results_dir).absolute()] if settings.results_dir else [
        Path.home() / 'Downloads', Path.home() / 'Sarex-отчёты']


class BatchRun:
    def __init__(self, root, profile, excel, pdf, sheet, root_url, settings, *, create_and_load,
                 source_plan=None, no_move=False):
        self.root = root
        self.technical = root / TECHNICAL
        self.state = {'version': 1, 'run_id': uuid4().hex, 'profile': profile,
                      'principal': _principal(settings), 'status': 'RUNNING',
                      'created_at': datetime.now(UTC).isoformat(), 'excel': str(excel),
                      'pdf': str(pdf), 'sheet': sheet, 'root_url': root_url,
                      'create_and_load': create_and_load, 'stage': 'PREPARATION',
                      'no_move': no_move}
        if source_plan is not None:
            # Even a crash while fetching the tree must retain the user's file selection.
            self.state.update(source_plan=str(Path(source_plan['plan_file']).absolute()),
                              source_sha256=source_plan['plan_sha256'])
        self.fd = _lock(root, create=True)
        try:
            self.update()
            _atomic(self.technical / EVENTS, b'')
        except BaseException:
            self.close()
            raise

    def update(self, **fields):
        self.state.update(fields, updated_at=datetime.now(UTC).isoformat())
        _atomic(self.root / STATE, _json(self.state))

    def publish(self, filename, data):
        if Path(filename).name != filename:
            raise ValidationError('Недопустимое имя файла отчёта партии.')
        _atomic(self.root / filename, data)

    def prepare(self, report, plan, selected, deferred):
        known = {f['filename']: key for key, f in selected.items()}
        waiting = {f['filename'] for f in deferred}
        files = []
        for original in report['files']:
            file = dict(original)
            if file['filename'] in known or file['filename'] in waiting:
                file.update(status='NOT_PROCESSED', reasons=['NOT_PROCESSED'],
                            status_description=describe('NOT_PROCESSED'))
            files.append(file)
        payload = {'run_id': self.state['run_id'], 'files': files, 'plan_sha256': plan['sha256'],
                   'operations': known, 'deferred': sorted(waiting), 'folders': plan['folders'],
                   'planned_moves': plan['moves'],
                   'quarantined': plan['quarantined'],
                   'quarantined_folders': plan['quarantined_folders']}
        raw = _json(payload)
        if len(raw) > MAX_REPORT:
            raise ValidationError('Слишком большой отчёт партии. Разделите PDF на части.')
        _atomic(self.technical / INITIAL, raw)
        self.update(stage='PLAN_READY', initial_sha256=hashlib.sha256(raw).hexdigest(),
                    has_resume_entries=bool(plan.get('resume', {}).get('entries')),
                    plan_sha256=plan['sha256'], planned=len(known) + len(waiting))

    def event(self, kind, **fields):
        raw = _json({'run_id': self.state['run_id'], 'kind': kind,
                     'at': datetime.now(UTC).isoformat(), **fields}) + b'\n'
        # One append and durable flush per affected PDF/phase, not a rewrite of the batch.
        with checked_path(self.technical / EVENTS, directory=False).open('ab') as stream:
            stream.write(raw)
            stream.flush()
            os.fsync(stream.fileno())

    def file(self, file, *, checkpoint=None, candidates=()):
        fields = ('status', 'status_description', 'reasons', 'folder_id', 'parent_id',
                  'full_path', 'remote_document_ids', 'upload_origin', 'upload_errors',
                  'pdf_sha256', 'pdf_content_error', 'quarantined_operation_keys',
                  'execution_error')
        self.event('file', filename=file['filename'],
                   changes={k: file[k] for k in fields if k in file},
                   checkpoint=checkpoint, candidates=list(candidates))

    def close(self):
        if self.fd is not None:
            os.close(self.fd)
            self.fd = None


def _read_json(path, limit):
    return json.loads(read_snapshot(path, limit))


def interrupted_batches(settings, profile):
    """Search only the configured report root and the application's usual default roots."""
    found = []
    for base in _report_bases(settings):
        if not base.is_dir() or base.is_symlink():
            continue
        for root in sorted(base.glob('отчет-*'), reverse=True):
            if not root.is_dir() or root.is_symlink() or not (root / STATE).is_file():
                continue
            try:
                state = _read_json(root / STATE, 64 * 1024)
                if not _is_interrupted(state, settings, profile):
                    continue
                fd = _lock(root)
            except (OSError, ValidationError, KeyError, TypeError, ValueError):
                continue
            try:
                # The writer may have finished between the first read and lock acquisition.
                state = _read_json(root / STATE, 64 * 1024)
                if not _is_interrupted(state, settings, profile):
                    continue
                if state['status'] == 'RUNNING':
                    state['status'] = 'INTERRUPTED'
                    _atomic(root / STATE, _json(state))
                recover_report(root, state)
                found.append({'directory': root, **state})
            except (OSError, ValidationError, KeyError, TypeError, ValueError):
                continue
            finally:
                os.close(fd)
    return found


def _is_interrupted(state, settings, profile):
    return (state['version'] == 1 and state['profile'] == profile
            and state['principal'] == _principal(settings) and state['status'] in ACTIVE
            and all(isinstance(state[k], str) for k in ('run_id', 'excel', 'pdf', 'root_url'))
            and bool(datetime.fromisoformat(state['created_at'])))


def mark_continued(root, settings, profile, new_root):
    root = root.absolute()
    if root.parent not in _report_bases(settings) or not root.name.startswith('отчет-'):
        return
    try:
        fd = _lock(root)
    except (OSError, ValidationError):
        return
    try:
        state = _read_json(root / STATE, 64 * 1024)
        if (state['profile'] == profile and state['principal'] == _principal(settings)
                and state['status'] in ACTIVE):
            state.update(status='CONTINUED', continued_in=str(new_root))
            _atomic(root / STATE, _json(state))
    except (OSError, ValidationError, KeyError, TypeError, ValueError):
        pass
    finally:
        os.close(fd)


def show_interrupted(settings, profile, *, ask=None):
    batches = interrupted_batches(settings, profile)
    if ask is not None:
        # A move-only or fully skipped run has no authorised uploads to resume.
        # Do not silently widen such a selection to every current file.
        batches = [b for b in batches if b.get('has_resume_entries') is not False]
    if not batches:
        if ask is None:
            print('Прерванных партий нет.')
        return None
    print(f'Найдены прерванные партии {profile.upper()}:')
    for i, batch in enumerate(batches, 1):
        local_time = datetime.fromisoformat(batch['created_at']).astimezone()
        date = local_time.strftime('%d.%m.%Y %H:%M:%S')
        print(f"  {i}. {date} | {batch.get('planned', '—')} PDF в плане")
        print('     Excel: ' + batch['excel'])
        print('     Отчёт: ' + str(batch['directory'] / 'ИТОГИ.md'))
    if ask is None:
        return None
    while True:
        answer = ask('Номер партии для продолжения (Enter — новая партия): ').strip()
        if not answer:
            return None
        if answer in {str(i) for i in range(1, len(batches) + 1)}:
            return batches[int(answer) - 1]
        print('Выберите номер из списка или нажмите Enter.')


def _events(path, run_id):
    try:
        raw = read_snapshot(path, MAX_REPORT)
    except (OSError, ValidationError):
        return []
    events = []
    for line in raw.splitlines(keepends=True):
        if not line.endswith(b'\n'):
            break  # A crash can leave an incomplete final append.
        try:
            event = json.loads(line)
            if event['run_id'] != run_id:
                break
            events.append(event)
        except (ValueError, KeyError, TypeError):
            break
    return events


def recover_report(root, state):
    """Rebuild the diagnostic report from committed events and a locked read-only journal view."""
    from sarex_loader.customer_reports import (
        customer_pdf_csv,
        load_totals,
        result_counts,
        total_lines,
    )
    from sarex_loader.journal import Journal
    from sarex_loader.production_scope import (
        PARTIAL_PHASES,
        journal_path,
        legacy_operation_key,
        operation_key,
    )
    from sarex_loader.reports import literal

    technical = root / TECHNICAL
    try:
        if (technical / INITIAL).is_file() and state.get('initial_sha256'):
            raw = read_snapshot(technical / INITIAL, MAX_REPORT)
            if hashlib.sha256(raw).hexdigest() != state.get('initial_sha256'):
                return False
            initial = json.loads(raw)
            if initial['run_id'] != state['run_id']:
                return False
        else:
            # Before approval there cannot be a resource POST. Preserve completed preview
            # evidence where available, including every skipped PDF and its actual reason.
            previews = list(technical.glob('*-preview/pdf_upload_preview.json'))
            if len(previews) != 1:
                if not technical.is_dir():
                    return False
                lines = ['# Итоги прерванного запуска ' + state['profile'].upper(), '',
                         'Run ID: ' + state['run_id'], '',
                         ('Обработка прервана до сохранения плана PDF.'
                          if state.get('stage') == 'PREPARATION' else
                          'Нет подтверждённого полного снимка результатов. Сохраните журнал.'),
                         'Для продолжения выберите партию при следующем запуске.']
                for checkpoint in sorted(technical.glob('*-checkpoint')):
                    lines.append('Checkpoint Gateway: ' + literal(checkpoint))
                _atomic(root / 'ИТОГИ.md', '\n'.join(lines).encode('utf-8'))
                return True
            raw = read_snapshot(previews[0], MAX_REPORT)
            hashes = _read_json(previews[0].parent / 'COMPLETE.json', 65536)
            if hashes.get(previews[0].name) != hashlib.sha256(raw).hexdigest():
                return False
            preview = json.loads(raw)
            initial = {'files': preview['files'], 'plan_sha256': preview['plan_sha256'],
                       'operations': {}, 'deferred': [], 'folders': [],
                       'quarantined': [], 'quarantined_folders': []}
        files = {f['filename']: f for f in initial['files']}
        started, evidence, folders, attempted = {}, {}, [], set()
        for event in _events(technical / EVENTS, state['run_id']):
            kind = event['kind']
            if kind == 'started' and event['filename'] in files:
                name = event['filename']
                attempted.add(name)
                started[name] = event['item']
                files[name].update(status='RUN_INTERRUPTED_DURING_PDF',
                                   reasons=['RUN_INTERRUPTED_DURING_PDF'])
                if event.get('previous_state'):
                    files[name]['upload_origin'] = (
                        'new' if event['previous_state'] == 'PLANNED' else 'recovered')
            elif kind == 'file' and event['filename'] in files:
                name = event['filename']
                started.pop(name, None)
                files[name].update(event['changes'])
                if event.get('checkpoint'):
                    evidence[name] = {'checkpoint': event['checkpoint'],
                                      'response_candidates': event['candidates']}
            elif kind == 'folders':
                folders.extend(event['outcomes'])
            elif kind == 'urls_saved':
                for name, identifier in event['urls'].items():
                    if name in files:
                        started.pop(name, None)
                        files[name].update(status='UPLOADED_AND_SAVED', reasons=[],
                                           remote_document_ids=[identifier])
        # A folder POST can fail between writing SQLite and publishing its local event.
        if initial['folders']:
            from sarex_loader.folder_ledger import FolderLedger
            from sarex_loader.folder_ledger import journal_path as folder_journal_path
            from sarex_loader.folder_ledger import operation_key as folder_key

            try:
                _, operations, checkpoints = FolderLedger.peek(folder_journal_path())
                observed = {(p['parent_id'], p['month']) for p in folders}
                for plan in initial['folders']:
                    key = folder_key(plan)
                    cp = checkpoints.get(key)
                    if ((plan['parent_id'], plan['month']) in observed
                            or operations.get(key) != plan):
                        continue
                    if cp['state'] in {'IN_FLIGHT', 'OUTCOME_UNKNOWN'}:
                        folders.append({**plan, 'status': 'OUTCOME_UNKNOWN',
                                        'document_id': cp['document_id'],
                                        'description': 'Неопределённый исход по журналу папок.'})
                    elif cp['state'] == 'CREATED':
                        folders.append({**plan, 'status': 'ALREADY_EXISTS',
                                        'folder_id': cp['document_id'],
                                        'description': 'Создание подтверждено журналом.'})
            except (OSError, ValidationError, ValueError, KeyError, TypeError, sqlite3.Error):
                pass
        deferred = set(initial['deferred'])
        for outcome in folders:
            if outcome['status'] in {'OUTCOME_UNKNOWN', 'FORBIDDEN', 'SKIPPED', 'DECLINED'}:
                for name in deferred:
                    file = files[name]
                    if (file['status'] == 'NOT_PROCESSED'
                            and (file.get('parent_id'), file.get('month')) == (
                                outcome['parent_id'], outcome['month'])):
                        code = 'FOLDER_' + outcome['status']
                        file.update(status=code, reasons=[code, outcome['description']])
        if started:
            try:
                _, operations, checkpoints, candidates = Journal.peek(journal_path(),
                                                                        include_candidates=True)
                for name, item in started.items():
                    key = operation_key(item)
                    # Respect legacy keys too, but require the identical durable intent.
                    if key not in operations:
                        key = legacy_operation_key(item)
                    if operations.get(key) != item:
                        continue
                    cp = checkpoints[key]
                    evidence[name] = {'checkpoint': cp, 'response_candidates': candidates[key]}
                    if cp['state'] == 'PLANNED':
                        status = 'NOT_PROCESSED'
                    elif cp['state'] in PARTIAL_PHASES:
                        status = 'UPLOAD_INCOMPLETE'
                    elif cp['state'] in {'ATTACHED', 'DOCUMENT_VERIFIED'}:
                        status = 'DOCUMENT_URL_PENDING'
                        files[name]['remote_document_ids'] = [cp['document_id']]
                    elif cp['state'] == 'DOCUMENT_CREATED':
                        status = 'DOCUMENT_VERIFICATION_PENDING'
                    else:
                        status = 'OUTCOME_UNKNOWN'
                    files[name].update(status=status, reasons=[status])
            except (OSError, ValidationError, ValueError, KeyError, TypeError, sqlite3.Error):
                # Hot rollback journal or locked DB: keep the uncertain evidence, never recover it.
                pass
        _verify_saved_urls(files, state)
        moves = _recover_moves(technical, initial.get('planned_moves', []))
        planned = len(initial['operations']) + len(initial['deferred'])
        totals = load_totals(files.values(), planned, len(attempted), moves)
        report = {'run_id': state['run_id'], 'profile': state['profile'],
                  'run_status': 'INTERRUPTED', 'pdf_totals': totals,
                  'mode': 'RECOVERED_REPORT',
                  'files': list(files.values()), 'folders': folders, 'checkpoints': evidence,
                  'moves': moves,
                  'counts': dict(Counter(f['status'] for f in files.values())),
                  'plan_sha256': initial['plan_sha256'], 'quarantined': initial['quarantined'],
                  'quarantined_folders': initial['quarantined_folders']}
        _atomic(technical / 'прерванная-партия.json', _json(report))
        _atomic(root / 'pdf_upload_preview.csv', customer_pdf_csv(report))
        lines = ['# Итоги прерванной загрузки ' + state['profile'].upper(), '',
                 'Run ID: ' + state['run_id'], 'Восстановлено по сохранённому состоянию.', '',
                 'Статус запуска: Прерван', *total_lines(totals), '',
                 *[f'- {label}: {count}' for label, count in result_counts(report).items()], '',
                 'Подробности: [pdf_upload_preview.csv](pdf_upload_preview.csv).',
                 'Сохраните SQLite и журнал. Не повторяйте неизвестные операции.',
                 ('План для продолжения: [ПЛАН.json](ПЛАН.json).'
                  if (root / 'ПЛАН.json').is_file() else
                  'Нет плана загрузки PDF. Проверьте результаты перед новым запуском.'),
                 'Excel: ' + literal(state['excel'])]
        _atomic(root / 'ИТОГИ.md', '\n'.join(lines).encode('utf-8'))
        return True
    except (OSError, ValidationError, ValueError, KeyError, TypeError):
        return False


def _recover_moves(technical, plans):
    planned = {p['source']: p for p in plans}
    moves = {}
    for path in technical.glob('*-moves/result-*/move.json'):
        try:
            raw = read_snapshot(path, 64 * 1024)
            manifest = _read_json(path.parent / 'COMPLETE.json', 65536)
            record = json.loads(raw)
            expected = planned.get(record['source'])
            if (manifest.get(path.name) == hashlib.sha256(raw).hexdigest()
                    and expected and all(record.get(k) == v for k, v in expected.items())):
                moves[record['source']] = record
        except (OSError, ValidationError, ValueError, KeyError, TypeError):
            continue
    return list(moves.values())


def _verify_saved_urls(files, state):
    """After loss of a report event, confirm a URL only from the actual workbook on disk."""
    pending = [f for f in files.values() if f['status'] in {
        'DOCUMENT_URL_PENDING', 'UPLOADED_URL_SAVE_FAILED'} and len(f['remote_document_ids']) == 1]
    if not pending or not state.get('sheet'):
        return
    from sarex_loader.audit import audit_preview_registry
    from sarex_loader.config import RunConfig

    try:
        excel = checked_path(local_path(state['excel']), directory=False)
        registry = audit_preview_registry(RunConfig('audit', excel.parent, excel, state['profile']),
                                          state['sheet'])
        rows = {r['id_key']: r for r in registry['records'] if r['id_key']}
        ids = Counter(r['id_key'] for r in registry['records'])
        for file in pending:
            if len(file['excel_candidates']) != 1:
                continue
            selected = file['excel_candidates'][0]
            identifier = selected['id']
            row = rows.get(identifier)
            url = f"https://lk.sarex.io/documentations/{file['remote_document_ids'][0]}"
            if (row and ids[identifier] == 1 and all(row[k] == selected[k] for k in (
                    'number', 'date', 'office', 'contractor'))
                    and row['url_hash'] == hashlib.sha256(url.encode()).hexdigest()):
                file.update(status='UPLOADED_AND_SAVED', reasons=[])
    except (OSError, ValidationError, ValueError, KeyError, TypeError):
        pass
