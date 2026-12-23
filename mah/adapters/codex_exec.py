"""GPT Worker through the official Codex CLI (`codex exec`), with every Codex tool disabled.

Read-only analysis takes a Context-Bundle. Implementation (joint and team cards only) is by proposal: the
same tool-free launch gets the approved files in its prompt and returns edits, which mah applies.
"""
from copy import copy
from hashlib import sha256
import json
import os
from pathlib import Path
import re
from ..executable_path import which
import subprocess
from tempfile import TemporaryDirectory

from .. import proposal, worker_result
from ..context_bundle import bundle_manifest
from ..ledger import DELEGATE_TEMPLATE, READ_ONLY_TEMPLATES, TARGET_ID, LedgerError, _team_kind, valid_id
from ..model_detect import parse_cli_version
from ..run_manager import _bytes, _read
from .cli_common import (InvocationPlan, JSON_TYPES, STRICT_UNSUPPORTED, WORKER_ENV, _count, _json,  # noqa: F401
                         _raw_members, _response_schema, _text, _uuid, strict_output_schema)
from .cli_worker import STRUCTURED_OUTPUT_CONFLICT, CliWorkerAdapter
from . import codex_probe

CODEX_EFFORTS = frozenset({"low", "medium", "high", "xhigh"})
# Required disables even if the installed CLI reports that they default to false.
DISABLED_FEATURES = (
    "shell_tool", "unified_exec", "unified_exec_tty", "shell_snapshot", "computer_use", "browser_use",
    "browser_use_external", "browser_use_full_cdp_access", "in_app_browser", "apps", "plugins", "remote_plugin",
    "hooks", "multi_agent", "multi_agent_v2", "memories", "image_generation", "view_image",
    "skill_mcp_dependency_install", "tool_suggest", "skill_search", "sleep_tool", "goals", "code_mode",
    "code_mode_only", "code_mode_host", "standalone_web_search", "request_permissions_tool",
)
# Fixed `-c key=value` overrides (values are TOML). model_reasoning_effort is added per run.
FIXED_CONFIG = (
    ("approval_policy", '"never"'),
    ("web_search", '"disabled"'),
    ("skills.include_instructions", "false"),
    ("orchestrator.skills.enabled", "false"),
    ("tools.update_plan.enabled", "false"),
    ("tools.experimental_request_user_input.enabled", "false"),
    ("project_doc_max_bytes", "0"),
    ("agents.enabled", "false"),
)
ALLOWED_CONFIG_KEYS = frozenset({"model_reasoning_effort", *(key for key, _ in FIXED_CONFIG)})
FORBIDDEN_WORDS = ("dangerously", "bypass", "approve-for-me")
FORBIDDEN_FLAGS = frozenset({"--add-dir", "--worktree", "--oss", "--local-provider", "-p", "--profile", "-i",
                             "--image", "--thread-source", "--enable", "--approve-for-me", "--trust",
                             "--cyber-access-program"})
FORBIDDEN_SUBCOMMANDS = frozenset({"resume", "fork", "review"})
SCHEMA_FILE = "codex.output-schema.json"
LAST_MESSAGE_FILE = "codex.last-message.json"
CODEX_ENV = frozenset(WORKER_ENV | {"CODEX_HOME"})
NPM_SHIMS = ("codex.cmd", "codex.ps1", "codex")
NPM_NATIVE = tuple(Path("node_modules") / "@openai" / "codex" / "node_modules" / "@openai" / package / "vendor"
                   / triple / "bin" / "codex.exe"
                   for package, triple in (("codex-win32-x64", "x86_64-pc-windows-msvc"),
                                           ("codex-win32-arm64", "aarch64-pc-windows-msvc")))
MISSING_EXECUTABLE = ("找不到 codex 的原生執行檔（.exe）。zMAHarness 不經由 .cmd、.bat、.ps1 轉呼啟動；"
                      "請在本機 TOML 把 codex_command 設成 codex.exe 的絕對路徑。")
WORKTREE_REFUSED = ("codex-exec only supports Context-Bundle: Codex reads files only through its shell or code "
                    "tools, and its read-only sandbox can read the whole disk, so the reading scope cannot be bound "
                    "to a Disposable Worktree. Use Context-Bundle or another Worker.")
TEMPLATE_REFUSED = ("codex-exec only runs read-only analysis (review, second-opinion, research); "
                    "{template} is refused because every Codex tool is disabled and the Worker never writes files.")
# `codex exec --json` item types that are not tool calls. `error` is a CLI notice (the smoke shows
# "Code Mode is unavailable"). Tool items in 0.154.0: command_execution, file_change, mcp_tool_call,
# collab_tool_call, web_search, todo_list.
NON_TOOL_ITEMS = frozenset({"agent_message", "reasoning", "error"})
TOOL_ITEM_OBSERVED = "codex_tool_item_observed"


def _native_file(path):
    try:
        resolved = Path(path).resolve(strict=True)
    except (OSError, RuntimeError):
        return None
    return resolved if resolved.is_file() and resolved.suffix.lower() == ".exe" else None


def resolve_codex_executable(command):
    """Return the native codex.exe for codex_command, or None. Never runs or parses a shim."""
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
        # Only the fixed npm package layouts are trusted; the shim's contents are never read.
        return next((native for native in (_native_file(found.parent / layout) for layout in NPM_NATIVE) if native),
                    None)
    return None


def codex_environment():
    """Allow-listed environment: no OPENAI_* and no CODEX_* except CODEX_HOME (where the login lives)."""
    environment = {}
    for key, value in os.environ.items():
        upper = key.upper()
        if upper not in CODEX_ENV or upper.startswith("OPENAI_"):
            continue
        if upper.startswith("CODEX_") and upper != "CODEX_HOME":
            continue
        environment[key] = value
    return environment


def _flag_name(token):
    return token.split("=", 1)[0]


def _values(options, flag):
    return [options[index + 1] for index, token in enumerate(options[:-1]) if token == flag]


class CodexExecAdapter(CliWorkerAdapter):
    """Read-only `codex exec` Worker gated by the CLI's actual tool declarations."""

    id = "codex-exec"
    prefix = "codex"
    capture_reason = "codex_capture_integrity"
    efforts = CODEX_EFFORTS
    command_setting = "codex_command"
    # The -o file is the structured result; agreement with the JSONL message is checked in _classify.
    check_response_agreement = False
    output_files = (LAST_MESSAGE_FILE,)
    write_label = "Codex"
    # The prompt repeats project files the sealed snapshot already holds; only its hash is recorded.
    transient_prompt = True
    # Set on a per-dispatch copy only (_bind_write): the temporary directory, round kind and preflight.
    write_folder = None
    write_round = False
    write_preflight = None

    def resolve_executable(self):
        executable = resolve_codex_executable(self.command)
        if executable is None:
            raise LedgerError(14, MISSING_EXECUTABLE)
        return executable

    def flags_for(self, kind):
        return {"--json", "--color", "--sandbox", "--ephemeral", "--ignore-user-config", "--ignore-rules",
                "--strict-config", "--skip-git-repo-check", "--cd", "--model", "--config", "--disable",
                "--output-schema", "--output-last-message"}

    def worker_environment(self):
        return codex_environment()

    def probe(self, *, cwd=None):
        """Run only --version and `exec --help`; the exec flags are listed only there."""
        try:
            exe = self.resolve_executable()
            reports = [subprocess.run([str(exe), *option], stdin=subprocess.DEVNULL, capture_output=True,
                                      shell=False, cwd=cwd, env=self.worker_environment(), timeout=20)
                       for option in (("--version",), ("exec", "--help"))]
        except (OSError, ValueError, LedgerError, subprocess.TimeoutExpired):
            return {"available": False, "cli_version": None, "flags": set()}
        version = reports[0].stdout.decode("utf-8", errors="replace").strip()
        help_text = b"\n".join((reports[1].stdout, reports[1].stderr)).decode("utf-8", errors="replace")
        return {"available": bool(version) and all(report.returncode == 0 for report in reports),
                "cli_version": version or None, "flags": set(self.flag_pattern.findall(help_text))}

    def prepare_invocation(self, *, run_id, repo_root, template, model, effort, task, workspace,
                           worktree_root, timeout_s, requirements):
        if template not in READ_ONLY_TEMPLATES:
            raise LedgerError(17, TEMPLATE_REFUSED.format(template=template))
        if isinstance(task, bytes) and bundle_manifest(task) is None:
            raise LedgerError(17, WORKTREE_REFUSED)
        return super().prepare_invocation(
            run_id=run_id, repo_root=repo_root, template=template, model=model, effort=effort, task=task,
            workspace=workspace, worktree_root=worktree_root, timeout_s=timeout_s, requirements=requirements)

    def invocation_profile(self, plan):
        executable = Path(plan.argv[0])
        # No version pin: an upgraded CLI is accepted only if the feature and tool probes still pass.
        version = codex_probe.client_version(_json(plan.metadata)["cli_version"])
        environment = self.worker_environment()
        configs = [token for value in _values(plan.argv, "-c") for token in ("-c", value)]
        try:
            codex_probe.verify_no_system_overrides()
            executable_digest = codex_probe.file_sha256(executable)
            disabled, states = codex_probe.feature_profile(executable, configs, DISABLED_FEATURES, environment)
            if "code_mode_host" not in disabled:
                # Without the CLI boolean override, a nested disable_in_process_fallback could survive.
                codex_probe.refuse("code_mode_host must be in the dynamic disable list")
            model_cache, provenance = codex_probe.fresh_subscription_model(
                executable, plan.model, environment, version, plan.cwd)
            codex_probe.verify_subscription(executable, configs, environment, plan.cwd)
            profile_inputs = {
                "disabled_features": list(disabled), "effective_features": states,
                "code_mode_host": states["code_mode_host"][1],
                # CLI --disable passes features.code_mode_host=false (a boolean);
                # the resolver ignores the nested field for the boolean variant.
                # https://github.com/openai/codex/blob/rust-v0.169.0/codex-rs/core/src/config/mod.rs#L2844-L2875
                "disable_in_process_fallback": "code_mode_host" not in disabled,
            }
            profile = {**profile_inputs, "model_metadata": provenance}
            canonical_argv = self.build_argv(
                "<codex.exe>", model=plan.model, effort=plan.effort, kind=plan.workspace_kind,
                schema=None, directory="<run>", cwd="<workspace>", disabled_features=disabled)
            key = {
                "executable_sha256": executable_digest, "model": plan.model, "effort": plan.effort,
                "profile_sha256": sha256(_bytes([canonical_argv, profile_inputs])).hexdigest(),
                "model_metadata_sha256": provenance["source_cache_sha256"],
                "model_entry_sha256": provenance["model_entry_sha256"],
            }
            argv = self.build_argv(executable, model=plan.model, effort=plan.effort, kind=plan.workspace_kind,
                                   schema=None, directory=plan.stdin_file.parent, cwd=plan.cwd,
                                   disabled_features=disabled)
            schema = self.invocation_files(run_id=plan.run_id, template=plan.template)[SCHEMA_FILE]
            observation = codex_probe.cached_declarations(
                self.manager.database.parent, key,
                lambda: codex_probe.capture_declarations(
                    argv, schema, model_cache, environment, plan.model,
                    profile["code_mode_host"], profile["disable_in_process_fallback"]),
            )
            _, current = codex_probe.subscription_model(plan.model, self.worker_environment(), version)
            if current != provenance or codex_probe.file_sha256(executable) != executable_digest:
                codex_probe.refuse("executable or model metadata changed during preflight")
            return {**profile, "tool_probe": observation}
        except OSError:
            codex_probe.refuse("could not read or seal Codex preflight evidence")

    def invocation_mismatch(self):
        return LedgerError(17, "codex-exec launch evidence differs from the prepared invocation")

    def argv_context(self, *, run_id, directory, cwd, profile=None):
        return {"directory": directory, "cwd": cwd,
                "disabled_features": DISABLED_FEATURES if profile is None else profile["disabled_features"]}

    def invocation_files(self, *, run_id, template):
        if template == DELEGATE_TEMPLATE:
            schema = _response_schema(run_id, template, self.manager.max_summary_chars, team_round=self.write_round)
            schema["properties"]["edits"] = proposal.edits_schema()
            # Strict output needs every property to be required. An empty list means no edits or no posts.
            return {SCHEMA_FILE: _bytes(strict_output_schema(schema | {"required": list(schema["properties"])}))}
        schema = strict_output_schema(_response_schema(run_id, template, self.manager.max_summary_chars))
        return {SCHEMA_FILE: _bytes(schema)}

    def build_argv(self, executable, *, model, effort, kind, schema, directory, cwd,
                   disabled_features=DISABLED_FEATURES):
        if kind != "read_only":
            raise LedgerError(17, WORKTREE_REFUSED)
        argv = [str(executable), "exec", "--json", "--color", "never", "-s", "read-only", "--ephemeral",
                "--ignore-user-config", "--ignore-rules", "--strict-config", "--skip-git-repo-check",
                "-C", str(cwd), "-m", model, "-c", f'model_reasoning_effort="{effort}"']
        for key, value in FIXED_CONFIG:
            argv += ["-c", f"{key}={value}"]
        for feature in disabled_features:
            argv += ["--disable", feature]
        argv += ["--output-schema", str(Path(directory) / SCHEMA_FILE),
                 "-o", str(Path(directory) / LAST_MESSAGE_FILE), "-"]
        return tuple(argv)

    def check_readonly(self, plan):
        if plan.workspace_kind != "read_only":
            raise LedgerError(17, WORKTREE_REFUSED)
        options = [str(token) for token in plan.argv[1:]]
        if not options or options[0] != "exec":
            raise LedgerError(17, "codex-exec must run the exec subcommand")
        for token in options:
            if any(word in token.lower() for word in FORBIDDEN_WORDS):
                raise LedgerError(17, f"Forbidden codex argument: {_flag_name(token)[:40]}")
            if token.startswith("-") and _flag_name(token) in FORBIDDEN_FLAGS:
                raise LedgerError(17, f"Forbidden codex flag: {_flag_name(token)}")
            if token in FORBIDDEN_SUBCOMMANDS:
                raise LedgerError(17, f"Forbidden codex subcommand: {token}")
        sandboxes = _values(options, "-s") + _values(options, "--sandbox")
        if sandboxes != ["read-only"] or any(_flag_name(token) == "--sandbox" for token in options):
            raise LedgerError(17, "codex sandbox must be exactly read-only")
        configs = _values(options, "-c") + _values(options, "--config")
        if any(_flag_name(token) == "--config" for token in options) or any(
                value.split("=", 1)[0] not in ALLOWED_CONFIG_KEYS for value in configs):
            raise LedgerError(17, "codex -c only accepts the fixed allow-listed keys")
        metadata = _json(plan.metadata)
        try:
            profile = metadata.get("preflight")
            disabled = DISABLED_FEATURES if profile is None else profile["disabled_features"]
            if (not isinstance(disabled, (list, tuple)) or not set(DISABLED_FEATURES) <= set(disabled)
                    or len(set(disabled)) != len(disabled)
                    or any(re.fullmatch(codex_probe.FEATURE_NAME, name) is None for name in disabled)):
                raise ValueError("invalid disable list")
        except (AttributeError, KeyError, TypeError, ValueError):
            codex_probe.refuse("invocation feature evidence is invalid")
        expected = self.build_argv(plan.argv[0], model=plan.model, effort=plan.effort, kind=plan.workspace_kind,
                                   schema=None, directory=plan.stdin_file.parent, cwd=plan.cwd,
                                   disabled_features=disabled)
        if tuple(plan.argv) != expected:
            raise LedgerError(17, "codex arguments differ from the fixed read-only profile")

    # ---- Implementation by proposal -----------------------------------------------------------------
    def check_write_version(self, executable):
        """The version for the card. As for read-only runs there is no pin: the probes decide at dispatch."""
        capabilities = self.probe(cwd=executable.parent)
        if not capabilities["available"] or not self.flags_for("read_only") <= capabilities["flags"]:
            raise LedgerError(14, "無法確認 Codex CLI 版本，或它缺少必要的參數")
        version = codex_probe.client_version(capabilities["cli_version"])
        if parse_cli_version(version) != version:
            raise LedgerError(14, f"無法辨識 Codex CLI 版本 {version}")
        return version

    def _write_plan(self, executable, run_id, model, effort, version, disabled):
        """The read-only launch, unchanged, inside an empty directory that holds no project file."""
        cwd = self.write_folder / "cwd"
        argv = self.build_argv(executable, model=model, effort=effort, kind="read_only", schema=None,
                               directory=self.write_folder, cwd=cwd, disabled_features=disabled)
        metadata = {"cli_version": f"codex-cli {version}", "preflight": {"disabled_features": list(disabled)}}
        return InvocationPlan(run_id, argv, cwd, "read_only", 0, _bytes(metadata), "", "", model, effort,
                              DELEGATE_TEMPLATE, self.write_folder / self._file("prompt.txt"))

    def _bind_write(self, folder, run_id, *, model, effort, executable, version, team_round):
        """A copy of this Adapter for one dispatch, after the same preflight as a read-only launch."""
        if not valid_id(TARGET_ID, model) or effort not in self.efforts:
            raise LedgerError(2, "Codex 模型或思考程度不符設定")
        bound = copy(self)
        bound.write_folder, bound.write_round = Path(folder), team_round
        (bound.write_folder / "cwd").mkdir()
        plan = bound._write_plan(executable, run_id, model, effort, version, DISABLED_FEATURES)
        bound.write_preflight = bound.invocation_profile(plan)
        return bound

    def preflight_write(self, run_id, task, snapshot, *, model, effort, executable, version):
        proposal.snapshot_prompt(task, snapshot, posts=True)
        with TemporaryDirectory(prefix="proposal-check-") as folder:
            self._bind_write(folder, run_id, model=model, effort=effort, executable=executable, version=version,
                             team_round=False)

    def dispatch_write(self, service, run_id, task, executable, version, timeout_s, *, entries=()):
        run, scope, _, _ = service.context(run_id)
        with TemporaryDirectory(prefix="proposal-") as folder:
            # Checked again right before the launch claim, as a read-only launch does.
            team_round = _team_kind({"delivery_scope": scope}) == "round"
            try:
                bound = self._bind_write(folder, run_id, model=run["model_requested"], effort=run["effort_requested"],
                                         executable=executable, version=version, team_round=team_round)
            except LedgerError:
                # Only a definite refusal before claim. Interrupted reservations remain resumable.
                if team_round:
                    self.manager.cancel(run_id)
                raise
            for name, content in bound.invocation_files(run_id=run_id, template=DELEGATE_TEMPLATE).items():
                (bound.write_folder / name).write_bytes(content)
            return super(CodexExecAdapter, bound).dispatch_write(service, run_id, task, executable, version, timeout_s,
                                                                  entries=entries)

    def build_write_argv(self, executable, *, run_id, model, effort, team_round=False):
        return self._write_plan(executable, run_id, model, effort, "", self.write_preflight["disabled_features"]).argv

    def write_metadata(self, argv):
        # The directory is temporary, so its name is not recorded. A resumed round keeps these bytes.
        folder = str(self.write_folder)
        return dict(argv=[token.replace(folder, "<temporary>") for token in argv], launch_profile=proposal.PROFILE,
                    launch_files={SCHEMA_FILE: sha256(_read(self.write_folder / SCHEMA_FILE)).hexdigest()})

    def check_write(self, plan, *, team_round=False):
        metadata = _json(plan.metadata)
        if (plan.template != DELEGATE_TEMPLATE or plan.workspace_kind != "disposable_worktree"
                or metadata.get("workspace_format") != "directory-v1" or self.write_preflight is None):
            raise LedgerError(17, "Codex 提案只接受 directory-v1 實作快照")
        expected = self._write_plan(self.resolve_executable(), plan.run_id, plan.model, plan.effort, "",
                                    self.write_preflight["disabled_features"])
        if plan.argv != expected.argv:
            raise LedgerError(17, "Codex argv 不符固定的唯讀設定")
        self.check_readonly(expected)

    def write_prompt(self, task, snapshot, *, team_round):
        return proposal.snapshot_prompt(task, snapshot, posts=team_round)

    def write_cwd(self, plan):
        return self.write_folder / "cwd"

    def write_audit(self, workspace, version, *, team_round=False):
        return CodexProposalAudit(self.write_preflight, team_round=team_round)

    def _judge_write(self, audit, exit_code, run, excerpts):
        """Order matters: the event stream and process outcome precede anything the Worker says."""
        if audit.bad_line is not None:
            number, error, _ = audit.bad_line
            return None, "stream_invalid", [dict(field=f"輸出第 {number} 行", problem=error)]
        if audit.completions > 1:
            return None, "stream_invalid", [dict(field="turn.completed", problem="重複出現，用量未知")]
        if audit.error is not None:
            return None, "cli_reported_error", [dict(field=audit.error[0], problem=excerpts.diagnostic(audit.error[1]))]
        if exit_code != 0:
            return None, "nonzero_exit", [dict(field="exit_code", problem=f"結束碼 {exit_code}")]
        if not audit.completed:
            return None, "cli_reported_error", [dict(field="turn.completed", problem="沒有出現")]
        try:
            last = _read(self.write_folder / LAST_MESSAGE_FILE).decode("utf-8-sig")
        except (OSError, UnicodeError):
            last = None
        if audit.conflict:
            return None, STRUCTURED_OUTPUT_CONFLICT, []
        if not last or audit.message is None:
            return None, "result_missing", []
        if last.strip() != audit.message.strip():
            return None, STRUCTURED_OUTPUT_CONFLICT, []
        return audit.judge(run, self.manager.max_summary_chars)

    def apply_write(self, snapshot, audit):
        return proposal.apply(snapshot, audit.edits)

    def normalize_stdout(self, raw):
        return self._normalize(raw, None)

    def normalize_capture(self, capture):
        return self._normalize(capture.stdout, capture.outputs.get(LAST_MESSAGE_FILE))

    def _normalize(self, raw, last_message):
        """Read the `--json` JSONL events; the -o file, when present, is the structured result."""
        try:
            lines = [line for line in raw.decode("utf-8-sig").splitlines() if line.strip()]
            events = [_json(line) for line in lines]
        except (ValueError, RecursionError, UnicodeError):
            return None
        if not events or any(not isinstance(item, dict) for item in events):
            return None
        thread = next((item.get("thread_id") for item in events if item.get("type") == "thread.started"), None)
        turns = sum(1 for item in events if item.get("type") == "turn.started")
        failed = any(item.get("type") in ("turn.failed", "error") for item in events)
        completed = any(item.get("type") == "turn.completed" for item in events)
        messages = [item["item"].get("text") for item in events if item.get("type") == "item.completed"
                    and isinstance(item.get("item"), dict) and item["item"].get("type") == "agent_message"]
        usage = next((item.get("usage") for item in reversed(events) if item.get("type") == "turn.completed"), None)
        tokens = {key: value for key, value in usage.items() if _count(value) is not None} if isinstance(
            usage, dict) else {}
        tool_items = sorted({item["item"].get("type") for item in events if isinstance(item.get("item"), dict)
                             and item["item"].get("type") not in (None, "agent_message", "reasoning")})
        observed = {
            "conversation_id": _uuid(thread) or (_text(thread) if isinstance(thread, str) and thread.strip() else None),
            "raw_status": "SUCCESS" if completed and not failed else ("FAILED" if failed else "INCOMPLETE"),
            "response": _text(messages[-1]) if messages else None,
            "num_turns": turns,
            "usage": tokens or None,
            "tool_items": tool_items,
            "model_observed": "unknown",
            "effort_observed": "unknown",
            "rate_limits": None,
        }
        if last_message is not None:
            try:
                observed["structured_output"] = _json(last_message.decode("utf-8-sig"))
            except (ValueError, RecursionError, UnicodeError):
                # Present but not JSON: keep it so the result schema check fails it as schema_invalid.
                observed["structured_output"] = last_message.decode("utf-8", errors="replace")
        return observed

    def _classify(self, capture, observed, run, tool_reason):
        state, reason, result = super()._classify(capture, observed, run, tool_reason)
        # Every Codex tool is disabled, so any other item type (including a future one) means the
        # read-only profile did not hold and the result cannot be accepted.
        if state == "COLLECTING" and observed and any(kind not in NON_TOOL_ITEMS for kind in observed["tool_items"]):
            return "FAILED", TOOL_ITEM_OBSERVED, None
        if result is not None:
            # The last JSONL agent message must carry the same result as the -o file.
            try:
                agrees = observed["response"] is not None and _json(observed["response"]) == result
            except (ValueError, RecursionError):
                agrees = False
            if not agrees:
                return "FAILED", STRUCTURED_OUTPUT_CONFLICT, None
        return state, reason, result


class CodexProposalAudit:
    """Read `codex exec --json` events while the contained Worker runs. Any tool item ends the Run.

    Same interface as ClaudeWriteAudit, which the shared write flow in cli_worker.py calls.
    """

    agents = plugins = None
    # Codex has no tool that could reach a file, so there is no denied access to confirm afterwards.
    unconfirmed_boundary = False

    def __init__(self, preflight, *, team_round=False):
        self.team_round = team_round
        self.posts_raw = b"{}" if team_round else None
        self.failure = None
        self.problems = []
        self.stopped = False
        self.bad_line = None
        self.boundary_attempts = 0
        self.completed = False
        self.completions = 0
        self.error = None
        self.message = None
        self._first_answer = None
        self.conflict = False
        self.edits = None
        self.usage = None
        self.evidence = dict(preflight=preflight)
        self._pending = b""
        self._line = 0
        self._result = None

    def feed(self, data, *, eof=False):
        lines = (self._pending + data).split(b"\n")
        self._pending = b"" if eof else lines.pop()
        for line in lines:
            self._line += 1
            if line.strip():
                self._event(line)

    def _event(self, line):
        """After a failure or a stop only usage and further violations still count."""
        try:
            event = _json(line.decode("utf-8-sig"))
            error = None if isinstance(event, dict) else "不是 JSON 物件"
        except UnicodeError:
            error = "不是有效的 UTF-8"
        except (ValueError, RecursionError):
            error = "不是有效的 JSON，或欄位重複"
        if error:
            if self.failure is None and not self.stopped:
                self.failure, self.bad_line = "stream_invalid", (self._line, error, line)
            return
        kind, item = event.get("type"), event.get("item")
        if isinstance(item, dict) or (isinstance(kind, str) and kind.startswith("item.")):
            name = item.get("type") if isinstance(item, dict) else None
            if not isinstance(name, str) or name not in NON_TOOL_ITEMS:
                self.boundary_attempts += 1
                if not self.stopped:
                    self.failure = "boundary_breach"
                    self.problems = [dict(field=TOOL_ITEM_OBSERVED, problem=worker_result._name(name))]
            elif name == "agent_message" and kind == "item.completed":
                self._message(_text(item.get("text")))
        elif kind == "turn.completed":
            self.completions += 1
            self.completed = True
            self.usage = event.get("usage") if self.completions == 1 else None
            if self.completions > 1:
                self.evidence["completion_events"] = self.completions
                self.evidence.setdefault("duplicate_completion_line", self._line)
        elif kind in ("turn.failed", "error"):
            detail = event.get("error") if kind == "turn.failed" else event
            text = detail.get("message") if isinstance(detail, dict) else None
            self.error = (kind, text if isinstance(text, str) else "沒有說明")

    def _message(self, text):
        # Keep the last message for the existing -o check and malformed-result diagnostics.
        self.message = text
        if not text or self.conflict:
            return
        try:
            value = _json(text)
            required = {"schema_version", "run_id", "template", "status", "summary", "blocked_reason",
                        "open_questions", "template_payload", "edits"}
            if not isinstance(value, dict) or not required <= value.keys():
                return  # Progress can itself be JSON.
            answer = json.dumps(value, sort_keys=True)
        except (ValueError, RecursionError):
            return
        if self._first_answer is None:
            self._first_answer = answer
        else:
            self.conflict = answer != self._first_answer

    def judge(self, run, max_summary_chars):
        """Split off edits and posts, then apply the common result rules to the rest."""
        fields, posts = [], []
        try:
            for key, value in _raw_members(self.message.strip()):
                if key == "posts" and self.team_round:
                    posts.append('"posts":' + value)
                else:
                    fields.append(json.dumps(key) + ":" + value)
            data = _json("{" + ",".join(fields) + "}")
        except (ValueError, RecursionError):
            return None, "result_value_invalid", [dict(field="result", problem="不是有效的 JSON 物件，或欄位重複")]
        self._result = data
        if self.team_round:
            self.posts_raw = ("{" + ",".join(posts) + "}").encode()
        if "edits" not in data:
            return None, "result_fields_mismatch", [dict(field="edits", problem="缺少")]
        self.edits = data["edits"]
        result, failure, problems = worker_result.judge({k: v for k, v in data.items() if k != "edits"}, run,
                                                        max_summary_chars)
        if failure is None:
            # ASCII JSON, because an edit that is not valid UTF-8 has not been refused yet.
            self.evidence["proposal"] = dict(
                edits_sha256=sha256(json.dumps(self.edits, sort_keys=True).encode()).hexdigest(),
                edits=len(self.edits) if isinstance(self.edits, list) else None)
        return result, failure, problems

    def counts(self):
        return dict(boundary_attempts=self.boundary_attempts, permission_denials=0, tool_errors=0)

    def model_evidence(self):
        """`codex exec --json` names no model. Never infer one from the request or the answer."""
        return dict(models_observed=[], model_observed=None)

    def metrics(self):
        """Input plus output. Cached input and reasoning output are already parts of these two counts."""
        usage = self.usage if isinstance(self.usage, dict) else {}
        counts = [_count(usage.get(key)) for key in ("input_tokens", "output_tokens")]
        return {} if None in counts else dict(total_tokens=sum(counts))

    def protect(self, excerpts):
        """Imported excerpts in the retained answer. The edits have already been applied or refused."""
        self._result = excerpts.copy(self._result)
        if self.message:
            raw = self.message.encode("utf-8", "surrogatepass")
            self.message = excerpts.frame(raw).decode("utf-8", "replace")

    def proposal_copy(self, run_id):
        # Use the import-protected tree, never the original edits used for application.
        from ..delegate_workspace import canonical
        keep = worker_result._Keeper()
        edits = keep.copy(self._result["edits"])
        return canonical(dict(run_id=run_id, notice=worker_result.OUTPUT_NOTICE, edits=edits,
                              truncated=keep.truncated))

    def diagnostic_output(self):
        """What the Worker returned, for the masked copy of a failed Run. Never a result."""
        output = dict(posts=self.posts_raw if self.team_round else None, bad_line=self.bad_line)
        if self._result is not None:
            return output | dict(source="structured_output", content=self._result)
        return output | dict(source="result_text", content=self.message) if self.message else output
