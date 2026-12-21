"""One customer report directory; archive only this run's successful diagnostics."""

import json
import os
import shutil
from contextlib import redirect_stderr, redirect_stdout
from datetime import datetime
from pathlib import Path
from zipfile import ZIP_DEFLATED, ZipFile

from sarex_loader.config import checked_path, local_path
from sarex_loader.console import print_preview_matches
from sarex_loader.customer_reports import (
    RUN_LABELS,
    customer_pdf_csv,
    result_counts,
    run_status,
    total_lines,
)
from sarex_loader.messages import describe
from sarex_loader.safety import ValidationError

REPORT_PRIORITY = ('ПЛАН.md', 'ПРОБНЫЙ_ПЛАН.md', 'ПРОБНЫЙ_ПЛАН.json',
                   'ТРЕБУЕТ_СВЕРКИ.md', 'ПАПКИ.md',
                   'pdf_upload_preview.csv', 'recovery_results.csv', 'ПЛАН.json')


def report_order(path):
    return (REPORT_PRIORITY.index(path.name) if path.name in REPORT_PRIORITY
            else len(REPORT_PRIORITY), path.suffix != '.md', path.name)


def new_directory(base, protected):
    base = local_path(base) if base else Path.home() / 'Downloads'
    base = base.absolute()
    # Inspect existing ancestors before creating directories; never follow symlinks.
    existing = base
    while not existing.exists() and not existing.is_symlink():
        existing = existing.parent
    checked_path(existing, directory=True)
    if any(base.is_relative_to(p) for p in protected):
        raise ValidationError('Папка отчётов должна находиться отдельно от Excel и PDF.')
    base.mkdir(parents=True, exist_ok=True)
    checked_path(base, directory=True)
    name = datetime.now().strftime('отчет-%Y-%m-%d-%H-%M-%S')
    for suffix in range(1000):
        root = base / (name + (f'-{suffix}' if suffix else ''))
        if any(root.is_relative_to(p) or p.is_relative_to(root) for p in protected):
            raise ValidationError('Папка отчёта пересекается с исходными данными.')
        try:
            root.mkdir(mode=0o700)
            return root
        except FileExistsError:
            continue
    raise ValidationError('Не удалось выбрать новое имя папки отчёта.')


def pack_technical(technical, target, *, compact_checkpoint=None, log=None):
    paths = []
    for path in sorted(technical.iterdir()):
        if path.name == compact_checkpoint and path.name.endswith('-checkpoint'):
            continue
        paths.append(path)
        if path.is_dir() and not path.is_symlink():
            paths.extend(sorted(path.rglob('*')))
    for path in paths:
        checked_path(path, directory=path.is_dir())
    with ZipFile(target, 'x', compression=ZIP_DEFLATED) as archive:
        if log is not None:
            archive.write(checked_path(log, directory=False), log.name)
        for path in paths:
            if path.is_file():
                archive.write(path, path.relative_to(technical).as_posix())
    with ZipFile(target) as archive:
        if archive.testzip() is not None:
            raise ValidationError('Не удалось проверить технический архив; исходники сохранены.')
    # Windows _commit/fsync requires a writable descriptor; do not truncate the ZIP.
    with target.open('r+b') as stream:
        os.fsync(stream.fileno())
    if os.name != 'nt':
        from sarex_loader.file_safety import directory_fd

        with directory_fd(target.parent) as fd:
            os.fsync(fd)
    # Only a fresh, owned, completed run directory, never a resume source or upload journal.
    shutil.rmtree(technical)


def execute_with_reports(worker, command, profile, excel, root_url, results, settings,
                         *, pdf=None, no_move=False, resume=None, preview_sheet=None,
                         review_ask=None, refresh_tree=False, route_ask=None,
                         resume_plan=None, create_and_load=False):
    if review_ask is not None and not (
            command == 'load' or (command == 'preview' and preview_sheet is not None)):
        raise ValidationError('Выбор строк доступен для загрузки и dry-run.')
    source = checked_path(local_path(excel), directory=False)
    if source.name.startswith('~$'):
        raise ValidationError('Выбран временный файл Excel (~$). Укажите сам реестр .xlsx.')
    protected = [source.parent]
    if pdf is not None:
        protected.append(checked_path(local_path(pdf), directory=True))
    base = results or settings.results_dir
    if (base is None and preview_sheet is not None
            and any((Path.home() / 'Downloads').is_relative_to(p) for p in protected)):
        base = Path.home() / 'Sarex-отчёты'
    from sarex_loader import interaction

    root = new_directory(base, protected)
    if (channel := interaction.current.get()) is not None:
        channel.report_root = root
    interaction.progress('Чтение реестра Excel')
    technical = root / 'технические данные'
    technical.mkdir()
    log = root / 'журнал.txt'
    summary = root / 'ИТОГИ.md'
    summary.write_text(
        f'# Итоги {profile.upper()}\n\nРежим: {command}.\n\n'
        'Запуск ещё не завершён. При остановке сохраните журнал и checkpoint.\n'
        'Подробный ход работы: [журнал.txt](журнал.txt).\n', encoding='utf-8')
    print('Начало проверки. Отчёты: ' + str(root))
    print('Подробный ход работы: ' + str(log))
    batch_run = progress = None
    published_summary = False
    try:
        options = {} if preview_sheet is None else {'preview_sheet': preview_sheet}
        if command == 'load':
            from sarex_loader.batch_state import BatchRun

            batch_run = BatchRun(root, profile, source, pdf, preview_sheet, root_url, settings,
                                 create_and_load=create_and_load, source_plan=resume_plan,
                                 no_move=no_move)
            options['batch_run'] = batch_run
        else:
            from sarex_loader.read_progress import ReadProgress

            progress = ReadProgress(root, command, profile, preview_sheet)
            options['progress'] = progress
        if command == 'load' and review_ask is not None:
            options['review_ask'] = review_ask
        if refresh_tree:
            options['refresh_tree'] = True
        if resume_plan is not None:
            options['resume_plan'] = resume_plan
        if create_and_load:
            options['create_and_load'] = True
        if route_ask is not None:
            import sys

            terminal = sys.stdout

            def choose_route(prompt):
                with redirect_stdout(terminal):
                    return route_ask(prompt)

            options['route_ask'] = choose_route
        with (log.open('x', encoding='utf-8', buffering=1) as stream,
              redirect_stdout(stream), redirect_stderr(stream)):
            report = worker(command, profile, excel, root_url, technical, settings,
                            pdf=pdf, no_move=no_move, resume=resume, **options)
        if batch_run is not None:
            report['run_id'] = batch_run.state['run_id']
        else:
            progress.close_stream()
            report.setdefault('run_id', progress.run_id)
        if batch_run is not None:
            batch_run.update(stage='REPORTING')
        output = Path(report['output_directory'])
        review_directory = None
        saved_trial = None
        if review_ask is not None and command == 'preview':
            from sarex_loader.dry_run_review import review_payloads, review_preview
            from sarex_loader.load_plan import trial_plan, write_visible_plan
            from sarex_loader.reports import _write_bundle

            print('Результаты автоматического сопоставления:')
            print_preview_matches(report)
            review = review_preview(report, source, pdf, ask=review_ask,
                                    resume_entries=resume_plan['entries']
                                    if resume_plan is not None else None)
            review_directory = technical / 'пробный-план'
            _write_bundle(review_directory, review_payloads(review), protected)
            saved_trial = trial_plan(report, review, source, pdf, profile,
                                     create_and_load=create_and_load)
            if saved_trial is not None:
                write_visible_plan(root / 'ПРОБНЫЙ_ПЛАН.json',
                                   json.dumps(saved_trial, ensure_ascii=False, indent=2).encode())
            report['dry_run_review'] = review
            report['confirmation_counts'] = review['confirmation_counts']
            report['counts']['approved_date_conflicts'] = sum(
                d['date_confirmation'] == 'confirmed' for d in review['decisions'])
            report['counts']['approved_weak_matches'] = sum(
                d['route_confirmation'] == 'confirmed' for d in review['decisions'])
        visible = []
        if command == 'fill':
            filename = f'registry-{profile}.xlsx'
            copy = checked_path(output / filename, directory=False).rename(root / filename)
            report['excel_copy'] = str(copy)
        paths = list(output.iterdir())
        if review_directory is not None:
            paths.extend(review_directory.iterdir())
        for path in sorted(paths):
            if (path.suffix in ('.md', '.csv')
                    and path.name not in {'PDF_UPLOAD_PREVIEW.md', 'recovery_summary.csv',
                                          'recovery_issues.csv'}):
                if path.name == 'pdf_upload_preview.csv':
                    raw = customer_pdf_csv(report)
                    if batch_run is not None:
                        batch_run.publish(path.name, raw)
                    else:
                        (root / path.name).write_bytes(raw)
                elif batch_run is not None:
                    batch_run.publish(path.name, path.read_bytes())
                else:
                    shutil.copyfile(path, root / path.name)
                visible.append(root / path.name)
        if (root / 'ПЛАН.md').is_file():
            visible.append(root / 'ПЛАН.md')
        if (root / 'ПЛАН.json').is_file():
            visible.append(root / 'ПЛАН.json')
        if saved_trial is not None:
            visible.append(root / 'ПРОБНЫЙ_ПЛАН.json')
        # Keep original Excel backups directly accessible; never put the only backup in ZIP.
        for backup in technical.glob('*-backups'):
            backup.rename(root / 'резервные копии Excel')
        counts = report.get('counts', report.get('summary', {}))
        labels = {'total_pdf': 'Всего PDF', 'matched_excel': 'Сопоставлены с Excel',
                  'pdf_in_plan': 'PDF в рабочем плане',
                  'pdf_attempted': 'PDF рассмотрено при выполнении плана',
                  'pdf_contents_verified': 'Содержимое и SHA-256 проверены',
                  'pdf_content_errors': 'PDF не прошли проверку содержимого или доступности',
                  'ready_to_upload': 'Разрешены к загрузке сейчас',
                  'ready_by_metadata': 'Подходят по метаданным',
                  'manual_review_required': 'Ожидают индивидуального подтверждения',
                  'approved_weak_matches': 'Спорные совпадения подтверждены пользователем',
                  'already_in_sarex': 'Уже есть в Sarex',
                  'requires_folder': 'Требуется папка месяца',
                  'missing_month_unconfirmed': 'Отсутствие месяца не подтверждено',
                  'date_conflicts': 'Конфликты дат',
                  'approved_date_conflicts': 'Расхождения дат подтверждены пользователем',
                  'problem_files': 'Проблемные PDF',
                  'number_format_conflicts': 'Нестандартный номер инспекции',
                  'NUMBER_SEPARATOR_CONFLICT': 'Нестандартный номер инспекции',
                  'MATCHED': 'Однозначное совпадение', 'AMBIGUOUS': 'Неоднозначное совпадение',
                  'EXISTING_URL': 'URL уже заполнен', 'INVALID_DATA': 'Ошибка в данных',
                  'NOT_FOUND_IN_EXPORT': 'PDF не найден в выбранной папке',
                  'NOT_COVERED_BY_EXPORT': 'Папка или выдача Gateway не подтверждена',
                  'NOT_FOUND': 'Не найдено', 'SKIPPED': 'Пропущено',
                  'uploaded': 'Загружено PDF', 'urls_written': 'Записано URL',
                  'already_confirmed': 'Повторно проверено без загрузки'}
        labels['quarantined_operations'] = 'Изолировано прежних операций; требуется сверка'
        labels['unprocessed'] = 'Не обработано до остановки'
        labels['unknown_outcomes'] = 'Неопределённый исход в этом запуске'
        labels['verification_pending'] = 'Документ создан; требуется GET-проверка'
        labels['quarantined_folders'] = 'Папки месяцев с неопределённым исходом'
        labels['resume_missing'] = 'Отсутствуют PDF из сохранённого плана'
        labels['incomplete_uploads'] = 'Отправка остановлена между этапами, требуется сверка'
        report['run_status'] = run_status(report)
        status_text = RUN_LABELS[report['run_status']]
        lines = ['# Итоги ' + profile.upper(), '',
                 'Режим: ' + ('проверка PDF без загрузки' if command == 'preview'
                              else 'загрузка по подтверждённому плану' if command == 'load'
                              else 'восстановление URL в копии Excel'),
                 'Статус запуска: ' + status_text, '']
        lines += ['ID запуска: ' + report['run_id'], '']
        if report.get('access_checks'):
            lines.extend(describe(code) for code in report['access_checks'])
            lines.append('')
        if 'files' in report:
            lines += ['## Результат по PDF', '']
            if command == 'load' and 'pdf_totals' in report:
                lines += [*total_lines(report['pdf_totals']), '', '### Подробности', '']
                choices = [f['move_selected'] for f in report['files'] if 'move_selected' in f]
                if choices:
                    moved = sum(m['status'] == 'MOVED' for m in report['moves'])
                    lines += [f'В «не найдено» выбрано {sum(choices)} из {len(choices)}, '
                              f'перемещено {moved}. См. столбец «Локальное перемещение».', '']
                if not report['pdf_totals']['planned'] and not (root / 'ПЛАН.json').is_file():
                    lines += ['Нет выбранных PDF для продолжения загрузки.', '']
            else:
                lines += [f"Всего проверено PDF: **{len(report['files'])}**.", '']
            lines += [f'- {label}: {count}' for label, count in result_counts(report).items()]
            lines.append('')
            if report.get('pdf_contents_read') and command == 'preview':
                lines += [f'- {labels[k]}: {counts[k]}' for k in (
                    'pdf_contents_verified', 'pdf_content_errors') if k in counts]
            if command == 'load' and report.get('folders'):
                from collections import Counter

                folders = Counter(p['status'] for p in report['folders'])
                lines += ['### Папки месяцев', '']
                for key, label in (('CREATED', 'Создано'), ('ALREADY_EXISTS', 'Уже существуют'),
                                   ('DECLINED', 'Отклонено пользователем'),
                                   ('FORBIDDEN', 'Отказано в доступе'),
                                   ('SKIPPED', 'Не прошли проверку'),
                                   ('OUTCOME_UNKNOWN', 'Исход неизвестен')):
                    if folders[key]:
                        lines.append(f'- {label}: {folders[key]}')
                lines.append('')
            detail = ('number_format_conflicts', 'approved_date_conflicts',
                      'approved_weak_matches', 'quarantined_operations', 'quarantined_folders',
                      'verification_pending', 'incomplete_uploads', 'resume_missing')
            lines += [f'- {labels[k]}: {counts[k]}' for k in detail if counts.get(k)]
        elif command == 'fill':
            empty = report.get('empty_url_rows', 0)
            written = report.get('urls_written', 0)
            if report.get('incomplete_tree'):
                lines += ['Обход Gateway не завершён или выдача неполная. '
                          'Новые ссылки не записаны. Повторите проверку дерева.', '']
            lines += ['## Результат по Excel', '',
                      f'- Строк с пустыми URL до проверки: {empty}',
                      f'- Новых URL записано: {written}',
                      f'- Осталось пустых URL: {max(0, empty - written)}',
                      f"- URL уже заполнен: {counts.get('EXISTING_URL', 0)}", '',
                      *[f'- {labels.get(k, k)}: {v}' for k, v in counts.items()
                        if v and k not in {'MATCHED', 'EXISTING_URL'}], '']
        else:
            lines += ['## Статистика', '',
                      *[f'- {labels.get(k, k)}: {v}' for k, v in counts.items()], '']
        lines += ['', '## Что проверить', '']
        if command in {'preview', 'load'} and 'files' in report:
            lines += ['Откройте таблицу PDF. В первых столбцах указаны результат, '
                      'необходимое действие и причина. Сверьте строку Excel и путь Sarex.', '']
        if saved_trial is not None:
            lines += [f"В пробном плане сохранено PDF: {len(saved_trial['resume']['entries'])}.",
                      'Для загрузки после повторной проверки используйте '
                      f'`-load {profile} --resume-plan "путь к ПРОБНЫЙ_ПЛАН.json"`. '
                      'Повторного выбора согласованных маршрутов не потребуется. '
                      'Отправка требует отдельного подтверждения рабочего плана.', '']
        elif review_directory is not None:
            lines += ['Нет PDF, прошедших проверку и выбранных для сохранения плана.', '']
        if command == 'fill':
            lines += [f"Лист Excel: {report['fill_sheet']}.",
                      f'Копия Excel: [{filename}]({filename}). Исходная книга сохранена.',
                      'В recovery_results.csv есть все непустые строки реестра. '
                      'Чтобы увидеть пропуски, выберите «Не записан» в столбце «Запись URL». '
                      'Смотрите «Причина» и «Что проверить».', '']
        if 'preview_sheet' in report:
            from sarex_loader.preview_matching import LEVEL_LABELS

            lines += [f"Лист Excel: {report['preview_sheet']['name']}.", '',
                      *[f"- {label}: {report['matching_levels'][level]}"
                        for level, label in LEVEL_LABELS.items()
                        if report['matching_levels'].get(level)], '']
        if confirmations := report.get('confirmation_counts'):
            labels_confirmation = {'dictionary': 'По ранее подтверждённому маршруту',
                                   'group': 'PDF подтверждены группами',
                                   'accepted_groups': 'Подтверждено групп',
                                   'individual': 'Подтверждено отдельно',
                                   'saved_plan': 'Из сохранённого плана'}
            lines += ['Решения по маршрутам:', '',
                      *[f'- {labels_confirmation[key]}: {confirmations[key]}'
                        for key in labels_confirmation if confirmations.get(key)], '']
        if decisions := report.get('routing_decisions'):
            modes = {'automatic': 'найдено автоматически', 'operator': 'подтверждено пользователем',
                     'remembered': 'взято из локального словаря', 'unresolved': 'маршрут не найден'}
            lines += ['## Новые соответствия маршрутов', '',
                      *[f"- {label}: {sum(d['mode'] == mode for d in decisions)}"
                        for mode, label in modes.items() if any(d['mode'] == mode
                                                                for d in decisions)],
                      'Подробности находятся в техническом архиве.', '']
            from sarex_loader.reports import literal

            new_routes = [d for d in decisions if d['mode'] in {'automatic', 'operator'}]
            if new_routes:
                lines += ['| Офис и подрядчик Excel | Пример PDF | Папка и ID | Решение |',
                          '|---|---|---|---|']
                unique_routes = {(d['office'], d['contractor'], tuple(d['route']['ids'])): d
                                 for d in new_routes}
                for d in list(unique_routes.values())[:12]:
                    route = d['route']
                    values = (f"{d['office']} / {d['contractor']}", d['filename'],
                              ' → '.join(route['names']) + f" (ID {route['ids'][-1]})",
                              modes[d['mode']])
                    lines.append('| ' + ' | '.join(literal(value) for value in values) + ' |')
                if len(unique_routes) > 12:
                    lines.append(f'\nЕщё {len(unique_routes) - 12}: в технических данных.')
                lines.append('')
        if cache := report.get('tree', {}).get('preview_cache'):
            from sarex_loader.preview_tree_cache import describe_snapshot

            lines += [describe_snapshot(cache), 'Для свежего обхода добавьте `--refresh-tree`.',
                      f"Локальный снимок: {cache['path']}.", '']
        lines += [f'- [{p.name}]({p.name})' for p in sorted(visible, key=report_order)]
        lines += ['', 'Журнал и технические данные: '
                  '[технические-данные.zip](технические-данные.zip).',
                  ('Результаты отправок, пропусков и создания папок — в отчётах. '
                   'Создано папок: ' + str(sum(p['status'] == 'CREATED'
                                             for p in report.get('folders', []))) + '.'
                   if command == 'load' else 'Записи в Sarex и создание папок не выполнялись.'),
                  ('Запуск остановлен; журнал не сбрасывайте.' if report.get('stopped') else
                   'План отменён пользователем.' if report.get('cancelled') else ''), '']
        if report.get('resume_missing'):
            lines += ['Отсутствуют PDF из сохранённого плана:', '',
                      *[f'- {p}' for p in report['resume_missing']], '']
        if create_and_load and command == 'preview':
            lines += ['', 'При отдельном рабочем подтверждении выбранные PDF '
                      'будут загружены после создания и проверки папок месяцев.']
        if batch_run is not None:
            batch_run.publish(summary.name, '\n'.join(lines).encode('utf-8'))
        else:
            from sarex_loader.batch_state import _atomic

            progress.finish(report['run_status'])
            _atomic(summary, '\n'.join(lines).encode('utf-8'))
        published_summary = True
        pack_technical(technical, root / 'технические-данные.zip',
                       compact_checkpoint=report.get('compact_checkpoint'), log=log)
        log.unlink()
        if batch_run is not None:
            batch_run.update(stage='FINISHED', status=report['run_status'],
                             pdf_totals=report.get('pdf_totals'))
    except BaseException as exc:
        with log.open('a', encoding='utf-8') as stream:
            stream.write('\nЗапуск не завершён. Технические данные сохранены без упаковки.\n')
        try:
            status = ('Прерван пользователем' if isinstance(exc, (KeyboardInterrupt, EOFError))
                      else 'Завершён с ошибкой')
            lines = [f'# Итоги {profile.upper()}', '', f'Режим: {command}.',
                     f'Статус запуска: {status}.', '',
                     'Промежуточные данные сохранены. Итоговые количества не подтверждены.',
                     '[Журнал](журнал.txt).', '']
            if (root / 'ПЛАН.md').is_file():
                lines.append('[План](ПЛАН.md).')
            if (root / 'ПЛАН.json').is_file():
                lines.append('[План для продолжения](ПЛАН.json).')
            for checkpoint in sorted(technical.glob('*-checkpoint')):
                lines.append(f'Checkpoint Gateway: {checkpoint}.')
            if command == 'load':
                if (root / 'ПЛАН.json').is_file():
                    lines += ['', 'Для продолжения используйте -load с --resume-plan '
                              'и сохранённым ПЛАН.json.']
                else:
                    lines += ['', 'Если сохранён checkpoint Gateway, '
                              'продолжите рекурсивный обход с --resume.']
                lines += ['Сохраните постоянный SQLite-журнал. Не повторяйте '
                          'операции с неопределённым результатом вручную.']
            if progress is not None and technical.is_dir():
                progress.finish('INTERRUPTED')
                lines += ['', 'ID запуска: ' + progress.run_id, *progress.instructions()]
            if not published_summary:
                from sarex_loader.batch_state import _atomic

                _atomic(summary, ('\n'.join(lines) + '\n').encode())
            if batch_run is not None:
                from sarex_loader.batch_state import recover_report

                batch_run.update(status='INTERRUPTED')
                recover_report(root, batch_run.state)
        except (OSError, ValidationError):
            # Keep the original exception and available checkpoint/log.
            pass
        print('Запуск не завершён. Журнал и checkpoint сохранены: ' + str(root))
        print('Итоги прерванного запуска: ' + str(summary))
        raise
    finally:
        if batch_run is not None:
            batch_run.close()
        if progress is not None:
            progress.close_stream()
    report['output_directory'] = str(root)
    if cache := report.get('tree', {}).get('preview_cache'):
        from sarex_loader.preview_tree_cache import describe_snapshot

        print(describe_snapshot(cache))
    if review_directory is not None:
        counts = report['dry_run_review']['counts']
        print(f"В пробном плане: {counts.get('METADATA_MATCH', 0)}; "
              f"требуется папка месяца: {counts.get('MONTH_REQUIRED', 0)}.")
        print('Выбранные строки и маршруты: ' + str(root / 'ПРОБНЫЙ_ПЛАН.md'))
    elif 'preview_sheet' in report and command == 'preview':
        print_preview_matches(report)
    print(status_text + '. Сначала откройте: ' + str(summary))
    if command == 'fill':
        print(f"Новых URL: {report['urls_written']}. Копия Excel: {report['excel_copy']}")
    for path in sorted(visible, key=report_order):
        label = ('План для продолжения: ' if path.name in {'ПЛАН.json', 'ПРОБНЫЙ_ПЛАН.json'} else
                 'Отчёт: ' if path.suffix == '.md' else 'Подробная таблица: ')
        print(label + str(path))
    if (root / 'резервные копии Excel').exists():
        print('Резервные копии Excel: ' + str(root / 'резервные копии Excel'))
    print('Журнал и диагностика: ' + str(root / 'технические-данные.zip'))
    return report
