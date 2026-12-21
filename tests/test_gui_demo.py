"""Launch the same synthetic package a tester opens. No network or production state."""

import os
from pathlib import Path

import pytest

os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')
pytest.importorskip('PySide6')

from PySide6.QtCore import QTimer  # noqa: E402

from sarex_loader import desktop, profile_workflow  # noqa: E402
from sarex_loader.user_settings import UserSettings, save_settings  # noqa: E402
from tests.gui_demo import BOOK, LABEL, Demo, unpack  # noqa: E402
from tests.test_api_client import forbid_network as forbid_network  # noqa: E402
from tests.test_desktop import app as app  # noqa: E402
from tests.test_desktop import wait  # noqa: E402


@pytest.mark.parametrize('profile,month', [('sk', '2027-01'), ('vk', '54. Январь 2027')])
def test_gui_demo(app, tmp_path, monkeypatch, profile, month):
    monkeypatch.setattr(Path, 'home', lambda: tmp_path)
    monkeypatch.setenv('SAREX_ACCOUNT_FILE', str(tmp_path / 'demo.toml'))
    kit = unpack(tmp_path)
    save_settings(UserSettings('demo', 'synthetic', results_dir=str(tmp_path / 'reports')))
    inputs = [kit / BOOK, *(kit / LABEL[profile]).glob('*.pdf')]
    before = {p: p.read_bytes() for p in inputs}
    assert len(before) == 15
    win = Demo(kit)
    monkeypatch.setattr(profile_workflow, '_profile_tree', win.tree)
    win.show()
    app.processEvents()
    win.form.change_profile(profile)
    assert win.form.sheet.currentText() == 'Реестр ' + LABEL[profile]
    win.form.submit.click()
    assert not win.close_button.isEnabled()
    initial = wait(win)
    assert initial['counts']['total_pdf'] == 14
    assert {f['preview_match']['level'] for f in initial['files']} >= {
        'STRICT', 'NUMBER_DATE', 'NUMBER_ONLY'}
    assert not win.plans and win.close_button.isEnabled()
    win.navigate('preview')
    win.form.creation.click()
    win.form.create.click()
    seen = []

    def choose(parent, kind, data):
        if kind == 'review':
            items, _ = data
            seen.extend(d['Строка'] for d, _, ok in items if ok)
            return [i for i, (d, _, ok) in enumerate(items) if ok and d['Строка'] != '8']
        return None

    monkeypatch.setattr(desktop, 'decide', choose)
    win.form.trial.click()
    trial = wait(win)
    assert sorted(seen) == ['3', '4', '7', '8']
    assert trial['dry_run_review']['counts'] == {
        'BLOCKED': 7, 'NOT_FOUND': 1, 'METADATA_MATCH': 4, 'MONTH_REQUIRED': 2}
    assert not win.trial and [p['name'] for p in win.plans] == [month]
    QTimer.singleShot(0, lambda: app.activeModalWidget().reject())
    win.simulate()
    assert not win.added[profile] and not win.worker

    def approve():
        dialog = app.activeModalWidget()
        dialog.agreement.click()
        dialog.ok.click()

    QTimer.singleShot(0, approve)
    win.simulate()
    final = wait(win)
    assert win.added[profile] == {month}
    assert not win.added['vk' if profile == 'sk' else 'sk']
    assert sum(f['status'] == 'READY_BY_METADATA' for f in final['files']) == 3
    assert all(f['status'] != 'MONTH_CREATION_REQUIRED' for f in final['files'])
    assert all(p.read_bytes() == content for p, content in before.items())
    monkeypatch.setattr(win, 'alert', seen.append)
    win.launch({'action': 'load', 'profile': profile})
    assert not win.worker and 'учебного комплекта' in seen[-1]
    win.close_button.click()
    win.deleteLater()
    app.processEvents()
