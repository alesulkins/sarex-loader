"""Review local route associations. Opening a Sarex link is an explicit user action."""

import subprocess

from PySide6.QtCore import Qt, QUrl
from PySide6.QtGui import QColor, QDesktopServices
from PySide6.QtWidgets import (
    QAbstractItemView,
    QDialog,
    QHeaderView,
    QLineEdit,
    QTableWidget,
    QTableWidgetItem,
    QWidget,
)

from sarex_loader.desktop_backend import workbook_sheets
from sarex_loader.desktop_dialogs import Decision
from sarex_loader.desktop_forms import Profiles, fit_row
from sarex_loader.desktop_widgets import Selector, box, button, card, details, label, path_row
from sarex_loader.route_discovery import pair_key
from sarex_loader.safety import ValidationError
from sarex_loader.user_settings import require_settings

REVIEW = {'Проверить заново': 0, 'Нужен выбор': 1, 'Найден вариант': 2, 'Нет маршрута': 3}


def _selector(hint):
    field = Selector()
    field.setAccessibleName(hint)
    field.setMinimumContentsLength(10)
    field.setSizeAdjustPolicy(Selector.AdjustToMinimumContentsLengthWithIcon)
    return field


def _table(headers):
    table = QTableWidget(0, len(headers))
    table.setHorizontalHeaderLabels(headers)
    table.setSelectionMode(QAbstractItemView.SingleSelection)
    table.setSelectionBehavior(QAbstractItemView.SelectRows)
    table.setEditTriggers(QAbstractItemView.NoEditTriggers)
    table.setAlternatingRowColors(True)
    table.setShowGrid(False)
    table.setWordWrap(False)
    table.verticalHeader().hide()
    table.verticalHeader().setDefaultSectionSize(36)
    table.horizontalHeader().setSectionResizeMode(QHeaderView.Stretch)
    table.setMinimumHeight(155)
    return table


def _open(identifier):
    if identifier:
        QDesktopServices.openUrl(QUrl(f'https://lk.sarex.io/documentations/{identifier}'))


def _edit(parent, catalog, row):
    subject = f'{row.office}   /   {row.contractor}'
    if row.pattern != '*':
        subject += '\nТолько для имён PDF с обозначением «' + row.pattern + '»'
    else:
        subject += '\nДля пары из Excel. Отдельные правила для имён PDF сохраняют приоритет.'
    dialog = Decision(parent, 'Выберите папку для этого маршрута', subject)
    options = row.options
    if row.saved:
        stored = catalog.saved[row.key]
        previous = ' → '.join(stored['names'])
        dialog.content.addWidget(label(f"Сохранено ранее · {previous}  (ID {stored['ids'][-1]})",
                                       'fine'))
    table = _table(['Вариант', 'Путь в Sarex', 'ID папки'])
    table.horizontalHeader().setSectionResizeMode(0, QHeaderView.ResizeToContents)
    table.horizontalHeader().setSectionResizeMode(2, QHeaderView.ResizeToContents)
    table.setAccessibleName('Доступные папки')
    dialog.content.addWidget(table, 1)
    view = details('Выберите строку и проверьте путь до родительской папки.')
    view.setFixedHeight(86)
    dialog.content.addWidget(view)
    show = button('Открыть в Sarex', lambda: _open(identifiers[table.currentRow()]), 'link')
    show.setEnabled(False)
    dialog.content.addWidget(show, 0, Qt.AlignLeft)
    dialog.actions('Запомнить', consent='Путь и ID проверены')
    identifiers = list(options.choices) + list(options.manual)
    for i, identifier in enumerate(identifiers):
        note = catalog.changes.get(identifier, 'По названию')
        if identifier in options.manual:
            note = 'Вручную'
        if identifier == options.current:
            note = 'По правилам'
        if identifier == row.identifier and row.saved:
            note = 'Сохранён'
        branch = options.get(identifier)
        if branch[0].id == branch[1].id:
            note += ' · общая'
        table.insertRow(i)
        for column, value in enumerate((note, ' → '.join(branch[3]['names']), str(identifier))):
            table.setItem(i, column, QTableWidgetItem(value))

    def select():
        dialog.agreement.setChecked(False)
        selected = table.currentRow()
        dialog.agreement.setEnabled(selected >= 0)
        show.setEnabled(selected >= 0)
        if selected >= 0:
            identifier = identifiers[selected]
            names = options.get(identifier)[3]['names']
            path = ' → '.join([catalog.index.documents[catalog.root].name, *names])
            view.setPlainText(f'{path}\nID {identifier}')

    table.itemSelectionChanged.connect(select)
    select()
    if (dialog.exec() == QDialog.Accepted and dialog.agreement.isChecked()
            and table.currentRow() >= 0):
        return identifiers[table.currentRow()]


class Routes(QWidget):
    def __init__(self, window, catalog):
        super().__init__()
        self.window = window
        self.catalog = catalog
        self.selected = self.identifier = None
        self.draft = window.inputs[window.profile]
        layout = box(self, gap=12)
        top = box(horizontal=True)
        layout.addLayout(top)
        top.addWidget(label('Маршруты', 'heading'), 1)
        self.refresh = button('Обновить дерево', lambda: self.start(True), glyph='refresh')
        self.refresh.setToolTip('Прочитать актуальные папки из Sarex и сравнить со снимком')
        top.addWidget(self.refresh)
        self.profiles = Profiles(window.profile)
        self.profiles.changed.connect(self.change_profile)
        layout.addWidget(self.profiles)

        inputs = card(layout, pad=15, gap=9)
        self.excel = path_row(inputs, 'Реестр Excel · необязательно', 'Excel (*.xlsx)')
        fields = box(horizontal=True)
        inputs.addLayout(fields)
        self.sheet = _selector('Лист Excel')
        self.sheet.setPlaceholderText('Без Excel')
        fields.addWidget(self.sheet, 1)
        self.cached = button('Открыть снимок', lambda: self.start(False), glyph='folder')
        fields.addWidget(self.cached)
        self.rows_to_fit = [(top, 510), (fields, 475)]
        self.excel.setText(self.draft.get('excel', ''))
        self.excel.chosen.connect(self.load_sheets)
        self.excel.textEdited.connect(self.invalidate)
        self.load_sheets(self.excel.value())
        self.sheet.currentTextChanged.connect(self.invalidate)
        if not catalog:
            inputs.addWidget(label('Выберите Excel для сверки с реестром или оставьте поле пустым '
                                   'для просмотра правил программы. «Открыть снимок» использует '
                                   'данные последней проверки. Если снимка нет или папки '
                                   'изменились, нажмите «Обновить дерево».', 'muted'))
            layout.addStretch()
            return
        info = box(horizontal=True, gap=8)
        inputs.addLayout(info)
        info.addWidget(label(catalog.snapshot, 'fine'), 1)
        if catalog.changes:
            info.addWidget(button(f'Изменения ({len(catalog.changes)})',
                                  lambda: self.filter.setCurrentIndex(3), 'link'))
        self.panel = QWidget()
        layout.addWidget(self.panel, 1)
        content = box(self.panel, gap=10)
        bar = box(horizontal=True, gap=8)
        content.addLayout(bar)
        self.search = QLineEdit()
        self.search.setPlaceholderText('Офис, подрядчик, путь или ID')
        self.search.setClearButtonEnabled(True)
        bar.addWidget(self.search, 1)
        self.filter = _selector('Какие маршруты показать')
        self.filter.addItems(['Все маршруты', 'Требуют проверки', 'Сохранённые',
                              f'Изменения ({len(catalog.changes)})', 'Все папки Sarex'])
        bar.addWidget(self.filter)
        self.add = button('Добавить', self.create, glyph='routes')
        bar.addWidget(self.add)
        self.table = _table(['Статус', 'Офис', 'Подрядчик', 'Папка в Sarex'])
        self.table.setAccessibleName('Маршруты и папки')
        content.addWidget(self.table, 1)
        self.view = details()
        self.view.setFixedHeight(87)
        content.addWidget(self.view)
        controls = box(horizontal=True, gap=8)
        content.addLayout(controls)
        self.open = button('В Sarex ↗', lambda: _open(self.identifier), 'link')
        controls.addWidget(self.open)
        controls.addStretch()
        self.remove = button('Забыть выбор', self.forget)
        controls.addWidget(self.remove)
        self.edit = button('Выбрать папку', self.edit_selected, 'primary')
        controls.addWidget(self.edit)
        self.rows_to_fit.extend([(info, 475), (bar, 510), (controls, 510)])
        self.search.textChanged.connect(self.populate)
        self.filter.currentIndexChanged.connect(self.populate)
        self.table.itemSelectionChanged.connect(self.select)
        self.table.cellDoubleClicked.connect(self.edit_selected)
        self.populate()

    def fit_controls(self):
        self.profiles.fit_controls(510)
        for row, available in self.rows_to_fit:
            fit_row(row, available)

    def change_profile(self, key):
        self.window.profile = key
        self.window.navigate('routes')

    def invalidate(self):
        if self.catalog and hasattr(self, 'panel'):
            self.panel.setEnabled(False)
            self.panel.hide()

    def load_sheets(self, value):
        if self.sheet.count() and value == self.draft.get('excel'):
            return
        self.invalidate()
        self.draft['excel'] = value
        self.sheet.clear()
        self.sheet.setEnabled(False)
        if value:
            try:
                names = workbook_sheets(value, self.window.profile)
            except (OSError, ValueError, ValidationError):
                self.sheet.setPlaceholderText('Проверьте файл Excel')
                return
            self.sheet.addItems(names)
            self.sheet.setEnabled(True)
            self.sheet.setCurrentText(self.draft.get('sheet', names[0]))
        else:
            self.sheet.setPlaceholderText('Без Excel')

    def start(self, refresh):
        self.load_sheets(self.excel.value())
        if self.excel.value() and not self.sheet.currentText():
            self.window.alert('Проверьте выбранный профиль и лист Excel.')
            return
        self.draft['sheet'] = self.sheet.currentText()
        self.window.launch(dict(action='routes', profile=self.window.profile,
                                excel=self.excel.value(), sheet=self.sheet.currentText(),
                                refresh=refresh))

    def items(self):
        mode = self.filter.currentIndex()
        if mode >= 3:
            for i, (_, names) in sorted(self.catalog.folders.items(), key=lambda item: item[1][1]):
                if mode == 3 and i not in self.catalog.changes:
                    continue
                yield (self.catalog.changes.get(i, 'Папка'), names[0], names[-1],
                       ' → '.join(names)), None, i
            return
        for row in sorted(self.catalog.rows.values(), key=lambda r: (
                REVIEW.get(r.status, 4), r.office, r.contractor, r.pattern)):
            if (mode == 1 and row.status not in REVIEW) or (mode == 2 and not row.saved):
                continue
            path = ' → '.join(row.names)
            company = row.contractor
            if row.pattern != '*':
                company += ' · ' + (row.pattern or 'без обозначения')
            yield (row.status, row.office, company, path or '—'), row, row.identifier

    def populate(self, *_args, focus=None):
        query = self.search.text().strip().casefold()
        table = self.table
        table.blockSignals(True)
        table.setRowCount(0)
        folders = self.filter.currentIndex() >= 3
        table.setHorizontalHeaderLabels(['Статус', 'Офис', 'Папка' if folders else 'Подрядчик',
                                         'Путь в Sarex'])
        self.visible = []
        selection = 0
        for cells, row, identifier in self.items():
            terms = [*cells, str(identifier or '')]
            if row:
                terms += [row.pattern, *(str(i) for i in row.options.choices)]
                terms.extend(' '.join(b[3]['names']) for b in row.options.choices.values())
            if query not in ' '.join(terms).casefold():
                continue
            index = len(self.visible)
            if row and row.key == focus:
                selection = index
            self.visible.append((row, identifier))
            table.insertRow(index)
            for column, value in enumerate(cells):
                item = QTableWidgetItem(value)
                if column == 0:
                    item.setForeground(QColor('#962E31' if value == 'Нет маршрута' else
                                              '#97520B' if value in REVIEW else '#236456'))
                table.setItem(index, column, item)
        table.blockSignals(False)
        if self.visible:
            table.selectRow(selection)
        self.select()

    def select(self):
        index = self.table.currentRow()
        self.selected, self.identifier = self.visible[index] if index >= 0 else (None, None)
        row = self.selected
        self.remove.setEnabled(bool(row and row.saved))
        self.open.setEnabled(bool(self.identifier))
        self.edit.setEnabled(bool(row and not row.options.fixed
                                  and (row.options.choices or row.options.manual)))
        self.edit.setText('Изменить папку' if row and row.saved else 'Выбрать папку')
        if row:
            subject = f'{row.office}  /  {row.contractor}'
            if row.pattern != '*':
                subject += '  ·  Имя PDF: ' + row.pattern
            subject += f'  ·  Вариантов: {len(row.options.choices)}'
            if row.status == 'Проверить заново':
                subject += '  ·  Изменились доступные папки'
        else:
            subject = 'Папка в Sarex'
        if self.identifier in self.catalog.folders:
            names = self.catalog.folders[self.identifier][1]
            path = ' → '.join([self.catalog.index.documents[self.catalog.root].name, *names])
            message = f'{subject}\n{path}  ·  ID {self.identifier}'
        elif row:
            message = subject + '\nПроверьте варианты и выберите родительскую папку.'
            if not self.edit.isEnabled():
                message = subject + '\nНет доступной папки. Проверьте раздел и обновите дерево.'
        else:
            message = 'Нет результатов. Измените фильтр или поисковый запрос.'
        self.view.setPlainText(message)

    def create(self):
        dialog = Decision(self, 'Добавить маршрут', 'Укажите точные значения из Excel.')
        dialog.resize(570, 280)
        office, contractor = QLineEdit(), QLineEdit()
        for field, name in [(office, 'Проектный офис'), (contractor, 'Подрядчик')]:
            field.setPlaceholderText(name)
            field.setMaxLength(250)
            dialog.content.addWidget(field)
        dialog.actions('Найти папку')
        if dialog.exec() == QDialog.Accepted:
            try:
                self.change(self.catalog.row(pair_key(office.text().strip(),
                                                      contractor.text().strip())))
            except ValidationError as exc:
                self.window.alert(str(exc))

    def edit_selected(self, *_args):
        if self.edit.isEnabled():
            self.change(self.selected)

    def change(self, row):
        if row.options.fixed or not (row.options.choices or row.options.manual):
            self.window.alert('Подходящих папок нет. Проверьте офис и подрядчика из Excel.')
            return
        identifier = _edit(self, self.catalog, row)
        if identifier is not None:
            self.save(row, identifier)

    def forget(self):
        row = self.selected
        dialog = Decision(self, 'Забыть выбор папки?', 'Удалится только локальная привязка. '
                          'Папки и файлы в Sarex останутся на месте.')
        dialog.resize(510, 250)
        dialog.content.addWidget(label(f'{row.office}  /  {row.contractor}', 'field'))
        dialog.actions('Забыть выбор')
        if dialog.exec() == QDialog.Accepted:
            self.save(row, None)

    def save(self, row, identifier):
        try:
            self.catalog.update(row, identifier, require_settings())
        except (ValidationError, OSError, subprocess.SubprocessError) as exc:
            self.window.alert(str(exc) if isinstance(exc, ValidationError)
                              else 'Не удалось сохранить выбор. Проверьте доступ к словарю.')
            return
        self.window.trial = None
        self.filter.setCurrentIndex(0)
        self.search.clear()
        self.populate(focus=row.key)
