"""Merge a follow-up into this task under the coordinator lock; never change historical receipts."""
from copy import deepcopy
import json
from pathlib import Path

from policy import normalize_profile
from round_plan import _unique_object, recommendation_replacements_used, validate_round_plan
from storage import load_run_profile, now, read_json, recheckable_profile_stop, write_json
import tiers


def _merge(base, patch):
    value = deepcopy(base)
    for key, item in patch.items():
        if item is None:
            value.pop(key, None)
        elif isinstance(item, dict):
            value[key] = _merge(value[key] if isinstance(value.get(key), dict) else {}, item)
        else:
            value[key] = deepcopy(item)
    return value


def _round(s):
    return s.get("round_id") or s.get("session_id")


def verified_origin(state, key, source):
    if not source:
        return None
    job = source.get("job") or {}
    binding = state.get("source_tabs", {}).get(str(source.get("source_tab_id"))) or {}
    if (job.get("jobId") != key or not job.get("title") or not job.get("company")
            or not state.get("account_name") or not state.get("bridge_session")
            or source.get("bridge_session") != state["bridge_session"] or source.get("account_name") != state["account_name"]
            or not binding or binding.get("session") != state["bridge_session"]
            or (binding.get("keyword") or "") != (source.get("keyword") or "")
            or not (binding.get("url") == source.get("source_url") == job.get("source_url"))
            or not (binding.get("tab_id") == source.get("source_tab_id") == job.get("source_tab_id"))):
        return None
    return dict(source=source, binding=binding, revision=state.get("requirement_revision", 0))


def archived_reviews(flow, job_id=None):
    """Find prior decision evidence, scoped to this round, browser session and account."""
    from workflow import digest
    state = flow.s
    task = _round(state)
    if not task or not state.get("account_name") or not state.get("bridge_session"):
        return {}
    directory = flow.root / "round_revisions" / digest(task)[:24]
    found = {}
    for version in range(state.get("requirement_revision", 0), 0, -1):
        snapshot = read_json(directory / f"prior-to-{version}.json") or {}
        if (_round(snapshot) != task or any(snapshot.get(k) != state.get(k)
                for k in ("session_id", "account_name", "bridge_session"))):
            continue
        scope = snapshot.get("cross_page", {})
        reviews = snapshot.get("jd_reviews", {})
        cards = snapshot.get("card_exclusions", {})
        # Older single-list versions retained the card in the batch, not in the decision row.
        observed = {job["jobId"]: job for job in (*snapshot.get("window", ()), *snapshot.get("queue", ()))
                    if isinstance(job, dict) and job.get("jobId")}
        keys = [job_id] if job_id else dict.fromkeys([*reviews, *cards, *scope.get("unread", {})])
        for key in keys:
            if key in found:
                continue
            row = reviews.get(key) or cards.get(key) or {}
            source = (row.get("review_source") or scope.get("unread", {}).get(key)
                      or scope.get("candidates", {}).get(key))
            if not source and row and key in observed:
                job = observed[key]
                binding = snapshot.get("source_tabs", {}).get(str(job.get("source_tab_id"))) or {}
                if (binding and row.get("source_tab_id") == job.get("source_tab_id")
                        and row.get("source_url") == job.get("source_url")
                        and row.get("title") == job.get("title") and row.get("company") == job.get("company")):
                    from round_plan import source_query
                    kw = binding.get("keyword") or ""
                    source = dict(job=job, keyword=kw, source_tab_id=binding["tab_id"], source_url=binding["url"],
                                  bridge_session=binding["session"], account_name=snapshot["account_name"],
                                  page_type="search" if source_query(kw, snapshot.get("round_plan", {})) else "recommend")
            proof = verified_origin(snapshot, key, source)
            if proof:
                found[key] = dict(proof, status=row.get("status", "incomplete"), reason=row.get("reason", ""))
        if job_id in found:
            break
    return found


def status(flow):
    s = flow.s
    pending = s.get("pending_revision", {})
    version = s.get("requirement_revision", 0)
    out = {"revision_round_id": _round(s), "requirement_revision": version,
            "latest_requirement_revision": pending.get("version", version),
            "pending_revision": ({"version": pending["version"], **waiting(flow)} if pending else None)}
    if getattr(flow.args, "archived_reviews", False):
        history = archived_reviews(flow, getattr(flow.args, "job_id", None))
        blocked = flow.ledger.delivery_blocks(s, history)
        out["archived_reviews"] = {key: dict(jobId=key, title=row["source"]["job"]["title"],
                company=row["source"]["job"]["company"], revision=row["revision"], status=row["status"],
                reason=row["reason"], recorded_send_blocks_contact=key in blocked,
                current_status=(s.get("jd_reviews", {}).get(key) or {}).get("status"))
                for key, row in history.items()}
    if s.get("pending_archive_rechecks"):
        out["pending_archive_rechecks"] = {key: item.get("issue") or {"status": "awaiting_verified_source"}
                                          for key, item in s["pending_archive_rechecks"].items()}
    return out


def _hard_stop(flow):
    s = flow.s
    marker = read_json(flow.root / "batch_delivery_stop.json") or {}
    pool = s.get("parallel", {})
    stops = [marker, s.get("revision_cleanup_incident") or {}, s.get("serial_safety_incident") or {}, pool.get("safety_error") or {},
             *pool.get("safety_incidents", [])]
    if s.get("phase") in {"halted", "finished"} and (s.get("stop_manual") or s.get("stop_reason") == "daily_limit"):
        stops.append({"code": s.get("stop_reason"), "detail": s.get("stop_detail"), "at": s.get("stop_at")})
    stops = [stop for stop in stops if stop.get("code") and not recheckable_profile_stop(stop["code"], stop.get("detail"))]
    for stop in stops:
        if stop["code"] == "daily_limit" and str(stop.get("at") or s.get("date") or "")[:10] >= now().date().isoformat():
            return stop
    return stops[0] if stops else None


def _outstanding(flow):
    if flow.s.get("round_id"):
        return flow.ledger.unresolved_round_attempts(flow.s["round_id"])
    session_id = flow.s.get("session_id")
    return flow.ledger.unresolved_attempts(session_id=session_id) if session_id else []


def waiting(flow):
    s = flow.s
    if s.get("subagent_wave"):
        return {"next": "subagent-cancel --reason", "detail": "撤回旧要求的工单后继续本轮修订。"}
    if s.get("inflight") or _outstanding(flow):
        return {"next": "reconcile", "detail": "先核实原投递回执，修订已保存在同轮断点。"}
    hard = _hard_stop(flow)
    if hard:
        return {"code": hard["code"], "detail": hard.get("detail"), "next": "人工处理后 init --ack-risk"}
    return {"next": "resume", "detail": "继续本轮并启用已保存的修订。"}


def _current_profile(flow):
    from workflow import digest
    s = flow.s
    if s.get("effective_profile") is not None:
        current = s["effective_profile"]
    else:
        binding = dict(s.get("profile_binding") or flow.binding)
        current = load_run_profile(binding)
    if digest(current) != s.get("profile_hash"):
        raise ValueError("无法核实本轮原画像。请先恢复已确认的画像文件，再提交增量修订。")
    return current


def _request(flow):
    from workflow import digest
    s = flow.s
    path = flow.args.revision_file
    if not path:
        raise ValueError("请指定 --revision-file。")
    obj = json.loads(Path(path).read_text(encoding="utf-8-sig"), object_pairs_hook=_unique_object)
    changes = {"profile", "plan", "round_target"}
    if (not isinstance(obj, dict) or set(obj) - changes - {"round_id", "base_revision"}
            or not set(obj) & changes or not _round(s) or obj.get("round_id") != _round(s)):
        raise ValueError("修订须指定当前 round_id、base_revision 及需修改的 profile、plan 或 round_target。")
    base = obj.get("base_revision")
    if type(base) is not int or base < 0:
        raise ValueError("base_revision 须为当前要求的版本号。")
    key = digest(obj)
    pending = s.get("pending_revision") or {}
    applied = s.get("requirement_revision", 0)
    latest = pending.get("version", applied)
    known = dict(s.get("revision_digests", {}), **pending.get("digests", {}))
    if base != latest:
        if known.get(str(base + 1)) != key:
            raise ValueError("修订版本冲突。请按 status.latest_requirement_revision 合并最新要求。")
        return
    plan = deepcopy(s.get("round_plan", {}))
    if s.get("cross_page") and "cross_page_priority" in plan:
        plan["cross_page_priority"]["keywords"] = list(s["cross_page"]["keywords"])
    profile = _current_profile(flow)
    for field in ("plan", "profile"):
        if field in obj and not isinstance(obj[field], dict):
            raise ValueError(f"{field} 修订须为 JSON 对象。")
    plan_patch = obj.get("plan", {})
    merged = _merge(pending.get("plan", plan), plan_patch)
    if "subagent_count" in plan_patch and "parallel_pages" not in plan_patch:
        merged.pop("parallel_pages", None)
    scope_patch = plan_patch.get("cross_page_priority") or {}
    scope = merged.get("cross_page_priority") or {}
    if (isinstance(scope, dict) and isinstance(scope_patch, dict)
            and scope_patch.get("recommendation_only") is False and "recommendation_replacement_limit" not in scope_patch):
        scope.pop("recommendation_replacement_limit", None)
    if isinstance(scope, dict) and isinstance(scope_patch, dict) and scope.get("recommendation_only"):
        if "subagent_count" in plan_patch or "parallel_pages" in plan_patch:
            if "recommendation_pages" not in scope_patch:
                scope.pop("recommendation_pages", None)
        if scope_patch.get("recommendation_only") is True:
            for key in ("keywords", "switch_when", "switch_after_no_new_top", "switch_count_basis", "include_recommendation"):
                if key not in scope_patch:
                    scope.pop(key, None)
    merged = validate_round_plan(merged)
    if merged.get("execution_owner") != plan.get("execution_owner"):
        raise ValueError("同轮修订不能启用、取消或替换单一执行角色。")
    fixed = plan.get("cross_page_priority", {}).get("static_quota")
    new_fixed = merged.get("cross_page_priority", {}).get("static_quota")
    if fixed != new_fixed or fixed and "round_target" in obj and obj["round_target"] not in (0, s.get("round_target")):
        raise ValueError("固定配额与开局目标绑定；同轮不可改基数、结转或各档上限。")
    revised = normalize_profile(_merge(pending.get("profile", profile), obj.get("profile", {})))
    for anchor in ("session_name", "user_name"):
        if profile.get(anchor) != revised.get(anchor):
            raise ValueError("同轮修订不能替换账号或浏览器会话身份。")
    goal = obj.get("round_target", pending.get("round_target", s.get("round_target")))
    if "round_target" in obj and (type(goal) is not int or goal < 0):
        raise ValueError("round_target 须为本轮确认送达目标非负整数。")
    if goal is None and (revised.get("daily_target") is None or merged.get("cross_page_priority")):
        raise ValueError("请指定有效 round_target 或单页累计目标。")
    version = base + 1
    # Compare the final requirements with the live checkpoint. Changes superseded
    # while a receipt or an active worker blocks revision need no duplicate review.
    # A replacement budget controls discovery scheduling, not the meaning of a JD.
    def review_plan(value):
        if "cross_page_priority" not in value:
            return value
        omit = {"recommendation_replacement_limit": None}
        if s.get("drain_approved"):
            omit.update(immediate_tiers=None, confirmed_share=None)
        return _merge(value, {"cross_page_priority": omit})
    rediscover = review_plan(merged) != review_plan(plan) or revised != (profile | {"daily_target": revised["daily_target"]})
    pool = s.get("parallel", {})
    rebound_workers = revised != profile and (pool.get("registered_agents") or pool.get("agents"))
    s["pending_revision"] = dict(version=version, plan=merged, profile=revised, round_target=goal,
        retire_agents=bool(pending.get("retire_agents") or s.get("subagent_wave") or rebound_workers),
        groups_changed=profile.get("direction_groups") != revised.get("direction_groups"),
        rediscover=rediscover,
        digests={**pending.get("digests", {}), str(version): key})
    flow.cp.save(refresh_views=False)


def _bind(flow, path, effective):
    from workflow import digest
    write_json(path, effective)
    binding = dict(flow.s.get("profile_binding") or flow.binding)
    binding.update(profile_path=str(path), profile_source="round_revision", location_mode_override=None,
                   override_profile_sha256=None)
    profile = load_run_profile(binding)
    if digest(profile) != digest(effective):
        raise ValueError("本轮修订画像写入后的有效配置发生变化。")
    flow.profile_path, flow.profile, flow.binding = path, profile, binding
    return binding


def _apply(flow):
    from workflow import digest, fresh_state
    s = flow.s
    task = _round(s)
    pending = s["pending_revision"]
    version = pending["version"]
    directory = flow.root / "round_revisions" / digest(task)[:24]
    effective, plan, target = pending["profile"], pending["plan"], pending["round_target"]
    path = directory / f"profile-{version}.json"
    # Archive private evidence before replacing decision authority. The checkpoint
    # remains fenced until the new binding, queue and revision are saved together.
    historical = directory / f"prior-to-{version}.json"
    write_json(historical, {k: v for k, v in s.items() if k != "pending_revision"})
    binding = _bind(flow, path, effective)
    if not pending["rediscover"] and tiers.enabled(s):
        scope = plan["cross_page_priority"]
        s["round_plan"] = plan
        for name in ("recommendation_replacement_limit", "immediate_tiers", "confirmed_share"):
            if name in scope:
                s["cross_page"][name] = scope[name]
            else:
                s["cross_page"].pop(name, None)
    if pending["rediscover"]:
        fresh = fresh_state(effective, digest(effective), effective.get("direction_groups") or {})
        for name in ("round_id", "round_target", "session_id", "bridge_session", "account_name", "started_at",
                     "results", "direction_makeup", "total_scrolls_all", "total_batches_all", "total_new_all",
                     "unknown_streak", "selector_streak", "source_tabs", "revision_digests", "legacy_round_confirmed", "retained_tab_ids",
                     "execution_grant", "execution_audits", "static_quota_carried"):
            if name in s:
                fresh[name] = s[name]
        # Keep job-scoped user criteria across round amendments; reviews must be renewed.
        if s.get("job_requirements"):
            fresh["job_requirements"] = {key: {k: v for k, v in value.items() if k != "completed"}
                                         for key, value in s["job_requirements"].items()}
        if s.get("pending_archive_rechecks"):
            fresh["pending_archive_rechecks"] = deepcopy(s["pending_archive_rechecks"])
        if "round_discovered_ids" in s or "recommendation_pages" in plan.get("cross_page_priority", {}):
            fresh["round_discovered_ids"] = tiers.observed_ids(s)
        if not pending.get("groups_changed"):
            fresh["page"]["direction_groups"] = deepcopy(s["page"].get("direction_groups") or {})
        fresh["page"]["evolved_keywords"] = list(s["page"].get("evolved_keywords", []))
        # A stored identity conflict is evidence about a job ID, independent of user preferences.
        conflicts = deepcopy(s.get("held_identity_sources", {}))
        conflicts.update(s.get("cross_page", {}).get("conflicts", {}))
        protected = {src.get("source_tab_id") for sources in conflicts.values() for src in sources}
        old_sources = fresh.pop("source_tabs", {})
        # Only dispose of proven task-owned tabs; preserve every original disputed binding.
        retired = dict(s.get("superseded_source_tabs", {}))
        for key, src in old_sources.items():
            if (src.get("keyword") or "").startswith("@recommend/"):
                src = dict(src, source_kind="recommend" if flow.binding_query(src["keyword"], src) is None else "search")
            if src.get("tab_id") in protected:
                fresh.setdefault("source_tabs", {})[key] = src
            elif (not src.get("borrowed") and not src.get("released") and s.get("round_id")
                  and src.get("created_in_round") == s["round_id"] and src.get("session") == s["bridge_session"]):
                retired[key] = src
        if retired:
            fresh["superseded_source_tabs"] = retired
        if plan:
            fresh["round_plan"] = plan
        scope = plan.get("cross_page_priority")
        # A criteria revision starts fresh source cursors. Earlier replacement
        # attempts still count against this round's allowance across review epochs.
        old_cross = s.get("cross_page") or {}
        spent = s.get("prior_recommendation_replacements", 0) + recommendation_replacements_used(old_cross)
        if scope:
            cross = fresh["cross_page"] = tiers.from_scope(scope)
            if spent:
                cross["prior_recommendation_replacements"] = spent
            if conflicts:
                cross["conflicts"] = conflicts
                fresh["jd_reviews"] = {key: {"jobId": key, "status": "incomplete", "code": "job_identity_unverified",
                    "reason": "原来源记录的岗位身份冲突仍待核实。", "review_source": sources[0]}
                    for key, sources in conflicts.items() if sources}
        else:
            if conflicts:
                fresh["held_identity_sources"] = conflicts
            if spent:
                fresh["prior_recommendation_replacements"] = spent
        if s.get("drain_approved"):
            # Fresh criteria invalidate old approvals. Keep the named shortlist and its
            # sources for individual re-review; the user already closed discovery.
            from round_lifecycle import preserve_shortlist
            preserve_shortlist(s, fresh)
        fresh["review_epoch"] = version
        s.clear()
        s.update(fresh)
    if pending.get("retire_agents") and s.get("parallel"):
        from subagent_coordinator import retire_roster
        retire_roster(s["parallel"])
    if pending.get("retire_agents"):
        s["subagent_pool_revision"] = version
    if target is not None:
        if not s.get("round_id"):
            s.update(round_id=task, legacy_round_confirmed=flow.ledger.confirmed_legacy_session(task))
        s["round_target"] = target
    if s.get("phase") == "tier_discovery" and tiers.enabled(s) and not pending["rediscover"]:
        tiers.reserve_serial_replacement(s)
    s.update(requirement_revision=version, revision_profile_path=str(path), profile_binding=dict(binding),
             effective_profile=effective, profile_hash=digest(effective), daily_target=effective["daily_target"],
             revision_digests={**s.get("revision_digests", {}), **pending["digests"]})
    s.pop("pending_revision", None)
    if not flow.target_progress()["remaining"]:
        if s["phase"] not in {"halted", "finished"}:
            s["halted_from"] = s["phase"]
        s.update(phase="halted", stop_reason="target_reached", stop_manual=False,
                 stop_label="已达当前目标", stop_detail="已确认送达数量已达修订后的目标。",
                 stop_at=now().isoformat(), target_met=True)
    elif s.get("target_met") or s["phase"] == "finished":
        phase = s.get("halted_from") or "opening"
        s.update(phase=phase, target_met=False, stop_reason="", stop_manual=False, stop_label="",
                 stop_detail="", stop_at="", halted_from="", stop_config=None)
        if s.get("drain_approved"):
            from round_lifecycle import advance_approved
            advance_approved(flow)
        elif tiers.enabled(s) and (phase == "tier_done" or s["cross_page"].get("early_delivery")):
            tiers.advance(flow)
    if s.get("drain_approved") and s["phase"] != "halted":
        from round_lifecycle import advance_approved
        advance_approved(flow)
    flow.save()
    flow.log("round_revised", round_id=task, revision=version, criteria_rechecked=pending["rediscover"],
             profile_sha256=binding.get("profile_sha256"))
    return dict(phase=s["phase"], next=flow.next_step(), **status(flow), **flow.target_progress())


def _ack(flow):
    """Recheck the original restricted surface before replacing any bindings."""
    s = flow.s
    hard = _hard_stop(flow)
    if not hard:
        return
    if hard["code"] == "daily_limit":
        at = str(hard.get("at") or s.get("stop_at") or s.get("date") or "")[:10]
        if at >= now().date().isoformat():
            return
    flow.profile = _current_profile(flow)
    import parallel_coordinator
    checked = parallel_coordinator.recheck_safety(flow)
    incident = s.get("revision_cleanup_incident")
    if incident:
        from parallel_lanes import recheck_lane_safety
        target = incident["source"]
        lane = {"target": target, "keyword": target.get("keyword") or ""}
        if incident.get("incident_tab"):
            lane["incident_tab"] = incident["incident_tab"]
        checked = recheck_lane_safety(lane, profile=flow.profile, plan=s.get("round_plan", {}), filters=target.get("applied_filters", []),
                        account=s.get("account_name"), session=s["bridge_session"], round_id=s.get("round_id"),
                        daemon_url=flow.args.daemon_url, incident_code=incident["code"]) or checked
    if not checked and hard["code"] in {"risk_control", "auth_fail", "comm_limit", "daily_limit", "account_mismatch"}:
        if flow.recheck_serial_incident(hard):
            return
    elif not checked:
        observed = flow.check_current_page()
        if not observed.get("user") or (s.get("account_name") and observed["user"] != s["account_name"]):
            raise ValueError("原页面账号仍未核实，保留暂停及本轮修订。")
    marker = flow.root / "batch_delivery_stop.json"
    marker.unlink(missing_ok=True)
    s.pop("revision_cleanup_incident", None)
    s.pop("serial_safety_incident", None)
    s.update(phase=s.get("halted_from") or s["phase"], stop_manual=False, stop_reason="",
             stop_label="", stop_detail="", stop_at="", halted_from="", stop_config=None)
    flow.cp.save(refresh_views=False)


def route(flow):
    s, step = flow.s, flow.args.step
    if step == "revise-round":
        _request(flow)
    if not s.get("pending_revision"):
        if s.get("revision_cleanup_incident") and step not in {"status", "cache", "rule-stats", "plan-status", "rules", "reconcile"}:
            if step == "init" and flow.args.ack_risk:
                _ack(flow)
            if s.get("revision_cleanup_incident"):
                return waiting(flow)
        if step == "revise-round":
            return dict(next=flow.next_step(), **status(flow), **flow.target_progress())
        return None
    if step in {"status", "plan-status", "cache", "rule-stats", "subagent-cancel", "subagent-inbox", "reconcile"}:
        return None
    if s.get("subagent_wave"):
        # Fence old leases even across a crash between request persistence and cancellation.
        import subagent_worker
        subagent_worker.revoke(s["subagent_wave"]["tickets"])
    if step == "init" and flow.args.ack_risk and not s.get("inflight") and not s.get("subagent_wave") and not _outstanding(flow):
        _ack(flow)
    hold = waiting(flow)
    if hold["next"] != "resume" or step not in {"revise-round", "resume", "init"}:
        return {"revision_pending": s["pending_revision"]["version"], **hold}
    result = _apply(flow)
    return None if step == "resume" else result
