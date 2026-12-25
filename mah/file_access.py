"""Who may use a file or folder: kept, inherited and compared exactly as the system stores it.

A rename keeps the access that a file already has. So a file that is prepared somewhere else gets its final
access before it moves, and nothing in the project ever has a wrong one, not even for a moment.

Windows: the access list with its inherited marks, protection and integrity level, and the read-only mark.
Linux: owner, group, permission bits and the access list. Extended labels such as SELinux are not handled.
"""
from contextlib import contextmanager
import ctypes
from hashlib import sha256
import json
import os
from pathlib import Path
from secrets import token_hex
import shutil
import stat

from .ledger import LedgerError

_ACCESS, _DEFAULT = "system.posix_acl_access", "system.posix_acl_default"

if os.name == "nt":
    from ctypes import wintypes

    _OWNER, _LISTS, _LIST, _LEVEL = 0x01, 0x14, 0x04, 0x10  # Which parts of a security descriptor are meant.
    _PROTECTED = 0x1000
    _OWNER_RIGHTS = bytes.fromhex("010100000000000304000000")  # S-1-3-4: rules for whoever owns the file.
    _CLOSED_TO = {"010100000000000512000000", "01020000000000052000000020020000", _OWNER_RIGHTS.hex()}
    _advapi32 = ctypes.WinDLL("advapi32", use_last_error=True)
    _get = _advapi32.GetFileSecurityW
    _get.argtypes = (wintypes.LPCWSTR, wintypes.DWORD, ctypes.c_void_p, wintypes.DWORD, ctypes.POINTER(wintypes.DWORD))
    _get.restype = wintypes.BOOL
    _write = _advapi32.SetFileSecurityW
    _write.argtypes = (wintypes.LPCWSTR, wintypes.DWORD, ctypes.c_void_p)
    _write.restype = wintypes.BOOL


# ---- Windows ------------------------------------------------------------------------------------------
def _long(path):
    path = os.path.abspath(path)
    return path if path.startswith("\\\\") else "\\\\?\\" + path


def _failed(path):
    code = ctypes.get_last_error()
    return OSError(None, ctypes.FormatError(code), str(path), code)


def _raw(path, parts):
    """The security descriptor as one block of bytes, exactly as stored."""
    size = wintypes.DWORD()
    _get(_long(path), parts, None, 0, ctypes.byref(size))
    block = ctypes.create_string_buffer(size.value)
    if not size.value or not _get(_long(path), parts, block, size, ctypes.byref(size)):
        raise _failed(path)
    return block.raw


def _put(path, block, parts):
    """Store the block as it is. Nothing is worked out again and nothing below a folder is touched."""
    control = int.from_bytes(block[2:4], "little")
    # Without these requests the system drops the note that the list was inherited automatically.
    control |= (control & 0x0C00) >> 2
    if not _write(_long(path), parts, block[:2] + control.to_bytes(2, "little") + block[4:]):
        raise _failed(path)


def _rules(block, at):
    """Every rule of the list whose position is stored at this place. None: there is no list at all."""
    start = int.from_bytes(block[at:at + 4], "little")
    if not start:
        return None
    rules, place = [], start + 8
    for _ in range(int.from_bytes(block[start + 4:start + 6], "little")):
        size = int.from_bytes(block[place + 2:place + 4], "little")
        rules.append(block[place:place + size].hex())
        place += size
    return rules


def _owner(block):
    start = int.from_bytes(block[4:8], "little")
    return block[start:start + 8 + 4 * block[start + 1]]


def _closed(path):
    """Whether only the system, the administrators and the owner may use it, all of them fully."""
    rules = _rules(_raw(path, _LIST), 16) or []
    # A rule as hex text: kind (00 allows), marks, size, rights (all of them, low byte first) and the account.
    return len(rules) == 3 and {rule[16:] for rule in rules if (rule[:2], rule[8:16]) == ("00", "ff011f00")} == _CLOSED_TO


def _copy_lists(source, target):
    block = _raw(source, _LISTS)
    if _rules(block, 12) or _rules(_raw(target, _LEVEL), 12):  # Setting a level needs more rights, so only if needed.
        _put(target, block, _LEVEL)
    _put(target, block, _LIST)


# ---- Linux --------------------------------------------------------------------------------------------
def _attribute(path, name):
    try:
        return os.getxattr(path, name, follow_symlinks=False)
    except OSError:  # None is set, or this file system has none.
        return None


def _set(path, name, value):
    if value != _attribute(path, name):
        if value is None:
            os.removexattr(path, name, follow_symlinks=False)
        else:
            os.setxattr(path, name, value, follow_symlinks=False)


def _who(path):
    info = os.lstat(path)
    return info.st_uid, info.st_gid


def _more(path, name):
    """The rules of an access list. The owner, the mask and the others are the permission bits themselves."""
    raw = _attribute(path, name) or b""
    entries = [raw[at:at + 8] for at in range(4, len(raw), 8)]
    return [entry.hex() for entry in entries if name == _DEFAULT or entry[0] in (2, 4, 8)]


# ---- Both ---------------------------------------------------------------------------------------------
def read(path):
    """Everything that decides who may use this path, in a form that can be compared."""
    info = os.lstat(path)
    if os.name == "nt":
        block = _raw(path, _LISTS)
        return [bool(int.from_bytes(block[2:4], "little") & _PROTECTED), _rules(block, 16), _rules(block, 12) or [],
                stat.S_ISREG(info.st_mode) and not info.st_mode & stat.S_IWRITE]
    return [*_who(path), stat.S_IMODE(info.st_mode), _more(path, _ACCESS),
            _more(path, _DEFAULT) if stat.S_ISDIR(info.st_mode) else []]


def digest(path):
    return sha256(json.dumps(read(path)).encode()).hexdigest()


@contextmanager
def _clear(path):
    try:
        yield
    except LedgerError:
        raise
    except (OSError, IndexError, ValueError) as exc:
        raise LedgerError(20, f"無法讓 {path} 的存取權限維持原樣，已停下，專案裡的檔案沒有改變。"
                              "請先確認你能讀取和修改它的權限設定") from exc


def keep(source, target, mode=None):
    """Give target, a private file that nobody uses yet, the same access as source. mode replaces the Linux bits."""
    with _clear(source):
        wanted = read(source)
        if os.name == "nt":
            mine, theirs = _raw(target, _OWNER), _raw(source, _OWNER)
            if _owner(mine) != _owner(theirs):
                try:
                    _put(target, theirs, _OWNER)
                except OSError as exc:
                    # Usually only an administrator can. The list decides, unless it speaks about the owner.
                    if any(rule[16:] == _OWNER_RIGHTS.hex() for rule in wanted[1] or ()):
                        raise LedgerError(20, f"{source} 的擁有者是另一個帳號，寫回後無法維持原本的存取權限，已停下，"
                                              "專案裡的檔案沒有改變。請先把檔案的擁有者改成自己") from exc
            _copy_lists(source, target)
            if wanted[3]:
                os.chmod(target, stat.S_IREAD)
        else:
            uid, gid = _who(source)
            if _who(target) != (uid, gid):
                try:
                    os.chown(target, uid, gid, follow_symlinks=False)
                except OSError as exc:
                    raise LedgerError(20, f"{source} 的擁有者或群組不是你能設定的，寫回後無法維持原本的存取權限，已停下，"
                                          "專案裡的檔案沒有改變。請先把檔案的擁有者和群組改成自己的") from exc
            _set(target, _ACCESS, _attribute(source, _ACCESS))
            if mode is not None:
                wanted[2] = mode
            os.chmod(target, wanted[2])
        if read(target) != wanted:
            raise OSError("access differs after it was set")


@contextmanager
def as_in(folder, work):
    """A temporary folder inside work. What is made in it gets the access that it would get in folder.

    The system itself applies its rules: inherited lists, the umask, the group and the default list.
    """
    place = Path(work) / ("as-" + token_hex(8))
    place.mkdir(mode=0o700)
    try:
        with _clear(folder):
            if os.name == "nt":
                _copy_lists(folder, place)
                if _rules(_raw(place, _LIST), 16) != _rules(_raw(folder, _LIST), 16):
                    raise OSError("access differs after it was set")
            else:
                info = os.lstat(folder)
                _set(place, _DEFAULT, _attribute(folder, _DEFAULT))
                if info.st_mode & stat.S_ISGID:
                    if _who(place)[1] != info.st_gid:
                        os.chown(place, -1, info.st_gid)
                    os.chmod(place, 0o2700)
                    if not os.lstat(place).st_mode & stat.S_ISGID:
                        raise OSError("the group of the folder cannot be kept")
                elif os.lstat(place).st_mode & stat.S_ISGID:
                    os.chmod(place, 0o700)
                    os.chown(place, -1, os.getegid())
        yield place
    finally:
        shutil.rmtree(place, ignore_errors=True)  # Normally empty by now. Nobody else knows this folder.


def create(path, raw, *, executable=False):
    """A new file with the ordinary access of its place, complete on disk before it is used."""
    descriptor = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY | getattr(os, "O_BINARY", 0),
                         0o777 if executable else 0o666)
    with os.fdopen(descriptor, "wb") as file:
        file.write(raw)
        file.flush()
        os.fsync(file.fileno())


# ---- Folders of mah itself ----------------------------------------------------------------------------
def folder(path):
    """A folder for mah's own files. Linux: only for its owner. Windows: the same as the folder that holds it.

    There mode=0o700 shuts out every other account (Python 3.12.4 and later), also the sandbox account that the
    author let into the state folder on purpose.
    """
    if os.name == "nt":
        path.mkdir(exist_ok=True)
        reopen(path)
    else:
        path.mkdir(mode=0o700, exist_ok=True)
    return path


def reopen(path):
    """Windows: undo what an older version closed that way. Any other rules are the author's own and stay."""
    if os.name != "nt" or not _closed(path) or _closed(path.parent):
        return
    usual = path.with_name("as-" + token_hex(8))
    usual.mkdir() if path.is_dir() else usual.touch()
    try:
        _copy_lists(usual, path)
    finally:
        usual.rmdir() if path.is_dir() else usual.unlink()
