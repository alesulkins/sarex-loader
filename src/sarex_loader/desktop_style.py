"""Light desktop palette and scalable local line icons. No network resources."""

from PySide6.QtCore import QByteArray, Qt
from PySide6.QtGui import QColor, QIcon, QPainter, QPalette, QPixmap
from PySide6.QtSvg import QSvgRenderer

GLYPHS = {
    'close': 'M6 6l12 12 M18 6L6 18',
    'preview': 'M14 3H5v18h9 M14 3v6h6l-6-6 M8 8h2 M8 12h3 M8 16h2 '
               'M19 15a3 3 0 1 1-6 0 3 3 0 1 1 6 0 M18 17l4 4',
    'upload': 'M4 15v5h16v-5 M12 16V4 M6 10l6-6 6 6',
    'fill': 'M10 14a5 5 0 0 0 7 0l3-3a5 5 0 0 0-7-7l-2 2 '
            'M14 10a5 5 0 0 0-7 0l-3 3a5 5 0 0 0 7 7l2-2',
    'history': 'M3 11a9 9 0 1 1 2 7 M3 5v6h6 M12 7v5l3 2',
    'routes': 'M7 6a2.5 2.5 0 1 1-5 0 2.5 2.5 0 1 1 5 0 M7 6h9a3 3 0 0 1 0 6H8a3 3 0 0 0 0 6h9 '
              'M17 18a2.5 2.5 0 1 1 5 0 2.5 2.5 0 1 1-5 0',
    'reports': 'M3 4v16h18 M8 15v-4 M13 15V5 M18 15V8',
    'settings': 'M3 7h3m5 0h10 M3 17h10m5 0h3 M11 7a2.5 2.5 0 1 1-5 0 2.5 2.5 0 1 1 5 0 '
                'M18 17a2.5 2.5 0 1 1-5 0 2.5 2.5 0 1 1 5 0',
    'folder': 'M3 6V4h7l2 3h9v12H3V6 M3 10h18',
    'sheet': 'M4 3h16v18H4z M4 9h16 M4 15h16 M10 9v12',
    'safe': 'M12 2l8 3v6q0 7-8 11Q4 18 4 11V5z M8 11l3 3 5-6',
    'arrow': 'M4 12h16 M14 6l6 6-6 6',
    'back': 'M4 12h16 M10 6l-6 6 6 6',
    'refresh': 'M3 10a9 9 0 0 1 16-4l2 3 M21 4v5h-5 M21 14a9 9 0 0 1-16 4l-2-3 M3 20v-5h5',
    'search': 'M17 10a7 7 0 1 1-14 0 7 7 0 1 1 14 0 M15 15l6 6',
    'logo': 'M3 7l9-5 9 5-9 5z M3 12l9 5 9-5 M3 17l9 5 9-5',
}


def icon(key, color='#284F5C', size=20):
    svg = (f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 24 24">'
           f'<path d="{GLYPHS[key]}" stroke="{color}" stroke-width="1.8" '
           'stroke-linecap="round" stroke-linejoin="round" fill="none"/></svg>')
    pix = QPixmap(size * 2, size * 2)
    pix.fill(Qt.transparent)
    paint = QPainter(pix)
    QSvgRenderer(QByteArray(svg.encode())).render(paint)
    paint.end()
    pix.setDevicePixelRatio(2)
    return QIcon(pix)


def apply_style(app):
    app.setStyle('Fusion')
    colors = app.style().standardPalette()
    for role, value in [(QPalette.Window, '#F6F7F5'), (QPalette.Base, '#FFFFFF'),
                        (QPalette.WindowText, '#21383F'), (QPalette.Text, '#21383F'),
                        (QPalette.ButtonText, '#21383F'), (QPalette.Highlight, '#DCE7E5'),
                        (QPalette.HighlightedText, '#21383F'), (QPalette.Button, '#FFFFFF'),
                        (QPalette.PlaceholderText, '#676766'),
                        (QPalette.AlternateBase, '#F7F8F7')]:
        colors.setColor(role, QColor(value))
    app.setPalette(colors)
    app.setWindowIcon(icon('logo', '#284F5C', 48))
    app.setStyleSheet(STYLE)


# IBCON guide, p. 11. Keep distinct semantic colors for failures and warnings.
STYLE = """
QWidget {font-size:14px; color:#21383F;}
QMainWindow, QDialog, QScrollArea, QWidget#page {background:#F6F7F5;}
QScrollArea {border:0;}
QFrame#rail {background:#21383F;}
QFrame#card {background:white; border:1px solid #E4E6E3; border-radius:14px;}
QFrame#rule {background:#E4E6E3; max-height:1px;}
QLabel {background:transparent;}
QLabel#brand {color:white; font-size:21px; font-weight:700;}
QLabel#group {font-weight:600; color:#D0BDAD; font-size:11px;}
QLabel#heading {font-weight:700; font-size:28px; color:#21383F;}
QLabel#section {font-weight:650; font-size:17px;}
QLabel#field {font-size:14px; font-weight:600;}
QLabel#muted {color:#566064; font-size:14px;}
QLabel#fine {color:#566064; font-size:13px;}
QLabel#warn {background:#fff1d9; color:#844607; border-radius:8px; padding:10px;}
QLabel#error {background:#fce5e4; color:#962e31; border-radius:8px; padding:10px;}
QLabel#info {background:#E4E6E3; color:#21383F; border-radius:8px; padding:10px;}
QLabel#root {font-size:13px; color:#284F5C;}
QLabel#sideNote {color:#E4E6E3; font-size:12px;}
QPushButton, QToolButton {background:white; border:1px solid #C7CECB; border-radius:8px;
             font-weight:550; padding:9px 15px; min-height:20px;}
QPushButton:hover {background:#F5F1ED; border-color:#BBA28F;}
QPushButton:pressed {background:#E4E6E3;}
QPushButton#primary {background:#284F5C; color:white; border:1px solid #284F5C;
                     padding:11px 22px; font-weight:600;}
QPushButton#primary:hover {background:#21383F;}
QPushButton#primary:pressed {background:#1E201F;}
QPushButton#nav {text-align:left; color:#FFFFFF; background:transparent;
                  padding:9px 12px; border:1px solid transparent; font-size:14px;}
QPushButton#nav:hover {background:#284F5C;}
QPushButton#nav:checked {background:#E4E6E3; color:#21383F; font-weight:650;}
QPushButton#segment {border-radius:9px; font-weight:550; padding:11px 8px; color:#284F5C;}
QPushButton#segment:checked {background:#284F5C; color:white; border:1px solid #284F5C;}
QPushButton#link {background:transparent; color:#284F5C; padding:5px 8px;
                  border:1px solid transparent;}
QPushButton#link:hover {background:#E4E6E3;}
QPushButton:disabled, QPushButton#primary:disabled, QPushButton#link:disabled {
   background:#E4E6E3; color:#676766; border-color:#E4E6E3;}
QPushButton:focus, QPushButton#nav:focus, QPushButton#primary:focus,
 QPushButton#link:focus, QPushButton#segment:focus {border:1px solid #94735E;}
QLineEdit, QComboBox, QTextBrowser {background:#fff; border:1px solid #C7CECB;
                   border-radius:8px; padding:9px 11px; min-height:20px;}
QLineEdit {padding:0 10px; min-height:38px;}
QComboBox {padding-right:22px;}
QComboBox::drop-down {width:26px; border:0;}
QComboBox::down-arrow {width:12px; height:12px;}
QComboBox QAbstractItemView {background:white; selection-background-color:#E4E6E3;}
QLineEdit:focus, QComboBox:focus, QTextBrowser:focus {border-color:#284F5C;}
QLineEdit:disabled, QComboBox:disabled {background:#F6F7F5; color:#676766;}
QSplitter::handle {background:transparent;}
QSplitter::handle:hover {background:#E4E6E3;}
QCheckBox:disabled {color:#676766;}
QCheckBox::indicator:unchecked:disabled {background:#E4E6E3; border-color:#C7CECB;}
QCheckBox {spacing:9px; min-height:25px;}
QCheckBox::indicator, QTableView::indicator {width:17px; height:17px;}
QCheckBox::indicator:unchecked, QTableView::indicator:unchecked {
    background:white; border:1px solid #676766; border-radius:4px;}
QScrollBar:vertical {width:12px; margin:0;}
QScrollBar:horizontal {height:12px; margin:0;}
QScrollBar::handle {background:#C7CECB; border-radius:4px; min-width:25px; min-height:25px;}
QScrollBar::handle:hover {background:#BBA28F;}
QScrollBar::add-line, QScrollBar::sub-line {width:0; height:0; border:0;}
QScrollBar::add-page, QScrollBar::sub-page {background:transparent;}
QProgressBar {background:#E4E6E3; border:0; border-radius:4px; max-height:8px;}
QProgressBar::chunk {background:#284F5C; border-radius:4px;}
QTextBrowser {padding:10px 12px; font-size:14px;}
QTableView {background:white; gridline-color:#E4E6E3; border:1px solid #DFE4E1;
            selection-background-color:#E1ECE9; selection-color:#21383F; font-size:13px;}
QHeaderView::section {background:#E4E6E3; padding:8px 6px; border:0;
           border-right:1px solid #D2D7D3; font-size:13px; font-weight:600; color:#21383F;}
QScrollBar {background:#F6F7F5;}
QToolTip {color:#1E201F; background:white; border:1px solid #C7CECB; padding:5px;}
"""
