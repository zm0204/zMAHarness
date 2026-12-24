"""Prepare, check and look up the local image used by isolated development tests.

setup() pulls one official image by digest, then flattens its files into a
local image without any image configuration. Nothing is installed and the
container used for the export is never started. check() creates one empty
container and verifies every isolation condition. ready_image() only looks.
None of them falls back to the host, starts Docker or changes its settings.

Container names are recorded before creation. Image cleanup also requires
the immutable ID returned by import and a matching, exclusive tag.
"""
from contextlib import contextmanager
import errno
import os
from pathlib import Path
import re
import shutil
import sys
from tempfile import TemporaryDirectory
from uuid import uuid4

from . import delegate_workspace as dw, isolated_runner as ir
from .atomic_io import atomic_write
from .delivery_protocol.validator import decode_json
from .ledger import LedgerError, timestamp, utc_now


SOURCE_DIGEST = "sha256:608ead88b4be5e5f73e861b3fc7cc07076c9565a907051140a252e4d7be36534"
SOURCE = "docker.io/library/python:3.13-slim@" + SOURCE_DIGEST
CONFIRM = "--confirm-download"
_DOWNLOAD = "約 43 MB"
_DISK = "約 360 MB"
_IMAGE_ID = re.compile("sha256:[0-9a-f]{64}")
_TAG = re.compile("mah-isolation:[0-9a-f]{32}")
_RECORD_KEYS = {"image_id", "tag", "source", "source_digest", "created_at"}

_SETUP = f"請執行 mah isolation setup {CONFIRM}"
_NO_DEV_TESTS = "不用自測就不需要 Docker，拿掉 dev_tests 即可"
_REPORT = "請先不要使用隔離自測，並把上面的代號回報給維護者"
# reason: (what is wrong, what to do)
_TEXT = {
    "not_prepared": ("還沒有準備隔離自測用的映像檔", f"{_SETUP}。{_NO_DEV_TESTS}"),
    "record_invalid": ("mah 記錄的映像檔資料讀不出來或格式不對", f"{_SETUP}，重新準備。{_NO_DEV_TESTS}"),
    "source_outdated": ("這一版 mah 改用另一份官方映像檔，原本準備的已不適用", f"{_SETUP}。{_NO_DEV_TESTS}"),
    "image_missing": ("準備好的映像檔不見了", f"{_SETUP}，重新準備。{_NO_DEV_TESTS}"),
    "image_changed": ("映像檔和當初準備的不是同一份", f"{_SETUP}，重新準備。{_NO_DEV_TESTS}"),
    "image_not_clean": ("映像檔帶有多餘的設定", f"{_SETUP}，重新準備。{_NO_DEV_TESTS}"),
    "backend_missing": ("尚未安裝 Docker（找不到 Docker）",
                        f"請先安裝 Docker Desktop。在 WSL 使用時，還要在 Docker Desktop 開啟這個發行版的整合。{_NO_DEV_TESTS}"),
    "backend_unavailable": ("Docker Desktop 尚未啟動（連不上 Docker）",
                            f"請打開 Docker Desktop，等它啟動完成後再試一次。{_NO_DEV_TESTS}"),
    "backend_timeout": ("Docker 沒有在時限內回應", f"請確認 Docker Desktop 運作正常，稍後再試一次。{_NO_DEV_TESTS}"),
    "backend_platform": ("Docker 目前不是使用 Linux 容器", f"請在 Docker Desktop 切換到 Linux 容器後再試一次。{_NO_DEV_TESTS}"),
    "pull_failed": ("官方映像檔沒有下載完成", "請確認網路能連到 Docker Hub，再重新執行"),
    "source_mismatch": ("下載到的映像檔和指定的摘要不符", "請重新執行，仍然不符時" + _REPORT),
    "export_failed": ("無法取出官方映像檔的內容", "請確認磁碟空間足夠，再重新執行"),
    "import_failed": ("無法建立本機映像檔", "請確認磁碟空間足夠，再重新執行"),
    "unsafe_mount_path": ("狀態資料夾的路徑含有逗號、引號或換行，不能掛進容器", "請把 state_dir 改到不含這些字元的路徑"),
    "cleanup_unconfirmed": ("無法確認測試容器已經移除", "請確認 Docker Desktop 運作正常，再執行一次 mah isolation check"),
    "storage": ("無法讀寫 mah 的狀態資料夾", "請確認資料夾權限和磁碟空間，再試一次"),
    "in_use": ("仍有容器使用這份映像檔，未移除", "請等容器移除後再試"),
    "remove_failed": ("無法確認移除完成，可能仍有容器使用", "請檢查 Docker 後重跑 mah isolation remove --confirm-remove"),
    "tag_conflict": ("識別碼或標籤與紀錄不符，未移除", "請先核對映像檔與標籤"),
    "busy": ("另一個 mah isolation 指令正在執行", "請等它結束後再試一次"),
}
# Reasons that mean the environment is broken rather than not ready yet.
_VERIFY = {"record_invalid", "image_changed", "image_not_clean", "source_mismatch", "cleanup_unconfirmed"}
_CONDITIONS = (
    "沒有網路，只有容器自己的迴路介面",
    "只掛載一份唯讀的檔案複本，看不到專案其他檔案和主機檔案",
    "系統唯讀，檔案只能寫在 32 MB 的暫存空間，而且不能執行",
    "使用一般使用者身分，沒有任何特權，也不能提升權限",
    "上限為 1 個 CPU、256 MB 記憶體、64 個程序",
    f"最多存在 {ir._LIFETIME} 秒，沒有帶入主機的環境變數",
)


def _error(reason):
    # An unlisted reason is a Docker step, one isolation condition or an
    # unreadable response.
    problem, action = _TEXT.get(reason) or (
        ("Docker 沒有完成必要的步驟", "請確認 Docker Desktop 運作正常，再試一次")
        if reason.endswith("_failed") else ("Docker 回報的隔離條件和要求不符", _REPORT))
    code = 30 if reason not in _TEXT or reason in _VERIFY else 14
    return LedgerError(code, f"隔離自測環境不能使用。{problem}（{reason}）。{action}。"
                             "mah 不會改成在這台電腦上直接執行測試。")


@contextmanager
def _explained():
    try:
        yield
    except ir._Blocked as exc:
        raise _error(str(exc)) from exc
    except (LedgerError, OSError) as exc:  # Links and network paths are refused.
        raise _error("storage") from exc
    except (ValueError, KeyError, TypeError, AttributeError, RuntimeError) as exc:
        raise _error("invalid_evidence") from exc


def _folder(state):
    return Path(state) / "isolation"


@contextmanager
def _exclusive(state):
    """One setup or check at a time. The lock ends with the process."""
    folder = _folder(state)
    folder.mkdir(mode=0o700, parents=True, exist_ok=True)
    folder = dw._directory(folder)
    with (folder / ".lock").open("a+b") as lock:
        try:
            if os.name == "nt":
                import msvcrt
                lock.seek(0)
                msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            if exc.errno not in (errno.EACCES, errno.EAGAIN):
                raise
            raise ir._Blocked("busy") from None
        # Only this lock's holder uses the fixed folder, so an interrupted
        # command cannot leave more than one behind.
        root = folder / "work"
        if os.path.lexists(root):
            shutil.rmtree(dw._directory(root))
        root.mkdir(mode=0o700)
        try:
            yield folder, ir._Docker(root, (Path(state),))
        finally:
            shutil.rmtree(root, ignore_errors=True)


def _read(path, reason):
    try:
        return decode_json(path.read_bytes())
    except FileNotFoundError:
        return None
    except (ValueError, RecursionError):
        raise ir._Blocked(reason) from None


def _record(folder):
    record = _read(folder / "image.json", "record_invalid")
    ir._require(record is not None, "not_prepared")
    ir._require(type(record) is dict and record.keys() == _RECORD_KEYS
                and all(type(value) is str for value in record.values())
                and _IMAGE_ID.fullmatch(record["image_id"]) and _TAG.fullmatch(record["tag"]), "record_invalid")
    return record


def _tagged(docker, tag):
    """The image ID behind a tag, or None. A daemon failure is not an absence."""
    found = docker.call(["image", "ls", "--quiet", "--no-trunc", "--filter", "reference=" + tag])
    return found.decode("ascii").strip() or None


def _require_clean(docker, image):
    item, = decode_json(docker.call(["image", "inspect", image]))
    ir._require(item["Id"] == image and item["Os"] == "linux", "image_changed")
    # Every image setting, including environment, volumes, hooks and labels.
    ir._require(not any((item["Config"] or {}).values()), "image_not_clean")


def _verified_image(folder, docker):
    record = _record(folder)
    ir._require(record["source"] == SOURCE and record["source_digest"] == SOURCE_DIGEST, "source_outdated")
    docker.require_linux()
    found = _tagged(docker, record["tag"])
    ir._require(found, "image_missing")
    ir._require(found == record["image_id"], "image_changed")
    _require_clean(docker, record["image_id"])
    return record


def ready_image(manager):
    """Return the prepared local image ID, or raise LedgerError with the reason.

    A quick look for the team flow. No download, container or settings change.
    Each run still creates and verifies its own container.
    """
    with _explained():
        state = Path(manager.database).parent
        folder = _folder(state)
        if os.path.lexists(folder / "image.json"):
            _record(folder)
            with TemporaryDirectory(dir=dw._directory(folder)) as root:
                return _verified_image(folder, ir._Docker(Path(root), (state,)))["image_id"]
        with TemporaryDirectory() as root:
            ir._Docker(Path(root), (state,)).require_linux()
        _record(folder)


def _remember(folder, **names):
    atomic_write(folder / "pending.json", dw.canonical(names))


def _forget(folder):
    (folder / "pending.json").unlink(missing_ok=True)


def _retain(folder, tag, image, reason):
    # Keep the evidence without blocking future setup or retrying a disputed ID.
    atomic_write(folder / f"retained-{tag.split(':')[1]}.json",
                 dw.canonical(dict(tag=tag, image_id=image, reason=reason)))
    print(f"已保留映像檔，未刪除 {tag}（{image or '識別碼未知'}）。{reason}。請手動核對。", file=sys.stderr)


def _remove_image(folder, docker, tag, image):
    found = _tagged(docker, tag)
    if not image:
        if found:  # An interrupted import, or a legacy tag-only entry.
            _retain(folder, tag, None, "沒有匯入時的識別碼")
        return
    if found != image:
        _retain(folder, tag, image, "標籤已指向別的映像檔" if found else "查不到原標籤")
        return
    try:
        item, = decode_json(docker.call(["image", "inspect", image]))
    except ir._Blocked as exc:
        if str(exc) != "image_failed":
            raise
        _retain(folder, tag, image, "查不到映像檔詳細資料")
        return
    if item.get("Id") != image or item.get("RepoTags") != [tag]:
        _retain(folder, tag, image, "識別碼或標籤清單與紀錄不符")
        return
    # Even a tag transfer after the last check cannot redirect this removal.
    docker.call(["image", "rm", image], timeout=60)


def _remove_leftovers(folder, docker):
    """Finish interrupted work without inferring ownership from a tag."""
    pending = _read(folder / "pending.json", "cleanup_unconfirmed")
    if pending is None:
        return
    ir._require(type(pending) is dict and pending.keys() <= {"container", "tag", "image_id"}
                and all(type(value) is str for value in pending.values())
                and ("tag" not in pending or _TAG.fullmatch(pending["tag"]))
                and ("image_id" not in pending or ("tag" in pending and _IMAGE_ID.fullmatch(pending["image_id"]))),
                "cleanup_unconfirmed")
    if "container" in pending:
        ir._require(ir._CONTAINER_NAME.fullmatch(pending["container"]), "cleanup_unconfirmed")
        docker.remove(pending["container"])
    if "tag" in pending:
        try:
            current = _record(folder)
        except ir._Blocked as exc:
            if str(exc) != "not_prepared":
                _retain(folder, pending["tag"], pending.get("image_id"), "無法核對目前使用的映像檔紀錄")
                _forget(folder)
                return
            current = None
        tag, image = pending["tag"], pending.get("image_id")
        # A crash between publication and forgetting must never remove the live ID.
        if not current or (tag != current["tag"] and image != current["image_id"]):
            _remove_image(folder, docker, tag, image)
        elif tag != current["tag"] or image != current["image_id"]:
            matched = "標籤" if tag == current["tag"] else "識別碼"
            _retain(folder, tag, image, f"待清紀錄只有{matched}與現用映像檔相符")
    _forget(folder)


def _remove_previous(folder, docker, previous):
    _remember(folder, tag=previous["tag"], image_id=previous["image_id"])
    _remove_leftovers(folder, docker)


def _probe(docker, image, before_create):
    """The same creation and verification as a test run, with no files."""
    (docker.root / "work").mkdir()
    report = dict(cleanup="not_needed", evidence=None)
    try:
        docker.execute(image, ir._digest({}), None, report, before_create)
        ir._require(report["cleanup"] == "removed", "cleanup_unconfirmed")
    finally:
        (docker.root / "work").rmdir()
    return report


def check(state):
    """Create one empty container, verify every condition and remove it."""
    with _explained():
        folder = _folder(state)
        if os.path.lexists(folder / "image.json"):
            _record(folder)
        else:
            with TemporaryDirectory() as root:
                ir._Docker(Path(root), (Path(state),)).require_linux()
            _record(folder)
        with _exclusive(state) as (folder, docker):
            docker.require_linux()
            _remove_leftovers(folder, docker)
            record = _verified_image(folder, docker)
            report = _probe(docker, record["image_id"], lambda name: _remember(folder, container=name))
            _forget(folder)
            return dict(record, evidence=report["evidence"])


def _has_source(docker):
    try:
        item, = decode_json(docker.call(["image", "inspect", SOURCE]))
    except ir._Blocked as exc:
        if str(exc) != "image_failed":
            raise
        return False
    ir._require(any(name.endswith("@" + SOURCE_DIGEST) for name in item["RepoDigests"]), "source_mismatch")
    return True


def _build(folder, docker):
    """Copy only the files. The new image gets no environment, command or label."""
    name, tag = "mah-test-" + uuid4().hex, "mah-isolation:" + uuid4().hex
    archive = docker.root / "image.tar"
    _remember(folder, container=name, tag=tag)
    docker.call(["create", "--name", name, "--pull=never", "--network=none", SOURCE], timeout=60)
    docker.call(["export", "--output", str(archive), name], timeout=300)
    docker.remove(name)
    _remember(folder, tag=tag)
    raw = docker.call(["import", str(archive), tag], timeout=300)
    ir._require(re.fullmatch(rb"sha256:[0-9a-f]{64}(?:\r?\n)?", raw), "import_failed")
    image = raw.strip().decode("ascii")
    _remember(folder, tag=tag, image_id=image)
    archive.unlink()
    ir._require(_tagged(docker, tag) == image, "image_changed")
    _require_clean(docker, image)
    _probe(docker, image, lambda container: _remember(folder, container=container, tag=tag, image_id=image))
    ir._require(_tagged(docker, tag) == image, "image_changed")
    _require_clean(docker, image)
    return dict(image_id=image, tag=tag, source=SOURCE, source_digest=SOURCE_DIGEST, created_at=timestamp(utc_now()))


def setup(state, *, progress=lambda text: None):
    """Return (record, downloaded, built). Repeating it changes nothing."""
    with _explained(), _exclusive(state) as (folder, docker):
        docker.require_linux()
        _remove_leftovers(folder, docker)
        previous = None
        try:
            previous = _record(folder)
            return _verified_image(folder, docker), False, False
        except ir._Blocked as exc:
            if str(exc) not in ("not_prepared", "record_invalid", "source_outdated",
                                "image_missing", "image_changed", "image_not_clean"):
                raise
        downloaded = not _has_source(docker)
        if downloaded:
            progress(f"正在下載官方映像檔（{_DOWNLOAD}）。")
            docker.call(["pull", "--quiet", SOURCE], timeout=1800)
            ir._require(_has_source(docker), "source_mismatch")
        progress("正在建立本機映像檔，過程不連網。")
        try:
            record = _build(folder, docker)
        except BaseException:
            try:
                _remove_leftovers(folder, docker)
            except (ir._Blocked, OSError):
                pass  # Still recorded. The next setup or check retries it.
            raise
        atomic_write(folder / "image.json", dw.canonical(record))
        (folder / "removing.json").unlink(missing_ok=True)
        _forget(folder)
        if previous:
            try:
                _remove_previous(folder, docker, previous)
            except ir._Blocked:
                print("無法核對或移除舊映像檔，已保留待清理紀錄。請再執行 mah isolation check。", file=sys.stderr)
        return record, downloaded, True


def _source_status(state):
    """Distinguish missing Docker, stopped Docker Desktop, wrong container OS, and image presence."""
    try:
        with TemporaryDirectory() as root:
            docker = ir._Docker(Path(root), (Path(state),))
            docker.require_linux()
            if _has_source(docker):
                return "官方映像檔已經在這台電腦上，不會重複下載。"
            digests = docker.call(["image", "ls", "--digests", "--format", "{{.Digest}}", "python"])
            if all(d == "<none>" or (_IMAGE_ID.fullmatch(d) and d != SOURCE_DIGEST)
                   for d in digests.decode("ascii").split()):
                return "這台電腦沒有指定的官方映像檔。"
    except ir._Blocked as exc:
        reason = str(exc)
        if reason == "backend_missing":
            return ("尚未安裝 Docker（找不到 Docker，無法確認這台電腦是否已有官方映像檔）。"
                    "請先安裝 Docker Desktop（在 WSL 使用時，還要在 Docker Desktop 開啟這個發行版的整合）。")
        if reason == "backend_unavailable":
            return ("Docker Desktop 尚未啟動（連不上 Docker，無法確認這台電腦是否已有官方映像檔）。"
                    "請打開 Docker Desktop，等它啟動完成後再試一次。")
        if reason == "backend_timeout":
            return "Docker 沒有在時限內回應（無法確認這台電腦是否已有官方映像檔）。請確認 Docker Desktop 運作正常後再試一次。"
        if reason == "backend_platform":
            return "Docker 目前不是使用 Linux 容器（無法確認這台電腦是否已有官方映像檔）。請在 Docker Desktop 切換到 Linux 容器後再試一次。"
    except (OSError, ValueError, KeyError, TypeError, AttributeError, RuntimeError):
        pass
    return "無法確認這台電腦是否已有官方映像檔。"


def remove(state, *, confirm=False):
    """Keep the original binding through a crash between Docker and local cleanup."""
    with _explained():
        folder = _folder(state)
        marker = folder / "removing.json"
        if not os.path.lexists(folder / "image.json"):
            if confirm and os.path.lexists(marker):
                # Interrupted after unlinking image.json. Never touch a replacement.
                with _exclusive(state) as (folder, _):
                    if not os.path.lexists(folder / "image.json"):
                        marker.unlink(missing_ok=True)
            return "這個狀態資料夾沒有已準備的本機映像檔。"
        folder = dw._directory(folder)
        dw._info(folder / "image.json", False)
        if not confirm:
            record = _record(folder)
            return (f"只列出本機映像檔 {record['tag']}（{record['image_id']}），尚未移除。"
                    "確認後請執行 mah isolation remove --confirm-remove。")
        with _exclusive(state) as (folder, docker):
            dw._info(folder / "image.json", False)
            record = _record(folder)
            tag, image = record["tag"], record["image_id"]
            ir._require(record["source"] == SOURCE and record["source_digest"] == SOURCE_DIGEST, "source_outdated")
            docker.require_linux()
            found = _tagged(docker, tag)
            if found is None:
                ir._require(_read(marker, "record_invalid") == record, "image_missing")
            else:
                ir._require(found == image, "tag_conflict")
                item, = decode_json(docker.call(["image", "inspect", image]))
                ir._require(item["Id"] == image and item["RepoTags"] == [tag], "tag_conflict")
                ir._require(item["Os"] == "linux" and not any((item["Config"] or {}).values()), "image_not_clean")
                users = docker.call(["ps", "--all", "--quiet", "--filter", "ancestor=" + image])
                ir._require(not users.strip(), "in_use")
                ir._require(_tagged(docker, tag) == image, "tag_conflict")
                atomic_write(marker, dw.canonical(record))
                try:
                    docker.call(["image", "rm", "--no-prune", image], timeout=60)
                except ir._Blocked as exc:
                    raise ir._Blocked("remove_failed") from exc
                ir._require(_tagged(docker, tag) is None, "remove_failed")
            (folder / "image.json").unlink()
            marker.unlink(missing_ok=True)
            return f"已移除本機映像檔 {tag}（{image}）。官方映像檔保留。需要時{_SETUP}。"


def add_commands(groups):
    actions = groups.add_parser("isolation", help="準備、檢查或移除隔離自測環境").add_subparsers(dest="action", required=True)
    prepare = actions.add_parser("setup", allow_abbrev=False, help="唯讀查詢官方映像檔，加上確認參數才會準備環境",
                                 description="預設只查詢官方映像檔並列出計畫，查不到也不下載或建立。")
    prepare.add_argument(CONFIRM, action="store_true", help="同意下載官方映像檔並建立本機映像檔")
    clean = actions.add_parser("remove", allow_abbrev=False, help="列出或移除本狀態資料夾的本機映像檔",
                               description="預設只列出。保留官方映像檔，使用中或標籤不符時不移除。")
    clean.add_argument("--confirm-remove", action="store_true", help="確認移除這份本機映像檔")
    actions.add_parser("check", help="建立一個空容器，核對全部隔離條件後移除",
                       description="核對隔離條件。待清映像檔只有標籤或識別碼相符時會保留並提示。")


def command(state, args, *, hint=str):
    """hint adds the caller's --config to every command shown to the user."""
    if args.action == "remove":
        print(hint(remove(state, confirm=args.confirm_remove)))
        return 0
    if args.action == "check":
        result = check(state)
        print("隔離自測環境可以使用。已建立一個空容器，核對後移除。")
        print("\n".join("- " + text for text in _CONDITIONS))
        print(f"本機映像檔 {result['image_id']}")
        return 0
    if not args.confirm_download:
        print(hint(f"""{_source_status(state)}
這次只查詢，沒有下載或建立。確認後才會準備隔離自測環境。
- 需要時下載官方 Python 映像檔 {SOURCE}
  來源是 Docker Hub，下載量{_DOWNLOAD}。已經下載過就不會再下載。
- 用它的檔案建立一份沒有多餘設定的本機映像檔，過程不連網，也不安裝其他東西。
- 建立一個空容器核對隔離條件，完成後移除。
每個狀態資料夾的本機映像檔約 172 MB，可用 mah isolation remove 查看移除方式。
兩份映像檔合計占用磁碟{_DISK}。Docker Desktop 必須正在執行，mah 不會自己打開它。
{_NO_DEV_TESTS}。
同意的話，請執行 mah isolation setup {CONFIRM}"""))
        if (_folder(state) / "image.json").is_file():
            print(hint("這台電腦已有準備過的紀錄，可以先執行 mah isolation check 確認能不能用。"))
        return 0
    record, downloaded, built = setup(state, progress=lambda text: print(text, flush=True))
    if built:
        print("隔離自測環境已準備好。" + ("" if downloaded else "官方映像檔已經在這台電腦上，沒有重複下載。"))
    else:
        print("隔離自測環境先前已準備好，這次沒有下載或建立任何東西。")
    print(hint(f"本機映像檔 {record['image_id']}\n名稱 {record['tag']}\n需要重新核對時，請執行 mah isolation check"))
    return 0
