"""Inspect the same sealed team in each folder without deleting it."""
import os
import sys
import unittest

import test_task_cleanup


class PreviewTests(unittest.TestCase):
    def test_preview_and_unknown_paths(self):
        case = test_task_cleanup.TeamCleanup()
        self.addCleanup(case.doCleanups)
        case.setUp()
        case.integrated()
        case.reported()
        case.call("apply", *case.decision)
        task = case.controller.parent.parent
        preview = lambda: case.task_entry(apply=False)
        self.assertEqual(preview()["action"], "delete")
        with self.subTest("主控副本"):
            self.assertEqual(preview()["controller_changes"], [])
        (case.controller / "memo.txt").write_bytes(b"memo")
        (case.controller / "main.txt").write_bytes(b"edited after seal")
        with self.subTest("新增和手改"):
            entry = preview()
            self.assertEqual(entry["action"], "delete")
            self.assertEqual(entry["controller_changes"], ["main.txt", "memo.txt"])
        for i in range(20):
            (case.controller / f"extra-{i}").touch()
        with self.subTest("上限"):
            entry = preview()
            self.assertEqual(entry["controller_change_count"], 22)
            self.assertEqual(len(entry["controller_changes"]), 20)

        seen = set()
        roots = [task, case.manager.root / case.rid, case.manager.database.parent / "safe-apply" / case.rid,
                 case.manager.root / case.first]
        for root in roots:
            for folder in [root, *(p for p in root.rglob("*") if p.is_dir())]:
                rel = folder.relative_to(root)
                if root == task and len(rel.parts) > 1 and rel.parts[0] in ("work", "integration"):
                    continue  # Disposable workspaces intentionally allow new files.
                with self.subTest(folder=folder):
                    note = folder / "personal-note.txt"
                    note.touch(exist_ok=False)
                    try:
                        entry = preview()
                        self.assertEqual(entry["action"], "keep", entry)
                        self.assertIn(note.relative_to(root).as_posix(), entry["reason"].replace(os.sep, "/"))
                        self.assertTrue(note.exists())
                    finally:
                        note.unlink()
                seen.add(folder)
        print(f"已核對 {len(seen)} 個目錄", file=sys.stderr)
        self.assertGreaterEqual(len(seen), 43)
