import _winapi
import asyncio
import base64
import hashlib
import json
import logging
import sqlite3
import codecs
import msvcrt
import os
import subprocess
import tempfile
from collections.abc import Iterator
from contextlib import ExitStack, contextmanager, nullcontext
from pathlib import Path
from threading import Event, Lock, Thread, Timer
from time import monotonic
from typing import Annotated, Literal
from uuid import uuid4

import win32job
import win32process
from pydantic import Field

from job_receipts import JobReceipts


logger = logging.getLogger(__name__)

OUTPUT_LIMIT = 64 * 1024
COMMAND_OUTPUT_LIMIT = 12_000
COMMAND_WAIT_SECONDS = 5
COMMAND_TIMEOUT_SECONDS = 300
RequestId = Annotated[str, Field(min_length=1, max_length=128, pattern=r'^[A-Za-z0-9._-]+$')]
JOB_LIMIT = 32
READ_ONLY = {'readOnlyHint': True, 'idempotentHint': True, 'openWorldHint': False}
MUTATING = {'readOnlyHint': False, 'destructiveHint': True}


class _Job:
    def __init__(self, job_handle, process_handle: int, pid: int, readers: dict[str, int], job_id: str):
        self.id = job_id
        self.handle = job_handle
        self.process = process_handle
        self.pid = pid
        self.stop_requested = False
        self.timed_out = False
        self.timer: Timer | None = None
        self.exit_code: int | None = None
        self.output = bytearray()
        self.cursor = 0
        self.output_lock = Lock()
        self.stream_heads = {name: bytearray() for name in readers if name != 'output'}
        self.readers = [Thread(target=self._read, args=(name, fd), daemon=True) for name, fd in readers.items()]
        for reader in self.readers:
            reader.start()

    def _read(self, name: str, read_fd: int) -> None:
        head = self.stream_heads.get(name)
        decoder = codecs.getincrementaldecoder('utf-8')(errors='replace') if head is not None else None
        with os.fdopen(read_fd, 'rb', buffering=0) as stream:
            while data := stream.read(8192):
                with self.output_lock:
                    if head is not None and len(head) <= COMMAND_OUTPUT_LIMIT:
                        head.extend(data[:COMMAND_OUTPUT_LIMIT + 1 - len(head)])
                    self._append_output(decoder.decode(data).encode('utf-8') if decoder is not None else data)
        if decoder is not None:
            with self.output_lock:
                self._append_output(decoder.decode(b'', final=True).encode('utf-8'))

    def _append_output(self, data: bytes) -> None:
        self.output.extend(data)
        del self.output[:-OUTPUT_LIMIT]
        self.cursor += len(data)

    def command_result(self) -> dict:
        output: dict[str, str | int | bool | None] = {'exit_code': self.exit_code, 'timed_out': self.timed_out}
        for name, head in self.stream_heads.items():
            value = head[:COMMAND_OUTPUT_LIMIT].decode('utf-8', errors='replace')
            if len(head) > COMMAND_OUTPUT_LIMIT:
                value += '\n[output truncated]'
            output[name] = value
        return output

    def close(self) -> None:
        if self.timer is not None:
            self.timer.cancel()
        try:
            self.handle.Close()
        finally:
            _winapi.CloseHandle(self.process)

    def processes_active(self) -> bool:
        accounting = win32job.QueryInformationJobObject(self.handle, win32job.JobObjectBasicAccountingInformation)
        return bool(accounting['ActiveProcesses'])

    def status(self) -> dict:
        if self.exit_code is None:
            if (not self.processes_active() and not any(reader.is_alive() for reader in self.readers)
                    and _winapi.WaitForSingleObject(self.process, 0) == _winapi.WAIT_OBJECT_0):
                self.exit_code = _winapi.GetExitCodeProcess(self.process)
                if self.timed_out and self.exit_code == 0:
                    self.exit_code = 1
                self.close()
        if self.exit_code is None:
            status = 'stopping' if self.stop_requested or self.timed_out else 'running'
        else:
            status = 'stopped' if self.stop_requested or self.timed_out else 'completed'
        result = {'job_id': self.id, 'pid': self.pid, 'status': status, 'exit_code': self.exit_code}
        if self.stream_heads:
            result['timed_out'] = self.timed_out
        return result

    def read_output(self, cursor: int | None) -> dict:
        with self.output_lock:
            final = not any(reader.is_alive() for reader in self.readers)
            start = self.cursor - len(self.output)
            requested = start if cursor is None else cursor
            if not 0 <= requested <= self.cursor:
                raise ValueError('The output cursor is outside the job output.')
            offset = max(start, requested) - start
            data = bytes(self.output[offset:])
        decoder = codecs.getincrementaldecoder('utf-8')(errors='replace')
        output = decoder.decode(data, final=final)
        unread = len(decoder.getstate()[0])
        return {
            'job_id': self.id,
            'output': output,
            'start_cursor': start + offset,
            'next_cursor': start + offset + len(data) - unread,
            'truncated': start > (0 if cursor is None else requested),
        }


def is_pwsh(executable: Path) -> bool:
    return executable.name.casefold() == 'pwsh.exe'


def command_shells(primary: Path, secondary: Path | None = None) -> dict[str, Path]:
    return {'pwsh' if is_pwsh(path) else 'bash': path for path in (primary, secondary) if path is not None}


@contextmanager
def command_input(command: str) -> Iterator[int]:
    # A seekable input file keeps the script out of the Windows command line.
    with tempfile.TemporaryFile() as stream:
        stream.write(command.replace('\r\n', '\n').encode('utf-8'))
        stream.seek(0)
        yield stream.fileno()


def command_argv(executable: Path) -> list[str]:
    if is_pwsh(executable):
        script = (
            '[Console]::InputEncoding = [Console]::OutputEncoding = [Text.UTF8Encoding]::new($false)\n'
            '$source = [Console]::In.ReadToEnd()\n'
            """$source += [Environment]::NewLine + 'if (-not $?) { if ($LASTEXITCODE) { exit $LASTEXITCODE }; exit 1 }'\n"""
            '& ([ScriptBlock]::Create($source))'
        )
        encoded = base64.b64encode(script.encode('utf-16-le')).decode('ascii')
        return [str(executable), '-NoLogo', '-NoProfile', '-NonInteractive', '-OutputFormat', 'Text',
                '-EncodedCommand', encoded]
    script = 'IFS= read -r -d "" __mcp_script || :; eval -- "$__mcp_script" </dev/null'
    return [str(executable), '--noprofile', '--norc', '-c', script]


def command_environment(executable: Path, environment: dict[str, str]) -> dict[str, str]:
    if is_pwsh(executable):
        return environment
    return {**environment, 'PATH': os.pathsep.join((str(executable.parent), environment.get('PATH', '')))}


def _check_cancelled(cancelled: Event) -> None:
    if cancelled.is_set():
        raise asyncio.CancelledError


def _launch_job(bash: Path, command: str, cwd: Path, environment: dict, *,
                separate_output: bool, cancelled: Event, job_id: str) -> _Job:
    with ExitStack() as rollback:
        handle = win32job.CreateJobObject(None, '')
        rollback.callback(handle.Close)
        limits = win32job.QueryInformationJobObject(handle, win32job.JobObjectExtendedLimitInformation)
        limits['BasicLimitInformation']['LimitFlags'] = win32job.JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
        win32job.SetInformationJobObject(handle, win32job.JobObjectExtendedLimitInformation, limits)

        readers = {}
        outputs = []
        with ExitStack() as writers, command_input(command) as stdin:
            names = ('stdout', 'stderr') if separate_output else ('output',)
            for name in names:
                read_fd, write_fd = os.pipe()
                rollback.callback(os.close, read_fd)
                writers.callback(os.close, write_fd)
                readers[name] = read_fd
                outputs.append(msvcrt.get_osfhandle(write_fd))

            input_handle = msvcrt.get_osfhandle(stdin)
            startup = subprocess.STARTUPINFO(dwFlags=subprocess.STARTF_USESTDHANDLES)
            startup.hStdInput = input_handle
            startup.hStdOutput = outputs[0]
            startup.hStdError = outputs[-1]
            startup.lpAttributeList = {'handle_list': [input_handle, *outputs]}
            for item in startup.lpAttributeList['handle_list']:
                os.set_handle_inheritable(item, True)
            argv = command_argv(bash)
            _check_cancelled(cancelled)
            process, thread, pid, _ = _winapi.CreateProcess(
                str(bash), subprocess.list2cmdline(argv), None, None, True,
                subprocess.CREATE_NO_WINDOW | win32process.CREATE_SUSPENDED,
                environment, str(cwd), startup,
            )

        rollback.callback(_winapi.CloseHandle, process)
        try:
            # Assign the process before it can create children.
            try:
                win32job.AssignProcessToJobObject(handle, process)
            except BaseException:
                _winapi.TerminateProcess(process, 1)
                raise
            _check_cancelled(cancelled)
            win32process.ResumeThread(thread)
        finally:
            _winapi.CloseHandle(thread)
        job = _Job(handle, process, pid, readers, job_id)
        rollback.pop_all()
        return job


class JobManager:
    def __init__(self, workspace, bash: Path, *, approve, gate, validate_command, bash_environment,
                 secondary_shell: Path | None = None, receipt_db: Path | None = None):
        self.workspace = workspace
        self.bash = bash
        self.shells = command_shells(bash, secondary_shell)
        self.approve = approve
        self.gate = gate
        self.validate_command = validate_command
        self.bash_environment = bash_environment
        self._lock = Lock()
        self._jobs: dict[str, _Job] = {}
        self._closed = False
        self.receipts = JobReceipts(receipt_db)
        self._receipt_warning = False

    def register(self, server, tasks=None) -> None:
        def start_scoped(command, cwd, task_id, project_id, shell, timeout_seconds, request_id, cancelled):
            if tasks is None and (task_id is not None or project_id is not None):
                raise ValueError('Task workspaces are not enabled.')
            scope = tasks.workspace_for(task_id, project_id, write=True) if tasks is not None else nullcontext(self.workspace)
            with scope as workspace:
                return self._start_job(
                    command, cwd, workspace=workspace, shell_name=shell, timeout_seconds=timeout_seconds, cancelled=cancelled,
                    request_id=request_id, task_id=task_id, project_id=project_id,
                    on_evict=tasks.update_job if tasks is not None else None,
                    on_start=(lambda status: tasks.record_job(task_id, project_id, workspace, status))
                    if tasks is not None else None,
                )

        async def launch_scoped(command, cwd, task_id, project_id, shell, timeout_seconds=None, request_id=None):
            cancelled = Event()
            launch = asyncio.create_task(asyncio.to_thread(
                start_scoped, command, cwd, task_id, project_id, shell, timeout_seconds, request_id, cancelled,
            ))
            try:
                return await asyncio.shield(launch)
            except asyncio.CancelledError:
                cancelled.set()
                launch.add_done_callback(self._cancel_launched)
                raise

        def register_command(shell: str) -> None:
            shell_name = 'PowerShell 7' if shell == 'pwsh' else 'Bash'

            @server.tool(name=f'run_{shell}', annotations=MUTATING, description=(
                f'Run a {shell_name} command or multiline script. Group related steps in one call and stop on failure. '
                f'Quick runs return stdout, stderr and exit_code. After about {COMMAND_WAIT_SECONDS} seconds, '
                'a still-running command returns its job_id. Use job_status with include_output=true to follow it. '
                'timeout_seconds is the overall execution deadline. Reuse request_id when retrying the same command.'
            ))
            async def run_command(command: str, cwd: str = '.',
                                  timeout_seconds: Annotated[int, Field(ge=1, le=COMMAND_TIMEOUT_SECONDS)] = COMMAND_TIMEOUT_SECONDS,
                                  task_id: str | None = None, project_id: str | None = None,
                                  request_id: RequestId | None = None) -> dict:
                job, initial = await launch_scoped(command, cwd, task_id, project_id, shell, timeout_seconds, request_id)
                if initial.get('replayed') or job is None:
                    return initial
                try:
                    loop = asyncio.get_running_loop()
                    wait_until = loop.time() + COMMAND_WAIT_SECONDS
                    while True:
                        with self._lock:
                            if self._closed:
                                raise RuntimeError('The job manager is closed.')
                            status = self._status(job)
                            result = job.command_result() if status['exit_code'] is not None else None
                        if result is not None:
                            if tasks is not None:
                                tasks.update_job(status)
                            return status | result if request_id is not None else result
                        remaining = wait_until - loop.time()
                        if remaining <= 0:
                            return status
                        await asyncio.sleep(min(0.05, remaining))
                except asyncio.CancelledError:
                    # Before a job ID is returned, cancellation must not leave an untracked command running.
                    self._stop(job)
                    raise

        for shell in self.shells:
            register_command(shell)

        @server.tool(annotations=MUTATING)
        async def start_job(command: str, cwd: str = '.', task_id: str | None = None,
                            project_id: str | None = None, shell: Literal['bash', 'pwsh'] | None = None,
                            request_id: RequestId | None = None) -> dict:
            """Start one background script. Reuse request_id for retries and use list_jobs to recover a lost job ID."""
            _, status = await launch_scoped(command, cwd, task_id, project_id, shell, request_id=request_id)
            return status

        @server.tool(annotations=READ_ONLY)
        def job_status(job_id: str, include_output: bool = False, cursor: int | None = None) -> dict:
            """Get job state and exit code. Set include_output to also read its latest output in the same call."""
            result = self.job_status(job_id, include_output=include_output, cursor=cursor)
            if tasks is not None:
                tasks.update_job(result)
            return result

        @server.tool(annotations=READ_ONLY)
        def list_jobs(limit: Annotated[int, Field(ge=1, le=100)] = 20, active_only: bool = False) -> dict:
            """Find running and recent commands, including jobs started in other conversations. Lists metadata only."""
            with self._lock:
                for job in self._jobs.values():
                    self._status(job)
                return {'jobs': self.receipts.recent(limit, active_only)}

        server.tool(self.read_job_output, annotations=READ_ONLY)

        @server.tool(annotations={**MUTATING, 'idempotentHint': True, 'openWorldHint': False})
        def stop_job(job_id: str) -> dict:
            """Stop a job and its child processes by job ID and record the outcome."""
            status = self.stop_job(job_id)
            if tasks is not None:
                tasks.update_job(status)
            return status

    def _start_job(self, command: str, cwd: str, *, workspace, shell_name: str | None,
                   timeout_seconds: int | None, cancelled: Event, request_id: str | None, task_id: str | None,
                   project_id: str | None, on_evict=None, on_start=None) -> tuple[_Job | None, dict]:
        self.validate_command(command)
        executable = self.bash if shell_name is None else self.shells.get(shell_name)
        if executable is None:
            raise ValueError(f'The {shell_name} shell is not configured.')
        directory = workspace.resolve(cwd)
        if not directory.is_dir():
            raise ValueError('The working directory must exist in the workspace.')
        fingerprint = None
        if request_id is not None:
            identity = [os.path.normcase(str(workspace.root)), os.path.normcase(str(directory)), str(executable),
                        command, timeout_seconds, task_id, project_id]
            fingerprint = hashlib.sha256(json.dumps(identity, ensure_ascii=False).encode('utf-8')).hexdigest()
        if not self.gate.acquire(timeout=1):
            raise RuntimeError('Desktop access is busy or a Bash command is already running.')
        try:
            _check_cancelled(cancelled)
            evicted = None
            with self._lock:
                if self._closed:
                    raise RuntimeError('The job manager is closed.')
                if request_id is not None and fingerprint is not None:
                    known = self.receipts.find_request(request_id, fingerprint)
                    if known is not None:
                        active = self._jobs.get(known['job_id'])
                        if active is not None:
                            known.update(self._status(active))
                            if timeout_seconds is not None and known['exit_code'] is not None:
                                known.update(active.command_result())
                        return None, known | {'replayed': True, 'output_available': active is not None}
                if len(self._jobs) == JOB_LIMIT:
                    for job in self._jobs.values():
                        status = self._status(job)
                        if status['status'] in ('completed', 'stopped'):
                            evicted = status
                            break
                    else:
                        raise RuntimeError('The number of active jobs has reached its limit.')
            if not self.approve(command, directory):
                raise PermissionError('The user declined or did not approve the Bash command.')
            _check_cancelled(cancelled)
            if evicted is not None and on_evict is not None:
                on_evict(evicted)
            with self._lock:
                if self._closed:
                    raise RuntimeError('The job manager is closed.')
                job_id = uuid4().hex
                self.receipts.reserve(job_id, request_id, fingerprint, task_id, project_id,
                                      'pwsh' if is_pwsh(executable) else 'bash')
                try:
                    job = _launch_job(executable, command, directory, command_environment(executable, self.bash_environment()),
                                      separate_output=timeout_seconds is not None, cancelled=cancelled, job_id=job_id)
                except BaseException:
                    self._record_status({'job_id': job_id, 'status': 'interrupted'})
                    raise
                if evicted is not None:
                    del self._jobs[evicted['job_id']]
                self._jobs[job.id] = job
                status = job.status()
                try:
                    self.receipts.update(status)
                except sqlite3.Error as error:
                    if job.exit_code is None:
                        job.close()
                    del self._jobs[job.id]
                    self._record_status({'job_id': job.id, 'status': 'interrupted'})
                    raise RuntimeError('The job receipt could not be saved. The command is no longer running.') from error
                if timeout_seconds is not None and status['status'] == 'running':
                    timer = Timer(timeout_seconds, self._stop, args=(job,), kwargs={'timed_out': True})
                    timer.daemon = True
                    job.timer = timer
                    timer.start()
            if on_start is not None:
                try:
                    on_start(status)
                except Exception:
                    self.stop_job(job.id)
                    raise
            return job, status | ({'request_id': request_id} if request_id else {})
        finally:
            self.gate.release()

    def _record_status(self, status: dict) -> None:
        try:
            self.receipts.update(status)
            self._receipt_warning = False
        except sqlite3.Error as error:
            if not self._receipt_warning:
                logger.warning('Job status could not be saved (%s).', type(error).__name__)
                self._receipt_warning = True

    def _status(self, job: _Job) -> dict:
        status = job.status()
        self._record_status(status)
        return status

    def _get_job(self, job_id: str) -> _Job:
        try:
            return self._jobs[job_id]
        except KeyError:
            raise ValueError('Unknown job ID.') from None

    def job_status(self, job_id: str, *, include_output: bool = False, cursor: int | None = None) -> dict:
        """Read job state and optionally include the retained output."""
        with self._lock:
            job = self._jobs.get(job_id)
            if job is None:
                return self.receipts.get(job_id) | {'output_available': False}
            status = self._status(job)
            if include_output or cursor is not None:
                status.update(job.read_output(cursor))
            return status

    def read_job_output(self, job_id: str, cursor: int | None = None) -> dict:
        """Read the retained 64 KiB tail of stdout and stderr. Pass next_cursor to continue reading."""
        with self._lock:
            return self._get_job(job_id).read_output(cursor)

    def _stop_locked(self, job: _Job, *, timed_out: bool) -> dict:
        status = job.status()
        if status['status'] == 'running' and job.processes_active():
            win32job.TerminateJobObject(job.handle, 1)
            job.timed_out = timed_out
            job.stop_requested = not timed_out
            status = job.status()
        self._record_status(status)
        return status

    def _stop(self, job: _Job, *, timed_out: bool = False) -> None:
        with self._lock:
            if not self._closed:
                self._stop_locked(job, timed_out=timed_out)

    def _cancel_launched(self, launch: asyncio.Task[tuple[_Job | None, dict]]) -> None:
        if not launch.cancelled() and launch.exception() is None:
            job, _ = launch.result()
            if job is not None:
                self._stop(job)

    def stop_job(self, job_id: str) -> dict:
        with self._lock:
            job = self._jobs.get(job_id)
            return self._stop_locked(job, timed_out=False) if job is not None else self.receipts.get(job_id)

    def close(self) -> None:
        with self._lock:
            if self._closed:
                return
            self._closed = True
            for job in self._jobs.values():
                self._status(job)
            active = [job for job in self._jobs.values() if job.exit_code is None]
            for job in active:
                job.close()
            self._jobs.clear()
            try:
                self.receipts.close()
            except sqlite3.Error as error:
                logger.warning('Job receipt shutdown could not be saved (%s).', type(error).__name__)
        # Closing the Job Object requests termination. Let Windows release the inherited pipes.
        limit = monotonic() + 3
        for job in active:
            for reader in job.readers:
                reader.join(timeout=max(0, limit - monotonic()))
