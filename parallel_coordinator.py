"""Round-wide discovery, review and delivery coordination under the normal run lock."""
from concurrent.futures import ThreadPoolExecutor, as_completed
from contextvars import copy_context
from copy import deepcopy
from datetime import datetime
import json
from threading import Event
from time import time
from urllib.parse import urlsplit

from browser import BrowserError, display_name_key, review_fingerprint, same_reviewed_job
import full_jd
import parallel_lanes
import source_lifecycle
from round_plan import recommendation_keys, recommendation_replacements_left, reserve_recommendation, source_query
import tiers
from storage import check_stop_requested, read_json


LOCAL_STOPS = parallel_lanes.LOCAL_STOPS | {"incomplete_jd", "stale_job", "job_identity_unverified", "page_timeout"}
DETAIL_STALL = "detail_load_stalled"
DETAIL_STALL_LIMIT = "detail_replacement_exhausted"
REPLACEABLE_STALLS = {"coverage_unverified", "empty_list", DETAIL_STALL}
DETAIL_FAILURES_PER_SOURCE = 3


def enabled(state):
    plan = state.get("round_plan", {})
    return "subagent_count" in plan or plan.get("parallel_pages", 1) > 1


def next_step(state, *, flow=None):
    phase = state.get("phase")
    if state.get("subagent_wave"):
        if state.get("inflight"):
            return "reconcile"
        if phase == "halted":
            return "subagent-cancel"
        if state.get("jd_batch_stage") == "stream" and phase in {"queue", "decide"}:
            return None
        from subagent_coordinator import next_step as native_step
        return native_step(state)
    if state.get("round_plan", {}).get("subagent_count") and phase not in {"halted", "finished"}:
        if phase == "parallel_discovery" or (phase == "queue" and state["cross_page"].get("retry")):
            return "subagent-dispatch"
    if phase == "parallel_discovery":
        return "parallel-discover"
    if phase == "parallel_wait":
        if _replacement_parents(state) or _capacity_waiters(state):
            return "subagent-dispatch" if state["round_plan"].get("subagent_count") else "parallel-discover"
        if _rotation_parents(state, flow=flow):
            return "recheck-source-slots"
        if state["cross_page"].get("recommendation_only"):
            stalled = [lane for lane in state["parallel"]["lanes"].values()
                       if lane.get("status") == "parked" and not (lane.get("target") or {}).get("released")]
            if stalled and all(lane.get("code") in {DETAIL_STALL, DETAIL_STALL_LIMIT, "page_limit_reached"}
                               for lane in stalled) and any(lane.get("code") in {DETAIL_STALL, DETAIL_STALL_LIMIT}
                                                           for lane in stalled):
                # No loop on an unchanged, repeatedly unfilled detail surface.
                return None
            return "revisit-source"
        if state["cross_page"].get("deferred_keywords"):
            return "revisit-source / set-keywords" if tiers.adaptive(state) else "revisit-source"
        return "set-keywords / seal-discovery"
    return None


def source_yields(state):
    """Report retrieval evidence. Only committed reviews count as matches."""
    lanes = state.get("parallel", {}).get("lanes", {})
    if not lanes:
        return []
    plan = state["cross_page"]
    owners = {}
    for lane in lanes.values():
        for key in set(lane.get("seen_ids", ())):
            owners[key] = owners.get(key, 0) + 1
    results = {kw: {"keyword": kw, "seen": len(lane.get("seen_ids", ())),
                    "overlap_ids": sum(owners[k] > 1 for k in set(lane.get("seen_ids", ()))),
                    "reviewed": 0, "tier_matches": dict.fromkeys(plan["tiers"], 0)}
               for kw, lane in lanes.items()}
    employers = {kw: set() for kw in lanes}
    for key, review in state.get("jd_reviews", {}).items():
        source = review.get("review_source") or {}
        kw = source.get("keyword")
        if kw not in results or key in plan["conflicts"] or review.get("status") not in {"approved", "rejected", "duplicate"}:
            continue
        results[kw]["reviewed"] += 1
        employer = (source.get("job") or {}).get("company")
        if employer:
            employers[kw].add(employer)
        candidate = plan["candidates"].get(key)
        if candidate:
            results[kw]["tier_matches"][candidate["tier"]] += 1
    for kw, row in results.items():
        row["distinct_reviewed_employers"] = len(employers[kw])
        held = lanes[kw].get("stale_buffer", {}).get("held")
        if held:
            row["waiting_for_resighting"] = len(held)
        if "reader_events" in lanes[kw]:
            row["reader_events"] = dict(lanes[kw]["reader_events"])
    return list(results.values())


def summary(state, *, flow=None):
    pool = state.get("parallel", {})
    native = {}
    if state["round_plan"].get("subagent_count"):
        wave = state.get("subagent_wave") or {}
        native = {"subagent_count": state["round_plan"]["subagent_count"],
                  "agents": dict(pool.get("registered_agents") or pool.get("agents", {})), "wave_id": wave.get("id"),
                  "assigned_slots": [t["slot"] for t in wave.get("tickets", [])],
                  "draining": wave.get("draining")}
    if (state["cross_page"].get("recommendation_only") or len(recommendation_keys(state["round_plan"])) > 1):
        from insights import recommendation_coverage
        native["recommendation_coverage"] = recommendation_coverage(state)
    scope = state["cross_page"]
    if scope.get("recommendation_only"):
        from insights import recommendation_rotation
        native["recommendation_rotation"] = recommendation_rotation(state)
        recheck = _rotation_parents(state, flow=flow)
        if recheck:
            native["source_slot_recheck"] = {"step":"recheck-source-slots","retired_tab_ids":sorted(recheck)}
    return {**native, "parallel_pages": state["round_plan"]["parallel_pages"],
            "safety_incidents": list(_incidents(pool)),
            "pending_review_ids": list(pool.get("pending_reviews", {})),
            "source_yields": source_yields(state),
            "sources": [{"keyword": kw, "status": lane["status"], "reason": lane.get("reason"),
                         "tab_id": (lane.get("target") or {}).get("tab_id"),
                         "tab_binding": ("unbound" if not lane.get("target") else "released"
                                         if lane["target"].get("released") else "saved_not_live_checked"),
                         "seen": len(lane.get("seen_ids", [])), "pending_cards": len(lane.get("pending", []))}
                        for kw, lane in pool.get("lanes", {}).items()]}


def _result(flow):
    result = {"next": flow.next_step(), "phase": flow.s["phase"], "parallel": summary(flow.s, flow=flow),
              **flow.target_progress()}
    if flow.s["phase"] == "judgment":
        result.update(flow.read_output())
    return result


def begin(flow):
    s = flow.s
    target = dict(s["target_page"])
    keyword = target.get("keyword") or ""
    target["borrowed"] = s.get("borrowed_tab") == target["tab_id"]
    s["parallel"] = {"lanes": {keyword: {"keyword": keyword, "target": target, "status": "active",
                                          "number": full_jd.page_number(s)}},
                     "pending_reviews": {}}
    for other, saved in s.pop("parallel_bootstrap_deferred", {}).items():
        if other == keyword:
            continue
        s["page"]["pages_processed"] += 1
        lane = dict(saved, keyword=other, number=s["page"]["pages_processed"])
        s["parallel"]["lanes"][other] = lane
        _park(flow, lane, saved["code"], saved["reason"])
    s.update(phase="parallel_discovery", jd_batch_stage=None)
    flow.save()
    return _result(flow)


def _params(flow, lane):
    s = flow.s
    kept = s.get("archived_receipt_hold")
    return dict(profile=flow.profile, plan=s["round_plan"], filters=flow.page_filters(lane["keyword"]),
                account=s["account_name"], daemon_url=flow.args.daemon_url, protected_tabs=(kept["tab_id"],) if kept else (),
                session=s["bridge_session"], round_id=s["round_id"])


def _sources(state):
    plan = state["cross_page"]
    recs = recommendation_keys(plan)
    if plan.get("recommendation_only") or state["round_plan"].get("cross_page_priority", {}).get("recommendation_only"):
        return recs
    sources = list(plan["keywords"])
    if tiers.adaptive(state):
        sources.extend(recs)
    else:
        sources[:0] = recs
    return sources


def _deferred_audit_receipt(state, key, row, case):
    """Bind an audit already completed for this exact candidate and original source."""
    import execution_roles as roles
    grant = state.get("execution_grant") or {}
    plan = state.get("cross_page") or {}
    review = state.get("jd_reviews", {}).get(key) or {}
    origin = review.get("review_source") or {}
    source_id = (row or {}).get("source_tab_id")
    sources = {**state.get("superseded_source_tabs", {}), **state.get("source_tabs", {})}
    source = sources.get(str(source_id)) or {}
    account, bridge = state.get("account_name"), state.get("bridge_session")
    reader, wave = review.get("agent_id"), review.get("wave_id")
    verdict = case.get("verdict")
    if (not row or row.get("status") != "ready" or type(source_id) is not int or source_id <= 0
            or not account or not bridge or not state.get("round_id") or not state.get("session_id")
            or not roles.operational(state) or grant.get("authority_model") != "workflow_only"
            or grant.get("round_id") != state["round_id"]
            or grant.get("session_id") != state["session_id"] or not reader or not wave
            or reader in roles.role_ids(state) or review.get("status") != "approved"
            or review.get("jobId") != key or row.get("job", {}).get("jobId") != key
            or (row.get("jd") or {}).get("jobId") != key or not (row.get("jd") or {}).get("jd_text")
            or (row.get("decision") or {}).get("decision") != "APPROVE"
            or (row.get("decision") or {}).get("tier") != row.get("tier")
            or row.get("tier") not in plan.get("tiers", ())
            or source.get("tab_id") != source_id or source.get("borrowed") is not False
            or source.get("created_in_round") != state["round_id"] or source.get("session") != bridge
            or not source.get("url") or "keyword" not in source
            or any(item.get("source_tab_id") != source_id or item.get("source_url") != source["url"]
                   for item in (row, row["job"], review, origin))
            or any(item.get("account_name") != account or item.get("bridge_session") != bridge
                   or "keyword" not in item or (item["keyword"] or "") != (source["keyword"] or "")
                   for item in (row, origin))
            or not case.get("request") or not case.get("auditor_id")
            or case["auditor_id"] != (grant.get("auditor") or {}).get("agent_id")
            or verdict not in {"APPROVE", "HOLD", "REJECT"}
            or case.get("tier") != (row["tier"] if verdict == "APPROVE" else None)
            or not isinstance(case.get("reason"), str) or not case["reason"].strip()
            or case.get("fingerprint") != roles._candidate_fingerprint(state, key, row, reader, wave)
            or case.get("digest") != roles._public_audit_digest(case)):
        return None
    return {"request":case["request"], "digest":case["digest"], "source_tab_id":source_id}


def _defer_logged(flow, key, hold, tier):
    """Older checkpoints need the exact native deferral event as corroboration."""
    # Existing audit requests can have been recorded long before the source retires.
    # Match the native event and current session, never historical eligibility.
    try:
        with (flow.root / "run.jsonl").open(encoding="utf-8") as log:
            entries = (json.loads(line) for line in log
                       if key in line and "delivery_deferred_for_discovery" in line)
            rows = [r for r in entries if r.get("event") == "delivery_deferred_for_discovery"
                    and r.get("session_id") == flow.s["session_id"] and r.get("jobId") == key]
    except (OSError, UnicodeError, ValueError, AttributeError):
        return False
    return (len(rows) == 1 and rows[0].get("tier") == tier
            and all(k in rows[0] and rows[0][k] == hold[k] for k in ("kind", "keyword", "reason")))


def _released_deferred_audit(flow, state, key, row, case):
    # This is only a page-dependency classification, not a witness substitution,
    # eligibility decision, or permission to retry a delivery.
    plan = state.get("cross_page") or {}
    hold = plan.get("refill_deferred", {}).get(key) or {}
    if (flow is None or not plan.get("recommendation_only")
            or not (plan.get("static_quota") or {}).get("protected_tiers")
            or hold.get("kind") not in {"priority_hold", "quota_hold"}
            or "keyword" not in hold or hold["keyword"] is not None
            or not isinstance(hold.get("reason"), str) or not hold["reason"].strip()
            or not row or row.get("tier") in plan["static_quota"]["protected_tiers"]
            or state.get("inflight") or state.get("parallel", {}).get("pending_reviews")
            or plan.get("retry") or plan.get("early_delivery") or state.get("drain_approved")
            or key in state.get("jd_batch_reviews", {}) or key in plan.get("unread", {})
            or any(j.get("jobId") == key for j in state.get("queue", ()))
            or read_json(flow.root / "batch_delivery_stop.json")):
        return False
    if (flow.ledger.get_operation(tiers.operation_id(state,key))
            or flow.ledger.delivery_blocks(state,(key,))):
        return False
    if "audit_receipt" in hold and hold["audit_receipt"] is None:
        from audit_duplicates import verified_duplicate_deferral
        return verified_duplicate_deferral(flow,state,key,row,case,hold)
    receipt = _deferred_audit_receipt(state, key, row, case)
    if not receipt:
        return False
    if "audit_receipt" in hold:
        return hold["audit_receipt"] == receipt
    return _defer_logged(flow,key,hold,row["tier"])


def _closed_audit_case(state,case):
    import execution_roles as roles
    if case.get("verdict") not in {"APPROVE","HOLD","REJECT"}:
        return False
    try:
        if case.get("auditor_id") != roles._bound(state)["auditor"]["agent_id"]:
            return False
        if roles.operational(state):
            return bool(case.get("digest") == roles._public_audit_digest(case) and roles._witnessed(state,case))
        return not case.get("digest")
    except (roles.ExecutionDenied,KeyError,TypeError):
        return False


def _rotation_audit_tabs(state, *, flow=None):
    """An unsettled audit still owns its exact source, even across a retry."""
    pending = set()
    candidates = state.get("cross_page", {}).get("candidates", {})
    for key, case in state.get("execution_audits", {}).items():
        if not case.get("request") or _closed_audit_case(state,case):
            continue
        row = candidates.get(key)
        if row and row.get("status") in {"confirmed", "previously_contacted", "contact_unverified"}:
            continue
        if _released_deferred_audit(flow, state, key, row, case):
            continue
        if not row or type(row.get("source_tab_id")) is not int:
            return None
        pending.add(row["source_tab_id"])
    return pending


def _rotation_parents(s, *, flow=None):
    """Only settled recommendation readers with a durable, capacity-blocked successor."""
    plan, lanes = s.get("cross_page") or {}, s.get("parallel", {}).get("lanes", {})
    wave = s.get("subagent_wave") or {}
    if (not plan.get("recommendation_only") or s.get("phase") not in {"parallel_wait", "parallel_discovery"}
            or wave.get("draining") or wave.get("waiting_for_delivery_slot")
            or s.get("inflight") or s.get("pending_revision")
            or s.get("pending_page") or s.get("reopening_sources") or s.get("serial_safety_incident")
            or s.get("revision_cleanup_incident") or s.get("ending_incidents") or s.get("target_met")
            or s.get("drain_approved") or plan.get("retry") or plan.get("early_delivery")
            or s.get("parallel", {}).get("pending_reviews") or _incidents(s.get("parallel", {}))):
        return {}
    task, session = s.get("round_id"), s.get("bridge_session")
    if not task or not session or not s.get("account_name"):
        return {}
    result = {}
    protected = source_lifecycle._dependencies(s)
    leases = wave.get("tickets", ())
    live_keys = {t.get("keyword") for t in leases}
    live_slots = {t.get("slot") for t in leases}
    audits = _rotation_audit_tabs(s, flow=flow)
    if audits is None:
        return {}  # Unsettled audit without attributable source; don't release anything.
    protected.update(audits)
    for key, successor in plan.get("recommendation_successors", {}).items():
        lane, new = lanes.get(key, {}), lanes.get(successor, {})
        target = lane.get("target") or {}
        tid = target.get("tab_id")
        registered = s.get("source_tabs", {}).get(str(tid)) or {}
        if (lane.get("status") != "parked" or lane.get("code") not in REPLACEABLE_STALLS
                or new.get("status") != "parked" or new.get("code") != "page_limit_reached"
                or type(tid) is not int or tid <= 0 or tid in protected or target.get("released")
                or key in live_keys or successor in live_keys
                or (lane.get("agent_slot") is not None and (lane["agent_slot"] in live_slots
                    or new.get("agent_slot") != lane["agent_slot"]))
                or lane.get("account_name") != s["account_name"]
                or new.get("target") or any(x.get("opening") or x.get("pending_filter") for x in (lane, new))
                or registered.get("released") or target.get("created_in_round") != task
                or target.get("session") != session or not target.get("url") or target.get("borrowed") is not False
                or (target.get("keyword") or "") != key or any(registered.get(k) != target.get(k)
                    for k in ("tab_id","session","url","keyword","created_in_round","borrowed"))):
            continue
        result[tid] = (key, successor)
    return result


def _slot_snapshot(driver, work, *, after_finish=False):
    """Two independent session + browser observations; no DOM or tab selection."""
    snapshots, stamps = [], []
    for action in ("list_tabs", "list_browser_tabs") * 2:
        reply = driver._command(action, passive=True)
        rows = reply.get("tabs")
        if (reply.get("success") is False or not isinstance(rows, list) or
                any(not isinstance(r, dict) or type(r.get("tabId")) is not int or r["tabId"] <= 0
                    for r in rows) or len({r["tabId"] for r in rows}) != len(rows)):
            raise BrowserError("bridge_error", "标签清单不完整，未释放名额。")
        if action == "list_tabs":
            stamps.append(reply.get("workId"))
            if not after_finish and stamps[-1] != work:
                raise BrowserError("stale_page", "原浏览器工作段无法核实，未释放名额。")
        driver._check_challenge_urls([r for r in rows if (r.get("active") is True or
            action == "list_tabs" and r.get("borrowed") is False) and
            (urlsplit(r.get("url") or "").hostname or "").split(".")[-2:] == ["zhipin", "com"]])
        snapshots.append({r["tabId"]: r for r in rows})
    if (stamps[0] != stamps[1] or not set(snapshots[0]) <= set(snapshots[1])
            or not set(snapshots[2]) <= set(snapshots[3])):
        raise BrowserError("bridge_error", "复核时工作段或标签清单有变化，未释放名额。")
    return snapshots, stamps[0]


def _match_source(driver, snapshots, tid, url):
    rows = [group.get(tid) or {} for group in snapshots]
    key = driver._page_key(url)
    return (key and all(driver._page_key(r.get("url")) == key and type(r.get("active")) is bool for r in rows)
            and all(r.get("borrowed") is False for r in rows[::2]))


def _failed_source_preparation(flow, driver, work):
    """Only one never-bound successor can be discarded, never used as an account witness."""
    s, pool = flow.s, flow.s["parallel"]
    if (not driver.lifecycle or driver.session != s.get("bridge_session") or not work
            or work != s.get("work_id") or pool.get("slot_chat_handoff")
            or source_lifecycle.archived_page_occupies_slot(s)
            or flow.ledger.unresolved_round_attempts(s.get("round_id"))):
        return None
    openings, partials = source_lifecycle._preparations(s)
    openings, partials = [r for r in openings if r], [r for r in partials if r]
    if len(openings) != 1 or len(partials) != 1:
        return None
    opening, pending = openings[0], partials[0]
    key = next((k for k, lane in pool["lanes"].items()
                if lane.get("opening") is opening and lane.get("pending_filter") is pending), None)
    parents = s.get("cross_page", {}).get("recommendation_successors", {})
    owners = [k for k, successor in parents.items() if successor == key]
    if key is None or len(owners) != 1 or key not in recommendation_keys(s["cross_page"]):
        return None
    lane = pool["lanes"][key]
    previous = (pool["lanes"].get(owners[0]) or {}).get("target") or {}
    tab = parallel_lanes.pending_owned_filter_tab(lane, session=driver.session, round_id=s.get("round_id"),
                                                  account=s.get("account_name"))
    before = opening.get("before")
    if (not tab or lane.get("status") != "parked" or lane.get("code") != "account_unverified"
            or lane.get("account_name") != s.get("account_name") or lane.get("pending") or lane.get("incident_tab")
            or lane.get("same_tab_filter_retry") or lane.get("reopen_after_challenge")
            or type(lane.get("agent_slot")) is not int
            or not previous.get("released") or previous.get("created_in_round") != s["round_id"]
            or previous.get("session") != driver.session or previous.get("borrowed") is not False
            or previous != s.get("source_tabs", {}).get(str(previous.get("tab_id")))
            or not isinstance(before, list) or any(type(i) is not int or i <= 0 for i in before)
            or len(before) != len(set(before)) or tab in before
            or str(tab) in s.get("source_tabs", {}) or str(tab) in s.get("superseded_source_tabs", {})
            or (s.get("target_page") or {}).get("tab_id") == tab or s.get("tab_id") == tab
            or tab in source_lifecycle._dependencies(s)
            or pending.get("city_transition") or not pending.get("applied_filters")
            or pending.get("applied_filters") != flow.page_filters(key)):
        return None
    try:
        if parallel_lanes._route(driver, opening["url"], None) != opening["url"]:
            return None
    except BrowserError:
        return None
    return {"keyword":key, "tab_id":tab, "opening":deepcopy(opening), "filter":deepcopy(pending)}


def _unbound_segment_witness(flow, abandoned, parents, snapshots, driver):
    """Finish may protect a late keep; an unbound tab never proves the account."""
    if not parents:
        return False
    s = flow.s
    tab = abandoned["tab_id"]
    if (not _match_source(driver, snapshots, tab, abandoned["opening"]["url"])
            or any((rows.get(t) or {}).get("active") is not False or (rows.get(t) or {}).get("keep")
                   for rows in snapshots for t in set(parents) | {tab})):
        return False
    for tid, (key, _) in parents.items():
        lane = s["parallel"]["lanes"][key]
        if (lane.get("account_name") != s.get("account_name")
                or lane.get("bound_work_id") != s.get("work_id")
                or lane.get("agent_slot") == s["parallel"]["lanes"][abandoned["keyword"]].get("agent_slot")
                or not _match_source(driver, snapshots, tid, s["source_tabs"][str(tid)]["url"])):
            return False
    return True


def _release_failed_preparation(flow, driver, work, stamp, intent, observed):
    marker = intent.get("failed_preparation")
    if (not marker or intent.get("acknowledged") is not True
            or not stamp or stamp == work
            or marker["tab_id"] not in intent.get("closed", ())
            or marker["tab_id"] in observed or _failed_source_preparation(flow, driver, work) != marker):
        return None
    s, key = flow.s, marker["keyword"]
    lane = s["parallel"]["lanes"][key]
    history = lane.setdefault("failed_openings_closed", [])
    history.append({"work":work, "post_work":stamp, **marker})
    lane.pop("opening")
    lane.pop("pending_filter")
    if len(history) == 1:
        _park(flow, lane, "page_limit_reached", "原半配置任务页确认关闭，空出后最多正常重新绑定一次。")
        lane["waiting_page_count"] = s["round_plan"]["parallel_pages"]
    flow.log("verified_failed_source_preparation_closed", keyword=key, tab_id=marker["tab_id"])
    return marker["tab_id"]


def _retired_rotation_sources(flow, parents, work):
    """Extra group-cleanup members, never replacement parents or spare source grants."""
    s, pool = flow.s, flow.s["parallel"]
    plan = s["cross_page"]
    if (not parents or not plan.get("recommendation_only") or not work or s.get("work_id") != work
            or "recommendation_replacement_limit" in plan or not s.get("account_name")
            or not s.get("round_id") or not s.get("bridge_session")
            or flow.ledger.unresolved_round_attempts(s["round_id"])):
        return {}
    successors = plan.get("recommendation_successors", {})
    lanes = pool["lanes"]
    retired = {}
    used_slots = {lanes[key].get("agent_slot") for key, _ in parents.values()}
    for key in recommendation_keys(plan)[plan.get("recommendation_pages", 1):]:
        origins = [k for k, child in successors.items() if key == child]
        if len(origins) != 1 or key in successors:
            continue
        lane = lanes.get(key) or {}
        target = lane.get("target") or {}
        tid, slot = target.get("tab_id"), lane.get("agent_slot")
        origin_lane = lanes.get(origins[0]) or {}
        previous = origin_lane.get("target") or {}
        if (lane.get("status") != "parked" or lane.get("code") != "coverage_unverified"
                or type(lane.get("global_new_count")) is not int or lane["global_new_count"] != 0
                or lane.get("bound_work_id") != work or lane.get("guarded_park_work") != work
                or lane.get("account_name") != s["account_name"] or lane.get("opening")
                or lane.get("pending") or lane.get("pending_filter") or lane.get("incident_tab")
                or type(slot) is not int or slot <= 0 or slot in used_slots
                or origin_lane.get("agent_slot") != slot
                or not previous.get("released") or previous.get("borrowed") is not False
                or previous.get("created_in_round") != s["round_id"] or previous.get("session") != s["bridge_session"]
                or previous != s["source_tabs"].get(str(previous.get("tab_id")))
                or type(tid) is not int or tid <= 0 or tid in parents or tid in retired
                or target.get("released") or target.get("borrowed") is not False or not target.get("url")
                or target.get("created_in_round") != s["round_id"] or target.get("session") != s["bridge_session"]
                or target.get("keyword") != key or s["source_tabs"].get(str(tid)) != target):
            continue
        retired[tid] = (key, None)
        used_slots.add(slot)
    return retired


def _retired_group_still_idle(retired, snapshots):
    return all((rows.get(t) or {}).get("active") is False and not rows[t].get("keep")
               for rows in snapshots for t in retired)


def _attest_retired_absences(flow, parents, work, stamp, intent, observed):
    """Resume a previously acknowledged close without reserving a new slot."""
    if (not stamp or stamp == work or intent.get("acknowledged") is not True
            or intent.get("post_work") not in (None, stamp)):
        return set()
    saved = intent.get("retired_source_tab_ids")
    if not isinstance(saved, list) or any(type(t) is not int or t <= 0 for t in saved):
        return set()
    still_retired = _retired_rotation_sources(flow, parents, work)
    return (set(saved) & set(intent.get("closed", ())) & set(still_retired)) - observed


def _settled_segment(flow, parents, snapshots, driver, gone, *, handoff=None, abandoned=None, detail_pair=()):
    s, pool = flow.s, flow.s["parallel"]
    holds = (handoff,) if handoff else detail_pair
    preserved = {hold["tab_id"] for hold in holds}
    disposable = {abandoned["tab_id"]} if abandoned else set()
    held_visit = (holds and all(hold.get("surface") == "saved_detail" for hold in holds)
                  and set(s.get("saved_detail_visits") or {}) == {str(t) for t in preserved})
    ignored = (pool["lanes"].get(abandoned["keyword"]) or {}) if abandoned else {}
    preps = source_lifecycle._preparations(s)
    if abandoned:
        preps = ([r for r in preps[0] if r is not ignored.get("opening")],
                 [r for r in preps[1] if r is not ignored.get("pending_filter")])
    if (s.get("phase") != "parallel_wait" or s.get("subagent_wave") or s.get("inflight")
            or not driver.lifecycle or source_lifecycle._dependencies(s) - preserved
            or _rotation_audit_tabs(s, flow=flow) != set()
            or s.get("saved_detail_visits") and not held_visit
            or s.get("opening_source_tab") or s.get("superseded_source_tabs")
            or s.get("cross_page", {}).get("retry") or s.get("cross_page", {}).get("early_delivery")
            or any(lane.get("status") != "parked" or lane.get("pending") or lane.get("opening")
                   or lane.get("pending_filter") for lane in pool["lanes"].values()
                   if lane is not ignored and (lane.get("target") or {}).get("tab_id") not in preserved)
            or any(any(rows) for rows in preps)):
        return False
    # Last guarded parking attests to completed source work, not the page's
    # current contents. Verify its exact original segment and use the fresh
    # paired inventories for current ownership/route/foreground state. Do not
    # evaluate or attach to a retiring page to refresh a timestamp: actual
    # reuse can resume a handoff before the native finisher can preserve it.
    try:
        started = datetime.fromisoformat(s["started_at"])
        if started.tzinfo is None:
            return False
        first = started.timestamp()
    except (KeyError, TypeError, ValueError, OSError, OverflowError):
        return False
    current = time()
    for tid in set(parents) - gone:
        key, _ = parents[tid]
        lane = pool["lanes"][key]
        seen = lane.get("guarded_park_time")
        guarded_work = lane.get("guarded_park_work", lane.get("bound_work_id"))
        if (not s.get("work_id") or guarded_work != s["work_id"]
                or type(seen) not in (float, int) or not first <= seen <= current):
            return False
    # A positively identified preserved page is not a candidate to close.
    # None of the lists we intend to release may be protected or foreground.
    if holds and any((rows.get(tid) or {}).get("active") is not False or (rows.get(tid) or {}).get("keep")
                       for rows in snapshots for tid in set(parents) - gone):
        return False
    # A page may have been borrowed into the session. The native segment
    # finisher preserves it, but a missing borrowed flag is never evidence.
    for rows in snapshots[::2]:
        if any(type(r.get("borrowed")) is not bool for r in rows.values()):
            return False
        if {tid for tid, r in rows.items() if not r["borrowed"]} != (set(parents) - gone) | preserved | disposable:
            return False
    return ((set(parents) | preserved) == {r.get("tab_id") for r in s["source_tabs"].values() if not r.get("released")}
            and all(_match_source(driver, snapshots,t,s["source_tabs"][str(t)]["url"]) for t in set(parents) - gone))


def _explicit_handoff_keep(handoff, snapshots):
    return all((row := group.get(handoff["tab_id"]) or {}).get("url") == handoff["url"]
               and row.get("keep") == "handoff" and row.get("borrowed") is False
               for group in snapshots[::2])


def _carried_chat_handoff(saved, previous, handoff, snapshots):
    """Carry exactly the plugin-acknowledged original hold across its proven next work segment."""
    origin = previous.get("protected_handoff")
    ids, closed = previous.get("ids"), previous.get("closed")
    if (not isinstance(origin, dict) or saved != dict(origin, marked=True)
            or not origin.get("work") or origin["work"] == handoff["work"]
            or not previous.get("work") or previous["work"] == handoff["work"]
            or previous.get("post_work") != handoff["work"] or previous.get("acknowledged") is not True
            or previous.get("session") != handoff["session"]
            or previous.get("pending_operations") != [handoff["operation_id"]]
            or any(origin.get(k) != handoff.get(k)
                   for k in ("tab_id","url","operation_id","session","round_id","surface"))
            or not isinstance(ids, list) or not isinstance(closed, list) or not closed
            or any(type(t) is not int or t <= 0 or t == handoff["tab_id"] for t in ids + closed)
            or len(set(closed)) != len(closed) or not set(closed) <= set(ids)
            or not _explicit_handoff_keep(handoff, snapshots)):
        return None
    return origin


def _saved_detail_handoff(flow, parents, snapshots, driver, work, row, *, previous=None, paired=False):
    """Keep the exact interrupted saved-detail visit in this round; do not inspect it."""
    s, pool = flow.s, flow.s["parallel"]
    key, op, tid = (row.get(k) for k in ("jobId", "operation_id", "source_tab_id"))
    visits = s.get("saved_detail_visits") or {}
    if (not isinstance(visits, dict) or type(tid) is not int or tid <= 0 or tid in parents or not op or not key
            or (str(tid) not in visits if paired else set(visits) != {str(tid)})
            or not work or work != s.get("work_id")
            or s.get("archived_receipt_hold") or s.get("chat_receipt_visit") or s.get("stop_reason")):
        return None
    visit = flow.saved_visit(tid) or {}
    src = s["source_tabs"].get(str(tid)) or {}
    lane = pool["lanes"].get(src.get("keyword") or "") or {}
    candidate = s["cross_page"].get("candidates", {}).get(key) or {}
    job, candidate_job = visit.get("job") or {}, candidate.get("job") or {}
    receipt = row.get("receipt") or {}
    checkpoint = [item for item in s.get("results", ()) if item.get("operation_id") == op]
    url = driver.saved_detail_url(job)
    if (not url or url != job.get("recheck_detail_url") or job.get("jobId") != key
            or driver.saved_detail_url(candidate_job) != url or candidate_job.get("recheck_detail_url") != url
            or row.get("recheck_detail_url") != url or driver.saved_detail_url(row) != url
            or any(item.get("jobId") != key or item.get("source_tab_id") != tid
                   or item.get("source_url") != src.get("url") for item in (candidate_job,row))
            or any(not display_name_key(job.get(k)) or display_name_key(item.get(k)) != display_name_key(job[k])
                   for k in ("title","company") for item in (row,candidate_job))
            or row.get("status") != "unknown" or row.get("decision") != "APPROVE" or row.get("legacy_source")
            or row.get("outcome_code") or not row.get("attempted_at") or row.get("date") != s.get("date")
            or not isinstance(receipt, dict) or receipt.get("status") != "unknown"
            or receipt.get("evidence_kind") != "contact_transition"
            or row.get("round_id") != s.get("round_id") or row.get("session_id") != s.get("session_id")
            or not s.get("account_name") or row.get("account_name") != s["account_name"]
            or len(checkpoint) != 1 or any(checkpoint[0].get(k) != row[k] for k in ("jobId","status","decision"))
            or any(item.get("jobId") == key and item.get("status") == "success" for item in s.get("results", ()))
            or candidate.get("status") != "unconfirmed" or candidate.get("operation_id") != op
            or candidate.get("source_tab_id") != tid or candidate.get("source_url") != src.get("url")
            or candidate.get("account_name") != s["account_name"] or candidate.get("bridge_session") != driver.session
            or visit.get("pending_receipt") is not False or src.get("borrowed") is not False
            or src.get("session") != driver.session or lane.get("target") != src
            or lane.get("account_name") != s["account_name"]
            or lane.get("status") != "parked" or lane.get("code") != "wrong_landing"
            or lane.get("opening") or lane.get("pending_filter")):
        return None
    rows = [group.get(tid) or {} for group in snapshots]
    foreground = rows[0].get("active")
    if (type(foreground) is not bool or any(r.get("url") != url or r.get("active") is not foreground
            or r.get("keep") not in (None,"","handoff") for r in rows)
            or any(r.get("borrowed") is not False for r in rows[::2])):
        return None
    handoff = {"tab_id":tid,"url":url,"operation_id":op,"session":driver.session,"work":work,
               "round_id":s["round_id"],"foreground":foreground,"surface":"saved_detail"}
    saved = _saved_pair_mark(pool, tid) if paired else pool.get("slot_chat_handoff")
    if saved is None and any(r.get("keep") for r in rows):
        # A preexisting mark has not been created/acknowledged by this workflow.
        return None
    previous = previous or {}
    origin = (_prior_pair_origin(saved, previous, handoff, snapshots) if paired
              else _carried_chat_handoff(saved, previous, handoff, snapshots))
    if lane.get("bound_work_id") not in {work, (origin or {}).get("work")} or not lane.get("bound_work_id"):
        return None
    if paired and saved and saved.get("work") != work and not origin:
        return None
    return handoff


def _saved_pair_mark(pool, tab):
    legacy = pool.get("slot_chat_handoff") or {}
    if legacy.get("tab_id") == tab:
        return legacy
    return (pool.get("slot_saved_detail_handoffs") or {}).get(str(tab))


def _prior_pair_origin(saved, previous, current, snapshots):
    """Only a formerly acknowledged, same-task segment may carry an older mark."""
    pair = previous.get("protected_detail_pair")
    if pair is None:
        return _carried_chat_handoff(saved, previous, current, snapshots)
    if not isinstance(pair,list) or len(pair)!=2 or any(not isinstance(item,dict) for item in pair):
        return None
    tids = [item.get("tab_id") for item in pair]
    operations = [item.get("operation_id") for item in pair]
    ids, closed = previous.get("ids"), previous.get("closed")
    if (any(type(t) is not int or t <= 0 for t in tids) or len(set(tids)) != 2
            or any(not isinstance(op,str) or not op for op in operations) or len(set(operations)) != 2
            or not previous.get("work") or previous["work"] == current["work"]
            or previous.get("session") != current["session"] or previous.get("post_work") != current["work"]
            or previous.get("acknowledged") is not True
            or sorted(previous.get("pending_operations") or []) != sorted(operations)
            or not isinstance(ids,list) or not isinstance(closed,list) or len(ids) != 1 or closed != ids
            or type(ids[0]) is not int or ids[0] <= 0 or ids[0] in tids):
        return None
    origin = next((item for item in pair if item["tab_id"] == current["tab_id"]),None)
    if (not origin or type(origin.get("carried")) is not bool
            or origin.get("surface") != "saved_detail" or not origin.get("work")
            or origin["work"] == current["work"]
            or any(origin.get(k) != current.get(k) for k in
                   ("tab_id","url","operation_id","session","round_id","surface"))
            or saved != {**{k:v for k,v in origin.items() if k!="carried"},"marked":True}
            or not _explicit_handoff_keep(current,snapshots)):
        return None
    return {k:v for k,v in origin.items() if k!="carried"}


def _saved_detail_pair(flow, parents, snapshots, driver, work, previous):
    s,pool=flow.s,flow.s["parallel"]
    if (not driver.lifecycle or s.get("phase") != "parallel_wait" or s.get("subagent_wave")
            or s.get("inflight") or pool.get("pending_reviews") or _rotation_audit_tabs(s,flow=flow) != set()
            or _incidents(pool) or read_json(flow.root/"batch_delivery_stop.json")
            or s.get("round_plan",{}).get("parallel_pages") != 3 or len(parents) != 1):
        return ()
    visits=s.get("saved_detail_visits") or {}
    if not isinstance(visits,dict) or len(visits)!=2:
        return ()
    rows=flow.ledger.unresolved_round_attempts(s.get("round_id"))
    if len(rows)!=2:
        return ()
    tabs=[r.get("source_tab_id") for r in rows]
    if (any(type(t) is not int or t <= 0 for t in tabs) or {str(t) for t in tabs} != set(visits)
            or not all(r.get("operation_id") and r.get("jobId") for r in rows)
            or len({r["operation_id"] for r in rows})!=2 or len({r["jobId"] for r in rows})!=2):
        return ()
    legacy=pool.get("slot_chat_handoff") or {}
    others=pool.get("slot_saved_detail_handoffs") or {}
    if (legacy and (legacy.get("surface")!="saved_detail" or legacy.get("tab_id") not in tabs
                    or str(legacy["tab_id"]) in others)
            or not isinstance(others,dict) or set(others)-set(visits)):
        return ()
    holds=tuple(_saved_detail_handoff(flow,parents,snapshots,driver,work,row,previous=previous,paired=True)
                for row in sorted(rows,key=lambda r:r["source_tab_id"]))
    return holds if all(holds) else ()


def _receipt_handoff(flow, parents, snapshots, driver, work, *, previous=None):
    """Recognize one original, journaled contact on its own chat or saved detail."""
    from pathlib import Path
    from subagent_worker import _request, read_result
    s, pool = flow.s, flow.s["parallel"]
    if (not driver.lifecycle or s.get("phase") != "parallel_wait" or s.get("subagent_wave")
            or s.get("inflight") or pool.get("pending_reviews") or _rotation_audit_tabs(s, flow=flow) != set()
            or _incidents(pool) or read_json(flow.root / "batch_delivery_stop.json")):
        return None
    pending = flow.ledger.unresolved_round_attempts(s.get("round_id"))
    if len(pending) != 1:
        return None
    row, = pending
    if s.get("saved_detail_visits"):
        return _saved_detail_handoff(flow, parents, snapshots, driver, work, row, previous=previous)
    key, op, tid = (row.get(k) for k in ("jobId","operation_id","source_tab_id"))
    if type(tid) is not int or tid in parents or not op or not key:
        return None
    src = (s["source_tabs"].get(str(tid)) or {})
    lane = pool["lanes"].get(src.get("keyword") or "") or {}
    candidate = s["cross_page"].get("candidates", {}).get(key) or {}
    if (row.get("status") != "unknown" or row.get("decision") != "APPROVE"
            or row.get("outcome_code") != "wrong_landing"
            or row.get("detail") != "当前专用标签页已离开职位列表：/web/geek/chat"
            or row.get("round_id") != s.get("round_id") or row.get("session_id") != s.get("session_id")
            or not s.get("account_name") or row.get("account_name") != s["account_name"]
            or candidate.get("status") != "unconfirmed" or candidate.get("operation_id") != op
            or candidate.get("source_tab_id") != tid or candidate.get("source_url") != src.get("url")
            or candidate.get("account_name") != s["account_name"] or candidate.get("bridge_session") != driver.session
            or src.get("created_in_round") != s["round_id"] or src.get("session") != driver.session
            or src.get("tab_id") != tid or src.get("borrowed") is not False or src.get("released")
            or lane.get("target") != src or lane.get("account_name") != s["account_name"]
            or lane.get("status") != "parked" or lane.get("code") != "wrong_landing"
            or lane.get("opening") or lane.get("pending_filter") or tid in s.get("retained_tab_ids", ())):
        return None
    rows = [group.get(tid) or {} for group in snapshots]
    url = rows[0].get("url") or ""
    parts = urlsplit(url)
    # This exact tab is being retained, not closed or selected. The documented
    # native handoff marker does not need a foreground switch.
    foreground = rows[0].get("active")
    if (parts.scheme != "https" or parts.netloc != driver.plan["urls"]["host"]
            or parts.path.rstrip("/") != "/web/geek/chat" or type(foreground) is not bool
            or any(item.get("url") != url or item.get("active") is not foreground
                   or item.get("keep") not in (None,"","handoff") for item in rows)
            or any(item.get("borrowed") is not False for item in rows[::2])):
        return None
    handoff = {"tab_id":tid,"url":url,"operation_id":op,"session":driver.session,"work":work,
               "round_id":s["round_id"],"foreground":foreground}
    origin = _carried_chat_handoff(pool.get("slot_chat_handoff"), previous or {}, handoff, snapshots)
    anchor = pool.get("last_agent_tickets", {}).get(str(lane.get("agent_slot"))) or {}
    handle = anchor.get("handle") or {}
    try:
        path = Path(handle["ticket"]).resolve(strict=True)
        if (not path.is_relative_to((flow.root / "subagent_rounds" / s["round_id"]).resolve())
                or handle.get("tab_id") != tid or handle.get("keyword") != lane["keyword"]
                or handle.get("round_id") != s["round_id"]):
            return None
        _, assignment = _request(handle)
        result = read_result(handle)
    except (KeyError, TypeError, ValueError, OSError):
        return None
    if (assignment.get("account") != s["account_name"] or assignment.get("session") != driver.session
            or assignment["lane"].get("target") != src
            or assignment["lane"].get("bound_work_id") not in (None, work, (origin or {}).get("work"))
            or not result or result.get("kind") != "complete" or result.get("agent_id") != anchor.get("agent_id")
            or not result.get("receipt") or result["receipt"] != anchor.get("receipt")):
        return None
    return handoff


def _check_chat_handoff_survived(handoff, snapshots, *, carried=False):
    if handoff and (any((r.get(handoff["tab_id"]) or {}).get("url") != handoff["url"] for r in snapshots[1::2])
                    or (carried or handoff.get("surface") == "saved_detail")
                    and not _explicit_handoff_keep(handoff, snapshots)):
        raise BrowserError("bridge_error", "未核实原待核页面仍保留，不释放其他任务页名额。")


def _finish_source_segment(flow, driver, work, candidates, before_finish, *, handoff=None, carried=False,
                           abandoned=None, retired=(), detail_pair=()):
    """Journal once, invoke Kimi's native finisher, then attest its physical result."""
    pool = flow.s["parallel"]
    pending = flow.ledger.unresolved_round_attempts(flow.s.get("round_id"))
    # The earlier reads only used host identity + metadata. Persist BEFORE the
    # one native, workId-bound finish; it atomically handles late user keep,
    # handoff, foreground and borrowed state. Never dispatch close_tab.
    intent = dict(work=work, session=driver.session, ids=sorted(candidates),
                  pending_operations=[r["operation_id"] for r in pending])
    if abandoned:
        intent["failed_preparation"] = abandoned
    if retired:
        intent["retired_source_tab_ids"] = sorted(retired)
    if handoff:
        intent["protected_handoff"] = dict(handoff)
        if carried:
            intent["carried_handoff"] = True
    if detail_pair:
        intent["protected_detail_pair"] = [dict(hold,carried=inherited) for hold,inherited in detail_pair]
    pool["slot_cleanup"] = intent
    flow.cp.save(refresh_views=False)
    reply = driver._command("finish_browser_work", {"workId":work}, passive=True, before_dispatch=before_finish)
    ids = reply.get("closedTabIds")
    exclusions = []
    for field in ("releasedTabIds","handoffTabIds","remainingTabIds","failedTabs"):
        values = reply.get(field, [])
        if not isinstance(values,list):
            raise BrowserError("bridge_error", "无法核实插件保留或失败的标签，不释放名额。")
        for item in values:
            tid = item.get("tabId") if isinstance(item,dict) else item
            if type(tid) is not int:
                raise BrowserError("bridge_error", "有无法识别的标签回执，不释放名额。")
            exclusions.append(tid)
    if (reply.get("success") is not True or not isinstance(ids,list)
            or any(type(t) is not int or t not in candidates for t in ids) or len(set(ids)) != len(ids)
            or set(ids).intersection(exclusions) or type(reply.get("closed")) is not int or len(ids) != reply["closed"]):
        raise BrowserError("bridge_error", "收尾回执缺失或不一致，不重复收尾、不新开页。")
    protected = ((handoff,carried),) if handoff else detail_pair
    if protected:
        kept = [r.get("tabId") if isinstance(r,dict) else r for r in reply.get("handoffTabIds", [])]
        failed = [r.get("tabId") if isinstance(r,dict) else r for r in reply.get("failedTabs", [])]
        # A previously marked page need not be announced in this segment's
        # reply, but its original physical tab/keep must survive both inventories.
        if any((not inherited and hold["tab_id"] not in kept) or hold["tab_id"] in failed
               for hold,inherited in protected):
            raise BrowserError("bridge_error", "插件未确认原待核页面保留，不释放名额或重试收尾。")
    intent.update(acknowledged=True, closed=sorted(ids))
    flow.cp.save(refresh_views=False)
    snapshots, stamp = _slot_snapshot(driver, work, after_finish=True)
    for hold,inherited in protected:
        _check_chat_handoff_survived(hold,snapshots,carried=inherited)
    intent["post_work"] = stamp
    return intent, ids, snapshots, stamp


def _mark_saved_detail_pair(flow, driver, work, pair, previous, snapshots, ready):
    """Journal each real handoff; never repeat an ambiguous mark or touch an inherited one."""
    pool=flow.s["parallel"]
    prepared=[]
    for hold in pair:
        saved=_saved_pair_mark(pool,hold["tab_id"])
        older=_prior_pair_origin(saved,previous,hold,snapshots)
        if saved and not older and (saved != dict(hold,marked=True)
                                    or not _explicit_handoff_keep(hold,snapshots)):
            raise BrowserError("bridge_error","原详情保留未核实，不重复标记或收页。")
        prepared.append((hold,older or hold,bool(older),saved is not None))
    verified={hold["tab_id"]:hold for hold,_,_,already in prepared if already}
    for hold,_,_,already in prepared:
        if already:
            continue
        ready(snapshots,verified.values())
        marks=pool.setdefault("slot_saved_detail_handoffs",{})
        saved=marks[str(hold["tab_id"])]=dict(hold,marked=False)
        flow.cp.save(refresh_views=False)
        reply=driver._command("mark_tab",{"tabId":hold["tab_id"],"keep":"handoff"},passive=True,
                              before_dispatch=lambda:ready(snapshots,verified.values()))
        if (reply.get("success") is not True or reply.get("managed") is not True
                or reply.get("keep") != "handoff" or reply.get("workId") != work
                or reply.get("tabId",hold["tab_id"]) != hold["tab_id"]):
            raise BrowserError("bridge_error","插件未确认该原详情保留，不收页或重复标记。")
        saved["marked"]=True
        flow.cp.save(refresh_views=False)
        verified[hold["tab_id"]]=hold
        snapshots,_=_slot_snapshot(driver,work)
        ready(snapshots,verified.values())
    return tuple((origin,inherited) for _,origin,inherited,_ in prepared),snapshots


def _wait_for_new_page_evidence(result, attempted):
    # Do not return the same unusable recheck as an immediate next command.
    # A live, independent reader wave keeps its original next step.
    if result.get("next") == attempted:
        result["next"] = None
    result["retry_when"] = "new_owned_tab_evidence"
    return result


def recheck_source_slots(flow):
    """Reclaim only a complete, settled Kimi segment, or reconcile exact manual closures."""
    s, pool = flow.s, flow.s["parallel"]
    parents = _rotation_parents(s, flow=flow)
    if not parents:
        raise ValueError("没有可核实补位的闲置推荐页；请按当前断点继续。")
    from subagent_coordinator import wave_incident
    if wave_incident(s):
        raise BrowserError("platform_state_changed", "读取工单报告了暂停，暂不验收空位。")
    driver = flow.browser()
    work = s.get("work_id")
    if driver.session != s["bridge_session"] or not work:
        raise BrowserError("stale_page", "缺少原浏览器工作段凭据，未释放名额。")
    sources = s["source_tabs"]
    intent = pool.get("slot_cleanup") or {}
    same_intent = intent.get("work") == work and intent.get("session") == driver.session
    # An explicitly acknowledged finish can change the work ID. On transport
    # ambiguity do not replay it, and do not trust a new/empty session.
    finished = same_intent and intent.get("acknowledged") is True
    if same_intent and intent.get("protected_detail_pair") and not finished:
        raise BrowserError("bridge_error","两原详情的旧收尾尚未核实，保留且不重复操作。")
    snapshots, stamp = _slot_snapshot(driver, work, after_finish=finished)
    observed = set().union(*(set(rows) for rows in snapshots))
    gone = set(parents) - observed
    handoff, abandoned, retired = None, None, {}
    detail_pair = ()
    segment_parents = parents
    eligible = not same_intent and not gone
    settled = eligible and _settled_segment(flow, parents, snapshots, driver, gone)
    if eligible and not settled:
        extras = _retired_rotation_sources(flow, parents, work)
        if extras and _retired_group_still_idle(extras, snapshots):
            combined = {**parents, **extras}
            if _settled_segment(flow, combined, snapshots, driver, gone):
                settled, segment_parents, retired = True, combined, extras
    if eligible and not settled:
        abandoned = _failed_source_preparation(flow, driver, work)
        if abandoned and _unbound_segment_witness(flow, abandoned, parents, snapshots, driver):
            settled = _settled_segment(flow, parents, snapshots, driver, gone, abandoned=abandoned)
        if not settled:
            abandoned = None
    if eligible and not settled:
        handoff = _receipt_handoff(flow, parents, snapshots, driver, work, previous=intent)
        settled = handoff and _settled_segment(flow, parents, snapshots, driver, gone, handoff=handoff)
    if eligible and not settled and not handoff:
        detail_pair=_saved_detail_pair(flow,parents,snapshots,driver,work,intent)
        settled=detail_pair and _settled_segment(flow,parents,snapshots,driver,gone,detail_pair=detail_pair)
    if settled:
        saved = pool.get("slot_chat_handoff")
        carried = handoff and _carried_chat_handoff(saved, intent, handoff, snapshots)
        require_live_detail_keep = False
        # A completed-but-uncertain send is already a durable operation hold;
        # preserve its IDs when journaling a whole-segment native finish.
        check_stop_requested()
        if read_json(flow.root / "batch_delivery_stop.json"):
            raise BrowserError("platform_state_changed", "平台或任务已要求暂停，旧页不关闭。")
        def check_ready():
            check_stop_requested()
            if (read_json(flow.root / "batch_delivery_stop.json") or wave_incident(s)
                    or _rotation_parents(s, flow=flow) != parents
                    or not _settled_segment(flow, segment_parents, snapshots, driver, gone,
                                             handoff=handoff, abandoned=abandoned)
                    or retired and (_retired_rotation_sources(flow, parents, work) != retired
                                    or not _retired_group_still_idle(retired, snapshots))
                    or abandoned and (_failed_source_preparation(flow, driver, work) != abandoned
                                      or not _unbound_segment_witness(flow, abandoned, parents, snapshots, driver))
                    or handoff and _receipt_handoff(flow, parents, snapshots, driver, work, previous=intent) != handoff
                    or require_live_detail_keep and not _explicit_handoff_keep(handoff, snapshots)
                    or carried and _carried_chat_handoff(saved, intent, handoff, snapshots) != carried):
                raise BrowserError("platform_state_changed", "平台或任务状态变化，旧页不关闭。")
        retained_pair=()
        if detail_pair:
            def pair_ready(views, marked):
                check_stop_requested()
                if (read_json(flow.root/"batch_delivery_stop.json") or wave_incident(s)
                        or _rotation_parents(s,flow=flow)!=parents
                        or _saved_detail_pair(flow,parents,views,driver,work,intent)!=detail_pair
                        or not _settled_segment(flow,parents,views,driver,gone,detail_pair=detail_pair)
                        or any(not _explicit_handoff_keep(hold,views) for hold in marked)):
                    raise BrowserError("platform_state_changed","原详情或旧列表的证据变化，不收页。")
            retained_pair,snapshots=_mark_saved_detail_pair(flow,driver,work,detail_pair,intent,snapshots,pair_ready)
            before_finish=lambda:pair_ready(snapshots,detail_pair)
        else:
            before_finish=check_ready
        if handoff:
            if saved is None:
                check_ready()
                saved = pool["slot_chat_handoff"] = dict(handoff, marked=False)
                flow.cp.save(refresh_views=False)
                marked = driver._command("mark_tab", {"tabId":handoff["tab_id"],"keep":"handoff"},
                                         passive=True, before_dispatch=check_ready)
                if (marked.get("success") is not True or marked.get("managed") is not True
                        or marked.get("keep") != "handoff" or marked.get("workId") != work
                        or marked.get("tabId", handoff["tab_id"]) != handoff["tab_id"]):
                    raise BrowserError("bridge_error", "插件未核实原待核聊天的交接保留，不收页。")
                saved["marked"] = True
                flow.cp.save(refresh_views=False)
            elif not carried and saved != dict(handoff, marked=True):
                raise BrowserError("bridge_error", "原聊天保留的回执或绑定未决，不重复标记或收页。")
            snapshots, _ = _slot_snapshot(driver, work)
            require_live_detail_keep = handoff.get("surface") == "saved_detail"
            check_ready()
        disposable = (set(segment_parents) - gone) | ({abandoned["tab_id"]} if abandoned else set())
        intent, ids, snapshots, stamp = _finish_source_segment(
            flow, driver, work, disposable, before_finish,
            handoff=carried or handoff, carried=bool(carried), abandoned=abandoned, retired=retired,
            detail_pair=retained_pair)
        observed = set().union(*(set(rows) for rows in snapshots))
        gone = (gone | set(ids)) - observed
    elif finished:
        _check_chat_handoff_survived(intent.get("protected_handoff"), snapshots,
                                     carried=intent.get("carried_handoff") is True)
        for hold in intent.get("protected_detail_pair") or ():
            _check_chat_handoff_survived(hold,snapshots,carried=True)
        # After the segment changed, disappearance on a different browser could
        # be misleading. Grant only IDs actually acknowledged by the old finisher.
        if not stamp or stamp != intent.get("post_work"):
            gone &= set(intent.get("closed", ()))
        gone |= _attest_retired_absences(flow, parents, work, stamp, intent, observed)
    # A worker on an unrelated page can publish a new incident while
    # inventories are being fetched. No replacement may outrun that notice.
    if wave_incident(s):
        raise BrowserError("platform_state_changed", "验收期间有新的平台暂停，未释放名额。")
    protected = {v.get("tab_id") for v in sources.values()} - gone
    source_lifecycle.release_verified_absences(flow, observed, protected)
    freed = sorted(t for t in gone if sources.get(str(t), {}).get("released"))
    finished_preparation = _release_failed_preparation(flow, driver, work, stamp, intent, observed) if settled or finished else None
    if finished_preparation is not None:
        freed.append(finished_preparation)
        freed.sort()
    flow.cp.save(refresh_views=False)
    result = _result(flow)
    result["verified_closed_tab_ids"] = freed
    if finished_preparation is not None:
        result["verified_abandoned_opening_tab_id"] = finished_preparation
    if not freed:
        choices = [t for t in parents if _match_source(driver,snapshots,t,sources[str(t)]["url"])
                   and all(not rows[t].get("keep") and rows[t].get("active") is False for rows in snapshots)]
        _wait_for_new_page_evidence(result,"recheck-source-slots")
        result.update(control_point="manual_page_release", task_tab_ids=sorted(choices),
            detail="未核实到空位。只手动关闭你确认不再需要的原任务页，保留自用或待处理页；关闭后运行 recheck-source-slots。不循环重试或超开。"
                    if choices else "没有可确认释放的名额。原页被保留、在用或归属不明，不按相同地址猜测或要求关闭未核实的页。")
    return result


def _capacity_waiters(state):
    lanes = state["parallel"]["lanes"]
    waiting = [key for key in _sources(state) if key in lanes and lanes[key]["status"] == "parked"
               and lanes[key].get("code") == "page_limit_reached"]
    if not waiting:
        return []
    count = source_lifecycle.checkpoint_page_count(state)
    limit = state["round_plan"]["parallel_pages"]
    # An unverified close or unbound owned page may require the user to resolve
    # its ownership. Do not repeatedly allocate against the very same evidence.
    ready = [key for key in waiting if count < min(limit, lanes[key].get("waiting_page_count", limit))]
    parents = {value: lanes.get(key, {}).get("target", {}) for key, value in
               state["cross_page"].get("recommendation_successors", {}).items()}
    # Do not lend an explicitly retired parent's vacancy to a sibling whose
    # original page is still occupied. Non-successor lanes keep the old rule.
    ready = [key for key in ready if not parents.get(key) or parents[key].get("released")]
    return ready[:max(0, limit-count)]


def _work(state):
    lanes = state["parallel"]["lanes"]
    # Continue bound sources before opening another, keeping the live readers bounded by N.
    sources = _sources(state)
    return ([k for k in sources if k in lanes and lanes[k]["status"] == "active"]
            + _capacity_waiters(state)
            + [k for k in sources if k not in lanes])


def _replacement_parents(state):
    """Return stalled, verified feeds whose slot is free and has no successor yet."""
    plan, pool = state["cross_page"], state["parallel"]
    target = state.get("round_target") or state.get("daily_target")
    remaining = recommendation_replacements_left(plan, target)
    if (not plan.get("recommendation_only") or not remaining
            or state.get("phase") not in {"parallel_discovery", "parallel_wait"}
            or state.get("inflight") or state.get("drain_approved") or state.get("pending_revision")
            or state.get("target_met") or plan.get("retry") or plan.get("early_delivery")
            or plan.get("discovery_sealed") or "safety_source" in pool):
        return []
    wave = state.get("subagent_wave") or {}
    if wave.get("draining"):
        return []
    lanes = pool["lanes"]
    active = set(_work(state)) | {t["keyword"] for t in wave.get("tickets", ())}
    vacancies = state["round_plan"]["parallel_pages"] - len(active)
    if vacancies <= 0:
        return []
    busy_slots = {lanes[k]["agent_slot"] for k in active if k in lanes and lanes[k].get("agent_slot")}
    successors = plan.get("recommendation_successors", {})
    replaced_feeds = set(successors.values())
    keys = recommendation_keys(plan)
    initial = keys[:plan.get("recommendation_pages", 1)]
    # Preserve the first replacement for initial feeds which are still working or can rotate.
    # An early, productive chain can use any surplus as soon as its own slot is idle.
    reserved = {key for key in initial if key not in successors and (key in active or
                (lanes.get(key, {}).get("status") == "parked" and lanes[key].get("code") in REPLACEABLE_STALLS))}
    parents = []
    for key in keys:
        lane = lanes.get(key, {})
        slot = lane.get("agent_slot")
        if (lane.get("status") != "parked" or lane.get("code") not in REPLACEABLE_STALLS
                or not lane.get("target") or lane.get("opening") or lane.get("pending_filter")
                or key in successors or key in active or slot in busy_slots):
            continue
        if (key in replaced_feeds and "recommendation_replacement_limit" not in plan
                and (remaining <= len(reserved) or
                     (lane.get("code") != DETAIL_STALL and not lane.get("global_new_count")))):
            continue
        parents.append(key)
        reserved.discard(key)
        remaining -= 1
        if slot:
            busy_slots.add(slot)
        if len(parents) == vacancies or not remaining:
            break
    return parents


def discovery_work(flow):
    """Allocate under the coordinator lock, before opening a tab or publishing its lease."""
    s = flow.s
    lanes = s["parallel"]["lanes"]
    for key in _replacement_parents(s):
        scope = s["cross_page"]
        new = reserve_recommendation(scope, s.get("round_target") or s.get("daily_target"))
        if new is None:
            break
        s["page"]["pages_processed"] += 1
        lane = lanes[key]
        successor = {"keyword": new, "status": "active", "number": s["page"]["pages_processed"]}
        if lane.get("agent_slot"):
            successor["agent_slot"] = lane["agent_slot"]
        if lane.get("code") == DETAIL_STALL or lane.get("detail_replacement"):
            successor["detail_replacement"] = True
        scope.setdefault("recommendation_successors", {})[key] = new
        lanes[new] = successor
        flow.cp.save(refresh_views=False)
        flow.log("recommendation_source_replaced", previous=key, keyword=new, code=lane["code"])
    return _work(s)


def require_discovery(flow):
    # A previous version may have parked every lane before fresh feeds could be allocated.
    if flow.s["phase"] == "parallel_wait" and (_replacement_parents(flow.s) or _capacity_waiters(flow.s)):
        flow.s["phase"] = "parallel_discovery"
    flow.require("parallel_discovery")


def _select(flow, lane):
    """Restore the coordinator's cursor to the exact source of the observation."""
    s, target = flow.s, lane.get("target")
    kw = lane["keyword"]
    s["page"].update(page_type="search" if source_query(kw, s["round_plan"]) else "recommend", current_keyword=kw, source_number=lane["number"])
    s["batch"] = {"batch_num": 0, **lane.get("batch", {})}
    s["seen_ids"] = list(lane.get("seen_ids", []))
    if not target:
        return
    s.update(target_page=dict(target), tab_id=target["tab_id"],
             borrowed_tab=target["tab_id"] if target.get("borrowed") else None)
    flow.driver = None


def _binding(flow, lane, old_target):
    s = flow.s
    target = lane["target"]
    tid, url, kw = target["tab_id"], target["url"], lane["keyword"]
    if (target["session"] != s["bridge_session"] or (target.get("keyword") or "") != kw or
            any(key != kw and (other.get("target") or {}).get("tab_id") == tid
                for key, other in s["parallel"]["lanes"].items())):
        raise BrowserError("account_mismatch", "多个来源的标签或会话登记发生冲突，已停止并行核查。")
    if old_target and old_target["tab_id"] != tid:
        if old_target["url"] != url:
            raise BrowserError("wrong_landing", "恢复的来源地址与原绑定不符。")
        old_id = old_target["tab_id"]
        def remap(row):
            if isinstance(row, dict):
                if row.get("source_tab_id") == old_id and row.get("source_url") == url:
                    row.setdefault("original_source_tab_id", old_id)
                    row["source_tab_id"] = tid
                    if "borrowed_tab" in row:
                        row["borrowed_tab"] = tid if target.get("borrowed") else None
                for value in row.values():
                    remap(value)
            elif isinstance(row, list):
                for value in row:
                    remap(value)
        for key in ("cross_page", "jd_reviews", "queue", "card_exclusions"):
            remap(s.get(key))
        remap(s["parallel"]["pending_reviews"])
        s["source_tabs"].pop(str(old_id), None)
    source_lifecycle.inherit_verified_tabs(target, old_target)
    s.setdefault("source_tabs", {})[str(tid)] = dict(target)
    if lane.get("bound_work_id") and (not old_target or old_target.get("tab_id") != tid):
        s["work_id"] = lane["bound_work_id"]


def _park(flow, lane, code, reason):
    s = flow.s
    event = dict(action="switch" if code in {"switch_condition", "switch_threshold"} else "defer_coverage",
                 keyword=lane["keyword"], code=code, reason=str(reason),
                 counts=dict(s["cross_page"].get("condition_counts", {}).get(lane["keyword"], {})))
    lane.update(status="parked", reason=str(reason), code=code)
    if code == "page_limit_reached":
        lane["waiting_page_count"] = source_lifecycle.checkpoint_page_count(s)
    s["cross_page"].setdefault("deferred_keywords", {})[lane["keyword"]] = event
    s["cross_page"].setdefault("condition_events", []).append(event)
    flow.log("parallel_source_parked", **event)


def _unavailable(flow, lane, code, reason):
    # Rebinding a stale tab or resampling a temporarily empty list may recover
    # after another lane's read. Keep one durable retry, including across restart.
    if code in {"empty_list", "stale_page", "page_timeout"} and not lane.get("recheck") and not lane.get("same_tab_filter_retry"):
        lane.update(recheck=True, code=code, reason=str(reason))
        flow.log("parallel_source_recheck", keyword=lane["keyword"], code=code, reason=str(reason))
        return
    _park(flow, lane, code, reason)


def _check_switch(flow, lane):
    kw, plan = lane["keyword"], flow.s["cross_page"]
    rule = plan.get("discovery_policy", {}).get("switch_after_no_new_top")
    if (source_query(kw, plan) and rule and lane["status"] == "active" and
            plan.get("condition_counts", {}).get(kw, {}).get("no_new_top", 0) >= rule):
        _park(flow, lane, "switch_threshold", "本轮指定的连续核查换词条件已达到。")


def _merge(flow, lane, event, *, recheck=False):
    s, kind = flow.s, event["kind"]
    kw, plan, pool = lane["keyword"], s["cross_page"], s["parallel"]
    _select(flow, lane)
    for observation in event.get("unidentified", []):
        # Preserve unidentifiable cards as individual incomplete observations,
        # without assigning a synthetic job ID that could ever be contacted.
        key = f'unidentified:{lane["number"]}:{observation["observation_key"]}'
        if key not in s.get("jd_reviews", {}):
            full_jd.record(flow, key, dict(observation, source_url=lane["target"]["url"], source_tab_id=lane["target"]["tab_id"]),
                           "incomplete", observation["reason"], code="job_identity_unverified")
    if kind == "exhausted":
        lane["status"] = "exhausted"
        if kw not in plan["finished_pages"]:
            plan["finished_pages"].append(kw)
        for run in s["page"]["keyword_runs"]:
            if run["keyword"] == kw:
                run["exhausted"] = True
        return
    if kind == "parked":
        lane.pop("guarded_park_time", None)
        lane.pop("guarded_park_work", None)
        if event["code"] == "coverage_unverified" and lane.get("target"):
            # This time comes from the guarded scan itself, not the later ticket
            # join (which may happen long after a disconnected reader finished).
            lane["guarded_park_time"] = event.get("guarded_park_time")
            if event.get("guarded_park_work"):
                lane["guarded_park_work"] = event["guarded_park_work"]
        _unavailable(flow, lane, event["code"], event["detail"])
        return
    if kind in {"window", "stopped"}:
        return
    if kind == "identity_wait":
        jobs = [event["job"], *event.get("waiting_jobs", ())]
        pending = lane.setdefault("pending", [])
        archived = lane.setdefault("identity_wait_cards", {})
        waiting = []
        restored = []
        for job in jobs:
            key = job["jobId"]
            if parallel_lanes.waiting_for_identity(s, job):
                waiting.append(key)
                continue
            if archived.get(key) == job:
                del archived[key]
            if job not in pending:
                restored.append(job)
        pending[:0] = restored
        flow.log("identity_wait_cursor", keyword=kw, waiting=waiting)
        return  # No approval, denial, delivery, or change to a prior identity record.
    if kind == "terminal_echo":
        jobs = [event["job"], *event.get("echoed_jobs", ())]
        pending = lane.setdefault("pending", [])
        prior = parallel_lanes.PriorReaderEvidence(flow.root, s)
        confirmed = parallel_lanes.ConfirmedReaderContact(flow.root, s)
        settled = [job for job in jobs if parallel_lanes.recorded_recommendation(s, job)
                   or confirmed.matches(lane,job) or prior.classify(lane,job)]
        pending[:0] = [job for job in jobs if job not in settled and job not in pending]
        flow.log("recorded_recommendations_skipped", keyword=kw, skipped=[job["jobId"] for job in settled])
        return  # This result cannot stage, change, or count any approval.
    job = event["job"]
    if not recheck:
        lane.pop("recheck", None)
        lane.pop("reason", None)
        lane.pop("code", None)
    key = job["jobId"]
    source = tiers.review_source(s, job)
    retry = plan.get("retry")
    scoped_job = retry and retry["job"]["jobId"] == key and s["round_plan"].get("subagent_count")
    peer = retry.get("peer_review") if scoped_job else None
    prior = (pool["pending_reviews"].get(key) or peer or s.get("jd_reviews", {}).get(key)
             or s.get("card_exclusions", {}).get(key))
    origin = (prior or {}).get("review_source")
    # An ambiguous live ID on either page must also block an approval from
    # the other page, regardless of the order in which readers finish.
    unresolved_id = (kind == "incomplete" and event.get("code") == "job_identity_unverified"
                     or prior and prior.get("code") == "job_identity_unverified")
    earlier_jd = (pool["pending_reviews"].get(key) or peer or plan["candidates"].get(key) or {}).get("jd")
    changed_details = kind == "jd" and earlier_jd and not same_reviewed_job(earlier_jd, event["jd"])
    signature = None
    if kind == "jd" and (plan.get("recommendation_only") or len(recommendation_keys(plan)) > 1):
        signature = review_fingerprint(event["jd"])
        if not earlier_jd and prior and prior.get("status") in {"rejected", "duplicate"}:
            # A different or unprovable full JD on a second tab must not silently
            # inherit an old rejection just because both tabs still report the same ID.
            changed_details = prior.get("jd_fingerprint") != signature
    address = (source["source_tab_id"], source["source_url"])
    if (unresolved_id or changed_details) and origin and (origin["source_tab_id"], origin["source_url"]) != address:
        sightings = plan["conflicts"].setdefault(key, [origin])
        if all((item["source_tab_id"], item["source_url"]) != address for item in sightings):
            sightings.append(source)
    if tiers.conflicting_card(s, prior, job):
        pool["pending_reviews"].pop(key, None)
        full_jd.record(flow, key, job, "incomplete", "不同来源的同一岗位 ID 存在身份疑点或审核信息冲突。",
                       code="job_identity_unverified")
        s["jd_reviews"][key]["review_source"] = plan["conflicts"][key][0]
        return
    if kind == "review_reused":
        if not parallel_lanes.reviewed_card(prior, job):
            lane.setdefault("pending", []).insert(0, job)
            lane.setdefault("force_full_ids", []).append(key)
        return
    if kind == "incomplete" and event.get("code") == "job_identity_unverified":
        pool["pending_reviews"].pop(key, None)
        candidate = plan["candidates"].get(key)
        if candidate and candidate["status"] == "ready":
            candidate.update(status="incomplete", reason=event["detail"])
    elif (key in pool["pending_reviews"] or prior and prior.get("status") in {"approved", "rejected", "duplicate"}
          and not recheck and not prior.get("recheck_pay_on_sighting")):
        return
    if kind == "card_excluded":
        if key in plan["unread"]:
            return
        old = s.get("card_exclusions", {}).get(key)
        if old and any(old.get(field) != event["match"].get(field) for field in ("rule", "evidence")):
            del s["card_exclusions"][key]
            lane.setdefault("force_full_ids", []).append(key)
            lane.setdefault("pending", []).insert(0, job)
            return
        row = {k: job.get(k) for k in ("jobId", "title", "company", "source_url", "source_tab_id")}
        row.update(event["match"], keyword=kw, page=lane["number"], batch=s["batch"]["batch_num"], review_source=source)
        s.setdefault("card_exclusions", {})[key] = row
        tiers.note_screened(s, key, card=True)
        _check_switch(flow, lane)
        flow.log("card_excluded", jobId=key, keyword=kw, **event["match"])
    elif kind == "incomplete":
        plan["unread"][key] = {**source, "reason": event["detail"]}
        full_jd.record(flow, key, job, "incomplete", event["detail"], code=event["code"])
        s["jd_reviews"][key]["review_source"] = source
    elif kind == "jd":
        s.get("card_exclusions", {}).pop(key, None)
        jd = {**job, **event["jd"], "surface_info": job, "index": 1}
        jd["salary"] = jd.get("salary_decrypted") or jd.get("salary") or job.get("salary")
        snapshot = {"jd": jd, "review_source": source}
        if signature:
            snapshot["jd_fingerprint"] = signature
        if scoped_job and not recheck:
            # A legacy peer can supply comparison evidence, but cannot decide the requested recheck.
            retry.setdefault("peer_review", snapshot)
            return
        pool["pending_reviews"][key] = snapshot
        return snapshot
    else:
        raise ValueError("无效的并行页面读取结果：" + kind)


def _schedule(flow):
    s, pool = flow.s, flow.s["parallel"]
    if s["cross_page"].get("retry") and s["round_plan"].get("subagent_count") and not s.get("subagent_wave"):
        # A withdrawn legacy wave can leave an unresolved review outside its private queue.
        s.update(phase="parallel_discovery", jd_batch_stage=None)
        return
    if (s.get("drain_approved") or s["cross_page"].get("early_delivery")) and not s["cross_page"].get("retry"):
        tiers.advance(flow)
        return
    if tiers.offer_stream(flow):
        return
    pending = pool["pending_reviews"]
    if pending:
        item = next(iter(pending.values()))
        source = item["review_source"]
        _select(flow, pool["lanes"][source["keyword"]])
        s.update(phase="judgment", jd_batch_stage="review", queue=[source["job"]], next_index=1, current_index=1,
                 jd_batch_reviews={}, processed=[], current_jd=item["jd"], decision=None)
        return
    s.update(phase="parallel_discovery", jd_batch_stage=None, current_index=0, next_index=0,
             queue=[], current_jd=None, decision=None)
    plan = s["cross_page"]
    if s.get("subagent_wave"):
        return
    if plan.get("discovery_policy") and tiers.trigger(flow, "deliver"):
        return
    if _work(s) or _replacement_parents(s):
        return
    if (plan.get("recommendation_only") and not plan.get("deferred_keywords")
            and all(kw in plan["finished_pages"] for kw in _sources(s))):
        plan["discovery_sealed"] = True
    if not plan.get("deferred_keywords") and (not tiers.adaptive(s) or plan.get("discovery_sealed")):
        tiers.advance(flow)
    else:
        s["phase"] = "parallel_wait"


def after_review(flow):
    """Remove exactly the decision committed by the locked coordinator, then expose the next snapshot."""
    s = flow.s
    job = s["queue"][s["next_index"] - 1]
    snapshot = s["parallel"]["pending_reviews"].pop(job["jobId"], {})
    if snapshot.get("jd_fingerprint"):
        s["jd_reviews"][job["jobId"]]["jd_fingerprint"] = snapshot["jd_fingerprint"]
    _check_switch(flow, s["parallel"]["lanes"][s["page"]["current_keyword"]])
    _schedule(flow)


def _incidents(pool):
    if "safety_incidents" in pool:
        return pool["safety_incidents"]
    if "safety_source" not in pool:
        return []
    kw = pool["safety_source"]
    old = pool.get("safety_error") or {}
    return [{"keyword": kw, "tab_id": pool["lanes"][kw].get("incident_tab"),
             "code": old.get("code", "risk_control"), "detail": old.get("detail", "原标签待核验。")}]


def _record_incident(pool, lane, exc, incident_tab=None):
    incidents = _incidents(pool)
    kw = lane["keyword"]
    tid = getattr(exc, "incident_tab", None) or incident_tab or lane.get("incident_tab")
    if tid is None:
        marker = lane.get("opening") or lane.get("pending_filter") or lane.get("target") or {}
        tid = marker.get("tab_id") or marker.get("tabId")
    incident = {"keyword": kw, "tab_id": tid, "code": exc.code, "detail": str(exc)}
    if not any((i["keyword"], i["tab_id"], i["code"]) == (kw, tid, exc.code) for i in incidents):
        incidents.append(incident)
    pool["safety_incidents"] = incidents
    pool.setdefault("safety_source", kw)
    pool.setdefault("safety_error", {"code": exc.code, "detail": str(exc)})
    if tid is not None:
        lane["incident_tab"] = tid


def _mark_incident(flow, lane, exc):
    _record_incident(flow.s["parallel"], lane, exc)
    _select(flow, lane)
    incident_tab = getattr(exc, "incident_tab", None) or lane.get("incident_tab")
    if incident_tab:
        lane["incident_tab"] = incident_tab
    if (not lane.get("target") or lane.get("opening") or lane.get("pending_filter")
            or (incident_tab is not None and incident_tab != lane["target"]["tab_id"])):
        # The prior coordinator cursor may still refer to another worker. The
        # partial opening record remains available to inspect the incident tab.
        flow.s.update(tab_id=None, target_page=None, borrowed_tab=None, work_id=None)
        flow.driver = None
    flow.save()


def _remember_stop(flow, lane, exc):
    _mark_incident(flow, lane, exc)
    raise exc


def recheck_safety(flow):
    pool = flow.s.get("parallel") or {}
    incidents = _incidents(pool)
    page = None
    reopen, inventories = {}, []
    # Never partially clear a wave. A later acknowledgment must recheck even
    # the sites previously clear, as their account or challenge may have changed.
    for incident in incidents:
        lane = pool["lanes"][incident["keyword"]]
        original = dict(lane)
        if incident["tab_id"] is not None:
            original["incident_tab"] = incident["tab_id"]
        else:
            original.pop("incident_tab", None)
        try:
            observed = parallel_lanes.recheck_lane_safety(original, **_params(flow, lane),
                                                         incident_code=incident["code"], observed_tabs=inventories)
        except BrowserError:
            pool.update(safety_source=incident["keyword"],
                        safety_error={"code": incident["code"], "detail": incident["detail"]})
            flow.cp.save(refresh_views=False)
            raise
        if observed and observed.get("reopen_source_tab"):
            reopen[incident["keyword"]] = observed["reopen_source_tab"]
        page = observed or page
    if incidents:
        if not flow.s.get("subagent_wave") and flow.s["round_plan"].get("subagent_count"):
            # Older checkpoints left withdrawn host IDs registered. A human
            # platform acknowledgment does not attest those agents are alive.
            from subagent_coordinator import retire_roster
            retire_roster(pool, unanchored_only=True)
        if inventories:
            # Reuse the verified snapshots. A still-visible but unowned tab is
            # not closed; neither are active leases, user tabs or incident pages.
            protected = {i["tab_id"] for i in incidents}
            source_lifecycle.release_verified_absences(flow, set.union(*inventories), protected)
        for keyword, tid in reopen.items():
            pool["lanes"][keyword]["reopen_after_challenge"] = tid
        for incident in incidents:
            pool["lanes"][incident["keyword"]].pop("incident_tab", None)
        pool.pop("safety_source", None)
        pool.pop("safety_error", None)
        pool.pop("safety_incidents", None)
        return page


def prepare_sources(flow, keywords, *, suspended=None, single_recheck=False, host_identity_only=False):
    s = flow.s
    lanes = s["parallel"]["lanes"]
    ready = []
    # This inventory lives only within one coordinator call. Any page recovery
    # or navigation invalidates it; every reader still verifies its real page.
    inventory = {}
    for kw in keywords:
        if suspended and suspended():
            break
        check_stop_requested()
        if kw not in lanes:
            s["page"]["pages_processed"] += 1
            lanes[kw] = dict(keyword=kw, status="active", number=s["page"]["pages_processed"])
            if source_query(kw, s["round_plan"]):
                s["page"]["tried_keywords"].append(kw)
                s["page"]["keyword_runs"].append(dict(keyword=kw, exhausted=False, delivered=0,
                        direction=next((g for g, words in s["page"]["direction_groups"].items() if kw in words), "")))
        lane = lanes[kw]
        old = deepcopy(lane.get("target"))
        try:
            registered = old is not None and s.get("source_tabs", {}).get(str(old["tab_id"])) == old
            parent_key = next((key for key, successor in s["cross_page"].get("recommendation_successors", {}).items()
                               if successor == kw), None)
            replacing = (lanes.get(parent_key) or {}).get("target") if parent_key is not None else None
            parallel_lanes.prepare_lane(lane, **_params(flow, lane), scan_foreground=not ready, tab_inventory=inventory,
                                         host_identity_only=host_identity_only,
                                        checkpoint=lambda _: flow.cp.save(refresh_views=False),
                                        before_open=lambda ids, owned_ids, single_close_blocked=False: source_lifecycle.before_open(
                                            flow, replacing=replacing, visible_ids=ids, owned_ids=owned_ids,
                                            allow_suspend=single_recheck, opening=lane.get("opening"),
                                            single_close_blocked=single_close_blocked))
            _binding(flow, lane, old)
        except BrowserError as exc:
            if exc.code not in LOCAL_STOPS:
                _remember_stop(flow, lane, exc)
            if single_recheck:
                raise
            _unavailable(flow, lane, exc.code, str(exc))
        else:
            if lane.get("code") == "page_limit_reached":
                lane.update(status="active")
                lane.pop("code")
                lane.pop("waiting_page_count", None)
                lane.pop("reason", None)
                s["cross_page"].get("deferred_keywords", {}).pop(kw, None)
            ready.append(kw)
            if registered and inventory.get("unchanged"):
                continue
        flow.cp.save(refresh_views=False)
    return ready


def _park_detail_stall(flow, old, lane, observation, *, recheck):
    """Only distinct, guarded empty-detail timeouts may retire this discovery source."""
    s = flow.s
    plan = s.get("cross_page") or {}
    if recheck or not plan.get("recommendation_only") or lane.get("status") != "active":
        return
    history = old.get("detail_failure_streak") or []
    kind = observation["kind"]
    if kind == "jd":
        lane.pop("detail_failure_streak", None)
        lane.pop("detail_replacement", None)
        return
    if kind != "incomplete":
        return
    proof = observation.get("detail_load_failure") or {}
    target = lane.get("target") or {}
    tab = target.get("tab_id")
    registered = s.get("source_tabs", {}).get(str(tab)) or {}
    job = observation.get("job") or {}
    work, at = proof.get("work"), proof.get("at")
    if (observation.get("code") != "incomplete_jd" or not work or work != s.get("work_id")
            or type(at) not in (int, float) or not 0 <= time() - at <= 180
            or type(tab) is not int or tab <= 0 or target.get("borrowed") is not False
            or target.get("released") or target.get("created_in_round") != s.get("round_id")
            or target.get("session") != s.get("bridge_session")
            or old.get("target") != target or registered != target
            or lane.get("account_name") != s.get("account_name")
            or job.get("source_tab_id") != tab or job.get("source_url") != target.get("url")
            or not job.get("jobId") or lane.get("opening") or lane.get("pending_filter")):
        lane.pop("detail_failure_streak", None)
        return
    if history and (history[-1]["work"] != work or not 0 <= at - history[-1]["at"] <= 180):
        history = []
    if job["jobId"] in {item["job_id"] for item in history}:
        return
    evidence = {"job_id":job["jobId"], "work":work, "at":at}
    history = lane["detail_failure_streak"] = [*history[-DETAIL_FAILURES_PER_SOURCE+1:], evidence]
    if (len(history) < DETAIL_FAILURES_PER_SOURCE or s.get("inflight") or s.get("pending_revision")
            or s.get("pending_page") or s.get("serial_safety_incident")
            or plan.get("retry") or plan.get("early_delivery") or s.get("drain_approved")
            or _incidents(s["parallel"]) or read_json(flow.root / "batch_delivery_stop.json")):
        return
    from subagent_coordinator import wave_incident
    if wave_incident(s):
        return
    check_stop_requested()
    # Existing rotation considers a queue empty only when no active candidate
    # can be scheduled on the old page. Keep each unread card and cursor as-is
    # for audit/resighting, but never carry its old tab proof into a new page.
    lane["detail_parked_pending"] = lane.pop("pending", [])
    lane["guarded_park_time"], lane["guarded_park_work"] = at, work
    exhausted = bool(lane.get("detail_replacement"))
    _park(flow, lane, DETAIL_STALL_LIMIT if exhausted else DETAIL_STALL,
          "替补页仍连续未加载职位详情，已停止自动换页。"
          if exhausted else "同一推荐页连续未加载不同岗位的详情，保存未读名片并等待安全补位。")


def accept_observation(flow, keyword, cursor, observation, *, recheck=False):
    s = flow.s
    lanes = s["parallel"]["lanes"]
    old = lanes[keyword]
    old_batch, new_batch = old.get("batch", {}), cursor.get("batch", {})
    s["total_scrolls_all"] += max(0, new_batch.get("total_scrolls", 0) - old_batch.get("total_scrolls", 0))
    s["total_batches_all"] += max(0, new_batch.get("batch_num", 0) - old_batch.get("batch_num", 0))
    new_ids = set(cursor.get("seen_ids", [])) - set(old.get("seen_ids", []))
    index = s.get("round_discovered_ids")
    if index is not None and s["cross_page"].get("recommendation_only"):
        # Only the first committed observation earns this feed credit, including across restarts.
        cursor["global_new_count"] = old.get("global_new_count", 0) + sum(key not in index for key in new_ids)
    tiers.count_new_discoveries(s, new_ids)
    # The list window was already cached when its jobs entered pending. Append
    # only newly observed or changed surfaces, including changes to an existing ID.
    previous = {j["jobId"]: j for j in old.get("pending", [])}
    observed = list(cursor.get("pending", []))
    if observation.get("job"):
        observed.append(observation["job"])
    cards = [j for j in observed if previous.get(j["jobId"]) != j]
    if cards:
        flow.ledger.cache_surface(cards)
    if observation["kind"] in {"jd", "review_reused", "card_excluded", "incomplete"}:
        counts = cursor.setdefault("reader_events", {})
        kind = observation["kind"]
        counts[kind] = counts.get(kind, 0) + 1 + len(observation.get("reused_jobs", ())) + len(observation.get("missing_jobs", ()))
    lanes[keyword] = cursor
    staged = _merge(flow, cursor, observation, recheck=recheck)
    for job in observation.get("reused_jobs", ()):
        _merge(flow, cursor, {"kind": "review_reused", "job": job})
    for job in observation.get("missing_jobs", ()):
        _merge(flow, cursor, dict(kind="incomplete", job=job, code="stale_job", detail=parallel_lanes.MissingCardError.absent))
    _park_detail_stall(flow, old, cursor, observation, recheck=recheck)
    return staged


def discover(flow):
    s = flow.s
    require_discovery(flow)
    if "safety_source" in s["parallel"]:
        incident = s["parallel"].get("safety_error", {})
        raise BrowserError(incident.get("code", "risk_control"), incident.get("detail", "原标签待核验。"))
    if s.get("inflight") or s["cross_page"].get("early_delivery"):
        raise ValueError("先完成已读取岗位的审核、投递或回执核验。")
    limit = flow.target_state()
    if limit in {"target_reached", "daily_limit"}:
        return flow.halt(limit, "已达到本轮目标或平台当日限额。")
    if s["parallel"]["pending_reviews"]:
        # A previous process persisted worker events before it could expose the
        # first semantic review. Drain them without advancing any source.
        _schedule(flow)
        flow.save()
        return _result(flow)
    lanes = s["parallel"]["lanes"]
    ready = prepare_sources(flow, discovery_work(flow)[:s["round_plan"]["parallel_pages"]])
    # A worker can mutate only its private lane copy. The coordinator commits the
    # returned cursor and observation together; a crash can replay a read, never a click.
    stop = Event()
    failure = None
    if ready:
        reviews = dict(s.get("jd_reviews", {}))
        with ThreadPoolExecutor(max_workers=len(ready)) as workers:
            futures = {}
            claimed = {}
            for kw in ready:
                cursor = deepcopy(lanes[kw])
                if len(recommendation_keys(s["cross_page"])) > 1:
                    if not parallel_lanes.prepare_reader_work(cursor, s, claimed):
                        continue
                    claim = parallel_lanes.claim_card(cursor)
                    if claim:
                        claimed[claim["jobId"]] = claim
                future = workers.submit(copy_context().run, parallel_lanes.advance_lane, cursor,
                                        **_params(flow, cursor), stop_event=stop, reviews=reviews)
                futures[future] = kw, cursor
            for future in as_completed(futures):
                kw, cursor = futures[future]
                try:
                    observation = future.result()
                except BrowserError as exc:
                    if exc.code not in LOCAL_STOPS:
                        stop.set()
                        _record_incident(s["parallel"], lanes[kw], exc, cursor.get("incident_tab"))
                        if failure is None:
                            failure = (lanes[kw], exc)
                    else:
                        _unavailable(flow, lanes[kw], exc.code, str(exc))
                else:
                    accept_observation(flow, kw, cursor, observation)
                flow.cp.save(refresh_views=False)
    if failure is not None:
        _remember_stop(flow, *failure)
    _schedule(flow)
    flow.save()
    return _result(flow)


def _hold_stream_head(flow, *, keyword=None):
    """Persist an authorized non-protected queue hold, without any attempt."""
    s, args = flow.s, flow.args
    plan, pool = s["cross_page"], s["parallel"]
    quota = plan.get("static_quota")
    if (s.get("phase") != "queue" or s.get("jd_batch_stage") != "stream"
            or not quota or not plan.get("recommendation_only") or not args.reason.strip()
            or s.get("inflight") or s.get("subagent_wave") or s.get("pending_revision")
            or s.get("pending_page") or s.get("drain_approved") or s.get("target_met")
            or plan.get("retry") or plan.get("early_delivery") or pool.get("pending_reviews")
            or s.get("serial_safety_incident") or s.get("revision_cleanup_incident") or s.get("ending_incidents")
            or _incidents(pool) or read_json(flow.root / "batch_delivery_stop.json")):
        raise ValueError("当前无法暂缓发送队首：只允许在无活动工单、发送或平台暂停的续查阶段操作。")
    key = flow.job()["jobId"]
    row = plan["candidates"].get(key)
    if (keyword is None and args.job_id != key or not row or row.get("status") != "ready"
            or row.get("tier") not in plan["tiers"] or row["tier"] in quota["protected_tiers"]
            or flow.ledger.get_operation(flow.operation_id()) or flow.ledger.delivery_blocks(s,(key,))):
        raise ValueError("只暂缓指定、已审核且从未尝试的非保护档队首，不改原操作或审批。")
    kind = ("source_refill" if keyword is not None else
            "priority_hold" if tiers.quota_allows(flow, row["tier"]) else "quota_hold")
    hold = {"keyword":keyword, "reason":args.reason.strip(), "kind":kind}
    if keyword is None:
        hold["audit_receipt"] = _deferred_audit_receipt(s, key, row, s.get("execution_audits", {}).get(key) or {})
    plan.setdefault("refill_deferred", {})[key] = hold
    s.update(phase="parallel_discovery", jd_batch_stage=None, queue=[], jd_batch_reviews={}, next_index=0,
             current_index=0, jd_delivery_order=[], processed=[], current_jd=None, decision=None)
    event = "delivery_deferred_for_source_slot" if keyword is not None else "delivery_deferred_for_discovery"
    flow.log(event, jobId=key, keyword=keyword, tier=row["tier"], reason=args.reason.strip(), kind=kind)
    return key


def _defer_stream_for_slot(flow, keyword, lane, retry_tab=None):
    """Verify the exact refill route before putting its obstructing job aside."""
    s, args = flow.s, flow.args
    plan, pool = s["cross_page"], s["parallel"]
    quota = plan.get("static_quota") or {}
    source = next((k for k, child in plan.get("recommendation_successors", {}).items()
                   if child == keyword), None)
    parent = pool["lanes"].get(source, {}).get("target") or {}
    registered = s.get("source_tabs", {}).get(str(parent.get("tab_id"))) or {}
    if (not quota or not plan.get("recommendation_only")
            or (not retry_tab and (lane.get("code") not in {"account_unverified", "page_limit_reached", "stale_page", "wrong_landing"}
                                   or lane.get("opening") or lane.get("pending_filter")))
            or lane.get("target")
            or source is None or not parent.get("released") or not registered.get("released")
            or parent.get("session") != s.get("bridge_session") or parent.get("borrowed") is not False
            or parent.get("created_in_round") != s.get("round_id")
            or any(registered.get(k) != parent.get(k) for k in ("tab_id", "session", "url", "keyword", "created_in_round", "borrowed"))
            or (not retry_tab and source_lifecycle.checkpoint_page_count(s) >= s["round_plan"]["parallel_pages"])):
        raise ValueError("未确认可补位的推荐来源，保留原审批。")
    return _hold_stream_head(flow, keyword=keyword)


def dispatch(flow):
    s, args = flow.s, flow.args
    if not enabled(s) or "parallel" not in s:
        return None
    step, phase = args.step, s["phase"]
    if step == "defer-delivery":
        if not any(lane.get("status") == "active" and (lane.get("target") or {}).get("tab_id")
                   and not (lane.get("target") or {}).get("released") for lane in s["parallel"]["lanes"].values()):
            raise ValueError("没有已绑定的续查来源；请先处理对应标签的恢复。")
        key = _hold_stream_head(flow)
        flow.save()
        return {**_result(flow), "deferred_job_id":key}
    if step in {"recheck-source-slots","recheck-receipt-slot"}:
        try:
            return (source_lifecycle.recheck_receipt_slot(flow) if step == "recheck-receipt-slot"
                    else recheck_source_slots(flow))
        except BrowserError as exc:
            if exc.code in parallel_lanes.GLOBAL_STOPS:
                # Preserve the precise visible warning; don't attach to a
                # different page to mark a handoff or consume a retention flag.
                return flow.halt(exc.code, str(exc), incident_tab=getattr(exc, "incident_tab", None))
            return _wait_for_new_page_evidence(
                {**_result(flow), "code":exc.code, "detail":str(exc),
                 "verified_closed_tab_ids":[], "control_point":"manual_page_release"}, step)
    if step == "subagent-expand-receipt-slot":
        from subagent_coordinator import expand_receipt_slot
        try:
            return expand_receipt_slot(flow)
        except BrowserError as exc:
            if exc.code in parallel_lanes.GLOBAL_STOPS:
                return flow.halt(exc.code,str(exc),incident_tab=getattr(exc,"incident_tab",None))
            return {**_result(flow),"code":exc.code,"detail":str(exc),"expanded":False}
    if s["round_plan"].get("subagent_count"):
        import subagent_coordinator
        if step in {"subagent-dispatch", "subagent-join", "subagent-cancel", "subagent-register", "subagent-inbox", "subagent-pump"}:
            return subagent_coordinator.run(flow)
        if step == "parallel-discover" or (s["cross_page"].get("retry") and step in {"read", "write-decision", "decide"}):
            raise ValueError("本轮须由绑定来源的真实分身审核。请按 subagent-dispatch 的工单继续。")
    if step == "parallel-discover":
        return discover(flow)
    if step == "seal-discovery" and phase == "parallel_wait":
        s["phase"] = "tier_discovery"
        try:
            return flow.seal_discovery()
        except ValueError:
            s["phase"] = phase
            raise
    if step == "revisit-source" and phase in {"parallel_wait", "parallel_discovery", "queue"}:
        kw = args.keyword.strip()
        lane = s["parallel"]["lanes"].get(kw)
        if not lane or lane["status"] != "parked" or not args.reason.strip():
            raise ValueError("需指明尚未查完的来源及值得续查的新依据。")
        if lane.get("code") in {DETAIL_STALL, DETAIL_STALL_LIMIT}:
            raise ValueError("已保存详情未加载的来源；不会在同一故障页反复读岗。")
        retry_tab = None
        if lane.get("pending_filter") and lane.get("opening") and lane.get("code") in {"page_filter_unverified", "account_unverified", "stale_page"}:
            retry_tab = parallel_lanes.pending_owned_filter_tab(lane, session=s.get("bridge_session"),
                                                               round_id=s.get("round_id"), account=s.get("account_name"))
            attempts = (lane.get("same_tab_filter_retry") or {}).get("attempts", 0)
            if not retry_tab or retry_tab in source_lifecycle._dependencies(s) or attempts >= 2:
                raise ValueError("原待筛选页已保留或未能核实归属，或已用完两次重试；不动其他页。")
        deferred = _defer_stream_for_slot(flow, kw, lane, retry_tab) if phase == "queue" else None
        if retry_tab:
            lane["same_tab_filter_retry"] = {"tab_id":retry_tab, "attempts":attempts + 1}
        s["cross_page"]["deferred_keywords"].pop(kw, None)
        lane.update(status="active", reason="", code="")
        lane.pop("recheck", None)
        lane.get("batch", {}).update(stable=0, exhausted=False, exhaust_verified=False, exhaust_reason="")
        lane.get("batch", {})["scroll_budget_start"] = lane.get("batch", {}).get("total_scrolls", 0)
        stats = s["cross_page"].get("condition_counts", {}).get(kw)
        if stats:
            stats["no_new_top"] = 0
        s["cross_page"].setdefault("condition_events", []).append(dict(action="revisit", keyword=kw, reason=args.reason))
        s["phase"] = "parallel_discovery"
        flow.save()
        return {**_result(flow), "deferred_job_id":deferred} if deferred else _result(flow)
    if step == "start-delivery" and phase in {"parallel_wait", "parallel_discovery"}:
        rule = s["cross_page"].get("discovery_policy", {}).get("start_delivery_when", {})
        if not args.reason.strip() or "condition" not in rule or not tiers.trigger(flow, "deliver", args.reason):
            raise ValueError("需声明自定义转投条件，待整组读完并审核后，说明已满足的依据。")
        flow.save()
        return _result(flow)
    if step == "evolve" and phase == "parallel_discovery":
        kw = args.keyword.strip()
        lane = s["parallel"]["lanes"].get(kw)
        if (not source_query(kw, s["round_plan"]) or not lane or lane["status"] != "active" or not args.reason.strip()
                or not s["cross_page"].get("discovery_policy", {}).get("switch_when")
                or not lane.get("seen_ids")):
            raise ValueError("需指明在核查的关键词，并给出本轮自定义换词条件已满足的依据。")
        _park(flow, lane, "switch_condition", args.reason.strip())
        _schedule(flow)
        flow.save()
        return _result(flow)
    if step in {"build-queue", "next-batch", "navigate-search", "add-keyword"}:
        raise ValueError("并行搜索来源由协调入口统一调度，请按 status.next 继续。")
    return None
