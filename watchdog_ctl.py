"""Control plane for the Gemini Web Windows MCP watchdog.

Usage:
    python watchdog_ctl.py start     # background watchdog (idempotent)
    python watchdog_ctl.py stop      # stop watchdog only, bridge keeps running
    python watchdog_ctl.py status    # human readable state
    python watchdog_ctl.py json      # machine readable state
    python watchdog_ctl.py pause     # keep watchdog alive but stop restarting
    python watchdog_ctl.py resume    # re-enable restarts
    python watchdog_ctl.py stop-all  # stop watchdog, then the bridge
    python watchdog_ctl.py logs      # tail watchdog.log
"""

import json
import subprocess
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import watchdog as wd  # noqa: E402

PYTHON = wd.SERVICE_PYTHON if wd.SERVICE_PYTHON.is_file() else Path(sys.executable)
CTL = Path(__file__).resolve()


def emit(message: str = '') -> None:
    """Write to stdout when there is one.

    Launched through ``pythonw.exe`` (windowless), ``sys.stdout`` is ``None``
    and a bare ``print`` would raise before the command could finish.
    """
    if sys.stdout is None:
        return
    try:
        print(message, flush=True)
    except (OSError, ValueError):
        pass


def read_pid() -> int:
    try:
        return int(wd.PID_FILE.read_text(encoding='ascii').strip())
    except (OSError, ValueError):
        return 0


def start_detached(port: int, interval: float) -> int:
    # pythonw is a GUI-subsystem binary: Windows gives it no console window at
    # all, which is stronger than DETACHED_PROCESS alone (no flashing host).
    windowless = wd.SERVICE_PYTHONW if wd.SERVICE_PYTHONW.is_file() else PYTHON
    argv = [str(windowless), '-B', str(CTL), '_run', '--port', str(port), '--interval', str(interval)]
    subprocess.Popen(argv, cwd=str(wd.INSTALL), stdin=subprocess.DEVNULL,
                     stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                     creationflags=subprocess.CREATE_NEW_PROCESS_GROUP | subprocess.CREATE_NO_WINDOW
                     | subprocess.DETACHED_PROCESS)
    return 0


def snapshot(port: int) -> dict:
    pid = read_pid()
    running = bool(pid) and wd.alive(pid)
    owner = wd.port_owner(port)
    recorded = 0
    try:
        recorded = int(json.loads(wd.CHILD_FILE.read_text(encoding='utf-8'))['pid'])
    except (OSError, ValueError, KeyError, TypeError):
        pass
    supervised = bool(recorded) and wd.alive(recorded) and wd.is_service_python(recorded)
    return {
        'watchdog': {'pid': pid or None, 'running': running},
        'bridge': {'port': port, 'listening': owner is not None, 'pid': owner,
                   'health': wd.probe(port, 5.0), 'lock_held': wd.lock_is_held(),
                   'supervised': supervised, 'root': recorded or None},
        'paused': wd.PAUSE_FILE.exists(),
        'python': str(PYTHON),
        'log': str(wd.LOG_FILE),
    }


def main(argv: list[str]) -> int:
    port, interval = 18768, 3.0
    if '--port' in argv:
        port = int(argv[argv.index('--port') + 1])
    command = argv[0] if argv else 'status'

    if command == '_run':
        if '--interval' in argv:
            interval = float(argv[argv.index('--interval') + 1])
        return wd.run_windowless(port, interval)

    if command == 'start':
        if read_pid() and wd.alive(read_pid()):
            emit(f'watchdog already running (pid {read_pid()})')
            return 0
        wd.PID_FILE.unlink(missing_ok=True)
        start_detached(port, interval)
        if '--no-wait' in argv:
            # Used by the logon scheduled task: spawn and return at once, so the
            # task instance does not linger for the health warm-up below.
            return 0
        for _ in range(50):
            time.sleep(0.2)
            pid = read_pid()
            if pid and wd.alive(pid):
                emit(f'watchdog started (pid {pid})')
                break
        else:
            emit(f'watchdog did not come up; see {wd.LOG_FILE}')
            return 1
        if not wd.probe(port, 5.0):
            emit('waiting for bridge health...')
            for _ in range(60):
                time.sleep(1)
                if wd.probe(port, 4.0):
                    break
        emit(f"bridge health: {'ready' if wd.probe(port, 4.0) else 'not ready'}")
        return 0

    if command == 'stop':
        pid = read_pid()
        if not pid or not wd.alive(pid):
            emit('watchdog not running')
            wd.PID_FILE.unlink(missing_ok=True)
            return 0
        wd.WATCHDOG_STOP.write_text('', encoding='ascii')
        for _ in range(60):
            time.sleep(0.25)
            if not wd.alive(pid):
                emit(f'watchdog stopped (pid {pid})')
                wd.WATCHDOG_STOP.unlink(missing_ok=True)
                return 0
        subprocess.run(['taskkill', '/F', '/PID', str(pid), '/T'], capture_output=True)
        wd.WATCHDOG_STOP.unlink(missing_ok=True)
        emit(f'watchdog force-stopped (pid {pid})')
        return 0

    if command == 'stop-all':
        main(['stop', '--port', str(port)])
        owner = wd.port_owner(port)
        recorded = 0
        try:
            recorded = int(json.loads(wd.CHILD_FILE.read_text(encoding='utf-8'))['pid'])
        except (OSError, ValueError, KeyError, TypeError):
            pass
        if recorded and not (wd.alive(recorded) and wd.is_service_python(recorded)):
            recorded = 0
        targets = [pid for pid in dict.fromkeys((recorded, owner)) if pid and wd.alive(pid)]
        if not targets:
            wd.CHILD_FILE.unlink(missing_ok=True)
            emit('bridge already stopped')
            return 0
        wd.STOP_FILE.write_text('', encoding='ascii')
        for _ in range(60):
            time.sleep(0.25)
            if not any(wd.alive(pid) for pid in targets):
                emit(f'bridge stopped (pid {owner or targets[0]})')
                wd.STOP_FILE.unlink(missing_ok=True)
                wd.CHILD_FILE.unlink(missing_ok=True)
                return 0
        for pid in targets:
            if wd.alive(pid):
                subprocess.run(['taskkill', '/F', '/PID', str(pid), '/T'], capture_output=True)
        wd.STOP_FILE.unlink(missing_ok=True)
        wd.CHILD_FILE.unlink(missing_ok=True)
        emit(f'bridge force-stopped (pid {owner or targets[0]})')
        return 0

    if command in {'pause', 'resume'}:
        if command == 'pause':
            wd.PAUSE_FILE.write_text('', encoding='ascii')
            emit('watchdog paused: restarts disabled')
        else:
            wd.PAUSE_FILE.unlink(missing_ok=True)
            emit('watchdog resumed: restarts enabled')
        return 0

    if command == 'logs':
        lines = int(argv[1]) if len(argv) > 1 and argv[1].isdigit() else 40
        text = wd.LOG_FILE.read_text(encoding='utf-8', errors='replace').splitlines()
        emit('\n'.join(text[-lines:]))
        return 0

    if command in {'status', 'json'}:
        data = snapshot(port)
        if command == 'json':
            emit(json.dumps(data, indent=2, ensure_ascii=False))
        else:
            w = data['watchdog']
            b = data['bridge']
            emit(f"watchdog : {'running' if w['running'] else 'stopped'} (pid {w['pid']})")
            emit(f"paused   : {data['paused']}")
            emit(f"bridge   : {'listening' if b['listening'] else 'down'} "
                 f"(pid {b['pid']}, health {'ready' if b['health'] else 'fail'}, "
                 f"lock {'held' if b['lock_held'] else 'free'})")
            emit(f"supervised: {'yes' if b['supervised'] else 'no - adopted/foreign instance'}")
            emit(f"python   : {data['python']}")
            emit(f"log      : {data['log']}")
        return 0

    emit(f'unknown command: {command}')
    emit(__doc__)
    return 64


if __name__ == '__main__':
    sys.exit(main(sys.argv[1:]))
