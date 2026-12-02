"""Publish complete bytes with a same-directory temporary file."""
import os
from pathlib import Path
import secrets

_O_BINARY = getattr(os, "O_BINARY", 0)


def atomic_write(path, content):
    """Write `content` to a private temporary file, fsync it, then replace `path`.

    The temporary name is generated here and opened exactly once with O_EXCL. `tempfile` retries
    PermissionError up to 10,000 times on Windows when the directory looks writable, which hangs inside
    restricted sandboxes; a single failed attempt must surface immediately instead.
    """
    path = Path(path)
    temporary = path.parent / f"{path.name}.{secrets.token_hex(8)}.tmp"
    created = False
    try:
        descriptor = os.open(temporary, os.O_CREAT | os.O_EXCL | os.O_WRONLY | _O_BINARY, 0o600)
        created = True
        try:
            file = os.fdopen(descriptor, "wb")
        except BaseException:
            os.close(descriptor)
            raise
        with file:
            file.write(content)
            file.flush()
            os.fsync(file.fileno())
        temporary.replace(path)
    finally:
        if created:
            temporary.unlink(missing_ok=True)
