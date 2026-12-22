"""Collect a finished team round when a concurrent takeover still owns its task lock."""
from contextlib import ExitStack, nullcontext
from itertools import count
import json
import shlex
import subprocess
import sys
from unittest.mock import patch

import test_claude_write
import test_joint_claude
from mah import collaboration, joint_handoff, team_handoff
from mah.adapters.cli_worker import CliWorkerAdapter
from test_team_service import TeamCase


class TeamHandoffContentionTests(TeamCase):
    def collect_after_contention(self, *options):
        sent = self.call("handoff", "--to", "second", "--operation-id", "move")
        self.common = ["--task-id", "sample", "--controller-id", "second", "--lease", sent["lease"]]
        release = team_handoff.DispatchLock.mark_write_releasing
        writer = joint_handoff._writer

        # The child is alive but still waiting for its start signal. Run a real
        # takeover and defer only its lock release until dispatch has returned.
        def contend(*args, **kwargs):
            release(*args, **kwargs)

            def hold(*lock_args, **lock_kwargs):
                return nullcontext(held.enter_context(writer(*lock_args, **lock_kwargs)))

            with patch.object(joint_handoff, "_writer", hold):
                view = self.call("takeover")
                self.assertEqual(view["next"], "dispatch")
                self.assertIn("--worker worker-2 --round 1", view["next_step"])
                self.assertEqual(view["runs"][0]["state"], "RUNNING")

        with (ExitStack() as held, patch.object(team_handoff, "DISPATCH_WAIT_SECONDS", 0.1),
              patch.object(collaboration, "_offline_clock", side_effect=count(0, 0.02)),
              patch.object(CliWorkerAdapter, "_clock", side_effect=count(0, 0.02)),
              patch.object(team_handoff.DispatchLock, "mark_write_releasing", contend)):
            self.call("dispatch", "--worker", "worker-1", "--round", 1, *options, code=30)

        pending = self.call("status")
        run, = pending["runs"]
        self.assertEqual(run["state"], "COLLECTING")
        self.assertEqual(pending["failed_runs"], [])
        self.assertEqual(pending["next_step"], self.call("takeover")["next_step"])
        command = shlex.split(pending["next_step"])
        self.assertEqual(command[:3], ["mah", "team", "accept-worker"])
        self.assertEqual(command[command.index("--run-id") + 1], run["run_id"])
        self.assertTrue(self.cli(*command[1:])["received"])
        final = self.call("status")
        self.assertEqual(final["workers"]["worker-1"]["used"], 1)
        self.assertEqual([(r["run_id"], r["state"]) for r in final["runs"]], [(run["run_id"], "SUCCEEDED")])
        return run["run_id"]

    def test_case_alias_is_fenced_before_input_and_dispatch_probe(self):
        self.start()
        self.call("handoff", "--to", "second", "--operation-id", "move")
        before = self.ledger.database.read_bytes()
        with (patch("mah.cli._team_json", side_effect=AssertionError("input")),
              patch("mah.cli.require_unsandboxed_dispatch", side_effect=AssertionError("probe"))):
            self.call("report", "--task-id", "SAMPLE", "--self-tests-file", self.root / "absent", code=10)
            self.call("accept", "--task-id", "SAMPLE", code=10)
        self.assertEqual(self.ledger.database.read_bytes(), before)

    def test_offline_worker_exit_during_takeover_collects_once(self):
        self.start()
        with patch.object(collaboration, "_spawn_offline_writer", wraps=collaboration._spawn_offline_writer) as spawn:
            self.collect_after_contention("--edits-file", self.json_file({"one.txt": "sorted\n"}))
            spawn.assert_called_once()

    def test_managed_worker_exit_during_takeover_collects_once(self):
        # Exercise the managed adapter's earlier, internal collection callback.
        joint = test_joint_claude.JointClaudeTests()
        self.addCleanup(joint.doCleanups)
        joint.setUp()
        fixture = joint.fixture
        launches = []

        def spawn(argv, **options):
            if argv[0] == str(fixture.exe):
                return fixture.spawn(argv, **options)  # Python stand-in for the version probe
            args = list(argv)
            offset = args.index(str(fixture.exe))
            self.assertEqual(tuple(args[offset:-1]), (str(fixture.exe), *test_claude_write.WRITE_FLAGS))
            run_id = json.loads(args[-1])["properties"]["run_id"]["const"]
            launches.append(run_id)
            result = dict(schema_version="2.0", run_id=run_id, template="delegate-implement",
                          status="completed", summary="Updated answer", blocked_reason=None, open_questions=[],
                          template_payload=dict(changed_files=["answer.txt"], commands_run=[], notes=""))
            joint.settings.write_text(json.dumps(dict(scenario="success", init={}, attempts=[], result=result,
                                                      workspace=str(options["cwd"]), version=joint.version,
                                                      create=False)), encoding="utf-8")
            args[offset:offset + 1] = [sys.executable, "-I", "-B", str(fixture.script)]
            return subprocess.Popen(args, **options)

        joint.spawn.side_effect = spawn
        self.config = fixture.root / "harness.local.toml"
        self.task.write_bytes(joint.task)
        workers = [dict(participant="worker-1", write_scope=["answer.txt"], adapter="claude-print", model="sonnet", effort="low"),
                   dict(participant="worker-2", write_scope=["local.txt"])]
        proposal = self.call("prepare", "--repo", fixture.repo, "--task-file", self.task,
                             "--controller-file", "api.txt", "--workers-file", self.json_file(workers),
                             "--plan-file", self.json_file(joint.plan))
        self.cli("grant", "approve", proposal["card_id"], "--sha", proposal["card_sha256"], "--via", "codex_prompt")
        run_id = self.collect_after_contention()
        self.assertEqual(launches, [run_id])
        joint.assert_source()
