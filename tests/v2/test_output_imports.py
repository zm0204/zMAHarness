"""Synthetic output and imported-reference regression cases."""
from io import BytesIO
import unittest

import test_worker_result_flows
from mah import isolated_output, worker_result
from test_team_dev_tests import DevelopmentCase, ONE


MULTILINE = (
    '  "password": [\n    {"id": "CANARY]"},\n    "CANARY"\n  ]',
    '"token": {\n  "k": "CANARY"\n}',
    "token: |\n  CANARY\n  CANARY",
    "token: >-\n  CANARY",
    "password = (\n 'CANARY'\n)",
    'password = """\nCANARY\n"""',
    'password = "\nCANARY"',
    "password = prefix\\\nCANARY\\\nCANARY",
    "password:\n  CANARY\n  CANARY",
    "password:\n  # comment\n  CANARY",
    "Authorization: Basic CANARYXX\n CANARY",
    "- token: |\n+ CANARY\n+ CANARY",
    '  "token": [\n+   "CANARY"\n  ]',
    "ｔｏ\x1b[31mｋｅｎ： |\n  CANARY",
    "ｔｏｋｅｎ： |\n  CANARY",
    'password: "first", "token": [\n"CANARY"\n]',
    'password = r"""\nCANARY\n"""',
    "password:\nCANARY1\nCANARY2",
)
ERROR = "AssertionError: visible\n"


class OutputTests(unittest.TestCase):
    def test_multiline_fields_in_output_and_retained_copy(self):
        for field in MULTILINE:
            with self.subTest(field=field):
                text = field + "\n" + ERROR
                for value in (isolated_output.read_tail(BytesIO(text.encode()))["output_tail"],
                              worker_result._Keeper().copy(text), worker_result.report_of(
                                  dict(status="blocked", blocked_reason=text))["reason"]):
                    self.assertNotIn("CANARY", value)
                    self.assertIn(ERROR.strip(), value)

    def test_unclosed_value_has_a_line_limit(self):
        raw = b"password = [\nCANARY\n" + b"more\n" * 100 + ERROR.encode()
        value = isolated_output.read_tail(BytesIO(raw))["output_tail"]
        self.assertNotIn("CANARY", value)
        self.assertTrue(value.endswith(ERROR))

    def test_split_fields_across_stream_boundaries(self):
        for field in ("token\n=CANARY", "Authorization: Bearer\nCANARY", "Bearer\nCANARY",
                      "Basic\nCANARYXX", "token=\nCANARY", 'api_key"\n:\nBasic\nCANARYXX',
                      "--secret\nCANARY", "ｔｏｋｅｎ\n＝\nBearer\nCANARY"):
            for prefix in (b"", b"x" * (isolated_output.LIMIT - 5) + b" "):
                with self.subTest(field=field, size=len(prefix)):
                    data = field[0] + "\x1b[32m\u200b" + field[1:].replace("\n", "\x1b[0m\n \n\t")
                    raw = prefix + (data + "\nAssertionError: visible\n").encode()
                    result = isolated_output.read_tail(BytesIO(raw))
                    self.assertNotIn("CANARY", result["output_tail"])
                    self.assertTrue(result["output_tail"].endswith("AssertionError: visible\n"))
                    self.assertTrue(result["output_redacted"])


class FeedbackTests(DevelopmentCase):
    def test_multiline_fields_never_reach_next_task(self):
        self.start()
        self.code = 10
        self.output = "".join(field + "\n" + ERROR for field in MULTILINE).encode()
        first = self.round(1, ONE, {"one.txt": "first"})
        row, = self.query("SELECT * FROM team_dev_results")
        self.code, self.output = 0, b""
        prompt = self.task_text(self.round(2, ONE, {})["run_id"])
        for text in (str(first), row["result_json"], prompt):
            self.assertNotIn("CANARY", text)
        self.assertEqual(prompt.count(ERROR.strip()), len(MULTILINE))

    def test_split_fields_never_reach_next_task(self):
        self.start()
        self.code = 10
        self.output = (b"x" * (isolated_output.LIMIT - 4) +
                       "to\x1b[31m\u200bken\n=CANARY\nAuthorization: Bearer\nCANARY\nvisible\n".encode())
        first = self.round(1, ONE, {"one.txt": "first"})
        row, = self.query("SELECT * FROM team_dev_results")
        self.code, self.output = 0, b""
        prompt = self.task_text(self.round(2, ONE, {})["run_id"])
        for text in (str(first), row["result_json"], prompt):
            self.assertNotIn("CANARY", text)
        self.assertIn("visible", prompt)


class UsageTests(unittest.TestCase):
    def test_independent_missing_counts_and_real_zeros(self):
        unknown = dict(total_tokens="未知", cost_usd="未知")
        zero = dict(total_tokens=0, cost_usd=0)
        for rows, counts, fragments in (
                ([unknown], (1, 1), ("用量 未知", "費用 未知")),
                ([zero], (0, 0), ("用量 0 tokens", "費用 0 美元")),
                ([zero, unknown], (1, 1), ("已知小計 0 tokens", "已知小計 0 美元")),
                ([dict(total_tokens=321, cost_usd="未知"), dict(total_tokens="未知", cost_usd=0.06), unknown],
                 (2, 2), ("已知小計 321 tokens", "已知小計 0.06 美元", "另有 2 次未回報用量", "另有 2 次未回報費用")),
                ([zero, dict(total_tokens=100, cost_usd="未知")], (0, 1), ("用量 100 tokens", "另有 1 次未回報費用"))):
            total = worker_result.total_usage(rows)
            self.assertEqual((total["unknown_token_runs"], total["unknown_cost_runs"]), counts)
            for fragment in fragments:
                self.assertIn(fragment, total["message"])

    def test_success_and_failure_with_only_cost_on_second_run(self):
        team = test_worker_result_flows.ManagedTeam()
        self.addCleanup(team.doCleanups)
        team.setUp()
        team.start()
        team.round("worker-2", 1)
        team.dispatch("worker-1", 1, code=30, status="failed", metadata=dict(usage={}, total_cost_usd=0.06))
        total = team.command("status")["usage"]
        self.assertIn("已知小計 321 tokens", total["message"])
        self.assertIn("另有 1 次未回報用量", total["message"])
        self.assertIn("費用 0.11 美元", total["message"])
        self.assertEqual((total["unknown_token_runs"], total["unknown_cost_runs"]), (1, 0))
