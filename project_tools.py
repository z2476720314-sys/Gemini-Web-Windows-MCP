import json
import os
import re
import shutil
import stat
import subprocess
import tempfile
from codecs import BOM_UTF8
from contextlib import contextmanager, nullcontext
from datetime import UTC, datetime
from difflib import unified_diff
from pathlib import Path, PureWindowsPath
from threading import Lock

from pydantic import StrictBool
from typing_extensions import NotRequired, TypedDict

from local_file_ops import _copy_file, _regular_file, _same_file_version

WORKSPACE_WRITE_LOCK = Lock()
MAX_BYTES = 128 * 1024
OUTPUT_BYTES = 32 * 1024
MAX_BATCH_FILES = 16
MAX_BATCH_SCAN_BYTES = 1024 * 1024
BATCH_OUTPUT_ERROR = 'The batch output exceeds 32 KiB. Request fewer lines.'
CONTEXT_FILES = ('AGENTS.md', 'README.md', 'pyproject.toml', 'requirements.txt',
                 'package.json', 'go.mod', 'Cargo.toml')
PROTECTED = {'.git', '.local'}
READ_ONLY = {'readOnlyHint': True, 'idempotentHint': True, 'openWorldHint': False}
HUNK = re.compile(r'@@ -[0-9]+(?:,([0-9]+))? \+[0-9]+(?:,([0-9]+))? @@.*')


class FileLineRange(TypedDict):
    path: str
    start: NotRequired[int]
    end: NotRequired[int | None]


class LineOutputLimit(ValueError):
    pass


def _executable(name: str, installed_paths: tuple[str, ...]) -> str | None:
    for item in (*installed_paths, shutil.which(name)):
        if item and Path(item).is_absolute() and Path(item).is_file():
            return item
    return None


def _git_executable() -> str:
    program_files = os.environ.get('ProgramFiles', 'C:/Program Files')
    executable = _executable('git', (f'{program_files}/Git/cmd/git.exe', 'D:/Git/cmd/git.exe'))
    if not executable:
        raise FileNotFoundError('Git is required. Install Git for Windows or add it to PATH.')
    return executable


def _rg_executable() -> str | None:
    return _executable('rg', ('D:/Hermes/bin/rg.exe',))


def _git_environment(*, outside_repo: bool = False) -> dict[str, str]:
    environment = {key: value for key, value in os.environ.items() if not key.upper().startswith('GIT_')}
    environment.update(GIT_CONFIG_NOSYSTEM='1', GIT_CONFIG_GLOBAL=os.devnull,
                       GIT_ATTR_NOSYSTEM='1', GIT_OPTIONAL_LOCKS='0', GIT_NO_LAZY_FETCH='1')
    if outside_repo:
        environment['GIT_DIR'] = os.devnull
    return environment


def _run(command: list[str], root: Path, *, data: bytes | None = None,
         env: dict[str, str] | None = None, output_limit: int = OUTPUT_BYTES) -> tuple[int, bytes, bytes]:
    with tempfile.TemporaryFile() as stdout, tempfile.TemporaryFile() as stderr:
        result = subprocess.run(command, cwd=root, env=env, stdout=stdout, stderr=stderr,
                                stdin=subprocess.DEVNULL if data is None else None, input=data,
                                check=False, timeout=20, creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
        stdout.seek(0)
        stderr.seek(0)
        return result.returncode, stdout.read(output_limit + 1), stderr.read(4096)


def _project_path(workspace, name: str) -> tuple[str, Path]:
    target = workspace.resolve(name)
    relative = target.relative_to(workspace.root)
    requested = PureWindowsPath(name)
    if any(part.casefold() in PROTECTED for part in (*requested.parts, *relative.parts)):
        raise ValueError('Project tools cannot access service or Git metadata.')
    return relative.as_posix(), target


def _read_numbered_lines(target: Path, start: int, end: int | None, *, batch: bool = False) -> list[dict]:
    if end is None:
        end = start + 199
    if not 1 <= start <= end < start + 200:
        raise ValueError('Use an inclusive one-based range of at most 200 lines.')
    original = _single_link_file(target) if batch else None
    lines = []
    size = 0
    scanned = 0
    with target.open('rb') as stream:
        if original is not None and not _same_file_version(original, os.fstat(stream.fileno())):
            raise ValueError('The file changed while opening it.')
        for number in range(1, end + 1):
            line_limit = min(MAX_BYTES, MAX_BATCH_SCAN_BYTES - scanned) if batch else MAX_BYTES
            line = stream.readline(line_limit + 1)
            if not line:
                break
            scanned += len(line)
            if batch and scanned > MAX_BATCH_SCAN_BYTES:
                raise ValueError('The requested range exceeds the first 1 MiB of the file.')
            if len(line) > MAX_BYTES:
                raise ValueError('A line exceeds the 128 KiB text limit.')
            if batch and b'\0' in line:
                raise ValueError('The file contains binary data.')
            if number >= start:
                size += len(line)
                if size > OUTPUT_BYTES:
                    raise LineOutputLimit('The selected text exceeds 32 KiB. Request fewer lines.')
                text = line.rstrip(b'\r\n').decode('utf-8-sig' if number == 1 else 'utf-8')
                lines.append({'line': number, 'text': text})
    return lines


def _single_link_file(target: Path) -> os.stat_result:
    info = _regular_file(target)
    if info.st_nlink != 1:
        raise ValueError('Select a regular file without hard links.')
    return info


def _batch_lines(files: list[FileLineRange], select_file) -> dict:
    results: list[dict] = []
    successes: list[tuple[int, dict]] = []
    truncated = False
    for item in files:
        path = item['path']
        if not path or len(path) > 1024 or len(json.dumps(path)) > 1024:
            results.append({'path': '', 'error': 'Provide a non-empty relative path up to 1024 JSON characters.'})
            continue
        try:
            with select_file(path) as (workspace, selected_path):
                _, target = _project_path(workspace, selected_path)
                lines = _read_numbered_lines(target, item.get('start', 1), item.get('end'), batch=True)
        except LineOutputLimit:
            results.append({'path': path, 'error': BATCH_OUTPUT_ERROR})
            truncated = True
        except UnicodeError:
            results.append({'path': path, 'error': 'The requested lines are not valid UTF-8 text.'})
        except FileNotFoundError:
            results.append({'path': path, 'error': 'File not found.'})
        except OSError:
            results.append({'path': path, 'error': 'The workspace file could not be read.'})
        except (ValueError, RuntimeError) as error:
            message = str(error) if isinstance(error, ValueError) else 'The workspace path could not be resolved.'
            results.append({'path': path, 'error': message})
        else:
            successes.append((len(results), {'path': path, 'lines': lines}))
            results.append({'path': path, 'error': BATCH_OUTPUT_ERROR})

    # Reserve response space for every item's path and error before allowing any text.
    response = {'results': results, 'truncated': False}
    size = len(json.dumps(response))
    for index, success in successes:
        delta = len(json.dumps(success)) - len(json.dumps(results[index]))
        if size + delta > OUTPUT_BYTES:
            truncated = True
            continue
        results[index] = success
        size += delta
    response['truncated'] = truncated
    return response


def _edit_file(workspace, path: str) -> tuple[str, Path, os.stat_result]:
    name, target = _project_path(workspace, path)
    if workspace.root.joinpath(*PureWindowsPath(path).parts) != target:
        raise ValueError('Text replacement requires a workspace path without links.')
    return name, target, _single_link_file(target)


def _text_snapshot(target: Path, original: os.stat_result) -> bytes:
    with target.open('rb') as stream:
        if not _same_file_version(original, os.fstat(stream.fileno())):
            raise ValueError('The file changed while opening it.')
        data = stream.read(MAX_BYTES + 1)
    if len(data) > MAX_BYTES or b'\0' in data:
        raise ValueError('Select a UTF-8 text file up to 128 KiB.')
    return data


def _text_edit(before: bytes, old_text: str, new_text: str) -> bytes:
    bom = BOM_UTF8 if before.startswith(BOM_UTF8) else b''
    text = before[len(bom):].decode('utf-8')
    if '\r\n' in text and '\n' not in text.replace('\r\n', ''):
        old_text, new_text = (
            block.replace('\r\n', '\n').replace('\n', '\r\n') for block in (old_text, new_text)
        )
    position = text.find(old_text)
    if position < 0:
        raise ValueError('The old text was not found.')
    if text.find(old_text, position + 1) >= 0:
        raise ValueError('The old text matches more than once.')
    after = bom + (text[:position] + new_text + text[position + len(old_text):]).encode('utf-8')
    if len(after) > MAX_BYTES:
        raise ValueError('The edited file would exceed 128 KiB.')
    return after


def _edit_diff(name: str, before: bytes, after: bytes) -> tuple[str, bool]:
    diff = bytearray()
    for row in unified_diff(before.decode('utf-8-sig').splitlines(keepends=True),
                            after.decode('utf-8-sig').splitlines(keepends=True),
                            fromfile=f'a/{name}', tofile=f'b/{name}'):
        if not row.endswith('\n'):
            row += '\n\\ No newline at end of file\n'
        encoded = row.encode('utf-8')
        space = OUTPUT_BYTES - len(diff)
        diff.extend(encoded[:space])
        if len(encoded) > space:
            return diff.decode('utf-8', errors='ignore'), True
    return diff.decode('utf-8'), False


def _commit_text_edit(workspace, path: str, target: Path, original: os.stat_result,
                      before: bytes, after: bytes, backup_dir: Path | None) -> str:
    if backup_dir is None:
        raise ValueError('File edit backups are not configured on this server.')
    if (not backup_dir.is_absolute() or backup_dir.resolve() != backup_dir
            or (backup_dir.is_relative_to(workspace.root) and not workspace.is_protected(backup_dir))):
        raise ValueError('File edit backups require a private state directory outside the workspace.')
    backup_dir.mkdir(exist_ok=True)
    if backup_dir.lstat().st_file_attributes & stat.FILE_ATTRIBUTE_REPARSE_POINT:
        raise ValueError('File edit backups cannot use a reparse point.')
    backup = Path(tempfile.mkdtemp(prefix=f'{datetime.now(UTC):%Y%m%d}-', dir=backup_dir))
    try:
        saved = backup / 'original'
        _copy_file(target, saved, original)
        saved_info = _regular_file(saved)
        if _text_snapshot(saved, saved_info) != before:
            raise ValueError('The file changed while creating its backup.')
        with tempfile.TemporaryDirectory(prefix='.gemini-edit-', dir=target.parent,
                                         ignore_cleanup_errors=True) as staging:
            staged = Path(staging) / 'replacement'
            _copy_file(saved, staged, saved_info)
            # Truncate only the default NTFS stream so the native copy retains other streams.
            with staged.open('r+b') as stream:
                stream.write(after)
                stream.truncate()
                stream.flush()
                os.fsync(stream.fileno())
            # Recheck the path, file identity and exact bytes immediately before the atomic replacement.
            _, current, info = _edit_file(workspace, path)
            if (current != target or not _same_file_version(original, info)
                    or _text_snapshot(current, info) != before):
                raise ValueError('The file changed before the edit could be applied.')
            os.replace(staged, target)
    except (OSError, ValueError):
        shutil.rmtree(backup)
        raise
    return backup.name


def _patch_name(header: str, prefix: str) -> str | None:
    name = header.partition('\t')[0].rstrip('\r')
    if name == '/dev/null':
        return None
    if not name.startswith(prefix) or '\\' in name or not name[len(prefix):]:
        raise ValueError('Use a/ and b/ paths with forward slashes in unified patch headers.')
    return name[len(prefix):]


def _clean_patch(workspace, data: str) -> tuple[bytes, list[str]]:
    if not data or '\0' in data or len(data.encode('utf-8')) > MAX_BYTES:
        raise ValueError('Provide a UTF-8 unified text patch up to 128 KiB.')
    lines = data.removesuffix('\n').split('\n')
    offset = 0
    paths: list[str] = []
    clean: list[str] = []
    while offset < len(lines):
        if lines[offset].startswith('diff --git '):
            offset += 1
            if offset < len(lines) and lines[offset].rstrip('\r') == 'new file mode 100644':
                offset += 1
            if offset < len(lines) and re.fullmatch(r'index [0-9a-f]+\.\.[0-9a-f]+(?: 100(?:644|755))?',
                                                    lines[offset].rstrip('\r')):
                offset += 1
        if (offset + 1 >= len(lines) or not lines[offset].startswith('--- ')
                or not lines[offset + 1].startswith('+++ ')):
            raise ValueError('Only unified text patches for file additions and edits are supported.')
        old = _patch_name(lines[offset][4:], 'a/')
        new = _patch_name(lines[offset + 1][4:], 'b/')
        if new is None or (old is not None and old != new):
            raise ValueError('Use the same old and new path for edits, or /dev/null for an addition.')
        name, target = _project_path(workspace, new)
        requested = workspace.root.joinpath(*PureWindowsPath(new).parts)
        if (name == '.' or requested != target or target.is_symlink()
                or target.exists() != (old is not None) or (old is not None and not target.is_file())):
            raise ValueError('Patch paths must refer to new or existing regular workspace files without links.')
        if name.casefold() in (part.casefold() for part in paths):
            raise ValueError('Include one patch section per file.')
        paths.append(name)
        crlf = False
        if old is not None:
            with target.open('rb') as stream:
                sample = stream.read(8192)
            # shortcut: infer CRLF from the first 8 KiB, use native hunks for mixed endings.
            crlf = b'\r\n' in sample and b'\n' not in sample.replace(b'\r\n', b'')
        # Rebuild headers so Git receives only the workspace paths already validated above.
        clean.extend((f'--- a/{name}\t' if old is not None else '--- /dev/null', f'+++ b/{name}\t'))
        offset += 2
        hunk_count = 0
        while offset < len(lines) and (match := HUNK.fullmatch(lines[offset].rstrip('\r'))):
            clean.append(lines[offset].rstrip('\r'))
            offset += 1
            hunk_count += 1
            old_left, new_left = (int(size) if size is not None else 1 for size in match.groups())
            while old_left or new_left:
                if offset >= len(lines) or lines[offset][:1] not in (' ', '+', '-'):
                    raise ValueError('The patch hunk is incomplete.')
                line = lines[offset]
                old_left -= line[0] != '+'
                new_left -= line[0] != '-'
                if min(old_left, new_left) < 0:
                    raise ValueError('The patch hunk has incorrect line counts.')
                offset += 1
                no_newline = offset < len(lines) and lines[offset].rstrip('\r') == r'\ No newline at end of file'
                if crlf and not no_newline and not line.endswith('\r'):
                    line += '\r'
                clean.append(line)
                if no_newline:
                    clean.append(lines[offset].rstrip('\r'))
                    offset += 1
        if not hunk_count:
            raise ValueError('Each patch section must contain a unified text hunk.')
    return ('\n'.join(clean) + '\n').encode('utf-8'), paths


def _git_pointer(pointer: Path, prefix: bytes = b'') -> Path:
    if pointer.resolve() != pointer or not pointer.is_file():
        raise ValueError('Git diff requires regular Git worktree pointers.')
    with pointer.open('rb') as stream:
        raw = stream.read(4097)
    data = raw.rstrip(b'\r\n')
    if (len(raw) > 4096 or len(data) <= len(prefix) or not data.startswith(prefix)
            or any(marker in data for marker in (b'\r', b'\n', b'\0'))):
        raise ValueError('Git diff requires valid Git worktree pointers.')
    return Path(os.path.abspath(pointer.parent / os.fsdecode(data[len(prefix):])))


def _git_directories(workspace) -> tuple[Path, Path]:
    metadata = workspace.root / '.git'
    git_dir = getattr(workspace, 'git_dir', None)
    common_dir = getattr(workspace, 'common_git_dir', None)
    if git_dir is None and common_dir is None:
        if not metadata.is_dir() or metadata.resolve() != metadata:
            raise ValueError('Git diff requires a Git repository rooted at the workspace.')
        if (metadata / 'commondir').exists():
            raise ValueError('Git diff requires repository metadata stored inside the workspace.')
        return metadata, metadata

    if (git_dir is None or common_dir is None or git_dir.parent != common_dir / 'worktrees'
            or not git_dir.is_dir() or git_dir.resolve() != git_dir
            or not common_dir.is_dir() or common_dir.resolve() != common_dir
            or _git_pointer(metadata, b'gitdir: ') != git_dir
            or _git_pointer(git_dir / 'commondir') != common_dir
            or _git_pointer(git_dir / 'gitdir') != metadata):
        raise ValueError('Git diff requires the registered Git worktree metadata.')
    return git_dir, common_dir


def register_project_tools(server, workspace, workspace_for=None, *, backup_dir: Path | None = None,
                           absolute_workspace_for=None):
    def select_workspace(task_id, project_id, *, write=False):
        if workspace_for is not None:
            return workspace_for(task_id, project_id, write=write)
        if task_id is not None or project_id is not None:
            raise ValueError('This server does not have task or project workspaces configured.')
        return nullcontext(workspace)

    @contextmanager
    def select_file(path, task_id, project_id, *, write=False):
        absolute = PureWindowsPath(path)
        if (absolute_workspace_for is not None and task_id is None and project_id is None
                and absolute.is_absolute() and re.fullmatch(r'[A-Za-z]:', absolute.drive)):
            if any(part.casefold() in PROTECTED for part in absolute.parts[1:]):
                raise ValueError('Project tools cannot access service or Git metadata.')
            with absolute_workspace_for(path, write=write) as location:
                yield location
        else:
            with select_workspace(task_id, project_id, write=write) as selected:
                yield selected, path

    @server.tool(annotations=READ_ONLY)
    def project_info(task_id: str | None = None, project_id: str | None = None) -> dict:
        """Get the configured workspace and short excerpts of its root instructions and project manifests."""
        context = {}
        with select_workspace(task_id, project_id) as selected:
            for name in CONTEXT_FILES:
                try:
                    _, target = _project_path(selected, name)
                    if target.is_file():
                        with target.open('rb') as stream:
                            excerpt = stream.read(4097)
                        context[name] = excerpt[:4096].decode('utf-8-sig', errors='replace')
                        if len(excerpt) > 4096:
                            context[name] += '\n[excerpt truncated]'
                except (OSError, ValueError):
                    continue
            return {'root': str(selected.root), 'context': context}

    @server.tool(annotations=READ_ONLY)
    def read_lines(path: str, start: int = 1, end: int | None = None,
                   task_id: str | None = None, project_id: str | None = None) -> dict:
        """Read UTF-8 text by inclusive one-based line numbers. Returns at most 200 lines per call."""
        with select_workspace(task_id, project_id) as selected:
            name, target = _project_path(selected, path)
            lines = _read_numbered_lines(target, start, end)
        return {'path': name, 'lines': lines}

    @server.tool(annotations=READ_ONLY)
    def read_files_batch(files: list[FileLineRange], task_id: str | None = None,
                         project_id: str | None = None) -> dict:
        """Read 1–16 files with inclusive ranges of up to 200 lines each.

        Returns ordered per-file lines or errors within a 32 KiB response budget.
        Each range is limited to the first 1 MiB of its file. Absolute local paths require
        local file access to be enabled and no task or project selection.
        """
        if not 1 <= len(files) <= MAX_BATCH_FILES:
            raise ValueError('Provide between 1 and 16 workspace files.')
        return _batch_lines(files, lambda path: select_file(path, task_id, project_id))

    @server.tool(annotations=READ_ONLY)
    def search_code(query: str, path: str = '.', regex: bool = False, limit: int = 50,
                    task_id: str | None = None, project_id: str | None = None) -> dict:
        """Search workspace text files. Uses literal text unless regex is true. Honors ignore rules."""
        if not query.strip() or any(char in query for char in '\r\n\0') or len(query) > 1000:
            raise ValueError('Provide a non-empty search query of at most 1000 characters on one line.')
        if not 1 <= limit <= 100:
            raise ValueError('Use a search limit from 1 to 100.')
        with select_workspace(task_id, project_id) as selected:
            name, _ = _project_path(selected, path)
            rg = _rg_executable()
            if rg:
                command = [rg, '--no-config', '--no-require-git', '--no-follow', '--null', '--color=never',
                           '--no-heading', '--line-number', '--with-filename', '--max-columns=300',
                           '--max-columns-preview', '--glob=!.git', '--glob=!.local', '--max-count', str(limit + 1)]
                if not regex:
                    command.append('--fixed-strings')
                command.extend(('-e', query, '--', name))
            else:
                command = [_git_executable(), '-c', 'core.fsmonitor=false', 'grep', '--no-index',
                           '--exclude-standard', '--no-textconv', '--color=never', '-znI',
                           '-E' if regex else '-F', '-e', query, '--']
                if name != '.':
                    command.append(f':(top,literal){name}')
                command.extend((':(exclude,icase,glob)**/.git/**', ':(exclude,icase,glob)**/.local/**'))
            code, output, _ = _run(command, selected.root, env=_git_environment(outside_repo=True))
            if code > 1:
                raise ValueError('Search failed. Check the search expression and workspace path.')
            truncated = len(output) > OUTPUT_BYTES
            if truncated:
                output = output[:OUTPUT_BYTES].rpartition(b'\n')[0]
            matches: list[dict[str, str | int]] = []
            for result in output.split(b'\n'):
                raw_path, has_path, rest = result.partition(b'\0')
                raw_number, _, raw_text = rest.partition(b':' if rg else b'\0')
                if not has_path or not raw_number.isdigit():
                    continue
                try:
                    result_path, _ = _project_path(selected, raw_path.decode('utf-8'))
                except (OSError, ValueError):
                    continue
                if len(matches) == limit:
                    truncated = True
                    break
                matches.append({'path': result_path, 'line': int(raw_number),
                                'text': raw_text.rstrip(b'\r').decode('utf-8', errors='replace')[:300]})
        return {'matches': matches, 'truncated': truncated}

    @server.tool(annotations={'readOnlyHint': False, 'idempotentHint': False,
                              'destructiveHint': True, 'openWorldHint': False})
    def apply_patch(patch: str, task_id: str | None = None, project_id: str | None = None) -> dict:
        """Apply a unified text patch using a/ and b/ paths. Supports additions and edits."""
        with select_workspace(task_id, project_id, write=True) as selected, WORKSPACE_WRITE_LOCK:
            data, paths = _clean_patch(selected, patch)
            code, _, error = _run([_git_executable(), 'apply', '--whitespace=nowarn', '-p1', '-'],
                                  selected.root, data=data, env=_git_environment(outside_repo=True))
            if code:
                raise ValueError(error.decode('utf-8', errors='replace').strip() or 'Git rejected the patch.')
        return {'paths': paths}

    @server.tool(annotations={'readOnlyHint': False, 'idempotentHint': False,
                              'destructiveHint': True, 'openWorldHint': False})
    def replace_text_block(path: str, old_text: str, new_text: str, preview: StrictBool = True,
                           task_id: str | None = None, project_id: str | None = None) -> dict:
        """Preview or replace one unique literal block in a UTF-8 file.

        Homogeneous CRLF files accept LF in the supplied blocks. Set preview=false to apply
        with a backup. The diff is limited to 32 KiB. Absolute local paths require local
        file access to be enabled and no task or project selection.
        """
        if (not old_text or '\0' in old_text or '\0' in new_text
                or max(len(old_text.encode('utf-8')), len(new_text.encode('utf-8'))) > MAX_BYTES):
            raise ValueError('Provide non-empty old text and replacement UTF-8 text up to 128 KiB each.')
        lock = nullcontext() if preview else WORKSPACE_WRITE_LOCK
        with select_file(path, task_id, project_id, write=not preview) as (selected, selected_path), lock:
            name, target, original = _edit_file(selected, selected_path)
            if selected_path != path and Path(path) != target:
                raise ValueError('Text replacement requires a local path without links.')
            before = _text_snapshot(target, original)
            after = _text_edit(before, old_text, new_text)
            diff, truncated = _edit_diff(name, before, after)
            result = {'path': str(target) if selected_path != path else name, 'diff': diff, 'truncated': truncated}
            if preview:
                return {**result, 'status': 'preview'}
            if before == after:
                return {**result, 'status': 'unchanged'}
            backup_id = _commit_text_edit(selected, selected_path, target, original, before, after, backup_dir)
            return {**result, 'status': 'applied', 'backup_id': backup_id}

    @server.tool(annotations=READ_ONLY)
    def git_diff(path: str = '.', staged: bool = False, task_id: str | None = None,
                 project_id: str | None = None) -> dict:
        """Show tracked worktree changes or staged changes for a path in the workspace Git repository."""
        with select_workspace(task_id, project_id) as selected:
            name, _ = _project_path(selected, path)
            git_dir, common_dir = _git_directories(selected)
            objects = common_dir / 'objects'
            if objects.resolve() != objects or (objects / 'info/alternates').exists():
                raise ValueError('Git diff requires object storage inside the repository metadata.')
            git = _git_executable()
            config_environment = _git_environment(outside_repo=True)
            for config in (common_dir / 'config', git_dir / 'config.worktree'):
                if not config.exists():
                    continue
                if config.resolve() != config or not config.is_file():
                    raise ValueError('Git diff requires regular repository config inside the Git metadata.')
                code, _, _ = _run([git, 'config', '--file', str(config), '--no-includes', '--name-only',
                                   '--get-regexp', r'^(filter\.|include\.|includeif\.)'],
                                  selected.root, env=config_environment)
                if code != 1:
                    raise ValueError('Git diff is unavailable with Git config includes or external content filters.')
            environment = {**_git_environment(), 'GIT_COMMON_DIR': str(common_dir)}
            base = [git, '-c', 'core.fsmonitor=false', '-c', 'core.quotePath=false',
                    f'--git-dir={git_dir}', f'--work-tree={selected.root}']
            scope = ['--']
            if name != '.':
                scope.append(f':(top,literal){name}')
            scope.append(':(exclude,icase,glob)**/.local/**')
            if not staged:
                # Git for Windows can read tracked files through a replaced directory junction.
                limit = 8 * 1024 * 1024
                code, tracked, _ = _run([*base, 'ls-files', '-z', *scope], selected.root,
                                        env=environment, output_limit=limit)
                if code or len(tracked) > limit:
                    raise ValueError('Git could not verify the tracked paths. Narrow the diff to a subdirectory.')
                for item in tracked.split(b'\0')[:-1]:
                    _project_path(selected, item.decode('utf-8'))
            command = [*base, 'diff', '--no-ext-diff', '--no-textconv', '--no-color', '--no-renames',
                       '--ignore-submodules=all', '--src-prefix=a/', '--dst-prefix=b/']
            if staged:
                command.append('--cached')
            code, output, _ = _run([*command, *scope], selected.root, env=environment)
            if code:
                raise ValueError('Git could not read the repository diff.')
        return {'diff': output[:OUTPUT_BYTES].decode('utf-8', errors='replace'),
                'truncated': len(output) > OUTPUT_BYTES}

    return git_diff
