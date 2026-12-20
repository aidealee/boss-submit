"""Explicit task boundaries. Old evidence remains available to the shared ledger."""
from contextlib import ExitStack
from datetime import date, datetime
from hashlib import sha256
import re
from uuid import uuid4

from browser import Browser, BrowserError
from policy import search_city_code
from storage import CHINA, RunLocked, check_stop_requested, exclusive, now, read_json, recheckable_profile_stop, write_json

PLATFORM = {"daily_limit", "risk_control", "auth_fail", "comm_limit", "account_mismatch"}


def upgrade_button_receipts(flow):
    """Correct only old approvals whose own stored operation lacked a message receipt."""
    s = flow.s
    if (not s.get("round_id") or s.get("message_receipts_checked") or s.get("inflight")
            or s.get("ended_explicitly") or s.get("phase") == "finished"):
        return
    candidates = s.get("cross_page", {}).get("candidates", {})
    operations = {r["operation_id"]: r["jobId"] for r in s.get("results", [])
                  if r.get("operation_id") and r.get("jobId") and r.get("status") == "success"}
    operations.update({c["operation_id"]: key for key, c in candidates.items()
                       if c.get("operation_id") and c.get("status") == "confirmed"})
    weak = flow.ledger.checkpoint_button_receipts(s["round_id"], operations)
    s["message_receipts_checked"] = True
    if not weak:
        return
    detail = "旧版只记录了沟通按钮变化。请核对该岗位 BOSS 会话中的实际发出消息。"
    for result in s.get("results", []):
        op = result.get("operation_id")
        if result.get("status") == "success" and op in weak and weak[op] == result.get("jobId"):
            result.update(status="unknown", detail=detail)
    for op, key in weak.items():
        candidate = candidates.get(key)
        if candidate and candidate.get("operation_id") == op and candidate["status"] == "confirmed":
            candidate.update(status="unconfirmed", reason=detail)
    if (s.get("phase") == "halted" and s.get("stop_reason") == "target_reached" and s.get("target_met")
            and flow.target_progress()["remaining"]):
        s.update(target_met=False, stop_reason="message_receipt_recheck", stop_label="原轮回执待核",
                 stop_detail=detail, receipt_recheck_ops=weak)


def _end_wave(flow):
    """Fence a wave without needing a reply from an absent host agent."""
    state = flow.s
    wave = state.get("subagent_wave")
    if not wave:
        return []
    # Derive paths inside this data directory, even if the checkpoint was moved.
    root = flow.root / "subagent_rounds"
    directory = (root / state["round_id"] / wave["id"]).resolve()
    if directory.parent.parent != root.resolve():
        raise ValueError("无法定位当前轮次的分身工单目录。")
    if not directory.exists():
        return []
    (directory / "CANCELLED").touch(exist_ok=True)
    (directory / "STOP").touch(exist_ok=True)
    # A revoked reader may finish its last page command. Wait for that operation
    # before inspecting its incident file. An unanswered ticket holds no OS lock.
    with ExitStack() as locks:
        for slot in sorted(directory.iterdir()):
            # Old checkpoints may point to a moved installation. Fence the
            # actual group on disk; a published result has finished its last page operation.
            if (re.fullmatch(r"[0-9]+(?:-[0-9a-f]{32})?", slot.name) and slot.is_dir()
                    and slot.resolve().parent == directory and not (slot / "result.json").is_file()):
                locks.enter_context(exclusive(slot, step="end-round"))
        incidents = []
        for path in directory.glob("incident-*.json"):
            incident = read_json(path)
            incident.setdefault("at", datetime.fromtimestamp(path.stat().st_mtime, CHINA).isoformat())
            incidents.append(incident)
        return incidents


def _preserve_receipt(flow):
    s = flow.s
    intent = s.get("inflight")
    if not intent:
        return
    key, op = intent.get("jobId"), intent.get("operation_id")
    if not key or not op:
        raise ValueError("中断记录缺少岗位或操作号，须在原轮核实，才能保留可靠的去重记录。")
    previous = flow.ledger.get_operation(op)
    if previous:
        if (previous["jobId"] != key or previous["session_id"] != s["session_id"]
                or previous.get("round_id") != intent.get("round_id", s.get("round_id"))):
            raise ValueError("发送意图与台账身份不符，保留原断点待核账。")
        return
    job = next((row for row in s.get("queue", []) if row.get("jobId") == key), {"jobId": key})
    flow.ledger.record(s["session_id"], job, "unknown", operation_id=op,
                       round_id=intent.get("round_id", s.get("round_id")), attempted_at=intent.get("started_at"),
                       detail="用户结束原轮时送达尚未确认，请凭原操作号核实。")


def preserve_shortlist(previous, fresh):
    """Bind re-review to the same approved IDs after an explicit criteria change."""
    from copy import deepcopy
    fresh["drain_approved"] = deepcopy(previous["drain_approved"])
    if not fresh.get("cross_page") or not previous.get("cross_page"):
        # Keep each original batch index so any later individual review retains the
        # original operation ID and URL; superseded approvals cannot be used to send.
        for key in ("queue", "page", "batch", "processed", "tab_id", "target_page", "borrowed_tab", "work_id"):
            if key in previous:
                fresh[key] = deepcopy(previous[key])
        old_reviews = previous.get("jd_batch_reviews") or {}
        fresh["jd_batch_reviews"] = {key: {"status": "incomplete"} for key in old_reviews}
        ids = [key for key, row in old_reviews.items() if row.get("status") in {"approved", "immediate", "ready"}]
        fresh["drain_approved"]["needs_review"] = ids
        return
    scope = fresh["cross_page"]
    needed_tabs = set()
    for key, candidate in previous["cross_page"]["candidates"].items():
        if candidate["status"] not in {"ready", "incomplete"}:
            continue
        reason = "全轮要求已修订；原名单中的岗位须按新要求逐岗复审。"
        updated = dict(candidate, status="incomplete", reason=reason)
        scope["candidates"][key] = updated
        scope["unread"][key] = updated
        fresh.setdefault("jd_reviews", {})[key] = dict(jobId=key, status="incomplete", reason=reason,
                                                      review_source=updated)
        needed_tabs.add(str(candidate["source_tab_id"]))
    needed_tabs.update(str(src["source_tab_id"]) for group in scope["conflicts"].values() for src in group)
    for key in needed_tabs:
        old = previous.get("source_tabs", {}).get(key)
        if old:
            fresh.setdefault("source_tabs", {})[key] = old
            fresh.get("superseded_source_tabs", {}).pop(key, None)
    if previous.get("parallel"):
        fresh["parallel"] = deepcopy(previous["parallel"])
        fresh["parallel"]["pending_reviews"] = {}


def unsettled_contacts(flow):
    s = flow.s
    if s.get("round_id"):
        return flow.ledger.pending_round_contacts(s["round_id"])
    rows = flow.ledger.unresolved_attempts(session_id=s["session_id"])
    return [{"jobId": row["jobId"], "operation_id": row["operation_id"]} for row in rows]


def advance_approved(flow):
    """Schedule only committed reviews. Discovery cursors stay available as unfinished evidence."""
    import tiers
    s = flow.s
    if s.get("inflight") or s.get("subagent_wave") or s["phase"] == "halted":
        return
    plan = s.get("cross_page")
    pending = unsettled_contacts(flow)
    blockers = [{"kind": "unconfirmed", **row, "reason": "已尝试送达，须按原操作核账。"} for row in pending]
    remaining = flow.target_progress()["remaining"]
    job_blocks = []
    if plan:
        confirmed = flow.ledger.confirmed_job_ids(s)
        quota = tiers.quota_snapshot(flow)
        ready = []
        for key, candidate in plan["candidates"].items():
            if key in confirmed:
                candidate.update(status="confirmed", reason="")
                continue
            status = candidate["status"]
            if status in {"confirmed", "previously_contacted", "contact_unverified"} or key in plan.get("refill_deferred", {}):
                continue
            if status == "ready" and key not in plan["conflicts"]:
                if not tiers.quota_allows(flow, candidate["tier"], quota):
                    job_blocks.append(dict(kind="quota", jobId=key, reason="本轮已确认送达比例尚无该档额度。"))
                else:
                    ready.append(candidate)
            elif key in plan["conflicts"] or status == "incomplete":
                job_blocks.append(dict(kind="identity_conflict" if key in plan["conflicts"] else status,
                                     jobId=key, reason=candidate.get("reason") or "原审批有待逐岗复核。"))
        if remaining > len(pending) and ready:
            candidate = min(ready, key=lambda c: (plan["tiers"].index(c["tier"]), c["priority"], c["job"]["jobId"]))
            job = candidate["job"]
            plan.update(current_tier=candidate["tier"], blockers=[])
            s.update(phase="queue", jd_batch_stage="delivery", queue=[job], jd_batch_reviews={job["jobId"]: candidate},
                     processed=[], next_index=1, current_index=0, jd_delivery_order=[1], current_jd=None, decision=None)
            return
        if remaining:
            blockers.extend(job_blocks)
        plan.update(current_tier=None, blockers=blockers)
    elif remaining > len(pending):
        # Preserve original indexes: single-source operation IDs include the batch and index.
        approvals = [(i, s["jd_batch_reviews"].get(j["jobId"], {})) for i,j in enumerate(s["queue"], 1)
                     if i not in s["processed"]]
        indexes = [i for i, row in sorted(approvals, key=lambda pair: pair[1].get("decision", {}).get("priority", 0))
                   if row.get("status") in {"approved", "immediate"}]
        job_blocks = [dict(kind="incomplete", jobId=key, reason="本轮要求已修订，需重新审核该岗位。")
                      for key in s["drain_approved"].get("needs_review", [])
                      if s["jd_batch_reviews"].get(key, {}).get("status") == "incomplete"]
        blockers.extend(job_blocks)
        if indexes:
            s.update(phase="queue", jd_batch_stage="delivery", jd_delivery_order=indexes, next_index=indexes[0],
                     current_index=0, decision=None, current_jd=None)
            return
    s["drain_approved"]["blockers"] = blockers
    s.update(phase="tier_hold" if blockers else "tier_done", jd_batch_stage="done",
             next_index=0, current_index=0, decision=None, current_jd=None)


def drain(flow):
    s = flow.s
    if not s or s.get("ended_explicitly"):
        raise ValueError("需要尚未明确结束的原轮断点。")
    if s.get("drain_approved") and s["phase"] == "finished":
        return {"phase": "finished", "next": "init", **flow.target_progress()}
    if not s.get("drain_approved"):
        s["drain_approved"] = {"at": now().isoformat(), "reason": flow.args.reason or "只处理已有审批与待核回执"}
        if not s.get("cross_page"):
            s["drain_approved"]["needs_review"] = [key for key, row in s.get("jd_batch_reviews", {}).items()
                                                    if row.get("status") in {"approved", "immediate"}]
        flow.log("drain_approved", phase=s["phase"])
    marker = s["drain_approved"]
    if s.get("pending_page"):
        marker["pending_page"] = s.pop("pending_page")
    flow.cp.save(refresh_views=False)
    if s.get("inflight"):
        if s.get("subagent_wave"):
            from subagent_worker import revoke
            revoke(s["subagent_wave"]["tickets"], cancel=True)
        return {"phase": s["phase"], "next": "reconcile", **flow.target_progress()}
    if s.get("subagent_wave"):
        from workflow import digest
        if digest(flow.load_config()) != s.get("profile_hash"):
            return flow.halt("profile_changed", "已保存收尾要求；原工单的画像待核实。")
        import subagent_coordinator
        try:
            wait = subagent_coordinator.stop_discovery(flow)
        except BrowserError as exc:
            return flow.halt(exc.code, str(exc))
        if wait:
            return wait
    if s["phase"] == "halted":
        return {"phase": "halted", "next": flow.next_step(), "code": s.get("stop_reason"), **flow.target_progress()}
    advance_approved(flow)
    flow.save()
    return {"phase": s["phase"], "next": flow.next_step(), "drain_approved": marker, **flow.target_progress()}


def end(flow):
    s = flow.s
    archive_partial = getattr(flow.args,"archive_saturated_risk",False)
    if archive_partial and flow.args.old_round_id != s.get("round_id"):
        return {"code":"prior_round_mismatch","detail":"指定归档的轮次不是原轮。","next":None}
    if not s or s.get("ended_explicitly"):
        if archive_partial and not s.get("partial_risk_close"):
            return {"code":"awaiting_receipts","detail":"已结束的轮次不能补作部分归档。","next":None}
        return {"phase":s.get("phase"),"next":"init",**_partial_summary(s.get("partial_risk_close"))}
    partial = None
    if archive_partial:
        flow.load_config()
        from source_lifecycle import verify_partial_source
        partial = partial_risk_boundary(flow, sealing=True)
        if not partial:
            return {"code":"awaiting_receipts","detail":"原安全验证未满足独立归档的确证条件。","next":None}
        try:
            verify_partial_source(flow, partial, sealing=True)
        except BrowserError as exc:
            return {"code":exc.code,"detail":str(exc),"next":None}
    try:
        incidents = _end_wave(flow)
    except RunLocked:
        return {"code": "worker_draining", "detail": "旧工单已撤回，正在完成最后一次只读操作。稍后重试结束本轮。",
                "next": "end-round"}
    _preserve_receipt(flow)
    # Archive the full old cursor before detaching its approvals, work orders and revisions.
    token = sha256(s["session_id"].encode()).hexdigest()
    archive = flow.root / "ended_rounds" / (token + ".json")
    if partial and archive.exists():
        if read_json(archive) != s:
            return {"code":"awaiting_receipts","detail":"已保存的原轮存档与当前断点不符；不覆盖。","next":None}
    else:
        write_json(archive, s)
    s.update(phase="finished", ended_explicitly=True, ended_at=now().isoformat(),
             finish_note=flow.args.reason or "用户明确结束本轮", inflight=None,
             ending_incidents=incidents)
    if partial:
        s["partial_risk_close"] = partial
        s["finish_note"] = "本轮未达标：旧发送结果不明并保留，未重发、不计成功。"
    cleanup = s.pop("revision_cleanup_incident", None)
    if cleanup:
        incidents.append(cleanup)
    s.pop("subagent_wave", None)
    s.pop("pending_revision", None)
    flow.save()
    flow.log("end_round", archive=str(archive), **_partial_summary(partial))
    return {"phase":"finished","next":"init","archive":str(archive),
            "report":flow.report(),**flow.target_progress(),**_partial_summary(partial)}


def _partial_summary(partial):
    return {"previous_round": {k:partial[k] for k in
            ("outcome","confirmed","target","unknown","protected_confirmed","protected_min")}} if partial else {}


def _prior_day_archive(flow):
    # Same canonical location as normal termination. An existing archive may
    # belong to a Windows retry after the archive write but before the checkpoint.
    return flow.root/"ended_rounds"/(sha256(flow.s["session_id"].encode()).hexdigest()+".json")


def _previous_day_idle(flow, *, inspect_completed_wave=False):
    from parallel_coordinator import _rotation_audit_tabs
    from source_lifecycle import _preparations
    s = flow.s
    if (read_json(flow.root/"batch_delivery_stop.json") is not None or
            any(e.get("code") for e in _stops(s,None)[2:]) or
            any(s.get(k) for k in ("inflight","pending_revision","pending_page",
                 "reopening_sources","saved_detail_visits","opening_source_tab","chat_receipt_visit",
                 "revision_cleanup_incident","receipt_rollover")) or
            s.get("parallel",{}).get("pending_reviews") or _rotation_audit_tabs(s,flow=flow) != set() or
            any(_preparations(s)[0] + _preparations(s)[1])):
        raise BrowserError("prior_round_not_settled","昨天仍有工单、发送或站方暂停记录；保留原状，不开启新批。")
    if not s.get("account_name") or not s.get("session_id") or not s.get("round_id"):
        raise BrowserError("prior_round_not_settled","上个批次的归属未核实，未更改原记录。")
    if s.get("subagent_wave"):
        if inspect_completed_wave:
            return _verified_finished_readers(flow)
        raise BrowserError("prior_round_not_settled","昨天仍有工单、发送或站方暂停记录；保留原状，不开启新批。")


def _verified_finished_readers(flow):
    """Only native, finished read-only tickets can retire an old halted wave."""
    from storage import lock_info
    import subagent_worker as workers

    s, wave = flow.s, flow.s["subagent_wave"]
    # The enclosing init owns the old checkpoint lock. A halted checkpoint
    # rejects every new worker page operation; a previously admitted reader
    # still has its ticket OS lock, which must be checked independently.
    try:
        wid = wave["id"]
        if (s.get("phase") != "halted" or not re.fullmatch(r"[0-9a-f]{32}",str(wid)) or
                not re.fullmatch(r"[0-9a-f]{32}",str(s["round_id"])) or wave.get("draining")
                or any(s.get(k) for k in ("queue","decision","current_jd","drain_approved"))
                or read_json(flow.cp.path) != s):
            raise ValueError
        base=(flow.root/"subagent_rounds").resolve()
        segment=(base/s["round_id"]/wid).resolve(strict=True)
        if segment.parent.parent != base or segment.name != wid or segment.parent.name != s["round_id"]:
            raise ValueError
        if any((segment/m).exists() for m in ("STOP","CANCELLED")) or any(segment.glob("incident-*.json")):
            raise ValueError
        dirs=[p for p in segment.iterdir() if p.is_dir()]
        if (not dirs or any(p.resolve().parent != segment or p.name != p.resolve().name
                            or not re.fullmatch(r"[0-9]+(?:-[0-9a-f]{32})?",p.name)
                            or (info := lock_info(p))["active"] or info.get("stop_pending") for p in dirs)):
            raise ValueError
        handles=wave["tickets"]
        pool=s.get("parallel") or {}
        roster=pool.get("registered_agents") or {}
        if not isinstance(handles,list) or not handles or len({t["slot"] for t in handles}) != len(handles):
            raise ValueError
        receipts,completed_tabs=[],set()
        for ticket in handles:
            path, req=workers._request(ticket)
            if (path.parent not in dirs or path.parent.parent != segment or ticket["wave"] != wid
                    or ticket["round_id"] != s["round_id"] or req["checkpoint"] != flow.cp.path.name
                    or (req.get("session"),req.get("account"),req.get("profile_hash"),req.get("plan"),req.get("daemon_url"))
                       != (s.get("bridge_session"),s["account_name"],s.get("profile_hash"),s.get("round_plan"),flow.args.daemon_url)
                    or workers._generation(req) != workers._generation(s)
                    or not ticket.get("agent_id") or roster.get(str(ticket["slot"])) != ticket["agent_id"]):
                raise ValueError
            lane=(pool.get("lanes") or {}).get(ticket["keyword"]) or {}
            result=workers.read_result(ticket)
            if (not result or result.get("agent_id") != ticket["agent_id"] or result.get("kind") != "complete"
                    or not isinstance(result.get("receipt"),str) or not result["receipt"]
                    or result.get("decision") is not None or result.get("code")
                    or result["event"].get("kind") not in {"review_reused","terminal_echo"}
                    or result["lane"].get("target") != lane.get("target")
                    or not isinstance(lane.get("target"),dict) or type(ticket["tab_id"]) is not int
                    or ticket["tab_id"] <= 0 or lane["target"].get("tab_id") != ticket["tab_id"]
                    or ticket["tab_id"] in completed_tabs or result["lane"].get("number") != lane.get("number")):
                raise ValueError
            receipts.append(workers._digest(result))
            completed_tabs.add(ticket["tab_id"])
        return {"wave_id":wid,"result_hashes":sorted(receipts),"tab_ids":sorted(completed_tabs)}
    except (KeyError,TypeError,ValueError,OSError) as exc:
        raise BrowserError("prior_round_not_settled","昨天仍有活动或无法核实的旧工单，不收页、不启动新批。") from exc


def _dated_seal_safe(flow):
    _previous_day_idle(flow)
    s = flow.s
    if s.get("stop_reason") != "consecutive_unknown" or s.get("target_met"):
        raise BrowserError("prior_round_not_settled","昨天的记录不符合这一收尾路径，未更改原批次。")


def verify_previous_day_seal(flow):
    from execution_roles import MODE, owner
    s, marker = flow.s, flow.s.get("previous_day_seal") or {}
    _dated_seal_safe(flow)
    try:
        prior_date = date.fromisoformat(s["date"])
        archive = _prior_day_archive(flow)
        raw = archive.read_bytes()
        snapshot = read_json(archive)
    except (KeyError,ValueError,TypeError,OSError) as exc:
        raise BrowserError("prior_seal_unverified","昨天的原始封存未核实，未开新批。") from exc
    changed = {"phase","ended_explicitly","ended_at","finish_note","updated_at","previous_day_seal"}
    if (owner(s) != MODE or (s.get("phase"),s.get("ended_explicitly")) != ("finished",True)
            or prior_date >= now().date()
            or marker.get("round_id") != s["round_id"] or marker.get("session_id") != s["session_id"]
            or marker.get("date") != s["date"] or marker.get("archive_sha256") != sha256(raw).hexdigest()
            or not isinstance(snapshot,dict) or snapshot.get("phase") != "halted"
            or {k:v for k,v in snapshot.items() if k not in changed} != {k:v for k,v in s.items() if k not in changed}):
        raise BrowserError("prior_seal_unverified","昨天的原始封存未核实，未开新批。")
    return marker


def seal_previous_day(flow):
    """Under the normal exclusive lock, stop an idle old strong-role round without sending."""
    from execution_roles import MODE, owner, _date
    s = flow.s
    if s.get("previous_day_seal"):
        verify_previous_day_seal(flow)
        return {"phase":"finished","already_sealed":True,"next":None}
    try:
        old_date = date.fromisoformat(s["date"])
    except (KeyError,ValueError,TypeError) as exc:
        raise BrowserError("prior_date_unverified","昨天的批次日期未核实，未封存。") from exc
    if (owner(s) != MODE or old_date >= now().date() or s.get("phase") != "halted"
            or s.get("ended_explicitly") or _date(s["execution_grant"]["expires_at"]) > now()):
        raise BrowserError("prior_date_unverified","仅封存已跨日并停止的旧批次；本日按原流程处理。")
    _dated_seal_safe(flow)
    reason = flow.args.reason.strip()
    if not reason or len(reason)>256:
        raise ValueError("请记录已有明确收尾指令的简短依据。")
    archive = _prior_day_archive(flow)
    prior = read_json(archive)
    if prior is not None and prior != s:
        raise BrowserError("prior_seal_unverified","已存在不同的昨天归档，不覆盖。")
    if prior is None:
        write_json(archive,s)
    _dated_seal_safe(flow)
    if read_json(archive) != s:
        raise BrowserError("prior_seal_unverified","未确认归档写入，旧批次保持暂停。")
    seal = {"round_id":s["round_id"], "session_id":s["session_id"], "date":s["date"],
            "archive_sha256":sha256(archive.read_bytes()).hexdigest()}
    s.update(phase="finished",ended_explicitly=True,ended_at=now().isoformat(),
             finish_note=reason,previous_day_seal=seal)
    flow.cp.save(refresh_views=False)
    return {"phase":"finished","sealed_old_round":s["round_id"],"next":None}


def _stops(state, marker):
    from parallel_coordinator import _incidents
    return [marker or {}, {"code": state.get("stop_reason"), "at": state.get("stop_at"),
                           "detail": state.get("stop_detail"), "tab_id": state.get("tab_id")},
            state.get("serial_safety_incident") or {},
            *state.get("ending_incidents", []), *_incidents(state.get("parallel", {}))]


def _receipt_index(flow, operation):
    return flow.root/"archived_receipts"/(sha256(operation.encode()).hexdigest()+".json")


def _valid_receipt_boundary(flow):
    """Only the specific protected, capacity-consuming original operation may cross a round."""
    import tiers
    from parallel_coordinator import _rotation_audit_tabs
    s, a = flow.s, flow.args
    rule = s.get("cross_page", {}).get("static_quota") or {}
    requested = flow.requested_plan.get("cross_page_priority", {})
    hand = s.get("parallel", {}).get("slot_chat_handoff") or {}
    sealed = s.get("receipt_rollover") or (read_json(_receipt_index(flow,hand["operation_id"])) if hand.get("operation_id") else None)
    from workflow import digest
    if (not getattr(a,"new_round",False) or s.get("date") != now().date().isoformat()
            or digest(flow.profile) != s.get("profile_hash")
            or s.get("archived_receipt_hold") or s.get("target_met")
            or not s.get("round_plan", {}).get("subagent_count") or s["round_plan"]["parallel_pages"] < 2
            or not requested.get("recommendation_only")
            or not s.get("cross_page", {}).get("recommendation_only")
            or not rule or rule.get("carry_from_round") or rule != requested.get("static_quota")
            or s["cross_page"]["tiers"] != requested.get("tiers")
            or a.additional != rule["target"] or s.get("round_target") != rule["target"]
            or any(flow.requested_plan.get(k) != s["round_plan"].get(k) for k in ("parallel_pages","subagent_count"))
            or s.get("phase") not in ("parallel_discovery","parallel_wait","tier_hold","finished")
            or s.get("phase") == "finished" and not s.get("ended_explicitly")
            or any(s.get(k) for k in ("inflight","subagent_wave","pending_revision","pending_page","reopening_sources",
                                      "opening_source_tab","saved_detail_visits","drain_approved","chat_receipt_visit"))
            or s.get("parallel", {}).get("pending_reviews") or _rotation_audit_tabs(s, flow=flow) != set()
            or s["cross_page"].get("retry") or s["cross_page"].get("early_delivery")
            or not s.get("account_name") or not s.get("round_id")
            or any(item.get("code") or item.get("detail") for item in _stops(s, read_json(flow.root/"batch_delivery_stop.json")))):
        return None
    if s["phase"] == "finished":
        snapshot = read_json(flow.root/"ended_rounds"/(sha256(s["session_id"].encode()).hexdigest()+".json"))
        if not snapshot or any(snapshot.get(k) != s.get(k) for k in ("round_id","session_id","account_name","profile_hash")):
            return None
    pending = flow.ledger.unresolved_round_attempts(s["round_id"])
    if sealed:
        # A late resolution cannot undo a previously genuine, sealed boundary.
        row = flow.ledger.get_operation(sealed["operation_id"]) or {}
        if pending and (len(pending) != 1 or pending[0].get("operation_id") != sealed["operation_id"]):
            return None
    elif len(pending) == 1:
        row, = pending
    else:
        return None
    quota = tiers.static_quota_snapshot(flow, rule)
    if (row.get("status") != "unknown" or row.get("decision") != "APPROVE"
            or row.get("round_id") != s["round_id"] or row.get("session_id") != s.get("session_id")
            or row.get("account_name") != s["account_name"] or not row.get("jobId")
            or row.get("tier") not in requested["tiers"] or row.get("outcome_code") != "wrong_landing"
            or row.get("detail") != "当前专用标签页已离开职位列表：/web/geek/chat"
            or hand.get("marked") is not True or hand.get("operation_id") != row.get("operation_id")
            or hand.get("tab_id") != row.get("source_tab_id") or hand.get("session") != s.get("bridge_session")
            or hand.get("round_id") != s["round_id"] or not hand.get("work") or not hand.get("url")
            or quota["evidence_unverified"] or quota["occupied"] > rule["target"]
            or quota["protected_confirmed"] < rule["protected_min"]
            or quota["reserved_other"] > rule["target"] - rule["protected_min"]
            or any(quota["reserved_tiers"][k] > v for k,v in rule["tier_caps"].items())
            or (not sealed and (quota["confirmed"] != rule["target"] - 1
                               or quota["occupied"] != rule["target"] or quota["pending"] != 1))):
        return None
    held = dict(job_id=row["jobId"], operation_id=row["operation_id"], round_id=s["round_id"],
                session_id=s["session_id"], account=s["account_name"], date=row["date"],
                tab_id=hand["tab_id"], bridge_session=hand["session"], url=hand["url"], target=rule["target"],
                confirmed_at_seal=(sealed or {}).get("confirmed_at_seal", quota["confirmed"]))
    if sealed and any(sealed.get(k) != v for k,v in held.items()):
        return None
    return sealed or held


def partial_risk_boundary(flow, *, sealing=False):
    """A verified local shortfall is not either completion or retry of the interrupted contact."""
    import execution_roles
    import tiers
    from ledger import is_confirmed_delivery
    from parallel_coordinator import _rotation_audit_tabs
    from source_lifecycle import _preparations
    from workflow import digest

    s, a = flow.s, flow.args
    next_plan = (s.get("round_plan") or {}) if sealing else flow.requested_plan
    requested = next_plan.get("cross_page_priority") or {}
    current = s.get("cross_page") or {}
    rule = current.get("static_quota") or {}
    saved = s.get("partial_risk_close")
    today = now().date().isoformat()
    intent = (getattr(a,"archive_saturated_risk",False) and a.old_round_id == s.get("round_id") and not saved
              if sealing else getattr(a,"new_round",False) and saved is not None)
    if (not intent or not execution_roles.operational(s)
            or execution_roles.rehearsal(s) or next_plan.get("execution_owner") != execution_roles.OPERATIONAL
            or s.get("date") != today or not s.get("account_name") or not s.get("work_id")
            or not s.get("bridge_session") or s.get("browser_kind") != "chrome"
            or digest(flow.profile) != s.get("profile_hash")
            or s.get("phase") not in {"parallel_discovery", "parallel_wait", "tier_hold", "finished"}
            or s.get("phase") == "finished" and not s.get("ended_explicitly")
            or not s.get("round_id") or not s.get("session_id") or s.get("target_met")
            or any(s.get(k) for k in ("inflight","subagent_wave","pending_revision","pending_page","drain_approved",
                    "archived_receipt_hold","prior_partial_risk_close","receipt_rollover","revision_cleanup_incident"))
            or s.get("stop_manual") or s.get("consecutive_unknown") or s.get("unknown_streak")
            or (flow.root/"batch_delivery_stop.json").exists()
            or any(x.get("code") or x.get("detail") for x in _stops(s, None))
            or s.get("parallel", {}).get("safety_source") is not None
            or s.get("parallel", {}).get("slot_chat_handoff") or s.get("parallel", {}).get("pending_reviews")
            or _rotation_audit_tabs(s, flow=flow) != set()
            or any(any(rows) for rows in _preparations(s))
            or not current.get("recommendation_only") or not requested.get("recommendation_only")
            or current.get("retry") or current.get("early_delivery")
            or not rule or rule.get("carry_from_round") or rule != requested.get("static_quota")
            or (not sealing and a.additional != rule["target"]) or s.get("round_target") != rule["target"]
            or current.get("tiers") != requested.get("tiers")
            or any(s["round_plan"].get(k) != next_plan.get(k)
                   for k in ("parallel_pages","subagent_count","page_filters"))):
        return None

    if s["phase"] == "finished":
        archived = read_json(_prior_day_archive(flow)) or {}
        if (any(archived.get(k) != s.get(k) for k in
                ("round_id","session_id","account_name","date","profile_hash","round_target"))
                or archived.get("target_met")):
            return None
    pending = flow.ledger.unresolved_round_attempts(s["round_id"])
    if len(pending) != 1:
        return None
    row, = pending
    tid = row.get("source_tab_id")
    attempt = row.get("attempted_at")
    sent = flow.ledger.confirmed_round_receipts(s["round_id"])
    if (row.get("status") != "unknown" or row.get("decision") != "APPROVE"
            or row.get("outcome_code") != "risk_control" or row.get("account_name") != s["account_name"]
            or row.get("session_id") != s["session_id"] or row.get("date") != today
            or not row.get("operation_id") or not row.get("jobId") or type(tid) is not int or tid <= 0
            or row["jobId"] in sent or row.get("tier") not in rule["protected_tiers"]
            or not isinstance(attempt, str) or not attempt.startswith(today+"T")
            or row.get("source_url") is None
            or any(r.get("account_name") != s["account_name"] or r.get("date") != today
                   or r.get("session_id") != s["session_id"] for r in sent.values())):
        return None
    try:
        instant = datetime.fromisoformat(attempt)
        if instant.utcoffset() is None or instant.date().isoformat() != today or instant >= now():
            return None
    except (TypeError, ValueError):
        return None

    # Fresh list verification is also mandatory. An expired marker or a report
    # of solving a challenge is not proof: require two later native send receipts
    # on this account, not manual/chat review or button-only transitions.
    recovered = []
    for r in sent.values():
        receipt = r.get("receipt") or {}
        stamp = r.get("attempted_at") or r.get("timestamp")
        if (r.get("manual_review") or r.get("receipt_review") or r.get("reviewed_operation")
                or receipt.get("manual") or receipt.get("status") != "success"
                or receipt.get("evidence_kind") != "delivery_notice"
                or not is_confirmed_delivery(r) or not r.get("operation_id")
                or type(r.get("source_tab_id")) is not int or r["source_tab_id"] == tid
                or not isinstance(stamp, str)):
            continue
        try:
            if instant < datetime.fromisoformat(stamp) <= now():
                recovered.append(r["operation_id"])
        except (ValueError, TypeError):
            pass
    quota = tiers.static_quota_snapshot(flow, rule)
    if (len(set(recovered)) < 2 or quota["evidence_unverified"] or quota["pending"] != 1
            or quota["confirmed"] != rule["target"]-1 or quota["occupied"] != rule["target"]
            or quota["protected_confirmed"] != rule["protected_min"]-1
            or quota["reserved_other"] > rule["target"]-rule["protected_min"]
            or any(quota["reserved_tiers"][k] > maximum for k,maximum in rule["tier_caps"].items())):
        return None
    result = dict(outcome="partial_unmet", round_id=s["round_id"], session_id=s["session_id"],
                  account=s["account_name"], date=today, job_id=row["jobId"], operation_id=row["operation_id"],
                  original_tab_id=tid, confirmed=quota["confirmed"], target=rule["target"], unknown=1,
                  protected_confirmed=quota["protected_confirmed"], protected_min=rule["protected_min"],
                  verified_later_operations=sorted(set(recovered)))
    return result if saved is None or saved == result else None


def partial_day_budget(flow):
    """Only the new independent rounds gain a hold, not an allowance/reset."""
    anchor = flow.s.get("prior_partial_risk_close") or flow.s.get("partial_risk_close") or {}
    today = now().date().isoformat()
    if not anchor or anchor.get("date") != today:
        return None
    pending = flow.ledger.unresolved_attempts(on_date=today)
    held = {r.get("operation_id") for r in pending
            if not r.get("legacy_source") and r.get("operation_id")
            and r.get("account_name") in {None, "", anchor["account"]}}
    # Check this even if the old contact subsequently acquires a real receipt:
    # the ordinary daily success count then replaces its possible activity.
    if held and flow.ledger.today_success() + len(held) >= flow.plan["limits"]["fatal"]:
        return {"code":"receipt_budget_reserved","next":None,
                "detail":"当日已确认送达加可能已发达到保守上限；不会把待核计成成功或重发。"}
    return None


def archived_budget_hold(flow):
    """Reserve the old physical attempt conservatively; never label this a platform alert."""
    if (partial := partial_day_budget(flow)):
        return partial
    hold = flow.s.get("archived_receipt_hold") or {}
    if (not hold or hold["date"] != now().date().isoformat()
            or flow.ledger.today_success() + 1 < flow.plan["limits"]["fatal"]):
        return None
    row = next((r for r in flow.ledger.unresolved_attempts(job_id=hold["job_id"], session_id=hold["session_id"])
                if r.get("operation_id") == hold["operation_id"] and r.get("round_id") == hold["round_id"]), None)
    if row:
        return {"code":"receipt_budget_reserved","next":"reconcile",
                "detail":"旧轮这笔待核仍占最多一次当日沟通名额；未证实送达，不再发送。",
                "pending":{"jobId":hold["job_id"],"operation_id":hold["operation_id"]}}


def delivery_day_budget(flow):
    """Enforce the existing daily ceiling even when quiet timeouts can continue."""
    if reserved := archived_budget_hold(flow):
        return reserved
    s = flow.s
    account = s.get("account_name")
    if not account or not s.get("round_id") or s.get("date") != (today := now().date().isoformat()):
        return None
    pending = [row for row in flow.ledger.unresolved_attempts(on_date=today)
               if row.get("operation_id") and not row.get("legacy_source")
               and row.get("account_name") in {None,"",account}]
    # Other modes keep their existing reservation policy. A new normal-page
    # timeout continues only with remaining possible physical activity budget.
    def normal_timeout(row):
        receipt = row.get("receipt")
        guard = receipt.get("verified_timeout_scope") if isinstance(receipt,dict) else None
        return (isinstance(guard,dict) and guard.get("kind") == "normal_owned_page" and
                row.get("account_name") == account and
                all(row.get(k) and guard.get(k) == row[k]
                    for k in ("jobId","operation_id","round_id","session_id","account_name")))
    if not any(normal_timeout(row) for row in pending):
        return None
    possible = {row["operation_id"] for row in pending}
    remaining = flow.plan["limits"]["fatal"] - flow.ledger.today_success()
    if 0 < remaining <= len(possible):
        return {"code":"receipt_budget_reserved","next":None,
                "detail":"已确认送达加可能已发的原操作达到安全用量上限；待核不计送达，不重发。"}
    return None


def _independent_day_idle(flow):
    from execution_roles import independent_previous_day
    from workflow import RECHECKABLE_PAGE_STOPS

    s, a = flow.s, flow.args
    local_stops = RECHECKABLE_PAGE_STOPS | {
        "day_changed","selector_broken","consecutive_unknown","receipt_streak_resolved","target_reached"}
    if (not independent_previous_day(s,flow.requested_plan,a)
            or s.get("stop_reason") not in local_stops
            or (s.get("stop_reason") == "target_reached") != bool(s.get("target_met"))):
        raise BrowserError("prior_day_still_active","不能确认上个批次已停止；原记录保留。")
    rule = flow.requested_plan.get("cross_page_priority",{}).get("static_quota") or {}
    if (not rule or rule.get("carry_from_round") or a.additional != rule.get("target")):
        raise BrowserError("new_day_plan_required","新一日用独立目标与配额，不继承旧轮进度。")
    if flow.ledger.today_success() >= flow.plan["limits"]["fatal"]:
        raise BrowserError("daily_limit","今天共享台账的已确认沟通已达本机保护上限，未开新批。")
    if flow.ledger.unresolved_attempts(on_date=now().date().isoformat()):
        raise BrowserError("current_day_receipt_hold","今天已另有未决沟通，不能把它们当作昨天的记录。")
    return _previous_day_idle(flow,inspect_completed_wave=True)


def _copy_inactive_checkpoint(flow):
    """Preserve the original without certifying that the old task finished."""
    s = flow.s
    source = read_json(flow.cp.path)
    if source != s:
        raise BrowserError("prior_round_changed","上个批次的断点有变化，未开新批。")
    archive = flow.root/"inactive_rounds"/(sha256(s["round_id"].encode()).hexdigest()+".json")
    prior = read_json(archive)
    if prior is not None and prior != source:
        raise BrowserError("prior_round_changed","已存在不同的原快照，不覆盖。")
    if prior is None:
        write_json(archive,source)
    if read_json(archive) != source or read_json(flow.cp.path) != source:
        raise BrowserError("prior_round_changed","未确认保留原断点，未开新批。")


def _start_independent_day(flow):
    from source_lifecycle import verify_inactive_predecessor_pages

    s, a = flow.s, flow.args
    try:
        settled = _independent_day_idle(flow)
        # New account evidence is separate from the old cursor and old role.
        check = Browser(session="boss-submit-day-check-"+uuid4().hex[:12],daemon_url=a.daemon_url)
        check.expected_user = s["account_name"]
        current = check.verify_current_account().get("user")
        if not current or current != s["account_name"]:
            raise BrowserError("account_mismatch","本日账号与已记录账号不一致，未开新批。")
        check_stop_requested()
        def same_boundary():
            check_stop_requested()
            if _independent_day_idle(flow) != settled:
                raise BrowserError("prior_round_changed","旧工单、账号、日限额或安全状态有变化，不收页、不启动新批。")
        same_boundary()
        # The old snapshot must be protected before any automatic page cleanup.
        def archive_before_close():
            same_boundary()
            _copy_inactive_checkpoint(flow)
        verify_inactive_predecessor_pages(flow, settled=settled, check_idle=same_boundary,
                                          archive_before_close=archive_before_close)
        same_boundary()
        _copy_inactive_checkpoint(flow)
        return flow.init(fresh_page=True,verified_user=current,independent_day=True)
    except BrowserError as exc:
        if flow.s is not s:
            return flow.halt(exc.code,str(exc),handoff_driver=flow.driver)
        # Never route an unrelated new-day start back into an old pending job.
        return {"code":exc.code,"detail":str(exc),"next":None}


def start(flow):
    """Validate the new request before ending its predecessor. Never rebind to its old job queue."""
    a, s = flow.args, flow.s
    profile = flow.load_config()
    city = search_city_code(profile)
    if a.city and city and a.city != city:
        raise ValueError("--city 与本轮画像的搜索城市不符。")
    if getattr(a, "new_round", False) or s.get("ended_explicitly"):
        if a.additional is None:
            a.additional = profile.get("daily_target")
        if not a.additional or a.additional < 1:
            raise ValueError("请传 --additional N 指定新轮新增确认送达目标。")
    from execution_roles import independent_previous_day
    if independent_previous_day(s,flow.requested_plan,a):
        return _start_independent_day(flow)
    import tiers
    from source_lifecycle import check_completed_round, claims_completed_round
    next_fixed = getattr(flow, "requested_plan", {}).get("cross_page_priority", {}).get("static_quota") or {}
    fixed = bool(next_fixed)
    previous_partial = s.get("prior_partial_risk_close") or s.get("partial_risk_close") or {}
    if (previous_partial.get("date") == now().date().isoformat()
            and (not fixed or next_fixed.get("carry_from_round"))):
        return {"code":"awaiting_receipts","detail":"当日还有旧轮可能活动，须保持独立固定配额，不能补投原轮。","next":None}
    dated_seal = bool(s.get("previous_day_seal"))
    if dated_seal:
        try:
            if (not fixed or not getattr(a,"new_round",False) or
                    flow.requested_plan["cross_page_priority"]["static_quota"].get("carry_from_round")):
                raise BrowserError("prior_seal_unverified","昨天已封存，新批次须用新的明确计划和原强校验方式启动。")
            verify_previous_day_seal(flow)
        except BrowserError as exc:
            return {"code":exc.code,"detail":str(exc),"next":None}
    completed = fixed and claims_completed_round(s)
    rollover = _valid_receipt_boundary(flow) if fixed and s and not dated_seal else None
    partial = partial_risk_boundary(flow) if fixed and s and not dated_seal and not rollover else None
    if s.get("partial_risk_close") and not partial:
        return {"code":"awaiting_receipts","detail":"此前未达标收尾的原始状态变化；保留原轮，不重复收页。","next":None}
    if partial:
        old = s.get("execution_grant") or {}
        new = flow.execution_grant or {}
        if (not new.get("daemon_url") or new["daemon_url"] != old.get("daemon_url")
                or not new.get("executor",{}).get("agent_id") or new.get("executor") != old.get("executor")
                or new.get("authority_model") != old.get("authority_model")):
            return {"code":"prior_scope_unverified","detail":"下一轮的原执行人或原浏览器连接不符；不收页、不开始新轮。","next":None}
    if (fixed and not (rollover or partial or dated_seal) and s.get("date") == now().date().isoformat()
            and getattr(a, "new_round", False)
            and any(r.get("outcome_code") == "risk_control"
                    for r in flow.ledger.unresolved_round_attempts(s.get("round_id")))):
        marker = read_json(flow.root/"batch_delivery_stop.json") or {}
        notice = next((x for x in _stops(s, marker) if x.get("code") in PLATFORM), None) or {}
        return {"code":notice.get("code","awaiting_receipts"),
                "detail":notice.get("detail") or "旧轮仍有未明确的安全验证期间发送，未满足独立新轮的确证条件。",
                "next":None}
    if s.get("receipt_rollover") and not rollover:
        notice = next((n for n in _stops(s,read_json(flow.root/"batch_delivery_stop.json"))
                       if n.get("code") in PLATFORM and not recheckable_profile_stop(n["code"],n.get("detail"))), None)
        if notice:
            tid = notice.get("incident_tab") or notice.get("tab_id")
            return {"code":notice["code"],"detail":notice.get("detail") or "原平台状态仍未核复。",
                    "next":"次日 init" if notice["code"]=="daily_limit" else "status",
                    **({"incident_tab":tid} if type(tid) is int else {})}
        return {"code":"awaiting_receipts","next":"reconcile","detail":"原封存条件或当前账号、日期、限制未核实；不续开。"}
    if fixed and (s.get("archived_receipt_hold") or s.get("prior_partial_risk_close")
                  or s.get("partial_risk_close")) and (hold := archived_budget_hold(flow)):
        return hold
    if rollover and not s.get("receipt_rollover"):
        file = _receipt_index(flow,rollover["operation_id"])
        indexed = read_json(file)
        if indexed and indexed != rollover:
            return {"code":"awaiting_receipts","detail":"旧回执索引冲突，不继续。","next":"reconcile"}
        if not indexed:
            write_json(file,rollover)
        s["receipt_rollover"] = rollover
        flow.cp.save(refresh_views=False)
    if completed:
        try:
            check_completed_round(flow)
        except BrowserError as exc:
            next_step = {"awaiting_receipts":"reconcile", "worker_draining":"subagent-cancel",
                         "daily_limit":"次日 init"}.get(exc.code, "status")
            return {"code":exc.code, "detail":str(exc), "next":next_step,
                    **({"incident_tab":exc.incident_tab} if getattr(exc, "incident_tab", None) else {}),
                    **flow.target_progress()}
    if s and (s.get("phase") != "finished" or completed and not s.get("ended_explicitly")):
        # Keep the old reviewed and unread buffers in the archive even when
        # this naturally completed predecessor was already marked finished.
        result = end(flow)
        if result.get("code"):
            return result
    if fixed:
        tiers.validate_static_opening(flow)
    # start may end and replace the old checkpoint inside a single CLI step.
    # Release its idle tabs while its ownership and receipt evidence are still available.
    possible_old_sources={**s.get("superseded_source_tabs",{}),**s.get("source_tabs",{})}
    tracked_new = bool(s.get("phase") == "finished" and s.get("account_name") and s.get("bridge_session")
                       and (s.get("work_id") or any(row.get("borrowed") is False
                                                   for row in possible_old_sources.values())))
    if not (fixed or tracked_new) and s.get("phase") == "finished" and s.get("account_name") and s.get("source_tabs"):
        from source_lifecycle import cleanup
        try:
            cleanup(flow)
        except BrowserError as exc:
            flow.log("prior_round_cleanup", code=exc.code, detail=exc.detail)
            if exc.code in PLATFORM:
                incident = s.get("revision_cleanup_incident") or {"code": exc.code, "detail": exc.detail}
                s.setdefault("ending_incidents", []).append(incident)
                flow.cp.save(refresh_views=False)
    marker_path = flow.root / "batch_delivery_stop.json"
    marker = read_json(marker_path)
    stops = _stops(s, marker)
    today = now().date().isoformat()
    if any(e.get("code") == "daily_limit" and str(e.get("at") or s.get("date") or today)[:10] == today for e in stops):
        return {"code": "daily_limit", "detail": "平台当日沟通上限仍生效。", "next": "次日 init"}
    relevant = [e for e in stops if e.get("code") in PLATFORM
                and not recheckable_profile_stop(e["code"], e.get("detail"))]
    observed_user = None
    try:
        if relevant:
            check = Browser(session="boss-submit-start-check-" + uuid4().hex[:12], daemon_url=a.daemon_url)
            check.expected_user = s.get("account_name") or profile.get("user_name") or ""
            ids = [e.get("incident_tab") or e.get("tab_id") for e in relevant]
            observed = check.verify_current_account(incident_tab_ids=[i for i in ids if type(i) is int])
            observed_user = observed["user"]
        if dated_seal and observed_user is None:
            check = Browser(session="boss-submit-start-check-"+uuid4().hex[:12], daemon_url=a.daemon_url)
            check.expected_user = s["account_name"]
            observed_user = check.verify_current_account()["user"]
            if observed_user != s["account_name"]:
                raise BrowserError("account_mismatch","本日账号与旧批次不一致，保留封存。")
            verify_previous_day_seal(flow)
        if (fixed or tracked_new) and s:
            from source_lifecycle import close_verified_predecessor
            close_verified_predecessor(flow,current_verified_account=observed_user,original_marker=marker,
                                       receipt_rollover=rollover,partial_close=partial)
        if completed:
            check_completed_round(flow)
        if marker and (relevant or recheckable_profile_stop(marker.get("code"), marker.get("detail"))):
            if read_json(marker_path) == marker:
                marker_path.unlink()
            else:
                return {"code": "platform_state_changed", "detail": "平台记录在核验期间发生变化，请重新检查。", "next": "init"}
        result = flow.init(fresh_page=True, verified_user=observed_user)
        result.update(_partial_summary(partial))
    except BrowserError as exc:
        if flow.s is s:
            flow.log("new_round_check", code=exc.code)
            next_step = ("reconcile" if fixed and exc.code == "awaiting_receipts" else
                         "处理当前页面后，以同一新轮画像、计划和目标重新执行 init")
            result = {"code": exc.code, "detail": str(exc), "next": next_step}
            if fixed and getattr(exc, "incident_tab", None):
                result["incident_tab"] = exc.incident_tab
            return result
        return flow.halt(exc.code, str(exc), handoff_driver=flow.driver)
    return result
