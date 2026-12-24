"""把離線測試分批同時跑，並核對列出的項數等於實際執行的項數。在專案根目錄執行。

  python -B tests/run_all.py -j 4                          全套
  python -B tests/run_all.py -j 4 --shard 2/8              只跑第 2 組，共分 8 組
  python -B tests/run_all.py test_team_plan test_cli       只跑指定的 V2 測試檔
沒通過的批次會在最後單獨重跑一次，並寫明哪些重跑才通過。仍沒通過時印出那一批的結尾，完整輸出留在最後一行列出的資料夾。
"""
import argparse
import os
import re
import subprocess
import sys
import tempfile
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from time import time

LIST = '''
import sys, unittest
sys.path.insert(0, "tests/v2")
def walk(suite):
    for item in suite:
        if isinstance(item, unittest.TestSuite): yield from walk(item)
        else: yield item.id()
for name in walk(unittest.TestLoader().discover("tests/v2")): print(name)'''
CHUNK = 5  # Windows 上每 5 項一批


def main():
    sys.stdout.reconfigure(encoding="utf-8", errors="backslashreplace")
    parser = argparse.ArgumentParser(description="分批執行離線測試")
    parser.add_argument("files", nargs="*", help="只跑這些 V2 測試檔，例如 test_cli")
    parser.add_argument("-j", "--jobs", type=int, default=os.cpu_count() or 1, help="同時執行的程序數")
    parser.add_argument("--shard", default="1/1", metavar="第幾組/共幾組", help="分給多台機器時使用")
    parser.add_argument("--list", action="store_true", help="只列出這一組的測試，不執行")
    args = parser.parse_args()
    only, (shard, shards) = set(args.files), map(int, args.shard.split("/"))
    if not 1 <= shard <= shards or args.jobs < 1:
        parser.error("請核對 --shard 和 --jobs")
    env = {k: v for k, v in os.environ.items() if not k.upper().startswith("GIT_CONFIG")}
    env.update(PYTHONDONTWRITEBYTECODE="1", PYTHONIOENCODING="utf-8")
    listed = subprocess.run([sys.executable, "-B", "-c", LIST], env=env, capture_output=True, text=True,
                            encoding="utf-8", check=True).stdout.split()
    broken = [name for name in listed if not name.startswith("test_")]
    if broken:
        sys.exit("測試檔載入失敗 " + "、".join(broken[:5]))
    files = {}
    for name in listed:
        files.setdefault(name.split(".")[0], []).append(name)
    if only - files.keys():
        sys.exit("找不到測試檔 " + "、".join(sorted(only - files.keys())))
    files = {k: v for k, v in files.items() if not only or k in only}
    jobs = []
    for name, tests in files.items():
        # 共用一次準備工作的測試檔不拆，否則每一批都要重做準備。
        whole = os.name != "nt" or "setUpClass" in Path("tests/v2", name + ".py").read_text(encoding="utf-8")
        parts = 1 if whole else max(1, -(-len(tests) // CHUNK))
        jobs += [(f"{name}-{i}", tests[i::parts]) for i in range(parts)]
    slow = re.compile("joint|team|apply|delivery|writer|collaboration")
    jobs.sort(key=lambda job: -len(job[1]) * (6 if slow.search(job[0]) else 1))
    jobs = jobs[shard - 1::shards]
    suites = [] if only or shard > 1 else [("suite-v1", None), ("suite-delivery_protocol", None)]
    if args.list:
        print(*sorted(name for _, tests in jobs for name in tests), sep="\n")
        return 0
    logs = Path(tempfile.mkdtemp(prefix="mah-tests-"))
    v2 = env | dict(PYTHONPATH=str(Path("tests/v2").resolve()))

    def run(job, final=False):
        name, tests = job
        what = ["discover", "-s", "tests/" + name.removeprefix("suite-")] if tests is None else tests
        done = subprocess.run([sys.executable, "-B", "-m", "unittest", *what], env=env if tests is None else v2,
                              capture_output=True, text=True, encoding="utf-8", errors="replace")
        (logs / (name + ".log")).write_text(done.stdout + done.stderr, encoding="utf-8")
        ran, skipped = re.findall(r"^Ran (\d+) test", done.stderr, re.M), re.findall(r"skipped=(\d+)", done.stderr)
        ran, skipped = int(ran[-1]) if ran else 0, int(skipped[-1]) if skipped else 0
        good = done.returncode == 0 and ran and (tests is None or ran == len(tests))
        if not good and final:
            print("沒通過", name, *re.findall(r"^(?:FAIL|ERROR): .*", done.stderr, re.M), *done.stderr.splitlines()[-30:], sep="\n  ", flush=True)
        return name, ran, skipped, good

    start = time()
    with ThreadPoolExecutor(args.jobs) as pool:
        rows = list(pool.map(run, suites + jobs))
    # A busy machine can miss a deadline or keep a file open. Repeat alone, and never hide that it happened.
    for index, job in enumerate(suites + jobs):
        if not rows[index][3]:
            rows[index] = run(job, final=True)
            if rows[index][3]:
                print("第一次沒通過，單獨重跑通過", job[0], flush=True)
    for name, ran, skipped, good in rows[:len(suites)]:
        print(f"{name.removeprefix('suite-')}　{ran} 項，跳過 {skipped}，{'通過' if good else '沒通過'}")
    rows = rows[len(suites):]
    wanted, ran = sum(len(tests) for _, tests in jobs), sum(row[1] for row in rows)
    bad = [row[0] for row in rows if not row[3]]
    print(f"v2　列出 {wanted} 項，執行 {ran} 項，跳過 {sum(row[2] for row in rows)}，沒通過的批次 {len(bad)}")
    print(f"Python {sys.version.split()[0]}，{time() - start:.0f} 秒，紀錄在 {logs}")
    return 1 if bad or ran != wanted or not all(row[3] for row in rows) else 0


if __name__ == "__main__":
    sys.exit(main())
