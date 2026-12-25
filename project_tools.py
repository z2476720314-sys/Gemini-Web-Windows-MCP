import hashlib
import json
import os
import re
import shutil
import stat
import subprocess
import tempfile
from codecs import BOM_UTF8
from contextlib import contextmanager, nullcontext, suppress
from datetime import UTC, datetime
from difflib import unified_diff
from pathlib import Path, PurePosixPath, PureWindowsPath
from threading import Lock

from pydantic import StrictBool
from typing_extensions import NotRequired, TypedDict

from local_file_ops import _copy_file, _delete_file, _move_file, _regular_file, _same_file_version, _sha256_file

WORKSPACE_WRITE_LOCK = Lock()
MAX_BYTES = 128 * 1024
OUTPUT_BYTES = 32 * 1024
MAX_BATCH_FILES = 16
MAX_BATCH_SCAN_BYTES = 1024 * 1024
MAX_EDIT_BLOCKS = 32
MAX_STAT_FILES = 32
MAX_GLOB_LIMIT = 500
BATCH_OUTPUT_ERROR = 'The batch output exceeds 32 KiB. Request fewer lines.'
CONTEXT_FILES = ('AGENTS.md', 'README.md', 'pyproject.toml', 'requirements.txt',
                 'package.json', 'go.mod', 'Cargo.toml')
PROTECTED = {'.git', '.local'}
READ_ONLY = {'readOnlyHint': True, 'idempotentHint': True, 'openWorldHint': False}
MUTATING = {'readOnlyHint': False, 'idempotentHint': False, 'destructiveHint': True, 'openWorldHint': False}
HUNK = re.compile(r'@@ -[0-9]+(?:,([0-9]+))? \+[0-9]+(?:,([0-9]+))? @@.*')
BACKUP_ID = re.compile(r'^(?:[0-9]{8}|del)-[A-Za-z0-9_-]+$')


class FileLineRange(TypedDict):
    path: str
    start: NotRequired[int]
    end: NotRequired[int | None]


class TextEditBlock(TypedDict):
    old_text: str
    new_text: str


class LineOutputLimit(ValueError):
    pass


def _executable(name: str, installed_paths: tuple[str, ...]) -> str | None:
    for item in (*installed_paths, shutil.which(name)):
        if item and Path(item).is_absolute() and Path(item).is_file():
            return item
    return None


def _git_executable() -> str:
    program_files = os.environ.get('ProgramFiles', 'C:/Program Files')
    executable = _executable('git', (f'{program_files}/Git/cmd/git.exe',))
    if not executable:
        raise FileNotFoundError('Git is required. Install Git for Windows or add it to PATH.')
    return executable


def _rg_executable() -> str | None:
    return _executable('rg', ())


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


def _line_ending_kind(sample: bytes) -> str:
    has_crlf = b'\r\n' in sample
    has_lf = b'\n' in sample.replace(b'\r\n', b'')
    if has_crlf and has_lf:
        return 'mixed'
    if has_crlf:
        return 'crlf'
    if has_lf:
        return 'lf'
    return 'none'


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


def _text_edits(before: bytes, edits: list[TextEditBlock]) -> bytes:
    if not 1 <= len(edits) <= MAX_EDIT_BLOCKS:
        raise ValueError(f'Provide between 1 and {MAX_EDIT_BLOCKS} edit blocks.')
    bom = BOM_UTF8 if before.startswith(BOM_UTF8) else b''
    text = before[len(bom):].decode('utf-8')
    homogeneous_crlf = '\r\n' in text and '\n' not in text.replace('\r\n', '')

    spans: list[tuple[int, int, str]] = []
    single = len(edits) == 1
    for index, edit in enumerate(edits):
        old_text = edit['old_text']
        new_text = edit['new_text']
        if (not old_text or '\0' in old_text or '\0' in new_text
                or max(len(old_text.encode('utf-8')), len(new_text.encode('utf-8'))) > MAX_BYTES):
            raise ValueError('Provide non-empty old text and replacement UTF-8 text up to 128 KiB each.')
        if homogeneous_crlf:
            old_text, new_text = (
                block.replace('\r\n', '\n').replace('\n', '\r\n') for block in (old_text, new_text)
            )
        position = text.find(old_text)
        if position < 0:
            raise ValueError('The old text was not found.' if single else f'Edit #{index}: the old text was not found.')
        if text.find(old_text, position + 1) >= 0:
            raise ValueError(
                'The old text matches more than once.' if single else f'Edit #{index}: the old text matches more than once.'
            )
        spans.append((position, position + len(old_text), new_text))

    spans.sort(key=lambda item: item[0])
    for prev, curr in zip(spans, spans[1:]):
        if prev[1] > curr[0]:
            raise ValueError('Edit blocks overlap in the source file.')

    updated = text
    for start, end, replacement in reversed(spans):
        updated = updated[:start] + replacement + updated[end:]
    after = bom + updated.encode('utf-8')
    if len(after) > MAX_BYTES:
        raise ValueError('The edited file would exceed 128 KiB.')
    return after


def _text_edit(before: bytes, old_text: str, new_text: str) -> bytes:
    return _text_edits(before, [{'old_text': old_text, 'new_text': new_text}])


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


def _validate_backup_dir(workspace, backup_dir: Path | None, *, must_exist: bool = False) -> Path:
    if backup_dir is None:
        raise ValueError('File edit backups are not configured on this server.')
    if (not backup_dir.is_absolute() or backup_dir.resolve() != backup_dir
            or (workspace is not None and backup_dir.is_relative_to(workspace.root)
                and not workspace.is_protected(backup_dir))):
        raise ValueError('File edit backups require a private state directory outside the workspace.')
    if must_exist:
        if not backup_dir.is_dir():
            raise ValueError('No file backups exist on this server.')
    else:
        backup_dir.mkdir(exist_ok=True)
    if backup_dir.lstat().st_file_attributes & stat.FILE_ATTRIBUTE_REPARSE_POINT:
        raise ValueError('File edit backups cannot use a reparse point.')
    return backup_dir


def _commit_text_edit(workspace, path: str, target: Path, original: os.stat_result,
                      before: bytes, after: bytes, backup_dir: Path | None) -> str:
    validated_dir = _validate_backup_dir(workspace, backup_dir)
    backup = Path(tempfile.mkdtemp(prefix=f'{datetime.now(UTC):%Y%m%d}-', dir=validated_dir))
    try:
        saved = backup / 'original'
        _copy_file(target, saved, original)
        saved_info = _regular_file(saved)
        if _text_snapshot(saved, saved_info) != before:
            raise ValueError('The file changed while creating its backup.')
        meta = {
            'action': 'edit',
            'target': str(target),
            'sha256_before': hashlib.sha256(before).hexdigest(),
            'sha256_after': hashlib.sha256(after).hexdigest(),
            'created_at': datetime.now(UTC).isoformat(),
        }
        (backup / 'meta.json').write_text(json.dumps(meta, ensure_ascii=False), encoding='utf-8')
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


def _validate_patch_path(workspace, raw_path: str, *, must_exist: bool) -> tuple[str, Path]:
    name, target = _project_path(workspace, raw_path)
    requested = workspace.root.joinpath(*PureWindowsPath(raw_path).parts)
    if name == '.' or requested != target or target.is_symlink():
        raise ValueError('Patch paths must refer to regular workspace files without links.')
    if target.exists() != must_exist:
        raise ValueError('Patch paths must match existing or new workspace files as declared.')
    if must_exist:
        _single_link_file(target)
    return name, target


def _clean_patch(workspace, data: str) -> tuple[bytes, list[str]]:
    if not data or '\0' in data or len(data.encode('utf-8')) > MAX_BYTES:
        raise ValueError('Provide a UTF-8 unified text patch up to 128 KiB.')
    lines = data.removesuffix('\n').split('\n')
    offset = 0
    paths: list[str] = []
    seen_casefold: set[str] = set()
    clean: list[str] = []

    def record_path(item: str) -> None:
        key = item.casefold()
        if key in seen_casefold:
            raise ValueError('Include one patch section per file path.')
        seen_casefold.add(key)
        paths.append(item)

    while offset < len(lines):
        diff_old: str | None = None
        diff_new: str | None = None
        deleted_mode = False
        rename_from: str | None = None
        rename_to: str | None = None

        if lines[offset].startswith('diff --git '):
            header_line = lines[offset].rstrip('\r')
            match = re.fullmatch(r'diff --git a/(.+?) b/(.+)', header_line)
            if match:
                diff_old, diff_new = match.group(1), match.group(2)
            offset += 1
            while offset < len(lines):
                stripped = lines[offset].rstrip('\r')
                if stripped in ('new file mode 100644', 'new file mode 100755'):
                    offset += 1
                elif stripped in ('deleted file mode 100644', 'deleted file mode 100755'):
                    deleted_mode = True
                    offset += 1
                elif re.fullmatch(r'old mode 100(?:644|755)|new mode 100(?:644|755)', stripped):
                    offset += 1
                elif re.fullmatch(r'similarity index [0-9]{1,3}%', stripped):
                    offset += 1
                elif stripped.startswith('rename from '):
                    rename_from = stripped[len('rename from '):]
                    offset += 1
                elif stripped.startswith('rename to '):
                    rename_to = stripped[len('rename to '):]
                    offset += 1
                elif re.fullmatch(r'index [0-9a-f]+\.\.[0-9a-f]+(?: 100(?:644|755))?', stripped):
                    offset += 1
                else:
                    break

        has_unified = (offset + 1 < len(lines) and lines[offset].startswith('--- ')
                       and lines[offset + 1].startswith('+++ '))
        unified_old = _patch_name(lines[offset][4:], 'a/') if has_unified else None
        unified_new = _patch_name(lines[offset + 1][4:], 'b/') if has_unified else None

        # Pure rename without content hunks (or followed immediately by a separate unified section)
        if (rename_from is not None and rename_to is not None
                and not (has_unified and unified_old == rename_from and unified_new == rename_to)):
            if '\\' in rename_from or '\\' in rename_to:
                raise ValueError('Use forward slashes in rename headers.')
            old_name, _ = _validate_patch_path(workspace, rename_from, must_exist=True)
            new_name, _ = _validate_patch_path(workspace, rename_to, must_exist=False)
            record_path(old_name)
            record_path(new_name)
            clean.extend((f'diff --git a/{old_name} b/{new_name}',
                          f'rename from {old_name}', f'rename to {new_name}'))
            continue

        # Empty-file deletion without content hunks (or followed immediately by a separate unified section)
        if (deleted_mode and diff_old is not None and diff_old == diff_new
                and not (has_unified and unified_old == diff_old and unified_new is None)):
            if '\\' in diff_old:
                raise ValueError('Use forward slashes in diff headers.')
            old_name, old_target = _validate_patch_path(workspace, diff_old, must_exist=True)
            if old_target.stat().st_size != 0:
                raise ValueError('Non-empty file deletions must include unified removal hunks.')
            record_path(old_name)
            clean.extend((f'diff --git a/{old_name} b/{old_name}', 'deleted file mode 100644'))
            continue

        if not has_unified:
            raise ValueError('Only unified text patches for file additions, edits, deletions, and renames are supported.')

        old = _patch_name(lines[offset][4:], 'a/')
        new = _patch_name(lines[offset + 1][4:], 'b/')
        if old is None and new is None:
            raise ValueError('Patch section cannot have /dev/null for both old and new paths.')

        crlf = False
        if old is None:
            # Addition
            assert new is not None
            new_name, _ = _validate_patch_path(workspace, new, must_exist=False)
            record_path(new_name)
            clean.extend(('--- /dev/null', f'+++ b/{new_name}\t'))
        elif new is None:
            # Deletion
            old_name, old_target = _validate_patch_path(workspace, old, must_exist=True)
            record_path(old_name)
            with old_target.open('rb') as stream:
                sample = stream.read(8192)
            crlf = b'\r\n' in sample and b'\n' not in sample.replace(b'\r\n', b'')
            clean.extend((f'diff --git a/{old_name} b/{old_name}', 'deleted file mode 100644',
                          f'--- a/{old_name}\t', '+++ /dev/null'))
        elif old == new:
            # Edit
            name, target = _validate_patch_path(workspace, new, must_exist=True)
            record_path(name)
            with target.open('rb') as stream:
                sample = stream.read(8192)
            crlf = b'\r\n' in sample and b'\n' not in sample.replace(b'\r\n', b'')
            clean.extend((f'--- a/{name}\t', f'+++ b/{name}\t'))
        else:
            # Rename with edits
            old_name, old_target = _validate_patch_path(workspace, old, must_exist=True)
            new_name, _ = _validate_patch_path(workspace, new, must_exist=False)
            record_path(old_name)
            record_path(new_name)
            with old_target.open('rb') as stream:
                sample = stream.read(8192)
            crlf = b'\r\n' in sample and b'\n' not in sample.replace(b'\r\n', b'')
            clean.extend((f'diff --git a/{old_name} b/{new_name}',
                          f'rename from {old_name}', f'rename to {new_name}',
                          f'--- a/{old_name}\t', f'+++ b/{new_name}\t'))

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
        raise ValueError('Git tools require regular Git worktree pointers.')
    with pointer.open('rb') as stream:
        raw = stream.read(4097)
    data = raw.rstrip(b'\r\n')
    if (len(raw) > 4096 or len(data) <= len(prefix) or not data.startswith(prefix)
            or any(marker in data for marker in (b'\r', b'\n', b'\0'))):
        raise ValueError('Git tools require valid Git worktree pointers.')
    return Path(os.path.abspath(pointer.parent / os.fsdecode(data[len(prefix):])))


def _git_directories(workspace) -> tuple[Path, Path]:
    metadata = workspace.root / '.git'
    git_dir = getattr(workspace, 'git_dir', None)
    common_dir = getattr(workspace, 'common_git_dir', None)
    if git_dir is None and common_dir is None:
        if not metadata.is_dir() or metadata.resolve() != metadata:
            raise ValueError('Git tools require a Git repository rooted at the workspace.')
        if (metadata / 'commondir').exists():
            raise ValueError('Git tools require repository metadata stored inside the workspace.')
        return metadata, metadata

    if (git_dir is None or common_dir is None or git_dir.parent != common_dir / 'worktrees'
            or not git_dir.is_dir() or git_dir.resolve() != git_dir
            or not common_dir.is_dir() or common_dir.resolve() != common_dir
            or _git_pointer(metadata, b'gitdir: ') != git_dir
            or _git_pointer(git_dir / 'commondir') != common_dir
            or _git_pointer(git_dir / 'gitdir') != metadata):
        raise ValueError('Git tools require the registered Git worktree metadata.')
    return git_dir, common_dir


def _git_repo_context(selected) -> tuple[list[str], dict[str, str]]:
    git_dir, common_dir = _git_directories(selected)
    objects = common_dir / 'objects'
    if objects.resolve() != objects or (objects / 'info/alternates').exists():
        raise ValueError('Git tools require object storage inside the repository metadata.')
    git = _git_executable()
    config_environment = _git_environment(outside_repo=True)
    for config in (common_dir / 'config', git_dir / 'config.worktree'):
        if not config.exists():
            continue
        if config.resolve() != config or not config.is_file():
            raise ValueError('Git tools require regular repository config inside the Git metadata.')
        code, _, _ = _run([git, 'config', '--file', str(config), '--no-includes', '--name-only',
                           '--get-regexp', r'^(filter\.|include\.|includeif\.)'],
                          selected.root, env=config_environment)
        if code != 1:
            raise ValueError('Git tools are unavailable with Git config includes or external content filters.')
    environment = {**_git_environment(), 'GIT_COMMON_DIR': str(common_dir)}
    base = [git, '-c', 'core.fsmonitor=false', '-c', 'core.quotePath=false',
            f'--git-dir={git_dir}', f'--work-tree={selected.root}']
    return base, environment


def _parse_porcelain_v2(raw: bytes) -> dict:
    branch: dict[str, str | int] = {}
    staged: list[dict[str, str]] = []
    unstaged: list[dict[str, str]] = []
    untracked: list[str] = []
    conflicts: list[dict[str, str]] = []

    tokens = raw.split(b'\0')
    idx = 0
    while idx < len(tokens):
        entry = tokens[idx].decode('utf-8', errors='replace')
        idx += 1
        if not entry:
            continue
        if entry.startswith('# branch.head '):
            branch['head'] = entry[14:]
        elif entry.startswith('# branch.oid '):
            branch['oid'] = entry[13:]
        elif entry.startswith('# branch.upstream '):
            branch['upstream'] = entry[18:]
        elif entry.startswith('# branch.ab '):
            parts = entry[12:].split()
            if len(parts) == 2 and parts[0].startswith('+') and parts[1].startswith('-'):
                branch['ahead'] = int(parts[0][1:])
                branch['behind'] = int(parts[1][1:])
        elif entry.startswith('1 '):
            parts = entry.split(' ', 8)
            if len(parts) == 9:
                xy, rel_path = parts[1], parts[8]
                if xy[0] != '.':
                    staged.append({'status': xy[0], 'path': rel_path})
                if xy[1] != '.':
                    unstaged.append({'status': xy[1], 'path': rel_path})
        elif entry.startswith('2 '):
            parts = entry.split(' ', 9)
            orig_path = tokens[idx].decode('utf-8', errors='replace') if idx < len(tokens) else ''
            idx += 1
            if len(parts) == 10:
                xy, rel_path = parts[1], parts[9]
                if xy[0] != '.':
                    staged.append({'status': xy[0], 'path': rel_path, 'orig_path': orig_path})
                if xy[1] != '.':
                    unstaged.append({'status': xy[1], 'path': rel_path, 'orig_path': orig_path})
        elif entry.startswith('u '):
            parts = entry.split(' ', 10)
            if len(parts) == 11:
                conflicts.append({'status': parts[1], 'path': parts[10]})
        elif entry.startswith('? '):
            untracked.append(entry[2:])

    return {
        'branch': branch,
        'staged': staged,
        'unstaged': unstaged,
        'untracked': untracked,
        'conflicts': conflicts,
        'clean': not (staged or unstaged or untracked or conflicts),
    }




def _parse_git_blame_porcelain(raw: bytes) -> list[dict]:
    lines = raw.decode('utf-8', errors='replace').splitlines()
    entries: list[dict] = []
    commit_meta: dict[str, dict[str, str]] = {}
    idx = 0
    while idx < len(lines):
        header = lines[idx]
        idx += 1
        parts = header.split()
        if len(parts) < 3 or len(parts[0]) != 40 or not parts[2].isdigit():
            continue
        sha = parts[0]
        final_line = int(parts[2])
        meta = commit_meta.setdefault(sha, {'author': '', 'date': '', 'summary': ''})
        text_line = ''
        while idx < len(lines):
            row = lines[idx]
            idx += 1
            if row.startswith('\t'):
                text_line = row[1:]
                break
            if row.startswith('author '):
                meta['author'] = row[7:]
            elif row.startswith('author-time '):
                try:
                    ts = int(row[12:].strip())
                    meta['date'] = datetime.fromtimestamp(ts, UTC).isoformat()
                except ValueError:
                    pass
            elif row.startswith('summary '):
                meta['summary'] = row[8:]
        uncommitted = sha == '0' * 40
        entries.append({
            'line': final_line,
            'sha': sha,
            'short_sha': 'uncommitted' if uncommitted else sha[:8],
            'author': meta['author'],
            'date': meta['date'],
            'summary': meta['summary'],
            'text': text_line[:300],
        })
    return entries


def register_project_tools(server, workspace, workspace_for=None, *, backup_dir: Path | None = None,
                           absolute_workspace_for=None, snapshots=None):
    def track(label, *paths, root=None):
        return snapshots.track(label, paths, root=root) if snapshots is not None else nullcontext()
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

    @contextmanager
    def select_backup_target(target_abs: Path, task_id, project_id):
        if task_id is not None or project_id is not None:
            with select_workspace(task_id, project_id, write=True) as selected:
                if not target_abs.is_relative_to(selected.root):
                    raise ValueError('The backup target is outside the selected task workspace.')
                rel = target_abs.relative_to(selected.root).as_posix()
                yield selected, rel, False
            return
        with select_workspace(None, None, write=True) as selected:
            if target_abs.is_relative_to(selected.root):
                rel = target_abs.relative_to(selected.root).as_posix()
                yield selected, rel, False
                return
        if absolute_workspace_for is not None:
            with absolute_workspace_for(str(target_abs), write=True) as (selected, rel):
                yield selected, rel, True
            return
        raise ValueError('The backup target is outside the active workspace.')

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
    def glob_files(pattern: str = '**/*', path: str = '.', max_depth: int | None = None,
                   limit: int = 200, task_id: str | None = None, project_id: str | None = None) -> dict:
        """Find workspace files matching a glob pattern while honoring ignore rules."""
        if (not pattern.strip() or pattern.startswith(('!', '-'))
                or any(char in pattern for char in '\r\n\0') or len(pattern) > 256):
            raise ValueError('Provide a positive single-line glob pattern up to 256 characters.')
        if not 1 <= limit <= MAX_GLOB_LIMIT:
            raise ValueError(f'Use a limit from 1 to {MAX_GLOB_LIMIT}.')
        if max_depth is not None and not 1 <= max_depth <= 20:
            raise ValueError('Use max_depth from 1 to 20.')

        with select_workspace(task_id, project_id) as selected:
            name, base = _project_path(selected, path)
            rg = _rg_executable()
            truncated = False
            if rg:
                command = [rg, '--files', '--no-config', '--no-require-git', '--no-follow', '--null',
                           f'--glob={pattern}', '--glob=!.git', '--glob=!.local',
                           '--glob=!**/.git/**', '--glob=!**/.local/**']
                if max_depth is not None:
                    command.extend(('--max-depth', str(max_depth)))
                command.extend(('--', name))
                code, output, _ = _run(command, selected.root, env=_git_environment(outside_repo=True))
                if code > 1:
                    raise ValueError('Glob search failed. Check the glob pattern and workspace path.')
                if len(output) > OUTPUT_BYTES:
                    truncated = True
                    output = output[:OUTPUT_BYTES].rpartition(b'\0')[0]
                raw_paths = [item.decode('utf-8', errors='replace') for item in output.split(b'\0') if item]
            else:
                raw_paths = []
                if base.is_file():
                    rel = base.relative_to(selected.root).as_posix()
                    if PurePosixPath(rel).full_match(pattern):
                        raw_paths.append(rel)
                else:
                    for current, dirs, filenames in os.walk(base, followlinks=False):
                        cur_path = Path(current)
                        depth = len(cur_path.relative_to(base).parts)
                        rel_dir = cur_path.relative_to(selected.root)
                        kept_dirs = []
                        for subdir in sorted(dirs):
                            if subdir.casefold() in PROTECTED:
                                continue
                            candidate = cur_path / subdir
                            try:
                                info = candidate.lstat()
                            except OSError:
                                continue
                            if info.st_file_attributes & stat.FILE_ATTRIBUTE_REPARSE_POINT:
                                continue
                            if max_depth is None or depth + 1 < max_depth:
                                kept_dirs.append(subdir)
                        dirs[:] = kept_dirs
                        for filename in sorted(filenames):
                            rel = (rel_dir / filename).as_posix()
                            if PurePosixPath(rel).full_match(pattern):
                                raw_paths.append(rel)

            files: list[str] = []
            for item in raw_paths:
                try:
                    clean_rel, _ = _project_path(selected, item)
                except (OSError, ValueError):
                    continue
                if len(files) >= limit:
                    truncated = True
                    break
                files.append(clean_rel)
        return {'files': files, 'count': len(files), 'truncated': truncated}

    @server.tool(annotations=READ_ONLY)
    def file_stat(paths: list[str], task_id: str | None = None, project_id: str | None = None) -> dict:
        """Inspect metadata (size, line count, line endings, binary flag) for 1-32 files."""
        if not 1 <= len(paths) <= MAX_STAT_FILES:
            raise ValueError(f'Provide between 1 and {MAX_STAT_FILES} paths.')
        results: list[dict] = []
        for raw in paths:
            if not raw or len(raw) > 1024:
                results.append({'path': '', 'error': 'Provide a non-empty path up to 1024 characters.'})
                continue
            try:
                with select_file(raw, task_id, project_id) as (selected, selected_path):
                    name, target = _project_path(selected, selected_path)
                    display_path = str(target) if selected_path != raw else name
                    info = target.lstat()
                    is_link = bool(info.st_file_attributes & stat.FILE_ATTRIBUTE_REPARSE_POINT)
                    entry: dict = {
                        'path': display_path,
                        'exists': True,
                        'is_dir': stat.S_ISDIR(info.st_mode),
                        'is_link': is_link,
                        'size_bytes': info.st_size,
                        'mtime_utc': datetime.fromtimestamp(info.st_mtime, UTC).isoformat(),
                    }
                    if stat.S_ISREG(info.st_mode) and not is_link and info.st_nlink == 1:
                        if info.st_size <= MAX_BATCH_SCAN_BYTES:
                            with target.open('rb') as stream:
                                if not _same_file_version(info, os.fstat(stream.fileno())):
                                    raise ValueError('The file changed while opening it.')
                                data = stream.read(MAX_BATCH_SCAN_BYTES + 1)
                            if len(data) <= MAX_BATCH_SCAN_BYTES:
                                is_binary = b'\0' in data[:8192]
                                entry['is_binary'] = is_binary
                                if not is_binary:
                                    entry['line_count'] = data.count(b'\n') + (1 if data and not data.endswith(b'\n') else 0)
                                    entry['line_ending'] = _line_ending_kind(data)
                                    entry['has_bom'] = data.startswith(BOM_UTF8)
                        else:
                            entry['scan_skipped'] = 'exceeds_1mib'
                    elif stat.S_ISREG(info.st_mode) and not is_link and info.st_nlink != 1:
                        entry['hard_linked'] = True
                    results.append(entry)
            except FileNotFoundError:
                results.append({'path': raw, 'exists': False})
            except (OSError, ValueError, RuntimeError) as error:
                message = str(error) if isinstance(error, ValueError) else 'The path could not be inspected.'
                results.append({'path': raw, 'error': message})
        return {'files': results}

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

    @server.tool(annotations=MUTATING)
    def apply_patch(patch: str, task_id: str | None = None, project_id: str | None = None) -> dict:
        """Apply a unified text patch using a/ and b/ paths. Supports additions, edits, deletions, and renames."""
        with select_workspace(task_id, project_id, write=True) as selected, WORKSPACE_WRITE_LOCK:
            data, paths = _clean_patch(selected, patch)
            targets = [selected.root.joinpath(*PureWindowsPath(name).parts) for name in paths]
            with track('apply_patch', *targets, root=selected.root):
                code, _, error = _run([_git_executable(), 'apply', '--whitespace=nowarn', '-p1', '-'],
                                      selected.root, data=data, env=_git_environment(outside_repo=True))
                if code:
                    raise ValueError(error.decode('utf-8', errors='replace').strip() or 'Git rejected the patch.')
        return {'paths': paths}

    @server.tool(annotations=MUTATING)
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
            with track('replace_text_block', target, root=selected.root):
                backup_id = _commit_text_edit(selected, selected_path, target, original, before, after, backup_dir)
            return {**result, 'status': 'applied', 'backup_id': backup_id}

    @server.tool(annotations=MUTATING)
    def replace_text_blocks(path: str, edits: list[TextEditBlock], preview: StrictBool = True,
                            task_id: str | None = None, project_id: str | None = None) -> dict:
        """Preview or atomically apply 1-32 non-overlapping literal replacements in one UTF-8 file.

        All blocks are matched against the original file snapshot before any edit is applied.
        Set preview=false to apply with a backup.
        """
        lock = nullcontext() if preview else WORKSPACE_WRITE_LOCK
        with select_file(path, task_id, project_id, write=not preview) as (selected, selected_path), lock:
            name, target, original = _edit_file(selected, selected_path)
            if selected_path != path and Path(path) != target:
                raise ValueError('Text replacement requires a local path without links.')
            before = _text_snapshot(target, original)
            after = _text_edits(before, edits)
            diff, truncated = _edit_diff(name, before, after)
            result = {
                'path': str(target) if selected_path != path else name,
                'diff': diff,
                'truncated': truncated,
                'edits_count': len(edits),
            }
            if preview:
                return {**result, 'status': 'preview'}
            if before == after:
                return {**result, 'status': 'unchanged'}
            with track('replace_text_blocks', target, root=selected.root):
                backup_id = _commit_text_edit(selected, selected_path, target, original, before, after, backup_dir)
            return {**result, 'status': 'applied', 'backup_id': backup_id}

    @server.tool(annotations=MUTATING)
    def restore_text_backup(backup_id: str, force: StrictBool = False,
                            task_id: str | None = None, project_id: str | None = None) -> dict:
        """Restore a file from a backup created by replace_text_block(s) or delete_workspace/local_file."""
        if not BACKUP_ID.fullmatch(backup_id):
            raise ValueError('Invalid backup_id format.')
        validated_dir = _validate_backup_dir(None, backup_dir, must_exist=True)
        entry_dir = (validated_dir / backup_id).resolve()
        if entry_dir.parent != validated_dir or not entry_dir.is_dir():
            raise ValueError('Backup not found.')
        if entry_dir.lstat().st_file_attributes & stat.FILE_ATTRIBUTE_REPARSE_POINT:
            raise ValueError('Backup directory cannot use a reparse point.')
        meta_path = entry_dir / 'meta.json'
        saved_path = entry_dir / 'original'
        if not meta_path.is_file() or not saved_path.is_file():
            raise ValueError('Backup metadata or original snapshot is missing.')
        meta = json.loads(meta_path.read_text(encoding='utf-8'))
        action = meta.get('action')
        target_str = meta.get('target')
        if action not in ('edit', 'delete') or not isinstance(target_str, str) or not target_str:
            raise ValueError('Backup metadata is invalid.')
        target_abs = Path(target_str)

        with select_backup_target(target_abs, task_id, project_id) as (selected, rel, is_absolute), WORKSPACE_WRITE_LOCK:
            _validate_backup_dir(selected, backup_dir, must_exist=True)
            name, target = _project_path(selected, rel)
            if target != target_abs or selected.root.joinpath(*PureWindowsPath(rel).parts) != target:
                raise ValueError('The restore target path cannot be resolved safely without links.')
            display_path = str(target) if is_absolute else name
            saved_info = _regular_file(saved_path)

            if action == 'edit':
                saved_bytes = _text_snapshot(saved_path, saved_info)
                if hashlib.sha256(saved_bytes).hexdigest() != meta.get('sha256_before'):
                    raise ValueError('Backup integrity check failed.')
                _, current, current_info = _edit_file(selected, rel)
                current_bytes = _text_snapshot(current, current_info)
                if not force and hashlib.sha256(current_bytes).hexdigest() != meta.get('sha256_after'):
                    raise ValueError('The file changed after this backup was created. Pass force=true to overwrite.')
                if current_bytes == saved_bytes:
                    return {'status': 'unchanged', 'path': display_path, 'restored_from': backup_id}
                new_backup_id = _commit_text_edit(selected, rel, current, current_info,
                                                  current_bytes, saved_bytes, backup_dir)
                return {
                    'status': 'restored',
                    'path': display_path,
                    'restored_from': backup_id,
                    'backup_id': new_backup_id,
                }

            # action == 'delete'
            if _sha256_file(saved_path) != meta.get('sha256_before'):
                raise ValueError('Backup integrity check failed.')
            if not target.parent.is_dir():
                raise ValueError('The parent directory for the deleted file no longer exists.')
            exists = False
            with suppress(FileNotFoundError):
                target.lstat()
                exists = True
            if exists:
                if not force:
                    raise ValueError('A file already exists at the restore path. Pass force=true to overwrite.')
                _single_link_file(target)
            with tempfile.TemporaryDirectory(prefix='.gemini-restore-', dir=target.parent,
                                             ignore_cleanup_errors=True) as staging:
                staged = Path(staging) / 'restored'
                _copy_file(saved_path, staged, saved_info)
                if exists:
                    os.replace(staged, target)
                else:
                    os.rename(staged, target)
            return {'status': 'restored', 'path': display_path, 'restored_from': backup_id}

    @server.tool(annotations=MUTATING)
    def move_workspace_file(source_path: str, destination_path: str,
                            task_id: str | None = None, project_id: str | None = None) -> dict:
        """Move or rename a regular file within the selected workspace or task worktree without overwriting."""
        with select_workspace(task_id, project_id, write=True) as selected, WORKSPACE_WRITE_LOCK:
            src_name, source = _project_path(selected, source_path)
            dst_name, destination = _project_path(selected, destination_path)
            if (src_name == '.' or dst_name == '.'
                    or selected.root.joinpath(*PureWindowsPath(source_path).parts) != source
                    or selected.root.joinpath(*PureWindowsPath(destination_path).parts) != destination):
                raise ValueError('Workspace file moves require regular paths without links.')
            original = _single_link_file(source)
            if not destination.parent.is_dir():
                raise ValueError('The destination directory must exist in the workspace.')
            requested_dst = selected.root.joinpath(*PureWindowsPath(destination_path).parts)
            if (destination.parts == source.parts and requested_dst.name != source.name
                    and requested_dst.name.casefold() == source.name.casefold()):
                renamed = source.with_name(requested_dst.name)
                with track('move_workspace_file', source, renamed, root=selected.root):
                    os.rename(source, renamed)
                renamed_rel = renamed.relative_to(selected.root).as_posix()
                return {'status': 'renamed', 'source_path': src_name, 'destination_path': renamed_rel}
            with suppress(FileNotFoundError):
                destination.lstat()
                raise FileExistsError('The destination already exists.')
            with track('move_workspace_file', source, destination, root=selected.root):
                reason = _move_file(source, destination, original)
            result = {'status': 'moved', 'source_path': src_name, 'destination_path': dst_name}
            if reason is not None:
                result.update(status='copied_source_retained', reason=reason)
            return result

    @server.tool(annotations=MUTATING)
    def delete_workspace_file(path: str, task_id: str | None = None, project_id: str | None = None) -> dict:
        """Delete a regular file inside the selected workspace or task worktree, saving a backup if configured."""
        with select_workspace(task_id, project_id, write=True) as selected, WORKSPACE_WRITE_LOCK:
            name, target = _project_path(selected, path)
            if name == '.' or selected.root.joinpath(*PureWindowsPath(path).parts) != target:
                raise ValueError('Workspace file deletion requires a regular path without links.')
            original = _single_link_file(target)
            with track('delete_workspace_file', target, root=selected.root):
                backup_id = _delete_file(target, original, backup_dir=backup_dir, workspace=selected)
            result = {'status': 'deleted', 'path': name}
            if backup_id is not None:
                result['backup_id'] = backup_id
            return result

    @server.tool(annotations=READ_ONLY)
    def git_status(path: str = '.', task_id: str | None = None, project_id: str | None = None) -> dict:
        """Show branch info and staged, unstaged, untracked, or conflicted files in the Git repository."""
        with select_workspace(task_id, project_id) as selected:
            name, _ = _project_path(selected, path)
            base, environment = _git_repo_context(selected)
            scope = ['--']
            if name != '.':
                scope.append(f':(top,literal){name}')
            scope.append(':(exclude,icase,glob)**/.local/**')
            code, output, _ = _run([*base, 'status', '--porcelain=v2', '--branch', '-z',
                                    '--untracked-files=all', *scope],
                                   selected.root, env=environment)
            if code:
                raise ValueError('Git could not read the repository status.')
            truncated = len(output) > OUTPUT_BYTES
            payload = output[:OUTPUT_BYTES].rpartition(b'\0')[0] if truncated else output
            parsed = _parse_porcelain_v2(payload)
        return {**parsed, 'truncated': truncated}

    @server.tool(annotations=READ_ONLY)
    def git_log(path: str = '.', limit: int = 20, task_id: str | None = None,
                project_id: str | None = None) -> dict:
        """Show recent Git commits affecting the workspace or a specific path."""
        if not 1 <= limit <= 100:
            raise ValueError('Use a commit limit from 1 to 100.')
        with select_workspace(task_id, project_id) as selected:
            name, _ = _project_path(selected, path)
            base, environment = _git_repo_context(selected)
            fmt = '%H%x1f%h%x1f%an%x1f%aI%x1f%s%x1e'
            command = [*base, 'log', f'-n{limit}', '--no-mailmap', f'--format={fmt}', '--']
            if name != '.':
                command.append(f':(top,literal){name}')
            code, output, error = _run(command, selected.root, env=environment)
            if code:
                err_text = error.decode('utf-8', errors='replace')
                if 'does not have any commits yet' in err_text or 'bad default revision' in err_text:
                    return {'commits': [], 'empty_repo': True, 'truncated': False}
                raise ValueError('Git could not read the repository commit log.')
            truncated = len(output) > OUTPUT_BYTES
            text = output[:OUTPUT_BYTES].decode('utf-8', errors='replace')
            commits = []
            for record in text.split('\x1e'):
                record = record.strip()
                if not record:
                    continue
                fields = record.split('\x1f')
                if len(fields) < 5:
                    continue
                commits.append({
                    'sha': fields[0],
                    'short_sha': fields[1],
                    'author': fields[2],
                    'date': fields[3],
                    'subject': fields[4],
                })
        return {'commits': commits, 'empty_repo': False, 'truncated': truncated}

    @server.tool(annotations=READ_ONLY)
    def git_blame(path: str, start: int = 1, end: int | None = None,
                  task_id: str | None = None, project_id: str | None = None) -> dict:
        """Show line-by-line Git blame metadata for a tracked file (up to 200 lines per call)."""
        if end is None:
            end = start + 199
        if not 1 <= start <= end < start + 200:
            raise ValueError('Use an inclusive one-based line range of at most 200 lines.')
        with select_workspace(task_id, project_id) as selected:
            name, target = _project_path(selected, path)
            if name == '.' or not target.is_file():
                raise ValueError('Select an existing tracked file for git_blame.')
            base, environment = _git_repo_context(selected)
            command = [*base, 'blame', '--line-porcelain', f'-L{start},{end}', '--', name]
            code, output, error = _run(command, selected.root, env=environment, output_limit=OUTPUT_BYTES * 4)
            if code:
                err_text = error.decode('utf-8', errors='replace').strip()
                raise ValueError(err_text or 'Git blame failed for the requested file and range.')
            truncated = len(output) > OUTPUT_BYTES * 4
            entries = _parse_git_blame_porcelain(output[:OUTPUT_BYTES * 4])
        return {'path': name, 'lines': entries, 'truncated': truncated}

    @server.tool(annotations=MUTATING)
    def git_revert_file(path: str, staged: bool = False,
                        task_id: str | None = None, project_id: str | None = None) -> dict:
        """Discard uncommitted changes for one tracked file (from index, or from HEAD when staged=true), saving a backup."""
        with select_workspace(task_id, project_id, write=True) as selected, WORKSPACE_WRITE_LOCK:
            name, target = _project_path(selected, path)
            if name == '.' or selected.root.joinpath(*PureWindowsPath(path).parts) != target:
                raise ValueError('git_revert_file requires a regular workspace file path without links.')
            base, environment = _git_repo_context(selected)
            spec = f':(top,literal){name}'
            if staged:
                code, out, _ = _run([*base, 'ls-tree', '-r', '--name-only', 'HEAD', '--', spec],
                                    selected.root, env=environment)
                if code or not out.strip():
                    raise ValueError('The file does not exist in HEAD and cannot be reverted with staged=true.')
            else:
                code, _, _ = _run([*base, 'ls-files', '--error-unmatch', '--', spec],
                                  selected.root, env=environment)
                if code:
                    raise ValueError('Only tracked Git files can be reverted with git_revert_file.')

            backup_path: Path | None = None
            backup_id: str | None = None
            existed_before = False
            with suppress(FileNotFoundError):
                target.lstat()
                existed_before = True
            if existed_before:
                original = _single_link_file(target)
                if backup_dir is not None:
                    validated_dir = _validate_backup_dir(selected, backup_dir)
                    backup_path = Path(tempfile.mkdtemp(prefix=f'{datetime.now(UTC):%Y%m%d}-', dir=validated_dir))
                    try:
                        saved = backup_path / 'original'
                        _copy_file(target, saved, original)
                        meta = {
                            'action': 'edit',
                            'target': str(target),
                            'sha256_before': _sha256_file(saved),
                            'sha256_after': '',
                            'created_at': datetime.now(UTC).isoformat(),
                        }
                        (backup_path / 'meta.json').write_text(json.dumps(meta, ensure_ascii=False), encoding='utf-8')
                        backup_id = backup_path.name
                    except (OSError, ValueError):
                        shutil.rmtree(backup_path, ignore_errors=True)
                        raise

            checkout_cmd = [*base, 'checkout']
            if staged:
                checkout_cmd.append('HEAD')
            checkout_cmd.extend(('--', spec))
            with track('git_revert_file', target, root=selected.root):
                code, _, error = _run(checkout_cmd, selected.root, env=environment)
                if code:
                    if backup_path is not None:
                        shutil.rmtree(backup_path, ignore_errors=True)
                    raise ValueError(error.decode('utf-8', errors='replace').strip() or 'Git could not revert the file.')

            if backup_path is not None and target.is_file():
                meta_file = backup_path / 'meta.json'
                meta = json.loads(meta_file.read_text(encoding='utf-8'))
                meta['sha256_after'] = _sha256_file(target)
                meta_file.write_text(json.dumps(meta, ensure_ascii=False), encoding='utf-8')

        result: dict = {'status': 'reverted', 'path': name, 'staged': staged}
        if backup_id is not None:
            result['backup_id'] = backup_id
        return result

    @server.tool(annotations=READ_ONLY)
    def git_diff(path: str = '.', staged: bool = False, task_id: str | None = None,
                 project_id: str | None = None) -> dict:
        """Show tracked worktree changes or staged changes for a path in the workspace Git repository."""
        with select_workspace(task_id, project_id) as selected:
            name, _ = _project_path(selected, path)
            base, environment = _git_repo_context(selected)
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