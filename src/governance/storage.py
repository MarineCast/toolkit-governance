"""Operational raw/tmp storage beside the final Governance products."""
from contextlib import contextmanager
from contextvars import ContextVar
from pathlib import Path
import json
import os
from datetime import UTC, datetime
import shutil
import tempfile
import tomllib


def outside_checkout(path):
    """Reject data writes inside a toolkit checkout (including installed callers)."""
    path = Path(path).resolve()
    for parent in (path, *path.parents):
        project = parent / 'pyproject.toml'
        if project.is_file() and tomllib.loads(project.read_text()).get('project', {}).get('name') == 'toolkit-governance':
            raise ValueError('Governance data must be outside the toolkit checkout')
    return path


_DATA_DIRECTORY = ContextVar('governance_data_directory', default=None)


@contextmanager
def data_scope(directory):
    token = _DATA_DIRECTORY.set(Path(directory).resolve() if directory else None)
    try:
        yield
    finally:
        _DATA_DIRECTORY.reset(token)


def storage_directory(document):
    if _DATA_DIRECTORY.get() is not None:
        return _DATA_DIRECTORY.get()
    from .run_settings import resolve_settings
    settings = resolve_settings(workspace=document.workspace)
    return settings.output_directory or document.workspace / 'Data/Governance'


def data_path(document, value):
    """raw/ and tmp/ settings are relative to the configured delivery directory."""
    path = Path(value).expanduser()
    if path.parts and not path.is_absolute() and path.parts[0] in {'raw', 'tmp'}:
        root = storage_directory(document)
        outside_checkout(root / path)
        return root / path
    return document.resolve_path(value)


def operational_root(output, name):
    output = outside_checkout(output)
    root = output / name
    if root.is_symlink():
        raise ValueError(f'Governance {name} directory cannot be a symbolic link')
    root.mkdir(parents=True, exist_ok=True)
    return root


@contextmanager
def staging_directory(output, prefix):
    root = operational_root(output, 'tmp')
    work = Path(tempfile.mkdtemp(prefix=prefix, dir=root))
    manifest = root / (work.name + '.json')
    from . import __version__
    manifest.write_text(json.dumps({'owner': 'toolkit-governance', 'version': __version__,
        'purpose': prefix.rstrip('-'), 'path': str(work), 'pid': os.getpid(),
        'created_at_utc': datetime.now(UTC).isoformat()}) + '\n')
    preserve = False
    try:
        yield work
    except RecoveryRequired:
        preserve = True
        raise
    finally:
        if not preserve:
            shutil.rmtree(work)
            manifest.unlink()
        try:
            root.rmdir()  # Only an empty operational directory is disposable.
        except OSError:
            pass


def check_destination(output, overwrite):
    output = outside_checkout(output)
    for name in ('raw', 'tmp'):
        member = output / name
        if member.is_symlink() or (member.exists() and not member.is_dir()):
            raise ValueError('Operational raw/tmp paths must be directories, not symlinks')
    if (output / 'catalog.json').exists():
        if not overwrite:
            raise FileExistsError(output)
        from .products import validate_products
        validate_products(output)
    elif output.exists() and any(p.name not in {'raw', 'tmp'} for p in output.iterdir()):
        raise ValueError('Output contains unrecognized files without a catalog')
    return output


def install_products(staging, output):
    """Install catalog last, rolling back handled failures; preserve raw/tmp."""
    from .products import validate_products
    backup = staging / 'previous'
    backup.mkdir()
    old = [p for p in output.iterdir() if p.name not in {'raw', 'tmp'}]
    incoming = [p for p in staging.iterdir() if p != backup]
    incoming.sort(key=lambda p: p.name == 'catalog.json')
    saved, installed = [], []
    try:
        for path in old:
            path.rename(backup / path.name)
            saved.append(path.name)
        for path in incoming:
            path.rename(output / path.name)
            installed.append(path.name)
        validate_products(output)
    except BaseException:
        try:
            for name in reversed(installed):
                (output / name).rename(staging / name)
            for name in reversed(saved):
                (backup / name).rename(output / name)
        except BaseException as error:
            raise RecoveryRequired(f'Recovery files retained in {staging}') from error
        raise


class RecoveryRequired(RuntimeError):
    """Installation rollback could not complete; retain staging for recovery."""


_LOCKED = ContextVar('governance_data_locks', default=())


@contextmanager
def operation_lock(output):
    output = outside_checkout(output)
    if output in _LOCKED.get():
        yield
        return
    for name in ('raw', 'tmp'):
        member = output / name
        if member.is_symlink() or (member.exists() and not member.is_dir()):
            raise ValueError('Operational raw/tmp paths must be directories, not symlinks')
    tmp = operational_root(output, 'tmp')
    lock = tmp / 'update.lock'
    with lock.open('x'):
        pass
    token = _LOCKED.set((*_LOCKED.get(), output))
    try:
        yield
    finally:
        _LOCKED.reset(token)
        lock.unlink(missing_ok=True)
        try:
            tmp.rmdir()
        except OSError:
            pass
