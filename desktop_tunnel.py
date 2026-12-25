import json
import logging
import os
import re
import shutil
import subprocess
import time
from concurrent.futures import Future
from contextlib import contextmanager
from pathlib import Path
from threading import Event, Lock, Thread, Timer
from typing import Callable, Iterator


STARTUP_TIMEOUT = 15
STARTUP_WAIT = STARTUP_TIMEOUT + 2
RECONNECT_DELAY = 5
MAX_RECONNECT_DELAY = 30
TUNNEL_UNHEALTHY_AFTER = 300.0
HOST_KEY = 'proxy.tunnl.gg ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIN3HFkIcqgWI6Sa1E31KiUbcfcrX/5MZl4LnaQnUYL8K\n'
STABLE_URL = re.compile(r'https://[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.tunnl\.gg/?')
SSH_CLOSED = 'tunnl.gg SSH tunnel closed'
LOGGER = logging.getLogger(__name__)


class TunnelStatus:
    """Thread-safe tunnel health state shared between the supervisor thread and /healthz."""

    def __init__(self, *, unhealthy_after: float = TUNNEL_UNHEALTHY_AFTER) -> None:
        self._lock = Lock()
        self.unhealthy_after = unhealthy_after
        self.connected = False
        self.fatal = False
        self.last_error: str | None = None
        self.disconnected_since: float | None = None

    def mark_connected(self) -> None:
        with self._lock:
            self.connected = True
            self.fatal = False
            self.last_error = None
            self.disconnected_since = None

    def mark_disconnected(self, error: str, *, now: float | None = None) -> None:
        with self._lock:
            if self.disconnected_since is None:
                self.disconnected_since = time.monotonic() if now is None else now
            self.connected = False
            self.last_error = error

    def mark_fatal(self, error: str, *, now: float | None = None) -> None:
        with self._lock:
            if self.disconnected_since is None:
                self.disconnected_since = time.monotonic() if now is None else now
            self.connected = False
            self.fatal = True
            self.last_error = error

    def health_problem(self) -> str | None:
        with self._lock:
            if self.fatal:
                return self.last_error or 'tunnel_fatal'
            if self.connected or self.disconnected_since is None:
                return None
            if time.monotonic() - self.disconnected_since >= self.unhealthy_after:
                return self.last_error or 'tunnel_disconnected'
            return None

    @property
    def state(self) -> str:
        with self._lock:
            if self.fatal:
                return 'fatal'
            if self.connected:
                return 'connected'
            return 'disconnected' if self.disconnected_since is not None else 'pending'


def _ssh_clients() -> list[str]:
    clients: list[str] = []
    seen: set[str] = set()

    def add(candidate: str | Path | None) -> None:
        if not candidate:
            return
        path_str = str(candidate)
        key = path_str.casefold()
        if key not in seen:
            seen.add(key)
            clients.append(path_str)

    if git := shutil.which('git.exe'):
        bundled = Path(git).resolve().parent.parent / 'usr' / 'bin' / 'ssh.exe'
        if bundled.is_file():
            add(bundled)
    if path_ssh := shutil.which('ssh.exe'):
        add(path_ssh)
    native = Path(os.environ.get('SystemRoot', 'C:/Windows')) / 'System32' / 'OpenSSH' / 'ssh.exe'
    if native.is_file():
        add(native)
    if not clients:
        add('ssh')
    return clients


def _ssh_client() -> str:
    return _ssh_clients()[0]


def _is_fatal_ssh_error(error: str) -> bool:
    lower = error.lower()
    return (
        'register the selected ssh key' in lower
        or 'did not match the pinned key' in lower
        or 'changed hostname' in lower
        or 'invalid stable https url' in lower
    )


def _is_client_crash(exit_code: int | None) -> bool:
    if exit_code is None:
        return False
    return exit_code >= 0xC0000000 or exit_code <= -0x40000000


def _ssh_error(line: str, previous: str) -> str:
    line = line.lower()
    if 'permission denied (publickey' in line or 'register your' in line or 'not registered' in line:
        return 'Register the selected SSH key with tunnl.gg and make it available to OpenSSH.'
    if 'host key verification failed' in line or 'identification has changed' in line:
        return 'tunnl.gg SSH host key did not match the pinned key.'
    if 'could not resolve hostname' in line or 'connection timed out' in line or 'connection refused' in line:
        return 'Could not connect to the tunnl.gg SSH server.'
    return previous


def _stop_process(process: subprocess.Popen[str]) -> int:
    try:
        if process.poll() is None:
            process.terminate()
        return process.wait(timeout=5)
    except subprocess.TimeoutExpired:
        process.kill()
        return process.wait()
    except ProcessLookupError:
        return process.wait()


@contextmanager
def start_desktop_tunnel(port: int, state_dir: Path, identity: Path, *,
                         status: TunnelStatus | None = None,
                         on_ready: Callable[[str], None] | None = None) -> Iterator[str | None]:
    """Keep the stable SSH tunnel open while the desktop HTTP bridge is running."""
    identity = identity.expanduser().resolve()
    if not identity.is_file():
        raise RuntimeError('The selected tunnl.gg SSH identity file does not exist.')
    state_dir.mkdir(parents=True, exist_ok=True)
    known_hosts = state_dir.resolve() / 'tunnl.gg_known_hosts'
    pin = HOST_KEY.encode('ascii')
    try:
        with known_hosts.open('xb') as stream:
            stream.write(pin)
    except FileExistsError:
        if known_hosts.samefile(identity):
            raise RuntimeError('The tunnl.gg host key file is also the SSH identity.') from None
        with known_hosts.open('rb') as stream:
            existing = stream.read(len(pin) + 2)
        if existing not in (pin, pin.replace(b'\n', b'\r\n')):
            raise RuntimeError('The existing tunnl.gg host key file differs from the pinned SSH host key.') from None
    destination = f'127.0.0.1:{port}'
    for stale in known_hosts.parent.glob('tunnl-ssh-*.conf'):
        try:
            stale.unlink()
        except OSError:
            pass
    config_path = known_hosts.parent / 'tunnl-ssh.conf'
    config_path.write_text(f'UserKnownHostsFile "{known_hosts.as_posix()}"\n', encoding='utf-8')
    common_args = [
        '-n', '-T', '-F', str(config_path), '-i', str(identity),
        '-o', 'IdentitiesOnly=yes', '-o', 'BatchMode=yes', '-o', 'StrictHostKeyChecking=yes',
        '-o', 'HostKeyAlgorithms=ssh-ed25519', '-o', 'GlobalKnownHostsFile=none', '-o', 'UpdateHostKeys=no',
        '-o', 'ExitOnForwardFailure=yes', '-o', 'ConnectTimeout=10',
        '-o', 'ServerAliveInterval=15', '-o', 'ServerAliveCountMax=2',
        '-R', f'80:{destination}', 'stable@proxy.tunnl.gg', f'host={destination}', 'output=json',
    ]
    commands = [[client, *common_args] for client in _ssh_clients()]
    try:
        with _run_tunnel(commands, status=status, on_ready=on_ready) as base:
            yield base
    finally:
        try:
            config_path.unlink(missing_ok=True)
        except OSError:
            pass


@contextmanager
def _run_tunnel(command_or_commands: list[str] | list[list[str]], *,
                status: TunnelStatus | None = None,
                on_ready: Callable[[str], None] | None = None) -> Iterator[str | None]:
    if command_or_commands and isinstance(command_or_commands[0], str):
        commands: list[list[str]] = [command_or_commands]  # type: ignore[list-item]
    else:
        commands = list(command_or_commands)  # type: ignore[arg-type]
    stopping = Event()
    process_lock = Lock()
    startup: Future[str] = Future()
    process = None

    def expire_startup(child: subprocess.Popen[str], ready: Event, timed_out: Event) -> None:
        with process_lock:
            if process is child and not ready.is_set():
                timed_out.set()
                _stop_process(child)

    def supervise() -> None:
        nonlocal process
        base = None
        failures = 0
        client_index = 0
        try:
            while not stopping.is_set():
                command = commands[client_index]
                ready = Event()
                timed_out = Event()
                error = SSH_CLOSED
                hostname_changed = False
                client_failed = False
                missing_client = False
                exit_code: int | None = None
                try:
                    with process_lock:
                        if stopping.is_set():
                            return
                        process = child = subprocess.Popen(
                            command, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                            encoding='utf-8', errors='replace', creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0),
                        )
                    assert child.stdout is not None
                    deadline = Timer(STARTUP_TIMEOUT, expire_startup, args=(child, ready, timed_out))
                    deadline.start()
                    try:
                        for line in child.stdout:
                            if ready.is_set():
                                continue
                            try:
                                event = json.loads(line)
                            except ValueError:
                                error = _ssh_error(line, error)
                                continue
                            if not isinstance(event, dict) or event.get('event') != 'tunnel':
                                continue
                            url = event.get('url')
                            if event.get('stable') is not True or not isinstance(url, str) or not STABLE_URL.fullmatch(url):
                                error = 'tunnl.gg returned an invalid stable HTTPS URL.'
                                break
                            url = url.rstrip('/')
                            if base is not None and url != base:
                                hostname_changed = True
                                error = 'tunnl.gg changed hostname. The replacement tunnel was stopped.'
                                LOGGER.error('%s', error)
                                break
                            with process_lock:
                                if timed_out.is_set():
                                    break
                                ready.set()
                                deadline.cancel()
                            if status is not None:
                                status.mark_connected()
                            if base is None:
                                base = url
                                startup.set_result(base)
                                LOGGER.info('tunnl.gg stable SSH tunnel is ready (%s).', command[0])
                                if on_ready is not None:
                                    try:
                                        on_ready(base)
                                    except Exception:
                                        LOGGER.exception('Could not handle the tunnl.gg stable URL.')
                            else:
                                LOGGER.info('tunnl.gg stable SSH tunnel reconnected (%s).', command[0])
                    finally:
                        deadline.cancel()
                        deadline.join()
                        with process_lock:
                            exit_code = _stop_process(child)
                            child.stdout.close()
                            process = None
                        if error == SSH_CLOSED:
                            error = f'{error} (exit code {exit_code}).'
                        if not ready.is_set() and _is_client_crash(exit_code):
                            client_failed = True
                except FileNotFoundError:
                    error = 'OpenSSH client was not found. Install or enable OpenSSH Client in Windows.'
                    client_failed = True
                    missing_client = True
                except OSError:
                    error = 'Could not run the OpenSSH client for tunnl.gg.'
                    client_failed = True
                    missing_client = True

                if stopping.is_set():
                    return
                if hostname_changed:
                    if status is not None:
                        status.mark_fatal(error)
                    return
                if timed_out.is_set():
                    error = 'tunnl.gg SSH tunnel startup timed out.'
                if base is None and client_failed and client_index + 1 < len(commands):
                    client_index += 1
                    LOGGER.warning('%s Falling back to SSH client %s.', error, commands[client_index][0])
                    continue
                if _is_fatal_ssh_error(error) or missing_client:
                    LOGGER.error('%s Stopping tunnel reconnection.', error)
                    if status is not None:
                        status.mark_fatal(error)
                    if not startup.done():
                        startup.set_exception(RuntimeError(error))
                    return
                failures = 0 if ready.is_set() else failures + 1
                if client_failed and len(commands) > 1:
                    client_index = (client_index + 1) % len(commands)
                    LOGGER.warning('%s Switching SSH client to %s.', error, commands[client_index][0])
                if status is not None:
                    status.mark_disconnected(error)
                delay = min(RECONNECT_DELAY * (2 ** max(0, failures - 1)), MAX_RECONNECT_DELAY)
                LOGGER.warning('%s Reconnecting the stable tunnel in %.1fs.', error, delay)
                if stopping.wait(delay):
                    return
        except Exception as exc:
            if not stopping.is_set():
                message = str(exc) or 'tunnl.gg SSH tunnel supervisor failed unexpectedly.'
                LOGGER.exception('Unexpected error in tunnl.gg SSH tunnel supervisor.')
                if status is not None:
                    status.mark_fatal(message)
                if not startup.done():
                    startup.set_exception(RuntimeError(message))
        finally:
            if not stopping.is_set() and base is not None and status is not None and not status.fatal:
                status.mark_fatal('tunnl.gg SSH tunnel supervisor exited unexpectedly.')

    worker = Thread(target=supervise, name='tunnl.gg SSH', daemon=True)
    worker.start()
    try:
        try:
            url = startup.result(timeout=STARTUP_WAIT)
        except TimeoutError:
            LOGGER.warning('tunnl.gg SSH tunnel is not ready yet; continuing in the background.')
            url = None
        except RuntimeError as error:
            LOGGER.error('%s Continuing without the stable tunnel.', error)
            url = None
        yield url
    finally:
        stopping.set()
        with process_lock:
            if process is not None:
                _stop_process(process)
        worker.join()
