"""Workbook, profile and local account forms."""

from dataclasses import replace

from PySide6.QtCore import Qt, Signal
from PySide6.QtWidgets import QBoxLayout, QButtonGroup, QCheckBox, QComboBox, QLineEdit, QWidget

from sarex_loader import desktop_backend as backend
from sarex_loader.config import checked_path, local_path
from sarex_loader.desktop_widgets import Selector, box, button, card, label, line, path_row
from sarex_loader.recursive_gateway import PROFILE_ROOTS
from sarex_loader.safety import ValidationError
from sarex_loader.user_settings import (
    UserSettings,
    load_settings,
    save_settings,
    settings_configured,
    settings_path,
)

PROFILES = {'sk': 'СК   ·   Строительный контроль', 'vk': 'ВК   ·   Входной контроль'}


def fit_row(row, available=510):
    """Keep the form usable at the minimum window width with wide system fonts."""
    for i in range(row.count()):
        if widget := row.itemAt(i).widget():
            widget.ensurePolished()
    if row.minimumSize().width() > available:
        row.setDirection(QBoxLayout.TopToBottom)


def fit_check(box):
    box.ensurePolished()
    metrics = box.fontMetrics()
    lines = ['']
    for word in box.text().split():
        candidate = (lines[-1] + ' ' + word).strip()
        if lines[-1] and metrics.horizontalAdvance(candidate) > 455:
            lines.append(word)
        else:
            lines[-1] = candidate
    box.setText('\n'.join(lines))


class Profiles(QWidget):
    changed = Signal(str)

    def __init__(self, value):
        super().__init__()
        group = QButtonGroup(self)
        layout = box(self, horizontal=True)
        for key, text in PROFILES.items():
            item = button(text, lambda _=False, k=key: self.changed.emit(k), 'segment')
            item.setToolTip(text)
            item.setCheckable(True)
            item.setChecked(value == key)
            group.addButton(item)
            layout.addWidget(item, 1)

    def fit_controls(self, available=450):
        row = self.layout()
        fit_row(row, available)
        if row.minimumSize().width() > available:
            for i in range(row.count()):
                item = row.itemAt(i).widget()
                item.setText(item.text().split()[0])
            row.setDirection(QBoxLayout.LeftToRight)


def page_title(layout, title, subtitle=''):
    layout.addWidget(label(title, 'heading'))
    if subtitle:
        layout.addWidget(label(subtitle, 'muted'))


class Inputs(QWidget):
    """Reuse the user's inputs across modes, always keep SK/VK selections separate."""

    def __init__(self, window, mode):
        super().__init__()
        self.window, self.mode = window, mode
        self.setObjectName('page')
        layout = box(self, gap=12)
        title = {'preview': 'Проверка PDF', 'fill': 'Восстановление ссылок',
                 'upload': 'Загрузка в Sarex'}[mode]
        page_title(layout, title)
        layout.addSpacing(6)
        body = card(layout, pad=24, gap=10)
        body.addWidget(label('Раздел Sarex', 'field'))
        self.profiles = Profiles(window.profile)
        self.profiles.changed.connect(self.change_profile)
        body.addWidget(self.profiles)
        self.root = label('', 'root')
        self.root.setTextInteractionFlags(Qt.TextSelectableByMouse)
        body.addWidget(self.root)
        body.addSpacing(4)
        line(body)
        body.addSpacing(4)
        body.addWidget(label('Реестр Excel', 'field'))
        self.excel = path_row(body, 'Выберите или перетащите файл .xlsx', 'Excel (*.xlsx)')
        self.excel.chosen.connect(self.load_sheets)
        self.excel.textEdited.connect(self.reset_sheet)
        sheet_row = box(horizontal=True)
        sheet_row.addWidget(label('Лист', 'field', False))
        self.sheet = Selector()
        self.sheet.setMinimumContentsLength(12)
        self.sheet.setSizeAdjustPolicy(QComboBox.AdjustToMinimumContentsLengthWithIcon)
        self.sheet.setAccessibleName('Лист Excel')
        self.sheet.setPlaceholderText('Выберите реестр')
        self.sheet.currentTextChanged.connect(self.remember_sheet)
        sheet_row.addWidget(self.sheet, 1)
        body.addLayout(sheet_row)
        if mode != 'fill':
            body.addSpacing(4)
            body.addWidget(label('Папка со сканами', 'field'))
            self.pdf = path_row(body, 'Выберите или перетащите папку с PDF')
            self.pdf.textChanged.connect(self.remember_pdf)
            body.addWidget(label('Проверяются только PDF в этой папке, без вложенных папок.',
                                 'fine'))
        self.error = label('', 'error')
        layout.addWidget(self.error)
        self.error.hide()
        if mode in ('preview', 'fill'):
            self.checkpoint = None
            self.resume = button('Продолжить обход…', self.select_checkpoint, 'link', 'history')
        if mode == 'preview':
            self.refresh = QCheckBox('Обновить список папок Sarex')
            self.refresh.setToolTip('Обычно повторная проверка использует сохранённый снимок.')
            cache_row = box(horizontal=True)
            cache_row.addWidget(self.refresh)
            cache_row.addStretch()
            cache_row.addWidget(self.resume)
            layout.addLayout(cache_row)
            self.cache_row = cache_row
        if mode in ('preview', 'upload'):
            self.creation = QCheckBox('Разрешить создание папок месяцев при загрузке')
            self.creation.setChecked(window.months)
            self.creation.setEnabled(window.configured)
            self.creation.setToolTip(
                'Общая настройка с командой -folders. Сохраняется на этом компьютере. '
                'Проверка и пробный план ничего не создают.' if window.configured
                else 'Сначала сохраните учётную запись в настройках.')
            layout.addWidget(self.creation)
            self.create = QCheckBox('Включить в пробный план загрузку сразу после создания папок'
                                    if mode == 'preview' else
                                    'Загрузить PDF в новые папки сразу после их создания')
            self.create.setEnabled(window.months)
            self.create.setVisible(window.months)
            child = box(horizontal=True)
            child.addSpacing(19)
            child.addWidget(self.create)
            layout.addLayout(child)
            self.creation.toggled.connect(self.toggle_folders)
        if mode == 'upload':
            self.moves = QCheckBox('Предложить перенос в «не найдено», если номера нет в Excel')
            self.moves.setToolTip('Вы сами выберете PDF. После подтверждения плана они будут '
                                  'перемещены в подпапку рядом со сканами на этом компьютере.')
            layout.addWidget(self.moves)
            layout.addWidget(label('После подтверждения ссылки запишутся в выбранный Excel. '
                                   'Закройте его перед запуском.', 'warn'))
        if mode == 'preview':
            layout.addWidget(label('Для выбора спорных строк и сохранения назначений '
                                   'нажмите «Пробный план».', 'fine'))
        actions = box(horizontal=True)
        if mode == 'fill':
            actions.addWidget(self.resume)
        actions.addStretch()
        if mode == 'preview':
            self.trial = button('Пробный план', lambda: self.start('trial'), glyph='sheet')
            self.trial.setToolTip('Проверка с выбором спорных строк и сохранением плана '
                                  'для дальнейшей загрузки. Отправки нет.')
            actions.addWidget(self.trial)
        caption, action = {'preview': ('Проверить PDF', 'preview'),
                           'fill': ('Создать копию со ссылками', 'fill'),
                           'upload': ('Подготовить план', 'load')}[mode]
        self.submit = button(caption, lambda: self.start(action), 'primary', mode)
        actions.addWidget(self.submit)
        layout.addSpacing(2)
        layout.addLayout(actions)
        self.actions = actions
        layout.addStretch()
        self.change_profile(window.profile)

    def fit_controls(self):
        # Measure after parenting so the controls inherit the actual window font.
        self.profiles.fit_controls()
        if self.mode == 'preview':
            fit_row(self.cache_row)
        fit_row(self.actions)
        for check in self.findChildren(QCheckBox):
            fit_check(check)

    def toggle_folders(self, enabled):
        # Same persistent switch as -folders. Never infer consent to execute a plan.
        try:
            settings = load_settings()
            save_settings(replace(settings, allow_folder_creation=enabled))
        except (ValidationError, OSError):
            self.creation.blockSignals(True)
            self.creation.setChecked(self.window.months)
            self.creation.blockSignals(False)
            self.fail('Не удалось изменить настройку создания папок месяцев.')
            return
        self.window.months = enabled
        self.create.setChecked(False)
        self.create.setEnabled(enabled)
        self.create.setVisible(enabled)
        self.error.hide()

    def select_checkpoint(self):
        from PySide6.QtWidgets import QFileDialog

        if self.checkpoint:
            self.checkpoint = None
            self.resume.setText('Продолжить обход…')
        else:
            folder = QFileDialog.getExistingDirectory(self, 'Папка, оканчивающаяся на -checkpoint')
            if not folder:
                return
            if not folder.endswith('-checkpoint'):
                self.fail('Выберите папку «…-checkpoint» из технических данных запуска.')
                return
            self.checkpoint = folder
            self.resume.setText('Отменить продолжение')
            self.resume.setToolTip(folder)
            self.error.hide()
        if self.mode == 'preview':
            self.refresh.setChecked(False)
            self.refresh.setEnabled(not self.checkpoint)

    def change_profile(self, key):
        if getattr(self, 'checkpoint', None):
            self.select_checkpoint()
        self.window.profile = key
        draft = self.window.inputs[key]
        root_id, name = PROFILE_ROOTS[key]
        self.root.setText(f'{name}   ·   ID {root_id}')
        self.root.setToolTip(backend.root_url(key))
        self.book = None
        self.excel.setText(draft.get('excel', ''))
        if self.mode != 'fill':
            self.pdf.setText(draft.get('pdf', ''))
        self.load_sheets(self.excel.value())

    def reset_sheet(self):
        self.book = None
        self.sheet.clear()
        self.sheet.setEnabled(False)

    def remember_sheet(self, text):
        if text:
            self.window.inputs[self.window.profile]['sheet'] = text

    def remember_pdf(self, text):
        self.window.inputs[self.window.profile]['pdf'] = text

    def load_sheets(self, value):
        if self.book == value:
            return
        self.reset_sheet()
        self.error.hide()
        draft = self.window.inputs[self.window.profile]
        draft['excel'] = value
        if not value:
            return
        try:
            names = backend.workbook_sheets(value, self.window.profile)
        except (ValidationError, OSError, ValueError):
            self.fail('Не удалось открыть реестр. Проверьте раздел, файл .xlsx и лист Excel.')
            return
        self.book = value
        previous = draft.get('sheet')
        self.sheet.addItems(names)
        self.sheet.setEnabled(True)
        self.sheet.setCurrentIndex(names.index(previous) if previous in names else 0)

    def fail(self, text):
        self.error.setText(text)
        self.error.show()

    def start(self, action):
        self.load_sheets(self.excel.value())
        if not self.book or not self.sheet.currentText():
            self.fail('Выберите доступный файл Excel и лист для текущего раздела.')
            return
        task = dict(action=action, profile=self.window.profile, excel=self.book,
                    sheet=self.sheet.currentText())
        if self.mode != 'fill':
            try:
                checked_path(local_path(self.pdf.value()), directory=True)
            except (ValidationError, OSError):
                self.fail('Укажите локальную папку со сканами PDF.')
                return
            task['pdf'] = self.pdf.value()
            task['folders_enabled'] = self.creation.isChecked()
        if self.mode == 'preview':
            task['refresh'] = self.refresh.isChecked()
            if action == 'trial':
                task['create'] = self.create.isChecked()
        if self.mode == 'upload':
            task.update(create=self.create.isChecked(), moves=self.moves.isChecked())
        if self.mode in ('preview', 'fill') and self.checkpoint:
            task['checkpoint'] = self.checkpoint
        self.window.launch(task)


class Preferences(QWidget):
    def __init__(self, window):
        super().__init__()
        self.window = window
        self.setObjectName('page')
        layout = box(self, gap=12)
        page_title(layout, 'Настройки', 'Учётная запись и параметры на этом компьютере.')
        body = card(layout, pad=24, gap=10)
        self.login = QLineEdit()
        self.password = QLineEdit()
        for title, field in [('Логин Sarex', self.login), ('Пароль', self.password)]:
            body.addWidget(label(title, 'field'))
            field.setAccessibleName(title)
            field.setMaxLength(4096)
            body.addWidget(field)
        self.password.setEchoMode(QLineEdit.Password)
        line(body)
        body.addWidget(label('Папка отчётов', 'field'))
        self.results = path_row(body, 'По умолчанию — Загрузки или Sarex-отчёты')
        self.notice = label('', 'warn')
        layout.addWidget(self.notice)
        self.notice.hide()
        row = box(horizontal=True)
        row.addStretch()
        row.addWidget(button('Сохранить настройки', self.save, 'primary'))
        layout.addLayout(row)
        layout.addStretch()
        try:
            if settings_configured():
                account = load_settings()
                self.login.setText(account.username)
                self.password.setPlaceholderText('Оставьте пустым, чтобы сохранить текущий пароль')
                self.results.setText(account.results_dir or '')
        except (OSError, ValidationError):
            self.show_error('Проверьте доступ и формат файла настроек.')

    def show_error(self, message):
        self.notice.setText(message)
        self.notice.show()

    def save(self):
        try:
            user = self.login.text().strip()
            password = self.password.text()
            old = load_settings() if settings_configured() else None
            same_user = old is not None and old.username == user
            if not password and same_user:
                password = old.password
            if not user or not password:
                self.show_error('Укажите логин и пароль Sarex.')
                return
            folder = self.results.value()
            if folder:
                location = local_path(folder)
                if not location.is_absolute():
                    self.show_error('Для папки отчётов нужен полный путь.')
                    return
                existing = location
                while not existing.exists() and not existing.is_symlink():
                    if existing == existing.parent:
                        raise ValidationError('Диск недоступен.')
                    existing = existing.parent
                checked_path(existing, directory=True)
                folder = str(location)
            enabled = old.allow_folder_creation if same_user else False
            save_settings(UserSettings(user, password, enabled, folder or None))
            self.password.clear()
            self.window.account()
            self.window.navigate(self.window.back_to, 'Настройки сохранены на этом компьютере.')
        except (OSError, ValidationError):
            self.show_error('Не удалось сохранить настройки. Проверьте доступ к папке отчётов '
                            'и файлу ' + str(settings_path()))
