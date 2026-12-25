"""Chinese explanations for mah joint: what happened, which file, whether the project changed, what to do next.

The checks themselves keep their short internal wording, which the ledger tests and the handoff code rely on.
Only the command line translates it, so no check, exit code or stored record depends on this table.
"""
from contextlib import closing
import re
import sqlite3

STATUS = "執行 mah joint status --task-id {task} 查看目前進度"
TAKEOVER = "執行 mah joint takeover --task-id {task} --controller <主控代稱> 查看目前進度和租約"
PREPARE = "修正後重新執行 mah joint prepare"
RENEW = "改用新的任務代號，重新執行 mah joint prepare 並請作者核准"
REPORT = "重新執行 mah joint report --task-id {task}，把最新報告交給作者"
AUDIT = "保留現有檔案，用 mah joint status --task-id {task} 找出 Run 代號，再用 mah audit <Run 代號> 查看紀錄"

# (explanation, next step, internal wordings). {0} repeats the text a wording quotes.
_TABLE = (
    # ---- Preparing a card
    ("任務代號格式不對，只能用英數字、底線和連字號，最多 64 個字元", PREPARE, ("Invalid task identifier",)),
    ("找不到這個共同開發任務", "核對任務代號，還沒出卡就先執行 mah joint prepare", (
        "Unknown joint task: run prepare first", "Joint card does not exist", "Card not found", "No prepared task")),
    ("驗收計畫至少要有一項測試", PREPARE, ("At least one independent acceptance test is required",)),
    ("驗收計畫的每一項都要有 test_id 和 argv，可另加 cwd_relative，不能有其他欄位", PREPARE, (
        "Each test needs test_id and argv (optional cwd_relative)", "acceptance_plan must be a sequence of test specifications",
        "integration_plan must be a non-empty sequence of test specifications")),
    ("驗收計畫的 test_id 必須是不重複的英數字代號", PREPARE, ("Test IDs must be unique identifiers",)),
    ("驗收計畫的 argv 必須是非空白字串組成的清單，不能是空的", PREPARE, ("argv must be a non-empty list of strings",)),
    ("驗收計畫的 cwd_relative 必須是專案內的相對路徑", PREPARE, ("cwd_relative must be a relative path",)),
    ("主控和 Worker 都至少要負責一個檔案，路徑要逐一列出", PREPARE, (
        "Explicit file lists required", "Both participants need a write scope", "File paths must be strings",
        "Empty snapshot scope", "shared_visibility must be a boolean", "Invalid write scope")),
    ("同一個檔案分給了兩方", PREPARE, (
        "Overlapping participant scopes", "Overlapping or inconsistent scopes", "Snapshot path collision",
        "Duplicate write scope path")),
    ("列出的檔案有的不存在，或不在這個 Git 專案裡。只能修改已經存在的檔案", PREPARE, (
        "All selected files must exist", "Missing participant file", "Modify/delete target is absent from baseline",
        "Read scope must name an existing or tracked file", "Create target already exists in source or baseline")),
    ("檔案路徑不安全。請用專案內的相對路徑，以 / 分隔", PREPARE, (
        "Expected an explicit relative file path", "Unsafe snapshot path", "Snapshot requires local paths",
        "Explicit scope includes an excluded path", "Excluded path inside snapshot", "Invalid project exclusion records")),
    ("--repo 必須是 Git 專案的根目錄", PREPARE, ("Source must be a Git worktree root",)),
    ("檔案必須是一般的 UTF-8 文字檔，不能含疑似密碼或金鑰、空字元，也不能是 Git LFS 指標", PREPARE, (
        "Snapshot requires UTF-8 text without secrets, NUL or LFS pointers",)),
    ("只能整合 UTF-8 文字檔，{0} 不是", "把 {0} 存成 UTF-8 後再試一次", ("Only UTF-8 text files can be integrated: {}",)),
    ("檔案不能是連結、捷徑或特殊檔案", PREPARE, ("Snapshot refuses links, reparse points and special files",)),
    ("檔案數量或大小超過上限", "縮小檔案範圍後重新執行 mah joint prepare", (
        "Snapshot file byte budget exceeded", "Snapshot file count budget exceeded", "Snapshot total byte budget exceeded",
        "Snapshot aggregate budget exceeded", "Git blob exceeds snapshot file budget", "Candidate too large",
        "Snapshot limits can only reduce the fixed budgets")),
    ("這個 Git 專案的設定目前不支援。不能使用 sparse checkout、子模組、巢狀專案，或含未完成合併與隱藏項目的 index", PREPARE, (
        "Sparse checkout is unsupported", "Unrecognized index flags", "Snapshot cannot cross a nested Git repository",
        "Snapshot requires full stage-0 index without intent-to-add or hidden entries",
        "Git metadata, submodules and link modes are forbidden")),
    ("讀取 Git 專案失敗", "確認 Git 已安裝、專案可以正常執行 git status，再試一次", (
        "Trusted Git executable required", "Read-only source Git query failed",
        "Read-only source Git query failed: blob content does not match object ID")),
    ("狀態資料夾不能放在 Git 專案裡，工作副本和控制資料也必須分開", "調整本機設定的 paths 後再試一次", (
        "Snapshot storage must stay outside Git worktrees", "Worker and control storage must be disjoint",
        "Worker control storage must be disjoint from pair and source storage",
        "Staging directory must be separate from source, workspaces and control files",
        "Overlay delivery must be separate from the new snapshot")),
    ("這個任務代號已經用過，或上次準備到一半中斷", "查看原任務的 mah joint status，要重新開始就換一個任務代號", (
        "Task already reserved. Inspect existing state before continuing", "Snapshot already exists; refusing overwrite",
        "Incomplete task preparation", "Incomplete pending snapshot", "Invalid pending snapshot time",
        "Ambiguous pending workspace", "Unexpected pending snapshot contents", "Invalid pending snapshot receipt",
        "Pending snapshot differs from verified inputs", "Snapshot appeared during preparation",
        "Workspace appeared during preparation", "Card ID already exists",
        "Worker run already exists; inspect existing state instead of proposing again")),
    ("同一個任務已經有兩張提案", RENEW, ("Task already has two proposals; --override-suggestion-limit is required",)),
    # ---- The project moved on. The command line adds the file names.
    ("專案檔案、HEAD 或 index 在出卡後有變動", STATUS, (
        "Selected source or HEAD/index tree is stale", "Stale common baseline", "Source changed during preparation",
        "Selected source changed during snapshot creation", "Snapshot inputs changed during preparation",
        "File changed during snapshot read", "Selected source, common base, HEAD or index changed",
        "HEAD, index or ignore rules changed", "Source/base changed; invalidate instead", "Joint common baseline changed",
        "Source is no longer the original Git worktree root", "Absent source changed", "Read-only source changed",
        "Target changed before backup", "File changed: {}", "File changed during fingerprint read")),
    # ---- Approval
    ("這張共同開發卡還沒有核准", "請作者看完整張卡片並核准，再用 mah grant approve 記錄", (
        "The joint card has not been approved", "Awaiting explicit user approval", "An approved active grant is required",
        "An approved grant is required", "Joint grant does not exist")),
    ("作者拒絕了這張共同開發卡", RENEW, ("Joint task proposal was rejected",)),
    ("這次核准已經過期或關閉", RENEW, (
        "Joint approval expired or closed", "Grant has expired or closed", "Joint approval closed or superseded",
        "The joint approval has expired or closed; ask the user to approve a new joint card")),
    ("同一個專案核准了另一張卡，這次核准已經失效", RENEW, (
        "Grant has been superseded", "An active grant for this repository is required")),
    ("這次核准的派工次數已經用完", STATUS, ("Grant has no remaining dispatches",)),
    ("這張舊版卡片的整合卡要由作者在互動終端親手核准", "請作者執行 mah grant approve {1} --sha {2} --via manual_cli，再重新整合", (
        "Approve integration card {} in an interactive terminal: mah grant approve {} --sha {} --via manual_cli",)),
    ("任務檔和核准時的內容不同", "改用出卡時的任務檔。要改任務就重新出卡", (
        "Task SHA-256 differs from the approved scope", "Worker run task digest does not match approved card")),
    ("Worker 的轉接器、模型或 CLI 版本和核准的卡片不同", "照卡片派工。要更換就重新出卡", (
        "Worker adapter differs from the approved card", "Joint Worker adapter, profile and CLI version do not match",
        "Worker run target or CLI version does not match the approved card", "Request is outside the grant scope",
        "Timeout differs from the approved scope")),
    ("卡片、核准紀錄和工作副本互相對不上", AUDIT, (
        "Multiple grants for one integration card", "Multiple grants for one joint card", "Grant does not belong to this card",
        "Grant scope no longer matches its approved card", "Stored card digest does not match card content",
        "Card is not a valid joint collaboration record", "Joint task or repo mismatch",
        "Worker workspace does not match approved scope", "Malformed joint task metadata",
        "Malformed joint participant metadata", "Joint metadata does not match bound worker snapshot",
        "Either card_id or grant_id is required", "Reopened pair does not match trusted Ledger record",
        "Reopened pair scopes do not match trusted Ledger record", "Worker run belongs to a different grant",
        "Worker run grant does not match joint grant", "Worker run workspace does not match approved scope",
        "Integrated delivery or frozen plan differs from the approved joint card",
        "The approved joint card has no integration acceptance plan", "Missing Grant or card binding", "Invalid command card",
        "Joint Grant binding mismatch", "Invalid joint command binding", "Joint command target changed", "Joint card changed",
        "Foreign joint task", "Foreign integration card", "Foreign integration Run", "Only modifications are supported",
        "Conflicting integration proposal. Inspect the ledger and sealed review",
        "Invalid integration proposal. Inspect the ledger and sealed review")),
    # ---- The Worker
    ("另一個派工還在執行", "等它結束再試一次", ("Another run is still active",)),
    ("Worker 還沒有執行", "先核准卡片並執行 mah joint dispatch", ("Worker has not run", "Worker run has not started")),
    ("這個任務已經派過工，不能重派", STATUS, (
        "Worker run already exists; inspect existing state instead of redispatching", "Run ID has already been reserved")),
    ("{0} 不接受離線替身的參數", "拿掉 --edits-file 後再試一次", ("{} does not accept offline edits or scenarios",)),
    ("離線替身的修改檔必須是 JSON 物件，內容為相對路徑對應完整文字", "修正 --edits-file 後再試一次", (
        "Offline worker edits must map relative paths to text strings", "Unknown offline worker scenario")),
    ("Worker 在啟動前就停住（{0}）", STATUS, ("Worker run stopped before launch ({})",)),
    ("Worker 的程序已經結束，結果還沒有收件", "執行 mah joint accept-worker --task-id {task}", (
        "Worker process ended with verified completion; reconcile before continuing",)),
    ("無法確認 Worker 是否還在執行（{0}）", AUDIT + "，不要重派", (
        "Worker process status is {}; inspect before acting", "Worker run requires inspection ({})",
        "Unrecognized worker run state: {}")),
    ("Worker 沒有交出成果就結束了（{0}）", AUDIT + "。要繼續就重新出卡", ("Worker run ended without deliverable result ({})",)),
    ("Worker 完成了，但沒有修改任何檔案", AUDIT + "。要繼續就重新出卡", (
        "Worker completed without supplying file changes", "Worker sealed delivery has no file changes")),
    ("Worker 的交付已經被拒絕或捨棄", AUDIT, (
        "Worker delivery was rejected", "Worker delivery was {}", "Worker run acceptance status blocks staging")),
    ("Worker 的交付已經合併過", STATUS, ("Worker delivery has already been merged",)),
    ("Worker 的交付沒有通過安全閘門", AUDIT, (
        "Worker delivery was blocked by the security gate", "Worker delivery did not pass the gate")),
    ("Worker 的交付還在檢查", "稍後再執行 mah joint status --task-id {task}", ("Worker delivery gate check is still pending",)),
    ("Worker 的部分還沒有驗收", "先執行 mah joint accept-worker --task-id {task}", (
        "Worker delivery must be sealed before archiving joint review",
        "Worker delivery must be valid, gate-ready, verified and not rejected before archiving joint review",
        "Unsealed worker run must be COLLECTING and PENDING to stage")),
    ("Worker 還沒有可以驗收的成果", STATUS, (
        "Worker delivery is not ready", "Worker delivery is not valid and gate-ready", "Joint task is not ready to stage")),
    ("Worker 回報的狀態是 {0}，沒有完成", AUDIT, ("Worker reported non-completed status: {}",)),
    ("Worker 回報的檔案和實際修改的檔案不同", AUDIT, ("Worker result changed_files contradicts workspace changes",)),
    ("Worker 嘗試存取核准範圍以外的檔案，或缺少相關紀錄", AUDIT + "。要繼續就重新出卡", (
        "Worker attempted access outside the approved workspace or lacks boundary evidence",)),
    ("Worker 改到了只能讀的檔案，或新增、刪除了檔案", AUDIT, (
        "Read-only input changed", "Unexpected file addition or deletion", "File mode changed",
        "Worker sealed delivery changed file mode")),
    ("Worker 的工作副本在派工前就已經被改過", RENEW, ("Worker workspace already differs from baseline before launch",)),
    ("專案有變動，暫時無法核對 Worker 的成果", STATUS, ("Worker result cannot be checked until the project matches the card",)),
    ("Worker 的結果或執行紀錄不完整，無法採用", AUDIT, (
        "Worker sealed delivery is not verified", "Worker completion evidence is missing or invalid",
        "Worker exited with nonzero status", "Worker sealed delivery receipt does not match bound run",
        "Worker result artifact cannot be read", "Worker result artifact cannot be read safely: {}",
        "Worker sealed result digest does not match delivery receipt", "Worker result does not match schema",
        "Worker result violates restricted edit contract", "Worker delegate execution evidence is missing",
        "Worker delegate execution evidence is unreadable or malformed",
        "Worker delegate execution evidence is incomplete or invalid",
        "Worker sealed execution evidence does not match delivery receipt",
        "Worker unsealed execution evidence differs from sealed delivery",
        "Worker sealed delivery does not match bound snapshot", "Worker sealed delivery verification failed: {}",
        "Worker delivery is {}", "Worker workspace: {}", "Offline writer tree-empty marker already exists",
        "Offline writer process-tree observation could not be confirmed")),
    ("只能安全核對既有的 Run，或把它標記為失敗", STATUS, ("Only safe reconciliation or mark_failed is supported",)),
    # ---- The Controller's part and integration
    ("主控還沒有修改自己負責的檔案", "在 controller_workspace 完成修改後再試一次", (
        "Waiting for controller edits", "Participant has not supplied changes")),
    ("主控的工作副本有問題，可能改到只能讀的檔案，或新增、刪除了檔案", "還原 controller_workspace 裡不屬於主控的變更，再試一次", (
        "Controller workspace: {}",)),
    ("整合期間有人改了主控或 Worker 的檔案", "停止編輯 controller_workspace，再執行一次 mah joint integrate --task-id {task}", (
        "Participant changed during read", "Participant changed during collection", "Participant changed during staging",
        "Controller changed during staging", "Worker sealed delivery changed during staging",
        "Worker run or delivery state changed during staging", "Worker run state changed during staging",
        "Candidate differs from checked inputs", "Candidate mode or bytes changed during staging",
        "Shared input differs between participants")),
    ("雙方都沒有實際變更，沒有東西可以整合", STATUS, ("The joint candidate has no changes to integrate",)),
    ("還沒有整合", "先執行 mah joint integrate --task-id {task}", (
        "Integrate first", "Run accept first", "Nothing to reject: the task was not integrated", "Nothing to recover")),
    ("整合結果還沒有收件", "執行 mah joint integrate --task-id {task} 接續", ("Integrated delivery not collected",)),
    ("整合成果沒有通過安全閘門，或已經有最後決定", STATUS, (
        "Delivery is not gate-ready", "Delivery no longer pending", "Delivery is not pending and gate-ready")),
    ("整合成果和封存的候選內容不同", AUDIT, (
        "Integration edits differ from the sealed review", "Shared baseline visibility is required for candidate review archiving")),
    # ---- Acceptance, report and decision
    ("整合成果還沒有通過獨立驗收，或已經有最後決定", "執行 mah joint accept --task-id {task}。已經有決定就用 mah joint status 查看", (
        "Integrated delivery is not pending and verified",)),
    ("還沒有出報告", "先執行 mah joint report --task-id {task}，把報告交給作者", ("Build the report first",)),
    ("這份報告不能採納", REPORT, ("The report does not allow apply",)),
    ("報告或驗收紀錄剛剛有更新", REPORT, (
        "Verification changed while loading the delivery", "Joint verification changed", "Pending report changed")),
    ("報告和目前的驗收紀錄對不上", AUDIT, (
        "Joint candidate and independent verification differ", "Verified tests differ from the frozen acceptance plan",
        "Invalid joint report reference", "Stored report does not match")),
    ("報告已經交給作者等待決定，不能換一份摘要", "請作者決定採納或拒絕", ("Cannot replace the pending report",)),
    ("獨立驗收已經過期", "先執行 mah joint accept --task-id {task}，再出一份新報告", ("Acceptance expired. Check joint takeover",)),
    # ---- Handoff and recovery
    ("另一個操作正在處理這個任務", "等它結束，再執行 mah joint status --task-id {task}", (
        "Joint task is busy. Inspect status before continuing",)),
    ("任務已經交給另一位主控，或提供的租約不是最新的", TAKEOVER, ("Controller fenced", "Controller fenced. Use mah joint takeover")),
    ("這個任務沒有交接過，不需要租約或檔案確認雜湊", "拿掉 --lease 和 --confirm-controller-sha256 後再試一次", (
        "Unknown controller lease", "No controller transfer recorded", "Unexpected controller confirmation")),
    ("現在不能做這個動作", TAKEOVER, ("Action blocked. Check joint takeover",)),
    ("寫回已經停止，不能再做這個動作", STATUS, ("Action blocked. Writeback has stopped",)),
    ("已交接的任務不能重派", RENEW, ("Redispatch requires separate user approval and a new card",)),
    ("任務代號的大小寫和原任務不同，原本是 {0}", "改用原本的寫法再試一次", ("Use the recorded task spelling: {}",)),
    ("任務代號的寫法和原任務不同", "核對原本的寫法再試一次", ("Check the original task spelling",)),
    ("主控的檔案在交接後有變動", "用 mah joint takeover 檢閱差異，再加上 --confirm-controller-sha256", (
        "Controller files changed. Review joint takeover and use --confirm-controller-sha256",
        "Controller changed during integration. Review joint takeover", "Controller scope changed", "Integration target changed")),
    ("主控的檔案和已封存的整合內容不同", "先保留新的修改，把 controller_workspace 還原成封存的版本再整合", (
        "Restore the controller files to the sealed review",)),
    ("無法核對主控的檔案，沒有交接", STATUS, (
        "Cannot verify controller files. Inspect joint status before transfer", "Cannot verify controller files. Inspect joint status")),
    ("這個交接代號已經用在不同的交接", "換一個新的 --operation-id 再試一次", ("Conflicting operation replay", "Superseded operation")),
    ("交接紀錄不完整或對不上", "還原完整的帳本，再執行 mah joint takeover", (
        "Incomplete handoff history. Restore the complete ledger before continuing", "Handoff head mismatch",
        "Invalid handoff history. Check the complete ledger before continuing",
        "{}. Inspect the complete handoff history before continuing")),
    ("沒有需要接續的寫回", STATUS, ("No pending writeback",)),
    ("寫回紀錄和作者的決定對不上，沒有繼續", "不要手動修改專案，先" + AUDIT, (
        "Foreign writeback", "Missing writeback decision", "Writeback decision mismatch", "Missing writeback journal",
        "Missing integration Run for recovery", "Foreign recovery target", "Unexpected recovery participants",
        "Recovery handoff mismatch", "Invalid writeback progress", "Foreign recovery plan",
        "Pending writeback changed before recovery", "Invalid writeback marker", "Missing writeback start",
        "Invalid writeback history", "Writeback restarted after recovery", "Recovery without prior writes",
        "Missing writeback outcome")),
    ("找不到指定的 Run 或交付", STATUS, ("Run does not exist", "Delivery does not exist")),
    # ---- Damaged local evidence
    ("本機的工作副本、快照或任務紀錄被改動或不完整", AUDIT, (
        "Malformed task receipt", "Expected a trusted receipt digest", "Task receipt changed",
        "Task receipt belongs to another task", "Mismatched task receipt", "Mismatched participant bindings",
        "Participant bindings changed", "A prepared Pair is required", "Malformed participant reference",
        "Worker snapshot control directory must match the Run Manager root", "Expected explicit worker control storage",
        "Worker control storage mismatch", "Unexpected participant role",
        "Worker control directory does not match this Run Manager", "Snapshot contains extra empty directories",
        "Snapshot bytes differ from base manifest", "Snapshot modes differ from receipt", "Invalid snapshot run ID",
        "Invalid snapshot binding run ID", "Snapshot binding or manifest mismatch", "Snapshot workspace identity changed",
        "Noncanonical snapshot JSON", "Incomplete snapshot inventory", "Snapshot changed during publication",
        "Duplicate JSON key", "Non-finite JSON", "Invalid team snapshot path or mode",
        "Unsorted overlay sources", "Team snapshot budget exceeded", "Team snapshot requires a common scope of existing files",
        "Incomplete overlay metadata", "Invalid team delivery files or modes", "Empty or out-of-scope team delivery",
        "Team delivery change list mismatch", "Team delivery change details mismatch", "Team delivery budget exceeded",
        "Expected pinned overlay deliveries", "Expected a list of overlay sources", "Invalid or duplicate overlay source",
        "Empty or partially overlapping overlay scope", "Overlay snapshot changed during preparation",
        "Different overlay source or invalid workspace", "Overlapping or inconsistent overlay scope",
        "Overlay file does not match pinned content", "Unpinned team snapshot change",
        "Overlay file changed during preparation", "Malformed overlay delivery")),
)
_CHANGED = "專案檔案、HEAD 或 index"
_CHINESE = re.compile("[\u4e00-\u9fff]")


def _pattern(wording):
    return re.compile("(.+?)".join(map(re.escape, wording.split("{}"))) + r"\.?", re.S)


_EXACT = {wording: row[:2] for row in _TABLE for wording in row[2] if "{}" not in wording}
_QUOTED = [(_pattern(wording), row[:2]) for row in _TABLE for wording in row[2] if "{}" in wording]


def lookup(message):
    """Return (explanation, next step), or None for wording this table does not know."""
    if message in _EXACT:
        return _EXACT[message]
    for pattern, (text, step) in _QUOTED:
        match = pattern.fullmatch(message)
        if match:
            quoted = [explain(value) if " " in value else value for value in match.groups()]

            def fill(line):
                return re.sub(r"\{(\d)\}", lambda m: quoted[int(m[1])], line)
            return fill(text), fill(step)
    return None


def explain(message):
    """One Chinese sentence without a trailing full stop. Text that is already Chinese is kept."""
    message = str(message).strip()
    if _CHINESE.search(message):
        return message.rstrip("。")
    found = lookup(message)
    if found:
        return found[0]
    parts = [part for part in re.split("；|; ", message) if part]
    if len(parts) > 1:
        return "；".join(dict.fromkeys(map(explain, parts)))
    return f"帳本、封存檔或工作副本的核對沒有通過，已經停止（檢查項目 {message}）"


def reason_of(exc):
    """Operating system and encoding errors carry the file name, which matters more than their wording."""
    name = getattr(exc, "filename", None)
    if isinstance(exc, FileNotFoundError):
        return f"找不到檔案 {name}"
    if isinstance(exc, PermissionError):
        return f"沒有權限讀寫 {name}，或檔案正被其他程式使用"
    if isinstance(exc, OSError):
        return f"讀寫檔案失敗{f' {name}' if name else ''}（{exc.strerror or exc}）"
    if isinstance(exc, UnicodeError):
        return "輸入檔不是 UTF-8 文字"
    if isinstance(exc, sqlite3.Error):
        from .ledger_reader import UNFINISHED

        if getattr(exc, "sqlite_errorcode", None) in UNFINISHED:
            return "上一個程序寫帳本寫到一半就結束了，這裡沒有寫入狀態資料夾的權限，不能復原。請允許寫入後再執行一次"
        return f"帳本暫時無法讀寫（{exc}）"
    return str(exc)


def _step(message, action):
    if str(message).startswith("獨立驗收沒有通過"):
        return "查看測試輸出，修正後用新的任務代號重新出卡"
    parts = [part for part in re.split("；|; ", str(message).strip()) if part]
    found = next(filter(None, map(lookup, [str(message).strip(), *parts])), None)
    if found:
        return found[1]
    if _CHINESE.search(str(message)):
        # Chinese messages already say what to do unless they only state the fact.
        return "" if re.search("請|mah ", str(message)) else (PREPARE if action == "prepare" else STATUS)
    return PREPARE if action == "prepare" else AUDIT


def phase(manager, storage, task_id):
    """The recorded writeback phase, or None before any adoption was recorded."""
    from . import joint_service, safe_apply
    from .ledger_reader import connect_read_only

    run_id = joint_service._load(storage, task_id).get("integration_run_id")
    if run_id:
        with closing(connect_read_only(manager.database)) as db:
            result = safe_apply._status(db, run_id)
        return result and result["phase"]


def project_state(manager, storage, task_id, action):
    """Say what mah did to the project, from the ledger rather than from which command failed."""
    if action not in ("apply", "recover"):
        return "專案沒有被改動"
    try:
        current = phase(manager, storage, task_id)
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        return "無法確認專案檔案是否已經改變，請先用 git status 檢查"
    if current in ("applying", "recovery_required"):
        return "寫回已經開始但沒有完成，可能已經改到一部分專案檔案"
    if current == "applied":
        return "這份成果先前已經寫回專案"
    if current == "settled":
        return "這次寫回已由作者決定結束，專案檔案沒有再變動"
    return "專案檔案已經復原" if current == "rolled_back" else "專案沒有被改動"


def changed_files(manager, storage, task_id):
    """Task files that no longer match the approved baseline, or None when that cannot be read."""
    from . import delegate_workspace as dw, joint_service

    try:
        state = joint_service._load(storage, task_id)
        binding = joint_service._snapshot(joint_service._scope(manager, state["card_id"]))
        base = dw._load(binding, allow_missing=True)[2]["files"]
        found = []
        for path, entry in sorted(base.items()):
            try:
                raw = dw._read(binding.repo, path)
                same = raw is not None and dw._entry(raw) == entry
            except (OSError, ValueError):
                same = False
            if not same:
                found.append(path)
        return found
    except (OSError, ValueError, KeyError, TypeError, IndexError):
        return None


def describe_change(files):
    if files:
        return f"專案檔案 {'、'.join(files)} 在出卡後有變動"
    return "專案的 HEAD 或 index 在出卡後有變動，任務檔案的內容沒有變" if files == [] else _CHANGED + " 在出卡後有變動"


def error_text(message, *, action, task_id, manager=None, storage=None):
    """The whole message for one failed command."""
    reason, step = explain(message), _step(message, action)
    state = "專案沒有被改動" if manager is None else project_state(manager, storage, task_id, action)
    if _CHANGED in reason and manager is not None and action != "prepare" and "寫回已經開始" not in state:
        files = changed_files(manager, storage, task_id)
        if files is not None:
            reason = describe_change(files) + ("，無法採納" if action == "apply" else "")
        state = state.replace("專案沒有被改動", "專案沒有被 mah 改動，現有的編輯都還在")
        step = ("作者可以拒絕這份成果，執行 mah joint reject。也可以還原專案檔案後再執行 mah joint status --task-id {task}"
                if action in ("apply", "report", "accept") else
                "還原專案檔案後再執行 mah joint status --task-id {task}，或用新的任務代號重新出卡")
    if "可能已經改到" in state:
        step = "執行 mah joint recover --task-id {task} 接續或復原，不要再送一次決定"
    if task_id is None:
        step = step.replace(" --task-id {task}", "")
    step = step.replace("{task}", str(task_id))
    if "專案沒有改變" in reason and state == "專案沒有被改動":
        state = "已有的紀錄都保留著"
    first, _, command = reason.rpartition("。")
    if command.startswith("mah "):
        # The message already ends with the exact command to run. Keep it last so it can be pasted.
        return f"{first}，{state}。{command}"
    # Never let punctuation touch a command's last argument.
    step = re.sub(r"(--[a-z-]+(?: [\w<>-]+)?)(?=[，。])", r"\1 ", step)
    end = "" if re.search(r"(?:mah [\w -]+|[\w>-])$", step, re.A) else "。"
    return f"{reason}。{state}。" + (f"下一步　{step}{end}" if step else "")


_ARGUMENTS = (
    (r"the following arguments are required: (.+)", "缺少必要參數 {}"),
    (r"unrecognized arguments: (.+)", "無法辨識的參數 {}"),
    (r"argument ([^:]+): expected (?:one argument|at least one argument|\d+ arguments?)", "參數 {} 後面要填值"),
    (r"argument ([^:]+): invalid choice: (.+?) \(choose from (.+)\)", "參數 {} 不接受 {}，可以填 {}"),
    (r"argument ([^:]+): invalid int value: (.+)", "參數 {} 必須是整數，收到 {}"),
    (r"argument ([^:]+): invalid \S+ value: (.+)", "參數 {} 的值 {} 格式不對"),
    (r"argument ([^:]+): not allowed with argument (.+)", "參數 {} 不能和 {} 一起使用"),
    (r"ambiguous option: (\S+) could match (.+)", "參數 {} 不夠明確，可能是 {}"),
)


def argument_text(message):
    for pattern, text in _ARGUMENTS:
        match = re.fullmatch(pattern, message, re.S)
        if match:
            return text.format(*match.groups())
    return explain(message)
