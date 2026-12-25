"""Whether a merged file still holds every edit that the author made. Position matters, not only the count.

First the project's edits are applied to the merged file by the ordinary three-way merge. If that changes
nothing, they are all there. Otherwise the merged file is compared with the project between lines that are
certain to be the same ones. What cannot be proved is reported: one question too many beats a lost edit.

Git only ever sees line numbers in a private temporary folder, never the text itself.
"""
from bisect import bisect_left
from collections import Counter
import os
from pathlib import Path
import re
import subprocess
from tempfile import TemporaryDirectory

from . import delegate_workspace as dw
from .ledger import LedgerError

MISSING, UNSURE = "你加上的，合併後沒有", "你加上的，無法確認還在原本的位置"
BACK, UNSURE_GONE = "你刪掉的，合併後還在", "你刪掉的，無法確認已經刪掉"
BLANK = "（空白行）"
_HUNK = re.compile(rb"^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@", re.M)
_ENDINGS = {b"\n": "LF", b"\r\n": "CRLF", b"\r": "CR"}


def _split(raw):
    """[(text, ending)] for every line. The last line may have no ending."""
    lines = [(line.rstrip(b"\r\n"), line) for line in (raw or b"").splitlines(keepends=True)]
    return [(text, line[len(text):]) for text, line in lines]


def _style(lines):
    return {ending for _, ending in lines if ending}


def edit(line, what, *, side=None, number=None, near=(None, None), copy=None):
    """One edit that is not certainly there: its text, and where the author finds it."""
    return dict(line=line, what=what, side=side, number=number, near=near, copy=copy)


def not_kept(start, project, mine):
    """The author's edits from start to project that mine does not certainly hold. start may be None."""
    s, p, m = map(_split, (start, project, mine))
    old, new, now = map(_style, (s, p, m))
    rows = []
    # With one kind of line ending on the author's side, the ending is one question and the text another.
    if len(new) <= 1 and len(old) <= 1:
        if new and now and new != now and new != old:
            rows.append(edit("（換行格式）", f"你的檔案用 {_ENDINGS[min(new)]}，合併後變了"))
        texts = [[text for text, _ in lines] for lines in (s, p, m)]
    else:
        usual = max(new or {b"\n"}, key=len)
        texts = [[text + (ending or usual) for text, ending in lines] for lines in (s, p, m)]
    if (s and p and m and s[-1][0] == p[-1][0] == m[-1][0] and bool(s[-1][1]) != bool(p[-1][1]) != bool(m[-1][1])):
        rows.append(edit("（檔尾換行）", "你改過，合併後不一樣", side="project", number=len(p)))
    return rows + _content(*texts)


def _content(start, project, mine):
    if start == project or project == mine:
        return []
    numbers = {}
    s, p, m = ([numbers.setdefault(line, len(numbers)) for line in lines] for lines in (start, project, mine))
    with TemporaryDirectory(prefix="mah-relay-") as temporary:
        store = _Git(Path(temporary))
        # Equal lines can often be matched in two ways. Reading from the end as well finds the other one.
        ways = [(turn, _write(store, turn, s, p, m)) for turn in (1, -1)]
        if all(_unchanged(store, names) for _, names in ways):
            return []
        hunks = [hunk for turn, names in ways for hunk in _hunks(store, turn, names, s, p)]
    return _Check(s, p, m, hunks).rows((start, project, mine))


class _Git:
    """Git without a repository and without anybody's settings."""

    def __init__(self, root):
        if not dw.TRUSTED_GIT:
            raise LedgerError(20, "找不到 Git，無法比對作者的修改")
        self.root, settings = root, root / "empty.config"
        settings.write_bytes(b"")
        self.env = {k: v for k, v in os.environ.items() if not k.upper().startswith("GIT_")} | dict(
            GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_SYSTEM=str(settings), GIT_CONFIG_GLOBAL=str(settings),
            GIT_ATTR_NOSYSTEM="1", GIT_TERMINAL_PROMPT="0", GIT_CEILING_DIRECTORIES=str(root.parent))

    def run(self, *args):
        try:
            done = subprocess.run([dw.TRUSTED_GIT, "--no-pager", *args], cwd=self.root, env=self.env,
                                  stdin=subprocess.DEVNULL, capture_output=True, timeout=60)
        except subprocess.TimeoutExpired as exc:
            raise LedgerError(30, "Git 比對超過 60 秒沒有完成，已停下，這次沒有改變任何東西。請再執行一次") from exc
        return done.returncode, done.stdout


def _write(store, turn, *files):
    names = [f"{name}{turn}" for name in ("start", "project", "mine")]
    for name, lines in zip(names, files):
        (store.root / name).write_bytes(b"".join(b"%d\n" % line for line in lines[::turn]))
    return names


def _unchanged(store, names):
    start, project, mine = names
    code, merged = store.run("merge-file", "-p", mine, start, project)
    return code == 0 and merged == (store.root / mine).read_bytes()


def _hunks(store, turn, names, s, p):
    code, patch = store.run("diff", "--no-index", "--unified=0", "--no-color", "--no-ext-diff", "--no-textconv", "--text", "--",
                            *names[:2])
    if code != 1:
        raise LedgerError(20, "無法比對作者的修改，這次沒有改變任何東西")
    for found in _HUNK.findall(patch):
        s_line, s_count, p_line, p_count = (int(n) if n else 1 for n in found)
        s1, p1 = s_line - bool(s_count), p_line - bool(p_count)
        yield _Hunk(turn, s, p, s1, s1 + s_count, p1, p1 + p_count) if turn == 1 else _Hunk(
            turn, s, p, len(s) - s1 - s_count, len(s) - s1, len(p) - p1 - p_count, len(p) - p1)


class _Hunk:
    """One edit of the author: lines s1..s2 of the start became p1..p2 of the project."""

    def __init__(self, turn, s, p, s1, s2, p1, p2):
        self.turn = turn
        self.s1, self.s2, self.p1, self.p2, self.low, self.high = s1, s2, p1, p2, p1, p2
        # A deletion next to equal lines could just as well have happened a bit further.
        block = set(s[s1:s2])
        while self.high < len(p) and p[self.high] in block:
            self.high += 1
        while self.low and p[self.low - 1] in block:
            self.low -= 1

    def touches(self, low, high):
        return self.low <= high and low <= self.high


def _longest(pairs):
    """The longest run of (p, m) pairs, given by p, whose m positions also rise."""
    tails, links, last = [], [], []
    for number, (_, at) in enumerate(pairs):
        place = bisect_left(tails, at)
        links.append(last[place - 1] if place else None)
        tails[place:place + 1], last[place:place + 1] = [at], [number]
    found, number = [], last[-1] if last else None
    while number is not None:
        found.append(pairs[number])
        number = links[number]
    return found[::-1]


class _Check:
    def __init__(self, s, p, m, hunks):
        self.s, self.p, self.m, self.hunks = s, p, m, hunks
        self.known, self.removed = Counter(s), {s[n] for hunk in hunks for n in range(hunk.s1, hunk.s2)}
        self.added, self.back = {}, {}  # line number in the project or in the start: (what, line in the copy)

    def _pairs(self, p1, p2, m1, m2, usable):
        """Lines that occur once on both sides, in an order that both sides share."""
        ours, theirs = Counter(self.p[p1:p2]), Counter(self.m[m1:m2])
        where = {self.m[n]: n for n in range(m1, m2)}
        return _longest([(n, where[self.p[n]]) for n in range(p1, p2)
                         if ours[self.p[n]] == theirs[self.p[n]] == 1 and usable(self.p[n])])

    def rows(self, texts):
        # A line that was there once from the start, and that the author did not move, is the same line everywhere.
        fixed = self._pairs(0, len(self.p), 0, len(self.m), lambda x: self.known[x] == 1 and x not in self.removed)
        waiting = self._between(fixed, 0, len(self.p), 0, len(self.m))
        while waiting:
            p1, p2, m1, m2 = waiting.pop()
            hunks = [hunk for hunk in self.hunks if hunk.touches(p1, p2)]
            if not hunks:
                continue
            a, b, c, d = p1, p2, m1, m2
            while a < b and c < d and self.p[a] == self.m[c]:
                a, c = a + 1, c + 1
            while a < b and c < d and self.p[b - 1] == self.m[d - 1]:
                b, d = b - 1, d - 1
            if a == b and c == d:
                continue
            # Inside such a stretch a new line of the author that occurs once is a fixed point as well.
            fixed = self._pairs(a, b, c, d, lambda x: not self.known[x])
            if fixed:
                waiting += self._between(fixed, p1, p2, m1, m2)
            else:
                self._judge(hunks, (p1, a), (b, p2), (a, b), (c, d), texts)
        self._totals(texts)
        return self._describe(texts)

    @staticmethod
    def _between(fixed, p1, p2, m1, m2):
        result = []
        for p, m in [*fixed, (p2, m2)]:
            result.append((p1, p, m1, m))
            p1, m1 = p + 1, m + 1
        return result

    def _judge(self, hunks, head, tail, ours, theirs, texts):
        """No fixed point is left here, and the first and last lines that are equal are already set aside."""
        mine = self.m[theirs[0]:theirs[1]]
        have, want = Counter(mine), Counter(self.p[ours[0]:ours[1]])
        values = {self.p[n] for hunk in hunks for n in range(hunk.p1, hunk.p2)}
        plain = {self.p[n] for hunk in hunks for n in range(hunk.p1, hunk.p2)
                 if not texts[1][n].strip() and any(texts[1][k].strip() for k in range(hunk.p1, hunk.p2))}
        for n in range(*ours):
            line = self.p[n]
            if line not in values:
                continue
            if have[line] < want[line]:
                self.added[n] = MISSING, None
            elif (self.known[line] or have[line] > 1) and line not in plain:
                self.added[n] = UNSURE, None
        for hunk in hunks:
            # The lines right before and right after the edit still touch, so nothing of it is left. The window
            # itself starts after a fixed point and ends before one.
            if head[0] <= hunk.low and hunk.high < head[1] or tail[0] < hunk.low and hunk.high <= tail[1]:
                continue
            for n in range(hunk.s1, hunk.s2):
                line = self.s[n]
                if have[line]:
                    self.back[n] = BACK if have[line] > want[line] else UNSURE_GONE, theirs[0] + mine.index(line)

    def _totals(self, texts):
        """The plain count over the whole file, for what two far apart places could hide from each other."""
        have, want = Counter(self.m), Counter(self.p)
        for hunk in self.hunks:
            for n in range(hunk.p1, hunk.p2):
                if texts[1][n].strip() and have[self.p[n]] < want[self.p[n]] - self.known[self.p[n]]:
                    self.added.setdefault(n, (MISSING, None))
            for n in range(hunk.s1, hunk.s2):
                if texts[0][n].strip() and not want[self.s[n]] and have[self.s[n]]:
                    self.back.setdefault(n, (BACK, self.m.index(self.s[n])))

    def _once(self, side, lines, found):
        """One edit can be found at two places, once per reading direction. Name it once, but drop no text."""
        spans = [{n for hunk in self.hunks if hunk.turn == turn for n in (
            range(hunk.p1, hunk.p2) if side == "project" else range(hunk.s1, hunk.s2))} for turn in (1, -1)]
        most = Counter()
        for span in spans:
            most |= Counter(lines[n] for n in found if n in span)
        for n in sorted(found, key=lambda n: (n not in spans[0], n)):
            if most[lines[n]] > 0:
                most[lines[n]] -= 1
                yield n, found[n]

    def _describe(self, texts):
        def show(raw):
            return raw.decode("utf-8", "replace").strip()

        rows = []
        for side, lines, found in (("project", texts[1], self.added), ("start", texts[0], self.back)):
            for n, (what, copy) in self._once(side, lines, found):
                before = next((show(lines[k]) for k in range(n - 1, -1, -1) if lines[k].strip()), None)
                after = next((show(lines[k]) for k in range(n + 1, len(lines)) if lines[k].strip()), None)
                text = lines[n].decode("utf-8", "replace").rstrip()  # Indentation may be the whole edit.
                rows.append(edit(text or BLANK, what, side=side, number=n + 1, near=(before, after),
                                 copy=None if copy is None else copy + 1))
        return rows
