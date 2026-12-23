"""Bind disposable task files to the manifests and events which produced them."""
import json
from pathlib import Path

from . import delegate_workspace as dw, delivery_artifact, delivery_ledger, joint_report
from .delivery_service import DeliveryService
from .ledger import SHA256, valid_id
from .retention_files import require
from .worker_result import OUTPUT_FILE


def files(tree, prefix="."):
    base = Path(prefix)
    return {Path(k).relative_to(base).as_posix() for k, info in tree.items()
            if len(info) == 4 and Path(k).is_relative_to(base)}


def known(actual, expected, prefix="."):
    extra = actual - set(expected)
    if extra:
        raise ValueError("無法確認檔案歸屬，已保留 " + "、".join(
            (Path(prefix) / name).as_posix() for name in sorted(extra)))


def read(root, name, sha=None):
    raw = dw._read(root, name, 32 * delivery_artifact.MIB, check_streams=True)
    require(raw is not None and (sha is None or dw._hash(raw) == sha), "檔案與紀錄不符 " + name)
    return raw


def snapshot(binding, tree, prefix, task, task_tree):
    _, _, base = dw._load(binding, allow_missing=True)
    expected = {"snapshot.receipt.json", "source.manifest.json", "base.manifest.json"}
    expected.update("base/" + name for name in base["files"])
    known(files(tree, prefix), expected, prefix)
    for name, item in base["files"].items():
        read(binding.control, "base/" + name, item["sha256"])
    workspace = binding.workspace.relative_to(task)
    return len(files(task_tree, workspace) - base["files"].keys())


def pins(db, rid):
    return [json.loads(row[0]) for row in db.execute(
        "SELECT detail_json FROM run_events WHERE run_id=? AND to_state='JOINT_REPORTED' ORDER BY id", (rid,))]


def _check(service, sealed, delivery, payload):
    key = payload["check_id"]
    require(isinstance(key, str) and len(key) == 32 and all(c in "0123456789abcdef" for c in key)
            and payload["receipt_sha256"] == sealed.receipt_sha256, "check_mismatch")
    service.journal._check_evidence(sealed, payload)
    prefix = "checks/" + key + "/"
    launch = json.loads(read(sealed.path.parent.parent, prefix + "LAUNCHED"))
    binding = {k: payload[k] for k in ("receipt_sha256", "check_id", "policy_sha256", "input_digests")}
    require(launch["binding"] == dict(binding, delivery_id=delivery["delivery_id"]), "check_launch_mismatch")
    names = {"LAUNCHED", "core.receipt.json", "check.receipt.json", "policy.json"}
    names.update("reports/" + m["report_sha256"] + ".sarif" for m in payload["result"]["modules"]
                 if "report_sha256" in m)
    for launcher in launch["launchers"]:
        if launch["platform"] == "linux":
            name = launcher["id"] + ".tree-empty"
            require(read(sealed.path.parent.parent, prefix + name) == b"", "check_tree_mismatch")
            names.add(name)
    return {prefix + name for name in names}


def _verification(root, rid, event, accepted):
    payload = event["payload"]
    passed = event["kind"] == "verified"
    sha = payload["review_sha256" if passed else "observation_sha256"]
    require(valid_id(SHA256, sha), "verification_mismatch")
    prefix = "verification/" + sha + "/"
    if passed:
        frozen = DeliveryService.read_verification(root.parent, rid, payload)
        evidence = frozen["evidence"]
        names = {"verification.receipt.json"}
        names.update(f"{i}.{stream}.log" for i in range(len(evidence["tests"])) for stream in ("stdout", "stderr"))
    else:
        evidence = json.loads(read(root, prefix + "failed.json", sha))
        names = {"failed.json"}
    require(evidence["run_id"] == rid and dw._digest(evidence) == sha, "verification_mismatch")
    accepted[sha] = evidence
    return {prefix + name for name in names}


def run_files(db, manager, binding, inventory, accepted):
    rid, root = binding.run_id, binding.control.parent
    actual = {name for name, item in inventory.items() if len(item) == 4 and not name.startswith("snapshot/")}
    stored = manager._run(db, rid)
    names = set()
    if "task.md" in actual:
        read(root, "task.md", stored["task_sha256"])
        names.add("task.md")
    for name in (".collect.lock", "checks/.check.lock", "tree-empty"):
        if name in actual:
            require(read(root, name) == b"", "非預期的檔案內容 " + name)
            names.add(name)
    for name in ("invocation.json", "process.receipt.json", "termination.receipt.json", "result.json", "capture.json"):
        if name in actual:
            data = json.loads(read(root, name))
            require(data.get("run_id") == rid, "執行紀錄不符 " + name)
            names.add(name)
    for name, source, field in (("posts.json", "capture.json", "posts_sha256"),
                                (OUTPUT_FILE, "capture.json", "worker_output_sha256"),
                                ("claude.prompt.txt", "invocation.json", "prompt_sha256")):
        if name in actual:
            read(root, name, json.loads(read(root, source))[field])
            names.add(name)
    if "DONE" in actual:
        done = json.loads(read(root, "DONE"))
        require(done["run_id"] == rid, "DONE 與執行紀錄不符")
        for field in ("invocation", "capture", "result"):
            read(root, field + ".json", done[field + "_sha256"])
        names.add("DONE")
    delivery = db.execute("SELECT * FROM deliveries WHERE run_id=?", (rid,)).fetchone()
    if delivery:
        service = DeliveryService(manager)
        sealed = service.journal._seal(delivery)
        prefix = "delivery/" + rid + "/"
        receipt = json.loads(read(root, prefix + "delivery.receipt.json", sealed.receipt_sha256))
        names.update(prefix + name for name in (*receipt["files"], "delivery.receipt.json", "SEALED"))
        known({k for k in actual if k.startswith("delivery/")}, names)
        verified = delivery_artifact.verify_delivery(sealed)
        require(verified["snapshot_receipt_sha256"] == binding.receipt_sha256, "foreign_delivery")
        for name in delivery_artifact.EVIDENCE_FILES:
            read(root, name, verified["files"]["evidence/" + name]["sha256"])
        for event in delivery_ledger._events(db, delivery["delivery_id"]):
            if event["kind"] == "check_finished":
                names.update(_check(service, sealed, delivery, event["payload"]))
            if event["kind"] == "verified" or (event["kind"] in ("discarded", "invalidated")
                                               and event["payload"]["reason"] == "verification_failed"):
                names.update(_verification(root, rid, event, accepted))
    for pin in pins(db, rid):
        sha = pin["report_sha256"]
        require(valid_id(SHA256, sha), "report_pin_mismatch")
        name = "joint/" + sha + ".json"
        report = json.loads(read(root, name))
        joint_report.verify_report(report)
        require(report["report_sha256"] == sha, "報告雜湊不符 " + name)
        names.add(name)
    known(actual, names)


def acceptance(task, tree, folder, accepted):
    raw = read(task, (folder / "evidence.json").as_posix())
    evidence = accepted.get(dw._hash(raw))
    require(evidence and Path(evidence["acceptance_root"]) == task / folder / "copy", "foreign_acceptance")
    expected = set()
    for test in evidence["tests"]:
        for stream in ("stdout", "stderr"):
            name = test["test_id"] + "." + stream
            require(Path(test[stream + "_path"]) == task / folder / "logs" / name, "foreign_log")
            read(task, (folder / "logs" / name).as_posix(), test[stream + "_sha256"])
            expected.add(name)
    known(files(tree, folder / "logs"), expected, folder / "logs")
    return evidence["applied_manifest_sha256"]
