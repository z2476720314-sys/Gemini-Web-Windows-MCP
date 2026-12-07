import json
import logging
import os
import re
import shutil
import subprocess
import tempfile
from concurrent.futures import Future
from contextlib import contextmanager
from pathlib import Path
from threading import Event, Lock, Thread, Timer
from typing import Iterator


STARTUP_TIMEOUT = 15
RECONNECT_DELAY = 5
MAX_RECONNECT_FAILURES = 3
HOST_KEY = 'proxy.tunnl.gg ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIN3HFkIcqgWI6Sa1E31KiUbcfcrX/5MZl4LnaQnUYL8K\n'
STABLE_URL = re.compile(r'https://[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.tunnl\.gg/?')
SSH_CLOSED = 'tunnl.gg SSH tunnel closed'
LOGGER = logging.getLogger(__name__)


def _ssh_client() -> str:
    if git := shutil.which('git.exe'):
        bundled = Path(git).resolve().parent.parent / 'usr' / 'bin' / 'ssh.exe'
        if bundled.is_file():
            return str(bundled)
    if path_ssh := shutil.which('ssh.exe'):
        return path_ssh
    native = Path(os.environ.get('SystemRoot', 'C:/Windows')) / 'System32' / 'OpenSSH' / 'ssh.exe'
    return str(native) if native.is_file() else 'ssh'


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
def start_desktop_tunnel(port: int, state_dir: Path, identity: Path) -> Iterator[str]:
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
    with tempfile.NamedTemporaryFile(
        mode='w', encoding='utf-8', dir=known_hosts.parent, prefix='tunnl-ssh-', suffix='.conf', delete_on_close=False,
    ) as config:
        config.write(f'UserKnownHostsFile "{known_hosts.as_posix()}"\n')
        config.close()
        command = [
            _ssh_client(), '-n', '-T', '-F', config.name, '-i', str(identity),
            '-o', 'IdentitiesOnly=yes', '-o', 'BatchMode=yes', '-o', 'StrictHostKeyChecking=yes',
            '-o', 'HostKeyAlgorithms=ssh-ed25519', '-o', 'GlobalKnownHostsFile=none', '-o', 'UpdateHostKeys=no',
            '-o', 'ExitOnForwardFailure=yes', '-o', 'ConnectTimeout=10',
            '-o', 'ServerAliveInterval=15', '-o', 'ServerAliveCountMax=2',
            '-R', f'80:{destination}', '-l', 'stable', 'proxy.tunnl.gg', f'host={destination}', 'output=json',
        ]
        with _run_tunnel(command) as base:
            yield base


@contextmanager
def _run_tunnel(command: list[str]) -> Iterator[str]:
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
        while not stopping.is_set():
            ready = Event()
            timed_out = Event()
            error = SSH_CLOSED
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
                            LOGGER.error('tunnl.gg changed hostname. The replacement tunnel was stopped.')
                            return
                        with process_lock:
                            if timed_out.is_set():
                                break
                            ready.set()
                            deadline.cancel()
                        if base is None:
                            base = url
                            startup.set_result(base)
                            LOGGER.info('tunnl.gg stable SSH tunnel is ready.')
                        else:
                            LOGGER.info('tunnl.gg stable SSH tunnel reconnected.')
                finally:
                    deadline.cancel()
                    deadline.join()
                    with process_lock:
                        exit_code = _stop_process(child)
                        child.stdout.close()
                        process = None
                    if error == SSH_CLOSED:
                        error = f'{error} (exit code {exit_code}).'
            except FileNotFoundError:
                error = 'OpenSSH client was not found. Install or enable OpenSSH Client in Windows.'
            except OSError:
                error = 'Could not run the OpenSSH client for tunnl.gg.'

            if stopping.is_set():
                return
            if timed_out.is_set():
                error = 'tunnl.gg SSH tunnel startup timed out.'
            if base is None:
                startup.set_exception(RuntimeError(error))
                return
            failures = 0 if ready.is_set() else failures + 1
            if failures == MAX_RECONNECT_FAILURES:
                LOGGER.error('%s Reconnection attempts exhausted.', error)
                return
            LOGGER.warning('%s Reconnecting the stable tunnel.', error)
            if stopping.wait(RECONNECT_DELAY):
                return

    worker = Thread(target=supervise, name='tunnl.gg SSH', daemon=True)
    worker.start()
    try:
        try:
            url = startup.result(timeout=STARTUP_TIMEOUT)
        except TimeoutError:
            raise RuntimeError('tunnl.gg SSH tunnel startup timed out.') from None
        yield url
    finally:
        stopping.set()
        with process_lock:
            if process is not None:
                _stop_process(process)
        worker.join()
