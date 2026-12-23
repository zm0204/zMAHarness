"""Synthetic output and imported-reference regression cases."""
from io import BytesIO
import unittest

from mah import isolated_output
from test_team_dev_tests import DevelopmentCase, ONE


class OutputTests(unittest.TestCase):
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
