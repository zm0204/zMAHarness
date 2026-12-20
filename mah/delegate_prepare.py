"""Preflight checks shared by explicit Claude write cards."""

from .adapters.registry import create_adapter, refused_model_reason
from .config import adapter_enabled
from .executable_path import refuse_inside_roots
from .ledger import EFFORT_LEVELS, TARGET_ID, LedgerError, utc_now, valid_id


def check_t5_cooldown(config):
    from .catalog import load_catalog, local_catalog_path
    from .quota import worker_snapshots

    catalog, _ = load_catalog(local_path=local_catalog_path(config))
    now = utc_now()
    worker = worker_snapshots(config, catalog, ["claude"], now=now)["claude"]
    if worker.evaluate(now=now)[0] == "cooling":
        raise LedgerError(2, "Worker（Claude）額度池冷卻中")


def claude_write_adapter(config, model, effort, *, manager=None):
    if not adapter_enabled(config, "claude-print"):
        raise LedgerError(14, "claude-print 尚未在本機設定啟用")
    adapter = create_adapter("claude-print", manager, config)
    if (not valid_id(TARGET_ID, model) or not isinstance(effort, str) or effort not in adapter.efforts
            or EFFORT_LEVELS.index(effort) > EFFORT_LEVELS.index(config.ledger_limits.max_effort)):
        raise LedgerError(2, "Claude 模型或思考程度不符設定")
    if refused := refused_model_reason(adapter.id, model):
        raise LedgerError(2, refused)
    return adapter


def check_write_version(adapter, config, repo, *extra_roots):
    executable = adapter.resolve_executable()
    refuse_inside_roots(executable, (repo, config.values["paths"]["worktree_root"],
                                     config.database.parent / "runs", *extra_roots))
    return adapter.check_write_version(executable)
