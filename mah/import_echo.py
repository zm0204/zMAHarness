"""Replace full approved excerpts only. Never persist the match index."""
from array import array
from heapq import merge
import json
import re
from unicodedata import normalize

from . import delegate_workspace as dw, import_context
from .ledger import LedgerError


# Skip everyday short phrases. Every marker is shorter than its source.
_MINIMUM = 12
_JSON_STRING = re.compile(r'"(?:[^"\\]|\\.)*"')


def _fold(text):
    return "".join(normalize("NFKC", text).split())


class Excerpts:
    def __init__(self, entries):
        self.index = {}
        for source, items in enumerate(entries, 1):
            for number, text in enumerate(items, 1):
                key = _fold(text)
                if len(key) >= _MINIMUM:
                    self.index.setdefault(key, f"【匯入{source}#{number}】")

    def text(self, text):
        if not self.index:
            return text
        folded = _fold(text)
        matches = [(key, label) for key, label in self.index.items() if key in folded]
        if not matches:
            return text
        # Map normalized spans back to the original string. If composition
        # crossed a character boundary, keep only the references.
        indices = array("I")
        for i, char in enumerate(text):
            indices.extend([i] * len(_fold(char)))
        if len(indices) != len(folded):
            return " ".join(label for _, label in matches)

        def spans(key, label):
            start = folded.find(key)
            while start >= 0:
                yield indices[start], -(indices[start + len(key) - 1] + 1), label
                start = folded.find(key, start + 1)

        out, end = [], 0
        for left, negative_end, label in merge(*(spans(*pair) for pair in matches)):
            if left >= end:
                out.extend((text[end:left], label))
            end = max(end, -negative_end)
        return "".join(out) + text[end:]

    def diagnostic(self, message):
        """Replace before masking and clipping. Never display half a reference label."""
        from .worker_result import _name
        safe = self.text(message)
        display = _name(safe)
        if safe != message and display.endswith("…"):
            labels = [label for label in self.index.values() if label in safe]
            if any(label not in display for label in labels):
                return labels[0] + ("…" if len(labels) > 1 else "")
        return display

    def copy(self, value, depth=0):
        # Judgement has already rejected malformed results. Only the display
        # copy remains, so use the same depth and marker as retained output.
        from .worker_result import _CUT, _DEPTH_LIMIT, _secret_name
        if depth > _DEPTH_LIMIT:
            return _CUT
        if isinstance(value, str):
            return self.text(value)
        if isinstance(value, list):
            return [self.copy(v, depth + 1) for v in value]
        if isinstance(value, dict):
            return {self.text(k): "[REDACTED]" if _secret_name(k) else self.copy(v, depth + 1)
                    for k, v in value.items()}
        return value

    def frame(self, raw):
        """Preserve duplicate keys and invalid frames for the existing rejection path."""
        if not raw or not self.index:
            return raw

        def quoted(match):
            try:
                value = json.loads(match[0])
            except ValueError:
                return match[0]
            safe = self.text(value)
            return match[0] if safe == value else json.dumps(safe, ensure_ascii=False)

        text = raw.decode("utf-8", "surrogateescape")
        changed = _JSON_STRING.sub(quoted, text)
        # Malformed input may contain an unquoted excerpt. Keep it invalid.
        if self.text(changed) != changed:
            return b"!" + self.text(changed).encode("utf-8", "surrogateescape")
        return changed.encode("utf-8", "surrogateescape")

    def protect(self, result, audit, problems):
        """Run after judgement and inventory, before any evidence or hashes."""
        if not self.index:
            return
        if result:
            for key in ("summary", "blocked_reason", "open_questions"):
                result[key] = self.copy(result[key])
            payload = result["template_payload"]
            for key in ("notes", "risks"):
                if key in payload:
                    payload[key] = self.copy(payload[key])
        for problem in problems:
            problem["field"] = self.text(problem["field"])
            problem["problem"] = self.text(problem["problem"])
        audit.posts_raw = self.frame(audit.posts_raw)
        audit.protect(self)
        if audit.bad_line:
            n, error, raw = audit.bad_line
            text = self.frame(raw).decode("utf-8", "replace")
            audit.bad_line = n, error, self.text(text).encode()


def valid_matches(matches):
    """File names and reference labels only. A report never carries the excerpt."""
    return (type(matches) is list and bool(matches)
            and all(type(m) is dict and m.keys() == {"path", "reference"} and type(m["path"]) is str
                    and m["path"].isprintable() and type(m["reference"]) is str
                    and re.fullmatch(r"【匯入[1-3]#[1-9][0-9]*】", m["reference"]) for m in matches))


def describe_matches(matches):
    files = {}
    for match in matches:
        files.setdefault(match["path"], []).append(match["reference"])
    return ["檔案含有匯入原文，請確認要不要保留。這是提醒，不是錯誤，不影響能不能採納。",
            *(f"  • {path}　{'、'.join(labels)}" for path, labels in files.items())]


def file_matches(database, joint, sealed, receipt):
    """Check bounded, authenticated candidate bytes. Never change project files."""
    if not sealed or "imports" not in joint:
        return {}
    entries = []
    import_context.resolve(database, joint["imports"], entries=entries)
    excerpts = Excerpts(entries)
    hits = []
    for change in receipt["changes"]:
        if change["action"] == "delete":
            continue
        path = change["path"]
        raw = dw._read(sealed.path / "candidate", path, change["after_bytes"], check_streams=True)
        if raw is None or dw._hash(raw) != change["after_sha256"]:
            raise LedgerError(30, "封存檔案與收據不符")
        folded = _fold(raw.decode("utf-8", "replace"))
        hits.extend(dict(path=path, reference=label) for key, label in excerpts.index.items() if key in folded)
    return {"import_file_matches": hits} if hits else {}
