"""Watchdog for the local Gemini Web Windows MCP bridge.

The bridge is a single-instance local service on 127.0.0.1:18768 with three
useful built-in properties this watchdog relies on:

* ``GET /healthz`` answers 200 without the connection key, so liveness can be
  probed without touching the access key.
* ``.local/desktop.lock`` is an exclusive ``msvcrt`` lock held for the process
  lifetime, so it tells a real owner apart from a stale lock file.
* ``.local/stop-desktop.request`` asks the running instance to exit cleanly.

Restart tiers escalate only when needed: signal, then graceful stop file, then
termination of the exact process tree that serves the port, then a hard kill.
Nothing outside the recorded process tree is ever touched.
"""

import argparse
import ctypes
import json
import os
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime
from pathlib import Path

INSTALL = Path(__file__).resolve().parent
STATE = INSTALL / '.local'
WORKSPACE = INSTALL / 'workspace'
SERVICE_PYTHON = INSTALL / '.runtime' / 'service-venv' / 'Scripts' / 'python.exe'
# Windowless twin of python.exe: a GUI-subsystem binary, so Windows allocates no
# console for it. Used for every long-lived process the watchdog owns.
SERVICE_PYTHONW = INSTALL / '.runtime' / 'service-venv' / 'Scripts' / 'pythonw.exe'
STOP_FILE = STATE / 'stop-desktop.request'
WATCHDOG_STOP = STATE / 'watchdog.stop'
LOCK_FILE = STATE / 'desktop.lock'
LOG_FILE = STATE / 'watchdog.log'
EVENT_FILE = STATE / 'watchdog-events.jsonl'
PAUSE_FILE = STATE / 'watchdog.pause'
PID_FILE = STATE / 'watchdog.pid'
CHILD_FILE = STATE / 'watchdog-child.json'
BRIDGE_LOG = STATE / 'bridge-console.log'


def now() -> str:
    return datetime.now().astimezone().isoformat(timespec='seconds')


class Log:
    """Append-only log that also mirrors to stderr for foreground runs."""

    def __init__(self, path: Path, echo: bool) -> None:
        self.path = path
        self.echo = echo

    def __call__(self, level: str, message: str) -> None:
        line = f'{now()} {level} {message}'
        try:
            with self.path.open('a', encoding='utf-8') as stream:
                stream.write(line + '\n')
        except OSError:
            pass
        if self.echo and sys.stderr is not None:
            try:
                print(line, file=sys.stderr, flush=True)
            except (OSError, ValueError):
                # A windowless interpreter can have an unusable stderr; the
                # file log above is the source of truth.
                self.echo = False


class Events:
    """Structured audit trail: one JSON object per line, capped in size."""

    def __init__(self, path: Path, limit: int = 2000) -> None:
        self.path = path
        self.limit = limit

    def add(self, kind: str, **fields) -> None:
        record = {'at': now(), 'event': kind, **fields}
        try:
            lines = []
            if self.path.exists():
                lines = self.path.read_text(encoding='utf-8').splitlines()[-self.limit:]
            lines.append(json.dumps(record, ensure_ascii=False))
            self.path.write_text('\n'.join(lines) + '\n', encoding='utf-8')
        except OSError:
            pass


def probe(port: int, timeout: float) -> bool:
    """True when the bridge answers its own unauthenticated health endpoint."""
    try:
        with urllib.request.urlopen(f'http://127.0.0.1:{port}/healthz', timeout=timeout) as response:
            return response.status == 200 and b'ready' in response.read(64)
    except (urllib.error.URLError, OSError, ValueError):
        return False


def port_owner(port: int) -> int | None:
    """PID listening on the loopback port, from the Winsock TCP table.

    ``psutil`` is not a dependency of this distribution, so the owner comes
    from ``GetExtendedTcpTable``; argtypes are declared explicitly because the
    pointer arguments are truncated to 32 bits otherwise.
    """
    import struct
    import ctypes.wintypes as wt

    iphlpapi = ctypes.WinDLL('iphlpapi')
    iphlpapi.GetExtendedTcpTable.argtypes = [
        ctypes.c_void_p, ctypes.POINTER(wt.DWORD), wt.BOOL,
        wt.ULONG, ctypes.c_ulong, ctypes.c_ulong]
    iphlpapi.GetExtendedTcpTable.restype = ctypes.c_ulong

    AF_INET, TCP_TABLE_OWNER_PID_LISTENER = 2, 3
    size = wt.DWORD(0)
    if iphlpapi.GetExtendedTcpTable(None, ctypes.byref(size), False, AF_INET,
                                    TCP_TABLE_OWNER_PID_LISTENER, 0) != 122:  # ERROR_INSUFFICIENT_BUFFER
        return None
    buffer = ctypes.create_string_buffer(size.value)
    if iphlpapi.GetExtendedTcpTable(buffer, ctypes.byref(size), False, AF_INET,
                                    TCP_TABLE_OWNER_PID_LISTENER, 0) != 0:
        return None
    raw = buffer.raw[:size.value]
    if len(raw) < 4:
        return None
    entries = struct.unpack_from('<I', raw, 0)[0]
    for index in range(entries):
        offset = 4 + index * 24          # MIB_TCPROW_OWNER_PID: six DWORDs
        if offset + 24 > len(raw):
            break
        _state, _local, local_port, _remote, _remote_port, pid = struct.unpack_from('<IIIIII', raw, offset)
        if socket.ntohs(local_port & 0xFFFF) == port:
            return pid or None
    return None


def lock_is_held() -> bool:
    """True when a live process holds the desktop single-instance lock."""
    import msvcrt

    try:
        handle = LOCK_FILE.open('a+b')
    except OSError:
        return False
    try:
        handle.seek(0)
        try:
            msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
        except OSError:
            return True
        handle.seek(0)
        msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
        return False
    finally:
        handle.close()


def alive(pid: int) -> bool:
    if pid <= 0:
        return False
    kernel32 = ctypes.windll.kernel32
    handle = kernel32.OpenProcess(0x1000, False, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
    if not handle:
        return False
    try:
        code = ctypes.c_ulong()
        if not kernel32.GetExitCodeProcess(handle, ctypes.byref(code)):
            return False
        return code.value == 259  # STILL_ACTIVE
    finally:
        kernel32.CloseHandle(handle)


def children_of(pid: int) -> list[int]:
    """Direct child PIDs from the Toolhelp snapshot."""
    import ctypes.wintypes as wt

    class PROCESSENTRY32W(ctypes.Structure):
        _fields_ = [('dwSize', wt.DWORD), ('cntUsage', wt.DWORD), ('th32ProcessID', wt.DWORD),
                    ('th32DefaultHeapID', ctypes.POINTER(ctypes.c_ulong)), ('th32ModuleID', wt.DWORD),
                    ('cntThreads', wt.DWORD), ('th32ParentProcessID', wt.DWORD),
                    ('pcPriClassBase', ctypes.c_long), ('dwFlags', wt.DWORD),
                    ('szExeFile', wt.WCHAR * 260)]

    kernel32 = ctypes.windll.kernel32
    snapshot = kernel32.CreateToolhelp32Snapshot(2, 0)  # TH32CS_SNAPPROCESS
    if snapshot == -1:
        return []
    try:
        entry = PROCESSENTRY32W()
        entry.dwSize = ctypes.sizeof(PROCESSENTRY32W)
        found = []
        if kernel32.Process32FirstW(snapshot, ctypes.byref(entry)):
            while True:
                if entry.th32ParentProcessID == pid:
                    found.append(int(entry.th32ProcessID))
                if not kernel32.Process32NextW(snapshot, ctypes.byref(entry)):
                    break
        return found
    finally:
        kernel32.CloseHandle(snapshot)


def parent_of(pid: int) -> int:
    """Parent PID of a process, or 0 when it is gone."""
    import ctypes.wintypes as wt

    class PROCESSENTRY32W(ctypes.Structure):
        _fields_ = [('dwSize', wt.DWORD), ('cntUsage', wt.DWORD), ('th32ProcessID', wt.DWORD),
                    ('th32DefaultHeapID', ctypes.POINTER(ctypes.c_ulong)), ('th32ModuleID', wt.DWORD),
                    ('cntThreads', wt.DWORD), ('th32ParentProcessID', wt.DWORD),
                    ('pcPriClassBase', ctypes.c_long), ('dwFlags', wt.DWORD),
                    ('szExeFile', wt.WCHAR * 260)]

    kernel32 = ctypes.windll.kernel32
    snapshot = kernel32.CreateToolhelp32Snapshot(2, 0)
    if snapshot == -1:
        return 0
    try:
        entry = PROCESSENTRY32W()
        entry.dwSize = ctypes.sizeof(PROCESSENTRY32W)
        if kernel32.Process32FirstW(snapshot, ctypes.byref(entry)):
            while True:
                if entry.th32ProcessID == pid:
                    return int(entry.th32ParentProcessID)
                if not kernel32.Process32NextW(snapshot, ctypes.byref(entry)):
                    break
        return 0
    finally:
        kernel32.CloseHandle(snapshot)


def image_path(pid: int) -> str:
    """Full executable path of a process; empty when it cannot be queried."""
    import ctypes.wintypes as wt

    kernel32 = ctypes.WinDLL('kernel32', use_last_error=True)
    kernel32.OpenProcess.argtypes = [wt.DWORD, wt.BOOL, wt.DWORD]
    kernel32.OpenProcess.restype = wt.HANDLE
    kernel32.CloseHandle.argtypes = [wt.HANDLE]
    kernel32.QueryFullProcessImageNameW.argtypes = [
        wt.HANDLE, wt.DWORD, wt.LPWSTR, ctypes.POINTER(wt.DWORD)]
    kernel32.QueryFullProcessImageNameW.restype = wt.BOOL

    handle = kernel32.OpenProcess(0x1000, False, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
    if not handle:
        return ''
    try:
        size = wt.DWORD(32768)
        buffer = ctypes.create_unicode_buffer(size.value)
        if not kernel32.QueryFullProcessImageNameW(handle, 0, buffer, ctypes.byref(size)):
            return ''
        return buffer.value
    finally:
        kernel32.CloseHandle(handle)


def descendants(pid: int) -> list[int]:
    tree, queue = [], [pid]
    while queue:
        current = queue.pop()
        for child in children_of(current):
            tree.append(child)
            queue.append(child)
    return tree


def is_service_python(pid: int) -> bool:
    """True when the PID runs either the venv launcher or its base CPython.

    A venv ``python.exe`` is a launcher stub: after start-up the process image
    reports the base interpreter, so both paths must be accepted. The base path
    is read from the venv's own ``pyvenv.cfg`` rather than guessed.
    """
    actual = image_path(pid).lower()
    if not actual:
        return False
    candidates = {
        str(SERVICE_PYTHON).lower(),
        str(SERVICE_PYTHONW).lower(),
        str(Path(sys.executable)).lower(),
    }
    try:
        config = SERVICE_PYTHON.parent.parent / 'pyvenv.cfg'
        for line in config.read_text(encoding='utf-8').splitlines():
            if line.strip().startswith('home') and '=' in line:
                base = line.split('=', 1)[1].strip()
                candidates.add(str(Path(base) / 'python.exe').lower())
                candidates.add(str(Path(base) / 'pythonw.exe').lower())
    except OSError:
        pass
    return actual in candidates


class Watchdog:
    def __init__(self, args) -> None:
        self.args = args
        self.log = Log(LOG_FILE, echo=args.foreground)
        self.events = Events(EVENT_FILE)
        self.child: subprocess.Popen | None = None
        self.recorded_root: int | None = None
        self._recorded_child_pid: int | None = None
        self.child_started: float = 0.0
        self.failures = 0
        self.restarts: list[float] = []
        self.backoff_until = 0.0
        self.last_state: bool | None = None

    # --- lifecycle -------------------------------------------------------
    def write_pid(self) -> None:
        PID_FILE.write_text(str(os.getpid()), encoding='ascii')

    def adopt_recorded_child(self) -> None:
        """Re-attach to a bridge spawned before an earlier watchdog restart.

        PIDs cannot be trusted across restarts on their own, so the recorded
        root is accepted only while the PID is alive and still points at the
        interpreter this watchdog launches.
        """
        try:
            data = json.loads(CHILD_FILE.read_text(encoding='utf-8'))
            pid = int(data['pid'])
        except (OSError, ValueError, KeyError, TypeError):
            return
        if alive(pid) and self.is_our_python(pid):
            self.recorded_root = pid
            self.log('INFO', f'adopted recorded bridge root pid {pid}')

    def interpreter(self) -> Path:
        return SERVICE_PYTHON if SERVICE_PYTHON.is_file() else Path(sys.executable)

    def is_our_python(self, pid: int) -> bool:
        return is_service_python(pid)

    def root_of(self, owner: int | None) -> int | None:
        """The topmost bridge process responsible for the listener.

        The bridge re-executes itself, so the listener is usually a grandchild.
        Walking up stops at the watchdog's own PID (direct child) or at the
        recorded root, which keeps unrelated processes out of the kill set.
        """
        if owner is None:
            return None
        current, guard = owner, 0
        while guard < 8:
            parent = parent_of(current)
            if parent in (0, 4) or parent == os.getpid():
                return current
            if self.recorded_root and parent == self.recorded_root:
                return parent
            if parent == self.live_child_pid():
                return parent
            current = parent
            guard += 1
        return owner

    def stop_requested(self) -> bool:
        return WATCHDOG_STOP.exists()

    def paused(self) -> bool:
        return PAUSE_FILE.exists()

    def live_child_pid(self) -> int | None:
        """PID of the spawned bridge root, only while it is actually alive.

        ``Popen.poll()`` is the authoritative check: a killed child leaves the
        object behind, and reporting that stale PID confuses the restart log.
        """
        if self.child is None:
            return None
        if self.child.poll() is not None:
            self.child = None
            self._recorded_child_pid = None
            CHILD_FILE.unlink(missing_ok=True)
            return None
        return self.child.pid


    def record_child(self, *, force: bool = False) -> None:
        pid = self.live_child_pid()
        if pid is None:
            return
        if not force and self._recorded_child_pid == pid and CHILD_FILE.exists():
            return
        CHILD_FILE.write_text(json.dumps({'pid': pid, 'started': now()}), encoding='utf-8')
        self._recorded_child_pid = pid

    # --- launch ----------------------------------------------------------
    def launcher(self) -> list[str]:
        # pythonw keeps the child off any console; the bridge writes its own
        # log file, so it loses nothing by not owning stdout.
        python = SERVICE_PYTHONW if SERVICE_PYTHONW.is_file() else (
            SERVICE_PYTHON if SERVICE_PYTHON.is_file() else Path(sys.executable))
        return [str(python), '-B', str(INSTALL / 'bridge.py'), str(WORKSPACE),
                '--port', str(self.args.port), '--stop-file', str(STOP_FILE)]

    def start_child(self) -> bool:
        if not lock_is_held():
            STOP_FILE.unlink(missing_ok=True)
        argv = self.launcher()
        environment = dict(os.environ, PYTHONUTF8='1', FASTMCP_NO_BANNER='1', PYTHONUNBUFFERED='1')
        self.log('INFO', f'starting bridge: {argv[0]}')
        try:
            with BRIDGE_LOG.open('a', encoding='utf-8', buffering=1) as handle:
                self.child = subprocess.Popen(
                    argv,
                    cwd=str(INSTALL),
                    env=environment,
                    stdout=handle,
                    stderr=subprocess.STDOUT,
                    stdin=subprocess.DEVNULL,
                    creationflags=subprocess.CREATE_NEW_PROCESS_GROUP | subprocess.CREATE_NO_WINDOW,
                )
        except OSError as error:
            self.log('ERROR', f'launch failed: {error}')
            self.events.add('launch-failed', error=str(error))
            return False
        self.child_started = time.time()
        self.recorded_root = self.child.pid
        self.record_child(force=True)
        self.log('INFO', f'bridge pid {self.child.pid}')
        self.events.add('started', pid=self.child.pid)
        return True

    # --- stop ------------------------------------------------------------
    def wait_gone(self, pid: int, seconds: float) -> bool:
        deadline = time.time() + seconds
        while time.time() < deadline:
            if not alive(pid):
                return True
            time.sleep(0.2)
        return not alive(pid)

    def reap(self, owner: int | None) -> None:
        """Stop whatever serves the port, escalating only as far as needed.

        The bridge may re-exec itself, so the listener is often a child of the
        process the watchdog spawned. Killing only the listener would leave an
        orphan parent that races for the port on the next start; therefore the
        listener's ancestry is walked up to (and including) any PID the
        watchdog itself spawned.
        """
        pids: list[int] = []
        root = self.root_of(owner)
        if root:
            pids.append(root)
        live = self.live_child_pid()
        if live and live not in pids:
            pids.append(live)
        if owner and owner not in pids and not root:
            pids.append(owner)

        for pid in pids:
            if not alive(pid):
                continue
            tree = [pid] + descendants(pid)
            if lock_is_held():
                STOP_FILE.write_text('', encoding='ascii')
                if self.wait_gone(pid, self.args.grace):
                    self.log('INFO', f'pid {pid} exited after stop request')
                    continue
            self.log('WARN', f'pid {pid} ignored stop request; terminating tree {tree}')
            subprocess.run(['taskkill', '/F', '/PID', str(pid), '/T'],
                           capture_output=True, creationflags=subprocess.CREATE_NO_WINDOW)
            self.wait_gone(pid, 8.0)
            if alive(pid):
                for target in reversed(tree):
                    if alive(target):
                        subprocess.run(['taskkill', '/F', '/PID', str(target)],
                                       capture_output=True,
                                       creationflags=subprocess.CREATE_NO_WINDOW)
                self.wait_gone(pid, 4.0)
            if alive(pid):
                self.log('ERROR', f'pid {pid} survived termination')
        STOP_FILE.unlink(missing_ok=True)
        CHILD_FILE.unlink(missing_ok=True)
        self._recorded_child_pid = None

    # --- supervision -----------------------------------------------------
    def crash_loop_guard(self) -> bool:
        window = 300.0
        now_ts = time.time()
        self.restarts = [stamp for stamp in self.restarts if now_ts - stamp < window]
        if len(self.restarts) < self.args.max_restarts:
            return True
        if self.backoff_until <= now_ts:
            self.backoff_until = now_ts + self.args.backoff
            self.log('ERROR', f'{len(self.restarts)} restarts within {int(window)}s; '
                              f'cooling down {int(self.args.backoff)}s')
            self.events.add('cooldown', restarts=len(self.restarts))
        return False

    def supervise_once(self) -> None:
        healthy = probe(self.args.port, self.args.timeout)
        if healthy != self.last_state:
            self.last_state = healthy
            self.events.add('healthy' if healthy else 'unhealthy')

        if healthy:
            self.failures = 0
            self.backoff_until = 0.0
            self.record_child()
            return

        # A freshly spawned bridge needs several seconds to bind and answer.
        # During that window only the spawned root's own death is a failure;
        # a slow start must not be restarted on top of itself.
        live = self.live_child_pid()
        now_ts = time.time()
        if live is not None and now_ts - self.child_started < self.args.startup:
            return

        if self.paused():
            if self.failures == 0:
                self.log('INFO', 'paused by watchdog.pause; not restarting')
            return

        if self.backoff_until > 0.0:
            if now_ts < self.backoff_until:
                return
            self.backoff_until = 0.0
            self.restarts.clear()

        self.failures += 1
        if self.failures < self.args.failures:
            self.log('WARN', f'health probe failed ({self.failures}/{self.args.failures})')
            return

        owner = port_owner(self.args.port)
        live = self.live_child_pid()
        failures = self.failures
        self.failures = 0
        self.log('WARN', f'bridge unhealthy; port owner={owner} child={live}')
        if owner is not None or live is not None:
            self.reap(owner)
        if not self.crash_loop_guard():
            return
        self.events.add('restart', port_owner=owner, child=live, failures=failures)
        if self.start_child():
            self.restarts.append(time.time())

    def run(self) -> int:
        if PID_FILE.exists():
            try:
                other = int(PID_FILE.read_text(encoding='ascii').strip())
            except (OSError, ValueError):
                other = 0
            if other and other != os.getpid() and alive(other):
                self.log('ERROR', f'watchdog already running as pid {other}')
                return 2
        self.write_pid()
        self.adopt_recorded_child()
        self.log('INFO', f'watchdog pid {os.getpid()} port {self.args.port} '
                         f'interval {self.args.interval}s')
        self.events.add('watchdog-started', pid=os.getpid(), port=self.args.port)
        try:
            while not self.stop_requested():
                if self.paused() and probe(self.args.port, self.args.timeout):
                    time.sleep(self.args.interval)
                    continue
                self.supervise_once()
                time.sleep(self.args.interval)
        except KeyboardInterrupt:
            self.log('INFO', 'interrupted')
        finally:
            self.log('INFO', 'watchdog exiting')
            self.events.add('watchdog-stopped', pid=os.getpid())
            PID_FILE.unlink(missing_ok=True)
        return 0


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description='Watchdog for Gemini Web Windows MCP')
    parser.add_argument('--port', type=int, default=18768)
    parser.add_argument('--interval', type=float, default=3.0, help='seconds between probes')
    parser.add_argument('--timeout', type=float, default=4.0, help='health probe timeout')
    parser.add_argument('--failures', type=int, default=2, help='consecutive failures before restart')
    parser.add_argument('--grace', type=float, default=12.0, help='graceful stop window')
    parser.add_argument('--startup', type=float, default=35.0,
                        help='seconds a new bridge may take before it counts as failed')
    parser.add_argument('--max-restarts', type=int, default=6, help='restarts per 5 minutes')
    parser.add_argument('--backoff', type=float, default=120.0, help='cooldown after crash loop')
    parser.add_argument('--foreground', action='store_true', help='also echo to stderr')
    return parser


def main() -> int:
    argv = build_arg_parser().parse_args()
    return Watchdog(argv).run()


def main_with(port: int | None, interval: float | None) -> int:
    argv = build_arg_parser().parse_args([])
    if port is not None:
        argv.port = port
    if interval is not None:
        argv.interval = interval
    return Watchdog(argv).run()


def run_windowless(port: int, interval: float) -> int:
    """Entry point for ``pythonw``: no console, so stdio is bound to a file.

    Under ``pythonw`` both ``sys.stdout`` and ``sys.stderr`` are ``None``; any
    stray ``print`` would raise. Pointing them at the console log keeps the
    process silent while preserving every diagnostic in one place.
    """
    try:
        stream = BRIDGE_LOG.open('a', encoding='utf-8', buffering=1)
    except OSError:
        stream = open(os.devnull, 'w', encoding='utf-8')
    sys.stdout = stream
    sys.stderr = stream
    return main_with(port, interval)


if __name__ == '__main__':
    sys.exit(main())
