import ntpath
import os
from pathlib import Path
import re
import shutil
import stat
import subprocess
import tempfile

from project_tools import PROTECTED, _git_environment, _git_executable


class WorktreePreparationError(ValueError):
    def __init__(self, path: Path):
        self.retained_path = str(path)
        super().__init__(f'Worktree preparation failed. Worktree retained at {self.retained_path}.')


def tree_key(root: Path) -> str:
    return os.path.normcase(str(root.resolve(strict=True)))


def _directory_identity(path: Path) -> list[int]:
    info = path.stat()
    if not stat.S_ISDIR(info.st_mode):
        raise ValueError('The task working directory is no longer a directory.')
    return [info.st_dev, info.st_ino]


def _git(root: Path, *args: str, filters=(), allowed=(0,)) -> bytes:
    command = [_git_executable(), '-c', 'core.fsmonitor=false', '-c', f'core.hooksPath={os.devnull}',
               '-c', 'core.symlinks=false', '-c', 'core.protectNTFS=true', '-c', 'protocol.allow=never',
               '-c', 'core.sparseCheckout=false', '-c', 'maintenance.auto=false',
               '-c', 'submodule.recurse=false']
    for key in sorted(filters):
        command.extend(('-c', f'{key}={"false" if key.endswith(".required") else ""}'))
    environment = _git_environment()
    environment['GIT_NO_REPLACE_OBJECTS'] = '1'
    result = subprocess.run([*command, *args], cwd=root, env=environment,
                            stdin=subprocess.DEVNULL, capture_output=True, timeout=60,
                            creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
    if result.returncode not in allowed:
        operation = ' '.join(args[:2]) if args[0] == 'worktree' else args[0]
        raise ValueError(f'Git {operation} failed.')
    return result.stdout


def _nul_fields(output: bytes) -> list[str]:
    return output.decode('utf-8').rstrip('\0').split('\0') if output else []


def _filters(root: Path) -> list[str]:
    names = _git(root, 'config', '--null', '--name-only', '--get-regexp',
                 r'^filter\..*\.(clean|smudge|process|required)$', allowed=(0, 1))
    return sorted(set(_nul_fields(names)))


def _is_link(info: os.stat_result) -> bool:
    return stat.S_ISLNK(info.st_mode) or bool(
        getattr(info, 'st_file_attributes', 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT)


def _git_dirs(root: Path) -> tuple[str | None, str | None]:
    try:
        marker = (root / '.git').lstat()
    except FileNotFoundError:
        if any(os.path.lexists(parent / '.git') for parent in root.parents):
            raise ValueError('Register the Git working tree root instead of a subdirectory.') from None
        if (root / 'HEAD').is_file() and (root / 'objects').is_dir():
            raise ValueError('Register a Git working tree instead of a bare repository.') from None
        return None, None
    if _is_link(marker):
        raise ValueError('Git metadata must use a regular file or directory.')
    top, git_dir, common = _git(root, 'rev-parse', '--path-format=absolute', '--show-toplevel',
                               '--git-dir', '--git-common-dir').decode('utf-8').removesuffix('\n').split('\n')
    if tree_key(Path(top)) != tree_key(root):
        raise ValueError('The authorized folder must be the physical Git working tree root.')
    return str(Path(git_dir).resolve(strict=True)), str(Path(common).resolve(strict=True))


def _head(root: Path) -> str | None:
    output = _git(root, 'rev-parse', '--verify', '--quiet', 'HEAD^{commit}', allowed=(0, 1)).strip()
    if not output:
        return None
    head = output.decode('ascii')
    if not re.fullmatch(r'(?:[0-9a-f]{40}|[0-9a-f]{64})', head):
        raise ValueError('Git returned an invalid HEAD commit.')
    return head


def _status(root: Path, filters, *, include_ignored=False) -> list[str]:
    if b'160000' in _git(root, 'ls-files', '--format=%(objectmode)').splitlines():
        raise ValueError('Register the submodule working tree separately to run a task there.')
    options = ('--ignored=matching',) if include_ignored else ()
    status = _nul_fields(_git(root, 'status', '--porcelain=v1', '-z', '--no-renames',
                              '--untracked-files=all', '--ignore-submodules=dirty', *options, filters=filters))
    # These index flags can hide changes from Git status.
    status.extend(' ? ' + entry[2:] for entry in _nul_fields(_git(root, 'ls-files', '-v', '-z'))
                  if entry[0].islower() or entry[0] == 'S')
    return status


def _carry_parts(name: str) -> tuple[str, ...]:
    parts = tuple(name.replace('\\', '/').split('/'))
    if any(not part or part in ('.', '..') or part.casefold() in PROTECTED
           or ntpath.isreserved(part) for part in parts):
        raise ValueError('Carry paths must identify individual project files.')
    return parts


def _regular_path(root: Path, parts: tuple[str, ...], *, allow_missing=False) -> Path:
    target = root
    for index, part in enumerate(parts):
        target /= part
        try:
            info = target.lstat()
        except FileNotFoundError:
            if allow_missing:
                return root.joinpath(*parts)
            raise ValueError('A selected change has no regular working file.') from None
        is_file = index == len(parts) - 1
        if _is_link(info) or not (stat.S_ISREG(info.st_mode) if is_file else stat.S_ISDIR(info.st_mode)):
            raise ValueError('Carry paths require regular files and directories without links.')
    return target


def _selected_files(root: Path, status: list[str], carry_paths) -> list[tuple[str, ...]]:
    changed = {os.path.normcase(entry[3:]): entry[3:] for entry in status}
    selected = []
    for name in carry_paths:
        parts = _carry_parts(name)
        if entry := changed.get(os.path.normcase('/'.join(parts))):
            parts = _carry_parts(entry)
        else:
            raise ValueError('Every carry path must have an explicit working tree or staged change.')
        _regular_path(root, parts)
        selected.append(parts)
    return list(dict.fromkeys(selected))


def _validate_checkout(root: Path, head: str) -> None:
    entries = _nul_fields(_git(root, 'ls-tree', '-r', '-z', head))
    if any(not entry.startswith(('100644 blob ', '100755 blob ')) for entry in entries):
        raise ValueError('An isolated checkout requires a Git tree without links or submodules.')


class ProjectRegistry:
    def __init__(self, projects: dict[str, Path], worktree_dir: Path):
        self._projects = {project_id: root.resolve(strict=True) for project_id, root in projects.items()}
        if any(not root.is_dir() for root in self._projects.values()):
            raise ValueError('Registered projects must be directories.')
        self._worktree_dir = worktree_dir.resolve()
        self._created: dict[str, dict] = {}

    def list_projects(self) -> list[dict]:
        return [{'project_id': project_id, 'project_root': str(root)}
                for project_id, root in sorted(self._projects.items())]

    def _root(self, project_id: str) -> Path:
        if project_id not in self._projects:
            raise ValueError('Select an authorized project ID.')
        root = self._projects[project_id]
        if root.resolve(strict=True) != root or not root.is_dir():
            raise ValueError('The authorized project directory has changed.')
        return root

    def prepare(self, project_id: str, task_id: str, *, multi_file=False, carry_paths=()) -> dict:
        if not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_-]{0,63}', task_id):
            raise ValueError('Invalid task ID.')
        root = self._root(project_id)
        git_dir, common = _git_dirs(root)
        head = _head(root) if git_dir else None
        filters = _filters(root) if git_dir else ()
        status = _status(root, filters) if git_dir else []
        binding = {'project_id': project_id, 'project_root': str(root), 'path': str(root),
                   'tree_key': tree_key(root), 'directory_identity': _directory_identity(root),
                   'kind': 'direct', 'base_head': head,
                   'git_dir': git_dir, 'common_git_dir': common}
        if not (multi_file or status or carry_paths):
            return binding
        if head is None:
            raise ValueError('Worktree isolation requires a project with an existing Git HEAD.')
        selected = _selected_files(root, status, carry_paths)
        _validate_checkout(root, head)
        worktree_dir = self._worktree_dir
        if (worktree_dir != worktree_dir.resolve()
                or any(worktree_dir.is_relative_to(project) for project in self._projects.values())):
            raise ValueError('Task worktrees must be created outside the authorized project directories.')
        worktree_dir.mkdir(parents=True, exist_ok=True)
        path = Path(tempfile.mkdtemp(prefix=f'{task_id}-', dir=worktree_dir))
        try:
            # Conditional Git configuration can enable new filters in the linked worktree.
            _git(root, 'worktree', 'add', '--detach', '--no-checkout', '--', str(path), head)
            git_dir, worktree_common = _git_dirs(path)
            if git_dir is None or worktree_common != common:
                raise ValueError('The created worktree did not match the authorized repository.')
            binding.update(path=str(path), kind='worktree', tree_key=tree_key(path), git_dir=git_dir,
                           directory_identity=_directory_identity(path))
            self._created[str(path)] = binding.copy()
            _git(path, 'read-tree', '-m', '-u', head, filters=_filters(path))
            destinations = {parts: _regular_path(path, parts, allow_missing=True) for parts in selected}
            for parts in selected:
                source = _regular_path(root, parts)
                destination = destinations[parts]
                destination.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy(source, destination)
            return binding
        except Exception as error:
            if binding['kind'] == 'worktree':
                if not self.rollback(binding):
                    raise WorktreePreparationError(path) from error
            else:
                try:
                    path.rmdir()
                except FileNotFoundError:
                    pass
                except OSError:
                    raise WorktreePreparationError(path) from error
            raise

    def bound_path(self, binding: dict) -> Path:
        root = self._root(binding['project_id'])
        path = Path(binding['path'])
        if (binding['project_root'] != str(root) or path.resolve(strict=True).parts != path.parts
                or tree_key(path) != binding['tree_key']
                or _directory_identity(path) != binding['directory_identity']
                or (binding['kind'] == 'direct' and path != root)
                or (binding['kind'] == 'worktree' and path.parent != self._worktree_dir)
                or binding['kind'] not in ('direct', 'worktree')):
            raise ValueError('The task working directory no longer matches its binding.')
        return path

    def inspect(self, binding: dict) -> dict:
        path = self.bound_path(binding)
        git_dir, common = _git_dirs(path)
        if (git_dir, common) != (binding['git_dir'], binding['common_git_dir']):
            raise ValueError('The task Git working tree no longer matches its binding.')
        head = _head(path) if git_dir else None
        status = _status(path, _filters(path)) if git_dir else []
        return {**binding, 'head': head, 'dirty': bool(status) if git_dir else None, 'status': status}

    def rollback(self, binding: dict) -> bool:
        path = binding.get('path')
        if not isinstance(path, str) or self._created.get(path) != binding:
            return False
        try:
            state = self.inspect(binding)
            worktree = Path(path)
            filters = _filters(worktree)
            if state['head'] != binding['base_head'] or _status(worktree, filters, include_ignored=True):
                return False
            root = Path(binding['project_root'])
            if _git_dirs(root)[1] != binding['common_git_dir']:
                return False
            _git(root, 'worktree', 'remove', '--', path, filters=set(filters).union(_filters(root)))
        except (OSError, ValueError, subprocess.TimeoutExpired):
            return False
        del self._created[path]
        return True
