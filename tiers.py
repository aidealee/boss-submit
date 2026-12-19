"""A round-scoped catalog of reviewed jobs and receipt-gated delivery tiers."""
from copy import deepcopy
from decimal import Decimal, ROUND_CEILING

from browser import BrowserError, display_name_key, same_reviewed_job
from ledger import is_confirmed_delivery, preexisting_contact
from round_plan import ordered_names, recommendation_keys, reserve_recommendation, source_query


def new(tier_order, keywords, *, adaptive=False, include_recommendation=True):
    order = ordered_names(tier_order, "tiers")
    if not order:
        raise ValueError("本轮必须给出有序的档位。")
    plan = {"tiers": order, "keywords": ordered_names(keywords, "keywords"), "finished_pages": [],
            "candidates": {}, "unread": {}, "conflicts": {}, "current_tier": None, "blockers": [],
            "include_recommendation": include_recommendation}
    if adaptive:
        plan.update(source_strategy="adaptive", discovery_sealed=False)
    return plan


def from_scope(scope):
    """Install source identity and the delivery policy together for both init and revision."""
    adaptive_default = not scope.get("recommendation_only") or "start_delivery_when" in scope
    plan = new(scope["tiers"], scope["keywords"], include_recommendation=scope.get("include_recommendation", True),
               adaptive=scope.get("source_strategy", "adaptive" if adaptive_default else "fixed") == "adaptive")
    for field in ("recommendation_pages", "recommendation_only", "recommendation_replacement_limit",
                  "immediate_tiers", "confirmed_share", "static_quota"):
        if field in scope:
            plan[field] = scope[field]
    policy = {key: scope[key] for key in ("switch_after_no_new_top", "switch_count_basis",
                                          "switch_when", "start_delivery_when") if key in scope}
    if policy:
        plan["discovery_policy"] = policy
    return plan


def count_new_discoveries(state, job_ids):
    """New-style rounds keep the distinct-ID denominator across lanes and criteria revisions."""
    index = state.get("round_discovered_ids")
    if index is None:
        state["total_new_all"] += len(job_ids)
        return
    before = len(index)
    index.update(dict.fromkeys(job_ids, True))
    gained = len(index) - before
    state["total_new_all"] += gained
    scope = state.get("cross_page", {})
    if gained and scope.get("recommendation_only") and not state.get("parallel"):
        key = state.get("page", {}).get("current_keyword") or ""
        gains = scope.setdefault("recommendation_global_gains", {})
        gains[key] = gains.get(key, 0) + gained


def observed_ids(state):
    """Seed a migrated round only from its own observed sources and reviewed jobs."""
    ids = set(state.get("round_discovered_ids", ()))
    ids.update(state.get("seen_ids", ()))
    for lane in state.get("parallel", {}).get("lanes", {}).values():
        ids.update(lane.get("seen_ids", ()))
    for snapshot in state.get("cross_page", {}).get("parked_sources", {}).values():
        ids.update(snapshot.get("progress", {}).get("seen_ids", ()))
    ids.update(row["jobId"] for row in state.get("jd_reviews", {}).values() if row.get("jobId"))
    return dict.fromkeys(sorted(ids), True)


def enabled(state):
    return isinstance(state.get("cross_page"), dict)


def adaptive(state):
    # Checkpoints created before adaptive scheduling retain their fixed plan.
    return enabled(state) and state["cross_page"].get("source_strategy") == "adaptive"


def _sources(plan):
    if plan.get("recommendation_only"):
        return recommendation_keys(plan)
    return [*plan["keywords"], *recommendation_keys(plan)]


def _opened_sources(state):
    plan = state["cross_page"]
    opened = set(plan["finished_pages"]) | set(plan.get("parked_sources", {}))
    opened.update(state.get("parallel", {}).get("lanes", {}))
    opened.update(source.get("keyword") or "" for source in state.get("source_tabs", {}).values())
    page = state.get("page") or {}
    if page.get("page_type") == "search":
        opened.add(page.get("current_keyword"))
    if state.get("pending_page"):
        opened.add(state["pending_page"].get("keyword") or "")
    return opened


def pending_keywords(state):
    opened = _opened_sources(state)
    return [kw for kw in state["cross_page"]["keywords"] if kw not in opened]


def next_source(state, *, exclude=None):
    """Return the next logical source key or None when every source is accounted for."""
    plan = state["cross_page"]
    finished = set(plan["finished_pages"])
    finished.update(plan.get("deferred_keywords", {}))
    finished.add(exclude)
    sources = _sources(plan)
    if adaptive(state):
        opened = _opened_sources(state)
        # Search unexplored terms first, then revisit unfinished search
        # sources. Recommendations supplement the keyword queue.
        sources.sort(key=lambda key: (source_query(key, plan) is None, key in opened))
    else:
        sources.sort(key=lambda key: source_query(key, plan) is not None)
    return next((source for source in sources if source not in finished), None)


def set_pending_keywords(state, ordered):
    """Atomically replace only the unopened keyword suffix during discovery."""
    plan = state.get("cross_page") or {}
    if (not adaptive(state) or plan.get("discovery_sealed") or plan.get("retry") or state.get("inflight")
            or plan.get("early_delivery") or state.get("pending_page") or state.get("phase") not in {
                "opening", "confirm", "batch", "build", "queue", "judgment", "decide", "tier_next_page", "tier_discovery",
                "parallel_discovery", "parallel_wait"}):
        raise ValueError("当前阶段无法调整待搜索关键词，请先完成页面核验或恢复原断点。")
    if plan.get("recommendation_only"):
        raise ValueError("本轮只刷推荐页。")
    new_keywords = ordered_names(ordered, "待搜索关键词")
    if set(new_keywords).intersection(recommendation_keys(plan)):
        raise ValueError("搜索词与本轮推荐页标识重名。")
    opened = _opened_sources(state)
    if any(keyword in opened for keyword in new_keywords):
        raise ValueError("新队列只填写尚未打开的关键词；已打开、挂起和已查完的来源将保留。")
    plan["keywords"] = [kw for kw in plan["keywords"] if kw in opened] + new_keywords
    if state.get("parallel") and state["phase"] == "parallel_wait" and new_keywords:
        state["phase"] = "parallel_discovery"
    if state["phase"] in {"tier_next_page", "tier_discovery"}:
        state["phase"] = "tier_discovery" if next_source(state) is None else "tier_next_page"


def seal_discovery(flow):
    state = flow.s
    plan = state.get("cross_page") or {}
    if (not adaptive(state) or plan.get("discovery_sealed") or state.get("phase") != "tier_discovery"
            or not plan["finished_pages"] or set(plan["finished_pages"]) != set(_sources(plan))
            or plan.get("parked_sources") or state.get("pending_page") or state.get("inflight")):
        raise ValueError("完成本轮实际来源、核实各页结束并处理挂起来源后，才可结束搜索并统一排序。")
    plan["discovery_sealed"] = True
    advance(flow)


def validate_decision(state, decision):
    if enabled(state) and decision.get("decision") == "APPROVE":
        if decision.get("tier") not in state["cross_page"]["tiers"]:
            raise ValueError("跨页投递的批准项须填写本轮已声明的 tier。")


def note_screened(state, key, *, card=False, new_top=False):
    """Increment once per distinct, conclusively screened job for this round."""
    plan = state.get("cross_page")
    if (not plan or not plan.get("discovery_policy") or
            (plan.get("retry") or {}).get("job", {}).get("jobId") == key):
        return
    inspected = plan.setdefault("condition_ids", {})
    keyword = state["page"]["current_keyword"]
    stats = plan.setdefault("condition_counts", {}).setdefault(keyword, {"full_jd": 0, "card": 0, "no_new_top": 0})
    previous = inspected.get(key)
    if previous == "full_jd" or (card and previous):
        return
    kind = "card" if card else "full_jd"
    inspected[key] = kind
    stats[kind] += 1
    basis = plan["discovery_policy"].get("switch_count_basis", "screened")
    if new_top:
        stats["no_new_top"] = 0
    elif (basis == "screened" and not previous) or (basis == "full_jd" and not card):
        stats["no_new_top"] += 1


def at_review_boundary(state):
    plan = state.get("cross_page") or {}
    return (adaptive(state) and plan.get("discovery_policy") and not plan.get("discovery_sealed")
            and not plan.get("early_delivery") and not plan.get("retry") and not state.get("inflight")
            and not state.get("pending_page") and (
                state["phase"] in {"tier_discovery", "tier_next_page"} or
                (state["phase"] in {"queue", "batch"} and
                 state.get("jd_batch_stage") in {None, "review", "collect_more", "verify_window", "done"})))


def _ready_counts(state):
    plan = state["cross_page"]
    counts = dict.fromkeys(plan["tiers"], 0)
    for key, candidate in plan["candidates"].items():
        if (candidate["status"] == "ready" and key not in plan["conflicts"]
                and key not in plan.get("refill_deferred", {})):
            counts[candidate["tier"]] += 1
    return counts


def validate_static_opening(flow):
    """Only a finished immediate predecessor can supply genuine receipts to a logical continuation."""
    requested = flow.requested_plan.get("cross_page_priority", {})
    rule = requested.get("static_quota")
    if not rule:
        return {}
    prior = rule.get("carry_from_round")
    extra = flow.args.additional
    if not prior:
        if extra != rule["target"]:
            raise ValueError("新逻辑轮的新增数与固定配额基数不符。")
        return {}
    state = flow.s
    if (state.get("round_id") != prior or state.get("round_target") != rule["target"]
            or state.get("phase") != "finished" or not state.get("ended_explicitly")
            or not state.get("account_name") or state.get("inflight") or state.get("subagent_wave")
            or state.get("static_quota_carried")):
        raise ValueError("续轮只能结转同账号、无活动操作、已明确归档的直接原轮。")
    if flow.ledger.unresolved_round_attempts(prior):
        raise ValueError("原轮仍有未决发送，先按原操作号核账；不建新轮或重复发送。")
    receipt_rows = flow.ledger.confirmed_round_receipts(prior)
    normalized_account = display_name_key(state["account_name"])
    carry = {}
    for key, row in receipt_rows.items():
        tier = row.get("tier")
        operation = row.get("operation_id")
        if (not operation or tier not in requested["tiers"] or not normalized_account
                or display_name_key(row.get("account_name")) != normalized_account):
            raise ValueError("原轮确证记录缺少同账号、原操作或有效档位证据。")
        carry[key] = dict(tier=tier, operation_id=operation)
    if len(carry) != rule["target"] - extra:
        raise ValueError("固定配额续轮余量与确证旧回执不一致。")
    low = sum(row["tier"] not in rule["protected_tiers"] for row in carry.values())
    if (low > rule["target"] - rule["protected_min"] or
            any(sum(row["tier"] == tier for row in carry.values()) > maximum
                for tier, maximum in rule["tier_caps"].items())):
        raise ValueError("此前已确认的配额超限，不能以新轮补救或改记。")
    return carry


def static_quota_snapshot(flow, rule, *, exclude_inflight=False):
    """Project distinct committed and reserved contacts. A receipt-less high is not confirmation."""
    s = flow.s
    scope = s["cross_page"]
    tiers = scope["tiers"]
    carried = s.get("static_quota_carried", {})
    prior = rule.get("carry_from_round")
    issues = False
    if prior:
        live = flow.ledger.confirmed_round_receipts(prior)
        actual = {key: dict(tier=row.get("tier"), operation_id=row.get("operation_id"))
                  for key, row in live.items()}
        account = display_name_key(s.get("account_name"))
        issues = (actual != carried or bool(flow.ledger.unresolved_round_attempts(prior))
                  or not account or any(display_name_key(row.get("account_name")) != account for row in live.values()))
    elif carried:
        issues = True
    confirmed = {key: val["tier"] for key, val in carried.items()}
    rows = flow.ledger.confirmed_round_receipts(s["round_id"])
    issues = issues or any(key in confirmed or row.get("tier") not in tiers for key, row in rows.items())
    confirmed.update({key: row.get("tier") for key, row in rows.items()})
    pending = {}

    def reserve(key, tier):
        if key not in confirmed:
            pending[key] = tier if (key not in pending or pending[key] == tier) and tier in tiers else None

    for row in flow.ledger.unresolved_round_attempts(s["round_id"]):
        reserve(row["jobId"], row.get("tier"))
    intent = s.get("inflight") or {}
    if intent and not exclude_inflight:
        if intent.get("jobId"):
            reserve(intent["jobId"], (s.get("decision") or {}).get("tier"))
        else:
            issues = True
    occupied = list(confirmed.values()) + list(pending.values())
    high = set(rule["protected_tiers"])
    return {
        "target": rule["target"], "protected_min": rule["protected_min"],
        "protected_confirmed": sum(t in high for t in confirmed.values()),
        "confirmed": len(confirmed), "carried_confirmed": len(carried), "pending": len(pending),
        "occupied": len(occupied), "reserved_other": sum(t not in high for t in occupied),
        "reserved_tiers": {t: sum(x in (t, None) for x in occupied) for t in rule["tier_caps"]},
        "evidence_unverified": bool(issues),
    }


def quota_snapshot(flow):
    """Use the receipt's tier at send time, including manually reconciled attempts."""
    s = flow.s
    fixed = s.get("cross_page", {}).get("static_quota")
    if fixed:
        return static_quota_snapshot(flow, fixed)
    rule = s.get("cross_page", {}).get("confirmed_share")
    if not rule:
        return None
    group = set(rule["tiers"])
    rows = flow.ledger.confirmed_round_receipts(s["round_id"])
    pending_outside = {row["jobId"] for row in flow.ledger.unresolved_round_attempts(s["round_id"])
                       if row["jobId"] not in rows and row.get("tier") not in group}
    return {"in_group": sum(row.get("tier") in group for row in rows.values()),
            "total": len(rows) + s.get("legacy_round_confirmed", 0),
            "reserved_outside": len(pending_outside)}


def quota_allows(flow, tier, snapshot=None):
    scope = flow.s.get("cross_page", {})
    fixed = scope.get("static_quota")
    if fixed:
        counts = snapshot if snapshot is not None else static_quota_snapshot(flow, fixed)
        cap = fixed["tier_caps"].get(tier)
        return (tier in scope["tiers"] and not counts["evidence_unverified"] and counts["occupied"] < fixed["target"]
                and (tier in fixed["protected_tiers"] or counts["reserved_other"] < fixed["target"] - fixed["protected_min"])
                and (cap is None or counts["reserved_tiers"][tier] < cap))
    rule = scope.get("confirmed_share")
    if not rule or tier in rule["tiers"]:
        return True
    counts = snapshot if snapshot is not None else quota_snapshot(flow)
    # Unknown group receipts never grant credit. Unsettled outside sends can
    # consume credit already reserved for them even if they confirm later.
    possible_total = counts["total"] + counts["reserved_outside"] + 1
    return counts["in_group"] * 100 > Decimal(str(rule["gt_percent"])) * possible_total


def offer_stream(flow):
    """Offer one already-reviewed job on a free source; leave quota-held candidates ready."""
    s = flow.s
    plan = s.get("cross_page") or {}
    immediate = plan.get("immediate_tiers", ())
    categories = s.get("round_plan", {}).get("immediate_categories", {})
    if (not plan or not (immediate or categories) or s.get("drain_approved")
            or s.get("inflight") or plan.get("retry")):
        return False
    options = [c for key, c in plan["candidates"].items()
               if c["status"] == "ready" and key not in plan["conflicts"] and key not in plan.get("refill_deferred", {})
               and (c["tier"] in immediate or (c["decision"].get("immediate_match") or {}).get("category") in categories)]
    if not options or not flow.target_progress()["remaining"] or flow.round_wait():
        return False
    quota = quota_snapshot(flow)
    if plan.get("static_quota"):
        # Keep the valid JD review intact; it is simply not pending delivery
        # while this quota is full. It may be reconsidered if a receipt fails.
        plan["static_quota_deferred"] = sorted(c["job"]["jobId"] for c in options
                                               if not quota_allows(flow, c["tier"], quota))
    blocked = flow.ledger.delivery_blocks(s, (c["job"]["jobId"] for c in options))
    if s.get("subagent_wave"):
        from subagent_coordinator import occupied_jobs
        blocked.update(occupied_jobs(s, options))
    eligible = (c for c in options if c["job"]["jobId"] not in blocked and quota_allows(flow, c["tier"], quota))
    candidate = min(eligible, key=lambda c: (plan["tiers"].index(c["tier"]), c["priority"], c["job"]["jobId"]), default=None)
    if not candidate:
        return False
    job = candidate["job"]
    # An ordinary serial category match can use the existing queue and cursor.
    if (not s.get("parallel") and not immediate and not plan.get("confirmed_share")
            and s.get("jd_batch_stage") == "review" and s["phase"] == "decide"
            and flow.job()["jobId"] == job["jobId"]):
        s["jd_batch_reviews"][job["jobId"]]["status"] = "immediate"
        s.update(phase="queue", jd_batch_stage="immediate")
        return True
    if not s.get("parallel") and "stream_return" not in plan:
        # Save the reviewed position with its exact source. Delivery may revisit a
        # previously quota-held candidate from a different tab.
        if s.get("pending_page") or s["phase"] in {"tier_hold", "tier_discovery", "tier_next_page"}:
            plan["stream_return"] = {"phase": s["phase"], "jd_batch_stage": s["jd_batch_stage"],
                                     "pending_page": s.pop("pending_page", None)}
        else:
            if s["phase"] in {"decide", "judgment"}:
                s["phase"] = "queue"
            flow.park_source()
            plan["stream_return"] = {"phase": "tier_next_page", "jd_batch_stage": None,
                                     "pending_page": {"keyword": s["page"]["current_keyword"]}}
    plan["current_tier"] = candidate["tier"]
    s.update(phase="queue", jd_batch_stage="stream", queue=[job], jd_batch_reviews={job["jobId"]: candidate},
             next_index=1, current_index=0, jd_delivery_order=[1], processed=[], current_jd=None, decision=None)
    return True


def continue_stream(flow):
    s = flow.s
    s["cross_page"]["current_tier"] = None
    if s.get("drain_approved"):
        advance(flow)
    elif s.get("parallel"):
        from parallel_coordinator import _schedule
        _schedule(flow)
    elif not offer_stream(flow):
        s.update(s["cross_page"].pop("stream_return"), queue=[], current_jd=None, decision=None,
                 next_index=0, current_index=0)
        if s.get("pending_page") is None:
            s.pop("pending_page", None)
        if s["phase"] == "tier_hold" and s["jd_batch_stage"] != "coverage_hold":
            advance(flow)


def trigger(flow, kind, reason=None, *, check_only=False):
    """Persist this boundary before switching lists or replacing the live queue for a delivery wave."""
    state, plan = flow.s, flow.s["cross_page"]
    policy = plan["discovery_policy"]
    kw = state["page"]["current_keyword"]
    observed = dict(plan.get("condition_counts", {}).get(kw, {}))
    rule = policy.get("start_delivery_when") or {}
    if kind == "deliver" and (not rule or ("condition" in rule and not reason)):
        return False
    if kind == "switch":
        if source_query(kw, plan) is None or state["phase"] not in {"batch", "queue"}:
            return False
        if reason:
            if "switch_when" not in policy:
                return False
        elif "switch_after_no_new_top" not in policy or observed.get("no_new_top", 0) < policy["switch_after_no_new_top"]:
            return False
    ready = _ready_counts(state)
    if kind == "deliver":
        allowed = [plan["tiers"][0], *rule.get("fill_tiers", [])]
        # Excluding an intermediate tier from an early wave does not authorize
        # passing outstanding candidates in that tier to get to lower ones.
        for level, tier in enumerate(plan["tiers"]):
            if tier not in allowed and any(c["tier"] == tier and c["status"] not in {"confirmed", "previously_contacted", "contact_unverified"}
                                           for c in plan["candidates"].values()):
                allowed = [t for t in allowed if t in plan["tiers"][:level]]
                break
        if not sum(ready[t] for t in allowed):
            return False
        # A historical record may have arrived since staging. Count only candidates
        # that remain uncontacted when a threshold could actually be satisfied.
        needed = rule.get("top_ready_count")
        if "top_ready_percent" in rule:
            scaled = Decimal(str(rule["top_ready_percent"])) * state["round_target"] / 100
            needed = int(scaled.to_integral_value(rounding=ROUND_CEILING))
        # Once an authorized numeric wave ran short, gather enough reviewed
        # candidates to cover the remaining slots before starting another wave.
        remaining = None
        if needed is not None and plan.get("delivery_waves"):
            remaining = flow.target_progress()["remaining"]
        def enough():
            capacity = sum(ready[t] for t in allowed)
            return capacity > 0 and (needed is None or ready[allowed[0]] >= needed or
                                     (remaining is not None and remaining > 0 and capacity >= remaining))
        if not enough():
            return False
        jobs = plan["candidates"]
        previously_contacted = flow.ledger.delivery_blocks(state, (
            key for key, job in jobs.items() if job["status"] == "ready" and key not in plan["conflicts"]))
        for key in previously_contacted:
            ready[jobs[key]["tier"]] -= 1
        if not enough():
            return False
        if not flow.target_progress()["remaining"]:
            return False
    if check_only:
        return True
    page = state["page"]
    source_number = page.get("source_number", page.get("pages_processed"))
    incomplete = sum(row.get("page") == source_number and row.get("status") == "incomplete"
                     for row in state.get("jd_reviews", {}).values())
    loaded = len(state.get("seen_ids", []))
    if kind == "switch" and reason and not (observed or incomplete or loaded):
        return False
    event = {"action": kind, "keyword": kw, "reason": reason or "numeric_threshold",
             "counts": observed, "ready_by_tier": ready, "round_target": state["round_target"],
             "loaded_distinct_on_source": loaded, "incomplete_on_source": incomplete}
    if state["phase"] in {"batch", "queue"}:
        flow.park_source()
    plan.setdefault("condition_events", []).append(event)
    if kind == "deliver":
        plan["delivery_waves"] = plan.get("delivery_waves", 0) + 1
        plan["early_delivery"] = event
        advance(flow)
    else:
        plan.setdefault("deferred_keywords", {})[kw] = event
        state["phase"] = "tier_next_page" if next_source(state) is not None else "tier_discovery"
    return True


def break_discovery(flow):
    if at_review_boundary(flow.s):
        # A qualified pool can be contacted without spending another window on a new keyword.
        return trigger(flow, "deliver") or trigger(flow, "switch")
    return False


def operation_id(state, job_id):
    return f"{state['session_id']}/cross-page/{job_id}"


def review_source(state, job):
    retry = state.get("cross_page", {}).get("retry")
    if (not state.get("round_plan", {}).get("subagent_count") and retry and retry["job"]["jobId"] == job.get("jobId") and
            (retry["source_tab_id"], retry["source_url"]) == (job.get("source_tab_id"), job.get("source_url"))):
        return {**retry, "job": deepcopy(job)}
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
        def identity(item):
            job = item["job"]
            return (item["source_tab_id"], item["source_url"], display_name_key(job.get("title")),
                    display_name_key(job.get("company")))
        if not any(identity(item) == identity(observation) for item in sources):
            sources.append(observation)
    return key in plan["conflicts"]


def stage(flow, job, jd, decision, status):
    plan = flow.s["cross_page"]
    key = job["jobId"]
    note_screened(flow.s, key, new_top=(status == "approved" and decision.get("tier") == plan["tiers"][0]
                                        and key not in plan["conflicts"]))
    plan["unread"].pop(key, None)
    if decision["decision"] != "APPROVE":
        plan["candidates"].pop(key, None)
        return
    candidate = {**review_source(flow.s, job), "jd": deepcopy(jd), "decision": deepcopy(decision),
                 "status": "ready", "reason": "", "tier": decision["tier"], "priority": decision["priority"]}
    if status == "previously_contacted":
        candidate.update(status=status, reason="当前平台岗位详情显示已沟通，未尝试发送。")
    elif status == "duplicate":
        if key in flow.ledger.precontact_skips((key,), flow.s):
            candidate.update(status="previously_contacted", reason="发送前已有沟通。")
        else:
            candidate.update(status="unconfirmed", reason="本轮已处理或存在未决发送，保留原操作核账。")
    # Only a fresh, explicit individual review can restore a deferred candidate.
    if key in plan.get("refill_deferred", {}) and status == "approved":
        from job_review import current
        review = current(flow.s, key)
        if review and not review.get("completed"):
            del plan["refill_deferred"][key]
    plan["candidates"][key] = candidate

def skip(flow, job, status, detail):
    state, key = flow.s, job["jobId"]
    plan = state["cross_page"]
    if state["jd_batch_stage"] in {"immediate", "delivery", "stream"}:
        candidate = plan["candidates"].get(key)
        if candidate and candidate["status"] not in {"confirmed", "previously_contacted", "unconfirmed"}:
            if status == "duplicate" and key in flow.ledger.precontact_skips((key,), state):
                candidate.update(status="previously_contacted", reason="发送前已有沟通。")
            else:
                candidate.update(status="incomplete" if status == "incomplete" else "unconfirmed", reason=str(detail))
        elif not candidate and status == "incomplete":
            prior = state.get("jd_reviews", {}).get(key, {}).get("review_source")
            if prior:
                plan["unread"][key] = {**prior, "reason": str(detail)}
    elif status == "incomplete":
        plan["unread"][key] = {**review_source(state, job), "reason": str(detail)}
        if key in plan["candidates"]:
            plan["candidates"][key].update(status="incomplete", reason=str(detail))


def note_outcome(flow, row):
    state = flow.s
    if not enabled(state) or state.get("jd_batch_stage") not in {"immediate", "delivery", "stream"}:
        return
    candidate = state["cross_page"]["candidates"][row["jobId"]]
    status = "confirmed" if is_confirmed_delivery(row) else "unconfirmed"
    if preexisting_contact(row) and row["jobId"] in flow.ledger.precontact_skips((row["jobId"],), state):
        status = "previously_contacted"
    elif (row.get("receipt") or {}).get("evidence_kind") == "contact_state_unverified":
        status = "contact_unverified"
    candidate.update(status=status, reason=row.get("detail") or row["status"], operation_id=row["operation_id"])


def restore_precontact_skips(flow):
    """Older checkpoints counted pre-click skips among the receipt blockers."""
    state = flow.s
    plan = state.get("cross_page")
    if not plan or state.get("inflight") or state.get("phase") == "finished":
        return
    if not plan.get("platform_contact_state_migrated"):
        # Do not carry an old cross-batch eligibility verdict through resume.
        # Keep a valid review and reopen only these identifiable non-attempts.
        old = {key for key, c in plan.get("candidates", {}).items()
               if not c.get("operation_id") and c.get("jd") and c.get("decision")
               and c.get("status") in {"unconfirmed", "previously_contacted"}
               and (state.get("jd_reviews", {}).get(key) or {}).get("status") == "duplicate"}
        for key in old - flow.ledger.delivery_blocks(state, old):
            plan["candidates"][key].update(status="ready", reason="")
            state["jd_reviews"][key]["status"] = "approved"
        plan["platform_contact_state_migrated"] = True
    if plan.get("precontact_skips_checked"):
        return
    keys = (key for key, c in plan.get("candidates", {}).items() if c["status"] == "unconfirmed")
    skipped = flow.ledger.precontact_skips(keys, state)
    for key in skipped:
        plan["candidates"][key].update(status="previously_contacted", reason="发送前已有沟通。")
    if skipped:
        plan["blockers"] = [b for b in plan["blockers"]
                            if b.get("kind") != "unconfirmed" or b.get("jobId") not in skipped]
    plan["precontact_skips_checked"] = True


def _hold(state, blockers):
    state["cross_page"]["blockers"] = blockers
    state.update(phase="tier_hold", next_index=0, current_index=0, decision=None, current_jd=None)


def reserve_serial_replacement(state):
    """Refill the single discovery slot from a saved, stalled frontier at most once."""
    scope = state["cross_page"]
    if (not scope.get("recommendation_only") or state.get("parallel") or state.get("inflight")
            or state.get("drain_approved") or scope.get("early_delivery") or scope.get("retry")
            or scope.get("discovery_sealed") or state.get("target_met") or next_source(state) is not None):
        return False
    successors = scope.get("recommendation_successors", {})
    for source in scope.get("deferred_keywords", {}):
        if source in successors or source not in scope.get("parked_sources", {}):
            continue
        if (source in successors.values() and "recommendation_replacement_limit" not in scope
                and not scope.get("recommendation_global_gains", {}).get(source)):
            continue
        new = reserve_recommendation(scope, state.get("round_target") or state.get("daily_target"))
        if new is None:
            return False
        scope.setdefault("recommendation_successors", {})[source] = new
        state["phase"] = "tier_next_page"
        return True
    return False


def defer_source_coverage(flow, reason=None):
    """Park a bounded, unverified frontier without counting it as a completed source."""
    state = flow.s
    plan = state["cross_page"]
    keyword = state["page"]["current_keyword"]
    serial_feed = state["page"]["page_type"] == "recommend" and plan.get("recommendation_only") and not state.get("parallel")
    if not serial_feed and (state["page"]["page_type"] != "search" or not keyword):
        return False
    reason = reason or state["batch"].get("exhaust_reason") or "未取得明确的列表结束或空结果证据"
    event = {"action": "defer_coverage", "keyword": keyword, "reason": reason,
             "total_scrolls": state["batch"].get("total_scrolls", 0)}
    state["batch"].update(exhausted=False, exhaust_verified=False, exhaust_reason=reason)
    flow.park_source()
    plan.setdefault("condition_events", []).append(event)
    plan.setdefault("deferred_keywords", {})[keyword] = event
    plan["blockers"] = []
    state["phase"] = "tier_next_page" if next_source(state) is not None else "tier_discovery"
    if serial_feed:
        reserve_serial_replacement(state)
    return True


def resume_coverage(state):
    """Keep the collection cursor and cumulative scrolls, with a fresh bounded attempt."""
    batch = state["batch"]
    batch.update(exhausted=False, exhaust_reason="", exhaust_verified=False, stable=0)
    if state["page"]["page_type"] == "search" or state.get("cross_page", {}).get("recommendation_only"):
        batch["scroll_budget_start"] = batch.get("total_scrolls", 0)
    state.update(jd_batch_stage="collect_more", phase="batch")


def end_window(flow):
    """Finish a reviewed batch without releasing contacts while any source is open."""
    state = flow.s
    plan = state["cross_page"]
    retry = plan.pop("retry", None)
    if retry is not None:
        from job_review import restore_cursor
        saved = restore_cursor(flow)
        if state.get("parallel"):
            from parallel_coordinator import _schedule
            _schedule(flow)
            return
        if saved and not state.get("drain_approved") and saved.get("jd_batch_stage") == "stream":
            continue_stream(flow)
            return
        if (saved and not state.get("drain_approved") and saved["phase"] not in {"tier_hold", "tier_done"}
                and saved.get("jd_batch_stage") != "delivery"):
            # Keep the other source's work and decisions. Its own binding is rechecked on entry.
            key = retry["job"]["jobId"]
            if any(item["jobId"] == key for item in state["queue"]):
                candidate = plan["candidates"].get(key)
                fresh = candidate or {"status": state["jd_reviews"][key]["status"]}
                state["jd_batch_reviews"][key] = fresh
                if saved.get("jd_batch_stage") == "immediate" and state["queue"][state["next_index"] - 1]["jobId"] == key:
                    if not candidate or candidate["status"] != "ready" or not candidate["decision"].get("immediate_match"):
                        state.update(phase="queue", jd_batch_stage="review")
                    else:
                        state["phase"] = "queue"
            state.update(current_jd=None, decision=None)
            if state["phase"] in {"judgment", "decide"}:
                state["phase"] = "queue"
            if offer_stream(flow):
                return
            if state["phase"] == "queue" and state.get("jd_batch_stage") == "review":
                from full_jd import advance as advance_review
                advance_review(flow)
            return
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
        defer_source_coverage(flow)
        return
    flow.end_page()
    if plan.get("recommendation_only") and not state.get("parallel"):
        plan.setdefault("recommendation_seen_ids", {})[keyword] = list(state.get("seen_ids", ()))
    if keyword not in plan["finished_pages"]:
        plan["finished_pages"].append(keyword)
    if next_source(state) is not None:
        state["phase"] = "tier_next_page"
        return
    if (adaptive(state) and plan.get("recommendation_only") and not plan.get("deferred_keywords")
            and set(plan["finished_pages"]) == set(_sources(plan))):
        plan["discovery_sealed"] = True
    if plan.get("deferred_keywords") or (adaptive(state) and not plan["discovery_sealed"]):
        state["phase"] = "tier_discovery"
        return
    advance(flow)


def advance(flow):
    """Offer only the highest uncleared tier; every lower tier stays unselected."""
    state = flow.s
    plan = state["cross_page"]
    if state.get("inflight") or state.get("phase") == "halted":
        return
    if state.get("drain_approved"):
        from round_lifecycle import advance_approved
        return advance_approved(flow)
    confirmed = flow.ledger.confirmed_job_ids(state)
    pending_by_tier = {tier: [] for tier in plan["tiers"]}
    for key, candidate in plan["candidates"].items():
        if key in confirmed:
            candidate.update(status="confirmed", reason="")
        elif (candidate["status"] not in {"confirmed", "previously_contacted", "contact_unverified"}
              and key not in plan.get("refill_deferred", {})):
            pending_by_tier[candidate["tier"]].append(candidate)
    if not flow.target_progress()["remaining"]:
        state.update(phase="tier_done", jd_batch_stage="done", next_index=0)
        plan["blockers"] = []
        return
    early = plan.get("early_delivery")
    if not early and (set(plan["finished_pages"]) != set(_sources(plan)) or plan.get("parked_sources")
            or (adaptive(state) and not plan["discovery_sealed"])):
        return
    unknown = [{"kind": "review", "jobId": item.get("jobId"), "reason": item["reason"]}
               for item in state.get("jd_reviews", {}).values()
               if item["status"] == "incomplete" and item.get("jobId") not in plan["candidates"]
               and item.get("jobId") not in plan["conflicts"]]
    unknown.extend({"kind": "identity_conflict", "jobId": key, "reason": "不同来源的相同岗位 ID 对应冲突的身份或审核资料。",
                    "sources": [s["source_url"] for s in sources]} for key, sources in plan["conflicts"].items())
    plan.update(blockers=[], current_tier=None)
    allowed = ([plan["tiers"][0], *plan["discovery_policy"]["start_delivery_when"].get("fill_tiers", [])]
               if early else plan["tiers"])
    quota = quota_snapshot(flow)
    quota_holds = []
    local_holds = []
    for tier in plan["tiers"]:
        pending = pending_by_tier[tier]
        if tier not in allowed:
            if pending:
                # Reopen discovery before crossing an uncleared intervening tier
                # which the caller has not authorized for early delivery.
                break
            continue
        if not pending and not unknown:
            continue
        plan["current_tier"] = tier
        eligible = [c for c in pending if c["status"] == "ready" and c["job"]["jobId"] not in plan["conflicts"]]
        if eligible and not quota_allows(flow, tier, quota):
            reason = "当前固定配额无可用额度。" if plan.get("static_quota") else "待本轮确认送达占比允许此档。"
            quota_holds.extend({"kind": "quota", "jobId": c["job"]["jobId"], "reason": reason}
                               for c in eligible)
            continue
        rank = (lambda c: (c["priority"], c["job"]["jobId"])) if state.get("parallel") else (lambda c: c["priority"])
        candidate = min(eligible, key=rank, default=None)
        if candidate is not None:
            # The operation ID is keyed by job, independent of this transient queue index.
            state.update(phase="queue", jd_batch_stage="delivery", queue=[candidate["job"]],
                         jd_batch_reviews={candidate["job"]["jobId"]: candidate}, processed=[],
                         next_index=1, current_index=0, jd_delivery_order=[1], current_jd=None, decision=None)
            return
        blockers = [{"kind": c["status"], "jobId": c["job"]["jobId"], "reason": c["reason"],
                     "operation_id": c.get("operation_id")} for c in pending if c["job"]["jobId"] not in plan["conflicts"]]
        if early and all(row.get("jobId") for row in unknown) and all(row["kind"] == "incomplete" for row in blockers):
            # These are identifiable, uncontacted jobs. Keep them for their own
            # rechecks while offering other expressly authorized fill tiers.
            local_holds.extend(blockers)
            continue
        _hold(state, unknown + local_holds + blockers)
        return
    if early and (unknown or local_holds):
        _hold(state, unknown + local_holds + quota_holds)
        return
    if quota_holds and not early:
        _hold(state, quota_holds + unknown)
        return
    if early:
        del plan["early_delivery"]
        plan["current_tier"] = None
        state.update(phase="tier_next_page" if next_source(state) is not None else "tier_discovery",
                     jd_batch_stage="done", next_index=0, current_index=0, current_jd=None, decision=None)
        if state.get("parallel"):
            from parallel_coordinator import _work
            state["phase"] = "parallel_discovery" if _work(state) else "parallel_wait"
        return
    state.update(phase="tier_done", jd_batch_stage="done", next_index=0, current_index=0, decision=None, current_jd=None)


def retryable_reviews(state):
    plan = state["cross_page"]
    return [item for item in plan["blockers"] if item.get("jobId") and
            (item["kind"] in {"identity_conflict", "incomplete"} or item["jobId"] in plan["unread"])]


def recheck_conflict(flow, key):
    state = flow.s
    plan = state["cross_page"]
    sources = plan["conflicts"][key]
    evidence = []
    verified = []
    def deferred(reason, code="job_identity_unverified"):
        if state.get("round_plan", {}).get("subagent_count"):
            plan["unread"][key] = dict(sources[0], reason=reason, retry_deferred=code)
        return reason

    # A stale name on the first source is not authoritative. Each live source
    # must match a previously observed identity for this ID and agree on the JD.
    for source in sources:
        job = source["job"]
        try:
            flow.restore_candidate_source(source)
            try:
                jd = flow.browser().read_complete(job)
            except BrowserError as exc:
                if exc.code != "job_identity_unverified":
                    raise
                # Retry only with new visible evidence on the same ID. A new name
                # must match another identity we actually recorded for this job.
                mounted = flow.browser().align_card({"jobId": key})
                if not isinstance(mounted, dict) or mounted.get("jobId") != key:
                    return deferred(str(exc), exc.code)
                names = tuple(display_name_key(mounted.get(k)) for k in ("title", "company"))
                known = {tuple(display_name_key(row["job"].get(k)) for k in ("title", "company")) for row in sources}
                if not all(names) or names not in known or names == tuple(display_name_key(job.get(k)) for k in ("title", "company")):
                    return deferred(str(exc), exc.code)
                job = dict(job, title=mounted["title"], company=mounted["company"])
                jd = flow.browser().read_complete(job)
        except BrowserError as exc:
            if exc.code in {"incomplete_jd", "job_identity_unverified", "stale_job", "stale_page", "empty_list",
                            "wrong_landing", "page_filter_unverified", "page_timeout"}:
                return deferred(str(exc), exc.code)
            raise
        verified.append(dict(source, job=job))
        evidence.append(dict(jd, salary=jd.get("salary_decrypted") or jd.get("salary")))
    if any(not same_reviewed_job(evidence[0], item) for item in evidence[1:]):
        return deferred("各来源重新读取的岗位、账号、职责或审核字段仍不一致。")
    del plan["conflicts"][key]
    plan["candidates"].pop(key, None)
    plan["unread"][key] = verified[0]
    state.setdefault("jd_reviews", {}).setdefault(key, {"jobId": key}).update(
        status="incomplete", reason="各来源身份已复核，等待按当前完整 JD 重审。")
    return None


def resume(flow):
    """Retry an incomplete read or refresh actual receipts; never waive a coverage or receipt hold."""
    state = flow.s
    plan = state["cross_page"]
    if state.get("phase") != "tier_hold":
        return
    if state.get("jd_batch_stage") == "coverage_hold":
        if not defer_source_coverage(flow):
            resume_coverage(state)
            plan["blockers"] = []
        return
    advance(flow)
    if state["phase"] != "tier_hold":
        return
    blockers = retryable_reviews(state)
    job_id = getattr(getattr(flow, "args", None), "job_id", None)
    if job_id:
        blockers = [item for item in blockers if item["jobId"] == job_id]
        if not blockers:
            raise ValueError("指定岗位不在当前可重核的受阻清单中。")
    for blocker in blockers:
        key = blocker.get("jobId")
        source = plan["unread"].get(key)
        if not job_id and (source or {}).get("retry_deferred"):
            continue
        if blocker["kind"] == "identity_conflict":
            reason = recheck_conflict(flow, key)
            if reason:
                blocker["reason"] = reason
                continue
            source = plan["unread"][key]
        if not source and blocker["kind"] == "incomplete":
            source = plan["candidates"].get(key)
        if source:
            from job_review import queue_retry
            queue_retry(state, source)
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
    flow.sync_receipt_streak()
    if not is_confirmed_delivery(reviewed):
        candidate["reason"] = reviewed["detail"]
    flow.log("manual_review", jobId=args.job_id, outcome=args.outcome)
    advance(flow)
    flow.save()
    return {"status": args.outcome, "next": flow.next_step(), "report": flow.report(), **flow.target_progress()}


def _source_results(state):
    """Attribute each current JD verdict and tier match to its verified review source once."""
    plan = state["cross_page"]
    opened = _opened_sources(state)
    # Older rows have no review_source. Attribute them only to a unique tab or URL.
    by_url = {}
    tabs = state.get("source_tabs", {})
    for source in tabs.values():
        by_url.setdefault(source["url"], set()).add(source.get("keyword") or "")
    rows = {kw: {"keyword": kw, "reviewed": 0, "incomplete": 0, "tier_matches": dict.fromkeys(plan["tiers"], 0)}
            for kw in _sources(plan) if kw in opened}
    if state.get("round_plan", {}).get("card_exclusions"):
        for row in rows.values():
            row["card_excluded"] = 0
        for observation in state.get("card_exclusions", {}).values():
            if observation["keyword"] in rows:
                rows[observation["keyword"]]["card_excluded"] += 1
    for key, review in state.get("jd_reviews", {}).items():
        candidate = plan["candidates"].get(key) or {}
        origin = review.get("review_source") or plan["unread"].get(key) or candidate
        if not origin:
            origin = tabs.get(str(review.get("source_tab_id"))) or {}
            if origin.get("url") != review.get("source_url"):
                origin = {}
        keyword = origin.get("keyword") or ""
        if not origin:
            fallback = by_url.get(review.get("source_url"), set())
            if len(fallback) != 1:
                continue
            keyword = next(iter(fallback))
        if keyword not in rows:
            continue
        row = rows[keyword]
        if review["status"] == "incomplete" or key in plan["conflicts"]:
            row["incomplete"] += 1
        else:
            row["reviewed"] += 1
            if candidate:
                row["tier_matches"][candidate["tier"]] += 1
    return list(rows.values())


def summary(state):
    plan = state["cross_page"]
    results = []
    for tier in plan["tiers"]:
        group = [c for c in plan["candidates"].values() if c["tier"] == tier]
        results.append({"tier": tier, "eligible": sum(c["status"] not in {"previously_contacted","contact_unverified"} for c in group),
                        "confirmed": sum(c["status"] == "confirmed" for c in group)})
    info = {"tiers": results, "current_tier": plan["current_tier"], "finished_pages": plan["finished_pages"],
            "planned_keywords": plan["keywords"], "blockers": plan["blockers"],
            "source_strategy": plan.get("source_strategy", "fixed"),
            "include_recommendation": plan.get("include_recommendation", True)}
    if plan.get("recommendation_only") and not state.get("parallel"):
        from insights import recommendation_rotation
        info["recommendation_rotation"] = recommendation_rotation(state)
    if plan.get("refill_deferred"):
        info["refill_deferred_job_ids"] = sorted(plan["refill_deferred"])
    for key in ("immediate_tiers", "confirmed_share", "static_quota"):
        if key in plan:
            info[key] = plan[key]
    if adaptive(state) or plan.get("deferred_keywords"):
        exclude = None
        if (state.get("target_page") and state.get("phase") in {"confirm", "batch", "build", "queue", "judgment", "decide"}
                and not plan.get("discovery_sealed")):
            exclude = state["page"]["current_keyword"]
        info.update(pending_keywords=pending_keywords(state), next_source=next_source(state, exclude=exclude),
                    parked_sources=list(plan.get("parked_sources", {})),
                    source_results=_source_results(state))
    if adaptive(state):
        info["discovery_sealed"] = plan["discovery_sealed"]
    if plan.get("discovery_policy") or plan.get("condition_events"):
        info.update(condition_counts=plan.get("condition_counts", {}), condition_events=plan.get("condition_events", []),
                    ready_by_tier=_ready_counts(state), early_delivery=plan.get("early_delivery"),
                    deferred_keywords=list(plan.get("deferred_keywords", {})),
                    unfinished_sources=[{"keyword": kw, "phase": snap.get("phase", "batch"),
                                         "reason": plan.get("deferred_keywords", {}).get(kw, {}).get("reason", ""),
                                         "pending_job_ids": [j["jobId"] for j in snap["progress"]["queue"]
                                            if j["jobId"] not in snap["progress"]["jd_batch_reviews"]]}
                                        for kw, snap in plan.get("parked_sources", {}).items()])
    return info
