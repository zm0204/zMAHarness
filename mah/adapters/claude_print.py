"""Claude Code print-mode Worker profiles."""
import os
from pathlib import Path
from subprocess import TimeoutExpired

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
MISSING_EXECUTABLE = ("找不到 claude 的原生執行檔（.exe）。zMAHarness 不經由 .cmd、.bat、.ps1 轉呼啟動；"
                      "請在本機 TOML 把 claude_command 設成 claude.exe 的絕對路徑。")
TOKEN_FIELDS = ("input_tokens", "output_tokens", "cache_creation_input_tokens", "cache_read_input_tokens")
WRITE_TOOLS = ("Read", "Edit")
WRITE_VERSION_MISMATCH = "Claude CLI 已更新，需重新驗證寫入設定"


def _native_file(path):
    try:
        resolved = Path(path).resolve(strict=True)
    except (OSError, RuntimeError):
        return None
    return resolved if resolved.is_file() and resolved.suffix.lower() == ".exe" else None


def resolve_claude_executable(command):
    """Return the native claude.exe for claude_command, or None. Never runs or parses a shim."""
    if not command:
        return None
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

    def build_write_argv(self, executable, *, model, effort):
        return (str(executable), "-p", "--output-format", "stream-json", "--verbose", "--model", model,
                "--effort", effort, "--restricted", "--strict-mcp-config", "--safe-mode", "--disable-slash-commands",
                "--permission-mode", "acceptEdits", "--permission-prompts", "none", "--no-session-persistence",
                "--tools", ",".join(WRITE_TOOLS))

    def check_write(self, plan):
        try:
            metadata = _json(plan.metadata)
        except (ValueError, RecursionError):
            metadata = None
        if (plan.template != "delegate-implement" or plan.workspace_kind != "disposable_worktree"
                or not isinstance(metadata, dict) or metadata.get("workspace_format") != "directory-v1"):
            raise LedgerError(17, "Claude 寫入只接受 directory-v1 實作快照")
        executable = self.resolve_executable()
        if (not valid_id(TARGET_ID, plan.model) or plan.effort not in self.efforts
                or any(word in plan.model.lower() for word in FORBIDDEN_WORDS)
                or plan.argv != self.build_write_argv(executable, model=plan.model, effort=plan.effort)):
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

    def write_audit(self):
        return ClaudeWriteAudit()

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


class ClaudeWriteAudit:
    """Audit complete JSON lines while the contained Worker is still running."""

    def __init__(self):
        self.pending = b""
        self.initialized = False
        self.failure = None
        self.assistant_text = None
        self.final = None

    def feed(self, data, *, eof=False):
        lines = (self.pending + data).split(b"\n")
        self.pending = b"" if eof else lines.pop()
        for line in lines:
            if line.strip() and self.failure is None:
                self._event(line)

    def _event(self, line):
        try:
            event = _json(line.decode("utf-8-sig"))
        except (ValueError, RecursionError, UnicodeError):
            event = None
        if not isinstance(event, dict):
            self.failure = "schema_invalid" if self.initialized else "claude_profile_mismatch"
            return
        if event.get("type") == "system" and event.get("subtype") == "init":
            tools = event.get("tools")
            if (self.initialized or not isinstance(tools, list) or len(tools) != len(WRITE_TOOLS)
                    or any(name not in tools for name in WRITE_TOOLS) or event.get("permissionMode") != "acceptEdits"
                    or event.get("mcp_servers") != [] or event.get("skills") != []):
                self.failure = "claude_profile_mismatch"
                return
            self.initialized = True
        if self._unauthorized_tool(event):
            self.failure = "command_violation"
        elif not self.initialized:
            self.failure = "claude_profile_mismatch"
        elif event.get("type") == "assistant":
            message = event.get("message")
            content = message.get("content") if isinstance(message, dict) else None
            if isinstance(content, list):
                self.assistant_text = "\n".join(block["text"] for block in content if isinstance(block, dict)
                    and block.get("type") == "text" and isinstance(block.get("text"), str))
        elif event.get("type") == "result":
            self.final = event

    @staticmethod
    def _unauthorized_tool(event):
        pending = [event]
        while pending:
            node = pending.pop()
            if isinstance(node, list):
                pending.extend(node)
            elif isinstance(node, dict):
                if node.get("type") in ("tool_use", "server_tool_use"):
                    if node.get("type") != "tool_use" or node.get("name") not in WRITE_TOOLS:
                        return True
                else:
                    pending.extend(value for key, value in node.items() if key not in ("permission_denials", "input"))
        return False

    @property
    def denials(self):
        denials = (self.final or {}).get("permission_denials")
        return len(denials) if isinstance(denials, list) else 0

    def result_bytes(self):
        if not self.final or self.final.get("subtype") != "success" or self.final.get("is_error") is not False:
            return b""
        text = self.final.get("result") or self.assistant_text
        try:
            return _bytes(_json(text)) if isinstance(text, str) else b""
        except (ValueError, RecursionError, UnicodeError):
            return b""
