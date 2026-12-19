"""Enumerate named data streams on local Windows files."""
import ctypes
from ctypes import wintypes
import os


ERROR_HANDLE_EOF = 38
INVALID_HANDLE_VALUE = ctypes.c_void_p(-1).value


class _FindStreamData(ctypes.Structure):
    _fields_ = [("size", ctypes.c_longlong), ("name", wintypes.WCHAR * (260 + 36))]


if os.name == "nt":
    _kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    _find_first = _kernel32.FindFirstStreamW
    _find_first.argtypes = (wintypes.LPCWSTR, ctypes.c_int, ctypes.POINTER(_FindStreamData), wintypes.DWORD)
    _find_first.restype = wintypes.HANDLE
    _find_next = _kernel32.FindNextStreamW
    _find_next.argtypes = (wintypes.HANDLE, ctypes.POINTER(_FindStreamData))
    _find_next.restype = wintypes.BOOL
    _find_close = _kernel32.FindClose
    _find_close.argtypes = (wintypes.HANDLE,)
    _find_close.restype = wintypes.BOOL


def _end_of_streams():
    error = ctypes.get_last_error()
    if error != ERROR_HANDLE_EOF:
        raise ctypes.WinError(error)
    return False


def has_named_data_stream(path):
    if os.name != "nt":
        return False
    # Normalize relative or '..' paths lexically without resolving symlinks before adding \\?\ prefix.
    raw_path = os.fspath(path)
    extended = raw_path if raw_path.startswith("\\\\?\\") else "\\\\?\\" + os.path.abspath(raw_path)
    data = _FindStreamData()
    handle = _find_first(extended, 0, ctypes.byref(data), 0)
    if handle == INVALID_HANDLE_VALUE:
        return _end_of_streams()
    try:
        while data.name == "::$DATA":
            if not _find_next(handle, ctypes.byref(data)):
                return _end_of_streams()
        return True
    finally:
        _find_close(handle)
