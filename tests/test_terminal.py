import json
import os
from pathlib import Path
import shutil
import sys
import threading
import time
from unittest.mock import Mock

import pytest
from delta_agent.commands import CommandExecutor
from delta_agent.settings import DesktopSettings, load_settings, save_settings
from delta_agent.terminal import LinuxTerminal, ExecutionDenied, OUTPUT_LIMIT, root_id
from delta_contracts.devices import RunCommandPayload


def settings(**kwargs):
    return DesktopSettings(server='http://localhost:8081', token='test-token-only-123456',
                           name='Linux', username='admin', **kwargs)


def test_terminal_requires_separate_persistent_server_account_grant(tmp_path):
    value = settings(access_mode='full')
    assert value.permission('run_command') == 'deny'
    assert 'run_command' not in value.capabilities
    value.terminal_mode = 'observe'
    value.terminal_grant = value.terminal_identity()
    save_settings(value, tmp_path)
    loaded = load_settings(tmp_path)
    if sys.platform.startswith('linux'):
        assert loaded.permission('run_command') == 'allow'
        assert 'run_command' in loaded.capabilities
    else:
        assert loaded.permission('run_command') == 'deny'
    loaded.server = 'ws://another-host/ws/agents'
    assert loaded.permission('run_command') == 'deny'
    loaded = load_settings(tmp_path)
    loaded.username = 'another-user'
    assert loaded.permission('run_command') == 'deny'
    loaded = load_settings(tmp_path)
    loaded.terminal_mode = 'off'
    assert loaded.permission('run_command') == 'deny'


@pytest.fixture
def terminal(tmp_path):
    if not sys.platform.startswith('linux') or not shutil.which('bwrap'):
        pytest.skip('Native Linux bubblewrap acceptance')
    root = tmp_path / 'project'
    root.mkdir()
    runner = LinuxTerminal('workspace', [str(root)])
    result = runner.execute(RunCommandPayload(command='true', root_id=root_id(str(root))))
    if result['exit_code']:
        pytest.skip('Unprivileged namespaces unavailable on test host: ' + result['stderr'])
    return runner, root


def run(terminal, command, **kwargs):
    runner, root = terminal
    return runner.execute(RunCommandPayload(command=command, root_id=root_id(str(root)), **kwargs))


def test_actual_workspace_write_exit_and_environment(terminal, monkeypatch):
    monkeypatch.setenv('DELTA_TOKEN', 'not-inherited-secret')
    result = run(terminal, 'printf saved > result.txt; cat result.txt; printf problem >&2; exit 7')
    assert result['exit_code'] == 7 and result['stdout'] == 'saved' and result['stderr'] == 'problem'
    assert (terminal[1] / 'result.txt').read_text() == 'saved'
    result = run(terminal, 'env; test -d /tmp/delta-home')
    assert 'not-inherited-secret' not in result['stdout']
    assert 'DELTA_TOKEN' not in result['stdout']


def test_workspace_isolation_network_paths_and_symlinks(terminal):
    runner, root = terminal
    outside = root.parent / 'private.txt'
    outside.write_text('not visible')
    (root / 'escape').symlink_to(outside)
    result = run(terminal, f'cat escape; test ! -e {outside}; test ! -e /home')
    assert 'not visible' not in result['stdout'] and result['exit_code'] == 0
    # Network namespace differs from the host even if no HTTP server is running.
    result = run(terminal, 'readlink /proc/self/ns/net')
    assert result['stdout'].strip() != os.readlink('/proc/self/ns/net')
    with pytest.raises(ExecutionDenied):
        run(terminal, 'true', cwd='..')


def test_timeout_kills_background_children_and_output_is_bounded(terminal):
    result = run(terminal, 'sleep 2; printf leaked > late.txt', timeout_seconds=1)
    assert result['termination'] == 'COMMAND_TIMEOUT'
    result = run(terminal, '(sleep 1; printf leaked > background.txt) & exit 0')
    assert result['exit_code'] == 0
    time.sleep(1.2)
    assert not (terminal[1] / 'late.txt').exists()
    assert not (terminal[1] / 'background.txt').exists()
    result = run(terminal, 'head -c 100000 /dev/zero')
    assert result['truncated'] and len(result['stdout']) == OUTPUT_LIMIT


def test_cancellation_and_no_repeated_approval(terminal):
    runner, root = terminal
    value = settings(terminal_mode='workspace', terminal_roots=[str(root)])
    value.terminal_grant = value.terminal_identity()
    confirm = Mock(side_effect=AssertionError('Must not prompt on every command'))
    executor = CommandExecutor(Mock(), [], value.capabilities, permission=value.permission,
                               confirm=confirm, terminal=runner)
    command = {'command_id': 'a', 'action': 'run_command', 'payload':
               {'command': 'printf hello', 'root_id': root_id(str(root))}}
    for _ in range(2):
        assert executor.execute(command)['data']['stdout'] == 'hello'
    cancelled = threading.Event()
    timer = threading.Timer(.2, cancelled.set)
    timer.start()
    command['payload']['command'] = 'sleep 10'
    result = executor.execute(command, cancelled)
    timer.join()
    assert result['error_code'] == 'COMMAND_CANCELLED'
    assert result['data']['duration_ms'] < 2000
    confirm.assert_not_called()


@pytest.mark.skipif(not sys.platform.startswith('linux'), reason='Linux diagnostics')
def test_observation_rejects_shell_and_off_rejects_everything():
    observer = LinuxTerminal('observe')
    with pytest.raises(ExecutionDenied):
        observer.execute(RunCommandPayload(command='system; touch /tmp/no'))
    with pytest.raises(ExecutionDenied):
        LinuxTerminal().execute(RunCommandPayload(command='system'))
    assert observer.execute(RunCommandPayload(command='memory'))['exit_code'] == 0


def test_cannot_choose_privileges_or_environment_in_payload():
    from pydantic import ValidationError
    for extra in [{'mode': 'user'}, {'env': {'DELTA_TOKEN': 'x'}}, {'timeout_seconds': 121}]:
        with pytest.raises(ValidationError):
            RunCommandPayload(command='true', **extra)


def test_missing_project_does_not_discard_login(tmp_path):
    root = tmp_path / 'project'
    root.mkdir()
    value = settings(terminal_mode='workspace', terminal_roots=[str(root)])
    value.terminal_grant = value.terminal_identity()
    save_settings(value, tmp_path)
    root.rmdir()
    assert load_settings(tmp_path).username == 'admin'


def test_root_replacement_does_not_expand_grant(terminal):
    runner, root = terminal
    root.rmdir()
    root.symlink_to(root.parent, target_is_directory=True)
    with pytest.raises((OSError, ExecutionDenied)):
        run(terminal, 'ls')
    replacement_runner = LinuxTerminal('workspace', [str(root)])
    with pytest.raises((OSError, ExecutionDenied)):
        run((replacement_runner, root), 'ls')


def test_user_mode_has_no_privilege_elevation_and_does_not_inherit_keys(terminal, monkeypatch):
    monkeypatch.setenv('OPENROUTER_API_KEY', 'not-inherited-key')
    result = LinuxTerminal('user').execute(RunCommandPayload(
        command='grep NoNewPrivs /proc/self/status; printf "%s" "$OPENROUTER_API_KEY"'))
    assert result['exit_code'] == 0 and 'NoNewPrivs:\t1' in result['stdout']
    assert 'not-inherited-key' not in result['stdout']
