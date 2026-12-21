"""Local-only path checks for import. Never resolve an unvalidated name."""
import os
from pathlib import Path
import re
import stat
import tomllib

from .config import CONFIG_NAME, DEFAULTS, HOME_VARIABLE, zmaharness_home
from .context_bundle import _is_link, _read_worktree_bytes, _relative_path, _snapshot_excluded
from .external_import import ReviewError
from .ledger import LedgerError


_PRIVATE = {
    ".git", ".config", ".localstorage", ".azure", ".docker", ".kube", ".gcloud", "gcloud",
    "user data", "profiles", "mozilla", ".mozilla", "firefox", "chrome", "google-chrome", "msedge",
    "chromium", "edge", "microsoft edge", "microsoft-edge", "brave", "bravesoftware", "brave-browser",
    "safari", "com.apple.safari", "opera", "opera software", "vivaldi", "tor browser",
    "login data", "local state", "cookies", "keychains", "keyrings", "passwords",
}
_CREDENTIAL = re.compile(r"oauth|auth(?!or)|authori[sz]ation|token|secret|credential|password|passwd|cookie|"
                         r"session|login|sign[._ -]?in|(?:api|private|access|signing|client)[._ -]?key|"
                         r"keychain|keystore|^key\.json$|service[._ -]?account|(?:^|[._ -])id_(?:rsa|dsa|ecdsa|ed25519)\b")
_UNSAFE = "拒絕非本機、私人、連結、非一般檔案或非明確指定的路徑"


def _private_export(parts):
    for index, name in enumerate(parts[:-1]):
        # Ordinary OS temp files are outside the application profile trees.
        if name == "appdata" and parts[index + 1:index + 3] != ["local", "temp"]:
            return True
        if (name.startswith(".") or name.endswith(("webview", "webview2", ".default", ".default-release"))
                or name in {"application support", "localappdata", "local storage", "globalstorage", "workspacestorage",
                            "browser extensions", "browser profiles", "extensions", "user settings"}
                or (name == "user" and (parts[index + 1].startswith("profiles")
                                        or parts[index + 1] in {"settings.json", "keybindings.json", "snippets"}))):
            return True
    return False


def _checked_name(value, kind):
    spelling = str(value).replace("\\", "/")
    path = Path(value)
    if (not spelling or spelling.startswith("//") or any(c in spelling for c in "*?[]{}~")
            or (kind == "export" and spelling.endswith(("/", "/.")))
            or ".." in spelling.split("/") or (path.anchor and not path.is_absolute())
            or (os.name != "nt" and "\\" in str(value))):
        raise ReviewError(_UNSAFE)
    path = path.absolute()
    if os.name == "nt":
        import ctypes

        if (not re.fullmatch("[a-zA-Z]:", path.drive)
                or ctypes.windll.kernel32.GetDriveTypeW(path.anchor) not in (2, 3, 6)):
            raise ReviewError(_UNSAFE)
    relative = "/".join(path.parts[1:])
    try:
        _relative_path(relative)
    except LedgerError:
        raise ReviewError(_UNSAFE) from None
    parts = relative.casefold().split("/")
    if (any(part in _PRIVATE or part.startswith((".claude", ".codex", ".gemini", ".ssh", ".env"))
            or _CREDENTIAL.search(part) for part in parts)
            or _snapshot_excluded("/".join(parts[:-1]) if kind == "config" else relative)
            or (kind == "config" and path.suffix.casefold() != ".toml")
            or (kind == "export" and (path.suffix.casefold() != ".json" or _private_export(parts)))):
        raise ReviewError(_UNSAFE)
    return path


def local_path(value, *, kind="export"):
    return _check_parents(_checked_name(value, kind), kind)


def _check_parents(path, kind):
    # Inspect ancestors in order. Never follow a junction just to test existence.
    directories = [*reversed(path.parents)]
    if kind == "state":
        directories.append(path)
    for parent in directories:
        try:
            info = parent.lstat()
        except FileNotFoundError:
            if kind == "export":
                raise
            break
        if _is_link(info) or not stat.S_ISDIR(info.st_mode):
            raise ReviewError(_UNSAFE)
        if kind == "state":
            try:
                (parent / ".git").lstat()
            except FileNotFoundError:
                continue
            raise ReviewError("匯入狀態必須位於 Git 工作區外")
    return path


def config_location(explicit):
    """Validate the configuration location before touching even the export."""
    if explicit is not None:
        return _checked_name(explicit, "config"), False
    override = os.environ.get(HOME_VARIABLE)
    if override is not None and (not Path(override).is_absolute() or override != override.strip()):
        raise ReviewError(_UNSAFE)
    home, source = zmaharness_home()
    return _checked_name(home / CONFIG_NAME, "config"), source != HOME_VARIABLE


def _config_path(explicit):
    path, fallback = config_location(explicit)
    current = _check_parents(path, "config")
    if fallback:
        try:
            current.lstat()
        except FileNotFoundError:
            legacy = local_path(current.parent.parent / "MultiAgentHarness" / CONFIG_NAME, kind="config")
            try:
                legacy.lstat()
            except FileNotFoundError:
                return current
            return legacy
    return current


def load_config(explicit):
    """Read only the import settings, without probing worktrees, GUI paths or providers."""
    path = _config_path(explicit)
    try:
        raw, _ = _read_worktree_bytes(path.parent, path.name, 2 * 1024 * 1024)
        settings = tomllib.loads(raw.decode("utf-8"))
    except FileNotFoundError:
        if explicit is not None:
            raise ReviewError("找不到指定的 TOML 設定檔") from None
        settings = {}
    except (UnicodeError, ValueError, LedgerError):
        raise ReviewError("無法安全讀取本機 TOML 設定檔") from None
    paths, approval = settings.get("paths", {}), settings.get("approval", {})
    if (not isinstance(paths, dict) or not isinstance(approval, dict)
            or paths.keys() - DEFAULTS["paths"].keys() or approval.keys() - DEFAULTS["approval"].keys()):
        raise ReviewError("匯入設定格式錯誤")
    mode = approval.get("mode", DEFAULTS["approval"]["mode"])
    value = paths.get("state_dir", DEFAULTS["paths"]["state_dir"])
    if (mode not in ("codex_prompt", "manual_cli") or not isinstance(value, str)
            or not value or value.strip() != value or any(c in value for c in "\r\n\0")):
        raise ReviewError("匯入設定格式錯誤")
    state = Path(value)
    if state.anchor and not state.is_absolute():
        raise ReviewError(_UNSAFE)
    state = local_path(path.parent / state, kind="state")
    if (any(part.casefold().startswith(("onedrive", "dropbox", "google drive", "googledrive", "icloud"))
            for part in state.parts)
            or any(os.environ.get(k) and state.is_relative_to(os.environ[k])
                   for k in ("OneDrive", "OneDriveCommercial", "OneDriveConsumer"))):
        raise ReviewError("匯入狀態不可放在同步資料夾")
    return state, mode
