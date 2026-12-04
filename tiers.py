"""A round-scoped catalog of reviewed jobs and receipt-gated delivery tiers."""
from copy import deepcopy

from browser import BrowserError, display_name_key
from ledger import is_confirmed_delivery


def new(tier_order, keywords):
    def labels(items, name):
        if not isinstance(items, list) or any(not isinstance(x, str) or not x.strip() for x in items):
            raise ValueError(f"{name} 须为非空文字组成的数组。")
        items = [x.strip() for x in items]
        if len(set(items)) != len(items):
            raise ValueError(f"{name} 含重复项。")
        return items

    order = labels(tier_order, "tiers")
    if not order:
        raise ValueError("本轮必须给出有序的档位。")
    searches = labels(keywords, "keywords")
    return {"tiers": order, "keywords": searches, "finished_pages": [], "candidates": {},
            "unread": {}, "conflicts": {}, "current_tier": None, "blockers": []}


def enabled(state):
    return isinstance(state.get("cross_page"), dict)


def next_keyword(state):
    plan = state["cross_page"]
    return next((kw for kw in plan["keywords"] if kw not in plan["finished_pages"]), None)


def validate_decision(state, decision):
    if enabled(state) and decision.get("decision") == "APPROVE":
        if decision.get("tier") not in state["cross_page"]["tiers"]:
            raise ValueError("跨页投递的批准项须填写本轮已声明的 tier。")


def operation_id(state, job_id):
    return f"{state['session_id']}/cross-page/{job_id}"


def review_source(state, job):
    retry = state["cross_page"].get("retry")
    if retry:
        return retry
    return {"job": deepcopy(job), "page_type": state["page"]["page_type"],
            "keyword": state["page"]["current_keyword"], "source_url": job.get("source_url"),
            "source_tab_id": job.get("source_tab_id"), "bridge_session": state["bridge_session"],
            "borrowed_tab": state.get("borrowed_tab"), "account_name": state.get("account_name")}


def conflicting_card(state, prior, card):
    """A duplicate ID with conflicting names cannot inherit the earlier approval."""
    key = card["jobId"]
    plan = state["cross_page"]
    if not prior or not prior.get("review_source"):
        return False
    origin = prior["review_source"]
    mismatches = [name for name in ("title", "company") if origin["job"].get(name) and card.get(name)
                  and display_name_key(origin["job"][name]) != display_name_key(card[name])]
    if mismatches:
        sources = plan["conflicts"].setdefault(key, [origin])
        observation = review_source(state, card)
        if not any((item["source_tab_id"], item["source_url"]) ==
                   (observation["source_tab_id"], observation["source_url"]) for item in sources):
            sources.append(observation)
    return key in plan["conflicts"]


def stage(flow, job, jd, decision, status):
    plan = flow.s["cross_page"]
    key = job["jobId"]
    plan["unread"].pop(key, None)
    if decision["decision"] != "APPROVE":
        plan["candidates"].pop(key, None)
        return
    candidate = {**review_source(flow.s, job), "jd": deepcopy(jd), "decision": deepcopy(decision),
                 "status": "ready", "reason": "", "tier": decision["tier"], "priority": decision["priority"]}
    if status == "duplicate":
        candidate.update(status="unconfirmed", reason="已有历史沟通或终止记录，需核对该岗位送达回执。")
    plan["candidates"][key] = candidate

def skip(flow, job, status, detail):
    state, key = flow.s, job["jobId"]
    plan = state["cross_page"]
    if state["jd_batch_stage"] == "delivery":
        candidate = plan["candidates"][key]
        candidate.update(status="incomplete" if status == "incomplete" else "unconfirmed", reason=str(detail))
    elif status == "incomplete":
        plan["unread"][key] = {**review_source(state, job), "reason": str(detail)}
        if key in plan["candidates"]:
            plan["candidates"][key].update(status="incomplete", reason=str(detail))


def note_outcome(flow, row):
    state = flow.s
    if not enabled(state) or state.get("jd_batch_stage") != "delivery":
        return
    candidate = state["cross_page"]["candidates"][row["jobId"]]
    candidate.update(status="confirmed" if is_confirmed_delivery(row) else "unconfirmed",
                     reason=row.get("detail") or row["status"], operation_id=row["operation_id"])


def _hold(state, blockers):
    state["cross_page"]["blockers"] = blockers
    state.update(phase="tier_hold", next_index=0, current_index=0, decision=None, current_jd=None)


def end_window(flow):
    """Finish a reviewed batch without releasing contacts while any source is open."""
    state = flow.s
    plan = state["cross_page"]
    if plan.pop("retry", None) is not None:
        advance(flow)
        return
    state.update(next_index=0, current_index=0, jd_batch_stage="done", jd_delivery_order=[])
    if not state["batch"]["exhausted"]:
        state["phase"] = "batch"
        return
    keyword = state["page"]["current_keyword"]
    if not state["batch"].get("exhaust_verified"):
        state["jd_batch_stage"] = "coverage_hold"
        reason = state["batch"].get("exhaust_reason") or "未取得明确的列表结束或空结果证据"
        _hold(state, [{"kind": "page", "keyword": keyword, "reason": reason}])
        return
    flow.end_page()
    if keyword not in plan["finished_pages"]:
        plan["finished_pages"].append(keyword)
    if next_keyword(state) is not None:
        state["phase"] = "tier_next_page"
        return
    advance(flow)


def advance(flow):
    """Offer only the highest uncleared tier; every lower tier stays unselected."""
    state = flow.s
    plan = state["cross_page"]
    if state.get("inflight") or state.get("phase") == "halted":
        return
    confirmed = flow.ledger.confirmed_job_ids()
    for key, candidate in plan["candidates"].items():
        if key in confirmed:
            candidate.update(status="confirmed", reason="")
    if not flow.target_progress()["remaining"]:
        state.update(phase="tier_done", jd_batch_stage="done", next_index=0)
        plan["blockers"] = []
        return
    if set(plan["finished_pages"]) != {"", *plan["keywords"]}:
        return
    unknown = [{"kind": "review", "jobId": item.get("jobId"), "reason": item["reason"]}
               for item in state.get("jd_reviews", {}).values()
               if item["status"] == "incomplete" and item.get("jobId") not in plan["candidates"]
               and item.get("jobId") not in plan["conflicts"]]
    unknown.extend({"kind": "identity_conflict", "jobId": key, "reason": "不同来源的相同岗位 ID 对应冲突的职位名或公司。",
                    "sources": [s["source_url"] for s in sources]} for key, sources in plan["conflicts"].items())
    plan.update(blockers=[], current_tier=None)
    for tier in plan["tiers"]:
        pending = [c for c in plan["candidates"].values() if c["tier"] == tier and c["status"] != "confirmed"]
        if not pending and not unknown:
            continue
        plan["current_tier"] = tier
        ready = sorted((c for c in pending if c["status"] == "ready" and c["job"]["jobId"] not in plan["conflicts"]),
                       key=lambda c: c["priority"])
        if ready:
            # The operation ID is keyed by job, independent of this transient queue index.
            candidate = ready[0]
            state.update(phase="queue", jd_batch_stage="delivery", queue=[candidate["job"]],
                         jd_batch_reviews={candidate["job"]["jobId"]: candidate}, processed=[],
                         next_index=1, current_index=0, jd_delivery_order=[1], current_jd=None, decision=None)
            return
        blockers = [{"kind": c["status"], "jobId": c["job"]["jobId"], "reason": c["reason"],
                     "operation_id": c.get("operation_id")} for c in pending if c["job"]["jobId"] not in plan["conflicts"]]
        _hold(state, unknown + blockers)
        return
    state.update(phase="tier_done", jd_batch_stage="done", next_index=0, current_index=0, decision=None, current_jd=None)


def resume(flow):
    """Retry an incomplete read or refresh actual receipts; never waive a coverage or receipt hold."""
    state = flow.s
    plan = state["cross_page"]
    if state.get("phase") != "tier_hold":
        return
    if state.get("jd_batch_stage") == "coverage_hold":
        state["batch"].update(exhausted=False, exhaust_reason="", exhaust_verified=False)
        state.update(jd_batch_stage="collect_more", phase="batch")
        plan["blockers"] = []
        return
    advance(flow)
    if state["phase"] != "tier_hold":
        return
    for blocker in plan["blockers"]:
        key = blocker.get("jobId")
        source = plan["unread"].get(key)
        if blocker["kind"] == "identity_conflict":
            sources = plan["conflicts"][key]
            original = sources[0]
            evidence = []
            for source in sources:
                expected_job = dict(source["job"], title=original["job"].get("title"), company=original["job"].get("company"))
                try:
                    flow.restore_candidate_source(source)
                    jd = flow.browser().read_complete(expected_job)
                except BrowserError as exc:
                    if exc.code not in {"incomplete_jd", "job_identity_unverified", "stale_job"}:
                        raise
                    blocker["reason"] = str(exc)
                    return
                evidence.append((jd["jobId"], jd["account_name"], jd["jd_text"], jd.get("salary_decrypted") or jd.get("salary")))
            if len(set(evidence)) != 1:
                blocker["reason"] = "各来源重新读取的岗位、账号、JD 或薪资仍不一致。"
                return
            del plan["conflicts"][key]
            plan["candidates"].pop(key, None)
            source = original
            plan["unread"][key] = original
            state["jd_reviews"][key].update(status="incomplete", reason="各来源身份已复核，等待按当前完整 JD 重审。")
        if not source and blocker["kind"] == "incomplete":
            source = plan["candidates"].get(key)
        if source:
            plan["retry"] = {k: deepcopy(source[k]) for k in
                             ("job", "page_type", "keyword", "source_url", "source_tab_id",
                              "bridge_session", "borrowed_tab", "account_name")}
            state.update(phase="queue", jd_batch_stage="review", queue=[source["job"]], jd_batch_reviews={},
                         jd_delivery_order=[], processed=[], next_index=1, current_index=0,
                         decision=None, current_jd=None)
            return


def reconcile(flow):
    """Resolve a named blocked candidate against an actual ledger operation and a manual receipt."""
    state = flow.s
    if state.get("phase") != "tier_hold":
        return None
    args = flow.args
    if not args.job_id:
        return {"needs_user": True, "blockers": state["cross_page"]["blockers"],
                "instructions": "核对原岗位沟通记录后，以 --job-id 和 --operation-id 指定原观察，填写 --outcome 与 --reason。"}
    candidate = state["cross_page"]["candidates"].get(args.job_id)
    if (not candidate or candidate["status"] != "unconfirmed"
            or candidate["tier"] != state["cross_page"]["current_tier"]):
        return None
    observations = flow.ledger.reviewable_contacts(args.job_id)
    if args.operation_id:
        observations = [row for row in observations if row["operation_id"] == args.operation_id]
        if not observations:
            raise ValueError("找不到该候选岗位可核账的原沟通观察。")
    if len(observations) != 1 or not args.outcome or not str(args.reason or "").strip():
        return {"needs_user": True, "operations": [{k: row.get(k) for k in ("jobId", "operation_id", "status", "detail")}
                                                     for row in observations],
                "instructions": "本人核实该岗位送达后，登记原操作编号、核对结果和依据。无送达证据时保留本档。"}
    row = observations[0]
    if row["status"] != "unknown" and args.outcome != "success":
        return {"needs_user": True, "detail": "此观察记录以前的沟通，尚无本人确认的送达证据，本档继续保留。"}
    reviewed = flow.ledger.review_attempt(row["operation_id"], args.outcome, args.reason, existing_job_id=args.job_id)
    if not is_confirmed_delivery(reviewed):
        candidate["reason"] = reviewed["detail"]
    flow.log("manual_review", jobId=args.job_id, outcome=args.outcome)
    advance(flow)
    flow.save()
    return {"status": args.outcome, "next": flow.next_step(), "report": flow.report(), **flow.target_progress()}


def summary(state):
    plan = state["cross_page"]
    results = []
    for tier in plan["tiers"]:
        group = [c for c in plan["candidates"].values() if c["tier"] == tier]
        results.append({"tier": tier, "eligible": len(group), "confirmed": sum(c["status"] == "confirmed" for c in group)})
    return {"tiers": results, "current_tier": plan["current_tier"], "finished_pages": plan["finished_pages"],
            "planned_keywords": plan["keywords"], "blockers": plan["blockers"]}
