"""Short Russian console commands. Working runs never combine SK and VK."""

import sys

from sarex_loader.config import checked_path, local_path
from sarex_loader.console import configure_console
from sarex_loader.messages import describe
from sarex_loader.profile_workflow import run_profile
from sarex_loader.safety import ValidationError
from sarex_loader.user_settings import folder_setting, require_settings, root_id_from_url, setup

HELP = '''Sarex Loader — отдельный запуск для СК (sk) или ВК (vk).

sarex-loader -gui            Открыть графический интерфейс.
sarex-loader -setup          Сохранить/изменить локальные логин и пароль.
sarex-loader -folders on     Разрешить создание папок месяцев после подтверждения.
sarex-loader -folders off    Выключить создание папок (значение по умолчанию).
sarex-loader -folders status Показать текущую настройку создания папок.
sarex-loader -preview sk     Проверить Excel и PDF СК, прочитать всё дерево СК.
sarex-loader -preview vk     Проверить Excel и PDF ВК, прочитать всё дерево ВК.
sarex-loader -load sk        Проверить план СК и запросить разрешение загрузки.
sarex-loader -load vk        Проверить план ВК и запросить разрешение загрузки.
sarex-loader -load sk --dry-run  Проверка загрузки СК без отправки и перемещений.
sarex-loader -load vk --dry-run  Проверка загрузки ВК без отправки и перемещений.
sarex-loader -load sk --resume-plan "ПРОБНЫЙ_ПЛАН.json"  Загрузить по сохранённому dry-run.
sarex-loader -load sk --resume-plan "ПЛАН.json"  Продолжить ранее подготовленную партию.
sarex-loader -batches sk      Показать прерванные партии СК и восстановить их отчёты.
sarex-loader -batches vk      Показать прерванные партии ВК и восстановить их отчёты.
sarex-loader -load sk --create-and-load  Создать месяцы и загрузить PDF в одном запуске.
sarex-loader -fill sk        Найти ссылки СК и записать их в новую копию Excel.
sarex-loader -fill vk        Найти ссылки ВК и записать их в новую копию Excel.
sarex-loader -test-pdf       Подготовить два PDF и проверить обе папки 99-Тест (GET).
sarex-loader -test-pdf --send SHA256  Подтвердить по одному PDF в 7915046 и 7915045.
sarex-loader -open-report "ПУТЬ"  Открыть папку отчёта в файловом менеджере.
sarex-loader -diagnostics "ПУТЬ"  Создать ZIP со статистикой и кодами без исходных данных.
sarex-loader -help           Эта справка.

Windows: вместо sarex-loader можно писать .\\start.bat
macOS: вместо sarex-loader можно писать python3 start.py
Команды выполняются из распакованной папки программы.

Preview спросит Excel, предложит выбрать лист, если их несколько, затем папку PDF и корень.
Preview, Load и Fill принимают Приложение А. Если листов несколько, выберите лист профиля.
Номер инспекции может быть текстом или целым числом. Ведущие нули сохраняйте текстом.
Fill спросит Excel, лист (если их несколько) и корень. Локальные PDF не нужны.
Результат каждой строки и причины пропусков смотрите в recovery_results.csv.
Можно указать Приложение А как есть. Ссылки появятся в registry-sk.xlsx или
registry-vk.xlsx в папке отчёта. Исходная книга и уже заполненные ссылки сохраняются.
-preview и -load --dry-run создают отчёты и сохраняют локальные соответствия.
Sarex и исходники при этих командах не меняются.
В этих режимах PDF читаются целиком по частям: проверяются сигнатура, конец файла,
SHA-256 и одинаковое содержимое. Повреждённые и недоступные PDF отмечаются как ошибки.
Локальные лимиты чтения PDF — 512 МиБ на файл и 32 ГиБ суммарно.
Если Preview или Fill прерваны, откройте ИТОГИ.md для проверки сохранённых результатов.
Сопоставление: номер+дата+офис+подрядчик, затем номер+дата, затем номер.
-load и -load --dry-run предлагают выбрать строку Excel и подтвердить спорные маршруты.
Расхождения имени PDF с Excel требуют решения пользователя. Ошибки папки и дубли блокируются.
Если совпал только номер, покажут обе даты и запросят отдельное подтверждение.
Месяц назначения берётся из Excel. Отправка требует подтверждения рабочего плана.
Повторные Preview и dry-run используют кэш своего профиля и показывают дату снимка.
Для свежего обхода добавьте --refresh-tree, например: sarex-loader -preview sk --refresh-tree.
Новые папки офисов и подрядчиков сопоставляются с Excel. При спорном варианте выберите
папку по номеру, ID или ссылке; Enter пропускает выбор. Подтверждённые соответствия
запоминаются отдельно для СК и ВК в домашней папке .sarex-loader-routes.
Корень СК: https://lk.sarex.io/documentations/2066367
Корень ВК: https://lk.sarex.io/documentations/2067117
Preview показывает план перемещения в «не найдено», но ничего не перемещает.
Подпапки PDF не обходятся. -load требует отдельного подтверждения плана перед записью.
Создание папок по умолчанию выключено. Для перемещения в «не найдено» укажите номера
файлов в списке. Enter оставит всю страницу на месте. Затем проверьте общий план.
Разрешение на тип PDF проверяется отдельно. Права на папку проверьте в Sarex.
-load --no-move запрещает только перемещение PDF, но НЕ отправку разрешённых файлов.
-folders on/off меняет настройку, а не создаёт папки прямо сейчас.
При on рабочий -load отдельно спросит разрешение создать недостающие месяцы.
При --create-and-load PDF в подтверждённый новый месяц загружаются в том же запуске.
Без этого флага после создания повторите -load. Preview/fill/test-pdf папки не создают.
Для продолжения партии укажите --resume-plan "полный путь к ПЛАН.json" из отчёта.
Программа проверит прежние назначения, пропустит изменённые PDF и запросит новый план.
При обычном -load показываются найденные прерванные партии; выберите номер или Enter.
-batches sk/vk восстанавливает доступные отчёты локально. При неопределённом исходе
проверяются оставшиеся независимые операции, повтор проблемной отправки запрещён.
Для загрузки после dry-run укажите --resume-plan "путь к ПРОБНЫЙ_ПЛАН.json".
В план попадут только ранее выбранные PDF. Программа проверит актуальные данные,
повторно проверит содержимое и запросит общее подтверждение отправки.
Повторный -setup снова выключает создание. -folders status показывает настройку.
Продолжение прерванного обхода: добавьте --resume "путь к checkpoint".
Отчёты появятся автоматически в Загрузках: отчет-дата-время. Сначала откройте ИТОГИ.md.
Если реестр Preview или Fill лежит прямо в Загрузках, отчёт сохраняется в Sarex-отчёты
в домашней папке. Точный путь программа напечатает в терминале.
Полная пошаговая инструкция и примеры — README.md рядом с start.py.
'''


def ask_path(prompt, *, directory, ask=input):
    while True:
        value = ask(prompt).strip().strip('"')
        try:
            return checked_path(local_path(value), directory=directory)
        except ValidationError as exc:
            print(describe(str(exc)))


def collect_inputs(command, profile, *, ask=input):
    label = {'sk': 'СК', 'vk': 'ВК'}[profile]
    excel = ask_path(f'Полный локальный путь к Excel {label}: ', directory=False, ask=ask)
    options = {}
    if command in ('preview', 'fill', 'load'):
        from sarex_loader.audit import SHEET_PROFILES
        from sarex_loader.excel_io import PREVIEW_FILE_BYTES, preview_sheet_names
        from sarex_loader.file_safety import read_snapshot

        if excel.name.startswith('~$') or excel.suffix.lower() != '.xlsx':
            raise ValidationError('Укажите сам реестр .xlsx, без префикса ~$.')
        names = preview_sheet_names(read_snapshot(excel, PREVIEW_FILE_BYTES))
        if len(names) == 1:
            sheet = names[0]
            if SHEET_PROFILES.get(sheet, profile) != profile:
                raise ValidationError(f'Лист «{sheet}» не соответствует профилю {label}.')
        else:
            print('Листы Excel:')
            for i, name in enumerate(names, 1):
                print(f'  {i}. {name}')
            while True:
                choice = ask(f'Номер листа для {label}: ').strip()
                if choice in {str(i) for i in range(1, len(names) + 1)}:
                    sheet = names[int(choice) - 1]
                    if SHEET_PROFILES.get(sheet, profile) == profile:
                        break
                print(f'Выберите номер листа для {label}.')
        options['preview_sheet'] = sheet
    pdf = (ask_path(f'Локальная папка PDF {label}: ', directory=True, ask=ask)
           if command in ('preview', 'load') else None)
    while True:
        root_url = ask(f'Ссылка на корневую папку {label} в Sarex: ').strip()
        try:
            root_id_from_url(profile, root_url)
            break
        except ValidationError as exc:
            print(str(exc))
    return {'excel': excel, 'pdf': pdf, 'root_url': root_url, **options}


def run_prepared(command, profile, settings, options, *, inputs=None, interrupted=None,
                 saved=None, resume_path=None, create_and_load=False):
    """CLI and desktop use the same plan checks, protected inputs and resume bookkeeping."""
    if resume_path is not None:
        from sarex_loader.load_plan import requested_plan

        saved = requested_plan(resume_path, profile, settings)
    if saved is not None:
        options['resume_plan'] = saved
        create_and_load = create_and_load or (saved['create_and_load']
            and (command == 'preview' or settings.allow_folder_creation))
        inputs = {'excel': saved['excel'], 'pdf': saved['pdf'],
                  'preview_sheet': saved['sheet'],
                  'root_url': f"https://lk.sarex.io/documentations/{saved['root_id']}"}
        print('Продолжение сохранённого плана: ' + saved['plan_file'])
        print('Excel: ' + saved['excel'] + '\nPDF: ' + saved['pdf'])
    elif interrupted is not None:
        if interrupted.get('no_move'):
            options['no_move'] = True
        inputs = {'excel': interrupted['excel'], 'pdf': interrupted['pdf'],
                  'preview_sheet': interrupted['sheet'], 'root_url': interrupted['root_url']}
        checkpoints = list((interrupted['directory'] / 'технические данные').glob(
            '*-checkpoint'))
        if len(checkpoints) == 1:
            options['resume'] = checkpoints[0]
        print('Продолжение проверки прерванной партии.')
    else:
        inputs = inputs or collect_inputs(command, profile)
    if create_and_load:
        options['create_and_load'] = True
    options.setdefault('route_ask', input)
    result = run_profile(command, profile, results=settings.results_dir,
                         settings=settings, **inputs, **options)
    if command == 'load' and not result.get('cancelled') and result.get('output_directory'):
        from pathlib import Path

        from sarex_loader.batch_state import mark_continued

        new_root = Path(result['output_directory'])
        if (new_root / 'ПЛАН.json').is_file():
            previous = (interrupted['directory'] if interrupted else
                        Path(resume_path).parent if resume_path is not None else None)
            if previous is not None:
                mark_continued(previous, settings, profile, new_root)
    return result


def main(argv=None):
    configure_console()
    argv = list(sys.argv[1:] if argv is None else argv)
    if argv in (['-gui'], ['--gui']):
        try:
            from sarex_loader.desktop import main as desktop_main
        except ImportError:
            print('Не удалось запустить окно. Выполните start.bat -gui на Windows '
                  'или python3 start.py -gui на macOS для установки компонентов.')
            return 2
        return desktop_main()
    if argv in ([], ['-help'], ['--help'], ['-h']):
        print(HELP)
        return 0
    try:
        if argv[:1] == ['-folders']:
            if len(argv) != 2:
                raise ValidationError('Используйте -folders on, off или status.')
            folder_setting(argv[1])
            return 0
        if argv[0] in ('-open-report', '-diagnostics'):
            from sarex_loader.report_commands import command as report_command

            return report_command(argv)
        if argv[:1] == ['-test-pdf']:
            from sarex_loader.customer_test import command as test_command

            return test_command(argv[1:])
        if argv == ['-setup']:
            setup()
            return 0
        if len(argv) == 2 and argv[0] == '-batches' and argv[1] in ('sk', 'vk'):
            from sarex_loader.batch_state import show_interrupted

            show_interrupted(require_settings(), argv[1])
            return 0
        options = {}
        create_and_load = '--create-and-load' in argv
        if create_and_load:
            argv.remove('--create-and-load')
        resume_path = None
        if '--resume-plan' in argv:
            position = argv.index('--resume-plan')
            if position + 1 >= len(argv):
                raise ValidationError('После --resume-plan нужен путь к ПЛАН.json.')
            resume_path = argv.pop(position + 1)
            argv.pop(position)
        dry_run = '--dry-run' in argv
        if dry_run:
            argv.remove('--dry-run')
        refresh_tree = '--refresh-tree' in argv
        if refresh_tree:
            argv.remove('--refresh-tree')
        if '--no-move' in argv:
            argv.remove('--no-move')
            options['no_move'] = True
        if '--resume' in argv:
            position = argv.index('--resume')
            if position + 1 >= len(argv):
                raise ValidationError('После --resume нужен путь к checkpoint.')
            options['resume'] = argv.pop(position + 1)
            argv.pop(position)
        if (len(argv) != 2 or argv[0] not in ('-preview', '-load', '-fill')
                or argv[1] not in ('sk', 'vk')):
            raise ValidationError('Неизвестная команда или профиль. Выполните sarex-loader -help.')
        command, profile = argv[0][1:], argv[1]
        if (create_and_load or resume_path is not None) and command != 'load':
            raise ValidationError('--resume-plan и --create-and-load применяются к -load sk/vk.')
        if dry_run:
            if command != 'load':
                raise ValidationError('Флаг --dry-run применяется к -load sk/vk. '
                                      'Для просмотра используйте -preview sk/vk.')
            command = 'preview'
            options['review_ask'] = input
        elif command == 'load':
            options['review_ask'] = input
        if refresh_tree:
            if command != 'preview' or 'resume' in options:
                raise ValidationError('--refresh-tree доступен для Preview и dry-run без --resume.')
            options['refresh_tree'] = True
        settings = require_settings()
        if create_and_load and command == 'load' and not settings.allow_folder_creation:
            raise ValidationError('Для --create-and-load сначала включите -folders on.')
        interrupted = saved = None
        if command == 'load' and resume_path is None and 'resume' not in options:
            from sarex_loader.batch_state import show_interrupted
            from sarex_loader.load_plan import interrupted_plan

            interrupted = show_interrupted(settings, profile, ask=input)
            if interrupted is not None:
                saved = interrupted_plan(interrupted, profile)
        result = run_prepared(command, profile, settings, options, interrupted=interrupted,
                              saved=saved, resume_path=resume_path, create_and_load=create_and_load)
        return 3 if result.get('run_status') in {'INTERRUPTED', 'COMPLETED_WITH_ERRORS'} else 0
    except (EOFError, KeyboardInterrupt):
        print('Работа прервана. Сохранённые журналы и файлы не удаляйте.')
        return 130
    except (ValidationError, OSError) as exc:
        print('Ошибка: ' + (describe(str(exc)) if isinstance(exc, ValidationError)
                            else 'Не удалось прочитать или сохранить локальные файлы.'))
        return 2


if __name__ == '__main__':
    raise SystemExit(main())
