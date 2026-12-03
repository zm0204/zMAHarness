"""Validate the delivery profile of SARIF 2.1.0 and adjudicate reports."""

import argparse
import codecs
from dataclasses import asdict, dataclass
import hashlib
import json
import math
import os
from pathlib import Path
import re
import stat
import unicodedata
from urllib.parse import unquote


MAX_REPORT_BYTES = 2 * 1024 * 1024
MAX_FINDINGS = 1000
MAX_CONTROL_BYTES = 8 * 1024 * 1024
MAX_PATCH_BYTES = 1024 * 1024
PROTOCOL_REVISION = "phase5b-1"
SCHEMA_DIR = Path(__file__).resolve().parent / "schema"
SHA256 = re.compile(r"[0-9a-f]{64}")
WINDOWS_DEVICE = re.compile(r"(?:CON|PRN|AUX|NUL|CONIN\$|CONOUT\$|(?:COM|LPT)[0-9¹²³])", re.I)
SEVERITY = {"error": "high", "warning": "medium", "note": "low"}


class ProtocolError(ValueError):
    """The input or the checker failed the delivery protocol."""


def sha256(data):
    return hashlib.sha256(data).hexdigest()


def canonical_json(value):
    return json.dumps(
        value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False
    ).encode("utf-8")


def compute_input_digest(kind, patch_sha256, base_manifest_sha256, candidate_manifest_sha256):
    hashes = (patch_sha256, base_manifest_sha256, candidate_manifest_sha256)
    if kind not in ("diff", "worktree") or any(not SHA256.fullmatch(item) for item in hashes):
        raise ProtocolError("invalid input digest components")
    return sha256(canonical_json({
        "kind": kind,
        "patch_sha256": patch_sha256,
        "base_manifest_sha256": base_manifest_sha256,
        "candidate_manifest_sha256": candidate_manifest_sha256,
    }))


def _unique_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ProtocolError("duplicate JSON key")
        result[key] = value
    return result


def _nonfinite(_value):
    raise ProtocolError("non-finite JSON number")


def _finite_float(value):
    number = float(value)
    if not math.isfinite(number):
        _nonfinite(value)
    return number


def decode_json(raw):
    try:
        value = json.loads(raw.decode("utf-8"), object_pairs_hook=_unique_object,
                           parse_constant=_nonfinite, parse_float=_finite_float)
        # JSON escape sequences can introduce surrogate code points even in UTF-8 input.
        canonical_json(value)
        return value
    except ProtocolError:
        raise
    except (ValueError, RecursionError) as exc:
        raise ProtocolError("invalid UTF-8 JSON") from exc


def is_link(metadata):
    return stat.S_ISLNK(metadata.st_mode) or bool(
        getattr(metadata, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
    )


def read_file(path, limit, label):
    try:
        metadata = path.lstat()
        if is_link(metadata) or not stat.S_ISREG(metadata.st_mode):
            raise ProtocolError(f"{label} must be a regular file")
        if metadata.st_size > limit:
            raise ProtocolError(f"{label} exceeds {limit} bytes")
        with path.open("rb") as stream:
            raw = stream.read(limit + 1)
    except FileNotFoundError as exc:
        raise ProtocolError(f"missing {label}") from exc
    except OSError as exc:
        raise ProtocolError(f"could not read {label}") from exc
    if len(raw) > limit:
        raise ProtocolError(f"{label} exceeds {limit} bytes")
    return raw


_TYPES = {"object": dict, "array": list, "string": str, "integer": int, "boolean": bool}


def _schema_check(value, schema, definitions, label):
    """Evaluate the keywords used by the two bundled, controller-owned schemas."""
    def fail(keyword):
        raise ProtocolError(f"{label} violates schema ({keyword})")

    def matches(branch):
        try:
            _schema_check(value, branch, definitions, label)
        except ProtocolError:
            return False
        return True

    if schema is False:
        fail("forbidden property")
    if "$ref" in schema:
        if not schema["$ref"].startswith("#/$defs/"):
            fail("non-local reference")
        ref = schema["$ref"][len("#/$defs/"):]
        _schema_check(value, definitions[ref], definitions, label)
    if "type" in schema and type(value) is not _TYPES[schema["type"]]:
        fail("type")
    if "const" in schema and (type(value), value) != (type(schema["const"]), schema["const"]):
        fail("const")
    if "enum" in schema and value not in schema["enum"]:
        fail("enum")
    for branch in schema.get("allOf", ()):
        _schema_check(value, branch, definitions, label)
    if "anyOf" in schema and not any(matches(branch) for branch in schema["anyOf"]):
        fail("anyOf")
    if "if" in schema:
        outcome = "then" if matches(schema["if"]) else "else"
        _schema_check(value, schema.get(outcome, {}), definitions, label)
    if isinstance(value, dict):
        if any(key not in value for key in schema.get("required", ())):
            fail("required")
        properties = schema.get("properties", {})
        if schema.get("additionalProperties") is False and value.keys() - properties.keys():
            fail("additionalProperties")
        for key, subschema in properties.items():
            if key in value:
                _schema_check(value[key], subschema, definitions, f"{label}.{key}")
    if isinstance(value, list):
        if not schema.get("minItems", 0) <= len(value) <= schema.get("maxItems", len(value)):
            fail("item count")
        if "items" in schema:
            for index, item in enumerate(value):
                _schema_check(item, schema["items"], definitions, f"{label}[{index}]")
    if isinstance(value, str):
        if not schema.get("minLength", 0) <= len(value) <= schema.get("maxLength", len(value)):
            fail("string length")
        if "pattern" in schema and not re.search(schema["pattern"], value):
            fail("pattern")
    if type(value) is int and "minimum" in schema and value < schema["minimum"]:
        fail("minimum")


def _validate_schema(value, name):
    schema = json.loads((SCHEMA_DIR / name).read_text(encoding="utf-8"))
    _schema_check(value, schema, schema["$defs"], name)


def absolute_path(value):
    path = Path(value)
    if (not path.is_absolute() or value.startswith(("//", "\\\\"))
            or ".." in path.parts or any(ord(char) < 32 for char in value)):
        raise ProtocolError("expected a local absolute path")
    if os.name == "nt":
        if not re.fullmatch(r"[A-Za-z]:", path.drive) or any(":" in part for part in path.parts[1:]):
            raise ProtocolError("expected a local drive path without a stream name")
    return path


def repo_path(value):
    if len(value) > 1024 or any(char in value for char in '\\:?#%<>"|*'):
        raise ProtocolError("invalid repository path")
    if any(unicodedata.category(char) in ("Cc", "Cf", "Cs") for char in value):
        raise ProtocolError("invalid repository path")
    for part in value.split("/"):
        if (not part or part.endswith((".", " ")) or part.casefold() == ".git"
                or WINDOWS_DEVICE.fullmatch(part.split(".")[0].rstrip(" "))):
            raise ProtocolError("invalid repository path")
    return value


def _uri_path(uri):
    if re.search(r"%(?![0-9a-f]{2})|%(?:2f|5c)", uri, re.I):
        raise ProtocolError("invalid repository URI encoding")
    try:
        return repo_path(unquote(uri, errors="strict"))
    except UnicodeError as exc:
        raise ProtocolError("invalid repository URI encoding") from exc


def _portable_name(name):
    return unicodedata.normalize("NFC", name).casefold()


def _read_manifest(raw):
    value = decode_json(raw)
    if type(value) is not dict or value.keys() != {"files"} or type(value["files"]) is not dict:
        raise ProtocolError("invalid standalone manifest")
    files = value["files"]
    portable_names = set()
    for name, entry in files.items():
        key = _portable_name(repo_path(name))
        if key in portable_names or type(entry) is not dict or entry.keys() != {"sha256", "lines", "bytes"}:
            raise ProtocolError("invalid manifest entry or case collision")
        portable_names.add(key)
        digest, lines, size = entry["sha256"], entry["lines"], entry["bytes"]
        if (not isinstance(digest, str) or not SHA256.fullmatch(digest)
                or type(lines) is not int or type(size) is not int
                or not 0 <= lines <= size or bool(lines) != bool(size)):
            raise ProtocolError("invalid manifest digest or line count")
    # Each directory prefix has a single portable spelling and cannot also be a file.
    directories = {}
    for name in files:
        parts = name.split("/")
        for index in range(1, len(parts)):
            prefix = "/".join(parts[:index])
            key = _portable_name(prefix)
            if key in portable_names or directories.setdefault(key, prefix) != prefix:
                raise ProtocolError("manifest directory collision")
    return files


def _file_inventory(path, extent):
    decoder = codecs.getincrementaldecoder("utf-8")()
    digest = hashlib.sha256()
    size, lines, last_byte = 0, 0, b""
    with path.open("rb") as stream:
        while chunk := stream.read(64 * 1024):
            size += len(chunk)
            if size > extent:
                raise ProtocolError("scan copy grew while hashing")
            decoder.decode(chunk)
            digest.update(chunk)
            lines += chunk.count(b"\n")
            last_byte = chunk[-1:]
    decoder.decode(b"", final=True)
    return {"sha256": digest.hexdigest(), "bytes": size,
            "lines": lines + int(bool(last_byte) and last_byte != b"\n")}


def _verify_worktree(root, files):
    remaining = set(files)
    expected_directories = {parent.as_posix() for name in files
                            for parent in Path(name).parents if parent != Path(".")}

    def walk(directory, prefix=""):
        metadata = directory.lstat()
        if is_link(metadata) or not stat.S_ISDIR(metadata.st_mode):
            raise ProtocolError("scan copy contains an unsafe directory")
        with os.scandir(directory) as children:
            for child in children:
                name = repo_path(prefix + child.name)
                # Windows DirEntry's cached stat may report st_nlink=0.
                entry = Path(child.path).lstat()
                if is_link(entry):
                    raise ProtocolError("scan copy contains a link or reparse point")
                if stat.S_ISDIR(entry.st_mode):
                    if name not in expected_directories:
                        raise ProtocolError("scan copy contains an unmanifested directory")
                    walk(Path(child.path), name + "/")
                    continue
                if name not in remaining or not stat.S_ISREG(entry.st_mode) or entry.st_nlink != 1:
                    raise ProtocolError("scan copy contains an unmanifested or non-regular file")
                expected = files[name]
                if entry.st_size != expected["bytes"]:
                    raise ProtocolError("scan copy is inconsistent with candidate manifest")
                if _file_inventory(Path(child.path), expected["bytes"]) != expected:
                    raise ProtocolError("scan copy is inconsistent with candidate manifest")
                remaining.remove(name)

    try:
        walk(root)
    except (OSError, UnicodeError, RecursionError) as exc:
        raise ProtocolError("could not verify the UTF-8 scan copy") from exc
    if remaining:
        raise ProtocolError("scan copy is missing manifested files")


@dataclass(frozen=True)
class ScanInput:
    request: dict
    base: dict
    candidate: dict
    policy_sha256: str


def validate_input(request, patch_path=None):
    _validate_schema(request, "request.v1.json")
    kind = request["artifact"]["kind"]
    artifact = absolute_path(request["artifact"]["path"])
    if kind == "diff" and patch_path is not None and patch_path != artifact:
        raise ProtocolError("diff request and supplied patch disagree")
    if kind == "worktree" and patch_path is None:
        raise ProtocolError("worktree request requires the sealed patch alongside the scan copy")
    patch = read_file(artifact if kind == "diff" else patch_path, MAX_PATCH_BYTES, "sealed patch")
    base = read_file(absolute_path(request["base_manifest_path"]), MAX_CONTROL_BYTES, "base manifest")
    candidate = read_file(absolute_path(request["candidate_manifest_path"]), MAX_CONTROL_BYTES,
                          "candidate manifest")
    policy = read_file(absolute_path(request["policy"]["config_path"]), MAX_CONTROL_BYTES, "policy")
    digest = compute_input_digest(kind, sha256(patch), sha256(base), sha256(candidate))
    if digest != request["input_digest"]:
        raise ProtocolError("request input digest does not match sealed bytes")
    base_files, candidate_files = _read_manifest(base), _read_manifest(candidate)
    if kind == "worktree":
        _verify_worktree(artifact, candidate_files)
    return ScanInput(request, base_files, candidate_files, sha256(policy))


def _position(artifact, region, manifest):
    name = _uri_path(artifact["uri"])
    if name not in manifest:
        raise ProtocolError("location is absent from its side of the manifest")
    if region is None:
        return {"path": name, "start_line": None, "end_line": None}
    start, end = region["startLine"], region.get("endLine", region["startLine"])
    if not start <= end <= manifest[name]["lines"]:
        raise ProtocolError("region is reversed or outside its file")
    if (start == end and "endColumn" in region
            and region["endColumn"] < region.get("startColumn", 1)):
        raise ProtocolError("region columns are reversed")
    return {"path": name, "start_line": start, "end_line": end}


@dataclass(frozen=True)
class Report:
    report_sha256: str
    coverages: tuple
    findings: tuple
    failed: bool
    diagnostics: tuple

    @property
    def blocked(self):
        return self.failed or any(finding["severity"] in ("critical", "high") for finding in self.findings)


def validate_report(raw, scan_input, expected_module=None):
    if len(raw) > MAX_REPORT_BYTES:
        raise ProtocolError(f"report exceeds {MAX_REPORT_BYTES} bytes")
    document = decode_json(raw)
    _validate_schema(document, "sarif-subset.v1.json")
    if sum(len(run["results"]) for run in document["runs"]) > MAX_FINDINGS:
        raise ProtocolError("too many findings across runs")
    request = scan_input.request
    digest = sha256(raw)
    findings, coverages, diagnostics = [], [], []
    failed = False
    for run in document["runs"]:
        meta, driver = run["properties"], run["tool"]["driver"]
        if meta["input_digest"] != request["input_digest"] or meta["scan_id"] != request["scan_id"]:
            raise ProtocolError("report input digest or scan ID mismatch")
        if expected_module is not None and (
            driver["name"], driver["version"], meta["ruleset_sha256"]
        ) != expected_module:
            raise ProtocolError("report module, version or ruleset mismatch")
        if request["artifact"]["kind"] == "diff" and meta["coverage"] != "diff":
            raise ProtocolError("diff request cannot claim worktree coverage")
        coverages.append(meta["coverage"])
        invocation_failed = False
        for invocation in run.get("invocations", []):
            notifications = invocation.get("toolExecutionNotifications", [])
            if invocation["executionSuccessful"] is False and not notifications:
                raise ProtocolError("failed invocation requires a notification")
            invocation_failed |= (invocation["executionSuccessful"] is False or any(
                item.get("level", "warning") == "error" for item in notifications))
            diagnostics.extend(notifications)
        errors = meta.get("errors", [])
        if meta["status"] == "complete" and errors:
            raise ProtocolError("complete status contradicts errors")
        if meta["status"] == "error" and not (errors or invocation_failed):
            raise ProtocolError("error status requires errors or a failed invocation")
        failed |= meta["status"] == "error" or invocation_failed
        rule_ids = [rule["id"] for rule in driver["rules"]]
        known_rules = set(rule_ids)
        if len(known_rules) != len(rule_ids):
            raise ProtocolError("duplicate SARIF rule ID")
        for result in run["results"]:
            rule, index = result["ruleId"], result.get("ruleIndex", -1)
            if rule not in known_rules or (index != -1 and (index >= len(rule_ids) or rule_ids[index] != rule)):
                raise ProtocolError("finding does not match a declared rule")
            locations = []
            properties = result.get("properties", {})
            side = properties.get("side", "after")
            level = result.get("level", "warning")
            severity = properties.get("severity", SEVERITY[level])
            if ((severity == "critical" and level != "error")
                    or (severity == "info" and level != "note")):
                raise ProtocolError("severity contradicts effective level")
            for location in result["locations"]:
                physical = location["physicalLocation"]
                manifest = scan_input.base if side == "before" else scan_input.candidate
                position = _position(physical["artifactLocation"], physical.get("region"), manifest)
                locations.append({**position, "side": side})
            remediations = []
            if result.get("properties", {}).get("remediation"):
                remediations.append(result["properties"]["remediation"])
            for fix in result.get("fixes", []):
                remediations.append(fix["description"]["text"])
                for change in fix["artifactChanges"]:
                    for replacement in change["replacements"]:
                        _position(change["artifactLocation"], replacement["deletedRegion"], scan_input.candidate)
            findings.append({
                "id": f"{digest}:{len(findings) + 1}",
                "rule_id": rule,
                "module": driver["name"],
                "severity": severity,
                "message": result["message"]["text"],
                "locations": locations,
                "remediation": remediations or ["無修補指引"],
            })
    return Report(digest, tuple(coverages), tuple(findings), failed, tuple(diagnostics))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--request", type=Path, required=True)
    parser.add_argument("--report", type=Path, required=True)
    parser.add_argument("--patch", type=Path, help="sealed patch for a worktree request")
    args = parser.parse_args()
    try:
        request = decode_json(read_file(args.request, MAX_CONTROL_BYTES, "request"))
        scan_input = validate_input(request, args.patch.resolve() if args.patch else None)
        report = validate_report(read_file(args.report, MAX_REPORT_BYTES, "report"), scan_input)
        verdict = {"verdict": "BLOCKED" if report.blocked else "READY", **asdict(report)}
    except ProtocolError as exc:
        verdict = {"verdict": "BLOCKED", "reason": str(exc)}
    print(json.dumps(verdict, ensure_ascii=True))
    return int(verdict["verdict"] == "BLOCKED")


if __name__ == "__main__":
    raise SystemExit(main())
