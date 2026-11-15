import os
os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')
from unittest.mock import Mock, patch
import sys

import pytest
from PySide6.QtWidgets import QApplication, QDialog, QMessageBox
from delta_agent.settings import DesktopSettings, load_settings, save_settings
from delta_agent.terminal_ui import TerminalPanel, first_grant

pytestmark = pytest.mark.skipif(not sys.platform.startswith('linux'), reason='Linux consent UI')


@pytest.fixture(scope='module')
def qt():
    return QApplication.instance() or QApplication([])


def config():
    return DesktopSettings(server='http://localhost:8081', token='test-token-only-123456',
                           name='Linux', username='admin', auto_connect=False)


def test_grant_once_and_new_server_requires_consent(qt, tmp_path):
    panel = TerminalPanel()
    panel.mode.setCurrentIndex(panel.mode.findData('observe'))
    value = config()
    with patch.object(QMessageBox, 'question', return_value=QMessageBox.StandardButton.Yes) as ask:
        assert panel.apply(value, None)
        save_settings(value, tmp_path)
        previous = load_settings(tmp_path)
        assert panel.apply(value, previous)
        assert panel.apply(value, load_settings(tmp_path))
        assert ask.call_count == 1
        value.server = 'ws://other/core/ws/agents'
        assert panel.apply(value, previous)
        assert ask.call_count == 2
    panel.deleteLater()


def test_refusal_is_remembered_and_revocation_does_not_prompt(qt, tmp_path):
    value = config()
    with patch.object(QDialog, 'exec', return_value=QDialog.DialogCode.Rejected):
        first_grant(value, None)
    save_settings(value, tmp_path)
    previous = load_settings(tmp_path)
    assert previous.terminal_mode == 'off'
    assert previous.terminal_grant == previous.terminal_identity()
    panel = TerminalPanel()
    with patch.object(QMessageBox, 'question', side_effect=AssertionError('No prompt for refusal/revoke')):
        assert panel.apply(value, previous)
        previous.terminal_mode = 'user'
        assert panel.apply(value, previous)
    assert value.terminal_mode == 'off'
    panel.deleteLater()


def test_app_restart_does_not_request_saved_consent(qt, tmp_path):
    from delta_agent.desktop import AgentWindow
    window = AgentWindow(tmp_path)
    value = config()
    def grant(s, parent):
        s.terminal_mode = 'observe'
        s.terminal_grant = s.terminal_identity()
    with patch('delta_agent.terminal_ui.first_grant', side_effect=grant) as consent, \
         patch('delta_agent.desktop.AgentWorker', return_value=Mock()):
        window.start_worker(value)
        window.worker = None
        window.start_worker(load_settings(tmp_path))
        assert consent.call_count == 1
        window.worker = None
    window.tray.hide()
    window.hide()
    window.deleteLater()
