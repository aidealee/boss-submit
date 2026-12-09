"""Round-wide discovery, review and delivery coordination under the normal run lock."""
from concurrent.futures import ThreadPoolExecutor, as_completed
from contextvars import copy_context
from copy import deepcopy
from threading import Event

from browser import BrowserError, review_fingerprint, same_reviewed_job
import full_jd
import parallel_lanes
import source_lifecycle
from round_plan import recommendation_keys, recommendation_replacements_left, reserve_recommendation, source_query
import tiers
from storage import check_stop_requested


LOCAL_STOPS = parallel_lanes.LOCAL_STOPS | {"incomplete_jd", "stale_job", "job_identity_unverified", "page_timeout"}


def enabled(state):
    plan = state.get("round_plan", {})
    return "subagent_count" in plan or plan.get("parallel_pages", 1) > 1


def next_step(state):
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
        if state["cross_page"].get("recommendation_only"):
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
        if "reader_events" in lanes[kw]:
            row["reader_events"] = dict(lanes[kw]["reader_events"])
    return list(results.values())


def summary(state):
    pool = state.get("parallel", {})
    native = {}
    if state["round_plan"].get("subagent_count"):
        wave = state.get("subagent_wave") or {}
        native = {"subagent_count": state["round_plan"]["subagent_count"],
                  "agents": dict(pool.get("registered_agents") or pool.get("agents", {})), "wave_id": wave.get("id"),
                  "assigned_slots": [t["slot"] for t in wave.get("tickets", [])]}
    if (state["cross_page"].get("recommendation_only") or len(recommendation_keys(state["round_plan"])) > 1):
        from insights import recommendation_coverage
        native["recommendation_coverage"] = recommendation_coverage(state)
    scope = state["cross_page"]
    if scope.get("recommendation_only"):
        from insights import recommendation_rotation
        native["recommendation_rotation"] = recommendation_rotation(state)
    return {**native, "parallel_pages": state["round_plan"]["parallel_pages"],
            "safety_incidents": list(_incidents(pool)),
            "pending_review_ids": list(pool.get("pending_reviews", {})),
            "source_yields": source_yields(state),
            "sources": [{"keyword": kw, "status": lane["status"], "reason": lane.get("reason"),
                         "tab_id": (lane.get("target") or {}).get("tab_id"),
                         "seen": len(lane.get("seen_ids", [])), "pending_cards": len(lane.get("pending", []))}
                        for kw, lane in pool.get("lanes", {}).items()]}


def _result(flow):
    result = {"next": flow.next_step(), "phase": flow.s["phase"], "parallel": summary(flow.s),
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
    return dict(profile=flow.profile, plan=s["round_plan"], filters=flow.page_filters(lane["keyword"]),
                account=s["account_name"], daemon_url=flow.args.daemon_url,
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
    return [key for key in waiting if count < min(limit, lanes[key].get("waiting_page_count", limit))]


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
    stalls = {"coverage_unverified", "empty_list"}
    reserved = {key for key in initial if key not in successors and (key in active or
                (lanes.get(key, {}).get("status") == "parked" and lanes[key].get("code") in stalls))}
    parents = []
    for key in keys:
        lane = lanes.get(key, {})
        slot = lane.get("agent_slot")
        if (lane.get("status") != "parked" or lane.get("code") not in stalls
                or not lane.get("target") or lane.get("opening") or lane.get("pending_filter")
                or key in successors or key in active or slot in busy_slots):
            continue
        if (key in replaced_feeds and "recommendation_replacement_limit" not in plan and
                (not lane.get("global_new_count") or remaining <= len(reserved))):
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
    if code in {"empty_list", "stale_page", "page_timeout"} and not lane.get("recheck"):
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
        _unavailable(flow, lane, event["code"], event["detail"])
        return
    if kind in {"window", "stopped"}:
        return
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
    reopen = {}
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
                                                         incident_code=incident["code"])
        except BrowserError:
            pool.update(safety_source=incident["keyword"],
                        safety_error={"code": incident["code"], "detail": incident["detail"]})
            flow.cp.save(refresh_views=False)
            raise
        if observed and observed.get("reopen_source_tab"):
            reopen[incident["keyword"]] = observed["reopen_source_tab"]
        page = observed or page
    if incidents:
        for keyword, tid in reopen.items():
            pool["lanes"][keyword]["reopen_after_challenge"] = tid
        for incident in incidents:
            pool["lanes"][incident["keyword"]].pop("incident_tab", None)
        pool.pop("safety_source", None)
        pool.pop("safety_error", None)
        pool.pop("safety_incidents", None)
        return page


def prepare_sources(flow, keywords, *, suspended=None, single_recheck=False):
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
                                        checkpoint=lambda _: flow.cp.save(refresh_views=False),
                                        before_open=lambda ids, owned_ids: source_lifecycle.before_open(
                                            flow, replacing=replacing, visible_ids=ids, owned_ids=owned_ids,
                                            allow_suspend=single_recheck, opening=lane.get("opening")))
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


def dispatch(flow):
    s, args = flow.s, flow.args
    if not enabled(s) or "parallel" not in s:
        return None
    step, phase = args.step, s["phase"]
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
    if step == "revisit-source" and phase in {"parallel_wait", "parallel_discovery"}:
        kw = args.keyword.strip()
        lane = s["parallel"]["lanes"].get(kw)
        if not lane or lane["status"] != "parked" or not args.reason.strip():
            raise ValueError("需指明尚未查完的来源及值得续查的新依据。")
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
        return _result(flow)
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
