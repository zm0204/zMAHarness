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


_NAME_END = re.compile(discussion._FIELD_NAME + r"\s*\Z", re.I)
_AUTH_END = re.compile(r"\b(?:bearer|basic)\s*\Z", re.I)


class _Terminal:
    """Strip ECMA-48 sequences without buffering their parameters or payload."""
    state = ""
    ambiguous = False
    _starts = {"[": "csi", "]": "string", "P": "string", "X": "string", "^": "string", "_": "string"}

    def strip(self, text):
        if not self.state and text.isascii() and "\x1b" not in text:
            return text
        out = []
        for c in text:
            # UTF-8 C1 controls and their raw, single-byte equivalents.
            if "\udc80" <= c <= "\udc9f":
                c = chr(ord(c) - 0xdc00)
            if self.state in ("string", "terminator"):
                if c in "\a\x9c" or (self.state == "terminator" and c == "\\"):
                    self.state = ""
                else:
                    self.state = "terminator" if c == "\x1b" else "string"
            elif c == "\x1b":
                self.state = "escape"
            elif "\x80" <= c <= "\x9f":
                self.state = self._starts.get(chr(ord(c) - 64), "")
            elif self.state == "escape":
                self.state = self._starts.get(c, "intermediate" if " " <= c <= "/" else "")
            elif self.state == "intermediate":
                if not " " <= c <= "/":
                    self.state = ""
            elif self.state == "csi":
                # An unfinished color sequence may consume the assignment
                # separator and the first letter of a value as its final byte.
                self.ambiguous |= c == "="
                if "@" <= c <= "~":
                    self.state = ""
            else:
                out.append(c)
        return "".join(out)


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


class FailureSummary:
    """Parse a bounded sample of short, already masked lines only on failure."""
    MAX_LINE = 1024
    _divider = re.compile(r"(?:={5,}|-{5,})")

    def __init__(self):
        self.rows = bytearray()
        self.name = self.last = ""
        self.cut = False

    @staticmethod
    def _short(text, limit):
        raw = text.encode()
        return raw if len(raw) <= limit else raw[:limit - 3].decode("utf-8", "ignore").encode() + b"..."

    def _finish(self):
        if self.name and self.last:
            row = self._short(self.name, 112) + " — ".encode() + self._short(self.last, 144) + b"\n"
            if len(self.rows) + len(row) <= LIMIT // 2:
                self.rows.extend(row)
            else:
                self.cut = True
        self.name = self.last = ""

    def feed(self, line):
        line = line.strip()
        if self.cut or not line:
            return
        kind, _, body = line.partition(" ")
        name, _, message = body.partition(" - ")
        node, _, test = name.partition("::")
        opening = body.find(" (")
        if kind in ("FAIL:", "ERROR:") and opening > 0 and body.find(")", opening + 3) >= 0:
            self._finish()
            self.name = body
        elif kind in ("FAILED", "ERROR") and node and test and message:
            self._finish()
            self.name, self.last = name, message
            self._finish()
        elif self.name:
            if self._divider.fullmatch(line) or re.match(r"Ran \d+ tests? in ", line):
                if self.last:
                    self._finish()
            else:
                self.last = line

    def prepend(self, report, sample):
        for raw in sample.splitlines():
            self.feed(raw.decode())
            if self.cut:
                break
        self._finish()
        if not self.rows:
            return
        prefix = "【自測失敗摘要】\n" + self.rows.decode() + "【輸出結尾】\n"
        available = LIMIT - len(prefix.encode())
        raw = report["output_tail"].encode()
        report["output_tail"] = prefix + raw[-available:].decode("utf-8", "ignore")
        report["output_summary_chars"] = len(prefix)
        report["output_truncated"] |= self.cut or len(raw) > available


_ASSIGN = re.compile(rf"{discussion._FIELD}|{discussion._OPTION}(?=\s|$)", re.I)
_PAIRS = {"(": ")", "[": "]", "{": "}"}
_MAX_CONTINUATION = 64


class _Continuation:
    """Track a single sensitive value, without retaining its contents."""

    def __init__(self):
        self.left = 0
        self.stack = []
        self.quote = ""

    def _scan(self, text):
        i = 0
        while i < len(text):
            c = text[i]
            if self.quote:
                if text.startswith(self.quote, i):
                    i += len(self.quote)
                    self.quote = ""
                    if not self.stack:
                        return False
                    continue
                if c == "\\":
                    i += 1
            elif c in "'\"":
                self.quote = c * 3 if text.startswith(c * 3, i) else c
                i += len(self.quote)
                continue
            elif c in _PAIRS:
                if len(self.stack) == LIMIT:
                    self.mode = "unknown"
                    return True
                self.stack.append(_PAIRS[c])
            elif self.stack and c == self.stack[-1]:
                self.stack.pop()
                if not self.stack:
                    return False
            i += 1
        return True

    def _start(self, value):
        if re.match(r"""(?i)[rubf]{1,2}["']""", value):
            value = value.lstrip("rubfRUBF")
        if not value or value.startswith(("#", "|", ">")):
            self.mode = "pending"
        elif value[0] in "([{'\"":
            self.mode = "structured"
            self.stack.clear()
            self.quote = ""
            if not self._scan(value):
                self.left = 0
        elif value.endswith("\\"):
            self.mode = "slash"
        elif value[-1] in _PAIRS:
            self._start(value[-1])
        else:
            self.mode = "indent"

    def feed(self, line, inspected):
        # A diff sign takes the place of the context column. Preserve actual
        # indentation, which the whitespace-folded inspection form has lost.
        text = normalize("NFKC", line).rstrip()
        marked = text.startswith(("+", "-")) and not text.startswith("--")
        body = text[1:] if marked else text
        value = body.lstrip()
        indent = len(body) - len(value)
        if self.left:
            if not value:
                self.left = 0
                return False
            self.left -= 1
            if self.mode == "structured":
                if not self._scan(value):
                    self.left = 0
                return True
            if self.mode == "unknown":
                return True
            if self.mode == "slash":
                if not value.endswith("\\"):
                    self.left = 0
                return True
            if self.mode == "pending":
                if not value.startswith("#"):
                    self._start(value)
                    if self.mode == "indent" and indent <= self.indent and self.bare:
                        self.mode = "unindented"
                return True
            if self.mode == "unindented" and not re.match(
                    r"(?:[\w.]+:\s|(?:FAIL|FAILED|ERROR|Traceback|Ran)\b)", value):
                return True
            if indent > self.indent or (marked and self.marked and indent == self.indent):
                return True
            self.left = 0

        for form in (text, inspected):
            match = _ASSIGN.search(form)
            if match:
                self.left = _MAX_CONTINUATION
                self.indent, self.marked = indent, marked
                rest = form[match.end():].strip()
                self._start(rest)
                # A later field can open a block after a complete inline value.
                if self.mode == "indent" or not self.left:
                    last = max(_ASSIGN.finditer(form, match.end()), key=lambda m: m.end(), default=None)
                    if last:
                        self.left = _MAX_CONTINUATION
                        match, rest = last, form[last.end():].strip()
                        self._start(rest)
                # A bare YAML key may be followed by a flush-left scalar.
                self.bare = not rest and match[0].endswith(":")
                return True
        return False


def read_tail(stream, *, staging=None, failures=None, legacy=False):
    """Read bounded line fragments; retain masking state even past eviction."""
    decoder = getincrementaldecoder("utf-8")("surrogateescape")
    redact_paths = _paths(staging, Path.home()) if staging is not None else None
    tail = bytearray()
    terminal = _Terminal()
    continuation = None if legacy else _Continuation()
    previous = context = ""
    pending = after_name = has_content = False
    in_key = mask = redacted = sanitized = truncated = False
    complete = True
    size = line_size = 0
    while True:
        raw = stream.readline(LIMIT)
        if not raw and complete:
            break
        newline = raw.endswith(b"\n")
        complete = newline or not raw
        size += len(raw)
        line_size += len(raw)
        truncated |= size > LIMIT
        decoded = decoder.decode(raw.removesuffix(b"\n"), final=complete)
        text = terminal.strip(decoded)
        clean = _clean(text)
        sanitized |= decoded != clean
        has_content |= bool(clean.strip())
        if newline and terminal.state in ("string", "terminator"):
            # Newlines in a title are payload, not a boundary in visible text.
            complete = False
        if complete and terminal.state:
            # An unterminated command may have swallowed a field separator.
            mask = True
            if terminal.state not in ("string", "terminator"):
                terminal.state = ""
        # Overlap adjacent fragments for split markers. Never release a
        # partial line before seeing whether the rest of it needs masking.
        line = previous + clean
        # Fold long whitespace runs before eviction, e.g. token ... =value.
        inspected = re.sub(r"\s+", " ", context + _clean(normalize("NFKC", text), inspect=True))
        if redact_paths:
            masked = redact_paths(line)
            redacted |= masked != line
            line, inspected = masked, redact_paths(inspected)
        # A field name on the previous nonblank line can still acquire
        # a separator. Carry only that fact, never the unbounded whitespace.
        if after_name and inspected.strip():
            if inspected.lstrip().startswith((":", "=")):
                inspected = "token" + inspected
            after_name = False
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
        mask |= terminal.ambiguous
        terminal.ambiguous = False
        if continuation:
            mask |= continuation.feed(line, inspected)
        if has_content:
            mask |= pending
            forms = (line, inspected)
            after_name = any(_NAME_END.search(form) for form in forms)
            pending = any(discussion._EMPTY_FIELD.search(form) or _AUTH_END.search(form) for form in forms)
            mask |= pending
        if mask:
            redacted = True
            line = "[REDACTED]"
        encoded = line.encode()
        if failures is not None and line_size <= FailureSummary.MAX_LINE and len(failures) + len(encoded) < 4 * LIMIT:
            failures.extend(encoded)
            failures.append(10)
        line_size = 0
        tail.extend(encoded)
        if newline:
            tail.append(10)
        if len(tail) > LIMIT:
            truncated = True
            del tail[:-LIMIT]
        if not newline:
            break
        previous = context = ""
        mask = has_content = False
    # The retained UTF-8 suffix may begin inside a codepoint.
    return dict(output_tail=tail.decode("utf-8", "ignore"), output_truncated=truncated,
                output_redacted=redacted, output_sanitized=sanitized)


@contextmanager
def capture_output(report, *, staging=None, failures=None):
    """One OS pipe for both streams. subprocess.run only waits on the CLI.

    The timeout remains independent of pipe readiness, even under continuous
    output. A leaked writer must never keep the controller from running rm.
    """
    result = {}
    read_fd, write_fd = os.pipe()

    def drain():
        try:
            with os.fdopen(read_fd, "rb") as stream:
                result.update(read_tail(stream, staging=staging, failures=failures))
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
