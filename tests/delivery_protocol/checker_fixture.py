"""A local subprocess fixture for runner tests."""

import argparse
import json
import os
from pathlib import Path
import subprocess
import sys
import time


def main():
    if sys.argv[1] == "leaf":
        Path(sys.argv[2]).write_text(str(os.getpid()), encoding="ascii")
        time.sleep(10)
        return 0
    if sys.argv[1] == "parent":
        options = ({"creationflags": subprocess.DETACHED_PROCESS} if os.name == "nt"
                   else {"start_new_session": True})
        subprocess.Popen([sys.executable, __file__, "leaf", sys.argv[2]],
                         stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                         stderr=subprocess.DEVNULL, **options)
        return 0

    parser = argparse.ArgumentParser()
    parser.add_argument("mode")
    parser.add_argument("report", type=Path)
    parser.add_argument("marker", type=Path)
    parser.add_argument("--request", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    request = json.loads(args.request.read_bytes())
    args.marker = Path(request["base_manifest_path"]).parent / args.marker
    if args.mode == "exit":
        return 7
    if args.mode == "missing":
        return 0
    if args.mode == "write-big":
        args.output.write_bytes(b" " * (2 * 1024 * 1024 + 1))
        return 0
    if args.mode in ("stdout", "stderr"):
        getattr(sys, args.mode).buffer.write(b"x" * (2 * 1024 * 1024 + 1))
        return 0
    if args.mode == "sleep":
        args.marker.write_text("started", encoding="ascii")
        time.sleep(10)
        return 0
    if args.mode == "mutate":
        Path(request["artifact"]["path"]).write_bytes(b"changed during scan")
    if args.mode == "policy-mutate":
        Path(request["policy"]["config_path"]).write_bytes(b"changed policy")
    if args.mode in ("tree-timeout", "tree-success"):
        subprocess.run([sys.executable, __file__, "parent", str(args.marker)], check=True)
        until = time.monotonic() + 4
        while not args.marker.exists() and time.monotonic() < until:
            time.sleep(0.02)
        if not args.marker.exists():
            return 8
        if args.mode == "tree-timeout":
            time.sleep(10)
    if args.mode == "environment":
        assert "DELIVERY_FIXTURE_SECRET" not in os.environ
        assert "PYTHONPATH" not in os.environ
        assert Path(os.environ["HOME"]).parent == Path.cwd()
        assert args.request.parent == args.output.parent == Path.cwd()
        assert Path(request["artifact"]["path"]).parent != Path.cwd()
        assert sys.stdin.read() == ""
    if args.mode == "link":
        if os.name == "nt":
            import _winapi
            # CreateJunction creates a plain directory before setting its reparse point.
            staging = args.output.with_suffix(".junction")
            _winapi.CreateJunction(str(args.report.parent), str(staging))
            os.rename(staging, args.output)
        else:
            args.output.symlink_to(args.report)
        return 0
    args.output.write_bytes(args.report.read_bytes())
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
