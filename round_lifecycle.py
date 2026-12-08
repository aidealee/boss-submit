"""Explicit task boundaries. Old evidence remains available to the shared ledger."""
from contextlib import ExitStack
from datetime import datetime
from hashlib import sha256
import re
from uuid import uuid4

from browser import Browser, BrowserError
from policy import search_city_code
from storage import CHINA, RunLocked, exclusive, now, read_json, recheckable_profile_stop, write_json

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
        confirmed = flow.ledger.confirmed_job_ids()
        quota = tiers.quota_snapshot(flow)
        ready = []
        for key, candidate in plan["candidates"].items():
            if key in confirmed:
                candidate.update(status="confirmed", reason="")
                continue
            status = candidate["status"]
            if status in {"confirmed", "previously_contacted"}:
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
    if not s or s.get("ended_explicitly"):
        return {"phase": s.get("phase"), "next": "init"}
    try:
        incidents = _end_wave(flow)
    except RunLocked:
        return {"code": "worker_draining", "detail": "旧工单已撤回，正在完成最后一次只读操作。稍后重试结束本轮。",
                "next": "end-round"}
    _preserve_receipt(flow)
    # Archive the full old cursor before detaching its approvals, work orders and revisions.
    token = sha256(s["session_id"].encode()).hexdigest()
    archive = flow.root / "ended_rounds" / (token + ".json")
    write_json(archive, s)
    s.update(phase="finished", ended_explicitly=True, ended_at=now().isoformat(),
             finish_note=flow.args.reason or "用户明确结束本轮", inflight=None,
             ending_incidents=incidents)
    cleanup = s.pop("revision_cleanup_incident", None)
    if cleanup:
        incidents.append(cleanup)
    s.pop("subagent_wave", None)
    s.pop("pending_revision", None)
    flow.save()
    flow.log("end_round", archive=str(archive))
    return {"phase": "finished", "next": "init", "archive": str(archive),
            "report": flow.report(), **flow.target_progress()}


def _stops(state, marker):
    from parallel_coordinator import _incidents
    return [marker or {}, {"code": state.get("stop_reason"), "at": state.get("stop_at"),
                           "detail": state.get("stop_detail"), "tab_id": state.get("tab_id")},
            state.get("serial_safety_incident") or {},
            *state.get("ending_incidents", []), *_incidents(state.get("parallel", {}))]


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
    if s and s.get("phase") != "finished":
        result = end(flow)
        if result.get("code"):
            return result
    # start may end and replace the old checkpoint inside a single CLI step.
    # Release its idle tabs while its ownership and receipt evidence are still available.
    if s.get("phase") == "finished" and s.get("account_name") and s.get("source_tabs"):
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
        if marker and (relevant or recheckable_profile_stop(marker.get("code"), marker.get("detail"))):
            if read_json(marker_path) == marker:
                marker_path.unlink()
            else:
                return {"code": "platform_state_changed", "detail": "平台记录在核验期间发生变化，请重新检查。", "next": "init"}
        result = flow.init(fresh_page=True, verified_user=observed_user)
    except BrowserError as exc:
        if flow.s is s:
            flow.log("new_round_check", code=exc.code)
            return {"code": exc.code, "detail": str(exc), "next": "处理当前页面后，以同一新轮画像、计划和目标重新执行 init"}
        return flow.halt(exc.code, str(exc), handoff_driver=flow.driver)
    return result
