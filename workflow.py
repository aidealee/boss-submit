"""Serialized Dot workflow. Dot supplies the semantic decisions."""
import hashlib
from copy import deepcopy
import json
from pathlib import Path
from uuid import uuid4
import full_jd
import execution_roles
import job_review
import parallel_coordinator as parallel
import tiers
import round_revision
import round_lifecycle
import source_lifecycle

from browser import Browser, BrowserError, list_page_key, search_url
from ledger import Ledger, is_confirmed_delivery
from insights import audit_summary
from policy import (LABELS, apply_review_policy, clean_keyword, decision_metadata, decision_prompt, outdated_internship_rejection,
                    keyword_evaluation, parse_salary_max_k, search_city_code,
                    startup_selfcheck, validate_full_jd_decision,
                    validate_immediate_match, verified_internship_pay_source, work_city)
from reporting import write_report
from round_plan import configure_round, recommendation_keys, source_query
from storage import (Checkpoint, StopRequested, append_log, check_stop_requested, clear_location_stop,
                     is_location_stop, legacy_account_unverified, load_run_profile, lock_info, now, profile_source,
                     read_json, recheckable_profile_stop, write_json)

SKILL = Path(__file__).resolve().parent
# Save the cursor and pending queue together. Reviews and candidates span sources.
SOURCE_PROGRESS = ("batch", "seen_ids", "page_done_ids", "queue", "window", "processed",
                   "next_index", "current_index", "jd_batch_stage", "jd_batch_loaded",
                   "jd_batch_reviews", "jd_delivery_order")
# These stops permit a fresh source check. They never certify the page or a send.
UNLOADED_SOURCE = "多次核查后，当前来源仍无岗位卡片，也没有可核实的无结果提示。"
RECHECKABLE_PAGE_STOPS = {"wrong_landing", "stale_page", "page_filter_unverified", "bridge_error", "empty_list", "account_unverified", "page_limit_reached"}
UNCONFIRMED_PAUSE_LIMIT = 3
STOP_LABELS = {
    "risk_control": "平台要求安全验证", "auth_fail": "需要登录", "account_unverified": "当前页面尚未核实账号",
    "comm_limit": "平台限制沟通", "daily_limit": "已达平台当日沟通限额",
    "target_reached": "累计成功数已达到画像目标", "consecutive_unknown": "连续未确认且正常运行证据不足",
    "selector_broken": "无法核对职位页面", "account_mismatch": "登录账号不符", "city_mismatch": "搜索城市与本轮配置不符",
    "bridge_error": "Chrome WebBridge 连接中断", "interrupted_delivery": "投递过程中断，结果待核对",
    "profile_changed": "本次确认的画像已变更", "day_changed": "运行已跨自然日",
    "stale_page": "专用标签页已关闭或页面发生变化",
    "wrong_landing": "专用标签页与登记的职位页面不一致", "empty_list": "目标职位页未加载出岗位卡片",
    "page_filter_unverified": "本轮要求的页面筛选尚未核实",
}


def blank_batch():
    return dict(batch_num=0, total_cards=0, total_extracted=0, total_scrolls=0,
                stable=0, exhausted=False, exhaust_reason="")


def fresh_state(profile, fingerprint, groups):
    run_id = uuid4().hex
    session = str(profile.get("session_name") or "personal")
    suffix = hashlib.sha256(session.encode()).hexdigest()[:8]
    return dict(schema_version=1, session_id=run_id, browser_kind="chrome", bridge_session=f"boss-submit-{suffix}-{run_id[:10]}",
                date=now().date().isoformat(), profile_hash=fingerprint, effective_profile=deepcopy(profile), screening_mode="full_jd_first",
                daily_target=profile["daily_target"], direction_makeup=False, phase="opening", started_at=now().isoformat(),
                tab_id=None, work_id=None, stop_reason="", stop_label="", stop_detail="",
                stop_manual=False, stop_at="", halted_from="", target_met=False, message_receipts_checked=True,
                page=dict(date=now().date().isoformat(), page_type="recommend", current_keyword="", tried_keywords=[], evolved_keywords=[],
                          pages_processed=0, page_start_delivered=0, keyword_runs=[], direction_groups=groups),
                batch=blank_batch(), seen_ids=[], page_done_ids=[], window=[], queue=[], processed=[],
                jd_batch_stage=None, jd_batch_loaded=0, jd_batch_reviews={}, jd_delivery_order=[],
                results=[], current_index=0, current_jd=None, decision=None, inflight=None,
                unknown_streak=0, selector_streak=0, total_scrolls_all=0, total_batches_all=0,
                total_new_all=0, next_index=1)


def digest(data):
    body = json.dumps(data, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(body.encode("utf-8")).hexdigest()


def upgrade_account_stop(state):
    """Reclassify 2.0.0 missing header evidence without releasing actual platform/account incidents."""
    pool = state.get("parallel") or {}
    incidents = parallel._incidents(pool)
    remaining = [i for i in incidents if not legacy_account_unverified(i["code"], i["detail"])]
    if len(remaining) < len(incidents):
        if remaining:
            first = remaining[0]
            pool.update(safety_incidents=remaining, safety_source=first["keyword"],
                        safety_error={"code": first["code"], "detail": first["detail"]})
        else:
            for field in ("safety_incidents", "safety_source", "safety_error"):
                pool.pop(field, None)
        retained = {i["keyword"] for i in remaining}
        for incident in incidents:
            if incident["keyword"] not in retained:
                pool.get("lanes", {}).get(incident["keyword"], {}).pop("incident_tab", None)
    if legacy_account_unverified(state.get("stop_reason"), state.get("stop_detail")):
        if remaining:
            code, detail = remaining[0]["code"], remaining[0]["detail"]
            state.update(stop_reason=code, stop_label=STOP_LABELS.get(code, code), stop_detail=detail, stop_manual=True)
        else:
            state.update(stop_reason="account_unverified", stop_label=STOP_LABELS["account_unverified"], stop_manual=False)


class Workflow:
    def __init__(self, directory, args):
        self.root = directory
        self.args = args
        self.requested_plan = configure_round(args)
        self.cp = Checkpoint(directory)
        self.s = self.cp.state
        self.execution_grant = execution_roles.preflight(self.s, self.requested_plan, args)
        if (args.step == "init" and not getattr(args, "new_round", False) and self.s.get("phase") == "halted"
                and self.s.get("stop_reason") in {"consecutive_unknown", "receipt_streak_resolved"}):
            args.step = "resume"
        upgrade_account_stop(self.s)
        self.ledger = Ledger(directory, readonly=args.step in {"status", "probe-read", "acknowledge-quota", "executor-next", "seal-previous-day", "audit-read", "delivery-preflight", "audit-submit", "audit-witness", "audit-request", "executor-revoke"})
        fresh_task = (args.step in {"end-round","seal-previous-day"} or args.step == "init" and
                      (getattr(args, "new_round", False) or self.s.get("phase") == "finished"))
        self.binding = profile_source(directory, args.profile, state=self.s, use_checkpoint=args.step not in {"init","setup"},
                                      location_mode=getattr(args, "location_mode", None), fresh_task=fresh_task)
        self.profile_path = Path(self.binding["profile_path"])
        self.city_marker = None
        self.plan = read_json(SKILL / "plan.json")
        self.profile = None
        self.driver = None
        self.upgraded_queue = not fresh_task and full_jd.upgrade_checkpoint(self.s, self.ledger)
        if not fresh_task:
            round_lifecycle.upgrade_button_receipts(self)
            tiers.restore_precontact_skips(self)
            if args.step in {"status","resume","init","reconcile","executor-next"}:
                self._restore_reviewed_outcomes()
            if (self.s.get("stop_reason") == "consecutive_unknown" or
                    self.s.get("unknown_streak") and args.step in {"status", "init", "resume", "reconcile", "executor-next"}):
                self.sync_receipt_streak()

    def log(self, event, **data):
        append_log(self.root / "run.jsonl", dict(event=event, session_id=self.s.get("session_id"), **data))

    def load_config(self):
        if self.profile is None:
            try:
                self.profile = load_run_profile(self.binding)
                # v1.8 included an optional mode (sometimes a per-round override) in
                # the profile digest. Accept exactly those old hashes with all other
                # effective settings identical. Never rewrite the user's profile.
                old_hash = self.s.get("profile_hash")
                if old_hash and old_hash != digest(self.profile) and any(
                        old_hash == digest(dict(self.profile, screening_mode=mode))
                        for mode in ("card_first", "full_jd_first")):
                    self.s["profile_hash"] = digest(self.profile)
            finally:
                if (self.args.step not in {"status","probe-read"} and
                        not execution_roles.independent_previous_day(self.s,self.requested_plan,self.args)):
                    self.log("profile_load", step=self.args.step, config=dict(self.binding))
        return self.profile

    def location_rechecked(self):
        if self.city_marker and self.args.step != "probe-read":
            clear_location_stop(self.root, self.city_marker)
            self.city_marker = None

    def check_current_page(self):
        driver = self.browser()
        target = self.s.get("target_page") or {}
        key = target.get("keyword", self.s.get("page", {}).get("current_keyword"))
        keyword = self.binding_query(key, target)
        filters = target.get("applied_filters") or self.page_filters(key)
        try:
            if self.s.get("saved_detail_visits") and self.saved_visit(driver.tab_id):
                page = driver.return_to_source(self.profile, keyword, self.expected_url(), driver.tab_id, page_filters=filters)
            elif filters:
                page = driver.restore_filters(self.profile, keyword, filters, source_url=self.expected_url())
                if driver._page_key(page.get("target_url")) != driver._page_key(self.expected_url()):
                    raise BrowserError("wrong_landing", "恢复筛选后，最终列表与原登记来源不符。")
            else:
                page = driver.resume()
        except BrowserError as exc:
            if exc.code != "stale_page" or self.args.step not in {"resume", "init"} or not target:
                raise
            page = self.recover_bound_source(target, key, filters)
        is_search = bool(keyword) if self.s.get("round_plan") else self.s.get("page", {}).get("page_type") == "search"
        driver.check_profile(page, self.profile, search=is_search)
        self.location_rechecked()
        return page

    def recover_bound_source(self, source, source_key, filters):
        """Restore the exact list and its working references only after a fresh account/filter check."""
        s, driver = self.s, self.browser()
        old_id, url = source["tab_id"], source["url"]
        keyword = self.binding_query(source_key, source)
        if keyword and self.s.get("round_plan", {}).get("cross_page_priority", {}).get("recommendation_only"):
            raise BrowserError("wrong_landing", "本轮仅推荐，原搜索绑定不能作为恢复入口。")
        if (("keyword" in source and (source["keyword"] or "") != (source_key or ""))
                or s.get("inflight") or not s.get("account_name")
                or source.get("session") != s.get("bridge_session") or not driver._page_key(url)):
            raise BrowserError("stale_page", "断点无法确认原来源、账号或发送状态")
        pending = s.setdefault("reopening_sources", {})
        marker = pending.get(str(old_id))
        if marker and (marker["url"] != url or marker["account_name"] != s["account_name"]):
            raise BrowserError("wrong_landing", "恢复中的标签与原断点来源或账号不符")
        def recover(previous_id):
            driver.recover_list_tab(previous_id, url)
            self.driver = driver
            pending[str(old_id)] = dict(tab_id=driver.tab_id, borrowed=driver.borrowed_tab == driver.tab_id,
                                        url=url, account_name=s["account_name"])
            self.adopt_allocation(driver.tab_id)
            self.cp.save(refresh_views=False)
        if marker:
            driver.tab_id, driver.expected_url = marker["tab_id"], url
            driver.borrowed_tab = driver.tab_id if marker["borrowed"] else None
            try:
                driver._owned_tab()
            except BrowserError as exc:
                if exc.code != "stale_page":
                    raise
                recover(driver.tab_id)
        else:
            recover(old_id)
        driver.page_filters = filters
        if filters:
            page = driver.restore_filters(self.profile, keyword, filters, source_url=url)
        else:
            page = driver._verified_page(require_cards=True, allow_empty=True, search_shell=keyword is not None)
        driver.check_profile(page, self.profile, search=keyword is not None)
        if page.get("user") != s["account_name"]:
            raise BrowserError("account_mismatch", "恢复的列表与原账号不符")
        new_id = driver.tab_id
        if page.get("tabId") != new_id or driver._page_key(page.get("target_url")) != driver._page_key(url):
            raise BrowserError("wrong_landing", "恢复的标签或最终列表与原来源不一致")
        borrowed = new_id if driver.borrowed_tab == new_id else None
        # Preserve the original tab on every migrated observation. No ledger,
        # submitted operation, job ID, URL, approval content or cursor is replaced.
        def remap(row):
            if isinstance(row, list):
                for item in row:
                    remap(item)
            elif isinstance(row, dict):
                if row.get("source_tab_id") == old_id and row.get("source_url") == url:
                    row.setdefault("original_source_tab_id", old_id)
                    row["source_tab_id"] = new_id
                    if "borrowed_tab" in row:
                        row["borrowed_tab"] = borrowed
                for item in row.values():
                    remap(item)
        for key in ("queue", "window", "jd_batch_reviews", "jd_reviews", "card_exclusions", "cross_page", "parallel"):
            remap(s.get(key))
        binding = dict(source, tab_id=new_id)
        source_lifecycle.inherit_verified_tabs(binding, source)
        if s.get("parallel"):
            binding["borrowed"] = bool(borrowed)
        binding.pop("released", None)
        if borrowed:
            binding.pop("created_in_round", None)
        elif s.get("round_id") and new_id != old_id:
            binding["created_in_round"] = s["round_id"]
        sources = s.get("source_tabs", {})
        if str(old_id) in sources:
            del sources[str(old_id)]
            sources[str(new_id)] = dict(binding)
        saved = s.get("job_review_return", {})
        if saved.get("tab_id") == old_id and (saved.get("target_page") or {}).get("url") == url:
            remap(saved)
            saved.update(tab_id=new_id, target_page=dict(binding), borrowed_tab=borrowed)
        for lane in s.get("parallel", {}).get("lanes", {}).values():
            target = lane.get("target") or {}
            if target.get("tab_id") == old_id and target.get("url") == url:
                lane["target"] = dict(binding)
        for parked in s.get("cross_page", {}).get("parked_sources", {}).values():
            if parked["target"].get("tab_id") == old_id and parked["target"].get("url") == url:
                parked["target"] = dict(binding)
        if s.get("tab_id") == old_id:
            s.update(tab_id=new_id, borrowed_tab=borrowed, target_page=binding, work_id=page.get("workId") or s.get("work_id"))
            phase_key = "halted_from" if s["phase"] == "halted" else "phase"
            if s[phase_key] in {"judgment", "decide"}:
                s.update(current_jd=None, decision=None)
                s[phase_key] = "queue"
        del pending[str(old_id)]
        self.cp.save()
        self.log("restore_missing_tab", old_tab=old_id, new_tab=new_id, keyword=source_key)
        return dict(page, borrowed=bool(borrowed), restored_source=True)

    def expected_url(self):
        s = self.s
        if not s.get("tab_id"):
            return None
        target = s.get("target_page")
        if target:
            if target.get("session") != s.get("bridge_session") or target.get("tab_id") != s["tab_id"]:
                raise BrowserError("wrong_landing", "专用标签登记的会话或编号与断点不符。")
            return target["url"]
        # v1.0 checkpoints predate URL binding. Derive the intended route from the
        # saved workflow and its confirmed profile, never from the page being inspected.
        page = s.get("page", {})
        if page.get("page_type") == "search":
            profile = self.load_config()
            keyword = page.get("current_keyword")
            if not keyword or digest(profile) != s.get("profile_hash"):
                raise BrowserError("wrong_landing", "旧搜索断点缺少可核对的画像或关键词。")
            return search_url(self.plan, profile, keyword)
        return self.plan["urls"]["recommend"]

    def adopt_allocation(self, tab_id):
        marker = self.s.get("opening_source_tab")
        if marker and marker.get("tab_id") == tab_id:
            del self.s["opening_source_tab"]

    def allocate_list_tab(self, driver, url, *, missing=None):
        import parallel_lanes
        s = self.s
        field = "opening_source_tab"
        source = {"missing_tab": missing, "keyword": (s.get("pending_page") or {}).get("keyword")}
        if field in s and s[field].get("source") != source:
            raise BrowserError("page_limit_reached", "另一个来源的开页回执仍待核对，保留原开页断点。")

        def save_opening():
            s[field]["source"] = source
            self.cp.save(refresh_views=False)

        address = driver._page_key(url)
        if not address:
            raise BrowserError("wrong_landing", "无法核实待打开的岗位列表地址")
        return parallel_lanes.new_source_tab(driver, address, s, field=field, round_id=s.get("round_id") or s["session_id"],
            checkpoint=save_opening, before_open=lambda visible, owned_ids, single_close_blocked=False: source_lifecycle.before_open(
                self, exclude_tab=missing, visible_ids=visible, owned_ids=owned_ids,
                allow_suspend=missing is not None, opening=s.get(field)))

    def saved_visit(self, tab_id):
        s = self.s
        visit = s.get("saved_detail_visits", {}).get(str(tab_id))
        if not visit:
            return None
        source = s.get("source_tabs", {}).get(str(tab_id)) or {}
        task = s.get("round_id") or s.get("session_id")
        job = visit["job"]
        if (not task or task != visit.get("round") or source.get("created_in_round") != task
                or source.get("released") or source.get("borrowed") or tab_id in s.get("retained_tab_ids", ())
                or source.get("tab_id") != tab_id or source.get("url") != job.get("source_url")
                or job.get("source_tab_id") != tab_id or source.get("session") != visit.get("session")
                or visit.get("session") != s.get("bridge_session") or visit.get("account") != s.get("account_name")):
            return None
        # Once recorded, a pending receipt is protected by its operation ID.
        # Only an in-flight contact still needs exclusive use of this detail tab.
        return dict(visit, pending_receipt=(s.get("inflight") or {}).get("jobId") == job["jobId"])

    def checkpoint_saved_visit(self, job, entering):
        s = self.s
        key = str(job["source_tab_id"])
        visits = s.setdefault("saved_detail_visits", {})
        if entering:
            if key in visits and visits[key]["job"]["jobId"] != job["jobId"]:
                raise BrowserError("stale_job", "此标签上另一个归档岗位的现场尚未恢复。")
            visits[key] = dict(round=s.get("round_id") or s.get("session_id"), session=s["bridge_session"],
                               account=s["account_name"], job={k: job[k] for k in (
                               "jobId", "title", "company", "href", "recheck_detail_url", "source_url", "source_tab_id")})
        elif key in visits and visits[key]["job"]["jobId"] == job["jobId"]:
            del visits[key]
        else:
            return
        self.cp.save(refresh_views=False)

    def browser(self):
        execution_roles.reject_rehearsal_browser(self.s)
        if self.driver is None:
            if self.has_legacy_tab():
                # Tab and work IDs are allocated by the browser. Reuse the job queue,
                # but give the new browser its own session even if an ID happens to match.
                self.driver = Browser(session="boss-submit-chrome-" + self.s["session_id"],
                                      daemon_url=self.args.daemon_url)
            else:
                self.driver = Browser(tab_id=self.s.get("tab_id"), session=self.s.get("bridge_session", "boss-submit"),
                                      daemon_url=self.args.daemon_url, expected_url=self.expected_url())
            self.driver.expected_user = self.s.get("account_name", "")
            if (held := self.s.get("archived_receipt_hold")):
                self.driver.never_probe_tabs = {held["tab_id"]}
            driver = self.driver
            driver.saved_visit = self.saved_visit
            driver.checkpoint_saved_visit = self.checkpoint_saved_visit
            binding = self.s.get("source_tabs", {}).get(str(driver.tab_id)) or {}
            task = self.s.get("round_id") or self.s.get("session_id")
            if (task and binding.get("created_in_round") == task and driver.tab_id not in self.s.get("retained_tab_ids", ())
                    and not binding.get("borrowed") and not binding.get("released")
                    and binding.get("session") == self.s.get("bridge_session")):
                driver.saved_detail_owned_tab = driver.tab_id
            driver.allocate_list_tab = lambda url, **kwargs: self.allocate_list_tab(driver, url, **kwargs)
            driver.pending_list_allocation = bool(self.s.get("opening_source_tab"))
            if self.s.get("parallel"):
                driver.before_contact = lambda: self.check_parallel_contact_context(driver)
            driver.before_contact_mutation = self.before_contact_boundary
            driver.verified_daily_usage = lambda advisory,stamp: self.remember_daily_usage(driver,advisory,stamp)
            self.driver.retain_source_tabs = True
            self.driver.allow_unloaded_search = self.args.step in {
                "init", "resume", "evolve", "revisit-source", "next-batch", "confirm", "navigate-search"}
            scope = self.s.get("cross_page", {})
            self.driver.allow_unloaded_recommendation = bool(scope.get("recommendation_only")
                    and not (scope.get("retry") or scope.get("early_delivery") or self.s.get("drain_approved")
                             or self.s.get("inflight") or full_jd.delivering(self.s)))
            self.driver.card_screening = bool(self.s.get("round_plan", {}).get("card_exclusions"))
            self.driver.page_filters = (self.s.get("target_page") or {}).get("applied_filters", [])
            if not self.has_legacy_tab() and self.s.get("borrowed_tab") == self.driver.tab_id:
                self.driver.borrowed_tab = self.driver.tab_id
        return self.driver

    def before_contact_boundary(self):
        # The CLI's initial day check may precede a long read or compile.
        # This callback runs immediately before each native click, including
        # the confirmation button. Yesterday's operation cannot spend today.
        if self.s.get("date") != now().date().isoformat():
            raise BrowserError("day_changed","已过北京时间零点，旧批次不再发送。")
        if execution_roles.enabled(self.s):
            execution_roles.before_mutation(self)

    def check_parallel_contact_context(self, driver):
        import parallel_lanes
        pool = self.s["parallel"]
        key = (self.s.get("target_page") or {}).get("keyword") or ""
        lane = pool["lanes"].get(key)
        if not lane or (lane.get("target") or {}).get("tab_id") != driver.tab_id:
            raise BrowserError("wrong_landing", "发送前无法确认协调入口绑定的原来源。")
        driver.on_challenge_tab = lambda tid: lane.update(incident_tab=tid)
        try:
            parallel_lanes.check_visible_gates(driver)
            if self.s.get("subagent_wave"):
                from subagent_coordinator import wave_incident, occupied_jobs
                incident = wave_incident(self.s)
                if incident:
                    raise BrowserError(incident["code"], incident.get("detail") or "审核分身发现平台限制。")
                job_id = self.job()["jobId"]
                candidate = self.s["cross_page"]["candidates"][job_id]
                if job_id in occupied_jobs(self.s, [candidate]):
                    raise BrowserError("stream_busy", "另一分身已观察到当前岗位，先汇入其审核结果。")
        except BrowserError as exc:
            if exc.code == "stream_busy":
                raise
            pool.update(safety_source=key, safety_error={"code": exc.code, "detail": str(exc)})
            self.cp.save(refresh_views=False)
            raise
        finally:
            driver.on_challenge_tab = None

    def has_legacy_tab(self):
        return bool(self.s.get("tab_id") and self.s.get("browser_kind") != "chrome")

    def save(self):
        self.cp.save()

    def require(self, *phases):
        if self.s.get("phase") not in phases:
            raise ValueError(f"当前阶段 {self.s.get('phase', '尚未初始化')}。请按 status.next 操作。")

    def report(self):
        return str(write_report(self.root, self.s.get("session_id", ""), target=self.s.get("daily_target"),
                                state=self.s, plan_version=self.plan["plan_version"]))

    def target_progress(self, state=None, *, cumulative=None, confirmed=None):
        state = self.s if state is None else state
        if state.get("round_id"):
            if confirmed is None:
                confirmed = self.ledger.confirmed_round_success(state["round_id"]) + state.get("legacy_round_confirmed", 0)
            target = state["round_target"]
            return {"target_basis": "round.confirmed", "round_id": state["round_id"], "round_target": target,
                    "round_confirmed": confirmed, "remaining": max(0, target - confirmed)}
        total = self.ledger.cumulative_success() if cumulative is None else cumulative
        return {"target_basis": "cumulative.success", "remaining": max(0, (state.get("daily_target") or 0) - total)}

    def sync_receipt_streak(self):
        s = self.s
        count, self.healthy_receipt_tail = self.ledger.receipt_streak(
            s.get("session_id"), s.get("round_id"), account=s.get("account_name"),
            bridge_session=s.get("bridge_session"))
        if count is None:
            # Missing ledger evidence cannot settle a previously recorded contact.
            return s.get("unknown_streak", 0)
        s["unknown_streak"] = count
        if (s.get("phase") == "halted" and s.get("stop_reason") in {"consecutive_unknown", "receipt_streak_resolved"}
                and count < UNCONFIRMED_PAUSE_LIMIT):
            s.update(stop_reason="receipt_streak_resolved", stop_label="回执已核账，可恢复",
                     stop_detail=f"当前连续待核 {count} 次，可从已保存的岗位进度继续。", stop_manual=False)
        return count

    def round_wait(self):
        if self.s.get("phase") == "halted" and self.s.get("stop_reason") == "consecutive_unknown":
            return round_lifecycle.unsettled_contacts(self)
        if not self.s.get("round_id") and not self.s.get("drain_approved"):
            return []
        if self.s.get("stop_reason") == "message_receipt_recheck":
            original = self.s["receipt_recheck_ops"]
            return [{"operation_id": r["operation_id"], "jobId": r["jobId"]}
                    for r in self.ledger.unresolved_round_attempts(self.s["round_id"])
                    if original.get(r["operation_id"]) == r["jobId"]]
        remaining = self.target_progress()["remaining"]
        pending = round_lifecycle.unsettled_contacts(self)
        if self.s.get("drain_approved") and self.s.get("phase") == "tier_hold":
            return pending
        return pending if 0 < remaining <= len(pending) else []

    def halt(self, code, detail, *, handoff_driver=None, incident_tab=None):
        s = self.s
        if not s:
            return {"code": code, "detail": detail}
        if s["phase"] != "halted":
            s["halted_from"] = s["phase"]
        label = STOP_LABELS.get(code, code)
        if code == "target_reached" and s.get("round_id"):
            label = detail = f"本轮新增确认送达已达到 {s['round_target']} 个岗位。"
        s.update(phase="halted", stop_reason=code, stop_label=label,
                 stop_detail=str(detail), stop_at=now().isoformat(),
                 stop_manual=code not in RECHECKABLE_PAGE_STOPS | {"target_reached", "day_changed", "daily_limit", "city_mismatch", "profile_changed"},
                 stop_config=dict(self.binding),
                 target_met=(code == "target_reached"))
        if (code in round_lifecycle.PLATFORM and not recheckable_profile_stop(code, detail)
                and "safety_source" not in s.get("parallel", {})):
            partial = (s.get("pending_page") or {}).get("filter_page") or {}
            s["serial_safety_incident"] = dict(code=code, detail=str(detail), at=s["stop_at"],
                tab_id=incident_tab or getattr(handoff_driver, "tab_id", None) or partial.get("tabId") or s.get("tab_id"))
        self.save()
        self.log("stop", code=code, detail=str(detail), config=dict(self.binding))
        result = {"code": code, "detail": str(detail), "report": self.report(), "next": self.next_step(),
                  **self.target_progress()}
        if incident_tab:
            # The inbox or another visible challenge can be different from the
            # discovery cursor. Leave that exact tab open for the operator.
            result["incident_tab"] = incident_tab
            return result
        pool = s.get("parallel", {})
        incident = pool.get("lanes", {}).get(pool.get("safety_source"), {}).get("incident_tab")
        if ((handoff_driver or s.get("tab_id")) and (incident is None or incident == s.get("tab_id"))
                and code in {"risk_control", "auth_fail", "account_mismatch", "comm_limit", "daily_limit"}):
            try:
                driver = handoff_driver or self.browser()
                result["handoff"] = driver.finish(driver.work_id or s.get("work_id"), handoff=True)
            except (BrowserError, OSError) as exc:
                result["handoff_note"] = str(exc)
        return result

    def recheck_serial_incident(self, marker=None):
        """Validate account and platform state before any single-source recovery can open a new tab."""
        s = self.s
        if s.get("inflight") or s.get("subagent_wave") or "safety_source" in s.get("parallel", {}):
            return
        incident = s.get("serial_safety_incident")
        if incident is None:
            issue = marker or {"code": s.get("stop_reason"), "detail": s.get("stop_detail"), "at": s.get("stop_at")}
            if (issue.get("code") not in round_lifecycle.PLATFORM
                    or recheckable_profile_stop(issue.get("code"), issue.get("detail"))):
                return
            partial = (s.get("pending_page") or {}).get("filter_page") or {}
            incident = dict(issue, tab_id=partial.get("tabId") or s.get("tab_id"))
        if incident["code"] == "daily_limit" and str(incident.get("at") or s.get("date") or "")[:10] == now().date().isoformat():
            return {"code": "daily_limit", "detail": incident.get("detail"), "next": "次日 init"}
        if not self.args.ack_risk and not incident.get("acknowledged") and incident["code"] != "daily_limit":
            return {"code": incident["code"], "detail": incident.get("detail"), "next": "人工处理后 init --ack-risk"}
        incident["acknowledged"] = True
        if s:
            s["serial_safety_incident"] = incident
            self.cp.save(refresh_views=False)
        driver = self.browser()
        driver.expected_user = s.get("account_name") or self.profile.get("user_name") or ""
        try:
            page = driver.verify_current_account(incident_tab_ids=[incident["tab_id"]] if incident.get("tab_id") else [])
        except BrowserError as exc:
            if exc.code in round_lifecycle.PLATFORM and exc.code != incident["code"]:
                return self.halt(exc.code, str(exc))
            return {"code": exc.code, "detail": str(exc), "platform_stop": incident["code"],
                    "next": "处理当前页面后 resume"}
        if s:
            s["account_name"] = page["user"]
        else:
            self.verified_start_user = page["user"]
        driver.expected_user = page["user"]
        self.args.ack_risk = True
        return None

    def can_pause_source(self):
        s = self.s
        return (tiers.adaptive(s) and s.get("phase") == "batch" and not s["batch"]["exhausted"]
                and s.get("jd_batch_stage") in {None, "done", "collect_more"})

    def next_step(self):
        phase = self.s.get("phase")
        if phase == "finished":
            return "init"
        if self.s.get("pending_revision"):
            return round_revision.waiting(self)["next"]
        if phase == "halted" and self.s.get("stop_reason") == "consecutive_unknown":
            return "reconcile"
        if phase == "halted" and self.s.get("stop_reason") == "receipt_streak_resolved":
            return "resume"
        if phase == "halted" and self.s.get("stop_reason") == "message_receipt_recheck":
            return "reconcile" if self.round_wait() else "end-round"
        if job_review.displaced_retry(self.s):
            return "resume"
        if job_review.next_archived(self.s):
            return "resume"
        if self.s.get("requirement_revision") and phase == "opening":
            return "resume"
        drain = self.s.get("drain_approved")
        if drain and self.s.get("inflight"):
            return "reconcile"
        if drain and phase == "tier_hold":
            if self.round_wait():
                return "reconcile"
            if any(b["kind"] in {"identity_conflict", "incomplete"} for b in drain.get("blockers", [])):
                return "recheck-job"
            return "revise-round"
        if parallel.enabled(self.s):
            step = parallel.next_step(self.s, flow=self)
            if step:
                return step
        if self.s.get("pending_page") and phase != "halted":
            return "resume"
        if phase == "tier_next_page":
            return "evolve"
        if phase == "tier_discovery":
            if self.s["cross_page"].get("recommendation_only"):
                return "revisit-source" if self.s["cross_page"].get("deferred_keywords") else "seal-discovery"
            if self.s["cross_page"].get("deferred_keywords"):
                return "set-keywords / revisit-source" if tiers.adaptive(self.s) else "revisit-source"
            return "set-keywords / seal-discovery"
        if (self.can_pause_source() and self.s["page"]["page_type"] == "recommend"
                and tiers.pending_keywords(self.s)):
            return "evolve"
        if phase == "tier_hold":
            choices = tiers.retryable_reviews(self.s)
            if choices and all(self.s["cross_page"]["unread"].get(item["jobId"], {}).get("retry_deferred")
                               for item in choices):
                if any(row.get("kind") == "unconfirmed" for row in self.s["cross_page"]["blockers"]):
                    return "reconcile"
                return "recheck-job"
            if self.s.get("jd_batch_stage") == "coverage_hold" or choices:
                return "resume"
            if any(row.get("kind") == "unconfirmed" for row in self.s["cross_page"]["blockers"]):
                return "reconcile"
            return "resume"
        if phase == "tier_done":
            return "finish"
        if phase == "halted" and (is_location_stop(self.s.get("stop_reason"), self.s.get("stop_detail")) or
                                  self.s.get("stop_reason") in RECHECKABLE_PAGE_STOPS | {"profile_changed", "day_changed"}):
            return "reconcile" if self.s.get("inflight") else "resume"
        if self.has_legacy_tab() and phase not in {"opening", "sending", "halted", "finished"} and not self.s.get("inflight"):
            return "resume"
        if phase in {"queue", "judgment", "decide"}:
            if (phase == "decide" and not full_jd.reviewing(self.s)
                    and (self.s.get("decision") or {}).get("decision") == "APPROVE" and self.round_wait()):
                return "reconcile"
            if ((phase == "queue" or phase == "decide" and self.s.get("jd_batch_stage") == "stream")
                    and full_jd.delivering(self.s) and
                    self.s.get("round_plan", {}).get("subagent_count")):
                if self.round_wait():
                    return "reconcile"
                job = self.s["queue"][self.s["next_index"] - 1]
                if Browser.can_route_job_id(job):
                    return f'deliver-reviewed --job-id {job["jobId"]}'
                if execution_roles.enabled(self.s):
                    return None  # An executor cannot use the legacy index-based route.
            step = {"queue": "read", "judgment": "write-decision", "decide": "decide"}[phase]
            return f"{step} --index {self.s['next_index']}"
        return {None: "init", "opening": "init", "confirm": "confirm", "batch": "next-batch",
                "build": "build-queue", "evolve": "evolve", "keyword": "navigate-search / add-keyword / finish",
                "sending": "reconcile", "halted": ("reconcile" if self.s.get("inflight") else
                ("finish" if self.s.get("target_met") else "人工处理后 init --ack-risk")),
                "finished": "init"}.get(phase, "status")

    def saved_platform_pause(self):
        s = self.s
        if s.get("phase") != "halted" or s.get("stop_reason") not in round_lifecycle.PLATFORM:
            return {}
        return {"platform_pause": {"recorded_code": s["stop_reason"], "recorded_at": s.get("stop_at"),
                                   "current_page_state": "not_checked"}}

    def status(self, *, stats=None):
        s = self.s
        if stats is None:
            stats = self.ledger.stats(s.get("session_id", ""), include_audit=True, round_id=s.get("round_id"))
        summary = {k: s.get(k) for k in ("session_id", "date", "phase", "tab_id", "started_at",
                   "stop_reason", "stop_label", "stop_detail", "stop_at", "stop_manual", "target_met", "unknown_streak",
                       "daily_target", "direction_makeup", "current_index", "total_scrolls_all", "total_batches_all", "total_new_all")}
        summary.update(page=s.get("page"), batch=s.get("batch"), queue_length=len(s.get("queue", [])),
                       processed=len(s.get("processed", [])), recent=[self._reviewed_result(r) for r in s.get("results", [])[-5:]],
                       inflight=s.get("inflight"), audit=stats["audit"], next=self.next_step(), profile=str(self.profile_path),
                       data_dir=str(self.root), plan_version=self.plan["plan_version"],
                       target_page=s.get("target_page"), lock=lock_info(self.root))
        summary.update(round_revision.status(self))
        summary.update(self.saved_platform_pause())
        summary.update(execution_roles.state_summary(s))
        if s.get("source_tabs"):
            summary["source_tab_retention"] = {
                "user_retained": list(s.get("retained_tab_ids", [])),
                "released": [src["tab_id"] for src in s["source_tabs"].values() if src.get("released")]}
        if s.get("drain_approved"):
            summary["drain_approved"] = s["drain_approved"]
        summary["checkpoint"] = str(self.cp.path)
        summary["screening_mode"] = s.get("screening_mode", "full_jd_first")
        if "jd_batch_stage" in s:
            summary["jd_review"] = full_jd.summary(s)
        if s.get("round_plan"):
            summary["round_plan"] = s["round_plan"]
            summary["pending_page"] = s.get("pending_page")
        if tiers.enabled(s):
            summary["cross_page_priority"] = tiers.summary(s)
            share = tiers.quota_snapshot(self)
            if share is not None:
                plan = s["cross_page"]
                share["quota_held_job_ids"] = [
                    key for key, c in plan["candidates"].items()
                    if c["status"] == "ready" and key not in plan["conflicts"]
                    and not tiers.quota_allows(self, c["tier"], share)]
                quota_key = "static_quota_progress" if plan.get("static_quota") else "confirmed_share_progress"
                summary["cross_page_priority"][quota_key] = share
        if parallel.enabled(s):
            summary["parallel"] = parallel.summary(s, flow=self)
        summary["session_config"] = s.get("profile_binding")
        summary["stop_config"] = s.get("stop_config")
        summary["batch_stop"] = read_json(self.root / "batch_delivery_stop.json")
        summary.update({key: stats[key] for key in ("today", "session", "cumulative", "conflicts", "sources")})
        if not s.get("round_id"):
            summary["remaining_today"] = max(0, (s.get("daily_target") or 0) - stats["today"]["success"])
        confirmed = None
        if s.get("round_id"):
            progress = stats.get("round_progress")
            confirmed = progress["confirmed"] if progress else stats["round_confirmed"] + s.get("legacy_round_confirmed", 0)
        summary.update(self.target_progress(cumulative=stats["cumulative"]["success"], confirmed=confirmed))
        if stats.get("round_submit_actions_without_receipt") is not None:
            summary["round_submit_actions_without_receipt"] = stats["round_submit_actions_without_receipt"]
        if s.get("account_name"):
            day=stats["date"]
            summary["beijing_day_usage"]={"date":day,"locally_confirmed":stats["today"]["success"],
                                         "local_cap":self.plan["limits"]["fatal"]}
            observed=read_json(self.daily_usage_path(day,s["account_name"]))
            if (observed and observed.get("date") == day and observed.get("account") == s["account_name"]
                    and (observed.get("used"),observed.get("remaining")) == (120,30)):
                summary["beijing_day_usage"]["last_verified_platform_notice"] = {
                    "used":observed["used"],"remaining_at_observation":observed["remaining"],
                    "observed_at":observed["observed_at"]}
        return summary

    def set_tab(self, info):
        self.s["tab_id"] = info["tabId"]
        self.s["borrowed_tab"] = info["tabId"] if (info.get("borrowed") or
                    getattr(self.driver, "borrowed_tab", None) == info["tabId"]) else None
        self.s["work_id"] = info.get("workId") or self.s.get("work_id")
        if info.get("target_url"):
            self.s["target_page"] = {"url": info["target_url"], "session": self.s["bridge_session"],
                                     "tab_id": self.s["tab_id"]}

    def binding_query(self, key, binding=None):
        kind = (binding or {}).get("source_kind")
        if kind == "recommend":
            return None
        if kind == "search":
            return key
        return source_query(key, self.s.get("cross_page") or self.s.get("round_plan", {}))

    def page_filters(self, keyword):
        page = "search" if self.binding_query(keyword) is not None else "recommend"
        return self.s.get("round_plan", {}).get("page_filters", {}).get(page, [])

    def bind_planned_page(self, info, keyword, *, source_kind=None):
        self.adopt_allocation(info["tabId"])
        self.set_tab(info)
        target = self.s["target_page"]
        target.update(keyword=keyword, applied_filters=info.get("applied_filters") or self.page_filters(keyword))
        if source_kind or keyword and self.binding_query(keyword) is None:
            target["source_kind"] = source_kind or "recommend"
        sources = self.s.setdefault("source_tabs", {})
        previous = sources.get(str(info["tabId"]), {})
        same = previous.get("tab_id") == info["tabId"] and all(
            previous.get(k) == target[k] for k in ("url", "session", "keyword"))
        if self.s["borrowed_tab"] == info["tabId"]:
            target["borrowed"] = True
        elif info.get("borrowed") is False:
            target["borrowed"] = False
        elif same and type(previous.get("borrowed")) is bool:
            target["borrowed"] = previous["borrowed"]
        owner = self.s.get("round_id") or self.s["session_id"]
        if (not self.s["borrowed_tab"] and target.get("borrowed") is not True and
                (getattr(self.driver, "created_tab_id", None) == info["tabId"] or
                 (previous.get("created_in_round") == owner and
                  all(previous.get(k) == target[k] for k in ("url", "session", "keyword"))))):
            target["created_in_round"] = owner
        sources[str(info["tabId"])] = dict(target)

    def _return_to_binding(self, tab_id, url, session, account, keyword):
        driver = self.browser()
        source = self.s.get("source_tabs", {}).get(str(tab_id))
        if (not source or source["session"] != self.s["bridge_session"] or
                session != source["session"] or source.get("tab_id") != tab_id or
                source["url"] != url or (source.get("keyword") or "") != (keyword or "")):
            raise BrowserError("wrong_landing", "来源缺少与原标签、关键词和最终筛选地址一致的绑定。")
        if not account or account != self.s.get("account_name"):
            raise BrowserError("account_mismatch", "原来源登记的账号与本轮账号不符。")
        if (self.s.get("round_plan", {}).get("cross_page_priority", {}).get("recommendation_only")
                and self.binding_query(keyword, source)):
            raise BrowserError("stale_job", "原岗位来自搜索页，当前仅推荐轮次须从推荐来源重新核实。")
        if source.get("released"):
            return self.recover_bound_source(source, keyword, source.get("applied_filters") or [])
        previous = self.s["source_tabs"].get(str(driver.tab_id)) or {}
        if previous.get("released") and previous.get("session") == session:
            # The coordinator already confirmed that its former cursor was closed.
            # Revisit the candidate's own tab through the normal live account and page checks.
            driver.tab_id = driver.borrowed_tab = driver.expected_url = None
            driver.page_filters = []
        try:
            query = self.binding_query(keyword, source)
            info = driver.return_to_source(self.profile, query, source["url"], tab_id,
                                           page_filters=source.get("applied_filters"))
        except BrowserError as exc:
            if exc.code != "stale_page":
                raise
            return self.recover_bound_source(source, keyword, source.get("applied_filters") or [])
        if info.get("tabId") != tab_id or driver._page_key(info.get("target_url")) != source["url"]:
            raise BrowserError("wrong_landing", "回访未能确认原岗位的标签和最终列表。")
        if info.get("user") != account:
            raise BrowserError("account_mismatch", "回访的来源账号与原登记不符。")
        return info

    def restore_candidate_source(self, candidate):
        keyword = candidate.get("keyword") or None
        info = self._return_to_binding(candidate["source_tab_id"], candidate["source_url"],
                                       candidate["bridge_session"], candidate.get("account_name"), keyword)
        binding = self.s["source_tabs"].get(str(info["tabId"]), {})
        self.bind_planned_page(info, keyword, source_kind=binding.get("source_kind"))
        if candidate["job"].get("recheck_detail_url"):
            driver = self.browser()
            proven = self.s["source_tabs"][str(info["tabId"])]
            task = self.s.get("round_id") or self.s.get("session_id")
            driver.saved_detail_owned_tab = (driver.tab_id if not proven.get("borrowed")
                    and task and proven.get("created_in_round") == task and driver.tab_id not in self.s.get("retained_tab_ids", ())
                    and proven.get("session") == self.s.get("bridge_session") else None)
        self.save()

    def open_page(self, keyword=None):
        planned = self.s.get("round_plan")
        if self.s.get("drain_approved"):
            raise ValueError("本轮仅处理已有审批与回执。")
        scope = self.s.get("cross_page") or (planned or {}).get("cross_page_priority", {})
        if scope.get("recommendation_only") and (keyword or "") not in recommendation_keys(scope):
            raise ValueError("仅推荐轮次不能打开搜索来源。")
        previous = self.s.get("source_tabs", {}).get(str(self.s.get("tab_id")))
        if (previous and not tiers.enabled(self.s) and not self.s.get("pending_page")
                and previous.get("keyword") != keyword and previous.get("created_in_round")):
            # Ordinary single-page mode has no parked lane. Save its observed IDs and
            # unfinished review positions before a new page replaces the live cursor.
            previous["saved_progress"] = {
                "page": dict(self.s["page"]), "batch": dict(self.s["batch"]),
                "seen_ids": list(self.s["seen_ids"]), "processed": list(self.s["processed"]),
                "next_index": self.s["next_index"], "queue_ids": [j["jobId"] for j in self.s["queue"]]}
            self.cp.save(refresh_views=False)
        if planned or self.s.get("pending_page") or previous and (previous.get("keyword") or "") != (keyword or ""):
            pending = self.s.setdefault("pending_page", {"keyword": keyword})
            if keyword != pending["keyword"]:
                raise ValueError("请先恢复本轮正在核验的目标页面。")
            self.save()
        if previous and (previous.get("keyword") or "") != (keyword or ""):
            source_lifecycle.before_open(self, replacing=previous, reserve=False)
            if previous.get("released"):
                self.driver = None
        parked = self.s.get("cross_page", {}).get("parked_sources", {})
        if (keyword or "") in parked:
            snapshot = parked[keyword or ""]
            target = snapshot["target"]
            info = self._return_to_binding(target["tab_id"], target["url"], target["session"],
                                           snapshot["account_name"], keyword)
            self.bind_planned_page(info, keyword)
            self.s.update(snapshot["progress"], phase=snapshot.get("phase", "batch"), current_jd=None, decision=None)
            self.s["page"].update(snapshot["page"])
            del parked[keyword or ""]
            del self.s["pending_page"]
            if self.s["jd_batch_stage"] == "coverage_hold":
                tiers.resume_coverage(self.s)
            self.location_rechecked()
            if self.s.get("source_confirmation_pending") and self.s["phase"] == "batch":
                self.s["phase"] = "confirm"
            if info.get("list_unloaded"):
                self.defer_unloaded_source(UNLOADED_SOURCE)
            if self.s["phase"] == "queue" and self.s.get("jd_batch_stage") == "review":
                full_jd.advance(self)
            self.save()
            self.log("resume_source", keyword=keyword, tab_id=info["tabId"])
            return {"page": info, "next": self.next_step(), **self.target_progress()}
        driver = self.browser()
        query = self.binding_query(keyword)
        filters = self.page_filters(keyword)
        # In a recommendation pool every reviewer needs an independently opened list.
        scope = self.s.get("cross_page", {})
        owned_recommend = query is None and (scope.get("recommendation_pages", 1) > 1 or scope.get("recommendation_only"))
        open_options = {"prefer_current": False} if owned_recommend or self.s.get("pending_archive_rechecks") else {}
        recovering_bootstrap = parallel.enabled(self.s) and self.s.get("parallel_bootstrap_deferred") and not self.s.get("parallel")
        replacement = keyword in scope.get("recommendation_successors", {}).values()
        if recovering_bootstrap or replacement:
            # Persist the opening intent before navigate and the new tab ID before
            # filtering. A restart must recover the same replacement and allowance.
            import parallel_lanes
            lane = pending.setdefault("lane", {"keyword": keyword or ""})
            target = parallel_lanes.prepare_lane(lane, profile=self.profile, plan=planned, filters=filters,
                    account=self.s["account_name"], session=self.s["bridge_session"], round_id=self.s["round_id"],
                    protected_tabs=driver.never_probe_tabs if hasattr(driver,"never_probe_tabs") else (),
                    daemon_url=self.args.daemon_url, checkpoint=lambda _: self.cp.save(refresh_views=False),
                    before_open=lambda visible, owned_ids, single_close_blocked=False: source_lifecycle.before_open(
                        self, visible_ids=visible, owned_ids=owned_ids, opening=lane.get("opening")))
            driver.tab_id = target["tab_id"]
            driver.borrowed_tab = driver.tab_id if target.get("borrowed") else None
            driver.created_tab_id = driver.tab_id if target.get("created_in_round") == self.s["round_id"] else None
            driver.expected_url, driver.page_filters = target["url"], target["applied_filters"]
            info = dict(tabId=driver.tab_id, target_url=target["url"], user=self.s["account_name"],
                        borrowed=bool(driver.borrowed_tab), applied_filters=driver.page_filters,
                        list_unloaded=bool(target.get("list_unloaded")))
        elif planned and filters:
            def save_pending(page):
                pending["filter_page"] = dict(page)
                self.adopt_allocation(page["tabId"])
                if page.get("account_name") and not self.s.get("account_name"):
                    self.s["account_name"] = page["account_name"]
                self.save()
            driver.on_filter_pending = save_pending
            try:
                partial = pending.get("filter_page")
                if partial:
                    driver.tab_id = partial["tabId"]
                    if partial.get("created") is True:
                        driver.created_tab_id = driver.tab_id
                    driver.borrowed_tab = driver.tab_id if partial.get("borrowed") else None
                    driver.expected_url = partial["base_url"]
                    driver.pending_filter_page = partial
                    required = partial.get("applied_filters") or filters
                    try:
                        info = driver.restore_filters(self.profile, query, required, source_url=partial["base_url"])
                    except BrowserError as exc:
                        if exc.code != "stale_page" or self.s.get("inflight"):
                            raise
                        driver.recover_list_tab(partial["tabId"], partial["base_url"], pending_filters=required,
                                                keyword=query)
                        if driver.tab_id == partial["tabId"]:
                            driver.pending_filter_page = partial
                        else:
                            driver._filter_checkpoint(partial["base_url"], required)
                        info = driver.restore_filters(self.profile, query, required, source_url=partial["base_url"])
                else:
                    info = driver.open(self.profile, query, page_filters=filters, **open_options)
            finally:
                driver.on_filter_pending = None
        else:
            info = driver.open(self.profile, query, **open_options)
        self.location_rechecked()
        self.bind_planned_page(info, keyword)
        self.s.pop("pending_page", None)
        self.s["account_name"] = info.get("user") or self.s.get("account_name", "")
        p = self.s["page"]
        first_source = p["pages_processed"] == 0 or self.s.get("source_confirmation_pending")
        p.update(page_type="search" if query is not None else "recommend", current_keyword=keyword or "",
                 pages_processed=p["pages_processed"] + 1,
                 page_start_delivered=self.ledger.stats(self.s["session_id"])["cumulative"]["success"])
        if tiers.enabled(self.s):
            p["source_number"] = p["pages_processed"]
        self.s.update(phase="confirm" if first_source else "batch", batch=blank_batch(), window=[], queue=[],
                      seen_ids=[], page_done_ids=[], processed=[], current_jd=None, decision=None,
                      current_index=0, next_index=1)
        self.s.update(jd_batch_stage=None, jd_batch_loaded=0, jd_batch_reviews={}, jd_delivery_order=[])
        if query is not None:
            p["tried_keywords"].append(keyword)
            groups = p.get("direction_groups") or {}
            direction = next((g for g, words in groups.items() if keyword in words), "")
            p["keyword_runs"].append(dict(keyword=keyword, direction=direction, exhausted=False, delivered=0))
        self.save()
        if info.get("list_unloaded") and not parallel.enabled(self.s):
            self.defer_unloaded_source(UNLOADED_SOURCE)
        self.log("open_page", keyword=keyword, tab_id=self.s["tab_id"])
        return {"page": info, "profile": self.profile, "next": self.next_step(), **self.target_progress()}

    def _same_jd_batch(self):
        s = self.s
        phase = s.get("halted_from") if s.get("phase") == "halted" else s.get("phase")
        return (phase in {"batch", "build", "queue", "judgment", "decide"}
                and s.get("jd_batch_stage") in {"collect_more", "verify_window", "review", "delivery"}
                and s.get("profile_hash") == digest(self.profile))

    def open_first_source(self):
        if not tiers.enabled(self.s):
            return self.open_page()
        pending = self.s.get("pending_page")
        source = (pending.get("keyword") or "") if pending else tiers.next_source(self.s)
        while source is not None:
            try:
                return self.open_page(source or None)
            except BrowserError as exc:
                # Once the account is established, a local first-page failure
                # must not prevent confirmation on another verified source.
                if (not parallel.enabled(self.s) or exc.code not in {"page_filter_unverified", "empty_list", "selector_broken"}
                        or not self.s.get("account_name")):
                    raise
                other = tiers.next_source(self.s, exclude=source)
                if other is None:
                    raise
                pending = self.s.pop("pending_page")
                lane = pending.get("lane") or {}
                if pending.get("filter_page"):
                    lane["pending_filter"] = pending["filter_page"]
                lane.update(code=exc.code, reason=str(exc))
                self.s.setdefault("parallel_bootstrap_deferred", {})[source] = lane
                self.s["cross_page"].setdefault("deferred_keywords", {})[source] = dict(keyword=source, reason=str(exc))
                self.cp.save(refresh_views=False)
                self.log("parallel_open_deferred", keyword=source, code=exc.code)
                source = other
        self.s["phase"] = "tier_discovery"
        self.save()
        return {"phase": "tier_discovery", "cross_page_priority": tiers.summary(self.s), "next": self.next_step()}

    def init(self, *, fresh_page=False, verified_user=None, independent_day=False):
        verified_user = verified_user or getattr(self, "verified_start_user", None)
        s = self.s
        today = now().date().isoformat()
        additional = getattr(self.args, "additional", None)
        if s.get("inflight"):
            raise ValueError("有一次已经登记的投递待核对。请先执行 reconcile。")
        if (not independent_day and (s.get("requirement_revision") or s.get("round_plan") or s.get("drain_approved"))
                and s.get("phase") != "finished" and not s.get("target_met")):
            if ((getattr(self.args, "round_plan", None) and self.requested_plan != s.get("round_plan", {}))
                    or (additional is not None and additional != s.get("round_target"))):
                raise ValueError("同一任务的要求变动请使用 revise-round --revision-file。")
            return self.resume_planned()
        # An unfinished round spans new browser sessions after a pause or a date change.
        keep_round = bool(not independent_day and s.get("round_id") and s.get("phase") != "finished" and not s.get("target_met") and
                          (additional is None or additional == s["round_target"]))
        # A paused full-JD batch may already contain approvals or a partially read window.
        # The day's platform counters are separate from the saved jobs and approvals.
        keep_jd_batch = (not fresh_page and self._same_jd_batch()
                         and (additional is None or additional == s.get("round_target")))
        if not independent_day and s.get("phase") == "halted":
            code = s["stop_reason"]
            if ((code == "daily_limit" and s["date"] == today) or
                    (code == "target_reached" and additional is None and
                     not (keep_jd_batch and s["jd_batch_stage"] in {"verify_window", "review"}) and
                     (s.get("round_id") or (self.profile["daily_target"] is not None
                        and self.ledger.cumulative_success() >= self.profile["daily_target"])))):
                return {"stop": code, "code": code, "next": "finish", "report": self.report(), **self.target_progress()}
            if (s["stop_manual"] and not self.args.ack_risk and code not in RECHECKABLE_PAGE_STOPS | {"profile_changed"}
                    and not is_location_stop(code, s.get("stop_detail"))):
                raise ValueError(f"需要人工处理 {code} 后再执行 init --ack-risk。")
            # A new verified page replaces a stale window. The ledger remains authoritative.
            self.log("acknowledge", code=code)
        if keep_jd_batch and not self.requested_plan:
            return self.resume()
        if s and s["phase"] == "finished" and s["date"] == today and s.get("stop_reason") == "daily_limit":
            raise ValueError("平台的当日硬上限仍生效。")
        if (not self.requested_plan and additional is not None and keep_round and s["phase"] not in {"opening", "halted"} and
                s["date"] == today and s.get("profile_hash") == digest(self.profile)):
            limit = self.target_state()
            if limit in {"target_reached", "daily_limit"}:
                return self.halt(limit, "本轮目标或平台当日限额已达到。")
            if self.city_marker:
                self.check_current_page()
            s["profile_binding"] = dict(self.binding)
            self.save()
            return {"phase": s["phase"], "next": self.next_step(), **self.target_progress()}
        old_city_hold = is_location_stop(s.get("stop_reason"), s.get("stop_detail"))
        same_profile = digest(self.profile) == s.get("profile_hash")
        restoring = bool(not fresh_page and not old_city_hold and not self.city_marker and same_profile and
                         s.get("tab_id") and not self.has_legacy_tab() and s.get("phase") == "halted"
                         and s.get("stop_reason") not in {"stale_page", "bridge_error", "wrong_landing"})
        reusing = restoring or (not fresh_page and not self.city_marker and
                                s.get("phase") not in {"halted","finished"} and
                                s.get("browser_kind") == "chrome" and same_profile)
        if not reusing:
            self.driver = None
        old_browser = {k: s.get(k) for k in ("tab_id", "work_id", "bridge_session", "borrowed_tab")} if reusing else {}
        if reusing and s.get("tab_id"):
            old_browser["target_page"] = {"session": s["bridge_session"], "tab_id": s["tab_id"],
                                          "url": self.expected_url()}
        state = fresh_state(self.profile, digest(self.profile), self.profile.get("direction_groups") or {})
        state["profile_binding"] = dict(self.binding)
        if self.requested_plan:
            state["round_plan"] = self.requested_plan
            scope = self.requested_plan.get("cross_page_priority")
            if scope and scope.get("static_quota"):
                state["static_quota_carried"] = tiers.validate_static_opening(self)
                partial_close = s.get("partial_risk_close") or s.get("prior_partial_risk_close")
                if partial_close and not independent_day and partial_close["date"] == today:
                    if (partial_close["account"] != (verified_user or s.get("account_name"))
                            or scope["static_quota"].get("carry_from_round")):
                        raise BrowserError("awaiting_receipts", "旧轮未达标记录只能结转为同账号新轮的可能活动。")
                    state["prior_partial_risk_close"] = deepcopy(partial_close)
                # A verified separate day has no live predecessor page to hold.
                # Old operations remain in the same ledger and original snapshot.
                held = None if independent_day else s.get("receipt_rollover") or s.get("archived_receipt_hold")
                if held:
                    if (not held.get("released_work") or held["account"] != (verified_user or s.get("account_name"))
                            or scope["static_quota"].get("carry_from_round")):
                        raise BrowserError("awaiting_receipts", "上轮原待核保留和空位尚未核实。")
                    state["archived_receipt_hold"] = dict(held)
                    if held is s.get("archived_receipt_hold") and source_lifecycle.archived_page_released(s):
                        state["archived_receipt_page_release"] = deepcopy(s["archived_receipt_page_release"])
            if scope:
                state["cross_page"] = tiers.from_scope(scope)
                if "recommendation_pages" in scope:
                    state["round_discovered_ids"] = {}
        if keep_round and not self.requested_plan:
            state.update(round_id=s["round_id"], round_target=s["round_target"])
        elif additional is not None:
            state.update(round_id=uuid4().hex, round_target=additional)
        if execution_roles.enabled(state):
            execution_roles.bind(state, self.execution_grant)
        if not state.get("round_id") and state["daily_target"] is None:
            raise ValueError("请按本轮要求传 --additional N，或在本轮画像中填写明确的累计目标 daily_target。")
        if not s and not getattr(self.args, "new_round", False):
            keywords = read_json(self.cp.view_path("page_state.json", fallback=True), {})
            if isinstance(keywords, dict) and keywords.get("date") == today:
                for field in ("tried_keywords", "evolved_keywords", "direction_groups"):
                    if isinstance(keywords.get(field), type(state["page"][field])):
                        state["page"][field] = keywords[field]
        if verified_user or s.get("account_name"):
            state["account_name"] = verified_user or s["account_name"]
        limit_hit = self.ledger.today_success() >= self.plan["limits"]["fatal"]
        target_hit = self.target_progress(state)["remaining"] == 0
        state.update(old_browser)
        self.cp.state = self.s = state
        if independent_day or not s or s.get("phase") == "finished":
            self.save()
        if limit_hit or target_hit:
            return self.halt("daily_limit" if limit_hit else "target_reached",
                             "已达当日沟通硬顶。" if limit_hit else "历史去重成功数已达到画像目标。")
        try:
            driver = self.browser()
            driver.check()
            try:
                return self.open_first_source()
            except BrowserError as exc:
                if not (restoring and self.args.ack_risk and exc.code == "stale_page"):
                    raise
                self.driver = None
                self.s.update(tab_id=None, work_id=None, target_page=None, bridge_session="boss-submit-" + uuid4().hex[:18])
                return self.open_first_source()
        except BrowserError as exc:
            if independent_day or not s or state.get("round_plan") or s.get("phase") == "finished":
                raise
            failed_driver = self.driver
            self.cp.state = self.s = s
            if state.get("round_id"):
                # Keep the new request on the recoverable queue even if the bridge
                # failed before opening its first page. Recorded attempts retain their own round.
                s.update(round_id=state["round_id"], round_target=state["round_target"])
            self.driver = None
            return self.halt(exc.code, str(exc), handoff_driver=failed_driver)

    def confirm(self):
        self.require("confirm")
        groups = self.read_groups() or self.profile.get("direction_groups") or self.s["page"].get("direction_groups")
        if groups:
            self.s["page"]["direction_groups"] = self.valid_groups(groups)
        self.s["direction_makeup"] = bool(not self.s.get("round_id") and (self.args.direction_makeup or (self.s.get("requirement_revision") and self.s.get("direction_makeup")))
                                          and len(self.s["page"]["direction_groups"]) >= 2)
        self.s["phase"] = "batch"
        self.s.pop("source_confirmation_pending", None)
        if parallel.enabled(self.s):
            result = parallel.begin(self)
        else:
            self.save()
            result = {"next": self.next_step()}
        self.log("profile_confirmed", digest=self.s["profile_hash"], direction_makeup=self.s["direction_makeup"])
        return result

    @staticmethod
    def valid_groups(groups):
        if not isinstance(groups, dict) or any(not isinstance(k, str) or not k.strip() or
                not isinstance(v, list) or not all(isinstance(w,str) and w.strip() for w in v)
                for k,v in groups.items()):
            raise ValueError("方向分组文件应为 {方向名: [关键词, ...]}。")
        return groups

    def read_groups(self):
        return self.valid_groups(read_json(Path(self.args.groups_file))) if self.args.groups_file else None

    def defer_unloaded_source(self, reason):
        """Leave a verified but unpopulated discovery list with its original obligations intact."""
        s = self.s
        keyword = s["page"]["current_keyword"]
        plan = s.get("cross_page") or {}
        serial_feed = plan.get("recommendation_only") and not parallel.enabled(s) and s["page"]["page_type"] == "recommend"
        search = bool(keyword) and s["page"]["page_type"] == "search"
        if (not (search or serial_feed) or s.get("inflight")
                or s.get("phase") not in {"confirm", "batch", "queue"} or s.get("pending_page")
                or full_jd.delivering(s) or plan.get("retry") or plan.get("early_delivery")):
            return False
        if tiers.enabled(s):
            if s["phase"] == "confirm":
                # The first usable source still needs the original profile/group
                # confirmation, whether it is a new search or a revisited one.
                s["source_confirmation_pending"] = True
                s["phase"] = "batch"
            tiers.defer_source_coverage(self, reason)
        else:
            # Ordinary batches lack a parked queue. Leave any outstanding JD
            # or approved candidate in place for the existing recovery path.
            reviewed = s.get("jd_batch_reviews", {})
            if any(job["jobId"] not in reviewed for job in s.get("queue", [])) or (
                    s.get("jd_batch_stage") != "done" and any(r.get("status") == "approved" for r in reviewed.values())):
                return False
            s["batch"].update(exhausted=False, exhaust_verified=False, exhaust_reason=reason)
            for run in reversed(s["page"]["keyword_runs"]):
                if run["keyword"] == keyword:
                    run.update(exhausted=False, incomplete_reason=reason)
                    break
            s["phase"] = "evolve"
        self.save()
        self.log("empty_recommendation_deferred" if serial_feed else "empty_search_deferred", keyword=keyword, reason=reason)
        return True

    def next_batch(self):
        if self.s.get("phase") == "confirm":
            self.confirm()
        self.require("batch")
        s = self.s
        seen = set(s["seen_ids"])
        old = s["batch"]
        driver = self.browser()
        driver.card_exclusions = s.get("card_exclusions", {})
        source_url = driver._page_key(self.expected_url())
        check_window = s.get("jd_batch_stage") == "verify_window"
        extending = check_window or s.get("jd_batch_stage") == "collect_more"
        try:
            result = driver.collect(seen, old.copy(), loaded_only=check_window)
        except BrowserError as exc:
            if exc.code != "empty_list" or not self.defer_unloaded_source(str(exc)):
                raise
            return {"batch": s["batch"], "new_count": 0, "next": self.next_step()}
        jobs = [*result.get("new_jobs", result["jobs"]), *result.get("changed_cards", [])]
        new = result.get("new_jobs", jobs)
        for card in [*jobs, *new]:
            if not card.get("jobId"):
                return self.halt("selector_broken", "采集返回无岗位 ID 的卡片。请检查本地 plan。")
            card["jobId"] = str(card["jobId"])
            card["salary_max_k"] = parse_salary_max_k(card.get("salary", ""))
            card["source_url"] = source_url
        if jobs:
            self.ledger.cache_surface(jobs)
        new_ids = list(dict.fromkeys(str(j["jobId"]) for j in [*new, *jobs] if str(j["jobId"]) not in seen))
        s["seen_ids"].extend(new_ids)
        batch = {**old, **result["state"]}
        extracted = len(s["seen_ids"]) if batch.get("virtualized") else old["total_extracted"] + len(new)
        batch.update(total_cards=len(jobs), total_extracted=extracted, batch_num=old["batch_num"] + int(not extending))
        s["batch"] = batch
        if not extending:
            s.update(queue=[], processed=[], jd_batch_loaded=0, jd_batch_reviews={}, jd_delivery_order=[])
        s["jd_batch_stage"] = "review"
        s["jd_batch_loaded"] += len(new_ids)
        for item in result.get("unidentified", []):
            key = "unidentified:" + str(full_jd.page_number(s)) + ":" + item["observation_key"]
            if key not in s.get("jd_reviews", {}):
                full_jd.record(self, key, dict(item, source_url=source_url, source_tab_id=s["tab_id"]),
                               "incomplete", item["reason"],
                               code="job_identity_unverified")
        s["total_scrolls_all"] += max(0,batch["total_scrolls"] - old["total_scrolls"])
        s["total_batches_all"] += int(not extending)
        if "round_discovered_ids" in s:
            tiers.count_new_discoveries(s, new_ids)
        else:
            s["total_new_all"] += len(new)
        s.update(window=jobs, next_index=1, current_index=0,
                 decision=None, current_jd=None, phase="build" if jobs else "evolve")
        if not jobs:
            full_jd.advance(self, observed_window=True)
        self.save()
        self.log("batch", cards=len(jobs), new=len(new), exhausted=batch["exhausted"])
        return {"batch": batch, "new_count": len(new), "next": self.next_step()}

    def build_queue(self):
        self.require("build")
        return full_jd.build_queue(self)

    def end_page(self):
        p = self.s["page"]
        if p["page_type"] == "search" and self.s["batch"].get("exhaust_verified"):
            for run in reversed(p["keyword_runs"]):
                if run["keyword"] == p["current_keyword"]:
                    run["exhausted"] = True
                    break

    def advance(self):
        return full_jd.advance(self)

    def job(self):
        i = self.s["next_index"]
        if (self.args.index is not None and self.args.index != i) or not (1 <= i <= len(self.s["queue"])):
            raise ValueError(f"岗位序号与当前断点不符，应处理第 {i} 条。")
        return self.s["queue"][i-1]

    def operation_id(self):
        s = self.s
        epoch = s.get("review_epoch")
        prefix = s["session_id"] + (f"/revision-{epoch}" if epoch else "")
        job_id = self.job()["jobId"]
        instruction = job_review.current(s, job_id)
        key = f'{prefix}/{full_jd.page_number(s)}/{s["batch"]["batch_num"]}/{s["next_index"]}'
        if full_jd.delivering(s):
            if tiers.enabled(s):
                key = tiers.operation_id(s, job_id)
            previous = self.ledger.get_operation(key)
            if (previous and previous.get("status") == "rejected" and previous["jobId"] == job_id
                    and previous["session_id"] == s["session_id"] and previous.get("round_id") == s.get("round_id")):
                if instruction:
                    return f'{key}/job-review-{instruction["request"]}'
                if epoch and tiers.enabled(s):
                    return f"{key}/revision-{epoch}"
                if outdated_internship_rejection(previous):
                    return f"{key}/employment-recheck"
            return key
        if instruction and s.get("jd_batch_stage") == "review":
            return f'{prefix}/job-review/{self.job()["jobId"]}/{instruction["request"]}'
        if parallel.enabled(s) and s.get("parallel") and s.get("jd_batch_stage") == "review":
            return f'{prefix}/parallel-review/{self.job()["jobId"]}'
        if tiers.enabled(s) and s["cross_page"].get("retry"):
            return f'{prefix}/cross-page-review/{self.job()["jobId"]}'
        return key

    def read(self):
        self.require("queue", "judgment", "decide")
        return full_jd.read(self)

    def recheck_job(self):
        return job_review.begin(self)

    def read_output(self):
        s = self.s
        result = {"next": self.next_step(), "decision": s["decision"], "job": s["current_jd"],
                  "jd_file": str(self.cp.view_path("current_jd.json")),
                  "decision_file": str(self.cp.view_path("decision.json"))}
        result["stage"] = s["jd_batch_stage"]
        if "review_criteria" in s.get("round_plan", {}):
            result["review_criteria"] = s["round_plan"]["review_criteria"]
        if s["phase"] == "judgment":
            instruction = job_review.current(s, s["current_jd"]["jobId"])
            result["instructions"] = decision_prompt(job_review.effective_profile(self.profile, instruction),
                                                      verified_internship_source=verified_internship_pay_source(
                                                          s, self.job(), s["current_jd"]))
            if instruction:
                result["job_requirement"] = instruction["reason"]
            categories = s.get("round_plan", {}).get("immediate_categories")
            if categories:
                result["immediate_categories"] = categories
                result["instructions"] += ("\n只有完整 JD 与核实的岗位信息满足本轮某一即时类别的全部条件时，"
                                           "在 APPROVE 中写 immediate_match，category 为该类别名，evidence 为逐项支持判断的"
                                           "正文引文或岗位字段原值数组。其他批准项省略 immediate_match，按常规排序。")
            if tiers.enabled(s):
                labels = self.s["round_plan"]["cross_page_priority"]["tiers"]
                result["instructions"] += ("\n本轮每条 APPROVE 的 tier 必须为本轮传入的档名。"
                                           "按当前岗位的实际雇主与职责对照本轮分档条件，档内用 priority 排序。档位顺序 "
                                           + json.dumps(labels, ensure_ascii=False))
        return result

    def write_decision(self):
        self.require("judgment", "decide")
        if self.s["jd_batch_stage"] != "review":
            raise ValueError("本批已完成核查，发送阶段须沿用已排序的审批。")
        job = self.job()
        if self.s.get("decision") and self.s["decision"].get("automatic"):
            raise ValueError("该条已由规则或去重自动排除。")
        a = self.args
        data = read_json(Path(a.decision_file)) if a.decision_file else {"decision":a.decision, "reason":a.reason}
        if not isinstance(data,dict) or str(data.get("decision","")).upper() not in {"APPROVE","REJECT"}:
            raise ValueError("最终决策须为 APPROVE 或 REJECT。需要补读 JD 时执行 read --reread。")
        if getattr(a, "priority", None) is not None:
            data["priority"] = a.priority
        for key in ("sub", "evidence"):
            path, raw = getattr(a, key + "_file"), getattr(a, key + "_json")
            if raw is not None:
                try:
                    data[key] = json.loads(raw)
                except ValueError as exc:
                    raise ValueError(f"--{key}-json 无效：{exc}") from exc
            if path is not None:
                try:
                    data[key] = json.loads(Path(path).read_text(encoding="utf-8-sig"))
                except (OSError, ValueError) as exc:
                    raise ValueError(f"--{key}-file 不可读或 JSON 无效：{exc}") from exc
        if a.decision_file and not data.get("jobId"):
            raise ValueError("决策文件缺少 jobId，无法归属到当前已读岗位。")
        if (data.get("jobId", job["jobId"]) != job["jobId"] or
                (self.s.get("current_jd") or {}).get("jobId") != job["jobId"]):
            raise ValueError("决策身份与当前岗位不符。")
        if data["decision"].upper() == "REJECT" and not str(data.get("reason") or "").strip():
            raise ValueError("REJECT 须说明排除理由。")
        data.update(decision=data["decision"].upper(), jobId=job["jobId"], reason=str(data.get("reason") or ""))
        if parallel.enabled(self.s) and data["decision"] == "APPROVE" and "tier" not in data:
            order = self.s["cross_page"]["tiers"]
            if len(order) == 1:
                data["tier"] = order[0]
        data = decision_metadata(data)
        validate_full_jd_decision(data, self.s["current_jd"])
        validate_immediate_match(data, self.s["current_jd"], self.s.get("round_plan", {}).get("immediate_categories", {}))
        if tiers.enabled(self.s):
            tiers.validate_decision(self.s, data)
        sub = data.get("sub") or {}
        profile = job_review.effective_profile(self.profile, job_review.current(self.s, job["jobId"]))
        required = [key for key in LABELS if key != "location" or work_city(profile)]
        missing = [f"sub.{key}" for key in required if not sub.get(key)] if isinstance(sub, dict) else ["sub"]
        self.s.update(decision=data, phase="decide")
        self.save()
        return {"next": self.next_step(), "decision": data, "warnings": [], "missing_fields": missing,
                "jd_file": str(self.cp.view_path("current_jd.json"))}

    def audit(self, decision, gate):
        append_log(self.root / "decision_audit.jsonl", {
            "jobId": decision["jobId"], "session_id": self.s["session_id"],
            "company": (self.s.get("current_jd") or {}).get("company"), "tier": decision.get("tier"),
            "decision": decision["decision"], "prompt_version": gate.get("prompt_version"),
            "mode": gate["mode"], "evidence_ok": gate["evidence_ok"], "errors": gate["errors"],
            "warnings": gate["warnings"], "sub_report": gate["sub_report"]})

    def record_delivery_event(self, driver, stage, details, *, receipt=None):
        s = self.s
        intent = s.get("inflight")
        if not intent or not intent.get("round_id") or s.get("phase") != "sending":
            return
        binding = s.get("source_tabs",{}).get(str(getattr(driver,"tab_id",None))) or {}
        if (binding.get("borrowed") is not False or binding.get("released")
                or binding.get("tab_id") != driver.tab_id or not binding.get("url")
                or binding.get("created_in_round") != intent["round_id"]
                or binding.get("session") != s.get("bridge_session")
                or not s.get("account_name") or s["account_name"] != driver.expected_user):
            return
        signals = {"surface":{"portaled_greeting","dialog","feedback","none"},
                   "signal":{"bound_confirmation","unbound_confirmation","unhandled_portaled_confirmation",
                             "failure_notice","delivery_notice","explicit_confirmation","generic_confirmation",
                             "ambiguous_delivery_notice","unidentified_dialog","none"},
                   "label":{"好","知道了"}}
        event = {"stage":stage}
        for k,v in details.items():
            if k in signals and isinstance(v,str) and v in signals[k]:
                event[k] = v
            elif k == "dialogs" and type(v) is int and 0 <= v <= 8:
                event[k] = v
            elif k in {"recipient_bound","click_acknowledged","explicit_control","panel_verified","bound_submit_action"} and type(v) is bool:
                event[k] = v
        trace = intent.setdefault("delivery_observations",[])
        if not trace or {k:v for k,v in trace[-1].items() if k != "at"} != event:
            if len(trace) < 16:
                trace.append(dict(event,at=now().isoformat()))
                self.cp.save(refresh_views=False)
            elif stage == "bound_delivery_observed":
                trace[-1] = dict(event,at=now().isoformat())
                self.cp.save(refresh_views=False)
        if (stage == "confirmation_action" and not intent.get("guarded_submit_action")
                and all(event.get(k) is True for k in ("click_acknowledged","explicit_control","bound_submit_action"))
                and any(e.get("stage") == "begin_acknowledged" and e.get("recipient_bound") is True for e in trace)):
            intent["guarded_submit_action"] = {
                "kind":"bound_explicit_send","operation_id":intent["operation_id"],"jobId":intent["jobId"],
                "round_id":intent["round_id"],"session_id":s["session_id"],"account_name":s["account_name"]
            }
            self.cp.save(refresh_views=False)
        if receipt is not None and stage == "bound_delivery_observed" and not intent.get("guarded_delivery_receipt"):
            expected = {"已向BOSS发送消息","招呼已发送","招呼发送成功"}
            if (not any(e.get("stage") == "begin_acknowledged" and e.get("recipient_bound") is True for e in trace)
                    or receipt.get("evidence") not in expected or receipt.get("evidence") != receipt.get("detail")
                    or not is_confirmed_delivery({"status":receipt.get("status"),"receipt":receipt})):
                return
            intent["guarded_delivery_receipt"] = {
                "operation_id":intent["operation_id"],"jobId":intent["jobId"],"round_id":intent["round_id"],
                "session_id":s["session_id"],"bridge_session":s["bridge_session"],"account_name":s["account_name"],
                "source_tab_id":driver.tab_id,"source_url":binding["url"],"proof":receipt["evidence"]
            }
            self.cp.save(refresh_views=False)

    def daily_usage_path(self, day, account):
        return self.root/"native_daily_usage"/(day+"-"+digest(account)+".json")

    def remember_daily_usage(self, driver, advisory, observed_at):
        """Remember a real, dated aggregate separately from job delivery receipts."""
        s=self.s
        account=s.get("account_name")
        tid=driver.tab_id
        source=(s.get("source_tabs") or {}).get(str(tid)) or {}
        day=observed_at.date().isoformat()
        if ((advisory.get("used"),advisory.get("remaining"),advisory.get("label")) != (120,30,"好")
                or not account or driver.expected_user != account or day != s.get("date") or day != now().date().isoformat()
                or not driver._page_key(source.get("url")) or driver._page_key(advisory.get("url")) != driver._page_key(source["url"])
                or source.get("session") != s.get("bridge_session") or source.get("session") != driver.session
                or source.get("borrowed") is not False or source.get("released") or source.get("tab_id") != tid
                or not s.get("round_id") or source.get("created_in_round") != s["round_id"]
                or tid in s.get("retained_tab_ids",()) or tid == (s.get("archived_receipt_hold") or {}).get("tab_id")):
            return
        path=self.daily_usage_path(day,account)
        if path.exists():
            return  # The same acknowledged snapshot cannot reset or advance the denominator.
        write_json(path,{"date":day,"account":account,"used":120,"remaining":30,
                         "observed_at":observed_at.isoformat()})

    def acknowledge_quota(self):
        s, a = self.s, self.args
        tid = a.tab_id
        source = s.get("source_tabs",{}).get(str(tid)) or {}
        kept = s.get("archived_receipt_hold") or {}
        if (not execution_roles.operational(s) or not s.get("round_id") or not s.get("account_name")
                or not s.get("bridge_session") or s.get("inflight") or s.get("subagent_wave")
                or s.get("pending_revision") or not source.get("url") or source.get("released")
                or source.get("tab_id") != tid or source.get("created_in_round") != s["round_id"]
                or source.get("session") != s["bridge_session"] or source.get("borrowed") is not False
                or tid == kept.get("tab_id") or tid in s.get("retained_tab_ids",())):
            raise ValueError("仅可在当前执行者同账号且已登记的原任务页确认这条真实软提醒。")
        driver = Browser(tab_id=tid,session=s["bridge_session"],daemon_url=a.daemon_url,expected_url=source["url"])
        driver.expected_user = s["account_name"]
        driver.host_identity_only = True
        driver.verified_daily_usage = lambda advisory,stamp: self.remember_daily_usage(driver,advisory,stamp)
        try:
            result = driver.acknowledge_quota_advisory(a.advisory_button)
        except BrowserError as exc:
            # This standalone aid cannot rewrite an existing consecutive-unknown
            # pause, even when an additional genuine platform stop is found.
            marker = self.root/"batch_delivery_stop.json"
            if exc.code in round_lifecycle.PLATFORM and not read_json(marker):
                write_json(marker,{"code":exc.code,"detail":str(exc),"tab_id":tid,"at":now().isoformat()})
                self.log("quota_advisory_observation_stop",code=exc.code,tab_id=tid)
            return {"quota_acknowledged":False,"code":exc.code,"detail":str(exc),
                    "phase":s["phase"],"next":self.next_step()}
        if result.get("quota_acknowledged"):
            self.log("verified_soft_quota_dismissed",tab_id=tid,label=result["label"])
        return {**result,"phase":s["phase"],"next":self.next_step()}

    def commit(self, job, decision, status, detail, operation_id, **extra):
        s = self.s
        for field in ("tier", "priority"):
            if field in decision:
                extra[field] = decision[field]
        if decision.get("immediate_match") and full_jd.delivering(s):
            extra["immediate_match"] = decision["immediate_match"]
        round_id = (s.get("inflight") or s).get("round_id")
        if round_id:
            extra["round_id"] = round_id
        snapshot = {**job, **{k: v for k, v in (s.get("current_jd") or {}).items()
                              if k not in {"surface_info", "index"} and v not in (None, "")}}
        return self.ledger.record(s["session_id"], snapshot, status, decision["decision"], decision["reason"],
                        detail, decision.get("evidence"), operation_id=operation_id, index=s["next_index"],
                        keyword=self.outcome_keyword(job["jobId"]), sub_verdicts=decision.get("sub"),
                        attempted_at=(s.get("inflight") or {}).get("started_at"),
                        source_date=s["date"], decision_source="rule" if decision.get("automatic") else "semantic",
                        **extra)

    def outcome_keyword(self, job_id):
        cross = self.s.get("cross_page", {})
        if full_jd.delivering(self.s) and job_id in cross.get("candidates", {}):
            return cross["candidates"][job_id]["keyword"]
        if (not self.s.get("round_plan", {}).get("subagent_count") and
                (cross.get("retry") or {}).get("job", {}).get("jobId") == job_id):
            return cross["retry"]["keyword"]
        return self.s["page"]["current_keyword"]

    def coverage(self):
        p = self.s["page"]
        groups = p.get("direction_groups") or {}
        complete, successes = {}, {}
        for group, words in groups.items():
            runs = [r for r in p["keyword_runs"] if (r.get("direction") or
                    next((g for g, keys in groups.items() if r["keyword"] in keys), "")) == group]
            complete[group] = len({r["keyword"] for r in runs if r["exhausted"]})
            successes[group] = sum(r["delivered"] for r in runs)
        return complete, successes

    def target_state(self):
        s = self.s
        if self.ledger.today_success() >= self.plan["limits"]["fatal"]:
            return "daily_limit"
        if self.target_progress()["remaining"]:
            return ""
        if s.get("round_id"):
            return "target_reached"
        if s.get("direction_makeup"):
            completed, _ = self.coverage()
            if any(n < 2 for n in completed.values()):
                return "makeup"
        return "target_reached"

    def _reviewed_result(self, record):
        if record.get("status") != "unknown" or not record.get("operation_id"):
            return record
        op = record["operation_id"]
        review = self.ledger.get_operation(op + "/review") or {}
        if (review.get("reviewed_operation") == op and review.get("jobId") == record.get("jobId")
                and review.get("round_id") == self.s.get("round_id")
                and (self.s.get("round_id") or review.get("session_id") == self.s.get("session_id"))
                and (review.get("manual_review") or is_confirmed_delivery(review))):
            return dict(record, status=review["status"], detail=review["detail"], receipt=review["receipt"],
                        receipt_review=bool(review.get("receipt_review")), reviewed_operation=op,
                        account_name=review.get("account_name"), keyword=review.get("keyword"))
        return record

    def _apply_result_review(self, item, reviewed):
        if item.get("status") != "unknown" or reviewed["status"] == "unknown":
            return
        if reviewed["status"] == "success":
            runs = self.s["page"]["keyword_runs"]
            index = item.get("keyword_run")
            keyword = reviewed.get("keyword")
            if index is None and keyword:
                # Older checkpoints lack the run index. Attribute only an unambiguous source.
                matches = [i for i, run in enumerate(runs) if run["keyword"] == keyword]
                index = matches[0] if len(matches) == 1 else None
            if type(index) is int and 0 <= index < len(runs) and runs[index]["keyword"] == keyword:
                runs[index]["delivered"] += 1
        item.update(status=reviewed["status"], detail=reviewed["detail"])

    def _restore_reviewed_outcomes(self):
        # A ledger review can commit before either its candidate or its result is saved.
        candidates = (self.s.get("cross_page") or {}).get("candidates", {})
        unresolved = {(r["jobId"], r["operation_id"]): r for r in self.s.get("results", [])
                      if r.get("status") == "unknown" and r.get("jobId") and r.get("operation_id")}
        operations = set(unresolved)
        operations.update((key, c["operation_id"]) for key, c in candidates.items()
                          if c.get("status") == "unconfirmed" and c.get("operation_id"))
        for key, op in operations:
            item = unresolved.get((key, op))
            row = self._reviewed_result(dict(jobId=key, operation_id=op, status="unknown"))
            if item is not None:
                self._apply_result_review(item, row)
            candidate = candidates.get(key)
            if (row["status"] == "success" and candidate and candidate.get("status") == "unconfirmed"
                    and candidate.get("operation_id") == op):
                candidate.update(status="confirmed", reason=row["detail"])

    def complete(self, row):
        s = self.s
        stop_detail = row.get("detail")
        row = self._reviewed_result(row)
        job = self.job()
        intent = s.get("inflight") or {}
        if (row["jobId"] != job["jobId"] or row["session_id"] != s["session_id"]
                or (intent and row.get("round_id") != intent.get("round_id"))):
            if intent:
                raise ValueError("原操作的台账与正在核账的岗位或轮次不符，保留发送意图。")
            return full_jd.incomplete(self, job, "operation_conflict", "原操作编号已有另一岗位或会话的记录，需核实。")
        i = s["next_index"]
        if i not in s["processed"]:
            s["processed"].append(i)
        if row["jobId"] not in s["page_done_ids"]:
            s["page_done_ids"].append(row["jobId"])
        item = {k: row.get(k) for k in (
            "index","jobId","title","decision","reason","status","detail","operation_id")}
        s["results"].append(item)
        keyword = row.get("keyword") or self.outcome_keyword(row["jobId"])
        runs = s["page"]["keyword_runs"]
        if keyword and row["status"] in {"success", "unknown"}:
            for index in reversed(range(len(runs))):
                if runs[index]["keyword"] == keyword:
                    item["keyword_run"] = index
                    if row["status"] == "success":
                        runs[index]["delivered"] += 1
                    break
        if row["decision"] == "APPROVE" or s["unknown_streak"] >= UNCONFIRMED_PAUSE_LIMIT:
            self.sync_receipt_streak()
        if row["decision"] == "APPROVE":
            s["selector_streak"] = s["selector_streak"]+1 if row.get("outcome_code") == "selector_broken" else 0
        s.update(inflight=None, current_jd=None, decision=None)
        tiers.note_outcome(self, row)
        if not full_jd.upgrade_checkpoint(s, self.ledger, reconciled=True):
            full_jd.advance_after_attempt(self)
        self.log("job_result", jobId=row["jobId"], status=row["status"], operation_id=row["operation_id"])
        code = row.get("halt_after")
        if code:
            return self.halt(code, stop_detail, incident_tab=row.get("incident_tab"))
        if (s["unknown_streak"] >= UNCONFIRMED_PAUSE_LIMIT and
                getattr(self, "healthy_receipt_tail", 0) < UNCONFIRMED_PAUSE_LIMIT):
            return self.halt("consecutive_unknown", "连续缺少回执，且缺少账号、页面和岗位均正常的完整证据；保留原操作，不重发。")
        if s["selector_streak"] >= 3:
            return self.halt("selector_broken", "连续三次未能定位沟通控件。")
        limit = self.target_state()
        if limit in {"daily_limit", "target_reached"}:
            return self.halt(limit, "已达当日沟通硬顶。" if limit == "daily_limit" else "累计去重成功数已达画像目标。")
        if limit == "makeup" and s["page"]["page_type"] == "recommend":
            # Leave the recommendation page at a committed job boundary. Subsequent
            # work consumes only a newly collected and identity-checked search queue.
            s["phase"] = "evolve"
        self.save()
        # The combined sender has already committed the receipt and checkpoint. Full exports
        # are rendered at status, reconcile, halt or finish, outside the next send's critical path.
        if row["decision"] == "APPROVE" and (self.args.step != "deliver-reviewed" or row["status"] != "success"
                                            or row.get("receipt_review")):
            self.report()
        next_step = self.next_step()
        result = {"status": row["status"], "detail":row["detail"], "next":next_step, **self.target_progress()}
        if row["status"] == "unknown":
            # This attempt has already been durably recorded; an isolated
            # timeout is not a request to revisit the job or contact the user.
            # Keep the existing capacity/drain guard if it limits further work.
            held = next_step == "reconcile" or bool(self.round_wait())
            result["receipt_follow_up"] = "hold_for_original_proof" if held else "retain_and_continue"
        return result

    def predelivery_quota_allowed(self, driver, job_id, advisory):
        """Only the operational executor re-reading this approved native page may acknowledge it."""
        s = self.s
        candidate = (s.get("cross_page") or {}).get("candidates", {}).get(job_id) or {}
        tid = candidate.get("source_tab_id")
        source = (s.get("source_tabs") or {}).get(str(tid)) or {}
        wave = s.get("subagent_wave") or {}
        if ((advisory.get("used"), advisory.get("remaining"), advisory.get("label")) != (120,30,"好")
                or not execution_roles.operational(s) or self.args.step != "deliver-reviewed"
                or s.get("phase") not in {"queue","decide"} or s.get("inflight")
                or s.get("pending_revision") or s.get("serial_safety_incident")
                or "safety_source" in (s.get("parallel") or {}) or read_json(self.root/"batch_delivery_stop.json")
                or wave.get("draining") or any(t.get("tab_id") == tid for t in wave.get("tickets",()))
                or candidate.get("status") != "ready" or type(tid) is not int
                or tid == (s.get("archived_receipt_hold") or {}).get("tab_id")
                or tid in s.get("retained_tab_ids",()) or source.get("released")
                or source.get("borrowed") is not False or source.get("tab_id") != tid
                or not s.get("round_id") or source.get("created_in_round") != s["round_id"]
                or not s.get("bridge_session") or candidate.get("bridge_session") != s["bridge_session"]
                or source.get("session") != driver.session or driver.session != s["bridge_session"]
                or not s.get("account_name") or candidate.get("account_name") != s["account_name"]
                or driver.expected_user != s["account_name"] or driver.tab_id != tid
                or not source.get("url") or candidate.get("source_url") != source["url"]
                or driver.expected_url != source["url"] or driver._page_key(advisory.get("url")) != source["url"]
                or getattr(driver,"review_tab",None) is not None or getattr(driver,"_active_saved_url",None)):
            return False
        if wave:
            from subagent_coordinator import wave_incident
            if wave_incident(s):
                return False
        return True

    def deliver_reviewed(self):
        """Consume one coordinator-selected approval. Replaying a command cannot send the next job."""
        self.require("queue", "decide")
        s = self.s
        if not s.get("parallel") or not tiers.enabled(s) or not full_jd.delivering(s):
            raise ValueError("当前没有已排定的并行审核候选。")
        job = self.job()
        key = job["jobId"]
        if self.args.job_id != key:
            raise ValueError("指定的岗位 ID 与当前排定的发送岗位不符。")
        if execution_roles.enabled(s) and not Browser.can_route_job_id(job):
            raise execution_roles.ExecutionDenied("job_identity_unverified", "无法核实当前排定岗位的原始编号。")
        previous = self.ledger.get_operation(self.operation_id())
        if previous:
            return self.complete(previous)
        if self.ledger.delivery_blocks(s, (key,)):
            return full_jd.skip(self, job, "duplicate", "already_recorded", "本轮已处理，或该岗位已有尚待核对的发送。")
        pending = self.round_wait()
        if pending:
            return {"status": "awaiting_receipts", "next": "reconcile", "pending": pending,
                    **self.target_progress()}
        if execution_roles.enabled(s):
            discrepancy = execution_roles.clearance(self)
            if discrepancy:
                return full_jd.incomplete(self, job, "independent_audit_hold",
                                          "独审未确认同档可投：" + discrepancy["reason"])
        # Restore this source and compare a fresh, fully expanded JD. The exact
        # soft notice may arrive during that read, before Browser.deliver starts.
        driver = self.browser() if execution_roles.operational(s) else None
        if driver is not None:
            driver.predelivery_quota_guard = lambda advisory: self.predelivery_quota_allowed(driver, key, advisory)
            driver.after_predelivery_quota = lambda advisory: self.log(
                "verified_soft_quota_dismissed",tab_id=driver.tab_id,label=advisory["label"],stage="predelivery_recheck")
        try:
            observed = full_jd.read(self, prepare_delivery=True)
        finally:
            if driver is not None:
                driver.predelivery_quota_guard = driver.after_predelivery_quota = None
        if not observed.get("ready_to_contact"):
            return observed
        # The old two-command route checked the current profile and day again between read and decide.
        if digest(load_run_profile(self.binding)) != s["profile_hash"]:
            return self.halt("profile_changed", "复核期间画像已修改，请重新确认。")
        if s["date"] != now().date().isoformat():
            return self.halt("day_changed", "自然日已变更，须重新初始化今日任务。")
        if self.city_marker:
            self.check_current_page()
        stop = read_json(self.root / "batch_delivery_stop.json")
        if stop:
            return self.halt(stop["code"], stop.get("detail") or "独立批次已暂停。")
        limit = self.target_state()
        if limit in {"daily_limit", "target_reached"}:
            return self.halt(limit, "已达平台当日限额或本轮目标。")
        return self.decide()

    def decide(self):
        if self.s.get("phase") == "judgment":
            edited = self.cp.view_path("decision.json")
            if isinstance(read_json(edited), dict):
                self.args.decision_file = str(edited)
                self.write_decision()
        self.require("decide")
        s = self.s
        job = self.job()
        decision = dict(s["decision"])
        if decision.get("jobId") != job["jobId"] or s["current_jd"].get("jobId") != job["jobId"]:
            raise ValueError("决策与当前岗位不匹配。")
        jd = s["current_jd"]
        if job["jobId"] in s.get("held_identity_sources", {}):
            return full_jd.incomplete(self, job, "job_identity_unverified", "原来源身份冲突仍未解决。")
        if s["jd_batch_stage"] == "review":
            return full_jd.review_decision(self, job, jd, decision)
        op = self.operation_id()
        previous = self.ledger.get_operation(op)
        if previous:
            return self.complete(previous)
        invalid = full_jd.pending_approval(s, job)
        if invalid:
            return full_jd.incomplete(self, job, "job_identity_unverified", invalid)
        if self.ledger.delivery_blocks(s, (job["jobId"],)):
            return full_jd.skip(self, job, "duplicate", "already_recorded", "本轮已处理，或该岗位已有尚待核对的发送。")
        profile = job_review.effective_profile(self.profile, job_review.current(s, job["jobId"]))
        effective, gate = apply_review_policy(job, profile, jd, decision, state=s)
        self.audit(decision, gate)
        decision = effective
        if decision["decision"] == "REJECT":
            row = self.commit(job, decision, "rejected", decision["reason"], op)
            return self.complete(row)
        if decision["decision"] != "APPROVE":
            raise ValueError("等待 Dot 对完整 JD 作出最终判定。")
        pending = self.round_wait()
        if pending:
            return {"status": "awaiting_receipts", "next": "reconcile", "pending": pending,
                    "detail": "余下名额已有待核发送。有本次送达依据时可按原操作号补录。", **self.target_progress()}
        if self.target_state() == "makeup":
            completed, successes = self.coverage()
            group = (s["page"]["keyword_runs"][-1].get("direction") if s["page"]["keyword_runs"] else "")
            if group not in completed or completed[group] >= 2 or successes[group] > 0:
                return self.complete(self.commit(job, decision, "skipped",
                         "累计目标已完成，当前仅核对同权方向的岗位覆盖。", op))
        if not tiers.quota_allows(self, decision.get("tier")):
            # Reconciliation or a resumed checkpoint may change the balance after selection.
            # Keep the original approval and let the scheduler choose an eligible job.
            if s.get("jd_batch_stage") == "stream":
                tiers.continue_stream(self)
            elif s.get("jd_batch_stage") == "immediate":
                full_jd.advance_after_attempt(self)
            else:
                tiers.advance(self)
            self.save()
            return {"status": "quota_deferred", "jobId": job["jobId"], "next": self.next_step()}
        if s.get("jd_batch_stage") == "immediate" or decision.get("immediate_match"):
            expected_fields = validate_immediate_match(decision, jd, s["round_plan"]["immediate_categories"])
            if expected_fields is None:
                raise ValueError("本轮即时审批缺少匹配类别，请复核原岗位。")
            jd = dict(jd, immediate_fields=expected_fields)
        check_stop_requested()
        execution_roles.clearance(self)
        # Commit the intent before a click can reach the other side of the bridge.
        s.update(phase="sending", decision=decision, inflight=dict(operation_id=op, jobId=job["jobId"],
                 index=s["next_index"], started_at=now().isoformat()))
        if s.get("round_id"):
            s["inflight"]["round_id"] = s["round_id"]
        self.save()
        self.log("contact_intent", **s["inflight"])
        try:
            driver = self.browser()
            driver.record_delivery_event = lambda stage, details, *, receipt=None: self.record_delivery_event(
                driver, stage, details, receipt=receipt)
            result = driver.deliver(job, jd)
        except StopRequested:
            if self.driver is None or not getattr(self.driver, "attempted", False):
                s.update(inflight=None, phase="decide")
                self.save()
            raise
        except BrowserError as exc:
            if exc.code == "stream_busy" and not getattr(exc, "attempted", True):
                s.update(inflight=None, phase="parallel_discovery", jd_batch_stage=None, next_index=0,
                         current_index=0, queue=[], current_jd=None, decision=None)
                self.save()
                return {"status": "awaiting_review", "next": self.next_step()}
            if not getattr(exc, "attempted", True) and exc.code == "contact_state_unverified":
                row = self.commit(job, decision, "skipped", str(exc), op, outcome_code=exc.code,
                                  receipt={"status":"skip", "evidence_kind":exc.code, "detail":str(exc)})
                return self.complete(row)
            if (not getattr(exc, "attempted", True)
                    and exc.code in {"incomplete_jd", "stale_job", "job_identity_unverified"}):
                return full_jd.incomplete(self, job, exc.code, exc)
            if exc.code in {"wrong_landing", "empty_list"} and not getattr(exc, "attempted", True):
                s.update(inflight=None, phase="queue", current_jd=None, decision=None)
                return self.halt(exc.code, str(exc))
            if exc.code in {"daily_limit","comm_limit","risk_control","auth_fail","account_mismatch",
                            "wrong_landing","empty_list","day_changed"}:
                if not getattr(exc, "attempted", True):
                    s.update(inflight=None, phase="decide")
                    return self.halt(exc.code, str(exc))
                observations = s["inflight"].get("delivery_observations")
                extras = {"receipt":{"status":"unknown","delivery_observations":observations}} if observations else {}
                row = self.commit(job, decision, "unknown", str(exc), op, halt_after=exc.code, outcome_code=exc.code, **extras)
                return self.complete(row)
            if not getattr(exc, "attempted", True):
                if exc.code == "selector_broken":
                    row = self.commit(job, decision, "failed", str(exc), op, outcome_code=exc.code)
                    return self.complete(row)
                s.update(inflight=None, phase="decide")
                return self.halt(exc.code, str(exc))
            return self.halt("interrupted_delivery", str(exc))
        status = {"skip":"skipped","fail":"failed"}.get(result["status"], result["status"])
        if status not in {"success","skipped","unknown","failed"}:
            return self.halt("interrupted_delivery", f"投递结果待人工核对：{status}")
        detail = result["detail"]
        if status == "success" and not is_confirmed_delivery({"status": status, "receipt": result}):
            status = "unknown"
            detail = "缺少当前岗位的送达确认，待核账。" + detail
        popup_error = result.get("popup_cleanup_error")
        cleanup_error = popup_error or result.get("source_restore_error")
        extra = {}
        if status in {"skipped","failed"} and getattr(driver,"attempted",None) is False:
            extra["contact_attempted"] = False
        if cleanup_error:
            # Commit the original receipt before applying the subsequent page stop.
            extra["halt_after"] = cleanup_error["code"]
            detail += ("；关闭回执弹窗时需要复核：" if popup_error else "；返回原列表时需要复核：") + cleanup_error["detail"]
        if s["inflight"].get("delivery_observations"):
            result["delivery_observations"] = list(s["inflight"]["delivery_observations"])
        timeout = result.pop("verified_timeout_scope", None)
        binding = s.get("source_tabs",{}).get(str(getattr(driver,"tab_id",None))) or {}
        if (status == "unknown" and not cleanup_error and result["status"] == "unknown"
                and timeout and isinstance(timeout,dict) and s.get("round_id") and s.get("work_id")
                and s.get("account_name") and s.get("bridge_session") and binding.get("url")
                and binding.get("tab_id") == driver.tab_id == timeout.get("source_tab_id")
                and job.get("source_tab_id", s.get("tab_id")) == driver.tab_id
                and binding.get("borrowed") is False and not binding.get("released")
                and s["round_id"] == binding.get("created_in_round")
                and binding.get("session") == s["bridge_session"]
                and driver.tab_id not in s.get("retained_tab_ids", ())
                and (timeout.get("jobId"),timeout.get("account_name"),timeout.get("bridge_session"),
                     timeout.get("source_url"),timeout.get("work_id")) ==
                    (job["jobId"],s["account_name"],s["bridge_session"],list_page_key(binding["url"],self.plan["urls"]),s["work_id"])
                and timeout.get("source_url")
                and any(e.get("stage") == "begin_acknowledged" and e.get("recipient_bound") is True
                        for e in s["inflight"].get("delivery_observations",()))):
            result["verified_timeout_scope"] = {
                **timeout, "kind":"normal_owned_page", "operation_id":op,
                "session_id":s["session_id"], "round_id":s["round_id"]}
        # A completed explicit action is not delivery, eligibility, or permission
        # to continue. A failed, skipped, conflicting or interrupted result is
        # deliberately not credited even if a control was clicked.
        if (status in {"success","unknown"} and s["inflight"].get("guarded_submit_action")
                and not cleanup_error and result.get("evidence_kind") not in
                    {"multiple_receipt_surfaces","conflicting_notices","post_click_unavailable"}):
            result["verified_submit_action"] = dict(s["inflight"]["guarded_submit_action"])
        row = self.commit(job, decision, status, detail, op, receipt=result, **extra)
        return self.complete(row)

    def reset_failed(self):
        s = self.s
        if s.get("inflight"):
            raise ValueError("请先核对中断的发送，再归档失败记录。")
        result = self.ledger.reset_failed(include_terminal=self.args.include_terminal)
        if s:
            # Also recover if SQLite committed a previous reset just before a power
            # loss. Only absent, previously failed operations are eligible for removal.
            removed = set(result["operation_ids"])
            removed_jobs = set(result["job_ids"])
            for row in s["results"]:
                op = row.get("operation_id")
                if row.get("status") == "failed" and op and op not in removed and self.ledger.get_operation(op) is None:
                    removed.add(op)
                    removed_jobs.add(row["jobId"])
            if removed:
                s["results"] = [r for r in s["results"] if r.get("operation_id") not in removed]
                eligible = removed_jobs - self.ledger.delivery_blocks(s, removed_jobs)
                s["page_done_ids"] = [jid for jid in s["page_done_ids"] if jid not in eligible]
                prefix = f'{s["session_id"]}/{full_jd.page_number(s)}/{s["batch"]["batch_num"]}/'
                released = {i for i, job in enumerate(s["queue"], 1)
                            if job["jobId"] in eligible and prefix + str(i) in removed}
                s["processed"] = [i for i in s["processed"] if i not in released]
                if released and s["phase"] in {"queue", "batch", "evolve", "keyword"}:
                    self.advance()
                self.save()
            if result["cleared"]:
                self.log("reset_failed", count=result["cleared"], archive=result["archive"])
        # Refresh the exported views even when recovering a previously committed reset.
        result["report"] = self.report()
        result["next"] = self.next_step()
        return result

    def _after_receipt_review(self, prior, reviewed):
        s = self.s
        self.sync_receipt_streak()
        for item in s.get("results", []):
            if item.get("operation_id") == prior["operation_id"] and item.get("jobId") == prior["jobId"]:
                self._apply_result_review(item, reviewed)
        immediate = prior.get("immediate_match") and prior.get("session_id") == s.get("session_id")
        same_round = prior.get("round_id") and prior["round_id"] == s.get("round_id")
        if (same_round or immediate) and tiers.enabled(s):
            candidate = s["cross_page"]["candidates"].get(prior["jobId"])
            if candidate and candidate.get("operation_id") == prior["operation_id"]:
                candidate.update(status="confirmed" if is_confirmed_delivery(reviewed) else "unconfirmed",
                                 reason=reviewed["detail"])
        self.cp.save(refresh_views=False)
        self.log("chat_receipt_confirmed" if reviewed.get("receipt_review") else "manual_review", jobId=prior["jobId"], outcome=reviewed["status"])
        receipt_hold = (s.get("phase") == "halted" and s.get("stop_reason") in
                        {"consecutive_unknown", "receipt_streak_resolved", "message_receipt_recheck"})
        if ((same_round or immediate) and (s.get("phase") not in {"finished", "halted"} or receipt_hold)
                and (receipt_hold or immediate or tiers.enabled(s) or not full_jd.reviewing(s))
                and self.target_state() == "target_reached"):
            return self.halt("target_reached", "")
        if s.get("drain_approved") and s.get("phase") not in {"finished", "halted"}:
            round_lifecycle.advance_approved(self)
            self.save()
        elif (same_round and s["phase"] in {"parallel_discovery", "parallel_wait", "tier_hold", "tier_discovery", "tier_next_page"}
              and tiers.offer_stream(self)):
            self.save()
        elif tiers.enabled(s) and s.get("phase") == "tier_hold" and s.get("jd_batch_stage") != "coverage_hold":
            tiers.advance(self)
            self.save()
        return {"status": reviewed["status"], "next": self.next_step(), "report": self.report(),
                **self.target_progress()}

    def reconcile(self):
        s = self.s
        intent = s.get("inflight")
        isolated = s.get("archived_receipt_hold") or {}
        if not intent and isolated and self.args.job_id == isolated["job_id"]:
            op = isolated["operation_id"]
            if self.args.operation_id != op:
                return {"needs_user":True,"pending":{"jobId":isolated["job_id"],"operation_id":op},
                        "detail":"请以旧轮原操作号核账，不在新轮发送。"}
            old = self.ledger.get_operation(op) or {}
            review = self.ledger.get_operation(op+"/review") or {}
            if ((old.get("jobId"),old.get("session_id"),old.get("round_id"),old.get("account_name")) !=
                    (isolated["job_id"],isolated["session_id"],isolated["round_id"],isolated["account"])):
                raise ValueError("封存的操作与原轮台账不一致，未登记结果。")
            if (review.get("reviewed_operation") == op and review.get("round_id") == old["round_id"]
                    and review.get("jobId") == old["jobId"] and review.get("session_id") == old["session_id"]
                    and review.get("manual_review")):
                return {"status":review["status"],"already_reconciled":True,"archived_round_id":old["round_id"],
                        "next":self.next_step(), **self.target_progress()}
            if not self.args.outcome:
                return {"status":"pending","needs_user":False,"archived_round_id":old["round_id"],
                        "pending":{"jobId":old["jobId"],"operation_id":op},"next":self.next_step(),
                        **self.target_progress()}
            if self.args.outcome not in {"success","failed"} or not self.args.reason.strip():
                raise ValueError("封存回执只按已经核实的送达或未送达及相应依据补录。")
            checked = self.ledger.review_attempt(op,self.args.outcome,self.args.reason,existing_job_id=old["jobId"])
            return {**self._after_receipt_review(old,checked),"archived_round_id":old["round_id"]}
        if not intent and not self.args.outcome:
            if self.args.operation_id and self.args.job_id:
                op, key = self.args.operation_id, self.args.job_id
                native = self.ledger.get_operation(op) or {}
                if (native.get("jobId") == key and native.get("round_id") == s.get("round_id")
                        and native.get("session_id") == s.get("session_id")
                        and native.get("account_name") == s.get("account_name")
                        and (native.get("receipt") or {}).get("recovered_original_observation") is True
                        and is_confirmed_delivery(native)):
                    return {"status":"success","already_reconciled":True,"next":self.next_step(),**self.target_progress()}
                reviewed = self._reviewed_result(dict(operation_id=op, jobId=key, status="unknown"))
                if reviewed["status"] != "unknown":
                    self.cp.save(refresh_views=False)
                    return {"status": reviewed["status"], "already_reconciled": True,
                            "next": self.next_step(), "report": self.report(), **self.target_progress()}
        if not intent and tiers.enabled(s) and not s.get("drain_approved"):
            reviewed = tiers.reconcile(self)
            if reviewed is not None:
                return reviewed
        if not intent:
            if not self.args.job_id:
                blocking = self.round_wait()
                pending = blocking or self.ledger.pending_round_contacts(s.get("round_id"))
                if pending and not self.args.outcome:
                    return {"status":"pending", "needs_user":bool(blocking), "pending":pending, "next":self.next_step(),
                            **self.target_progress(), "instructions":"当前岗位页未确认送达，原操作保留待核。"
                            + ("核实后可按原操作号补录。" if blocking else "可从当前断点继续其他岗位。")}
                raise ValueError("当前没有中断的发送。核对已记账的未知结果时请提供 --job-id。")
            outstanding = self.ledger.unresolved_attempts(job_id=self.args.job_id)
            if self.args.operation_id:
                outstanding = [r for r in outstanding if r["operation_id"] == self.args.operation_id]
            if len(outstanding) > 1:
                return {"needs_user": True, "operations": [{"operation_id": r["operation_id"], "time": r["timestamp"],
                        "detail": r.get("detail", "")} for r in outstanding],
                        "instructions": "此岗位有多个独立的待核对回执，请同时指定 --operation-id。"}
            prior = outstanding[0] if outstanding else None
            if not prior:
                raise ValueError("此岗位没有待人工核对的结果。")
            if not self.args.outcome:
                return {"status":"pending", "needs_user":bool(self.round_wait()), "job":prior, "next":self.next_step(),
                        **self.target_progress(), "instructions":"原操作保留待核。取得本人核实的依据后可按原操作号补录。"}
            if self.args.outcome not in {"success", "failed"} or not self.args.reason.strip():
                return {"needs_user":True, "job":prior, "instructions":"请传入 --outcome success 或 failed，并用 --reason 说明已核实的依据。"}
            reviewed = self.ledger.review_attempt(prior["operation_id"], self.args.outcome, self.args.reason)
            return self._after_receipt_review(prior, reviewed)
        op, key, index = intent["operation_id"], intent.get("jobId"), intent.get("index")
        if ((self.args.operation_id and self.args.operation_id != op)
                or (self.args.job_id and self.args.job_id != key)):
            raise ValueError("指定的岗位或操作编号与正在核账的发送意图不符。")
        job = s["queue"][index-1] if type(index) is int and 1 <= index <= len(s["queue"]) else None
        found = self.ledger.get_operation(op)
        guarded = intent.get("guarded_delivery_receipt") or {}
        if not found and not self.args.outcome and not intent.get("chat_finished_at") and not guarded:
            return {"needs_user":True, "inflight":intent, "job":job,
                    "instructions":"原发送中断且没有可归属的回执。请按原操作号登记核实结果；仍无法确认可登记 unknown 后继续。"}
        if (not key or index != s["next_index"] or not job or job.get("jobId") != key
                or (s.get("decision") or {}).get("jobId") != key
                or (s.get("current_jd") or {}).get("jobId") != key):
            raise ValueError("发送意图、待处理岗位与原审批无法对应，保留断点等待核对。")
        if not self.args.outcome and not found and guarded:
            source = s.get("source_tabs",{}).get(str(guarded.get("source_tab_id"))) or {}
            proof = guarded.get("proof")
            if (self.args.operation_id != op or self.args.job_id != key
                    or proof not in {"已向BOSS发送消息","招呼已发送","招呼发送成功"}
                    or (guarded.get("operation_id"),guarded.get("jobId"),guarded.get("round_id")) != (op,key,s.get("round_id"))
                    or (guarded.get("account_name"),guarded.get("session_id"),guarded.get("bridge_session")) !=
                       (s.get("account_name"),s.get("session_id"),s.get("bridge_session"))
                    or guarded.get("source_tab_id") != job.get("source_tab_id")
                    or source.get("borrowed") is not False or source.get("released")
                    or source.get("url") != guarded.get("source_url") or source.get("session") != s.get("bridge_session")
                    or not any(e.get("stage") == "begin_acknowledged" and e.get("recipient_bound") is True
                               for e in intent.get("delivery_observations",()))
                    or not any(e.get("stage") == "bound_delivery_observed" for e in intent.get("delivery_observations",()))):
                return {"needs_user":False,"inflight":intent,"detail":"当次保留证据与精确操作或原页未核实，未计为送达。"}
            found = self.commit(job,s["decision"],"success",proof,op,
                                receipt={"status":"success","evidence_kind":"delivery_notice","evidence":proof,
                                         "recovered_original_observation":True,
                                         "delivery_observations":intent["delivery_observations"]})
        if not self.args.outcome and not found and intent.get("chat_finished_at"):
            found = self.commit(job, s["decision"], "unknown", "原发送已有结束时间，尚待核验。", op,
                                chat_window=dict(started_at=intent.get("chat_started_at") or intent["started_at"], finished_at=intent["chat_finished_at"],
                                                 baseline=intent.get("chat_baseline")))
        if found:
            return self.complete(found)
        if not self.args.outcome or not self.args.reason.strip():
            return {"needs_user":True, "inflight":intent, "job":job,
                    "instructions":"请用 --outcome 和 --reason 登记已核实的结果。"}
        row = self.commit(job, s["decision"], self.args.outcome, self.args.reason, op, receipt={"manual":True})
        if s.get("stop_reason") == "interrupted_delivery":
            s.update(stop_reason="", stop_label="", stop_detail="", stop_at="", stop_manual=False)
        return self.complete(row)

    def park_source(self):
        s, page = self.s, self.s["page"]
        target = s["target_page"]
        if ((target.get("keyword") or "") != page["current_keyword"] or target["tab_id"] != s["tab_id"]
                or target["session"] != s["bridge_session"] or not s["account_name"]):
            raise BrowserError("wrong_landing", "待保存游标与已核实的来源不一致。")
        parked = s["cross_page"].setdefault("parked_sources", {})
        parked[page["current_keyword"]] = {
            "phase": s["phase"], "target": dict(target), "account_name": s["account_name"],
            "progress": deepcopy({key: s[key] for key in SOURCE_PROGRESS}),
            "page": {"page_type": page["page_type"], "current_keyword": page["current_keyword"],
                     "source_number": full_jd.page_number(s), "page_start_delivered": page["page_start_delivered"]}}

    def start_delivery(self):
        reason = self.args.reason.strip()
        if not reason or not tiers.at_review_boundary(self.s):
            raise ValueError("需在本轮核查边界说明自定义转投条件已满足的现场依据。")
        rule = self.s["cross_page"]["discovery_policy"].get("start_delivery_when", {})
        if "condition" not in rule or not tiers.trigger(self, "deliver", reason):
            raise ValueError("未声明自定义转投条件或目前没有可投的已核查候选。")
        self.save()
        return {"cross_page_priority": tiers.summary(self.s), "next": self.next_step()}

    def revisit_source(self):
        self.require("tier_next_page", "tier_discovery")
        plan = self.s["cross_page"]
        keyword, reason = self.args.keyword.strip(), self.args.reason.strip()
        if (keyword not in plan.get("deferred_keywords", {}) or keyword not in plan.get("parked_sources", {})
                or not reason or plan.get("early_delivery") or plan.get("discovery_sealed")):
            raise ValueError("需指明已暂缓的原来源及值得续查的新依据。")
        plan["condition_events"].append({"action": "revisit", "keyword": keyword, "reason": reason,
                                         "counts": dict(plan.get("condition_counts", {}).get(keyword, {}))})
        del plan["deferred_keywords"][keyword]
        stats = plan.get("condition_counts", {}).get(keyword)
        if stats:
            stats["no_new_top"] = 0
        return self.open_page(keyword)

    def evolve(self):
        if tiers.enabled(self.s):
            s = self.s
            if s["phase"] in {"batch", "queue"} and tiers.at_review_boundary(s) and self.args.reason.strip():
                if not tiers.trigger(self, "switch", self.args.reason.strip()):
                    raise ValueError("没有可据此提前离开当前词的自定义条件或现场核查记录。")
                self.save()
                if s["phase"] == "tier_discovery":
                    return {"cross_page_priority": tiers.summary(s), "next": self.next_step()}
            if tiers.adaptive(s) and s["phase"] == "batch":
                if not self.can_pause_source():
                    raise ValueError("请先核查完当前窗口，再切换来源。")
                page = s["page"]
                current = page["current_keyword"]
                policy = s["cross_page"].get("discovery_policy", {})
                if current and ("switch_after_no_new_top" in policy or "switch_when" in policy):
                    raise ValueError("此搜索词须按本轮声明的换词条件切换。")
                source = tiers.next_source(s, exclude=current)
                if source is None:
                    raise ValueError("没有其他待核查来源。可更新未开关键词或继续当前页。")
                self.check_current_page()
                self.park_source()
            else:
                self.require("tier_next_page")
                source = tiers.next_source(s)
                if source is None:
                    raise ValueError("本轮没有待核查的计划来源。")
            return self.open_page(source or None)
        self.require("evolve","keyword")
        p = self.s["page"]
        groups = self.read_groups()
        if groups is not None:
            p["direction_groups"] = groups
        stats = self.ledger.stats(self.s["session_id"])
        advice = keyword_evaluation(self.profile, p, stats["delivered"], stats["cumulative"]["success"])
        self.s["phase"] = "keyword"
        self.save()
        if not self.s.get("round_id"):
            advice["remaining_today"] = max(0, self.s["daily_target"] - stats["today"]["success"])
        return dict(advice, next="navigate-search / add-keyword / finish",
                    **self.target_progress(cumulative=stats["cumulative"]["success"]))

    def set_keywords(self):
        if self.args.keywords_file is None:
            raise ValueError("请用 --keywords-file 指定尚未打开的有序关键词 JSON 数组。")
        terms = read_json(self.args.keywords_file)
        tiers.set_pending_keywords(self.s, terms)
        # An agent can edit the remaining search plan while drafting the
        # current job's decision in decision.json. Only the plan changed.
        self.cp.save(refresh_views=False)
        self.log("set_keywords", pending=tiers.pending_keywords(self.s))
        return {"cross_page_priority": tiers.summary(self.s), "next": self.next_step()}

    def seal_discovery(self):
        tiers.seal_discovery(self)
        self.save()
        self.log("seal_discovery")
        return {"cross_page_priority": tiers.summary(self.s), "next": self.next_step()}

    def add_keyword(self):
        self.require("keyword")
        p = self.s["page"]
        kw = clean_keyword(self.args.keyword, work_city(self.profile))
        if not kw or kw in p["tried_keywords"]:
            raise ValueError("需要尚未试过的有效职位关键词。")
        if kw not in p["evolved_keywords"]:
            p["evolved_keywords"].append(kw)
        if self.args.direction:
            group = p["direction_groups"].setdefault(self.args.direction, [])
            if kw not in group:
                group.append(kw)
        self.save()
        return {"keyword":kw,"next":"navigate-search"}

    def navigate_search(self):
        self.require("keyword")
        kw = clean_keyword(self.args.keyword, work_city(self.profile))
        if not kw or kw in self.s["page"]["tried_keywords"]:
            raise ValueError("关键词为空或已搜索。")
        return self.open_page(kw)

    def recheck_unloaded_source(self, info, old_empty):
        """Revalidate a legacy empty-list stop without scrolling or consuming newly visible work."""
        s = self.s
        if s["phase"] in {"tier_next_page", "tier_discovery"}:
            return
        if info.get("list_unloaded"):
            if (s["phase"] == "tier_hold" and s.get("jd_batch_stage") == "coverage_hold"
                    and s.get("cross_page", {}).get("recommendation_only") and not parallel.enabled(s)):
                tiers.resume(self)
                return
            if not self.defer_unloaded_source(UNLOADED_SOURCE):
                raise BrowserError("empty_list", UNLOADED_SOURCE)
        elif old_empty and s["phase"] == "batch" and s["page"]["page_type"] == "search":
            try:
                self.browser().collect([], {}, loaded_only=True)
            except BrowserError as exc:
                if exc.code != "empty_list" or not self.defer_unloaded_source(str(exc)):
                    raise

    def resume_planned(self):
        s = self.s
        if s.get("inflight"):
            return self.reconcile()
        phase = s["phase"]
        code = s.get("stop_reason")
        today = now().date().isoformat()
        if phase == "finished":
            return {"phase": phase, "next": "init", **self.target_progress()}
        if phase == "halted":
            hard_limit = code == "daily_limit" and s["date"] == today
            needs_ack = s["stop_manual"] and not self.args.ack_risk and code not in RECHECKABLE_PAGE_STOPS
            if hard_limit or needs_ack:
                return {"phase": phase, "code": code, "detail": s.get("stop_detail"), "next": self.next_step(),
                        **self.saved_platform_pause()}
            phase = s["halted_from"]
        if digest(self.profile) != s["profile_hash"]:
            return self.halt("profile_changed", "本轮画像已变更，原计划审批无法沿用。请恢复原配置继续；调整本轮要求请使用 revise-round。")
        safety_page = None
        if s.get("parallel", {}).get("safety_source") is not None:
            safety_page = parallel.recheck_safety(self)
        limit = self.target_state()
        pending_receipts = s.get("drain_approved") and round_lifecycle.unsettled_contacts(self)
        if limit == "daily_limit" or (limit == "target_reached" and not pending_receipts):
            return self.halt(limit, "本轮确认送达目标或平台当日限额已达到。")
        if s.get("tab_id") and self.has_legacy_tab():
            return self.halt("wrong_landing", "本轮计划绑定的 Chrome 标签页无法核实。")
        if self.args.ack_risk:
            self.browser().check()
        if code == "page_limit_reached" and s["phase"] == "halted":
            # Re-evaluate capacity after existing safety gates using the saved source/queue.
            s["phase"] = phase
        scope = s.get("cross_page", {})
        if job_review.displaced_retry(s, phase):
            s["phase"] = phase
            job_review.recover_parallel(self)
            phase = s["phase"]
        pending = s.get("pending_page") or {}
        only = s.get("round_plan", {}).get("cross_page_priority", {}).get("recommendation_only") or scope.get("recommendation_only")
        if only and pending and (pending.get("keyword") or "") not in recommendation_keys(scope):
            scope.setdefault("interrupted_pages", []).append(s.pop("pending_page"))
            phase = "parallel_discovery" if s.get("parallel") else "opening"
        # A delivery intention survives page verification, a goal-only revision and process restarts.
        # A partially opened discovery page is kept as evidence, not completed during send recovery.
        active_delivery = scope.get("early_delivery") or s.get("drain_approved")
        instruction = (job_review.current(s, self.job()["jobId"]) if active_delivery and not scope and s.get("next_index")
                       and s.get("jd_batch_stage") == "review" else {})
        single_retry = instruction and not instruction.get("completed")
        if active_delivery and not (scope.get("retry") or single_retry) and (s.get("drain_approved") or phase in {
                "opening", "batch", "build", "confirm", "evolve", "keyword", "parallel_discovery",
                "parallel_wait", "tier_next_page", "tier_discovery"}):
            s["phase"] = phase
            if s.get("pending_page"):
                scope.setdefault("interrupted_pages", []).append(s.pop("pending_page"))
            if s.get("drain_approved"):
                round_lifecycle.advance_approved(self)
            else:
                tiers.advance(self)
            result = {}
            if safety_page:
                result["page"] = safety_page
            elif s.get("phase") == "queue" and full_jd.delivering(s) and (self.args.ack_risk or self.city_marker):
                if tiers.enabled(s):
                    candidate = scope["candidates"][self.job()["jobId"]]
                    self.restore_candidate_source(candidate)
                result["page"] = self.check_current_page()
        elif s.get("pending_page") and parallel.enabled(s) and not s.get("parallel"):
            result = self.open_first_source()
        elif s.get("pending_page"):
            result = self.open_page(s["pending_page"]["keyword"])
        elif phase == "opening":
            result = self.open_first_source()
        elif s.get("parallel") and (phase in {"parallel_discovery", "parallel_wait", "tier_done"} or
                (phase in {"judgment", "decide"} and s.get("jd_batch_stage") == "review") or
                (phase == "queue" and (full_jd.delivering(s) or scope.get("retry")))):
            # Discovery owns one binding per lane. Each interaction rechecks its
            # own source; an offline review only needs its committed full JD.
            s["phase"] = phase
            result = {}
            if safety_page:
                result["page"] = safety_page
            elif self.args.ack_risk or self.city_marker:
                result["page"] = self.check_current_page()
        elif s.get("parallel") and phase == "tier_hold":
            s["phase"] = phase
            tiers.resume(self)
            result = {}
        elif phase in {"tier_discovery", "tier_next_page"} and not s.get("tab_id"):
            s["phase"] = phase
            result = {}
        else:
            info = self.check_current_page()
            if info.get("restored_source") and phase in {"judgment", "decide"}:
                phase = "queue"
            s["phase"] = phase
            self.recheck_unloaded_source(info, code == "empty_list")
            if phase == "tier_hold":
                tiers.resume(self)
            result = {"page": info}
        s.update(stop_reason="", stop_label="", stop_detail="", stop_at="", stop_manual=False, stop_config=None,
                 halted_from="", date=today, profile_binding=dict(self.binding))
        self.save()
        result.update(phase=s["phase"], next=self.next_step(), **self.target_progress())
        if tiers.enabled(s):
            result["cross_page_priority"] = tiers.summary(s)
        return result

    def resume(self):
        s = self.s
        if s.get("round_plan") or s.get("requirement_revision") or s.get("drain_approved") or s.get("pending_page"):
            return self.resume_planned()
        if not s:
            return self.init() if self.city_marker else {"next":"init"}
        if s.get("inflight"):
            return self.reconcile()
        city_hold = is_location_stop(s.get("stop_reason"), s.get("stop_detail"))
        previously_empty = s.get("stop_reason") == "empty_list"
        recheck_page = s["phase"] == "halted" and s.get("stop_reason") in RECHECKABLE_PAGE_STOPS
        today = now().date().isoformat()
        day_hold = s.get("stop_reason") == "day_changed" or (
            s.get("stop_reason") == "daily_limit" and str(s.get("stop_at") or s["date"])[:10] < today)
        receipt_recovered = s.get("stop_reason") == "receipt_streak_resolved"
        restartable = city_hold or day_hold or s.get("stop_reason") == "profile_changed"
        same_jd_batch = self._same_jd_batch()
        verified_ack = self.args.ack_risk and (self.args.step == "init" or
                                               s.get("serial_safety_incident", {}).get("acknowledged"))
        if not same_jd_batch and verified_ack and self.args.step == "resume" and s["phase"] == "halted":
            return self.init()
        resume_jd_hold = (same_jd_batch and s["phase"] == "halted"
                          and ((s.get("stop_manual") and verified_ack)
                               or (s.get("stop_reason") == "target_reached" and s["jd_batch_stage"] in {"verify_window", "review"})))
        if s["phase"] in {"finished", "halted"} and not (restartable or receipt_recovered or resume_jd_hold or recheck_page):
            return {"phase":s["phase"], "code":s.get("stop_reason"), "next":self.next_step(),
                    **self.target_progress()}
        # Rebuild and confirm the queue when the effective criteria have changed.
        # Resume a matching city-stopped queue only after checking the actual page.
        if (s["phase"] == "opening" or (recheck_page and s.get("halted_from") == "opening" and not s.get("tab_id"))
                or (s["date"] != today and not s.get("target_page")) or
                s.get("profile_hash") != digest(self.profile) or
                  (restartable and not day_hold and not same_jd_batch and (not city_hold or s.get("halted_from") not in
                 {"confirm", "batch", "build", "queue", "judgment", "decide", "evolve", "keyword"} or not s.get("tab_id")))):
            return self.init()
        limit = self.target_state()
        if limit == "daily_limit" or (limit == "target_reached" and not (
                same_jd_batch and s["jd_batch_stage"] in {"verify_window", "review"})):
            return self.halt(limit, "本轮目标或平台当日限额已达到。")
        if same_jd_batch:
            if not s.get("tab_id") or self.has_legacy_tab() or not s.get("target_page"):
                raise BrowserError("wrong_landing", "完整 JD 批次缺少可核对的原 Chrome 标签和列表来源。")
            if self.args.ack_risk:
                self.browser().check()
        if self.has_legacy_tab():
            expected = self.expected_url()
            driver = self.browser()
            page = self.s["page"]
            keyword = page["current_keyword"] if page.get("page_type") == "search" else None
            info = driver.open(self.profile, keyword)
            if driver._page_key(expected) != info.get("target_url"):
                raise BrowserError("wrong_landing", "Chrome 职位入口、城市或搜索条件与原断点不符。")
            self.s.update(browser_kind="chrome", bridge_session=driver.session, work_id=None)
        else:
            try:
                info = self.check_current_page()
            except BrowserError as exc:
                if not same_jd_batch and (city_hold or self.city_marker) and exc.code in {"wrong_landing", "stale_page"}:
                    # A newly selected list may have different filters. Its cards require a fresh queue.
                    return self.init(fresh_page=True)
                raise
        self.location_rechecked()
        self.set_tab(info)
        if s["phase"] == "halted" and (city_hold or day_hold or recheck_page or same_jd_batch or receipt_recovered):
            s.update(phase=s["halted_from"], stop_reason="", stop_label="", stop_detail="",
                     stop_at="", stop_manual=False, stop_config=None, halted_from="", target_met=False)
        self.recheck_unloaded_source(info, previously_empty and recheck_page)
        s["date"] = today
        s["profile_binding"] = dict(self.binding)
        self.save()
        return {"page": info, "next": self.next_step(), **self.target_progress()}

    def finish(self):
        s = self.s
        if not s or s.get("inflight") or s["phase"] == "finished":
            return {"report":self.report(), "phase":s.get("phase"), "next":self.next_step(), **self.target_progress()}
        scope = s.get("cross_page") or {}
        if s.get("drain_approved") and round_lifecycle.unsettled_contacts(self):
            return {"phase": s["phase"], "next": "reconcile", "detail": "本轮有待核回执。", **self.target_progress()}
        if (s.get("drain_approved") or scope.get("early_delivery")) and not s.get("target_met"):
            approvals = any(c["status"] == "ready" for c in scope.get("candidates", {}).values())
            if (s["phase"] != "tier_done" and (approvals or s.get("drain_approved"))
                    or self.ledger.pending_round_contacts(s.get("round_id"))):
                return {"phase": s["phase"], "next": self.next_step() if s.get("drain_approved") else "drain-approved",
                        "detail": "已有审批或回执待处理。明确立即终止当前轮次可用 end-round。",
                        **self.target_progress()}
        blocked = s["phase"] == "halted" and not s.get("target_met")
        if s.get("round_plan") and s.get("stop_reason") == "profile_changed":
            blocked = False
        if not blocked:
            s["phase"] = "finished"
        s["finish_note"] = self.args.reason or s["stop_label"] or "任务收尾"
        self.save()
        path = self.report()
        self.log("finish", report=path, detail=s["finish_note"])
        return {"report":path, "stop":s["stop_reason"], "phase":s["phase"],
                **self.target_progress()}

    def run(self):
        if execution_roles.rehearsal(self.s):
            from browser import noncontact_rehearsal
            with noncontact_rehearsal():
                return self._run_with_rehearsal_boundaries()
        return self._run_with_rehearsal_boundaries()

    def _run_with_rehearsal_boundaries(self):
        if self.args.step in execution_roles.ACTIONS:
            check_stop_requested()
            if self.args.step == "seal-previous-day":
                return round_lifecycle.seal_previous_day(self)
            if self.args.step == "executor-next":
                return execution_roles.executor_next(self)
            if self.args.step == "executor-revoke":
                return execution_roles.revoke(self)
            if self.args.step == "delivery-preflight":
                return execution_roles.delivery_preflight(self)
            return execution_roles.audit_step(self)
        if self.args.step == "retain-tab":
            result = source_lifecycle.retain(self)
            if not self.args.clear_retention:
                return result
        else:
            result = self._run_step()
        if not execution_roles.rehearsal(self.s) and source_lifecycle.after_step(self, result):
            try:
                cleanup = source_lifecycle.cleanup(self)
            except BrowserError as exc:
                return self.halt(exc.code, exc.detail)
            if cleanup:
                result["cleanup"] = cleanup
        return execution_roles.present_next(self, result)

    def _run_step(self):
        check_stop_requested()
        a, s = self.args, self.s
        if execution_roles.independent_previous_day(s,self.requested_plan,a):
            # The new-day credential may not enter an old drain, revision or
            # browser path. Start first validates that the old run is idle.
            return round_lifecycle.start(self)
        if (s.get("cross_page", {}).get("recommendation_only")
                and a.step in {"set-keywords", "add-keyword", "navigate-search"}):
            raise ValueError("本轮只刷推荐页。修改来源范围请先修订本轮计划。")
        if a.step == "end-round":
            return round_lifecycle.end(self)
        if a.step == "drain-approved":
            if s.get("pending_revision"):
                return round_revision.waiting(self)
            return round_lifecycle.drain(self)
        if s.get("drain_approved") and s.get("subagent_wave") and a.step in {"init", "resume"} and not s.get("cross_page", {}).get("retry"):
            return round_lifecycle.drain(self)
        if s.get("drain_approved") and a.step in {
                "next-batch", "build-queue", "confirm", "evolve", "navigate-search", "add-keyword",
                "set-keywords", "seal-discovery", "revisit-source", "parallel-discover", "subagent-dispatch"}:
            if not (a.step == "subagent-dispatch" and s.get("cross_page", {}).get("retry")):
                raise ValueError("本轮仅处理已有审批与待核回执。请按 status.next 继续。")
        if (a.step == "start-delivery" and (s.get("drain_approved") or s.get("cross_page", {}).get("early_delivery"))
                and not s.get("ended_explicitly")):
            # A repeat request reads the durable checkpoint; browser recovery uses resume's usual safety gates.
            if s["phase"] == "finished" or s["phase"] == "halted" or s.get("subagent_wave") or s.get("inflight"):
                return {"phase": s["phase"], "next": self.next_step(), **self.target_progress()}
            if s["phase"] not in {"opening", "confirm", "batch", "build", "parallel_discovery", "parallel_wait",
                                  "tier_next_page", "tier_discovery", "keyword", "evolve"}:
                return {"phase": s["phase"], "next": self.next_step(), **self.target_progress()}
            a.step = "resume"
        if a.step == "init" and (getattr(a, "new_round", False) or s.get("phase") == "finished"):
            return round_lifecycle.start(self)
        if (s.get("phase") == "halted" and s.get("stop_reason") == "message_receipt_recheck"
                and not s.get("inflight") and not s.get("pending_revision") and a.step in {"init", "resume", "finish"}):
            # Keep an old goal stop read-only while its original operations are reconciled.
            if self.target_progress()["remaining"] == 0:
                return self.halt("target_reached", "")
            pending = self.round_wait()
            self.cp.save(refresh_views=False)
            return {"phase": "halted", "pending": pending, "next": "reconcile" if pending else "end-round",
                    "detail": s["stop_detail"] if pending else "原操作已核账，旧轮继续暂停；可明确结束或修订要求。",
                    **self.target_progress()}
        if s.get("ended_explicitly"):
            if a.step == "resume":
                return {"phase": "finished", "next": "init", **self.target_progress()}
            if a.step not in {"status", "reconcile", "finish", "doctor", "setup", "plan-status", "rules",
                              "cache", "rule-stats", "import-history", "reset-failed"}:
                raise ValueError("本轮已明确结束。新任务请使用 init。")
        if a.step == "resume" and s.get("phase") == "halted" and s.get("stop_reason") == "consecutive_unknown":
            return {"phase": "halted", "code": s["stop_reason"], "detail": s.get("stop_detail"),
                    "pending": self.round_wait(), "next": "reconcile"}
        if a.step == "acknowledge-quota":
            marker = read_json(self.root/"batch_delivery_stop.json") or s.get("serial_safety_incident")
            if marker or "safety_source" in (s.get("parallel") or {}):
                denied = marker or s["parallel"].get("safety_error") or {}
                return {"quota_acknowledged":False,"code":denied.get("code","platform_state_changed"),
                        "detail":denied.get("detail","原平台暂停未解除。"),"next":self.next_step()}
            self.load_config()
            if s.get("date") != now().date().isoformat() or digest(self.profile) != s.get("profile_hash"):
                return {"quota_acknowledged":False,"code":"receipt_context_unverified","next":self.next_step()}
            return self.acknowledge_quota()
        revision_action = round_revision.route(self)
        if revision_action is not None:
            return revision_action
        if s.get("round_plan", {}).get("subagent_count"):
            import subagent_coordinator
            held = subagent_coordinator.guard(self)
            if held is not None:
                return held
        batch_stop_path = self.root / "batch_delivery_stop.json"
        acknowledged_marker = None
        # A worker may have recorded a platform stop just before its process
        # ended. Restore the same stop even if a different command runs next.
        pool = s.get("parallel", {})
        if ("safety_source" in pool and s.get("phase") != "halted" and
                a.step not in {"status", "rules", "rule-stats", "plan-status", "cache", "reconcile"}):
            incident = pool["safety_error"]
            return self.halt(incident["code"], incident["detail"])
        browser_steps = {"recheck-job", "recheck-source-slots", "recheck-receipt-slot", "subagent-expand-receipt-slot", "init", "parallel-discover", "subagent-dispatch", "subagent-pump", "confirm", "resume", "next-batch", "read", "decide", "deliver-reviewed", "navigate-search", "probe-read"}
        if tiers.enabled(s):
            browser_steps.update(("evolve", "revisit-source"))
        if a.step in browser_steps and not (s.get("inflight") and a.step == "resume"):
            self.load_config()
            batch_stop = read_json(batch_stop_path)
            if batch_stop:
                code = batch_stop["code"]
                same_day = str(batch_stop.get("at", ""))[:10] == now().date().isoformat()
                if recheckable_profile_stop(code, batch_stop.get("detail")):
                    self.city_marker = batch_stop
                elif ((a.step == "init" and a.ack_risk or a.step == "resume" and
                       s.get("serial_safety_incident", {}).get("acknowledged") and
                       s["serial_safety_incident"]["code"] == code) and not (code == "daily_limit" and same_day)):
                    acknowledged_marker = batch_stop
                else:
                    return {"code": code, "detail": batch_stop.get("detail", "独立批次已暂停，请先查看原页。"),
                            "next": "次日重新初始化" if code == "daily_limit" and same_day else "人工处理后 init --ack-risk"}
        if a.step == "import-history":
            if not a.source_dir:
                raise ValueError("请用 --source-dir 指定旧台账目录。")
            result = self.ledger.import_history(Path(a.source_dir).expanduser().resolve())
            result["report"] = self.report()
            return result
        if a.step == "probe-read":
            if s.get("serial_safety_incident"):
                hold = s["serial_safety_incident"]
                return {"code": hold["code"], "detail": hold.get("detail") or "原平台状态待核验",
                        "next": "先恢复原轮并重验当前平台状态"}
            if (s.get("stop_reason") in {"risk_control", "auth_fail", "account_mismatch", "comm_limit", "daily_limit"}
                    and s.get("phase") in {"finished", "halted"}
                    and not is_location_stop(s.get("stop_reason"), s.get("stop_detail"))):
                raise ValueError("原任务保留了登录验证或平台限制，请先按原停机原因处理。")
            probe = Browser(session="boss-submit-read-check", daemon_url=a.daemon_url)
            probe.expected_user = s.get("account_name") or ""
            return probe.read_sample(self.profile, keyword=a.keyword or None)
        if a.step == "setup":
            if not self.profile_path.exists():
                template = read_json(SKILL / "user_profile.example.json")
                if not isinstance(template, dict):
                    raise ValueError("安装包缺少有效的 user_profile.example.json，请修复技能安装。")
                write_json(self.profile_path, template)
            return {"profile":str(self.profile_path), "template":read_json(self.profile_path),
                    "next":"填写并确认画像后 init"}
        if a.step == "doctor":
            import sys
            from policy import rules
            if self.profile_path.exists() or self.binding["profile_source"] != "data_directory":
                self.load_config()
            same_profile = self.profile is not None and digest(self.profile) == s.get("profile_hash")
            driver = self.browser() if same_profile else Browser(session="boss-submit-doctor", daemon_url=a.daemon_url)
            result = {"python": sys.version.split()[0], "selfcheck": startup_selfcheck(), "bridge": driver.check(),
                      "plan": self.plan["plan_version"], "rules_version": rules()["version"],
                      "data_dir": str(self.root), "profile_path": str(self.profile_path),
                      "profile_exists": self.profile_path.exists(), "page_check": "init 或 resume 时核对当前列表、账号与本轮地点设置"}
            result["profile_ready"] = self.profile is not None
            if self.has_legacy_tab():
                result["page_check"] = "旧断点属于原浏览器；恢复时在 Chrome 中重新核对页面、账号和岗位。"
            elif same_profile and s.get("tab_id") and s["phase"] not in {"halted","finished","opening","sending"}:
                try:
                    page = self.check_current_page()
                except BrowserError as exc:
                    return self.halt(exc.code, str(exc))
                if not page.get("user") or (s.get("account_name") and page["user"] != s["account_name"]):
                    return self.halt("account_mismatch", "专用页登录身份与本次运行不一致。")
                result["page_check"] = {k: page.get(k) for k in ("url","title","city","user","rows")}
            return result
        if a.step == "plan-status":
            return {"path":str(SKILL / "plan.json"), "version":self.plan["plan_version"],
                    "sha256":hashlib.sha256((SKILL / "plan.json").read_bytes()).hexdigest()}
        if a.step == "status":
            return self.status()
        if a.step == "rule-stats":
            return audit_summary(self.root)
        if a.step == "cache":
            return self.ledger.surface_summary()
        if a.step == "rules":
            self.load_config()
            result = {"prompt":decision_prompt(self.profile), "profile":self.profile}
            if "review_criteria" in s.get("round_plan", {}):
                result["review_criteria"] = s["round_plan"]["review_criteria"]
            return result
        if a.step == "finish":
            return self.finish()
        if a.step == "reset-failed":
            return self.reset_failed()
        if s.get("inflight"):
            if a.step in {"resume","reconcile"} or self.ledger.get_operation(s["inflight"]["operation_id"]):
                return self.reconcile()
            raise ValueError("已保存投递意图，结果尚未落账。请执行 reconcile，避免重复沟通。")
        if a.step == "reconcile":
            return self.reconcile()
        self.load_config()
        if a.step in {"deliver-reviewed","decide"} and (reserved := round_lifecycle.delivery_day_budget(self)):
            return {**reserved, **self.target_progress()}
        if a.step not in {"init", "resume"} and s.get("phase") in {"halted", "finished"}:
            raise ValueError(f"任务已停止：{s.get('stop_reason') or s['phase']}。请查看 status。")
        city_code = search_city_code(self.profile)
        if a.city and city_code and city_code != a.city:
            raise ValueError("--city 与当前画像城市编码不一致，请先更新画像的 target_city 和 city_code。")
        if a.step not in {"init", "resume"}:
            if not s:
                raise ValueError("请先执行 init。")
            if s["date"] != now().date().isoformat():
                return self.halt("day_changed", "自然日已变更，须重新初始化今日任务。")
            if digest(self.profile) != s["profile_hash"]:
                return self.halt("profile_changed", "画像修改后请重新初始化并确认。")
            if self.has_legacy_tab() and a.step != "resume":
                raise ValueError("请先执行 resume 在 Chrome 中重新绑定原任务的职位页。")
            limit = self.target_state()
            review_loaded = not tiers.enabled(s) and full_jd.reviewing(s) and s["jd_batch_stage"] in {"verify_window", "review"}
            if limit == "daily_limit" or (limit == "target_reached" and not review_loaded):
                return self.halt(limit, "累计去重成功数达到画像目标，或当日沟通已达硬顶。")
        if (self.upgraded_queue and a.step in {"build-queue", "write-decision", "decide"}
                and s.get("phase") in {"queue", "batch"}):
            self.save()
            return {"next": self.next_step(), "detail": "已保留原轮进度，当前岗位按完整 JD 重新核查。"}
        try:
            if a.step in {"init", "resume"}:
                hold = self.recheck_serial_incident(acknowledged_marker)
                if hold:
                    return hold
                if (s.get("chat_receipt_visit") and "safety_source" not in s.get("parallel", {})
                        and not s.get("inflight") and not s.get("ended_explicitly")):
                    try:
                        source_lifecycle.retire_legacy_inbox(self)
                    except BrowserError as exc:
                        return self.halt(exc.code, str(exc), incident_tab=getattr(exc, "incident_tab", None))
            if a.step == "subagent-dispatch" and job_review.displaced_retry(s):
                return self.resume_planned()
            if s.get("pending_page") and a.step not in {"init", "resume"} and not (
                    a.step == "recheck-job" and a.job_id and round_revision.archived_reviews(self, a.job_id)):
                raise ValueError("本轮页面筛选尚未完成，请执行 resume。")
            if ((self.city_marker or (s.get("target_page") or {}).get("applied_filters"))
                    and a.step in {"read", "decide", "confirm", "next-batch"}
                    and not (a.step == "read" and tiers.enabled(s) and full_jd.delivering(s))
                    and not (s.get("parallel") and a.step in {"read", "decide"} and s.get("jd_batch_stage") == "review")):
                info = self.check_current_page()
                if info.get("list_unloaded") and not (parallel.enabled(s) and a.step == "confirm"):
                    if self.defer_unloaded_source(UNLOADED_SOURCE):
                        return {"phase": s["phase"], "next": self.next_step()}
                    raise BrowserError("empty_list", UNLOADED_SOURCE)
            pending_job = job_review.next_archived(s)
            if pending_job and a.step in {"resume", "parallel-discover", "subagent-dispatch", "next-batch", "evolve"}:
                return job_review.begin(self, pending_id=pending_job)
            result = parallel.dispatch(self) if parallel.enabled(s) else None
            if result is None:
                if a.step.startswith("subagent-"):
                    raise ValueError("本轮计划未启用真实分身或尚未确认画像。")
                if a.step == "parallel-discover":
                    raise ValueError("parallel-discover 需要已确认的并行轮次。")
                result = getattr(self, a.step.replace("-", "_"))()
            if tiers.enabled(self.s) and self.s.get("phase") in {"tier_hold", "tier_done"}:
                progress = tiers.summary(self.s)
                result["cross_page_priority"] = progress
                if progress["blockers"]:
                    choices = tiers.retryable_reviews(self.s)
                    result.update(needs_user=not choices and self.s.get("jd_batch_stage") != "coverage_hold",
                                  retryable_job_ids=[item["jobId"] for item in choices],
                                  detail="当前档尚未核清。依据 blockers 选择仍可核查的项目，已发送项只能核账。")
            serial_recovered = (self.s.get("serial_safety_incident") and a.step in {"init", "resume"} and
                                not result.get("code") and self.s.get("phase") not in {"halted", "finished"})
            if acknowledged_marker and (result.get("page") or serial_recovered) and read_json(batch_stop_path) == acknowledged_marker:
                batch_stop_path.unlink(missing_ok=True)
            if serial_recovered:
                self.s.pop("serial_safety_incident")
                self.cp.save(refresh_views=False)
            return result
        except BrowserError as exc:
            if self.s.get("round_plan"):
                return self.halt(exc.code, str(exc), handoff_driver=self.driver)
            if self.driver and self.driver.tab_id is not None and not self.s.get("target_page"):
                s = self.s
                if self.has_legacy_tab():
                    s.update(browser_kind="chrome", bridge_session=self.driver.session, work_id=None)
                s["tab_id"] = getattr(self.driver, "tab_id", None) or s.get("tab_id")
                s["work_id"] = getattr(self.driver, "work_id", None) or s.get("work_id")
                if s.get("tab_id") and self.driver.expected_url:
                    s["target_page"] = {"url": self.driver.expected_url, "session": s["bridge_session"],
                                        "tab_id": s["tab_id"]}
            return self.halt(exc.code, str(exc))


