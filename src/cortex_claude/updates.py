"""Opt-in release checks. Session hooks only read the cache and start local work."""
from __future__ import annotations

import json
import os
import shlex
import sys
import time
from pathlib import Path

from cortex_claude import __version__
from cortex_claude.reliability.files import lock, read_json, write_json

STATE = 'update-notices.json'
LOCK = 'update-notices.lock'
INTERVAL = 24 * 60 * 60
INDEX = 'https://pypi.org/simple/cortex-claude/'


def _state(home: Path) -> dict:
    try:
        return read_json(home / STATE)
    except (OSError, ValueError):
        return {}


def configure(home: Path, enabled: bool | None, *, interactive: bool) -> bool | None:
    if enabled is None:
        if not interactive or isinstance(_state(home).get('enabled'), bool):
            return
        try:
            answer = input('  Notify me about Cortex updates (check PyPI daily)? [y/N] ')
        except EOFError:
            return
        enabled = answer.strip().casefold() in {'y', 'yes', 's', 'sim'}
    with lock(home / LOCK):
        current = _state(home)
        current['enabled'] = enabled
        write_json(home / STATE, current)
    return enabled


def _due(state: dict, now: float) -> bool:
    checked = state.get('checked_at')
    return state.get('enabled') is True and (
        not isinstance(checked, (float, int)) or not 0 <= now - checked < INTERVAL
    )


def _latest_release() -> str | None:
    from urllib.request import Request, urlopen
    from packaging.specifiers import SpecifierSet
    from packaging.tags import sys_tags
    from packaging.utils import parse_sdist_filename, parse_wheel_filename

    request = Request(INDEX, headers={'Accept': 'application/vnd.pypi.simple.v1+json',
                                      'User-Agent': 'cortex-claude-update-check'})
    with urlopen(request, timeout=4) as response:
        raw = response.read(1024 * 1024 + 1)
    if len(raw) > 1024 * 1024:
        raise ValueError('Package index response too large')
    index = json.loads(raw)
    if not isinstance(index, dict) or index.get('name') != 'cortex-claude' or not isinstance(index.get('files'), list):
        raise ValueError('Invalid package index')
    compatible_tags = set(sys_tags())
    python = '.'.join(map(str, sys.version_info[:3]))
    versions = []
    for file in index['files']:
        if not isinstance(file, dict) or file.get('yanked', False) is not False:
            continue
        filename = file.get('filename')
        if not isinstance(filename, str):
            continue
        try:
            if python not in SpecifierSet(file.get('requires-python') or ''):
                continue
            if filename.endswith('.whl'):
                name, version, _, tags = parse_wheel_filename(filename)
                if compatible_tags.isdisjoint(tags):
                    continue
            else:
                name, version = parse_sdist_filename(filename)
        except (TypeError, ValueError):
            continue
        if name == 'cortex-claude' and not version.is_prerelease:
            versions.append(version)
    return str(max(versions)) if versions else None


def refresh(home: Path) -> None:
    """Reserve the daily attempt before I/O; never hold the hook lock over the network."""
    now = time.time()
    if not _due(_state(home), now):
        return
    from http.client import HTTPException
    try:
        with lock(home / LOCK):
            current = _state(home)
            if not _due(current, now):
                return
            current['checked_at'] = now
            write_json(home / STATE, current)
        latest = _latest_release()
        with lock(home / LOCK):
            current = _state(home)
            if current.get('enabled') is True and current.get('checked_at') == now:
                current['latest'] = latest
                write_json(home / STATE, current)
    except (HTTPException, OSError, ValueError):
        return


def _upgrade_command() -> str | None:
    from importlib.metadata import distribution
    from importlib.util import find_spec

    source = json.loads(distribution('cortex-claude').read_text('direct_url.json') or '{}')
    if isinstance(source, dict) and isinstance(source.get('dir_info'), dict) and source['dir_info'].get('editable'):
        return None
    if (Path(sys.prefix) / 'uv-receipt.toml').is_file():
        return 'uv tool upgrade cortex-claude && cortex-claude setup'
    python = shlex.quote(sys.executable)
    installer = f'{python} -m pip install' if find_spec('pip') else f'uv pip install --python {python}'
    return f'{installer} --upgrade cortex-claude && {python} -m cortex_claude setup'


def session_notice(home: Path) -> str | None:
    current = _state(home)
    if current.get('enabled') is not True:
        return None
    try:
        if _due(current, time.time()):
            # Also works with an older resident daemon after the first upgrade.
            import subprocess
            try:
                subprocess.Popen([sys.executable, '-m', 'cortex_claude.updates'],
                                 env={**os.environ, 'CORTEX_HOME': str(home.absolute())},
                                 stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                 stderr=subprocess.DEVNULL, start_new_session=True)
            except OSError:
                pass  # A cached notice is still available if a worker cannot start.
        if not current.get('latest') or current['latest'] in (__version__, current.get('announced')):
            return None
        from packaging.version import Version
        with lock(home / LOCK):
            current = _state(home)
            latest = current.get('latest')
            if (current.get('enabled') is not True or not isinstance(latest, str)
                    or latest == current.get('announced')):
                return None
            version = Version(latest)
            if version.is_prerelease or version <= Version(__version__):
                return None
            announced = current.get('announced')
            if isinstance(announced, str) and version <= Version(announced):
                return None
            command = _upgrade_command()
            if not command:
                return None
            current['announced'] = latest
            write_json(home / STATE, current)
        return f'Cortex {version} disponível. Para atualizar a versão {__version__}, rode no terminal\n{command}'
    except (ImportError, OSError, ValueError):
        return None


if __name__ == '__main__':
    refresh(Path(os.environ.get('CORTEX_HOME', '~/.cortex-claude')).expanduser())
