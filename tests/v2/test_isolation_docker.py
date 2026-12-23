"""Real Docker acceptance for isolated tests. Off unless MAH_REAL_DOCKER=1.

Needs a running local Linux engine. The first run may download the official
image named by mah/isolation.py. Every container and the temporary local image
are removed by the exact name created here. Test code uses synthetic data and
only tries a reserved address and example.com.
"""
import json
import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
from time import monotonic, sleep
import tracemalloc
from types import SimpleNamespace
import unittest
from unittest.mock import patch
from uuid import uuid4

from mah import delegate_workspace as dw, isolated_runner as ir, isolation
from mah.ledger import LedgerError


REPO = Path(__file__).resolve().parents[2]
MARKER = "synthetic-host-marker"
HEADER = "import os, socket, subprocess, sys, time, unittest\nclass T(unittest.TestCase):\n"
# Run in a separate process so that it can be killed like a real controller.
CHILD = """
import json, os, sys
from pathlib import Path
from mah import delegate_workspace as dw, isolated_runner as ir
binding, image, names, stage = json.loads(sys.argv[1])
for key in ("repo", "worktree_root", "runs_root"):
    binding[key] = Path(binding[key])
if stage == "created":
    call = ir._Docker.call
    def stop_after_create(self, args, **kwargs):
        result = call(self, args, **kwargs)
        if args[0] == "create":
            os._exit(9)
        return result
    ir._Docker.call = stop_after_create
ir.IsolatedRunner(dw.SnapshotBinding(**binding), acceptance_plan={"independent": "e" * 64},
                  acceptance_paths=["checks/spec.py"], inputs=["src.py"],
                  tests=[ir.DevelopmentTest("unit", "tests/test_dev.py")], image_id=image,
                  ).run("unit", before_create=lambda name: Path(names).write_text(name))
"""


@unittest.skipUnless(os.environ.get("MAH_REAL_DOCKER") == "1", "set MAH_REAL_DOCKER=1 to use the local Docker engine")
class RealDockerTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.enterClassContext(patch.dict(os.environ))
        for key in [key for key in os.environ if key.upper().startswith("GIT_CONFIG")]:
            del os.environ[key]
        cls.root = Path(cls.enterClassContext(TemporaryDirectory(prefix="mah 隔離 測試 ", dir=REPO.parent))).resolve()
        cls.state = cls.root / "本機 狀態"
        client = cls.root / "client"
        client.mkdir()
        cls.docker = ir._Docker(client, (cls.root / "none",))
        cls.record, _, _ = isolation.setup(cls.state)
        cls.addClassCleanup(cls._remove_image)
        cls.image = cls.record["image_id"]
        # An unrelated container that must survive every scenario.
        cls.control = "mah-test-" + uuid4().hex
        cls.addClassCleanup(cls.docker.remove, cls.control)
        cls.docker.call(["run", "--detach", "--name", cls.control, "--pull=never", "--network=none",
                         "--entrypoint", ir._PYTHON, cls.image, "-c", "import time; time.sleep(3600)"], timeout=60)
        cls.control_state = cls._container(cls.control)

    @classmethod
    def _remove_image(cls):
        tag = json.loads((cls.state / "isolation/image.json").read_bytes())["tag"]
        if isolation._tagged(cls.docker, tag):
            cls.docker.call(["image", "rm", tag], timeout=60)

    @classmethod
    def _container(cls, name):
        item, = json.loads(cls.docker.call(["inspect", "--type=container", name]))
        return {key: item[key] for key in ("Id", "State", "RestartCount")}

    def tearDown(self):
        self.assertEqual(self._container(self.control), self.control_state)
        self.assertTrue(self.control_state["State"]["Running"])

    def listed(self, name):
        return self.docker.call(["ps", "--all", "--quiet", "--filter", "name=" + name]) != b""

    def processes(self, container):
        """Count processes from the VM side, even after the container is removed."""
        path = f"/sys/fs/cgroup/docker/{container}"
        script = f'if [ -d {path} ]; then wc -l < {path}/cgroup.procs; else echo gone; fi'
        command = ["wsl.exe", "-e", "sh", "-c", script] if os.name == "nt" else ["sh", "-c", script]
        return subprocess.run(command, capture_output=True, text=True, timeout=20, check=True).stdout.strip()

    def snapshot(self, body):
        home = Path(self.enterContext(TemporaryDirectory(prefix="專案 ", dir=self.root))).resolve()
        repo = home / "原始 專案"
        files = {"src.py": "VALUE = 42\n", "tests/test_dev.py": body, "checks/spec.py": "# " + MARKER + "\n",
                 "other.txt": MARKER + "\n"}
        for name, text in files.items():
            (repo / name).parent.mkdir(parents=True, exist_ok=True)
            (repo / name).write_text(text, encoding="utf-8", newline="\n")
        for args in (["init", "-q"], ["add", "."],
                     ["-c", "user.name=t", "-c", "user.email=t@example.invalid", "commit", "-qm", "base"]):
            subprocess.run(["git", "-c", "core.autocrlf=false", *args], cwd=repo, check=True, capture_output=True)
        return dw.prepare_snapshot(repo, "run-" + uuid4().hex, sorted(files), [{"path": "src.py", "action": "modify"}],
                                   worktree_root=home / "worker", runs_root=home / "control runs")

    def runner(self, snapshot, image=None):
        return ir.IsolatedRunner(snapshot, acceptance_plan={"independent": "e" * 64},
                                 acceptance_paths=["checks/spec.py"], inputs=["src.py"],
                                 tests=[ir.DevelopmentTest("unit", "tests/test_dev.py")], image_id=image or self.image)

    def attempt(self, code, *, raw=False):
        body = code if raw else HEADER + "".join("    " + line + "\n" for line in code.strip().splitlines())
        report = self.runner(self.snapshot(body)).run("unit")
        self.assertEqual(report["cleanup"], "removed", report)
        self.assertFalse(self.listed(report["container_name"]))
        return report

    def passes(self, code):
        report = self.attempt(code)
        self.assertEqual((report["status"], report["mode"]), ("passed", ir.ISOLATED), report)
        return report

    def unavailable(self, reason, action=isolation.check):
        with self.assertRaises(LedgerError) as caught:
            action(self.state)
        self.assertIn(f"（{reason}）", str(caught.exception))
        with self.assertRaises(LedgerError) as caught:
            isolation.ready_image(SimpleNamespace(database=self.state / "ledger.sqlite3"))
        self.assertIn(f"（{reason}）", str(caught.exception))

    def test_pass_fail_missing_and_skipped(self):
        report = self.passes("def test_ok(self):\n    import src\n    self.assertEqual(src.VALUE, 42)")
        self.assertIn("Ran 1 test", report["output_tail"])
        report = self.attempt("def test_bad(self):\n    print('context line')\n    self.assertEqual(1, 2)")
        self.assertEqual((report["status"], report["exit_code"], report["mode"]), ("failed", 10, ir.ISOLATED))
        self.assertIn("context line", report["output_tail"])
        self.assertIn("AssertionError: 1 != 2", report["output_tail"])
        report = self.attempt("raise ImportError('synthetic import problem')\n", raw=True)
        self.assertEqual(report["status"], "failed")
        self.assertIn("synthetic import problem", report["output_tail"])
        report = self.attempt("VALUE = 1\n", raw=True)
        self.assertEqual((report["status"], report["exit_code"]), ("not_run", 12))
        self.assertIn("沒有找到", report["reason"])
        report = self.attempt("@unittest.skip('later')\ndef test_later(self): pass")
        self.assertEqual((report["status"], report["exit_code"]), ("not_run", 13))
        self.assertIn("全數略過", report["reason"])

    def test_no_network_or_dns(self):
        self.passes("""
def test_network(self):
    for address in (("192.0.2.1", 80), ("192.0.2.1", 53)):
        with self.assertRaises(OSError):
            socket.create_connection(address, timeout=3)
    with self.assertRaises(OSError):
        socket.socket(socket.AF_INET, socket.SOCK_DGRAM).sendto(b"x", ("192.0.2.1", 53))
    for name in ("example.com", "host.docker.internal"):
        with self.assertRaises(OSError):
            socket.getaddrinfo(name, 80)
    self.assertEqual([name for _, name in socket.if_nameindex()], ["lo"])
""")

    def test_host_project_and_docker_are_invisible(self):
        self.passes(f"""
def test_files(self):
    found = sorted(os.path.relpath(os.path.join(d, f), "/work") for d, _, fs in os.walk("/work") for f in fs)
    self.assertEqual(found, ["src.py", "tests/test_dev.py"])
    for path in ("/work/../other.txt", "/work/checks/spec.py", "/mnt/c", "/host", "/run/desktop", "/mnt/host",
                 "/C:/Users", "/var/run/docker.sock", "/run/docker.sock", "/run/guest-services"):
        self.assertFalse(os.path.lexists(path), path)
    sockets, marked = [], []
    for folder, names, files in os.walk("/"):
        names[:] = [n for n in names if os.path.join(folder, n) not in ("/proc", "/sys")]
        for name in files:
            path = os.path.join(folder, name)
            if os.path.exists(path) and not os.path.isfile(path) and not os.path.isdir(path) and not folder.startswith("/dev"):
                sockets.append(path)
            try:
                if os.path.isfile(path) and path != "/work/tests/test_dev.py":
                    with open(path, "rb") as f:
                        if {MARKER.encode()!r} in f.read():
                            marked.append(path)
            except OSError:
                pass
    self.assertEqual((sockets, marked), ([], []))
    self.assertEqual(sorted(os.environ), ["HOME", "HOSTNAME", "LANG", "PATH"])
    # Other processes on the machine are not visible either.
    self.assertLess(len([p for p in os.listdir("/proc") if p.isdigit()]), 5)
""")

    def test_no_writes_or_root(self):
        self.passes("""
def test_writes(self):
    for path in ("/work/new", "/work/src.py", "/new", "/etc/new", "/usr/local/bin/python3", "/root/new",
                 "/dev/new", "/sys/fs/cgroup/pids.max", "/proc/sys/kernel/core_pattern", "/etc/hosts"):
        with self.assertRaises(OSError, msg=path):
            open(path, "a").close()
    with self.assertRaises(OSError):
        os.chmod("/work/src.py", 0o777)
    with self.assertRaises(OSError):
        os.remove("/work/src.py")
def test_root(self):
    import ctypes
    libc = ctypes.CDLL(None, use_errno=True)
    for change in (lambda: os.setuid(0), lambda: os.setgid(0), lambda: os.setgroups([0]), lambda: os.seteuid(0)):
        with self.assertRaises(OSError):
            change()
    for flags in (0x10000000, 0x00020000, 0x40000000):  # user, mount and network namespaces
        self.assertEqual(libc.unshare(flags), -1)
    self.assertEqual(libc.mount(b"none", b"/work", None, 32 | 4096, None), -1)
    self.assertEqual(libc.umount2(b"/work", 0), -1)
    done = subprocess.run(["/bin/su", "-c", "id -u"], stdin=subprocess.DEVNULL, capture_output=True, text=True)
    self.assertNotEqual((done.returncode, done.stdout.strip()), (0, "0"))
    self.assertEqual((os.getuid(), os.geteuid()), (65534, 65534))
""")

    def test_tmp_size_and_execution(self):
        self.passes("""
def test_size(self):
    written = 0
    with self.assertRaises(OSError) as caught, open("/tmp/big", "wb", buffering=0) as f:
        while written < 64 << 20:
            written += f.write(bytes(1 << 20))
    os.remove("/tmp/big")
    self.assertEqual(caught.exception.errno, 28)
    self.assertTrue(31 << 20 < written <= 32 << 20, written)
def test_execute(self):
    with open("/tmp/run", "w") as f:
        f.write("#!/bin/sh\\necho ran\\n")
    os.chmod("/tmp/run", 0o755)
    with self.assertRaises(PermissionError):
        subprocess.run(["/tmp/run"])
""")

    def test_memory_limit(self):
        report = self.attempt("""
def test_memory(self):
    held = []
    for step in range(1024):
        held.append(b"x" * (1 << 20))
        if step % 32 == 0:
            print("held", step, flush=True)
""")
        self.assertEqual((report["status"], report["mode"]), ("unknown", ir.RESTRICTED), report)
        self.assertEqual(report["reason"], "test_execution_unknown")
        reached = int(report["output_tail"].split()[-1])
        self.assertTrue(160 <= reached < 256, reached)

    def test_process_limit(self):
        report = self.passes("""
def test_processes(self):
    children = []
    try:
        with self.assertRaises(BlockingIOError):
            for _ in range(200):
                children.append(subprocess.Popen(["/bin/sleep", "30"]))
    finally:
        print("started", len(children))
        for child in children:
            child.kill()
            child.wait()
""")
        started = int(report["output_tail"].split("started ")[1].split()[0])
        self.assertTrue(50 <= started < 64, started)

    def test_cpu_loop_times_out_and_every_process_stops(self):
        # Ignore polite signals and leave background children behind.
        snapshot = self.snapshot(HEADER + """
    def test_loop(self):
        import signal
        for number in (signal.SIGTERM, signal.SIGHUP, signal.SIGINT):
            signal.signal(number, signal.SIG_IGN)
        for _ in range(3):
            if os.fork() == 0:
                os.setsid()
                break
        print("spinning", flush=True)
        while True: pass
""")
        seen = {}
        call = ir._Docker.call

        def observe(docker, args, **kwargs):
            if args[0] == "rm":
                container = args[-1]
                seen["id"], seen["before"] = container, self.processes(container)
                seen["usage"] = docker.call(["stats", "--no-stream", "--format", "{{.CPUPerc}}", container])
                start = monotonic()
                result = call(docker, args, **kwargs)
                seen["rm_seconds"] = monotonic() - start
                return result
            return call(docker, args, **kwargs)

        start = monotonic()
        with patch.object(ir._Docker, "call", observe):
            report = self.runner(snapshot).run("unit")
        elapsed = monotonic() - start
        self.assertEqual((report["status"], report["reason"], report["cleanup"]), ("unknown", "test_timeout", "removed"))
        self.assertIn("spinning", report["output_tail"])
        self.assertTrue(60 <= elapsed < 80, elapsed)
        # The local client had already stopped, yet these were still running.
        self.assertGreaterEqual(int(seen["before"]), 5, seen)
        self.assertLess(float(seen["usage"].decode().strip().rstrip("%")), 115, seen)
        self.assertEqual(self.processes(seen["id"]), "gone")
        self.assertFalse(self.listed(report["container_name"]))
        print("\ntimeout", seen, round(elapsed, 1), file=sys.stderr)

    def test_endless_output_is_bounded(self):
        snapshot = self.snapshot(HEADER + """
    def test_flood(self):
        total, line = 0, "x" * 4095 + "\\n"
        while True:
            total += sys.stdout.write(line)
            print("written", total >> 20, "MiB")
""")
        tracemalloc.start()
        self.addCleanup(tracemalloc.stop)
        report = self.runner(snapshot).run("unit")
        peak = tracemalloc.get_traced_memory()[1]
        self.assertEqual((report["reason"], report["cleanup"]), ("test_timeout", "removed"))
        self.assertIsNotNone(report["output_tail"])
        self.assertLessEqual(len(report["output_tail"].encode()), 16 * 1024)
        self.assertTrue(report["output_truncated"])
        written = max((int(line.split()[1]) for line in report["output_tail"].splitlines()
                       if line.startswith("written")), default=0)
        print("\nflood MiB", written, "peak bytes", peak, file=sys.stderr)
        self.assertLess(peak, 4 << 20)

    def interrupted(self, stage):
        snapshot = self.snapshot(HEADER + "    def test_wait(self):\n        time.sleep(600)\n")
        names = self.root / (uuid4().hex + ".name")
        binding = {key: str(getattr(snapshot, key)) for key in
                   ("repo", "worktree_root", "runs_root", "run_id", "receipt_sha256")}
        child = subprocess.Popen([sys.executable, "-B", "-c", CHILD,
                                  json.dumps([binding, self.image, str(names), stage])], cwd=REPO)
        self.addCleanup(child.wait, 10)
        self.addCleanup(child.kill)
        deadline = monotonic() + 30
        while not names.exists() or not names.read_text() or not self.listed(names.read_text()):
            self.assertLess(monotonic(), deadline)
            sleep(0.1)
        name = names.read_text()
        self.addCleanup(self.docker.remove, name)
        return snapshot, child, name

    def cleaned(self, snapshot, name):
        self.assertEqual(self.runner(snapshot).cleanup(name), dict(cleanup="removed", reason=None))
        self.assertFalse(self.listed(name))
        self.assertEqual(self.runner(snapshot).cleanup(name), dict(cleanup="removed", reason=None))
        self.assertTrue(self.listed(self.control))

    def test_controller_killed_after_create(self):
        snapshot, child, name = self.interrupted("created")
        self.assertEqual(child.wait(30), 9)
        self.assertEqual(self._container(name)["State"]["Status"], "created")
        self.cleaned(snapshot, name)

    def test_controller_killed_while_running(self):
        snapshot, child, name = self.interrupted("running")
        deadline = monotonic() + 30
        container = self._container(name)["Id"]
        while self.processes(container) in ("gone", "0", "1"):  # Wait for the test beside the watchdog.
            self.assertLess(monotonic(), deadline)
            sleep(0.2)
        child.kill()
        child.wait(10)
        killed = monotonic()
        state = self._container(name)["State"]
        self.assertTrue(state["Running"])
        while state["Running"]:
            self.assertLess(monotonic() - killed, 95)
            sleep(1)
            state = self._container(name)["State"]
        print("\nstopped after kill", round(monotonic() - killed, 1), state["StartedAt"], state["FinishedAt"],
              file=sys.stderr)
        self.assertIn(self.processes(container), ("gone", "0"))
        self.cleaned(snapshot, name)

    def test_check_and_setup_states(self):
        self.assertEqual(isolation.check(self.state)["image_id"], self.image)
        manager = SimpleNamespace(database=self.state / "ledger.sqlite3")
        self.assertEqual(isolation.ready_image(manager), self.image)
        self.assertFalse((self.state / "isolation/pending.json").exists())
        record, downloaded, built = isolation.setup(self.state)
        self.assertEqual((record, downloaded, built), (self.record, False, False))

        # The real client, pointed at a local endpoint that nobody serves.
        missing = "npipe:////./pipe/mah-test-missing" if os.name == "nt" else "unix:///tmp/mah-test-missing.sock"
        with patch.object(ir, "_ENDPOINT", missing):
            self.unavailable("backend_unavailable")
            self.unavailable("backend_unavailable", isolation.setup)

        # Work on a second image so that the shared one stays in place.
        state = self.root / "另一份 狀態"
        with patch.object(self, "state", state):
            first, downloaded, built = isolation.setup(state)
            self.addCleanup(self._remove_tag, state)
            self.assertEqual((downloaded, built), (False, True))
            self.assertNotEqual(first["image_id"], self.image)
            tag = first["tag"]
            self.docker.call(["image", "tag", self.image, tag])
            self.addCleanup(self.docker.call, ["image", "rm", tag])
            self.unavailable("image_changed")
            second, downloaded, built = isolation.setup(state)
            self.assertEqual((downloaded, built), (False, True))
            original, = json.loads(self.docker.call(["image", "inspect", first["image_id"]]))
            self.assertEqual(original["Id"], first["image_id"])
            self.assertFalse(original["RepoTags"])
            self.addCleanup(self.docker.call, ["image", "rm", first["image_id"]])
            # The foreign image keeps the name it was given.
            self.assertEqual(isolation._tagged(self.docker, tag), self.image)
            self.docker.call(["image", "rm", second["tag"]])
            self.unavailable("image_missing")
            path = state / "isolation/image.json"
            path.write_bytes(dw.canonical(dict(second, image_id=self.image, tag=tag)))
            self.assertEqual(isolation.check(state)["image_id"], self.image)
            self.docker.call(["image", "tag", isolation.SOURCE, tag])
            path.write_bytes(dw.canonical(dict(second, image_id=isolation._tagged(self.docker, tag), tag=tag)))
            self.unavailable("image_not_clean")
            path.write_bytes(dw.canonical(second))
            third, downloaded, built = isolation.setup(state)
            self.assertEqual((downloaded, built), (False, True))
            self.assertEqual(isolation.check(state)["image_id"], third["image_id"])

    def _remove_tag(self, state):
        tag = json.loads((state / "isolation/image.json").read_bytes())["tag"]
        if isolation._tagged(self.docker, tag):
            self.docker.call(["image", "rm", tag])

    def test_official_image_is_refused_directly(self):
        source, = json.loads(self.docker.call(["image", "inspect", isolation.SOURCE]))
        report = self.runner(self.snapshot(HEADER + "    def test_ok(self): pass\n"), source["Id"]).run("unit")
        self.assertEqual((report["status"], report["reason"], report["cleanup"]),
                         ("not_run", "container_environment", "removed"))


if __name__ == "__main__":
    unittest.main()
