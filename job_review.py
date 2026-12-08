"""Job-scoped user instructions and a fresh review on the recorded source."""
from copy import deepcopy
from pathlib import Path

from policy import normalize_profile
from storage import read_json


# Only decision inputs can vary for a job. Browser identity, source filters,
# dispatch, contact limits and evidence checks belong to the original round.
PREFERENCES = set("location_mode target_city location_allow min_salary_k prefer avoid core_prefer generic_prefer "
                  "black_title black_industry t_exclude c_exclude part_time_policy prefer_no_big_company "
                  "prefer_no_headhunter anon_company_forbidden insurance_forbidden training_org_rule".split())


def effective_profile(profile, instructions):
    patch = (instructions or {}).get("profile") or {}
    if not patch:
        return profile
    from round_revision import _merge
    return normalize_profile(_merge(profile, patch))


def current(state, key):
    return state.get("job_requirements", {}).get(key, {})


def queue_retry(state, source):
    """Restore only the named full-JD read; shared discovery cursors stay intact."""
    retry = {k: deepcopy(source[k]) for k in ("job", "page_type", "keyword", "source_url", "source_tab_id",
                                              "bridge_session", "borrowed_tab", "account_name")}
    state["cross_page"]["retry"] = retry
    state.update(phase="queue", jd_batch_stage="review", queue=[retry["job"]], jd_batch_reviews={},
                 jd_delivery_order=[], processed=[], next_index=1, current_index=0, decision=None, current_jd=None)
    return retry


def displaced_retry(state, phase=None):
    """2.4.0 could lose the single-job queue when a mixed native wave was withdrawn."""
    return (state.get("round_plan", {}).get("subagent_count") and state.get("parallel")
            and state.get("cross_page", {}).get("retry") and not state.get("subagent_wave")
            and not state.get("inflight") and not state.get("pending_revision")
            and (phase or state.get("phase")) in {"parallel_discovery", "parallel_wait"})


def retry_resolved(state):
    plan = state["cross_page"]
    source = plan.get("retry")
    if not source:
        return False
    key = source["job"]["jobId"]
    row = state.get("jd_reviews", {}).get(key, {})
    origin = row.get("review_source") or {}
    requirement = current(state, key)
    original_tab = source["source_tab_id"]
    result_tab = origin.get("source_tab_id")
    binding = state.get("source_tabs", {}).get(str(result_tab), {})
    same_tab = result_tab == original_tab or (
        original_tab in binding.get("previous_tab_ids", ())
        and source["job"].get("source_tab_id") == original_tab
        and origin.get("job", {}).get("source_tab_id") == binding.get("tab_id") == result_tab
        and binding.get("keyword") == source["keyword"] and binding.get("url") == source["source_url"]
        and binding.get("session") == source["bridge_session"] == state.get("bridge_session")
        and source["account_name"] == state.get("account_name"))
    return (row.get("jobId") == key and origin.get("job", {}).get("jobId") == key
            and row.get("status") in {"approved", "rejected", "duplicate"} and row.get("duties_evidence")
            and (not requirement or requirement.get("completed"))
            and key not in plan["unread"] and key not in plan["conflicts"]
            and same_tab and all(origin.get(k) == source[k] for k in ("keyword", "source_url", "bridge_session", "account_name")))


def defer_retry(flow, code, reason):
    """Quarantine one unresolved review without invalidating its discovery lane or contact history."""
    state, plan = flow.s, flow.s["cross_page"]
    source = plan.pop("retry")
    job = source["job"]
    key = job["jobId"]
    plan["unread"][key] = dict(source, reason=str(reason), retry_deferred=code)
    candidate = plan["candidates"].get(key)
    if candidate and candidate["status"] in {"ready", "incomplete"}:
        candidate.update(status="incomplete", reason=str(reason))
    review = state.setdefault("jd_reviews", {}).setdefault(key, {})
    review.update(jobId=key, title=job.get("title"), company=job.get("company"),
                  source_tab_id=source["source_tab_id"], source_url=source["source_url"],
                  status="incomplete", code=code, reason=str(reason), review_source=source)
    flow.log("job_recheck_deferred", jobId=key, code=code, reason=str(reason))


def recover_parallel(flow):
    """Repair a displaced retry under the run lock, after the normal resume gates."""
    import parallel_coordinator
    s = flow.s
    scope = s["cross_page"]
    source = scope["retry"]
    key = source["job"]["jobId"]
    if retry_resolved(s) or flow.ledger.seen(key) or flow.ledger.reviewable_contacts(key):
        scope.pop("retry")
    elif (source["keyword"] in s["parallel"]["lanes"] and source.get("account_name") == s.get("account_name")
          and source.get("bridge_session") == s.get("bridge_session") and key not in scope["conflicts"]):
        queue_retry(s, source)
        return
    else:
        defer_retry(flow, "job_identity_unverified", "原复核来源、账号或岗位身份待重新核实。")
    parallel_coordinator._schedule(flow)


def begin(flow):
    from workflow import SOURCE_PROGRESS, digest
    import full_jd
    import tiers
    s, args = flow.s, flow.args
    key = args.job_id
    if not key or not s.get("account_name"):
        raise ValueError("请指定已核实账号的本轮岗位 ID。")
    if flow.ledger.seen(key) or flow.ledger.reviewable_contacts(key):
        return {"jobId": key, "status": "already_recorded", "next": flow.next_step(),
                "detail": "保留已联系岗位的原操作；送达不明时核账。"}
    previous = current(s, key)
    change = read_json(Path(args.revision_file)) if args.revision_file else {}
    if not isinstance(change, dict) or set(change) - {"round_id", "jobId", "reason", "profile"}:
        raise ValueError("单岗修订只接受 round_id、jobId、reason 和可选 profile。")
    if args.revision_file and (change.get("round_id") != (s.get("round_id") or s["session_id"])
                              or change.get("jobId") != key):
        raise ValueError("单岗修订文件须与当前轮次及指定岗位一致。")
    reason = change.get("reason") or args.reason
    patch = change.get("profile", {})
    if not isinstance(reason, str) or not reason.strip() or not isinstance(patch, dict) or set(patch) - PREFERENCES:
        raise ValueError("请提供具体补充信息或单岗例外；profile 只允许修改岗位筛选条件。")
    from round_revision import _merge
    spec = {"reason": reason.strip(), "profile": _merge(previous.get("profile", {}), patch)}
    effective_profile(flow.profile, spec)
    request = digest([s.get("requirement_revision", 0), spec])
    if (previous.get("request") == request and previous.get("completed")
            and key not in s.get("cross_page", {}).get("conflicts", {})
            and s.get("jd_reviews", {}).get(key, {}).get("status") in {"approved", "rejected"}):
        return {"jobId": key, "status": "already_reviewed", "next": flow.next_step()}
    plan = s.get("cross_page", {})
    retry = plan.get("retry")
    if retry:
        if retry["job"]["jobId"] == key and previous.get("request") == request:
            return {"jobId": key, "status": "review_pending", "next": flow.next_step()}
        raise ValueError("请先处理正在核查的单岗工单，再变更审核条件。")
    review = s.get("jd_reviews", {}).get(key, {})
    candidate = plan.get("candidates", {}).get(key, {})
    card = s.get("card_exclusions", {}).get(key, {})
    pending = s.get("parallel", {}).get("pending_reviews", {}).get(key, {})
    source = (plan.get("unread", {}).get(key) or candidate or pending.get("review_source") or review.get("review_source")
              or card.get("review_source") or next(iter(plan.get("conflicts", {}).get(key, [])), None))
    queue_entry = next((i for i, job in enumerate(s.get("queue", []), 1) if job["jobId"] == key), None)
    if plan and not source and queue_entry:
        job = s["queue"][queue_entry - 1]
        binding = s.get("source_tabs", {}).get(str(job.get("source_tab_id")))
        if (binding and binding["url"] == job.get("source_url") and binding["session"] == s.get("bridge_session")
                and binding["tab_id"] == s.get("tab_id")):
            source = tiers.review_source(s, job)
    if source and (source.get("job") or {}).get("jobId") != key:
        raise ValueError("保存的来源岗位与指定 ID 冲突，须核实原岗后再重审。")
    if not source and (plan or not queue_entry):
        raise ValueError("找不到该岗位可核实的原来源或本页审核队列。")
    if key in s.get("held_identity_sources", {}):
        raise ValueError("需先核实各原来源的身份冲突。")
    if s.get("phase") in {"judgment", "decide"} and not full_jd.delivering(s) and flow.job()["jobId"] != key:
        raise ValueError("请先保存当前岗位的审核，再切到指定岗位。")
    instruction = {**spec, "request": request}
    s.setdefault("job_requirements", {})[key] = instruction
    flow.log("job_requirement", jobId=key, previous=previous.get("request"), **instruction)
    if not plan:
        s.get("card_exclusions", {}).pop(key, None)
        s["jd_batch_reviews"].pop(key, None)
        s["processed"] = [i for i in s["processed"] if i != queue_entry]
        s.update(phase="queue", jd_batch_stage="review", next_index=queue_entry, current_index=0,
                 current_jd=None, decision=None)
    else:
        if not s.get("parallel"):
            fields = (*SOURCE_PROGRESS, "phase", "page", "target_page", "tab_id", "borrowed_tab", "work_id")
            s.setdefault("job_review_return", deepcopy({k: s[k] for k in fields if k in s}))
        if key in plan["conflicts"]:
            reason = tiers.recheck_conflict(flow, key)
            if reason:
                restore_cursor(flow)
                flow.save()
                return {"jobId": key, "status": "incomplete", "detail": reason, "next": flow.next_step()}
            source = plan["unread"][key]
        source = queue_retry(s, source)
        plan["unread"][key] = source | {"reason": "新要求待完整 JD 复审。"}
        if candidate:
            candidate.update(status="incomplete", reason="新要求待完整 JD 复审。")
        s.get("parallel", {}).get("pending_reviews", {}).pop(key, None)
        s.setdefault("jd_reviews", {})[key] = {"jobId": key, "status": "incomplete", "reason": spec["reason"],
                                               "review_source": source}
    flow.save()
    return {"jobId": key, "status": "review_pending", "next": flow.next_step()}


def restore_cursor(flow):
    saved = flow.s.pop("job_review_return", None)
    if saved:
        flow.s.update(saved)
        flow.driver = None
    return saved
