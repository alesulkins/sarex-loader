"""Local, reviewable continuation evidence for the existing production loader."""

import json
import re
from io import BytesIO
from pathlib import Path
from zipfile import ZIP_DEFLATED, BadZipFile, ZipFile
from zlib import error as ZlibError

from sarex_loader.api_models import valid_id
from sarex_loader.config import checked_path, local_path
from sarex_loader.file_safety import read_snapshot
from sarex_loader.folder_resolver import safe_component
from sarex_loader.journal import fingerprint
from sarex_loader.pdf_scan import MAX_ENTRIES
from sarex_loader.recursive_gateway import PROFILE_ROOTS
from sarex_loader.safety import ValidationError

ROW_FIELDS = ('sheet', 'row', 'id', 'number', 'date', 'office', 'contractor')
PLAN_LIMIT = 32 * 1024**2


def entry_for(file, digest, index=None):
    row, = file['excel_candidates']
    folder = file.get('folder_id')
    if folder:
        if index is None:
            path = file['resolved_path_ids']
            name = file['resolved_folder_name']
        else:
            path = list(index.documents[folder].path_ids)
            name = index.documents[folder].name
        parent = path[:-1]
    else:
        parent = file['parent_path']
        name = file['naming']['name']
    return {
        'sha256': digest,
        'row': {key: row[key] for key in ROW_FIELDS},
        'match_level': row.get('match_level', 'STRICT'),
        'selection': file.get('registry_selection', 'unique'),
        'route_confirmation': file.get('route_confirmation', 'not_requested'),
        'confirmation_source': file.get('confirmation_source', 'none'),
        'date_confirmation': file.get('date_confirmation', 'not_requested'),
        'discrepancies': sorted(file.get('confirmed_discrepancies', [])),
        'folder_id': folder,
        'parent_path': list(parent),
        'folder_name': name,
        'full_path': file['full_path'],
    }


def trial_plan(report, review, excel, pdf, profile, *, create_and_load=False):
    """Export only selected, content-checked PDFs using the continuation format."""
    if not report['pdf_contents_read'] or review['mode'] != 'DRY_RUN_REVIEW':
        raise ValidationError('Для сохраняемого пробного плана нужна проверка содержимого PDF.')
    files = {f['filename']: f for f in report['files']}
    entries = {}
    for decision in review['decisions']:
        if decision['status'] not in {'METADATA_MATCH', 'MONTH_REQUIRED'}:
            continue
        name = decision['filename']
        row, file = decision['selected'], files[name]
        if not file['sha256'] or file['reason'] or file['duplicate_groups']:
            raise ValidationError('PDF пробного плана не прошёл проверку содержимого.')
        entries[name] = entry_for({
            **row, 'excel_candidates': [row], 'registry_selection': decision['selection'],
            'route_confirmation': decision['route_confirmation'],
            'confirmation_source': decision['confirmation_source'],
            'date_confirmation': decision['date_confirmation'],
            'confirmed_discrepancies': decision['confirmed_discrepancies'],
        }, file['sha256'])
    if not entries:
        return None
    plan = {'mode': 'DRY_RUN_LOAD_PLAN', 'dry_run': True, 'write_enabled': False,
            'excel': str(excel),
            'excel_sha256': review['excel_sha256'], 'review_sha256': review['sha256'],
            'resume': {'version': 1, 'profile': profile, 'root_id': PROFILE_ROOTS[profile][0],
                       'pdf': str(pdf), 'sheet': review['sheet'], 'entries': entries,
                       'create_and_load': create_and_load, 'origin': 'dry_run'}}
    return {**plan, 'sha256': fingerprint(plan)}


def same_row_and_route(row, saved):
    """Compare fresh evidence, allowing a moved row or a newly created approved month."""
    if any(row.get(key) != saved['row'][key] for key in ROW_FIELDS if key != 'row'):
        return False
    if (row.get('match_level', 'STRICT') != saved['match_level']
            or row.get('full_path') != saved['full_path']):
        return False
    folder = row.get('folder_id')
    if folder:
        path = row.get('resolved_path_ids') or []
        return (path == [*saved['parent_path'], folder]
                and saved['folder_id'] in (None, folder))
    return (saved['folder_id'] is None and row.get('parent_path') == saved['parent_path']
            and (row.get('naming') or {}).get('name') == saved['folder_name'])


def read_plan(path, profile):
    """A saved plan is input evidence, never authority to issue a resource POST."""
    path = checked_path(local_path(path), directory=False)
    if path.suffix.casefold() != '.json':
        raise ValidationError('Укажите ПЛАН.json или ПРОБНЫЙ_ПЛАН.json из папки отчёта.')
    return _parse_plan(read_snapshot(path, PLAN_LIMIT), path, profile)


def _parse_plan(payload, path, profile):
    try:
        plan = json.loads(payload)
        if not isinstance(plan, dict) or plan.get('sha256') != fingerprint(
                {key: value for key, value in plan.items() if key != 'sha256'}):
            raise ValueError
        saved = plan['resume']
        root = PROFILE_ROOTS[profile][0]
        if (saved['version'] != 1 or saved['profile'] != profile
                or saved['root_id'] != root or type(saved['entries']) is not dict
                or not 1 <= len(saved['entries']) <= MAX_ENTRIES
                or type(saved['sheet']) is not str or not saved['sheet']
                or type(saved['create_and_load']) is not bool
                or saved.get('origin') not in (None, 'dry_run')
                or not re.fullmatch('[0-9a-f]{64}', plan['excel_sha256'])):
            raise ValueError
        if saved.get('origin') == 'dry_run' and (
                plan.get('mode') != 'DRY_RUN_LOAD_PLAN'
                or not re.fullmatch('[0-9a-f]{64}', plan['review_sha256'])):
            raise ValueError
        for name, entry in saved['entries'].items():
            row, parent = entry['row'], entry['parent_path']
            if (not safe_component(name) or not name.lower().endswith('.pdf')
                    or not re.fullmatch('[0-9a-f]{64}', entry['sha256'])
                    or set(row) != set(ROW_FIELDS) or row['sheet'] != saved['sheet']
                    or type(row['row']) is not int or row['row'] < 2
                    or not all(isinstance(row[k], str) and row[k] for k in ROW_FIELDS
                               if k != 'row')
                    or not isinstance(parent, list) or not parent or root not in parent
                    or not all(valid_id(i) for i in parent) or len(parent) != len(set(parent))
                    or entry['folder_id'] is not None and not valid_id(entry['folder_id'])
                    or not safe_component(entry['folder_name'])
                    or not isinstance(entry['full_path'], str)
                    or entry['match_level'] not in {'STRICT', 'NUMBER_DATE', 'NUMBER_ONLY'}
                    or entry['selection'] not in {'unique', 'operator'}
                    or entry['route_confirmation'] not in {'confirmed', 'not_requested'}
                    or entry.get('confirmation_source', 'none') not in {
                        'none', 'individual', 'group', 'saved_plan'}
                    or entry['date_confirmation'] not in {'confirmed', 'not_requested'}
                    or not isinstance(entry['discrepancies'], list)
                    or any(not isinstance(code, str) for code in entry['discrepancies'])):
                raise ValueError
        excel = checked_path(local_path(plan['excel']), directory=False)
        pdf = checked_path(local_path(saved['pdf']), directory=True)
        if excel.suffix.lower() != '.xlsx' or excel.name.startswith('~$'):
            raise ValueError
        return {**saved, 'excel': str(excel), 'pdf': str(pdf), 'plan_file': str(path),
                'excel_sha256': plan['excel_sha256'], 'plan_sha256': plan['sha256']}
    except (KeyError, ValueError, TypeError, OSError, AttributeError) as exc:
        raise ValidationError(
            'Сохранённый план повреждён или относится к другому профилю.') from exc


def requested_plan(path, profile, settings):
    """Only reconstruct a missing file belonging to a known interrupted batch."""
    from sarex_loader.batch_state import interrupted_batches

    path = local_path(path).absolute()
    if path.name == 'ПЛАН.json' and not path.exists() and not path.is_symlink():
        for batch in interrupted_batches(settings, profile):
            if (batch['directory'] == path.parent and batch.get('plan_sha256')
                    and batch.get('has_resume_entries') is not False):
                return interrupted_plan(batch, profile)
    return read_plan(path, profile)


def _backup(root):
    # A cooperative stop can finish packing the reports before the next start.
    # Inspect exactly one bounded member in memory. Never extract the archive.
    backups = list((root / 'технические данные').glob('*-approved-plan/plan.json'))
    if len(backups) == 1:
        return read_snapshot(checked_path(backups[0], directory=False), PLAN_LIMIT)
    archive = root / 'технические-данные.zip'
    if not backups and archive.is_file():
        try:
            raw = read_snapshot(checked_path(archive, directory=False), 128 * 1024**2)
            with ZipFile(BytesIO(raw)) as zipped:
                member, = [f for f in zipped.infolist()
                           if re.fullmatch(r'[^/\\]+-approved-plan/plan\.json', f.filename)]
                if (member.compress_type == ZIP_DEFLATED and member.file_size <= PLAN_LIMIT
                        and not member.flag_bits & 1):
                    payload = zipped.read(member)
                    if len(payload) == member.file_size:
                        return payload
        except (BadZipFile, ValueError, RuntimeError, ZlibError, OSError, EOFError) as exc:
            raise ValidationError('Не удалось проверить план из технического архива.') from exc
    raise ValidationError('ПЛАН.json утрачен. Продолжение без исходного списка PDF '
                          'запрещено. Сохраните журнал и проверьте отчёт партии.')


def interrupted_plan(batch, profile):
    """Bind automatic continuation to the original batch, including after plan loss."""
    root = batch['directory']
    path = root / 'ПЛАН.json'
    expected = batch.get('plan_sha256')
    if not path.exists() and not path.is_symlink():
        if (batch.get('stage') == 'PREPARATION' and not expected
                and batch.get('has_resume_entries') is None):
            if 'source_plan' not in batch and 'source_sha256' not in batch:
                return None  # Interrupted before planning a new, unrestricted scan.
            if not isinstance(batch.get('source_plan'), str):
                raise ValidationError('Нет ссылки на исходный план. Продолжение запрещено.')
            saved = read_plan(batch['source_plan'], profile)
            if (saved['plan_sha256'] != batch.get('source_sha256')
                    or saved['sheet'] != batch.get('sheet')
                    or saved['pdf'] != batch.get('pdf') or saved['excel'] != batch.get('excel')):
                raise ValidationError('Исходный план изменился. Продолжение запрещено.')
            return saved
        if not expected:
            raise ValidationError('Не удалось подтвердить исходный план партии.')
        payload = _backup(root)
        saved = _parse_plan(payload, path, profile)
        if saved['plan_sha256'] != expected:
            raise ValidationError('Резервная копия плана не соответствует прерванной партии.')
        write_visible_plan(path, payload)
        print('ПЛАН.json восстановлен из проверенной копии в технических данных.')
    saved = read_plan(path, profile)
    if expected and saved['plan_sha256'] != expected:
        raise ValidationError('ПЛАН.json не соответствует прерванной партии.')
    if not expected and batch.get('stage') != 'PREPARATION':
        raise ValidationError('Не удалось подтвердить исходный план партии.')
    return saved


def write_visible_plan(path: Path, payload: bytes):
    """Persist the continuation file before any mutations, without replacing an old plan."""
    from sarex_loader.file_safety import write_new_file

    if len(payload) > PLAN_LIMIT:
        raise ValidationError('План продолжения превышает лимит. Разделите партию PDF.')
    write_new_file(path, payload)
