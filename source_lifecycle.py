"""Dispose of saved, task-owned list tabs when their last live dependency is gone."""
from hashlib import sha256
from urllib.parse import urlsplit

import parallel_lanes
from browser import Browser, BrowserError
from storage import check_stop_requested, now, read_json, write_json


def after_step(flow, result):
    s, step = flow.s, flow.args.step
    if (not s.get("account_name") or not (s.get("source_tabs") or s.get("superseded_source_tabs"))
            or (result.get("code") and result["code"] != "target_reached")
            or step in {"status", "probe-read", "doctor", "setup", "rules", "rule-stats", "plan-status",
                        "cache", "subagent-inbox", "import-history", "reconcile", "acknowledge-quota", "recheck-source-slots", "recheck-receipt-slot", "subagent-expand-receipt-slot", "defer-delivery"}
            or step == "revisit-source" and result.get("deferred_job_id")):
        return False
    if step == "end-round" and unsettled_predecessor(flow):
        return False
    if step == "subagent-pump" and not any(result.get(k) for k in ("results", "renewed_slots", "drained")):
        return False
    return True


def retire_legacy_inbox(flow):
    """Release only the temporary inbox left by an interrupted 2.4.4/2.4.5 visit."""
    state = flow.s
    marker = state["chat_receipt_visit"]
    driver = flow.browser()
    if (marker.get("round") != (state.get("round_id") or state.get("session_id"))
            or marker.get("session") != state.get("bridge_session") or driver.session != marker.get("session")
            or (marker.get("attempt") or {}).get("account_name") != state.get("account_name")
            or not state.get("account_name")):
        raise BrowserError("account_mismatch", "旧核账页归属与原轮或账号不符")
    owned = driver._command("list_tabs")["tabs"]
    visible = driver._command("list_browser_tabs")["tabs"]
    boss_tabs = [t for t in visible if (urlsplit(t.get("url") or "").hostname or "").split(".")[-2:] == ["zhipin", "com"]]
    driver._check_challenge_urls(owned + boss_tabs)
    tid = marker.get("tab_id")
    if tid is None:
        new = [t for t in owned if t["tabId"] not in marker["before"] and t.get("borrowed") is False]
        if len(new) > 1:
            raise BrowserError("stale_page", "旧核账操作中断后，无法唯一识别当时的新标签")
        tid = new[0]["tabId"] if new else None
    tab = next((r for r in owned if r["tabId"] == tid), None)
    if tab and getattr(driver, "listing_can_consume_keep", False):
        raise BrowserError("page_limit_reached", "旧核账页的保留状态不能无损核实，保留现场。")
    if tab and tab.get("borrowed") is False and not tab.get("keep") and tid not in state.get("retained_tab_ids", ()):
        url = urlsplit(tab.get("url") or "")
        if url.scheme == "https" and url.netloc == driver.plan["urls"]["host"] and url.path.rstrip("/") == "/web/geek/chat":
            prior = driver.tab_id
            try:
                attached = driver._command("attach_tab", {"tabId": tid})
                if (attached.get("tabId") != tid or attached.get("borrowed") is not False
                        or attached.get("keep") or attached.get("url") != tab["url"]):
                    raise BrowserError("stale_page", "旧核账标签归属已变更，保留现场")
                driver.tab_id = tid
                guard = driver._op("inspect", {"retireLegacyInbox": True})
                if guard.get("url") != tab["url"]:
                    raise BrowserError("wrong_landing", "旧核账标签的地址已变化")
                driver._check_bound_account(guard.get("user"))
                result = driver._command("close_tab", {"tabId": tid})
                if result.get("closed") is not True or any(t["tabId"] == tid for t in driver._command("list_browser_tabs")["tabs"]):
                    raise BrowserError("stale_page", "未确认旧核账页已关闭")
            except BrowserError as exc:
                exc.incident_tab = tid
                raise
            finally:
                driver.tab_id = prior
    # A user-kept, unrelated or already restored tab is left untouched. Any
    # displaced job source is recovered by its ordinary list binding when needed.
    del state["chat_receipt_visit"]
    flow.cp.save(refresh_views=False)


def retain(flow):
    s, tid = flow.s, flow.args.tab_id
    registered = {**s.get("superseded_source_tabs", {}), **s.get("source_tabs", {})}
    if (not isinstance(tid, int) or tid < 1 or str(tid) not in registered
            or registered[str(tid)].get("released")):
        raise ValueError("请指定本轮已登记且尚未关闭的来源标签编号。")
    keep = set(s.get("retained_tab_ids", []))
    if flow.args.clear_retention:
        keep.discard(tid)
    else:
        keep.add(tid)
    s["retained_tab_ids"] = sorted(keep)
    flow.cp.save(refresh_views=False)
    return {"retained_tab_ids": sorted(keep), "next": flow.next_step()}


def _dependencies(s):
    # Durable approvals, unread observations and recorded unknown receipts can
    # be recovered by their source binding/job or reconciled by operation ID.
    # Only a live operation or explicit user retention requires a physical tab.
    needed = set(s.get("retained_tab_ids", ()))
    handoff = s.get("parallel", {}).get("slot_chat_handoff") or {}
    if type(handoff.get("tab_id")) is int:
        needed.add(handoff["tab_id"])
    needed.update(mark["tab_id"] for mark in (s.get("parallel",{}).get("slot_saved_detail_handoffs") or {}).values()
                  if isinstance(mark,dict) and type(mark.get("tab_id")) is int)
    visit = s.get("chat_receipt_visit") or {}
    if visit.get("tab_id"):
        needed.add(visit["tab_id"])
    needed.update(v["job"]["source_tab_id"] for v in s.get("saved_detail_visits", {}).values())
    retry = s.get("cross_page", {}).get("retry") or {}
    if retry.get("job", {}).get("recheck_detail_url"):
        needed.add(retry.get("source_tab_id"))
    needed.update(t["tab_id"] for t in (s.get("subagent_wave") or {}).get("tickets", ()))
    if s.get("inflight") or s.get("phase") in {"judgment", "decide", "sending"}:
        needed.add(s.get("tab_id"))
    intent = s.get("inflight") or {}
    if intent:
        origin = {s.get("tab_id"), intent.get("source_tab_id")}
        origin.update(j.get("source_tab_id") for j in s.get("queue", ()) if j["jobId"] == intent.get("jobId"))
        if not any(origin):
            origin.update(src["tab_id"] for registered in ("source_tabs", "superseded_source_tabs")
                          for src in s.get(registered, {}).values())
        needed.update(origin)
    for marker in s.get("reopening_sources", {}).values():
        needed.add(marker.get("tab_id"))
    return needed


def release_verified_absences(flow, present, protected):
    """On authorized recheck, reconcile physical bindings; never advance a logical cursor."""
    s = flow.s
    protected = protected | _dependencies(s)
    task = s.get("round_id") or s.get("session_id")
    for lane in s.get("parallel", {}).get("lanes", {}).values():
        target = lane.get("target") or {}
        tid = target.get("tab_id")
        src = s.get("source_tabs", {}).get(str(tid))
        if (not task or not src or type(tid) is not int or tid in present or tid in protected
                or lane.get("opening") or lane.get("pending_filter") or target.get("released")
                or src.get("created_in_round") != task or src.get("session") != s.get("bridge_session")
                or src.get("borrowed") is not False or target.get("borrowed") is not False
                or any(src.get(key) != target.get(key) for key in ("tab_id", "session", "url", "keyword"))):
            continue
        target["released"] = src["released"] = True
        current = s.get("target_page") or {}
        if current.get("tab_id") == tid and current.get("session") == src["session"]:
            current["released"] = True
        flow.log("source_tab_absent_on_recheck", tab_id=tid, keyword=lane["keyword"])


def _retired(flow, src, lane, finished):
    s, tid = flow.s, src["tab_id"]
    if lane:
        if lane.get("pending_filter") or lane.get("opening") or (lane.get("target") or {}).get("tab_id") != tid:
            return False
        return finished or bool(s.get("drain_approved")) or lane["status"] in {"parked", "exhausted"}
    if finished:
        return True
    if s.get("pending_page") or not s.get("target_page"):
        return False
    kw = src.get("keyword") or ""
    plan = s.get("cross_page")
    if tid == s.get("tab_id"):
        # A serial recommendation cursor can remain parked even after the last
        # replacement attempt. Only its saved source is needed for a revisit.
        if not (plan and plan.get("recommendation_only") and not s.get("parallel")
                and s.get("phase") in {"tier_next_page", "tier_discovery"}
                and kw in plan.get("deferred_keywords", {}) and kw in plan.get("parked_sources", {})):
            return False
    if not plan:
        return "saved_progress" in src
    if s.get("drain_approved"):
        return True
    parked = plan.get("parked_sources", {}).get(kw)
    if not parked:
        return kw in plan["finished_pages"]
    from workflow import SOURCE_PROGRESS
    return (parked.get("account_name") == s["account_name"] and parked.get("target", {}).get("tab_id") == tid
            and parked["target"].get("url") == src["url"] and parked.get("page", {}).get("current_keyword") == kw
            and all(key in parked.get("progress", {}) for key in SOURCE_PROGRESS))


def cleanup(flow, *, retiring_tab=None, before_navigation=False, unclosed=None):
    s = flow.s
    pool = s.get("parallel", {})
    if ((s.get("reopening_sources") and not before_navigation) or s.get("pending_revision")
            or s.get("serial_safety_incident") or s.get("ending_incidents")
            or s.get("revision_cleanup_incident") or "safety_source" in pool
            or s.get("phase") == "halted" and not s.get("target_met")):
        return {}
    finished = s.get("target_met") or s.get("phase") == "finished"
    task = s.get("round_id") or s.get("session_id")
    superseded = s.get("superseded_source_tabs", {})
    sources = s.get("source_tabs", {})
    retiring = []
    unfinished = {}
    for kw, lane in pool.get("lanes", {}).items():
        marker = lane.get("opening") or {}
        tid = marker.get("tab_id")
        if (type(tid) is int and tid not in marker.get("before", [tid]) and not lane.get("target")
                and lane.get("status") == "parked" and lane.get("code") == "account_unverified"
                and marker.get("round_id") == task and marker.get("session") == s.get("bridge_session")):
            # The create was journaled before navigation. This is not a binding
            # for reading jobs; it only identifies our unused tab for disposal.
            src = dict(tab_id=tid, session=marker["session"], url=marker["url"], keyword=kw,
                       created_in_round=task, borrowed=False)
            unfinished[tid] = lane
            retiring.append((str(tid), src, lane))
    for key, source in {**superseded, **sources}.items():
        if (source.get("created_in_round") != task or source.get("session") != s.get("bridge_session")
                or source.get("borrowed") or source.get("released") or not task):
            continue
        lane = pool.get("lanes", {}).get(source.get("keyword") or "") if key in sources else None
        if lane and (lane.get("target") or {}).get("tab_id") != source["tab_id"]:
            # A newer binding for the same keyword must never be closed in place of this one.
            lane = None
        if source["tab_id"] == retiring_tab or key not in sources or _retired(flow, source, lane, finished):
            retiring.append((key, source, lane))
    if not retiring or read_json(flow.root / "batch_delivery_stop.json"):
        return {}
    protected = _dependencies(s)
    retiring = [(key, src, lane) for key, src, lane in retiring if src["tab_id"] not in protected]
    if not retiring:
        return {}
    # All cursors, approvals, leases and reconciled receipts precede the first close.
    flow.cp.save(refresh_views=False)
    closed = []
    for key, src, lane in retiring:
        if s.get("subagent_wave"):
            # A worker may publish a platform incident while the coordinator
            # is checkpointing the previous source or closing another tab.
            from subagent_coordinator import wave_incident
            if wave_incident(s):
                break
        tid = src["tab_id"]
        try:
            if tid in unfinished:
                witnesses = (row["target"] for row in pool["lanes"].values() if row.get("target")
                             and row["status"] == "active" and not row["target"].get("released")
                             and row["target"]["tab_id"] not in protected)
                done = parallel_lanes.close_lane({"keyword": lane["keyword"], "target": src},
                        account=s["account_name"], session=s["bridge_session"], round_id=task,
                        daemon_url=flow.args.daemon_url, account_witness=next(witnesses, None))
            elif lane or key not in sources or not s.get("tab_id"):
                done = parallel_lanes.close_lane(lane or {"keyword": src.get("keyword") or "", "target": src},
                        account=s["account_name"], session=s["bridge_session"], round_id=task, daemon_url=flow.args.daemon_url)
            elif tid == s.get("tab_id"):
                done = flow.browser().close_idle_source(src, s["account_name"], release_current=True)
            else:
                done = flow.browser().close_idle_source(src, s["account_name"])
        except BrowserError as exc:
            if exc.code in parallel_lanes.LOCAL_STOPS:
                if unclosed is not None:
                    unclosed.add(tid)
                continue
            if lane:
                from parallel_coordinator import _mark_incident
                incident_tab = getattr(exc, "incident_tab", None)
                if incident_tab and incident_tab != tid:
                    lane = next((other for other in pool["lanes"].values()
                                 if (other.get("target") or {}).get("tab_id") == incident_tab), lane)
                _mark_incident(flow, lane, exc)
            else:
                s["revision_cleanup_incident"] = dict(code=exc.code, detail=str(exc), source=src, incident_tab=tid)
                flow.cp.save(refresh_views=False)
            raise
        if done:
            src["released"] = True
            if tid in unfinished:
                lane.pop("opening")
                lane.pop("pending_filter", None)
            elif lane:
                lane["target"]["released"] = True
            if tid == s.get("tab_id") and s.get("target_page"):
                s["target_page"]["released"] = True
                if not lane and not finished and (before_navigation or s.get("phase") in {"tier_next_page", "tier_discovery"}):
                    # resume can now return the saved next step without
                    # reopening this source. Explicit revisits use source_tabs.
                    s.update(tab_id=None, borrowed_tab=None)
                    flow.driver = None
            superseded.pop(key, None)
            closed.append(tid)
            flow.cp.save(refresh_views=False)
            flow.log("release_source_tab", tab_id=tid, keyword=src.get("keyword"))
        elif unclosed is not None:
            unclosed.add(tid)
    return {"closed": closed} if closed else {}


def claims_completed_round(state):
    return bool(state.get("target_met") and state.get("stop_reason") == "target_reached"
                and state.get("phase") in {"halted", "finished"})


def check_completed_round(flow):
    """A saved goal flag alone never authorizes terminal native cleanup."""
    from parallel_coordinator import _incidents, _rotation_audit_tabs
    s, pool = flow.s, flow.s.get("parallel", {})
    target = s.get("round_target")
    if (not claims_completed_round(s) or not s.get("round_id") or type(target) is not int or target <= 0
            or flow.ledger.confirmed_round_success(s["round_id"]) < target):
        raise BrowserError("completion_unverified", "旧轮确认送达尚未证实达标，不执行达标收尾。")
    if s.get("inflight") or unsettled_predecessor(flow):
        raise BrowserError("awaiting_receipts", "旧轮仍有未决回执，保留原页并按原操作号核账。")
    if s.get("subagent_wave"):
        raise BrowserError("worker_draining", "旧轮工单仍待收回，未执行达标收尾。")
    if (pool.get("pending_reviews") or _rotation_audit_tabs(s, flow=flow) != set()
            or s.get("pending_revision") or s.get("cross_page", {}).get("retry")):
        raise BrowserError("review_unsettled", "旧轮仍有待汇审核或独审，暂不收页。")
    notices = (read_json(flow.root / "batch_delivery_stop.json"), s.get("serial_safety_incident"),
               s.get("revision_cleanup_incident"), *s.get("ending_incidents", ()), *_incidents(pool))
    notice = next((n for n in notices if n), None)
    if notice or "safety_source" in pool:
        notice = notice or {}
        code = notice.get("code")
        if code not in parallel_lanes.GLOBAL_STOPS:
            code = "platform_state_changed"
        exc = BrowserError(code, notice.get("detail") or "原轮有平台或任务暂停记录，不能靠收页继续。")
        exc.incident_tab = notice.get("incident_tab") or notice.get("tab_id")
        raise exc


def _restore_missing_owned_evidence(flow):
    """Project a missing field only from a completed, digest-checked original source ticket."""
    from pathlib import Path
    from subagent_worker import _request, read_result
    s = flow.s
    restored = {}
    task, session, work = s["round_id"], s["bridge_session"], s.get("work_id")
    pool = s["parallel"]
    directory = (flow.root / "subagent_rounds" / task).resolve()
    for lane in pool["lanes"].values():
        target = lane.get("target") or {}
        tid, slot = target.get("tab_id"), lane.get("agent_slot")
        src = s["source_tabs"].get(str(tid)) or {}
        if (not work or type(tid) is not int or type(slot) is not int or not src or "borrowed" in src
                or src.get("released") or src.get("created_in_round") != task or src.get("session") != session
                or src.get("tab_id") != tid or target != dict(src, borrowed=False)
                or lane.get("account_name") != s["account_name"] or lane.get("bound_work_id") != work):
            continue
        anchor = pool.get("last_agent_tickets", {}).get(str(slot)) or {}
        handle = anchor.get("handle") or {}
        try:
            path = Path(handle["ticket"]).resolve(strict=True)
            if (not path.is_relative_to(directory) or handle.get("tab_id") != tid
                    or handle.get("keyword") != lane["keyword"] or handle.get("round_id") != task
                    or handle.get("slot") != slot):
                continue
            _, request = _request(handle)
            result = read_result(handle)
        except (KeyError, OSError, TypeError, ValueError):
            continue
        if (request.get("account") == s["account_name"] and request.get("session") == session
                and request["lane"].get("target") == target and request["lane"].get("bound_work_id") == work
                and result and result.get("kind") == "complete" and anchor.get("agent_id")
                and result.get("agent_id") == anchor["agent_id"]
                and result.get("receipt") and result["receipt"] == anchor.get("receipt")
                and result["lane"].get("target") == target and result["lane"].get("bound_work_id") == work):
            restored[tid] = dict(src, borrowed=False)
    return restored


def verify_partial_source(flow, partial, *, driver=None, snapshots=None, acknowledged=False, sealing=False):
    """Fresh passive evidence for the old exact page, and same-account task lists."""
    from parallel_coordinator import _match_source, _slot_snapshot
    from round_lifecycle import partial_risk_boundary
    s = flow.s
    if partial_risk_boundary(flow,sealing=sealing) != partial:
        raise BrowserError("awaiting_receipts", "旧轮部分结果或真实站方状态有变化；不会重新发送。")
    work, session = s["work_id"], s["bridge_session"]
    driver = driver or Browser(session=session, daemon_url=flow.args.daemon_url)
    driver.expected_user = partial["account"]
    if driver.session != session:
        raise BrowserError("stale_page","原工作段归属发生变化，未收页。")
    if snapshots is None:
        snapshots, _ = _slot_snapshot(driver, work, after_finish=acknowledged)
    seen = set().union(*(set(rows) for rows in snapshots))
    if not driver.lifecycle or partial["original_tab_id"] in seen:
        raise BrowserError("page_limit_reached", "还不能证明原待核尝试的页面已关闭；不碰该页。")
    candidates = {tab["tab_id"]:tab for table in ("source_tabs","superseded_source_tabs")
                  for tab in s.get(table, {}).values() if not tab.get("released")
                  and tab.get("created_in_round") == s["round_id"] and tab.get("session") == session
                  and tab.get("borrowed") is False and type(tab.get("tab_id")) is int}
    candidates.update(_restore_missing_owned_evidence(flow))
    live = set(candidates) & seen
    if (_dependencies(s) & live or any(type(row.get("borrowed")) is not bool for rows in snapshots[::2] for row in rows.values())
            or any({t for t,row in rows.items() if row["borrowed"] is False} != live for rows in snapshots[::2])):
        raise BrowserError("page_limit_reached", "旧页有归属、保留或占用疑问，不关闭或续开。")
    if not live and not acknowledged:
        raise BrowserError("account_unverified", "原工作段没有可核实的本轮账号页，不自动续开。")
    for tid in sorted(live):
        source = candidates[tid]
        lane = s["parallel"]["lanes"].get(source.get("keyword") or "") or {}
        if (lane.get("account_name") != partial["account"]
                or work not in {lane.get("bound_work_id"),lane.get("guarded_park_work")}
                or any((lane.get("target") or {}).get(k) != source.get(k)
                       for k in ("tab_id","url","session","keyword","created_in_round","borrowed","applied_filters"))
                or not _match_source(driver, snapshots, tid, source.get("url"))
                or any(rows[tid]["active"] is not False or rows[tid].get("keep") for rows in snapshots)):
            raise BrowserError("page_limit_reached", "旧页不是明确归属且闲置的本任务后台页，不关闭。")
        driver.tab_id, driver.expected_url = tid, driver._page_key(source["url"])
        driver.page_filters = source.get("applied_filters") or []
        observed = driver._op("inspect", {"identityOnly":True})
        driver._check_bound_account(observed.get("user"))
        if driver._page_key(observed.get("target_url")) != driver.expected_url:
            raise BrowserError("wrong_landing", "原任务页地址已变，不关闭。")
    return live


def _close_completed_segment(flow, driver, tabs, *, partial=None):
    from parallel_coordinator import _finish_source_segment, _match_source, _slot_snapshot
    s, work = flow.s, flow.s.get("work_id")
    if not work:
        raise BrowserError("stale_page", "缺少原浏览器工作段的凭据，保留旧页。")
    if partial is None:
        check_completed_round(flow)
    recovered = _restore_missing_owned_evidence(flow)
    tabs = {**tabs, **recovered}
    saved = s["parallel"].get("slot_cleanup") or {}
    same = saved.get("work") == work and saved.get("session") == driver.session
    acknowledged = same and saved.get("acknowledged") is True
    snapshots, stamp = _slot_snapshot(driver, work, after_finish=acknowledged)
    if not driver.lifecycle:
        # Existing supported predecessor logic remains for older tool versions.
        return False

    def present(groups):
        return set().union(*(rows.keys() for rows in groups))

    live = set(tabs) & present(snapshots)
    if acknowledged and (not stamp or stamp not in {work, saved.get("post_work")}):
        if set(tabs) - set(saved.get("closed", ())) - {t for t,r in tabs.items() if r.get("released")}:
            raise BrowserError("stale_page", "收尾后原工作段身份仍待确认，保留旧页名额。")
    if same and not acknowledged:
        raise BrowserError("bridge_error", "原工作段收页回执未决，不重复收尾或开始新轮。")
    if live and acknowledged:
        raise BrowserError("page_limit_reached", "原工作段仍有保留或未关任务页，不重复收尾或新开页。")
    if partial is not None:
        verify_partial_source(flow, partial, driver=driver, snapshots=snapshots, acknowledged=acknowledged)

    lanes = s["parallel"]["lanes"]
    def verify_current_work():
        if partial is None:
            check_completed_round(flow)
        elif verify_partial_source(flow, partial, driver=driver) != live:
            raise BrowserError("page_limit_reached", "收页前任务页清单发生变化；保留原状态。")
        check_stop_requested()
        if _dependencies(s) & live:
            raise BrowserError("page_limit_reached", "仍有在用或保留的旧任务页，未开启新轮。")
        for rows in snapshots[::2]:
            if (any(type(r.get("borrowed")) is not bool for r in rows.values())
                    or {tid for tid, r in rows.items() if not r["borrowed"]} != live):
                raise BrowserError("page_limit_reached", "原会话中的工作段或任务页归属不完整，保留旧页。")
        for tid in live:
            src = tabs[tid]
            lane = lanes.get(src.get("keyword") or "") or {}
            target = lane.get("target") or {}
            if (src.get("released") or lane.get("account_name") != s["account_name"]
                    or work not in {lane.get("bound_work_id"), lane.get("guarded_park_work")}
                    or any(src.get(k) != target.get(k) for k in
                           ("tab_id","url","session","keyword","created_in_round","borrowed","applied_filters"))
                    or not _match_source(driver, snapshots, tid, src["url"])
                    or tid in recovered and any(rows[tid]["active"] is not False for rows in snapshots)):
                raise BrowserError("page_limit_reached", "未证实原工作段中全部旧页的绑定，未关闭。")
        if not driver.lifecycle:
            raise BrowserError("bridge_error", "复核时插件未确认原生收尾能力，保留旧页。")

    if live:
        verify_current_work()
        for tid in live & recovered.keys():
            # A completed work order proves the old field, and independent
            # present-day inventories have just re-attested this exact tab.
            s["source_tabs"][str(tid)]["borrowed"] = False
        saved, closed, snapshots, stamp = _finish_source_segment(flow, driver, work, live, verify_current_work)
        observed = present(snapshots)
        if partial is not None:
            verify_partial_source(flow, partial, driver=driver, snapshots=snapshots, acknowledged=True)
        # Only a positive native acknowledgement and subsequent absence qualify.
        gone = (set(tabs) - live) | (set(closed) - observed)
        release_verified_absences(flow, observed, set(tabs) - gone)
        flow.cp.save(refresh_views=False)
        if live - set(closed) or set(tabs) & observed:
            raise BrowserError("page_limit_reached", "原工作段留下前台、保留或未确认关闭的任务页，未开启新轮。")
    else:
        if not acknowledged:
            verify_current_work()
        release_verified_absences(flow, present(snapshots), set())
        flow.cp.save(refresh_views=False)
    return True


def _close_saturated_segment(flow, driver, tabs, hold, original_marker):
    """Seal a fixed round at its occupied capacity; retain, rather than settle, its receipt."""
    from parallel_coordinator import (_carried_chat_handoff, _explicit_handoff_keep, _finish_source_segment,
                                     _match_source, _slot_snapshot)
    from round_lifecycle import _valid_receipt_boundary
    s, pool = flow.s, flow.s["parallel"]
    work, tid = s.get("work_id"), hold["tab_id"]
    prior = pool.get("slot_cleanup") or {}
    saved = pool.get("slot_chat_handoff") or {}
    src = tabs.get(tid) or {}
    keep = {k:v for k,v in saved.items() if k != "marked"}
    if not work or not keep or hold["bridge_session"] != driver.session or src.get("released") or not src:
        raise BrowserError("awaiting_receipts", "原待核聊天的任务归属未核实，保留旧轮。")
    same = prior.get("work") == work and prior.get("session") == driver.session
    if same and (prior.get("acknowledged") is not True or prior.get("carried_handoff") is not True
                 or prior.get("protected_handoff") != keep):
        raise BrowserError("bridge_error", "原收尾回执尚未核实，不重复收尾或开始新轮。")
    snapshots, stamp = _slot_snapshot(driver, work, after_finish=same)

    def kept(groups):
        return (_explicit_handoff_keep(keep, groups)
                and all((rows.get(tid) or {}).get("url") == keep["url"] for rows in groups[1::2]))

    def scope(groups, owned):
        return all(all(type(row.get("borrowed")) is bool for row in rows.values())
                   and {i for i,row in rows.items() if not row["borrowed"]} == owned for rows in groups[::2])

    def seen(groups):
        return set().union(*(rows.keys() for rows in groups))

    original_live = {i for i,row in tabs.items() if not row.get("released")} - {tid}
    if same:
        verified = set(prior.get("ids") or [])
        if (not stamp or prior.get("post_work") not in (None,stamp)
                or not verified or not original_live <= verified or set(prior.get("closed") or []) != verified
                or tid in verified or verified & seen(snapshots)
                or not kept(snapshots) or not scope(snapshots,{tid})):
            raise BrowserError("page_limit_reached", "旧工作段的关闭或原聊天保留仍未核实，不重复收尾。")
    else:
        current = dict(keep, work=work)
        origin = _carried_chat_handoff(saved, prior, current, snapshots)
        if not origin or not original_live:
            raise BrowserError("awaiting_receipts", "原聊天跨段保留未获插件确认，不能收旧页。")
        for old in original_live:
            row = tabs[old]
            lane = pool["lanes"].get(row.get("keyword") or "") or {}
            if (lane.get("account_name") != s["account_name"] or lane.get("target") != row
                    or lane.get("bound_work_id") != work or not _match_source(driver,snapshots,old,row["url"])
                    or any(rows[old].get("active") is not False or rows[old].get("keep") for rows in snapshots)):
                raise BrowserError("page_limit_reached", "待释放的旧列表未证实为本工作段后台页，旧页不动。")
        if not scope(snapshots,original_live | {tid}) or _dependencies(s) - {tid}:
            raise BrowserError("page_limit_reached", "旧工作段有其他活动、未知或保留页，旧页不动。")
        # Check live account and notices only on our independently verified list
        # tabs, never the user's existing or previously marked chat tab.
        for old in sorted(original_live):
            driver.tab_id, driver.expected_url = old, driver._page_key(tabs[old]["url"])
            driver.page_filters = tabs[old].get("applied_filters") or []
            info = driver._op("inspect", {"identityOnly":True})
            driver._check_bound_account(info.get("user"))
            if not info.get("user") or driver._page_key(info.get("target_url")) != driver.expected_url:
                raise BrowserError("account_unverified", "旧轮账号或来源未再次核实，保留旧页。")
        snapshots, _ = _slot_snapshot(driver, work)

        def ready():
            check_stop_requested()
            if (read_json(flow.root/"batch_delivery_stop.json") != original_marker or not driver.lifecycle
                    or not _valid_receipt_boundary(flow) or not scope(snapshots,original_live | {tid})
                    or _dependencies(s) - {tid}
                    or _carried_chat_handoff(saved,prior,current,snapshots) != origin
                    or any(not _match_source(driver,snapshots,i,tabs[i]["url"])
                           or any(rows[i].get("active") is not False or rows[i].get("keep") for rows in snapshots)
                           for i in original_live)):
                raise BrowserError("platform_state_changed", "旧轮账号、平台或标签证据变化，旧页不关闭。")

        ready()
        prior, closed, snapshots, stamp = _finish_source_segment(
            flow,driver,work,original_live,ready,handoff=origin,carried=True)
        if (not stamp or set(closed) != original_live or not kept(snapshots) or not scope(snapshots,{tid})
                or original_live & seen(snapshots)):
            raise BrowserError("page_limit_reached", "未证实只关闭指定后台页并原样保留聊天，未开启新轮。")
    release_verified_absences(flow, seen(snapshots), {tid})
    if any(not s["source_tabs"][str(i)].get("released") for i in original_live):
        raise BrowserError("page_limit_reached", "旧列表空位未证实，未开启新轮。")
    prior["post_work"] = stamp
    hold["released_work"] = stamp
    flow.cp.save(refresh_views=False)


def verify_inactive_predecessor_pages(flow, *, settled=None, check_idle=None, archive_before_close=None):
    s = flow.s
    slots = {**s.get("superseded_source_tabs",{}),**s.get("source_tabs",{})}
    return _verify_absent_previous_day_tabs(flow,slots,None,independent=True,settled=settled,check_idle=check_idle,
                                            archive_before_close=archive_before_close)


def _retire_inactive_previous_pages(flow,driver,work,slots,known,settled,check_idle,archive_before_close):
    """Finish only the exact idle, verified old browser group. No old checkpoint write."""
    from parallel_coordinator import _match_source, _slot_snapshot
    s=flow.s
    session=s["bridge_session"]
    sources={r["tab_id"]:r for r in slots.values() if r.get("borrowed") is False}
    account=s["account_name"]
    task=s.get("round_id") or s["session_id"]
    if (not driver.lifecycle or driver.session != session or s.get("phase") not in {"halted","finished"}
            or s.get("archived_receipt_hold") and not archived_page_released(s)):
        raise BrowserError("page_limit_reached","旧浏览器工作段、能力或保留页面不能核实，不关页。")
    def verify(groups):
        live=known.intersection(set().union(*(rows.keys() for rows in groups)))
        if (any(set(rows) != live or any(r.get("borrowed") is not False for r in rows.values())
               for rows in groups[::2]) or _dependencies(dict(s,subagent_wave=None)) & live):
            raise BrowserError("page_limit_reached","原工作段仍有未知、借用或受保护标签，全部保留。")
        for tid in live:
            source=sources.get(tid) or {}
            lanes=[row for row in s.get("parallel",{}).get("lanes",{}).values()
                   if (row.get("target") or {}).get("tab_id") == tid]
            lane=lanes[0] if len(lanes)==1 else {}
            parent=lane.get("target") or {}
            recorded={lane[k] for k in ("bound_work_id","guarded_park_work") if lane.get(k)}
            bound_account=lane.get("account_name")
            # A nonparallel session's single current list has the original
            # account/work stamp on the top-level checkpoint, not on a lane.
            if not lanes and len(live)==1 and not s.get("parallel") and s.get("tab_id")==tid:
                parent=s.get("target_page") or {}
                recorded={s["work_id"]}
                bound_account=account
            # The first lane can lack a persisted work stamp. Accept only its
            # exact signed, completed read of this binding plus the current
            # native work inventory; never overwrite a conflicting stamp.
            if any((rows.get(tid) or {}).get("active") is True for rows in groups):
                raise BrowserError("page_limit_reached","旧任务页仍在前台，不能自动关闭。切到另一张同账号正常的 BOSS 列表页再重试，不用关闭原页。")
            if (not source or source.get("released") or bound_account != account
                    or not (work in recorded or not recorded and tid in (settled or {}).get("tab_ids",()))
                    or any(source.get(k) != parent.get(k) for k in
                           ("tab_id","url","session","keyword","borrowed","created_in_round","applied_filters"))
                    or not _match_source(driver,groups,tid,source["url"])
                    or any((rows.get(tid) or {}).get("active") is not False or rows[tid].get("keep")
                           for rows in groups)):
                raise BrowserError("page_limit_reached","旧任务页归属、保留或前台状态未核实，保留原页。")
        return live

    check_idle()
    before,stamp=_slot_snapshot(driver,work)
    live=verify(before)
    if stamp != work or not live:
        raise BrowserError("page_limit_reached","旧工作段的可释放标签发生变化，未关闭。")
    path=flow.root/"previous_day_page_cleanup"/(sha256(task.encode()).hexdigest()+".json")
    if path.exists():
        raise BrowserError("page_limit_reached","原工作段已尝试收尾，未证明原页消失，不重复关闭。")
    # Evaluate only these exact registered background list pages, after the
    # passive host/ownership checks. It is not a tab adoption or chat access.
    driver.expected_user=account
    for tid in sorted(live):
        source=sources[tid]
        driver.tab_id,driver.expected_url=tid,driver._page_key(source["url"])
        driver.page_filters=source.get("applied_filters") or []
        page=driver._op("inspect")
        if (page.get("user") != account or driver._page_key(page.get("target_url")) != driver.expected_url):
            raise BrowserError("account_unverified","旧页当前账号或地址不符，不关页。")
    def before_finish():
        check_idle()
        current,current_stamp=_slot_snapshot(driver,work)
        if current_stamp != work or verify(current) != live:
            raise BrowserError("page_limit_reached","旧页在关闭前改变，全部保留。")
    before_finish()
    if archive_before_close:
        archive_before_close()
    intent={"session":session,"work":work,"round_id":task,"completed_readers":settled,"ids":sorted(live)}
    write_json(path,intent)
    reply=driver._command("finish_browser_work",{"workId":work},passive=True,before_dispatch=before_finish)
    closed=reply.get("closedTabIds")
    if (reply.get("success") is not True or not isinstance(closed,list) or
            any(type(t) is not int for t in closed) or sorted(closed) != sorted(live)
            or type(reply.get("closed")) is not int or reply.get("closed") != len(live)
            or any(reply.get(k,[]) != [] for k in ("remainingTabIds","releasedTabIds","handoffTabIds","failedTabs"))):
        raise BrowserError("page_limit_reached","未证实旧页面全部关闭，不新开、不重复收尾。")
    after,_=_slot_snapshot(driver,work,after_finish=True)
    if (any(known.intersection(rows) for rows in after)
            or any(rows for rows in after[::2])):
        raise BrowserError("page_limit_reached","旧标签仍在或原会话有变化，不开新页。")
    check_idle()
    write_json(path,dict(intent,verified_closed=sorted(live)))


def _verify_absent_previous_day_tabs(flow, slots, original_marker, *, independent=False,settled=None,check_idle=None,
                                     archive_before_close=None):
    """Only passive, current browser absence frees predecessor capacity."""
    from parallel_coordinator import _slot_snapshot
    from round_lifecycle import verify_previous_day_seal
    s = flow.s
    if not independent:
        verify_previous_day_seal(flow)
    session, work = s.get("bridge_session"), s.get("work_id")
    known = set()
    registered = set()
    for row in slots.values():
        tid = row.get("tab_id")
        if type(tid) is not int or tid <= 0 or type(row.get("borrowed")) is not bool:
            raise BrowserError("page_limit_reached","昨天有归属不完整的旧页记录，未开新批。")
        registered.add(tid)
        if row["borrowed"] is False:
            if row.get("created_in_round") != s["round_id"] or row.get("session") != session or not row.get("url"):
                raise BrowserError("page_limit_reached","昨天有归属不完整的旧页记录，未开新批。")
            known.add(tid)
    if s.get("tab_id") is not None and s["tab_id"] not in registered:
        raise BrowserError("page_limit_reached","昨天的最后一个页签无法归属，未开新批。")
    hold = s.get("archived_receipt_hold") or {}
    if hold:
        tid = hold.get("tab_id")
        if type(tid) is not int or not archived_page_released(s):
            raise BrowserError("page_limit_reached","早前保留页的释放仍未核实，未开新批。")
        known.add(tid)
    if not session or not work or original_marker is not None:
        raise BrowserError("page_limit_reached","旧会话或平台状态不明，未开新批。")
    driver = Browser(session=session, daemon_url=flow.args.daemon_url)
    snapshots, stamp = _slot_snapshot(driver,work,after_finish=True)
    # Manual closure can end the extension work segment without an old
    # finish receipt. In a truly independent new day it is current absence,
    # not the value of a retired work ID, that matters. Both inventories
    # already agreed on the stamp and may contain no extra owned pages.
    stamp_ok = stamp is None or (isinstance(stamp,str) and bool(stamp) and (independent or stamp==work))
    if (check_idle and stamp == work and any(known.intersection(rows) for rows in snapshots)):
        _retire_inactive_previous_pages(flow,driver,work,slots,known,settled,check_idle,archive_before_close)
        snapshots,stamp = _slot_snapshot(driver,work,after_finish=True)
        stamp_ok = stamp is None or isinstance(stamp,str) and bool(stamp)
    if (not driver.lifecycle or not stamp_ok
            or any(known.intersection(rows) for rows in snapshots)
            or any(any(row.get("borrowed") is not True for row in rows.values()) for rows in snapshots[::2])):
        raise BrowserError("page_limit_reached","未确认昨天的任务页都已关闭，不关未知页、不新开。")
    if read_json(flow.root/"batch_delivery_stop.json") != original_marker:
        raise BrowserError("platform_state_changed","平台记录变动，未开新批。")


def close_verified_predecessor(flow, *, current_verified_account, original_marker, receipt_rollover=None, partial_close=None):
    """Retire only verified old ownership before a new fixed-capacity execution round."""
    s = flow.s
    if s.get("phase") != "finished" or s.get("inflight") or s.get("subagent_wave") or s.get("pending_revision"):
        raise BrowserError("page_limit_reached", "旧轮须结束且无运行中工单或发送，不能新开任务页。")
    slots = {**s.get("superseded_source_tabs", {}), **s.get("source_tabs", {})}
    if s.get("previous_day_seal"):
        from round_lifecycle import verify_previous_day_seal
        verify_cleanup = (lambda: verify_previous_day_seal(flow)) if current_verified_account == s.get("account_name") else None
        return _verify_absent_previous_day_tabs(flow,slots,original_marker,check_idle=verify_cleanup)
    if unsettled_predecessor(flow) and not (receipt_rollover or partial_close):
        raise BrowserError("awaiting_receipts", "旧轮仍有未决回执，保留原页并按原操作号核账。")
    if not slots and not s.get("bridge_session"):
        markers, partials = _preparations(s)
        if any(markers + partials) or s.get("tab_id"):
            raise BrowserError("page_limit_reached", "旧轮的未归属标签无法核实，未打开新页。")
        return
    if read_json(flow.root / "batch_delivery_stop.json") != original_marker:
        raise BrowserError("platform_state_changed", "平台记录变动，保留旧页。")
    task, account, session = s.get("round_id") or s.get("session_id"), s.get("account_name"), s.get("bridge_session")
    if not task or not account or not session:
        raise BrowserError("account_unverified", "缺少可核实的原轮、账号或原桥接会话，保留旧页。")
    if current_verified_account is not None and current_verified_account != account:
        raise BrowserError("account_mismatch", "历史告警复核的账号与旧轮不一致，保留旧页。")
    tabs = {src["tab_id"]: src for src in slots.values() if src.get("created_in_round") == task
            and src.get("session") == session and src.get("borrowed") is False}
    # An unfinished navigation may have opened an unrecorded task tab. Refuse
    # allocation rather than claiming capacity or closing an unidentified tab.
    markers, partials = _preparations(s)
    if any(row and ("before" in row or row.get("tab_id") or row.get("tabId")) for row in markers + partials):
        raise BrowserError("page_limit_reached", "旧轮有未核实的标签分配或核账记录，保留原页。")
    driver = Browser(tab_id=None if receipt_rollover else s.get("tab_id"), session=session,
                     daemon_url=flow.args.daemon_url)
    driver.expected_user = account
    if receipt_rollover:
        return _close_saturated_segment(flow, driver, tabs, receipt_rollover, original_marker)
    if partial_close is not None:
        if not _close_completed_segment(flow, driver, tabs, partial=partial_close):
            raise BrowserError("bridge_error", "当前插件不能核实原生收尾，不启动下一轮。")
        return
    if (claims_completed_round(s) and s.get("cross_page", {}).get("recommendation_only")
            and s.get("parallel", {}).get("lanes") and _close_completed_segment(flow, driver, tabs)):
        return

    def inventory():
        owned = driver._command("list_tabs").get("tabs")
        visible = driver._command("list_browser_tabs").get("tabs")
        if not isinstance(owned, list) or not isinstance(visible, list):
            raise BrowserError("bridge_error", "无法核实旧会话和浏览器标签列表。")
        scoped = [t for t in visible if (urlsplit(t.get("url") or "").hostname or "").split(".")[-2:] == ["zhipin","com"]]
        driver._check_challenge_urls(scoped)
        if any(tab.get("tabId") not in tabs for tab in owned if tab.get("borrowed") is False):
            raise BrowserError("page_limit_reached", "原会话存在未登记的自有标签，保留原页。")
        return {r["tabId"]: r for r in owned}, {r["tabId"]: r for r in visible}

    owned, visible = inventory()
    protected = _dependencies(s)
    live = sorted(set(tabs) & (owned.keys() | visible.keys()))
    if set(live) & protected:
        raise BrowserError("page_limit_reached", "旧任务页仍在使用或已保留，未确认关闭前不开新页。")
    if live and driver.lifecycle and driver.listing_can_consume_keep and s.get("work_id") and original_marker is None:
        from parallel_coordinator import _incidents, _rotation_audit_tabs
        work=s["work_id"]
        def recheck_idle():
            if (read_json(flow.root/"batch_delivery_stop.json") is not None or
                    s.get("phase")!="finished" or s.get("inflight") or s.get("subagent_wave")
                    or s.get("pending_revision") or s.get("serial_safety_incident")
                    or s.get("ending_incidents") or s.get("revision_cleanup_incident")
                    or s.get("parallel",{}).get("safety_source") is not None
                    or _incidents(s.get("parallel") or {}) or _rotation_audit_tabs(s,flow=flow) != set()
                    or any(any(group) for group in _preparations(s)) or unsettled_predecessor(flow)):
                raise BrowserError("page_limit_reached","上轮仍有在途、保留操作或站方暂停，不关闭原页。")
        _retire_inactive_previous_pages(flow,driver,work,slots,set(tabs),None,recheck_idle,None)
        return
    # Inspect every surviving old tab before any close. A real or ambiguous
    # platform warning on any page prevents closing even its clean peers.
    for tid in live:
        old, current = owned.get(tid), visible.get(tid)
        target = driver._page_key(tabs[tid]["url"])
        if (getattr(driver, "listing_can_consume_keep", False) or not old or not current or old.get("borrowed") is not False or old.get("keep")
                or not (driver.known_keep_metadata or "keep" in old) or not target
                or any(driver._page_key(row.get("url")) != target for row in (old, current))):
            raise BrowserError("page_limit_reached", "旧任务页归属、保留状态或原地址无法确认，保留该页。")
        driver.tab_id, driver.expected_url = tid, target
        driver.page_filters = tabs[tid].get("applied_filters") or []
        try:
            page = driver._op("inspect")
            driver._check_bound_account(page.get("user"))
        except BrowserError as exc:
            exc.incident_tab = tid
            raise
        if driver._page_key(page.get("target_url")) != target:
            raise BrowserError("wrong_landing", "原任务页地址变化，保留现场。")
    for tid in live:
        inventory()
        if read_json(flow.root / "batch_delivery_stop.json") != original_marker:
            raise BrowserError("platform_state_changed", "平台记录变动，未关闭的旧页继续保留。")
        # Recheck ownership, account and stop markers via the ordinary closer.
        # Choosing the already inspected exact tab avoids adopting a user tab.
        driver.tab_id, driver.expected_url = tid, driver._page_key(tabs[tid]["url"])
        if not driver.close_idle_source(tabs[tid], account, release_current=True):
            raise BrowserError("page_limit_reached", "未确认旧任务页关闭，未打开新页。")
        tabs[tid]["released"] = True
        flow.cp.save(refresh_views=False)
        flow.log("release_source_tab", tab_id=tid, keyword=tabs[tid].get("keyword"))
    owned, visible = inventory()
    if set(tabs) & (owned.keys() | visible.keys()):
        raise BrowserError("page_limit_reached", "仍有旧任务页，未打开新页。")


def unsettled_predecessor(flow):
    prior = flow.s.get("round_id")
    return bool(prior and flow.ledger.unresolved_round_attempts(prior))


def _preparations(s):
    pending = s.get("pending_page") or {}
    lanes = [*s.get("parallel", {}).get("lanes", {}).values(),
             *s.get("parallel_bootstrap_deferred", {}).values(), pending.get("lane") or {},
             s.get("archive_witness_preparation") or {}]
    openings = [s.get("opening_source_tab") or {}, s.get("chat_receipt_visit") or {},
                *(lane.get("opening") or {} for lane in lanes)]
    partials = [pending.get("filter_page") or {}, *s.get("reopening_sources", {}).values(),
                *(lane.get("pending_filter") or {} for lane in lanes)]
    return openings, partials


def _receipt_page_key(hold):
    return {k:hold.get(k) for k in ("tab_id","job_id","operation_id","round_id","session_id","account",
                                     "bridge_session","url","released_work")}


def archived_page_released(state):
    """A released page is separate from the original, still unresolved operation."""
    hold = state.get("archived_receipt_hold") or {}
    evidence = state.get("archived_receipt_page_release") or {}
    return bool(hold and evidence.get("identity") == _receipt_page_key(hold)
                and evidence.get("kind") == "paired_native_absence"
                and all(evidence.get(key) for key in ("verified_round","current_session","current_work","at")))


def archived_page_occupies_slot(state):
    return bool(state.get("archived_receipt_hold") and not archived_page_released(state))


def verify_archived_receipt_absence(flow, tab_id):
    """Observe two scoped and two Chrome inventories, in both exact recorded sessions."""
    from parallel_coordinator import _incidents, _match_source, _slot_snapshot
    from round_lifecycle import _receipt_index
    from subagent_coordinator import wave_incident
    import execution_roles as roles

    s, pool = flow.s, flow.s.get("parallel") or {}
    hold = s.get("archived_receipt_hold") or {}
    identity = _receipt_page_key(hold)
    paused = lambda: (read_json(flow.root/"batch_delivery_stop.json") or wave_incident(s) or _incidents(pool)
                      or "safety_source" in pool or s.get("serial_safety_incident")
                      or s.get("revision_cleanup_incident") or s.get("ending_incidents"))
    scope = s.get("cross_page") or {}
    work, session = s.get("work_id"), s.get("bridge_session")
    if (type(tab_id) is not int or tab_id <= 0 or tab_id != identity["tab_id"]
            or not all(identity.values()) or not roles.operational(s)
            or s.get("account_name") != identity["account"] or not s.get("round_id")
            or s["round_id"] == identity["round_id"] or not work or not session
            or session == identity["bridge_session"] or not scope.get("static_quota")
            or not scope.get("recommendation_only") or s.get("phase") not in {"parallel_discovery","parallel_wait","queue"}
            or s.get("inflight") or s.get("target_met") or s.get("pending_revision") or s.get("drain_approved")
            or s.get("saved_detail_visits") or any(any(group) for group in _preparations(s)) or paused()):
        raise ValueError("只核验已归档原待核聊天的空位；当前轮次、页面记录或平台状态不能核实。")

    index_hold = dict(hold)
    index_hold.pop("released_work")
    original = read_json(flow.root/"ended_rounds"/(sha256(identity["session_id"].encode()).hexdigest()+".json")) or {}
    hand = original.get("parallel", {}).get("slot_chat_handoff") or {}
    old = flow.ledger.get_operation(identity["operation_id"]) or {}
    if (read_json(_receipt_index(flow,identity["operation_id"])) != index_hold
            or original.get("round_id") != identity["round_id"] or original.get("account_name") != identity["account"]
            or original.get("bridge_session") != identity["bridge_session"] or hand.get("marked") is not True
            or hand.get("session") != identity["bridge_session"]
            or any(hand.get(k) != identity[k] for k in ("tab_id","url","operation_id","round_id"))
            or old.get("status") != "unknown" or old.get("account_name") != identity["account"]
            or old.get("jobId") != identity["job_id"] or old.get("source_tab_id") != tab_id
            or old.get("round_id") != identity["round_id"] or old.get("session_id") != identity["session_id"]):
        raise ValueError("原回执、已归档页或账号不符，名额维持保留。")

    current = {row["tab_id"]:row for row in s.get("source_tabs", {}).values() if not row.get("released")}
    lanes = pool.get("lanes", {})
    if (not current or tab_id in current
            or any(row.get("session") != session or row.get("created_in_round") != s["round_id"]
                   or row.get("borrowed") is not False or not row.get("url")
                   or (lane := lanes.get(row.get("keyword") or "", {})).get("target") != row
                   or lane.get("account_name") != identity["account"] for row in current.values())):
        raise ValueError("当前推荐页的账号或独立绑定尚未核实，不提前释放名额。")

    prior = Browser(session=identity["bridge_session"], daemon_url=flow.args.daemon_url)
    driver = flow.browser()
    old_views, old_work = _slot_snapshot(prior, identity["released_work"], after_finish=True)
    views, stamp = _slot_snapshot(driver, work)
    check_stop_requested()
    if (paused() or not driver.lifecycle or not prior.lifecycle or driver.session != session
            or stamp != work
            or any(tab_id in rows for rows in old_views+views)
            # A discarded native segment can have no current work stamp after
            # its last page closes. Require positive current-window evidence too.
            or any(any(row.get("borrowed") is not True for row in rows.values()) for rows in old_views[::2])
            or any(any(type(row.get("borrowed")) is not bool for row in rows.values())
                   or {i for i,row in rows.items() if not row["borrowed"]} != current.keys() for rows in views[::2])
            or any(not all(driver._page_key((view.get(tid) or {}).get("url")) == driver._page_key(row["url"])
                           for view in old_views[1::2]) for tid,row in current.items())
            or any(not _match_source(driver,views,tid,row["url"]) for tid,row in current.items())):
        raise BrowserError("receipt_page_unverified", "原待核页没有在原会话和当前 Chrome 双清单中可靠消失，继续保留名额。")
    return dict(identity=identity,kind="paired_native_absence",verified_round=s["round_id"],
                current_session=session,current_work=stamp,original_observed_work=old_work,at=now().isoformat())


def recheck_receipt_slot(flow):
    s, tid = flow.s, flow.args.tab_id
    evidence = verify_archived_receipt_absence(flow,tid)
    if not archived_page_released(s):
        s["archived_receipt_page_release"] = evidence
        flow.cp.save(refresh_views=False)
        flow.log("archived_receipt_page_released",tab_id=tid,operation_id=evidence["identity"]["operation_id"])
    return {"archived_receipt_page_absent":True,"archived_receipt_page_id":tid,"receipt_status":"pending",
            "phase":s["phase"],"next":flow.next_step()}


def _used_pages(s, *, visible_ids, exclude_tab, opening=None, owned_ids=()):
    task = s.get("round_id") or s.get("session_id")
    lanes = s.get("parallel", {}).get("lanes", {})
    tabs = {**s.get("superseded_source_tabs", {}), **s.get("source_tabs", {})}
    used = {src["tab_id"] for src in tabs.values()
            if not src.get("released") and src.get("created_in_round") == task and task}
    used.update(owned_ids)
    used.update(s.get("retained_tab_ids", ()))
    used.update(t["tab_id"] for t in (s.get("subagent_wave") or {}).get("tickets", ()))
    for lane in lanes.values():
        target = lane.get("target") or {}
        if lane.get("status") == "active" and not target.get("released"):
            used.add(target.get("tab_id"))
    if not lanes:
        current = s.get("target_page") or {}
        if not current.get("released") and "pending_page" not in s:
            used.add(s.get("tab_id"))
    # A new tab may already exist before the final binding or filter check is saved.
    markers, partials = _preparations(s)
    unknown = 0
    partials.extend(markers)
    for marker in markers:
        if (marker is not opening and "before" in marker and not marker.get("tab_id")
                and (visible_ids is None or visible_ids - set(marker["before"]))):
            unknown += 1
    used.update(row.get("tab_id") or row.get("tabId") for row in partials)
    used.discard(None)
    used.discard(exclude_tab)
    if visible_ids is not None:
        used.intersection_update(visible_ids)
    # A previous round's verified Kimi handoff is deliberately outside this
    # round's ownership, but still occupies a physical slot. Do not borrow it.
    hold = s.get("archived_receipt_hold") or {}
    if type(hold.get("tab_id")) is int and (
            archived_page_occupies_slot(s) or visible_ids is not None and hold["tab_id"] in visible_ids):
        used.add(hold["tab_id"])
    return len(used) + unknown


def checkpoint_page_count(s):
    return _used_pages(s, visible_ids=None, exclude_tab=None)


def before_open(flow, *, replacing=None, exclude_tab=None, visible_ids=None, owned_ids=(), reserve=True,
                allow_suspend=False, opening=None, single_close_blocked=False):
    """Checkpoint and retire old tabs before navigation. Every create, including a remount, needs a slot."""
    s = flow.s
    limit = s.get("round_plan", {}).get("parallel_pages", 1)
    task = s.get("round_id") or s.get("session_id")
    if visible_ids is not None:
        visible_ids = set(visible_ids)
    live_owned = set(owned_ids)
    marked = {tid for tid, tab in owned_ids.items() if tab.get("keep")} if isinstance(owned_ids, dict) else set()
    unclosed = set()

    def retire(tab_id):
        closed = cleanup(flow, retiring_tab=tab_id, before_navigation=True, unclosed=unclosed)
        freed = closed.get("closed", ())
        live_owned.difference_update(freed)
        unclosed.difference_update(freed)

    pending = s.get("pending_page")
    if replacing is None and pending and not s.get("parallel"):
        old = s.get("source_tabs", {}).get(str(s.get("tab_id"))) or {}
        if (old.get("keyword") or "") != (pending.get("keyword") or ""):
            replacing = old
    prior = (replacing or {}).get("tab_id")

    def occupied():
        return _used_pages(s, visible_ids=visible_ids, exclude_tab=exclude_tab, opening=opening, owned_ids=live_owned)

    # Current official inventory already proves the parent is still present.
    # On bridges where the single-page closer cannot safely read Keep, don't
    # repeat its probes and checkpoint writes just to learn that it refuses.
    # The normal native source-slot recheck remains the only release decision.
    if (reserve and not allow_suspend and single_close_blocked and visible_ids is not None
            and type(prior) is int and prior != exclude_tab and prior in live_owned and prior in visible_ids
            and replacing.get("created_in_round") == task and replacing.get("borrowed") is False
            and replacing.get("session") == s.get("bridge_session") and not replacing.get("released")
            and occupied() >= limit):
        raise BrowserError("page_limit_reached", "旧任务页仍占满本轮名额；先核实原任务页释放，不试开新页。")
    retire(prior)
    if not reserve:
        return
    # Other lanes cannot veto a replacement whose OWN checkpointed parent
    # has been confirmed absent and is still absent in this fresh inventory.
    freed_parent = bool(prior and replacing.get("released") and visible_ids is not None
                        and prior not in visible_ids and prior not in live_owned
                        and replacing.get("created_in_round") == task and replacing.get("borrowed") is False
                        and replacing.get("session") == s.get("bridge_session"))
    if (unclosed & live_owned) - marked - {exclude_tab} and not freed_parent:
        raise BrowserError("page_limit_reached", "旧任务页已保存进度，尚未确认关闭；请先核实原页。")
    # A second allocation would make an unacknowledged navigate impossible
    # to attribute. Only its source can inspect/recover that original intent.
    if any(marker and marker is not opening and not marker.get("tab_id") for marker in _preparations(s)[0]):
        raise BrowserError("page_limit_reached", "另一来源的开页回执尚待核实，请先恢复原开页操作。")

    if occupied() < limit:
        return
    if allow_suspend:
        # A parked candidate can be revisited while the other slots are in use.
        # A checkpointed, unleased reader can relinquish its tab without losing its cursor.
        protected = _dependencies(s)
        if not s.get("parallel"):
            tid = s.get("tab_id")
            src = s.get("source_tabs", {}).get(str(tid), {})
            if tid and tid != exclude_tab and tid not in protected and src.get("created_in_round") == task:
                retire(tid)
                if occupied() < limit:
                    return
        for lane in s.get("parallel", {}).get("lanes", {}).values():
            target = lane.get("target") or {}
            tid = target.get("tab_id")
            if (not tid or tid == exclude_tab or tid in protected or target.get("released")
                    or target.get("created_in_round") != task or lane.get("opening") or lane.get("pending_filter")):
                continue
            retire(tid)
            if occupied() < limit:
                return
    raise BrowserError("page_limit_reached", f"本轮页面上限为 {limit}，尚无可确认释放的页面。已保存进度。")


def inherit_verified_tabs(target, previous):
    """Remember rebindings verified by the coordinator for this source only."""
    if not previous or any(target.get(k) != previous.get(k) for k in ("session", "keyword", "url")):
        return
    predecessors = list(previous.get("previous_tab_ids", ()))
    old = previous["tab_id"]
    if old != target["tab_id"] and old not in predecessors:
        predecessors.append(old)
    if predecessors:
        target["previous_tab_ids"] = predecessors
