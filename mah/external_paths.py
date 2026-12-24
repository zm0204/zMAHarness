"""Local-only path checks for import. Never follow an unvalidated name. Say which path failed and why."""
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
_LABELS = {"config": "設定檔路徑", "state": "設定檔 paths.state_dir 指定的路徑", "export": "匯入檔案路徑",
           "text": "匯入文字檔路徑"}
_FILES = {"export": ".json", "text": ".txt"}  # Single input files, never settings or state.


class PathRefused(ReviewError):
    def __init__(self, value, kind, reason):
        super().__init__(f"拒絕{_LABELS[kind]}「{value}」，{reason}")
        self.reason = reason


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
    def require(condition, reason):
        if not condition:
            raise PathRefused(value, kind, reason)

    spelling = str(value).replace("\\", "/")
    path = Path(value)
    require(spelling, "路徑是空的")
    require(not spelling.startswith("//"), "這是網路位置，請改用本機磁碟")
    require(not any(c in spelling for c in "*?[]{}~"), "不接受萬用字元、括號或 ~，請寫出完整名稱")
    require(kind not in _FILES or not spelling.endswith(("/", "/.")), "請指定檔案，不是資料夾")
    # Other commands resolve the configuration path first. Do so without touching the disk.
    require(kind == "config" or ".." not in spelling.split("/"), "不接受含 .. 的路徑，請寫完整路徑")
    require(not path.anchor or path.is_absolute(), "磁碟代號後缺少完整路徑")
    require(os.name == "nt" or "\\" not in str(value), "不接受反斜線")
    path = Path(os.path.normpath(path.absolute())) if kind == "config" else path.absolute()
    if os.name == "nt":
        import ctypes

        require(re.fullmatch("[a-zA-Z]:", path.drive)
                and ctypes.windll.kernel32.GetDriveTypeW(path.anchor) in (2, 3, 6), "這是網路位置或無法辨識的磁碟，請改用本機磁碟")
    relative = "/".join(path.parts[1:])
    try:
        _relative_path(relative)
    except LedgerError:
        require(False, "含保留名稱、.git 或不安全的字元")
    parts = relative.casefold().split("/")
    private = next((name for name, part in zip(path.parts[1:], parts)
                    if part in _PRIVATE or part.startswith((".claude", ".codex", ".gemini", ".ssh", ".env"))
                    or _CREDENTIAL.search(part)), None)
    require(private is None, f"含私人資料夾或憑證名稱「{private}」，請改放一般資料夾")
    require(not _snapshot_excluded("/".join(parts[:-1]) if kind == "config" else relative),
            "位於私人或工具設定資料夾，請改放一般資料夾")
    require(kind != "config" or path.suffix.casefold() == ".toml", "設定檔的副檔名須為 .toml")
    require(kind not in _FILES or path.suffix.casefold() == _FILES[kind], f"副檔名須為 {_FILES.get(kind)}")
    require(kind not in _FILES or not _private_export(parts), "位於應用程式的私人資料夾，請另存到一般資料夾")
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
            if kind in _FILES:
                raise
            break
        if _is_link(info):
            raise PathRefused(path, kind, f"「{parent}」是連結，請改用實際位置")
        if not stat.S_ISDIR(info.st_mode):
            raise PathRefused(path, kind, f"「{parent}」不是資料夾")
        if kind == "state":
            try:
                (parent / ".git").lstat()
            except FileNotFoundError:
                continue
            raise ReviewError("匯入狀態必須位於 Git 工作區外")
    return path


def _refuse_crossed_links(value):
    """A link that '..' leaves again could select a different file. Inspect the shortest path first."""
    current, crossed = [], set()
    for part in Path(value).absolute().parts:
        if part != "..":
            current.append(part)
        elif len(current) > 1:
            crossed.add(Path(*current))
            current.pop()
    for path in sorted(crossed, key=lambda p: len(p.parts)):
        for directory in (*reversed(path.parents), path):
            try:
                info = directory.lstat()
            except (FileNotFoundError, NotADirectoryError):
                break
            if _is_link(info):
                raise PathRefused(value, "config", f"「{directory}」是連結，請改用實際位置")


def config_location(explicit):
    """Validate the configuration location before touching even the export."""
    if explicit is not None:
        return _checked_name(explicit, "config"), False
    override = os.environ.get(HOME_VARIABLE)
    if override is not None and (not Path(override).is_absolute() or override != override.strip()):
        raise PathRefused(override, "config", f"{HOME_VARIABLE} 須為本機絕對路徑")
    home, source = zmaharness_home()
    return _checked_name(home / CONFIG_NAME, "config"), source != HOME_VARIABLE


def _config_path(explicit):
    path, fallback = config_location(explicit)
    if explicit is not None:
        _refuse_crossed_links(explicit)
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
            raise ReviewError(f"找不到指定的 TOML 設定檔「{path}」") from None
        settings = {}
    except (UnicodeError, ValueError, LedgerError):
        raise ReviewError(f"無法安全讀取設定檔「{path}」，請確認它是一般的 UTF-8 TOML 檔案，不是連結") from None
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
        raise PathRefused(value, "state", "磁碟代號後缺少完整路徑")
    state = local_path(path.parent / state, kind="state")
    if (any(part.casefold().startswith(("onedrive", "dropbox", "google drive", "googledrive", "icloud"))
            for part in state.parts)
            or any(os.environ.get(k) and state.is_relative_to(os.environ[k])
                   for k in ("OneDrive", "OneDriveCommercial", "OneDriveConsumer"))):
        raise ReviewError("匯入狀態不可放在同步資料夾")
    return state, mode
