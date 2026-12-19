"""Full-JD review, ranked delivery, and explicitly matched immediate deliveries."""
from collections import Counter
import tiers
import job_review

from browser import BrowserError, MissingCardError, approved_detail_matches, display_name_key, review_fingerprint
from policy import (apply_review_policy, outdated_internship_rejection, salary_bounds,
                    validate_full_jd_decision, validate_immediate_match)


def refresh_pay_review_cache(state, ledger):
    """Keep historical verdicts; expire only proven obsolete pay exclusions on the next sighting."""
    if not state.get("session_id") or state.get("employment_review_version", 0) >= 2:
        return
    reviews = state.get("jd_reviews", {})
    keys = {key for key, row in reviews.items()
            if row.get("status") == "rejected" and str(row.get("reason") or "").startswith("非月薪（")}
    if keys:
        keys -= ledger.delivery_blocks(state, keys)
        latest = {row["jobId"]: row for row in ledger.rejected_reviews(keys, state["session_id"])
                  if row.get("round_id") == state.get("round_id")}
        for record in latest.values():
            prior = reviews[record["jobId"]]
            if (prior["reason"] != record.get("reason") or prior.get("source_url") != record.get("source_url")
                    or any(display_name_key(prior.get(k)) != display_name_key(record.get(k)) for k in ("title", "company"))):
                continue
            # The ledger fills absent card fields with empty strings. Reconstruct
            # the original surface shape when an older review has a JD fingerprint.
            expected = prior.get("jd_fingerprint")
            if expected and expected != review_fingerprint(record):
                card = (prior.get("review_source") or {}).get("job", {})
                original = {k: v for k, v in record.items() if v != "" or k in card}
                if expected != review_fingerprint(original):
                    continue
            if outdated_internship_rejection(record):
                prior["recheck_pay_on_sighting"] = True
    state["employment_review_version"] = 2


def upgrade_checkpoint(state, ledger, *, reconciled=False):
    """Promote unfinished card queues without reusing their approvals or changing operation IDs."""
    phase = state.get("phase")
    if phase and phase != "finished":
        refresh_pay_review_cache(state, ledger)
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
    return state.get("jd_batch_stage") in {"delivery", "immediate", "stream"}


def advance_after_attempt(flow):
    if flow.s.get("jd_batch_stage") == "stream":
        tiers.continue_stream(flow)
        return
    if flow.s.get("jd_batch_stage") == "immediate":
        if flow.s.get("parallel"):
            from parallel_coordinator import _schedule
            _schedule(flow)
            return
        # The original review queue and index stayed in place throughout contact.
        flow.s["jd_batch_stage"] = "review"
    flow.advance()


def summary(state):
    reviews = state.get("jd_reviews", {}).values()
    counts = Counter(row["status"] for row in reviews)
    result = {"stage": state.get("jd_batch_stage"), "counts": dict(counts),
            "incomplete": [row for row in reviews if row["status"] == "incomplete"],
            "delivery_order": state.get("jd_delivery_order", [])}
    if state.get("round_plan", {}).get("card_exclusions"):
        result["card_excluded"] = len(state.get("card_exclusions", {}))
    return result


def card_match(card, rules):
    """Only an explicitly requested positive fact visible on this job's own card can exclude it."""
    facts = card.get("card_evidence") or {}
    if not card.get("jobId") or not card.get("title") or not facts.get("company") or facts["company"] != card.get("company"):
        return None
    if any(marker in value for value in (facts["company"], card["title"]) for marker in ("…", "...")):
        return None
    for rule in rules:
        checks = rule.get("equals_any", {})
        if "degree" in checks or "experience" in checks:
            # Legacy plans may mention eligibility. A card cannot establish the JD's
            # actual mandatory requirement or a contradiction with applicant facts.
            continue
        evidence = {field: facts[field] for field, values in checks.items()
                    if facts.get(field) in values and facts[field] == card.get(field)
                    and "…" not in facts[field] and "..." not in facts[field]}
        if len(evidence) != len(checks):
            continue
        if "monthly_max_below_k" in rule:
            salary = facts.get("salary")
            _, high = salary_bounds(salary, explicit_monthly=True)
            if not high or salary != card.get("salary") or high >= rule["monthly_max_below_k"]:
                continue
            evidence["salary"] = salary
        return {"reason": rule["reason"], "evidence": evidence, "rule": rule}
    return None


def _exclude_from_card(flow, job, match):
    s = flow.s
    key = job["jobId"]
    exclusions = s.setdefault("card_exclusions", {})
    if key not in exclusions:
        row = {k: job[k] for k in ("jobId", "title", "company", "source_url", "source_tab_id")}
        row.update(match, keyword=s["page"]["current_keyword"], page=page_number(s), batch=s["batch"]["batch_num"])
        if tiers.enabled(s):
            row["review_source"] = tiers.review_source(s, job)
        exclusions[key] = row
    flow.log("card_excluded", jobId=key, keyword=s["page"]["current_keyword"], source_url=job["source_url"], **match)
    s["jd_batch_reviews"][key] = {"status": "card_excluded"}
    tiers.note_screened(s, key, card=True)
    advance(flow)
    flow.save()
    return {"status": "card_excluded", "jobId": key, **match, "jd_read": False, "next": flow.next_step()}


def record(flow, key, job, status, reason, *, code="", priority=None, duties=None):
    state = flow.s
    row = {name: job.get(name) for name in ("jobId", "title", "company", "source_url")}
    if job.get("source_tab_id") is not None:
        row["source_tab_id"] = job["source_tab_id"]
    row.update(status=status, reason=reason, code=code, priority=priority,
               page=page_number(state), batch=state["batch"]["batch_num"])
    if duties:
        row["duties_evidence"] = duties
        if tiers.enabled(state) or str(job.get("source_tab_id")) in state.get("source_tabs", {}):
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
        old = state.get("card_exclusions", {}).get(key)
        if old and any(display_name_key(old[k]) != display_name_key(card[k]) for k in ("title", "company") if card.get(k)):
            del state["card_exclusions"][key]
            if tiers.enabled(state):
                tiers.conflicting_card(state, old, card)
            record(flow, key, card, "incomplete", "此 ID 的名称或雇主与既有名片不一致，需核查岗位身份。",
                   code="job_identity_unverified")
            reviews[key]["card_identity_conflict"] = True
            if key in state["jd_batch_reviews"]:
                state["jd_batch_reviews"][key] = {"status": "incomplete"}
            continue
        if (reviews.get(key) or {}).get("card_identity_conflict"):
            continue
        if old and key in seen and state["jd_batch_reviews"].get(key, {}).get("status") == "card_excluded":
            index = next(i for i, previous in enumerate(queue) if previous["jobId"] == key)
            queue[index] = dict(card, page_index=index + 1)
            del state["jd_batch_reviews"][key]
            continue
        if tiers.enabled(state) and tiers.conflicting_card(state, reviews.get(key), card):
            continue
        prior = reviews.get(key)
        if key in seen:
            if (prior or {}).get("recheck_pay_on_sighting") and state["jd_batch_reviews"].get(key, {}).get("status") == "rejected":
                index = next(i for i, previous in enumerate(queue) if previous["jobId"] == key)
                queue[index] = dict(card, page_index=index + 1)
                del state["jd_batch_reviews"][key]
            continue
        seen.add(key)
        if (prior and not prior.get("recheck_pay_on_sighting")
                and (prior["status"] != "incomplete" or prior["page"] == page_number(state))):
            continue
        queue.append(dict(card, page_index=len(queue) + 1))
    state["jd_batch_stage"] = "review"
    advance(flow)
    flow.save()
    return {"total": len(queue), "stage": state["jd_batch_stage"], "next": flow.next_step()}


def advance(flow, *, observed_window=False):
    # A transition can replace the active queue only after the previous review
    # has been staged and the next resumable position has been established.
    if flow.s.get("drain_approved") and not flow.s.get("cross_page", {}).get("retry"):
        from round_lifecycle import advance_approved
        return advance_approved(flow)
    if (flow.s.get("parallel") and flow.s.get("jd_batch_stage") == "review"
            and not flow.s["cross_page"].get("retry")):
        from parallel_coordinator import after_review
        after_review(flow)
        return
    evaluating = (flow.s.get("jd_batch_stage") == "review" and tiers.enabled(flow.s)
                  and not flow.s["cross_page"].get("retry"))
    _advance(flow, observed_window=observed_window)
    if evaluating:
        tiers.break_discovery(flow)


def _advance(flow, *, observed_window):
    state = flow.s
    queue, batch = state["queue"], state["jd_batch_reviews"]
    if tiers.enabled(state) and state["jd_batch_stage"] == "delivery":
        tiers.advance(flow)
        return
    if state["jd_batch_stage"] == "review":
        for index, job in enumerate(queue, 1):
            if job["jobId"] not in batch:
                # While a window was parked another source may have completed
                # this same ID. Reuse only the verified identity and verdict.
                prior = state.get("jd_reviews", {}).get(job["jobId"])
                if (tiers.enabled(state) and not state["cross_page"].get("retry") and prior
                        and prior.get("page") != page_number(state)):
                    if (tiers.conflicting_card(state, prior, job) or
                            prior["status"] != "incomplete" and not prior.get("recheck_pay_on_sighting")):
                        batch[job["jobId"]] = {"status": "reviewed_elsewhere"}
                        continue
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
    if flow.s.get("card_exclusions", {}).pop(job["jobId"], None):
        flow.log("card_exclusion_reopened", jobId=job["jobId"], source_url=job.get("source_url"))
    return skip(flow, job, "incomplete", code, detail)


def pending_approval(state, job):
    plan = state.get("cross_page")
    if plan and delivering(state):
        key = job["jobId"]
        candidate = plan["candidates"].get(key)
        if key in plan["conflicts"] or not candidate or candidate["status"] != "ready":
            return "该岗位的原审批已失效或仍有来源冲突，需重核后再发送。"


def read(flow, *, prepare_delivery=False):
    state, job = flow.s, flow.job()
    if state["phase"] != "queue" and not flow.args.reread and not prepare_delivery:
        return flow.read_output()
    delivery = delivering(state)
    if delivery:
        previous = flow.ledger.get_operation(flow.operation_id())
        if previous:
            return flow.complete(previous)
        reason = pending_approval(state, job)
        if reason:
            return incomplete(flow, job, "job_identity_unverified", reason)
    try:
        if tiers.enabled(state):
            plan = state["cross_page"]
            source = plan["candidates"][job["jobId"]] if delivery else plan.get("retry")
            if source:
                flow.restore_candidate_source(source)
        elif (job.get("recheck_detail_url") or (job.get("source_tab_id") != state.get("tab_id")
                and str(job.get("source_tab_id")) in state.get("source_tabs", {}))):
            flow.restore_candidate_source(job_review.serial_source(state, job))
        driver = flow.browser()
        rules = state.get("round_plan", {}).get("card_exclusions", [])
        if rules and not delivery and not job_review.current(state, job["jobId"]) and job["jobId"] not in state.get("jd_reviews", {}):
            match = card_match(job, rules)
            previous = state.get("card_exclusions", {}).get(job["jobId"])
            if previous and match and (previous["rule"] != match["rule"] or previous["evidence"] != match["evidence"]):
                match = None
            if match and job.get("source_tab_id") == driver.tab_id and job.get("source_url") == driver.expected_url:
                try:
                    current_card = driver.align_card(job)
                except MissingCardError:
                    current_card = {}  # The full reader can restore the saved scroll position.
                if card_match(current_card, rules) == match:
                    return _exclude_from_card(flow, current_card, match)
            if state.get("card_exclusions", {}).pop(job["jobId"], None):
                flow.log("card_exclusion_reopened", jobId=job["jobId"], source_url=job["source_url"])
        jd = driver.read_complete(job)
    except BrowserError as exc:
        if exc.code == "page_limit_reached":
            if delivery and state.get("subagent_wave"):
                import subagent_coordinator
                waiting = subagent_coordinator.wait_for_delivery_slot(flow, exc)
                if waiting is not None:
                    return waiting
            # The approved JD and its original source remain valid while a browser slot is occupied.
            raise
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
        if not approved_detail_matches(prior, current):
            return incomplete(flow, job, "changed_jd", "发送前核对发现岗位、来源、正文或审核条件已变更，原审批已失效。")
        decision = review["decision"]
        if decision.get("immediate_match"):
            try:
                validate_immediate_match(decision, current, state["round_plan"]["immediate_categories"])
            except ValueError:
                return incomplete(flow, job, "changed_jd", "复核时即时类别的原文依据已变化，需重新审核。")
    else:
        decision = None
    state.update(current_jd=current, current_index=state["next_index"], decision=decision,
                 phase="decide" if delivery else "judgment")
    flow.save()
    if prepare_delivery:
        return {"ready_to_contact": True}
    return flow.read_output()


def archive_review(flow, job, jd, decision):
    """Apply the same evidence gates and persist a semantic result, without scheduling a send."""
    state = flow.s
    validate_full_jd_decision(decision, jd)
    validate_immediate_match(decision, jd, state.get("round_plan", {}).get("immediate_categories", {}))
    tiers.validate_decision(state, decision)
    instruction = job_review.current(state, job["jobId"])
    effective, gate = apply_review_policy(job, job_review.effective_profile(flow.profile, instruction), jd, decision, state=state)
    flow.audit(decision, gate)
    decision = effective
    reason = decision["reason"]
    if jd.get("contact_state") == "contacted":
        status = "previously_contacted"
        reason = "当前平台岗位详情显示已沟通，未尝试发送。"
    elif flow.ledger.delivery_blocks(state, (job["jobId"],)):
        status = "duplicate"
        reason = "本轮已处理，或该岗位已有尚待核对的发送，不重复操作。"
    else:
        status = "approved" if decision["decision"] == "APPROVE" else "rejected"
    if tiers.enabled(state):
        tiers.stage(flow, job, jd, decision, status)
    review = {"status": status}
    if status == "approved":
        review.update(jd=jd, decision=decision)
    elif status == "rejected":
        operation = flow.operation_id()
        if state.get("jd_reviews", {}).get(job["jobId"], {}).get("recheck_pay_on_sighting"):
            operation += "/employment-recheck"
        flow.commit(job, decision, "rejected", reason, operation)
    record(flow, job["jobId"], job, status, reason, priority=decision.get("priority"),
           duties=decision["sub"]["function"]["evidence"])
    if instruction:
        instruction["completed"] = True
    state["jd_batch_reviews"][job["jobId"]] = review
    state.update(current_jd=None, decision=None)
    return status


def review_decision(flow, job, jd, decision):
    state = flow.s
    status = archive_review(flow, job, jd, decision)
    review = state["jd_batch_reviews"][job["jobId"]]
    streamed = not state.get("parallel") and tiers.offer_stream(flow)
    if not streamed:
        if status == "approved" and decision.get("immediate_match") and not tiers.enabled(state):
            review["status"] = "immediate"
            state.update(jd_batch_stage="immediate", phase="queue")
        else:
            advance(flow)
    flow.save()
    result = {"status":status, "stage":state["jd_batch_stage"], "next":flow.next_step(), **flow.target_progress()}
    if state.get("parallel") and state["phase"] == "judgment":
        result.update(flow.read_output())
    return result
