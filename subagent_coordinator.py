"""Dispatch page-scoped work to host agents and commit their joined reviews under the run lock."""
from contextlib import ExitStack
from copy import deepcopy
from pathlib import Path
from secrets import compare_digest
from uuid import uuid4

from browser import BrowserError
import full_jd
import job_review
import tiers
import parallel_coordinator as pages
import parallel_lanes
import subagent_worker as workers
from storage import exclusive, read_json


def known_agents(pool):
    # Initial registration or an earlier full host attestation binds each genuine handle.
    return {**pool.get("agents", {}), **pool.get("registered_agents", {})}


def next_step(state):
    tickets, pool = state["subagent_wave"]["tickets"], state["parallel"]
    roster = known_agents(pool)
    if roster and all(str(t["slot"]) in pool.get("registered_agents", {})
                      or (t.get("agent_id") and t["agent_id"] == roster.get(str(t["slot"]))) for t in tickets):
        return "subagent-pump"
    return "subagent-register" if pool.get("registered_agents") else "subagent-join"


def _offer(flow):
    wave = flow.s["subagent_wave"]
    next_step_name = next_step(flow.s)
    return {"wave_id": wave["id"], "tickets": wave["tickets"], "next": next_step_name,
            "subagent_count": flow.s["round_plan"]["subagent_count"], **flow.target_progress()}


def wave_incident(state):
    tickets = (state.get("subagent_wave") or {}).get("tickets", ())
    if tickets:
        directory = Path(tickets[0]["ticket"]).parents[1]
        if (directory / "STOP").exists():
            return {"code": "lane_cancelled", "detail": "本轮审核工单已撤回。"}
        marker = next(directory.glob("incident-*.json"), None)
        if marker:
            return read_json(marker)


def occupied_jobs(state, candidates):
    """Do not revisit a leased tab or send an ID whose other observation is under review."""
    leases = state["subagent_wave"]["tickets"]
    busy_tabs = {t["tab_id"] for t in leases}
    busy_ids = {c["job"]["jobId"] for c in candidates if c["source_tab_id"] in busy_tabs}
    # A closed source needs a physical slot. With every slot leased there
    # is no safe remount until a reader returns.
    limit = state["round_plan"]["parallel_pages"]
    if len(busy_tabs) >= limit:
        busy_ids.update(c["job"]["jobId"] for c in candidates
                        if state.get("source_tabs", {}).get(str(c["source_tab_id"]), {}).get("released"))
    slot_wait = state["subagent_wave"].get("waiting_for_delivery_slot")
    if slot_wait:
        busy_ids.add(slot_wait)
    originals = {c["job"]["jobId"]: c for c in candidates}
    for lane in state["parallel"]["lanes"].values():
        for card in lane.get("pending", ()):
            prior = originals.get(card["jobId"])
            if (prior and card.get("source_tab_id") != prior["source_tab_id"]
                    and not parallel_lanes._same_surface(prior["job"], card)):
                busy_ids.add(card["jobId"])
    for ticket in leases:
        claim = ticket.get("claim_card") or {}
        if claim.get("jobId"):
            busy_ids.add(claim["jobId"])
        event = (read_json(Path(ticket["ticket"]).with_name("observation.json")) or {}).get("event", {})
        if event.get("job"):
            busy_ids.add(event["job"]["jobId"])
    return busy_ids


def wait_for_delivery_slot(flow, exc):
    """Yield an unsent, approved stream job to the next reader completion."""
    s, wave = flow.s, flow.s.get("subagent_wave")
    if (exc.code != "page_limit_reached" or not wave or not wave["tickets"]
            or s.get("jd_batch_stage") != "stream" or s.get("inflight")):
        return None
    key = flow.job()["jobId"]
    wave["waiting_for_delivery_slot"] = key
    s.update(phase="parallel_discovery", jd_batch_stage=None, next_index=0, current_index=0,
             queue=[], current_jd=None, decision=None)
    flow.cp.save(refresh_views=False)
    return {**_offer(flow), "waiting_for_delivery_slot": key, "detail": exc.detail}


def guard(flow):
    """An outstanding lease fences every other coordinator action, including finish and restart."""
    wave = flow.s.get("subagent_wave")
    step = flow.args.step
    if step == "subagent-pump" and (not wave or flow.args.wave_id != wave["id"]):
        raise ValueError("原工单组已结束或更替，请按当前 resume 继续。")
    if not wave:
        return None
    s = flow.s
    if step == "reconcile" and (getattr(flow.args, "job_id", None) or not getattr(flow.args, "outcome", None)):
        # A verified receipt can release quota while independent readers still have leases.
        return None
    if s.get("inflight"):
        if step in {"reconcile", "status"}:
            return None
        return {"next": "reconcile", "wave_id": wave["id"]}
    if step in {"resume", "subagent-dispatch", "subagent-pump", "deliver-reviewed"}:
        # The host can stop after fencing workers and before committing the
        # join/cancellation. Its durable marker belongs to the wave, including
        # a checkpoint with no tickets between import and renewal.
        directory = Path(flow.root) / "subagent_rounds" / s["round_id"] / wave["id"]
        cancelled = (directory / "CANCELLED").is_file()
        if cancelled or (directory / "STOP").is_file():
            action = "subagent-cancel" if cancelled else "subagent-join"
            return {"wave_id": wave["id"], "code": "lane_cancelled",
                    "next": "drain-approved" if s.get("drain_approved") else action,
                    "detail": "原工单已停止。按已保存的收回或汇总操作继续。"}
    if step == "resume" and s.get("phase") == "halted" and s.get("stop_reason") == "receipt_streak_resolved":
        return None  # Recheck the account/platform before returning the saved worker pool.
    if s.get("jd_batch_stage") == "stream" and s.get("phase") in {"queue", "decide"}:
        if step in {"resume", "subagent-dispatch"}:
            return {**_offer(flow), "next": flow.next_step()}
        if step == "deliver-reviewed":
            candidate = s["cross_page"]["candidates"].get(flow.args.job_id)
            if not candidate or flow.job()["jobId"] != flow.args.job_id:
                raise ValueError("指定的岗位与当前排定的即时投递岗位不符。")
            if wave_incident(s) or flow.args.job_id in occupied_jobs(s, [candidate]):
                return {**_offer(flow), "detail": "先汇入分身回执并复核来源或岗位。"}
            return None
        if step == "reconcile" and flow.round_wait():
            return None
    if step == "subagent-cancel":
        return cancel(flow)
    if step == "subagent-inbox":
        return inbox(flow)
    if step == "subagent-register" and flow.s.get("phase") != "halted":
        return None
    if step in {"status", "rule-stats", "plan-status", "cache", "rules", "subagent-join", "subagent-pump"}:
        return None
    if step in {"resume", "subagent-dispatch"} and flow.s.get("phase") != "halted":
        return _offer(flow)
    raise ValueError("仍有已发给宿主分身的页面工单。先等待并 subagent-join，或结束原分身后 subagent-cancel。")


def _assignments(flow, keys, count, occupied=None):
    """Keep an existing source with its original agent. Later sources can take an idle slot."""
    lanes = flow.s["parallel"]["lanes"]
    occupied = occupied or {}
    selected = {}
    unassigned = []
    for key in keys:
        if key in occupied.values():
            continue
        slot = lanes.get(key, {}).get("agent_slot")
        if slot is None:
            unassigned.append(key)
        elif slot not in selected and slot not in occupied:
            selected[slot] = key
    free = (i for i in range(1, count + 1) if i not in selected and i not in occupied)
    selected.update(zip(free, unassigned))
    return dict(sorted(selected.items()))


def dispatch(flow):
    s = flow.s
    pool, plan = s["parallel"], s["cross_page"]
    retry = plan.get("retry")
    if retry:
        flow.require("queue")
    else:
        pages.require_discovery(flow)
    if s.get("inflight") or pool.get("pending_reviews") or ("safety_source" in pool):
        raise ValueError("本轮尚有待核验状态，不能发出新的分身工单。")
    if retry:
        target = (pool["lanes"].get(retry["keyword"]) or {}).get("target") or {}
        job = retry["job"]
        if ((target.get("keyword") or "") != retry["keyword"]
                or not (target.get("tab_id") == retry["source_tab_id"] == job.get("source_tab_id"))
                or not (target.get("url") == retry["source_url"] == job.get("source_url"))
                or not (target.get("session") == retry["bridge_session"] == s["bridge_session"])
                or retry["account_name"] != s["account_name"]):
            job_review.defer_retry(flow, "stale_page", "单岗复核无法将原岗位与本轮已登记的来源对应。")
            pages._schedule(flow)
            flow.save()
            return pages._result(flow)
    keys = [retry["keyword"]] if retry else pages.discovery_work(flow)
    count = s["round_plan"]["subagent_count"]
    assignments = _assignments(flow, keys, count)
    starting = not pool.get("agents") and not pool.get("replacing_agents")
    if not assignments or (starting and not retry and len(assignments) != count):
        if starting and not retry:
            return {"next": "revisit-source" if plan.get("recommendation_only") else "set-keywords / revisit-source",
                    "required_sources": count,
                    "available_sources": len(assignments), "detail": "开局需要足够的不同来源，为每个宿主分身绑定一个页面。"}
        pages._schedule(flow)
        flow.save()
        return pages._result(flow)
    try:
        ready = pages.prepare_sources(flow, assignments.values(), single_recheck=bool(retry))
    except BrowserError as exc:
        if not retry or exc.code not in pages.LOCAL_STOPS:
            raise
        job_review.defer_retry(flow, exc.code, exc.detail)
        ready = []
    if starting and not retry and len(ready) < count:
        return {"next": ("subagent-dispatch / revisit-source" if plan.get("recommendation_only")
                         else "subagent-dispatch / set-keywords / revisit-source"), "required_sources": count,
                "available_sources": len(ready), "detail": "部分来源尚未核实。请按各路原因恢复或补充本轮允许的来源。",
                "parallel": pages.summary(s)}
    if not ready:
        pages._schedule(flow)
        flow.save()
        return pages._result(flow)
    wave = uuid4().hex
    tickets = []
    claimed = {}
    for slot, key in assignments.items():
        if key not in ready:
            continue
        lane = pool["lanes"][key]
        lane["agent_slot"] = slot
        cursor = deepcopy(lane)
        if retry:
            cursor["pending"] = [deepcopy(retry["job"])]
            cursor["force_full_ids"] = [retry["job"]["jobId"]]
            cursor.pop("scan_ahead", None)
            if retry["job"].get("recheck_detail_url"):
                try:
                    flow.restore_candidate_source(retry)
                    cursor["archived_job_detail"] = flow.browser().read_saved_detail(retry["job"])
                except BrowserError as exc:
                    if exc.code not in pages.LOCAL_STOPS and exc.code not in {"stale_job", "incomplete_jd", "job_identity_unverified"}:
                        raise
                    job_review.defer_retry(flow, exc.code, exc.detail)
                    pages._schedule(flow)
                    flow.save()
                    return pages._result(flow)
        elif not parallel_lanes.prepare_reader_work(cursor, s, claimed):
            continue
        identities = {**pool.get("agents", {}), **pool.get("registered_agents", {})}
        ticket = workers.create_ticket(flow, wave=wave, slot=slot, agent_id=identities.get(str(slot)), lane=cursor,
                                       recheck_job_id=retry["job"]["jobId"] if retry else None)
        _claim(ticket, cursor, claimed)
        tickets.append(ticket)
    # Files created before this checkpoint are inert; only the committed set authorizes reads.
    s["subagent_wave"] = {"id": wave, "tickets": tickets}
    if retry:
        s["subagent_wave"]["draining"] = "job_recheck"
    flow.save()
    flow.log("subagent_dispatch", wave_id=wave, slots=[t["slot"] for t in tickets])
    return _offer(flow)


def _manifest(flow, wave, *, register=False):
    path = getattr(flow.args, "agents_file", None)
    if not path:
        raise ValueError("请用 --agents-file 提交本波宿主实际返回的分身句柄。")
    receipt = read_json(Path(path))
    if not isinstance(receipt, dict) or receipt.get("wave_id") != wave["id"] or not isinstance(receipt.get("agents"), list):
        raise ValueError("宿主回传清单须包括本批 wave_id 和 agents 数组。")
    pool = flow.s["parallel"]
    roster = {**pool.get("agents", {}), **pool.get("registered_agents", {})}
    parent = receipt.get("parent_id")
    if parent is not None and (not isinstance(parent, str) or not parent.strip()
                               or parent != parent.strip() or not parent.isprintable()):
        raise ValueError("parent_id 须为 Dot 提供的实际主会话标识，有值时才填写。")
    if pool.get("registered_parent") and parent is not None and parent != pool["registered_parent"]:
        raise ValueError("本轮分身已由其他主会话登记。")
    parent = parent or pool.get("registered_parent")
    ids, rows = set(), {}
    by_slot = {t["slot"]: t for t in wave["tickets"]}
    allowed = set(by_slot)
    for row in receipt["agents"]:
        if not isinstance(row, dict):
            raise ValueError("分身回传项须包含 slot 和 agent_id。")
        slot, identity = row.get("slot"), row.get("agent_id")
        if (type(slot) is not int or slot not in allowed or slot in rows or not isinstance(identity, str)
                or not identity.strip() or identity != identity.strip() or not identity.isprintable()
                or identity == parent or identity in ids
                or identity in {v for k, v in roster.items() if k != str(slot)}
                or (str(slot) in roster and roster[str(slot)] != identity)):
            raise ValueError("宿主分身句柄缺失、重复或与本轮登记的页面分身不一致。")
        ids.add(identity)
        rows[slot] = row
        if register:
            if set(row) != {"slot", "agent_id"}:
                raise ValueError("提前登记只填写 slot 和 Dot 实际返回的 agent_id。")
            continue
        status = row.get("status", "completed")
        if status == "completed" and (not isinstance(row.get("receipt"), str) or not row["receipt"]):
            raise ValueError("每个已完成项须附该宿主分身实际回传的 receipt。")
        if (status in {"failed", "cancelled"} and "-" in Path(by_slot[slot]["ticket"]).parent.name
                and row.get("lease") != by_slot[slot]["lease"]):
            raise ValueError("续领工单的失败回报须对应其当前 lease。")
        if status not in {"completed", "failed", "cancelled"} or (status != "completed" and not str(row.get("reason") or "").strip()):
            raise ValueError("失败或取消的工单须记录宿主返回的状态和原因。")
    if set(rows) != allowed:
        raise ValueError("请逐项等待宿主完成并为本波每个工单返回一次真实分身句柄。")
    return rows, parent


def register_agents(flow):
    wave = flow.s.get("subagent_wave")
    if not wave:
        raise ValueError("需要先签发本轮首批页面工单。")
    pool = flow.s["parallel"]
    rows, parent = _manifest(flow, wave, register=True)
    mapping = {str(slot): row["agent_id"] for slot, row in rows.items()}
    existing = pool.get("registered_agents")
    if not existing and not pool.get("replacing_agents") and len(mapping) != flow.s["round_plan"]["subagent_count"]:
        raise ValueError("首次提前登记需要全部分身和对应的独立页面。")
    if existing and any(existing[k] != v for k, v in mapping.items() if k in existing):
        raise ValueError("分身提前登记已锁定本轮页面归属。")
    if parent and parent in (existing or mapping).values():
        raise ValueError("主会话不能登记为自身的审核分身。")
    if not existing or any(k not in existing for k in mapping):
        # The first receipt-free registration must precede work, even if a
        # worker tries to read while Dot is reporting the new handles.
        with ExitStack() as idle:
            for ticket in wave["tickets"]:
                directory = Path(ticket["ticket"]).parent
                idle.enter_context(exclusive(directory, step="register"))
                if (directory / "observation.json").exists() or workers.read_result(ticket):
                    raise ValueError("工单已开始审核。请用 Dot 原生返回的回执完成本批，再于新工单开始前登记。")
            pool["registered_agents"] = {**(existing or {}), **mapping}
            if parent:
                pool["registered_parent"] = parent
            flow.cp.save(refresh_views=False)
    elif parent and not pool.get("registered_parent"):
        pool["registered_parent"] = parent
        flow.cp.save(refresh_views=False)
    return {"wave_id": wave["id"], "registered_agents": pool["registered_agents"],
            "next": "subagent-pump"}


def inbox(flow):
    """Inspect receipts published by this round's pre-registered, page-bound agents."""
    s = flow.s
    pool, wave = s["parallel"], s.get("subagent_wave")
    if not wave or getattr(flow.args, "wave_id", None) != wave["id"]:
        raise ValueError("收件箱只接受当前活动工单的 wave_id。")
    registered = pool.get("registered_agents")
    if not registered or any(str(t["slot"]) not in registered for t in wave["tickets"]):
        raise ValueError("请先用 Dot 启动返回的实际分身句柄执行 subagent-register。")
    completed, waiting, details = [], [], []
    for ticket in wave["tickets"]:
        slot = ticket["slot"]
        identity = registered[str(slot)]
        result = workers.read_result(ticket)
        if result is None:
            waiting.append(slot)
            continue
        if result.get("agent_id") != identity or not isinstance(result.get("receipt"), str) or not result["receipt"]:
            raise ValueError("已落盘的回传不属于此槽提前登记的真实分身。")
        row = {"slot": slot, "agent_id": identity, "receipt": result["receipt"]}
        _verify(flow, ticket, result, row)
        completed.append(row)
        event = result["event"]
        details.append({**row, "keyword": ticket["keyword"], "tab_id": ticket["tab_id"],
                        "observation": event["kind"], "jobId": (event.get("job") or {}).get("jobId"),
                        "decision": (result.get("decision") or {}).get("decision"),
                        "code": result.get("code") or event.get("code"),
                        "detail": result.get("detail") or event.get("detail")})
    report = {"wave_id": wave["id"], "results": details, "waiting_for_slots": waiting,
              "next": "subagent-inbox" if waiting else "subagent-join"}
    if not waiting:
        manifest = {"wave_id": wave["id"], "agents": completed}
        if pool.get("registered_parent"):
            manifest["parent_id"] = pool["registered_parent"]
        report["join_manifest"] = manifest
    if s.get("phase") == "halted" or s.get("pending_revision"):
        report.pop("join_manifest", None)
        report["next"] = "subagent-cancel"
    return report


def _verify(flow, ticket, outcome, row):
    if outcome is None:
        return
    if (row.get("status", "completed") != "completed" or not isinstance(outcome.get("receipt"), str)
            or not compare_digest(row["receipt"].encode(), outcome["receipt"].encode())):
        raise ValueError("本批回执未能对应实际分身返回的工单，须用原句柄和 receipt 汇总。")
    identity = row["agent_id"]
    lane = flow.s["parallel"]["lanes"].get(ticket["keyword"], {})
    cursor = outcome["lane"]
    is_current = cursor.get("target") == lane.get("target") and cursor.get("number") == lane.get("number")
    global_incident = outcome["kind"] == "incident" and outcome["code"] not in pages.LOCAL_STOPS
    if (outcome.get("agent_id") not in {None, "", identity} or cursor.get("keyword") != ticket["keyword"]
            or (not is_current and not global_incident and not workers.ticket_recheck_id(ticket, flow.s["cross_page"].get("retry")))):
        raise ValueError("回传的分身、来源或页面绑定与已签发的工单不一致。")


def _record_review(flow, snapshot, decision, identity, wave_id, *, recheck=False):
    s = flow.s
    source = snapshot["review_source"]
    lane = s["parallel"]["lanes"][source["keyword"]]
    job, jd = source["job"], snapshot["jd"]
    pages._select(flow, lane)
    s.update(phase="judgment", jd_batch_stage="review", queue=[job], next_index=1, current_index=1,
             jd_batch_reviews={}, current_jd=jd, decision=None)
    full_jd.archive_review(flow, job, jd, dict(decision))
    if snapshot.get("jd_fingerprint"):
        s["jd_reviews"][job["jobId"]]["jd_fingerprint"] = snapshot["jd_fingerprint"]
    s["jd_reviews"][job["jobId"]].update(agent_id=identity, agent_slot=lane["agent_slot"], wave_id=wave_id)
    if not recheck:
        pages._check_switch(flow, lane)


def _close_incidents(flow, incidents):
    if not incidents:
        return
    for lane, error in incidents:
        pages._record_incident(flow.s["parallel"], lane, error)
    pages._remember_stop(flow, *incidents[0])


def _withdraw_recheck(flow, reason):
    scope = flow.s["cross_page"]
    if scope.get("retry"):
        if job_review.retry_resolved(flow.s):
            scope.pop("retry")
        else:
            job_review.defer_retry(flow, "subagent_unavailable", reason)


def _incident(pool, outcome):
    origin = outcome["lane"]
    lane = pool["lanes"].get(origin["keyword"])
    if lane is None:
        # Cancellation and ordinary import must retain the source needed to recheck the platform stop.
        lane = pool["lanes"][origin["keyword"]] = dict(origin, status="parked", code=outcome["code"], reason=outcome["detail"])
    error = BrowserError(outcome["code"], outcome["detail"])
    error.incident_tab = outcome.get("incident_tab") or outcome["lane"].get("incident_tab")
    return lane, error


def join(flow):
    s = flow.s
    wave = s.get("subagent_wave")
    if not wave:
        raise ValueError("当前没有待汇总的分身批次。")
    rows, _ = _manifest(flow, wave)
    tickets = wave["tickets"]
    results = [workers.read_result(t) for t in tickets]
    for ticket, result in zip(tickets, results):
        _verify(flow, ticket, result, rows[ticket["slot"]])
    missing = [t["slot"] for t, out in zip(tickets, results)
               if out is None and rows[t["slot"]].get("status", "completed") == "completed"]
    if missing:
        return {"wave_id": wave["id"], "waiting_for_slots": missing, "next": "subagent-join",
                "detail": "对应分身尚未通过只读入口提交本波结果。请恢复原分身并等待。"}
    if not workers.revoke(tickets):
        return {"wave_id": wave["id"], "next": "subagent-join", "detail": "等待已在执行的分身页面操作退出。"}
    results = [workers.read_result(t) for t in tickets]
    for ticket, result in zip(tickets, results):
        _verify(flow, ticket, result, rows[ticket["slot"]])
    incidents = _import_results(flow, wave, tickets, results, rows)
    del s["subagent_wave"]
    _close_incidents(flow, incidents)
    pages._schedule(flow)
    flow.save()
    flow.log("subagent_join", wave_id=wave["id"], slots=[t["slot"] for t in tickets])
    return pages._result(flow)


def _import_results(flow, wave, tickets, results, rows):
    """Both host attestation and the registered inbox use the same evidence/conflict gates."""
    s = flow.s
    pool = s["parallel"]
    retry = s["cross_page"].get("retry")
    staged, incidents = {}, []
    recheck_read = False
    recheck_failure = None
    roster = pool.setdefault("agents", {})
    for ticket, out in zip(tickets, results):
        kw, slot = ticket["keyword"], ticket["slot"]
        row = rows[slot]
        roster[str(slot)] = row["agent_id"]
        lane = pool["lanes"].get(kw)
        recheck_id = workers.ticket_recheck_id(ticket, retry)
        if out and out["kind"] == "incident" and out["code"] not in pages.LOCAL_STOPS:
            incidents.append(_incident(pool, out))
            continue
        if recheck_id and (not retry or recheck_id != retry["job"]["jobId"]
                           or kw != retry["keyword"] or ticket["tab_id"] != retry["source_tab_id"]):
            flow.log("superseded_job_recheck", jobId=recheck_id, slot=slot)
            continue
        if recheck_id and (not lane or (out and (out["lane"]["target"] != lane.get("target")
                                                 or out["lane"]["number"] != lane.get("number")))):
            recheck_failure = ("stale_page", "复核结果属于旧绑定，请从当前原来源重新核实。")
            continue
        if not out or out["kind"] == "incident":
            failure = (out["code"], out["detail"]) if out else ("subagent_unavailable", row["reason"])
            if recheck_id:
                recheck_failure = failure
            else:
                if lane is None:
                    lane = pool["lanes"][kw] = workers.assigned_lane(ticket)
                pages._unavailable(flow, lane, *failure)
            continue
        event = out["event"]
        if recheck_id:
            if event["kind"] != "jd" or event["job"]["jobId"] != recheck_id:
                recheck_failure = (event.get("code") or "incomplete_jd",
                                   event.get("detail") or "本次复核未取得指定岗位的完整 JD。")
                continue
            recheck_read = True
        # The one-job cursor is a temporary projection. Only discovery tickets advance their source.
        snapshot = pages.accept_observation(flow, kw, lane if recheck_id else out["lane"], event, recheck=bool(recheck_id))
        if snapshot is not None:
            staged[event["job"]["jobId"]] = (snapshot, out["decision"], row["agent_id"], bool(recheck_id))
    # Resolve every conflict across the group before any staged approval can become a send.
    pending = pool["pending_reviews"]
    for key, (snapshot, decision, identity, targeted) in staged.items():
        if pending.get(key) is snapshot:
            _record_review(flow, snapshot, decision, identity, wave["id"], recheck=targeted)
            del pending[key]
    if recheck_read:
        if job_review.retry_resolved(s):
            s["cross_page"].pop("retry")
        else:
            recheck_failure = ("job_identity_unverified", "复核结果仍存在岗位身份或审核证据冲突。")
    if recheck_failure and not incidents:
        job_review.defer_retry(flow, *recheck_failure)
    anchors = pool.setdefault("last_agent_tickets", {})
    for ticket, outcome in zip(tickets, results):
        key = str(ticket["slot"])
        if outcome is None:
            anchors.pop(key, None)
        else:
            anchors[key] = {"handle": ticket, "agent_id": roster[key], "receipt": outcome["receipt"]}
    if incidents:
        s.update(phase="parallel_discovery", jd_batch_stage=None, current_jd=None, decision=None)
    return incidents


def _claim(ticket, cursor, claimed):
    card = parallel_lanes.claim_card(cursor)
    if card:
        ticket["claim_card"] = card
        claimed[card["jobId"]] = card


def _renew(flow, wave):
    s, pool = flow.s, flow.s["parallel"]
    if wave_incident(s) or s["cross_page"].get("retry"):
        return []
    occupied = {t["slot"]: t["keyword"] for t in wave["tickets"]}
    assignments = _assignments(flow, pages.discovery_work(flow), s["round_plan"]["subagent_count"], occupied)
    if not assignments:
        return []
    roster = known_agents(pool)
    assignments = {slot: key for slot, key in assignments.items() if str(slot) in roster}
    ready = pages.prepare_sources(flow, assignments.values(), suspended=lambda: wave_incident(s))
    if wave_incident(s):
        return []
    result = []
    claimed = {t["claim_card"]["jobId"]: t["claim_card"] for t in wave["tickets"] if t.get("claim_card")}
    for slot, kw in assignments.items():
        if kw not in ready:
            continue
        lane = pool["lanes"][kw]
        lane["agent_slot"] = slot
        cursor = deepcopy(lane)
        if not parallel_lanes.prepare_reader_work(cursor, s, claimed):
            continue
        ticket = workers.create_ticket(flow, wave=wave["id"], slot=slot, renewal=True,
                                       agent_id=roster[str(slot)], lane=cursor)
        _claim(ticket, cursor, claimed)
        result.append(ticket)
    if wave_incident(s):
        return []
    wave["tickets"].extend(result)
    wave["tickets"].sort(key=lambda t: t["slot"])
    if result:
        flow.cp.save(refresh_views=False)
    return result


def _receipt_summary(state, ticket, outcome):
    event = outcome["event"]
    key = (event.get("job") or {}).get("jobId")
    review = state.get("jd_reviews", {}).get(key) or state.get("card_exclusions", {}).get(key) or {}
    plan = state["cross_page"]
    candidate = plan["candidates"].get(key, {}) if key not in plan["conflicts"] else {}
    return {"slot": ticket["slot"], "keyword": ticket["keyword"], "observation": event["kind"],
            "jobId": key, "status": review.get("status") or candidate.get("status") or event["kind"],
            "tier": candidate.get("tier"), "code": event.get("code") or review.get("code"),
            "reason": review.get("reason") or review.get("evidence") or event.get("detail")}


def pump(flow):
    """Commit published receipts; renew free slots only below the existing delivery boundary."""
    s = flow.s
    pool, wave = s["parallel"], s.get("subagent_wave")
    if not wave or flow.args.wave_id != wave["id"]:
        raise ValueError("请从 resume 获取当前活动工单的 wave_id。")
    registered = known_agents(pool)
    if next_step(s) != "subagent-pump":
        raise ValueError("请先登记真实 Dot 分身，未预登记时使用带宿主回执的 subagent-join。")
    tickets, outcomes, rows, waiting = [], [], {}, []
    for ticket in wave["tickets"]:
        if not workers.has_result(ticket):
            waiting.append(ticket)
            continue
        out = workers.read_result(ticket)
        slot = ticket["slot"]
        if (not out or out.get("agent_id") != registered[str(slot)]
                or not isinstance(out.get("receipt"), str) or not out["receipt"]):
            raise ValueError("回执与本槽预登记的分身身份不符。")
        row = {"slot": slot, "agent_id": registered[str(slot)], "receipt": out["receipt"]}
        _verify(flow, ticket, out, row)
        tickets.append(ticket)
        outcomes.append(out)
        rows[slot] = row
    if any(out["kind"] == "incident" and out["code"] not in pages.LOCAL_STOPS for out in outcomes) and waiting:
        # The durable group incident already prevents every other reader from using the browser.
        # Keep the reporting ticket until all still-running readers acknowledge or the host cancels.
        return {**_offer(flow), "draining": "platform_stop", "waiting_for_slots": [t["slot"] for t in waiting]}
    old_drain = wave.get("draining")
    if s["cross_page"].get("retry"):
        wave["draining"] = "job_recheck"
    elif not wave.get("draining") and (s.get("drain_approved") or getattr(flow.args, "drain", False)):
        wave["draining"] = "coordinator_request"
    if tickets:
        incidents = _import_results(flow, wave, tickets, outcomes, rows)
        wave["tickets"] = waiting
        wave.pop("waiting_for_delivery_slot", None)
        s.update(phase="parallel_discovery", jd_batch_stage=None, next_index=0, current_index=0,
                 queue=[], current_jd=None, decision=None)
        if incidents:
            del s["subagent_wave"]
            _close_incidents(flow, incidents)
        plan = s["cross_page"]
        if not wave.get("draining") and plan.get("discovery_policy") and tiers.trigger(flow, "deliver", check_only=True):
            wave["draining"] = "delivery_check"
        # A crash during page preparation must not revive an imported ticket.
        flow.cp.save(refresh_views=False)
    elif old_drain != wave.get("draining"):
        flow.cp.save(refresh_views=False)
    reports = [_receipt_summary(s, t, out) for t, out in zip(tickets, outcomes)]
    policy = s["cross_page"].get("discovery_policy") or {}
    manual = bool(tickets and (policy.get("switch_when") or policy.get("start_delivery_when", {}).get("condition")))
    offer = wave.get("draining") != "job_recheck" and not wave_incident(s) and tiers.offer_stream(flow)
    if offer:
        # Keep this candidate's original page free. Other registered readers
        # retain their leases and can submit before the parent's next pump.
        flow.cp.save(refresh_views=False)
    issued = [] if wave.get("draining") or wave.get("waiting_for_delivery_slot") or manual or offer else _renew(flow, wave)
    if tickets or issued:
        flow.log("subagent_pump", wave_id=wave["id"], completed=[t["slot"] for t in tickets],
                 renewed=[t["slot"] for t in issued], active=len(wave["tickets"]), draining=wave.get("draining"))
    if not wave["tickets"]:
        s.pop("subagent_wave")
        pages._schedule(flow)
        flow.save()
        return {**pages._result(flow), "results": reports, "drained": True, "control_point": manual}
    return {**_offer(flow), "next": flow.next_step() if offer else next_step(s),
            "results": reports, "renewed_slots": [t["slot"] for t in issued],
            "waiting_for_slots": [t["slot"] for t in wave["tickets"]], "control_point": manual,
            "draining": wave.get("draining"), "parallel": pages.summary(s)}


def stop_discovery(flow):
    """Fence outstanding reads, accepting only already published and attested work."""
    s, wave = flow.s, flow.s["subagent_wave"]
    tickets = wave["tickets"]
    if not workers.revoke(tickets, cancel=True):
        return {"next": "drain-approved", "wave_id": wave["id"], "detail": "等待正在执行的只读页面操作退出。"}
    roster = known_agents(s["parallel"])
    completed, outcomes, rows = [], [], {}
    unmatched = []
    for ticket in tickets:
        result = workers.read_result(ticket)
        if result is None:
            continue
        slot = ticket["slot"]
        identity = roster.get(str(slot))
        if not identity or identity != result.get("agent_id"):
            unmatched.append(ticket)
            continue
        row = {"slot": slot, "agent_id": identity, "receipt": result["receipt"]}
        _verify(flow, ticket, result, row)
        completed.append(ticket)
        outcomes.append(result)
        rows[slot] = row
    held = s["phase"] == "halted"
    incidents = _import_results(flow, wave, completed, outcomes, rows) if completed else []
    if held:
        s["phase"] = "halted"
    wave["tickets"] = unmatched
    if not unmatched:
        del s["subagent_wave"]
    _close_incidents(flow, incidents)
    flow.save()
    if unmatched:
        return {**_offer(flow), "next": "subagent-join",
                "detail": "仅余已交卷但未提前登记身份的工单，请用真实 Dot 句柄和回执汇总。"}
    _withdraw_recheck(flow, "已停止查找新岗位，原复核工单已收回。")
    return None


def cancel(flow):
    s, wave = flow.s, flow.s.get("subagent_wave")
    if not wave or not str(flow.args.reason or "").strip():
        raise ValueError("撤回活动分身工单需要 --reason 说明宿主退出或中断的原因。")
    if not workers.revoke(wave["tickets"], cancel=True):
        return {"wave_id": wave["id"], "next": "subagent-cancel", "detail": "已请求停止，待正在执行的页面操作退出再收回。"}
    incidents = []
    for ticket in wave["tickets"]:
        out = workers.read_result(ticket)
        if out and out["kind"] == "incident" and out["code"] not in pages.LOCAL_STOPS:
            incidents.append(_incident(s["parallel"], out))
    for ticket in wave["tickets"]:
        s["parallel"].get("last_agent_tickets", {}).pop(str(ticket["slot"]), None)
    del s["subagent_wave"]
    # Keep the canonical cursor and all previous reviews. Unjoined private outputs
    # remain on disk and never authorize contact without the host's attestation.
    flow.log("subagent_cancel", wave_id=wave["id"], reason=flow.args.reason)
    if incidents:
        for lane, error in incidents:
            pages._record_incident(s["parallel"], lane, error)
        lane, error = incidents[0]
        pages._mark_incident(flow, lane, error)
        return flow.halt(error.code, str(error))
    if s["cross_page"].get("retry"):
        _withdraw_recheck(flow, flow.args.reason)
        if s.get("phase") != "halted" and not s.get("pending_revision"):
            pages._schedule(flow)
    flow.save()
    return pages._result(flow)


def run(flow):
    if flow.args.step == "subagent-dispatch":
        return dispatch(flow)
    if flow.args.step == "subagent-pump":
        return pump(flow)
    if flow.args.step == "subagent-join":
        return join(flow)
    if flow.args.step == "subagent-register":
        return register_agents(flow)
    if flow.args.step == "subagent-inbox":
        return inbox(flow)
    return cancel(flow)
