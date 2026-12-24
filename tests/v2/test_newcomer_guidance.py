"""Regression checks for executable next_step commands across joint, team, and handoff flows."""
from contextlib import redirect_stderr, redirect_stdout
import io
import json
import os
from pathlib import Path
import re
import shlex
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from mah.cli import main


def _expected_prefix(config_path):
    if config_path is None:
        return ["python", "-B", "-m", "mah"]
    return ["python", "-B", "-m", "mah", "--config", str(config_path)]


def _parse_command(command, config_path):
    """Assert command is a single runnable python -B -m mah command without Chinese prose mixed in."""
    assert isinstance(command, str) and command.strip(), f"empty command: {command!r}"
    assert "\n" not in command, f"multiline command: {command!r}"
    tokens = shlex.split(command)
    prefix = _expected_prefix(config_path)
    assert tokens[:len(prefix)] == prefix, f"expected prefix {prefix!r}, got {tokens!r} from {command!r}"
    assert not re.search(r"[\u4e00-\u9fff]", tokens[len(prefix)]), f"non-command token: {command!r}"
    # Chinese characters may only appear inside <...> placeholders, never as prose outside them.
    stripped = re.sub(r"<[^>]+>", "", command)
    # Ignore the config path itself, which may contain non-ASCII folder names.
    if config_path is not None:
        stripped = stripped.replace(str(config_path), "")
    assert not re.search(r"[\u4e00-\u9fff]", stripped), f"Chinese prose mixed into command: {command!r}"
    return tokens


class NextStepGuidanceTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.repo = self.root / "source"
        self.repo.mkdir()
        for name in ("main.txt", "one.txt", "two.txt"):
            (self.repo / name).write_bytes(b"base\n")
        for args in (
            ["init", "-q"],
            ["config", "core.autocrlf", "false"],
            ["add", "."],
            ["-c", "user.name=Fixture", "-c", "user.email=test@example.com",
             "-c", "commit.gpgSign=false", "-c", "core.hooksPath=disabled", "commit", "-qm", "base"],
        ):
            subprocess.run(["git", "-C", self.repo, *args], check=True, timeout=20)
        self.home = self.root / "mah-home"
        self.home.mkdir()
        self.default_config = self.home / "harness.local.toml"
        self.default_config.write_text('[paths]\nstate_dir="state"\nworktree_root="worktrees"\n', encoding="utf-8")
        self.explicit_config = self.root / "自訂 設定.toml"
        self.explicit_config.write_text('[paths]\nstate_dir="explicit-state"\nworktree_root="explicit-worktrees"\n',
                                        encoding="utf-8")
        self.task = self.root / "task.md"
        self.task.write_bytes(b"Update files cleanly.")
        self.plan = self.root / "plan.json"
        self.plan.write_text(json.dumps([dict(test_id="smoke", argv=[sys.executable, "-I", "-B", "-c", "pass"])]),
                             encoding="utf-8")

    def json_file(self, name, obj):
        path = self.root / name
        path.write_text(json.dumps(obj, ensure_ascii=False), encoding="utf-8")
        return path

    def run_cli(self, argv, *, config_path=None, code=0):
        out, err = io.StringIO(), io.StringIO()
        full = (["--config", str(config_path)] if config_path is not None else []) + list(map(str, argv))
        with patch.dict(os.environ, {"ZMAHARNESS_HOME": str(self.home)}), redirect_stdout(out), redirect_stderr(err):
            actual = main(full)
        self.assertEqual(actual, code, (full, out.getvalue(), err.getvalue()))
        return json.loads(out.getvalue()) if out.getvalue().strip().startswith(("{", "[")) else out.getvalue()

    def follow_cmd(self, command, config_path, replacements=None, *, code=0):
        _parse_command(command, config_path)
        text = command
        for old, new in (replacements or {}).items():
            value = str(new)
            if isinstance(new, Path):
                value = "'" + value.replace("'", "''") + "'" if os.name == "nt" else shlex.quote(value)
            text = text.replace(old, value)
        tokens = shlex.split(text)
        out, err = io.StringIO(), io.StringIO()
        with patch.dict(os.environ, {"ZMAHARNESS_HOME": str(self.home)}), redirect_stdout(out), redirect_stderr(err):
            actual = main(tokens[4:])
        self.assertEqual(actual, code, (tokens, out.getvalue(), err.getvalue()))
        return json.loads(out.getvalue()) if out.getvalue().strip().startswith(("{", "[")) else out.getvalue()

    def test_team_flow_pre_and_post_handoff_with_and_without_config(self):
        workers = self.json_file("workers.json", [
            dict(participant="worker-1", write_scope=["one.txt"]),
            dict(participant="worker-2", write_scope=["two.txt"]),
        ])
        edits_one = self.json_file("edits1.json", {"one.txt": "one\n"})
        edits_two = self.json_file("edits2.json", {"two.txt": "two\n"})
        issue = self.json_file("posts1.json", [dict(kind="ambiguity", summary="排序？", parent="team-a:1")])
        decision_body = self.json_file("decide.json", dict(kind="user_decision", summary="照順序", parent="team-a:2"))

        for label, cfg in (("no-config", None), ("with-config", self.explicit_config)):
            with self.subTest(mode=label):
                tid = "team-a"
                prepared = self.run_cli([
                    "team", "prepare", "--task-id", tid, "--controller-id", "lead",
                    "--repo", self.repo, "--task-file", self.task, "--controller-file", "main.txt",
                    "--workers-file", workers, "--plan-file", self.plan,
                ], config_path=cfg)
                _parse_command(prepared["next_step"], cfg)
                approved = self.follow_cmd(prepared["next_step"], cfg, {"<codex_prompt|manual_cli>": "codex_prompt"})
                # Known controller-id must already be filled in, not <主控代號>.
                self.assertIn("--controller-id lead", approved["next_step"])
                self.assertNotIn("<主控代號>", approved["next_step"])
                _parse_command(approved["show_card"], cfg)

                shown = self.run_cli(["grant", "show", approved["grant_id"]], config_path=cfg)
                self.assertIn("--controller-id lead", shown["dispatch_note"])
                self.assertNotIn("<主控代號>", shown["dispatch_note"])
                self.assertIn("python -B -m mah", shown["dispatch_note"])

                # Status -> dispatch worker-1 with an ambiguity post
                status = self.follow_cmd(approved["next_step"], cfg)
                _parse_command(status["next_step"], cfg)
                self.assertIn("next", status)
                dispatched = self.run_cli([
                    "team", "dispatch", "--task-id", tid, "--controller-id", "lead",
                    "--worker", "worker-1", "--round", "1",
                    "--edits-file", edits_one, "--posts-file", issue,
                ], config_path=cfg)
                _parse_command(dispatched["next_step"], cfg)

                # Accept worker-1 -> ambiguity dispute before handoff must separate command from Chinese prose!
                accepted = self.follow_cmd(dispatched["next_step"], cfg)
                _parse_command(accepted["next_step"], cfg)
                self.assertIn("message", accepted)
                self.assertIn("team-a:2", accepted["message"])
                self.assertIn("can_dispatch", accepted["message"])
                decided = self.follow_cmd(accepted["next_step"], cfg, {
                    "<作者答覆代號>": "ans-1",
                    "<JSON檔>": decision_body,
                })
                _parse_command(decided["next_step"], cfg)

                # Dispatch & accept worker-2, edit controller file
                w2 = self.follow_cmd(decided["next_step"], cfg, {"<修改檔.json>": edits_two})
                self.follow_cmd(w2["next_step"], cfg)
                (Path(prepared["controller_workspace"]) / "main.txt").write_bytes(b"controller\n")

                # Integrate -> accept -> report (BEFORE handoff)
                integrated = self.follow_cmd(self.run_cli([
                    "team", "status", "--task-id", tid, "--controller-id", "lead",
                ], config_path=cfg)["next_step"], cfg)
                _parse_command(integrated["next_step"], cfg)
                verified = self.follow_cmd(integrated["next_step"], cfg)
                _parse_command(verified["next_step"], cfg)
                reported = self.follow_cmd(verified["next_step"], cfg)
                _parse_command(reported["next_step"], cfg)
                self.assertEqual(reported["stage"], "awaiting_decision")
                self.assertEqual(reported["next"], "await_user_decision")
                self.assertIn("message", reported)
                self.assertIn("decision_steps", reported)
                _parse_command(reported["decision_steps"]["apply"], cfg)
                _parse_command(reported["decision_steps"]["reject"], cfg)
                source = self.repo / "main.txt"
                source.write_bytes(b"local edit")
                stale = self.follow_cmd(reported["next_step"], cfg)
                self.assertEqual(stale["text"], reported["text"])
                self.assertEqual(stale["report_sha256"], reported["report_sha256"])
                self.assertIn("main.txt", stale["message"])
                self.assertIn(" status ", stale["next_step"])
                self.assertEqual(set(stale["decision_steps"]), {"reject"})
                source.write_bytes(b"base\n")
                restored = self.follow_cmd(reported["next_step"], cfg)
                self.assertEqual(restored["decision_steps"], reported["decision_steps"])

                # Handoff to bravo and check consistency
                handed = self.run_cli([
                    "team", "handoff", "--task-id", tid, "--controller-id", "lead",
                    "--to", "bravo", "--operation-id", "op-1",
                ], config_path=cfg)
                _parse_command(handed["next_step"], cfg)
                taken = self.follow_cmd(handed["next_step"], cfg)
                _parse_command(taken["next_step"], cfg)
                self.assertEqual(taken["next"], "await_user_decision")
                self.assertIn("decision_steps", taken)
                _parse_command(taken["decision_steps"]["reject"], cfg)
                rejected = self.follow_cmd(taken["decision_steps"]["reject"], cfg, {
                    "final:<決定代號>": "final:no",
                    "<作者理由>": "測試拒絕",
                })
                _parse_command(rejected["next_step"], cfg)
                self.assertIn("message", rejected)

                # Error output must also keep next_step clean
                bad = self.run_cli(["team", "status", "--task-id", "missing-id", "--controller-id", "lead"],
                                   config_path=cfg, code=2)
                _parse_command(bad["next_step"], cfg)
                self.assertIn("message", bad)

    def test_joint_flow_pre_and_post_handoff_with_and_without_config(self):
        edits = self.json_file("joint-edits.json", {"one.txt": "worker\n"})
        for label, cfg in (("no-config", None), ("with-config", self.explicit_config)):
            with self.subTest(mode=label):
                tid = "joint-a"
                prepared = self.run_cli([
                    "joint", "prepare", "--task-id", tid, "--repo", self.repo,
                    "--task-file", self.task, "--plan-file", self.plan,
                    "--controller-file", "main.txt", "--worker-file", "one.txt",
                ], config_path=cfg)
                _parse_command(prepared["next_step"], cfg)
                self.assertIn("message", prepared)
                approved = self.follow_cmd(prepared["next_step"], cfg, {"<codex_prompt|manual_cli>": "codex_prompt"})
                _parse_command(approved["next_step"], cfg)

                status = self.follow_cmd(approved["next_step"], cfg)
                _parse_command(status["next_step"], cfg)
                dispatched = self.follow_cmd(status["next_step"], cfg, {
                    "<任務檔>": self.task,
                    "<修改檔.json>": edits,
                })
                _parse_command(dispatched["next_step"], cfg)
                (Path(prepared["controller_workspace"]) / "main.txt").write_bytes(b"ctrl\n")

                handed = self.run_cli([
                    "joint", "handoff", "--task-id", tid, "--controller", "alpha",
                    "--to", "bravo", "--operation-id", "j-op-1",
                ], config_path=cfg)
                _parse_command(handed["next_step"], cfg)
                taken = self.follow_cmd(handed["next_step"], cfg)
                _parse_command(taken["next_step"], cfg)

                # Anonymous status after handoff fills in known controller bravo
                anon = self.run_cli(["joint", "status", "--task-id", tid], config_path=cfg)
                self.assertIn("--controller bravo", anon["next_step"])
                _parse_command(anon["next_step"], cfg)

                accepted_w = self.follow_cmd(taken["next_step"], cfg)
                _parse_command(accepted_w["next_step"], cfg)
                integrated = self.follow_cmd(accepted_w["next_step"], cfg)
                _parse_command(integrated["next_step"], cfg)
                verified = self.follow_cmd(integrated["next_step"], cfg)
                _parse_command(verified["next_step"], cfg)
                reported = self.follow_cmd(verified["next_step"], cfg)
                _parse_command(reported["next_step"], cfg)
                self.assertIn("decision_steps", reported)
                _parse_command(reported["decision_steps"]["apply"], cfg)
                _parse_command(reported["decision_steps"]["reject"], cfg)
                source = self.repo / "main.txt"
                source.write_bytes(b"local edit")
                stale = self.follow_cmd(reported["next_step"], cfg)
                self.assertEqual(stale["text"], reported["text"])
                self.assertEqual(stale["report_sha256"], reported["report_sha256"])
                self.assertIn("main.txt", stale["message"])
                self.assertIn(" status ", stale["next_step"])
                self.assertEqual(set(stale["decision_steps"]), {"reject"})
                source.write_bytes(b"base\n")
                restored = self.follow_cmd(reported["next_step"], cfg)
                self.assertEqual(restored["decision_steps"], reported["decision_steps"])
                rejected = self.follow_cmd(reported["decision_steps"]["reject"], cfg, {
                    "final:<決定代號>": "final:no",
                    "<作者理由>": "測試拒絕",
                })
                _parse_command(rejected["next_step"], cfg)
                self.assertIn("message", rejected)


if __name__ == "__main__":
    unittest.main()
