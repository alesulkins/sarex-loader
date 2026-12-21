"""Customer boundary: one profile, one workbook, one flat PDF directory, one fresh tree."""

import hashlib
import json
import subprocess
import time
import tomllib
from datetime import UTC, datetime
from importlib.resources import files
from uuid import uuid4

from sarex_loader import interaction
from sarex_loader.config import checked_path, local_path
from sarex_loader.gateway_checkpoint import GatewayCheckpoint
from sarex_loader.preview_tree_cache import PreviewTreeCache, describe_snapshot
from sarex_loader.profile_auth import use_settings
from sarex_loader.recovery_config import parse_recovery_config
from sarex_loader.reports import _write_bundle
from sarex_loader.safety import ValidationError
from sarex_loader.tree_acceptance import completed_tree
from sarex_loader.tree_source import read_tree, snapshot_payloads, tree_snapshot, tree_summary
from sarex_loader.user_settings import root_id_from_url


def profile_config(profile, excel, root_url):
    root_id = root_id_from_url(profile, root_url)
    excel = checked_path(local_path(excel), directory=False)
    data = tomllib.loads(files('sarex_loader').joinpath('profile-routes.toml').read_text('utf-8'))
    data['registries'] = [{**r, 'excel': str(excel)} for r in data['registries']
                          if r['inspection_type'] == profile]
    if (len(data['registries']) != 1
            or data['registries'][0]['root_id'] != str(root_id)):
        raise ValidationError('Профиль и правила корневой папки не согласованы.')
    data['input_root'] = str(excel.parent)
    data['filename_numbers'] = {profile: data.get('filename_numbers', {}).get(profile, {})}
    data['tree'].update(root_ids=[root_id], traversal='recursive', max_folders=2000)
    return parse_recovery_config(data)


def _run_profile(command, profile, excel, root_url, results, settings, *, pdf=None,
                no_move=False, resume=None, preview_sheet=None, refresh_tree=False,
                review_ask=None, route_ask=None, resume_plan=None, create_and_load=False,
                batch_run=None, progress=None):
    if command not in ('preview', 'fill', 'load'):
        raise ValidationError('Неизвестная команда.')
    if refresh_tree and (command != 'preview' or resume is not None):
        raise ValidationError('Обновление снимка разрешено в Preview и dry-run без --resume.')
    config = profile_config(profile, excel, root_url)
    results = checked_path(local_path(results), directory=True)
    protected = [config.root]
    if command in ('preview', 'load'):
        pdf = checked_path(local_path(pdf), directory=True)
        protected.append(pdf)
    elif pdf is not None:
        raise ValidationError('Восстановление ссылок не принимает каталог PDF.')
    if any(results.is_relative_to(p) or p.is_relative_to(results) for p in protected):
        raise ValidationError('Папка результатов должна находиться отдельно от Excel и PDF.')
    preview_registry = None
    if command == 'fill' and preview_sheet is None:
        from sarex_loader.excel_io import PREVIEW_FILE_BYTES, preview_sheet_names
        from sarex_loader.file_safety import read_snapshot

        names = preview_sheet_names(read_snapshot(config.registries[0].excel, PREVIEW_FILE_BYTES))
        if len(names) != 1:
            raise ValidationError('Для восстановления ссылок выберите лист Excel.')
        preview_sheet, = names
    if preview_sheet is not None and command in ('preview', 'load'):
        from sarex_loader.audit import audit_preview_registry

        preview_registry = audit_preview_registry(config.registries[0], preview_sheet)
        print(f'Прочитан лист «{preview_sheet}». Строк Excel: '
              f"{preview_registry['summary']['validated_rows']}.")
        if resume_plan is not None and preview_registry['sha256'] != resume_plan['excel_sha256']:
            print('Excel изменился после сохранения плана. Проверяются текущие строки '
                  'и уже заполненные URL.')
    run_id = (batch_run.state['run_id'] if batch_run is not None else
              progress.run_id if progress is not None else uuid4().hex)
    print(f'ID запуска: {run_id}. Реестр: {profile}.')
    prefix = (command + '-' + profile + '-' + datetime.now(UTC).strftime('%Y%m%dT%H%M%S')
              + '-' + run_id[:8])
    cache_preview = command == 'preview' and (preview_sheet is not None or refresh_tree)
    index, compact_checkpoint = _profile_tree(
        config.tree, profile, results, prefix, settings, protected, resume=resume,
        cache_preview=cache_preview, refresh_tree=refresh_tree)
    interaction.progress('Поиск документов' if command == 'fill' else 'Проверка PDF',
                         safe_point=True)
    output = results / prefix
    route_discovery = None
    if route_ask is not None:
        from sarex_loader.route_discovery import RouteStore, prepare

        try:
            store = RouteStore(profile, config.tree,
                               hashlib.sha256(settings.username.encode('utf-8')).hexdigest(),
                               [config.registries[0].excel, *protected[1:], results])
        except ValidationError:
            print('Локальный словарь маршрутов недоступен. Используются согласованные правила.')
        else:
            def route_discovery(cfg, registry, tree, entries):
                return prepare(cfg, registry, tree, entries, store,
                               None if resume_plan is not None else route_ask)
    if command in ('preview', 'load'):
        from sarex_loader.upload_preview import run_full_preview

        print('Проверка PDF верхнего уровня. Только план перемещения; '
              'исходные PDF остаются на месте.')
        if command == 'preview':
            print('Проверяется содержимое PDF и вычисляются контрольные суммы SHA-256.')
        preview_output = output if command == 'preview' else results / (prefix + '-preview')
        report = run_full_preview(config, {profile: [pdf]}, preview_output, flat=True,
                                  move_not_found=False, plan_moves=True, tree_index=index,
                                  preview_registry=preview_registry, include_tree_snapshot=False,
                                  route_discovery=route_discovery, run_id=run_id,
                                  verify_contents=command == 'preview', progress=progress,
                                  filenames=set(resume_plan['entries'])
                                  if resume_plan is not None else None)
        if resume_plan is not None:
            report['resume_missing'] = sorted(resume_plan['entries'].keys() - {
                f['filename'] for f in report['files']})
        if command == 'load':
            from sarex_loader.production_upload import run

            invalidated = False

            def invalidate_cache():
                nonlocal invalidated
                invalidated = True
                cache = getattr(index, 'cache_to_invalidate', None)
                if cache is not None:
                    try:
                        cache.invalidate()
                    except (OSError, ValidationError, subprocess.SubprocessError):
                        print('Не удалось обновить кэш. Для следующего Preview '
                              'используйте --refresh-tree.')

            try:
                report = run(config, index, report, pdf, config.registries[0].excel, output,
                             settings, no_move=no_move, ask=review_ask or input,
                             visible_plan=results.parent / 'ПЛАН.md',
                             before_write=invalidate_cache, resume_plan=resume_plan,
                             create_and_load=create_and_load, batch_run=batch_run)
            finally:
                if invalidated:
                    invalidate_cache()
        else:
            print(f"Проверено PDF: {report['counts']['total_pdf']}. "
                  f"Сопоставлено: {report['counts']['matched_excel']}. Загрузка запрещена.")
            for file in report['files']:
                if file['status'] != 'READY_BY_METADATA':
                    print(f"Файл {file['filename']}: {file['reason_description']}")
    else:
        from sarex_loader.recovery import run_recovery

        report = run_recovery(config, read_tree=True, tree_index=index, write_copy=True,
                              fill_sheet=preview_sheet, output_dir=output,
                              require_complete_children=True, include_tree_snapshot=False,
                              route_discovery=route_discovery, run_id=run_id, progress=progress)
        print(f"Лист «{preview_sheet}». Записано новых URL в копию Excel: "
              f"{report['urls_written']}. Заполненные URL сохранены.")
        pending = len(report['observed_candidates_pending_completeness'])
        if pending:
            print(f'Найдено кандидатов, ожидающих подтверждения полноты списка детей: {pending}. '
                  'Эти URL в копию не записаны.')
    if command != 'load':
        print('Этот режим не создаёт папки Sarex. Результат: ' + str(output))
    report['output_directory'] = str(output)
    if compact_checkpoint is not None:
        report['compact_checkpoint'] = compact_checkpoint
    return report


def _profile_tree(source, profile, results, prefix, settings, protected, *,
                  resume, cache_preview, refresh_tree):
    principal = hashlib.sha256(settings.username.encode('utf-8')).hexdigest()
    cache = None
    try:
        cache = PreviewTreeCache(source, profile, principal, [*protected, results])
        if cache_preview:
            if not refresh_tree and resume is None and (saved := cache.load()) is not None:
                interaction.progress(describe_snapshot(saved.preview_cache_info))
                print(describe_snapshot(saved.preview_cache_info))
                print(f'Папок в снимке: {len(saved.queried_folders)}. '
                      'Обращения к Sarex для обхода: 0.')
                return saved, None
    except (OSError, ValidationError):
        print('Локальный снимок недоступен для этого профиля. Начинается свежий обход.')

    label = {'sk': 'СК', 'vk': 'ВК'}[profile]
    print(f'Рекурсивное чтение раздела {label} через Gateway.')
    interaction.progress('Получение дерева Sarex', safe_point=True)
    checkpoint_path = local_path(resume) if resume else results / (prefix + '-checkpoint')
    last = 0

    def progress(done, pending, objects):
        nonlocal last
        interaction.progress(f'Чтение Sarex · папок {done} · осталось веток {pending} '
                             f'· объектов {objects}', safe_point=True)
        if time.monotonic() - last >= 20:
            print(f'Прочитано папок: {done}; ожидают: {pending}; объектов: {objects}.', flush=True)
            last = time.monotonic()

    print('Checkpoint для продолжения прерванного обхода: ' + str(checkpoint_path))
    with use_settings(settings), GatewayCheckpoint(
            checkpoint_path, source, principal, protected, resume=bool(resume)) as checkpoint:
        index = read_tree(source, set(), allow_browser=True, checkpoint=checkpoint,
                          progress=progress)
    stored = False
    if cache is not None and cache_preview:
        try:
            stored = cache.store(index)
        except (ValidationError, OSError, subprocess.SubprocessError):
            print('Не удалось сохранить снимок в локальном кэше. Диагностика останется в отчёте.')
    if not cache_preview:
        index.cache_to_invalidate = cache
    if stored:
        print(describe_snapshot(index.preview_cache_info))
        print('Файл кэша: ' + str(cache.path))
    else:
        tree = tree_summary(source, index)
        payloads = snapshot_payloads(tree_snapshot(source, index), source.max_response_bytes)
        payloads['tree-diagnostics.json'] = json.dumps(tree, ensure_ascii=False, indent=2).encode()
        cache_path = results / (prefix + '-tree')
        _write_bundle(cache_path, payloads, protected)
        if not index.observation['root_verified']:
            raise ValidationError('Корень не подтверждён сервером; обработка остановлена. '
                                  'Диагностика сохранена: ' + str(cache_path))
    metrics = index.refresh_metrics
    print(index.observation['completeness_description'])
    print(f"Прочитано папок: {len(index.queried_folders)}; GET: {metrics['get_attempts']}; "
          f"PDF: {metrics['pdf_documents']}; повторов GET: {metrics['get_retries']}; "
          f"неисследованных папок: {metrics['folders_unchecked']}.")
    return index, checkpoint_path.name if completed_tree(index) and resume is None else None


def run_profile(command, profile, excel, root_url, results, settings, *, pdf=None,
                no_move=False, resume=None, preview_sheet=None, review_ask=None,
                refresh_tree=False, route_ask=None, resume_plan=None, create_and_load=False):
    from sarex_loader.run_results import execute_with_reports

    return execute_with_reports(_run_profile, command, profile, excel, root_url,
                                results, settings, pdf=pdf, no_move=no_move, resume=resume,
                                preview_sheet=preview_sheet, review_ask=review_ask,
                                refresh_tree=refresh_tree, route_ask=route_ask,
                                resume_plan=resume_plan, create_and_load=create_and_load)
