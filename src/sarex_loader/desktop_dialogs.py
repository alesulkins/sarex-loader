"""Explicit, fail-closed decisions for working and trial plans."""

from PySide6.QtWidgets import QCheckBox, QDialog, QLineEdit

from sarex_loader.desktop_text import short_line, short_path
from sarex_loader.desktop_widgets import Grid, Selector, box, button, details, label


class Decision(QDialog):
    def __init__(self, parent, title, explanation):
        super().__init__(parent)
        self.setWindowTitle('Sarex Loader')
        self.content = box(self, pad=23, gap=14)
        self.content.addWidget(label(title, 'section'))
        self.content.addWidget(label(explanation, 'muted'))
        self.resize(895, 570)

    def showEvent(self, event):
        super().showEvent(event)
        area = self.screen().availableGeometry()
        self.resize(min(self.width(), area.width() - 34), min(self.height(), area.height() - 60))

    def actions(self, yes, no='Отмена', *, consent=None):
        bar = box(horizontal=True)
        self.content.addLayout(bar)
        self.ok = button(yes, self.accept, 'primary')
        if consent:
            self.agreement = QCheckBox(consent)
            self.agreement.toggled.connect(self.ok.setEnabled)
            self.ok.setEnabled(False)
            bar.addWidget(self.agreement)
        bar.addStretch()
        cancel = button(no, self.reject)
        bar.addWidget(cancel)
        bar.addWidget(self.ok)
        cancel.setDefault(True)
        cancel.setFocus()

    def confirm(self, text, action, consent, *, plan=False):
        self.content.addWidget(details(text, plan=plan), 1)
        self.actions(action, 'Отмена', consent=consent)
        return self.exec() == QDialog.Accepted and self.agreement.isChecked()


def choose_rows(parent, items, working):
    title = 'Спорные совпадения' if working else 'Спорные совпадения · пробный план'
    dialog = Decision(parent, title, 'Выберите одну строку на PDF. На уровне 2 вы подтверждаете '
                      'маршрут из Excel, на уровне 3 также дату и месяц из Excel. '
                      'Спорные PDF без отметки будут пропущены.')
    dialog.resize(1040, 670)
    rows = [data for data, _, _ in items]
    grid = Grid(rows, ['PDF', 'Совпадение', 'Дата PDF', 'Дата Excel', 'Строка', 'SharePoint ID',
                       'Офис', 'Подрядчик', 'Лист', 'Маршрут', 'Причина'],
                groups=[r['PDF'] for r in rows], field='Совпадение',
                disabled=[i for i, item in enumerate(items) if not item[2]])
    dialog.content.addWidget(grid, 1)
    dialog.actions('Перейти к плану', 'Остановить')
    if dialog.exec() == QDialog.Accepted:
        return list(grid.model.checked.values())
    return None


def decide(parent, kind, data):
    if kind == 'review':
        return choose_rows(parent, *data)
    if kind == 'interrupted':
        dialog = Decision(parent, 'Найдены прерванные загрузки',
                          'Выберите прежнюю партию или начните новую с указанными файлами. '
                          'Для продолжения используются реестр и PDF выбранной партии.')
        choices = Selector()
        choices.setMinimumContentsLength(12)
        choices.setSizeAdjustPolicy(Selector.AdjustToMinimumContentsLengthWithIcon)
        choices.addItem('Начать новую партию', '')
        for batch in data:
            choices.addItem(batch['directory'].name, batch['run_id'])
        view = details()
        dialog.content.addWidget(choices)
        dialog.content.addWidget(view, 1)

        def describe(index):
            batch = data[index - 1] if index else None
            view.setPlainText(f"{batch['excel']}\n{batch['sheet']}\n{batch['pdf']}\n"
                              f"{batch['directory']}" if batch else
                              'Текущая проверка. Предыдущие партии сохранятся.')

        choices.currentIndexChanged.connect(describe)
        describe(0)
        dialog.actions('Продолжить проверку')
        return choices.currentData() if dialog.exec() == QDialog.Accepted else None
    if kind == 'route':
        dialog = Decision(parent, 'Уточните папку в Sarex',
                          'Выберите предложенный путь или пропустите этот маршрут. '
                          'Подтверждённое соответствие сохраняется на компьютере.')
        lines, options, retry = data
        lines = [short_line(line) for line in lines]
        if retry:
            dialog.content.addWidget(label('Путь не подтверждён. Укажите другой.', 'warn'))
        view = details('\n'.join(lines))
        dialog.content.addWidget(view, 1)
        paths = Selector()
        paths.setMinimumContentsLength(12)
        paths.setSizeAdjustPolicy(Selector.AdjustToMinimumContentsLengthWithIcon)
        paths.addItem('Указать ID или ссылку вручную', '')
        for index, name in options:
            paths.addItem(short_line(name), str(index))
        if options:
            dialog.content.addWidget(paths)
        entry = QLineEdit()
        entry.setPlaceholderText('ID или ссылка на папку в выбранном разделе')
        dialog.content.addWidget(entry)

        def select(index):
            entry.setEnabled(index == 0)
            view.setPlainText('\n'.join(lines) + ('\n\n' + paths.currentText() if index else ''))

        paths.currentIndexChanged.connect(select)
        dialog.actions('Выбрать папку', 'Пропустить')
        if dialog.exec() == QDialog.Accepted:
            return paths.currentData() or entry.text().strip()
        return ''
    if kind == 'remember':
        dialog = Decision(parent, 'Сохранить маршрут?', 'Сверьте путь и ID папки.')
        return dialog.confirm(short_line(data.removesuffix(' [да/нет]: ')),
                              'Запомнить', 'Путь проверен')
    if kind == 'moves':
        dialog = Decision(parent, 'Номера нет в Excel',
                          'Отметьте файлы, которые нужно переместить в локальную подпапку '
                          '«не найдено». Перемещение произойдёт после подтверждения плана.')
        grid = Grid([{'PDF': m['filename'], 'Куда переместить': m['destination']} for m in data],
                    ['PDF', 'Куда переместить'], groups=[m['source'] for m in data])
        dialog.content.addWidget(grid, 1)
        dialog.actions('Добавить выбранные в план', 'Оставить на месте')
        return set(grid.model.checked) if dialog.exec() == QDialog.Accepted else set()
    if kind == 'plan':
        plan, path, body = data
        count = len(plan['operations'])
        after = len(plan['deferred_files']) if plan['create_and_load'] else 0
        dialog = Decision(parent, 'Подтвердите рабочий план',
                          f"PDF к обработке сейчас — {count}. После создания месяца — {after}. "
                          f"Перемещений в «не найдено» — {len(plan['moves'])}. "
                          "Загруженные документы появятся в Sarex, ссылки — в исходном Excel.")
        text = (f"Реестр   {plan['excel']}\nЛист   {plan.get('sheet', '')}\n"
                f"План   {path}\nSHA-256   {plan['sha256']}\n\n"
                + body)
        return dialog.confirm(text, 'Выполнить план', 'Я проверил файлы и назначения',
                              plan=True)
    if kind == 'months':
        plans, load_after = data
        dialog = Decision(parent, 'Создать папки месяцев в Sarex?',
                          'Отказ отменяет только создание месяцев. '
                          + ('После создания программа загрузит в них утверждённые PDF.'
                             if load_after else 'Для новых папок нужен повтор загрузки.'))
        text = '\n\n'.join(f"{short_path(p['full_path'])}\nID родителя   {p['parent_id']}"
                           for p in plans)
        return dialog.confirm(text, 'Создать папки', 'Я проверил месяцы и родителей')
    return None
