import json
import logging
import os
import shutil
import subprocess
import time
from contextlib import contextmanager
from pathlib import Path
from threading import Event, Lock, Thread
from typing import Callable, Iterator

from desktop_tunnel import TunnelStatus


LOGGER = logging.getLogger(__name__)
STARTUP_WAIT = 15
CHECK_INTERVAL = 30.0
RETRY_INTERVAL = 5.0
FUNNEL_PORT = 443
CREATE_NO_WINDOW = getattr(subprocess, 'CREATE_NO_WINDOW', 0)


def find_tailscale() -> Path | None:
    candidates: list[Path] = []
    if found := shutil.which('tailscale.exe'):
        candidates.append(Path(found))
    program_files = os.environ.get('ProgramFiles', 'C:/Program Files')
    candidates.append(Path(program_files) / 'Tailscale' / 'tailscale.exe')
    for candidate in candidates:
        if candidate.is_file():
            return candidate
    return None


def _run(executable: Path, *args: str, timeout: float = 20) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [str(executable), *args], capture_output=True, text=True, encoding='utf-8', errors='replace',
        timeout=timeout, creationflags=CREATE_NO_WINDOW,
    )


def _load_json(executable: Path, *args: str) -> dict | None:
    try:
        result = _run(executable, *args)
    except (OSError, subprocess.SubprocessError):
        return None
    if result.returncode != 0:
        return None
    try:
        data = json.loads(result.stdout or '{}')
    except ValueError:
        return None
    return data if isinstance(data, dict) else None


def tailscale_hostname(executable: Path) -> str | None:
    data = _load_json(executable, 'status', '--json')
    if data is None or data.get('BackendState') != 'Running':
        return None
    name = (data.get('Self') or {}).get('DNSName') or ''
    return name.rstrip('.').lower() or None


def funnel_target(executable: Path) -> str | None:
    """Return the current funnel proxy target, or None when nothing is served."""
    data = _load_json(executable, 'funnel', 'status', '--json')
    if not data:
        return None
    targets: list[str] = []
    for entry in (data.get('Web') or {}).values():
        for handler in ((entry or {}).get('Handlers') or {}).values():
            if isinstance(handler, dict) and isinstance(handler.get('Proxy'), str):
                targets.append(handler['Proxy'].rstrip('/'))
    return targets[0] if targets else None


def _funnel_kind(executable: Path, target: str) -> str:
    current = funnel_target(executable)
    if current is None:
        return 'none'
    return 'ours' if current == target else 'other'


@contextmanager
def start_tailscale_funnel(port: int, *, status: TunnelStatus | None = None,
                           on_ready: Callable[[str], None] | None = None,
                           executable: Path | None = None) -> Iterator[str | None]:
    """Expose the local bridge through Tailscale Funnel and keep it configured."""
    target = f'http://127.0.0.1:{port}'
    exe = executable or find_tailscale()
    stopping = Event()
    ready = Event()
    lock = Lock()
    state: dict[str, str | None] = {'origin': None, 'fatal': None}
    enabled_here = False

    def mark_disconnected(message: str) -> None:
        LOGGER.warning('%s Reconnecting Tailscale Funnel in %.1fs.', message, min(CHECK_INTERVAL, RETRY_INTERVAL))
        if status is not None:
            status.mark_disconnected(message)

    def mark_fatal(message: str) -> None:
        LOGGER.error('%s Stopping Tailscale Funnel.', message)
        state['fatal'] = message
        if status is not None:
            status.mark_fatal(message)
        ready.set()

    def supervise() -> None:
        nonlocal enabled_here
        if exe is None:
            mark_fatal('Tailscale CLI was not found. Install Tailscale and sign in.')
            return
        failures = 0
        while not stopping.is_set():
            host = tailscale_hostname(exe)
            if host is None:
                failures += 1
                mark_disconnected('Tailscale is not logged in or not running.')
                if stopping.wait(min(CHECK_INTERVAL, RETRY_INTERVAL) * min(failures, 6)):
                    return
                continue
            origin = f'https://{host}'
            kind = _funnel_kind(exe, target)
            if kind == 'other':
                mark_fatal('Tailscale Funnel already serves another local service.')
                return
            if kind != 'ours':
                try:
                    result = _run(exe, 'funnel', '--bg', '--yes', str(port))
                except (OSError, subprocess.SubprocessError) as error:
                    result = subprocess.CompletedProcess([], 1, '', str(error))
                if result.returncode != 0:
                    failures += 1
                    mark_disconnected(f'Tailscale Funnel could not be enabled: {(result.stderr or "").strip()[:200]}')
                    if stopping.wait(min(CHECK_INTERVAL, RETRY_INTERVAL) * min(failures, 6)):
                        return
                    continue
                enabled_here = True
                if _funnel_kind(exe, target) != 'ours':
                    failures += 1
                    mark_disconnected('Tailscale Funnel did not report the expected target.')
                    if stopping.wait(min(CHECK_INTERVAL, RETRY_INTERVAL) * min(failures, 6)):
                        return
                    continue
            with lock:
                changed = state['origin'] != origin
                state['origin'] = origin
            if changed and on_ready is not None:
                try:
                    on_ready(origin)
                except Exception:
                    LOGGER.exception('Could not handle the Tailscale Funnel URL.')
            if status is not None:
                status.mark_connected()
            LOGGER.info('Tailscale Funnel is ready: %s', origin)
            ready.set()
            failures = 0
            while not stopping.wait(CHECK_INTERVAL):
                if tailscale_hostname(exe) != host or _funnel_kind(exe, target) != 'ours':
                    mark_disconnected('Tailscale Funnel configuration changed.')
                    break

    worker = Thread(target=supervise, name='Tailscale Funnel', daemon=True)
    worker.start()
    try:
        ready.wait(STARTUP_WAIT)
        origin = state['origin'] if state['fatal'] is None else None
        if origin is None:
            LOGGER.warning('Tailscale Funnel is not ready yet; continuing in the background.')
        yield origin
    finally:
        stopping.set()
        worker.join(timeout=5)
        if enabled_here and exe is not None:
            try:
                _run(exe, 'funnel', f'--https={FUNNEL_PORT}', 'off')
            except (OSError, subprocess.SubprocessError):
                pass
