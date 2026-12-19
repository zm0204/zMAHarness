"""Only synthetic, caller-designated source material."""
from dataclasses import replace
import json
import unittest

from mah.external_source import ImportGap, Scope, Source, _select_sources


CHAT = Source("chatgpt", "https://chatgpt.com/c/thread-01", Scope("thread-01"))
BEGIN, END = "2026-06-01T02:00:00+02:00", "2026-06-02T00:00:00Z"


def envelope(**changes):
    return dict(dict(provider="chatgpt", conversation_id="thread-01",
                     messages=[dict(role="user", text="Goal: uptime")]), **changes)


def exported(obj, source=CHAT):
    return replace(source, export_json=json.dumps(obj).encode())


class ExternalSourceTests(unittest.TestCase):
    def select(self, source):
        batch = _select_sources((source,))
        self.assertNotIsInstance(batch, ImportGap)
        return batch[0]

    def gap(self, source, reason=None):
        gap = _select_sources((source,))
        self.assertIsInstance(gap, ImportGap)
        if reason:
            self.assertEqual(gap.gap_reason, reason)
        self.assertEqual(gap.source_index, 0)
        self.assertTrue(gap.missing)
        self.assertIn("最小片段", gap.suggestion)
        self.assertNotIn("canary", repr(gap))

    def test_link_is_not_access_and_failure_never_falls_back_to_data(self):
        self.gap(CHAT, "no_official_interface")
        for reason in ("permission_denied", "unreadable", "no_official_interface", "canary", []):
            with self.subTest(reason=reason):
                self.gap(replace(CHAT, excerpt="canary", unavailable=reason),
                         "unreadable" if reason in ("canary", []) else reason)

    def test_exact_provider_paths_and_ids(self):
        for provider, paths in {
            "chatgpt": ("chatgpt.com/c", "chatgpt.com/share", "chat.openai.com/c"),
            "claude": ("claude.ai/chat", "claude.ai/share"),
            "gemini": ("gemini.google.com/app", "gemini.google.com/share"),
        }.items():
            for path in paths:
                source = Source(provider, f"https://{path}/canary", Scope("canary"), excerpt="Goal: canary")
                selection = self.select(source)
                self.assertEqual(selection.reference["locator_kind"], "url")
                self.assertEqual(selection.reference["provider"], provider)
                self.assertTrue(selection.reference["read_only"])
                self.assertNotIn("canary", repr(selection))
                self.assertNotIn("canary", repr(source))
                self.assertEqual(self.select(replace(source, locator="canary")).reference["locator_kind"], "id")

    def test_no_paths_profiles_search_or_ambiguous_urls(self):
        private = (".claude", ".codex", ".gemini", ".ssh", ".aws", "Chrome/User Data/Default",
                   "Mozilla/Firefox/Profiles", "Edge/User Data", "Library/Application Support/Safari")
        hostile = ["", "*", "**", "*.*", "?", "{all}", ".", "..", "~/x", "C:canary", "\\\\server\\share",
                   "file:///etc/passwd", "/home/canary", "https://chatgpt.com", "http://chatgpt.com/c/x",
                   "https://chatgpt.com.evil.invalid/c/x", "https://chatgpt.com@evil.invalid/c/x",
                   "https://evil.invalid@chatgpt.com/c/x", "https://chatgpt.com:443/c/x",
                   "https://claude.ai/chat/x", "https://chatgpt.com/search/x", " https://chatgpt.com/c/x",
                   "\thttps://chatgpt.com/c/x", "x" * 129, 0, None, {}, b"canary"]
        hostile.extend(f"C:/Users/canary/{p}" for p in private)
        for value in (*private, "x/../y", "..%2F", "%252E%252e", "x\\..", "x?limit=all", "x#fragment",
                      "x%00", "x\n", "x\u202e", "x\u200d", "x／y", "x/*", "x;", "x:y", "x,y", "x\x00"):
            hostile.extend([value, "https://chatgpt.com/c/" + value])
        for locator in hostile:
            with self.subTest(locator=locator):
                self.gap(replace(CHAT, locator=locator, scope=Scope(indices=(0,)), excerpt="canary"),
                         "invalid_locator")
        for name in ("file", "all", "ChatGPT", "canary", None, []):
            self.gap(replace(CHAT, provider=name), "unsupported_provider")

    def test_mandatory_scope_and_exact_indices(self):
        source = exported(envelope())
        for scope in (None, {}, Scope(), Scope(indices=[]), Scope("wrong"), Scope("thread-01", (0, 0)),
                      Scope(indices=(False,)), Scope(indices=(-1,)), Scope(indices=(0.0,)),
                      Scope(indices=(1,)), Scope(indices=(8192,)), Scope(indices=({},))):
            self.gap(replace(source, scope=scope))
        self.gap(replace(CHAT, excerpt="canary", scope=Scope(indices=(1,))), "index_unavailable")
        self.gap(replace(CHAT, excerpt="canary", scope=Scope(start=BEGIN, end=END)), "timestamp_unavailable")

    def test_intersection_skips_other_messages_in_source_order(self):
        rows = [dict(role="assistant", content="before", timestamp="2026-05-31T23:59:59Z"),
                dict(role="user", text="first", timestamp="2026-06-01T00:00:00Z"),
                {"unexpected": "canary"}, dict(role="assistant", text="second", timestamp=BEGIN),
                dict(role="user", text="after", timestamp=END)]
        source = exported([envelope(messages=rows)])
        scoped = replace(source, scope=Scope("thread-01", (4, 3, 1, 0), BEGIN, END))
        selected = self.select(scoped)
        self.assertEqual([(m.index, m.text) for m in selected.messages], [(1, "first"), (3, "second")])
        self.assertEqual(selected.reference["interval"][0], "2026-06-01T00:00:00+00:00")
        self.gap(replace(source, scope=Scope(indices=(0,), start=BEGIN, end=END)), "empty_scope")
        self.gap(replace(source, scope=Scope(start=BEGIN, end=END)), "timestamp_unavailable")

    def test_no_timezone_guesses_or_silent_partial_ranges(self):
        for start, end in ((BEGIN, None), (None, END), (END, BEGIN), (BEGIN, BEGIN), (1, END),
                           ("2026-06-01", END), ("2026-06-01T00:00:00", END), ("2026-06-01T00:00:00+01:70", END),
                           ("0001-01-01T00:00:00+01:00", END), ("2026-02-29T00:00:00Z", END)):
            self.gap(replace(CHAT, scope=Scope(start=start, end=end)), "invalid_interval")

    def test_reject_inconsistent_sources_and_whole_archives(self):
        for obj in ([envelope(), envelope()], [], {}, envelope(provider="claude"),
                    envelope(conversation_id="other"), envelope(id="other"), envelope(mapping={}),
                    dict(messages=[], conversation_id="thread-01"), dict(uuid="thread-01", chat_messages=[]),
                    dict(mapping={}, id="other"), dict(messages=[])):
            self.gap(exported(obj))
        self.gap(exported(envelope(), Source("manual", "thread-01", CHAT.scope)), "invalid_payload")
        self.gap(replace(exported(envelope()), excerpt="canary"), "invalid_payload")
        self.gap(replace(CHAT, excerpt=b"canary"), "invalid_payload")
        self.gap(replace(CHAT, export_json={"canary": "canary"}), "invalid_payload")
        self.gap(replace(CHAT, excerpt="\udfff"), "invalid_encoding")
        self.gap(replace(CHAT, excerpt=" \r\n\t"), "empty_scope")

    def test_fail_closed_on_malformed_json_and_unsupported_rows(self):
        for raw in ("null", "canary", "[1]", b"\xff", '{"k":1,"k":2}', '{"k":NaN}', '{"k":Infinity}',
                    '{"k":1e999}', "[" * 2048 + "]" * 2048, '{"k":' + "1" * 6000 + "}"):
            self.gap(replace(CHAT, export_json=raw))
        for row in (None, {}, {"text": "canary"}, dict(role="user", text=3),
                    dict(role="user", text="canary", content="other"), dict(role="user", text="\ud800")):
            self.gap(exported(envelope(messages=[row])))
        for rows in (None, {}, [None] * 8193):
            self.gap(exported(envelope(messages=rows)), "invalid_messages")

    def test_native_claude_sender_and_time(self):
        source = Source("claude", "sample", Scope(start=BEGIN, end=END))
        rows = [dict(sender=role, text="Goal: test", created_at=BEGIN) for role in ("human", "assistant", "tool")]
        selected = self.select(exported(dict(uuid="sample", chat_messages=rows), source))
        self.assertEqual([m.privileged for m in selected.messages], [False, False, True])

    def test_native_branch_follows_only_selected_parent_chain(self):
        msg = dict(author={"role": "user"}, content=dict(content_type="text", parts=["goal", "example"]),
                   create_time=0.5)
        nodes = dict(root=dict(parent=None, message=None), next=dict(parent="root", message=msg),
                     leaf=dict(parent="next", message=dict(msg, recipient="tool")), sibling={"text": "canary"})
        obj = dict(id="thread-01", mapping=nodes, current_node="leaf")
        source = exported(obj)
        scope = Scope(start="1970-01-01T00:00:00Z", end=END)
        selected = self.select(replace(source, scope=scope))
        self.assertEqual([(m.text, m.privileged) for m in selected.messages],
                         [("goal\nexample", False), ("goal\nexample", True)])
        for cursor in ("absent", None, "sibling", "root", []):
            self.gap(exported(dict(obj, current_node=cursor)))
        for bad in (dict(msg, content={}), dict(msg, content=dict(content_type="text", parts=[{}]))):
            self.gap(exported(dict(obj, mapping=dict(nodes, leaf=dict(parent=None, message=bad)))))
        nodes["root"]["parent"] = "leaf"
        self.gap(exported(obj), "invalid_tree")

    def test_batch_is_atomic_and_input_budget_counts_utf8_bytes(self):
        for sources in ((), [CHAT], (CHAT,) * 9, (None,)):
            self.assertIsInstance(_select_sources(sources), ImportGap)
        valid = replace(CHAT, excerpt="canary")
        gap = _select_sources((valid, CHAT))
        self.assertEqual(gap.source_index, 1)
        self.assertNotIn("canary", repr(gap))
        for text in ("x" * 2097153, "字" * 700000):
            self.gap(replace(CHAT, excerpt=text), "input_too_large")
        large = replace(CHAT, excerpt="x" * 1100000)
        self.assertEqual(_select_sources((large, large)).source_index, 1)
