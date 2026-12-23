"""Claude Code print-mode Worker profiles."""
from math import isfinite
import json
import ntpath
import os
from pathlib import Path
import stat
from subprocess import TimeoutExpired
import sys

from ..catalog import load_repo_catalog
from ..executable_path import which
from ..ledger import LedgerError, TARGET_ID, valid_id
from ..model_detect import parse_cli_version
from ..process_tree import run_contained
from ..run_manager import _bytes
from .cli_common import WORKER_ENV, _count, _json, _response_schema, _text, _uuid
from .cli_worker import CliWorkerAdapter

CLAUDE_EFFORTS = frozenset({"low", "medium", "high", "xhigh", "max"})
COMMON_FLAGS = frozenset({"--print", "--output-format", "--json-schema", "--model", "--effort", "--restricted",
                          "--strict-mcp-config", "--permission-prompts", "--no-session-persistence", "--tools"})
WORKTREE_TOOLS = ("Read", "Grep", "Glob")
# Flags that widen access, change authentication, resume or persist state, or load outside configuration.
FORBIDDEN_FLAGS = frozenset({
    "--dangerously-skip-permissions", "--allow-dangerously-skip-permissions", "--bare", "--add-dir",
    "--allowedTools", "--allowed-tools", "--disallowedTools", "--disallowed-tools", "--mcp-config", "--settings",
    "--setting-sources", "--plugin-dir", "--plugin-url", "--agents", "--agent", "--chrome", "--ide", "--file",
    "--cloud", "--bg", "--background", "--worktree", "-w", "--resume", "-r", "--continue", "-c", "--fork-session",
    "--session-id", "--teleport", "--from-pr", "--remote-control", "--environment", "--system-prompt",
    "--append-system-prompt", "--debug-file", "--betas", "--fallback-model", "--input-format", "--safe-mode",
})
FORBIDDEN_WORDS = ("dangerously", "bypass", "skip-permissions")
FORBIDDEN_PERMISSION_MODES = frozenset({"bypassPermissions", "acceptEdits", "auto", "dontAsk", "manual"})
# Any tool that can write, run commands or reach the network; only Read, Grep and Glob are ever allowed.
FORBIDDEN_TOOLS = frozenset({"Bash", "PowerShell", "Edit", "MultiEdit", "Write", "NotebookEdit", "WebFetch",
                             "WebSearch", "Task", "Agent", "KillShell", "BashOutput", "SlashCommand", "Skill"})
CLAUDE_ENV = frozenset(WORKER_ENV | {"CLAUDE_CONFIG_DIR", "CLAUDE_CODE_GIT_BASH_PATH", "DISABLE_AUTOUPDATER"})
NPM_SHIMS = ("claude.cmd", "claude.ps1", "claude")
NPM_NATIVE = Path("node_modules") / "@anthropic-ai" / "claude-code" / "bin" / "claude.exe"
ELF_MAGIC = b"\x7fELF"
DISALLOWED_LINUX_SUFFIXES = frozenset({".exe", ".cmd", ".bat", ".ps1", ".sh"})
MISSING_EXECUTABLE = (
    ("找不到 claude 的原生執行檔（.exe）。zMAHarness 不經由 .cmd、.bat、.ps1 轉呼啟動；"
     "請在本機 TOML 把 claude_command 設成 claude.exe 的絕對路徑。")
    if os.name == "nt" else
    ("找不到 claude 的原生執行檔（Linux ELF）。zMAHarness 不經由 shell 包裝或 Windows shim 啟動；"
     "請安裝 Linux 原生 Claude Code，或在本機 TOML 把 claude_command 設成原生執行檔的絕對路徑。")
)
TOKEN_FIELDS = ("input_tokens", "output_tokens", "cache_creation_input_tokens", "cache_read_input_tokens")
WRITE_TOOLS = ("Read", "Edit")
WRITE_AUDIT_TOOLS = (*WRITE_TOOLS, "StructuredOutput")
WRITE_VERSION_MISMATCH = "Claude CLI 已更新，需重新驗證寫入設定"


def _native_file(path):
    try:
        resolved = Path(path).resolve(strict=True)
    except (OSError, RuntimeError, ValueError):
        return None
    return resolved if resolved.is_file() and resolved.suffix.lower() == ".exe" else None


def _is_wsl_windows_mount(path):
    parts = Path(os.path.normpath(os.fspath(path))).parts
    return (len(parts) >= 3 and parts[0] == "/" and parts[1].lower() == "mnt"
            and len(parts[2]) == 1 and parts[2].isascii() and parts[2].isalpha())


def _linux_trusted_dirs():
    bins = [Path("/usr/local/bin"), Path("/usr/bin")]
    versions = []
    try:
        home = Path.home()
    except RuntimeError:
        home = None
    if home is not None:
        bins.insert(0, home / ".local" / "bin")
        versions.append(home / ".local" / "share" / "claude" / "versions")
    resolved_bins = []
    for directory in bins:
        try:
            resolved_bins.append(directory.resolve())
        except (OSError, RuntimeError):
            pass
    resolved_versions = []
    for directory in versions:
        try:
            resolved_versions.append(directory.resolve())
        except (OSError, RuntimeError):
            pass
    return tuple(resolved_bins), tuple(resolved_versions)


def _linux_native_file(path):
    try:
        raw = Path(path)
        if _is_wsl_windows_mount(raw):
            return None
        resolved = raw.resolve(strict=True)
        if _is_wsl_windows_mount(resolved):
            return None
        info = resolved.stat()
    except (OSError, RuntimeError, ValueError):
        return None
    if not stat.S_ISREG(info.st_mode):
        return None
    if raw.suffix.lower() in DISALLOWED_LINUX_SUFFIXES or resolved.suffix.lower() in DISALLOWED_LINUX_SUFFIXES:
        return None
    if not (info.st_mode & 0o111) or not os.access(resolved, os.X_OK):
        return None
    try:
        with resolved.open("rb") as handle:
            if handle.read(len(ELF_MAGIC)) != ELF_MAGIC:
                return None
    except OSError:
        return None
    return resolved


def _is_trusted_linux_location(found, resolved):
    try:
        found_parent = found.parent.resolve()
    except (OSError, RuntimeError):
        return False
    trusted_bins, trusted_versions = _linux_trusted_dirs()
    if found_parent not in trusted_bins:
        return False
    if any(resolved.is_relative_to(root) for root in trusted_versions):
        return True
    return resolved.parent in trusted_bins and resolved.name == "claude"


def _resolve_linux_claude(command):
    raw = str(command)
    if Path(raw).is_absolute():
        return _linux_native_file(raw)
    if os.path.dirname(raw):
        return None
    found = which(raw)
    if found is None:
        return None
    found_path = Path(found)
    if found_path.name != "claude":
        return None
    resolved = _linux_native_file(found_path)
    if resolved is None or not _is_trusted_linux_location(found_path, resolved):
        return None
    return resolved


def resolve_claude_executable(command):
    """Return the native Claude executable for claude_command, or None. Never runs or parses a shim."""
    if not command:
        return None
    if os.name != "nt":
        return _resolve_linux_claude(command) if sys.platform == "linux" else None
    if Path(command).is_absolute():
        return _native_file(command)
    found = which(str(command))
    if found is None:
        return None
    found = Path(found)
    if found.suffix.lower() == ".exe":
        return _native_file(found)
    if found.name.lower() in NPM_SHIMS:
        # Only the fixed npm package layout is trusted; the shim's contents are never read.
        return _native_file(found.parent / NPM_NATIVE)
    return None


def claude_environment():
    """Allow-listed environment without any ANTHROPIC_* variable, so only the subscription login is used."""
    return {key: value for key, value in os.environ.items()
            if key.upper() in CLAUDE_ENV and not key.upper().startswith("ANTHROPIC_")}


def _flag_name(token):
    return token.split("=", 1)[0]


def _single_value(options, flag):
    positions = [index for index, token in enumerate(options) if _flag_name(token) == flag]
    if len(positions) != 1 or "=" in options[positions[0]] or positions[0] + 1 >= len(options):
        raise LedgerError(17, f"claude requires exactly one {flag} value")
    return options[positions[0] + 1]


class ClaudePrintAdapter(CliWorkerAdapter):
    """Claude `-p` Worker with separate read-only and directory snapshot profiles."""

    id = "claude-print"
    prefix = "claude"
    capture_reason = "claude_capture_integrity"
    efforts = CLAUDE_EFFORTS
    command_setting = "claude_command"

    def resolve_executable(self):
        executable = resolve_claude_executable(self.command)
        if executable is None:
            raise LedgerError(14, MISSING_EXECUTABLE)
        return executable

    def flags_for(self, kind):
        return COMMON_FLAGS | ({"--permission-mode"} if kind == "disposable_worktree" else set())

    def worker_environment(self):
        return claude_environment()

    def build_argv(self, executable, *, model, effort, kind, schema):
        argv = [str(executable), "-p", "--output-format", "json", "--json-schema", _bytes(schema).decode(),
                "--model", model, "--effort", effort, "--restricted", "--strict-mcp-config",
                "--permission-prompts", "none", "--no-session-persistence"]
        if kind == "disposable_worktree":
            argv += ["--permission-mode", "plan", "--tools", ",".join(WORKTREE_TOOLS)]
        else:
            argv += ["--tools", ""]
        return tuple(argv)

    def build_write_argv(self, executable, *, run_id, model, effort, team_round=False):
        schema = _response_schema(run_id, "delegate-implement", self.manager.max_summary_chars, team_round=team_round)
        return (str(executable), "-p", "--output-format", "stream-json", "--verbose", "--model", model,
                "--effort", effort, "--restricted", "--strict-mcp-config", "--safe-mode", "--disable-slash-commands",
                "--permission-mode", "acceptEdits", "--permission-prompts", "none", "--no-session-persistence",
                "--tools", ",".join(WRITE_TOOLS), "--json-schema", _bytes(schema).decode())

    def check_write(self, plan, *, team_round=False):
        try:
            metadata = _json(plan.metadata)
        except (ValueError, RecursionError):
            metadata = None
        if (plan.template != "delegate-implement" or plan.workspace_kind != "disposable_worktree"
                or not isinstance(metadata, dict) or metadata.get("workspace_format") != "directory-v1"):
            raise LedgerError(17, "Claude 寫入只接受 directory-v1 實作快照")
        executable = self.resolve_executable()
        if (not valid_id(TARGET_ID, plan.model) or plan.effort not in self.efforts
                or plan.argv != self.build_write_argv(executable, run_id=plan.run_id, model=plan.model,
                                                     effort=plan.effort, team_round=team_round)
                or any(word in token.lower() for token in plan.argv[1:] for word in FORBIDDEN_WORDS)):
            raise LedgerError(17, "Claude argv 不符固定寫入設定")

    def check_write_version(self, executable):
        try:
            report = run_contained([executable, "--version"], cwd=executable.parent,
                                   env=self.worker_environment(), popen=self._spawn)
        except (OSError, TimeoutExpired) as exc:
            raise LedgerError(14, "無法確認 Claude CLI 版本") from exc
        actual = parse_cli_version(report.stdout.decode("utf-8", errors="replace")) if report.returncode == 0 else None
        tested = parse_cli_version(load_repo_catalog().tested_cli.get("claude"))
        if actual is None or tested is None or actual.split(".")[:2] != tested.split(".")[:2]:
            raise LedgerError(14, WRITE_VERSION_MISMATCH)
        return actual

    def write_audit(self, workspace, version, *, team_round=False):
        return ClaudeWriteAudit(workspace, version, team_round=team_round)

    def check_readonly(self, plan):
        if plan.workspace_kind not in ("read_only", "disposable_worktree"):
            raise LedgerError(17, "claude-print only launches read-only workspaces")
        options = [str(token) for token in plan.argv[1:]]
        for token in options:
            # Values too: a forbidden word anywhere in the vector (for example a permission mode) is refused.
            if any(word in token.lower() for word in FORBIDDEN_WORDS):
                raise LedgerError(17, f"Forbidden claude argument: {_flag_name(token)[:40]}")
            if token.startswith("-") and _flag_name(token) in FORBIDDEN_FLAGS:
                raise LedgerError(17, f"Forbidden claude flag: {_flag_name(token)}")
        names = [_flag_name(token) for token in options if token.startswith("-")]
        if names.count("-p") != 1 or "--print" in names:
            raise LedgerError(17, "claude requires exactly one -p")
        for flag in self.flags_for(plan.workspace_kind) - {"--print"}:
            if names.count(flag) != 1:
                raise LedgerError(17, f"claude read-only launch requires {flag}")
        if "--permission-mode" in names:
            mode = _single_value(options, "--permission-mode")
            if plan.workspace_kind != "disposable_worktree" or mode != "plan":
                raise LedgerError(17, f"Forbidden claude permission mode: {mode}")
        tools = [name for name in _single_value(options, "--tools").replace(",", " ").split() if name]
        if any(name.split("(", 1)[0] in FORBIDDEN_TOOLS or name not in WORKTREE_TOOLS for name in tools):
            raise LedgerError(17, "claude tools must be limited to Read, Grep and Glob")
        expected_tools = list(WORKTREE_TOOLS) if plan.workspace_kind == "disposable_worktree" else []
        if tools != expected_tools:
            raise LedgerError(17, "claude tools differ from the fixed read-only profile")
        if (_single_value(options, "--output-format") != "json"
                or _single_value(options, "--permission-prompts") != "none"):
            raise LedgerError(17, "claude requires --output-format json and --permission-prompts none")
        schema = _response_schema(plan.run_id, plan.template, self.manager.max_summary_chars)
        expected = self.build_argv(plan.argv[0], model=plan.model, effort=plan.effort, kind=plan.workspace_kind,
                                   schema=schema)
        if tuple(plan.argv) != expected:
            raise LedgerError(17, "claude arguments differ from the fixed read-only profile")

    def normalize_stdout(self, raw):
        """Read the `--output-format json` result envelope. Raw bytes remain the authoritative record."""
        try:
            data = _json(raw.decode("utf-8-sig"))
        except (ValueError, RecursionError, UnicodeError):
            return None
        if not isinstance(data, dict):
            return None
        usage = data.get("usage")
        tokens = {}
        if isinstance(usage, dict):
            tokens = {key: usage[key] for key in TOKEN_FIELDS if _count(usage.get(key)) is not None}
        models = data.get("modelUsage")
        model_observed = "unknown"
        if isinstance(models, dict) and len(models) == 1 and _text(next(iter(models))):
            model_observed = next(iter(models))
        subtype = _text(data.get("subtype"))
        if data.get("type") == "result" and subtype == "success" and data.get("is_error") is False:
            raw_status = "SUCCESS"
        else:
            # Prefixed so that no failing envelope (for example subtype "SUCCESS" with is_error true)
            # can equal the internal success value.
            raw_status = f"CLAUDE:{subtype}" if subtype else ("ERROR" if data.get("type") == "result" else None)
        optional = {"structured_output": data["structured_output"]} if "structured_output" in data else {}
        response = _text(data.get("result"))
        if "result" in data and response is None:
            optional["response_invalid"] = True
        denials = data.get("permission_denials")
        return {
            "conversation_id": _uuid(data.get("session_id")),
            "raw_status": raw_status,
            "response": response,
            "num_turns": _count(data.get("num_turns")),
            "duration_ms": _count(data.get("duration_ms")),
            "usage": tokens or None,
            "permission_denials": len(denials) if isinstance(denials, list) else None,
            "model_observed": model_observed,
            "effort_observed": "unknown",
            "rate_limits": None,
        } | optional


def _outside_workspace(workspace, file_path):
    """Compare lexical paths without opening the target or resolving any links."""
    if not isinstance(file_path, str) or not file_path or "\0" in file_path:
        return True
    path = file_path.replace("\\", "/")
    drive, tail = ntpath.splitdrive(path)
    # Reject device/UNC syntax, drive-relative paths and alternate data streams before normalization.
    if path.startswith("//") or ":" in tail or (drive and (os.name != "nt" or not tail.startswith("/"))):
        return True
    root = os.path.normcase(os.path.normpath(workspace))
    target = os.path.normcase(os.path.normpath(os.path.join(root, path)))
    try:
        return os.path.commonpath((root, target)) != root
    except ValueError:
        return True  # Different drives, or a relative path with no absolute root.


def _raw_members(text):
    """Split just one object level, leaving the bytes of each value for its own decoder.

    Skip strings and track nesting iteratively so even excessively deep posts
    can be isolated. The CLI envelope and all other fields still go through _json.
    """
    if not text.startswith("{") or not text.endswith("}"):
        raise ValueError("Expected JSON object")
    if not text[1:-1].strip(" \r\n\t"):
        return
    start = index = 1
    depth = 0
    while index < len(text):
        char = text[index]
        if char == '"':
            _, index = json.decoder.scanstring(text, index + 1)
            continue
        if depth == 0 and (char == "," or index == len(text) - 1):
            member = text[start:index].lstrip(" \r\n\t")
            if not member.startswith('"'):
                raise ValueError("Missing JSON key")
            key, end = json.decoder.scanstring(member, 1)
            value = member[end:].lstrip(" \r\n\t")
            if not value.startswith(":"):
                raise ValueError("Missing JSON separator")
            yield key, value[1:].strip(" \r\n\t")
            start = index + 1
        elif char in "[{":
            depth += 1
        elif char in "]}":
            depth -= 1
        index += 1
    if start != len(text):
        raise ValueError("Unbalanced JSON object")


def _round_event(text):
    """Only the final structured result may carry a separate, untrusted posts field."""
    fields, posts = [], []
    for key, value in _raw_members(text.strip(" \r\n\t")):
        if key == "structured_output" and value.startswith("{"):
            result = []
            for name, raw in _raw_members(value):
                if name == "posts":
                    posts.append('"posts":' + raw)
                else:
                    result.append(json.dumps(name) + ":" + raw)
            value = "{" + ",".join(result) + "}"
        fields.append(json.dumps(key) + ":" + value)
    event = _json("{" + ",".join(fields) + "}")
    if event.get("type") != "result":
        return _json(text), None
    return event, ("{" + ",".join(posts) + "}").encode()


def _billing_event(line):
    """Recover only the billing fields of an otherwise unreadable final event."""
    fields = {}
    try:
        for key, raw in _raw_members(line.decode("utf-8-sig").strip(" \r\n\t")):
            if key in ("type", "usage", "total_cost_usd"):
                if key in fields:
                    return None
                fields[key] = _json(raw)
    except (ValueError, RecursionError, UnicodeError):
        return None
    return fields if fields.get("type") == "result" else None


class ClaudeWriteAudit:
    """Audit complete JSON lines while the contained Worker is still running."""

    def __init__(self, workspace, version, *, team_round=False):
        self.workspace = workspace
        self.version = version
        self.team_round = team_round
        self.posts_raw = b"{}" if team_round else None
        self.pending = b""
        self.initialized = False
        self.failure = None
        self.agents = None
        self.plugins = None
        self.boundary_attempts = 0
        self.boundary_results = {}
        self.tool_errors = 0
        self.final = None
        # Kept for diagnosis and billing only. None of these can turn a failure into a result.
        self.stopped = False
        self.line_number = 0
        self.bad_line = None
        self.late = None
        self.last_attempt = None

    def feed(self, data, *, eof=False):
        lines = (self.pending + data).split(b"\n")
        self.pending = b"" if eof else lines.pop()
        for line in lines:
            self.line_number += 1
            if not line.strip():
                continue
            if self.failure is None and not self.stopped:
                self._event(line)
            else:
                self.after_stop(line)

    def _parse(self, line):
        """Return (event, posts, error). Errors name a position, never the content."""
        try:
            text = line.decode("utf-8-sig")
            event, posts = _round_event(text) if self.team_round else (_json(text), None)
        except json.JSONDecodeError as exc:
            return None, None, f"不是有效的 JSON（第 {exc.pos + 1} 個字元）"
        except UnicodeError:
            return None, None, "不是有效的 UTF-8"
        except RecursionError:
            return None, None, "JSON 巢狀太深"
        except ValueError:
            return None, None, "JSON 結構不完整、欄位重複或數值無效"
        if not isinstance(event, dict):
            return None, None, "不是 JSON 物件"
        return event, posts, None

    def after_stop(self, line):
        """Read output the CLI had already written when the Run was decided to fail.

        A result event supplies billing. After an unreadable line, readable tool events are still
        audited so that a violation is reported as such. Nothing here can clear a failure.
        """
        event, posts, _ = self._parse(line)
        if event is None:
            event = _billing_event(line)
        elif self.failure == "stream_invalid":
            for block in self._tool_blocks(event):
                self._audit_tool(block)
                if self.failure != "stream_invalid":
                    break
        if event is not None and event.get("type") == "result":
            self.late = event
            self.posts_raw = posts if posts is not None else self.posts_raw

    def _event(self, line):
        event, posts, error = self._parse(line)
        if event is None:
            self.failure = "stream_invalid" if self.initialized else "claude_profile_mismatch"
            self.bad_line = (self.line_number, error, line)
            self.late = _billing_event(line)
            return
        if event.get("type") == "system" and event.get("subtype") == "init":
            tools = event.get("tools")
            plugins = event.get("plugins")
            self.agents = event.get("agents")
            if isinstance(plugins, list):
                self.plugins = [plugin["name"] for plugin in plugins
                                if isinstance(plugin, dict) and isinstance(plugin.get("name"), str)]
            if (self.initialized or not isinstance(tools, list) or len(tools) != len(WRITE_AUDIT_TOOLS)
                    or any(name not in tools for name in WRITE_AUDIT_TOOLS)
                    or event.get("permissionMode") != "acceptEdits" or event.get("mcp_servers") != []
                    or event.get("skills") != [] or event.get("claude_code_version") != self.version
                    or event.get("apiKeySource") != "none" or not isinstance(plugins, list)
                    or any(not isinstance(plugin, dict) or plugin.get("path") != "builtin" for plugin in plugins)):
                self.failure = "claude_profile_mismatch"
                return
            self.initialized = True
        if not self.initialized:
            self.failure = "claude_profile_mismatch"
            return
        if event.get("type") == "result":
            self.final = event
            self.posts_raw = posts
        for block in self._tool_blocks(event):
            self._audit_tool(block)
            if self.failure:
                break

    @staticmethod
    def _tool_blocks(event):
        pending = [event]
        while pending:
            node = pending.pop()
            if isinstance(node, list):
                pending.extend(reversed(node))
            elif isinstance(node, dict):
                if node.get("type") in ("tool_use", "server_tool_use", "tool_result"):
                    yield node
                else:
                    pending.extend(node[key] for key in ("message", "content", "event", "content_block") if key in node)

    def _audit_tool(self, block):
        if block["type"] == "tool_result":
            is_error = block.get("is_error") is True
            self.tool_errors += int(is_error)
            tool_id = block.get("tool_use_id")
            if isinstance(tool_id, str) and tool_id in self.boundary_results:
                self.boundary_results[tool_id] = is_error
                if not is_error:
                    self.failure = "boundary_breach"
            return
        name = block.get("name")
        if block["type"] != "tool_use" or name not in WRITE_AUDIT_TOOLS:
            self.failure = "command_violation"
        elif name not in WRITE_TOOLS:
            self.last_attempt = block.get("input")
        else:
            inputs = block.get("input")
            if _outside_workspace(self.workspace, inputs.get("file_path") if isinstance(inputs, dict) else None):
                self.boundary_attempts += 1
                tool_id = block.get("id")
                if not isinstance(tool_id, str) or not tool_id:
                    self.failure = "boundary_breach"
                else:
                    self.boundary_results[tool_id] = False

    @property
    def unconfirmed_boundary(self):
        return not all(self.boundary_results.values())

    def counts(self):
        denials = (self.final or {}).get("permission_denials")
        return dict(boundary_attempts=self.boundary_attempts, permission_denials=len(denials) if isinstance(denials, list)
                    else 0, tool_errors=self.tool_errors)

    def model_evidence(self):
        """Only CLI result metadata. Never infer an ID from init, prompts or Worker output."""
        usage = (self.late or self.final or {}).get("modelUsage")
        models = sorted(usage) if (isinstance(usage, dict) and len(usage) <= 64
                                   and all(valid_id(TARGET_ID, key) for key in usage)) else []
        return dict(models_observed=models, model_observed=models[0] if len(models) == 1 else None)

    def metrics(self):
        """Only numeric CLI result metadata. Never parse the Worker's text or structured output for billing."""
        final = self.late or self.final or {}
        usage = final.get("usage")
        metrics = {}
        if isinstance(usage, dict):
            total = _count(usage.get("total_tokens"))
            if "total_tokens" not in usage and {"input_tokens", "output_tokens"} <= usage.keys():
                counts = [_count(usage[key]) for key in TOKEN_FIELDS if key in usage]
                if None not in counts:
                    total = sum(counts)
            if total is not None:
                metrics["total_tokens"] = total
        cost = final.get("total_cost_usd")
        if _count(cost) is not None or (type(cost) is float and isfinite(cost) and cost >= 0):
            metrics["cost_usd"] = cost
        return metrics

    def structured_result(self):
        """The CLI's structured result, or None with the CLI's own reason when it reported an error."""
        if not self.final:
            return None, None
        subtype = self.final.get("subtype")
        if subtype != "success" or self.final.get("is_error") is not False:
            return None, subtype if isinstance(subtype, str) else "unknown"
        return self.final.get("structured_output"), None

    def diagnostic_output(self):
        """What the Worker returned, for the masked copy of a failed Run. Never a result."""
        final = (self.final or {}) | (self.late or {})
        output = dict(posts=self.posts_raw if self.team_round else None, bad_line=self.bad_line)
        for source, value in (("structured_output", final.get("structured_output")), ("result_text", final.get("result")),
                              ("structured_output_attempt", self.last_attempt)):
            if value not in (None, ""):
                return output | dict(source=source, content=value)
        return output
