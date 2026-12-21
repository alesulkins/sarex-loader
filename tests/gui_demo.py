"""Standalone, offline Qt exercise. Never imported by the customer application."""

import json
import os
import sys
import tempfile
from pathlib import Path
from unittest.mock import patch
from zipfile import ZipFile

if __name__ == '__main__':
    sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'src'))

from sarex_loader import desktop, profile_workflow
from sarex_loader.desktop_backend import root_url
from sarex_loader.desktop_dialogs import Decision
from sarex_loader.desktop_forms import fit_check
from sarex_loader.desktop_widgets import button
from sarex_loader.folder_resolver import FolderResolver, safe_component
from sarex_loader.production_folders import prepare_plans
from sarex_loader.recursive_gateway import PROFILE_ROOTS
from sarex_loader.tree_source import add_response
from sarex_loader.user_settings import UserSettings, save_settings

BOOK = 'Проверка СК и ВК.xlsx'
LABEL = {'sk': 'СК', 'vk': 'ВК'}


def unpack(folder):
    folder = folder / 'Комплект'
    folder.mkdir()
    with ZipFile(Path(__file__).with_name('gui-demo.zip')) as archive:
        files = archive.infolist()
        if len(files) != 29 or sum(f.file_size for f in files) > 1024**2:
            raise ValueError('Неверный тестовый комплект.')
        for entry in files:
            parts = entry.filename.split('/')
            if parts != [BOOK] and not (
                    len(parts) == 2 and parts[0] in LABEL.values()
                    and safe_component(parts[1]) and parts[1].endswith('.pdf')):
                raise ValueError('Неожиданный файл в тестовом комплекте.')
            target = folder.joinpath(*parts)
            target.parent.mkdir(exist_ok=True)
            with target.open('xb') as stream:
                stream.write(archive.read(entry))
    return folder


def demo_tree(profile, months):
    root, name = PROFILE_ROOTS[profile]
    branch = ['РТИ', 'Инспекции'] if profile == 'sk' else ['РТ-Инжиниринг']
    july = '2026-07' if profile == 'sk' else '48. Июль 2026'
    nodes = []
    path = '1'
    for i, part in enumerate([name, '01-ОФ', *branch]):
        key = root if not i else 100 + i
        path += f'.{key}'
        nodes.append(dict(id=key, name=part, is_folder=True, path=path))
    for i, month in enumerate([july, *sorted(months)], 200):
        nodes.append(dict(id=i, name=month, is_folder=True, path=f'{path}.{i}'))
    tree = FolderResolver()
    raw = json.dumps({'documents': nodes}).encode()
    for node in nodes:
        add_response(tree, raw, 1024**2, queried_folder=node['id'])
    tree.observation = {
        'version': 3, 'source': 'gateway', 'root_ids': [root],
        'traversal_status': 'COMPLETED_OBSERVED_TREE', 'root_verified': True,
        'unvisited_folder_ids': [], 'global_error': None, 'failed_folders': {},
        'context_names': {}, 'completeness_description': 'Учебное дерево в памяти',
        'queried_at': {str(i): '2026-07-01T00:00:00+00:00' for i in tree.queried_folders}}
    return tree


class Demo(desktop.Window):
    def __init__(self, folder):
        self.folder = folder
        self.added = {key: set() for key in LABEL}
        self.plans = []
        self.report_key = None
        super().__init__()
        self.setWindowTitle('Учебный режим · Sarex Loader · Нет соединения с Sarex')
        for key in self.links.keys() - {'preview', 'reports'}:
            self.links[key].hide()
        self.inputs = {k: {'excel': str(folder / BOOK), 'pdf': str(folder / label)}
                       for k, label in LABEL.items()}
        self.navigate('preview')

    def account(self):
        super().account()
        self.account_note.setText('    Учебный режим · офлайн')

    def navigate(self, mode, notice=None):
        if self.worker or mode not in ('preview', 'reports'):
            return
        super().navigate(mode, notice or 'Учебный режим. Данные и папки существуют только '
                         'до закрытия окна. Связи с Sarex нет.')
        if mode == 'preview':
            self.form.resume.hide()
            self.form.refresh.hide()
            for field in (self.form.excel, self.form.pdf):
                field.browse_button.hide()
                field.setAcceptDrops(False)
                field.setReadOnly(True)
            self.form.creation.setText('Разрешить создание папок месяцев в учебном дереве')
            self.form.creation.setToolTip('Настройка действует до закрытия учебного окна.')
            self.form.create.setText('Запланировать загрузку после создания месяца '
                                     '(только расчёт)')
            fit_check(self.form.creation)
            fit_check(self.form.create)

    def launch(self, task):
        key = task.get('profile')
        if (task['action'] not in ('preview', 'trial') or key not in LABEL
                or task['excel'] != str(self.folder / BOOK)
                or task['pdf'] != str(self.folder / LABEL[key])):
            self.alert('Здесь доступны только проверка и пробный план учебного комплекта.')
            return
        self.plans = []
        self.report_key = key
        super().launch(task)

    def tree(self, source, profile, *args, **kwargs):
        return demo_tree(profile, self.added[profile]), None

    def finished(self):
        job = self.worker
        if not job.error and job.task['action'] == 'trial' and job.task['folders_enabled']:
            key = job.task['profile']
            config = profile_workflow.profile_config(key, self.folder / BOOK, root_url(key))
            self.plans = prepare_plans(config, demo_tree(key, self.added[key]), job.result)
        super().finished()

    def results(self, layout):
        self.trial = None  # No hand-off to a real upload, even for an approved review.
        super().results(layout)
        if self.added.get(self.report_key):
            names = ', '.join(sorted(self.added[self.report_key]))
            layout.addWidget(desktop.label('В учебном дереве создана папка ' + names, 'info'))
        if self.plans:
            layout.addWidget(button('Создать месяц в учебном дереве', self.simulate, 'primary'))

    def simulate(self):
        dialog = Decision(self, 'Создать папку в учебном дереве?',
                          'После подтверждения проверка повторится. PDF останутся на месте.')
        paths = '\n'.join(plan['full_path'] for plan in self.plans)
        if self.plans and dialog.confirm(paths, 'Создать в учебном дереве', 'Я проверил путь'):
            self.profile = self.report_key
            self.added[self.profile].update(plan['name'] for plan in self.plans)
            self.plans = []
            self.navigate('preview')
            self.form.submit.click()


def no_network(event, args):
    if event in ('socket.connect', 'socket.getaddrinfo', 'socket.sendto'):
        raise PermissionError('В учебном режиме сеть отключена.')


def main():
    sys.addaudithook(no_network)
    with tempfile.TemporaryDirectory(prefix='sarex-demo-') as name:
        folder = Path(name).resolve()
        os.environ.update(HOME=str(folder), USERPROFILE=str(folder), LOCALAPPDATA=str(folder),
                          SAREX_ACCOUNT_FILE=str(folder / 'demo.toml'))
        kit = unpack(folder)
        save_settings(UserSettings('demo', 'synthetic', results_dir=str(folder / 'reports')))
        app = desktop.QApplication([])
        desktop.apply_style(app)
        window = Demo(kit)
        with patch.object(profile_workflow, '_profile_tree', window.tree):
            window.show()
            return app.exec()


if __name__ == '__main__':
    raise SystemExit(main())
