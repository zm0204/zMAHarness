"""Portable scope, dependency and integration contracts. No checkout needed."""
from dataclasses import replace
from itertools import permutations, product
import unittest

from mah.team_graph import (
    Change, Job, Overlap, Plan, Resolution, check_changes, digest, path_key, review_changes,
)


BASE, FIRST, SECOND, LIVE = (digest(n) for n in range(4))
MEMBERS = ("alice", "bob")


def plan(*jobs):
    return Plan("lead", MEMBERS, jobs, BASE)


def job(name, **kwargs):
    return Job(name, name, digest(name), **kwargs)


def deliveries(**changes):
    return {name: (digest((name, edits)), edits) for name, edits in changes.items()}


class GraphTests(unittest.TestCase):
    def test_all_four_vertex_digraphs_against_transitive_closure(self):
        vertices = ("lead", "alice", "bob", "other")
        edges = list(permutations(range(4), 2))
        acyclic = 0
        for mask in range(1 << len(edges)):
            graph = [[False] * 4 for _ in vertices]
            for bit, (src, dst) in enumerate(edges):
                graph[src][dst] = bool(mask & (1 << bit))
            jobs = tuple(Job(name, MEMBERS[i % 2], FIRST,
                             tuple(vertices[p] for p in range(4) if graph[p][i]))
                         for i, name in enumerate(vertices))
            for mid, src, dst in product(range(4), repeat=3):
                graph[src][dst] |= graph[src][mid] and graph[mid][dst]
            if any(graph[i][i] for i in range(4)):
                with self.assertRaisesRegex(ValueError, "cycle"):
                    plan(*jobs)
                continue
            acyclic += 1
            dag = plan(*jobs)
            for src, dst in edges:
                self.assertEqual(dag.ordered(vertices[src], vertices[dst]), graph[src][dst] or graph[dst][src])
                if graph[src][dst]:
                    self.assertLess(dag.order.index(vertices[src]), dag.order.index(vertices[dst]))
        self.assertEqual(acyclic, 543)

    def test_deep_reverse_order_and_wide_fan_in(self):
        chain = [Job(f"part{i}", MEMBERS[i % 2], FIRST, (f"part{i-1}",) if i else ())
                 for i in range(1800)]
        dag = plan(*reversed(chain))
        self.assertTrue(dag.ordered("part0", "part1799"))
        leaves = tuple(replace(j, depends=(), writes=(f"files/{j.name}",)) for j in chain)
        end = job("lead", depends=tuple(j.name for j in leaves))
        self.assertEqual(plan(end, *leaves).order[-1], "lead")

    def test_invalid_participants_and_edges(self):
        first = job("alice")
        dag = plan(first)
        for kwargs in (dict(workers=()), dict(workers=("lead",)), dict(workers=("alice", "alice")),
                       dict(jobs=()), dict(jobs=(first, first)), dict(jobs=(job("outsider"),)),
                       dict(integrator="outsider"), dict(jobs=(job("alice", depends=("alice",)),)),
                       dict(jobs=(job("bob", depends=("missing",)),)), dict(snapshot_sha256="stale")):
            with self.assertRaises(ValueError):
                replace(dag, **kwargs)
        with self.assertRaises(ValueError):
            job("bob", depends=("alice", "alice"))
        with self.assertRaises(ValueError):
            job("bad id")
        with self.assertRaises(TypeError):
            dag.by_name["alice"] = job("lead")

    def test_unsafe_components_and_immutable_inputs(self):
        for component in ("", "..", ".", ".gIt", "git~1", ".git~2.txt", ".env.local", "a:b",
                          "COM¹.x", "lpt9", "PRN .txt", "aux", "NUL.txt", "name.", "tail ",
                          "a#b", "c?d", "%2F", "*", "file[1]", "file\x00", "x\u202ey", "\udfff",
                          ".ssh", "auth.json", "secrets.txt", ".claude", "AgEnTs.md", "a.pem",
                          "data.sqlite3", "a\\b", "C:", "//host", "a" * 1025):
            for path in (component, f"safe/{component}/name"):
                with self.assertRaises(ValueError, msg=repr(path)):
                    path_key(path)
        for writes in (("src", "SRC/name"), ("z", "Z"), "text", ["foo"], (9,)):
            with self.assertRaises(ValueError):
                job("lead", writes=writes)

    def test_scope_matrix_including_controller_and_same_owner(self):
        matches = ("app/STRASSE/é", "APP/straße/e\u0301", "App/Strasse", "app", "app/Straße/É/file")
        siblings = ("application", "app/strasse/else", "APP/STRASSE/és", "else/app")
        for left, right, owner in product(matches[:2], matches + siblings, ("lead", *MEMBERS)):
            first = job("alice", writes=(left,))
            second = Job("next", owner, FIRST, writes=(right,))
            if right in matches:
                with self.assertRaises(Overlap) as caught:
                    plan(first, second)
                self.assertEqual(caught.exception.conflict.kind, "write_overlap")
                bridge = job("bob", depends=("alice",))
                plan(first, bridge, replace(second, depends=("bob",)))
            else:
                plan(first, second)

    def test_comparison_does_not_expand_grant(self):
        task = job("alice", writes=("src",))
        check_changes(task, (Change("src/a", BASE, FIRST),))
        for path in ("SRC/a", "src2/a", "elsewhere"):
            with self.assertRaises(ValueError):
                check_changes(task, (Change(path, BASE, FIRST),))
        for before, after in ((None, None), (BASE, BASE), ("bad", FIRST), (FIRST, False)):
            with self.assertRaises(ValueError):
                Change("src", before, after)
        with self.assertRaises(ValueError):
            check_changes(task, (Change("src/a", BASE, FIRST), Change("src/A", BASE, SECOND)))


class IntegrationTests(unittest.TestCase):
    def setUp(self):
        self.first = job("alice", writes=("app",))
        self.second = job("bob", depends=("alice",), writes=("app/code",))
        self.plan = plan(self.second, self.first)
        self.edit = Change("app/code", BASE, FIRST)

    def test_chain_create_modify_delete_and_stale_matrix(self):
        values = (None, BASE, FIRST, SECOND)
        for a, b, c, d, live in product(values, repeat=5):
            if a == b or c == d:
                continue
            changes = deliveries(alice=(Change("app/code", a, b),), bob=(Change("app/code", c, d),))
            review = review_changes(self.plan, changes, {"app/code": live})
            self.assertEqual(review.ready, a == live and b == c)
            self.assertEqual({i.kind for i in review.conflicts},
                             ({"stale_base"} if a != live else set()) | ({"divergent_edit"} if b != c else set()))
            if review.ready:
                self.assertEqual(review.edits, () if live == d else (Change("app/code", live, d),))
            else:
                self.assertIsNone(review.edits)

    def test_overlap_alias_or_file_directory_requires_explicit_choice(self):
        for path in ("APP/code", "app/code/sub"):
            dag = plan(self.first, replace(self.second, writes=(path,)))
            data = deliveries(alice=(self.edit,), bob=(Change(path, None, SECOND),))
            current = {"app/code": BASE, path: None}
            review = review_changes(dag, data, current)
            self.assertEqual(review.conflicts[0].kind, "path_collision")
            both = Resolution("lead", review.review_sha256, "both", (self.edit, Change(path, None, SECOND)))
            with self.assertRaises(ValueError):
                review_changes(dag, data, current, both)
            keep = replace(both, changes=(self.edit,), keep_current=(path,))
            self.assertEqual(review_changes(dag, data, current, keep).edits, (self.edit,))

    def test_race_needs_bound_integrator_and_explicit_path_coverage(self):
        reader = job("bob", reads=("APP/CODE",))
        other = Change("app/other", BASE, SECOND)
        data = deliveries(alice=(self.edit, other), bob=())
        current = {"app/code": BASE, "app/other": BASE}
        dag = replace(plan(reader, self.first), integrator="alice")
        report = review_changes(dag, data, current)
        self.assertFalse(report.ready)
        self.assertEqual(report.conflicts[0].kind, "read_write_race")
        keep = Resolution("alice", report.review_sha256, "retain original", keep_current=("app/code",))
        self.assertEqual(review_changes(dag, data, current, keep).edits, (other,))
        merged = replace(keep, keep_current=(), changes=(Change("app/code", BASE, LIVE),))
        self.assertIn(merged.changes[0], review_changes(dag, data, current, merged).edits)
        for decision in (replace(keep, integrator="lead"), replace(keep, reason=" "),
                         replace(keep, review_sha256=BASE), replace(keep, keep_current=()),
                         replace(keep, keep_current=("app/code", "app/other")),
                         replace(keep, changes=(self.edit,)),
                         replace(merged, changes=(Change("app/code", FIRST, LIVE),))):
            with self.assertRaises(ValueError):
                review_changes(dag, data, current, decision)
        with self.assertRaises(ValueError):
            review_changes(dag, data | {"bob": (LIVE, ())}, current, keep)
        with self.assertRaises(ValueError):
            review_changes(dag, data, current | {"app/other": LIVE}, keep)
        ordered = plan(self.first, replace(reader, depends=("alice",)))
        self.assertTrue(review_changes(ordered, data, current).ready)
        with self.assertRaises(ValueError):
            review_changes(ordered, data, current, keep)

    def test_incomplete_or_unscoped_evidence(self):
        data = deliveries(alice=(self.edit,), bob=())
        for inputs, current in ((data, {}), (data, {"app/code": 0}), (deliveries(alice=()), {}),
                                (deliveries(alice=(), bob=(Change("other", None, BASE),)), {})):
            with self.assertRaises(ValueError):
                review_changes(self.plan, inputs, current)

    def test_untouched_live_alias_blocks_integration_even_on_create(self):
        create = Change("app/café", None, FIRST)
        data = deliveries(alice=(create,), bob=())
        for alias in ("App/cafe\u0301", "APP", "app/café/child"):
            with self.assertRaisesRegex(ValueError, "unapproved live path"):
                review_changes(self.plan, data, {create.path: None, alias: BASE})

    def test_common_reads_and_own_read_before_write_are_safe(self):
        dag = plan(replace(self.first, reads=("app", "shared")), job("bob", reads=("shared",)))
        data = deliveries(alice=(self.edit,), bob=())
        self.assertTrue(review_changes(dag, data, {"app/code": BASE}).ready)
