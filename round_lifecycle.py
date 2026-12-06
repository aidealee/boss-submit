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
