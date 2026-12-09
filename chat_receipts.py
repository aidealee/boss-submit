"""Attribute a BOSS chat receipt to one operation using the signed-in page only."""

import hashlib
import json
import math
import time
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

from browser import BrowserError, CHROME_KIND_JS
from ledger import FIRST_CONTACT_MAX_LEAD_MS
from source_lifecycle import _preparations, _used_pages


CHAT_URL = "https://www.zhipin.com/web/geek/chat"
SCRIPT = Path(__file__).with_name("chat-receipt.js")
VISIT = "chat_receipt_visit"
IDENTITY = ("operation_id", "account_name", "jobId", "title", "company", "boss_name")


def _chat_url(url):
    parts = urlsplit(url or "")
    return (
        parts.scheme == "https"
        and parts.netloc == "www.zhipin.com"
        and parts.path.rstrip("/") == "/web/geek/chat"
    )


def _unknown(why):
    return {"status": "unverified", "detail": why}


def _epoch(value):
    try:
        stamp = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        return stamp.timestamp() * 1000 if stamp.tzinfo else None
    except (ValueError, OSError, OverflowError):
        return None


def _page(driver, tab, op, inputs):
    if not driver.identified:
        driver.check()
    native = driver.identity_source == "windows_peer" and driver._native_witness()
    encoded = ",".join(json.dumps(v, ensure_ascii=False) for v in (driver.plan, op, inputs))
    code = f"{SCRIPT.read_text(encoding='utf-8')}({encoded}, {CHROME_KIND_JS}, {json.dumps(native)})"
    reply = driver._command(
        "evaluate",
        {"tabId": tab, "code": code},
        page_guarded=True,
        read_only=op in {"guard", "lookup", "messages"},
    ).get("value")
    if not isinstance(reply, dict):
        raise BrowserError("bridge_error", "WebBridge 没有返回消息页面的核账结果")
    if reply.get("error"):
        exc = BrowserError(reply["error"], reply.get("detail") or "消息页未通过核账检查")
        exc.incident_tab = tab
        raise exc
    return reply


def _ready(driver, tab, op, fields):
    deadline = time.monotonic() + driver.timing["page_ready_seconds"]
    while True:
        reply = _page(driver, tab, op, fields)
        if reply.get("status") != "loading" or time.monotonic() >= deadline:
            return reply
        time.sleep(driver.timing["panel_poll_seconds"])


def _tabs(driver):
    owned = driver._command("list_tabs").get("tabs")
    visible = driver._command("list_browser_tabs").get("tabs")
    if not isinstance(owned, list) or not isinstance(visible, list):
        raise BrowserError("bridge_error", "WebBridge 未返回可核实的消息页标签清单")
    boss = [
        t
        for t in visible
        if (urlsplit(t.get("url") or "").hostname or "").split(".")[-2:] == ["zhipin", "com"]
    ]
    driver._check_challenge_urls(owned + boss)
    return {t["tabId"]: t for t in owned}, {t["tabId"]: t for t in visible}


def _attach(driver, tid):
    row = driver._command("attach_tab", {"tabId": tid})
    if row.get("tabId") != tid or row.get("borrowed") is not False or row.get("keep"):
        raise BrowserError("stale_page", "消息核账所用的标签已不再由本轮独占")
    return row


def _choose_source(driver, state, attempt, owned, baseline_only):
    task = state.get("round_id") or state.get("session_id")
    locked = set(state.get("retained_tab_ids", ())) | {int(k) for k in state.get("saved_detail_visits", {})}
    if baseline_only:
        # Reopening a recommendation list can evict the approved card before contact.
        locked.update((driver.tab_id, attempt.get("source_tab_id")))
    locked.update(t["tab_id"] for t in (state.get("subagent_wave") or {}).get("tickets", ()))
    locked.update(
        row.get("tab_id") or row.get("tabId") for group in _preparations(state) for row in group if row
    )
    inflight = state.get("inflight") or {}
    if inflight and inflight.get("operation_id") != attempt["operation_id"]:
        locked.add(state.get("tab_id"))
    # Loading an inbox in place loses the list's transient selection. Prefer an idle
    # peer over the sending source, and require a durable binding for either.
    choices = []
    for binding in state.get("source_tabs", {}).values():
        tid = binding.get("tab_id")
        actual = owned.get(tid, {})
        if (
            not task
            or not isinstance(tid, int)
            or tid in locked
            or binding.get("created_in_round") != task
            or binding.get("session") != driver.session
            or binding.get("released")
            or binding.get("borrowed")
            or actual.get("borrowed") is not False
            or actual.get("keep")
            or not driver._page_key(actual.get("url"))
            or driver._page_key(actual["url"]) != binding.get("url")
        ):
            continue
        choices.append((tid == driver.tab_id, tid, binding))
    return min(choices, key=lambda x: x[:2])[2] if choices else None


def _remember(driver):
    return (
        driver.tab_id,
        driver.borrowed_tab,
        driver.expected_url,
        driver.page_filters,
        driver.work_id,
        driver.retain_source_tabs,
    )


def _release_driver(driver, saved):
    (
        driver.tab_id,
        driver.borrowed_tab,
        driver.expected_url,
        driver.page_filters,
        driver.work_id,
        driver.retain_source_tabs,
    ) = saved


def _visit_tab(driver, state, attempt, checkpoint, baseline_only):
    owned, visible = _tabs(driver)
    visible_ids = set(visible) | set(owned)
    limit = (state.get("round_plan") or {}).get("parallel_pages", 1)
    occupied = _used_pages(
        state,
        visible_ids=visible_ids,
        exclude_tab=None,
        owned_ids={k for k, v in owned.items() if v.get("borrowed") is False},
    )
    fields = {key: attempt[key] for key in IDENTITY}
    marker = {
        "round": state.get("round_id") or state.get("session_id"),
        "session": driver.session,
        "attempt": fields,
        "origin_tab": driver.tab_id,
    }
    # Do not compete with a navigate for which the coordinator has not obtained an ID.
    if any(m and not m.get("tab_id") for m in _preparations(state)[0]):
        return None
    binding = None if occupied < limit else _choose_source(driver, state, attempt, owned, baseline_only)
    if not binding and occupied >= limit:
        return None
    if binding:
        tid = binding["tab_id"]
        row = _attach(driver, tid)
        driver.tab_id, driver.borrowed_tab, driver.expected_url = tid, None, binding["url"]
        driver.page_filters = binding.get("applied_filters") or []
        if driver._page_key(row.get("url")) != binding["url"]:
            raise BrowserError("wrong_landing", "借用核账的原列表已变化")
        driver._check_bound_account(driver._verified_page().get("user"))
        marker.update(
            tab_id=tid, original_url=row["url"], source_key=binding["url"], filters=list(driver.page_filters)
        )
        args = {"tabId": tid, "url": CHAT_URL}
    else:
        marker["before"] = sorted(visible_ids)
        args = {"url": CHAT_URL, "newTab": True, "group_title": "boss-submit 核账"}
    state[VISIT] = marker
    checkpoint()
    tab = driver._command("navigate", args)
    tid = tab.get("tabId")
    if (
        type(tid) is not int
        or tid <= 0
        or (binding and tid != binding["tab_id"])
        or (not binding and tid in visible_ids)
    ):
        raise BrowserError("stale_page", "无法证明消息页的标签归属")
    marker["tab_id"] = tid
    checkpoint()
    driver.tab_id, driver.borrowed_tab = tid, None
    return marker


def restore_visit(driver, state, checkpoint, *, acknowledged=False):
    marker = state.get(VISIT)
    if not marker:
        return
    fields = marker["attempt"]
    if (
        not marker.get("round")
        or marker["round"] != (state.get("round_id") or state.get("session_id"))
        or marker.get("session") != state.get("bridge_session")
        or marker["session"] != driver.session
        or fields.get("account_name") != state.get("account_name")
        or driver.expected_user != state.get("account_name")
    ):
        raise BrowserError("account_mismatch", "核账现场与当前轮次、会话或账号不符")
    saved = _remember(driver)
    driver.retain_source_tabs = True
    try:
        owned, visible = _tabs(driver)
        tid = marker.get("tab_id")
        reusable = "original_url" in marker
        if tid is None:
            # A crash can fall between the browser's new-tab ACK and the checkpoint.
            created = [
                t for t in owned.values() if t["tabId"] not in marker["before"] and t.get("borrowed") is False
            ]
            if created:
                if len(created) != 1 or not _chat_url(created[0].get("url")) or created[0].get("keep"):
                    raise BrowserError("stale_page", "上次消息开页没有回执，现有标签无法唯一对应")
                tid = created[0]["tabId"]
        if tid in visible or tid in owned:
            if tid not in owned or tid in state.get("retained_tab_ids", ()):
                raise BrowserError("stale_page", "消息现场已转由用户保留")
            row = _attach(driver, tid)
            driver.tab_id, driver.borrowed_tab = tid, None
            in_chat = _chat_url(row.get("url"))
            at_source = reusable and driver._page_key(row.get("url")) == marker["source_key"]
            if not in_chat and not at_source:
                # After a human completes the platform gate, BOSS can return the owned
                # incident tab to an account/list page. Verify that exact tab before moving it.
                identity_url = driver._page_key(row.get("url"), account_page=True)
                if not acknowledged or not identity_url:
                    raise BrowserError("wrong_landing", "核账标签转到意外页面，已保留现场")
                driver.expected_url, driver.page_filters = identity_url, []
                page = driver._op("inspect", {"identityOnly": True})
                driver._check_bound_account(page.get("user"))
                if driver._page_key(page.get("target_url"), account_page=True) != identity_url:
                    raise BrowserError("wrong_landing", "人工核验后的账号见证与原现场不符")
            if in_chat:
                guard = _ready(driver, tid, "guard", fields)
                driver._check_bound_account(guard.get("account"))
                if guard.get("status") != "ready":
                    raise BrowserError("account_unverified", "消息页面的当前账号与平台状态尚未核实")
            if reusable:
                source = state.get("source_tabs", {}).get(str(tid)) or {}
                if (
                    source.get("url") != marker["source_key"]
                    or source.get("session") != driver.session
                    or source.get("created_in_round") != marker["round"]
                    or source.get("borrowed")
                    or source.get("released")
                ):
                    raise BrowserError("stale_page", "原列表的任务归属已变化")
                if (
                    not at_source
                    and driver._command("navigate", {"tabId": tid, "url": marker["original_url"]}).get(
                        "tabId"
                    )
                    != tid
                ):
                    raise BrowserError("stale_page", "未返回核账前的任务标签")
                driver.expected_url, driver.page_filters = marker["source_key"], marker["filters"]
                if driver.page_filters:
                    keyword = parse_qs(urlsplit(marker["original_url"]).query).get("query", [None])[0]
                    page = driver.restore_filters(
                        {"user_name": driver.expected_user},
                        keyword,
                        driver.page_filters,
                        source_url=marker["original_url"],
                    )
                else:
                    page = driver._verified_page(require_cards=True, allow_empty=True)
                driver._check_bound_account(page.get("user"))
                if driver._page_key(page.get("target_url")) != marker["source_key"]:
                    raise BrowserError("wrong_landing", "核账后未恢复原列表与筛选")
            else:
                closed = driver._command("close_tab", {"tabId": tid})
                if closed.get("closed") is not True or tid in _tabs(driver)[1]:
                    raise BrowserError("stale_page", "未确认本轮临时消息页已关闭")
        del state[VISIT]
        checkpoint()
    except BrowserError as exc:
        if not getattr(exc, "incident_tab", None) and marker.get("tab_id"):
            exc.incident_tab = marker["tab_id"]
        raise
    finally:
        _release_driver(driver, saved)


def _identity(attempt, state, driver):
    return (
        all(isinstance(attempt.get(k), str) and attempt[k].strip() for k in IDENTITY)
        and (not attempt.get("round_id") or attempt["round_id"] == state.get("round_id"))
        and state.get("account_name") == attempt["account_name"] == driver.expected_user
        and state.get("bridge_session") == driver.session
        and not getattr(driver, "review_tab", None)
    )


def inspect_attempt(driver, attempt, state, checkpoint, *, baseline_only=False):
    if not _identity(attempt, state, driver):
        return _unknown("原操作缺少可核实的账号、岗位或招聘人")
    restore_visit(driver, state, checkpoint)
    saved = _remember(driver)
    driver.retain_source_tabs = True
    try:
        marker = _visit_tab(driver, state, attempt, checkpoint, baseline_only)
        if not marker:
            return _unknown("当前页面额度内没有可安全使用的任务标签")
        result = _inspect(driver, marker["tab_id"], attempt, baseline_only)
        result["source_reloaded"] = "original_url" in marker and marker["tab_id"] == marker["origin_tab"]
        if not baseline_only and result.get("status") == "confirmed" and attempt.get("publish_proof"):
            # The receipt survives a process failure or platform gate during source restoration.
            attempt["publish_proof"](result)
        restore_visit(driver, state, checkpoint)
        return result
    except BrowserError as exc:
        marker = state.get(VISIT) or {}
        if not getattr(exc, "incident_tab", None) and marker.get("tab_id"):
            exc.incident_tab = marker["tab_id"]
        raise
    finally:
        _release_driver(driver, saved)


def _stamp():
    return datetime.now(timezone.utc).isoformat(timespec="microseconds")


def _baseline(attempt, lookup):
    result = {k: attempt[k] for k in IDENTITY}
    result["observed_at"] = _stamp()
    if lookup.get("status") == "found":
        if (
            lookup.get("job_id") != attempt["jobId"]
            or not lookup.get("conversation_key")
            or not lookup.get("last_message_id")
            or type(lookup.get("last_sent_at_ms")) is not int
        ):
            return None
        result.update(
            conversation_key=lookup["conversation_key"],
            last_message_id=str(lookup["last_message_id"]),
            last_sent_at_ms=lookup["last_sent_at_ms"],
        )
    elif lookup.get("status") == "absent":
        if lookup.get("absence_complete") is True:
            result["absence_complete"] = True
        elif type(lookup.get("recent_prefix_since_ms")) is int and lookup["recent_prefix_since_ms"] > 0:
            result["recent_prefix_since_ms"] = lookup["recent_prefix_since_ms"]
        else:
            return None
    else:
        return None
    return result


def _latest_possible(timestamp):
    # Conversation summaries can publish a whole second for a millisecond message.
    return timestamp + 999 if timestamp % 1000 == 0 else timestamp


def _message_key(conversation, mid):
    return hashlib.sha256(json.dumps([conversation, mid], separators=(",", ":")).encode()).hexdigest()


def _receipt(attempt, evidence):
    if (
        evidence.get("account") != attempt["account_name"]
        or evidence.get("job_id") != attempt["jobId"]
        or not evidence.get("conversation_key")
        or evidence.get("status") != "ready"
    ):
        return _unknown("未能把当前会话与本岗、招聘人及原账号核实为同一会话")
    begin, end = _epoch(attempt.get("attempted_at")), _epoch(attempt.get("finished_at"))
    if begin is None or end is None or end < begin:
        return _unknown("缺少本次实际发送操作的起止时间")
    baseline = attempt.get("chat_baseline") or {}
    prior = _epoch(baseline.get("observed_at"))
    same_baseline = (
        all(attempt[k] == baseline.get(k) for k in IDENTITY) and prior is not None and prior <= begin
    )
    conversation = str(evidence["conversation_key"])
    if (
        same_baseline
        and baseline.get("conversation_key")
        and str(baseline["conversation_key"]) != conversation
    ):
        return _unknown("本次发送前后对应的会话标识不同")

    # Legacy ledger timestamps may have been truncated to seconds. A dated
    # outgoing message in that first fraction is not necessarily after the click.
    start_iso = str(attempt["attempted_at"])
    first_certain = begin + (0 if "." in start_iso else 1000)
    ordered = [str(mid) for mid in evidence.get("visible_message_ids", [])]
    positions = {mid: i for i, mid in enumerate(ordered)} if len(set(ordered)) == len(ordered) else {}
    anchor = str(baseline.get("last_message_id") or "")
    choices = {}
    for message in evidence.get("outgoing") or []:
        moment, mid = message.get("sent_at_ms"), message.get("message_id")
        if (
            type(moment) is not int
            or moment <= 0
            or not isinstance(mid, (str, int))
            or not str(mid).strip()
            or message.get("status") not in {"read", "delivered"}
        ):
            continue
        mid = str(mid)
        card = message.get("first_contact_card")
        if card is not None and (not isinstance(card, dict) or card.get("job_id") != attempt["jobId"]):
            continue
        after_anchor = None
        if same_baseline and baseline.get("conversation_key"):
            if anchor in positions and mid in positions:
                after_anchor = positions[mid] > positions[anchor]
            elif type(baseline.get("last_sent_at_ms")) is int:
                after_anchor = moment > _latest_possible(baseline["last_sent_at_ms"])
            if mid == anchor or after_anchor is not True:
                continue
        precise = first_certain <= moment <= end
        change = False
        if same_baseline and attempt.get("live_check") is True:
            if baseline.get("conversation_key"):
                change = after_anchor is True
            elif baseline.get("absence_complete") is True:
                change = True
            elif type(baseline.get("recent_prefix_since_ms")) is int:
                change = moment > _latest_possible(baseline["recent_prefix_since_ms"])
        proof = {}
        if change or precise:
            binding = "before_after" if change else "send_window"
        elif card and attempt.get("first_contact_clicked") is True and "." in start_iso:
            # The two clocks alone cannot identify an earlier message. Require the
            # callback card generated for THIS opening directly after the greeting.
            card_id, card_time = card.get("message_id"), card.get("sent_at_ms")
            lead = math.ceil(begin - moment)
            if (not 0 < lead <= FIRST_CONTACT_MAX_LEAD_MS or type(card_time) is not int
                    or not 0 <= card_time - moment <= 1000 or not isinstance(card_id, str) or not card_id
                    or mid not in positions or positions.get(card_id) != positions[mid] + 1):
                continue
            binding = "first_contact_card"
            proof.update(card_message_id=_message_key(conversation, card_id), clock_lead_ms=lead)
        else:
            continue
        choices[mid] = (moment, binding, message["status"], proof)
    if len(choices) != 1:
        return _unknown("没有找到唯一可归属于本次发送的已送达出站消息")
    mid, (moment, binding, delivery, proof) = next(iter(choices.items()))
    return dict(
        status="confirmed",
        evidence_kind="chat_outgoing",
        operation_id=attempt["operation_id"],
        jobId=attempt["jobId"],
        account_name=attempt["account_name"],
        message_id=_message_key(conversation, mid),
        sent_at_ms=moment,
        attribution=binding,
        message_status=delivery,
        detail="在同账号、岗位和招聘人的对应会话内核实了本次发出的消息",
        **proof,
    )


def _inspect(driver, tab, attempt, baseline_only):
    fields = {k: attempt[k] for k in IDENTITY}
    guard = _ready(driver, tab, "guard", fields)
    driver._check_bound_account(guard.get("account"))
    if guard.get("status") != "ready":
        return _unknown("消息页未完成加载")
    lookup = _ready(driver, tab, "lookup", fields)
    if baseline_only:
        before = _baseline(attempt, lookup)
        if before:
            return {"status": "baseline", "baseline": before}
        return _unknown("发送前没有取得能排除历史消息的会话边界")
    visited = set()
    for _ in range(driver.timing["landing_checks"]):
        if lookup.get("status") != "absent":
            break
        window = lookup.get("window_key")
        if not window or window in visited:
            break
        visited.add(window)
        if _page(driver, tab, "advance", fields).get("status") != "advanced":
            break
        time.sleep(driver.timing["panel_poll_seconds"])
        lookup = _ready(driver, tab, "lookup", fields)
    # Older conversations may not be mounted in the recent list. Use BOSS's own
    # contact search and still require the exact job ID, employer and recipient.
    for search_by in ("company", "peer"):
        if lookup.get("status") != "absent":
            break
        fields["search_by"] = search_by
        if _page(driver, tab, "search", fields).get("status") != "searching":
            break
        lookup = _ready(driver, tab, "search_lookup", fields)
    if lookup.get("status") != "found" or not lookup.get("conversation_key"):
        return _unknown("可读消息列表中没有找到本岗位的唯一会话")
    fields["conversation_key"] = lookup["conversation_key"]
    if _page(driver, tab, "select", fields).get("status") not in {"selected", "loading"}:
        return _unknown("无法打开已核实的对应会话")
    data = _ready(driver, tab, "messages", fields)
    if str(data.get("conversation_key")) != str(fields["conversation_key"]):
        return _unknown("会话选择已变化")
    return _receipt(attempt, data)
