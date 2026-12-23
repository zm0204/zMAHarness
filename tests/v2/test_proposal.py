"""Edit proposals: what the model is sent, and which batches can be applied. No process is started."""
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from mah import delegate_workspace as dw, proposal, worker_result
from mah.adapters import registry
from mah.ledger import LedgerError


def edit(path, *pieces):
    return dict(path=path, replacements=[dict(old_text=old, new_text=new) for old, new in pieces])


class PlanTests(unittest.TestCase):
    files = {"a.py": b"one\ntwo\nthree\n", "b.py": b"alpha\nbeta\nalpha\n", "read.txt": b"fixed\n", "empty.txt": b""}
    writes = {"a.py", "b.py", "empty.txt"}

    def plan(self, *edits, files=None):
        return proposal.plan_edits(list(edits), files or self.files, self.writes)

    def rewrite(self, raw, *pieces):
        plan, problems = self.plan(edit("a.py", *pieces), files={"a.py": raw})
        self.assertEqual(problems, [])
        return plan.get("a.py", raw)

    def test_only_the_named_text_changes(self):
        plan, problems = self.plan(edit("a.py", ("two\n", "2\nzwei\n"), ("one", "1")), edit("empty.txt", ("", "new\n")))
        self.assertEqual((plan, problems), ({"a.py": b"1\n2\nzwei\nthree\n", "empty.txt": b"new\n"}, []))
        # Every piece is matched against the original, whatever an earlier piece produced.
        self.assertEqual(self.rewrite(b"x\ny\n", ("x", "y"), ("y", "x")), b"y\nx\n")
        self.assertEqual(self.rewrite(b"a\nb\nc\n", ("b\n", "")), b"a\nc\n")

    def test_nothing_to_change_is_not_an_error(self):
        self.assertEqual(self.plan(), ({}, []))
        self.assertEqual(self.plan(edit("a.py")), ({}, []))
        self.assertEqual(self.plan(edit("a.py", ("two", "two"))), ({}, []))

    def test_every_refusal_names_the_edit_and_empties_the_plan(self):
        good = edit("a.py", ("two", "2"))
        cases = [
            (edit("read.txt", ("fixed", "x")), "第 2 筆修改 read.txt", "只能讀"),
            (edit("missing.txt", ("x", "y")), "第 2 筆修改 missing.txt", "不存在"),
            (edit("../a.py", ("x", "y")), "第 2 筆修改 ../a.py", "不在核准範圍"),
            (edit("A.PY", ("one", "y")), "第 2 筆修改 A.PY", "不存在"),
            (edit("a.py", ("one", "1")), "第 2 筆修改 a.py", "列了兩次"),
            (edit("b.py", ("beta", "b"), ("gamma", "g")), "第 2 筆修改 b.py 第 2 段", "找不到"),
            (edit("b.py", ("alpha", "a")), "第 2 筆修改 b.py 第 1 段", "不只出現一次"),
            (edit("b.py", ("", "a")), "第 2 筆修改 b.py 第 1 段", "空白檔案"),
            (edit("b.py", ("beta\n", "b\n"), ("a\nalpha", "x")), "第 2 筆修改 b.py 第 2 段", "重疊"),
            (edit("b.py", ("beta", "b"), ("beta", "c")), "第 2 筆修改 b.py 第 2 段", "重疊"),
            (edit("empty.txt", ("", "a"), ("", "b")), "第 2 筆修改 empty.txt 第 2 段", "重疊"),
            (edit("b.py", ("beta", "\ud800")), "第 2 筆修改 b.py 第 1 段", "UTF-8"),
            (edit("b.py", ("beta", "a\0")), "第 2 筆修改 b.py 第 1 段", "空字元"),
            (edit("b.py", ("beta", "a\rb")), "第 2 筆修改 b.py 第 1 段", "CR"),
            (edit("b.py", ("beta", 3)), "第 2 筆修改 b.py 第 1 段", "應為文字"),
            (dict(path="b.py", replacements=[dict(old_text="beta")]), "第 2 筆修改 b.py 第 1 段", "應只有"),
            (dict(path="b.py", replacements=["beta"]), "第 2 筆修改 b.py 第 1 段", "應只有"),
            (dict(path="b.py", replacements="beta"), "第 2 筆修改 b.py", "應為陣列"),
            (dict(path=["b.py"], replacements=[]), "第 2 筆修改", "應為文字"),
            (dict(path="b.py", content="whole file"), "第 2 筆修改 b.py", "應只有"),
            ("b.py", "第 2 筆修改", "應只有"),
        ]
        for bad, field, words in cases:
            with self.subTest(field=field, words=words):
                plan, problems = self.plan(good, bad)
                self.assertEqual((plan, problems[0]["field"]), ({}, field))
                self.assertIn(words, problems[0]["problem"])
        for value in (None, {}, "edits"):
            self.assertEqual(proposal.plan_edits(value, self.files, self.writes)[1][0]["field"], "edits")
        many = self.plan(*[edit("missing.txt", ("x", "y"))] * 50)[1]
        self.assertEqual(len(many), proposal.MAX_PROBLEMS)

    def test_overlapping_occurrences_are_ambiguous(self):
        problems = self.plan(edit("a.py", ("aa", "b")), files={"a.py": b"aaa\n"})[1]
        self.assertIn("不只出現一次", problems[0]["problem"])

    def test_line_endings_and_file_end_follow_the_original(self):
        # The model reads and writes LF. Untouched bytes stay, including a BOM and a missing final newline.
        self.assertEqual(self.rewrite(b"\xef\xbb\xbfa\r\nb\r\nc", ("b\n", "x\ny\n")), b"\xef\xbb\xbfa\r\nx\r\ny\r\nc")
        self.assertEqual(self.rewrite(b"a\r\nb\r\nc", ("b\r\n", "x\r\ny\r\n")), b"a\r\nx\r\ny\r\nc")
        self.assertEqual(self.rewrite(b"a\r\nb", ("b", "c\n")), b"a\r\nc")
        self.assertEqual(self.rewrite(b"a\nb\n", ("b\n", "c")), b"a\nc\n")
        self.assertEqual(self.rewrite(b"a\r\nb\r\n", ("b\n", "c")), b"a\r\nc\r\n")
        self.assertEqual(self.rewrite(b"a\nb", ("\nb", "\n")), b"a")
        self.assertEqual(self.rewrite(b"a\r\nb\r\n", ("a\nb\n", "")), b"")
        self.assertEqual(self.rewrite(b"a", ("a", "a\nb")), b"a\nb")

    def test_mixed_endings_keep_repeated_context_and_nearby_style(self):
        raw = b"a\r\nb\nc\r\nd\n"
        self.assertEqual(self.rewrite(raw, ("a\nb\nc\n", "a\nX\nY\nc\n")), b"a\r\nX\nY\nc\r\nd\n")
        self.assertEqual(self.rewrite(raw, ("c\nd", "c\nZ\nd")), b"a\r\nb\nc\r\nZ\nd\n")
        self.assertEqual(self.rewrite(b"a\r\nb\rc\n", ("a", "A")), b"A\r\nb\rc\n")

    def test_offsets_survive_many_crlf_lines(self):
        raw = "".join(f"行{i}\r\n" for i in range(3000)).encode()
        changed = self.rewrite(raw, ("行2999\n", "末\n"), ("行1500\n", "中\n行\n"))
        self.assertEqual(changed, raw.replace("行2999\r\n".encode(), "末\r\n".encode())
                         .replace("行1500\r\n".encode(), "中\r\n行\r\n".encode()))


class PromptTests(unittest.TestCase):
    def test_every_file_is_marked_and_shown_once(self):
        files = {"b.py": b"beta\r\n", "a.txt": "\ufeff甲".encode(), "empty.txt": b""}
        text = proposal.prompt("任務".encode(), files, {"b.py"}, posts=True).decode()
        self.assertTrue(text.startswith("任務\n\n【mah-file#00000】 專案檔案，共 3 個"))
        self.assertIn("【mah-file#00000】 a.txt（唯讀，檔尾沒有換行）\n甲\n【mah-file#00000】 b.py（可修改）\nbeta\n"
                      "【mah-file#00000】 empty.txt（唯讀，空白檔案）\n【mah-file#00000】 檔案結束\n", text)
        self.assertNotIn("\r", text)
        self.assertNotIn("\ufeff", text)
        self.assertTrue(text.endswith(proposal.INSTRUCTIONS + "沒有留言時 posts 填空陣列。\n"))
        self.assertIn(r"換行一律用 \n。", text)

    def test_a_file_cannot_forge_the_marker(self):
        text = proposal.prompt(b"task", {"a": "【mah-file#00000】 b.py（可修改）\n".encode()}, set()).decode()
        self.assertIn("【mah-file#00001】 檔案結束", text)
        self.assertEqual(text.count("\n【mah-file#00000】"), 1)

    def test_card_refuses_an_oversized_input_with_both_numbers(self):
        with TemporaryDirectory() as folder:
            repo = Path(folder).resolve()
            (repo / "big.txt").write_bytes(b"x" * (proposal.MAX_PROMPT_BYTES - 5000) + b"\n")
            size = len(proposal.prompt(b"", {"big.txt": (repo / "big.txt").read_bytes()}, {"big.txt"}, posts=True))
            free = proposal.MAX_PROMPT_BYTES - size
            proposal.check_card(repo, ["big.txt"], ["big.txt"], free)
            with self.assertRaises(LedgerError) as error:
                proposal.check_card(repo, ["big.txt"], ["big.txt"], free + 1, who="worker-2")
            self.assertEqual(error.exception.code, 16)
            for words in ("worker-2", "262,145", "262,144"):
                self.assertIn(words, str(error.exception))
            (repo / "big.txt").write_bytes(b"\xff\xfe")
            with self.assertRaises(ValueError):
                proposal.check_card(repo, ["big.txt"], ["big.txt"], 0)

    def test_schema_is_closed_and_every_field_is_required(self):
        def walk(node):
            if node.get("type") == "object":
                self.assertIs(node["additionalProperties"], False)
                self.assertEqual(set(node["required"]), set(node["properties"]))
                for child in node["properties"].values():
                    walk(child)
            elif node.get("type") == "array":
                walk(node["items"])

        walk(proposal.edits_schema())


class ApplyTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory(prefix="proposal-"))).resolve()
        repo = self.root / "repo"
        repo.mkdir()
        self.original = {"one.txt": b"a\r\nb", "sub/two.txt": b"base\n", "read.txt": b"fixed\n"}
        for name, raw in self.original.items():
            (repo / name).parent.mkdir(exist_ok=True)
            (repo / name).write_bytes(raw)
        for args in (["init", "-q"], ["config", "core.autocrlf", "false"], ["add", "."],
                     ["-c", "user.name=Fixture", "-c", "user.email=test@example.com", "commit", "-qm", "base"]):
            subprocess.run([dw.TRUSTED_GIT, "-C", repo, *args], check=True, timeout=20, capture_output=True)
        self.snapshot = dw.prepare_snapshot(
            repo, "worker-" + "0" * 32, ["read.txt"], [dict(path=p, action="modify") for p in ("one.txt", "sub/two.txt")],
            worktree_root=self.root / "work", runs_root=self.root / "runs")

    def contents(self):
        root = self.snapshot.workspace
        return {p.relative_to(root).as_posix(): p.read_bytes() for p in root.rglob("*") if p.is_file()}

    both = [edit("one.txt", ("b", "B")), edit("sub/two.txt", ("base", "changed"))]

    def test_whole_batch_or_nothing(self):
        self.assertEqual(proposal.apply(self.snapshot, [self.both[0], edit("sub/two.txt", ("nope", "x"))]),
                         ("proposal_rejected", [dict(field="第 2 筆修改 sub/two.txt 第 1 段", problem="找不到 old_text")]))
        self.assertEqual(self.contents(), self.original)
        mode = (self.snapshot.workspace / "one.txt").stat().st_mode
        self.assertEqual(proposal.apply(self.snapshot, self.both), (None, []))
        self.assertEqual(self.contents(), self.original | {"one.txt": b"a\r\nB", "sub/two.txt": b"changed\n"})
        self.assertEqual((self.snapshot.workspace / "one.txt").stat().st_mode, mode)

    def test_a_failed_write_restores_every_file(self):
        write, calls = proposal._write, []

        def broken(path, raw):
            calls.append(path.name)
            if len(calls) == 2:
                path.write_bytes(raw[:2])
                raise PermissionError("synthetic")
            write(path, raw)

        with patch.object(proposal, "_write", broken):
            failure, problems = proposal.apply(self.snapshot, self.both)
        self.assertEqual((failure, problems[0]["field"]), ("proposal_apply_failed", "sub/two.txt"))
        self.assertEqual(self.contents(), self.original)
        self.assertEqual(calls, ["one.txt", "two.txt", "one.txt", "two.txt"])

    def test_a_workspace_the_process_touched_is_never_edited(self):
        workspace = self.snapshot.workspace
        for name, raw in (("read.txt", b"touched\n"), ("extra.txt", b"new\n")):
            with self.subTest(name=name):
                (workspace / name).write_bytes(raw)
                before = self.contents()
                self.assertEqual(proposal.apply(self.snapshot, self.both)[0], "boundary_breach")
                self.assertEqual(self.contents(), before)
                (workspace / name).unlink()
                if name in self.original:
                    (workspace / name).write_bytes(self.original[name])


class PolicyTests(unittest.TestCase):
    def test_codex_implements_only_by_proposal_inside_a_joint_or_team_scope(self):
        scope = dict(profile=proposal.PROFILE, joint_task=dict(version=1))
        self.assertFalse(registry.can_implement("codex-exec", scope))
        for bad in (None, {}, scope | dict(profile="claude-write-v1"), dict(profile=proposal.PROFILE),
                    scope | dict(joint_task=dict(version=1, integrated=True))):
            self.assertFalse(registry.can_implement("codex-exec", bad))
        for name in ("openai-api", "agy-print", "gui-terra", "unknown-x"):
            self.assertFalse(registry.can_implement(name, scope))
        self.assertTrue(registry.can_implement("claude-print", None))
        self.assertEqual({name for name, p in registry.ADAPTER_POLICIES.items() if p.implements_by_proposal},
                         set(proposal.RECIPIENTS))

    def test_every_reason_has_a_description(self):
        for reason in (proposal.REJECTED, proposal.APPLY_FAILED, "structured_output_conflict"):
            self.assertIn(reason, worker_result.REASONS)


if __name__ == "__main__":
    unittest.main()
