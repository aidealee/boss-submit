"""A source owns its checkpoint and tab. Only the coordinator binds or closes tabs."""
from urllib.parse import parse_qs, urlsplit
from time import time

from browser import Browser, BrowserError, MissingCardError, REVIEW_FIELDS, display_name_key, search_url
from full_jd import card_match
from policy import parse_salary_max_k
from round_plan import recommendation_keys, source_query


GLOBAL_STOPS = {"auth_fail", "account_mismatch", "risk_control", "comm_limit", "daily_limit"}
LOCAL_STOPS = {"empty_list", "stale_page", "wrong_landing", "page_filter_unverified", "account_unverified",
               "city_mismatch", "selector_broken", "page_limit_reached"}


def _driver(lane, account, session, round_id, daemon_url, protected_tabs=()):
    if not session or not round_id or not account:
        raise BrowserError("account_unverified", "并行采集需要先核实本轮会话和登录账号")
    target = lane.get("target") or {}
    keyword = lane["keyword"] or ""
    if target and (target.get("session") != session or (target.get("keyword") or "") != keyword
                   or type(target.get("tab_id")) is not int):
        raise BrowserError("wrong_landing", "页面绑定的会话、标签或关键词与本来源不一致")
    if lane.get("account_name", account) != account:
        raise BrowserError("account_mismatch", "来源断点与本轮账号不一致")
    driver = Browser(tab_id=target.get("tab_id"), session=session, daemon_url=daemon_url,
                     expected_url=target.get("url"))
    driver.expected_user = account
    driver.never_probe_tabs = set(protected_tabs)
    driver.page_filters = target.get("applied_filters") or []
    driver.borrowed_tab = driver.tab_id if target.get("borrowed") else None
    driver.allow_unloaded_search = True
    driver.retain_source_tabs = True
    return driver


def _route(driver, url, keyword, *, stored=False):
    canonical = driver._page_key(url)
    recommendation = urlsplit(driver.plan["urls"]["recommend"])
    # Filtered recommendation addresses may carry a city that the canonical
    # BOSS list address normalizes to the search-path alias. The initial URL
    # can also carry a local facet that the current round explicitly changes.
    # restore_filters validates that change, including the selected DOM option.
    configured = parse_qs(recommendation.query)
    actual = parse_qs(urlsplit(canonical).query)
    recommendation_path = urlsplit(url).path.rstrip("/") == recommendation.path.rstrip("/")
    if stored and actual.get("city") and urlsplit(canonical).path == driver.plan["urls"]["search_alias_path"]:
        recommendation_path = True
    if not canonical or (keyword and parse_qs(urlsplit(canonical).query).get("query") != [keyword]
                         or not keyword and (not recommendation_path or actual.get("query") != configured.get("query"))):
        raise BrowserError("wrong_landing", "来源实际页面类型或关键词与登记任务不一致")
    return canonical


def _snapshot_tabs(driver):
    owned = driver._command("list_tabs").get("tabs")
    visible = driver._command("list_browser_tabs").get("tabs")
    if not isinstance(owned, list) or not isinstance(visible, list):
        raise BrowserError("bridge_error", "WebBridge 未返回可核实的标签列表")
    active = [t for t in visible if t.get("active") and
              (urlsplit(t.get("url") or "").hostname or "").split(".")[-2:] == ["zhipin", "com"]]
    driver._check_challenge_urls(owned + active)
    return owned, visible


def check_visible_gates(driver):
    """Observe foreground and session-owned pages immediately before a coordinated contact."""
    _snapshot_tabs(driver)


def _page_error(driver, lane, exc):
    """Localize only a proved lost tab or a target command timeout with a healthy guarded page."""
    if exc.code != "bridge_error":
        return exc
    marker = lane.get("opening") or lane.get("pending_filter") or lane.get("target") or {}
    tid = marker.get("tab_id") or marker.get("tabId")
    if type(tid) is not int:
        return exc
    try:
        driver.check()
        owned, visible = _snapshot_tabs(driver)
        if not any(t.get("tabId") == tid for t in owned + visible):
            return BrowserError("stale_page", f"WebBridge 已核实原标签关闭。{exc}")
        if (getattr(exc, "bridge_code", None) in {"timeout", "command_timeout"}
                and getattr(exc, "bridge_action", None) == "evaluate" and driver.tab_id == tid
                and driver.expected_url and any(t.get("tabId") == tid for t in owned)):
            page = driver._op("inspect")
            driver._check_bound_account(page.get("user"))
            if driver._page_key(page.get("target_url")) == driver.expected_url:
                return BrowserError("page_timeout", f"WebBridge 与原账号页面正常，单页命令限次重试后仍超时。{exc}")
    except BrowserError as probe:
        if probe.code in GLOBAL_STOPS:
            return probe
    return exc


def new_source_tab(driver, url, holder, *, field="opening", round_id, checkpoint, before_open=None):
    """Journal one create, then confirm or adopt its tab before another create is possible."""
    owned, visible = _snapshot_tabs(driver)
    existing = {t["tabId"] for t in owned + visible}
    marker = holder.get(field)
    if marker:
        if (marker.get("url"), marker.get("session"), marker.get("round_id")) != (url, driver.session, round_id):
            raise BrowserError("stale_page", "未完成的开页操作与本轮来源不符")
        tid = marker.get("tab_id")
        if tid in existing:
            exact = next((t for t in owned if t.get("tabId") == tid and t.get("borrowed") is False
                          and driver._page_key(t.get("url")) == url and not t.get("keep")), None)
            if not exact:
                raise BrowserError("stale_page", "待确认的新标签仍存在，无法证实原归属和地址。")
            return dict(exact, resumed_allocation=True)
        if tid is None:
            new = [t for t in owned if t.get("borrowed") is False and t.get("tabId") not in marker["before"]]
            if new:
                if len(new) != 1 or driver._page_key(new[0].get("url")) != url or new[0].get("keep"):
                    raise BrowserError("stale_page", "上次开页回执缺失，现有标签无法唯一归属于本来源")
                marker["tab_id"] = new[0]["tabId"]
                checkpoint()
                return dict(new[0], resumed_allocation=True)
            if existing - set(marker["before"]):
                raise BrowserError("stale_page", "上次开页后存在归属未确认的新标签，请核对原开页记录。")
    if before_open:
        before_open(existing, owned_ids={t["tabId"]: t for t in owned if t.get("borrowed") is False},
                    single_close_blocked=driver.listing_can_consume_keep)
        owned, visible = _snapshot_tabs(driver)
        existing = {t["tabId"] for t in owned + visible}
    marker = dict(url=url, before=sorted(existing), session=driver.session, round_id=round_id)
    holder[field] = marker
    checkpoint()
    reply = driver._command("navigate", {"url": url, "newTab": True, "group_title": "boss-submit 求职"})
    tid = reply.get("tabId")
    if type(tid) is not int or tid <= 0 or tid in existing:
        raise BrowserError("stale_page", "WebBridge 未返回可确认的新建标签")
    marker["tab_id"] = tid
    checkpoint()
    return reply


def prepare_lane(lane, *, profile, plan, filters, account, session, round_id, daemon_url=None,
                 checkpoint=None, scan_foreground=True, tab_inventory=None, before_open=None, protected_tabs=(),
                 host_identity_only=False):
    """Called serially. Persist the creation intent, returned ID and filter transitions before collection."""
    driver = _driver(lane, account, session, round_id, daemon_url, protected_tabs)
    driver.host_identity_only = host_identity_only
    driver.allow_unloaded_recommendation = bool(plan.get("cross_page_priority", {}).get("recommendation_only"))
    def remember_challenge(tid):
        lane["incident_tab"] = tid
        if checkpoint:
            checkpoint(lane)
    driver.on_challenge_tab = remember_challenge
    driver.before_discovery_action = lambda: _snapshot_tabs(driver)
    try:
        inventory = tab_inventory if tab_inventory is not None else {}
        inventory.pop("unchanged", None)
        if scan_foreground:
            inventory["owned"], _ = _snapshot_tabs(driver)
        return _prepare(driver, lane, profile, filters, account, session, round_id, checkpoint, inventory,
                        source_query(lane["keyword"], plan), before_open)
    except BrowserError as exc:
        inventory.clear()
        localized = _page_error(driver, lane, exc)
        if localized is exc:
            raise
        raise localized from exc


def pending_owned_filter_tab(lane, *, session, round_id, account):
    """Identify a half-configured task-owned page, never a borrowed one."""
    marker, pending = lane.get("opening") or {}, lane.get("pending_filter") or {}
    tid = marker.get("tab_id")
    if (not session or not round_id or not account or type(tid) is not int or tid <= 0
            or marker.get("session") != session or marker.get("round_id") != round_id
            or not marker.get("url") or marker["url"] != pending.get("base_url")
            or tid != pending.get("tabId") or pending.get("borrowed") is not False or pending.get("created") is not True
            or pending.get("account_name") != account or lane.get("target")):
        return None
    return tid


def _prepare(driver, lane, profile, filters, account, session, round_id, checkpoint, inventory, keyword, before_open):
    prior = lane.get("target") or {}
    base = prior.get("url") or (search_url(driver.plan, profile, keyword) if keyword else driver.plan["urls"]["recommend"])
    pending = lane.get("pending_filter") or {}
    if pending and not prior and not lane.get("opening"):
        if pending.get("account_name", account) != account:
            raise BrowserError("account_mismatch", "未完成的页面筛选与本轮账号不符")
        if type(pending.get("tabId")) is not int or pending["tabId"] <= 0:
            raise BrowserError("stale_page", "未完成的页面筛选缺少原标签编号")
        base = pending["base_url"]
    base = _route(driver, base, keyword, stored=bool(prior or pending))
    saved_filters = prior.get("applied_filters") or filters or []
    requirements = (pending.get("applied_filters") if pending else None) or saved_filters
    if (len(requirements) != len(filters or []) or any(
            any(saved.get(k) != v for k, v in spec.items()) for spec, saved in zip(filters or [], requirements))):
        raise BrowserError("page_filter_unverified", "来源断点保存的筛选与本轮筛选要求不一致")
    known_account = lane.get("account_name") == account
    lane["account_name"] = account

    def persist():
        if checkpoint:
            checkpoint(lane)

    def new_page(url):
        inventory.clear()
        return new_source_tab(driver, url, lane, round_id=round_id, checkpoint=persist, before_open=before_open)

    same_tab = lane.get("same_tab_filter_retry")
    if same_tab:
        tid = pending_owned_filter_tab(lane, session=session, round_id=round_id, account=account)
        if not tid or tid != same_tab.get("tab_id") or same_tab.get("started"):
            raise BrowserError("page_filter_unverified", "原标签筛选重试已使用或归属不再明确；保留其他来源。")
        # Persist the bounded retry before any potentially mutating UI work.
        same_tab["started"] = True
        persist()

    def remember_filters(marker):
        lane["pending_filter"] = dict(marker)
        persist()

    driver.on_filter_pending = remember_filters
    driver.pending_filter_page = pending or None
    if prior and lane.get("reopen_after_challenge") == prior["tab_id"] and not lane.get("opening"):
        new_page(base)
    if prior and not lane.get("opening"):
        if not prior.get("released") and not pending and not lane.get("binding_retry"):
            # A stable binding needs no session-cursor changes or sequential DOM
            # waits. Every worker's DOM call checks the URL, account and actual UI filters.
            if "owned" not in inventory:
                inventory["owned"] = driver._command("list_tabs").get("tabs", [])
            tab = next((row for row in inventory["owned"] if row.get("tabId") == driver.tab_id and
                        (row.get("borrowed") is False or driver.borrowed_tab == driver.tab_id)), None)
            if tab and driver._page_key(tab.get("url")) == base and _route(driver, tab["url"], keyword, stored=True) == base:
                inventory["unchanged"] = known_account
                return prior
        inventory.clear()
        try:
            info = driver.return_to_source(profile, keyword, base, prior["tab_id"], page_filters=saved_filters)
        except BrowserError as exc:
            if exc.code != "stale_page":
                raise
            driver.recover_list_tab(prior["tab_id"], base, create_tab=new_page)
            info = None
    elif pending and not lane.get("opening"):
        inventory.clear()
        # The first source can be a pre-existing user page whose filters were
        # interrupted before init established its final URL.
        tid = pending["tabId"]
        driver.tab_id = tid
        driver.borrowed_tab = tid if pending.get("borrowed") else None
        driver.created_tab_id = tid if pending.get("created") and driver.borrowed_tab is None else None
        try:
            driver._owned_tab()
        except BrowserError as exc:
            if exc.code != "stale_page":
                raise
            driver.recover_list_tab(tid, base, pending_filters=requirements, keyword=keyword, create_tab=new_page)
        info = None
    else:
        inventory.clear()
        marker = lane.get("opening") or {}
        if marker and (marker.get("session") != session or marker.get("round_id") != round_id or marker.get("url") != base):
            raise BrowserError("wrong_landing", "开页断点不属于当前来源")
        tid = marker.get("tab_id")
        if tid is None:
            tid = new_page(base)["tabId"]
        driver.tab_id = driver.created_tab_id = tid
        driver.borrowed_tab = None
        try:
            owned = driver._owned_tab()
            if same_tab and (owned.get("borrowed") is not False or owned.get("keep")):
                raise BrowserError("page_filter_unverified", "原待筛选标签不再可用于自动重试。")
        except BrowserError as exc:
            if same_tab or exc.code != "stale_page":
                raise
            driver.recover_list_tab(tid, base, pending_filters=saved_filters, keyword=keyword, create_tab=new_page)
        info = None
    if info is None:
        driver.expected_url = base
        pending = lane.get("pending_filter") or {}
        if pending.get("tabId") == driver.tab_id and pending.get("base_url") == base:
            driver.pending_filter_page = pending
            saved_filters = pending["applied_filters"]
        if saved_filters:
            info = driver.restore_filters(profile, keyword, saved_filters, source_url=base)
        else:
            driver.page_filters = []
            info = driver._verified_page(require_cards=True, allow_empty=True, search_shell=bool(keyword))
            driver.check_profile(info, profile, search=bool(keyword))
    driver._check_bound_account(info.get("user"))
    url = _route(driver, info.get("url") or info.get("target_url"), keyword, stored=bool(prior or saved_filters))
    if info.get("tabId") != driver.tab_id or (prior or not saved_filters) and url != base:
        raise BrowserError("wrong_landing", "重新绑定时无法确认原列表、筛选或标签编号")
    target = dict(session=session, tab_id=driver.tab_id, url=url, keyword=lane["keyword"] or None,
                  applied_filters=info.get("applied_filters") or saved_filters,
                  borrowed=driver.borrowed_tab == driver.tab_id)
    if info.get("list_unloaded"):
        target["list_unloaded"] = True
    if lane["keyword"] and keyword is None:
        target["source_kind"] = "recommend"
    if not target["borrowed"] and (driver.created_tab_id == driver.tab_id or
            prior.get("created_in_round") == round_id and prior.get("tab_id") == driver.tab_id):
        target["created_in_round"] = round_id
    if prior and prior["tab_id"] != target["tab_id"]:
        for job in lane.get("pending", []):
            if job.get("source_tab_id") == prior["tab_id"] and job.get("source_url") == url:
                job.setdefault("original_source_tab_id", prior["tab_id"])
                job["source_tab_id"] = target["tab_id"]
    if driver.work_id:
        lane["bound_work_id"] = driver.work_id
    lane["target"] = target
    lane.pop("opening", None)
    lane.pop("pending_filter", None)
    lane.pop("same_tab_filter_retry", None)
    lane.pop("reopen_after_challenge", None)
    if lane.get("binding_retry"):
        lane["binding_retry"] = "verified"
    return target


def recheck_lane_safety(lane, *, profile, plan, filters, account, session, round_id, daemon_url=None,
                        incident_code=None, observed_tabs=None, protected_tabs=()):
    """Recheck the incident; a missing binding can use another live account witness, never another source."""
    driver = _driver(lane, account, session, round_id, daemon_url, protected_tabs)
    marker = lane.get("opening") or lane.get("pending_filter") or lane.get("target") or {}
    intended = marker.get("tab_id") or marker.get("tabId")
    tid = lane.get("incident_tab", intended)
    if type(tid) is not int:
        if incident_code == "bridge_error":
            driver.check()
            _snapshot_tabs(driver)
            return
        return driver.verify_current_account()
    owned, visible = _snapshot_tabs(driver)
    if observed_tabs is not None and visible and all(type(t.get("tabId")) is int for t in owned + visible):
        observed_tabs.append({t["tabId"] for t in owned + visible})
    matches = [t for t in owned if t.get("tabId") == tid]
    live = [t for t in visible if t.get("tabId") == tid]
    owned_binding = len(matches) == 1 and (matches[0].get("borrowed") is False or driver.borrowed_tab == tid)
    if len(live) != 1 or not owned_binding and tid == intended or not driver._page_key(live[0].get("url")):
        page = driver.verify_current_account(incident_tab_ids=[tid])
        prior = lane.get("target") or {}
        if (len(live) == 1 and tid == prior.get("tab_id") and
                driver._page_key(live[0].get("url")) != driver._page_key(prior.get("url"))):
            page["reopen_source_tab"] = tid
        return page
    driver._check_challenge_urls(live)
    keyword = source_query(lane["keyword"], plan)
    if marker.get("source_kind") in {"recommend", "search"}:
        keyword = lane["keyword"] if marker["source_kind"] == "search" else None
    if tid != intended:
        # This was an already-visible BOSS challenge blocking a new source.
        # Observe exactly that tab without navigating or borrowing its page for discovery.
        selected = driver._command("attach_tab", {"tabId": tid})
        address = driver._page_key(live[0]["url"])
        if not address or selected.get("tabId") != tid or driver._page_key(selected.get("url")) != address:
            raise BrowserError("stale_page", "原平台验证标签尚未恢复到可核验账号的职位列表")
    else:
        address = _route(driver, live[0]["url"], keyword)
    driver.tab_id, driver.expected_url = tid, address
    driver.page_filters = []
    page = driver._op("inspect")
    driver._check_bound_account(page.get("user"))
    if driver._page_key(page.get("target_url")) != driver.expected_url:
        raise BrowserError("wrong_landing", "检查平台限制期间来源标签地址发生变化")
    lane.pop("incident_tab", None)
    return page


def claim_card(lane):
    """Share only the known next card's comparison fields with the coordinator."""
    pending = lane.get("pending") or []
    if not pending or lane.get("scan_ahead") or lane.get("refresh_stale_window"):
        return None
    job = pending[0]
    if not job.get("jobId") or job["jobId"] in lane.get("force_full_ids", ()):
        return None
    return {k: job[k] for k in ("jobId", "title", "company", *REVIEW_FIELDS, "tags", "welfare", "card_evidence") if k in job}


def prefer_unclaimed_card(lane, claimed_cards):
    """Do useful work on this same page while another reader verifies an identical card."""
    first = claim_card(lane)
    if not first:
        return
    other = claimed_cards.get(first["jobId"])
    if not other or not _same_surface(other, first):
        return
    pending = lane["pending"]
    for index, job in enumerate(pending[1:], 1):
        if job["jobId"] not in claimed_cards:
            pending.insert(0, pending.pop(index))
            return


def _same_surface(old, job):
    if not job.get("jobId") or job["jobId"] != old.get("jobId"):
        return False
    for field in ("title", "company"):
        if not old.get(field) or display_name_key(old[field]) != display_name_key(job.get(field)):
            return False
    # Recruiter presence can change between tabs without changing the vacancy.
    return all(job.get(k) == old.get(k) for k in (*REVIEW_FIELDS, "tags", "welfare", "card_evidence"))


def reviewed_card(review, job):
    """A committed full review can be reused only for the same observable job."""
    if (not review or review.get("recheck_pay_on_sighting")
            or review.get("status") not in {"approved", "rejected", "duplicate"} or not review.get("duties_evidence")):
        return False
    return _same_surface((review.get("review_source") or {}).get("job") or {}, job)


_ATTEMPTED_JD_ERRORS = {
    "未能在已核验的岗位面板中读取完整展开的 JD",
    "已核实来源，但职位详情区仍未加载正文",
    "未读到已展开、可定位至岗位描述区的完整 JD 正文",
}


def _unresolved_recommendation(state, job):
    key = job.get("jobId")
    plan = state.get("cross_page") or {}
    if (not key or not plan.get("recommendation_only") or not state.get("round_id")
            or not state.get("bridge_session") or not state.get("account_name")
            or key in plan.get("conflicts", {}) or state.get("pending_revision")
            or key in state.get("parallel", {}).get("pending_reviews", {})
            or (plan.get("retry") or {}).get("job", {}).get("jobId") == key):
        return {}
    requirement = state.get("job_requirements", {}).get(key) or {}
    row = state.get("jd_reviews", {}).get(key) or {}
    if (row.get("status") != "incomplete" or row.get("jobId") != key
            or row.get("recheck_pay_on_sighting") or row.get("card_identity_conflict")
            or requirement and not requirement.get("completed")):
        return {}
    return row


def recorded_recommendation(state, job):
    """An unchanged, settled observation is not an approval or a job rejection."""
    key = job.get("jobId")
    plan = state.get("cross_page") or {}
    row = _unresolved_recommendation(state, job)
    code = row.get("code")
    if code == "incomplete_jd":
        source = row.get("review_source") or {}
        unread = plan.get("unread", {}).get(key) or {}
        if row.get("reason") not in _ATTEMPTED_JD_ERRORS or unread != {**source, "reason":row["reason"]}:
            return None  # An empty list, ambiguous ID and other interruptions are not settled reads.
    elif code == "independent_audit_hold":
        from execution_roles import is_recorded_noncontact
        source = plan.get("candidates", {}).get(key) or {}
        if not is_recorded_noncontact(state, key, row, source):
            return None
    else:
        return None
    return code if _same_bound_observation(state, row, source, job) else None


def _same_observed_card(old, job):
    if not _same_surface(old, job) or old.get("contact_state") != job.get("contact_state"):
        return False
    if old.get("href") or job.get("href"):
        original = Browser.saved_detail_url(old)
        return bool(original and original == Browser.saved_detail_url(job))
    return True


def _same_bound_observation(state, row, source, job):
    old = source.get("job") or {}
    tab = source.get("source_tab_id")
    registered = state.get("source_tabs", {}).get(str(tab)) or {}
    # The provenance must be from this round/browser/account, even if the old
    # task tab was safely released. Matching a URL alone never establishes identity.
    if (type(tab) is not int or tab <= 0 or source.get("account_name") != state["account_name"]
            or source.get("bridge_session") != state["bridge_session"]
            or source.get("page_type") != "recommend" or source.get("borrowed_tab") is not None
            or row.get("source_tab_id") != tab or old.get("source_tab_id") != tab
            or not source.get("source_url") or row.get("source_url") != source["source_url"]
            or old.get("source_url") != source["source_url"]
            or registered.get("created_in_round") != state["round_id"]
            or registered.get("session") != state["bridge_session"] or registered.get("borrowed") is not False
            or registered.get("tab_id") != tab or registered.get("url") != source["source_url"]):
        return False
    return _same_observed_card(old, job)


def waiting_for_identity(state, job):
    """A same-round matching card can wait without resolving its original ID uncertainty."""
    row = _unresolved_recommendation(state, job)
    if (row.get("code") != "job_identity_unverified"
            or row.get("reason") != "现有面板证据无法在同名或相互冲突的卡片之间确认当前岗位"):
        return False
    plan = state["cross_page"]
    source = row.get("review_source") or {}
    prior = plan.get("unread", {}).get(job["jobId"])
    return (prior == {**source, "reason":row["reason"]} and
            _same_bound_observation(state, row, source, job))


def identity_wait_observation(lane, state):
    """Move the signed, unchanged ambiguous cards out of the active cursor, not out of records."""
    pending = lane.get("pending") or []
    if (not pending or lane.get("force_full_ids") or lane.get("scan_ahead")
            or lane.get("refresh_stale_window") or lane.get("archived_job_detail")):
        return None
    first = pending[0]
    if not _window_card(lane, first) or not waiting_for_identity(state, first):
        return None
    held = {}
    for job in pending:
        if _window_card(lane, job) and waiting_for_identity(state, job):
            held.setdefault(job["jobId"], job)
    lane["pending"] = [job for job in pending if held.get(job["jobId"]) != job]
    lane.setdefault("identity_wait_cards", {}).update(held)
    return {"kind":"identity_wait", "job":first, "waiting_jobs":list(held.values())[1:]}


class PriorReaderEvidence:
    """Read narrowly bounded native history; never create an audit, receipt or eligibility."""
    def __init__(self, root, state):
        from pathlib import Path
        from ledger import Ledger
        self.root, self.state = Path(root), state
        self.ledger = Ledger(root, readonly=True)
        self.old_attempts = {}
        self.archives = None

    def _archive_paths(self):
        from datetime import datetime
        now_scope = datetime.fromisoformat(self.state["started_at"])
        if now_scope.tzinfo is None:
            return []
        cutoff = now_scope.replace(hour=0, minute=0, second=0, microsecond=0).timestamp()
        folder = self.root / "ended_rounds"
        if not folder.is_dir() or folder.is_symlink():
            return []
        dated = []
        for path in folder.glob("*.json"):
            if path.is_symlink() or len(path.stem) != 64 or any(c not in "0123456789abcdef" for c in path.stem):
                continue
            facts = path.stat()
            if facts.st_mtime >= cutoff and 0 < facts.st_size <= 16 * 1024 * 1024:
                dated.append((facts.st_mtime, path))
        return [path for _, path in sorted(dated, reverse=True)[:8]]

    def _same_terminated_scope(self, old, path):
        from hashlib import sha256
        s = self.state
        session, rid = old.get("session_id"), old.get("round_id")
        if (not isinstance(session, str) or not session or not rid or rid == s["round_id"]
                or sha256(session.encode()).hexdigest() != path.stem
                or old.get("date") != s.get("date") or old.get("account_name") != s["account_name"]
                or old.get("profile_hash") != s.get("profile_hash") or not old.get("profile_hash")
                or not old.get("cross_page", {}).get("recommendation_only")
                or any(old.get(k) for k in ("inflight","subagent_wave","pending_revision"))):
            return False
        expected, observed = s["round_plan"], old.get("round_plan") or {}
        if any(expected.get(k) != observed.get(k) for k in
               ("review_criteria","page_filters","internship_pay_filter","execution_owner")):
            return False
        if old.get("target_met") is True and old.get("stop_reason") == "target_reached" and old.get("phase") in {"halted","finished"}:
            return True
        # A real partial close deliberately saved the original untouched checkpoint.
        # Match the inherited official seal and its existing operation, without resolving it.
        hold = s.get("prior_partial_risk_close") or {}
        if (hold.get("outcome") != "partial_unmet" or hold.get("unknown") != 1
                or hold.get("round_id") != rid or hold.get("session_id") != session
                or hold.get("account") != old["account_name"] or hold.get("date") != old["date"]
                or not hold.get("operation_id") or not hold.get("verified_later_operations")):
            return False
        attempt = self.ledger.get_operation(hold["operation_id"]) or {}
        return (attempt.get("status") == "unknown" and attempt.get("outcome_code") == "risk_control"
                and attempt.get("jobId") == hold.get("job_id") and attempt.get("account_name") == old["account_name"]
                and attempt.get("round_id") == rid and attempt.get("session_id") == session)

    def classify(self, lane, job):
        from execution_roles import operational, rehearsal
        s = self.state
        plan, target = s.get("cross_page") or {}, lane.get("target") or {}
        key = job.get("jobId")
        tab = target.get("tab_id")
        if (not operational(s) or rehearsal(s) or not plan.get("recommendation_only")
                or not s.get("account_name") or not s.get("round_id") or not s.get("bridge_session")
                or not Browser.can_route_job_id(job) or not _window_card(lane,job)
                or lane.get("account_name") != s["account_name"] or target.get("borrowed") is not False
                or target.get("released") or target.get("created_in_round") != s["round_id"]
                or target.get("session") != s["bridge_session"] or not target.get("url")
                or type(tab) is not int or s.get("source_tabs", {}).get(str(tab)) != target
                or key in s.get("jd_reviews", {}) or key in plan.get("candidates", {})
                or key in plan.get("conflicts", {}) or key in s.get("job_requirements", {})
                or key in s.get("parallel", {}).get("pending_reviews", {})
                or s.get("pending_revision") or (plan.get("retry") or {}).get("job", {}).get("jobId") == key):
            return None
        if key not in self.old_attempts:
            self.old_attempts[key] = any(
                row.get("account_name") == s["account_name"] and row.get("round_id")
                and row["round_id"] != s["round_id"] and row.get("operation_id")
                and row.get("decision") == "APPROVE" and row.get("attempted_at") and not row.get("legacy_source")
                for row in self.ledger.unresolved_attempts(job_id=key))
        if self.old_attempts[key]:
            return "prior_unresolved_contact"
        if self.archives is None:
            try:
                self.archives = [(path, path.read_bytes()) for path in self._archive_paths()]
            except (ValueError, KeyError, OSError):
                self.archives = []
        import json
        token = ('"' + key + '"').encode("ascii")
        rounds = set()
        for path, native in self.archives:
            if token not in native:
                continue
            try:
                old = json.loads(native)
                if (self._same_terminated_scope(old,path)
                        and recorded_recommendation(old,job) == "incomplete_jd"):
                    rounds.add(old["round_id"])
            except (ValueError, TypeError, KeyError, AttributeError, OSError):
                continue
            if len(rounds) == 2:
                return "prior_repeated_incomplete_jd"
        return None


class ConfirmedReaderContact:
    """Recognize a native delivery in this round, solely to retire duplicate reader work."""
    def __init__(self, root, state):
        from ledger import Ledger
        self.state = state
        self.ledger = Ledger(root, readonly=True)
        self.checked = {}
        self.results = None

    def _receipt(self, key):
        from datetime import datetime
        from ledger import is_confirmed_delivery
        from storage import CHINA
        state = self.state
        if self.results is None:
            self.results = {}
            for item in state.get("results") or []:
                self.results.setdefault(item.get("jobId"), []).append(item)
        results = self.results.get(key, [])
        if len(results) != 1:
            return None
        result, = results
        operation = result.get("operation_id")
        if (not isinstance(operation, str) or not operation or result.get("status") != "success"
                or result.get("decision") != "APPROVE"):
            return None
        candidate = state["cross_page"].get("candidates", {}).get(key) or {}
        if candidate.get("status") != "confirmed" or candidate.get("operation_id") != operation:
            return None
        row = self.ledger.get_operation(operation) or {}
        proof = row.get("receipt")
        if (not isinstance(proof, dict) or proof.get("evidence_kind") != "delivery_notice"
                or proof.get("manual") or row.get("manual_review") or row.get("receipt_review")
                or row.get("decision") != "APPROVE" or not is_confirmed_delivery(row)
                or row.get("jobId") != key or row.get("operation_id") != operation
                or any(row.get(field) != state.get(field)
                       for field in ("account_name", "round_id", "session_id", "date"))
                or row.get("source_date", state["date"]) != state["date"]):
            return None
        try:
            attempted = datetime.fromisoformat(row.get("attempted_at") or "")
            if attempted.tzinfo is None or attempted.astimezone(CHINA).date().isoformat() != state["date"]:
                return None
        except (TypeError, ValueError, OverflowError):
            return None
        # A separate unresolved original send or a ledger/checkpoint disagreement
        # must remain visible to the ordinary workflow; this isn't reconciliation.
        if any(not r.get("legacy_source") and r.get("account_name") in (None, "", state["account_name"])
               for r in self.ledger.unresolved_attempts(job_id=key)):
            return None
        return row

    def matches(self, lane, job):
        from execution_roles import operational, rehearsal
        from storage import now
        s = self.state
        plan, target = s.get("cross_page") or {}, lane.get("target") or {}
        key, tab = job.get("jobId"), target.get("tab_id")
        if (not operational(s) or rehearsal(s) or not plan.get("recommendation_only")
                or any(not s.get(field) for field in ("account_name", "bridge_session", "round_id", "session_id"))
                or s.get("date") != now().date().isoformat() or s.get("pending_revision")
                or s.get("stop_reason") or s.get("target_met") or "safety_source" in (s.get("parallel") or {})
                or not Browser.can_route_job_id(job) or not _window_card(lane, job)
                or lane.get("status") != "active" or lane.get("account_name") != s["account_name"]
                or type(tab) is not int or tab <= 0 or tab in s.get("retained_tab_ids", ())
                or target.get("released") or target.get("borrowed") is not False or not target.get("url")
                or target.get("created_in_round") != s["round_id"] or target.get("session") != s["bridge_session"]
                or s.get("source_tabs", {}).get(str(tab)) != target
                or key in plan.get("conflicts", {}) or key in s.get("job_requirements", {})
                or key in s.get("parallel", {}).get("pending_reviews", {})
                or (s.get("jd_reviews", {}).get(key) or {}).get("code") == "job_identity_unverified"
                or (s.get("jd_reviews", {}).get(key) or {}).get("card_identity_conflict")
                or (plan.get("retry") or {}).get("job", {}).get("jobId") == key
                or (s.get("inflight") or {}).get("jobId") == key):
            return False
        if key not in self.checked:
            self.checked[key] = self._receipt(key)
        row = self.checked[key]
        return bool(row and all(display_name_key(row.get(field)) and
                    display_name_key(row[field]) == display_name_key(job.get(field))
                    for field in ("title", "company")))


def terminal_observation(lane, state, *, prior=None, confirmed=None):
    """Settle an already signed old head without page I/O; don't read a different job on its lease."""
    pending = lane.get("pending") or []
    if (not pending or lane.get("force_full_ids") or lane.get("scan_ahead")
            or lane.get("refresh_stale_window") or lane.get("archived_job_detail")):
        return None
    def settled(job):
        return (_window_card(lane, job) and (recorded_recommendation(state,job)
                or confirmed is not None and confirmed.matches(lane,job)
                or prior is not None and prior.classify(lane,job)))

    first = pending[0]
    if not settled(first):
        return None
    echoes = {}
    for job in pending:
        if settled(job):
            echoes.setdefault(job["jobId"], job)
    lane["pending"] = [j for j in pending if echoes.get(j["jobId"]) != j]
    return {"kind":"terminal_echo", "job":first, "echoed_jobs":list(echoes.values())[1:]}


def _window_card(lane, card):
    target = lane.get("target") or {}
    return card.get("source_tab_id") == target.get("tab_id") and card.get("source_url") == target.get("url")


def _stale_position(lane):
    """Prefer a guarded list observation over another detail read from a drifting window."""
    if lane.get("force_full_ids"):
        return None
    tracked = lane.get("stale_buffer")
    pending = [card for card in lane.get("pending", ()) if _window_card(lane, card)]
    if tracked is not None:
        streak = tracked.get("streak") or {}
        target = lane.get("target") or {}
        position = streak.get("position")
        if (streak.get("tab_id") == target.get("tab_id") and streak.get("url") == target.get("url")
                and len(streak.get("ids", ())) >= 2 and any(c.get("source_position") == position for c in pending)):
            return position
        return None
    # Old checkpoints kept incomplete counts but not the individual evidence.
    # A displaced buffer after several incompletes merits a fresh observation,
    # not a claim that any of its unobserved IDs are missing.
    positions = {c.get("source_position") for c in pending}
    if len(positions) == 1 and lane.get("reader_events", {}).get("incomplete", 0) >= 2:
        position, = positions
        frontier = lane.get("batch", {}).get("review_position")
        if position is not None and frontier is not None and position != frontier:
            return position
    return None


def _repeated_missing(lane, job):
    position = job.get("source_position")
    if position is None or not _window_card(lane, job):
        return
    buffer = lane["stale_buffer"]
    scope = {"position": position, "tab_id": job["source_tab_id"], "url": job["source_url"]}
    streak = buffer.get("streak") or {}
    ids = streak.get("ids", ()) if all(streak.get(k) == v for k, v in scope.items()) else ()
    buffer["streak"] = {**scope, "ids": list(dict.fromkeys((*ids, job["jobId"])))[-2:]}


def prepare_reader_work(cursor, state, claimed, *, confirmed=None):
    """Choose one distinct review or advance an overlapping feed, keeping every pending card."""
    scope = state.get("cross_page") or state["round_plan"]
    sources = recommendation_keys(scope)
    key = cursor["keyword"]
    if key in sources and (scope.get("recommendation_only") or len(sources) > 1) and _stale_position(cursor) is not None:
        cursor["refresh_stale_window"] = True
        return True
    if key not in sources or len(sources) < 2:
        prefer_unclaimed_card(cursor, claimed)
        return True
    pending = cursor.get("pending") or []
    if not pending or cursor.get("force_full_ids"):
        return True
    peers = state["parallel"]["lanes"]
    reviews = state.get("jd_reviews", {})
    # An earlier live reader can cover identical copies. Free this feed to discover its next
    # window while that peer works. A parked reader cannot provide coverage.
    earlier = {}
    for other in sources[:sources.index(key)]:
        lane = peers.get(other) or {}
        if lane.get("status") == "active":
            for card in lane.get("pending", ()):
                earlier.setdefault(card["jobId"], []).append(card)
    choices = []
    reusable = []
    terminal = []
    identity_wait = []
    for i, job in enumerate(pending):
        jid = job["jobId"]
        if _window_card(cursor, job) and (recorded_recommendation(state, job)
                or confirmed is not None and confirmed.matches(cursor, job)):
            terminal.append(i)
        elif _window_card(cursor, job) and waiting_for_identity(state, job):
            identity_wait.append(i)
        elif reviewed_card(reviews.get(jid), job):
            reusable.append(i)
        elif not _same_surface(claimed.get(jid, {}), job):
            covered = any(_same_surface(copy, job) for copy in earlier.get(jid, ()))
            choices.append((covered, i))
    best = min(choices) if choices else None
    if best and not best[0]:
        pending.insert(0, pending.pop(best[1]))
        return True
    if terminal:
        # Clear an unchanged echo locally only when no fresh unclaimed card
        # can use this lease. Held/failed reads aren't counted as full reviews.
        pending.insert(0, pending.pop(terminal[0]))
        return True
    if identity_wait:
        # A verified unresolved copy never outranks freely available new work.
        # When there is no new free card, move the unchanged copy to its
        # waiting cursor once; do not cycle through the same failed head.
        pending.insert(0, pending.pop(identity_wait[0]))
        return True
    if (not cursor.get("batch", {}).get("exhausted") and not reusable
            and cursor.get("last_overlap_frontier") != len(cursor.get("seen_ids", ()))):
        cursor["scan_ahead"] = True
        return True
    if best or reusable:
        index = best[1] if best else reusable[0]
        pending.insert(0, pending.pop(index))
        return True
    # All queued IDs are being read on other leased tabs. The pump will refill this
    # slot after their receipts or a local failure, retaining this page and its cursor.
    return False


def _mounted_repeats(driver, queue, reviews, forced):
    eligible = [job for job in queue if job["jobId"] not in forced and reviewed_card(reviews.get(job["jobId"]), job)]
    if len(eligible) < 2 or eligible[0] != queue[0]:
        return []
    mounted = {}
    for card in driver.surface():
        mounted.setdefault(card["jobId"], []).append(card)
    matched = []
    for job in eligible:
        rows = mounted.get(job["jobId"]) or []
        # Leave ambiguous, moved or absent cards for the ordinary identified reader.
        if rows and all(card.get("source_url") == job["source_url"] and
                        card["source_tab_id"] == job["source_tab_id"] and reviewed_card(reviews[job["jobId"]], card)
                        for card in rows):
            matched.append(job)
    return matched


def advance_lane(lane, *, profile, plan, filters, account, session, round_id, daemon_url=None, stop_event=None,
                 worker_tab=None, reviews=None, protected_tabs=()):
    """One concurrent, non-sending step on a single explicit tab. The caller atomically merges its event."""
    if stop_event is not None and stop_event.is_set():
        return {"kind": "stopped"}
    driver = _driver(lane, account, session, round_id, daemon_url, protected_tabs)
    if driver.tab_id is None:
        raise BrowserError("stale_page", "并行来源尚未完成绑定")
    if worker_tab is not None:
        if worker_tab != driver.tab_id:
            raise BrowserError("wrong_landing", "分身工单与来源标签不一致")
        driver.review_tab = worker_tab
    _route(driver, driver.expected_url, source_query(lane["keyword"], plan), stored=True)
    driver.discovery_stop = stop_event
    driver.before_discovery_action = lambda: _snapshot_tabs(driver)
    rules = plan.get("card_exclusions") or []
    driver.card_screening = bool(rules)
    driver.card_exclusions = lane.setdefault("card_exclusions", {})
    queue = lane.setdefault("pending", [])
    seen = lane.setdefault("seen_ids", [])
    forced = lane.get("force_full_ids", [])
    unidentified = []
    scope = plan.get("cross_page_priority", {})
    multiple_feeds = scope.get("recommendation_only") or len(recommendation_keys(plan)) > 1
    recommendation_pool = multiple_feeds and source_query(lane["keyword"], plan) is None
    identity_wait = lane.get("identity_wait_cards") or {}
    if recommendation_pool and identity_wait:
        def changed_waiting(job):
            old = identity_wait.get(job["jobId"])
            return bool(old and not _same_observed_card(old, job))
        driver.changed_waiting_card = changed_waiting
    scan_ahead = lane.pop("scan_ahead", False)
    lane.pop("refresh_stale_window", None)
    stale_position = _stale_position(lane) if recommendation_pool else None
    # The oldest runtime snapshot can lack a tracker. Do not consume that
    # hint until a valid list observation has committed.
    buffer = lane.get("stale_buffer") or {"held": {}}
    if recommendation_pool and stale_position is None:
        lane["stale_buffer"] = buffer
    held = buffer.get("held") or {}
    hidden = {c["jobId"]: c for c in queue if stale_position is not None
              and c.get("source_position") == stale_position and _window_card(lane, c)}
    scan_ahead = scan_ahead and not hidden
    saved_queue = bool(queue) and not scan_ahead and not hidden
    try:
        saved_detail = lane.pop("archived_job_detail", None)
        if saved_detail is not None:
            # A coordinator read the recorded public link under the current account/filter binding.
            # The signed, single-job ticket carries that fresh JD; workers never navigate another tab.
            if (len(queue) != 1 or forced != [queue[0]["jobId"]] or not queue[0].get("recheck_detail_url")
                    or saved_detail.get("jobId") != queue[0]["jobId"]
                    or saved_detail.get("detail_url") != queue[0]["recheck_detail_url"]
                    or saved_detail.get("identity_basis") != "saved_link_id_title_company"
                    or saved_detail.get("source_url") != driver.expected_url
                    or saved_detail.get("source_tab_id") != driver.tab_id or saved_detail.get("account_name") != account):
                raise BrowserError("job_identity_unverified", "单岗详情与本工单的岗位、账号或来源见证不符。")
            job = queue.pop(0)
            forced.clear()
            current = {**job, **saved_detail, "surface_info": dict(job)}
            current["salary"] = current.get("salary_decrypted") or current.get("salary") or job.get("salary")
            return dict(kind="jd", job=job, jd=current, unidentified=[])
        if not queue or scan_ahead or hidden:
            previous = lane.get("batch", {})
            if hidden:
                # Start at the real mounted position. Another attempt to go
                # back to the old cursor may create exactly the same stale read.
                previous = {k: v for k, v in previous.items() if k != "review_position"}
            if scan_ahead:
                lane["last_overlap_frontier"] = len(set(seen))
            try:
                # A previously absent card may be reviewed when it actually returns.
                # Keep it in the source's cumulative discovery count across retries.
                queued = {job["jobId"] for job in queue} - set(hidden)
                retryable = (held.keys() | hidden.keys()) - queued
                retryable.update(jid for jid in seen if jid not in queued and (review := (reviews or {}).get(jid))
                                 and review.get("status") == "incomplete"
                                 and review.get("reason") in (MissingCardError.absent, MissingCardError.namesake))
                result = driver.collect([jid for jid in seen if jid not in retryable], previous)
            except BrowserError as exc:
                if scan_ahead and queue and exc.code == "empty_list":
                    return {"kind": "window"}
                raise
            new = result["new_jobs"]
            jobs = [*new, *result.get("changed_cards", [])]
            if identity_wait:
                jobs = [job for job in jobs if job.get("jobId") not in identity_wait
                        or not _same_observed_card(identity_wait[job["jobId"]], job)]
                for job in jobs:
                    identity_wait.pop(job.get("jobId"), None)
            for job in jobs:
                if not job.get("jobId"):
                    raise BrowserError("selector_broken", "来源窗口含未能确定岗位 ID 的卡片")
                if job.get("source_url") and driver._page_key(job["source_url"]) != driver.expected_url:
                    raise BrowserError("wrong_landing", "卡片来源与本路绑定不符")
                job.update(jobId=str(job["jobId"]), source_url=driver.expected_url,
                           salary_max_k=parse_salary_max_k(job.get("salary", "")))
            if hidden:
                queue[:] = [card for card in queue if card["jobId"] not in hidden]
                held.update(hidden)
                buffer.pop("streak", None)
                lane["stale_buffer"] = buffer
            if held:
                for job in jobs:
                    held.pop(job["jobId"], None)
                buffer["held"] = held
            seen.extend(job["jobId"] for job in new if job["jobId"] not in retryable)
            batch = lane["batch"] = dict(result["state"], batch_num=previous.get("batch_num", 0) + 1,
                                         total_cards=len(jobs), total_extracted=len(seen))
            if scan_ahead:
                queued = {item["jobId"]: item for item in queue}
                queued.update((item["jobId"], item) for item in jobs)
                queue[:] = queued.values()
            else:
                queue.extend(jobs)
            unidentified = result.get("unidentified", [])
            if recommendation_pool and queue:
                # Publish this mounted window before opening a card. Other slots can now
                # claim different IDs, even when every recommendation URL and card is identical.
                return dict(kind="window", unidentified=unidentified)
            if not queue:
                detail = batch.get("exhaust_reason") or "仍无明确结束证据"
                if batch.get("exhaust_verified"):
                    return dict(kind="exhausted", detail=detail, unidentified=unidentified)
                if batch.get("exhausted"):
                    # Revisiting a parked source receives a fresh bounded scroll budget.
                    batch.update(exhausted=False, stable=0, scroll_budget_start=batch.get("total_scrolls", 0))
                    return dict(kind="parked", code="coverage_unverified", detail=detail,
                                guarded_park_time=time(), guarded_park_work=driver.work_id,
                                unidentified=unidentified)
                return dict(kind="window", unidentified=unidentified)
        # A foreground verification may appear while another source is collecting
        # its list. Observe it before this worker goes on to inspect a job.
        _snapshot_tabs(driver)
        job = queue[0]
        job_id = job["jobId"]
        prior = (reviews or {}).get(job_id)
        if job_id not in forced and reviewed_card(prior, job):
            if recommendation_pool:
                repeats = _mounted_repeats(driver, queue, reviews or {}, forced)
                if repeats:
                    keys = {item["jobId"] for item in repeats}
                    queue[:] = [item for item in queue if item["jobId"] not in keys]
                    buffer.pop("streak", None)
                    lane.pop("binding_retry", None)
                    return dict(kind="review_reused", job=repeats[0], reused_jobs=repeats[1:], unidentified=unidentified)
            try:
                mounted = driver.align_card(job)
            except MissingCardError as exc:
                if exc.covers(job):
                    raise
                mounted = {}
            if reviewed_card(prior, mounted):
                buffer.pop("streak", None)
                queue.pop(0)
                lane.pop("binding_retry", None)
                return dict(kind="review_reused", job=job, unidentified=unidentified)
        old = driver.card_exclusions.get(job_id)
        if old and any(display_name_key(old.get(k)) != display_name_key(job.get(k)) for k in ("title", "company")):
            driver.card_exclusions.pop(job_id)
            raise BrowserError("job_identity_unverified", "同一岗位的来源名片与先前登记的名称或公司冲突")
        match = card_match(job, rules) if rules and job_id not in forced and not (prior or {}).get("recheck_pay_on_sighting") else None
        if match and (not old or (old["rule"], old["evidence"]) == (match["rule"], match["evidence"])):
            try:
                current = driver.align_card(job)
            except MissingCardError as exc:
                if exc.covers(job):
                    raise
                current = {}
            if card_match(current, rules) == match:
                driver.card_exclusions[job_id] = {**job, **match}
                buffer.pop("streak", None)
                queue.pop(0)
                lane.pop("binding_retry", None)
                return dict(kind="card_excluded", job=job, match=match, unidentified=unidentified)
        driver.card_exclusions.pop(job_id, None)
        detail = driver.read_complete(job)
        buffer.pop("streak", None)
        current = {**job, **detail, "surface_info": dict(job)}
        current["salary"] = detail.get("salary_decrypted") or detail.get("salary") or job.get("salary")
        queue.pop(0)
        if job_id in forced:
            forced.remove(job_id)
        lane.pop("binding_retry", None)
        return dict(kind="jd", job=job, jd=current, unidentified=unidentified)
    except BrowserError as exc:
        exc = _page_error(driver, lane, exc)
        if exc.code == "lane_cancelled":
            return dict(kind="stopped", unidentified=unidentified)
        if exc.code in {"stale_job", "job_identity_unverified", "incomplete_jd"} and queue:
            job = queue.pop(0)
            event = dict(kind="incomplete", job=job, code=exc.code, detail=exc.detail, unidentified=unidentified)
            if (scope.get("recommendation_only") and recommendation_pool and not forced
                    and exc.code == "incomplete_jd" and (work := getattr(exc, "detail_load_evidence", None))
                    and work == driver.work_id and lane.get("target", {}).get("borrowed") is False):
                event["detail_load_failure"] = {"work": work, "at": time()}
            if recommendation_pool and saved_queue and not forced:
                if isinstance(exc, MissingCardError) and exc.code == "stale_job":
                    _repeated_missing(lane, job)
                else:
                    buffer.pop("streak", None)
            if isinstance(exc, MissingCardError) and exc.covers(job) and saved_queue and not forced:
                # A namesake with another ID cannot invalidate a verified approval
                # of this ID from a different source.
                event["code"] = "stale_job"
                # Every other card collected at this position was checked by the same
                # mounted-ID observation. Preserve cards from other scroll positions.
                missing = [card for card in queue if exc.covers(card) and card["jobId"] not in exc.mounted_ids
                           and card.get("source_url") == job.get("source_url")
                           and card.get("source_tab_id") == job.get("source_tab_id")]
                if missing:
                    missing_ids = {card["jobId"] for card in missing}
                    queue[:] = [card for card in queue if card["jobId"] not in missing_ids]
                    event["missing_jobs"] = missing
            if job["jobId"] in forced:
                forced.remove(job["jobId"])
            return event
        if exc.code in {"stale_page", "page_filter_unverified", "page_timeout"} and not lane.get("binding_retry"):
            lane["binding_retry"] = "requested"
            return dict(kind="window", unidentified=unidentified)
        if exc.code in LOCAL_STOPS or exc.code == "page_timeout":
            return dict(kind="parked", code=exc.code, detail=exc.detail, unidentified=unidentified)
        if stop_event is not None and exc.code in GLOBAL_STOPS:
            stop_event.set()
        raise exc


def close_lane(lane, *, account, session, round_id, daemon_url=None, account_witness=None):
    """Called after workers settle and the coordinator releases all receipt/identity holds."""
    target = lane.get("target") or {}
    if (target.get("created_in_round") != round_id or target.get("borrowed") or
            lane.get("opening") or lane.get("pending_filter")):
        return False
    driver = _driver(lane, account, session, round_id, daemon_url)
    if account_witness:
        return driver.close_idle_source(target, account, release_current=True, account_witness=account_witness)
    return driver.close_idle_source(target, account, release_current=True)
