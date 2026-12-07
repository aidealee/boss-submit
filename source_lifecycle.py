"""Dispose of saved, task-owned list tabs when their last live dependency is gone."""
import parallel_lanes
from browser import BrowserError
from storage import read_json


def after_step(flow, result):
    s, step = flow.s, flow.args.step
    if (not s.get("account_name") or not (s.get("source_tabs") or s.get("superseded_source_tabs"))
            or (result.get("code") and result["code"] != "target_reached")
            or step in {"status", "probe-read", "doctor", "setup", "rules", "rule-stats", "plan-status",
                        "cache", "subagent-inbox", "import-history"}):
        return False
    if step == "subagent-pump" and not any(result.get(k) for k in ("results", "renewed_slots", "drained")):
        return False
    return True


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


def _dependencies(flow, finished):
    s = flow.s
    plan, pool = s.get("cross_page", {}), s.get("parallel", {})
    rows = (flow.ledger.unresolved_round_attempts(s["round_id"]) if s.get("round_id")
            else flow.ledger.unresolved_attempts(session_id=s["session_id"]))
    candidates = plan.get("candidates", {})
    if s.get("inflight"):
        intent = s["inflight"]
        rows.append(next((job for job in s.get("queue", []) if job["jobId"] == intent["jobId"]), intent))
    for key, candidate in candidates.items():
        if candidate["status"] == "unconfirmed" and flow.ledger.reviewable_contacts(key):
            rows.append(candidate)
        elif not finished and candidate["status"] in {"ready", "incomplete"}:
            # Both search and recommendation lists can reorder at the same URL.
            rows.append(candidate)
    if not finished:
        if not plan:
            rows.extend(row for row in s.get("jd_reviews", {}).values() if row.get("status") == "incomplete")
            processed = set(s.get("processed", ()))
            decisions = s.get("jd_batch_reviews", {})
            rows.extend(job for index, job in enumerate(s.get("queue", ()), 1)
                        if index not in processed and decisions.get(job.get("jobId"), {}).get("status") == "approved")
        rows.extend(src for group in plan.get("conflicts", {}).values() for src in group)
        rows.extend(src for group in s.get("held_identity_sources", {}).values() for src in group)
        rows.extend(plan.get("unread", {}).values())
        if plan.get("retry"):
            rows.append(plan["retry"])
        rows.extend(snap["review_source"] for snap in pool.get("pending_reviews", {}).values()
                    if snap.get("review_source"))
    needed = set(s.get("retained_tab_ids", []))
    needed.update(t["tab_id"] for t in (s.get("subagent_wave") or {}).get("tickets", []))
    review_return = (s.get("job_review_return") or {}).get("target_page") or {}
    if review_return:
        needed.add(review_return.get("tab_id"))
    if not finished and s.get("phase") in {"judgment", "decide", "sending"}:
        needed.add(s.get("tab_id"))
    urls = set()
    known = {**s.get("superseded_source_tabs", {}), **s.get("source_tabs", {})}
    for row in rows:
        tid, url = row.get("source_tab_id"), row.get("source_url")
        if (tid is None and not url) and row.get("jobId") in candidates:
            origin = candidates[row["jobId"]]
            tid, url = origin.get("source_tab_id"), origin.get("source_url")
        if str(tid) in known and (not url or known[str(tid)]["url"] == url):
            needed.add(tid)
        else:
            urls.add(url)  # An unattributable pending receipt protects all possible sources.
    return needed, urls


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


def cleanup(flow):
    s = flow.s
    pool = s.get("parallel", {})
    if (s.get("reopening_sources") or s.get("pending_revision") or s.get("serial_safety_incident") or s.get("ending_incidents")
            or s.get("revision_cleanup_incident") or "safety_source" in pool
            or s.get("phase") == "halted" and not s.get("target_met")):
        return {}
    finished = s.get("target_met") or s.get("phase") == "finished"
    task = s.get("round_id") or s.get("session_id")
    superseded = s.get("superseded_source_tabs", {})
    sources = s.get("source_tabs", {})
    retiring = []
    for key, source in {**superseded, **sources}.items():
        if (source.get("created_in_round") != task or source.get("session") != s.get("bridge_session")
                or source.get("borrowed") or source.get("released") or not task):
            continue
        lane = pool.get("lanes", {}).get(source.get("keyword") or "") if key in sources else None
        if key not in sources or _retired(flow, source, lane, finished):
            retiring.append((key, source, lane))
    if not retiring or read_json(flow.root / "batch_delivery_stop.json"):
        return {}
    protected, urls = _dependencies(flow, finished)
    if not all(urls):
        return {}
    retiring = [(key, src, lane) for key, src, lane in retiring
                if src["tab_id"] not in protected and src["url"] not in urls]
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
            if lane or key not in sources:
                done = parallel_lanes.close_lane(lane or {"keyword": src.get("keyword") or "", "target": src},
                        account=s["account_name"], session=s["bridge_session"], round_id=task, daemon_url=flow.args.daemon_url)
            elif tid == s.get("tab_id"):
                done = flow.browser().close_idle_source(src, s["account_name"], release_current=True)
            else:
                done = flow.browser().close_idle_source(src, s["account_name"])
        except BrowserError as exc:
            if exc.code in parallel_lanes.LOCAL_STOPS:
                continue
            if lane:
                from parallel_coordinator import _mark_incident
                _mark_incident(flow, lane, exc)
            else:
                s["revision_cleanup_incident"] = dict(code=exc.code, detail=str(exc), source=src, incident_tab=tid)
                flow.cp.save(refresh_views=False)
            raise
        if done:
            src["released"] = True
            if lane:
                lane["target"]["released"] = True
            if tid == s.get("tab_id") and s.get("target_page"):
                s["target_page"]["released"] = True
                if not lane and not finished and s.get("phase") in {"tier_next_page", "tier_discovery"}:
                    # resume can now return the saved next step without
                    # reopening this source. Explicit revisits use source_tabs.
                    s.update(tab_id=None, borrowed_tab=None)
                    flow.driver = None
            superseded.pop(key, None)
            closed.append(tid)
            flow.cp.save(refresh_views=False)
            flow.log("release_source_tab", tab_id=tid, keyword=src.get("keyword"))
    return {"closed": closed} if closed else {}
