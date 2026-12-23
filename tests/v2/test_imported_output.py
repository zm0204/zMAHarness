from datetime import timedelta
from unittest.mock import patch

from mah.cleanup import cleanup
from mah.config import load_config
from mah.import_echo import Excerpts
from test_import_context import ImportContextCase
from test_proposal_flows import StandInCase, ONE


class ImportedOutputTests(StandInCase, ImportContextCase):
    def test_deep_copy_stops_at_fixed_marker(self):
        value = "CANARY"
        for _ in range(1200):
            value = [value]
        safe = Excerpts([["Sample history reference one"]]).copy(value)
        for _ in range(16):
            if not isinstance(safe, list):
                break
            safe, = safe
        self.assertEqual(safe, "…（已截短）")

    def deep_round(self, name, adapter, model, tokens):
        self.workers[0].update(adapter=adapter, model=model, effort="low")
        self.approve(self.propose(self.review()))
        # Build the raw JSON in the stand-in, independently of its encoder's recursion limit.
        script = self.root / (name + ".py")
        source = script.read_text(encoding="utf-8")
        if name == "claude":
            source = source.replace("print(json.dumps(event),", "print(json.dumps(event).replace('123456789', deep),")
        else:
            source = source.replace('emit({"type": "thread.started"',
                                    'text = text.replace("123456789", deep)\nemit({"type": "thread.started"')
        script.write_text('deep = "[" * 1200 + "0" + "]" * 1200\n' + source, encoding="utf-8")
        self.reply(ONE, result=dict(template_payload=dict(changed_files=[], commands_run=[], notes=123456789)))
        self.call("dispatch", "--worker", ONE, "--round", 1, code=30)
        run, = self.launched()
        row = self.ledger.get_run(run)
        self.assertEqual(row["state"], "FAILED")
        self.assertIn(row["state_reason"], ("result_value_invalid", "stream_invalid"))
        capture = self.evidence(run)
        self.assertEqual(capture["failure_reason"], row["state_reason"])
        self.assertEqual(capture["total_tokens"], tokens)
        self.assertTrue(self.evidence(run, "process.receipt.json")["tree_empty"])
        self.assertEqual(self.evidence(run, "worker-output.json")["reason"], row["state_reason"])
        with patch.object(self.ledger, "clock", return_value=self.ledger.clock() + timedelta(days=60)):
            entry, = cleanup(self.manager, load_config(self.config), apply=True)["tasks"]
        self.assertEqual(entry["action"], "deleted", entry)

    def test_deep_notes_claude(self):
        self.deep_round("claude", "claude-print", "sonnet", 321)

    def test_deep_notes_codex(self):
        self.deep_round("codex", "codex-exec", "gpt-5.6-luna", 1000)

    def test_codex_error_replaces_full_reference_before_clipping(self):
        quote = "CANARY sample history reference one"
        self.workers[0].update(adapter="codex-exec", model="gpt-5.6-luna", effort="low")
        self.approve(self.propose(self.review(data="Goal: " + quote)))
        message = "x" * 57 + " " + quote + " extra"
        self.reply(ONE, events=[dict(type="turn.failed", error=dict(message=message))])
        failed = self.call("dispatch", "--worker", ONE, "--round", 1, code=30)
        run, = self.launched()
        for record in (failed["error"], self.evidence(run)["failure_details"],
                       self.evidence(run, "worker-output.json")["problems"]):
            self.assertNotIn("CANAR", str(record))
            self.assertIn("【匯入1#1】", str(record))
