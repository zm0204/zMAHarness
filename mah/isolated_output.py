"""Bounded, display-only Docker exec output. Never interpret it as evidence."""
from codecs import getincrementaldecoder
from contextlib import contextmanager
import os
from pathlib import Path
import re
from threading import Thread
from unicodedata import category, normalize

from . import shared_discussion as discussion


LIMIT = 16 * 1024
_KEY = re.compile(r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY|-----END [A-Z0-9 ]*PRIVATE KEY-----", re.I)


def _clean(text, *, inspect=False):
    # surrogateescape keeps invalid bytes distinguishable from valid U+FFFD.
    if text.isascii() and text.isprintable():
        return text
    text = discussion._INVISIBLE.sub("", text)
    if inspect:
        # Keep separators for rules like "Bearer <value>" even when the
        # display form discards the control character. Drop invalid bytes.
        return "".join(" " if c.isspace() else c for c in text
                       if c.isspace() or category(c) not in ("Cc", "Cf", "Cs"))
    return "".join("\ufffd" if category(c) == "Cs" else " " if c == "\t" else c
                   for c in text if category(c) not in ("Cc", "Cf", "Zl", "Zp") or c == "\t")


def _paths(staging, home):
    """Native, slash-normalized, WSL and Docker Desktop bind-source spellings."""
    replacements = {}
    for original, label in ((home, "[HOME]"), (staging, "[STAGING]")):
        path = str(original).replace("\\", "/").rstrip("/")
        if not path:
            continue
        forms = {path}
        drive = re.match(r"^(?:([a-z]):|/mnt/([a-z]))(/.*)$", path, re.I)
        if drive:
            letter = (drive[1] or drive[2]).lower()
            forms.update(prefix + letter + drive[3] for prefix in
                         ("/mnt/", "/host_mnt/", "/run/desktop/mnt/host/", "/"))
            forms.add(letter + ":" + drive[3])
        for form in forms:
            for value in (form, form.replace("/", "\\"), form.replace("/", "\\\\")):
                replacements[value.casefold()] = label
                replacements[value.replace(" ", r"\040").casefold()] = label
    if not replacements:
        return None
    pattern = re.compile("|".join(map(re.escape, sorted(replacements, key=len, reverse=True))), re.I)
    return lambda line: pattern.sub(lambda m: replacements.get(m[0].casefold(), "[PATH]"), line)


def read_tail(stream, *, staging=None):
    """Read bounded line fragments; retain masking state even past eviction."""
    decoder = getincrementaldecoder("utf-8")("surrogateescape")
    redact_paths = _paths(staging, Path.home()) if staging is not None else None
    tail = bytearray()
    previous = context = ""
    in_key = mask = redacted = sanitized = truncated = False
    complete = True
    size = 0
    while True:
        raw = stream.readline(LIMIT)
        if not raw and complete:
            break
        newline = raw.endswith(b"\n")
        complete = newline or len(raw) < LIMIT
        size += len(raw)
        truncated |= size > LIMIT
        text = decoder.decode(raw.removesuffix(b"\n"), final=complete)
        clean = _clean(text)
        sanitized |= text != clean
        # Overlap adjacent fragments for split markers. Never release a
        # partial line before seeing whether the rest of it needs masking.
        line = previous + clean
        # Fold long whitespace runs before eviction, e.g. token ... =value.
        inspected = re.sub(r"\s+", " ", context + _clean(normalize("NFKC", text), inspect=True))
        if redact_paths:
            masked = redact_paths(line)
            redacted |= masked != line
            line, inspected = masked, redact_paths(inspected)
        mask |= in_key
        for form in (line,) if line == inspected else (line, inspected):
            for marker in _KEY.finditer(form):
                in_key = marker[0].upper().startswith("-----BEGIN")
                mask = True
            if not mask:
                mask = bool(discussion._PRIVATE.search(form) or discussion._SENSITIVE.search(form))
        if not complete:
            previous, context = line[-LIMIT:], inspected[-LIMIT:]
            continue
        if mask:
            redacted = True
            line = "[REDACTED]"
        tail.extend(line.encode())
        if newline:
            tail.append(10)
        if len(tail) > LIMIT:
            truncated = True
            del tail[:-LIMIT]
        if not newline:
            break
        previous = context = ""
        mask = False
    # The retained UTF-8 suffix may begin inside a codepoint.
    return dict(output_tail=tail.decode("utf-8", "ignore"), output_truncated=truncated,
                output_redacted=redacted, output_sanitized=sanitized)


@contextmanager
def capture_output(report, *, staging=None):
    """One OS pipe for both streams. subprocess.run only waits on the CLI.

    The timeout remains independent of pipe readiness, even under continuous
    output. A leaked writer must never keep the controller from running rm.
    """
    result = {}
    read_fd, write_fd = os.pipe()

    def drain():
        try:
            with os.fdopen(read_fd, "rb") as stream:
                result.update(read_tail(stream, staging=staging))
        except OSError:
            pass  # No result: caller fails closed.

    reader = Thread(target=drain, daemon=True)
    try:
        reader.start()
    except BaseException:
        os.close(read_fd)
        os.close(write_fd)
        raise
    try:
        yield write_fd
    finally:
        os.close(write_fd)
        reader.join(timeout=1)
        if not reader.is_alive():
            report.update(result)
