"""Dispose of saved, task-owned list tabs when their last live dependency is gone."""
from urllib.parse import urlsplit

import parallel_lanes
from browser import BrowserError
from storage import read_json


def after_step(flow, result):
    s, step = flow.s, flow.args.step
    if (not s.get("account_name") or not (s.get("source_tabs") or s.get("superseded_source_tabs"))
            or (result.get("code") and result["code"] != "target_reached")
            or step in {"status", "probe-read", "doctor", "setup", "rules", "rule-stats", "plan-status",
                        "cache", "subagent-inbox", "import-history", "reconcile"}):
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
    return len(used) + unknown


def checkpoint_page_count(s):
    return _used_pages(s, visible_ids=None, exclude_tab=None)


def before_open(flow, *, replacing=None, exclude_tab=None, visible_ids=None, owned_ids=(), reserve=True,
                allow_suspend=False, opening=None):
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
    retire(prior)
    if not reserve:
        return
    if (unclosed & live_owned) - marked - {exclude_tab}:
        raise BrowserError("page_limit_reached", "旧任务页已保存进度，尚未确认关闭；请先核实原页。")
    # A second allocation would make an unacknowledged navigate impossible
    # to attribute. Only its source can inspect/recover that original intent.
    if any(marker and marker is not opening and not marker.get("tab_id") for marker in _preparations(s)[0]):
        raise BrowserError("page_limit_reached", "另一来源的开页回执尚待核实，请先恢复原开页操作。")

    def occupied():
        return _used_pages(s, visible_ids=visible_ids, exclude_tab=exclude_tab, opening=opening, owned_ids=live_owned)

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
