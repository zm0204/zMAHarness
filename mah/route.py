"""Model routing, heterogeneous selection, quota-aware fallback, and manual overrides (spec 3d §5)."""
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

from . import process_tree
from .adapters import registry
from .adapters.api_providers import (
    configured_providers, expand_route_id, resolve_provider, route_providers, split_provider_model,
)
from .catalog import (
    EFFORT_RANK,
    UNKNOWN_CONTROLLER,
    Catalog,
    CatalogError,
    PickSpec,
    adapter_efforts,
    effective_efforts,
    effort_within_limit,
    load_catalog,
    local_catalog_path,
    resolve_controller,
)
from .config import DEFAULTS, adapter_enabled
from .executable_path import refuse_inside_roots
from .ledger import DELEGATE_TEMPLATE, EFFORT_LEVELS, TARGET_ID, LedgerError, valid_id
from .login_status import login_reasons
from .model_detect import (
    OVERALL_TIMEOUT_SECONDS,
    PARTIAL_TIMEOUT_WARNING,
    DetectionRecord,
    cached_cli_version_warnings,
    detect_adapters,
    query_cwd,
)
from .preflight import INVALID_MODEL_ID, AdapterCheckReport, adapter_checks, common_checks
from .quota import QuotaState, _active_windows, cached_quota_fallback, get_quota_states, worker_snapshots

DELEGATE_TASK = "delegate_implement"
DELEGATE_SAME_FAMILY = (
    "主控與 Worker 同家族、同額度池，不省主控額度，也沒有異質視角。"
    "使用者明確要求交給 Claude 實作時，主控可以改用 mah delegate prepare。"
)
POOL_LABELS = {
    "agy:gemini": "Gemini",
    "agy:claude": "agy Claude",
    "claude": "Claude",
    "chatgpt": "ChatGPT",
    "local:lmstudio": "本機 LM Studio",
    "local:ollama": "本機 Ollama",
}


def evaluate_t4(config, catalog, controller_family, worker_pool, *, now, worker_model=None):
    """Evaluate delegation against cached controller and Worker quotas."""
    triggers = config.values["triggers"] if config is not None else DEFAULTS["triggers"]
    threshold = triggers["t4_codex_used_percent"]
    reasons, snapshot = [], None
    if controller_family != "gpt":
        reasons.append(f"T4 僅支援 GPT／Codex 主控（目前為 {controller_family or 'other'}）")
    if not worker_pool:
        reasons.append("沒有推薦的委派實作 Worker")
    elif worker_pool == "chatgpt":
        reasons.append("Worker 與主控共用 ChatGPT 額度池")
    if not triggers["t4_delegate_enabled"]:
        reasons.append("本機設定 triggers.t4_delegate_enabled 未啟用")
    if not reasons:
        quota = cached_quota_fallback(config, catalog, "chatgpt", now=now)
        if quota.pool != "chatgpt" or quota.source != "app_server":
            reasons.append("沒有可用的 ChatGPT app_server 額度快照（來源不符、缺少或已過期）")
        elif quota.stale and quota.state not in ("tight", "exhausted"):
            reasons.append("過期的 ChatGPT 快照未達額度吃緊或耗盡的例外條件")
        else:
            windows = _active_windows(quota.windows, model_hint=None, now=now, require_future_reset=True)
            if not windows:
                reasons.append("ChatGPT 額度快照沒有可確認尚未重設的視窗")
            else:
                peak = max(windows, key=lambda window: window.used_percent)
                snapshot = dict(source=quota.source, fetched_at=quota.fetched_at, stale=quota.stale,
                                window=peak.name, used_percent=peak.used_percent, resets_at=peak.resets_at)
                if peak.used_percent < threshold:
                    reasons.append(f"Codex 已用 {peak.used_percent}%，低於 T4 門檻 {threshold}%")
        model_hint = worker_model
        if catalog is not None and worker_model is not None:
            _, model, _, _ = catalog.classify_adapter_id("claude-print", worker_model)
            if model is not None:
                model_hint = model.key
        worker_quota = worker_snapshots(config, catalog, [worker_pool], now=now)[worker_pool]
        state, _, _, _ = _eval_quota(
            {worker_pool: worker_quota}, worker_pool, model_hint=model_hint,
            tight_percent=catalog.routing.tight_percent if catalog is not None else 90, now=now,
        )
        if state in ("exhausted", "cooling"):
            status = "額度已用完" if state == "exhausted" else "額度池冷卻中"
            reasons.append(f"Worker（{_pool_label(worker_pool)}）{status}")
    return dict(eligible=not reasons, reasons=reasons, threshold=threshold, controller_pool="chatgpt",
                worker_pool=worker_pool, snapshot=snapshot)


@dataclass(frozen=True)
class _Candidate:
    pick_index: int
    pick: PickSpec
    model: object  # ModelSpec
    effort: str
    route: object  # RouteSpec
    model_id: str
    provider: object = None

    @property
    def billing(self):
        return self.provider.billing() if self.provider is not None else self.model.billing

    @property
    def billing_notice(self):
        return self.provider.billing_notice() if self.provider is not None else None

    @property
    def check_target(self):
        return self.route.adapter, self.model_id if self.provider is not None else None

    @property
    def display(self):
        return f"{self.model_id} · {self.effort}"


def _pool_label(pool):
    return POOL_LABELS.get(pool, pool)


def _format_until(until_iso, now):
    if not until_iso:
        return None
    try:
        moment = datetime.fromisoformat(until_iso)
    except ValueError:
        return None
    if moment.tzinfo is None:
        return None
    seconds = (moment - now).total_seconds()
    if seconds <= 0:
        return "即將重設"
    if seconds >= 3600:
        return f"約 {max(1, round(seconds / 3600))} 小時後重設"
    if seconds >= 60:
        return f"約 {max(1, round(seconds / 60))} 分鐘後重設"
    return "即將重設"


def _stale_phrase(qstate):
    if qstate is None or not qstate.stale or qstate.age_seconds is None:
        return None
    if qstate.age_seconds >= 3600:
        return f"約 {max(1, round(qstate.age_seconds / 3600))} 小時前的資料"
    return f"約 {max(1, round(qstate.age_seconds / 60))} 分鐘前的資料"


def _eval_quota(quota_states, pool, *, model_hint, tight_percent, now):
    qstate = quota_states.get(pool)
    if pool.startswith("local:") and (qstate is None or qstate.state != "cooling"):
        return "ok", None, None, None
    if qstate is None:
        return "unknown", None, None, None
    state, until, pct = qstate.evaluate(model_hint=model_hint, tight_percent=tight_percent, now=now)
    return state, until, pct, qstate


def _quota_summary_text(pools, quota_states, *, tight_percent, now):
    parts = []
    for pool in dict.fromkeys(pools):
        state, until, _pct, qstate = _eval_quota(quota_states, pool, model_hint=None,
                                                 tight_percent=tight_percent, now=now)
        label = _pool_label(pool)
        if state == "cooling":
            u = _format_until(until, now)
            parts.append(f"{label} 冷卻中（{u}）" if u else f"{label} 冷卻中")
        elif state == "exhausted":
            u = _format_until(until, now)
            stale = _stale_phrase(qstate)
            extra = "、".join(p for p in (u, stale) if p)
            parts.append(f"{label} 額度已用完（{extra}）" if extra else f"{label} 額度已用完")
    return "；".join(parts) if parts else "可用池額度皆不足"


def _build_note(option2, top_unconstrained, quota_states, *, tight_percent, now):
    """Build the single-sentence card note and structured note_data (spec §5.4 + Appendix C D13)."""
    if top_unconstrained is not None and (
        option2.model.key != top_unconstrained.model.key
        or option2.route.adapter != top_unconstrained.route.adapter
    ):
        top_pool = top_unconstrained.route.quota
        q_state, until, pct, qstate = _eval_quota(
            quota_states, top_pool, model_hint=top_unconstrained.model.key,
            tight_percent=tight_percent, now=now,
        )
        label = _pool_label(top_pool)
        stale = _stale_phrase(qstate)
        if q_state == "cooling":
            u = _format_until(until, now)
            detail = f"（{u}）" if u else ""
            note = f"{label} 額度冷卻中{detail}，改推 {option2.display}。"
        elif q_state == "exhausted":
            extra = "、".join(p for p in (_format_until(until, now), stale) if p)
            detail = f"（{extra}）" if extra else ""
            note = f"{label} 額度已用完{detail}，改推 {option2.display}。"
        elif q_state == "tight":
            bits = []
            if pct is not None:
                bits.append(f"已用 {pct}%")
            if stale:
                bits.append(stale)
            detail = f"（{'、'.join(bits)}）" if bits else ""
            note = f"{label} 額度剩不多{detail}，改推 {option2.display}。"
        elif option2.billing != "subscription":
            note = f"其他 Worker 目前不可用，改推 {option2.display}。"
            return note, {"kind": "non_subscription", "pool": None, "until": None, "used_percent": None}
        else:
            return None, None

        data = {"kind": "rerouted", "pool": top_pool, "state": q_state, "until": until, "used_percent": pct}
        if qstate is not None and qstate.stale:
            data["stale"] = True
            data["age_seconds"] = qstate.age_seconds
        return note, data

    # No reroute, or rerouted to a still-tight option 2 -> warn if option 2 itself is tight.
    opt_pool = option2.route.quota
    q_state, until, pct, qstate = _eval_quota(
        quota_states, opt_pool, model_hint=option2.model.key,
        tight_percent=tight_percent, now=now,
    )
    if q_state == "tight":
        label = _pool_label(opt_pool)
        stale = _stale_phrase(qstate)
        bits = []
        if pct is not None:
            bits.append(f"已用 {pct}%")
        if stale:
            bits.append(stale)
        detail = f"（{'、'.join(bits)}）" if bits else ""
        note = f"{label} 額度剩不多{detail}，仍建議 {option2.display}。"
        data = {"kind": "tight", "pool": opt_pool, "state": "tight", "until": until, "used_percent": pct}
        if qstate is not None and qstate.stale:
            data["stale"] = True
            data["age_seconds"] = qstate.age_seconds
        return note, data

    if option2.billing != "subscription":
        return f"其他 Worker 目前不可用，改推 {option2.display}。", {
            "kind": "non_subscription", "pool": None, "until": None, "used_percent": None,
        }
    return None, None


def _override_quota_note(model_id, pool, model_hint, quota_states, *, tight_percent, now):
    if not pool:
        return None, None
    q_state, until, pct, qstate = _eval_quota(
        quota_states, pool, model_hint=model_hint, tight_percent=tight_percent, now=now,
    )
    stale = _stale_phrase(qstate)
    if q_state == "cooling":
        u = _format_until(until, now)
        detail = f"（{u}）" if u else ""
        note = f"你指定的 {model_id} 目前在冷卻中{detail}，派工可能失敗。"
    elif q_state == "exhausted":
        extra = "、".join(p for p in (_format_until(until, now), stale) if p)
        detail = f"（{extra}）" if extra else ""
        note = f"你指定的 {model_id} 額度已用完{detail}，派工可能失敗。"
    elif q_state == "tight":
        bits = []
        if pct is not None:
            bits.append(f"已用 {pct}%")
        if stale:
            bits.append(stale)
        detail = f"（{'、'.join(bits)}）" if bits else ""
        note = f"你指定的 {model_id} 額度剩不多{detail}，請留意額度。"
    else:
        return None, None
    data = {"kind": "override_quota", "pool": pool, "state": q_state, "until": until, "used_percent": pct}
    if qstate is not None and qstate.stale:
        data["stale"] = True
        data["age_seconds"] = qstate.age_seconds
    return note, data


def _candidate(config, index, pick, model, route, effort, *, provider_name=None):
    target = expand_route_id(config, route, effort, provider=provider_name)
    provider = configured_providers(config).get(target.split(":", 1)[0]) if route.adapter == "openai-api" and target else None
    return _Candidate(index, pick, model, effort, route, target or route.expand_id(effort), provider)


def _provider_reasons(candidate, report):
    if candidate.route.adapter != "openai-api":
        return ()
    if candidate.provider is None:
        return (f"provider_missing:{candidate.route.provider_kind}",)
    if candidate.effort not in candidate.provider.allowed_efforts():
        return (f"provider {candidate.provider.name} 不支援思考程度 {candidate.effort}",)
    checks = report.provider_checks
    checked = checks.by_provider.get(candidate.provider.name) if checks is not None else None
    if checked is None:
        return (f"provider {candidate.provider.name} 尚未完成可用性檢查",)
    return _api_model_reasons(checked, candidate.model_id)


def _api_model_reasons(checked, model_id):
    if checked.reasons:
        return checked.reasons
    if not checked.model_confirmed:
        return (f"無法確認 /models 清單是否包含模型 {model_id}",)
    return ()


def _billing_warnings(candidates):
    return list(dict.fromkeys(
        f"模型 {c.model.key} 的目錄 billing={c.model.billing} 與 provider {c.provider.name} 主機不符，採用 {c.billing}"
        for c in candidates if c.provider is not None and c.model.billing != c.billing
    ))


def _expand_picks(catalog, picks, config=None):
    expanded = []
    for index, pick in enumerate(picks):
        model = catalog.model_by_key(pick.model)
        if model is None:
            continue
        for route in model.routes:
            if route.id_template is None:
                continue
            expanded.append(_candidate(config, index, pick, model, route, pick.effort))
    return expanded


def _passes_static(candidate, *, config, mode, excluded_family, max_effort, skipped=None):
    def reject(reason):
        if skipped is not None:
            skipped.append({"model": candidate.model.key, "adapter": candidate.route.adapter,
                            "effort": candidate.effort, "reason": reason})
        return False

    if candidate.model.status != "recommended":
        return reject(f"status={candidate.model.status}")
    if excluded_family is not None and candidate.model.family == excluded_family:
        return reject(f"same_family:{excluded_family}")
    if not adapter_enabled(config, candidate.route.adapter):
        return reject("adapter_disabled")
    if candidate.route.adapter == "openai-api" and candidate.provider is None:
        return reject(f"provider_missing:{candidate.route.provider_kind}")
    if candidate.provider is not None and candidate.effort not in candidate.provider.allowed_efforts():
        return reject(f"effort_not_allowed:{candidate.effort}")
    if mode not in registry.workspace_support(candidate.route.adapter):
        return reject(f"mode_unsupported:{mode}")
    if candidate.effort not in effective_efforts(candidate.model, candidate.route, max_effort=max_effort):
        return reject(f"effort_not_allowed:{candidate.effort}")
    if registry.refused_model_reason(candidate.route.adapter, candidate.model_id) is not None:
        return reject("registry_refused")
    return True


def _delegate_capability(common, adapter):
    """Check the existing write profile and native CLI without creating a snapshot or Run."""
    config = common.config
    if not registry.policy_for(adapter).allows_delegate_implement or adapter == "fake":
        return (f"此 Worker 無法寫入：{adapter} 沒有正式寫入路線",)
    if not adapter_enabled(config, adapter):
        return (f"{adapter} 未在本機設定啟用（adapters.enabled）",)
    worker = registry.create_adapter(adapter, None, config)
    try:
        executable = worker.resolve_executable()
        refuse_inside_roots(executable, (common.repo_root, config.values["paths"]["worktree_root"],
                                         config.database.parent / "runs"))
        worker.check_write_version(executable)
    except LedgerError as exc:
        return (str(exc),)
    except CatalogError:
        return ("無法讀取 tested_cli，未能確認 Claude CLI 寫入版本",)
    return tuple(login_reasons(adapter, executable, cwd=query_cwd(config)))


def _delegate_candidates(common, candidates, *, excluded_family, max_effort, skipped):
    checks = {}
    for candidate in candidates:
        adapter = candidate.route.adapter
        if adapter not in checks:
            checks[adapter] = _delegate_capability(common, adapter)
        reasons = checks[adapter]
        if adapter == "claude-print" and excluded_family == "claude":
            reasons = (*reasons, DELEGATE_SAME_FAMILY)
        if reasons:
            skipped.extend({"model": candidate.model.key, "adapter": adapter,
                            "effort": candidate.effort, "reason": reason} for reason in reasons)
        elif _passes_static(candidate, config=common.config, mode="worktree", excluded_family=excluded_family,
                            max_effort=max_effort, skipped=skipped):
            yield candidate


def _delegate_result(base_meta, warnings, reasons, *, recommended=None, note=None, note_data=None):
    return {
        **base_meta, "ok": recommended is not None, "card": recommended is not None,
        "reasons": list(dict.fromkeys(reasons)), "recommended": recommended, "alternate": None,
        "note": note, "note_data": note_data, "warnings": list(warnings),
    }


def _parallel_probe(config, catalog, adapters, pools, *, repo_root, refresh, now,
                    overall_timeout=OVERALL_TIMEOUT_SECONDS, api_models=()):
    """Run only needed adapter checks, model detections, and quota queries in parallel within `overall_timeout`."""
    unique_adapters = tuple(dict.fromkeys(adapters))
    unique_pools = tuple(p for p in dict.fromkeys(pools) if not p.startswith("local:"))
    local_pools = {p for p in pools if p.startswith("local:")}
    ttl_hours = catalog.routing.detect_ttl_hours if catalog is not None else 12
    exclude_roots = (repo_root,) if repo_root else ()

    tasks = {}
    targets = [(adapter, None) for adapter in unique_adapters if adapter != "openai-api"]
    targets.extend(("openai-api", model) for model in dict.fromkeys(api_models))
    providers = tuple(dict.fromkeys(model.split(":", 1)[0] for model in api_models))
    for adapter, model in targets:
        # quota_states handles ChatGPT quota without a duplicate app-server call.
        tasks["check", adapter, model] = lambda a=adapter, m=model: adapter_checks(
            config, a, repo_root, check_codex_quota=False, **({"model": m} if m is not None else {}),
        )
    for adapter in unique_adapters:
        tasks[f"detect:{adapter}"] = (
            lambda a=adapter: detect_adapters(
                config, [a], ttl_hours=ttl_hours, refresh=refresh, now=now,
                exclude_roots=exclude_roots, overall_timeout=overall_timeout,
                **({"providers": providers, "allow_cloud": True} if a == "openai-api" else {}),
            )[a]
        )
    agy_pools = [p for p in unique_pools if p.startswith("agy:")]
    if local_pools:
        # Local servers have no quota endpoint, but a failed Run can still record HTTP 429.
        tasks["local_cooldowns"] = lambda: worker_snapshots(config, catalog, local_pools, now=now)
    for pool_name in unique_pools:
        if pool_name.startswith("agy:"):
            continue
        tasks[f"quota:{pool_name}"] = (
            lambda p=pool_name: get_quota_states(
                config, catalog, [p], refresh=refresh, now=now,
                exclude_roots=exclude_roots, overall_timeout=overall_timeout,
            )
        )
    if agy_pools:
        tasks["quota:agy"] = lambda: get_quota_states(
            config, catalog, agy_pools, refresh=refresh, now=now,
            exclude_roots=exclude_roots, overall_timeout=overall_timeout,
        )

    done, _errors, timed_out = process_tree.run_parallel_with_deadline(tasks, timeout=overall_timeout)
    warnings = [PARTIAL_TIMEOUT_WARNING] if timed_out else []

    adapter_reports = {}
    for adapter, model in targets:
        key = ("check", adapter, model)
        adapter_reports[adapter, model] = done.get(key) or AdapterCheckReport(
            adapter=adapter, enabled=True, executable=None, executable_found=None,
            reasons=(PARTIAL_TIMEOUT_WARNING,),
        )
    detected = {}
    for adapter in unique_adapters:
        if f"detect:{adapter}" in done:
            detected[adapter] = done[f"detect:{adapter}"]
        else:
            detected[adapter] = DetectionRecord(adapter=adapter, status="unknown", source="live", detail="timeout")

    quota_states = dict(done.get("local_cooldowns", {}))
    for pool_name in unique_pools:
        if pool_name.startswith("agy:"):
            continue
        key = f"quota:{pool_name}"
        if key in done:
            st_map, w_list = done[key]
            quota_states.update(st_map)
            warnings.extend(w_list)
        else:
            quota_states[pool_name] = cached_quota_fallback(config, catalog, pool_name, now=now)
    if agy_pools and "quota:agy" in done:
        st_map, w_list = done["quota:agy"]
        quota_states.update(st_map)
        warnings.extend(w_list)
    for pool_name in unique_pools:
        quota_states.setdefault(pool_name, QuotaState(pool=pool_name, state="unknown", source="none"))

    return adapter_reports, detected, quota_states, list(dict.fromkeys(warnings))


def _default_family(catalog, adapter, model_id):
    """Prefer catalog metadata, then infer only for the supported CLI adapters."""
    if catalog is not None:
        try:
            _status, model, _effort, _route = catalog.classify_adapter_id(adapter, model_id)
            if model is None:
                model = catalog.model_by_key(model_id) or catalog.model_by_alias(model_id)
            if model is not None:
                return model.family
        except Exception:
            # A broken catalog must not break the defaults fallback itself.
            pass
    if adapter == "claude-print":
        return "claude"
    if adapter == "codex-exec":
        return "gpt"
    if adapter == "agy-print":
        lowered = model_id.casefold()
        if lowered.startswith("gemini-"):
            return "gemini"
        if lowered.startswith(("claude-", "sonnet", "opus")):
            return "claude"
        if lowered.startswith("gpt-"):
            return "gpt"
    return None


def _legacy_defaults(common, task, mode, *, excluded_family, catalog=None, warnings, now=None):
    """Fallback when the repo catalog cannot be loaded or an unexpected routing error occurs (spec §7.3)."""
    config = common.config
    default = config.values["defaults"].get(task)
    if not default:
        return {
            "ok": False, "card": False, "reasons": [f"本機預設設定缺少任務模板 {task}"],
            "recommended": None, "alternate": None, "note": None, "note_data": None,
            "needs_unsandboxed_dispatch": common.needs_unsandboxed_dispatch,
            "fallback": "defaults", "warnings": list(warnings),
            "catalog": {"updated": None, "local_overrides": False},
        }
    adapter = default["adapter"]
    model_id = default["model"]
    effort = default["effort"]
    family = _default_family(catalog, adapter, model_id)
    warnings = list(warnings)
    reasons = []
    if task == DELEGATE_TASK:
        reasons.extend(_delegate_capability(common, adapter))
        if not reasons:
            if default != DEFAULTS["defaults"][DELEGATE_TASK]:
                reasons.append("此 Worker 無法寫入：無法從目錄確認本機預設模型與思考程度")
        if adapter == "claude-print" and excluded_family == "claude":
            reasons.append(DELEGATE_SAME_FAMILY)
        if not reasons:
            quota = worker_snapshots(config, catalog, ["claude"], now=now)["claude"]
            state = quota.evaluate(model_hint="claude-sonnet", now=now)[0]
            if state in ("cooling", "exhausted"):
                reasons.append("Worker（Claude）額度池冷卻中" if state == "cooling" else "Worker（Claude）額度已用完")
    elif excluded_family is not None:
        if family == excluded_family:
            reasons.append(f"本機預設 {model_id} 與主控同家族，不推薦")
        elif family is None:
            warnings.append("無法確認本機預設模型的家族，未套用同家族排除")
    if task != DELEGATE_TASK:
        if mode not in registry.workspace_support(adapter):
            reasons.append(f"{adapter} 不支援 {mode} 模式")
        if model_id and (refused := registry.refused_model_reason(adapter, model_id)) is not None:
            reasons.append(refused)
        reasons.extend(adapter_checks(config, adapter, common.repo_root).reasons)
    if reasons or not model_id:
        if not model_id and not reasons:
            reasons.append(f"本機預設設定 defaults.{task}.model 為空")
        return {
            "ok": False, "card": False, "reasons": reasons,
            "recommended": None, "alternate": None, "note": None, "note_data": None,
            "needs_unsandboxed_dispatch": common.needs_unsandboxed_dispatch,
            "fallback": "defaults", "warnings": list(warnings),
            "catalog": {"updated": None, "local_overrides": False},
        }
    return {
        "ok": True, "card": True, "reasons": [],
        "recommended": {
            "adapter": adapter, "model": model_id, "effort": effort,
            "display": f"{model_id} · {effort}", "family": family,
            "billing": "subscription", "status": "default",
        },
        **({"worker_pool": "claude"} if task == DELEGATE_TASK else {}),
        "alternate": None, "note": None, "note_data": None,
        "needs_unsandboxed_dispatch": common.needs_unsandboxed_dispatch,
        "fallback": "defaults", "warnings": list(warnings),
        "catalog": {"updated": None, "local_overrides": False},
    }


def _recommended_dict(candidate):
    result = {
        "adapter": candidate.route.adapter,
        "model": candidate.model_id,
        "effort": candidate.effort,
        "display": candidate.display,
        "family": candidate.model.family,
        "billing": candidate.billing,
        "status": candidate.model.status,
    }
    if candidate.route.adapter == "openai-api":
        result["billing_notice"] = candidate.billing_notice
    return result


def _alternate_dict(candidate, purpose):
    result = {
        "adapter": candidate.route.adapter,
        "model": candidate.model_id,
        "effort": candidate.effort,
        "display": candidate.display,
        "purpose": purpose,
    }
    if candidate.route.adapter == "openai-api":
        result.update(billing=candidate.billing, billing_notice=candidate.billing_notice)
    return result


def _verbose_payload(detected, quota_states, skipped, config=None):
    result = {
        "detection": {
            adapter: {"status": rec.status, "source": rec.source, "fetched_at": rec.fetched_at}
            for adapter, rec in detected.items()
        },
        "quota": {pool: state.to_dict() for pool, state in quota_states.items()},
        "skipped": skipped,
    }
    api = detected.get("openai-api")
    if api is not None:
        configured = configured_providers(config)
        kinds = {configured[name].kind for name in api.by_provider if name in configured}
        result["provider_selection"] = {
            kind: {"names": sorted(p.name for p in configured.values() if p.kind == kind),
                   "rule": "同 kind provider 依名稱排序取第一個；完整 ID 覆寫保留指定 provider"}
            for kind in sorted(kinds)
        }
    return result


def _refused_override_reason(catalog, text, adapter_hint=None, config=None):
    """Return registry refusal reason if `text` matches a refused adapter prefix or catalog refused model."""
    adapters = (adapter_hint,) if adapter_hint else tuple(registry.REFUSED_MODELS)
    for adapter in adapters:
        reason = registry.refused_model_reason(adapter, text)
        if reason is not None:
            return reason
    provider, raw_model = _api_override_target(config, text) if adapter_hint in (None, "openai-api") else (None, None)
    if provider is not None:
        reason = registry.refused_model_reason("openai-api", text)
        if reason is not None:
            return reason
    lowered = text.casefold()
    for model in catalog.models:
        if model.status != "refused":
            continue
        if model.key.casefold() == lowered or any(a.casefold() == lowered for a in model.aliases):
            for route in model.routes:
                if adapter_hint and route.adapter != adapter_hint:
                    continue
                sample = route.prefix + "model" if route.prefix else text
                reason = registry.refused_model_reason(route.adapter, sample)
                return reason or f"{route.adapter} 不接受模型 {model.key}"
        for route in model.routes:
            if adapter_hint and route.adapter != adapter_hint:
                continue
            model_id = lowered
            if route.adapter == "openai-api":
                if provider is None or provider.kind != route.provider_kind:
                    continue
                model_id = raw_model.casefold()
            if route.prefix and model_id.startswith(route.prefix.casefold()):
                reason = registry.refused_model_reason(route.adapter, text)
                return reason or f"{route.adapter} 不接受模型 {text}"
    return None


def _api_override_target(config, text):
    try:
        name, model = split_provider_model(text)
    except LedgerError:
        return None, None
    return resolve_provider(configured_providers(config), name), model


def _match_catalog_override(catalog, text, adapter_hint=None, *, api_provider=None, api_target=None):
    """Return list of (ModelSpec, implied_effort_or_None, route_or_None) matching `text`."""
    # 1. Exact full expanded model ID (case-sensitive, then case-insensitive).
    for case_insensitive in (False, True):
        matches = []
        seen_keys = set()
        for model in catalog.models:
            if model.status == "refused":
                continue
            for route in model.routes:
                if adapter_hint and route.adapter != adapter_hint:
                    continue
                if route.id_template is None:
                    continue
                if route.uses_effort_in_id:
                    for effort in model.efforts:
                        expanded = route.expand_id(effort)
                        eq = expanded.casefold() == text.casefold() if case_insensitive else expanded == text
                        if eq and (model.key, effort) not in seen_keys:
                            seen_keys.add((model.key, effort))
                            matches.append((model, effort, route))
                else:
                    model_id = route.id_template
                    target = text
                    if route.adapter == "openai-api":
                        if api_provider is None or api_provider.kind != route.provider_kind:
                            continue
                        model_id = f"{api_provider.name}:{model_id}"
                        target = api_target
                    eq = model_id.casefold() == target.casefold() if case_insensitive else model_id == target
                    if eq and (model.key, None) not in seen_keys:
                        seen_keys.add((model.key, None))
                        matches.append((model, None, route))
        if matches:
            return matches

    # 2. Catalog key (case-insensitive).
    needle = text.casefold()
    for model in catalog.models:
        if model.key.casefold() == needle:
            return [(model, None, None)]

    # 3. Catalog aliases (case-insensitive).
    alias_matches = [
        (model, None, None) for model in catalog.models
        if any(alias.casefold() == needle for alias in model.aliases)
    ]
    if alias_matches:
        return alias_matches

    # 4. Ambiguous partial matches (only triggers when >= 2 non-refused models match by key/display token).
    partial = [
        (model, None, None) for model in catalog.models
        if model.status != "refused"
        and (needle in model.key.casefold() or needle in model.display.casefold())
        and (not adapter_hint or any(r.adapter == adapter_hint for r in model.routes))
    ]
    if len(partial) >= 2:
        return partial
    return []


def _infer_effort_from_id(model_id):
    lowered = model_id.lower()
    for effort in EFFORT_LEVELS:
        if lowered.endswith("-" + effort):
            return effort
    return None


def _route_override(common, catalog, *, task, level, mode, controller, override, effort, card_effort,
                    adapter_hint, refresh, verbose, now, warnings, overall_timeout=OVERALL_TIMEOUT_SECONDS):
    config = common.config
    max_effort = config.values["limits"]["max_effort"]
    tight_percent = catalog.routing.tight_percent
    text = (override or "").strip()
    base_meta = {
        "needs_unsandboxed_dispatch": common.needs_unsandboxed_dispatch,
        "fallback": None,
        "catalog": {"updated": catalog.updated, "local_overrides": catalog.local_overrides},
    }
    delegate = task == DELEGATE_TASK

    def reject_write(reasons, *, resolved=False):
        return _delegate_result({**base_meta, "resolved": resolved}, warnings, reasons)

    if not text:
        return {
            **base_meta, "ok": False, "card": False, "resolved": False,
            "reasons": ["--override 不可為空"], "recommended": None, "alternate": None,
            "note": None, "note_data": None, "warnings": list(warnings),
        }

    # Special case: user only specified an effort level (e.g. --override "high") -> apply to cell's top model.
    if text.lower() in EFFORT_RANK and effort is None and adapter_hint is None:
        requested_effort = text.lower()
        if not effort_within_limit(requested_effort, max_effort):
            return {
                **base_meta, "ok": False, "card": False, "resolved": True,
                "reasons": [f"思考程度 {requested_effort} 超過本機上限 limits.max_effort={max_effort}"],
                "recommended": None, "alternate": None, "note": None, "note_data": None,
                "warnings": list(warnings),
            }
        normal = _route_normal(
            common, catalog, task=task, level=level, mode=mode, controller=controller,
            refresh=refresh, verbose=verbose, now=now, warnings=warnings, force_effort=requested_effort,
            overall_timeout=overall_timeout,
        )
        normal["resolved"] = True
        return normal

    # Step 1: check registry / catalog refusal first.
    refused = _refused_override_reason(catalog, text, adapter_hint=adapter_hint, config=config)
    if refused is not None:
        if delegate:
            return reject_write([f"此 Worker 無法寫入：{refused}"], resolved=True)
        return {
            **base_meta, "ok": False, "card": False, "resolved": True,
            "reasons": [refused], "recommended": None, "alternate": None,
            "note": None, "note_data": None, "warnings": list(warnings),
        }

    # Step 2: match in catalog.
    api_provider, raw_api_model = _api_override_target(config, text) if adapter_hint in (None, "openai-api") else (None, None)
    api_target = f"{api_provider.name}:{raw_api_model}" if api_provider is not None else text
    matches = _match_catalog_override(catalog, text, adapter_hint=adapter_hint,
                                      api_provider=api_provider, api_target=api_target)
    distinct_models = list({m.key: (m, imp, rt) for m, imp, rt in matches}.values())
    if len(distinct_models) > 1:
        if delegate:
            return reject_write(["此 Worker 無法寫入：模型名稱不明確，請指定完整模型 ID"])
        choices = [{"key": m.key, "display": m.display, "aliases": list(m.aliases)} for m, _, _ in distinct_models]
        return {
            **base_meta, "ok": True, "card": False, "resolved": False, "choices": choices,
            "reasons": ["指定的模型名稱對應到多個候選，請選擇要使用的模型。"],
            "recommended": None, "alternate": None, "note": None, "note_data": None,
            "warnings": list(warnings),
        }

    if len(distinct_models) == 1:
        model, implied_effort, matched_route = distinct_models[0]
        chosen_effort = effort or implied_effort or (
            model.alias_effort if model.alias_effort != "card" else None
        ) or card_effort or (model.efforts[0] if model.efforts else "medium")

        if chosen_effort not in EFFORT_RANK:
            return {
                **base_meta, "ok": False, "card": False, "resolved": True,
                "reasons": [f"無效的思考程度：{chosen_effort}"],
                "recommended": None, "alternate": None, "note": None, "note_data": None,
                "warnings": list(warnings),
            }
        if not effort_within_limit(chosen_effort, max_effort):
            return {
                **base_meta, "ok": False, "card": False, "resolved": True,
                "reasons": [f"思考程度 {chosen_effort} 超過本機上限 limits.max_effort={max_effort}"],
                "recommended": None, "alternate": None, "note": None, "note_data": None,
                "warnings": list(warnings),
            }
        if chosen_effort not in model.efforts:
            return {
                **base_meta, "ok": False, "card": False, "resolved": True,
                "reasons": [f"模型 {model.key} 不支援思考程度 {chosen_effort}"],
                "recommended": None, "alternate": None, "note": None, "note_data": None,
                "warnings": list(warnings),
            }

        routes = [matched_route] if matched_route is not None else [
            r for r in model.routes if not adapter_hint or r.adapter == adapter_hint
        ]
        if not routes:
            if delegate:
                return reject_write([f"此 Worker 無法寫入：{model.key} 沒有 {adapter_hint} 寫入路線"],
                                    resolved=True)
            return {
                **base_meta, "ok": False, "card": False, "resolved": True,
                "reasons": [f"模型 {model.key} 沒有支援 Adapter {adapter_hint} 的路線"],
                "recommended": None, "alternate": None, "note": None, "note_data": None,
                "warnings": list(warnings),
            }

        probe_adapters = [r.adapter for r in routes]
        probe_pools = [r.quota for r in routes]
        explicit_provider = api_provider.name if matched_route and matched_route.adapter == "openai-api" else None
        candidates = [_candidate(config, 0, PickSpec(model.key, chosen_effort), model, r, chosen_effort,
                                 provider_name=explicit_provider) for r in routes]
        if delegate:
            skipped = []
            selected = next(_delegate_candidates(
                common, candidates, excluded_family=controller.family,
                max_effort=max_effort, skipped=skipped,
            ), None)
            if selected is None:
                return reject_write(["此 Worker 無法寫入", *(row["reason"] for row in skipped)], resolved=True)
            pool = selected.route.quota
            quota = worker_snapshots(config, catalog, [pool], now=now)
            if quota[pool].evaluate(now=now)[0] == "cooling":
                return reject_write([f"Worker（{_pool_label(pool)}）額度池冷卻中"], resolved=True)
            note, note_data = _override_quota_note(
                selected.model_id, pool, model.key, quota, tight_percent=tight_percent, now=now,
            )
            out = _delegate_result({**base_meta, "resolved": True, "worker_pool": pool}, warnings, [],
                                   recommended=_recommended_dict(selected), note=note, note_data=note_data)
            if verbose:
                out.update(_verbose_payload({}, quota, skipped, config))
            return out

        adapter_reports, detected, quota_states, quota_warnings = _parallel_probe(
            config, catalog, probe_adapters, probe_pools,
            repo_root=common.repo_root, refresh=refresh, now=now, overall_timeout=overall_timeout,
            api_models=tuple(c.model_id for c in candidates if c.provider is not None),
        )
        all_warnings = [*warnings, *quota_warnings, *_billing_warnings(candidates)]

        selected = None
        failure_reasons = []
        skipped = []
        for candidate in candidates:
            route = candidate.route
            if mode not in registry.workspace_support(route.adapter):
                msg = f"{route.adapter} 不支援 {mode} 模式"
                failure_reasons.append(msg)
                skipped.append({"model": model.key, "adapter": route.adapter, "reason": msg})
                continue
            if chosen_effort not in adapter_efforts(route.adapter):
                msg = f"{route.adapter} 不支援思考程度 {chosen_effort}"
                failure_reasons.append(msg)
                skipped.append({"model": model.key, "adapter": route.adapter, "reason": msg})
                continue
            if route.adapter == "openai-api" and candidate.provider is None:
                msg = (f"provider_missing:{route.provider_kind}" if adapter_enabled(config, route.adapter)
                       else f"{route.adapter} 未在本機設定啟用（adapters.enabled）")
                failure_reasons.append(msg)
                skipped.append({"model": model.key, "adapter": route.adapter, "reason": msg})
                continue
            report = adapter_reports[candidate.check_target]
            if not report.ok:
                failure_reasons.extend(report.reasons)
                skipped.append({"model": model.key, "adapter": route.adapter, "reason": "; ".join(report.reasons)})
                continue
            if provider_reasons := _provider_reasons(candidate, report):
                failure_reasons.extend(provider_reasons)
                skipped.append({"model": model.key, "adapter": route.adapter, "reason": "; ".join(provider_reasons)})
                continue
            rec = detected.get(route.adapter)
            if rec is not None and rec.route_model_status(route, chosen_effort, **(
                    {"config": config, "provider": candidate.provider.name if candidate.provider else None}
                    if route.adapter == "openai-api" else {})) == "missing":
                msg = f"帳號在 {route.adapter} 未回報 {candidate.model_id}"
                failure_reasons.append(msg)
                skipped.append({"model": model.key, "adapter": route.adapter, "reason": msg})
                continue
            selected = route
            selected_candidate = candidate
            break

        if selected is None:
            out = {
                **base_meta, "ok": False, "card": False, "resolved": True,
                "reasons": failure_reasons or [f"找不到可用的路線執行 {model.key}"],
                "recommended": None, "alternate": None, "note": None, "note_data": None,
                "warnings": all_warnings,
            }
            if verbose:
                out.update(_verbose_payload(detected, quota_states, skipped, config))
            return out

        model_id = selected_candidate.model_id
        refused_expanded = (
            _refused_override_reason(catalog, model_id, adapter_hint=selected.adapter, config=config)
            if selected.adapter == "openai-api" else registry.refused_model_reason(selected.adapter, model_id)
        )
        if refused_expanded is not None:
            return {
                **base_meta, "ok": False, "card": False, "resolved": True,
                "reasons": [refused_expanded], "recommended": None, "alternate": None,
                "note": None, "note_data": None, "warnings": all_warnings,
            }
        # Manual override does NOT exclude on quota; only attaches reminder note (spec §5.4 rule 7).
        note, note_data = _override_quota_note(
            model_id, selected.quota, model.key, quota_states, tight_percent=tight_percent, now=now,
        )
        out = {
            **base_meta, "ok": True, "card": True, "resolved": True, "reasons": [],
            "recommended": _recommended_dict(selected_candidate),
            "alternate": None, "note": note, "note_data": note_data, "warnings": all_warnings,
        }
        if verbose:
            out.update(_verbose_payload(detected, quota_states, skipped, config))
        return out

    if delegate:
        return reject_write([f"此 Worker 無法寫入：目錄沒有分級模型 {text}"])

    # Step 3: Not in catalog -> must at least match TARGET_ID.
    if not valid_id(TARGET_ID, text):
        return {
            **base_meta, "ok": False, "card": False, "resolved": False,
            "reasons": [INVALID_MODEL_ID.format(model=text)],
            "recommended": None, "alternate": None, "note": None, "note_data": None,
            "warnings": list(warnings),
        }

    # Check detected lists of enabled lister adapters.
    lister_adapters = [
        a for a in registry.MODEL_LISTERS
        if adapter_enabled(config, a) and mode in registry.workspace_support(a)
        and (not adapter_hint or a == adapter_hint) and (a != "openai-api" or ":" in text)
    ]
    exclude_roots = (common.repo_root,) if common.repo_root else ()
    detected = detect_adapters(
        config, lister_adapters, ttl_hours=catalog.routing.detect_ttl_hours,
        refresh=refresh, now=now, exclude_roots=exclude_roots, overall_timeout=overall_timeout,
        **({"providers": (api_target.split(":", 1)[0],), "allow_cloud": True}
           if "openai-api" in lister_adapters else {}),
    ) if lister_adapters else {}
    detected_hits = [
        adapter for adapter, rec in detected.items()
        if (api_target if adapter == "openai-api" else text) in rec.ids
        and (rec.status == "ok" or adapter == "openai-api")
    ]

    if len(detected_hits) > 1:
        return {
            **base_meta, "ok": True, "card": False, "resolved": False,
            "choices": [{"adapter": a, "model": text} for a in detected_hits],
            "reasons": ["多個 Adapter 都偵測到這個未分級模型，請指定 --adapter。"],
            "recommended": None, "alternate": None, "note": None, "note_data": None,
            "warnings": list(warnings),
        }

    target_adapter = detected_hits[0] if len(detected_hits) == 1 else adapter_hint
    if target_adapter is None:
        choices = [
            {"adapter": a, "model": text}
            for a in registry.dispatchable_names()
            if adapter_enabled(config, a) and mode in registry.workspace_support(a)
        ]
        return {
            **base_meta, "ok": True, "card": False, "resolved": False, "choices": choices,
            "reasons": [f"目錄與偵測清單都找不到 {text}，請一併指定 --adapter。"],
            "recommended": None, "alternate": None, "note": None, "note_data": None,
            "warnings": list(warnings),
        }

    if not registry.is_registered(target_adapter):
        return {
            **base_meta, "ok": False, "card": False, "resolved": False,
            "reasons": [f"未知的 Adapter：{target_adapter}"],
            "recommended": None, "alternate": None, "note": None, "note_data": None,
            "warnings": list(warnings),
        }
    if target_adapter == "openai-api":
        text = api_target
    if (refused := _refused_override_reason(catalog, text, adapter_hint=target_adapter, config=config)) is not None:
        return {
            **base_meta, "ok": False, "card": False, "resolved": True,
            "reasons": [refused], "recommended": None, "alternate": None,
            "note": None, "note_data": None, "warnings": list(warnings),
        }
    if mode not in registry.workspace_support(target_adapter):
        return {
            **base_meta, "ok": False, "card": False, "resolved": True,
            "reasons": [f"{target_adapter} 不支援 {mode} 模式"],
            "recommended": None, "alternate": None, "note": None, "note_data": None,
            "warnings": list(warnings),
        }

    chosen_effort = effort or (
        _infer_effort_from_id(text) if target_adapter == "agy-print" else None
    ) or card_effort or "medium"
    if target_adapter != "openai-api":
        api_provider = None
    if api_provider is not None and effort is None and chosen_effort not in api_provider.allowed_efforts():
        chosen_effort = "medium"
    if chosen_effort not in EFFORT_RANK or chosen_effort not in adapter_efforts(target_adapter):
        return {
            **base_meta, "ok": False, "card": False, "resolved": True,
            "reasons": [f"{target_adapter} 不支援思考程度 {chosen_effort}"],
            "recommended": None, "alternate": None, "note": None, "note_data": None,
            "warnings": list(warnings),
        }
    if not effort_within_limit(chosen_effort, max_effort):
        return {
            **base_meta, "ok": False, "card": False, "resolved": True,
            "reasons": [f"思考程度 {chosen_effort} 超過本機上限 limits.max_effort={max_effort}"],
            "recommended": None, "alternate": None, "note": None, "note_data": None,
            "warnings": list(warnings),
        }

    pool_name = (
        f"agy:id:{text}" if target_adapter == "agy-print"
        else ("chatgpt" if target_adapter == "codex-exec"
              else ("claude" if target_adapter == "claude-print" else None))
    )
    checked = adapter_checks(config, target_adapter, common.repo_root, check_codex_quota=False,
                             **({"model": text} if target_adapter == "openai-api" else {}))
    check_reasons = list(checked.reasons)
    if target_adapter == "openai-api":
        if checked.provider_checks is not None:
            for provider_check in checked.provider_checks.by_provider.values():
                check_reasons.extend(_api_model_reasons(provider_check, text))
        if api_provider is not None and chosen_effort not in api_provider.allowed_efforts():
            check_reasons.append(f"provider {api_provider.name} 不支援思考程度 {chosen_effort}")
    if check_reasons:
        return {
            **base_meta, "ok": False, "card": False, "resolved": True,
            "reasons": check_reasons, "recommended": None, "alternate": None,
            "note": None, "note_data": None, "warnings": list(warnings),
        }
    quota_states, quota_warnings = get_quota_states(
        config, catalog, [pool_name] if pool_name else [], refresh=refresh, now=now,
        exclude_roots=exclude_roots, overall_timeout=overall_timeout,
    ) if pool_name else ({}, [])
    note, note_data = _override_quota_note(
        text, pool_name, None, quota_states, tight_percent=tight_percent, now=now,
    )
    out = {
        **base_meta, "ok": True, "card": True, "resolved": True, "reasons": [],
        "recommended": {
            "adapter": target_adapter, "model": text, "effort": chosen_effort,
            "display": f"{text} · {chosen_effort}", "family": None,
            "billing": api_provider.billing() if api_provider is not None else "subscription", "status": "unclassified",
        },
        "alternate": None, "note": note, "note_data": note_data,
        "warnings": [*warnings, *quota_warnings],
    }
    if target_adapter == "openai-api" and api_provider is not None:
        out["recommended"]["billing_notice"] = api_provider.billing_notice()
    if verbose:
        out.update(_verbose_payload(detected, quota_states, [], config))
    return out


def _route_normal(common, catalog, *, task, level, mode, controller, refresh, verbose, now, warnings,
                  force_effort=None, overall_timeout=OVERALL_TIMEOUT_SECONDS, suggest_mode=True):
    config = common.config
    max_effort = config.values["limits"]["max_effort"]
    tight_percent = catalog.routing.tight_percent
    excluded_family = controller.family
    delegate = task == DELEGATE_TASK
    base_meta = {
        "needs_unsandboxed_dispatch": common.needs_unsandboxed_dispatch,
        "fallback": None,
        "catalog": {"updated": catalog.updated, "local_overrides": catalog.local_overrides},
    }

    cell = catalog.find_cell(task, level)
    if cell is None:
        if delegate:
            return _delegate_result(base_meta, warnings, [f"目錄缺少 {task}.{level} 規則"])
        return _legacy_defaults(
            common, task, mode, excluded_family=excluded_family, catalog=catalog,
            warnings=[*warnings, f"目錄缺少 {task}.{level} 規則，已退回預設"],
        )

    cell_picks = cell.picks
    if force_effort is not None:
        cell_picks = tuple(PickSpec(model=p.model, effort=force_effort, option3=p.option3) for p in cell.picks)

    def with_mode_hint(result):
        if suggest_mode and not delegate:
            other_mode = "bundle" if mode == "worktree" else "worktree"
            try:
                alternative = _route_normal(
                    common, catalog, task=task, level=level, mode=other_mode, controller=controller,
                    refresh=refresh, verbose=False, now=now, warnings=warnings,
                    force_effort=force_effort, overall_timeout=overall_timeout, suggest_mode=False,
                )
            except Exception:
                # A best-effort hint must preserve the requested mode's original result.
                return result
            worker = alternative.get("recommended")
            if alternative["ok"] and alternative["card"] and worker is not None:
                result["reasons"].append(
                    f"改用 --mode {other_mode} 可用 {worker['adapter']}（{worker['display']}）"
                )
        return result

    skipped = []
    cell_candidates = _expand_picks(catalog, cell_picks, config)
    if delegate:
        static_cell = list(_delegate_candidates(
            common, cell_candidates, excluded_family=excluded_family, max_effort=max_effort, skipped=skipped,
        ))
    else:
        static_cell = [
            c for c in cell_candidates
            if _passes_static(c, config=config, mode=mode, excluded_family=excluded_family,
                              max_effort=max_effort, skipped=skipped)
        ]

    # Gather all option3 picks that could be considered so queries happen in one minimal parallel batch.
    possible_opt3_picks = []
    if not delegate:
        for pick in cell_picks:
            possible_opt3_picks.extend(pick.option3)
        possible_opt3_picks.extend(catalog.option3.get("save", ()))
        possible_opt3_picks.extend(catalog.option3.get("upgrade", ()))
    static_opt3 = [
        c for c in _expand_picks(catalog, possible_opt3_picks, config)
        if _passes_static(c, config=config, mode=mode, excluded_family=excluded_family, max_effort=max_effort)
    ]

    if not static_cell:
        if cell.local_override and cell_candidates and all(
            not adapter_enabled(config, c.route.adapter) for c in cell_candidates
        ):
            warnings = [*warnings, "本機目錄的候選都需要已停用的 Adapter"]
        out = {
            **base_meta, "ok": False, "card": False,
            "reasons": [f"沒有符合條件的 Worker 候選（task={task}, level={level}, mode={mode}, "
                        f"controller={excluded_family or 'other'}）"],
            "recommended": None, "alternate": None, "note": None, "note_data": None,
            "warnings": list(warnings),
        }
        if delegate and skipped:
            reasons = list(dict.fromkeys(row["reason"] for row in skipped))
            out["reasons"] = [DELEGATE_SAME_FAMILY] if DELEGATE_SAME_FAMILY in reasons else reasons
        if verbose:
            out.update(_verbose_payload({}, {}, skipped, config))
        return with_mode_hint(out)

    # Only query adapters and quota pools actually needed after static filtering (spec §5.2 & §9.1).
    needed_adapters = [c.route.adapter for c in (*static_cell, *static_opt3)]
    needed_pools = [c.route.quota for c in (*static_cell, *static_opt3)]
    if delegate:
        # Live quota probes may update the cache; write-task routing only reads existing snapshots.
        adapter_reports, detected, quota_warnings = {}, {}, []
        quota_states = worker_snapshots(config, catalog, needed_pools, now=now)
    else:
        adapter_reports, detected, quota_states, quota_warnings = _parallel_probe(
            config, catalog, needed_adapters, needed_pools,
            repo_root=common.repo_root, refresh=refresh, now=now, overall_timeout=overall_timeout,
            api_models=tuple(c.model_id for c in (*static_cell, *static_opt3) if c.provider is not None),
        )
    all_warnings = list(dict.fromkeys([*warnings, *quota_warnings, *_billing_warnings((*static_cell, *static_opt3))]))

    def route_ready(candidate):
        report = adapter_reports[candidate.check_target]
        if not report.ok:
            skipped.append({"model": candidate.model.key, "adapter": candidate.route.adapter,
                            "effort": candidate.effort,
                            "reason": "; ".join(report.reasons)})
            return False
        reasons = _provider_reasons(candidate, report)
        if candidate.provider is not None and (refused := _refused_override_reason(
            catalog, candidate.model_id, adapter_hint="openai-api", config=config
        )):
            reasons = (*reasons, refused)
        if reasons:
            skipped.append({"model": candidate.model.key, "adapter": candidate.route.adapter,
                            "effort": candidate.effort, "reason": "; ".join(reasons)})
            return False
        rec = detected.get(candidate.route.adapter)
        if rec is not None and rec.route_model_status(candidate.route, candidate.effort, **(
                {"config": config, "provider": candidate.provider.name if candidate.provider else None}
                if candidate.route.adapter == "openai-api" else {})) == "missing":
            skipped.append({"model": candidate.model.key, "adapter": candidate.route.adapter,
                            "effort": candidate.effort, "reason": "not_in_account_models"})
            return False
        return True

    def q_state_of(candidate):
        return _eval_quota(
            quota_states, candidate.route.quota, model_hint=candidate.model.key,
            tight_percent=tight_percent, now=now,
        )[0]

    def usable(candidate):
        report = adapter_reports[candidate.check_target]
        if not report.ok or _provider_reasons(candidate, report):
            return False
        if candidate.provider is not None and _refused_override_reason(
            catalog, candidate.model_id, adapter_hint="openai-api", config=config
        ):
            return False
        rec = detected.get(candidate.route.adapter)
        if rec is not None and rec.route_model_status(candidate.route, candidate.effort, **(
                {"config": config, "provider": candidate.provider.name if candidate.provider else None}
                if candidate.route.adapter == "openai-api" else {})) == "missing":
            return False
        return q_state_of(candidate) not in ("exhausted", "cooling")

    ready_cell = static_cell if delegate else [c for c in static_cell if route_ready(c)]
    top_unconstrained = ready_cell[0] if ready_cell else None

    # First usable route per pick (e.g. Claude: claude-print before agy-print).
    ranked = []
    seen_pick = set()
    for candidate in ready_cell:
        if candidate.pick_index in seen_pick:
            continue
        qstate = q_state_of(candidate)
        if qstate in ("exhausted", "cooling"):
            skipped.append({"model": candidate.model.key, "adapter": candidate.route.adapter,
                            "effort": candidate.effort, "reason": f"quota:{qstate}"})
            continue
        seen_pick.add(candidate.pick_index)
        ranked.append(candidate)

    # Rule 3 (non-tight before tight) and Rule 6 (subscription before non-subscription).
    def rank_key(candidate):
        non_sub = 0 if candidate.billing == "subscription" else 1
        is_tight = 1 if q_state_of(candidate) == "tight" else 0
        return (non_sub, is_tight)

    ranked_ordered = sorted(ranked, key=rank_key)
    option2 = ranked_ordered[0] if ranked_ordered else None

    if option2 is None:
        if ready_cell:
            summary = _quota_summary_text([c.route.quota for c in ready_cell], quota_states,
                                          tight_percent=tight_percent, now=now)
            out = {
                **base_meta, "ok": not delegate, "card": False,
                "reasons": [f"目前可用的 Worker 都在冷卻或額度已用完：{summary}"],
                "recommended": None, "alternate": None, "note": None, "note_data": None,
                "warnings": all_warnings,
            }
        else:
            top_candidate = static_cell[0]
            top_report = adapter_reports[top_candidate.check_target]
            top_reasons = list(top_report.reasons or _provider_reasons(top_candidate, top_report))
            if not top_reasons:
                top_reasons = ["帳號可用的模型清單中沒有符合這個任務的候選模型"]
            out = {
                **base_meta, "ok": False, "card": False, "reasons": top_reasons,
                "recommended": None, "alternate": None, "note": None, "note_data": None,
                "warnings": all_warnings,
            }
        if verbose:
            out.update(_verbose_payload(detected, quota_states, skipped, config))
        return with_mode_hint(out)

    # Option 3 selection (§5.2 & §5.3 & Appendix C D7).
    option3 = None
    option3_purpose = None
    lists = []
    if not delegate:
        if option2.pick.option3:
            lists.append(("other_family", option2.pick.option3))
        purpose = "save" if option2.model.cost == "premium" else "upgrade"
        lists.append((purpose, catalog.option3.get(purpose, ())))

    for cand_purpose, picks in lists:
        pool_candidates = [
            c for c in _expand_picks(catalog, picks, config)
            if _passes_static(c, config=config, mode=mode, excluded_family=excluded_family, max_effort=max_effort)
            and usable(c)
            and not (c.model.key == option2.model.key and c.effort == option2.effort)
        ]
        # First usable route per pick, preferring non-tight over tight.
        deduped = []
        seen_p = set()
        for c in pool_candidates:
            if c.pick_index not in seen_p:
                seen_p.add(c.pick_index)
                deduped.append(c)
        deduped.sort(key=lambda c: 1 if q_state_of(c) == "tight" else 0)
        if deduped:
            option3 = deduped[0]
            option3_purpose = cand_purpose
            break

    note, note_data = _build_note(option2, top_unconstrained, quota_states,
                                  tight_percent=tight_percent, now=now)
    out = {
        **base_meta, "ok": True, "card": True, "reasons": [],
        "recommended": _recommended_dict(option2),
        **({"worker_pool": option2.route.quota} if delegate else {}),
        "alternate": _alternate_dict(option3, option3_purpose) if option3 is not None else None,
        "note": note, "note_data": note_data, "warnings": all_warnings,
    }
    if verbose:
        out.update(_verbose_payload(detected, quota_states, skipped, config))
    return out


def route_inputs(repo, config_path, controller, repo_catalog_path=None):
    """Use one catalog snapshot for controller resolution and Worker selection."""
    identity = resolve_controller(controller)
    common = common_checks(repo, config_path)
    catalog, warnings = None, []
    if identity.source == "unknown":
        local = local_catalog_path(common.config) if common.config else None
        try:
            catalog, warnings = load_catalog(local_path=local, repo_path=repo_catalog_path)
        except Exception as exc:
            warnings = [f"模型目錄無法載入：{type(exc).__name__}: {exc}"]
        identity = resolve_controller(controller, catalog)
    return identity, common, catalog, warnings


def route(repo, *, task, level, mode, controller, config_path=None, override=None, effort=None,
          card_effort=None, adapter=None, refresh=False, verbose=False, now=None, repo_catalog_path=None,
          overall_timeout=OVERALL_TIMEOUT_SECONDS, _inputs=None):
    """Run pre-card feasibility checks, model detection, quota lookup, and option 2/3 selection (spec §5-6)."""
    moment = now or datetime.now(UTC)
    controller, common, catalog, warnings = _inputs or route_inputs(repo, config_path, controller, repo_catalog_path)
    excluded_family = controller.family
    delegate = task == DELEGATE_TASK

    def add_t4(result):
        if delegate:
            worker = result["recommended"]
            result["t4"] = evaluate_t4(common.config, catalog, excluded_family, result.pop("worker_pool", None),
                                       now=moment, worker_model=worker["model"] if worker else None)
            if worker is None:
                result["t4"]["reasons"].extend(result["reasons"])
        return result

    if controller.source == "unknown":
        result = _delegate_result({
            "needs_unsandboxed_dispatch": common.needs_unsandboxed_dispatch,
            "fallback": None, "catalog": {"updated": catalog.updated if catalog else None,
                                           "local_overrides": bool(catalog and catalog.local_overrides)},
        }, warnings, [UNKNOWN_CONTROLLER])
        if delegate:
            result.update(template=DELEGATE_TEMPLATE, workspace_format="directory-v1")
            result["t4"] = dict(eligible=False, reasons=[UNKNOWN_CONTROLLER])
        return result

    if delegate and mode != "worktree":
        return add_t4(_delegate_result({
            "template": DELEGATE_TEMPLATE, "needs_unsandboxed_dispatch": common.needs_unsandboxed_dispatch,
            "fallback": None, "catalog": {"updated": None, "local_overrides": False},
        }, [], ["委派實作只支援 --mode worktree（無 Git 的 directory-v1 快照），不支援 bundle"]))
    if not common.ok:
        return add_t4({
            "ok": False, "card": False, "reasons": list(common.reasons),
            "recommended": None, "alternate": None, "note": None, "note_data": None,
            "needs_unsandboxed_dispatch": common.needs_unsandboxed_dispatch,
            "fallback": None, "warnings": [],
            "catalog": {"updated": None, "local_overrides": False},
        })

    def finish(result):
        if delegate:
            result.update(template=DELEGATE_TEMPLATE, workspace_format="directory-v1")
        # API-disabled JSON must retain its exact pre-4a-2 shape.
        if adapter_enabled(common.config, "openai-api"):
            for key in ("recommended", "alternate"):
                candidate = result.get(key)
                if candidate is not None:
                    candidate.setdefault("billing", "subscription")
                    candidate.setdefault("billing_notice", None)
        return add_t4(result)

    def reject_without_catalog(warnings, reason):
        return finish(_delegate_result({
            "needs_unsandboxed_dispatch": common.needs_unsandboxed_dispatch,
            "fallback": None, "catalog": {"updated": None, "local_overrides": False},
        }, warnings, [reason]))

    try:
        if controller.source == "legacy":
            catalog, warnings = load_catalog(local_path=local_catalog_path(common.config), repo_path=repo_catalog_path)
        if catalog is None:
            if delegate and override is not None:
                return reject_without_catalog(warnings, "此 Worker 無法寫入：目錄無法載入，無法確認手打模型")
            return finish(_legacy_defaults(common, task, mode, excluded_family=excluded_family, warnings=warnings,
                                           now=moment))
        if not delegate:
            exclude_roots = (common.repo_root,) if common.repo_root else ()
            drift_warnings = cached_cli_version_warnings(common.config, catalog, exclude_roots=exclude_roots)
            warnings = list(dict.fromkeys([*warnings, *drift_warnings]))
        if override is not None:
            return finish(_route_override(
                common, catalog, task=task, level=level, mode=mode, controller=controller,
                override=override, effort=effort, card_effort=card_effort, adapter_hint=adapter,
                refresh=refresh, verbose=verbose, now=moment, warnings=warnings,
                overall_timeout=overall_timeout,
            ))
        return finish(_route_normal(
            common, catalog, task=task, level=level, mode=mode, controller=controller,
            refresh=refresh, verbose=verbose, now=moment, warnings=warnings,
            overall_timeout=overall_timeout,
        ))
    except Exception as exc:
        if delegate:
            return reject_without_catalog([], f"無法確認委派實作路線：{type(exc).__name__}: {exc}")
        return finish(_legacy_defaults(
            common, task, mode, excluded_family=excluded_family, catalog=catalog,
            warnings=[f"路由發生非預期錯誤，已退回本機預設設定：{type(exc).__name__}: {exc}"],
        ))
