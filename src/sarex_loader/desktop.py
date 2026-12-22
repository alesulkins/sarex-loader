"""Native Sarex Loader for Windows and macOS. No local server or browser required."""

import sys
from pathlib import Path

from PySide6.QtCore import QEvent, QSize, Qt, Slot
from PySide6.QtWidgets import (
    QApplication,
    QComboBox,
    QFileDialog,
    QFrame,
    QLayout,
    QMainWindow,
    QMessageBox,
    QProgressBar,
    QScrollArea,
    QWidget,
)

from sarex_loader import report_commands
from sarex_loader.desktop_dialogs import decide
from sarex_loader.desktop_forms import Inputs, Preferences, Profiles, page_title
from sarex_loader.desktop_routes import Routes
from sarex_loader.desktop_style import apply_style, icon
from sarex_loader.desktop_widgets import Grid, Selector, box, button, card, details, label, path_row
from sarex_loader.desktop_worker import Worker
from sarex_loader.safety import ValidationError
from sarex_loader.user_settings import load_settings, settings_configured

NAV = {'preview': 'Проверка PDF', 'upload': 'Загрузка в Sarex',
       'fill': 'Восстановить ссылки', 'history': 'Продолжить работу',
       'routes': 'Маршруты', 'reports': 'Отчёты', 'settings': 'Настройки'}
ACTIONS = {'preview': 'Проверка PDF', 'trial': 'Пробный план', 'fill': 'Восстановление ссылок',
           'load': 'Рабочая загрузка', 'batches': 'Поиск прерванных партий',
           'routes': 'Проверка маршрутов',
           'report': 'Чтение отчёта', 'diagnostics': 'Подготовка диагностики'}


class Window(QMainWindow):
    def __init__(self):
        super().__init__()
        self.setWindowTitle('Sarex Loader')
        self.resize(1120, 770)
        self.setMinimumSize(845, 555)
        self.worker = self.report = self.trial = None
        self.mode = self.back_to = 'preview'
        self.profile = 'sk'
        self.inputs = {'sk': {}, 'vk': {}}
        main = QWidget()
        self.setCentralWidget(main)
        root = box(main, horizontal=True, gap=0)
        self.rail = QFrame()
        self.rail.setObjectName('rail')
        self.rail.setFixedWidth(244)
        root.addWidget(self.rail)
        self.sidebar()
        self.scroll = QScrollArea()
        self.scroll.setWidgetResizable(True)
        root.addWidget(self.scroll, 1)
        self.navigate('preview')
        QApplication.instance().installEventFilter(self)

    def sidebar(self):
        layout = box(self.rail, pad=15, gap=5)
        brand = box(horizontal=True, pad=8, gap=9)
        logo = label('')
        logo.setPixmap(icon('logo', '#BBA28F', 34).pixmap(34, 34))
        brand.addWidget(logo)
        brand.addWidget(label('Sarex Loader', 'brand', False), 1)
        layout.addLayout(brand)
        self.links = {}
        for key, text in NAV.items():
            if key in ('preview', 'history'):
                layout.addSpacing(13)
                title = 'РАБОТА С РЕЕСТРОМ' if key == 'preview' else 'ИНСТРУМЕНТЫ'
                layout.addWidget(label('   ' + title, 'group', False))
                layout.addSpacing(6)
            if key == 'settings':
                layout.addStretch()
            item = button('  ' + text, lambda _=False, k=key: self.navigate(k), 'nav')
            item.setIconSize(QSize(20, 20))
            item.setCheckable(True)
            self.links[key] = item
            layout.addWidget(item)
        self.account_note = label('', 'sideNote', False)
        layout.addWidget(self.account_note)
        self.close_button = button('  Закрыть программу', self.close, 'nav')
        self.close_button.setIcon(icon('close', '#E4E6E3'))
        self.close_button.setIconSize(QSize(20, 20))
        layout.addWidget(self.close_button)

    def account(self):
        self.configured = self.months = False
        note = 'Укажите учётную запись'
        try:
            if settings_configured():
                self.months = load_settings().allow_folder_creation
                self.configured = True
                note = 'Учётная запись сохранена'
        except (ValidationError, OSError):
            note = 'Проверьте настройки'
        self.account_note.setText('    ' + note)

    def page(self, mode, notice=None):
        for key, item in self.links.items():
            item.setChecked(key == mode)
            item.setIcon(icon(key, '#21383F' if key == mode else '#E4E6E3'))
        widget = QWidget()
        widget.setObjectName('page')
        layout = box(widget, pad=32, gap=14)
        layout.setSizeConstraint(QLayout.SetMinimumSize)
        old = self.scroll.takeWidget()
        if old is not None:
            old.deleteLater()
        self.scroll.setWidget(widget)
        if notice:
            layout.addWidget(label(notice, 'info'))
        return layout

    def navigate(self, mode, notice=None, *, catalog=None):
        if self.worker:
            return
        if mode == 'settings' and self.mode != 'settings':
            self.back_to = self.mode
        self.mode = mode
        layout = self.page(mode, notice)
        if mode in ('preview', 'upload', 'fill'):
            self.account()
            self.form = Inputs(self, mode)
            layout.addWidget(self.form, 1)
            self.form.fit_controls()
        elif mode == 'settings':
            self.form = Preferences(self)
            layout.addWidget(self.form, 1)
        elif mode == 'history':
            self.history(layout)
        elif mode == 'routes':
            self.account()
            self.form = Routes(self, catalog)
            layout.addWidget(self.form, 1)
            self.form.fit_controls()
        else:
            self.results(layout)

    def history(self, layout):
        page_title(layout, 'Продолжить работу')
        body = card(layout)
        profiles = Profiles(self.profile)
        profiles.changed.connect(self.switch_profile)
        body.addWidget(profiles)
        profiles.fit_controls()
        body.addWidget(label('Сохранённый план', 'field'))
        plan = path_row(body, 'Выберите ПЛАН.json или ПРОБНЫЙ_ПЛАН.json', 'План (*.json)')
        body.addWidget(button('Проверить план для загрузки',
                              lambda: self.resume_plan(plan.value(), self.profile), glyph='sheet'))
        body.addWidget(label('При продолжении по плану новые PDF из папки не добавляются. '
                             'Локальные перемещения выключены.', 'fine'))
        batches = card(layout, pad=20, gap=10)
        batches.addWidget(label('Прерванные загрузки', 'section'))
        batches.addWidget(button('Найти партии на этом компьютере',
                                 lambda: self.launch(dict(action='batches', profile=self.profile)),
                                 glyph='search'))
        self.batch_list = Selector()
        self.batch_list.setMinimumContentsLength(12)
        self.batch_list.setSizeAdjustPolicy(QComboBox.AdjustToMinimumContentsLengthWithIcon)
        self.batch_list.setAccessibleName('Прерванные партии')
        self.batch_list.hide()
        batches.addWidget(self.batch_list)
        self.batch_hint = label('', 'fine')
        batches.addWidget(self.batch_hint)
        self.resume_button = button('Продолжить выбранную партию', self.continue_batch, 'primary')
        self.resume_button.hide()
        batches.addWidget(self.resume_button)
        layout.addStretch()

    def switch_profile(self, key):
        self.profile = key
        self.navigate('history')

    def show_batches(self, batches):
        self.navigate('history')
        if not batches:
            self.batch_hint.setText('Нет прерванных партий в этом разделе.')
            return
        self.batch_list.show()
        self.resume_button.show()
        self.batch_list.currentIndexChanged.connect(self.batch_selected)
        for batch in batches:
            title = f"{batch['directory'].name}    ·    {Path(batch['excel']).name}"
            self.batch_list.addItem(title, batch)

    def batch_selected(self):
        batch = self.batch_list.currentData()
        self.batch_hint.setText(f"{batch['excel']}   ·   {batch['sheet']}\n{batch['pdf']}")

    def continue_batch(self):
        self.launch(dict(action='load', profile=self.profile,
                         batch=self.batch_list.currentData()['run_id']))

    def resume_plan(self, value, profile):
        if not value:
            self.alert('Выберите файл сохранённого плана.')
            return
        self.launch(dict(action='load', profile=profile, plan=str(value)))

    def results(self, layout):
        header = box(horizontal=True)
        layout.addLayout(header)
        header.addWidget(label('Отчёты', 'heading'), 1)
        header.addWidget(button('Выбрать отчёт…', self.select_report, glyph='folder'))
        if not self.report:
            body = card(layout)
            body.addWidget(label('Здесь появятся результаты запуска', 'section'))
            body.addWidget(label('Для просмотра предыдущих результатов выберите папку '
                                 '«отчет-…» в Загрузках или в своей папке отчётов.', 'muted'))
            layout.addStretch()
            return
        root, info, text, rows = self.report
        note = label(root.name, 'fine')
        note.setToolTip(str(root))
        note.setTextInteractionFlags(Qt.TextSelectableByMouse)
        layout.addWidget(note)
        if rows:
            modes = {'dry_run': 'Пробный план', 'fill': 'Восстановление ссылок',
                     'load': 'Рабочая загрузка', 'preview': 'Проверка PDF'}
            section = {'SK': 'СК', 'VK': 'ВК'}.get(info.get('profile'), '')
            status = next((s for s in text.splitlines() if s.startswith('Статус запуска:')), '')
            title = modes.get(info['mode'], 'Результаты')
            note.setText(f'{section}   ·   {title}   ·   {root.name}')
            if info['mode'] == 'fill':
                saved = sum(r.get('Код записи URL') == 'SAVED' for r in rows)
                filename = f"registry-{info['profile'].lower()}.xlsx"
                status += f"   ·   Новых ссылок — {saved}   ·   {filename}"
            layout.addWidget(label(status, 'field'))
            snapshot = next((s for s in text.splitlines() if s.startswith((
                'Из локального кэша', 'Обновлён в этом запуске'))), '')
            if snapshot:
                layout.addWidget(label(snapshot.split(' (начало')[0], 'fine'))
            keys = ['Номер инспекции', 'Результат', 'Запись URL', 'Причина', 'Строка Excel',
                    'Подрядчик', 'Папка или ожидаемый путь', 'PDF',
                    'Что проверить', 'ID папки', 'ID PDF в Sarex'] if info['mode'] == 'fill' else [
                        'PDF', 'Результат', 'Полный путь в Sarex', 'Причина', 'Что делать',
                        'Уровень сопоставления',
                        'Ссылки на найденные PDF']
            keys += [k for k in rows[0] if k.startswith('Кандидаты:') and any(
                row[k] for row in rows)]
            self.grid = Grid(rows, [k for k in keys if k in rows[0]])
            layout.addWidget(self.grid, 1)
        else:
            layout.addWidget(details(text, summary=True), 1)
        row = box(horizontal=True, gap=8)
        row.addWidget(button('Открыть папку', lambda: self.open_folder(root), glyph='folder'))
        row.addWidget(button('Диагностика ZIP',
                             lambda: self.launch(dict(action='diagnostics', path=root))))
        row.addStretch()
        if rows:
            header.addWidget(button('Итоги', lambda: self.summary(text)))
        if self.trial:
            path, profile = self.trial
            row.addWidget(button('К загрузке по плану', lambda: self.resume_plan(path, profile),
                                 'primary'))
        layout.addLayout(row)

    def summary(self, text):
        from sarex_loader.desktop_dialogs import Decision

        dialog = Decision(self, 'Итоги запуска', 'Сводка из файла ИТОГИ.md')
        dialog.content.addWidget(details(text, summary=True), 1)
        dialog.content.addWidget(button('Закрыть', dialog.close))
        dialog.exec()

    def select_report(self):
        path = QFileDialog.getExistingDirectory(self, 'Папка отчёта Sarex Loader')
        if path:
            self.launch(dict(action='report', path=path))

    def open_folder(self, root):
        try:
            report_commands.command(['-open-report', str(root)])
        except (ValueError, ValidationError, OSError):
            self.alert('Не удалось открыть папку. Проверьте путь к отчёту.')

    def alert(self, message):
        popup = QMessageBox(self)
        popup.setWindowTitle('Sarex Loader')
        popup.setTextFormat(Qt.PlainText)
        popup.setText(message)
        popup.exec()

    def launch(self, task):
        if self.worker:
            return
        if task['action'] not in ('report', 'diagnostics'):
            self.account()
            if not self.configured:
                self.navigate('settings', 'Сохраните учётную запись, затем повторите запуск.')
                return
        if task['action'] in ('preview', 'fill', 'load', 'trial'):
            self.report = self.trial = None
        self.worker = Worker(task)
        self.rail.setEnabled(False)
        layout = self.page(self.mode)
        page_title(layout, ACTIONS[task['action']], 'Не закрывайте программу до завершения.')
        body = card(layout)
        self.stage = label('Подготовка…', 'section')
        body.addWidget(self.stage)
        self.bar = QProgressBar()
        self.bar.setTextVisible(False)
        self.bar.setRange(0, 0)
        body.addWidget(self.bar)
        self.job_status = label('', 'fine')
        body.addWidget(self.job_status)
        self.stop_button = button('Остановить после текущей операции', self.stop)
        if task['action'] not in ('batches', 'diagnostics', 'report'):
            body.addWidget(self.stop_button)
        layout.addStretch()
        self.worker.advanced.connect(self.progress)
        self.worker.question.connect(self.answer)
        self.worker.finished.connect(self.finished)
        self.worker.start()

    @Slot(str, int, int)
    def progress(self, stage, done, total):
        self.stage.setText(stage)
        self.bar.setRange(0, total)
        self.bar.setValue(done)
        if not self.worker.cancelled.is_set():
            self.job_status.setText(f'{done} из {total}' if total else '')

    def stop(self):
        if self.worker:
            self.worker.cancelled.set()
            self.stop_button.setEnabled(False)
            self.job_status.setText('Останавливаемся на безопасном этапе. Дождитесь отчёта.')

    @Slot(object)
    def answer(self, request):
        try:
            if self.worker and not self.worker.cancelled.is_set():
                request.answer = decide(self, request.kind, request.data)
        except Exception:
            self.stop()
            self.alert('Не удалось отобразить запрос. Операция не разрешена.')
        finally:
            request.ready.set()

    @Slot()
    def finished(self):
        job = self.worker
        self.worker = None
        self.rail.setEnabled(True)
        job.deleteLater()
        action = job.task['action']
        if job.error:
            layout = self.page(self.mode)
            done = isinstance(job.result, dict) and job.result.get('output_directory')
            title = 'Не удалось открыть результаты' if done else 'Запуск не завершён'
            layout.addWidget(label(title, 'heading'))
            if done:
                layout.addWidget(label('Сначала проверьте файлы отчёта. '
                                       'Не повторяйте отправку до сверки.', 'warn'))
            layout.addWidget(label(job.error, 'error'))
            if job.report_root:
                path = label(str(job.report_root), 'fine')
                path.setTextInteractionFlags(Qt.TextSelectableByMouse)
                layout.addWidget(path)
                layout.addWidget(button('Открыть папку отчёта',
                                         lambda: self.open_folder(job.report_root)))
            layout.addWidget(button('Вернуться', lambda: self.navigate(self.mode), glyph='back'))
            layout.addStretch()
            return
        if action == 'routes':
            self.navigate('routes', catalog=job.result)
            return
        if action == 'batches':
            self.show_batches(job.result)
            return
        if action == 'diagnostics':
            self.navigate('reports', 'Диагностический ZIP сохранён в папке отчёта.')
            return
        self.report = job.result if action == 'report' else job.report
        self.trial = None
        if action == 'trial':
            path = Path(job.report_root) / 'ПРОБНЫЙ_ПЛАН.json'
            if path.is_file():
                self.trial = path, job.task['profile']
        self.navigate('reports')

    def eventFilter(self, obj, event):
        if event.type() == QEvent.Quit and self.worker:
            self.stop()
            return True
        return super().eventFilter(obj, event)

    def closeEvent(self, event):
        if self.worker:
            event.ignore()
            self.alert('Сначала остановите работу и дождитесь завершения текущей операции.')
        else:
            event.accept()


def main():
    app = QApplication(sys.argv[:1])
    app.setApplicationName('Sarex Loader')
    apply_style(app)
    window = Window()
    window.show()
    return app.exec()


if __name__ == '__main__':
    raise SystemExit(main())
