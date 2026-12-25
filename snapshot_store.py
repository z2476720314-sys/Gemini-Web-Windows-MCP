import json
import os
import shutil
import tempfile
from contextlib import contextmanager, suppress
from datetime import UTC, datetime
from pathlib import Path
from threading import RLock

from fastmcp.exceptions import ToolError

from local_file_ops import _copy_file, _regular_file


_SNAPSHOT_FOLDER = 'gemini-web-mcp-snapshots'


def default_snapshot_directory() -> Path:
    """Locate undo snapshots under the OS temp directory so cleanup tools can reclaim them."""
    base = os.environ.get('TEMP') or os.environ.get('TMP') or tempfile.gettempdir()
    return (Path(base) / _SNAPSHOT_FOLDER).resolve()


MAX_SCOPE_FILES = 4000
MAX_SCOPE_BYTES = 64 * 1024 * 1024
MAX_SINGLE_BYTES = 8 * 1024 * 1024
KEEP_SCOPES = 5
SCOPE_TTL_SECONDS = 24 * 60 * 60
KEEP_TOTAL_BYTES = 256 * 1024 * 1024
SKIP_DIRS = frozenset({'.git', '.local', 'node_modules', '__pycache__', '.venv', '.runtime',
                       '.idea', '.vscode', 'dist', 'build', '.next', '.mypy_cache', '.pytest_cache'})
READ_ONLY = {'readOnlyHint': True, 'idempotentHint': True, 'openWorldHint': False}
_MUTATING = {'readOnlyHint': False, 'destructiveHint': True, 'idempotentHint': False}


class SnapshotStore:
    """Bounded pre-change snapshots with a single-command undo of the latest scope."""

    def __init__(self, directory: Path) -> None:
        self.directory = Path(directory).resolve()
        self.directory.mkdir(parents=True, exist_ok=True)
        self._lock = RLock()
        self._sequence = self._next_sequence()
        self.purge_orphans()

    def _next_sequence(self) -> int:
        highest = 0
        for item in self.directory.iterdir():
            name = item.name
            if name.startswith('scope-') and '-' in name:
                try:
                    highest = max(highest, int(name.split('-')[1]))
                except ValueError:
                    continue
        return highest + 1

    def _new_scope(self, label: str) -> Path:
        with self._lock:
            sequence = self._sequence
            self._sequence += 1
            scope = self.directory / f'scope-{sequence:08d}-{datetime.now(UTC):%Y%m%dT%H%M%S%f}'
            (scope / 'files').mkdir(parents=True)
            meta = {'label': label, 'created_at': datetime.now(UTC).isoformat(), 'entries': [],
                    'manifest': None, 'manifest_complete': False, 'bytes': 0, 'truncated': False,
                    'open': True}
            (scope / 'meta.json').write_text(json.dumps(meta, ensure_ascii=False), encoding='utf-8')
        return scope

    @staticmethod
    def _age_seconds(meta: dict) -> float:
        try:
            created = datetime.fromisoformat(meta['created_at'])
        except (KeyError, TypeError, ValueError):
            return float('inf')
        if created.tzinfo is None:
            created = created.replace(tzinfo=UTC)
        return (datetime.now(UTC) - created).total_seconds()

    def _enforce_retention(self, *, protected: Path | None = None) -> None:
        """Drop expired and oldest scopes while keeping the newest ones and the active scope."""
        with self._lock:
            scopes = self._scopes()
            if protected is not None:
                scopes = [scope for scope in scopes if scope != protected]
            keep = []
            for scope in scopes:
                meta = self._read_meta(scope)
                if self._age_seconds(meta) > SCOPE_TTL_SECONDS:
                    shutil.rmtree(scope, ignore_errors=True)
                else:
                    keep.append((scope, meta.get('bytes', 0)))
            # Unconsumed scopes are the undo options; keep only the newest KEEP_SCOPES overall.
            while len(keep) + (1 if protected is not None else 0) > KEEP_SCOPES:
                oldest, _ = keep.pop(0)
                shutil.rmtree(oldest, ignore_errors=True)
            total = sum(size for _, size in keep)
            while keep and total > KEEP_TOTAL_BYTES:
                oldest, size = keep.pop(0)
                shutil.rmtree(oldest, ignore_errors=True)
                total -= size

    @staticmethod
    def _read_meta(scope: Path) -> dict:
        return json.loads((scope / 'meta.json').read_text(encoding='utf-8'))

    @staticmethod
    def _write_meta(scope: Path, meta: dict) -> None:
        (scope / 'meta.json').write_text(json.dumps(meta, ensure_ascii=False), encoding='utf-8')

    @staticmethod
    def _entry_for(path: Path, meta: dict) -> dict | None:
        for entry in meta['entries']:
            if entry['path'] == str(path):
                return entry
        return None

    def _capture_into(self, scope: Path, meta: dict, path: Path, *, relative: str | None = None) -> None:
        resolved = Path(path)
        if self._entry_for(resolved, meta) is not None:
            return
        entry: dict = {'path': str(resolved), 'relative': relative, 'existed': False, 'copied': False}
        if resolved.is_file() and not resolved.is_symlink():
            size = resolved.stat().st_size
            entry['existed'] = True
            if (size <= MAX_SINGLE_BYTES and meta['bytes'] + size <= MAX_SCOPE_BYTES
                    and len(meta['entries']) < MAX_SCOPE_FILES):
                destination = scope / 'files' / f'{len(meta["entries"]):05d}'
                try:
                    _copy_file(resolved, destination, _regular_file(resolved))
                    meta['bytes'] += size
                    entry['copied'] = True
                    entry['stored'] = destination.name
                except (OSError, ValueError):
                    entry['copied'] = False
            else:
                meta['truncated'] = True
        meta['entries'].append(entry)

    def begin(self, label: str) -> Path:
        return self._new_scope(label)

    @contextmanager
    def track(self, label: str, paths, root: Path | None = None):
        """Open an undo scope that reverts paths to their state before the change."""
        scope = self._new_scope(label)
        meta = self._read_meta(scope)
        meta['open'] = False
        for path in paths:
            if path is not None:
                relative = None
                if root is not None:
                    try:
                        relative = Path(path).relative_to(Path(root)).as_posix()
                    except ValueError:
                        relative = None
                self._capture_into(scope, meta, Path(path), relative=relative)
        self._write_meta(scope, meta)
        self._enforce_retention(protected=scope)
        try:
            yield scope
        except BaseException:
            shutil.rmtree(scope, ignore_errors=True)
            raise

    def capture(self, path: Path, scope: Path | None = None) -> Path:
        if scope is None:
            scope = self._latest_open_scope() or self._new_scope('change')
        meta = self._read_meta(scope)
        self._capture_into(scope, meta, Path(path))
        self._write_meta(scope, meta)
        return scope

    def _latest_open_scope(self) -> Path | None:
        candidates = self._scopes()
        if not candidates:
            return None
        scope = candidates[-1]
        meta = self._read_meta(scope)
        return scope if meta.get('open') else None

    def _scopes(self) -> list[Path]:
        items = []
        for item in self.directory.iterdir():
            if item.is_dir() and item.name.startswith('scope-') and (item / 'meta.json').is_file():
                try:
                    items.append((int(item.name.split('-')[1]), item))
                except (IndexError, ValueError):
                    continue
        return [item for _, item in sorted(items)]

    def record(self, label: str, paths: list[Path]) -> Path:
        """Record a new undoable scope that reverts the given paths to their current state."""
        scope = self._new_scope(label)
        meta = self._read_meta(scope)
        for path in paths:
            self._capture_into(scope, meta, Path(path))
        self._write_meta(scope, meta)
        return scope

    def record_workspace(self, root: Path, label: str) -> Path:
        """Snapshot a workspace tree, bounded by file count and size."""
        root = Path(root).resolve()
        scope = self._new_scope(label)
        meta = self._read_meta(scope)
        manifest: list[dict] = []
        complete = True
        for current, dirs, files in os.walk(root):
            dirs[:] = [d for d in dirs if d not in SKIP_DIRS and not d.startswith('.gemini-')]
            for name in files:
                path = Path(current) / name
                try:
                    relative = path.relative_to(root).as_posix()
                except ValueError:
                    continue
                entry = {'path': str(path), 'relative': relative, 'existed': True, 'copied': False}
                if len(manifest) >= MAX_SCOPE_FILES:
                    complete = False
                    break
                if path.is_file() and not path.is_symlink():
                    size = path.stat().st_size
                    if (size <= MAX_SINGLE_BYTES and meta['bytes'] + size <= MAX_SCOPE_BYTES):
                        destination = scope / 'files' / f'{len(manifest):05d}'
                        try:
                            _copy_file(path, destination, _regular_file(path))
                            meta['bytes'] += size
                            entry['copied'] = True
                            entry['stored'] = destination.name
                        except (OSError, ValueError):
                            entry['copied'] = False
                            complete = False
                    else:
                        meta['truncated'] = True
                manifest.append(entry)
            if not complete:
                break
        meta['entries'] = manifest
        meta['manifest'] = str(root)
        meta['manifest_complete'] = complete
        self._write_meta(scope, meta)
        self._enforce_retention(protected=scope)
        return scope

    def _scope_view(self, scope: Path, meta: dict) -> dict:
        created = meta['created_at']
        return {'scope': scope.name, 'label': meta['label'], 'created_at': created,
                'paths': [entry.get('relative') or entry['path'] for entry in meta['entries']],
                'truncated': meta.get('truncated', False)}

    def latest(self) -> dict | None:
        scopes = self._scopes()
        for scope in reversed(scopes):
            meta = self._read_meta(scope)
            if not meta.get('consumed'):
                return self._scope_view(scope, meta)
        return None

    def restore_all(self) -> dict:
        with self._lock:
            scopes = self._scopes()
            target = None
            for scope in reversed(scopes):
                meta = self._read_meta(scope)
                if not meta.get('consumed'):
                    target = (scope, meta)
                    break
            if target is None:
                raise ToolError('Nothing to undo.')
            scope, meta = target
            restored: list[str] = []
            removed: list[str] = []
            skipped: list[str] = []
            manifest_root = Path(meta['manifest']) if meta.get('manifest') else None
            if manifest_root is None:
                parents = [str(Path(entry['path']).parent) for entry in meta['entries']]
                if parents:
                    try:
                        manifest_root = Path(os.path.commonpath(parents))
                    except ValueError:
                        manifest_root = None
            for entry in meta['entries']:
                path = Path(entry['path'])
                display = entry.get('relative')
                if display is None and manifest_root is not None:
                    try:
                        display = path.relative_to(manifest_root).as_posix()
                    except ValueError:
                        display = str(path)
                display = display or str(path)
                if entry['copied'] and entry.get('stored'):
                    stored = scope / 'files' / entry['stored']
                    if not stored.is_file():
                        skipped.append(display)
                        continue
                    try:
                        info = _regular_file(stored)
                        if path.exists() and path.is_file():
                            target_original = _regular_file(path)
                            directory = path.parent
                            with tempfile.TemporaryDirectory(dir=directory, prefix='.gemini-undo-',
                                                             ignore_cleanup_errors=True) as staging:
                                staged = Path(staging) / 'restore'
                                _copy_file(stored, staged, info)
                                os.replace(staged, path)
                        else:
                            path.parent.mkdir(parents=True, exist_ok=True)
                            _copy_file(stored, path, info)
                        restored.append(display)
                    except (OSError, ValueError):
                        skipped.append(display)
                elif entry['existed'] and not entry['copied']:
                    skipped.append(display)
                elif not entry['existed'] and path.exists():
                    try:
                        if path.is_file() and not path.is_symlink():
                            path.unlink()
                            removed.append(display)
                            restored.append(display)
                        else:
                            skipped.append(display)
                    except OSError:
                        skipped.append(display)
            root_name = meta.get('manifest')
            if root_name and meta.get('manifest_complete'):
                root = Path(root_name)
                known = {Path(entry['path']) for entry in meta['entries']}
                for current, dirs, files in os.walk(root):
                    dirs[:] = [d for d in dirs if d not in SKIP_DIRS and not d.startswith('.gemini-')]
                    for name in files:
                        candidate = Path(current) / name
                        if candidate not in known:
                            try:
                                candidate.unlink()
                                rel = candidate.relative_to(root).as_posix()
                                removed.append(rel)
                                restored.append(rel)
                            except OSError:
                                skipped.append(candidate.relative_to(root).as_posix())
            meta['consumed'] = True
            meta['open'] = False
            meta['consumed_at'] = datetime.now(UTC).isoformat()
            self._write_meta(scope, meta)
            self._enforce_retention()
            return {'scope': scope.name, 'label': meta['label'], 'restored': sorted(set(restored)),
                    'removed': sorted(set(removed)), 'skipped': sorted(set(skipped)),
                    'truncated': meta.get('truncated', False)}

    def purge_orphans(self) -> None:
        """Remove snapshot directories without metadata left by a crash."""
        with self._lock:
            for item in self.directory.iterdir():
                if item.is_dir() and item.name.startswith('scope-') and not (item / 'meta.json').is_file():
                    shutil.rmtree(item, ignore_errors=True)

    def _prune(self, scopes: list[Path], keep: int | None = None) -> None:
        self._enforce_retention()


def register_snapshot_tools(server, store: SnapshotStore) -> None:
    @server.tool(annotations=READ_ONLY)
    def list_changes() -> dict:
        """Show the most recent undoable change scope."""
        latest = store.latest()
        return {'available': latest is not None, 'latest': latest}

    @server.tool(annotations=_MUTATING)
    def undo_last_change() -> dict:
        """Revert files to their state before the most recent file edit, delete, move or command."""
        return store.restore_all()
