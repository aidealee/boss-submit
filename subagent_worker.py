"""A native child agent can read and review one explicitly leased page per wave."""
from contextlib import ExitStack
import job_review
from copy import deepcopy
import hashlib
import json
from pathlib import Path
import re
import secrets
import time

from browser import BrowserError
import execution_roles
from parallel_lanes import GLOBAL_STOPS, LOCAL_STOPS, advance_lane
from policy import (decision_metadata, decision_prompt, validate_full_jd_decision,
                    validate_immediate_match, verified_internship_pay_source)
from storage import RunLocked, exclusive, file_stamp, load_run_profile, now, read_json, recheckable_profile_stop, write_json


def _digest(value):
    return hashlib.sha256(json.dumps(value, ensure_ascii=False, sort_keys=True,
                                    separators=(",", ":")).encode("utf-8")).hexdigest()


def _component(value):
    if not isinstance(value, str) or not re.fullmatch(r"[a-zA-Z0-9_-]+", value):
        raise ValueError("工单缺少有效的轮次或批次编号。")
    return value


def _generation(binding):
    return binding.get("review_epoch", 0), binding.get("subagent_pool_revision", 0)


def create_ticket(flow, *, wave, slot, lane, agent_id=None, renewal=False, recheck_job_id=None):
    """Called by the coordinator under the normal run lock, before publishing the entire wave."""
    round_id = _component(flow.s["round_id"])
    _component(wave)
    if type(slot) is not int or slot < 0:
        raise ValueError("分身编号须为非负整数。")
    target = lane.get("target") or {}
    if (type(target.get("tab_id")) is not int or target.get("session") != flow.s["bridge_session"]
            or (target.get("keyword") or "") != lane["keyword"] or target.get("released")):
        raise ValueError("请先确认本来源的实际账号、页面筛选与独占标签。")
    slot_directory = f"{slot}-{secrets.token_hex(16)}" if renewal else str(slot)
    directory = (Path(flow.root) / "subagent_rounds" / round_id / wave / slot_directory).resolve()
    path = directory / "assignment.json"
    directory.mkdir(parents=True, exist_ok=False)
    handle = dict(ticket=str(path), lease=secrets.token_hex(24), agent_id=agent_id,
                  slot=slot, round_id=round_id, wave=wave, keyword=lane["keyword"], tab_id=target["tab_id"],
                  recheck_job_id=recheck_job_id)
    request = dict(handle=handle, lane=deepcopy(lane), account=flow.s["account_name"],
                   session=flow.s["bridge_session"], profile_hash=flow.s["profile_hash"],
                   review_epoch=flow.s.get("review_epoch", 0), subagent_pool_revision=flow.s.get("subagent_pool_revision", 0),
                   plan=flow.s["round_plan"], checkpoint=flow.cp.path.name, daemon_url=flow.args.daemon_url)
    write_json(path, request)
    return dict(handle, assignment_sha256=_digest(request))


def _slot(path):
    # Renewals share the group stop marker, but have an immutable lease and result each.
    match = re.fullmatch(r"([0-9]+)(?:-[0-9a-f]{32})?", path.parent.name)
    if not match:
        raise ValueError("路径不属于本轮分身工单。")
    return int(match[1])


def _ticket_path(value):
    path = Path(value).expanduser().resolve(strict=True)
    _slot(path)
    if (path.name != "assignment.json" or len(path.parents) < 5
            or path.parents[3].name != "subagent_rounds"):
        raise ValueError("路径不属于本轮分身工单。")
    return path


def _request(handle):
    path = _ticket_path(handle["ticket"])
    request = read_json(path)
    if not isinstance(request, dict) or handle["assignment_sha256"] != _digest(request):
        raise ValueError("工单内容已改变，请让主 Agent 核实。")
    contract = request["handle"]
    fields = ("lease", "round_id", "wave", "slot", "keyword", "tab_id")
    if (any(handle[k] != contract[k] for k in fields)
            or ("recheck_job_id" in handle) != ("recheck_job_id" in contract)
            or handle.get("recheck_job_id") != contract.get("recheck_job_id")
            or _slot(path) != contract["slot"] or path.parents[1].name != contract["wave"]
            or path.parents[2].name != contract["round_id"] or
            request["checkpoint"] not in {"serial_progress.json", "boss_submit_serial_progress.json"}):
        raise ValueError("分身或轮次与原工单不一致。")
    return path, request


def ticket_recheck_id(handle, retry):
    if "recheck_job_id" in handle:
        return handle["recheck_job_id"]
    if not retry or handle["keyword"] != retry["keyword"]:
        return None
    key = retry["job"]["jobId"]
    # Older releases issued one original ticket with an isolated force-read cursor.
    # A renewed discovery lease in the same wave never belongs to that recheck.
    if Path(handle["ticket"]).parent.name != str(handle["slot"]):
        return None
    _, request = _request(handle)
    cursor = request["lane"]
    if cursor.get("force_full_ids") == [key] and [j["jobId"] for j in cursor.get("pending", ())] == [key]:
        return key


def assigned_lane(handle):
    """Recover the signed discovery cursor when its worker exited without an observation."""
    _, request = _request(handle)
    return request["lane"]


def _incident_file(path):
    return path.parents[1] / ("incident-" + path.parent.name + ".json")


def _delivery_blocks_page(state, tab_id):
    if state.get("phase") != "sending" and not state.get("inflight"):
        return False
    delivery_tab = state.get("tab_id")
    return (state.get("jd_batch_stage") != "stream" or type(delivery_tab) is not int
            or type(tab_id) is not int or delivery_tab == tab_id)


class WaveStop:
    def __init__(self, path, request):
        self.path = path
        self.checkpoint = path.parents[2] / request["checkpoint"]
        self.generation = _generation(request)
        self.tab_id = request["handle"]["tab_id"]
        self.checkpoint_stamp = None
        self.local_stop = False
        self.external = None
        self.checkpoint_stop = False
        self.checkpoint_state = None

    def require_current(self):
        # Atomically replaced checkpoints need parsing only when their metadata changes.
        stamp = file_stamp(self.checkpoint)
        if stamp is None:
            raise ValueError("分身无法确认本轮断点。")
        if stamp != self.checkpoint_stamp:
            state = read_json(self.checkpoint, {})
            if (state.get("round_id") != self.path.parent.name or state.get("pending_revision")
                    or _generation(state) != self.generation):
                raise ValueError("本轮要求已经修订。请停止使用旧工单，按主 Agent 的修订状态继续。")
            self.checkpoint_stop = (state.get("phase") in {"halted", "finished"}
                                    or _delivery_blocks_page(state, self.tab_id)
                                    or "safety_source" in (state.get("parallel") or {}))
            self.checkpoint_state = state
            self.checkpoint_stamp = stamp
        execution_roles.guard_worker(self.checkpoint_state)

    def is_set(self):
        self.require_current()
        marker = read_json(self.path.parents[2] / "batch_delivery_stop.json") or {}
        if marker.get("code") in GLOBAL_STOPS and not recheckable_profile_stop(marker["code"], marker.get("detail")):
            self.external = marker
        return (self.local_stop or self.checkpoint_stop or (self.path / "STOP").is_file()
                or self.external is not None
                or next(self.path.glob("incident-*.json"), None) is not None)

    def require_publishable(self):
        self.require_current()
        if (self.path / "STOP").exists() or (self.path / "CANCELLED").exists():
            raise ValueError("本工单已收回，请由主 Agent 检查已保存的进度。")

    def set(self):
        # advance_lane then raises the original exception. The handler writes
        # its evidence and the cross-process stop as a single atomic file.
        self.local_stop = True


def _decision(data, request, jd):
    if not isinstance(data, dict) or data.get("jobId") != jd["jobId"]:
        raise ValueError("分身决策必须指向本工单已读岗位的 jobId。")
    data = dict(data, decision=str(data.get("decision") or "").upper())
    if data["decision"] == "REJECT" and not str(data.get("reason") or "").strip():
        raise ValueError("REJECT 须说明排除依据。")
    plan = request["plan"]
    tiers = plan["cross_page_priority"]["tiers"]
    if data["decision"] == "APPROVE":
        if "tier" not in data and len(tiers) == 1:
            data["tier"] = tiers[0]
        if data.get("tier") not in tiers:
            raise ValueError("分身决策须使用本轮声明的档名。")
    validate_full_jd_decision(data, jd)
    validate_immediate_match(data, jd, plan.get("immediate_categories", {}))
    return decision_metadata(data)


def _envelope(handle, agent_id, lane, event, **fields):
    base = {k: handle[k] for k in ("slot", "round_id", "wave", "lease")}
    return dict(base, agent_id=agent_id, lane=lane, event=event, **fields)


def has_result(handle):
    path = Path(handle["ticket"])
    return (path.parent / "result.json").is_file() or _incident_file(path).is_file()


def read_result(handle):
    """Validate scope and evidence before the single writer imports a result. No browser access."""
    path, request = _request(handle)
    result = read_json(_incident_file(path)) or read_json(path.parent / "result.json")
    if result is None:
        return None
    _validate_observation(result, handle, request)
    kind = result.get("kind")
    event = result["event"]
    if kind == "incident":
        if (event.get("kind") != "error" or not result.get("code")
                or event.get("code") != result["code"] or not result.get("detail")):
            raise ValueError("异常事件缺少原始原因。")
    elif kind == "complete":
        if event["kind"] == "jd":
            result["decision"] = _decision(result.get("decision"), request, event["jd"])
        elif event["kind"] in {"terminal_echo", "identity_wait"}:
            if result.get("decision") is not None:
                raise ValueError("等待或原记录跳过回执不能附带新审核结论。")
        elif event["kind"] not in {"review_reused", "card_excluded", "incomplete", "parked", "window", "exhausted", "stopped"}:
            raise ValueError("分身返回了未知的来源状态。")
    else:
        raise ValueError("无法确认分身的工单结果。")
    return result


def _validate_observation(row, handle, request):
    if (not isinstance(row, dict) or any(row.get(key) != handle[key] for key in ("round_id", "wave", "slot", "lease"))
            or (handle.get("agent_id") and row.get("agent_id") not in (None, handle["agent_id"]))
            or (request["handle"].get("agent_id") and row.get("agent_id") != request["handle"]["agent_id"])):
        raise ValueError("回传所属分身、批次或租约不匹配。")
    lane, event = row.get("lane") or {}, row.get("event") or {}
    if (lane.get("keyword") != handle["keyword"] or lane.get("target") != request["lane"]["target"]
            or lane.get("number") != request["lane"].get("number")):
        raise ValueError("工单回传的页面归属或筛选绑定发生变化。")
    job = event.get("job")
    if event.get("kind") in {"jd", "review_reused", "card_excluded", "incomplete", "terminal_echo", "identity_wait"}:
        if (not job or not job.get("jobId") or job.get("source_tab_id") != handle["tab_id"]
                or job.get("source_url") != lane["target"]["url"]):
            raise ValueError("工单上的岗位与分身原标签、原来源不符。")
        key = request["handle"].get("recheck_job_id")
        if key and (job["jobId"] != key or event["kind"] not in {"jd", "incomplete"}):
            raise ValueError("单岗复核工单只接受指定岗位的完整 JD 或未完成核查的证据。")
        assigned = next((j for j in request["lane"].get("pending", []) if j.get("jobId") == job["jobId"]), {})
        for field in ("recheck_detail_url", "archived_origin"):
            if job.get(field) != assigned.get(field):
                raise ValueError("分身回传的归档原岗或详情链接与已签工单不符。")
    kind = event.get("kind")
    if kind in {"terminal_echo", "identity_wait"} or "echoed_jobs" in event or "waiting_jobs" in event:
        field = "waiting_jobs" if kind == "identity_wait" else "echoed_jobs"
        extra = event.get(field)
        original = request["lane"].get("pending") or []
        if (kind not in {"terminal_echo", "identity_wait"} or len({"echoed_jobs","waiting_jobs"} & event.keys()) != 1
                or request["handle"].get("recheck_job_id")
                or request["lane"].get("force_full_ids") or not original or original[0] != job
                or not isinstance(extra, list)
                or any(not isinstance(card, dict) or not card.get("jobId") or card not in original
                       or card.get("source_tab_id") != handle["tab_id"] or card.get("source_url") != lane["target"]["url"]
                       for card in extra)
                or len({job["jobId"], *(card["jobId"] for card in extra)}) != len(extra) + 1
                or lane.get("pending") != [card for card in original if card not in [job, *extra]]):
            raise ValueError("等待或跳过的岗位与这份只读工单的原始来源不一致。")
        waiting = dict(request["lane"].get("identity_wait_cards") or {})
        if kind == "identity_wait":
            waiting.update({card["jobId"]:card for card in [job, *extra]})
        if (lane.get("identity_wait_cards") or {}) != waiting:
            raise ValueError("待核身份名片没有按原工单完整保留。")
    if "detail_load_failure" in event:
        proof = event["detail_load_failure"]
        if (event.get("kind") != "incomplete" or event.get("code") != "incomplete_jd"
                or request["handle"].get("recheck_job_id") or job.get("recheck_detail_url")
                or not request["plan"].get("cross_page_priority", {}).get("recommendation_only")
                or lane["target"].get("borrowed") is not False
                or not isinstance(proof, dict) or set(proof) != {"work", "at"}
                or not isinstance(proof["work"], str) or not proof["work"]
                or type(proof["at"]) not in (float, int)):
            raise ValueError("详情空壳见证不属于本次推荐页工单。")
    if "reused_jobs" in event:
        extra = event["reused_jobs"]
        if (event.get("kind") != "review_reused" or not isinstance(extra, list)
                or any(not isinstance(card, dict) or not card.get("jobId")
                       or card.get("source_tab_id") != handle["tab_id"] or card.get("source_url") != lane["target"]["url"]
                       for card in extra) or len({job["jobId"], *(card["jobId"] for card in extra)}) != len(extra) + 1):
            raise ValueError("重复名片的岗位编号或来源与工单不符。")
    if "missing_jobs" in event:
        extra = event["missing_jobs"]
        assigned = {j["jobId"]: j for j in request["lane"].get("pending", ())}
        if (event.get("kind") != "incomplete" or request["handle"].get("recheck_job_id")
                or event.get("code") not in {"stale_job", "job_identity_unverified"} or not isinstance(extra, list)
                or any(not isinstance(card, dict) or assigned.get(card.get("jobId")) != card
                       or card.get("source_tab_id") != handle["tab_id"] or card.get("source_url") != lane["target"]["url"]
                       or card.get("source_position") is None or card["source_position"] != job.get("source_position")
                       for card in extra) or len({job["jobId"], *(card["jobId"] for card in extra)}) != len(extra) + 1):
            raise ValueError("离开当前窗口的岗位与工单的来源或原位置不符。")
    if event.get("kind") == "jd":
        jd = event.get("jd") or {}
        snapshot = request["lane"].get("archived_job_detail")
        if snapshot is not None and (not request["handle"].get("recheck_job_id") or
                any(jd.get(field) != value for field, value in snapshot.items() if field != "salary")
                or jd.get("archived_origin") != job.get("archived_origin")
                or jd.get("recheck_detail_url") != job.get("recheck_detail_url")
                or jd.get("salary") != (snapshot.get("salary_decrypted") or snapshot.get("salary") or job.get("salary"))):
            raise ValueError("归档岗位回传的完整 JD 与本轮新读取的详情不符。")
        if (jd.get("jobId") != job["jobId"] or jd.get("source_tab_id") != handle["tab_id"]
                or jd.get("source_url") != job["source_url"] or jd.get("account_name") != request["account"]):
            raise ValueError("完整 JD 的来源、账号或岗位与工单不符。")


def revoke(tickets, *, cancel=False):
    """Close admission first; a busy, bounded read must settle before cleanup or delivery."""
    paths = [_ticket_path(t["ticket"]) for t in tickets]
    waves = {p.parents[1] for p in paths}
    if len(waves) > 1:
        raise ValueError("无法一起结束不同批次的分身工单。")
    for wave in waves:
        if cancel:
            (wave / "CANCELLED").touch(exist_ok=True)
        (wave / "STOP").touch(exist_ok=True)
    try:
        with ExitStack() as guards:
            for directory in sorted({p.parent for p in paths}):
                guards.enter_context(exclusive(directory, step="revoke"))
    except RunLocked:
        return False
    return True


def _checkpoint(path):
    reg = read_json(path)
    if not isinstance(reg, dict) or reg.get("checkpoint") not in {"serial_progress.json", "boss_submit_serial_progress.json"}:
        raise ValueError("无法确认分身工单的断点。")
    return reg, read_json(path.parents[4] / reg["checkpoint"], {})


def _active(path, lease, agent_id, step):
    # Read only the authoritative checkpoint at the trusted relative location.
    _, state = _checkpoint(path)
    wave = state.get("subagent_wave") or {}
    if (state.get("round_id") != path.parents[2].name or state.get("phase") in {"halted", "finished"}
            or state.get("target_met") or (path.parents[1] / "CANCELLED").exists()):
        raise ValueError("工单已停止或不属于当前活动批次。")
    slot = _slot(path)
    handle = next((h for h in wave.get("tickets", []) if h.get("slot") == slot), None)
    imported_receipt = None
    if (not handle or wave.get("id") != path.parents[1].name or Path(handle["ticket"]).resolve() != path
            or (path.parents[1] / "STOP").exists()):
        # Pump may already have imported this exact result and renewed the slot before
        # the child received stdout. Only an authenticated receipt can be replayed.
        previous = (state.get("parallel") or {}).get("last_agent_tickets", {}).get(str(slot)) or {}
        handle = previous.get("handle")
        imported_receipt = previous.get("receipt")
        if (step != "submit" or not handle or not imported_receipt or Path(handle["ticket"]).resolve() != path
                or not agent_id or previous.get("agent_id") != agent_id):
            raise ValueError("工单已停止或不属于当前活动批次。")
    if (not secrets.compare_digest(handle["lease"].encode(), lease.encode())
            or (handle.get("agent_id") and agent_id != handle["agent_id"])):
        raise ValueError("分身未获本工单的有效租约。")
    _, request = _request(handle)
    registered = state.get("parallel", {}).get("registered_agents", {}).get(str(handle["slot"]))
    if execution_roles.enabled(state) and (not registered or agent_id in execution_roles.role_ids(state)):
        raise execution_roles.ExecutionDenied("execution_role_denied", "该找岗工单必须先绑定独立的真实宿主分身 ID。")
    if registered and agent_id != registered:
        raise ValueError("执行身份与本槽预登记的 Dot 分身不一致。")
    if state.get("pending_revision") or _generation(state) != _generation(request):
        raise ValueError("本轮要求已经修订，原工单暂停。")
    if state.get("bridge_session") != request["session"] or state.get("account_name") != request["account"]:
        raise ValueError("当前账号或桥接会话已改变。")
    if state.get("profile_hash") != request["profile_hash"] or state.get("round_plan") != request["plan"]:
        raise ValueError("工单中的画像或本轮规则已失效。")
    return handle, request, state, imported_receipt


def _poll_mailbox(path, lease, step, agent_id):
    """No lock or browser: either checkpoint generation is a safe read-only snapshot."""
    assignment, state = _checkpoint(path)
    seed = assignment["handle"]
    slot = _slot(path)
    if (seed.get("round_id") != path.parents[2].name or seed.get("wave") != path.parents[1].name
            or seed.get("slot") != slot or not secrets.compare_digest(str(seed.get("lease", "")).encode(), lease.encode())):
        raise ValueError("种子工单、槽位或令牌无效。")
    pool = state.get("parallel") or {}
    registered = pool.get("registered_agents", {}).get(str(slot))
    previous = pool.get("last_agent_tickets", {}).get(str(slot)) or {}
    wave = state.get("subagent_wave") or {}
    current = next((t for t in wave.get("tickets", []) if t["slot"] == slot), None)
    def reply(status, reason):
        return {"slot": slot, "round_id": seed["round_id"], "status": status, "reason": reason,
                "next": step if status == "wait" else "stop"}

    if not state or not state.get("round_id"):
        return reply("halted", "checkpoint_unavailable")
    if state["round_id"] != seed["round_id"]:
        return reply("done", "round_ended")
    try:
        execution_roles.guard_worker(state)
    except execution_roles.ExecutionDenied as exc:
        return reply("halted", exc.code)
    if (path.parents[1] / "CANCELLED").is_file():
        return reply("halted", "ticket_cancelled")
    active_dir = path.parents[2] / _component(wave["id"]) if wave else None
    if current and (active_dir / "CANCELLED").exists():
        return reply("halted", "ticket_cancelled")
    active_seed = current and Path(current["ticket"]).resolve() == path
    authority = current if active_seed else previous.get("handle")
    if _generation(assignment) != _generation(state):
        # Retirement can remove the entire roster, including idle slots. The original
        # slot and lease were verified above; no authority or new ticket is returned.
        if authority and authority.get("wave") == seed["wave"]:
            _request(authority)
        if step == "next":
            outcome = read_json(_incident_file(path)) or read_json(path.parent / "result.json") or {}
            original_id = seed.get("agent_id") or outcome.get("agent_id")
            if not agent_id or (original_id and original_id != agent_id):
                raise ValueError("续领身份与原始 Dot 分身不一致。")
        return reply("halted", "requirements_superseded")
    if (not authority or authority.get("wave") != seed["wave"] or Path(authority["ticket"]).resolve() != path
            or authority.get("lease") != lease):
        raise ValueError("只能使用本槽的活动工单或最近一次已汇总的工单。")
    _request(authority)
    origin = seed.get("agent_id")
    if step == "next":
        if not agent_id or not isinstance(agent_id, str) or agent_id.strip() != agent_id:
            raise ValueError("续领必须提供原 Dot 分身的实际执行 ID。")
        if ((registered and registered != agent_id) or (origin and origin != agent_id)
                or (not active_seed and previous.get("agent_id") != agent_id)):
            raise ValueError("原工单的 Dot 分身与当前续领身份不同。")
        if state.get("pending_revision"):
            return reply("wait", "requirement_revision_pending")
        result = read_result(authority)
        if (not result or (result.get("agent_id") and result["agent_id"] != agent_id)
                or (not active_seed and previous.get("receipt") != result["receipt"])):
            raise ValueError("尚未取得上一工单由本分身完成的匹配回执。")
        if not active_seed and pool.get("agents", {}).get(str(slot)) != agent_id:
            raise ValueError("汇总的分身名册与续领身份不一致。")
    elif not active_seed:
        raise ValueError("identity 只用于仍在活动批次的种子工单。")
    elif state.get("pending_revision"):
        return reply("wait", "requirement_revision_pending")

    phase = state.get("phase")
    if state.get("target_met") or phase in {"tier_done", "finished"}:
        return reply("done", "target_reached" if state.get("target_met") else "round_complete")
    if (state.get("bridge_session") != assignment["session"] or state.get("account_name") != assignment["account"]
            or state.get("profile_hash") != assignment["profile_hash"] or state.get("round_plan") != assignment["plan"]):
        return reply("halted", "round_binding_changed")
    marker = read_json(path.parents[4] / "batch_delivery_stop.json") or {}
    platform_stop = marker.get("code") if marker.get("code") in GLOBAL_STOPS else None
    if phase == "halted" or "safety_source" in pool:
        return reply("wait", state.get("stop_reason") or platform_stop or "platform_stop")
    if _delivery_blocks_page(state, current.get("tab_id") if current else None):
        return reply("wait", "awaiting_receipt")
    if active_dir:
        if (active_dir / "STOP").exists():
            return reply("wait", "joining")
        if next(active_dir.glob("incident-*.json"), None) is not None:
            platform_stop = platform_stop or "platform_stop"
    # A late child still needs its own ticket to acknowledge a wave stop locally.
    # Once it has a receipt, keep it alive while the coordinator handles the incident.
    needs_ticket = current and (step == "identity" or not active_seed)
    if platform_stop and not needs_ticket:
        return reply("wait", platform_stop)
    if step == "identity":
        if not registered:
            return reply("wait", "awaiting_registration")
        if (origin and origin != registered) or (agent_id and agent_id != registered):
            raise ValueError("工单身份与宿主登记不一致。")
        return dict(reply("assigned", "record_wave_stop" if platform_stop else "registered"),
                    agent_id=registered, ticket=str(path), lease=lease, next="submit" if platform_stop else "read")
    if current and not active_seed:
        if ((registered or pool.get("agents", {}).get(str(slot))) != agent_id or current.get("agent_id") != agent_id):
            raise ValueError("新工单没有绑定到该原始 Dot 分身。")
        _request(current)
        return dict(reply("assigned", "record_wave_stop" if platform_stop else "next_ticket"),
                    ticket=current["ticket"], lease=current["lease"],
                    agent_id=agent_id, wave=current["wave"], next="submit" if platform_stop else "read")
    if wave:
        return reply("wait", "awaiting_join" if active_seed else "other_slots_active")
    if state.get("cross_page", {}).get("early_delivery") or state.get("jd_batch_stage") in {"immediate", "stream"}:
        return reply("wait", "early_delivery")
    if phase == "tier_hold":
        return reply("wait", "tier_hold")
    if state.get("jd_batch_stage") == "delivery" or state.get("inflight"):
        return reply("wait", "final_delivery")
    return reply("wait", "awaiting_dispatch")


def mailbox(ticket, lease, step, *, agent_id=None, wait_seconds=0):
    if step not in {"identity", "next"} or type(wait_seconds) is not int or not 0 <= wait_seconds <= 60:
        raise ValueError("邮箱支持 identity 和 next；每次等待可为 0 至 60 秒。")
    path = _ticket_path(ticket)
    deadline = time.monotonic() + wait_seconds
    if not wait_seconds:
        return _poll_mailbox(path, lease, step, agent_id)
    request = read_json(path)
    name = (request or {}).get("checkpoint")
    if name not in {"serial_progress.json", "boss_submit_serial_progress.json"}:
        raise ValueError("无法确认分身工单的断点。")
    data = path.parents[4]
    watch = (data / name, path.parents[1], data / "batch_delivery_stop.json")

    def stamp():
        return tuple(file_stamp(entry) for entry in watch)

    while True:
        before = stamp()
        result = _poll_mailbox(path, lease, step, agent_id)
        if result["status"] != "wait":
            return result
        while time.monotonic() < deadline and stamp() == before:
            time.sleep(min(0.2, max(0, deadline - time.monotonic())))
        if time.monotonic() >= deadline:
            return result


def _completed(result):
    event = result["event"]
    return {"status": result["kind"], "observation": event["kind"], "slot": result["slot"], "wave": result["wave"],
            "jobId": (event.get("job") or {}).get("jobId"), "code": result.get("code"),
            "detail": result.get("detail"), "receipt": result["receipt"]}


def run_worker(ticket, lease, step, *, agent_id=None, decision=None):
    """One read or semantic submission. Repeated reads return the original full JD."""
    if step not in {"read", "submit"}:
        raise ValueError("分身工单仅支持 read 和 submit。")
    path = _ticket_path(ticket)
    with exclusive(path.parent, step="review-" + step):
        handle, request, state, imported_receipt = _active(path, lease, agent_id, step)
        execution_roles.guard_worker(state)
        done = read_result(handle)
        if imported_receipt and (not done or done["receipt"] != imported_receipt):
            raise ValueError("已汇总工单的回执与断点不符。")
        if done:
            if done.get("agent_id") != agent_id:
                raise ValueError("已有回传与当前分身身份不符。")
            accepted = done.get("decision")
            if step == "submit" and accepted is not None and decision is not None:
                if not isinstance(decision, dict):
                    raise ValueError("岗位判定须为 JSON 对象。")
                retry = dict(decision, decided_at=accepted["decided_at"])
                if _decision(retry, request, done["event"]["jd"]) != accepted:
                    raise ValueError("本工单已提交，重试的决策与已保存的版本不同。")
            return _completed(done)
        if _delivery_blocks_page(state, handle["tab_id"]):
            return {"status": "wait", "reason": "awaiting_receipt", "next": step,
                    "wave": handle["wave"], "slot": handle["slot"]}
        progress = path.parent / "observation.json"
        record = read_json(progress)
        if record:
            _validate_observation(record, handle, request)
            if record.get("agent_id") != agent_id:
                raise ValueError("同一工单的读取及判断必须由同一分身完成。")
        signal = WaveStop(path.parents[1], request)
        if not record:
            execution_roles.reject_rehearsal_browser(state)
            stopped = signal.is_set()
            if step != "read" and not (step == "submit" and decision is None and stopped):
                raise ValueError("此分身尚未读取工单中的完整 JD。")
            lane = deepcopy(request["lane"])
            try:
                if stopped:
                    event = {"kind": "stopped"}
                else:
                    if state.get("date") != now().date().isoformat():
                        raise BrowserError("day_changed", "已跨自然日，请由主 Agent 核实本轮状态。")
                    try:
                        profile = load_run_profile(dict(state["profile_binding"]))
                    except (ValueError, OSError) as exc:
                        raise BrowserError("profile_changed", str(exc)) from exc
                    if _digest(profile) != request["profile_hash"]:
                        raise BrowserError("profile_changed", "本轮画像在分身工作期间发生变化。")
                    from parallel_lanes import (ConfirmedReaderContact, PriorReaderEvidence,
                                                identity_wait_observation, terminal_observation)
                    confirmed = ConfirmedReaderContact(path.parents[4], state)
                    event = (terminal_observation(lane, state, confirmed=confirmed)
                             or identity_wait_observation(lane, state))
                    if event is None:
                        prior = PriorReaderEvidence(path.parents[4], state)
                        event = terminal_observation(lane, state, prior=prior)
                    if event is None:
                        event = advance_lane(lane, profile=profile, plan=request["plan"], filters=lane["target"]["applied_filters"],
                                             account=request["account"], session=request["session"], round_id=handle["round_id"],
                                             daemon_url=request.get("daemon_url"), stop_event=signal, worker_tab=handle["tab_id"],
                                             reviews=state.get("jd_reviews", {}))
                if signal.external:
                    raise BrowserError(signal.external["code"], signal.external.get("detail") or "本轮已有平台停机记录。")
            except BrowserError as exc:
                tid = getattr(exc, "incident_tab", None) or lane.get("incident_tab") or handle["tab_id"]
                event = dict(kind="error", code=exc.code, detail=str(exc), incident_tab=tid)
                result = _envelope(handle, agent_id, lane, event, kind="incident", code=exc.code,
                                   detail=str(exc), incident_tab=tid, receipt=secrets.token_urlsafe(24))
                is_local = exc.code in LOCAL_STOPS | {"page_timeout", "stale_job", "incomplete_jd", "job_identity_unverified"}
                write_json(path.parent / "result.json" if is_local else _incident_file(path), result)
                return _completed(result)
            record = _envelope(handle, agent_id, lane, event)
            _validate_observation(record, handle, request)
            signal.require_publishable()
            write_json(progress, record)
        else:
            profile = None
        event = record["event"]
        if event["kind"] == "jd" and step == "read":
            signal.require_current()
            if profile is None:
                profile = load_run_profile(dict(state["profile_binding"]))
                if _digest(profile) != request["profile_hash"]:
                    raise ValueError("分身读取后本轮画像发生变化。")
            instruction = job_review.current(state, event["jd"]["jobId"])
            profile = job_review.effective_profile(profile, instruction)
            return {**({"job_requirement": instruction["reason"]} if instruction else {}),
                    "status": "review", "slot": handle["slot"], "wave": handle["wave"], "job": event["jd"],
                    "jd_file": str(progress), "decision_file": str(path.parent / "decision.input.json"),
                    "instructions": decision_prompt(profile, verified_internship_source=verified_internship_pay_source(
                        state, event["job"], event["jd"])), "review_criteria": request["plan"].get("review_criteria", ""),
                    "tiers": request["plan"]["cross_page_priority"]["tiers"],
                    "immediate_categories": request["plan"].get("immediate_categories", {})}
        result = dict(record, kind="complete", receipt=secrets.token_urlsafe(24))
        if event["kind"] == "jd":
            result["decision"] = _decision(decision, request, event["jd"])
        signal.require_publishable()
        write_json(path.parent / "result.json", result)
        return _completed(result)
