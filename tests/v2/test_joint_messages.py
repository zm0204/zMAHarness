"""共同開發給人看的訊息：中文、說得出檔名、專案有沒有被改、下一步是什麼。"""
import ast
from contextlib import redirect_stderr, redirect_stdout
import io
import json
import os
from pathlib import Path
import re
import sys
import unittest
from unittest.mock import patch

import test_joint_review
import test_scope_and_suggest
from mah import cli, joint_messages, joint_service as joint, safe_apply

ROOT = Path(__file__).resolve().parents[2]
CHINESE = re.compile("[\u4e00-\u9fff]")
# An English sentence, as opposed to a command, a path or a field name.
ENGLISH = re.compile(r"(?<![-\w./<])[A-Z]?[a-z]+(?: [a-z]+){2,}")


def literals(node):
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        yield node.value
    elif isinstance(node, ast.JoinedStr):
        yield "".join(v.value if isinstance(v, ast.Constant) else "x" for v in node.values)
    elif isinstance(node, ast.IfExp):
        yield from (*literals(node.body), *literals(node.orelse))
    elif isinstance(node, ast.BoolOp):
        for value in node.values:
            yield from literals(value)


def raised(module):
    """Every literal a module passes to its own checks or returns as the reason of a failed one."""
    for node in ast.walk(ast.parse((ROOT / "mah" / (module + ".py")).read_text(encoding="utf-8"))):
        found = []
        if isinstance(node, ast.Call):
            name = node.func.id if isinstance(node.func, ast.Name) else getattr(node.func, "attr", "")
            if name in ("_require", "require", "LedgerError", "HandoffError", "ProtocolError", "Busy", "_fail"):
                found = node.args
            elif name == "append" and getattr(node.func.value, "id", "") == "reasons":
                found = node.args
        elif isinstance(node, ast.Assign) and any(getattr(t, "id", "") == "result_error" for t in node.targets):
            found = [node.value]
        elif isinstance(node, ast.Return) and isinstance(node.value, ast.Tuple):
            found = node.value.elts[-1:]
        for item in found:
            yield from (text for text in literals(item) if " " in text and not CHINESE.search(text))


class MessageTests(unittest.TestCase):
    def setUp(self):
        self.c = c = test_joint_review.JointReviewTests()
        self.addCleanup(c.doCleanups)
        c.setUp()

    def run_cli(self, *args, expect=0):
        self.c.config.write_text('[paths]\nstate_dir = "state"\n', encoding="utf-8")
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            code = cli.main(["--config", str(self.c.config), *map(str, args)])
        self.assertEqual(code, expect, (out.getvalue(), err.getvalue()))
        # Printed commands can be pasted as they are. Shorten them here so the wording is easy to compare.
        prefix = cli._command_hint("mah joint", self.c.config).removesuffix("joint")
        self.assertNotRegex(err.getvalue(), "(?<!-m )mah joint")
        return out.getvalue(), err.getvalue().replace(prefix, "mah ")

    def call(self, action, *args, expect=0):
        return self.run_cli("joint", action, "--task-id", "review", *args, expect=expect)

    def assert_readable(self, text, *words):
        # A task ID or option must never be glued to Chinese punctuation, or the command cannot be pasted.
        self.assertNotRegex(text, r"--task-id [A-Za-z0-9-]+[，。]|[A-Za-z0-9>]。\s*$")
        self.assertRegex(text, CHINESE)
        self.assertNotRegex(re.sub(r"mah [a-z]+ [a-z-]+", "", text), ENGLISH)
        for word in words:
            self.assertIn(word, text)

    def write(self, name, value):
        path = self.c.f.root / name
        path.write_bytes(value if isinstance(value, bytes) else json.dumps(value).encode())
        return path

    def prepare(self, *files, expect=0):
        plan = self.write("plan.json", [dict(test_id="smoke", argv=["python", "-c", "pass"])])
        return self.call("prepare", "--repo", self.c.f.repo, "--task-file", self.write("task.md", b"task"),
                         "--plan-file", plan, *files, expect=expect)

    def test_overlap_names_the_file_and_both_owners(self):
        for files, words in (
            (("--controller-file", "ui.py", "--worker-file", "ui.py"), ("ui.py", "主控", "Worker")),
            (("--controller-file", "src/api.py", "--worker-file", "ui.py", "--shared-file", "ui.py"), ("ui.py", "共用唯讀")),
        ):
            with self.subTest(files=files):
                _, error = self.prepare(*files, expect=20)
                self.assert_readable(error, *words, "專案沒有被改動", "下一步", "mah joint prepare")
                self.assertFalse((self.c.f.storage / "pair-review").exists())

    def test_failed_acceptance_uses_the_team_exit_code_and_says_what_failed(self):
        self.c.integrate([sys.executable, "-I", "-B", "-c", "raise SystemExit(3)"])
        out, _ = self.call("accept", expect=30)
        result = json.loads(out)
        self.assertEqual((result["next"], result["tests"][0]["exit_code"]), ("acceptance_failed", 3))
        self.assert_readable(result["error"], "smoke", "結束碼 3", "專案沒有被改動", "下一步")
        for action, code in (("report", 10), ("accept", 30)):
            with self.subTest(action=action):
                _, error = self.call(action, expect=code)
                self.assert_readable(error, "smoke", "驗收沒有通過", "任務已結束", "重新出卡")
        self.c.f.assert_source_untouched()

    def test_project_changed_while_waiting_does_not_blame_the_worker(self):
        report = self.c.report()
        (self.c.f.repo / "ui.py").write_bytes(b"author edit\n")
        for _ in range(2):
            status = json.loads(self.call("status")[0])
            self.assertEqual((status["next"], status["joint"]["worker_state"]), ("stop_and_inspect", "ready"))
            self.assertEqual(status["joint"]["worker_changes"], ["ui.py"])
            self.assertEqual(status["changed_project_files"], ["ui.py"])
            self.assertEqual(len(status["joint"]["reasons"]), 1)
            self.assert_readable("".join(status["joint"]["reasons"]), "專案")
            self.assertNotIn("Worker", "".join(status["joint"]["reasons"]))
            self.assert_readable(status["next_instruction"], "ui.py", "Worker 的成果沒有問題", "拒絕")
        _, error = self.call("apply", "--report-sha256", report["report_sha256"], "--decision-ref", "final:one",
                             "--reason", "author", expect=20)
        self.assert_readable(error, "ui.py", "專案沒有被 mah 改動", "mah joint reject")
        self.assertEqual((self.c.f.repo / "ui.py").read_bytes(), b"author edit\n")

    def test_project_changed_at_other_stages(self):
        card = self.c.prepare()
        self.c.approve(card)
        original = (self.c.f.repo / "ui.py").read_bytes()

        def changed():
            (self.c.f.repo / "ui.py").write_bytes(b"author edit\n")
            status = json.loads(self.call("status")[0])
            self.assertEqual(status["next"], "stop_and_inspect")
            self.assert_readable(status["next_instruction"] + "".join(status["joint"]["reasons"]), "ui.py", "專案")
            self.assertNotIn(status["joint"]["worker_state"], ("invalid_result", "invalid_delivery"))
            return status

        changed()
        _, error = self.call("dispatch", "--task-file", self.write("task.md", self.c.f.task),
                             "--edits-file", self.write("edits.json", {"ui.py": "ui = 2\n"}), expect=20)
        self.assert_readable(error, "ui.py", "專案沒有被 mah 改動", "下一步")
        (self.c.f.repo / "ui.py").write_bytes(original)
        joint.dispatch_worker(*self.c.args, task=self.c.f.task, edits={"ui.py": "ui = 2\n"})
        changed()  # The Worker has finished and nobody has accepted its part yet.
        (self.c.f.repo / "ui.py").write_bytes(original)
        self.assertEqual(json.loads(self.call("status")[0])["joint"]["worker_state"], "ready")

    def test_head_change_without_file_change_is_named(self):
        self.c.report()
        self.c.f.git("-c", "user.name=Fixture", "-c", "user.email=test@example.com", "-c", "commit.gpgSign=false",
                     "commit", "-q", "--allow-empty", "-m", "author")
        status = json.loads(self.call("status")[0])
        self.assertEqual(status["changed_project_files"], [])
        self.assert_readable(status["next_instruction"], "HEAD 或 index")

    def test_wrong_order_and_missing_arguments(self):
        for action, args, code, words in (
            ("status", (), 2, ("找不到", "mah joint prepare")),
            ("integrate", (), 2, ("找不到",)),
        ):
            with self.subTest(action=action):
                self.c.f.storage.mkdir(exist_ok=True)
                _, error = self.call(action, *args, expect=code)
                self.assert_readable(error, *words, "專案沒有被改動", "下一步")
        self.c.prepare()
        for action, args, code, words in (
            ("accept-worker", (), 10, ("Worker 還沒有執行",)),
            ("integrate", (), 10, ("還沒有核准",)),
            ("accept", (), 10, ("還沒有整合", "mah joint integrate")),
            ("report", (), 10, ("還沒有整合",)),
            ("report", ("--lease", "1.x"), 10, ("租約",)),
            ("reject", ("--decision-ref", "final:x", "--reason", "x"), 10, ("還沒有整合",)),
        ):
            with self.subTest(action=action, args=args):
                self.assert_readable(self.call(action, *args, expect=code)[1], *words, "專案沒有被改動", "下一步")
        for args, words in ((("apply",), "缺少必要參數"), (("status", "--task-id", "review", "--nope"), "無法辨識"),
                            (("prepare", "--ttl-minutes", "x"), "--ttl-minutes"), (("status", "--task-id"), "--task-id"),
                            (("nothing",), "nothing")):
            with self.subTest(args=args):
                self.assert_readable(self.run_cli("joint", *args, expect=2)[1], words, "專案沒有被改動", "mah joint")

    def test_failed_writeback_reports_what_happened_to_the_project(self):
        report = self.c.report()
        real = safe_apply._record

        def stop(*args, **kwargs):
            value = real(*args, **kwargs)
            if joint_messages.phase(self.c.f.manager, self.c.f.storage, "review") == "applying":
                raise OSError("disk removed")
            return value

        with patch.object(safe_apply, "_record", side_effect=stop):
            _, error = self.call("apply", "--report-sha256", report["report_sha256"], "--decision-ref", "final:one",
                                 "--reason", "author", expect=2)
        self.assert_readable(error.replace("disk removed", ""), "專案檔案已經復原", "下一步")
        self.c.f.assert_source_untouched()
        for phase, words in (("applying", "可能已經改到一部分專案檔案"), ("recovery_required", "mah joint recover"),
                             ("applied", "先前已經寫回專案"), (ValueError("damaged"), "無法確認專案檔案是否已經改變")):
            effect = dict(side_effect=phase) if isinstance(phase, ValueError) else dict(return_value=phase)
            with self.subTest(phase=phase), patch.object(joint_messages, "phase", **effect):
                text = joint_messages.error_text("File changed: x", action="apply", task_id="review",
                                                 manager=self.c.f.manager, storage=self.c.f.storage)
                self.assert_readable(text, words)
                self.assertNotIn("專案沒有被", text)

    def test_a_command_at_the_end_stays_last_and_can_be_pasted(self):
        text = joint_messages.error_text("請省略雜湊。mah joint reject --task-id t --reason <作者理由>", action="reject", task_id="t")
        self.assertEqual(text, "請省略雜湊，專案沒有被改動。mah joint reject --task-id t --reason <作者理由>")
        for row in joint_messages._TABLE:
            for wording in row[2]:
                text = joint_messages.error_text(wording.replace("{}", "x"), action="accept", task_id="t")
                with self.subTest(wording=wording):
                    self.assertNotRegex(text, r"--task-id t[，。]|[A-Za-z0-9>]。\s*$")

    def test_every_joint_message_has_a_chinese_explanation(self):
        modules = ("joint_service", "collaboration", "delegate_workspace", "joint_handoff", "joint_checkpoint",
                   "joint_recovery", "joint_integration_recovery")
        missing = {(module, text) for module in modules for text in raised(module)
                   if joint_messages.lookup(text) is None}
        self.assertEqual(missing, set())
        for text in ("Something new failed", "Backup binding mismatch"):
            self.assertRegex(joint_messages.explain(text), "核對沒有通過.*" + text)


class FolderTests(unittest.TestCase):
    """What the command line adds around mah.scope_files and mah.team_suggest."""

    def setUp(self):
        self.c = c = test_scope_and_suggest.ScopeTests()
        self.addCleanup(c.doCleanups)
        c.setUp()

    def refuse_then_retry(self, prepare):
        for path, code in (("lib/note.txt", 20), ("lib/data.bin", 2)):
            with self.subTest(path=path):
                error = prepare("--shared-file", path, code=code)["error"]
                self.assertIn(path, error)
                for secret in ("example-only-value", "xff", "codec"):
                    self.assertNotIn(secret, error)
        # A refusal reserves nothing: the same task ID works with a file that can be shared.
        self.assertEqual(prepare("--shared-file", "lib/a.txt")["left_out"], [])

    def test_team_refusal_never_shows_the_content(self):
        self.refuse_then_retry(self.c.team)

    def test_joint_refusal_never_shows_the_content(self):
        self.refuse_then_retry(self.c.joint)

    def test_a_writable_file_is_named_too(self):
        error = self.c.team(controller="lib/note.txt", code=20)["error"]
        self.assertIn("lib/note.txt", error)
        self.assertIn("密碼", error)

    def test_unsafe_paths_are_named_and_other_errors_keep_their_wording(self):
        self.assertIn("lib/a#b.txt", self.c.team("--shared-file", "lib/a#b.txt", code=20)["error"])
        self.assertNotIn("不能列入", self.c.team("--shared-file", "lib/absent.txt", code=20)["error"])

    def test_hidden_folder_wins_when_folders_overlap(self):
        for order in (("--shared-dir", "lib", "--acceptance-only-dir", "lib/deep"),
                      ("--acceptance-only-dir", "lib/deep", "--shared-dir", "lib")):
            with self.subTest(order=order):
                card = self.c.team(*order)["card_text"].splitlines()
                shared = next(line for line in card if line.startswith("【兩位 Worker 共同唯讀】"))
                hidden = next(line for line in card if "看不到" in line and "lib/deep/b.txt" in line)
                self.assertIn("lib/a.txt", shared)
                self.assertNotIn("lib/deep/b.txt", shared)
                self.assertNotIn("lib/a.txt", hidden)

    def test_folders_freeze_the_same_card_as_listed_files(self):
        first = self.c.team("--shared-dir", "lib")
        # A file that Git does not track yet never joins, and listing the files is the same proposal.
        (self.c.repo / "lib/later.txt").write_bytes(b"later\n")
        for extra in (("--shared-dir", "lib", "--shared-dir", "lib/deep"),
                      ("--shared-file", "lib/a.txt", "--shared-file", "lib/deep/b.txt")):
            self.assertEqual(self.c.team(*extra)["card_sha256"], first["card_sha256"])

    def test_a_card_can_be_prepared_without_a_home_directory(self):
        # Independent acceptance only passes these two variables on.
        kept = {name: os.environ[name] for name in ("SystemRoot", "PATH") if name in os.environ}
        with patch.dict(os.environ, kept, clear=True):
            self.assertEqual({row["path"] for row in self.c.team("--shared-dir", "lib")["left_out"]},
                             {"lib/skipped.log", "lib/note.txt", "lib/.env", "lib/data.bin"})

    def test_joint_folder_errors_name_the_folder(self):
        for folder in ("nowhere", "main.txt"):
            with self.subTest(folder=folder):
                self.assertIn(folder, self.c.joint("--shared-dir", folder, code=2)["error"])

    def test_suggest_leaves_no_ledger_and_checks_its_arguments(self):
        numbers = ("--parts", 3, "--solo-minutes", 40, "--parallel-minutes", 15)
        result = self.c.cli("team", "suggest", "--controller", "claude", *numbers)
        self.assertEqual((result["action"], result["gain_minutes"]), ("propose", 15))
        self.assertIn("team prepare --help", result["next_step"])
        self.assertFalse((self.c.root / "state").exists())
        self.assertIn("error", self.c.cli("team", "suggest", "--controller", "claude", code=2))
        self.assertIn("error", self.c.cli("team", "suggest", "--controller", "claude", *numbers,
                                          "--verify-minutes", -1, code=2))


if __name__ == "__main__":
    unittest.main()
