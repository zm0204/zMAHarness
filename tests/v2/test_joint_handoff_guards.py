"""Isolation and integrity at joint handoff command boundaries."""
from argparse import Namespace
from contextlib import contextmanager, redirect_stderr, redirect_stdout
import io
import json
import os
import unittest
from unittest.mock import patch

import test_controller_handoff
import test_joint_handoff
from mah import cli, joint_handoff as host, joint_service as joint
from mah.db import transaction
from mah.handoff_packet import HandoffError, build_handoff_packet, verify_handoff_packet
from mah.ledger import LedgerError


class PublicFieldsTests(unittest.TestCase):
    def test_model_names_preserve_providers_and_deny_locations(self):
        for model in ("lmstudio:qwen2.5", "vendor/family-7b:latest", "provider:org/model-v1.2",
                      "D:/Users/Demo/private/project", "z:/tmp/local", "file:/private/demo",
                      "https://example.invalid/model", "urn:example:private", "data:text/plain", "file:private"):
            with self.subTest(model=model):
                packet = test_controller_handoff.record()
                packet["grants"][0]["scope"]["models"] = [model]
                packet["workers"][0]["model"] = model
                if model.startswith(("lmstudio:", "vendor/", "provider:")):
                    raw, anchor = build_handoff_packet(packet)
                    self.assertEqual(verify_handoff_packet(raw, expected_sha256=anchor), packet)
                else:
                    with self.assertRaises(HandoffError) as error:
                        build_handoff_packet(packet)
                    self.assertNotIn(model, str(error.exception))

    def test_operation_and_controller_share_credential_filter(self):
        for key in ("to_controller", "from_controller", "operation_id"):
            for sample in ("xapp-1-SYNTH-2-TEST", "XOXE-demo-test", "ghp_example", "sk-test-only"):
                with self.subTest(key=key, sample=sample):
                    with self.assertRaises(HandoffError) as error:
                        build_handoff_packet(test_controller_handoff.record() | {key: sample})
                    self.assertNotIn(sample, str(error.exception))
        build_handoff_packet(test_controller_handoff.record() | dict(to_controller="release-team",
                                                                   operation_id="move:editor-2"))


class GuardTests(unittest.TestCase):
    def setUp(self):
        self.t = t = test_joint_handoff.JointHandoffTests()
        self.addCleanup(t.doCleanups)
        t.setUp()
        self.f = t.fixture

    def test_missing_run_cannot_be_resolved_after_dispatch_and_transfer(self):
        t = self.t
        config = self.f.root / "harness.local.toml"
        config.write_text('[paths]\nstate_dir = "state"\n', encoding="utf-8")
        rid = joint._scope(self.f.manager, t.prepared["card_id"])["snapshot"]["run_id"]
        lookup = self.f.ledger.get_run
        first = True

        def race(run_id):
            nonlocal first
            found = lookup(run_id)
            if first:
                first = False
                self.assertIsNone(found)
                t.dispatch()
                t.transfer()
            return found

        with patch.object(cli, "GrantLedger", return_value=self.f.ledger), \
                patch.object(self.f.ledger, "get_run", race), redirect_stdout(io.StringIO()), \
                redirect_stderr(io.StringIO()):
            code = cli.main(["--config", str(config), "resolve", rid, "--mark-failed", "--reason", "fixture"])
        self.assertEqual(code, 2)
        self.assertEqual(lookup(rid)["state"], "COLLECTING")

    def test_damaged_joint_card_cannot_look_like_an_unrelated_task(self):
        t = self.t
        t.dispatch()
        t.transfer()
        with transaction(t.db) as db:
            db.execute("UPDATE cards SET content_json='{}' WHERE card_id=?", (t.prepared["card_id"],))
        request = Namespace(group="resolve", run_id=t.rid)
        with self.assertRaises(LedgerError), host.guard_direct(self.f.manager, request):
            self.fail("Invalid card permitted a direct command")

    def test_missing_delivery_never_authorizes_delayed_export(self):
        t = self.t
        t.dispatch()
        lease = t.transfer()
        out = self.f.root / "export.patch"
        request = Namespace(group="delivery", action="export", delivery_id=t.rid, output=out)
        with self.assertRaisesRegex(LedgerError, "Delivery does not exist"):
            with host.guard_direct(self.f.manager, request):
                self.fail("Missing delivery admitted before seal")
        args = Namespace(task_id="paired", action="accept-worker", controller="bravo", lease=lease)
        host.command(*t.args[:2], args, lambda: joint.accept_worker(*t.args))
        with self.assertRaisesRegex(LedgerError, "fenced"), host.guard_direct(self.f.manager, request):
            joint.DeliveryService(self.f.manager).command(request)
        self.assertFalse(out.exists())

    def test_delivery_binding_is_read_again_inside_writer(self):
        t = self.t
        t.dispatch()
        joint.accept_worker(*t.args)
        request = Namespace(group="delivery", action="export", delivery_id=t.rid)
        writer = host._writer

        @contextmanager
        def revoke_binding(*args):
            with writer(*args):
                with transaction(t.db) as db:
                    db.execute("UPDATE runs SET grant_id=NULL WHERE run_id=?", (t.rid,))
                yield

        with patch.object(host, "_writer", revoke_binding), self.assertRaises(LedgerError), \
                host.guard_direct(self.f.manager, request):
            self.fail("Unbound Run retained its former authorization")

    def test_newer_packet_survives_partial_restore_and_blocks_old_lease(self):
        t = self.t
        t.dispatch()
        first = t.transfer()
        with transaction(t.db) as db:
            saved = db.execute("SELECT value FROM schema_meta WHERE key=?", (host._key("paired"),)).fetchone()[0]
        t.transfer(controller="bravo", lease=first, to="charlie", operation_id="move-2")
        with transaction(t.db) as db:
            db.execute("DELETE FROM joint_handoffs WHERE epoch=2")
            db.execute("UPDATE schema_meta SET value=? WHERE key=?", (saved, host._key("paired")))
        t.blocked("accept-worker", first)
        with transaction(t.db) as db:
            db.execute("DELETE FROM joint_handoffs")
            db.execute("DELETE FROM schema_meta WHERE key=?", (host._key("paired"),))
        t.blocked("accept-worker", None)
        with transaction(t.db) as db:
            db.execute("DROP TABLE joint_handoffs")
        t.blocked("accept-worker", None)

    def test_list_quarantines_corrupt_task_without_echo(self):
        t = self.t
        t.dispatch()
        lease = t.transfer()
        self.f.prepare(task_id="other")
        with transaction(t.db) as db:
            db.execute("UPDATE joint_handoffs SET anchor=?", ("0" * 64,))
        for broken in ("anchor", "head", "invalid_text"):
            with self.subTest(broken=broken):
                if broken == "head":
                    with transaction(t.db) as db:
                        db.execute("UPDATE schema_meta SET value='untrusted value' WHERE key=?", (host._key("paired"),))
                if broken == "invalid_text":
                    with transaction(t.db) as db:
                        db.execute("UPDATE schema_meta SET value=CAST(X'FF' AS TEXT) WHERE key=?", (host._key("paired"),))
                tasks = {r["task_id"]: r for r in host._tasks(self.f.manager)["tasks"]}
                self.assertEqual(tasks["other"]["epoch"], 0)
                self.assertEqual(tasks["paired"]["next"], "reconcile")
                self.assertIsNone(tasks["paired"]["controller"])
                self.assertIsNone(tasks["paired"]["epoch"])
                self.assertNotIn("untrusted", json.dumps(tasks))
                t.blocked("accept-worker", lease)

    @unittest.skipUnless(os.name == "nt", "Windows task spelling")
    def test_status_and_dispatch_both_require_original_spelling(self):
        t = self.t
        self.f.ledger.approve(t.prepared["card_id"], t.prepared["card_sha256"], via="codex_prompt")
        for action in ("status", "dispatch"):
            args = Namespace(action=action, task_id="PAIRED", controller=None, lease=None)
            with self.subTest(action=action), self.assertRaisesRegex(LedgerError, "paired"):
                host.command(*t.args[:2], args, lambda: self.fail("Accepted wrong spelling"))
        self.assertEqual(joint.status(*t.args)["next"], "dispatch_worker")
