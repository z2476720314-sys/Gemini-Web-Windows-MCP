import _winapi
import asyncio
import errno
import ntpath
import os
import stat
import tempfile
from contextlib import nullcontext, suppress
from pathlib import Path

_COPY = {'readOnlyHint': False, 'destructiveHint': False, 'idempotentHint': False, 'openWorldHint': False}
_MOVE = {**_COPY, 'destructiveHint': True}


def _regular_file(path: Path) -> os.stat_result:
    info = path.lstat()
    if not stat.S_ISREG(info.st_mode) or info.st_file_attributes & stat.FILE_ATTRIBUTE_REPARSE_POINT:
        raise ValueError('Select a regular file, without a symbolic link or reparse point at the file name.')
    return info


def _same_file_version(first: os.stat_result, second: os.stat_result) -> bool:
    return (first.st_dev, first.st_ino, first.st_mode, first.st_size, first.st_mtime_ns) == (
        second.st_dev, second.st_ino, second.st_mode, second.st_size, second.st_mtime_ns
    )


def _copy_file(source: Path, destination: Path, original: os.stat_result) -> None:
    with tempfile.TemporaryDirectory(dir=destination.parent, prefix='.gemini-file-') as directory:
        staged = Path(directory) / 'file'
        if not _same_file_version(original, _regular_file(source)):
            raise ValueError('The source file changed before it could be copied.')
        flags = _winapi.COPY_FILE_FAIL_IF_EXISTS | _winapi.COPY_FILE_COPY_SYMLINK
        _winapi.CopyFile2(str(source), str(staged), flags)
        _regular_file(staged)
        if not _same_file_version(original, _regular_file(source)):
            raise ValueError('The source file changed while it was being copied.')
        # Windows rename commits the complete copy and fails if the destination appeared meanwhile.
        os.rename(staged, destination)


def _move_file(source: Path, destination: Path, original: os.stat_result) -> str | None:
    try:
        os.rename(source, destination)
    except OSError as exc:
        if exc.errno != errno.EXDEV and getattr(exc, 'winerror', None) != 17:
            raise
    else:
        return None

    _copy_file(source, destination, original)
    try:
        if not _same_file_version(original, _regular_file(source)):
            return 'source_changed'
        source.unlink()
    except (FileNotFoundError, ValueError):
        return 'source_changed'
    except OSError:
        return 'source_removal_failed'
    return None


def register_file_operations(server, select, external_write, write_lock) -> None:
    """Register binary file operations with the bridge's local file and task write policies."""

    def resolve(path: str, *, write: bool) -> Path:
        if ntpath.basename(path) in ('', '.', '..'):
            raise ValueError('Provide an absolute Windows path with a file name.')
        workspace, relative = select(path, write=write)
        return workspace.resolve(relative)

    def transfer(source_path: str, destination_path: str, status: str) -> dict[str, str]:
        moving = status != 'copied'
        source = resolve(source_path, write=moving)
        destination = resolve(destination_path, write=True)
        source_scope = external_write(source) if moving else nullcontext()
        with external_write(destination), source_scope, write_lock:
            requested_source, requested_destination = Path(source_path), Path(destination_path)
            if requested_source.resolve() != source or requested_destination.resolve() != destination:
                raise ValueError('The source or destination path changed while acquiring the write lock.')
            original = _regular_file(requested_source)
            if (status == 'renamed' and destination.parts == source.parts and requested_destination.name != source.name
                    and requested_destination.name.casefold() == source.name.casefold()):
                renamed = source.with_name(requested_destination.name)
                os.rename(source, renamed)
                return {'status': status, 'source_path': str(source), 'destination_path': str(renamed)}
            with suppress(FileNotFoundError):
                requested_destination.lstat()
                raise FileExistsError('The destination already exists.')

            result = {'status': status, 'source_path': str(source), 'destination_path': str(destination)}
            if moving:
                reason = _move_file(source, destination, original)
                if reason is not None:
                    result.update(status='copied_source_retained', reason=reason)
            else:
                _copy_file(source, destination, original)
            return result

    @server.tool(annotations=_COPY)
    async def copy_local_file(source_path: str, destination_path: str) -> dict[str, str]:
        """Copy a local Windows regular file, preserving bytes and basic metadata. Destination must be new."""
        return await asyncio.to_thread(transfer, source_path, destination_path, 'copied')

    @server.tool(annotations=_MOVE)
    async def move_local_file(source_path: str, destination_path: str) -> dict[str, str]:
        """Move a local Windows regular file to a new path, reporting if a cross-volume move only copied it."""
        return await asyncio.to_thread(transfer, source_path, destination_path, 'moved')

    @server.tool(annotations=_MOVE)
    async def rename_local_file(path: str, new_name: str) -> dict[str, str]:
        """Rename a local Windows regular file within its current folder without overwriting another file."""
        if new_name in ('', '.', '..') or ':' in new_name or ntpath.basename(new_name) != new_name:
            raise ValueError('Provide a file name without a directory or drive.')
        destination_path = ntpath.join(ntpath.dirname(path), new_name)
        return await asyncio.to_thread(transfer, path, destination_path, 'renamed')
