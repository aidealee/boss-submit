"""Job-scoped user instructions and a fresh review on the recorded source."""
from copy import deepcopy
from pathlib import Path

from browser import Browser, BrowserError, display_name_key
from policy import normalize_profile
from storage import read_json


# Only decision inputs can vary for a job. Browser identity, source filters,
# dispatch, contact limits and evidence checks belong to the original round.
PREFERENCES = set("location_mode target_city location_allow min_salary_k prefer avoid core_prefer generic_prefer "
                  "black_title black_industry t_exclude c_exclude part_time_policy prefer_no_big_company "
                  "prefer_no_headhunter anon_company_forbidden insurance_forbidden training_org_rule internship_pay_filter".split())


def effective_profile(profile, instructions):
    patch = (instructions or {}).get("profile") or {}
    if not patch:
        return profile
    from round_revision import _merge
    if "internship_pay_filter" in patch:
        from round_plan import internship_pay_filter
        internship_pay_filter(patch["internship_pay_filter"])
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


def _witness(state, source):
    """A current owned list witnesses the session; it did not necessarily discover the old job."""
    lanes = state.get("parallel", {}).get("lanes")
    choices = []
    task = state.get("round_id") or state.get("session_id")
    retained = state.get("retained_tab_ids", ())
    for binding in state.get("source_tabs", {}).values():
        keyword = binding.get("keyword") or ""
        if (binding.get("session") != state.get("bridge_session") or binding.get("borrowed") or binding.get("released")
                or not task or binding.get("created_in_round") != task or binding.get("tab_id") in retained
                or type(binding.get("tab_id")) is not int):
            continue
        if lanes is None and binding.get("tab_id") != state.get("tab_id"):
            continue
        if lanes is not None and (lanes.get(keyword, {}).get("target") or {}).get("tab_id") != binding["tab_id"]:
            continue
        from round_plan import source_query
        if state.get("cross_page", {}).get("recommendation_only") and source_query(keyword, state["round_plan"]):
            continue
        choices.append(binding)
    return min(choices, key=lambda item: ((item.get("keyword") or "") != source["keyword"],
                                          item["tab_id"] != state.get("tab_id")), default=None)


def serial_source(state, job):
    source = state.get("source_tabs", {}).get(str(job.get("source_tab_id"))) or {}
    return dict(job=job, keyword=source.get("keyword"), source_url=job["source_url"], source_tab_id=job["source_tab_id"],
                bridge_session=state.get("bridge_session"), account_name=state.get("account_name"))


def _prepare_witness(flow, origin):
    """Replace a borrowed reader with an owned list, preserving the user's tab and normal page budget."""
    import parallel_coordinator as pages
    import parallel_lanes
    import source_lifecycle
    s = flow.s
    pool = s.get("parallel", {})
    sources = pages._sources(s) if s.get("cross_page") else [(s.get("page") or {}).get("current_keyword") or ""]
    if not sources:
        raise BrowserError("stale_job", "当前要求没有可用的列表来源。")
    active = s.get("target_page") or {}
    kw = (active.get("keyword") or "") if active and (active.get("keyword") or "") in sources else (
        origin["keyword"] if origin["keyword"] in sources else sources[0])
    lane = s.setdefault("archive_witness_preparation", {"keyword": kw})
    kw = lane["keyword"]
    if kw not in sources:
        raise BrowserError("stale_job", "待核实的任务页与最新来源要求不一致。")
    previous = (pool.get("lanes", {}).get(kw, {}).get("target") if pool else active) or {}
    # A borrowed page is no longer an active worker during the replacement. It stays open for its owner.
    retiring_borrowed = previous.get("tab_id") if previous.get("borrowed") or (
        previous.get("tab_id") == s.get("borrowed_tab")) else None
    if retiring_borrowed in s.get("retained_tab_ids", ()):
        retiring_borrowed = None
    target = parallel_lanes.prepare_lane(lane, profile=flow.profile, plan=s.get("round_plan", {}),
        filters=flow.page_filters(kw), account=s["account_name"], session=s["bridge_session"],
        round_id=s.get("round_id") or s["session_id"], daemon_url=flow.args.daemon_url,
        checkpoint=lambda _: flow.cp.save(refresh_views=False),
        before_open=lambda visible, owned_ids: source_lifecycle.before_open(flow, exclude_tab=retiring_borrowed,
            visible_ids=visible, owned_ids=owned_ids, allow_suspend=True, opening=lane.get("opening")))
    if pool:
        reader = pool["lanes"].get(kw)
        if reader is None:
            s["page"]["pages_processed"] += 1
            reader = pool["lanes"][kw] = dict(keyword=kw, status="active", number=s["page"]["pages_processed"])
        reader["target"] = target
        if previous and previous["url"] == target["url"]:
            pages._binding(flow, reader, previous)
        else:
            pages._binding(flow, reader, None)
        pages._select(flow, reader)
    else:
        # Keep the exact old tab registered for other candidates. Their observations remain distinct.
        s["tab_id"], s["borrowed_tab"], s["target_page"] = target["tab_id"], None, dict(target)
        s.setdefault("source_tabs", {})[str(target["tab_id"])] = dict(target)
        flow.driver = None
    s.pop("archive_witness_preparation", None)
    flow.cp.save(refresh_views=False)
    return target


def _relocate(state, archived, witness):
    from round_plan import source_query
    source = archived["source"]
    job = deepcopy(source["job"])
    url = Browser.saved_detail_url(job)
    if not url:
        raise ValueError("原名片没有可核实的岗位详情链接，请从原列表再次观察相同岗位 ID。")
    binding = archived["binding"]
    origin = dict(jobId=job["jobId"], title=job["title"], company=job["company"], revision=archived["revision"],
                  tab_id=binding["tab_id"], url=binding["url"], keyword=source["keyword"],
                  session=source["bridge_session"], account_name=source["account_name"],
                  page_type=source["page_type"], applied_filters=deepcopy(binding.get("applied_filters", [])))
    # A second criteria revision may archive a recheck. Keep the actual discovery evidence.
    if job.get("archived_origin"):
        origin = deepcopy(job["archived_origin"])
    job.update(source_tab_id=witness["tab_id"], source_url=witness["url"], archived_origin=origin,
               recheck_detail_url=url)
    keyword = witness.get("keyword") or ""
    return dict(job=job, source_tab_id=witness["tab_id"], source_url=witness["url"], bridge_session=witness["session"],
                account_name=source["account_name"], borrowed_tab=None, keyword=keyword,
                page_type="search" if source_query(keyword, state.get("round_plan", {})) else "recommend")


def next_archived(state):
    pending = state.get("pending_archive_rechecks", {})
    if (not pending or state.get("phase") in {"opening", "confirm", "halted", "finished", "sending", "judgment", "decide"}
            or state.get("inflight") or state.get("pending_revision") or state.get("subagent_wave")
            or state.get("cross_page", {}).get("retry") or state.get("pending_page")):
        return None
    for key, item in pending.items():
        if _witness(state, item["source"]) or not item.get("issue"):
            return key
    return None


def begin(flow, pending_id=None):
    from workflow import SOURCE_PROGRESS, digest
    import full_jd
    import tiers
    s, args = flow.s, flow.args
    key = pending_id or args.job_id
    deferred = s.get("pending_archive_rechecks", {})
    if not key or not s.get("account_name"):
        raise ValueError("请指定已核实账号的本轮岗位 ID。")
    if flow.ledger.seen(key) or flow.ledger.reviewable_contacts(key):
        if key in deferred:
            del deferred[key]
            flow.save()
        return {"jobId": key, "status": "already_recorded", "next": flow.next_step(),
                "detail": "保留已联系岗位的原操作；送达不明时核账。"}
    previous = current(s, key)
    change = deferred[key]["change"] if pending_id else (read_json(Path(args.revision_file)) if args.revision_file else {})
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
        if retry["job"]["jobId"] != key:
            from round_revision import archived_reviews
            archived = archived_reviews(flow, key).get(key)
            if archived and Browser.saved_detail_url(archived["source"]["job"]):
                s.setdefault("pending_archive_rechecks", {})[key] = {
                    "change": dict(round_id=s.get("round_id") or s["session_id"], jobId=key, reason=reason, profile=patch),
                    "source": {"keyword": archived["source"]["keyword"]}}
                flow.save()
                return {"jobId": key, "status": "review_queued", "next": flow.next_step()}
        raise ValueError("请先处理正在核查的单岗工单，再变更审核条件。")
    review = s.get("jd_reviews", {}).get(key, {})
    candidate = plan.get("candidates", {}).get(key, {})
    card = s.get("card_exclusions", {}).get(key, {})
    pending = s.get("parallel", {}).get("pending_reviews", {}).get(key, {})
    source = (plan.get("unread", {}).get(key) or candidate or pending.get("review_source") or review.get("review_source")
              or card.get("review_source") or next(iter(plan.get("conflicts", {}).get(key, [])), None))
    queue_entry = next((i for i, job in enumerate(s.get("queue", []), 1) if job["jobId"] == key), None)
    if not source and queue_entry:
        job = s["queue"][queue_entry - 1]
        binding = s.get("source_tabs", {}).get(str(job.get("source_tab_id")))
        if (binding and binding["url"] == job.get("source_url") and binding["session"] == s.get("bridge_session")
                and binding["tab_id"] == s.get("tab_id")):
            source = tiers.review_source(s, job)
    if source and (source.get("job") or {}).get("jobId") != key:
        raise ValueError("保存的来源岗位与指定 ID 冲突，须核实原岗后再重审。")
    relocating = False
    if key not in plan.get("conflicts", {}) and key not in s.get("held_identity_sources", {}):
        from round_revision import archived_reviews, verified_origin
        # A live checkpoint can still name a retired list or an ID no longer mounted in its feed.
        # For an explicit recheck, use the recorded job link under the same identity gates as historical rows.
        archived = verified_origin(s, key, source) if source and Browser.saved_detail_url(source["job"]) else None
        if not archived and (not source or not s.get("source_tabs", {}).get(str(source.get("source_tab_id")))
                or Browser.saved_detail_url(source["job"])):
            archived = archived_reviews(flow, key).get(key)
            if archived and source:
                original = archived["source"]["job"]
                if (source.get("bridge_session") != s.get("bridge_session") or source.get("account_name") != s.get("account_name")
                        or any(display_name_key(source["job"].get(field)) != display_name_key(original.get(field))
                               for field in ("title", "company"))):
                    raise ValueError("当前记录与归档的账号或岗位身份冲突，须核实原岗后再重审。")
        if archived and source and queue_entry and not Browser.saved_detail_url(archived["source"]["job"]):
            archived = None
        if archived:
            if not Browser.saved_detail_url(archived["source"]["job"]):
                raise ValueError("已找到审核归档，但原名片缺少可核实的岗位详情链接。")
            witness = None if s.get("pending_page") else _witness(s, archived["source"])
            if not witness:
                pending = s.setdefault("pending_archive_rechecks", {})
                pending[key] = {
                    "change": dict(round_id=s.get("round_id") or s["session_id"], jobId=key, reason=reason, profile=patch),
                    "source": {"keyword": archived["source"]["keyword"]}}
                flow.save()
                if next_archived(s) != key:
                    return {"jobId": key, "status": "awaiting_verified_source", "next": flow.next_step(),
                            "detail": "已登记单岗复核。完成本轮来源核验后接回。"}
                try:
                    witness = _prepare_witness(flow, archived["source"])
                except BrowserError as exc:
                    from parallel_coordinator import LOCAL_STOPS
                    if exc.code not in LOCAL_STOPS:
                        raise
                    pending[key]["issue"] = dict(code=exc.code, reason=exc.detail)
                    flow.save()
                    return {"jobId": key, "status": "awaiting_verified_source", "next": flow.next_step(),
                            **pending[key]["issue"]}
            source = _relocate(s, archived, witness)
            relocating = True
    if not plan and not queue_entry and not relocating:
        from round_revision import verified_origin
        if not verified_origin(s, key, source):
            raise ValueError("找不到该岗位可核实的原来源或本页审核队列。")
        relocating = True
    if not source and (plan or not queue_entry):
        raise ValueError("找不到该岗位可核实的原来源或本页审核队列。")
    if key in s.get("held_identity_sources", {}):
        raise ValueError("需先核实各原来源的身份冲突。")
    if s.get("phase") in {"judgment", "decide"} and not full_jd.delivering(s) and flow.job()["jobId"] != key:
        raise ValueError("请先保存当前岗位的审核，再切到指定岗位。")
    instruction = {**spec, "request": request}
    deferred.pop(key, None)
    s.setdefault("job_requirements", {})[key] = instruction
    flow.log("job_requirement", jobId=key, previous=previous.get("request"), **instruction)
    if not plan:
        if relocating:
            if queue_entry:
                s["queue"][queue_entry - 1] = source["job"]
            else:
                s["queue"].append(source["job"])
                queue_entry = len(s["queue"])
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
