"""Local enforcement for the optional, host-authorized native execution role.

Role capabilities coordinate cooperative clients. They are not a substitute for
Dot's user, process, account or tool permissions.
"""
from datetime import date, datetime, timedelta
import hashlib
import hmac
import json
from pathlib import Path
import re
from urllib.parse import urlsplit
from uuid import uuid4

from browser import Browser, BrowserError
from storage import StopRequested, check_stop_requested, now, read_json

MODE = "native_executor"
OPERATIONAL = "operational_executor"
REHEARSAL = "noncontact_rehearsal"
MODES = {MODE, OPERATIONAL}
ROLES = ("executor", "auditor", "host")
ACTIONS = {"executor-next", "seal-previous-day", "executor-revoke", "audit-request", "audit-read", "audit-submit", "audit-witness", "delivery-preflight"}
AUDITOR = {"audit-read", "audit-submit"}
READ_ONLY = {"status", "plan-status", "cache", "rule-stats"}


def enabled(state):
    return owner(state) in MODES


def owner(state):
    return (state.get("round_plan") or {}).get("execution_owner")


def operational(state):
    return owner(state) == OPERATIONAL


def rehearsal(state):
    return operational(state) and (state.get("execution_grant") or {}).get("scope") == REHEARSAL


def reject_rehearsal_browser(state):
    if rehearsal(state):
        _fail("本演练不允许连接浏览器或调用实投。", "rehearsal_no_browser")


def _clean(value, maximum=256):
    return isinstance(value, str) and 0 < len(value) <= maximum and value == value.strip() and value.isprintable()


class ExecutionDenied(ValueError):
    def __init__(self, code, detail):
        self.code = code
        super().__init__(detail)


def _fail(message, code="execution_role_denied"):
    raise ExecutionDenied(code, message)


def _date(value):
    try:
        result = datetime.fromisoformat(value)
        if result.utcoffset() is not None:
            return result
    except (ValueError, TypeError):
        pass
    _fail("执行角色授权必须有带时区的到期时间。")


def _endpoint(address):
    try:
        parts = urlsplit(address)
        if (parts.scheme == "http" and parts.netloc == f"127.0.0.1:{parts.port}" and parts.port
                and parts.path in ("", "/") and not parts.query and not parts.fragment):
            return f"http://127.0.0.1:{parts.port}"
    except (ValueError, TypeError):
        pass
    _fail("执行授权必须绑定已经核实的同一 Chrome Kimi WebBridge 回环地址。")


def _apply_endpoint(grant, args):
    fixed = _endpoint(grant.get("daemon_url"))
    proposed = getattr(args, "daemon_url", None)
    if proposed and _endpoint(proposed) != fixed:
        _fail("执行授权不能更换浏览器桥接地址。")
    args.daemon_url = fixed


def grant_file(path, *, mode=MODE):
    value = read_json(Path(path).expanduser().resolve())
    fields = {"scope", "authorization_ref", "expires_at", "daemon_url", *ROLES}
    if mode == OPERATIONAL:
        fields.add("authority_model")
    if (not isinstance(value, dict) or set(value) != fields
            or (mode == OPERATIONAL and value.get("authority_model") != "workflow_only")
            or value.get("scope") != "coordinate_and_contact" or not _clean(value.get("authorization_ref"))):
        _fail("缺少本轮实际授权引用、限定范围或真实宿主角色清单。")
    value["daemon_url"] = _endpoint(value["daemon_url"])
    expiry = _date(value["expires_at"])
    if not now() < expiry <= now() + timedelta(hours=24):
        _fail("执行授权须在未来 24 小时以内到期。", "execution_role_expired")
    for role in ROLES:
        item = value[role]
        fields = {"agent_id"} if mode == OPERATIONAL else {"agent_id", "sha256"}
        if (not isinstance(item, dict) or set(item) != fields or not _clean(item["agent_id"])
                or (mode == MODE and not re.fullmatch(r"[0-9a-f]{64}", str(item["sha256"])))):
            _fail("角色须登记真实宿主 ID；强校验模式另须独立凭据摘要。")
    for field in (("agent_id",) if mode == OPERATIONAL else ("agent_id", "sha256")):
        if len({value[role][field] for role in ROLES}) != len(ROLES):
            _fail("执行、独审及宿主的身份和凭据必须各自独立。")
    return value


def role_ids(state):
    grant = state.get("execution_grant") or {}
    return {grant[role]["agent_id"] for role in ROLES if role in grant}


def require_live(grant):
    if not isinstance(grant, dict):
        _fail("执行角色授权未登记。")
    if grant.get("revoked_at"):
        _fail("执行授权已撤回；保留原工单、审批与回执。", "execution_role_revoked")
    if now() >= _date(grant.get("expires_at")):
        _fail("本批的执行期限已到，不能继续原批。原工单、审批与回执保留，可用 status 查看。", "execution_role_expired")


def _authenticate(grant, args, allowed, *, allow_stopped=False):
    if not allow_stopped:
        require_live(grant)
    proof = getattr(args, "role_proof", None)
    declared = getattr(args, "actor_id", None)
    if grant.get("authority_model") == "workflow_only":
        if proof is not None or not _clean(declared):
            _fail("流程分工模式需要当前角色标签，不接收私密凭据。")
        # This labels a command at the workflow layer only. The counterpart
        # verifies the sender of an actual native host message.
        for role in allowed:
            if declared == grant.get(role, {}).get("agent_id"):
                return role
        _fail("所声明执行角色与步骤不符。")
    if declared is not None:
        _fail("强校验模式不能使用自报角色标签。")
    if not isinstance(proof, dict) or set(proof) != {"agent_id", "token"}:
        _fail("需经私有标准输入提供本步骤所需的宿主角色凭据。")
    token = proof["token"]
    if not isinstance(token, str) or not re.fullmatch(r"[0-9a-f]{64}", token):
        _fail("角色凭据无效。")
    digest = hashlib.sha256(token.encode("ascii")).hexdigest()
    for role in allowed:
        spec = grant.get(role, {})
        if proof["agent_id"] == spec.get("agent_id") and hmac.compare_digest(digest, spec.get("sha256", "")):
            return role
    _fail("凭据或宿主身份与本步骤的登记角色不符。")


def _bound(state):
    grant = state.get("execution_grant")
    if (not isinstance(grant, dict) or grant.get("round_id") != state.get("round_id")
            or grant.get("session_id") != state.get("session_id")
            or (grant.get("authority_model") == "workflow_only") != operational(state)):
        _fail("执行授权未绑定当前轮次与会话。")
    return grant


def _earlier_calendar_day(value):
    try:
        return date.fromisoformat(value) < now().date()
    except (TypeError,ValueError):
        return False


def independent_previous_day(state, plan, args):
    """A new day's grant is not permission to edit or restart the old run."""
    if (args.step != "init" or not getattr(args,"new_round",False) or
            not getattr(args,"execution_grant_file",None) or not enabled(state) or
            owner(state) != plan.get("execution_owner") or state.get("previous_day_seal") or
            state.get("phase") != "halted" or not _earlier_calendar_day(state.get("date"))):
        return False
    try:
        old = _bound(state)
        return old.get("scope") == "coordinate_and_contact" and (
            now() >= _date(old.get("expires_at")) or bool(old.get("revoked_at")))
    except ExecutionDenied:
        return False


def preflight(state, plan, args):
    """Run before normal workflow construction can touch the ledger or bridge."""
    step = args.step
    path = getattr(args, "execution_grant_file", None)
    requested = plan.get("execution_owner")
    opted = requested in MODES
    fresh = not state or state.get("phase") == "finished" or independent_previous_day(state,plan,args)
    if path:
        reject_rehearsal_browser(state)
        if step != "init" or not opted or not fresh:
            if (step == "init" and opted and getattr(args,"new_round",False)
                    and _earlier_calendar_day(state.get("date"))):
                _fail("不能确认上个批次已经停止，今天没有开始；原记录保留。", "prior_day_still_active")
            _fail("只能为明确选用执行子智能体的全新轮登记授权，不改正在处理或暂停的旧轮。")
        if state.get("previous_day_seal") and (requested != MODE or not getattr(args,"new_round",False)):
            _fail("旧批次已单独封存；新批次须用原强校验方式明确重新开始。")
        grant = grant_file(path, mode=requested)
        if independent_previous_day(state,plan,args):
            old = _bound(state)
            if (grant["daemon_url"] != _endpoint(old.get("daemon_url")) or
                    grant["authorization_ref"] == old.get("authorization_ref")):
                _fail("新批须沿用原工具连接并核对本次明确要求，未动旧记录。","new_day_intent_unverified")
        _authenticate(grant, args, ("executor",))
        _apply_endpoint(grant, args)
        return grant
    if opted and (fresh or not enabled(state)):
        _fail("启用执行子智能体前须提交本轮明确授权和真实宿主角色清单。")
    if not enabled(state):
        if step in ACTIONS or getattr(args, "role_proof", None) is not None or getattr(args, "actor_id", None) is not None:
            _fail("当前断点未启用执行子智能体；不可借执行凭据接管旧轮。")
        return None
    if step in READ_ONLY:
        return None
    if step == "init" and (getattr(args, "new_round", False) or fresh):
        _fail("请明确授权并登记新轮角色；现有授权不能跨轮复用。")
    grant = _bound(state)
    if step in {"audit-witness", "delivery-preflight"} and not operational(state):
        _fail("该步骤仅用于明确选用的流程分工模式。")
    if rehearsal(state) and step not in ACTIONS | {"subagent-pump", "subagent-inbox", "subagent-join", "subagent-register"}:
        reject_rehearsal_browser(state)
    if step == "seal-previous-day":
        # As with revoke, the authenticated old host can perform a narrowing
        # action after expiry. A workflow-only role label is not that proof.
        if owner(state) != MODE or not _clean(grant.get("host",{}).get("sha256")):
            _fail("昨天的批次尚未收尾；本机无可核实的原宿主身份，未更改旧记录。", "prior_host_unverified")
        _authenticate(grant, args, ("host",), allow_stopped=True)
        if args.old_round_id != state.get("round_id"):
            _fail("指定的昨日批次与已保存的原轮不符，未封存。", "prior_round_mismatch")
    elif step == "executor-revoke":
        _authenticate(grant, args, ("host", "executor"), allow_stopped=True)
    elif step in AUDITOR:
        _authenticate(grant, args, ("auditor",))
    else:
        _authenticate(grant, args, ("executor",))
        if step in {"parallel-discover", "read", "write-decision", "decide", "import-history", "reset-failed"}:
            _fail("执行子智能体只能用已登记原生审核与 deliver-reviewed 发送，不能替审或走旧投递入口。")
        _apply_endpoint(grant, args)
    return None


def bind(state, grant):
    if not grant:
        _fail("缺少可用于新断点的显式角色授权。")
    require_live(grant)
    state["execution_grant"] = dict(grant, round_id=state["round_id"], session_id=state["session_id"])


def guard_worker(state):
    if enabled(state):
        require_live(_bound(state))


def guard_roster(state, agents):
    if enabled(state) and set(agents) & role_ids(state):
        _fail("执行、独审及宿主不能占用只读找岗工单。")


def _fingerprint(value):
    return hashlib.sha256(json.dumps(value, ensure_ascii=False, sort_keys=True,
                                     separators=(",", ":")).encode("utf-8")).hexdigest()


def candidate(flow):
    import full_jd
    s = flow.s
    flow.require("queue", "decide")
    if (not full_jd.delivering(s) or s.get("inflight") or s.get("pending_revision")
            or "safety_source" in (s.get("parallel") or {})):
        _fail("没有可独审并发送的排定岗位，或原轮尚有必须保留的暂停。", "audit_unavailable")
    job = flow.job()
    job_id = job["jobId"]
    if getattr(flow.args, "job_id", None) != job_id:
        _fail("独审须指向当前排定的确切岗位。", "audit_mismatch")
    if not Browser.can_route_job_id(job):
        _fail("无法核实当前排定岗位的原始编号。", "job_identity_unverified")
    row = s.get("cross_page", {}).get("candidates", {}).get(job_id) or {}
    review = s.get("jd_reviews", {}).get(job_id) or {}
    reader, wave = review.get("agent_id"), review.get("wave_id")
    jd = row.get("jd") or {}
    if (full_jd.pending_approval(s,job) or row.get("decision", {}).get("decision") != "APPROVE"
            or jd.get("jobId") != job_id or not jd.get("jd_text")
            or not reader or not wave or reader in role_ids(s)):
        _fail("未取得与该岗位及来源绑定的找岗工单审核，不能替审或进入发送。", "audit_unavailable")
    return job, row, _candidate_fingerprint(s, job_id, row, reader, wave)


def _candidate_fingerprint(state, job_id, row, reader, wave):
    return _fingerprint([state["round_id"],state["session_id"],state.get("review_epoch"),state.get("requirement_revision"),
                         state.get("profile_hash"),state.get("account_name"),state.get("bridge_session"),job_id,
                         reader,wave,row["jd"],row["decision"]])


def _audit_case(s, job_id, digest):
    current = (s.get("execution_audits") or {}).get(job_id) or {}
    return current if current.get("fingerprint") == digest else {}


def audit_step(flow):
    s, args = flow.s, flow.args
    job, row, digest = candidate(flow)
    job_id = job["jobId"]
    case = _audit_case(s, job_id, digest)
    if args.step == "audit-request":
        if not case:
            case = {"request":uuid4().hex, "fingerprint":digest}
            s.setdefault("execution_audits", {})[job_id] = case
            flow.cp.save(refresh_views=False)
        return {"jobId":job_id, "audit_id":case["request"], "state":case.get("verdict","pending"), "next":"audit-read"}
    if not case or args.audit_id != case.get("request"):
        _fail("独审编号不存在、已过期或与目前证据不符。", "audit_mismatch")
    if args.step == "audit-witness":
        reported = getattr(args, "audit_digest", None)
        native_sender = getattr(args, "audit_origin", None)
        audit_author = _bound(s)["auditor"]["agent_id"]
        if (not case.get("digest") or native_sender != audit_author or case.get("auditor_id") != audit_author
                or reported != case["digest"] or reported != _public_audit_digest(case)):
            _fail("只有当前独审者原生消息中的这份回执可以匹配本岗。", "audit_witness_mismatch")
        witness = {"origin":native_sender, "digest":reported,
                   "observed_by":_bound(s)["executor"]["agent_id"]}
        if case.get("witness") != witness:
            case["witness"] = witness
            flow.cp.save(refresh_views=False)
        return {"jobId":job_id, "audit_id":case["request"], "state":"witnessed", "authority_model":"workflow_only"}
    if args.step == "audit-read":
        # Do not prime the independent reviewer with the reader's verdict or tier.
        return {"jobId":job_id, "audit_id":case["request"], "job":job, "jd":row["jd"],
                "criteria":s["round_plan"].get("review_criteria",""),
                "tiers":s["cross_page"]["tiers"], "state":case.get("verdict","pending")}
    decision = read_json(Path(args.audit_file).expanduser().resolve())
    if (not isinstance(decision, dict) or set(decision) != {"jobId","audit_id","verdict","tier","reason"}
            or decision["jobId"] != job_id or decision["audit_id"] != case["request"]
            or decision["verdict"] not in ("APPROVE","HOLD","REJECT")
            or not isinstance(decision["reason"], str) or not decision["reason"].strip()
            or (decision["verdict"] == "APPROVE" and decision["tier"] not in s["cross_page"]["tiers"])
            or (decision["verdict"] != "APPROVE" and decision["tier"] is not None)):
        _fail("独审需提交同一岗位、工单编号、结论、适用档位和有依据的理由。", "audit_mismatch")
    if "verdict" in case and any(case.get(k) != decision[k] for k in ("verdict","tier","reason")):
        _fail("原独审回执不可覆盖；改动需正常重审。", "audit_mismatch")
    prior = dict(case)
    case.update(verdict=decision["verdict"], tier=decision["tier"], reason=decision["reason"],
                auditor_id=_bound(s)["auditor"]["agent_id"])
    result = {"jobId":job_id, "audit_id":case["request"], "state":case["verdict"], "next":"deliver-reviewed"}
    if operational(s):
        case["digest"] = _public_audit_digest(case)
        result.update(audit_digest=case["digest"], next="wait-native-audit-witness")
    if case != prior:
        flow.cp.save(refresh_views=False)
    return result


def _public_audit_digest(case):
    return _fingerprint([case.get(k) for k in ("request","fingerprint","auditor_id","verdict","tier","reason")])


def _witnessed(state, case):
    grant = _bound(state)
    return case.get("witness") == {"origin":grant["auditor"]["agent_id"],"digest":_public_audit_digest(case),
                                   "observed_by":grant["executor"]["agent_id"]}


def _audit_progress(state, case, expected_tier):
    """Classify the exact current audit once; both guidance and sender consume it."""
    if not case:
        return "request"
    if not case.get("verdict"):
        return "independent"
    if (case.get("auditor_id") != _bound(state)["auditor"]["agent_id"]
            or case["verdict"] not in {"APPROVE","HOLD","REJECT"}):
        return "conflict"
    if operational(state) and not _witnessed(state, case):
        return "witness"
    if case["verdict"] != "APPROVE" or case.get("tier") != expected_tier:
        return "close_without_contact"
    return "approved"


def is_recorded_noncontact(state, key, review, candidate):
    """Recognize an existing terminal independent noncontact. Never authorize a send."""
    job, jd = candidate.get("job") or {}, candidate.get("jd") or {}
    decision = candidate.get("decision") or {}
    case = (state.get("execution_audits") or {}).get(key) or {}
    verdict = case.get("verdict")
    if verdict == "APPROVE":
        # The native disposition also closes without contact for an independently
        # approved *different* tier. Accept only real configured tiers attached
        # to the same original reader decision and terminal candidate.
        tiers = (state.get("cross_page") or {}).get("tiers") or ()
        expected, observed = decision.get("tier"), case.get("tier")
        if (not isinstance(expected, str) or not isinstance(observed, str)
                or expected not in tiers or observed not in tiers or observed == expected
                or candidate.get("tier") != expected):
            return False
    elif verdict not in ("HOLD", "REJECT"):
        return False
    if (review.get("status") != "incomplete" or review.get("code") != "independent_audit_hold"
            or candidate.get("status") != "incomplete"
            or not review.get("reason") or review["reason"] != candidate.get("reason")
            or job.get("jobId") != key or jd.get("jobId") != key
            or jd.get("ready") is not True or not jd.get("identity_basis")
            or not jd.get("jd_text") or jd.get("jd_clipped") is not False or jd.get("has_more") is not False
            or jd.get("account_name") != state.get("account_name")
            or jd.get("source_tab_id") != candidate.get("source_tab_id")
            or jd.get("source_url") != candidate.get("source_url")
            or decision.get("jobId") != key or decision.get("decision") != "APPROVE"
            or not case.get("request") or not case.get("fingerprint")
            or not isinstance(case.get("reason"), str) or not case["reason"]
            or review["reason"] != "独审未确认同档可投：" + case["reason"]):
        return False
    try:
        # In old checkpoints the terminal commit replaced the reader-summary
        # fields. The canonical no-send record and witnessed signed audit are
        # still both present; neither alone can make an observation skippable.
        return (operational(state) and case.get("digest") == _public_audit_digest(case)
                and _audit_progress(state, case, decision.get("tier")) == "close_without_contact")
    except (ExecutionDenied, KeyError, TypeError):
        return False


def clearance(flow, *, contact=False):
    if not enabled(flow.s):
        return None
    s = flow.s
    _authenticate(_bound(s), flow.args, ("executor",))
    if contact:
        reject_rehearsal_browser(s)
    if flow.args.step not in {"deliver-reviewed", "delivery-preflight"} or (contact and flow.args.step != "deliver-reviewed"):
        _fail("只有已绑定执行子智能体的合规发送入口可以发起沟通。")
    job, row, digest = candidate(flow) if not contact else _sending_candidate(flow)
    receipt = _audit_case(s, job["jobId"], digest)
    progress = _audit_progress(s, receipt, row["decision"].get("tier"))
    if progress in {"request","independent","conflict"}:
        _fail("缺少与当前岗位和原 JD 审核绑定的独审回执。", "audit_required")
    if progress == "witness":
        _fail("独审已保存，但执行者还未核验独审原生消息的发送者和摘要。", "audit_witness_required")
    if progress == "close_without_contact":
        if contact:
            _fail("当前岗位未取得同档独立批准。", "audit_mismatch")
        return receipt
    return None


def delivery_preflight(flow):
    """Local checks only. This never calls the platform or implies final permission."""
    from subagent_coordinator import wave_incident
    import tiers
    s, args = flow.s, flow.args
    marker = wave_incident(s) or read_json(flow.root / "batch_delivery_stop.json") or {}
    code = marker.get("code") or (s.get("stop_reason") if s.get("phase") == "halted" else None)
    if code:
        _fail(marker.get("detail") or s.get("stop_detail") or "原平台暂停仍有效。", code)
    discrepancy = clearance(flow)
    if discrepancy:
        _fail("独审未确认同档符合条件。", "audit_mismatch")
    job_id = args.job_id
    if flow.ledger.delivery_blocks(s, (job_id,)):
        _fail("已有送达或待核记录，不重复发。", "already_recorded")
    if flow.round_wait():
        _fail("剩余名额已由待核回执占用。", "awaiting_receipts")
    from round_lifecycle import delivery_day_budget
    if (reserved := delivery_day_budget(flow)):
        _fail(reserved["detail"],reserved["code"])
    limit = flow.target_state()
    if limit in {"daily_limit","target_reached"}:
        _fail("本轮目标或平台当日限额已到。", limit)
    if not tiers.quota_allows(flow, s["cross_page"]["candidates"][job_id]["tier"]):
        _fail("当前分档配额不允许。", "quota_deferred")
    return {"jobId":job_id, "status":"local_checks_passed", "browser_checked":False,
            "delivery_attempted":False, "authority_model":"workflow_only", "rehearsal":rehearsal(s)}


def state_summary(state):
    if not enabled(state):
        return {}
    extra = {"execution_owner":owner(state)}
    if operational(state):
        extra.update(execution_authority_model="workflow_only", execution_rehearsal=rehearsal(state))
    grant = None
    try:
        grant = _bound(state)
        require_live(grant)
    except ExecutionDenied as exc:
        # This is a read-only report, not an executable recommendation to poll
        # status again or a way to use expired credentials for a new action.
        if grant and _clean(grant.get("expires_at")) and exc.code in {"execution_role_expired","execution_role_revoked"}:
            extra["execution_expires_at"] = grant["expires_at"]
        return dict(extra, execution_authorization=exc.code, next=None,
                    execution_authorization_hold={"same_round_renewal_supported":False,
                        "round_stop_reason":state.get("stop_reason") or None,
                        "browser_checked":False})
    return dict(extra, execution_authorization="active", execution_expires_at=grant["expires_at"])


def present_next(flow, result):
    if not enabled(flow.s) or not (result.get("next") or "").startswith("deliver-reviewed --job-id "):
        return result
    from types import SimpleNamespace
    key = result["next"].removeprefix("deliver-reviewed --job-id ")
    args = SimpleNamespace(job_id=key)
    try:
        _, row, digest = candidate(SimpleNamespace(s=flow.s,args=args,require=flow.require,job=flow.job))
        case = _audit_case(flow.s, key, digest)
        stage = _audit_progress(flow.s, case, row["decision"].get("tier"))
    except ExecutionDenied as exc:
        return dict(result, next=None, audit_blocked=exc.code)
    except ValueError:
        return dict(result, next=None, audit_blocked="audit_unavailable")
    if stage == "request":
        result["next"] = f"audit-request --job-id {key}"
    elif stage == "independent":
        result["next"] = "wait-independent-audit"
        result["audit"] = {"jobId":key,"audit_id":case["request"]}
    elif stage == "conflict":
        result.update(next=None, audit_blocked="audit_identity_conflict")
    elif stage == "witness":
        result.update(next="wait-native-audit-witness", audit={"jobId":key,"audit_id":case["request"]})
    elif stage == "close_without_contact":
        result["audit"] = {"jobId":key,"audit_id":case["request"],"disposition":"close_without_contact"}
        if rehearsal(flow.s):
            result["next"] = f"delivery-preflight --job-id {key}"
    elif rehearsal(flow.s):
        result["next"] = f"delivery-preflight --job-id {key}"
    return result


def executor_next(flow):
    """Describe a saved checkpoint to its authorized executor, never run the next step."""
    import parallel_coordinator as parallel
    from storage import lock_info, recheckable_profile_stop
    from round_lifecycle import PLATFORM, delivery_day_budget
    from subagent_coordinator import wave_incident
    from workflow import RECHECKABLE_PAGE_STOPS

    s = flow.s
    phase, stop = s.get("phase"), s.get("stop_reason")
    result = {"round_id":s["round_id"], "phase":phase, "next":None, "browser_checked":False,
              "delivery_attempted":False}

    def route(mode, reason, *, step=None, **details):
        return dict(result, mode=mode, reason=reason, next=step, **details)

    if lock_info(flow.root)["active"]:
        return route("wait_lock", "original_writer_active")
    wave = s.get("subagent_wave") or {}
    intent = s.get("inflight") or {}
    batch_mark = read_json(flow.root / "batch_delivery_stop.json") or {}
    local_recheck = recheckable_profile_stop(batch_mark.get("code"), batch_mark.get("detail"))
    mark = (None if local_recheck else batch_mark) or s.get("serial_safety_incident") or wave_incident(s)
    safety = (s.get("parallel") or {}).get("safety_source") is not None
    hard_stop = stop in PLATFORM and not recheckable_profile_stop(stop,s.get("stop_detail"))
    if (mark or {}).get("code") == "lane_cancelled" and not hard_stop and not safety and wave.get("draining") != "platform_stop":
        return route("wait_scope", "original_wave_stopped")
    if mark or safety or wave.get("draining") == "platform_stop" or hard_stop:
        incident = mark or (s.get("parallel") or {}).get("safety_error") or {}
        return route("wait_platform", incident.get("code") or stop or "platform_state_changed")
    if s.get("date") != now().date().isoformat():
        return route("wait_scope", "day_changed")
    if intent:
        return route("receipt_only", "original_send_inflight", step="reconcile",
                     operation={k:intent.get(k) for k in ("jobId","operation_id")})
    if phase == "halted" and stop in {"consecutive_unknown","message_receipt_recheck"}:
        return route("receipt_only", stop, pending=flow.round_wait())
    if s.get("pending_revision") or s.get("ended_explicitly") or phase == "finished":
        return route("wait_scope", "pending_revision" if s.get("pending_revision") else "round_finished")
    if phase == "halted":
        if stop == "target_reached" and s.get("target_met"):
            return route("finish_round", stop, step=flow.next_step())
        if stop in RECHECKABLE_PAGE_STOPS | {"receipt_streak_resolved"} or recheckable_profile_stop(stop,s.get("stop_detail")):
            return route("recheck", stop, step="resume")
        return route("wait_scope", stop or "unverified_stop")

    if (reserved := delivery_day_budget(flow)):
        return route("receipt_only", reserved["code"])
    pending = flow.round_wait()
    if pending:
        # A single uncertain send may reserve the final contact slot. The
        # existing coordinator may still collect an already-active reader wave.
        # Never suggest this for a hard stop or the consecutive-unknown branch.
        noncontact = ({"noncontact_next":"subagent-pump","wave_id":wave["id"]}
                      if wave.get("id") and not wave.get("draining")
                      and flow.next_step() == "subagent-pump" else {})
        return route("receipt_only", "remaining_slots_held", pending=pending, **noncontact)
    if local_recheck:
        return route("recheck", "local_source_recheck_required", step="resume")
    native = present_next(flow, {"next":flow.next_step()})
    step = native["next"]
    if step == "init" and phase == "opening":
        step = "resume"  # This shortcut must stay in the existing round.
    if not step or step in {"status","init"}:
        return route("wait_scope", native.get("audit_blocked") or "no_current_round_action")
    extra = {k:native[k] for k in ("audit",) if k in native}
    # When other readers are healthy, next is still pump. The original
    # read-only capacity check can run independently for a truly retired slot.
    retired = parallel._rotation_parents(s, flow=flow) if s.get("parallel") and not rehearsal(s) else {}
    if retired:
        extra["optional_page_recheck"] = {"step":"recheck-source-slots", "tab_ids":sorted(retired)}
    if wave.get("id"):
        extra["wave_id"] = wave["id"]
    return route("continue_round", "saved_checkpoint", step=step, **extra)


def _sending_candidate(flow):
    # Reuse the same fingerprint while the normal sender holds its durable intent.
    state = flow.s
    if state.get("phase") != "sending" or not state.get("inflight") or state["inflight"]["jobId"] != flow.args.job_id:
        _fail("发送点击前的持久化意图不存在或与原岗位不符。", "audit_mismatch")
    # candidate() takes a state view; never clear the actual on-disk/in-memory intent.
    from types import SimpleNamespace
    projection = SimpleNamespace(s=dict(state, phase="decide", inflight=None), args=flow.args,
                                 require=lambda *unused: None, job=flow.job)
    return candidate(projection)


def before_mutation(flow):
    """Recheck the capability immediately before each mutating Kimi evaluation."""
    check_stop_requested()
    try:
        clearance(flow, contact=True)
    except ExecutionDenied as exc:
        stopped = StopRequested(str(exc))
        stopped.code = exc.code
        raise stopped from exc
    marker = read_json(flow.root / "batch_delivery_stop.json") or {}
    from subagent_coordinator import wave_incident
    flag = wave_incident(flow.s) or marker
    if flag.get("code"):
        raise BrowserError(flag["code"], flag.get("detail") or "平台限制待核验。")
    fixed = flow.s.get("cross_page", {}).get("static_quota")
    if fixed:
        import tiers
        # The durable intent just reserved this attempt. Exclude only that
        # intent while rechecking against all committed and unknown contacts.
        own = flow.s["inflight"]["jobId"]
        counts = tiers.static_quota_snapshot(flow, fixed, exclude_inflight=True)
        decision = flow.s.get("decision") or {}
        if own != flow.args.job_id or not tiers.quota_allows(flow, decision.get("tier"), counts):
            stopped = StopRequested("发送前固定配额已不可用；继续核账，不点发送。")
            stopped.code = "quota_deferred"
            raise stopped


def revoke(flow):
    s = flow.s
    grant = _bound(s)
    if not grant.get("revoked_at"):
        grant["revoked_at"] = now().isoformat()
        flow.cp.save(refresh_views=False)
    return {"round_id":s["round_id"], "phase":s["phase"], "authorization":"revoked", "next":"status"}
