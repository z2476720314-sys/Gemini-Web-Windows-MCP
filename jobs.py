import _winapi
import asyncio
import base64
import codecs
import msvcrt
import os
import subprocess
from contextlib import ExitStack, nullcontext
from pathlib import Path
from threading import Lock, Thread
from typing import Literal
from uuid import uuid4

import win32job
import win32process


OUTPUT_LIMIT = 64 * 1024
JOB_LIMIT = 32
READ_ONLY = {'readOnlyHint': True, 'idempotentHint': True, 'openWorldHint': False}
MUTATING = {'readOnlyHint': False, 'destructiveHint': True}


class _Job:
    def __init__(self, job_handle, process_handle: int, pid: int, read_fd: int):
        self.id = uuid4().hex
        self.handle = job_handle
        self.process = process_handle
        self.pid = pid
        self.stop_requested = False
        self.exit_code: int | None = None
        self.output = bytearray()
        self.cursor = 0
        self.output_lock = Lock()
        self.reader = Thread(target=self._read, args=(read_fd,), daemon=True)
        self.reader.start()

    def _read(self, read_fd: int) -> None:
        with os.fdopen(read_fd, 'rb', buffering=0) as stream:
            while data := stream.read(8192):
                with self.output_lock:
                    self.output.extend(data)
                    del self.output[:-OUTPUT_LIMIT]
                    self.cursor += len(data)

    def close(self) -> None:
        try:
            self.handle.Close()
        finally:
            _winapi.CloseHandle(self.process)

    def status(self) -> dict:
        if self.exit_code is None:
            accounting = win32job.QueryInformationJobObject(self.handle, win32job.JobObjectBasicAccountingInformation)
            if (not accounting['ActiveProcesses'] and not self.reader.is_alive()
                    and _winapi.WaitForSingleObject(self.process, 0) == _winapi.WAIT_OBJECT_0):
                self.exit_code = _winapi.GetExitCodeProcess(self.process)
                self.close()
        if self.exit_code is None:
            status = 'stopping' if self.stop_requested else 'running'
        else:
            status = 'stopped' if self.stop_requested else 'completed'
        return {'job_id': self.id, 'pid': self.pid, 'status': status, 'exit_code': self.exit_code}

    def read_output(self, cursor: int | None) -> dict:
        with self.output_lock:
            final = not self.reader.is_alive()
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


def command_argv(executable: Path, command: str) -> list[str]:
    command = command.replace('\r\n', '\n')
    if is_pwsh(executable):
        body = command + '\nif (-not $?) { if ($LASTEXITCODE) { exit $LASTEXITCODE }; exit 1 }'
        encoded_body = base64.b64encode(body.encode('utf-16-le')).decode('ascii')
        decoded_body = f"[Text.Encoding]::Unicode.GetString([Convert]::FromBase64String('{encoded_body}'))"
        script = '[Console]::OutputEncoding = [Text.UTF8Encoding]::new($false)\n'
        script += f"& ([ScriptBlock]::Create({decoded_body}))"
        encoded = base64.b64encode(script.encode('utf-16-le')).decode('ascii')
        return [str(executable), '-NoLogo', '-NoProfile', '-NonInteractive', '-OutputFormat', 'Text',
                '-EncodedCommand', encoded]
    return [str(executable), '--noprofile', '--norc', '-c', command]


def command_environment(executable: Path, environment: dict[str, str]) -> dict[str, str]:
    if is_pwsh(executable):
        return environment
    return {**environment, 'PATH': os.pathsep.join((str(executable.parent), environment.get('PATH', '')))}


def _launch_job(bash: Path, command: str, cwd: Path, environment: dict) -> _Job:
    with ExitStack() as rollback:
        handle = win32job.CreateJobObject(None, '')
        rollback.callback(handle.Close)
        limits = win32job.QueryInformationJobObject(handle, win32job.JobObjectExtendedLimitInformation)
        limits['BasicLimitInformation']['LimitFlags'] = win32job.JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
        win32job.SetInformationJobObject(handle, win32job.JobObjectExtendedLimitInformation, limits)

        read_fd, write_fd = os.pipe()
        rollback.callback(os.close, read_fd)
        try:
            with open(os.devnull, 'rb') as stdin:
                input_handle = msvcrt.get_osfhandle(stdin.fileno())
                output_handle = msvcrt.get_osfhandle(write_fd)
                startup = subprocess.STARTUPINFO(dwFlags=subprocess.STARTF_USESTDHANDLES)
                startup.hStdInput = input_handle
                startup.hStdOutput = startup.hStdError = output_handle
                startup.lpAttributeList = {'handle_list': [input_handle, output_handle]}
                os.set_handle_inheritable(input_handle, True)
                os.set_handle_inheritable(output_handle, True)
                argv = command_argv(bash, command)
                process, thread, pid, _ = _winapi.CreateProcess(
                    str(bash), subprocess.list2cmdline(argv), None, None, True,
                    subprocess.CREATE_NO_WINDOW | win32process.CREATE_SUSPENDED,
                    environment, str(cwd), startup,
                )
        finally:
            os.close(write_fd)

        rollback.callback(_winapi.CloseHandle, process)
        try:
            # Assign the process before it can create children.
            try:
                win32job.AssignProcessToJobObject(handle, process)
            except BaseException:
                _winapi.TerminateProcess(process, 1)
                raise
            win32process.ResumeThread(thread)
        finally:
            _winapi.CloseHandle(thread)
        job = _Job(handle, process, pid, read_fd)
        rollback.pop_all()
        return job


class JobManager:
    def __init__(self, workspace, bash: Path, *, approve, gate, validate_command, bash_environment,
                 secondary_shell: Path | None = None):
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

    def register(self, server, tasks=None) -> None:
        @server.tool(annotations=MUTATING)
        async def start_job(command: str, cwd: str = '.', task_id: str | None = None,
                            project_id: str | None = None, shell: Literal['bash', 'pwsh'] | None = None) -> dict:
            """Run a background command. Omit shell to use the default, or choose bash or pwsh."""
            if tasks is None and (task_id is not None or project_id is not None):
                raise ValueError('Task workspaces are not enabled.')

            def start_scoped():
                scope = tasks.workspace_for(task_id, project_id, write=True) if tasks is not None else nullcontext(self.workspace)
                with scope as workspace:
                    return self.start_job(
                        command, cwd, workspace=workspace, shell_name=shell,
                        on_evict=tasks.update_job if tasks is not None else None,
                        on_start=(lambda status: tasks.record_job(task_id, project_id, workspace, status))
                        if tasks is not None else None,
                    )

            return await asyncio.to_thread(start_scoped)

        @server.tool(annotations=READ_ONLY)
        def job_status(job_id: str) -> dict:
            """Read and record the current process-tree state and Bash exit code for a job."""
            status = self.job_status(job_id)
            if tasks is not None:
                tasks.update_job(status)
            return status

        server.tool(self.read_job_output, annotations=READ_ONLY)

        @server.tool(annotations={**MUTATING, 'idempotentHint': True, 'openWorldHint': False})
        def stop_job(job_id: str) -> dict:
            """Stop a job and its child processes by job ID and record the outcome."""
            status = self.stop_job(job_id)
            if tasks is not None:
                tasks.update_job(status)
            return status

    def start_job(self, command: str, cwd: str = '.', *, workspace=None, shell_name: str | None = None,
                  on_evict=None, on_start=None) -> dict:
        self.validate_command(command)
        executable = self.bash if shell_name is None else self.shells.get(shell_name)
        if executable is None:
            raise ValueError(f'The {shell_name} shell is not configured.')
        directory = (workspace if workspace is not None else self.workspace).resolve(cwd)
        if not directory.is_dir():
            raise ValueError('The working directory must exist in the workspace.')
        if not self.gate.acquire(blocking=False):
            raise RuntimeError('Desktop access is busy or a Bash command is already running.')
        try:
            evicted = None
            with self._lock:
                if self._closed:
                    raise RuntimeError('The job manager is closed.')
                if len(self._jobs) == JOB_LIMIT:
                    for job in self._jobs.values():
                        status = job.status()
                        if status['status'] in ('completed', 'stopped'):
                            evicted = status
                            break
                    else:
                        raise RuntimeError('The number of active jobs has reached its limit.')
            if not self.approve(command, directory):
                raise PermissionError('The user declined or did not approve the Bash command.')
            if evicted is not None and on_evict is not None:
                on_evict(evicted)
            with self._lock:
                if self._closed:
                    raise RuntimeError('The job manager is closed.')
                job = _launch_job(executable, command, directory, command_environment(executable, self.bash_environment()))
                if evicted is not None:
                    del self._jobs[evicted['job_id']]
                self._jobs[job.id] = job
                status = job.status()
            if on_start is not None:
                try:
                    on_start(status)
                except Exception:
                    self.stop_job(job.id)
                    raise
            return status
        finally:
            self.gate.release()

    def _get_job(self, job_id: str) -> _Job:
        try:
            return self._jobs[job_id]
        except KeyError:
            raise ValueError('Unknown job ID.') from None

    def job_status(self, job_id: str) -> dict:
        """Read the process-tree state and Bash exit code for a job."""
        with self._lock:
            return self._get_job(job_id).status()

    def read_job_output(self, job_id: str, cursor: int | None = None) -> dict:
        """Read the retained 64 KiB tail of stdout and stderr. Pass next_cursor to continue reading."""
        with self._lock:
            return self._get_job(job_id).read_output(cursor)

    def stop_job(self, job_id: str) -> dict:
        """Stop a job and its child processes by job ID."""
        with self._lock:
            job = self._get_job(job_id)
            status = job.status()
            if status['status'] == 'running':
                win32job.TerminateJobObject(job.handle, 1)
                job.stop_requested = True
                return job.status()
            return status

    def close(self) -> None:
        with self._lock:
            self._closed = True
            for job in self._jobs.values():
                if job.exit_code is None:
                    job.close()
            self._jobs.clear()
