"""Exercise two managed CLI writers with Python-only stand-ins."""
import json
from pathlib import Path
import subprocess
import sys
import unittest
from unittest.mock import patch

import test_claude_write
import test_joint_claude
from mah.ledger import GrantLedger, dump
from mah.run_manager import RunManager
from mah.team_posts import posts_schema


class TeamClaudeTests(unittest.TestCase):
    def test_two_managed_writers_exchange_posts_then_integrate_offline(self):
        joint = test_joint_claude.JointClaudeTests()
        self.addCleanup(joint.doCleanups)
        joint.setUp()
        f = joint.fixture
        roles = {"worker-1": "answer.txt", "worker-2": "local.txt"}
        launches = []
        message = "Follow the reviewed API contract"

        def command(action, *args):
            code, out, err = f.cli("team", action, "--task-id", "managed", "--controller-id", "lead", *args)
            self.assertEqual(code, 0, (action, out, err))
            return json.loads(out)

        def spawn(argv, **options):
            if argv[0] == str(f.exe):
                return f.spawn(argv, **options)  # version check against the Python fixture only
            args = list(argv)
            self.assertIs(options["shell"], False)
            offset = args.index(str(f.exe))
            self.assertEqual(tuple(args[offset:-1]), (str(f.exe), *test_claude_write.WRITE_FLAGS))
            schema = json.loads(args[-1])
            self.assertEqual(schema["properties"]["posts"], posts_schema())
            self.assertNotIn("posts", schema["required"])
            run_id = schema["properties"]["run_id"]["const"]
            prompt = (f.manager.root / run_id / "claude.prompt.txt").read_text(encoding="utf-8")
            self.assertIn("posts", prompt)
            if launches:
                self.assertIn(message, prompt)
            launches.append(run_id)
            path = roles[role]
            # Keep the original fake program's stream and profile checks. Only the target varies.
            script = test_claude_write.FAKE_CLAUDE.replace('Path("answer.txt")', f'Path("{path}")')
            script = script.replace("unused/../answer.txt", "unused/../" + path)
            f.script.write_text(script, encoding="utf-8")
            result = dict(schema_version="2.0", run_id=run_id, template="delegate-implement",
                          status="completed", summary="Updated", blocked_reason=None, open_questions=[],
                          template_payload=dict(changed_files=[path], commands_run=[], notes=""))
            if role == "worker-1":
                result["posts"] = [dict(kind="message", to="worker-2", parent=ref, summary=message)]
            joint.settings.write_text(dump(dict(scenario="success", init={}, attempts=[], result=result,
                                                workspace=str(options["cwd"]), version=joint.version, create=False)),
                                      encoding="utf-8")
            args[offset:offset + 1] = [sys.executable, "-I", "-B", str(f.script)]
            return subprocess.Popen(args, **options)

        joint.spawn.side_effect = spawn
        task, plan, workers, body = (f.root / name for name in ("task.md", "plan.json", "workers.json", "post.json"))
        task.write_bytes(joint.task)
        check = joint.plan[0]
        check["argv"][-1] += "; assert Path('local.txt').read_bytes() == b'42\\n'"
        plan.write_text(dump([check]), encoding="utf-8")
        workers.write_text(dump([
            dict(participant=name, write_scope=[path], adapter="claude-print", model="sonnet", effort="low",
                 max_rounds=1) for name, path in roles.items()]), encoding="utf-8")
        proposal = command("prepare", "--repo", f.repo, "--task-file", task, "--plan-file", plan,
                           "--workers-file", workers, "--controller-file", "api.txt")
        self.assertFalse(launches)
        joint.cli("grant", "approve", proposal["card_id"], "--sha", proposal["card_sha256"], "--via", "codex_prompt")
        body.write_text(dump(dict(kind="requirement", summary="Update", detail="Update both files",
                                  approval_ref="req-1")), encoding="utf-8")
        ref = command("post", "--request-id", "spec", "--body-file", body)["ref"]
        for role in roles:
            dispatch = ("dispatch", "--worker", role, "--round", 1)
            if role == "worker-1":
                for cls, step, state in [(GrantLedger, "check_and_reserve", "RESERVED"),
                                         (RunManager, "prepare", "PREPARED")]:
                    original = getattr(cls, step)

                    def interrupted(*args, **kwargs):
                        original(*args, **kwargs)
                        raise KeyboardInterrupt

                    with patch.object(cls, step, interrupted), self.assertRaises(KeyboardInterrupt):
                        command(*dispatch)
                    status = command("status")
                    self.assertEqual([run["state"] for run in status["runs"]], [state])
                    self.assertEqual(status["workers"][role]["used"], 1)
                    self.assertEqual(launches, [])
            run_id = command(*dispatch)["run_id"]
            self.assertEqual(launches[-1], run_id)
            self.assertNotIn("posts", json.loads((f.manager.root / run_id / "result.json").read_bytes()))
            command("accept-worker", "--run-id", run_id)
        (Path(proposal["controller_workspace"]) / "api.txt").write_bytes(b"new\n")
        result = command("integrate")
        self.assertEqual(result["gate"], "ready")
        self.assertEqual(f.ledger.get_run(result["run_id"])["adapter"], "fake")
        self.assertEqual(len(launches), 2)
        joint.assert_source()
