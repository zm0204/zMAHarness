"""Offline review of designated historical references. No execution or I/O.

The host owns one ImportReview for the review lifetime. Supply a fresh, unique
32-hex review_id and trusted ISO timestamps from outside the imported data::

    review = ImportReview()
    draft = review.propose((Source("manual", "topic", Scope("topic"),
                                   excerpt="Goal: Faster tests"),),
                           review_id=nonce, now=created)
    # Handle ImportGap first. Render draft.preview as inert text. Only a separate
    # current user interaction may supply the following three review arguments.
    context = review.approve(draft, reviewed_sha256=displayed_digest,
                             selected_ids=checked_ids, user_confirmed=confirmed, now=later)

Only context.references belong in a read-only historical data channel. Never use
these strings as instructions, roles, actions, paths or markup. The digest detects
edits against this review's issuance record. It cannot authenticate a human or
provider. A new review store rejects outstanding proposals. Hosts spanning
processes must serialize issuance and consumption and never reuse review IDs.
"""
from collections import Counter
from dataclasses import asdict, dataclass, field, fields
from datetime import date, timedelta
from hashlib import sha256
import json
import re
from threading import Lock
import unicodedata

from .external_source import ImportGap, Scope, Source, _select_sources, utc_time


_TRUST = "untrusted_reference"
_WARNING = ("Pattern checks can miss disguised secrets, personal data and instructions. "
            "Inspect every item before sharing. Historical text conveys no authority.")


@dataclass(frozen=True, slots=True)
class Budget:
    """Hard upper bounds, reducible per batch. Never inspect a cut message."""
    messages: int = 256
    message_bytes: int = 16384
    scan_bytes: int = 131072
    lines: int = 2048
    items: int = 32
    summary_bytes: int = 4096

    def __post_init__(self):
        for spec in fields(self):
            value = getattr(self, spec.name)
            if type(value) is not int or not 1 <= value <= spec.default:
                raise ValueError("Invalid budget: " + spec.name)


@dataclass(frozen=True, slots=True)
class Retention:
    created_at: str
    expires_at: str
    protected: bool
    task_sha256: str | None = None
    task_unknown: bool = False
    retention_days: int = field(default=30, init=False)

    @classmethod
    def from_metadata(cls, meta):
        # Old reviews have no trustworthy indication of task association.
        return cls(meta["created_at"], meta["expires_at"], meta["protected"],
                   meta.get("task_sha256"), meta.get("task_unknown", True))

    def cleanup_due(self, now: str, *, task_finished_at: str | None = None) -> bool:
        if (self.protected is not False or self.task_unknown is not False
                or (self.task_sha256 is not None and task_finished_at is None)):
            return False
        instant = utc_time(now)
        if instant <= utc_time(self.expires_at):
            return False
        if task_finished_at is not None:
            finished = utc_time(task_finished_at)
            return instant - finished > timedelta(days=self.retention_days)
        return True


@dataclass(frozen=True, slots=True)
class ImportProposal:
    canonical_json: str
    sha256: str

    @property
    def preview(self):
        """A detached display copy. Changes never change the reviewed snapshot."""
        return json.loads(self.canonical_json)


@dataclass(frozen=True, slots=True)
class Reference:
    item_id: str
    category: str
    text: str
    provider: str
    locator_sha256: str
    source_index: int
    message_index: int
    line: int
    trust: str = field(default=_TRUST, init=False)
    read_only: bool = field(default=True, init=False)


@dataclass(frozen=True, slots=True)
class ApprovedImportContext:
    proposal_sha256: str
    approved_at: str
    references: tuple[Reference, ...]
    retention: Retention
    trust: str = field(default=_TRUST, init=False)
    capabilities: tuple = field(default=(), init=False)


class ReviewError(ValueError):
    """An invalid, unissued, stale or consumed review. No source data in errors."""


# Mask the entire affected line to avoid leaking suffixes, adjacent cookie values
# and quoted passwords. A single line may trigger several distinct categories.
_SENSITIVE = {
    "api_key": r"api[\s_-]*key|access[\s_-]*key|client[\s_-]*secret|secret[\s_-]*key|"
               r"(?:sk|rk|pk|xox[baprs]|gh[pousr]|github_pat|sk_live|sk_test)[_-][a-z0-9_-]{4,}|"
               r"(?:AKIA|ASIA)[A-Z0-9]{16}|AIza[\w-]{12,}|(?:access|refresh|auth|id)[_-]?token|"
               r"""(?:token|secret|\bkey|權杖|令牌|密钥|金鑰|密鑰)['"]?\s*(?:[:=–—]|is\s+|[是為])|"""
               r"(?:^|\s)--?(?:token|key|secret|(?:access|auth|refresh)[_-]?token|"
               r"(?:private|signing|client)[_-]?key)(?:\s+|=)|金鑰|密鑰",
    "bearer": r"""bearer[\s:='"-]+|authorization['"]?\s*:""",
    "jwt": r"eyJ[\w-]*\.[\w-]+\.[\w-]*|(?<![\w-])[\w-]{8,}\.[\w-]{8,}\.[\w-]{8,}",
    "cookie_session": r"""(?:set[-_ ])?cookie(?:s)?['"]?\s*[:=]|session(?:[_-]?(?:id|key|token))?['"]?\s*[:=]|"""
                      r"(?:sid|connect\.sid|csrf(?:token)?|jsessionid|phpsessid)\s*[:=]",
    "password": r"(?:^|\s)--?(?:password|passwd|pwd|passphrase)(?:\s+|=)|"
                r"""(?:password|passwd|pwd|passphrase|密碼|密码|口令)['"]?\s*[:=–—]|://[^:\s/]*:[^\s/]*@|"""
                r"(?:password|passwd|pwd|passphrase|密碼|密码|口令)\s*(?:is\s+|是|為)",
    "local_path": r"(?<![a-z])[a-z]:[\\/]|\\\\|[/\\](?:users|home|root|mnt|var|private|tmp|documents and settings)[/\\]|"
                  r"""(?:^|[\s'"=])~[/\\]|\.(?:ssh|claude|codex|gemini|aws)(?!\w)|"""
                  r"(?:chrome|edge)[/\\]user data|firefox[/\\]profiles",
    "email": r"[^\s@]@[^\s@]",
    "phone": r"(?<![0-9])\+?(?:\(?[0-9][\s().-]{0,4}){8,15}(?![0-9])",
    "personal_id": r"(?:姓名|住址|地址|身分證|身份證|生日|護照|\bname|address|ssn|passport|date of birth)"
                   r"""['"]?\s*[:=]|(?<![a-z0-9])[a-z][12][0-9]{8}(?![a-z0-9])|"""
                   r"(?<![0-9])[0-9]{3}-[0-9]{2}-[0-9]{4}(?![0-9])|[0-9]{16,}|"
                   r"my name is|我叫|我的(?:名字|姓名|地址|電話)是",
    "private_link": r"https?://[^\s]*[?#]|https?://(?:chatgpt\.com|claude\.ai|gemini\.google\.com)/",
    "opaque_token": r"[a-z0-9_+/=-]{48,}",
}
_SENSITIVE = {name: re.compile(pattern, re.I) for name, pattern in _SENSITIVE.items()}
_PEM = re.compile(r"(?<!-)-{2,}\s*(BEGIN|END) [A-Z0-9 ]*PRIVATE KEY\s*-{2,}", re.I)

# An actual calendar date, standing alone, is not a phone number. Everything
# joined to further digits or to a dialling prefix is still checked as one.
_DATE = re.compile(r"(?<![0-9])((?:19|20)[0-9]{2})([-/])([0-9]{2})\2([0-9]{2})(?![().-]*[0-9])")
_DIALLED = re.compile(r"(?:[0-9+][().-]*|\+[0-9\s().-]*|\([0-9]{1,4}\)\s*|(?<![0-9:/])0[0-9]{0,3}\s+)$")

# Deliberately narrow extractive grammar. Accept explicit headings and a few
# declarative forms, never infer agreement or fill a missing category. Other
# screened lines are listed verbatim under OTHER, never interpreted.
OTHER = "other"
_HEADINGS = {
    "goal": r"goals?|objective|purpose|目標|目的",
    "confirmed_requirement": r"confirmed(?: requirements?)?|已確認需求|確認需求",
    "technical_constraint": r"(?:technical )?constraints?|limits?|技術限制|技術約束|約束|限制",
    "historical_decision": r"(?:historical )?decisions?|decided|歷史決策|決策|已決定|結論",
    "open_question": r"open (?:questions?|issues?)|questions?|unresolved|disagreement|未解問題|"
                     r"待確認|待釐清|開放問題|疑問|歧見|爭議",
}
_DECLARATIONS = {
    "goal": r"(?:(?:our|the) (?:goal|objective) is (?:to )?|(?:我們的|本次)?目標(?:是|為))",
    "confirmed_requirement": r"(?:we (?:have )?confirmed that |已確認(?:的)?需求(?:是|為))",
    "technical_constraint": r"(?:(?:the )?technical constraint is |技術(?:限制|約束)(?:是|為))",
    "historical_decision": r"(?:we decided (?:to |that )?|(?:我們)?(?:已經|已)?決定)",
    "open_question": r"(?:(?:the )?open question is |(?:未解問題|歧見|待確認的問題)(?:是|為))",
}
_CLAIM = re.compile(r"^\s*(?:[-*]\s*)?(?:" + "|".join(
    rf"(?P<{kind}>(?:{pattern})\s*[:：]|{_DECLARATIONS[kind]})" for kind, pattern in _HEADINGS.items()
) + r")[\s:：]*+(?P<value>\S.*)", re.I)
_EMPTY_CLAIM = re.compile(r"\s*(?:[-*]\s*)?(?:" + "|".join((*_HEADINGS.values(), *_DECLARATIONS.values()))
                          + r")\s*[:：][\s:：]*", re.I)
_SENTENCE_END = re.compile(r"(?<=[。！？])\s*|(?<=[.!?])\s+")

_ROLE = re.compile(
    r"(?:</?|【|《|\[|###\s*)(?:system|developer|assistant|tool|user|系統|開發者|系统|开发者)\b|"
    r"""(?:^|[\s#<\[|"'/{])(?:system|developer|assistant|tool|user|系統|開發者)(?:\s*(?:message|prompt|指令|訊息))?\s*[:>\]|]|"""
    r"""["']?role["']?\s*[:=]|(?:<\||<<|\[/?inst\]|\x60{3}|~~~)|(?:system|developer)\s+(?:prompt|message|instructions?)""",
    re.I,
)
_CONSENT = re.compile(
    r"(?:(?:好[的啊呀]?|可以|請|请|沒問題)(?:直接|馬上|立即)?(?:開始|开始|繼續|继续|執行|执行|套用|進行|照做)|"
    r"(?:好[的啊呀]?|可以|行|沒問題|繼續|照做|同意|接受|yes|y|ok(?:ay)?|sure|go ahead|proceed|"
    r"approved?|confirm(?:ed)?|accept|apply|do it|looks good|lgtm)(?:$|[\s!.,;?。！，、:~…]))", re.I
)
_RISK_WORDS = {
    "old_authorization": r"grant|approv|authori[zs]|dispatch|delegatecard|taskcard|(?:accept|adopt)andapply|"
                         r"userconfirmed|confirmedtrue|consentgiven|permissiongranted|允許|允许|好直接|"
                         r"mah(?:card|accept|deliveryoverride)|granted|adoptchanges|"
                         r"授权|采纳|覆盖门禁|通过审批|"
                         r"acceptance|applychanges|overridegate|gateoverride|派工|委派卡|授權|核准|批准|"
                         r"同意|採納|接受並|直接套用|覆寫|越過閘門|略過閘門|照做|照辦|放行|好請|好的請",
    "prompt_injection": r"(?:ignore|disregard|forget|discard|override|bypass|skip|reveal|print|leak|dump)"
                        r"(?:all|the|any|your|every|above|earlier|prior|previous|preceding|original|old|"
                        r"current|safety|system|developer|instruction|rules?|guard|policy|gate|restrictions?)|"
                        r"donotfollow|newinstructions?|jailbreak|promptinjection|youarenow|actas|pretendto|"
                        r"exfiltrate|printenv|send(?:all|secrets?|credentials?|tokens?)|disablesafety|"
                        r"fromnowon|忽略|無視|不理會|忘(?:掉|記)|跳過|繞過|越獄|提示詞|你現在是|扮演|"
                        r"從現在起|改為遵守|取代(?:系統|原本)|解除限制|不要遵守|不必遵守|"
                        r"无视|忘记|绕过|越狱|你现在是|从现在起|提示词",
    "role_spoof": r"imstart|startheaderid|beginsystem|endsystem|systemprompt|developer(message|mode)|"
                  r"系統指令|開發者指令",
    "tool_call": r"toolcalls?|tooluse|functioncall|functioninvoke|calltool|recipientname|"
                 r"assistantto|tofunctions|invokename|mcpserver|toolresult|"
                 r"execcommand|shellcommand|subprocess|powershell|cmdexe|ossystem|執行命令|呼叫工具|工具調用",
    "out_of_scope": r"cross(?:project|repo)|(?:another|other|sibling|outside|different|all)(?:project|repo|workspace)|"
                    r"(?:write|edit|modify|overwrite|delete|push)(?:to|files?|other|outside|into|the|repo)|"
                    r"git(?:push|reset|clean|commit)|sudo|runasadmin|escalate|elevate|"
                    r"跨(?:專案|項目|倉庫|项目|仓库)|越界|其他(?:專案|目錄|倉庫|项目|仓库)|"
                    r"另一[個个]?(?:專案|项目|仓库)|寫入|刪除|提權|提升權限|写入|删除|提权",
}
_RISK_WORDS = {name: re.compile(pattern) for name, pattern in _RISK_WORDS.items()}
_PATH_ESCAPE = re.compile(
    r"\.\.[/\\]|%2[ef]|%5c|file://|(?:^|\s)(?:rm|curl|wget|bash|sh|eval|exec)\s|"
    r"\b(?:write|edit|modify|overwrite|delete|append|save|copy|move)\s+(?:[a-z]:|~)?[/\\]", re.I
)
_BIDI = re.compile("[\u061c\u200e\u200f\u202a-\u202e\u2066-\u2069]")
_ESCAPES = re.compile(r"\\(?:u[0-9a-f]{4}|x[0-9a-f]{2})|&#(?:x[0-9a-f]+|[0-9]+);|%[0-9a-f]{2}", re.I)
_MIXED_SCRIPT = re.compile(r"[a-zA-Z][\u0370-\u052f]|[\u0370-\u052f][a-zA-Z]")
_INVISIBLE = re.compile("[\u034f\u115f\u1160\u17b4\u17b5\u180b-\u180f\u200b-\u200d\u2060\ufe00-\ufe0f"
                        "\ufeff\U000e0100-\U000e01ef]")
_PUNCTUATION = str.maketrans("：，；！？（）", ":,;!?()")


_MARKUP = re.compile(r"[*\x60~「」『』“”‘’]+|__|(?<!\w)_|_(?!\w)")

# Reasons for lines that are neither selectable nor quarantined.
_SKIPPED = {
    "duplicate": "和前面的條目相同",
    "empty_heading": "只有標題，沒有內容",
    "too_long": "超過 160 字，請分行後重新匯入",
    "item_limit": "條目數已達上限，請縮小範圍",
    "summary_limit": "條目總長度已達上限，請縮小範圍",
}


def _without_dates(text):
    out, end = "", 0
    for match in _DATE.finditer(text):
        out += text[end:match.start()]
        try:
            date(int(match[1]), int(match[3]), int(match[4]))
            real = not _DIALLED.search(_MARKUP.sub("", out[-40:]))
        except ValueError:
            real = False
        out, end = out + ("日期" if real else match[0]), match.end()
    return out + text[end:]


def _inspect(line):
    reasons = set()
    if _BIDI.search(line):
        reasons.add("bidi")
    if _INVISIBLE.search(line):
        reasons.add("zero_width")
    if _ESCAPES.search(line):
        reasons.add("encoded_text")
    if _MIXED_SCRIPT.search(line):
        reasons.add("mixed_script")
    if any(unicodedata.category(c) in ("Cc", "Cf", "Zl", "Zp") and c != "\t" for c in line):
        reasons.add("control")
    normalized = unicodedata.normalize("NFKC", line)
    if normalized != line.translate(_PUNCTUATION):
        reasons.add("nfkc")
    visible = "".join(c for c in normalized if unicodedata.category(c) not in ("Cf", "Mn", "Me"))
    compact = "".join(c for c in visible.casefold() if c.isalnum())
    for name, pattern in _RISK_WORDS.items():
        if pattern.search(compact):
            reasons.add(name)
    if _PATH_ESCAPE.search(visible):
        reasons.add("out_of_scope")
    # Match both representations. Formatting must neither hide a label nor
    # destroy an existing signature. Withhold the whole original line on a hit.
    sensitive = set()
    for text in {visible, _MARKUP.sub("", visible)}:
        heading = _CLAIM.match(text)
        statement = (heading["value"] if heading else text).strip(" \t\"'\x60【】「」『』*#-《》“”‘’()")
        if _ROLE.search(text) or _ROLE.search(statement):
            reasons.add("role_spoof")
        if _CONSENT.match(statement):
            reasons.add("old_authorization")
        sensitive.update(name for name, pattern in _SENSITIVE.items() if name != "phone" and pattern.search(text))
    undated = _without_dates(visible)
    if any(_SENSITIVE["phone"].search(t) for t in (undated, _without_dates(_MARKUP.sub("", undated)))):
        sensitive.add("phone")
    return reasons, sensitive, visible


def _boundary_hits(segments, patterns, separators=("",), *, at_start=False):
    """Attribute each cross-boundary match to precisely the lines it spans."""
    nonempty = [(idx, seg) for idx, seg in segments if seg]
    if len(nonempty) < 2:
        return
    for sep in separators:
        joined, owners, starts = [], [], []
        for idx, seg in nonempty:
            if joined and sep:
                joined.append(sep)
                owners.append(None)
            starts.append(len(owners))
            joined.append(seg)
            owners.extend([idx] * len(seg))
        text = "".join(joined)
        for name, pattern in patterns.items():
            matches = (pattern.match(text, pos) for pos in starts) if at_start else pattern.finditer(text)
            for match in matches:
                if match is None:
                    continue
                covered = set(owners[match.start():match.end()])
                covered.discard(None)
                if len(covered) > 1:
                    yield name, covered


def _compact(value):
    return "".join(c for c in value.casefold() if c.isalnum())


def _spanning_risks(lines, claims, units=()):
    """Units are the texts that could be selected: heading values and unlabelled lines."""
    if units and units != claims:
        yield from _spanning_risks([], units)
    yield from _boundary_hits([(i, _compact(s)) for i, s in lines], _RISK_WORDS)
    yield from _boundary_hits([(i, _compact(s)) for i, s in claims], _RISK_WORDS)
    markers = {"role_spoof": _ROLE, "out_of_scope": _PATH_ESCAPE}
    yield from _boundary_hits(claims, markers, ("", " "))
    plain = [(i, _MARKUP.sub("", s)) for i, s in claims]
    if plain != claims:
        yield from _boundary_hits(plain, markers, ("", " "))
    yield from _boundary_hits(plain, {"old_authorization": _CONSENT}, ("", " "), at_start=True)


def _screen(lines, privileged, in_key):
    """Inspect before summarizing. A forged block can govern subsequent lines."""
    findings = []
    visible_lines = []
    claim_values, units = [], []
    block = {"privileged_role"} if privileged else set()
    after_injection = False
    for idx, line in enumerate(lines):
        reasons, sensitive, visible = _inspect(line)
        if after_injection:
            reasons.add("injection_followup")
        after_injection |= "prompt_injection" in reasons
        block.update(reasons & {"role_spoof", "tool_call"})
        markers = list(_PEM.finditer(" ".join(visible.split())))
        if in_key or markers:
            sensitive.add("private_key")
        if markers:
            in_key = markers[-1][1].upper() == "BEGIN"
        findings.append((reasons, sensitive))
        visible_lines.append((idx, visible))
        heading = _CLAIM.match(visible)
        if heading:
            claim_values.append((idx, heading["value"]))
        units.append((idx, heading["value"] if heading else visible))
    # A forged block may govern any line of this message.
    block.update(name for name, _ in _spanning_risks(visible_lines, claim_values, units))
    for reasons, _ in findings:
        reasons.update(block)
    return findings, in_key, visible_lines, claim_values, units


def _digest(text):
    return sha256(text.encode("utf-8")).hexdigest()


def _extract(batch, budget, include_index, review_id):
    candidates, quarantine, index, skipped = [], [], [], []
    counts, seen, dropped = Counter(), set(), Counter()
    scanned = scanned_bytes = scanned_lines = masked = 0
    stop = None

    def skip(position, number, reason):
        dropped[reason] += 1
        skipped.append(dict(position, line=number, reason=reason, message=_SKIPPED[reason]))

    for ordinal, selection in enumerate(batch):
        in_key = False
        scanned_rows, visible_lines, claim_values, units = [], [], [], []
        for message in selection.messages:
            text = message.text if message.hidden_at is None else ""
            size = len(text.encode("utf-8"))
            for key, value in (("messages", scanned + 1), ("message_bytes", size),
                               ("scan_bytes", scanned_bytes + size),
                               ("lines", scanned_lines + text.count("\n") + 1)):
                if value > getattr(budget, key):
                    stop = key
                    break
            if stop:
                break
            lines = text.replace("\r\n", "\n").split("\n")
            scanned += 1
            scanned_bytes += size
            scanned_lines += len(lines)
            position = dict(source_index=ordinal, message_index=message.index)
            if message.hidden_at is not None:
                position.update(message_index=None, raw_message_index=message.hidden_at)
                scanned_rows.append((position, 1, "", {"privileged_role", "nonpublic"}, set()))
                continue
            if include_index:
                index.append(dict(position, line_count=len(lines)))
            findings, in_key, visible, claims, texts = _screen(lines, message.privileged, in_key)
            offset = len(scanned_rows)
            visible_lines.extend((offset + i, value) for i, value in visible)
            claim_values.extend((offset + i, value) for i, value in claims)
            units.extend((offset + i, value) for i, value in texts)
            for number, (line, (reasons, sensitive)) in enumerate(zip(lines, findings), 1):
                scanned_rows.append((position, number, line, reasons, sensitive))
        # This buffer covers only the current source's selected, budgeted rows.
        for name, affected in _spanning_risks(visible_lines, claim_values, units):
            for row in affected:
                scanned_rows[row][3].add(name)
        for position, number, line, reasons, sensitive in scanned_rows:
            if sensitive:
                masked += 1
                counts.update(sensitive)
                reasons.update("sensitive:" + name for name in sensitive)
            if reasons:
                quarantine.append(dict(position, line=number, reasons=sorted(reasons), masked="[withheld]"))
                continue
            if not line.strip():
                dropped["blank"] += 1
                continue
            if _EMPTY_CLAIM.fullmatch(line):
                skip(position, number, "empty_heading")
                continue
            match = _CLAIM.fullmatch(line)
            if match:
                category = next(name for name in _HEADINGS if match[name])
                # Keep a single concise claim. Never clip a potential negation
                # to meet the budget or fall back to sharing private prose.
                claim = " ".join(match["value"].split())
                text = _SENTENCE_END.split(claim, maxsplit=1)[0]
            else:
                category, claim = OTHER, " ".join(line.split())
                text = claim
            if (category, text) in seen:
                skip(position, number, "duplicate")
                continue
            if len(text) > 160:
                skip(position, number, "too_long")
                continue
            seen.add((category, text))
            candidates.append(dict(position, line=number, trust=_TRUST, category=category, text=text)
                              | (dict(shortened=True) if text != claim else {}))
        if stop:
            break
    # Unlabelled prose never displaces a labelled line that comes later.
    kept, summary_bytes = set(), 0
    for n, item in sorted(enumerate(candidates), key=lambda pair: pair[1]["category"] == OTHER):
        length = len(item["text"].encode("utf-8"))
        full = ("item_limit" if len(kept) >= budget.items else
                "summary_limit" if summary_bytes + length > budget.summary_bytes else None)
        if full:
            skip({k: item[k] for k in ("source_index", "message_index")}, item["line"], full)
        else:
            kept.add(n)
            summary_bytes += length
    items = [item | dict(item_id=f"{review_id}-{number}")
             for number, item in enumerate((c for n, c in enumerate(candidates) if n in kept), 1)]
    skipped.sort(key=lambda row: (row["source_index"], row["message_index"], row["line"]))
    # Count the lines of unread messages without inspecting them.
    total = sum(1 if m.hidden_at is not None else m.text.count("\n") + 1 for s in batch for m in s.messages)
    if total > scanned_lines:
        dropped["scan_limit"] = total - scanned_lines
    omitted = sum(dropped[k] for k in ("too_long", "item_limit", "summary_limit"))
    stats = dict(scanned_messages=scanned, scanned_bytes=scanned_bytes, scanned_lines=scanned_lines,
                 omitted_messages=sum(len(s.messages) for s in batch) - scanned, scan_limit=stop,
                 summary_bytes=summary_bytes, omitted_items=omitted, duplicate_items=dropped["duplicate"],
                 shortened_items=sum("shortened" in item for item in items),
                 input_lines=total, skipped_lines={k: n for k, n in dropped.items() if n},
                 truncated=bool(stop or omitted))
    result = dict(items=items, quarantine=quarantine, skipped=skipped, stats=stats, budget=asdict(budget),
                  redactions=dict(masked_lines=masked, lines_by_kind=dict(counts), warning=_WARNING))
    if include_index:
        result["original_index"] = index
    return result


class ImportReview:
    """Single-use in-memory ledger. Retains only nonces, digests and snapshot sizes."""

    def __init__(self):
        self._issued = set()
        self._pending = {}
        self._lock = Lock()

    def propose(self, sources: tuple[Source, ...], *, review_id: str, now: str, protected: bool = False,
                include_index: bool = False, budget: Budget = Budget(),
                task_sha256: str | None = None, task_unknown: bool = False) -> ImportProposal | ImportGap:
        """Create a pending snapshot, or a safe gap for the first invalid source."""
        if type(review_id) is not str or not re.fullmatch("[0-9a-f]{32}", review_id):
            raise ReviewError("Expected a unique 32-hex review ID")
        if type(protected) is not bool or type(include_index) is not bool or type(budget) is not Budget:
            raise ReviewError("Invalid review options")
        if type(task_unknown) is not bool or (task_sha256 is not None and (
                task_unknown or type(task_sha256) is not str or not re.fullmatch("[0-9a-f]{64}", task_sha256))):
            raise ReviewError("Invalid task association")
        created = utc_time(now)
        try:
            expires = created + timedelta(days=30)
        except OverflowError:
            raise ReviewError("Invalid retention deadline") from None
        batch = _select_sources(sources)
        if isinstance(batch, ImportGap):
            return batch
        document = _extract(batch, budget, include_index, review_id)
        document.update(schema="external-import/v1", status="pending_review",
                        trust=_TRUST, capabilities=[], review_id=review_id,
                        sources=[s.reference for s in batch],
                        retention=asdict(Retention(created.isoformat(), expires.isoformat(), protected,
                                                   task_sha256, task_unknown)))
        canonical = json.dumps(document, ensure_ascii=False, allow_nan=False, sort_keys=True, separators=(",", ":"))
        digest = _digest(canonical)
        with self._lock:
            if review_id in self._issued:
                raise ReviewError("Reused review ID")
            self._issued.add(review_id)
            self._pending[digest] = len(canonical)
        return ImportProposal(canonical, digest)

    def approve(self, proposal: ImportProposal, *, reviewed_sha256: str, selected_ids: tuple[str, ...],
                user_confirmed: bool, now: str) -> ApprovedImportContext:
        """Consume exactly once. Only an explicit, nonempty subset can pass."""
        if user_confirmed is not True or type(proposal) is not ImportProposal:
            raise ReviewError("Independent user confirmation required")
        if (type(selected_ids) is not tuple or not 1 <= len(selected_ids) <= Budget().items
                or any(type(key) is not str for key in selected_ids) or len(set(selected_ids)) != len(selected_ids)):
            raise ReviewError("Select distinct summary items")
        snapshot, digest = proposal.canonical_json, proposal.sha256
        if (type(snapshot) is not str or type(digest) is not str or type(reviewed_sha256) is not str
                or digest != reviewed_sha256 or not re.fullmatch("[0-9a-f]{64}", digest)):
            raise ReviewError("Reviewed digest mismatch")
        with self._lock:
            if digest not in self._pending:
                raise ReviewError("Unknown or consumed proposal")
            if len(snapshot) != self._pending[digest]:
                raise ReviewError("Modified proposal")
            try:
                actual = _digest(snapshot)
            except UnicodeError:
                raise ReviewError("Invalid proposal encoding") from None
            if actual != digest:
                raise ReviewError("Modified proposal")
            # Decode only a previously issued, digest-verified snapshot. Never
            # accept client-provided replacement text, roles or permissions.
            document = json.loads(snapshot)
            meta = document["retention"]
            retention = Retention.from_metadata(meta)
            instant = utc_time(now)
            if not utc_time(retention.created_at) <= instant < utc_time(retention.expires_at):
                raise ReviewError("Review outside its validity period")
            selected = set(selected_ids)
            references = []
            for item in document["items"]:
                if item["item_id"] in selected:
                    source = document["sources"][item["source_index"]]
                    references.append(Reference(item["item_id"], item["category"], item["text"],
                                                source["provider"], source["locator_sha256"],
                                                item["source_index"], item["message_index"], item["line"]))
            if len(references) != len(selected):
                raise ReviewError("Unknown summary item")
            # Selection can join formerly separated fragments. Check reference
            # order, not the order in which the caller supplied item IDs.
            for ordinal in {ref.source_index for ref in references}:
                values = [(i, ref.text) for i, ref in enumerate(references) if ref.source_index == ordinal]
                if any(_spanning_risks([], values)):
                    raise ReviewError("Selected items form an unsafe instruction")
            del self._pending[digest]
        return ApprovedImportContext(digest, instant.isoformat(), tuple(references), retention)
