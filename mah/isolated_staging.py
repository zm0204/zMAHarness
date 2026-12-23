"""One host lock per private staging directory. Process exit releases the lease."""
from contextlib import contextmanager
import json
import os
import re
from uuid import uuid4

from . import delegate_workspace as dw
from .retention_files import inspect_tree, remove_tree, require


def _lock(handle):
    if os.name == "nt":
        import msvcrt
        msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
    else:
        import fcntl
        fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)


def _marker(root):
    return dict(version=1, name=root.name, identity=dw._identity(root))


def sweep(parent, *, apply):
    entries = []
    if not os.path.lexists(parent):
        return entries
    try:
        parent = dw._outside(parent)
        locks = list(parent.iterdir())
    except (OSError, ValueError) as exc:
        return [dict(action="keep", reason=str(exc))]
    for lock in locks:
        if not re.fullmatch(r"mah-[0-9a-f]{32}\.lock", lock.name):
            if not re.fullmatch(r"mah-[0-9a-f]{32}", lock.name) or not os.path.lexists(lock.with_suffix(".lock")):
                entries.append(dict(path=str(lock), action="keep", reason="unknown_staging"))
            continue
        root = lock.with_suffix("")
        entry = dict(path=str(root), action="keep")
        entries.append(entry)
        try:
            dw._info(lock)
            with lock.open("r+b") as handle:
                try:
                    _lock(handle)
                except OSError:
                    entry.update(reason="active_or_locked")
                    continue
                marker = json.loads(handle.read(1024))
                require(marker["name"] == root.name and marker["version"] == 1, "unknown_staging")
                tree = inspect_tree(root)
                if tree:
                    require(marker == _marker(root), "staging_replaced")
                    require(not any(dw._git_alias(root.joinpath(k).name) for k in tree), "nested_repository")
                    require(all(k.split("/")[0] in (".", "work", "config") for k in tree), "unknown_staging")
                    if apply:
                        remove_tree(root, tree)
                entry.update(bytes=sum(v[2] for v in tree.values() if len(v) == 4))
            if apply:
                dw._info(lock)
                lock.unlink()
            entry.update(action="deleted" if apply else "delete")
        except (OSError, KeyError, TypeError, ValueError) as exc:
            entry.update(reason=str(exc))
    return entries


@contextmanager
def staging(parent):
    sweep(parent, apply=True)
    root = parent / ("mah-" + uuid4().hex)
    lock = root.with_suffix(".lock")
    handle = lock.open("x+b")
    try:
        with handle:
            _lock(handle)
            root.mkdir(mode=0o700)
            marker = _marker(root)
            handle.write(dw.canonical(marker))
            handle.flush()
            os.fsync(handle.fileno())
            try:
                yield root
            finally:
                require(_marker(root) == marker, "staging_replaced")
                remove_tree(root, inspect_tree(root))
    finally:
        if not os.path.lexists(root) and os.path.lexists(lock):
            dw._info(lock)
            lock.unlink()
