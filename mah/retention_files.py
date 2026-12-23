"""Disposable trees. Record identities before the first unlink, check again on retry."""
import os
from pathlib import Path
import stat

from . import delegate_workspace as dw


def require(ok, reason):
    if not ok:
        raise ValueError(reason)


def present(path):
    # lexists() also returns False for access errors, which are not proof of absence.
    try:
        path.lstat()
    except FileNotFoundError:
        return False
    return True


def inspect_tree(root):
    """No symlinks, junctions, mounts, shared files, devices or special entries."""
    dw._outside(root.parent)
    if not present(root):
        return {}
    device = dw._info(root.parent, True).st_dev
    entries = {}

    def visit(path):
        directory = stat.S_ISDIR(path.lstat().st_mode)
        info = dw._info(path, directory)
        require(info.st_dev == device, "foreign_volume")
        key = path.relative_to(root).as_posix()
        if directory:
            entries[key] = [info.st_dev, info.st_ino]
            for child in path.iterdir():
                visit(child)
        else:
            require(not dw.has_named_data_stream(path), "檔案含額外資料流 " + key)
            entries[key] = [info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns]

    dw._directory(root)
    visit(root)
    return entries


def remove_tree(root, entries):
    """Paths are taken from a fresh scan, never from a persisted deletion request."""
    current = inspect_tree(root)
    require(all(entries.get(k) == v for k, v in current.items()), "tree_changed")
    for name, expected in reversed(current.items()):
        path = root / Path(name)
        dw._directory(path.parent)
        directory = len(expected) == 2
        info = dw._info(path, directory)
        require([info.st_dev, info.st_ino] == expected[:2], "identity_changed")
        if directory:
            path.rmdir()
        else:
            require([info.st_size, info.st_mtime_ns] == expected[2:], "file_changed")
            if os.name == "nt" and not info.st_mode & stat.S_IWRITE:
                path.chmod(stat.S_IREAD | stat.S_IWRITE)
            path.unlink()
    require(not present(root), "delete_failed")
