"""Offline setup, check and lookup of the isolated test image."""
from contextlib import redirect_stderr, redirect_stdout
from hashlib import sha256
from io import StringIO
import json
import os
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import patch
from uuid import uuid4

from mah import isolated_runner as ir, isolation
from mah.cli import _command_hint, main, parser
from mah.ledger import LedgerError
from test_isolated_runner import Engine


SETUP = "mah isolation setup --confirm-download"


class Images:
    """Simulate a local image store and its containers."""

    def __init__(self):
        self.platform, self.pull_digest, self.pulls = b"linux", None, 0
        self.calls, self.names, self.images, self.containers, self.probed = [], {}, {}, {}, []
        self.faults, self.after, self.live = {}, {}, {}
        self.dead = False

    def count(self, step):
        return sum(args[0] == step for args in self.calls)

    def add(self, config):
        image = "sha256:" + sha256(uuid4().bytes).hexdigest()
        self.images[image] = config
        return image

    def __call__(self, argv, **kwargs):
        args = argv[5:]
        if self.dead:
            raise self.dead
        self.calls.append(args)
        for step in (args[0], " ".join(args[:2])):
            if isinstance(self.faults.get(step), Exception):
                raise self.faults[step]
            if self.faults.get(step):
                return subprocess.CompletedProcess(argv, 1, b"")
        code, raw = self.run(args, argv, kwargs)
        if args[0] in self.after:
            self.dead = self.after[args[0]]
            raise self.dead
        return subprocess.CompletedProcess(argv, code, raw)

    def run(self, args, argv, kwargs):
        step = args[0]
        if step == "version":
            return 0, self.platform + b"\n"
        if step == "pull":
            self.pulls += 1
            self.names[args[-1]] = self.add({"Env": ["PYTHON_VERSION=3"], "Cmd": ["python3"]})
            return 0, b""
        if step == "image":
            if args[1] == "ls":
                return 0, self.names.get(args[-1].removeprefix("reference="), "").encode() + b"\n"
            if args[1] == "rm":
                if args[-1] in self.images:
                    del self.images[args[-1]]
                    self.names = {tag: value for tag, value in self.names.items() if value != args[-1]}
                    return 0, b""
                image = self.names.pop(args[-1], None)
                if image and image not in self.names.values():
                    del self.images[image]
                return (0, b"") if image else (1, b"")
            image = self.names.get(args[-1], args[-1])
            if image not in self.images:
                return 1, b"[]\n"
            return 0, json.dumps([dict(Id=image, Os="linux", Config=self.images[image],
                                       RepoTags=[name for name, value in self.names.items() if value == image],
                                       RepoDigests=["python@" + (self.pull_digest or isolation.SOURCE_DIGEST)])]).encode()
        if step == "export":
            Path(args[2]).write_bytes(b"synthetic archive")
            return 0, b""
        if step == "import":
            Path(args[1]).read_bytes()
            self.names[args[2]] = self.add({})
            return 0, self.names[args[2]].encode() + b"\n"
        if step == "create":
            engine = Engine()
            engine.live |= self.live
            image = args[args.index("/usr/local/bin/python3") + 1] if "--entrypoint" in args else None
            engine.inspect |= dict(Id=sha256(args[args.index("--name") + 1].encode()).hexdigest(), Image=image)
            if image:
                engine(argv, **kwargs)
            self.containers[args[args.index("--name") + 1]] = engine
            return 0, engine.inspect["Id"].encode()
        if step == "ps":
            name = args[args.index("--filter") + 1].removeprefix("name=")
            return 0, b"x" if name in self.containers else b""
        name = args[1] if step == "exec" else args[-1]
        name = next((key for key, engine in self.containers.items() if engine and engine.inspect["Id"] == name), name)
        if name not in self.containers:
            return 1, b""
        if step == "rm":
            del self.containers[name]
            return 0, b""
        if step == "start":
            self.probed.append(args[-1])
        done = self.containers[name](argv, **kwargs)
        return done.returncode, done.stdout


class IsolationTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory(prefix="mah 隔離 "))).resolve()
        self.state = self.root / "本機 狀態"
        self.folder = self.state / "isolation"
        self.config = self.root / "harness.local.toml"
        self.config.write_text('[paths]\nstate_dir = "本機 狀態"\n', encoding="utf-8")
        self.manager = SimpleNamespace(database=self.state / "ledger.sqlite3")
        self.engine = Images()
        self.call = self.enterContext(patch("subprocess.run", side_effect=self.engine))
        self.enterContext(patch("subprocess.Popen", side_effect=AssertionError("unexpected host process")))

    def cli(self, *args):
        out, err = StringIO(), StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            code = main(["--config", str(self.config), "isolation", *args])
        # Every suggested command must keep the caller's settings file.
        prefix = _command_hint("mah isolation ", self.config)
        texts = [stream.getvalue() for stream in (out, err)]
        for text in texts:
            self.assertNotIn("mah isolation", text.replace(prefix, ""))
        return code, *(text.replace(prefix, "mah isolation ") for text in texts)

    def fails(self, reason, action, code=14):
        with self.assertRaises(LedgerError) as caught:
            action()
        self.assertIn(f"（{reason}）", str(caught.exception))
        self.assertIn("不會改成在這台電腦上直接執行測試", str(caught.exception))
        self.assertEqual(caught.exception.code, code)
        return str(caught.exception)

    def ready(self):
        return isolation.ready_image(self.manager)

    def check(self):
        return isolation.check(self.state)

    def setup_image(self):
        return isolation.setup(self.state)

    def record(self):
        return json.loads((self.folder / "image.json").read_bytes())

    def test_setup_rejects_abbreviations_without_side_effects(self):
        for option in ("--c", "--confirm", "--confirm-downloa"):
            with self.subTest(option=option), self.assertRaises(SystemExit) as caught:
                self.cli("setup", option)
            self.assertEqual(caught.exception.code, 2)
            self.call.assert_not_called()
            self.assertFalse(self.state.exists())

    def test_exact_confirmation_options_on_other_commands(self):
        cli = parser()
        for command, option in (
            ("cleanup --apply", "--apply"),
            ("grant approve card --sha abc --via manual_cli", "--sha"),
            ("grant approve-window card --sha abc", "--sha"),
            ("joint integrate --task-id t --confirm-controller-sha256 abc", "--confirm-controller-sha256"),
            ("team integrate --task-id t --controller-id me --confirm-controller-sha256 abc",
             "--confirm-controller-sha256"),
            ("team apply --task-id t --controller-id me --reason ok --decision-ref ref --report-sha256 abc",
             "--report-sha256"),
            ("joint apply --task-id t --reason ok --decision-ref ref --report-sha256 abc", "--decision-ref"),
            ("delivery override id --decision-file file", "--decision-file"),
        ):
            with self.subTest(command=command), redirect_stderr(StringIO()):
                cli.parse_args(command.split())
                with self.assertRaises((LedgerError, SystemExit)):
                    cli.parse_args(command.replace(option, option[:-1]).split())
        self.call.assert_not_called()

    def test_plan_only_lists_the_download(self):
        code, out, err = self.cli("setup")
        self.assertEqual((code, err), (0, ""))
        for text in (isolation.SOURCE, "Docker Hub", "43 MB", SETUP):
            self.assertIn(text, out)
        self.assertNotIn("準備過的紀錄", out)
        self.assertIn("沒有指定的官方映像檔", out)
        self.assertEqual([a[:2] for a in self.engine.calls], [["version", "--format"], ["image", "inspect"], ["image", "ls"]])
        self.assertFalse(self.state.exists())
        self.setup_image()
        self.engine.calls.clear()
        out = self.cli("setup")[1]
        self.assertIn("準備過的紀錄", out)
        self.assertIn("已經在這台電腦上，不會重複下載", out)
        self.assertEqual([a[:2] for a in self.engine.calls], [["version", "--format"], ["image", "inspect"]])

    def test_preview_unavailable(self):
        for fault in ("version", "image"):
            self.engine.faults = {fault: 1}
            code, out, err = self.cli("setup")
            self.assertEqual((code, err), (0, ""))
            self.assertIn("無法確認", out)
            self.assertIn(SETUP, out)
            self.assertFalse(self.state.exists())

    def test_remove_preview_and_rebuild(self):
        record, _, _ = self.setup_image()
        source = self.engine.names[isolation.SOURCE]
        self.call.reset_mock()
        self.assertIn(record["image_id"], self.cli("remove")[1])
        with self.assertRaises(SystemExit):
            self.cli("remove", "--confirm")
        self.call.assert_not_called()
        self.assertEqual(record, self.record())
        self.assertEqual(self.cli("remove", "--confirm-remove")[0], 0)
        self.assertNotIn(record["image_id"], self.engine.images)
        self.assertEqual(self.engine.names, {isolation.SOURCE: source})
        self.assertIn(SETUP, self.fails("not_prepared", self.ready))
        self.assertEqual(self.setup_image()[1:], (False, True))

    def test_remove_only_this_state_and_resume_last_unlink(self):
        other, _, _ = isolation.setup(self.root / "other")
        record, _, _ = self.setup_image()
        unlink = Path.unlink

        def interrupt(path, **kwargs):
            if path == self.folder / "removing.json":
                raise KeyboardInterrupt
            return unlink(path, **kwargs)

        with patch.object(Path, "unlink", interrupt), self.assertRaises(KeyboardInterrupt):
            isolation.remove(self.state, confirm=True)
        self.assertTrue((self.folder / "removing.json").exists())
        isolation.remove(self.state, confirm=True)
        self.assertFalse((self.folder / "removing.json").exists())
        self.assertEqual(self.engine.names[other["tag"]], other["image_id"])
        self.assertEqual([a for a in self.engine.calls if a[:2] == ["image", "rm"]],
                         [["image", "rm", "--no-prune", record["image_id"]]])

    def test_remove_conflicts(self):
        record, _, _ = self.setup_image()
        image, tag = record["image_id"], record["tag"]
        self.engine.containers["ancestor=" + image] = True
        self.assertIn("仍有容器", self.cli("remove", "--confirm-remove")[2])
        self.engine.containers.clear()
        self.engine.names["another"] = image
        self.assertIn("標籤", self.cli("remove", "--confirm-remove")[2])
        self.engine.names[tag] = self.engine.add({})
        self.assertIn("標籤", self.cli("remove", "--confirm-remove")[2])
        self.assertEqual(self.record(), record)
        self.assertFalse(any(a[:2] == ["image", "rm"] for a in self.engine.calls))

    def test_remove_retries_before_and_after_docker(self):
        record, _, _ = self.setup_image()
        self.engine.faults = {"image rm": 1}
        self.assertIn("無法確認移除", self.cli("remove", "--confirm-remove")[2])
        self.assertEqual(self.record(), record)
        self.engine.faults.clear()
        unlink = Path.unlink

        def interrupt(path, **kwargs):
            if path == self.folder / "image.json":
                raise KeyboardInterrupt
            return unlink(path, **kwargs)

        with patch.object(Path, "unlink", interrupt), self.assertRaises(KeyboardInterrupt):
            isolation.remove(self.state, confirm=True)
        self.assertNotIn(record["image_id"], self.engine.images)
        self.assertEqual(self.record(), record)
        self.assertIn("已移除", self.cli("remove", "--confirm-remove")[1])
        self.assertFalse((self.folder / "removing.json").exists())
        self.assertIn("沒有已準備", self.cli("remove", "--confirm-remove")[1])

    def test_setup_records_the_image_and_repeats_without_work(self):
        code, out, err = self.cli("setup", "--confirm-download")
        self.assertEqual((code, err), (0, ""))
        record = self.record()
        self.assertEqual(record.keys(), {"image_id", "tag", "source", "source_digest", "created_at"})
        self.assertIn(record["image_id"], out)
        self.assertEqual(self.engine.names.keys(), {isolation.SOURCE, record["tag"]})
        self.assertEqual(self.engine.pulls, 1)
        self.assertEqual(self.engine.containers, {})
        self.assertFalse((self.folder / "pending.json").exists())
        self.assertFalse((self.folder / "work").exists())
        # The container used for the export never runs and has no network.
        create = next(args for args in self.engine.calls if args[0] == "create")
        self.assertEqual(create, ["create", "--name", create[2], "--pull=never", "--network=none", isolation.SOURCE])
        self.assertEqual([args[1] for args in self.engine.calls if args[0] == "start"], [self.engine.probed[-1]])
        self.engine.calls.clear()
        code, out, _ = self.cli("setup", "--confirm-download")
        self.assertEqual(code, 0)
        self.assertIn("沒有下載或建立任何東西", out)
        self.assertEqual(self.record(), record)
        self.assertEqual({args[0] for args in self.engine.calls}, {"version", "image"})

    def test_check_reports_every_condition_and_removes_only_its_container(self):
        self.setup_image()
        self.engine.containers["other"] = {}
        code, out, _ = self.cli("check")
        self.assertEqual(code, 0)
        for text in ("可以使用", "沒有網路", "唯讀", "256 MB", "64 個程序", "90 秒"):
            self.assertIn(text, out)
        self.assertEqual(self.engine.containers.keys(), {"other"})
        self.assertFalse((self.folder / "pending.json").exists())

    def test_ready_image_is_read_only_and_quick(self):
        self.fails("not_prepared", self.ready)
        self.assertEqual([args[:2] for args in self.engine.calls], [["version", "--format"]])
        self.assertFalse(self.state.exists())
        record, _, _ = self.setup_image()
        self.engine.calls.clear()
        before = sorted(self.folder.iterdir())
        self.assertEqual(self.ready(), record["image_id"])
        self.assertEqual([args[:2] for args in self.engine.calls],
                         [["version", "--format"], ["image", "ls"], ["image", "inspect"]])
        self.assertEqual(sorted(self.folder.iterdir()), before)

    def test_unavailable_docker_is_explained_and_never_replaced(self):
        code, _, err = self.cli("check")
        self.assertEqual(code, 14)
        self.assertIn(SETUP, err)
        self.setup_image()
        for fault, reason, hint in ((1, "backend_unavailable", "打開 Docker Desktop"),
                                    (FileNotFoundError(), "backend_missing", "安裝 Docker Desktop"),
                                    (subprocess.TimeoutExpired("docker", 10), "backend_timeout", "稍後再試")):
            self.engine.faults = {"version": fault}
            for action in (self.check, self.ready, self.setup_image):
                self.engine.calls.clear()
                self.assertIn(hint, self.fails(reason, action))
                self.assertEqual([args[0] for args in self.engine.calls], ["version"])
        self.engine.faults = {}
        self.engine.platform = b"windows"
        self.assertIn("Linux 容器", self.fails("backend_platform", self.check))
        self.engine.platform = b"linux"
        # A daemon failure must not be reported as a missing image.
        self.engine.faults = {"image ls": 1}
        for action in (self.check, self.ready, self.setup_image):
            self.assertIn("沒有完成", self.fails("image_failed", action, 30))
        self.assertEqual(self.engine.pulls, 1)

    def test_missing_or_replaced_image_is_rebuilt_without_a_download(self):
        record, downloaded, built = self.setup_image()
        self.assertEqual((downloaded, built), (True, True))
        del self.engine.names[record["tag"]]
        for action in (self.check, self.ready):
            self.assertIn(SETUP, self.fails("image_missing", action))
        second, downloaded, built = self.setup_image()
        self.assertEqual((downloaded, built), (False, True))
        foreign = self.engine.add({"Env": None})
        self.engine.names[second["tag"]] = foreign
        for action in (self.check, self.ready):
            self.assertIn(SETUP, self.fails("image_changed", action, 30))
        third, _, _ = self.setup_image()
        self.assertEqual(self.ready(), third["image_id"])
        # Preserve both the new owner and any images whose tags no longer match.
        self.assertEqual(self.engine.names[second["tag"]], foreign)
        self.assertEqual(self.engine.images.keys(),
                         {foreign, record["image_id"], second["image_id"], third["image_id"],
                          self.engine.names[isolation.SOURCE]})
        self.assertFalse(any(args[:2] == ["image", "rm"] for args in self.engine.calls))
        # A recorded image that somebody renamed is left alone.
        self.engine.names["kept:1"] = self.engine.names.pop(third["tag"])
        self.setup_image()
        self.assertIn(third["image_id"], self.engine.images)
        self.assertEqual(self.engine.pulls, 1)

    def test_any_image_setting_is_refused(self):
        record, _, _ = self.setup_image()
        for config in ({"Env": ["A=B"]}, {"Volumes": {"/data": {}}}, {"Cmd": ["sh"]}, {"Labels": {"a": "b"}},
                       {"OnBuild": ["RUN x"]}, {"Healthcheck": {"Test": ["CMD", "x"]}}, {"User": "0"}):
            self.engine.images[record["image_id"]] = config
            for action in (self.check, self.ready):
                self.fails("image_not_clean", action, 30)
        # Older engines spell out the empty defaults.
        self.engine.images[record["image_id"]] = {"Env": None, "Cmd": None, "Labels": {}, "User": "", "Tty": False}
        self.check()

    def test_newer_source_replaces_only_the_recorded_image(self):
        first, _, _ = self.setup_image()
        digest = "sha256:" + "9" * 64
        with patch.multiple(isolation, SOURCE_DIGEST=digest, SOURCE="docker.io/library/python:3.13-slim@" + digest):
            self.fails("source_outdated", self.ready)
            second, downloaded, _ = self.setup_image()
            self.assertTrue(downloaded)
            self.assertEqual(self.ready(), second["image_id"])
        self.assertNotIn(first["tag"], self.engine.names)
        self.assertEqual(len(self.engine.names), 3)

    def test_damaged_record_is_explained_and_replaced(self):
        good, _, _ = self.setup_image()
        path = self.folder / "image.json"
        for raw in (b"", b"[]", b"{}", b'{"image_id":1}', json.dumps(good | {"tag": "python:latest"}).encode(),
                    json.dumps(good | {"image_id": "latest"}).encode(), json.dumps(good | {"extra": "x"}).encode()):
            path.write_bytes(raw)
            self.engine.calls.clear()
            for action in (self.check, self.ready):
                self.fails("record_invalid", action, 30)
            self.assertEqual(self.engine.calls, [])
        self.setup_image()
        self.ready()

    def test_failed_steps_leave_nothing_behind(self):
        for step, reason, code in (("pull", "pull_failed", 14), ("create", "create_failed", 30),
                                   ("export", "export_failed", 14), ("import", "import_failed", 14),
                                   ("exec", "probe_failed", 30)):
            with self.subTest(step=step):
                self.engine.faults = {step: 1}
                self.fails(reason, self.setup_image, code)
                self.assertEqual(self.engine.containers, {})
                self.assertLessEqual(self.engine.names.keys(), {isolation.SOURCE})
                self.assertEqual([p.name for p in self.folder.iterdir()], [".lock"])
        self.engine.faults = {}
        self.engine.live["interfaces"] = ["eth0", "lo"]
        self.assertIn("隔離條件和要求不符", self.fails("runtime_mismatch", self.setup_image, 30))
        self.fails("not_prepared", self.ready)

    def test_pull_with_another_digest_is_refused(self):
        self.engine.pull_digest = "sha256:" + "8" * 64
        self.fails("source_mismatch", self.setup_image, 30)
        self.assertEqual(self.engine.count("create"), 0)

    def test_interruption_is_finished_by_the_next_command(self):
        class Killed(BaseException):
            pass

        for step in ("create", "export", "import", "start", "exec"):
            with self.subTest(step=step):
                # A killed process cannot clean up, so every later call fails.
                self.engine.after = {step: Killed()}
                with self.assertRaises(Killed):
                    self.setup_image()
                self.assertTrue((self.folder / "pending.json").exists())
                self.engine.after, self.engine.dead = {}, False
                self.engine.containers["other"] = {}
                record, _, _ = self.setup_image()
                self.assertEqual(self.engine.containers.keys(), {"other"})
                expected = {isolation.SOURCE, record["tag"]}
                if step == "import":
                    # The response was lost before an ID could be recorded.
                    retained, = self.folder.glob("retained-*.json")
                    old = json.loads(retained.read_bytes())
                    self.assertIsNone(old["image_id"])
                    self.assertEqual(self.engine.names.keys(), expected | {old["tag"]})
                    del self.engine.names[old["tag"]]
                self.assertEqual(self.engine.names.keys(), expected)
                (self.folder / "image.json").unlink()
                del self.engine.names[record["tag"]]
        self.setup_image()
        self.engine.after = {"start": Killed()}
        with self.assertRaises(Killed):
            self.check()
        self.engine.after, self.engine.dead = {}, False
        self.assertEqual(len(self.engine.containers), 2)
        self.check()
        self.assertEqual(self.engine.containers.keys(), {"other"})

    def test_import_identity_must_match_before_and_after_probe(self):
        real = self.engine.run
        for step in ("import", "start"):
            with self.subTest(step=step), redirect_stderr(StringIO()) as warning:
                def switch(args, argv, kwargs):
                    code, raw = real(args, argv, kwargs)
                    if args[0] == step:
                        tag = next(name for name in self.engine.names if name.startswith("mah-isolation:"))
                        self.engine.names[tag] = self.engine.add({})
                    return code, raw

                self.engine.calls.clear()
                with patch.object(self.engine, "run", switch):
                    self.fails("image_changed", self.setup_image, 30)
                self.assertIn("指向別的映像檔", warning.getvalue())
                self.assertFalse((self.folder / "image.json").exists())
                self.assertFalse(any(args[:2] == ["image", "rm"] for args in self.engine.calls))
                self.assertEqual(self.engine.count("start"), int(step == "start"))
                tag = next(name for name in self.engine.names if name.startswith("mah-isolation:"))
                self.assertIn(self.engine.names.pop(tag), self.engine.images)

    def test_invalid_import_response_never_adopts_a_tag(self):
        real = self.engine.run

        def invalid(args, argv, kwargs):
            code, raw = real(args, argv, kwargs)
            return code, b"not-an-id" if args[0] == "import" else raw

        with patch.object(self.engine, "run", invalid), redirect_stderr(StringIO()) as warning:
            self.fails("import_failed", self.setup_image)
        self.assertIn("沒有匯入時的識別碼", warning.getvalue())
        self.assertFalse((self.folder / "image.json").exists())
        self.assertEqual(self.engine.count("start"), 0)
        self.assertFalse(any(args[:2] == ["image", "rm"] for args in self.engine.calls))

    def test_interrupted_import_cannot_remove_a_new_owner(self):
        for step in ("import", "start"):
            with self.subTest(step=step):
                self.engine.after = {step: KeyboardInterrupt()}
                with self.assertRaises(KeyboardInterrupt):
                    self.setup_image()
                pending = json.loads((self.folder / "pending.json").read_bytes())
                tag = pending["tag"]
                if step == "start":
                    self.assertEqual(pending["image_id"], self.engine.names[tag])
                else:
                    self.assertNotIn("image_id", pending)
                foreign = self.engine.add({})
                self.engine.names[tag] = foreign
                self.engine.after, self.engine.dead = {}, False
                self.engine.calls.clear()
                with redirect_stderr(StringIO()) as warning:
                    record, _, _ = self.setup_image()
                self.assertIn("已保留", warning.getvalue())
                self.assertEqual(self.engine.names[tag], foreign)
                self.assertIn(foreign, self.engine.images)
                self.assertFalse(any(args[:2] == ["image", "rm"] for args in self.engine.calls))
                self.assertNotEqual(record["image_id"], foreign)
                self.assertEqual(self.ready(), record["image_id"])
                (self.folder / "image.json").unlink()

    def test_partial_pending_identity_keeps_evidence_and_allows_check(self):
        record, _, _ = self.setup_image()
        for tag, image in ((record["tag"], "sha256:" + "8" * 64),
                           ("mah-isolation:" + uuid4().hex, record["image_id"])):
            isolation._remember(self.folder, tag=tag, image_id=image)
            with redirect_stderr(StringIO()) as warning:
                self.check()
            self.assertIn("只有", warning.getvalue())
            path = self.folder / ("retained-" + tag.split(":")[1] + ".json")
            kept = json.loads(path.read_bytes())
            self.assertEqual((kept["tag"], kept["image_id"]), (tag, image))
            self.assertIn(kept["reason"], warning.getvalue())
            self.check()
            self.assertEqual(self.ready(), record["image_id"])
        self.assertFalse(any(args[:2] == ["image", "rm"] for args in self.engine.calls))

    def test_missing_image_inspection_preserves_pending_identity(self):
        self.setup_image()
        image = "sha256:" + "8" * 64
        tag = "mah-isolation:" + uuid4().hex
        self.engine.names[tag] = image
        isolation._remember(self.folder, tag=tag, image_id=image)
        with redirect_stderr(StringIO()) as warning:
            self.check()
        self.assertIn("查不到映像檔詳細資料", warning.getvalue())
        self.assertEqual(self.engine.names[tag], image)
        self.assertFalse(any(args[:2] == ["image", "rm"] for args in self.engine.calls))
        retained, = self.folder.glob("retained-*.json")
        self.assertEqual(json.loads(retained.read_bytes())["image_id"], image)

    def test_cleanup_requires_exclusive_identity_and_removes_by_id(self):
        self.setup_image()
        for case in ("missing", "shared", "owned"):
            with self.subTest(case=case):
                image = self.engine.add({})
                tag = "mah-isolation:" + uuid4().hex
                if case != "missing":
                    self.engine.names[tag] = image
                if case == "shared":
                    self.engine.names["other:1"] = image
                isolation._remember(self.folder, tag=tag, image_id=image)
                self.engine.calls.clear()
                with redirect_stderr(StringIO()) as warning:
                    self.check()
                removals = [args for args in self.engine.calls if args[:2] == ["image", "rm"]]
                if case == "owned":
                    self.assertEqual(removals, [["image", "rm", image]])
                    self.assertNotIn(image, self.engine.images)
                else:
                    self.assertIn("已保留", warning.getvalue())
                    self.assertEqual(removals, [])
                    self.assertIn(image, self.engine.images)

    def test_interruption_after_recording_keeps_the_image(self):
        record, _, _ = self.setup_image()
        isolation._remember(self.folder, container="mah-test-" + uuid4().hex, tag=record["tag"])
        self.check()
        self.assertEqual(self.ready(), record["image_id"])

    def test_unexpected_pending_names_are_never_removed(self):
        self.setup_image()
        self.engine.containers["other"] = {}
        for pending in ({"container": "other"}, {"tag": "python:latest"}, {"tag": isolation.SOURCE}, {"image": "x"},
                        {"image_id": "sha256:" + "a" * 64}, {"tag": self.record()["tag"], "image_id": "x"}, []):
            (self.folder / "pending.json").write_text(json.dumps(pending))
            self.engine.calls.clear()
            self.fails("cleanup_unconfirmed", self.check, 30)
            self.assertEqual([args[0] for args in self.engine.calls], ["version"])

    def test_unconfirmed_removal_is_retried(self):
        self.setup_image()
        self.engine.faults = {"rm": subprocess.TimeoutExpired("docker", 10)}
        self.fails("cleanup_unconfirmed", self.check, 30)
        self.assertEqual(len(self.engine.containers), 1)
        self.engine.faults = {}
        self.check()
        self.assertEqual(self.engine.containers, {})

    def test_only_one_command_at_a_time(self):
        self.setup_image()
        with isolation._exclusive(self.state):
            self.fails("busy", self.check)
            self.fails("busy", self.setup_image)
        self.check()

    def test_every_mount_problem_has_an_action(self):
        self.setup_image()
        with patch.object(ir, "_create", side_effect=ir._Blocked("unsafe_mount_path")):
            self.assertIn("state_dir", self.fails("unsafe_mount_path", self.check))

    @unittest.skipIf(os.name == "nt", "POSIX symlink")
    def test_linked_state_is_refused(self):
        self.setup_image()
        self.folder.rename(self.root / "elsewhere")
        self.folder.symlink_to(self.root / "elsewhere", target_is_directory=True)
        for action in (self.check, self.ready, self.setup_image):
            self.fails("storage", action)


if __name__ == "__main__":
    unittest.main()
