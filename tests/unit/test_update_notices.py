import io
import json
import shlex
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from threading import Event
from types import SimpleNamespace

import pytest

from cortex_claude import hooks, updates
from cortex_claude.reliability.files import read_json, write_json


def cache(home, **fields):
    write_json(home / updates.STATE, {'enabled': True, 'checked_at': time.time(), 'latest': '2.10', **fields})


def test_setup_asks_once_and_requires_consent(tmp_path, monkeypatch):
    def unexpected(*args, **kwargs):
        pytest.fail('unexpected prompt, worker, or network request')

    monkeypatch.setattr('builtins.input', unexpected)
    monkeypatch.setattr('subprocess.Popen', unexpected)
    monkeypatch.setattr(updates, '_latest_release', unexpected)
    updates.configure(tmp_path, None, interactive=False)
    updates.refresh(tmp_path)
    assert updates.session_notice(tmp_path) is None
    assert not list(tmp_path.iterdir())
    monkeypatch.setattr('builtins.input', lambda _: '')
    assert updates.configure(tmp_path, None, interactive=True) is False
    monkeypatch.setattr('builtins.input', unexpected)
    updates.configure(tmp_path, None, interactive=True)
    updates.refresh(tmp_path)
    assert updates.configure(tmp_path, True, interactive=False) is True
    assert updates.configure(tmp_path, False, interactive=False) is False
    assert updates.session_notice(tmp_path) is None


def test_codex_installer_can_toggle_notices_without_claude_setup(tmp_path, monkeypatch, capsys):
    from cortex_claude.reliability.cli import main
    home = tmp_path / 'cortex'
    monkeypatch.setenv('CORTEX_HOME', str(home))
    args = ['install-codex', '--directory', str(tmp_path / 'codex')]
    for flag, expected in [('--update-notices', True), ('--no-update-notices', False)]:
        main([*args, flag])
        assert json.loads(capsys.readouterr().out)['update_notices'] is expected
        assert read_json(home / updates.STATE)['enabled'] is expected


def test_daily_check_uses_public_compatible_stable_releases(tmp_path, monkeypatch):
    calls = []
    files = [
        {'filename': 'cortex_claude-2.9.tar.gz'},
        {'filename': 'cortex_claude-2.10-py3-none-any.whl', 'requires-python': '>=3.11', 'yanked': False},
        {'filename': 'cortex_claude-3.0rc1-py3-none-any.whl'},
        {'filename': 'cortex_claude-4.0.tar.gz', 'yanked': ''},
        {'filename': 'cortex_claude-5.0.tar.gz', 'requires-python': '>=4'},
        {'filename': 'cortex_claude-6.0-cp310-cp310-win32.whl'},
        {'filename': 'other-9.0.tar.gz'},
    ]

    def fetch(request, timeout):
        calls.append(request)
        assert timeout > 0 and request.full_url == 'https://pypi.org/simple/cortex-claude/'
        assert request.get_method() == 'GET' and request.data is None
        assert set(dict(request.header_items())) == {'Accept', 'User-agent'}
        return io.BytesIO(json.dumps({'name': 'cortex-claude', 'files': files}).encode())

    monkeypatch.setattr('urllib.request.urlopen', fetch)
    updates.configure(tmp_path, True, interactive=False)
    updates.refresh(tmp_path)
    updates.refresh(tmp_path)
    assert len(calls) == 1
    assert read_json(tmp_path / updates.STATE)['latest'] == '2.10'


def test_concurrent_refresh_reserves_one_attempt_and_opt_out_wins(tmp_path, monkeypatch):
    fetching, release = Event(), Event()
    calls = []

    def fetch():
        calls.append(1)
        fetching.set()
        assert release.wait(3)
        return '2.10'

    monkeypatch.setattr(updates, '_latest_release', fetch)
    updates.configure(tmp_path, True, interactive=False)
    with ThreadPoolExecutor(2) as pool:
        first = pool.submit(updates.refresh, tmp_path)
        try:
            assert fetching.wait(2)
            pool.submit(updates.refresh, tmp_path).result(timeout=1)
            assert updates.session_notice(tmp_path) is None
            updates.configure(tmp_path, False, interactive=False)
        finally:
            release.set()
        first.result(timeout=2)
    assert calls == [1]
    assert 'latest' not in read_json(tmp_path / updates.STATE)


def test_offline_keeps_cached_release_and_throttles_retries(tmp_path, monkeypatch):
    calls = []

    def offline():
        calls.append(1)
        raise OSError('offline')

    monkeypatch.setattr(updates, '_latest_release', offline)
    cache(tmp_path, checked_at=1)
    updates.refresh(tmp_path)
    updates.refresh(tmp_path)
    assert calls == [1]
    assert read_json(tmp_path / updates.STATE)['latest'] == '2.10'


def test_stale_cache_starts_detached_check_without_network_in_hook(tmp_path, monkeypatch):
    started = []
    monkeypatch.setattr(updates, '_latest_release', lambda: pytest.fail('network in session hook'))
    monkeypatch.setattr('subprocess.Popen', lambda args, **kw: started.append((args, kw)))
    updates.configure(tmp_path, True, interactive=False)
    assert updates.session_notice(tmp_path) is None
    args, options = started[0]
    assert args == [sys.executable, '-m', 'cortex_claude.updates']
    assert options['start_new_session'] and options['env']['CORTEX_HOME'] == str(tmp_path)


def test_installation_commands_select_the_actual_environment(tmp_path, monkeypatch):
    monkeypatch.setattr('importlib.metadata.distribution', lambda _: SimpleNamespace(read_text=lambda _: None))
    python = str(tmp_path / 'my environment' / 'bin' / 'python')
    monkeypatch.setattr(sys, 'prefix', str(tmp_path))
    monkeypatch.setattr(sys, 'executable', python)
    monkeypatch.setattr('importlib.util.find_spec', lambda _: object())
    cmd = updates._upgrade_command()
    assert shlex.split(cmd) == [python, '-m', 'pip', 'install', '--upgrade', 'cortex-claude',
                                '&&', python, '-m', 'cortex_claude', 'setup']
    monkeypatch.setattr('importlib.util.find_spec', lambda _: None)
    assert shlex.split(updates._upgrade_command())[:5] == ['uv', 'pip', 'install', '--python', python]
    (tmp_path / 'uv-receipt.toml').touch()
    assert updates._upgrade_command() == 'uv tool upgrade cortex-claude && cortex-claude setup'
    monkeypatch.setattr('importlib.metadata.distribution', lambda _: SimpleNamespace(
        read_text=lambda _: '{"dir_info":{"editable":true}}'))
    assert updates._upgrade_command() is None


def test_concurrent_clients_announce_one_time_per_new_release(tmp_path, monkeypatch):
    monkeypatch.setattr(updates, '_upgrade_command', lambda: 'example upgrade')
    cache(tmp_path)
    with ThreadPoolExecutor(4) as pool:
        notices = list(pool.map(updates.session_notice, [tmp_path] * 4))
    assert len([text for text in notices if text]) == 1
    assert 'example upgrade' in next(text for text in notices if text)
    cache(tmp_path, latest='2.9', announced='2.10')  # PyPI withdrew the newest release.
    assert updates.session_notice(tmp_path) is None
    for version in ('0.0.1', updates.__version__, '2.11rc1', 'invalid'):
        cache(tmp_path, latest=version)
        assert updates.session_notice(tmp_path) is None
    cache(tmp_path, latest='2.11', announced='2.10')
    assert '2.11' in updates.session_notice(tmp_path)


@pytest.mark.parametrize('client', ['claude', 'codex'])
def test_session_start_preserves_recovery_and_emits_human_notice(tmp_path, monkeypatch, client):
    monkeypatch.setattr(hooks, '_start_daemon', lambda *_: None)
    monkeypatch.setattr(updates, '_upgrade_command', lambda: 'example upgrade')
    monkeypatch.setattr('cortex_claude.reliability.queue.drain', lambda *a, **kw: None)
    monkeypatch.setattr('cortex_claude.reliability.checkpoints.startup_context',
                        lambda *a: {'hookSpecificOutput': {'hookEventName': 'SessionStart', 'additionalContext': 'saved'}})
    cache(tmp_path)
    payload = {'cwd': str(tmp_path), 'session_id': 's'}
    for extra in ({'source': 'compact'}, {'agent_id': 'child'}):
        result, _ = hooks.handle_hook(tmp_path, 'SessionStart', {**payload, **extra}, client, 100)
        assert 'example upgrade' not in result.get('systemMessage', '')
    result, diagnostic = hooks.handle_hook(tmp_path, 'SessionStart', payload, client, 100)
    assert diagnostic is None and result['hookSpecificOutput']['additionalContext'] == 'saved'
    assert 'pendente' in result['systemMessage'] and 'example upgrade' in result['systemMessage']
    result, _ = hooks.handle_hook(tmp_path, 'SessionStart', payload, client, 100)
    assert 'example upgrade' not in result.get('systemMessage', '')
