"""Shared accessible widgets and a filterable, non-editable report table."""

from pathlib import Path

from PySide6.QtCore import QAbstractTableModel, QModelIndex, Qt, Signal
from PySide6.QtGui import QColor, QPainter, QPen
from PySide6.QtWidgets import (
    QAbstractItemView,
    QComboBox,
    QFileDialog,
    QFrame,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QPushButton,
    QSplitter,
    QTableView,
    QTextBrowser,
    QVBoxLayout,
    QWidget,
)

from sarex_loader.desktop_style import icon
from sarex_loader.desktop_text import cell_text, report_html, row_card, status_color


def label(text, kind='', wrap=True):
    widget = QLabel()
    widget.setTextFormat(Qt.PlainText)
    widget.setText(text)
    widget.setWordWrap(wrap)
    widget.setObjectName(kind)
    return widget


def button(text, callback, kind='', glyph=None):
    widget = QPushButton(text)
    widget.setAutoDefault(False)
    widget.setCursor(Qt.PointingHandCursor)
    widget.setObjectName(kind)
    if glyph:
        widget.setIcon(icon(glyph, '#ffffff' if kind == 'primary' else '#284F5C'))
    widget.clicked.connect(callback)
    return widget


def box(parent=None, *, pad=0, gap=12, horizontal=False):
    layout = QHBoxLayout(parent) if horizontal else QVBoxLayout(parent)
    layout.setContentsMargins(pad, pad, pad, pad)
    layout.setSpacing(gap)
    return layout


def card(layout, pad=24, gap=14, stretch=0):
    frame = QFrame()
    frame.setObjectName('card')
    layout.addWidget(frame, stretch)
    return box(frame, pad=pad, gap=gap)


def line(layout):
    frame = QFrame()
    frame.setObjectName('rule')
    frame.setFixedHeight(1)
    layout.addWidget(frame)


class Reader(QTextBrowser):
    def loadResource(self, kind, url):
        # No network requests or local resource reads from untrusted text.
        return None


def details(text='', *, summary=False, plan=False):
    view = Reader()
    view.setOpenLinks(False)
    view.setOpenExternalLinks(False)
    if summary or plan:
        view.setHtml(report_html(text, plan=plan))
    else:
        view.setPlainText(text)
    view.setAccessibleName('Подробности')
    return view


class Selector(QComboBox):
    def paintEvent(self, event):
        super().paintEvent(event)
        painter = QPainter(self)
        painter.setRenderHint(QPainter.Antialiasing)
        painter.setPen(QPen(QColor('#284F5C'), 1.6))
        x, y = self.width() - 14, self.height() // 2
        painter.drawLine(x - 5, y - 2, x, y + 3)
        painter.drawLine(x, y + 3, x + 5, y - 2)
        painter.end()


class PathEdit(QLineEdit):
    chosen = Signal(str)

    def __init__(self, hint, pattern=None):
        super().__init__()
        self.pattern = pattern
        self.setPlaceholderText(hint)
        self.setAccessibleName(hint)
        self.setAcceptDrops(True)
        self.setTextMargins(24, 0, 0, 0)
        self.mark = label('')
        self.mark.setParent(self)
        self.mark.setPixmap(icon('sheet' if pattern else 'folder').pixmap(18, 18))
        self.mark.setFixedSize(18, 18)
        self.mark.move(11, 11)
        self.mark.setAttribute(Qt.WA_TransparentForMouseEvents)
        self.editingFinished.connect(self.commit)

    def value(self):
        return self.text().strip().strip('"').strip("'")

    def commit(self):
        self.chosen.emit(self.value())

    def browse(self):
        title = self.placeholderText()
        if self.pattern:
            value, _ = QFileDialog.getOpenFileName(self, title, '', self.pattern)
        else:
            value = QFileDialog.getExistingDirectory(self, title)
        if value:
            self.setText(value)
            self.commit()

    def dragEnterEvent(self, event):
        urls = event.mimeData().urls()
        if len(urls) == 1 and urls[0].isLocalFile():
            event.acceptProposedAction()
        else:
            event.ignore()

    def dropEvent(self, event):
        urls = event.mimeData().urls()
        if len(urls) == 1 and urls[0].isLocalFile():
            self.setText(str(Path(urls[0].toLocalFile())))
            self.commit()
            event.setDropAction(Qt.CopyAction)
            event.accept()
        else:
            event.ignore()


def path_row(layout, hint, pattern=None):
    row = box(horizontal=True, gap=10)
    path = PathEdit(hint, pattern)
    row.addWidget(path, 1)
    browse = button('Выбрать…', path.browse)
    path.browse_button = browse
    browse.setAccessibleName(hint)
    row.addWidget(browse)
    layout.addLayout(row)
    return path


class Rows(QAbstractTableModel):
    chosen = Signal()

    def __init__(self, rows, columns, *, groups=None, disabled=()):
        super().__init__()
        self.rows, self.columns = rows, columns
        self.groups, self.disabled = groups, set(disabled)
        self.visible = list(range(len(rows)))
        self.checked = {}
        self.search = [' '.join(row.values()).casefold() for row in rows]

    def narrow(self, text, field, value):
        text = text.strip().casefold()
        self.beginResetModel()
        self.visible = [i for i, row in enumerate(self.rows)
                        if (not value or row.get(field) == value) and text in self.search[i]]
        self.endResetModel()

    def rowCount(self, parent=QModelIndex()):  # noqa: B008
        return 0 if parent.isValid() else len(self.visible)

    def columnCount(self, parent=QModelIndex()):  # noqa: B008
        return 0 if parent.isValid() else len(self.columns)

    def headerData(self, section, orientation, role):
        if role == Qt.DisplayRole and orientation == Qt.Horizontal:
            key = self.columns[section]
            if key.startswith('Кандидаты:'):
                return 'Строки-кандидаты'
            return {'Полный путь в Sarex': 'Путь в Sarex',
                    'Уровень сопоставления': 'Уровень'}.get(key, key or 'Выбор')
        return None

    def flags(self, index):
        result = Qt.ItemIsSelectable | Qt.ItemIsEnabled
        if (self.groups is not None and index.column() == 0
                and self.visible[index.row()] not in self.disabled):
            result |= Qt.ItemIsUserCheckable
        return result

    def data(self, index, role):
        if not index.isValid():
            return None
        i = self.visible[index.row()]
        key = self.columns[index.column()]
        row = self.rows[i]
        if not key and role == Qt.CheckStateRole and i not in self.disabled:
            return Qt.Checked if self.checked.get(self.groups[i]) == i else Qt.Unchecked
        if role == Qt.DisplayRole:
            return cell_text(row, key) if key else '—' if i in self.disabled else ''
        if role == Qt.ForegroundRole:
            if i in self.disabled:
                return QColor('#8b4850')
            if key in ('Результат', 'Совпадение'):
                return QColor(status_color(row))
        return None

    def setData(self, index, value, role):
        if role != Qt.CheckStateRole or not self.flags(index) & Qt.ItemIsUserCheckable:
            return False
        i = self.visible[index.row()]
        group = self.groups[i]
        old = self.checked.pop(group, None)
        if value in (Qt.Checked, Qt.Checked.value):
            self.checked[group] = i
        if old is not None and old in self.visible:
            prev = self.index(self.visible.index(old), 0)
            self.dataChanged.emit(prev, prev)
        self.dataChanged.emit(index, index)
        self.chosen.emit()
        return True


class Grid(QWidget):
    def __init__(self, rows, columns, *, groups=None, disabled=(), field='Результат'):
        super().__init__()
        layout = box(self, gap=10)
        toolbar = box(horizontal=True)
        layout.addLayout(toolbar)
        self.query = QLineEdit()
        self.query.setPlaceholderText('Поиск по номеру, имени, подрядчику…')
        self.query.setClearButtonEnabled(True)
        toolbar.addWidget(self.query, 1)
        self.status = Selector()
        self.status.setAccessibleName('Фильтр результатов')
        self.status.addItem('Все результаты', '')
        for value in sorted({r.get(field) for r in rows if r.get(field)}):
            self.status.addItem(value, value)
        self.status.setMaximumWidth(250)
        self.status.setMinimumContentsLength(12)
        self.status.setSizeAdjustPolicy(QComboBox.AdjustToMinimumContentsLengthWithIcon)
        if self.status.count() > 1:
            toolbar.addWidget(self.status)
        self.count = label('', 'fine', False)
        toolbar.addWidget(self.count)
        self.table = QTableView()
        self.model = Rows(rows, ([''] if groups is not None else []) + columns,
                          groups=groups, disabled=disabled)
        self.table.setModel(self.model)
        self.table.verticalHeader().hide()
        self.table.verticalHeader().setDefaultSectionSize(36)
        self.table.setSelectionBehavior(QAbstractItemView.SelectRows if groups is not None
                                        else QAbstractItemView.SelectItems)
        self.table.setSelectionMode(QAbstractItemView.SingleSelection)
        self.table.setAlternatingRowColors(True)
        self.table.setShowGrid(False)
        self.table.setWordWrap(False)
        self.table.setTextElideMode(Qt.ElideMiddle)
        self.table.setMinimumHeight(115)
        self.table.setHorizontalScrollMode(QAbstractItemView.ScrollPerPixel)
        self.table.setAccessibleName('Документы')
        for i, key in enumerate(self.model.columns):
            self.table.setColumnWidth(i, {'': 70, 'PDF': 280, 'Результат': 235, 'Строка': 80,
                                         'Офис': 90, 'Совпадение': 166, 'Причина': 280,
                                         'Дата PDF': 106, 'Дата Excel': 106, 'SharePoint ID': 123,
                                         'Подрядчик': 190, 'Маршрут': 420,
                                         'Полный путь в Sarex': 375,
                                         'Папка или ожидаемый путь': 375,
                                         'Уровень сопоставления': 198,
                                         'Ссылки на найденные PDF': 290}.get(key, 144))
        self.table.horizontalHeader().setStretchLastSection(True)
        self.detail = details()
        self.detail.setMinimumHeight(100)
        splitter = QSplitter(Qt.Vertical)
        splitter.setChildrenCollapsible(False)
        splitter.setHandleWidth(10)
        splitter.addWidget(self.table)
        splitter.addWidget(self.detail)
        splitter.setSizes([300, 235])
        layout.addWidget(splitter, 1)
        self.table.selectionModel().currentChanged.connect(self.show_row)
        self.field = field
        self.query.textEdited.connect(self.filter)
        self.status.currentIndexChanged.connect(self.filter)
        self.model.chosen.connect(self.update_count)
        self.filter()

    def show_row(self, index):
        if index.isValid():
            row = self.model.rows[self.model.visible[index.row()]]
            key = self.model.columns[index.column()]
            if key in ('', 'PDF', 'Результат', 'Совпадение'):
                self.detail.setHtml(row_card(row))
            else:
                self.detail.setPlainText(cell_text(row, key) or 'Нет данных')
        else:
            self.detail.clear()

    def update_count(self):
        text = f'{len(self.model.visible)} из {len(self.model.rows)}'
        if self.model.groups is not None:
            text += f'   ·   Выбрано {len(self.model.checked)}'
        self.count.setText(text)

    def filter(self):
        self.model.narrow(self.query.text(), self.field, self.status.currentData())
        self.update_count()
        self.table.setCurrentIndex(self.model.index(0, 0))
        if not self.model.visible:
            self.detail.clear()
