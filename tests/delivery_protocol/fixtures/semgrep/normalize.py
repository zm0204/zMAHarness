"""Adapt the raw SARIF produced by the checked-in Semgrep smoke test."""

import argparse
import json
from pathlib import Path
import sys

# Use the package in the repo, or a sibling copied standalone package.
for parent in Path(__file__).resolve().parents:
    for candidate in (parent / "mah/delivery_protocol", parent / "delivery_protocol"):
        if (candidate / "validator.py").is_file():
            sys.path.insert(0, str(candidate))
            break
    else:
        continue
    break
try:
    from mah.delivery_protocol.validator import MAX_REPORT_BYTES, ProtocolError, decode_json, read_file, sha256
except ModuleNotFoundError:
    try:
        from delivery_protocol.validator import MAX_REPORT_BYTES, ProtocolError, decode_json, read_file, sha256
    except ModuleNotFoundError:
        from validator import MAX_REPORT_BYTES, ProtocolError, decode_json, read_file, sha256


RULE_ID = "delivery-example-shell"
REMEDIATION = "Supply a fixed executable and structured arguments with shell disabled."
RULE_FILE = Path(__file__).with_name("rule.yml")


def normalize(raw, request):
    report = decode_json(raw)
    if report["version"] != "2.1.0" or request["artifact"]["kind"] != "worktree":
        raise ProtocolError("smoke adapter requires SARIF 2.1.0 and a sealed worktree")
    for run in report["runs"]:
        if not run["invocations"] or any(
            item.get("executionSuccessful") is not True or item.get("toolExecutionNotifications")
            for item in run["invocations"]
        ):
            raise ProtocolError("Semgrep invocation did not complete cleanly")
        driver = run["tool"]["driver"]
        if driver["name"] != "Semgrep OSS" or driver["semanticVersion"] != "1.188.0":
            raise ProtocolError("unexpected Semgrep driver version")
        driver["version"] = driver["semanticVersion"]
        levels = {rule["id"]: rule["defaultConfiguration"]["level"] for rule in driver["rules"]}
        for result in run["results"]:
            if result["ruleId"] != RULE_ID or levels[RULE_ID] != "error":
                raise ProtocolError("unexpected rule or default level")
            result.setdefault("level", levels[RULE_ID])
            if result["level"] != "error":
                raise ProtocolError("unexpected Semgrep result level")
            result.setdefault("properties", {})["remediation"] = REMEDIATION
            for location in result["locations"]:
                artifact = location["physicalLocation"]["artifactLocation"]
                if artifact.get("uriBaseId") == "%SRCROOT%":
                    del artifact["uriBaseId"]
        run["properties"] = {
            "input_digest": request["input_digest"],
            "scan_id": request["scan_id"],
            "status": "complete",
            "coverage": "worktree",
            "ruleset_sha256": sha256(RULE_FILE.read_bytes()),
            "errors": [],
        }
    return report


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--raw", type=Path, required=True)
    parser.add_argument("--request", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    try:
        raw = read_file(args.raw, MAX_REPORT_BYTES, "raw Semgrep report")
        request = decode_json(read_file(args.request, MAX_REPORT_BYTES, "request"))
        report = normalize(raw, request)
        args.output.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    except (OSError, ValueError, KeyError, TypeError) as exc:
        parser.exit(1, f"Semgrep normalization failed ({type(exc).__name__}).\n")


if __name__ == "__main__":
    main()
