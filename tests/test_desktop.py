"""Native Qt windows, synthetic inputs and real HTTP framing over a fake transport only."""

import os
import time
from pathlib import Path

import pytest
from openpyxl import load_workbook

from sarex_loader import profile_workflow
from sarex_loader.synthetic_pdf import synthetic_pdf_bytes
from sarex_loader.user_settings import UserSettings, load_settings, save_settings
from tests.test_api_client import forbid_network as forbid_network
from tests.test_folder_toggle import actual_fresh_children, folders, new_month_upload_responses
from tests.test_folder_toggle import example as example
from tests.test_https_transport import https_mock as https_mock
from tests.test_https_transport import wire
from tests.test_production_batch import add_remote, batch, post_count, responses, urls
from tests.test_production_upload import sample as sample
from tests.test_sharepoint_preview import _wire_tree
from tests.test_sharepoint_preview import excel as excel

os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')
pytest.importorskip('PySide6')

from PySide6.QtCore import Qt, QTimer  # noqa: E402
from PySide6.QtWidgets import QApplication, QPushButton  # noqa: E402

from sarex_loader import desktop  # noqa: E402
from sarex_loader.desktop_dialogs import Decision, decide  # noqa: E402
from sarex_loader.desktop_widgets import Grid  # noqa: E402


@pytest.fixture(scope='module')
def app():
    app = QApplication.instance() or QApplication([])
    desktop.apply_style(app)
    return app


@pytest.fixture
def window(app, tmp_path, monkeypatch):
    monkeypatch.setattr(Path, 'home', lambda: tmp_path)
    monkeypatch.setenv('SAREX_ACCOUNT_FILE', str(tmp_path / 'test.toml'))
    save_settings(UserSettings('demo', 'synthetic', results_dir=str(tmp_path / 'reports')))
    main = desktop.Window()
    main.show()
    app.processEvents()
    yield main
    main.close()
    main.deleteLater()
    app.processEvents()


def wait(window, *, expect_error=False):
    worker = window.worker
    assert worker
    limit = time.monotonic() + 60
    while window.worker is not None:
        QApplication.processEvents()
        assert time.monotonic() < limit
        time.sleep(.005)
    if not expect_error:
        assert not worker.error, worker.error
    return worker.result


def test_close_button_closes_idle_window(window):
    assert window.close_button.isVisible() and window.close_button.isEnabled()
    window.close_button.click()
    assert not window.isVisible()


def test_close_button_cannot_interrupt_active_work(window, monkeypatch):
    messages = []
    monkeypatch.setattr(window, 'alert', messages.append)
    window.worker = object()
    try:
        window.close_button.click()
        assert window.isVisible() and 'остановите' in messages[0]
    finally:
        window.worker = None


def test_forms_profiles_and_safe_settings(window, excel):
    assert window.mode == 'preview'
    form = window.form
    form.excel.setText(str(excel))
    form.excel.commit()
    assert form.sheet.currentText() == 'Реестр СК'
    form.pdf.setText('папка СК')
    form.profiles.findChildren(QPushButton)[1].click()
    assert not form.pdf.text() and not form.excel.text()
    assert '2067117' in form.root.text()
    form.excel.setText(str(excel))
    form.excel.commit()
    assert form.sheet.currentText() == 'Реестр ВК'
    window.links['fill'].click()
    assert not hasattr(window.form, 'pdf')
    window.links['upload'].click()
    assert not window.form.create.isEnabled() and not window.form.moves.isChecked()
    window.form.creation.click()
    assert window.form.create.isEnabled() and load_settings().allow_folder_creation
    window.links['settings'].click()
    assert not window.form.password.text() and not hasattr(window.form, 'creation')
    window.form.save()
    assert window.mode == 'upload' and window.form.create.isEnabled()
    assert load_settings().password == 'synthetic'  # noqa: S105 — fixture
    window.navigate('preview')
    assert window.form.creation.isChecked()
    window.form.create.click()
    window.form.creation.click()
    assert not window.form.create.isChecked() and not load_settings().allow_folder_creation
    for mode in desktop.NAV:
        window.navigate(mode)
        QApplication.processEvents()
        assert window.mode == mode
    window.resize(850, 580)
    window.navigate('preview')
    QApplication.processEvents()
    assert window.scroll.horizontalScrollBar().maximum() == 0, {
        type(w).__name__ + '/' + w.objectName(): w.minimumSizeHint().width()
        for w in window.form.findChildren(desktop.QWidget) if w.isVisible()
        and w.minimumSizeHint().width() > 270}


def test_preview_with_wide_system_font(window):
    window.resize(850, 580)
    window.setStyleSheet('QWidget {font-size: 19px;}')
    window.navigate('preview')
    window.form.creation.click()
    QApplication.processEvents()
    assert window.scroll.horizontalScrollBar().maximum() == 0
    assert window.form.create.isVisible()


def test_review_single_selection_and_filter(window):
    rows = [{'PDF': 'Файл', 'Строка': str(i)} for i in range(3)]
    grid = Grid(rows, ['PDF', 'Строка'], groups=['Файл'] * 3, disabled=[2])
    model = grid.model
    assert not model.checked
    for i in (0, 1):
        assert model.setData(model.index(i, 0), Qt.Checked, Qt.CheckStateRole)
        assert model.checked == {'Файл': i}
    assert not model.setData(model.index(2, 0), Qt.Checked, Qt.CheckStateRole)
    model.narrow('0', 'Результат', '')
    assert model.visible == [0] and model.checked == {'Файл': 1}
    model.narrow('', 'Результат', '')
    assert model.setData(model.index(1, 0), Qt.Unchecked, Qt.CheckStateRole)
    assert not model.checked


def test_confirmation_default_denied_and_explicit_consent(window):
    states = []

    def press():
        dialog = QApplication.activeModalWidget()
        states.append((isinstance(dialog, Decision), dialog.ok.isEnabled()))
        dialog.agreement.click()
        dialog.ok.click()

    args = ([{'parent_id': 123, 'full_path': 'Тест → 2026-10'}], True)
    QTimer.singleShot(0, press)
    assert decide(window, 'months', args)
    assert states == [(True, False)]
    QTimer.singleShot(0, lambda: QApplication.activeModalWidget().reject())
    assert not decide(window, 'months', args)


@pytest.mark.parametrize('profile', ['sk', 'vk'])
def test_window_mock_preview_trial_fill(window, profile, excel, tmp_path, https_mock, monkeypatch):
    directory = tmp_path / 'Сканы'
    directory.mkdir()
    for name in ['2026-10-01-ОФ-РТИ-1.pdf', '2026-10-01-МГ-БиДжи-2.pdf',
                 '2026-10-01-ОФ-РТИ-3.pdf', '2026-10-01-ОФ-РТИ-6.pdf']:
        (directory / name).write_bytes(synthetic_pdf_bytes() + f'\n% {name}\n'.encode())
    before = excel.read_bytes()
    questions = []

    def choose(parent, kind, data):
        questions.append(kind)
        if kind == 'review':
            items, _ = data
            return [i for i, (_, row, ok) in enumerate(items) if ok and str(row['id']) != '3']

    monkeypatch.setattr(desktop, 'decide', choose)
    window.form.change_profile(profile)
    window.form.excel.setText(str(excel))
    window.form.excel.commit()
    window.form.pdf.setText(str(directory))
    https_mock.responses = [wire({'access': 'synthetic-access', 'refresh': 'synthetic'}),
                            *_wire_tree(profile)]
    window.form.submit.click()
    first = wait(window)
    assert first['counts']['total_pdf'] == window.grid.model.rowCount() == 4
    assert not https_mock.responses
    assert not (Path(first['output_directory']) / 'ПРОБНЫЙ_ПЛАН.json').exists()
    window.navigate('preview')
    window.form.trial.click()
    trial = wait(window)
    assert window.trial and window.trial[0].is_file()
    assert questions == ['review']
    matches = {r['number']: r for r in trial['dry_run_review']['decisions']}
    assert matches['3']['selected']['id'] == '4'
    assert matches['6']['date_confirmation'] == 'confirmed'
    assert matches['2']['route_confirmation'] == 'confirmed'
    assert matches['1']['route_confirmation'] == 'not_requested'
    assert not https_mock.responses
    window.navigate('fill')
    https_mock.responses = [wire({'access': 'synthetic-access', 'refresh': 'synthetic'}),
                            *_wire_tree(profile, documents=[(51, '2026-10-01-ОФ-РТИ-1.pdf')])]
    window.form.submit.click()
    result = wait(window)
    assert Path(result['excel_copy']).is_file()
    assert result['urls_written'] == 1
    assert excel.read_bytes() == before and not https_mock.responses
    assert all(bytes(s.sent).startswith((b'GET ', b'POST /api/token/ '))
               for s in https_mock.sockets)
    window.launch(dict(action='diagnostics', path=result['output_directory']))
    wait(window)
    assert list(Path(result['output_directory']).glob('диагностика-*.zip'))


def test_real_window_mock_batch_decline_upload_repeat(window, sample, https_mock, monkeypatch):
    _, preview, tree, _, _, excel, pdf = sample
    config = preview.config
    profile = config.registries[0].inspection_type
    documents = batch(sample, 2)
    book = load_workbook(excel)
    book.active.title = 'Реестр СК' if profile == 'sk' else 'Реестр ВК'
    book.save(excel)
    book.close()
    monkeypatch.setattr(profile_workflow, 'profile_config', lambda *args: config)
    monkeypatch.setattr(profile_workflow, '_profile_tree', lambda *args, **kwargs: (tree, None))
    choices = []
    consent = False

    def choose(parent, kind, data):
        choices.append(kind)
        if kind == 'review':
            return list(range(len(data[0])))
        if kind == 'plan':
            return consent

    monkeypatch.setattr(desktop, 'decide', choose)
    window.profile = profile
    window.navigate('preview')
    window.form.excel.setText(str(excel))
    window.form.excel.commit()
    window.form.pdf.setText(str(pdf))
    window.form.trial.click()
    wait(window)
    plan, _ = window.trial
    assert choices == ['review']
    old = excel.read_bytes()
    window.resume_plan(plan, profile)
    result = wait(window)
    assert result['cancelled'] and post_count(https_mock) == 0
    assert excel.read_bytes() == old
    consent = True
    https_mock.responses = [r for doc in documents for r in responses(sample, doc)]
    window.resume_plan(plan, profile)
    wait(window)
    assert choices == ['review', 'plan', 'plan']
    assert urls(excel) == [f"https://lk.sarex.io/documentations/{d['id']}" for d in documents]
    assert post_count(https_mock) == 8
    add_remote(tree, documents)
    window.resume_plan(plan, profile)
    wait(window)
    assert not https_mock.responses and post_count(https_mock) == 8


@pytest.mark.parametrize('allow', [False, True])
def test_gui_month_has_separate_approval(window, tmp_path, example, https_mock, monkeypatch, allow):
    from sarex_loader import production_upload

    e = example
    profile = e.config.registries[0].inspection_type
    book = load_workbook(e.excel)
    book.active.title = 'Реестр СК' if profile == 'sk' else 'Реестр ВК'
    book.save(e.excel)
    book.close()
    monkeypatch.setattr(profile_workflow, 'profile_config', lambda *args: e.config)
    monkeypatch.setattr(profile_workflow, '_profile_tree', lambda *args, **kwargs: (e.tree, None))
    monkeypatch.setattr(production_upload, 'fresh_children', actual_fresh_children)
    monkeypatch.setattr(production_upload, 'gateway_login', folders.gateway_login)
    save_settings(UserSettings('demo', 'synthetic', True, str(tmp_path / 'reports')))
    window.account()
    window.profile = profile
    window.navigate('preview')
    window.form.excel.setText(str(e.excel))
    window.form.excel.commit()
    window.form.pdf.setText(str(e.pdf))
    window.form.create.click()
    requests = []

    def choose(parent, kind, data):
        requests.append(kind)
        if kind == 'review':
            return [0]
        if kind == 'months':
            return allow
        return kind == 'plan'

    monkeypatch.setattr(desktop, 'decide', choose)
    window.form.trial.click()
    wait(window)
    assert not https_mock.sockets
    doc = {'id': 900002, 'name': next(e.pdf.iterdir()).name, 'is_folder': False, 'type': 'pdf',
           'disk_id': e.created['disk_id'], 'path': e.created['path'] + '.900002', 'bundles': None}
    https_mock.responses = new_month_upload_responses(e, doc) if allow else []
    window.resume_plan(*window.trial)
    wait(window)
    assert requests[-2:] == ['plan', 'months']
    assert post_count(https_mock) == (5 if allow else 0)
    assert not https_mock.responses
    assert urls(e.excel) == ['https://lk.sarex.io/documentations/900002' if allow else None]


def test_test_pdf_unavailable_from_window(window, https_mock):
    from sarex_loader.desktop_backend import execute
    from sarex_loader.safety import ValidationError

    assert 'test' not in window.links and 'test' not in desktop.ACTIONS
    with pytest.raises(ValidationError, match='Неизвестный режим'):
        execute({'action': 'test', 'digest': 'synthetic'}, None)
    assert not https_mock.sockets


def test_stop_boundary_and_review_cancel(window, tmp_path, monkeypatch):
    from sarex_loader import interaction
    from sarex_loader.cooperative_stop import stop_after_file
    from sarex_loader.desktop_worker import Worker

    job = Worker({'action': 'preview'})
    with interaction.connected(job), stop_after_file() as stop:
        assert not stop()
        job.cancelled.set()
        assert stop()
        with pytest.raises(KeyboardInterrupt):
            interaction.progress('Чтение', safe_point=True)
        assert job.ask('plan', {}) is None
    assert not interaction.stopping()


def test_desktop_interrupt_discover_and_resume(window, sample, https_mock, monkeypatch):
    from sarex_loader import interaction
    from sarex_loader.batch_state import BatchRun

    _, preview, tree, _, _, excel, pdf = sample
    config = preview.config
    profile = config.registries[0].inspection_type
    docs = batch(sample, 2)
    book = load_workbook(excel)
    book.active.title = 'Реестр СК' if profile == 'sk' else 'Реестр ВК'
    book.save(excel)
    book.close()
    monkeypatch.setattr(profile_workflow, 'profile_config', lambda *args: config)
    monkeypatch.setattr(profile_workflow, '_profile_tree', lambda *args, **kwargs: (tree, None))
    original = BatchRun.event
    calls = []

    def request_stop(self, kind, **fields):
        original(self, kind, **fields)
        if kind == 'started':
            calls.append(fields['filename'])
            if len(calls) == 1:
                interaction.current.get().cancelled.set()

    def choose(parent, kind, data):
        if kind == 'review':
            return list(range(len(data[0])))
        return kind == 'plan'

    monkeypatch.setattr(BatchRun, 'event', request_stop)
    monkeypatch.setattr(desktop, 'decide', choose)
    window.profile = profile
    window.navigate('upload')
    window.form.excel.setText(str(excel))
    window.form.excel.commit()
    window.form.pdf.setText(str(pdf))
    https_mock.responses = responses(sample, docs[0])
    window.form.submit.click()
    first = wait(window)
    assert first['run_status'] == 'INTERRUPTED'
    assert len(calls) == 1 and post_count(https_mock) == 4
    add_remote(tree, docs[:1])
    window.navigate('history')
    window.launch(dict(action='batches', profile=profile))
    batches = wait(window)
    assert len(batches) == 1
    https_mock.responses = responses(sample, docs[1])
    window.resume_button.click()
    wait(window)
    assert not https_mock.responses
    assert len(calls) == len(set(calls)) == 2 and post_count(https_mock) == 8
    assert urls(excel) == [f"https://lk.sarex.io/documentations/{d['id']}" for d in docs]


def test_dialog_candidate_route_and_move_default(window):
    def accept_candidate():
        dialog = QApplication.activeModalWidget()
        grid = dialog.findChild(Grid)
        grid.model.setData(grid.model.index(0, 0), Qt.Checked, Qt.CheckStateRole)
        dialog.ok.click()

    QTimer.singleShot(0, accept_candidate)
    items = [({'PDF': '01.pdf', 'Совпадение': 'Только номер'}, {}, True)]
    assert decide(window, 'review', (items, True)) == [0]
    QTimer.singleShot(0, lambda: QApplication.activeModalWidget().reject())
    assert decide(window, 'moves', [{'source': '1', 'destination': '2', 'filename': '01.pdf'}]
                  ) == set()

    def accept_route():
        dialog = QApplication.activeModalWidget()
        dialog.findChild(desktop.Selector).setCurrentIndex(1)
        dialog.ok.click()

    QTimer.singleShot(0, accept_route)
    assert decide(window, 'route', (['Тест'], [(2, 'Папка')], False)) == '2'


@pytest.mark.parametrize('profile', ['sk', 'vk'])
def test_report_cell_details_and_short_paths(window, profile):
    from PySide6.QtTest import QTest

    from sarex_loader.desktop_text import short_path
    from sarex_loader.recursive_gateway import PROFILE_ROOTS

    path = PROFILE_ROOTS[profile][1] + ' → ОГР/ИиТС(ТС) → 2026-03'
    full = 'root → Компания → 00-ТехЗак → 04-Контроль → ' + path
    row = {'PDF': '2026-03-01-<img src=x>-1.pdf', 'Результат': 'Требуется подтверждение',
           'Полный путь в Sarex': full, 'Причина': 'Даты <разные> & требуют проверки',
           'Что делать': '', 'Дата Excel': '2026-03-02T10:00:00', 'Дата PDF': '2026-03-01',
           'Уровень сопоставления': 'Совпал только номер', 'Run ID': 'hidden',
           'Код статуса': 'MANUAL_CONFIRMATION_REQUIRED'}
    grid = Grid([row], list(row)[:5])
    grid.resize(920, 400)
    grid.show()
    QApplication.processEvents()

    def click(column):
        i = grid.model.index(0, column)
        grid.table.scrollTo(i)
        QApplication.processEvents()
        QTest.mouseClick(grid.table.viewport(), Qt.LeftButton,
                         pos=grid.table.visualRect(i).center())
        return grid.detail.toPlainText()

    summary = click(0)
    assert row['PDF'] in summary and 'hidden' not in summary and 'root' not in summary
    assert path in summary and '2026-03-02' in summary and 'T10:' not in summary
    assert '3 · Только номер' in summary
    assert grid.model.index(0, 2).data() == click(2) == path
    assert click(3) == row['Причина']
    assert click(1) == summary
    assert click(4) == 'Нет данных'
    assert short_path('Иное → 06-Другое') == 'Иное → 06-Другое'
    assert row['Полный путь в Sarex'] == full
    grid.query.setText('нет такого файла')
    grid.filter()
    assert not grid.detail.toPlainText()
    grid.close()


def test_markdown_and_plan_are_inert_and_preserve_ids(window):
    from sarex_loader.desktop_widgets import details
    from sarex_loader.reports import literal

    body = '# Итоги\n\n## Сводка\n- Всего **5**\n- [отчёт.csv](отчёт.csv)\n<img src=x>'
    summary = details(body, summary=True)
    text = summary.toPlainText()
    assert 'Сводка' in text and '##' not in text and 'Всего 5' in text and '**' not in text
    assert text.count('отчёт.csv') == 1 and '<img src=x>' in text
    assert not summary.openLinks() and not summary.openExternalLinks()
    assert '<img ' not in summary.toHtml()
    name = '1_**имя**_[x]&<tag>.pdf'
    path = 'root → Диск → 08-Входной контроль МТР → Тест'
    plan = details(f'# План\n- {literal(name)} → {literal(path)} (ID 456)', plan=True)
    assert name in plan.toPlainText() and '(ID 456)' in plan.toPlainText()
    assert 'root' not in plan.toPlainText() and '08-Входной' in plan.toPlainText()


def test_failed_folder_setting_change_is_visible_and_denied(window, monkeypatch):
    from sarex_loader import desktop_forms

    def fail(_):
        raise OSError

    monkeypatch.setattr(desktop_forms, 'save_settings', fail)
    window.form.creation.click()
    assert not window.form.creation.isChecked() and not window.months
    assert not window.form.create.isEnabled()
    assert 'Не удалось' in window.form.error.text()


def test_changed_cli_flag_does_not_silently_enable_creation(window, https_mock):
    from sarex_loader.desktop_backend import execute
    from sarex_loader.safety import ValidationError

    assert not window.form.creation.isChecked()
    save_settings(UserSettings('demo', 'synthetic', True))
    with pytest.raises(ValidationError, match='Настройка папок месяцев изменилась'):
        execute({'action': 'load', 'profile': 'sk', 'folders_enabled': False}, None)
    window.navigate('upload')
    assert window.form.creation.isChecked() and not window.form.create.isChecked()
    assert not https_mock.sockets


def test_review_deduplicates_filename_context_without_hiding_remote_documents():
    from sarex_loader.desktop_backend import review_reason
    from sarex_loader.messages import describe

    codes = {'PDF_OFFICE_MISMATCH', 'OFFICE_NOT_CONFIRMED_BY_FILENAME',
             'REMOTE_DOCUMENT_EXISTS', 'CONTRACTOR_NOT_CONFIRMED_BY_FILENAME'}
    text = review_reason(codes)
    assert describe('OFFICE_NOT_CONFIRMED_BY_FILENAME') not in text
    assert all(describe(code) in text for code in codes - {'OFFICE_NOT_CONFIRMED_BY_FILENAME'})
    assert len(codes) == 4
