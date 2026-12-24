"""Suggest who should do the work.

Advice only: it reads the model catalog, the local settings and quota evidence that is already stored. It never
starts a program, uses the network, writes a file, issues a card or approves anything.
"""
import os

from .adapters.registry import PROPOSAL_PROFILE, WRITE_PROFILES
from .catalog import effective_efforts, load_catalog, local_catalog_path
from .config import adapter_enabled
from .ledger import EFFORT_LEVELS, LedgerError, utc_now
from .quota import worker_snapshots
from .team_route import Work, _family, _key, _resolve

MAX_WORKERS = 2
ON_WINDOWS = os.name == "nt"  # Proposal Workers start a native Windows program.
_DEFAULT_EFFORT = "medium"
_USABLE = ("ok", "tight", "unknown")
_QUOTA_NOTICES = {"tight": "額度吃緊", "unknown": "沒有可用的額度紀錄，不代表還有額度，派工前請先確認"}


class _Entry:
    """One catalog model on one adapter, in the shape the naming rules of team_route expect."""
    known = True

    def __init__(self, model, route, order):
        self.spec, self.route, self.order = model, route, order
        self.family = model.family
        # A refused model has only a prefix. It must stay recognizable so that naming it is not "unknown".
        ids = [route.prefix] if route.id_template is None else [route.expand_id(e) for e in model.efforts]
        self.model = ids[0]
        self.names = {_key(name) for name in (model.key, model.display, *model.aliases, *ids)}


def _entries(catalog):
    return [_Entry(model, route, order) for order, model in enumerate(catalog.models) for route in model.routes]


def _number(value, name):
    if type(value) is not int or value < 0:
        raise LedgerError(2, f"{name}必須是 0 以上的整數")
    return value


def _pick_effort(catalog, model, efforts, requested):
    if requested is not None:
        return requested if requested in efforts else None
    cell = catalog.find_cell("delegate_implement", "standard")
    picks = {pick.model: pick.effort for pick in cell.picks} if cell else {}
    wanted = picks.get(model.key, _DEFAULT_EFFORT)
    allowed = sorted(efforts, key=EFFORT_LEVELS.index)
    lower = [effort for effort in allowed if EFFORT_LEVELS.index(effort) <= EFFORT_LEVELS.index(wanted)]
    return (lower or allowed or [None])[-1 if lower else 0]


def _candidates(config, catalog, entries, *, token, effort, controller, now):
    """Every catalog model that can write files here, plus why the others cannot."""
    family, pools = controller
    limit = config.values["limits"]["max_effort"]
    quotas = worker_snapshots(config, catalog, [entry.route.quota for entry in entries], now=now)
    found, reasons = [], []
    for entry in entries:
        model, route = entry.spec, entry.route
        who = f"{model.display}（{route.adapter}）"
        named = token in entry.names
        if route.adapter not in WRITE_PROFILES:
            if token is not None:
                reasons.append(f"{who}不能寫檔")
            continue
        if not adapter_enabled(config, route.adapter):
            reasons.append(f"{route.adapter} 沒有在本機設定啟用")
            continue
        if WRITE_PROFILES[route.adapter] == PROPOSAL_PROFILE and not ON_WINDOWS:
            reasons.append(f"{route.adapter} 只能在 Windows 使用")
            continue
        if model.status == "refused" or route.id_template is None:
            reasons.append(f"{who}不開放派工")
            continue
        if model.status != "recommended" and not named:
            continue  # Selectable models are used only when the author names them.
        efforts = effective_efforts(model, route, max_effort=limit)
        if route.uses_effort_in_id:
            # A full ID that already states an effort allows only that effort.
            efforts = [e for e in efforts if _key(route.expand_id(e)) == token] if token in {
                _key(route.expand_id(e)) for e in model.efforts} else efforts
        chosen = _pick_effort(catalog, model, efforts, effort)
        if chosen is None:
            reasons.append(f"{who}不能用指定的思考程度 {effort}，或超過本機上限 {limit}" if effort
                           else f"{who}的思考程度都超過本機上限 {limit}")
            continue
        model_id = route.expand_id(chosen)
        state = quotas.get(route.quota)
        quota = state.evaluate(model_hint=model_id, tight_percent=catalog.routing.tight_percent,
                               now=now)[0] if state else "unknown"
        if quota not in _USABLE:
            reasons.append(f"{who}額度{'冷卻中' if quota == 'cooling' else '已用完'}")
            continue
        same_family = _family(model.family) == family
        shared = same_family or route.quota in pools
        notices = []
        if same_family:
            notices.append("和主控同家族，不省主控額度，也沒有不同的觀點")
        elif shared:
            notices.append("和主控共用額度，不省主控額度")
        if quota in _QUOTA_NOTICES:
            notices.append(_QUOTA_NOTICES[quota])
        if model.billing == "cloud_api":
            notices.append("雲端 API 另行計費")
        found.append((entry, dict(adapter=route.adapter, model=model_id, effort=chosen, display=model.display,
                                  pool=route.quota, quota=quota, shared_pool=shared, notices=notices)))
    return found, list(dict.fromkeys(reasons))


def _select(catalog, found, count):
    """Quota state first, then a pool the controller does not use. Each pool offers its best model."""
    cell = catalog.find_cell("delegate_implement", "standard")
    preferred = [pick.model for pick in cell.picks] if cell else []

    def rank(item):
        entry, worker = item
        order = preferred.index(entry.spec.key) if entry.spec.key in preferred else len(preferred) + entry.order
        return _USABLE.index(worker["quota"]), worker["shared_pool"], order

    best = {}
    for _, worker in sorted(found, key=rank):
        best.setdefault(worker["pool"], worker)
    # A second pool is worth using only when its quota is known to be as good. Otherwise repeat the first.
    equal = [worker for worker in best.values() if worker["quota"] == next(iter(best.values()))["quota"]]
    return [dict(worker, notices=list(worker["notices"])) for worker in (equal * MAX_WORKERS)[:count]]


def suggest(config, *, controller, parts, solo_minutes, parallel_minutes, overhead_minutes=5, verify_minutes=5,
            worker=None, effort=None, now=None):
    """Return action, gain_minutes, workers, reasons and message. The caller adds next_step."""
    work = Work(_number(parts, "份數"), _number(solo_minutes, "單獨做的分鐘數"),
                _number(parallel_minutes, "平行做的分鐘數"), _number(overhead_minutes, "交接的分鐘數"),
                _number(verify_minutes, "驗收的分鐘數"))
    if effort is not None and effort not in EFFORT_LEVELS:
        raise LedgerError(2, f"思考程度 {effort} 無效，可以填 {'、'.join(EFFORT_LEVELS)}")

    def result(action, message, reasons, workers=()):
        return dict(action=action, gain_minutes=work.gain, workers=list(workers), reasons=list(reasons), message=message)

    if not work.collaborate:
        reasons = []
        if work.independent_parts < 2:
            reasons.append(f"可獨立進行的只有 {parts} 份，沒有可以分出去的工作")
        if work.gain <= 0:
            reasons.append(f"單獨做 {solo_minutes} 分鐘，平行做加交接和驗收要 {solo_minutes - work.gain} 分鐘，沒有省到時間")
        return result("controller", "這份工作由主控自己做比較合適", reasons)

    catalog, warnings = load_catalog(local_path=local_catalog_path(config))
    if catalog is None:
        raise LedgerError(2, "。".join(warnings))
    entries = _entries(catalog)
    family, hosts, unclear = _resolve(controller, entries)
    if unclear:
        return result("clarify", f"無法確定主控「{controller}」是哪個模型，請改填模型目錄裡的名稱或家族，例如 claude、gpt",
                      [f"主控「{controller}」{_unclear(unclear)}", *warnings])
    if worker is not None:
        _, entries, unclear = _resolve(worker, entries)
        if unclear:
            return result("clarify", f"無法確定指定的模型「{worker}」是哪一個，請確認名稱，不會自動換成別的模型",
                          [f"指定的模型「{worker}」{_unclear(unclear)}", *warnings])
    # Naming a whole family leaves the choice of model to the catalog.
    found, gaps = _candidates(config, catalog, entries, token=None if worker is None else _key(worker),
                              effort=effort, now=now or utc_now(),
                              controller=(family, {host.route.quota for host in hosts}))
    if not found:
        message = (f"指定的模型「{worker}」現在不能派工，先由主控自己做，或請作者改選" if worker is not None
                   else "目前沒有可以寫檔的 Worker，先由主控自己做")
        return result("controller", message, [*(gaps or ["沒有已啟用、能寫檔而且可以自動選用的模型"]), *warnings])
    workers = _select(catalog, found, min(MAX_WORKERS, parts - 1))
    names = "、".join(dict.fromkeys(f"{w['display']}（{w['adapter']}）" for w in workers))
    return result("propose", f"預估可以省下 {work.gain} 分鐘，建議請 {len(workers)} 位 Worker 幫忙，用 {names}",
                  [f"單獨做 {solo_minutes} 分鐘，平行做加交接和驗收 {solo_minutes - work.gain} 分鐘",
                   f"可獨立進行 {parts} 份，主控自己做一份", *gaps, *warnings], workers)


def _unclear(issue):
    return "同時符合不同家族的模型" if issue == "ambiguous_family" else "不在模型目錄裡"
