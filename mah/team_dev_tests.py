"""Optional team development tests. No acceptance or host execution path."""
from contextlib import contextmanager
from io import BytesIO
import json
import posixpath
import re
import sys

from . import isolated_output, isolated_runner
from .db import transaction
from .ledger import IDENTIFIER, RUN_ID, LedgerError, digest, dump, timestamp, valid_id


_STORAGE = (
    """CREATE TABLE IF NOT EXISTS team_dev_containers (
        container_name TEXT PRIMARY KEY NOT NULL, run_id TEXT NOT NULL REFERENCES runs(run_id),
        test_id TEXT NOT NULL, receipt_sha256 TEXT NOT NULL, candidate_sha256 TEXT NOT NULL,
        image_id TEXT NOT NULL, controller_id TEXT NOT NULL, epoch INTEGER NOT NULL,
        recorded_at TEXT NOT NULL, removed_at TEXT)""",
    """CREATE INDEX IF NOT EXISTS team_dev_pending ON team_dev_containers(run_id, removed_at)""",
    """CREATE TABLE IF NOT EXISTS team_dev_results (
        run_id TEXT NOT NULL REFERENCES runs(run_id), test_id TEXT NOT NULL,
        receipt_sha256 TEXT NOT NULL, candidate_sha256 TEXT NOT NULL, image_id TEXT,
        container_name TEXT REFERENCES team_dev_containers(container_name),
        controller_id TEXT NOT NULL, epoch INTEGER NOT NULL, recorded_at TEXT NOT NULL,
        result_json TEXT NOT NULL, result_sha256 TEXT NOT NULL, PRIMARY KEY(run_id, test_id))""",
)


def initialize(db):
    for statement in _STORAGE:
        db.execute(statement)


def ready_image(manager):
    try:
        from .isolation import ready_image as check
    except ModuleNotFoundError as exc:
        if exc.name != __package__ + ".isolation":
            raise
        raise LedgerError(10, "隔離環境尚未設定") from None
    return check(manager)


def _image(manager):
    image = ready_image(manager)
    if not isinstance(image, str) or not re.fullmatch("sha256:[0-9a-f]{64}", image):
        raise LedgerError(10, "隔離環境未提供可核對的本機映像檔")
    return image


def check_environment(manager):
    try:
        _image(manager)
    except LedgerError as exc:
        raise LedgerError(exc.code, f"{str(exc).rstrip('。')}。請主控修好隔離環境或拿掉 dev_tests 自測再出卡") from exc


def validate(worker, paths, plan):
    tests = worker.get("dev_tests", [])
    if not isinstance(tests, list) or len(tests) > 5:
        raise LedgerError(2, "dev_tests 應為陣列，每位 Worker 最多 5 項")
    seen = {t["test_id"] for t in plan}
    for item in tests:
        if (not isinstance(item, dict) or set(item) - {"start_round"} != {"test_id", "path"}
                or not valid_id(IDENTIFIER, item["test_id"]) or item["test_id"] in seen):
            raise LedgerError(2, "dev_tests 每項須含 test_id 與 path，代號不可重複或與驗收計畫相同")
        start = item.get("start_round", 1)
        if type(start) is not int or not 1 <= start <= worker["max_rounds"]:
            raise LedgerError(2, "dev_tests 的 start_round 須為 1 到這位 Worker 的最大輪數之間的整數")
        seen.add(item["test_id"])
        if (item["path"] not in paths or not item["path"].endswith(".py")
                or not item["path"].isprintable()):
            raise LedgerError(2, "dev_tests 的 path 須是團隊檔案清單裡已有的 Python 測試檔")
    if tests:
        # The plan is argv, not a file manifest. Protect the whole read scope
        # and reject direct references to writable Python test scripts.
        for entry in plan:
            for arg in entry["argv"]:
                path = posixpath.normpath(posixpath.join(entry["cwd_relative"], arg.replace("\\", "/")))
                if path.endswith(".py") and path in worker["write_scope"]:
                    raise LedgerError(2, "獨立驗收測試檔不能由這位 Worker 修改，請把測試放進共用唯讀檔案，由唯讀的測試檔去呼叫開發中的程式")


def _verdict(result, *, legacy_report=False):
    """Keep the recorded status except when reproducing a pinned old document."""
    if not legacy_report or "driver_version" in result:
        return result["status"], result["reason"]
    tail = result.get("output_tail") or ""
    if (result["status"] == "failed" and "Failed to import test module:" in tail
            and "ModuleNotFoundError: No module named" in tail):
        return "not_run", "測試載入時回報缺少模組，容器僅提供 Linux Python 標準函式庫"
    if result["status"] == "incomplete":
        ran = re.search(r"(?m)^Ran (\d+) tests? in ", tail)
        skipped = re.search(r"(?m)^OK \(skipped=(\d+)\)\s*$", tail)
        if ran and (ran[1] == "0" or (skipped and skipped[1] == ran[1])):
            return "not_run", "沒有找到可執行的測試，或測試在 Linux 全數略過"
    return result["status"], result["reason"]


def results(db, spec, pin, *, complete=False, output=False, legacy_report=False, timed=False):
    """Only the latest changed Run supplies feedback, including after no-op rounds."""
    if not pin or not spec.get("dev_tests"):
        return []
    rows = {r["test_id"]: r for r in db.execute("SELECT * FROM team_dev_results WHERE run_id=?",
                                               (pin["run_id"],))}
    items = []
    for test in spec["dev_tests"]:
        row = rows.get(test["test_id"])
        if "start_round" in test and pin["round"] < test["start_round"]:
            if row is not None:
                raise LedgerError(20, "尚未到起始輪次，卻已有自測紀錄")
            items.append(test | dict(status="deferred", reason=f"第 {test['start_round']} 輪起才跑"))
            continue
        if row is None:
            if complete:
                raise LedgerError(10, f"請先接續 mah team accept-worker 收件 {pin['run_id']}，完成隔離自測")
            continue
        if (row["receipt_sha256"] != pin["receipt_sha256"]
                or digest(dump(list(row)[:-1])) != row["result_sha256"]):
            raise LedgerError(20, "隔離自測與封存收據或帳本雜湊不符")
        result = json.loads(row["result_json"])
        status, reason = _verdict(result, legacy_report=legacy_report)
        item = test | dict(status=status, reason=reason)
        if timed and row["container_name"]:
            from .joint_service import _elapsed
            times = db.execute("""SELECT recorded_at, removed_at FROM team_dev_containers
                                  WHERE container_name=? AND run_id=? AND test_id=? AND receipt_sha256=?""",
                               (row["container_name"], pin["run_id"], test["test_id"], pin["receipt_sha256"])).fetchone()
            # A later cleanup must not retroactively extend the test time.
            end = times[1] if times and result.get("cleanup") == "removed" else row["recorded_at"]
            item["duration_seconds"] = _elapsed(times[0], end) if times else None
        if output:
            item.update({k: v for k, v in result.items() if k.startswith("output_")})
        items.append(item)
    return items


def progress(db, team, state):
    pending = []
    for spec in team["workers"]:
        if not spec.get("dev_tests"):
            continue
        worker = state["workers"][spec["participant"]]
        pin = worker["latest"]
        tests = results(db, spec, pin, timed=True)
        worker["dev_tests"] = tests
        if state["stopped"]:
            continue
        if any(t["status"] not in ("passed", "deferred") for t in tests):
            worker["dev_test_reminder"] = "自測未全數通過，請主控檢查並決定是否另開一輪。自測不算驗收。"
        if pin and len(tests) < len(spec["dev_tests"]):
            pending.append(pin["run_id"])
            worker.update(can_dispatch=False, reason="dev_tests",
                          message="隔離自測尚未完成，中斷時請接續原收件。")
            state.update(can_integrate=False, integration_reason="dev_tests")
    return pending


def _clean_reason(reason):
    if not reason:
        return None
    safe = isolated_output.read_tail(BytesIO(reason.encode()))["output_tail"]
    return " ".join(safe.split())[:512] or "隔離環境不可用"


def pending(db, parent, runs, flags):
    if not any(w.get("dev_tests") for w in parent["team"]["workers"]):
        return {}
    items = []
    for run in runs:
        rid = run["run_id"]
        if run["kind"] != "round" or not valid_id(RUN_ID, rid):
            continue
        rows = db.execute("""SELECT container_name,test_id FROM team_dev_containers
                             WHERE run_id=? AND removed_at IS NULL ORDER BY rowid""", (rid,))
        items.extend(dict(run_id=rid, container_name=name, test_id=test,
                          next_step=f"mah team cleanup-containers{flags} --run-id {rid}") for name, test in rows)
    return {"pending_containers": items} if items else {}


def _registered(db, manager, parent, child):
    from . import delivery_artifact, delivery_ledger, team_handoff, team_plan

    run = child["run"]
    rid = run["run_id"]
    scope = child["card"]["delivery_scope"]
    joint = scope["joint_task"]
    spec = next((w for w in parent["team"]["workers"] if w["participant"] == joint.get("participant")), None)
    delivery = db.execute("SELECT * FROM deliveries WHERE run_id=?", (rid,)).fetchone()
    grant = db.execute("SELECT * FROM grants WHERE grant_id=?", (run["grant_id"],)).fetchone()
    if (not spec or not spec.get("dev_tests") or joint["kind"] != "round" or not delivery
            or run["state"] != "SUCCEEDED" or not run["dispatch_consumed"] or grant["used_dispatches"] != 1
            or grant["status"] != "EXHAUSTED" or grant["superseded_by"]
            or any(grant[k] != parent[k] for k in ("approved_via", "approved_at", "expires_at", "repo_root"))):
        raise LedgerError(20, "自測輪次與授權不符，請核對帳本")
    sealed = delivery_ledger.DeliveryLedger(manager.ledger, manager.root)._seal(delivery)
    receipt = delivery_artifact.verify_delivery(sealed)
    snapshot = team_plan._binding(scope)
    if (snapshot.runs_root != manager.root or receipt["snapshot_receipt_sha256"] != snapshot.receipt_sha256
            or receipt["task_sha256"] != run["task_sha256"] or receipt["card_sha256"] != child["card_sha256"]
            or receipt["grant_id"] != run["grant_id"]):
        raise LedgerError(20, "自測與交付收據不符，請核對封存")
    _, events, _, _ = team_handoff._history(db, parent["team"]["task_id"])
    owners = [parent["origin"], *(json.loads(raw)["to_controller"] for raw, _ in events)]
    rows = db.execute("""SELECT * FROM team_dev_containers WHERE run_id=? AND removed_at IS NULL
                         ORDER BY rowid""", (rid,)).fetchall()
    for row in rows:
        name, epoch = row["container_name"], row["epoch"]
        if (not isolated_runner._CONTAINER_NAME.fullmatch(name)
                or row["test_id"] not in {test["test_id"] for test in spec["dev_tests"]
                                         if test.get("start_round", 1) <= joint["round"]}
                or row["receipt_sha256"] != sealed.receipt_sha256
                or row["candidate_sha256"] != receipt["candidate_manifest_sha256"]
                or not 0 <= epoch < len(owners) or owners[epoch] != row["controller_id"]):
            raise LedgerError(20, "容器登記與自測收據不符，請保留待查")
        result = db.execute("SELECT * FROM team_dev_results WHERE run_id=? AND test_id=?",
                            (rid, row["test_id"])).fetchone()
        if result and (digest(dump(list(result)[:-1])) != result["result_sha256"]
                       or any(result[k] != row[k] for k in ("container_name", "receipt_sha256", "candidate_sha256",
                                                           "image_id", "controller_id", "epoch"))
                       or json.loads(result["result_json"]).get("container_name") != name):
            raise LedgerError(20, "容器名稱與自測結果不符，請保留待查")
    return snapshot, rows


def cleanup_containers(manager, task_id, controller_id, run_id, *, lease=None):
    """Fence transfers and concurrent tests. Never dispatch or resume a test."""
    from . import team_handoff, team_service as service

    if not valid_id(RUN_ID, run_id):
        raise LedgerError(2, "請指定有效的 Run 代號")
    with team_handoff.command_lock(manager, task_id, "補清自測容器", extra=[_lock_name(run_id)]):
        with service._snapshot(manager.database) as db:
            parent = service._find(manager, task_id, controller_id, lease=lease, db=db)
            if not parent or not parent["grant_id"]:
                raise LedgerError(10, "找不到已核准的團隊卡")
            service._check_controller(db, task_id, controller_id, parent)
            child = next((c for c in service._children(manager, parent, db=db)
                          if c["run"] and c["run"]["run_id"] == run_id), None)
            if not child:
                raise LedgerError(10, "請指定本團隊的自測輪次")
            snapshot, rows = _registered(db, manager, parent, child)
        runner = isolated_runner.IsolatedRunner(snapshot, acceptance_plan=parent["team"]["integration_acceptance_plan"],
                                                acceptance_paths=(), inputs=(), tests=())
        removed = []
        for row in rows:
            name = row["container_name"]
            if runner.cleanup(name)["cleanup"] != "removed":
                continue
            with transaction(manager.database) as db:
                service._check_controller(db, task_id, controller_id, parent)
                current = db.execute("SELECT * FROM team_dev_containers WHERE container_name=?", (name,)).fetchone()
                if current != row:
                    raise LedgerError(20, "容器登記已變動，請核對帳本")
                db.execute("UPDATE team_dev_containers SET removed_at=? WHERE container_name=? AND removed_at IS NULL",
                           (timestamp(manager.ledger.clock()), name))
            removed.append(name)
        if len(removed) != len(rows):
            raise LedgerError(30, "尚未確認移除，請修復隔離環境後重試補清")
        return dict(run_id=run_id, removed=removed,
                    next_step="mah team status" + service._flags(task_id, controller_id, parent["head"]))


class _PeerFailed(LedgerError):
    """The current controller can record outcomes, but cannot start another test."""


class _Session:
    """Serialize retries for one Run. Only short ledger transactions fence transfers."""

    def __init__(self, manager, parent, child, pin, receipt):
        self.manager, self.parent, self.child = manager, parent, child
        self.pin = dict(pin, round=child["card"]["delivery_scope"]["joint_task"]["round"])
        self.receipt = receipt
        self.run_id = pin["run_id"]
        head = parent["head"]
        self.controller = head.controller_id if head else parent["origin"]
        self.epoch = head.handoff_epoch if head else 0

    @contextmanager
    def checked(self, *, launching=False):
        from . import team_plan, team_service

        with transaction(self.manager.database) as db:
            now = timestamp(self.manager.ledger.clock())
            team_service._check_controller(db, self.parent["team"]["task_id"], self.controller, self.parent)
            grant = db.execute("SELECT * FROM grants WHERE grant_id=?", (self.child["grant_id"],)).fetchone()
            if not grant:
                raise LedgerError(10, "找不到自測輪次授權")
            parent, card = team_plan.require_origin(db, grant)
            reason = team_plan._inactive(parent, now)
            if reason:
                raise LedgerError(12, team_plan.REASONS[reason])
            run = db.execute("""SELECT r.*, d.delivery_id, d.receipt_sha256 FROM runs r
                                JOIN deliveries d USING(run_id) WHERE run_id=?""", (self.run_id,)).fetchone()
            if (parent["sha"] != self.parent["sha"] or card != self.child["card"]
                    or grant["status"] != "EXHAUSTED" or grant["superseded_by"] or grant["used_dispatches"] != 1
                    or not run or run["state"] != "SUCCEEDED" or not run["dispatch_consumed"]
                    or run["grant_id"] != grant["grant_id"] or run["task_sha256"] != card["task_sha256"]
                    or run["receipt_sha256"] != self.pin["receipt_sha256"] or team_plan._failed(db, run)):
                raise LedgerError(10, "自測輪次、授權或封存已變更，請核對帳本")
            if launching and team_plan._project(db, parent, now)["stopped"]:
                raise _PeerFailed(10, "同伴輪次失敗或狀態不明，團隊已停下，沒有執行自測")
            yield db, now

    def permit(self, name=None, *, test_id=None, image=None):
        # Keep the original refusal outside the runner's sanitized report.
        try:
            if name is not None:
                self.record(test_id, image, name)
            else:
                with self.checked(launching=True):
                    pass
        except LedgerError as exc:
            self.refusal = exc
            return False
        return True

    def removed(self, name):
        # Cleanup is independent of result publication and survives a transfer.
        with transaction(self.manager.database) as db:
            db.execute("""UPDATE team_dev_containers SET removed_at=?
                          WHERE container_name=? AND run_id=? AND receipt_sha256=? AND removed_at IS NULL""",
                       (timestamp(self.manager.ledger.clock()), name, self.run_id, self.pin["receipt_sha256"]))

    def record(self, test_id, image, name):
        with self.checked(launching=True) as (db, now):
            db.execute("""INSERT INTO team_dev_containers VALUES (?,?,?,?,?,?,?,?,?,NULL)""",
                       (name, self.run_id, test_id, self.pin["receipt_sha256"], self.receipt["candidate_manifest_sha256"],
                        image, self.controller, self.epoch, now))

    def finish(self, test_id, image, result):
        name = result.get("container_name")
        with self.checked() as (db, now):
            fields = (self.run_id, test_id, self.pin["receipt_sha256"], self.receipt["candidate_manifest_sha256"],
                      image, name, self.controller, self.epoch, now, dump(result))
            db.execute("INSERT INTO team_dev_results VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                       (*fields, digest(dump(fields))))

    def execute(self, spec):
        from . import team_plan

        scope = self.child["card"]["delivery_scope"]
        # Keep all test files out of ordinary inputs. Deferred items are projected
        # by results(), so the retry loop never launches or records them.
        tests = [isolated_runner.DevelopmentTest(test_id=item["test_id"], path=item["path"])
                 for item in spec["dev_tests"]]
        paths = set(scope["read_scope"]).union(scope["write_scope"])
        inputs = sorted(paths - {t.path for t in tests})
        snapshot = team_plan._binding(scope)
        policy = dict(acceptance_plan=self.parent["team"]["integration_acceptance_plan"],
                      acceptance_paths=scope["read_scope"], tests=tests, inputs=inputs)
        with self.checked() as (db, _):
            done = {t["test_id"] for t in results(db, spec, self.pin)}
            pending = db.execute("""SELECT container_name FROM team_dev_containers
                                    WHERE run_id=? AND removed_at IS NULL""", (self.run_id,)).fetchall()
        cleanup_pending = False
        for (name,) in pending:
            removed = isolated_runner.IsolatedRunner(snapshot, **policy).cleanup(name)
            if removed["cleanup"] != "removed":
                cleanup_pending = True
                continue
            self.removed(name)
        for index, test in enumerate(tests, 1):
            if test.test_id in done:
                continue
            print(f"隔離自測 {index}/{len(tests)}　{test.test_id}，每項最多 60 秒，含環境核驗可能超過 5 分鐘。",
                  file=sys.stderr, flush=True)
            try:
                with self.checked(launching=True):
                    pass
            except _PeerFailed as exc:
                self.finish(test.test_id, None, dict(status="not_run", reason=str(exc), evidence=None))
                continue
            try:
                if cleanup_pending:
                    raise LedgerError(30, "上次自測容器尚未確認移除，請修好隔離環境後接續原收件清理")
                image = _image(self.manager)
            except LedgerError as exc:
                self.finish(test.test_id, None, dict(status="not_run", reason=_clean_reason(str(exc)), evidence=None))
                continue
            hashes = {p: self.receipt["files"]["candidate/" + p]["sha256"] for p in [*inputs, test.path]}
            runner = isolated_runner.IsolatedRunner(snapshot, image_id=image, **policy)
            self.refusal = None
            result = runner.run(test.test_id, expected_hashes=hashes, permit=self.permit,
                                before_create=lambda name: self.permit(name, test_id=test.test_id, image=image))
            if result.get("cleanup") == "removed":
                self.removed(result["container_name"])
            if self.refusal:
                if not isinstance(self.refusal, _PeerFailed):
                    raise self.refusal
                if result["reason"] == "name_not_recorded":
                    result["container_name"] = None
                result.update(status="not_run", reason=str(self.refusal))
            elif result["reason"] == "name_not_recorded":
                # The runner deliberately conceals callback exceptions. Recheck the lease first.
                with self.checked():
                    raise LedgerError(30, "未記下自測容器名稱，請接續原收件")
            cleanup_pending = result.get("cleanup") == "unconfirmed"
            self.finish(test.test_id, image, result)
        with self.checked() as (db, _):
            return results(db, spec, self.pin, complete=True, timed=True)


def _lock_name(run_id):
    return "dev-" + digest(run_id)[:48]


def run(manager, parent, child, spec, pin, receipt):
    from . import team_handoff

    # Reaching this point again means another command already received the same Run.
    with team_handoff.command_lock(manager, parent["team"]["task_id"], f"{spec['participant']} 的隔離自測",
                                   task=False, extra=[_lock_name(pin["run_id"])],
                                   advice="這一輪已收件，自測由先前的指令繼續執行，請用 mah team status 查結果"):
        return _Session(manager, parent, child, pin, receipt).execute(spec)
