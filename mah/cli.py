"""zMAHarness command line."""
import argparse
from contextlib import redirect_stdout
from datetime import datetime
from functools import partial
from hashlib import sha256
import json
import os
from pathlib import Path
import re
import shlex
import secrets
import sqlite3
import sys
from uuid import uuid4

from .adapters.registry import WRITE_PROFILES, create_adapter, dispatchable_names, has_factory, policy_for
from .config import DEFAULTS, _local_path, adapter_enabled, load_config
from .context_bundle import bundle_manifest, check_bundle, prepare_bundle, prepare_worktree
from .delegate_card import delegate_card_text, delegate_card_view
from .delegate_prepare import check_t5_cooldown, check_write_version, claude_write_adapter
from .ledger import (BRAND_NAME, DELEGATE_TEMPLATE, DESKTOP_APPROVAL_EVIDENCE, DISPATCH_SCOPE_FIELDS,
                     EFFORT_LEVELS, IDENTIFIER,
                     READ_ONLY_TEMPLATES, RUN_ID, SHA256, SNAPSHOT_HEAD_FIELD, SUGGESTION_CARD_TITLE, TARGET_ID,
                     GrantLedger, LedgerError, TEMPLATE_TIMEOUTS, TEMPLATES, timestamp, utc_now, valid_id,
                     relay_note, validate_trigger_evidence, without_approval)
from .preflight import require_unsandboxed_dispatch
from .proposal import MAX_PROMPT_BYTES
from .run_manager import RECOVERABLE_STATES, RunManager, check_write_task
from .service import api
from .verifier import VerificationEvidence, Verifier

CARD_KEYS = {
    "card_id", "repo_root", "task_key", "trigger_ids", "prepare_mode",
    "allowed_templates", "allowed_targets", "max_dispatches", "ttl_minutes",
}

_FOLDER_HELP = ("出卡時展開成 Git 已追蹤的檔案，含子資料夾，逐一寫在卡片上。"
                "不能分享的檔案會略過，列在輸出的 left_out")


def _team_commands(groups):
    team = groups.add_parser("team", help="團隊開發與輪次驗收").add_subparsers(dest="action", required=True)

    def action(name, help_text):
        exact = name in ("cleanup-containers", "decide", "integrate", "handoff", "apply", "reject", "recover", "settle")
        cmd = team.add_parser(name, help=help_text, description=help_text, allow_abbrev=not exact)
        cmd.add_argument("--task-id", required=True, help="團隊卡的任務代號")
        cmd.add_argument("--controller-id", required=True, help="目前的主控代號")
        cmd.add_argument("--lease", help="交接後推進任務時，提供 team takeover 的當前租約")
        return cmd

    listing = "唯讀列出本機帳本的團隊任務，含任務代號、專案、目前主控、階段和期限"
    team.add_parser("list", help=listing, description=listing)
    advice = "唯讀建議這份工作值不值得派工、該派誰。只看模型目錄、本機設定和已存的額度紀錄，不建卡、不核准、不派工"
    suggest = team.add_parser("suggest", help=advice, description=advice)
    suggest.add_argument("--controller", required=True, help="主控的模型或家族，例如 claude、gpt")
    suggest.add_argument("--parts", type=int, required=True, help="可獨立進行的份數，含主控自己那份")
    suggest.add_argument("--solo-minutes", type=int, required=True, help="主控單獨做完的預估分鐘數")
    suggest.add_argument("--parallel-minutes", type=int, required=True, help="分工同時進行的預估分鐘數")
    suggest.add_argument("--overhead-minutes", type=int, default=5, help="交接的預估分鐘數，預設 5")
    suggest.add_argument("--verify-minutes", type=int, default=5, help="驗收的預估分鐘數，預設 5")
    suggest.add_argument("--worker", help="作者指定的模型或家族，只考慮它，不會換成別的")
    suggest.add_argument("--effort", choices=EFFORT_LEVELS, help="指定思考程度，省略時依模型目錄")
    prepare = action("prepare", "建立團隊卡，分列共同唯讀、各自修改與另可唯讀的檔案，不核准也不派工")
    prepare.add_argument("--import-ref", action="append", help="作者核准的參考資料，不是指令。review_id:context_sha256，最多三份")
    prepare.add_argument("--repo", type=Path, required=True, help="目標 Git 專案根目錄")
    prepare.add_argument("--task-file", type=Path, required=True, help="UTF-8 任務原文，所有輪次共用")
    prepare.add_argument("--plan-file", type=Path, required=True, help="整合驗收計畫 JSON 陣列，每項含 test_id、argv，可附 cwd_relative。"
                              "unittest 和 pytest 會先列出實際執行的檔案，有主控或 Worker 可改的就不出卡")
    prepare.add_argument("--controller-file", action="append", required=True, help="主控負責修改的既有檔案，可重複")
    prepare.add_argument("--shared-file", action="append", default=[], help="共用唯讀檔案，可重複")
    prepare.add_argument("--shared-dir", action="append", default=[], help="共用唯讀資料夾，可重複。" + _FOLDER_HELP)
    prepare.add_argument("--acceptance-only-file", action="append", default=[],
                         help="只供主控與整合驗收讀取的既有檔案，Worker 看不到，不得兼作自測，可重複。可見檔案連續三行相同會提示行號。"
                              "可以提到可見檔案和規格用詞，獨有的內容不能寫進任務、指示、發言或匯入資料")
    prepare.add_argument("--acceptance-only-dir", action="append", default=[],
                         help="只供主控與整合驗收讀取的資料夾，可重複，和 --shared-dir 重疊的檔案算這一邊。" + _FOLDER_HELP)
    prepare.add_argument("--workers-file", type=Path, required=True,
                         help="兩筆 Worker JSON，participant 固定填 worker-1 與 worker-2（不可自訂），另含 write_scope，可指定 depends、max_rounds、"
                              "adapter、model、effort、timeout_seconds。dev_tests 每項可用 start_round 指定起始輪次。預設為離線替身，"
                              "claude-print 自己讀寫檔案，codex-exec 是提案式，修改由 mah 套用。每輪完整提示上限 256 KiB，超限不啟動")
    prepare.add_argument("--ttl-minutes", type=int, default=120, help="授權有效分鐘數，預設 120")
    action("status", "唯讀查看團隊卡、輪次、CLI 回報模型、自測建議與整合前的自述提醒")
    dispatch = action("dispatch", "派指定輪次，重跑時沿用原卡。回傳巢狀過深仍記錄失敗與用量。錯誤訊息先替換匯入引用再截短。"
                      "執行中已交接時，Worker 結束後只回報結果和用量，不收件，結束碼 31")
    dispatch.add_argument("--worker", required=True, choices=("worker-1", "worker-2"), help="本輪負責人")
    dispatch.add_argument("--round", type=int, required=True, help="這位 Worker 的輪次，從 1 開始")
    instructions = dispatch.add_mutually_exclusive_group()
    instructions.add_argument("--instructions", default="", help="本輪補充指示，重跑時須相同")
    instructions.add_argument("--instructions-file", type=Path, help="UTF-8 多行指示，重跑時須相同")
    dispatch.add_argument("--edits-file", type=Path, help="離線替身的修改 JSON，未改檔用 {}")
    dispatch.add_argument("--posts-file", type=Path, help="離線替身的 posts 欄位原文")
    retry = action("cleanup-containers", "只重試移除這一輪已登記的自測容器")
    retry.add_argument("--run-id", required=True, help="待清容器的 Worker Run 代號")
    accept = action("accept-worker", "收件並核對範圍與封存，列出自測秒數，自述與輸出會遮蔽分行敏感值，僅失敗時整理摘要，顯示 CLI 回報模型與差異提醒。任務忙碌時最多等 30 秒")
    accept.add_argument("--run-id", required=True, help="dispatch 回傳的 Run 代號")
    accept.add_argument("--close-reason", help="已查看不合格留言，記錄結案理由，不代為發布")
    post = action("post", "發布主控訊息或技術裁決")
    post.add_argument("--request-id", required=True, help="同一發言重跑時沿用的識別碼")
    post.add_argument("--body-file", type=Path, required=True,
                      help="必填 kind、summary。requirement、constraint 另填 detail、approval_ref，"
                           "contract 另填 detail，message、ambiguity、ruling 另填 parent，ruling 再填 reason")
    decide = action("decide", "記錄作者對需求歧義的決定")
    decide.add_argument("--decision-ref", required=True, help="作者對這則歧義的決定代號")
    decide.add_argument("--body-file", type=Path, required=True, help="必填 kind=user_decision、summary、parent，approval_ref 可省略")
    integrate = action("integrate", "封存三方候選、預跑驗收計畫並離線整合")
    handoff = action("handoff", "將原團隊卡和進度交給下一位主控，並給一行可照貼的接手指令")
    handoff.add_argument("--to", required=True)
    handoff.add_argument("--operation-id", required=True)
    action("takeover", "核對交接紀錄，取得當前租約和下一步")
    for cmd in (integrate, handoff):
        cmd.add_argument("--confirm-controller-sha256", help="檢閱主控檔案差異後，提供 takeover 的確認雜湊")
    action("accept", "按原計畫獨立驗收整合候選，過期後重驗同一份候選")
    report = action("report", "顯示團隊報告（時間附出報告電腦的 UTC 時差）、增刪行數、匯入引用提醒、每輪模型回報與自述、雜湊及修補檔路徑")
    report.add_argument("--self-tests-file", type=Path,
                        help="選填開發自測 JSON，按 controller、worker-1、worker-2 列出 [{test_id, status}]")
    for name, label in (("apply", "作者明確「採納並套用」後寫回"), ("reject", "記錄作者拒絕，不寫回")):
        decision = action(name, label)
        decision.add_argument("--report-sha256", required=(name == "apply"),
                              help="作者看過的最新完整報告 SHA-256" +
                              ("，必填" if name == "apply" else "，目前驗收沒有適用報告時省略"))
        decision.add_argument("--decision-ref", required=True, help="本次作者決定的唯一代號，例如 final:reply-1")
        decision.add_argument("--reason", required=True, help="記錄作者給的決定理由")
    action("recover", "接續已採納但尚未開始的寫回，或撤回中斷的部分寫入")
    _settle_options(action("settle", _SETTLE_HELP))


_SETTLE_HELP = "撤回遇到後來改過的檔案時，作者決定用專案現在的樣子結束這次寫回。只記錄，不改任何檔案"


def _settle_options(command):
    command.add_argument("--state-sha256", required=True, help="作者看過的狀態，照 decision_steps 填")
    command.add_argument("--decision-ref", required=True, help="這次作者決定的唯一代號，final: 開頭")
    command.add_argument("--reason", required=True, help="作者的回覆")


class _CommandParser(argparse.ArgumentParser):
    def error(self, message):
        if re.match("mah (team|joint|relay)( |$)", self.prog):
            raise LedgerError(2, message)
        super().error(message)


def parser():
    from .external_cli import add_import_parser
    from .isolation import add_commands as add_isolation_commands

    root = _CommandParser(prog="mah", description=f"{BRAND_NAME} 派工與授權")
    root.add_argument("--config", type=Path, help="本機 TOML 設定檔")
    groups = root.add_subparsers(dest="group", required=True)
    add_import_parser(groups)
    _team_commands(groups)
    from .relay import add_commands as add_relay_commands
    add_relay_commands(groups)
    add_isolation_commands(groups)
    bundle = groups.add_parser("bundle").add_subparsers(dest="action", required=True)
    bundle_create = bundle.add_parser("create")
    bundle_create.add_argument("--repo", type=Path, required=True)
    bundle_create.add_argument("--file", action="append", required=True)
    bundle_create.add_argument("--task-file", type=Path, required=True)
    bundle_create.add_argument("--output-dir", type=Path, required=True)
    bundle_check = bundle.add_parser("check")
    bundle_check.add_argument("--repo", type=Path, required=True)
    bundle_check.add_argument("--task-file", type=Path, required=True)
    worktree = groups.add_parser("worktree").add_subparsers(dest="action", required=True)
    worktree_create = worktree.add_parser("create", help="建立包含目前未提交內容的分離審查快照")
    worktree_create.add_argument("--repo", type=Path, required=True)
    worktree_create.add_argument("--run-id", required=True)
    joint = groups.add_parser("joint", help="主控與 Worker 共同開發（最後由作者一次採納並套用）").add_subparsers(
        dest="action", required=True)
    joint_prepare = joint.add_parser("prepare", help="建立雙方工作副本與共同開發卡（不核准、不派工）")
    joint_prepare.add_argument("--import-ref", action="append", help="作者核准的參考資料，不是指令。review_id:context_sha256，最多三份")
    joint_prepare.add_argument("--repo", type=Path, required=True, help="目標 Git 專案根目錄")
    joint_prepare.add_argument("--task-id", required=True, help="共同開發任務的唯一代號")
    joint_prepare.add_argument("--task-file", type=Path, required=True, help="UTF-8 任務原文檔案")
    joint_prepare.add_argument("--controller-file", action="append", required=True, help="主控負責修改的檔案，可重複")
    joint_prepare.add_argument("--worker-file", action="append", required=True, help="Worker 負責修改的檔案，可重複")
    joint_prepare.add_argument("--shared-file", action="append", default=[], help="雙方共用的唯讀檔案，可重複")
    joint_prepare.add_argument("--shared-dir", action="append", default=[], help="雙方共用的唯讀資料夾，可重複。" + _FOLDER_HELP)
    joint_prepare.add_argument("--plan-file", type=Path, required=True,
                               help="整合後獨立驗收的測試 JSON：[{test_id, argv, cwd_relative?}]。"
                                    "unittest 和 pytest 會先列出實際執行的檔案，有主控或 Worker 可改的就不出卡")
    joint_prepare.add_argument("--ttl-minutes", type=int, default=120, help="授權有效分鐘數，預設 120")
    joint_prepare.add_argument("--worker-adapter", choices=("fake", *WRITE_PROFILES), default="fake",
                               help="預設為離線替身。真實 Worker 須明確指定轉接器、模型及思考程度。claude-print 自己讀寫檔案。"
                                    "codex-exec 是提案式，只收到檔案內容，修改由 mah 套用，含引用與固定說明的完整提示上限 "
                                    f"{MAX_PROMPT_BYTES // 1024} KiB")
    joint_prepare.add_argument("--worker-model", help="真實 Worker 的模型 ID")
    joint_prepare.add_argument("--worker-effort", help="真實 Worker 的思考程度")
    joint_prepare.add_argument("--worker-timeout", type=int, metavar="SECONDS",
                               help=f"Worker 逾時秒數（1～{TEMPLATE_TIMEOUTS[DELEGATE_TEMPLATE]}，"
                                    "真實 Worker 預設 180，離線替身預設 60）")
    for action, text in (("status", "目前狀態與下一步，結案後只列結果及稽核指令"), ("accept-worker", "主控驗收 Worker 的部分，收件自述與新封存結果會遮蔽敏感值"),
                         ("integrate", "封存並由 mah 在本機整合一次，過安全閘門。原卡已列明整合時不必再核准"),
                         ("accept", "依核准時凍結的計畫做獨立驗收，過期後可重驗。沒過時結束碼 30"), ("recover", "寫回中斷時復原")):
        detail = text + ("，含 CLI 回報模型" if action in ("status", "accept-worker") else "")
        command = joint.add_parser(action, help=text, description=detail)
        command.add_argument("--task-id", required=True, help="出卡時的共同開發任務代號")
    joint_dispatch = joint.add_parser("dispatch", help="依已核准的共同開發卡派 Worker 一次")
    joint_dispatch.add_argument("--task-id", required=True, help="出卡時的共同開發任務代號")
    joint_dispatch.add_argument("--task-file", type=Path, required=True, help="與出卡時位元組相同的任務原文檔案")
    joint_dispatch.add_argument("--worker-adapter", choices=("fake", *WRITE_PROFILES), default="fake",
                                help="必須與核准卡相同，預設為離線替身")
    joint_dispatch.add_argument("--edits-file", type=Path,
                                help="離線替身 Worker 的修改內容 JSON：{相對路徑: 文字}")
    joint_report = joint.add_parser("report", description="顯示驗收時間與 UTC 時差、匯入引用提醒及 CLI 回報模型", help="產生交給作者決定的報告")
    joint_report.add_argument("--task-id", required=True, help="出卡時的共同開發任務代號")
    joint_report.add_argument("--summary-file", type=Path, help="選填，報告摘要 JSON。objections 每則要標明 status，未解決的會阻擋採納")
    for action, text in (("apply", "作者明確「採納並套用」後寫回"), ("reject", "作者拒絕，不寫回")):
        decide = joint.add_parser(action, help=text, allow_abbrev=False)
        decide.add_argument("--task-id", required=True, help="出卡時的共同開發任務代號")
        decide.add_argument("--decision-ref", required=True, help="指向這次作者決定的識別碼，例如 final:20261220-1")
        decide.add_argument("--reason", required=True, help="記錄作者給的決定理由")
        decide.add_argument("--report-sha256", required=(action == "apply"),
                            help="作者看過的最新報告完整 SHA-256" +
                            ("（必填）" if action == "apply" else "（目前驗收有報告時必填）"))
    joint_settle = joint.add_parser("settle", help=_SETTLE_HELP, description=_SETTLE_HELP, allow_abbrev=False)
    joint_settle.add_argument("--task-id", required=True, help="出卡時的共同開發任務代號")
    _settle_options(joint_settle)
    from .joint_handoff import add_commands
    add_commands(joint)
    for name, sub in joint.choices.items():
        if name != "list":
            for option in sub._actions:
                if "--controller" in option.option_strings and "--controller-id" not in option.option_strings:
                    option.option_strings.append("--controller-id")
                    sub._option_string_actions["--controller-id"] = option
    for name in ("handoff", "integrate", "recover"):
        joint.choices[name].allow_abbrev = False
    handoff_help = {"task_id": "出卡時的共同開發任務代號", "to": "接手主控的公開代稱",
                    "operation_id": "本次交接的唯一代號，中斷重送時沿用"}
    for name in ("handoff", "takeover"):
        for option in joint.choices[name]._actions:
            if not option.help and option.dest in handoff_help:
                option.help = handoff_help[option.dest]
    delegate = groups.add_parser("delegate", help="準備委派實作").add_subparsers(dest="action", required=True)
    prepare = delegate.add_parser("prepare", help="建立純目錄快照及派工卡輸入檔")
    prepare.add_argument("--repo", type=Path, required=True)
    prepare.add_argument("--task-file", type=Path, required=True)
    prepare.add_argument("--scope-file", type=Path, required=True, help="具名檔案、上限、模組及驗收計畫 JSON")
    prepare.add_argument("--output", type=Path, required=True, help="新的派工卡輸入檔")
    prepare.add_argument("--model", required=True)
    prepare.add_argument("--effort", required=True)
    prepare.add_argument("--task-key", required=True)
    prepare.add_argument("--trigger", choices=("T4", "T5"), default="T5")
    prepare.add_argument("--controller", choices=("gpt", "codex", "claude", "gemini", "other"))
    prepare.add_argument("--run-id")
    prepare.add_argument("--timeout", type=int, default=TEMPLATE_TIMEOUTS[DELEGATE_TEMPLATE])
    prepare.add_argument("--ttl-minutes", type=int)
    where_cmd = groups.add_parser("where", help="顯示目前載入的程式副本、Python 與設定檔位置（離線唯讀）")
    where_cmd.add_argument("--config", type=Path, default=argparse.SUPPRESS, help="本機 TOML 設定檔")
    check = groups.add_parser("preflight", description="逐項列出檢查結果。未檢查或無法確認的額度不代表可用，不呼叫模型。", help="出卡前的唯讀可行性檢查")
    check.add_argument("--repo", type=Path, required=True)
    check.add_argument("--adapter", choices=dispatchable_names(), default=DEFAULTS["defaults"]["review"]["adapter"])
    check.add_argument("--model", help="選填；指定時一併檢查 Adapter 是否接受這個模型 ID")
    card = groups.add_parser("card").add_subparsers(dest="action", required=True)
    create = card.add_parser("create")
    create.add_argument("--file", required=True, type=Path)
    create.add_argument("--override-suggestion-limit", action="store_true")
    show = card.add_parser("show")
    show.add_argument("card_id")
    show.add_argument("--json", action="store_true", help="供主控讀取帳本中的卡片與核准雜湊")
    card.add_parser("reject").add_argument("card_id")
    grant = groups.add_parser("grant").add_subparsers(dest="action", required=True)
    approve = grant.add_parser("approve", allow_abbrev=False, description="核准後列出代號、雜湊、期限與下一步。全文請用 card show。")
    approve.add_argument("card_id")
    approve.add_argument("--sha", required=True)
    approve.add_argument("--via", required=True, choices=("manual_cli", "codex_prompt"))
    window = grant.add_parser("approve-window", allow_abbrev=False, help="以本機 Windows 視窗核准單次合成派工")
    window.add_argument("card_id")
    window.add_argument("--sha", required=True)
    for action in ("show", "close"):
        grant.add_parser(action).add_argument("grant_id")
    grant.add_parser("list")
    dispatch = groups.add_parser("dispatch")
    dispatch.add_argument("--grant", required=True)
    dispatch.add_argument("--run-id")
    dispatch.add_argument("--template", choices=sorted(TEMPLATES), required=True)
    dispatch.add_argument("--adapter", choices=dispatchable_names(), required=True)
    dispatch.add_argument("--model", required=True)
    dispatch.add_argument("--effort", required=True)
    dispatch.add_argument("--task-file", required=True, type=Path)
    dispatch.add_argument("--workspace", required=True, type=Path)
    dispatch.add_argument("--timeout", type=int)
    dispatch.add_argument("--requirements-file", type=Path)
    dispatch.add_argument("--bundle-smoke", action="store_true", help=argparse.SUPPRESS)
    status = groups.add_parser("status", description="查看派工狀態與 Claude 實作模型回報")
    selector = status.add_mutually_exclusive_group(required=True)
    selector.add_argument("run_id", nargs="?")
    selector.add_argument("--active", action="store_true")
    collect = groups.add_parser("collect", description="收件並顯示 Claude 實作模型回報，名稱不同只提醒")
    collect.add_argument("run_id")
    collect.add_argument("--replay-output", action="store_true", help="僅用原始 agy 收據重收集結構化輸出衝突")
    verify = groups.add_parser("verify")
    verify.add_argument("run_id")
    verify.add_argument("--evidence-file", type=Path, help="主控獨立驗收證據（分析或實作交付）")
    for action in ("accept", "reject", "reject-result"):
        adoption = groups.add_parser(action, allow_abbrev=False)
        adoption.add_argument("run_id")
        adoption.add_argument("--reason")
        adoption.add_argument("--decision-file", type=Path)
        if action == "accept":
            adoption.add_argument("--adopted", type=int)
            adoption.add_argument("--total", type=int)
    resolve = groups.add_parser("resolve")
    resolve.add_argument("run_id")
    actions = resolve.add_mutually_exclusive_group()
    for action in ("mark_failed", "abandon", "attach", "redispatch"):
        actions.add_argument("--" + action.replace("_", "-"), dest="resolution",
                             action="store_const", const=action)
    resolve.add_argument("--reason", help="--mark-failed 的原因；標記實作交付或 COLLECTING Run 時必填")
    delivery = groups.add_parser('delivery', help='交付查詢、檢查、匯出與覆寫').add_subparsers(dest='action', required=True)
    for action in ('show', 'check', 'export', 'override'):
        command = delivery.add_parser(action, allow_abbrev=action != 'override')
        command.add_argument('delivery_id')
        if action == 'export':
            command.add_argument('--output', type=Path, required=True)
        if action == 'override':
            command.add_argument('--decision-file', type=Path, required=True)
    cleanup = groups.add_parser("cleanup", allow_abbrev=False,
                                description="預覽主控副本的變動路徑（最多 20 筆）及保留原因。副本變動仍可清理。", help="列出（預設）或刪除過期的 Run 目錄與 Disposable Worktree")
    cleanup.add_argument("--older-than-days", type=int,
                         help="至少為 1 的正整數；預設為設定檔的 privacy.retain_run_dirs_days（設定檔填 0 才代表停用清理）")
    cleanup.add_argument("--apply", action="store_true", help="實際刪除；未指定時只列出，不寫入任何東西")
    cleanup.add_argument("--discard-relay", action="append", default=[], metavar="SHA256",
                         help="看過 unwritten 列出的內容並確定不要了，才照 discard_command 填。可重複")
    audit = groups.add_parser("audit", help="唯讀查詢派工時間軸與證據完整性", description="核對派工證據、整合 Run 的驗收與決定、寫回後的來源與 Claude 實作模型回報，查看已遮蔽的提案筆數與副本位置")
    audit.add_argument("run_id")
    audit.add_argument("--json", action="store_true", help="輸出結構化稽核資料")
    models = groups.add_parser("models", help="列出模型目錄與帳號偵測結果（唯讀）")
    models.add_argument("--refresh", action="store_true", help="略過偵測快取重新查詢")
    models.add_argument("--all", dest="include_all", action="store_true", help="列出所有未分級模型 ID")
    models.add_argument("--config", type=Path, default=argparse.SUPPRESS, help="本機 TOML 設定檔")
    route_cmd = groups.add_parser("route", help="出卡前可行性檢查、偵測、額度查詢與選模（唯讀）")
    route_cmd.add_argument("--repo", type=Path, required=True)
    route_cmd.add_argument("--task", choices=("review", "second_opinion", "research", "delegate_implement"),
                           required=True)
    route_cmd.add_argument("--level", choices=("light", "standard", "deep"), required=True)
    route_cmd.add_argument("--mode", choices=("bundle", "worktree"), required=True)
    route_cmd.add_argument("--controller", choices=("gpt", "codex", "claude", "gemini", "other"), required=True)
    route_cmd.add_argument("--override", help="使用者手打指定的模型 ID、key、別名或 effort")
    route_cmd.add_argument("--effort", help="手打覆寫時指定的思考程度")
    route_cmd.add_argument("--card-effort", help="卡片原本的思考程度（alias_effort=card 時沿用）")
    route_cmd.add_argument("--adapter", help="手打覆寫未知模型 ID 時指定的 Adapter")
    route_cmd.add_argument("--refresh", action="store_true", help="略過偵測與額度快取重新查詢")
    route_cmd.add_argument("--verbose", action="store_true", help="附加完整偵測、額度與略過理由")
    route_cmd.add_argument("--config", type=Path, default=argparse.SUPPRESS, help="本機 TOML 設定檔")
    return root


# Every option that names a file for mah to read.
_INPUT_FILES = ("task_file", "plan_file", "workers_file", "instructions_file", "edits_file", "posts_file", "body_file",
                "self_tests_file", "summary_file", "scope_file", "requirements_file", "evidence_file", "decision_file", "file")


def _input_error(exc, args):
    """Say which option named the unreadable file, with the path as it was given. Other failures stay as they are."""
    causes = []
    while exc is not None and len(causes) < 5:
        causes.append(exc)
        exc = exc.__cause__
    name = next((cause.filename for cause in causes if isinstance(cause, OSError) and cause.filename), None)
    if not isinstance(name, (str, os.PathLike)):
        return causes[0]
    for option in _INPUT_FILES:
        path = getattr(args, option, None)
        if isinstance(path, Path) and os.path.normcase(os.path.abspath(path)) == os.path.normcase(os.path.abspath(name)):
            flag, problem = "--" + option.replace("_", "-"), next(c for c in causes if isinstance(c, OSError))
            if path.is_dir():
                return LedgerError(2, f"{flag} 要指定檔案，{path} 是資料夾")
            if isinstance(problem, (FileNotFoundError, NotADirectoryError)):
                return LedgerError(2, f"找不到 {flag} 指定的檔案 {path}")
            if isinstance(problem, PermissionError):
                return LedgerError(2, f"沒有權限讀取 {flag} 指定的檔案 {path}，或檔案正被其他程式使用")
            return LedgerError(2, f"讀不到 {flag} 指定的檔案 {path}")
    return causes[0]


def _utf8(raw, flag, path):
    try:
        return raw.decode("utf-8-sig")
    except UnicodeError as exc:
        raise LedgerError(2, f"{flag} 指定的檔案不是 UTF-8 文字 {path}") from exc


def unique_object(pairs):
    value = {}
    for key, item in pairs:
        if key in value:
            raise ValueError("派工卡 JSON 不能包含重複欄位")
        value[key] = item
    return value


def read_card(path, config):
    try:
        card = json.loads(path.read_text(encoding="utf-8-sig"), object_pairs_hook=unique_object)
    except (UnicodeError, json.JSONDecodeError) as exc:
        raise ValueError("派工卡必須是有效的 UTF-8 JSON") from exc
    optional = DISPATCH_SCOPE_FIELDS | {SNAPSHOT_HEAD_FIELD, "delivery_scope", "trigger_evidence", "controller"}
    if type(card) is not dict or card.keys() - (CARD_KEYS | optional):
        raise ValueError("派工卡必須是符合規格的 JSON 物件")
    card.setdefault("ttl_minutes", config.ledger_limits.ttl_minutes)
    if missing := CARD_KEYS - card.keys():
        raise ValueError("派工卡缺少必要欄位：" + ", ".join(sorted(missing)))
    if "timeout_seconds" not in card and {"workspace_path", "task_sha256"} <= card.keys():
        templates = card["allowed_templates"]
        if not isinstance(templates, list) or not templates or any(
                not isinstance(template, str) or template not in TEMPLATE_TIMEOUTS for template in templates):
            raise ValueError("派工卡須指定有效模板才能套用預設逾時")
        card["timeout_seconds"] = min(TEMPLATE_TIMEOUTS[template] for template in templates)
    scope_keys = DISPATCH_SCOPE_FIELDS & card.keys()
    if scope_keys and (scope_keys != DISPATCH_SCOPE_FIELDS or any(card[key] is None for key in scope_keys)):
        raise ValueError("派工卡必須同時指定逾時、工作樹與任務 SHA-256")
    repo = card["repo_root"]
    if type(repo) is not str or not repo.strip() or any(ord(char) < 32 for char in repo):
        raise ValueError("repo_root 必須是單行路徑")
    if card["trigger_ids"] == ["T4"] and DELEGATE_TEMPLATE in card["allowed_templates"]:
        validate_trigger_evidence(card.get("trigger_evidence"))
    if "delivery_scope" in card:
        try:
            if "imports" in card["delivery_scope"].get("joint_task", {}):
                raise LedgerError(2, "引用匯入紀錄請用 mah team prepare 或 mah joint prepare")
            delegate_card_text(card)
        except LedgerError:
            raise
        except (KeyError, TypeError, ValueError, AttributeError, IndexError) as exc:
            raise LedgerError(2, "委派實作卡片的交付範圍欄位格式錯誤") from exc
    return card


def read_delegate_scope(path):
    from .delivery_artifact import _limits
    from .delivery_protocol.runner import parse_modules
    from .delivery_protocol.validator import absolute_path, decode_json, read_file, repo_path

    scope = decode_json(read_file(path, 65536, "委派範圍"))
    required = {"read_scope", "write_scope", "acceptance_plan"}
    optional = {"limits", "snapshot_limits", "modules", "module_roots"}
    if (not isinstance(scope, dict) or not required <= scope.keys() <= required | optional
            or any(type(scope[key]) is not list for key in required)
            or not scope["write_scope"]
            or any(not isinstance(name, str) for name in scope["read_scope"])
            or any(not isinstance(entry, dict) for entry in scope["write_scope"])):
        raise LedgerError(2, "委派範圍須包含唯讀檔案、具名寫入動作與驗收計畫")
    limits = _limits(scope.get("limits"))
    modules, roots = scope.get("modules", []), scope.get("module_roots", [])
    parsed = parse_modules(modules)
    if (not isinstance(roots, list) or not all(isinstance(root, str) and absolute_path(root) for root in roots)
            or len({m.identity[0] for m in parsed}) != len(parsed)):
        raise LedgerError(2, "檢查模組名稱必須唯一，部署根必須是本機絕對路徑")
    for test in scope["acceptance_plan"]:
        if (not isinstance(test, dict) or test.keys() != {"test_id", "argv", "cwd_relative", "environment_policy_sha256"}
                or not isinstance(test["test_id"], str) or not test["test_id"].strip()
                or not isinstance(test["argv"], list) or not test["argv"] or not test["argv"][0]
                or any(not isinstance(arg, str) or "\0" in arg for arg in test["argv"])
                or not isinstance(test["cwd_relative"], str)
                or not valid_id(SHA256, test["environment_policy_sha256"])):
            raise LedgerError(2, "驗收計畫須指定測試 ID、argv、相對工作目錄與環境政策 SHA-256")
        if test["cwd_relative"] != ".":
            repo_path(test["cwd_relative"])
    if len({test["test_id"] for test in scope["acceptance_plan"]}) != len(scope["acceptance_plan"]):
        raise LedgerError(2, "驗收計畫的測試 ID 必須唯一")
    return scope, limits, modules, roots


def delegate_trigger_fields(args, config):
    if args.trigger == "T5":
        check_t5_cooldown(config, now=utc_now())
        fields = dict(trigger_ids=["T5"], prepare_mode="explicit")
        if args.controller == "claude":
            fields["controller"] = args.controller
        return fields

    from .route import route

    if args.controller not in ("gpt", "codex"):
        raise LedgerError(2, "T4 委派實作須指定 --controller gpt 或 codex")
    now = utc_now()
    result = route(args.repo, task="delegate_implement", level="standard", mode="worktree",
                   controller=args.controller, config_path=config.path, now=now)
    eligibility = result["t4"]
    if not eligibility["eligible"]:
        raise LedgerError(2, "T4 委派實作未達條件：" + "；".join(eligibility["reasons"]))
    worker = result["recommended"]
    if (worker["adapter"], worker["model"], worker["effort"]) != ("claude-print", args.model, args.effort):
        raise LedgerError(2, f"T4 委派實作須使用路由推薦的目標：{worker['adapter']} / {worker['display']}")
    evidence = {key: eligibility[key] for key in ("controller_pool", "worker_pool", "threshold", "snapshot")}
    evidence["evaluated_at"] = timestamp(now)
    validate_trigger_evidence(evidence)
    return dict(trigger_ids=["T4"], prepare_mode="card", trigger_evidence=evidence)


def recheck_t4_card(card, config):
    from .catalog import load_catalog, local_catalog_path
    from .route import evaluate_t4

    evidence = card["trigger_evidence"]
    now = utc_now()
    catalog, _ = load_catalog(local_path=local_catalog_path(config))
    model = card["allowed_targets"][0]["model"]
    if not valid_id(TARGET_ID, model):
        raise LedgerError(2, "委派實作的 Worker 模型格式錯誤")
    # A card cannot redirect the cooldown check to a different pool.
    route = catalog.classify_adapter_id("claude-print", model)[3] if catalog is not None else None
    if evidence["worker_pool"] != (route.quota if route else "claude"):
        raise LedgerError(2, "Worker 額度池不符，請重新執行 mah delegate prepare")
    result = evaluate_t4(config, catalog, "codex", evidence["worker_pool"], now=now, worker_model=model)
    if datetime.fromisoformat(evidence["snapshot"]["resets_at"]) <= now:
        result["reasons"].append("卡片綁定的額度視窗已重設")
    if result["reasons"]:
        raise LedgerError(2, "請重新執行 mah delegate prepare：" + "；".join(result["reasons"]))


def warn_mixed_line_endings(snapshot, writes):
    for path, action in writes.items():
        if action == "create":
            continue
        try:
            data = (snapshot.control / "base" / path).read_bytes()
        except OSError:
            continue  # Advisory only. Snapshot validation handles integrity failures.
        crlf = data.count(b"\r\n")
        if crlf and data.count(b"\n") > crlf:
            print(f"警告：{path} 混用 CRLF 與 LF，整檔換行轉換會計入變更行數。"
                  "建議先統一換行，或調高 max_changed_lines。", file=sys.stderr)


def prepare_delegate(args, config):
    from dataclasses import asdict

    from .delegate_workspace import canonical, prepare_snapshot
    from .delivery_artifact import check_state_path
    from .delivery_service import snapshot_scope

    trigger_fields = delegate_trigger_fields(args, config)
    adapter = claude_write_adapter(config, args.model, args.effort)
    limits = config.ledger_limits
    run_id = args.run_id if args.run_id is not None else f"{adapter.prefix}-{uuid4().hex}"
    ttl = args.ttl_minutes if args.ttl_minutes is not None else limits.ttl_minutes
    if not valid_id(IDENTIFIER, args.task_key) or not valid_id(RUN_ID, run_id):
        raise LedgerError(2, "任務識別碼或 Run ID 格式錯誤")
    if not 1 <= ttl <= limits.ttl_minutes or not 1 <= args.timeout <= TEMPLATE_TIMEOUTS[DELEGATE_TEMPLATE]:
        raise LedgerError(2, "有效期間或派工逾時超出上限")
    task = args.task_file.read_bytes()
    check_write_task(task, adapter.max_task_bytes)
    scope, delivery_limits, modules, roots = read_delegate_scope(args.scope_file)
    worktrees, runs = config.values["paths"]["worktree_root"], config.database.parent / "runs"
    paths = [*scope["read_scope"], *(item.get("path") for item in scope["write_scope"])]
    check_state_path(config.database.parent, paths, run_id=run_id, modules=bool(modules))
    version = check_write_version(adapter, config, args.repo)
    with args.output.open("xb") as destination:
        try:
            snapshot = prepare_snapshot(args.repo, run_id, scope["read_scope"], scope["write_scope"],
                                        scope.get("snapshot_limits"), worktree_root=worktrees, runs_root=runs)
            policy = dict(kind="diff", core_version="directory-v1", limits=asdict(delivery_limits),
                          modules=modules, module_roots=roots)
            binding = snapshot_scope(snapshot, policy, scope["acceptance_plan"], profile="claude-write-v1",
                                     cli_version=version, limits=delivery_limits)
            card = dict(card_id=f"card-{uuid4().hex}", repo_root=str(snapshot.repo), task_key=args.task_key,
                        **trigger_fields, allowed_templates=[DELEGATE_TEMPLATE],
                        allowed_targets=[dict(adapter=adapter.id, model=args.model, effort_max=args.effort)],
                        max_dispatches=1, ttl_minutes=ttl, timeout_seconds=args.timeout,
                        workspace_path=str(snapshot.workspace), task_sha256=sha256(task).hexdigest(), delivery_scope=binding)
            card_text = delegate_card_text(card)
            destination.write(canonical(card))
            destination.flush()
        except BaseException:
            destination.close()
            args.output.unlink()
            raise
    warn_mixed_line_endings(snapshot, binding["write_scope"])
    print(card_text)


def _relay_card(content):
    """What to say about a card that mah recorded for a relay. Nobody was asked to approve it."""
    task = (content.get("delivery_scope") or {}).get("relay_task")
    return relay_note(task["task_id"]) if task else None


def show_card(card, database=None, config_path=None):
    content = json.loads(card["content_json"])
    local = _relay_card(content)
    if local:
        writes = "、".join(path for path in sorted(content["delivery_scope"]["write_scope"]))
        print(f"【接力的本機紀錄】{card['card_id']}\n{local}\n範圍：{content['repo_root']}\n變更的檔案：{writes}\n"
              f"SHA-256 {card['content_sha256']}")
        return
    if DELEGATE_TEMPLATE in content["allowed_templates"] and "delivery_scope" in content:
        if (content["trigger_ids"], content["prepare_mode"]) not in ((["T4"], "card"), (["T5"], "explicit")):
            raise LedgerError(2, "委派實作需要 T4 或 T5 派工與綁定範圍")
        view = delegate_card_view(content, database)
        print(view["card_text"])
        if "task_notice" in view:
            print(view["task_notice"])
        return
    targets = "；".join(f"{target['adapter']} / {target['model']} / {target['effort_max']}"
                       for target in content["allowed_targets"])
    print(f"{SUGGESTION_CARD_TITLE} {card['card_id']}　{card['status']}　觸發：{', '.join(content['trigger_ids'])}")
    print(f"範圍：{content['repo_root']}")
    print(f"模板：{', '.join(content['allowed_templates'])}　目標／等級上限：{targets}")
    print(f"上限：{content['max_dispatches']} 筆、併發 1、核准後有效 {content['ttl_minutes']} 分鐘")
    if "timeout_seconds" in content:
        print(f"逾時：{content['timeout_seconds']} 秒")
        print(f"工作樹：{content['workspace_path']}")
        print(f"任務 SHA-256 {content['task_sha256']}")
    if SNAPSHOT_HEAD_FIELD in content:
        print(f"快照 HEAD：{content[SNAPSHOT_HEAD_FIELD]}")
    print("驗收：由對應模板規定。額度：unknown。")
    print(f"預估影響：最多預留 {content['max_dispatches']} 筆派工。")
    print(f"SHA-256 {card['content_sha256']}")
    if card["status"] == "PROPOSED":
        print(_command_hint("核准：依已確認的作者決定執行 mah grant approve。", config_path))


def grant_view(row, config_path=None, database=None):
    if row is None:
        raise LedgerError(2, "找不到 Grant")
    grant = without_approval(dict(row))
    for key in ("allowed_templates", "allowed_targets"):
        grant[key] = json.loads(grant[key])
    scope = grant.pop("dispatch_scope_json")
    grant["dispatch_scope"] = json.loads(scope) if scope is not None else None
    if grant.get("approval_evidence") == DESKTOP_APPROVAL_EVIDENCE:
        grant["approval_evidence"] = "對話內核准"
    joint = ((grant["dispatch_scope"] or {}).get("delivery_scope") or {}).get("joint_task") or {}
    if joint.get("version") == 2 and joint.get("kind") == "team":
        from .cli_guidance import known_team_controller

        controller = known_team_controller(database, joint["task_id"])
        grant["dispatch_note"] = _command_hint(
            "這是團隊授權，used_dispatches 固定是 0。實際派工次數記在每一輪自己的授權，請用 "
            f"mah team status --task-id {joint['task_id']} --controller-id {controller} 查看 used 與 remaining", config_path)
    return grant


def output(value):
    print(json.dumps(value, ensure_ascii=False, sort_keys=True))


MANUAL_APPROVAL_REQUIRED = ("本機設定 approval.mode = \"manual_cli\"：只接受使用者在互動終端親手確認的 "
                            "--via manual_cli，不接受主控寫入的 codex_prompt")


def _require_terminal():
    if not sys.stdin.isatty() or not sys.stdout.isatty():
        raise LedgerError(10, "manual_cli 需要使用者直接操作互動終端")


def _confirm(prompt, action, identifier):
    confirmation = f"{action} {identifier} {secrets.token_hex(4).upper()}"
    try:
        answer = input(f"{prompt}後，請親自輸入 {confirmation}：")
    except (EOFError, KeyboardInterrupt):
        raise LedgerError(10, "使用者未確認核准") from None
    if answer != confirmation:
        raise LedgerError(10, "使用者未確認核准")


def _confirm_joint(action, task_id, repo, report, *, label="共同開發"):
    _require_terminal()
    print(f"【{label}】{task_id}\n【專案】{repo}")
    if report:
        print(report["text"])
        print(("狀態" if action == "settle" else "報告") + " SHA-256 " + report["report_sha256"])
    if action == "apply":
        _confirm("確認採納這份報告並寫回專案", "APPLY", task_id)
    elif action == "settle":
        _confirm("確認不再撤回，用專案現在的樣子結束這次寫回", "SETTLE", task_id)
    elif action == "abandon":
        _confirm("確認放棄這個接力，專案不會改變，之後不能再接著做", "ABANDON", task_id)
    else:
        _confirm("確認拒絕這項交付、不寫回專案", "REJECT", task_id)
    return "interactive_terminal_confirmation"


def _confirm_relay(*values):
    return _confirm_joint(*values, label="接力")


def _relay_output(result, config, args):
    """The next AI may start anywhere, so every command names the settings file in full when one was given."""
    path = os.path.abspath(args.config) if args.config is not None else None
    for row in (result, result.get("decision_steps", {}), *result.get("tasks", [])):
        for key in ("next_step", "takeover_command", "rebase_command", "merged_command", "agreed_command", "apply",
                    "reject", "settle"):
            if isinstance(row.get(key), str):
                row[key] = _command_hint(row[key], path)
    output(result)


def approve(ledger, args, mode):
    # Asymmetric: manual_cli mode refuses Controller-recorded consent; the default codex_prompt mode
    # also accepts manual_cli, which is the stronger, human-typed confirmation.
    if mode == "manual_cli" and args.via != "manual_cli":
        raise LedgerError(10, MANUAL_APPROVAL_REQUIRED)
    evidence = None
    if args.via == "manual_cli":
        card = ledger.approval_candidate(args.card_id, args.sha, via=args.via)
        _require_terminal()
        show_card(card, ledger.database)
        details = json.loads(card["content_json"])
        prompt = "確認卡片與範圍" if "delivery_scope" in details else "確認卡片、範圍與完整雜湊"
        _confirm(prompt, "APPROVE", card["card_id"])
        evidence = "interactive_terminal_confirmation"
    grant_id = ledger.approve(args.card_id, args.sha, via=args.via, evidence=evidence)
    from .time_display import display_time

    grant = ledger.get_grant(grant_id)
    scope = json.loads(grant["dispatch_scope_json"] or "{}")
    joint = ((scope or {}).get("delivery_scope") or {}).get("joint_task") or {}
    step = f"mah dispatch --grant {grant_id} --help"
    if joint:
        if joint.get("version") == 2:
            from .cli_guidance import known_team_controller

            controller = known_team_controller(ledger.database, joint["task_id"])
            step = f"mah team status --task-id {joint['task_id']} --controller-id {controller}"
        else:
            step = f"mah joint status --task-id {joint['task_id']}"
    output(dict(grant_id=grant_id, card_id=grant["card_id"], content_sha256=grant["content_sha256"],
                expires_at=grant["expires_at"], expires_at_local=display_time(grant["expires_at"]),
                next_step=_command_hint(step, args.config),
                show_card=_command_hint("mah card show " + grant["card_id"], args.config)))


def dispatch_run(manager, config, args):
    adapters = config.values["adapters"]
    if not adapter_enabled(config, args.adapter):
        raise LedgerError(14, f"{args.adapter} 尚未在本機設定啟用")
    grant = manager.ledger.get_grant(args.grant)
    if grant is None:
        raise LedgerError(10, "找不到有效 Grant")
    timeout = args.timeout
    if timeout is None and grant["dispatch_scope_json"] is not None:
        try:
            timeout = json.loads(grant["dispatch_scope_json"])["timeout_seconds"]
        except (KeyError, TypeError, ValueError) as exc:
            raise LedgerError(10, "Grant 缺少有效的核准逾時") from exc
    adapter = create_adapter(args.adapter, manager, config)
    requirements = None
    if args.requirements_file is not None:
        requirements = json.loads(_utf8(args.requirements_file.read_bytes(), "--requirements-file", args.requirements_file),
                                  object_pairs_hook=unique_object)
    task = args.task_file.read_bytes()
    # Historical smoke commands still require a bundle; ordinary bundles need no switch.
    if args.bundle_smoke and bundle_manifest(task) is None:
        raise LedgerError(17, "--bundle-smoke 需要 Context-Bundle")
    run_id = args.run_id
    if run_id is None and args.template == DELEGATE_TEMPLATE:
        try:
            run_id = json.loads(grant["dispatch_scope_json"])["delivery_scope"]["snapshot"]["run_id"]
        except (KeyError, TypeError, ValueError):
            run_id = None
        if not valid_id(RUN_ID, run_id):
            raise LedgerError(10, "核准缺少有效的快照 Run ID，這次核准沒有用掉，請重新出卡")
    elif not run_id:
        run_id = f"{policy_for(args.adapter).run_id_prefix}-{uuid4().hex}"
    return manager.dispatch(
        adapter, grant_id=args.grant, run_id=run_id, repo_root=grant["repo_root"],
        template=args.template, model=args.model, effort=args.effort, task=task,
        workspace=args.workspace, worktree_root=config.values["paths"]["worktree_root"],
        timeout_s=timeout, requirements=requirements,
    )


def read_analysis_evidence(manager, config, run_id, path):
    run = manager.ledger.get_run(run_id)
    if run is None or run["template"] not in READ_ONLY_TEMPLATES:
        raise LedgerError(2, "Controller evidence file requires an existing read-only analysis run")
    if path.is_symlink():
        raise LedgerError(30, "Controller evidence cannot be a symbolic link")
    source = _local_path(path.resolve(strict=True), "Controller evidence")
    worker_roots = (manager.root, Path(run["repo_root"]), Path(run["workspace_path"]),
                    config.values["paths"]["worktree_root"], config.values["paths"]["gui_workspace_root"])
    if any(source.is_relative_to(root.resolve()) for root in worker_roots):
        raise LedgerError(30, "Controller evidence must stay outside worker and run directories")
    with source.open("rb") as file:
        raw = file.read(8193)
    if len(raw) > 8192:
        raise LedgerError(2, "Controller evidence file is too large")
    data = json.loads(raw, object_pairs_hook=unique_object)
    template = run["template"]
    extra = {"review": "reviewed_findings", "second-opinion": "experiments", "research": "checked_citations"}[template]
    required = {"run_id", "task_sha256", "result_sha256", "confirmed", "workspace_changed", extra}
    optional = {"bundle_manifest_sha256"} | ({"invalid_citation"} if template == "research" else set())
    if not isinstance(data, dict) or not required <= data.keys() or data.keys() - (required | optional):
        raise LedgerError(2, "Unexpected Controller evidence fields")
    if data.pop("run_id") != run_id:
        raise LedgerError(30, "Controller evidence belongs to a different run")
    if (any(not valid_id(SHA256, data[key]) for key in ("task_sha256", "result_sha256", "bundle_manifest_sha256")
            if key in data) or any(type(data[key]) is not bool for key in ("confirmed", "workspace_changed"))
            or type(data.get("invalid_citation", False)) is not bool):
        raise LedgerError(2, "Invalid Controller evidence values")
    items = data[extra]
    if template == "review":
        if type(items) is not int or items < 0:
            raise LedgerError(2, "reviewed_findings must be a non-negative integer")
    elif template == "second-opinion":
        if not isinstance(items, list) or any(not isinstance(item, str) or not item.strip() for item in items):
            raise LedgerError(2, "experiments must be a list of nonempty strings")
        data[extra] = tuple(items)
    else:
        if not isinstance(items, list) or any(
            not isinstance(item, list) or len(item) != 3
            or any(not isinstance(part, str) or not part.strip() for part in item) for item in items
        ):
            raise LedgerError(2, "checked_citations must contain path, lines and claim triples")
        data[extra] = tuple(tuple(item) for item in items)
    return VerificationEvidence(**data, source_sha256=sha256(raw).hexdigest())


def run_exit_code(run):
    if run["state"] == "SUBMISSION_UNKNOWN":
        return 21
    if run["state"] in ("FAILED", "FAILED_PRE_SUBMIT", "TIMED_OUT"):
        from .worker_result import RESULT_REASONS

        return 30 if run["state_reason"] == "schema_invalid" or run["state_reason"] in RESULT_REASONS else 20
    return 0 if run["state"] == "SUCCEEDED" else 30


JOINT_RUN_ACTIONS = {"dispatch", "accept-worker", "integrate", "accept", "apply", "recover"}


def _json_file(path, kind):
    try:
        return json.loads(Path(path).read_bytes().decode("utf-8"))
    except (UnicodeError, ValueError) as exc:
        raise LedgerError(2, f"無法讀取{kind} JSON：{path}") from exc


def _team_json(path):
    from .adapters.cli_common import _invalid_constant

    def fields(pairs):
        obj = {}
        for name, value in pairs:
            if name in obj:
                raise LedgerError(2, f"{path} 的欄位 {name!r} 重複，每個欄位只能出現一次")
            try:
                name.encode("utf-8")
                if isinstance(value, str):
                    value.encode("utf-8")
            except UnicodeEncodeError as exc:
                raise LedgerError(2, f"{path} 的欄位 {name!r} 須為有效 UTF-8 文字") from exc
            obj[name] = value
        return obj

    try:
        return json.loads(path.read_text(encoding="utf-8"), object_pairs_hook=fields, parse_constant=_invalid_constant)
    except LedgerError:
        raise
    except json.JSONDecodeError as exc:
        raise LedgerError(2, f"{path} 第 {exc.lineno} 行第 {exc.colno} 欄應為合法 JSON（{exc.msg}）") from exc
    except (ValueError, RecursionError) as exc:
        raise LedgerError(2, f"{path} 須為 UTF-8 JSON，請檢查編碼、數值與巢狀深度") from exc


def _confirm_decision(task_id, repo, body):
    _require_terminal()
    if not sys.stderr.isatty():
        raise LedgerError(10, "請在互動終端顯示作者決定與確認提示")
    with redirect_stdout(sys.stderr):
        print(f"【團隊任務】{task_id}\n【專案】{repo}")
        output(body)
        _confirm("確認作者對這則需求歧義的決定", "DECIDE", task_id)
    return "interactive_terminal_confirmation"


def _prepare_files(args, owned, prepare):
    """Expand the chosen folders, then prepare with explicit files only and name any file that is refused."""
    from . import scope_files

    hidden = list(getattr(args, "acceptance_only_file", ()))
    listed = [*owned, *args.shared_file, *hidden]
    # Hidden folders first: a file in both kinds of folder must stay out of the Workers' sight.
    more_hidden, left_out = scope_files.expand(args.repo, getattr(args, "acceptance_only_dir", ()), listed)
    more_shared, skipped = scope_files.expand(args.repo, args.shared_dir, [*listed, *more_hidden])
    listed += [*more_hidden, *more_shared]
    try:
        result = prepare([*args.shared_file, *more_shared], [*hidden, *more_hidden])
    except (OSError, ValueError) as exc:
        refusal = scope_files.name_refusal(args.repo, listed, exc)
        if refusal is exc:
            raise
        raise refusal from None
    rows = {row["path"]: row for row in (*left_out, *skipped)}
    return result | dict(left_out=[rows[path] for path in sorted(rows)])


def _suggest(config, args):
    from .team_suggest import suggest

    result = suggest(config, controller=args.controller, parts=args.parts, solo_minutes=args.solo_minutes,
                     parallel_minutes=args.parallel_minutes, overhead_minutes=args.overhead_minutes,
                     verify_minutes=args.verify_minutes, worker=args.worker, effort=args.effort)
    steps = dict(controller="由主控直接完成，不用出卡", clarify="mah models", propose="mah team prepare --help")
    return result | dict(next_step=_command_hint(steps[result["action"]], args.config))


def team_command(manager, config, args):
    from . import team_service as service

    if args.action == "list":
        from .team_handoff import list_tasks
        return list_tasks(manager)
    common = dict(task_id=args.task_id, controller_id=args.controller_id, lease=args.lease)
    if args.action in ("handoff", "takeover"):
        from . import team_handoff

        if args.action == "takeover":
            return team_handoff.takeover(manager, **common)
        return team_handoff.transfer(manager, **common, to=args.to, operation_id=args.operation_id,
                                     confirmation=args.confirm_controller_sha256)
    if args.action == "prepare":
        task, workers, plan = args.task_file.read_bytes(), _team_json(args.workers_file), _team_json(args.plan_file)
        # A malformed file is refused by the service with its own explanation.
        owned = [path for item in (workers if isinstance(workers, list) else ()) if isinstance(item, dict)
                 and isinstance(item.get("write_scope"), list) for path in item["write_scope"] if isinstance(path, str)]
        return _prepare_files(
            args, [*args.controller_file, *owned],
            lambda shared, hidden: service.prepare(
                manager, args.repo, **common, task=task, workers=workers, import_refs=args.import_ref, plan=plan,
                controller_files=args.controller_file, shared=shared, acceptance_only=hidden,
                ttl_minutes=args.ttl_minutes, config=config))
    if args.action == "status":
        return service.status(manager, **common)
    if args.action == "dispatch":
        edits = _team_json(args.edits_file) if args.edits_file else None
        if args.edits_file and not isinstance(edits, dict):
            raise LedgerError(2, "--edits-file 應為授權檔名到完整新文字的 JSON 物件，未改檔請用 {}")
        return service.dispatch(manager, **common, worker=args.worker, number=args.round,
                                instructions=(_utf8(args.instructions_file.read_bytes(), "--instructions-file",
                                                    args.instructions_file)
                                              if args.instructions_file else args.instructions), config=config,
                                posts=args.posts_file.read_bytes() if args.posts_file else None,
                                edits=edits)
    if args.action == "cleanup-containers":
        from . import team_dev_tests
        return team_dev_tests.cleanup_containers(manager, **common, run_id=args.run_id)
    if args.action == "accept-worker":
        return service.accept_worker(manager, **common, run_id=args.run_id, close_reason=args.close_reason)
    if args.action == "integrate":
        return service.integrate(manager, **common, confirmation=args.confirm_controller_sha256)
    if args.action == "accept":
        return service.accept(manager, **common)
    if args.action == "report":
        tests = _team_json(args.self_tests_file) if args.self_tests_file else None
        if args.self_tests_file and tests is None:
            raise LedgerError(2, "--self-tests-file 應為按角色列出自測陣列的 JSON 物件")
        return service.report(manager, **common, self_tests=tests)
    if args.action in ("apply", "reject"):
        decide = service.apply if args.action == "apply" else service.reject
        return decide(manager, **common, decision_ref=args.decision_ref, reason=args.reason,
                      report_sha256=args.report_sha256, approved_via=config.values["approval"]["mode"],
                      confirm=_confirm_joint)
    if args.action == "recover":
        return service.recover(manager, **common)
    if args.action == "settle":
        return service.settle(manager, **common, **_settle_answer(config, args, "團隊"))
    if args.action in ("post", "decide"):
        decision = args.action == "decide"
        return service.post(manager, **common, request_id=args.decision_ref if decision else args.request_id,
                            body=_team_json(args.body_file), decision=decision,
                            manual=config.values["approval"]["mode"] == "manual_cli", confirm=_confirm_decision)
    raise LedgerError(2, "請選擇團隊指令")


def _settle_answer(config, args, label):
    return dict(state_sha256=args.state_sha256, decision_ref=args.decision_ref, reason=args.reason,
                approved_via=config.values["approval"]["mode"], confirm=partial(_confirm_joint, label=label))


def _command_hint(text, config_path):
    from .cli_guidance import command_hint

    return command_hint(text, config_path)


def _shared_config(config, args):
    """The next controller can start in any directory, so name the resolved file."""
    return config.path if args.action == "handoff" and config.path.is_file() else args.config


def _team_output(result, config_path, *, args=None, group=None, database=None):
    """Add local labels and format commands without altering the signed payloads."""
    from .cli_guidance import normalize_joint, normalize_team
    from .time_display import display_time

    if isinstance(result, dict):
        if group == "team":
            normalize_team(result, args)
        elif group == "joint":
            normalize_joint(result, args, database)
        for row in (result, result.get("integration") or {}, *result.get("tasks", [])):
            for key in ("expires_at", "grant_expires_at", "acceptance_expires_at", "verified_at"):
                if isinstance(row.get(key), str):
                    row[key + "_local"] = display_time(row[key])

        def format_hints(row, keys):
            for key in keys:
                if isinstance(row.get(key), str):
                    row[key] = _command_hint(row[key], config_path)

        format_hints(result, ("next_step", "message", "show_card", "next_instruction", "error"))
        format_hints(result.get("decision_steps", {}), ("apply", "reject", "settle"))
        for item in [*result.get("closeout", []), *result.get("pending_containers", []), *result.get("tasks", [])]:
            format_hints(item, ("next_step", "message"))
        for worker in result.get("workers", {}).values():
            format_hints(worker, ("message",))
        for row in [*result.get("failures", []), *(r["failure"] for r in result.get("runs", []) if "failure" in r)]:
            format_hints(row, ("message", "next_step"))
        if "packet" in result:
            from .team_handoff import StatusHint

            if isinstance(result.get("task"), StatusHint):
                format_hints(result, ("task",))
            for issue in result.get("discussion", {}).get("open_disputes", []):
                if isinstance(issue.get("summary"), StatusHint):
                    format_hints(issue, ("summary",))
    output(result)


def _joint_result(result, args):
    """Explain the reasons in a status, and make a failed acceptance as visible as it is for a team."""
    if not isinstance(result, dict):
        return 0
    joint = result.get("joint")
    if isinstance(joint, dict) and joint.get("reasons"):
        from .joint_messages import explain

        joint["reasons"] = list(dict.fromkeys(map(explain, joint["reasons"])))
    if args.action == "accept" and result.get("next") == "acceptance_failed":
        from .joint_messages import error_text
        from .joint_service import acceptance_failure

        result["error"] = error_text(acceptance_failure(result["tests"]), action="accept", task_id=args.task_id)
        return 30
    return 0


def _joint_error(args, exc, manager, config):
    from .joint_messages import error_text, reason_of

    storage = config.database.parent / "joint" if config is not None else None
    text = error_text(reason_of(exc), action=args.action, task_id=getattr(args, "task_id", None),
                      storage=storage, manager=manager)
    print(f"錯誤：{_command_hint(text, args.config)}", file=sys.stderr)


def _team_error(args, exc, manager):
    from . import team_handoff, team_service

    details = dict(error=str(exc), message="請核對參數與輸入檔案", next_step=f"mah team {args.action} --help")
    text = str(exc)
    if isinstance(exc, team_handoff.ReplacedController):
        details["message"] = f"這個對話不用再操作，請由現任主控 {exc.controller_id} 接續"
        details["next_step"] = "mah team list"
    elif "mah team takeover" in text:
        details["message"] = "請先取得或核對目前主控租約"
        details["next_step"] = f"mah team takeover --task-id {args.task_id} --controller-id {args.controller_id}"
    elif "（backend_missing）" in text:
        details["message"] = "尚未安裝 Docker；請先安裝 Docker Desktop，或從 --workers-file 拿掉 dev_tests 後重新出卡"
        details["next_step"] = "mah isolation setup"
    elif any(tag in text for tag in ("（backend_unavailable）", "（backend_timeout）", "（backend_platform）")):
        details["message"] = "請先啟動並確認 Docker Desktop 運作正常，或從 --workers-file 拿掉 dev_tests 後重新出卡"
        details["next_step"] = "mah isolation check"
    elif any(tag in text for tag in ("（not_prepared）", "（image_missing）", "（source_outdated）",
                                     "（record_invalid）", "（image_changed）", "（image_not_clean）")):
        details["message"] = "請先準備隔離自測映像檔，或從 --workers-file 拿掉 dev_tests 後重新出卡"
        details["next_step"] = "mah isolation setup --confirm-download"
    if manager is not None and args.action != "status":
        try:
            current = team_service.progress(manager, args.task_id, args.controller_id)
        except (OSError, ValueError, KeyError, TypeError, OverflowError, sqlite3.Error):
            pass  # A missing or foreign task must not hide the original failure.
        else:
            details.update(current)
            if args.action in ("apply", "integrate") and current.get("blockers"):
                details["error"] += "。" + "、".join(current["blockers"])
    _team_output(details, args.config, args=args, group="team")


def joint_command(manager, config, args):
    from .joint_handoff import command

    result = command(manager, config.database.parent / "joint", args,
                     lambda: _joint_action(manager, config, args))
    if isinstance(result, dict) and args.action in ("status", "takeover", "recover", "apply"):
        _joint_unfinished(manager, result, args)
    return result


def _joint_unfinished(manager, result, args):
    """Show what recovery left alone, but only next to a state that this caller may act on."""
    from .delivery_service import DeliveryService
    from .settle import PHASE, advice, attach, ended, pending

    write = result.get("applied") or result
    if write.get("phase") == PHASE:
        result["message"] = ended(write)
        return
    run_id = (result.get("integration") or {}).get("run_id") or write.get("run_id")
    if not run_id or not (pending(write) if "phase" in write else result.get("next") == "recover_apply"):
        return
    controller, lease = result.get("controller") or args.controller, result.get("lease") or args.lease
    flags = f" --task-id {args.task_id}" + (f" --controller {controller} --lease {lease}" if lease else "")
    state = attach(result, DeliveryService(manager), run_id, "mah joint settle" + flags, args.task_id)
    if state:
        result["message"] = advice(state)


def _joint_action(manager, config, args):
    from . import joint_service as js

    storage = config.database.parent / "joint"
    task_id = args.task_id
    mode = config.values["approval"]["mode"]
    if args.action == "prepare":
        plan = _json_file(args.plan_file, "驗收計畫")
        task = args.task_file.read_bytes()
        return _prepare_files(
            args, [*args.controller_file, *args.worker_file],
            lambda shared, _: js.prepare(
                manager, storage, args.repo, task_id=task_id, task=task, controller_files=args.controller_file,
                worker_files=args.worker_file, shared=shared, acceptance_plan=plan, ttl_minutes=args.ttl_minutes,
                import_refs=args.import_ref, worker_adapter=args.worker_adapter, worker_model=args.worker_model,
                worker_effort=args.worker_effort, timeout_seconds=args.worker_timeout, config=config))
    if args.action == "status":
        result = js.status(manager, storage, task_id)
    elif args.action == "dispatch":
        if args.worker_adapter == "fake" and args.edits_file is None:
            raise LedgerError(2, "離線替身需要 --edits-file")
        if args.worker_adapter in WRITE_PROFILES and args.edits_file is not None:
            raise LedgerError(2, f"{args.worker_adapter} 不接受 --edits-file")
        edits = _json_file(args.edits_file, "Worker 修改") if args.edits_file else None
        result = js.dispatch_worker(manager, storage, task_id, task=args.task_file.read_bytes(), edits=edits,
                                    worker_adapter=args.worker_adapter, config=config)
    elif args.action == "accept-worker":
        result = js.accept_worker(manager, storage, task_id)
    elif args.action == "integrate":
        result = js.integrate(manager, storage, task_id, approval_mode=mode)
    elif args.action == "accept":
        result = {"tests": js.accept(manager, storage, task_id)}
    elif args.action == "report":
        summary = _json_file(args.summary_file, "報告摘要") if args.summary_file else None
        built = js.report(manager, storage, task_id, summary=summary)
        result = {"report_sha256": built["report_sha256"], "blockers": built["receipt"]["blockers"],
                  "text": built["text"]}
    elif args.action in ("apply", "reject"):
        decision = dict(decision_ref=args.decision_ref, reason=args.reason, approved_via=mode, confirm=_confirm_joint)
        if args.action == "apply":
            if not valid_id(SHA256, args.report_sha256):
                raise LedgerError(10, "請用 --report-sha256 指定使用者看過的完整報告雜湊")
            result = js.apply(manager, storage, task_id, report_sha256=args.report_sha256, **decision)
        else:
            result = js.reject(manager, storage, task_id, report_sha256=args.report_sha256,
                               controller=args.controller, lease=args.lease, **decision)
    elif args.action == "settle":
        from .joint_handoff import settle

        result = settle(manager, storage, task_id, controller=args.controller, lease=args.lease,
                        **_settle_answer(config, args, "共同開發"))
    else:
        result = js.recover(manager, task_id, storage)
    return json.loads(json.dumps(result, ensure_ascii=False, default=str))


def main(argv=None):
    manager = config = None
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8")
    root = parser()
    try:
        args, extra = root.parse_known_args(argv)
        if extra:
            if args.group == "team":
                raise LedgerError(2, "無法辨識團隊指令的參數 " + " ".join(extra))
            if args.group == "joint":
                raise LedgerError(2, "無法辨識的參數 " + " ".join(extra))
            if args.group == "relay":
                raise LedgerError(2, "無法辨識接力指令的參數 " + " ".join(extra))
            root.error("unrecognized arguments: " + " ".join(extra))
    except LedgerError as exc:
        raw = list(sys.argv[1:] if argv is None else argv)
        config_path = raw[1] if len(raw) > 1 and raw[0] == "--config" else None
        if raw and raw[0].startswith("--config="):
            config_path = raw[0].split("=", 1)[1]
        if "joint" in raw[:3]:
            from .joint_messages import argument_text

            hint = _command_hint("mah joint --help", config_path)
            print(f"錯誤：{argument_text(str(exc))}。專案沒有被改動。下一步　用 {hint} 核對參數。", file=sys.stderr)
            return exc.code
        # argparse can echo arbitrary author input. Only the help hint is ours.
        group = "relay" if "relay" in raw[:3] else "team"
        output(dict(error=str(exc), message="請核對指令與必要參數", next_step=_command_hint(f"mah {group} --help", config_path)))
        return exc.code
    try:
        if args.group == "where":
            from .config import where_report

            output(where_report(args.config))
            return 0
        if args.group == "import":
            from .external_cli import import_command

            report = import_command(args, sys.argv[1:] if argv is None else argv)
            if args.action in ("propose", "preview") and "preview" in report:
                preview = report["preview"]
                if preview["items"]:
                    report["message"] = "請作者核對草案並勾選項目。每項填一個 --item，確認後才執行。"
                    # Keep the same hint when a draft is reopened with an equivalent config path.
                    config_path = os.path.abspath(args.config) if args.config is not None else None
                    report["next_step"] = _command_hint(
                        f"mah import approve {preview['review_id']} --sha {report['sha256']} "
                        "--item <作者勾選的item_id> --confirm", config_path)
                else:
                    report["message"] = "沒有可勾選的項目，請核對來源與範圍後重新提出草案。"
            output(report)
            return 30 if "gap_reason" in report else 0
        if args.group == "preflight":
            report = api.preflight(args.repo, args.adapter, args.config, args.model)
            output(report)
            return 0 if report["ok"] else 30
        if args.group == "route":
            report = api.route(
                args.repo, task=args.task, level=args.level, mode=args.mode, controller=args.controller,
                config_path=args.config, override=args.override, effort=args.effort,
                card_effort=args.card_effort, adapter=args.adapter, refresh=args.refresh, verbose=args.verbose,
            )
            output(report)
            return 0 if report["ok"] else 30
        config = load_config(args.config)
        for warning in config.warnings:
            print(f"警告：{warning}", file=sys.stderr)
        if args.group == "team" and args.action == "suggest":
            # Advice only: answered before anything opens the ledger or creates the state folder.
            output(_suggest(config, args))
            return 0
        if args.group == "isolation":
            from .isolation import command

            return command(config.database.parent, args, hint=lambda text: _command_hint(text, args.config))
        if args.group == "delegate":
            prepare_delegate(args, config)
            return 0
        if args.group == "worktree":
            output(prepare_worktree(args.repo, config.values["paths"]["worktree_root"], args.run_id))
            return 0
        if args.group == "bundle":
            max_bytes = config.values["limits"]["max_task_bytes"]
            if args.action == "check":
                report = check_bundle(args.repo, args.task_file, max_bytes=max_bytes)
                output(report)
                return 0 if report["source_matches"] else 30
            directory = _local_path(args.output_dir.resolve(), "Bundle output")
            output(prepare_bundle(args.repo, args.file, args.task_file, directory,
                                  max_bytes=max_bytes))
            return 0
        if args.group in ("team", "joint") and args.action == "prepare":
            from .delivery_artifact import check_state_path

            check_state_path(config.database.parent, **{args.group: args.task_id})
        card_content = read_card(args.file, config) if args.group == "card" and args.action == "create" else None
        if (card_content and card_content.get("delivery_scope") is not None
                and DELEGATE_TEMPLATE in card_content["allowed_templates"]):
            if card_content["trigger_ids"] == ["T4"]:
                recheck_t4_card(card_content, config)
            elif any(target["adapter"] == "claude-print" for target in card_content["allowed_targets"]):
                check_t5_cooldown(config, now=utc_now())
        if args.group == "team" and args.action in ("handoff", "takeover") and not config.database.is_file():
            raise LedgerError(2, "找不到帳本，請先核對本機設定和原團隊卡")
        if args.group == "team" and args.action not in ("list", "status", "takeover"):
            from .team_handoff import check_before_inputs

            check_before_inputs(config.database, args.task_id, args.controller_id, args.lease,
                                handoff=args if args.action == "handoff" else None)
        if args.group == "dispatch" or (args.group in ("joint", "team") and args.action in JOINT_RUN_ACTIONS):
            # Before the ledger is opened, so no Run is created and no Grant is consumed.
            require_unsandboxed_dispatch(config.database.parent)
        if args.group == "cleanup":
            # No scan and no new state: a dry run writes nothing, and an unfinished Run is simply kept.
            if args.older_than_days is not None and args.older_than_days < 1:
                raise LedgerError(2, "--older-than-days 只接受 1 以上的正整數；若要停用清理，請在設定檔將 privacy.retain_run_dirs_days 設為 0")
            from .cleanup import cleanup, read_only_manager

            report = cleanup(read_only_manager(config), config, older_than_days=args.older_than_days,
                             apply=args.apply, discard_relay=args.discard_relay)
            for row in report["relays"]:
                if "discard_command" in row:
                    row["discard_command"] = _command_hint(row["discard_command"], args.config)
            output(report)
            return 0
        if args.group == "models":
            output(api.models(config, refresh=args.refresh, include_all=args.include_all))
            return 0
        if args.group == "audit":
            from .audit import audit_run, format_audit

            report = audit_run(config.database, args.run_id)
            if args.json:
                output(report)
            else:
                print(format_audit(report))
            return 0
        if args.group in ("joint", "team") and (args.action == "status" or (args.group, args.action) == ("team", "list")):
            from .cleanup import read_only_manager

            reader = read_only_manager(config)
            if reader is None:
                raise LedgerError(2, f"找不到帳本，請先執行 mah {args.group} prepare")
            if args.group == "team":
                _team_output(team_command(reader, config, args), args.config, args=args, group="team", database=config.database)
            else:
                result = joint_command(reader, config, args)
                _joint_result(result, args)
                _team_output(result, args.config, args=args, group="joint", database=config.database)
            return 0
        if args.group == "relay" and args.action != "start":
            from . import relay
            from .cleanup import read_only_manager
            from .joint_service import status_reader

            if not config.database.is_file():
                raise LedgerError(2, "找不到帳本，還沒有開始過任何接力")
            if args.action in relay.READ_ONLY:
                result, code = relay.command(status_reader(read_only_manager(config)), args)
                _relay_output(result, config, args)
                return code
        config.database.parent.mkdir(parents=True, exist_ok=True)
        ledger = GrantLedger(config.database, limits=config.ledger_limits)
        manager = RunManager(ledger, max_summary_chars=config.values["limits"]["max_result_summary_chars"])
        if args.group == "team":
            result = team_command(manager, config, args)
            if args.action == "integrate" and result.get("adapter") == "fake":
                result["adapter"] = "mah 本機整合"
            _team_output(result, _shared_config(config, args), args=args, group="team", database=config.database)
            return 31 if "handed_over_to" in result else 30 if "error" in result else 0
        if args.group == "relay":
            from . import relay

            result, code = relay.command(manager, args, mode=config.values["approval"]["mode"], confirm=_confirm_relay)
            _relay_output(result, config, args)
            return code
        if args.group == "joint":
            result = joint_command(manager, config, args)
            code = _joint_result(result, args)
            _team_output(result, _shared_config(config, args), args=args, group="joint", database=config.database)
            return code
        run = ledger.get_run(args.run_id) if getattr(args, 'run_id', None) else None
        needs_run = args.group in {'collect', 'verify', 'accept', 'reject', 'reject-result', 'resolve'}
        if needs_run and run is None:
            raise LedgerError(2, "Run does not exist")
        if args.group == 'delivery' or (needs_run and run['template'] == DELEGATE_TEMPLATE):
            from .delivery_service import DeliveryService
            from .joint_handoff import guard_direct
            with guard_direct(manager, args):
                report, code = DeliveryService(manager).command(args)
            output(report)
            return code
        # resolve gives a result recovered in this call priority over --mark-failed, and both the scan
        # below and collect_saved can recover one, so remember the state the Run had before either.
        before = ledger.get_run(args.run_id) if args.group == "resolve" else None
        if args.group == "dispatch":
            from .joint_handoff import guard_direct
            with guard_direct(manager, args):
                manager.scan()
                run = dispatch_run(manager, config, args)
            if args.template == DELEGATE_TEMPLATE and run["state"] == "FAILED" and run["state_reason"] == "timeout":
                print("Worker 逾時，程序已全部結束；沒有交付，這次核准已用掉。", file=sys.stderr)
            elif run.get("failure"):
                from .worker_result import failure_text

                print(_command_hint(f"{failure_text(run['failure'])}。請看 {run['failure']['next_step']}", args.config),
                      file=sys.stderr)
            elif run.get("worker_report"):
                print(f"{run['worker_report']['label']}，請先核對。Worker 自述：{run['worker_report']['reason']}",
                      file=sys.stderr)
            if args.template != DELEGATE_TEMPLATE:
                try:
                    from .quota import refresh_routing_cache_best_effort

                    refresh_routing_cache_best_effort(config)
                except Exception:
                    pass
            output(run)
            return run_exit_code(run)
        manager.scan()
        if args.group == "status":
            output(manager.status(args.run_id))
        elif args.group == "resolve":
            run = ledger.get_run(args.run_id)
            saved_evidence_error = None
            # Before the scan, or after it when the scan only just found the Worker gone (RUNNING ->
            # SUBMISSION_UNKNOWN) and collect_saved is about to recover the .pending result.
            states = [item["state"] for item in (before, run) if item is not None]
            state_before_collect = next((state for state in states if state in RECOVERABLE_STATES),
                                        states[-1] if states else None)
            if run is not None and has_factory(run["adapter"]):
                try:
                    create_adapter(run["adapter"], manager, config).collect_saved(args.run_id)
                except (OSError, LedgerError, ValueError, KeyError, TypeError) as exc:
                    # Damaged sealed evidence must not trap the Run: the closing actions record the error
                    # and still end in FAILED or ABANDONED. Every other action stays strict. ValueError
                    # covers duplicate keys and invalid JSON or UTF-8; KeyError and TypeError a receipt that
                    # is valid JSON with missing or mistyped fields; OSError permissions and symbolic links.
                    if args.resolution not in ("mark_failed", "abandon") or (
                            isinstance(exc, LedgerError) and exc.code != 30):
                        raise
                    saved_evidence_error = f"{type(exc).__name__}: {exc}"
            resolved = manager.resolve(args.run_id, action=args.resolution, reason=args.reason,
                                       saved_evidence_error=saved_evidence_error,
                                       state_before_collect=state_before_collect)
            output(resolved)
            if "resolution_notice" in resolved:
                print(resolved["resolution_notice"], file=sys.stderr)
        elif args.group in ("accept", "reject", "reject-result"):
            output(manager.record_acceptance(
                args.run_id, accepted=args.group == "accept", reason=args.reason,
                adopted=getattr(args, "adopted", None), total=getattr(args, "total", None),
            ))
        elif args.group in ("collect", "verify"):
            if args.group == "verify":
                prefixes = [shlex.split(prefix) for prefix in config.values["verify"]["allowed_command_prefixes"]]
                evidence = (read_analysis_evidence(manager, config, args.run_id, args.evidence_file)
                            if args.evidence_file is not None else None)
                collected = Verifier(manager, allowed_command_prefixes=prefixes).verify(args.run_id, evidence=evidence)
            else:
                run = ledger.get_run(args.run_id)
                if run is not None and has_factory(run["adapter"]):
                    collected = create_adapter(run["adapter"], manager, config).collect_saved(
                        args.run_id, replay_output=args.replay_output)
                elif args.replay_output:
                    raise LedgerError(20, "Output replay requires an existing agy-print run")
                else:
                    collected = manager.collect(args.run_id)
            output(collected)
            if (collected["state"] == "SUCCEEDED" and args.group == "verify"
                    and collected["verification"]["decision"] != "verified"):
                return 30
            return run_exit_code(collected)
        elif args.group == "card":
            if args.action == "create":
                ledger.create_card(**card_content, override_suggestion_limit=args.override_suggestion_limit,
                                   enabled_adapters=config.values["adapters"]["enabled"])
                args.card_id = card_content["card_id"]
            elif args.action == "reject":
                ledger.reject_card(args.card_id)
            card = ledger.get_card(args.card_id)
            if card is None:
                raise LedgerError(2, "找不到派工卡")
            if args.action == "show" and args.json:
                from .import_context import display
                content = json.loads(card["content_json"])
                joint, local = content.get("delivery_scope", {}).get("joint_task", {}), _relay_card(content)
                output(dict(card) | display(ledger.database, joint, full=True)
                       | (dict(status="RECORDED", local_record=local) if local else {}))
            else:
                show_card(card, ledger.database, args.config)
        elif args.action == "approve":
            approve(ledger, args, config.values["approval"]["mode"])
        elif args.action == "approve-window":
            from .window_approval import review_window

            grant_id = review_window(ledger, args.card_id, args.sha)
            output(grant_view(ledger.get_grant(grant_id), args.config, database=ledger.database))
        elif args.action == "list":
            output([grant_view(row, args.config, database=ledger.database) for row in ledger.list_grants()])
        else:
            if args.action == "close":
                ledger.close(args.grant_id)
            output(grant_view(ledger.get_grant(args.grant_id), args.config, database=ledger.database))
        return 0
    except LedgerError as exc:
        exc = _input_error(exc, args)
        if args.group == "team":
            _team_error(args, exc, manager)
            return exc.code
        if args.group == "relay":
            from .relay import failure
            _relay_output(failure(exc, args), config, args)
            return exc.code
        if args.group == "joint":
            _joint_error(args, exc, manager, config)
            return exc.code
        message = _command_hint(str(exc), args.config)
        print(f"錯誤：{message}", file=sys.stderr)
        return exc.code
    except (OSError, ValueError, KeyError, TypeError, OverflowError, sqlite3.Error) as exc:
        exc = _input_error(exc, args)
        if args.group == "team":
            _team_error(args, exc, manager)
            return 2
        if args.group == "relay":
            from .relay import failure
            _relay_output(failure(exc, args), config, args)
            return 2
        if args.group == "joint":
            _joint_error(args, exc, manager, config)
            return 2
        print(f"錯誤：{exc}", file=sys.stderr)
        return 2
