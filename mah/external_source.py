"""Explicit, in-memory sources for mah.external_import. No discovery or resolver.

Pass a tuple of Source objects. Each locator is one opaque ID or an exact HTTPS
conversation URL. Independently supply a Scope naming that ID (whole conversation),
zero-based indices or a half-open interval of timezone-aware timestamps. Multiple
selectors intersect. An excerpt is one message at index zero, with no timestamp.

export_json takes UTF-8 bytes or text containing ONE conversation object (optionally
in a singleton list). The portable shape is
{"provider":"gemini","conversation_id":"sample","messages":[
    {"role":"user","text":"Goal: shorter builds","timestamp":"2026-01-01T00:00:00Z"}]}.
Also accepts Claude uuid/chat_messages and ChatGPT current_node/mapping text
exports. Indices count visible messages on the selected branch. Explicitly hidden
nodes are represented only by their source positions in whole-conversation review.
The caller supplies only the designated export or excerpt and reports any access
failure via unavailable. Binding the locator to the envelope checks consistency,
never provenance or authorization at the provider.
"""
from dataclasses import dataclass, field
from datetime import UTC, datetime
from hashlib import sha256
import json
import re


_ID = r"[A-Za-z0-9][A-Za-z0-9_-]{0,127}"
_LINKS = {
    "chatgpt": rf"https://(?:chatgpt\.com|chat\.openai\.com)/(?:c|share)/({_ID})",
    "claude": rf"https://claude\.ai/(?:chat|share)/({_ID})",
    "gemini": rf"https://gemini\.google\.com/(?:app|share)/({_ID})",
    "manual": None,
}
_MAX_SOURCES = 8
_MAX_INPUT_BYTES = 2 * 1024 * 1024
_MAX_MESSAGES = 8192
_TIMESTAMP = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-5][0-9]:[0-5][0-9]"
                        r"(?:\.[0-9]{1,6})?(?:Z|[+-](?:[01][0-9]|2[0-3]):[0-5][0-9])")


@dataclass(frozen=True, slots=True, repr=False)
class Scope:
    conversation_id: str | None = None
    indices: tuple[int, ...] = ()
    start: str | None = None
    end: str | None = None


@dataclass(frozen=True, slots=True, repr=False)
class Source:
    provider: str
    locator: str
    scope: Scope
    export_json: bytes | str | None = None
    excerpt: str | None = None
    unavailable: str | None = None


@dataclass(frozen=True, slots=True)
class ImportGap:
    gap_reason: str
    missing: tuple[str, ...]
    source_index: int | None
    suggestion: str = "請只手動貼上指定範圍內必要的最小片段，移除私人資訊並標明來源與範圍。"


class _Invalid(ValueError):
    def __init__(self, reason, *missing):
        self.reason = reason
        self.missing = missing


def utc_time(value: str) -> datetime:
    """Strict, offset-explicit time. No implicit local clock or timezone."""
    if type(value) is not str or not _TIMESTAMP.fullmatch(value):
        raise ValueError("Expected an offset-aware timestamp")
    try:
        return datetime.fromisoformat(value).astimezone(UTC)
    except (ValueError, OverflowError):
        raise ValueError("Invalid timestamp") from None


def _locator(source):
    # Parse the entire input with a positive grammar. No unquoting, trimming,
    # path normalization, ignored query strings or authority reinterpretation.
    provider, value = source.provider, source.locator
    if type(provider) is not str or provider not in _LINKS:
        raise _Invalid("unsupported_provider", "allowed_provider")
    if type(value) is str:
        if re.fullmatch(_ID, value):
            return value, "id"
        if _LINKS[provider] and (match := re.fullmatch(_LINKS[provider], value)):
            return match[1], "url"
    raise _Invalid("invalid_locator", "single_conversation_url_or_id")


def _scope(scope, conversation_id):
    if type(scope) is not Scope or type(scope.indices) is not tuple:
        raise _Invalid("invalid_scope", "explicit_scope")
    if scope.conversation_id is not None:
        if type(scope.conversation_id) is not str or scope.conversation_id != conversation_id:
            raise _Invalid("scope_mismatch", "matching_conversation_id")
    if len(scope.indices) > _MAX_MESSAGES or any(
        type(i) is not int or not 0 <= i < _MAX_MESSAGES for i in scope.indices
    ) or len(set(scope.indices)) != len(scope.indices):
        raise _Invalid("invalid_indices", "unique_message_indices")
    if scope.start is not None or scope.end is not None:
        try:
            start, end = utc_time(scope.start), utc_time(scope.end)
            if start < end:
                return start, end
        except ValueError:
            pass
        raise _Invalid("invalid_interval", "start", "end")
    if scope.conversation_id is None and not scope.indices:
        raise _Invalid("scope_required", "conversation_id_or_indices_or_interval")
    return None


def _unique(pairs):
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError("duplicate key")
    return result


def _number(token):
    number = float(token)
    if not -float("inf") < number < float("inf"):
        raise ValueError("non-finite number")
    return number


def _decode(payload):
    try:
        if type(payload) is bytes:
            payload = payload.decode("utf-8")
        obj = json.loads(payload, object_pairs_hook=_unique, parse_constant=_number, parse_float=_number)
    except (ValueError, RecursionError):
        raise _Invalid("invalid_export", "valid_utf8_json") from None
    if type(obj) is list:
        if len(obj) != 1:
            raise _Invalid("ambiguous_export", "one_conversation")
        obj = obj[0]
    if type(obj) is not dict:
        raise _Invalid("invalid_export", "conversation_object")
    return obj


def _ancestry(obj):
    nodes, cursor = obj["mapping"], obj.get("current_node")
    if type(nodes) is not dict or not cursor or len(nodes) > _MAX_MESSAGES:
        raise _Invalid("invalid_tree", "bounded_selected_branch")
    branch, seen = [], set()
    while cursor is not None:
        if type(cursor) is not str or cursor in seen or type(nodes.get(cursor)) is not dict:
            raise _Invalid("invalid_tree", "unambiguous_ancestry")
        seen.add(cursor)
        node = nodes[cursor]
        if node.get("id", cursor) != cursor or "parent" not in node or "message" not in node:
            raise _Invalid("invalid_tree", "node_id_parent_message")
        if node["message"] is not None:
            branch.append(node["message"])
        cursor = node["parent"]
    return list(reversed(branch))


def _rows(source, conversation_id):
    if source.excerpt is not None:
        return "excerpt", [{"role": "user", "text": source.excerpt}]
    obj = _decode(source.export_json)
    shapes = set(obj).intersection(("messages", "chat_messages", "mapping"))
    if len(shapes) != 1 or obj.get("provider", source.provider) != source.provider:
        raise _Invalid("source_mismatch", "one_matching_export_format")
    ids = [obj[k] for k in ("id", "uuid", "conversation_id") if k in obj]
    if not ids or any(value != conversation_id for value in ids):
        raise _Invalid("source_mismatch", "matching_conversation_id")
    if "mapping" in obj and source.provider == "chatgpt":
        return "mapping", _ancestry(obj)
    if "chat_messages" in obj and source.provider == "claude" and "uuid" in obj:
        return "chat_messages", obj["chat_messages"]
    if "messages" in obj and "provider" in obj and "conversation_id" in obj:
        return "messages", obj["messages"]
    raise _Invalid("source_mismatch", "matching_provider_and_format")


@dataclass(frozen=True, slots=True)
class _Message:
    index: int
    text: str = field(repr=False)
    privileged: bool
    hidden_at: int | None = None


_HIDDEN_FLAGS = ("is_visually_hidden_from_conversation", "is_visually_hidden", "is_hidden", "hidden", "is_internal",
                 "is_reasoning", "is_analysis", "is_thinking", "is_private")
_PRIVATE_TYPES = {"analysis", "reasoning", "reasoning_content", "thinking", "redacted_thinking",
                  "thoughts", "thought", "chain_of_thought", "internal", "hidden", "private"}


def _nonpublic(row, shape, *, indexed):
    """Only consult envelope markers when deriving visible indices, never scan unselected text."""
    if type(row) is not dict:
        raise _Invalid("invalid_message", "message_object")
    author = row.get("author", {}) if shape == "mapping" else {}
    role = author.get("role") if isinstance(author, dict) else None
    if shape != "mapping":
        role = row.get("sender" if shape == "chat_messages" else "role")
    if isinstance(role, str) and role not in ("user", "assistant", "human"):
        if indexed and role not in ("system", "developer", "tool", "function", "analysis", "reasoning"):
            raise _Invalid("ambiguous_visibility", "visible_messages")
        return True
    content = row.get("content")
    fields = [row, row.get("metadata", {}), author]
    if isinstance(content, dict):
        fields.append(content)
    elif isinstance(content, list):
        fields.extend(part for part in content if isinstance(part, dict))
    for field in fields:
        if not isinstance(field, dict):
            raise _Invalid("ambiguous_visibility", "visible_messages")
        if any(field.get(k) for k in ("analysis", "reasoning", "thinking", "reasoning_content")):
            return True
        for name in (*_HIDDEN_FLAGS, "visible", "is_visible"):
            if name in field:
                if type(field[name]) is not bool:
                    raise _Invalid("ambiguous_visibility", "visible_messages")
                if field[name] == (name in _HIDDEN_FLAGS):
                    return True
        if "recipient" in field and field["recipient"] != "all":
            return True
        for name in ("type", "content_type", "channel", "visibility"):
            if name not in field:
                continue
            value = field[name]
            if isinstance(value, str) and value.casefold() in _PRIVATE_TYPES:
                return True
            if name in ("visibility", "channel") and value not in ("visible", "public", "all", "final"):
                raise _Invalid("ambiguous_visibility", "visible_messages")
    return False


def _message(row, index, shape):
    # External roles are evidence for quarantine only. They are never copied
    # into a live conversation. Tool metadata cannot override a benign label.
    privileged = bool(set(row).intersection(("tool_calls", "tool_call", "function_call", "tool_use")))
    if shape == "mapping":
        author, content = row.get("author"), row.get("content")
        if type(author) is not dict or type(content) is not dict or content.get("content_type") != "text":
            raise _Invalid("unsupported_message", "text_message")
        role, parts = author.get("role"), content.get("parts")
        if type(parts) is not list or not parts or any(type(p) is not str for p in parts):
            raise _Invalid("unsupported_message", "text_parts")
        text = "\n".join(parts)
        privileged |= row.get("recipient", "all") != "all"
    elif shape == "chat_messages":
        role, text = row.get("sender"), row.get("text")
        privileged |= role not in ("human", "assistant")
    else:
        role = row.get("role")
        if ("text" in row) == ("content" in row):
            raise _Invalid("unsupported_message", "one_text_field")
        text = row.get("text", row.get("content"))
    if type(role) is not str or type(text) is not str:
        raise _Invalid("unsupported_message", "role_and_text")
    text.encode("utf-8")  # Reject unpaired surrogate escapes in selected text.
    return _Message(index, text, privileged or role not in ("user", "assistant", "human"))


def _timestamp(row, shape):
    key = {"mapping": "create_time", "chat_messages": "created_at"}.get(shape, "timestamp")
    value = row.get(key)
    try:
        if shape == "mapping" and type(value) in (int, float):
            return datetime.fromtimestamp(value, UTC)
        return utc_time(value)
    except (ValueError, OverflowError, OSError):
        raise _Invalid("timestamp_unavailable", "message_timestamp") from None


@dataclass(frozen=True, slots=True)
class _Selection:
    reference: dict
    messages: tuple[_Message, ...]


def _select(source, remaining):
    if type(source) is not Source:
        raise _Invalid("invalid_source", "explicit_source")
    conversation_id, kind = _locator(source)
    interval = _scope(source.scope, conversation_id)
    indices = set(source.scope.indices)
    if source.unavailable is not None:
        reason = source.unavailable
        if type(reason) is not str or reason not in ("no_official_interface", "permission_denied", "unreadable"):
            reason = "unreadable"
        raise _Invalid(reason, "authorized_excerpt")
    if source.excerpt is None and source.export_json is None:
        raise _Invalid("no_official_interface", "designated_export_or_excerpt")
    if source.excerpt is not None and (source.export_json is not None or type(source.excerpt) is not str):
        raise _Invalid("invalid_payload", "one_text_excerpt_or_export")
    payload = source.excerpt if source.excerpt is not None else source.export_json
    if type(payload) not in (str, bytes) or (source.provider == "manual" and source.excerpt is None):
        raise _Invalid("invalid_payload", "supported_input")
    if len(payload) > remaining:
        raise _Invalid("input_too_large", "smaller_slice")
    size = len(payload.encode("utf-8")) if type(payload) is str else len(payload)
    if size > remaining:
        raise _Invalid("input_too_large", "smaller_slice")
    shape, rows = _rows(source, conversation_id)
    if type(rows) is not list or len(rows) > _MAX_MESSAGES:
        raise _Invalid("invalid_messages", "bounded_message_list")
    selected = []
    visible = 0
    last = max(indices) if indices else None
    for raw_index, row in enumerate(rows):
        if last is not None and visible > last:
            break
        if _nonpublic(row, shape, indexed=bool(indices)):
            if indices or (interval and not interval[0] <= _timestamp(row, shape) < interval[1]):
                continue
            # Preserve the native parser's private tool-text representation for
            # callers inspecting a branch. The summary never sees its text.
            text = ""
            if shape == "mapping" and row.get("recipient", "all") != "all":
                content = row.get("content")
                if isinstance(content, dict) and content.get("content_type") == "text":
                    text = _message(row, raw_index, shape).text
            selected.append(_Message(raw_index, text, True, hidden_at=raw_index))
            continue
        index = visible
        visible += 1
        if indices and index not in indices:
            continue
        if interval and not interval[0] <= _timestamp(row, shape) < interval[1]:
            continue
        selected.append(_message(row, index, shape))
    if last is not None and visible <= last:
        raise _Invalid("index_unavailable", "requested_message")
    if not selected or not any(m.hidden_at is not None or m.text.strip() for m in selected):
        raise _Invalid("empty_scope", "in_scope_text")
    # The caller can resolve source ordinal + index in its own read-only input.
    # Never surface an arbitrary ID, title, author name or original URL.
    reference = dict(provider=source.provider, locator_kind=kind, format=shape,
                     locator_sha256=sha256(source.locator.encode()).hexdigest(),
                     indices=sorted(indices), interval=[t.isoformat() for t in interval] if interval else [],
                     selected=len(selected), read_only=True)
    return _Selection(reference, tuple(selected)), size


def _select_sources(sources):
    """Private raw boundary. Validate the complete batch before making a proposal."""
    if type(sources) is not tuple or not 1 <= len(sources) <= _MAX_SOURCES:
        return ImportGap("invalid_batch", ("bounded_explicit_sources",), None)
    batch, remaining = [], _MAX_INPUT_BYTES
    for index, source in enumerate(sources):
        try:
            selection, size = _select(source, remaining)
        except _Invalid as exc:
            return ImportGap(exc.reason, exc.missing, index)
        except UnicodeError:
            return ImportGap("invalid_encoding", ("utf8_text",), index)
        batch.append(selection)
        remaining -= size
    return tuple(batch)
