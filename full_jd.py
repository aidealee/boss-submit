"""Full-JD review, ranked delivery, and explicitly matched immediate deliveries."""
from collections import Counter
import tiers

from browser import BrowserError, approved_detail_matches
from policy import approval_reject_reason, validate_decision, validate_full_jd_decision, validate_immediate_match


def upgrade_checkpoint(state, ledger, *, reconciled=False):
    """Promote unfinished card queues without reusing their approvals or changing operation IDs."""
    phase = state.get("phase")
    if (not phase or phase == "finished" or state.get("screening_mode") == "full_jd_first"
            or state.get("inflight") or (phase == "sending" and not reconciled)):
        return False
    previous = state.get("halted_from") if phase == "halted" else phase
    state.update(screening_mode="full_jd_first", jd_batch_stage=None, jd_batch_loaded=0,
                 jd_batch_reviews={}, jd_delivery_order=[])
    if previous not in {"build", "queue", "judgment", "decide", "sending"}:
        return True
    queue = state["queue"]
    positions = {row["jobId"] for row in queue}
    for row in state.get("window", []):
        if row["jobId"] not in positions:
            queue.append(dict(row))
            positions.add(row["jobId"])
    # Preserve indices because historical operation IDs include the queue index.
    # A previously truncated build may also have mounted cards beyond that prefix.
    done = set(state["processed"])
    target = state.get("target_page") or {}
    prefix = f'{state["session_id"]}/{page_number(state)}/{state["batch"]["batch_num"]}/'
    for index, row in enumerate(queue, 1):
        row.setdefault("source_url", target.get("url"))
        row.setdefault("source_tab_id", target.get("tab_id"))
        for field in ("rule_verdict", "rule_name", "rule_reason", "skip"):
            row.pop(field, None)
        committed = ledger.get_operation(prefix + str(index))
        if committed and committed["jobId"] == row["jobId"] and index not in done:
            state["processed"].append(index)
            done.add(index)
        if index in done:
            state["jd_batch_reviews"][row["jobId"]] = {"status": "historical"}
    next_index = next((i for i in range(1, len(queue) + 1) if i not in done), 0)
    state.update(jd_batch_loaded=len(queue), jd_batch_stage="review" if next_index else "verify_window",
                 next_index=next_index, current_index=0, current_jd=None, decision=None)
    state["halted_from" if phase == "halted" and not reconciled else "phase"] = "queue" if next_index else "batch"
    return True


def page_number(state):
    page = state["page"]
    return page.get("source_number", page["pages_processed"])


def reviewing(state):
    return (state.get("phase") in {"batch", "build", "queue", "judgment", "decide"}
            and state.get("jd_batch_stage") in {"collect_more", "verify_window", "review"})


def delivering(state):
    return state.get("jd_batch_stage") in {"delivery", "immediate"}


def advance_after_attempt(flow):
    if flow.s.get("jd_batch_stage") == "immediate":
        # The original review queue and index stayed in place throughout contact.
        flow.s["jd_batch_stage"] = "review"
    flow.advance()


def summary(state):
    reviews = state.get("jd_reviews", {}).values()
    counts = Counter(row["status"] for row in reviews)
    return {"stage": state.get("jd_batch_stage"), "counts": dict(counts),
            "incomplete": [row for row in reviews if row["status"] == "incomplete"],
            "delivery_order": state.get("jd_delivery_order", [])}


def record(flow, key, job, status, reason, *, code="", priority=None, duties=None):
    state = flow.s
    row = {name: job.get(name) for name in ("jobId", "title", "company", "source_url")}
    row.update(status=status, reason=reason, code=code, priority=priority,
               page=page_number(state), batch=state["batch"]["batch_num"])
    if duties:
        row["duties_evidence"] = duties
        if tiers.enabled(state):
            row["review_source"] = tiers.review_source(state, job)
    state.setdefault("jd_reviews", {})[key] = row
    flow.log("jd_review", **row)


def build_queue(flow):
    state = flow.s
    reviews = state.setdefault("jd_reviews", {})
    queue = state["queue"]
    seen = {job["jobId"] for job in queue}
    for card in state["window"]:
        key = card["jobId"]
        if tiers.enabled(state) and tiers.conflicting_card(state, reviews.get(key), card):
            continue
        if key in seen:
            continue
        seen.add(key)
        prior = reviews.get(key)
        if prior and (prior["status"] != "incomplete" or prior["page"] == page_number(state)):
            continue
        queue.append(dict(card, page_index=len(queue) + 1))
    state["jd_batch_stage"] = "review"
    advance(flow)
    flow.save()
    return {"total": len(queue), "stage": state["jd_batch_stage"], "next": flow.next_step()}


def advance(flow, *, observed_window=False):
    state = flow.s
    queue, batch = state["queue"], state["jd_batch_reviews"]
    if tiers.enabled(state) and state["jd_batch_stage"] == "delivery":
        tiers.advance(flow)
        return
    if state["jd_batch_stage"] == "review":
        for index, job in enumerate(queue, 1):
            if job["jobId"] not in batch:
                state.update(next_index=index, phase="queue")
                return
        if tiers.enabled(state) and state["cross_page"].get("retry"):
            tiers.end_window(flow)
            return
        if not state["batch"]["exhausted"] and state["jd_batch_loaded"] < flow.plan["timing"]["batch_size"]:
            state.update(jd_batch_stage="collect_more", next_index=0, phase="batch")
            return
        if not observed_window:
            # Opening a detail can also load more cards. Recheck the mounted window
            # without scrolling before freezing this batch's priority order.
            state.update(jd_batch_stage="verify_window", next_index=0, phase="batch")
            return
        if tiers.enabled(state):
            tiers.end_window(flow)
            return
        approved = [i for i, job in enumerate(queue, 1) if batch[job["jobId"]]["status"] == "approved"]
        state["jd_delivery_order"] = sorted(approved, key=lambda i: batch[queue[i-1]["jobId"]]["decision"]["priority"])
        state["jd_batch_stage"] = "delivery"
    done = set(state["processed"])
    for index in state["jd_delivery_order"]:
        if index not in done:
            state.update(next_index=index, phase="queue")
            return
    state.update(jd_batch_stage="done", next_index=0, phase="evolve" if state["batch"]["exhausted"] else "batch")
    if state["phase"] == "evolve":
        flow.end_page()


def skip(flow, job, status, code, detail):
    state = flow.s
    key = job["jobId"]
    if tiers.enabled(state):
        tiers.skip(flow, job, status, detail)
    record(flow, key, job, status, str(detail), code=code)
    state["jd_batch_reviews"][key] = {"status": status}
    if state["next_index"] not in state["processed"]:
        state["processed"].append(state["next_index"])
    state.update(inflight=None, decision=None, current_jd=None)
    advance_after_attempt(flow)
    flow.save()
    return {"status":status, "label":"未完成核查" if status == "incomplete" else "重复岗位", "jobId":key, "code_detail":code,
            "detail":str(detail), "next":flow.next_step()}


def incomplete(flow, job, code, detail):
    return skip(flow, job, "incomplete", code, detail)


def read(flow):
    state, job = flow.s, flow.job()
    if state["phase"] != "queue" and not flow.args.reread:
        return flow.read_output()
    delivery = delivering(state)
    if delivery:
        previous = flow.ledger.get_operation(flow.operation_id())
        if previous:
            return flow.complete(previous)
    try:
        if tiers.enabled(state):
            plan = state["cross_page"]
            source = plan["candidates"][job["jobId"]] if delivery else plan.get("retry")
            if source:
                flow.restore_candidate_source(source)
        jd = flow.browser().read_complete(job)
    except BrowserError as exc:
        if exc.code in {"stale_job", "job_identity_unverified", "incomplete_jd"}:
            return incomplete(flow, job, exc.code, exc)
        # A global page/account/bridge stop keeps this entry pending for a safe retry.
        record(flow, job["jobId"], job, "incomplete", str(exc), code=exc.code)
        flow.save()
        raise
    current = {**job, **jd, "index":state["next_index"], "surface_info":job}
    current["salary"] = jd.get("salary_decrypted") or jd.get("salary") or job.get("salary")
    if delivery:
        review = state["jd_batch_reviews"][job["jobId"]]
        prior = review["jd"]
        if (not approved_detail_matches(prior, current)
                or any(prior.get(k) != current.get(k) for k in ("salary", "city", "location", "industry", "stage", "scale"))):
            return incomplete(flow, job, "changed_jd", "发送前核对发现岗位、来源、正文或审核条件已变更，原审批已失效。")
        decision = review["decision"]
        if state["jd_batch_stage"] == "immediate":
            try:
                validate_immediate_match(decision, current, state["round_plan"]["immediate_categories"])
            except ValueError:
                return incomplete(flow, job, "changed_jd", "复核时即时类别的原文依据已变化，需重新审核。")
    else:
        decision = None
    state.update(current_jd=current, current_index=state["next_index"], decision=decision,
                 phase="decide" if delivery else "judgment")
    flow.save()
    return flow.read_output()


def review_decision(flow, job, jd, decision):
    state = flow.s
    validate_full_jd_decision(decision, jd)
    validate_immediate_match(decision, jd, state.get("round_plan", {}).get("immediate_categories", {}))
    tiers.validate_decision(state, decision)
    gate = validate_decision(decision, jd["jd_text"], profile=flow.profile, job=jd)
    flow.audit(decision, gate)
    reason = decision["reason"]
    seen = flow.ledger.seen(job["jobId"])
    if seen and not tiers.enabled(state):
        status, reason = "duplicate", "已读完 JD 并核查职责，历史台账已有沟通、待核对或终止记录。"
    else:
        if decision["decision"] == "APPROVE":
            blocked = ("取证门排除：" + "；".join(gate["errors"] or gate["warnings"])
                       if gate.get("forced_decision") == "REJECT" else
                       approval_reject_reason(job, flow.profile, jd, decision))
            if blocked:
                reason = blocked
                decision.update(decision="REJECT", reason=reason, automatic=True)
        status = "approved" if decision["decision"] == "APPROVE" else "rejected"
        if seen:
            status = "duplicate"
            reason = "已读完整 JD，台账中已有该岗位的记录。"
    if tiers.enabled(state):
        tiers.stage(flow, job, jd, decision, status)
    review = {"status": status}
    if status == "approved":
        review.update(jd=jd, decision=decision)
    elif status == "rejected":
        flow.commit(job, decision, "rejected", reason, flow.operation_id())
    record(flow, job["jobId"], job, status, reason, priority=decision.get("priority"),
           duties=decision["sub"]["function"]["evidence"])
    state["jd_batch_reviews"][job["jobId"]] = review
    state.update(current_jd=None, decision=None)
    if status == "approved" and decision.get("immediate_match") and not state.get("cross_page", {}).get("retry"):
        review["status"] = "immediate"
        state.update(jd_batch_stage="immediate", phase="queue")
    else:
        advance(flow)
    flow.save()
    return {"status":status, "stage":state["jd_batch_stage"], "next":flow.next_step(), **flow.target_progress()}
