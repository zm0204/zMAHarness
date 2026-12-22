"""Closed team packets may add rounds while preserving every earlier binding."""
from unittest import TestCase

from mah.controller_handoff import project_handoffs
from mah.handoff_packet import HandoffError, build_handoff_packet, verify_handoff_packet
from test_controller_handoff import record


class TeamPacketTests(TestCase):
    def setUp(self):
        self.run = dict(run_id="round-one", card_sha256="b" * 64, state="RUNNING", receipt_sha256=None)
        self.first = dict(schema_version=3, task_id="sample", operation_id="move", handoff_epoch=1,
                          previous_packet_sha256=None, from_controller="first", to_controller="second",
                          created_at=100, card_sha256="a" * 64, grant_sha256="c" * 64, runs=[self.run],
                          discussion_seq=0, discussion_sha256="d" * 64, controller_files={"main.py": "e" * 64},
                          confirmation_sha256=None, report_sha256=None, verification_sha256=None)

    def test_closed_team_packet_and_detached_anchor(self):
        raw, anchor = build_handoff_packet(self.first)
        self.assertEqual(verify_handoff_packet(raw, expected_sha256=anchor), self.first)
        with self.assertRaises(HandoffError):
            verify_handoff_packet(raw + b" ", expected_sha256=anchor)
        for change in (dict(schema_version=True), dict(operations=[]), dict(controller_files={"/home/x": "a" * 64}),
                       dict(to_controller="private-chat"), dict(discussion_seq=True), dict(runs=[self.run] * 2),
                       dict(runs=[self.run | {"state": "UNKNOWN"}]), dict(confirmation_sha256="invalid"),
                       dict(controller_files=None, runs=[]), dict(report_sha256="f" * 64)):
            with self.subTest(change=change), self.assertRaises(HandoffError):
                build_handoff_packet(self.first | change)

    def test_new_round_allowed_but_rebinding_or_mixing_formats_is_not(self):
        original = build_handoff_packet(self.first)
        new = self.first | dict(handoff_epoch=2, operation_id="next", from_controller="second",
                                to_controller="third", previous_packet_sha256=original[1],
                                runs=[self.run | dict(state="SUCCEEDED", receipt_sha256="e" * 64),
                                      self.run | dict(run_id="round-two", card_sha256="f" * 64)])
        head = project_handoffs("sample", "first", [original, build_handoff_packet(new)])
        self.assertEqual(head.controller_id, "third")
        for change in (dict(card_sha256="b" * 64), dict(grant_sha256="e" * 64), dict(runs=[]),
                       dict(runs=new["runs"][::-1]), dict(discussion_sha256="e" * 64)):
            with self.subTest(change=change), self.assertRaises(HandoffError):
                project_handoffs("sample", "first", [original, build_handoff_packet(new | change)])
        single = build_handoff_packet(record())
        with self.assertRaises(HandoffError):
            project_handoffs("sample", "first", [single, build_handoff_packet(
                new | dict(previous_packet_sha256=single[1], created_at=record()["created_at"]))])
