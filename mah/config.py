"""Load the local Harness settings using the Python standard library."""
import ast
from dataclasses import dataclass
import os
from pathlib import Path
import re
import shlex
import site
import sys
import tomllib

from .adapters.api_providers import parse_providers
from .adapters.registry import configurable_names
from .ledger import BRAND_NAME, EFFORT_LEVELS, Limits

DEFAULTS = {
    "paths": {"state_dir": "state", "worktree_root": "worktrees", "gui_workspace_root": "gui"},
    "adapters": {"enabled": ["codex-exec", "gui-terra", "agy-print", "claude-print"], "codex_command": "codex",
                 "agy_command": "agy", "claude_command": "claude"},
    "api": {"max_output_tokens": 8192, "connect_timeout_s": 10},
    "approval": {"mode": "codex_prompt", "grant_ttl_minutes": 240},
    "controller": {"light_models": [], "suggested_controller": "Codex Sol High"},
    "limits": {"max_dispatches_per_grant": 5, "max_concurrency": 1, "max_effort": "high",
               "max_task_bytes": 32768, "max_result_summary_chars": 2000},
    "defaults": {
        **{template: {"adapter": "agy-print", "model": "gemini-4-hydrogen-low", "effort": "low"}
           for template in ("review", "second_opinion", "research")},
        "delegate_implement": {"adapter": "claude-print", "model": "sonnet", "effort": "low"},
    },
    "triggers": {"t1_failed_fix_rounds": 2, "t2_risky_diff_lines": 80,
                 "t2_risky_paths": ["auth", "security", "migration", "permission"],
                 "t3_read_files": 15, "t3_read_kb": 200, "t4_codex_used_percent": 70,
                 "t4_delegate_enabled": True},
    "verify": {"allowed_command_prefixes": ["pytest", "npm test", "npm run test", "dotnet test"],
               "timeout_s": 900},
    "privacy": {"retain_run_dirs_days": 30},
}


class ConfigError(ValueError):
    pass


@dataclass(frozen=True)
class Config:
    path: Path
    values: dict
    warnings: tuple[str, ...]

    @property
    def database(self):
        return self.values["paths"]["state_dir"] / "ledger.sqlite3"

    @property
    def ledger_limits(self):
        limits = self.values["limits"]
        return Limits(limits["max_dispatches_per_grant"],
                      self.values["approval"]["grant_ttl_minutes"], limits["max_effort"])


# Codex's Windows workspace-write sandbox runs in an AppContainer that redirects LOCALAPPDATA to
# ...\Packages\<package>\AC\<sandbox>; USERPROFILE and APPDATA are left unchanged.
APPCONTAINER_REDIRECT = re.compile(r"\\Packages\\[^\\]+\\AC\\", re.IGNORECASE)
CONFIG_NAME = "harness.local.toml"
HOME_VARIABLE = "ZMAHARNESS_HOME"


def sandbox_redirect_detected():
    """Advisory: only the AppContainer LOCALAPPDATA redirect is recognized. Other sandboxes may
    go undetected (false negatives), but an ordinary environment is never reported (no false positives)."""
    return os.name == "nt" and APPCONTAINER_REDIRECT.search(os.environ.get("LOCALAPPDATA") or "") is not None


def user_local_appdata():
    """The user's real local application data folder, or None when the environment does not name one."""
    if os.name != "nt":
        return Path(os.environ.get("XDG_STATE_HOME") or Path.home() / ".local" / "state")
    local = os.environ.get("LOCALAPPDATA")
    profile = os.environ.get("USERPROFILE")
    if local and profile and sandbox_redirect_detected():
        return Path(profile) / "AppData" / "Local"
    return Path(local) if local else None


def zmaharness_home():
    """Return (root, source); source is ZMAHARNESS_HOME, sandbox_redirect or default."""
    value = os.environ.get(HOME_VARIABLE)
    if value is not None:
        if not value.strip() or value != value.strip() or not Path(value).is_absolute():
            raise ConfigError(f"{HOME_VARIABLE} 必須是絕對路徑，目前為「{value}」")
        return Path(value), HOME_VARIABLE
    base = user_local_appdata() or Path.home() / "AppData" / "Local"
    source = "sandbox_redirect" if os.environ.get("USERPROFILE") and sandbox_redirect_detected() else "default"
    return base / BRAND_NAME, source


def default_config_path():
    home, source = zmaharness_home()
    current = home / CONFIG_NAME
    if source == HOME_VARIABLE:
        # An explicit location never falls back to the legacy folder, so a wrong setting stays visible.
        return current
    legacy = home.parent / "MultiAgentHarness" / CONFIG_NAME
    return legacy if not current.exists() and legacy.is_file() else current


def path_report():
    """Read-only path summary shared by setup.ps1 and doctor.ps1."""
    home, source = zmaharness_home()
    local = user_local_appdata()
    return {
        "home": str(home), "source": source, "config_path": str(home / CONFIG_NAME),
        "legacy_config": None if source == HOME_VARIABLE else str(home.parent / "MultiAgentHarness" / CONFIG_NAME),
        "local_appdata": str(local) if local is not None else None,
        "sandbox_redirect_detected": sandbox_redirect_detected(),
    }


def adapter_enabled(config, name):
    """The local-settings check shared by dispatch and preflight."""
    return name in config.values["adapters"]["enabled"]


def _merge(defaults, supplied, prefix=""):
    if type(supplied) is not dict:
        raise ConfigError(f"{prefix.rstrip('.')} 必須是 TOML 表格")
    for key in supplied:
        if key not in defaults:
            raise ConfigError(f"未知的設定欄位 {prefix}{key}")
    values = {}
    for key, default in defaults.items():
        name = prefix + key
        value = supplied.get(key, default)
        if isinstance(default, dict):
            value = _merge(default, value, name + ".")
        elif type(value) is not type(default):
            raise ConfigError(f"{name} 的值類型不正確")
        elif isinstance(value, str):
            optional_model = prefix.startswith("defaults.") and key == "model"
            if (value != value.strip() or (not value and not optional_model)
                    or any(character in value for character in ("\r", "\n", "\0"))):
                raise ConfigError(f"{name} 必須是有效的單行文字")
        elif isinstance(value, list):
            if any(type(item) is not str or not item.strip() or
                   any(character in item for character in ("\r", "\n", "\0")) for item in value):
                raise ConfigError(f"{name} 必須是單行文字陣列")
            value = value.copy()
        elif type(value) is int:
            if name == "triggers.t4_codex_used_percent":
                valid = 0 <= value <= 100
            elif name == "api.connect_timeout_s":
                valid = 1 <= value <= 60
            elif name == "api.max_output_tokens":
                valid = 1 <= value <= 65536
            else:
                # 0 disables mah cleanup --apply; every other count must be positive.
                valid = value >= 0 if name == "privacy.retain_run_dirs_days" else value > 0
            if not valid:
                raise ConfigError(f"{name} 超出允許範圍")
        values[key] = value
    return values


def _local_path(path, name):
    if any((parent / ".git").exists() for parent in (path, *path.parents)):
        raise ConfigError(f"{name} 必須位於 Git 工作區外")
    synced_names = ("onedrive", "dropbox", "google drive", "googledrive", "icloud")
    if any(part.casefold().startswith(synced_names) for part in path.parts):
        raise ConfigError(f"{name} 位於已知的雲端同步路徑")
    for key in ("OneDrive", "OneDriveCommercial", "OneDriveConsumer"):
        if os.environ.get(key) and path.is_relative_to(Path(os.environ[key]).resolve()):
            raise ConfigError(f"{name} 位於已知的雲端同步路徑")
    return path


def example_config_path():
    return Path(__file__).resolve().parent.parent / "harness.local.example.toml"


def missing_config_hint(target_path):
    template = example_config_path()
    target = Path(target_path)
    if os.name == "nt":
        q_src = "'" + str(template).replace("'", "''") + "'"
        q_dst = "'" + str(target).replace("'", "''") + "'"
        copy_cmd = f"Copy-Item -LiteralPath {q_src} -Destination {q_dst}"
    else:
        copy_cmd = f"cp {shlex.quote(str(template))} {shlex.quote(str(target))}"
    return f"範本位置：{template}。可先複製範本：{copy_cmd}"


def _pth_target(pth_path):
    try:
        text = pth_path.read_text(encoding="utf-8", errors="replace").strip()
    except OSError:
        return None
    if not text:
        return None
    match = re.search(r"\bp\s*=\s*('(?:\\.|[^'])*'|\"(?:\\.|[^\"])*\")", text)
    if match:
        try:
            value = ast.literal_eval(match.group(1))
            if isinstance(value, str) and value:
                return value
        except (SyntaxError, ValueError):
            pass
    first = text.splitlines()[0].strip()
    return first if first and not first.startswith("import ") else None


def where_report(config_path=None):
    """Read-only offline summary of which zMAHarness copy, Python, and config are active."""
    import mah as _mah_pkg

    entry_path = (Path(__file__).resolve().parent / "__main__.py").resolve()
    package_path = entry_path.parent
    repo_root = package_path.parent
    example = example_config_path()

    config_error = None
    if config_path is not None:
        resolved_cfg = Path(config_path).expanduser().resolve()
        config_source = "--config"
    else:
        try:
            info = path_report()
            resolved_cfg = default_config_path().expanduser().resolve()
            config_source = info["source"]
            if info["legacy_config"] and resolved_cfg == Path(info["legacy_config"]).expanduser().resolve():
                config_source = "legacy"
        except ConfigError as exc:
            resolved_cfg = None
            config_source = "error"
            config_error = str(exc)

    config_found = bool(resolved_cfg and resolved_cfg.is_file())
    pth_path = None
    pth_target = None
    try:
        candidate = Path(site.getusersitepackages()) / "zmaharness.pth"
        if candidate.is_file():
            pth_path = str(candidate)
            pth_target = _pth_target(candidate)
    except Exception:
        pass

    pkg_paths = dict.fromkeys(Path(p).resolve() for p in getattr(_mah_pkg, "__path__", [package_path]))
    advice = ("請檢查 PYTHONPATH 和目前目錄，避免混用不同副本。" if sys.flags.no_user_site else
              "請改用 python -s -B -m mah 搭配 PYTHONPATH，避免混用不同副本。")
    mismatch = False
    warnings = []
    if len(pkg_paths) > 1:
        mismatch = True
        warnings.append("偵測到多個 mah 目錄同時被載入：" + "、".join(map(str, pkg_paths)) + "。" + advice)
    if pth_target:
        try:
            same = Path(pth_target).resolve() == repo_root
        except OSError:
            same = False
        if not same:
            mismatch = True
            warnings.append(
                f"目前載入的副本（{repo_root}）與 zmaharness.pth 註冊的副本（{pth_target}）不同。"
                + advice + "若要切換預設副本，請於該副本重新執行 setup.ps1。"
            )

    result = {
        "repo_root": str(repo_root),
        "package_path": str(package_path),
        "entry_path": str(entry_path),
        "python": sys.executable,
        "config_path": str(resolved_cfg) if resolved_cfg is not None else None,
        "config_found": config_found,
        "config_source": config_source,
        "example_config_path": str(example),
        "user_site_pth": pth_path,
        "user_site_target": pth_target,
        "copy_mismatch": mismatch,
    }
    if config_error:
        result["config_error"] = config_error
    elif not config_found and resolved_cfg is not None:
        result["missing_config_hint"] = missing_config_hint(resolved_cfg)
    if warnings:
        result["warning"] = " ".join(warnings)
    return result


def load_config(path=None):
    config_path = (Path(path) if path is not None else default_config_path()).expanduser().resolve()
    try:
        with config_path.open("rb") as file:
            supplied = tomllib.load(file)
    except FileNotFoundError:
        if path is not None:
            raise ConfigError(f"找不到指定的 TOML 設定檔：{config_path}。{missing_config_hint(config_path)}") from None
        supplied = {}
    except (OSError, ValueError) as exc:
        raise ConfigError("無法讀取設定檔，請檢查 UTF-8 與 TOML 語法") from exc

    raw_providers = None
    supplied_for_merge = supplied
    if isinstance(supplied, dict) and "api" in supplied:
        if type(supplied["api"]) is not dict:
            raise ConfigError("api 必須是 TOML 表格")
        api_copy = dict(supplied["api"])
        raw_providers = api_copy.pop("providers", None)
        supplied_for_merge = dict(supplied, api=api_copy)

    values = _merge(DEFAULTS, supplied_for_merge)
    if values["approval"]["mode"] not in ("manual_cli", "codex_prompt"):
        raise ConfigError("approval.mode 須為 manual_cli 或 codex_prompt")
    limits = values["limits"]
    if limits["max_effort"] not in EFFORT_LEVELS:
        raise ConfigError("limits.max_effort 無效")
    adapters = set(configurable_names())
    enabled = values["adapters"]["enabled"]
    if any(adapter not in adapters for adapter in enabled) or len(set(enabled)) != len(enabled):
        raise ConfigError("adapters.enabled 有未知或重複的 Adapter")
    for template, defaults in values["defaults"].items():
        if defaults["adapter"] == "openai-api":
            raise ConfigError(f"defaults.{template} 的 Adapter 不得設為 openai-api")
        if defaults["adapter"] not in adapters or defaults["effort"] not in EFFORT_LEVELS:
            raise ConfigError(f"defaults.{template} 的 Adapter 或思考程度無效")
        if (defaults["adapter"] != DEFAULTS["defaults"][template]["adapter"]
                and "model" not in supplied.get("defaults", {}).get(template, {})):
            defaults["model"] = ""
    warnings = ["limits.max_concurrency 一般派工固定為 1，團隊能否同時執行依核准的團隊卡決定"] if limits["max_concurrency"] > 1 else []
    if "openai-api" in enabled:
        values["api"]["providers"] = parse_providers(raw_providers, api_defaults=values["api"])
    else:
        values["api"]["providers"] = {}
        if raw_providers is not None and (type(raw_providers) is not dict or len(raw_providers) > 0):
            try:
                parse_providers(raw_providers, api_defaults=values["api"])
            except ConfigError as exc:
                warnings.append(f"openai-api 未啟用，已略過 api.providers 設定（{exc}）")
            else:
                warnings.append("openai-api 未啟用，已略過 api.providers 設定")
    for name, value in values["paths"].items():
        resolved = (config_path.parent / Path(value).expanduser()).resolve()
        values["paths"][name] = _local_path(resolved, f"paths.{name}") if name != "gui_workspace_root" else resolved
    config = Config(config_path, values, tuple(warnings))
    limits["max_concurrency"] = 1
    database = config.database
    if database.resolve() != database or database.is_symlink():
        raise ConfigError("Ledger 資料庫路徑不得指向其他位置")
    return config
