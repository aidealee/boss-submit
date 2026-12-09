"""Read a message receipt under the original contact intent. This module never sends."""
from datetime import datetime, timedelta
import json

from browser import BrowserError, approved_detail_matches
from ledger import ChatReceiptConflict, first_contact_witness
from storage import read_json


def allowed(flow):
    state = flow.s
    return (not state.get("ended_explicitly")
            and "safety_source" not in state.get("parallel", {})
            and not state.get("serial_safety_incident") and not read_json(flow.root / "batch_delivery_stop.json")
            and (state.get("phase") != "halted" or state.get("stop_reason") in {
                "consecutive_unknown", "receipt_streak_resolved", "interrupted_delivery", "message_receipt_recheck"}))


def _attempt(job, state, op):
    if (not op or not job.get("jobId") or not job.get("company") or not job.get("boss_name")
            or not job.get("account_name") or job["account_name"] != state.get("account_name")):
        return {}
    attempt = {k:job.get(k) for k in ("jobId","company","boss_name","boss_title","account_name","source_url","source_tab_id")}
    attempt.update(title=job.get("job_title") or job.get("title"), operation_id=op, round_id=state.get("round_id"))
    return attempt if attempt["title"] else {}


def _inspect(flow, attempt, *, baseline=False):
    driver = flow.browser()
    inspect = getattr(driver, "inspect_chat_receipt", None)
    if not inspect:
        return {}
    result = inspect(attempt, state=flow.s, checkpoint=lambda: flow.cp.save(refresh_views=False), baseline_only=baseline)
    return result if isinstance(result, dict) else {}


def before_delivery(flow, job, jd, op):
    attempt = _attempt({**job, **jd},flow.s,op)
    if not attempt or not allowed(flow):
        return None
    result = _inspect(flow, attempt, baseline=True)
    if result.get("source_reloaded") and not job.get("recheck_detail_url"):
        live = flow.browser().read_complete(job)
        if not approved_detail_matches(jd, {**job, **live}):
            raise BrowserError("stale_job","返回岗位页后完整 JD 或岗位身份与原审批不符")
    return result.get("baseline") if result.get("status") == "baseline" else None


def _legacy_start(flow, row):
    # Older ledger timestamps were truncated to seconds. Prefer the exact durable
    # intent, otherwise exclude the entire ambiguous first second.
    op = row["operation_id"]
    path = flow.root / "run.jsonl"
    if path.is_file():
        with path.open(encoding="utf-8-sig") as stream:
            for line in stream:
                if op not in line or "contact_intent" not in line:
                    continue
                try:
                    event = json.loads(line)
                except ValueError:
                    continue
                if (event.get("event") == "contact_intent" and event.get("operation_id") == op
                        and event.get("jobId") == row["jobId"] and event.get("session_id") == row["session_id"]
                        and event.get("round_id") == row.get("round_id") and event.get("started_at")):
                    return event["started_at"], True
    try:
        start = datetime.fromisoformat(row["attempted_at"])
        return (start if start.microsecond else start + timedelta(seconds=1)).isoformat(timespec="microseconds"), False
    except (KeyError, TypeError, ValueError):
        return None, False


def inspect_record(flow, row, *, live=False):
    """Return the new append-only review or leave the original unknown untouched."""
    op = row["operation_id"]
    previous = flow.ledger.get_operation(op + "/review")
    if previous and previous.get("reviewed_operation") == op:
        return previous
    if (row.get("status") != "unknown" or row.get("legacy_source") or not allowed(flow)
            or row.get("round_id") != flow.s.get("round_id")
            or not row.get("round_id") and row.get("session_id") != flow.s.get("session_id")):
        return None
    attempt = _attempt(row, flow.s, op)
    if not attempt:
        return None
    window = row.get("chat_window") or {}
    if not window and (row.get("receipt") or {}).get("manual"):
        return None
    started, traced = ((window["started_at"], True) if window.get("started_at") else _legacy_start(flow, row))
    attempt.update(attempted_at=started, first_contact_clicked=traced and first_contact_witness(row),
                   finished_at=window.get("finished_at") or row.get("timestamp"),
                   chat_baseline=window.get("baseline"), live_check=live)
    if not attempt["attempted_at"] or not attempt["finished_at"]:
        return None
    reviewed = None
    published = False
    reason = "已在该岗位的 BOSS 会话核对本次本人发出的消息。"

    def record_proof(proof):
        nonlocal reviewed, published
        published = True
        try:
            reviewed = flow.ledger.review_attempt(op, "success", reason, receipt=proof)
        except ChatReceiptConflict as exc:
            flow.log("chat_receipt_unverified", operation_id=op, code=exc.code)

    # The page adapter publishes before restoring the list. An interruption there
    # must not erase evidence already obtained from the original conversation.
    attempt["publish_proof"] = record_proof
    result = _inspect(flow, attempt)
    if result.get("status") != "confirmed":
        flow.log("chat_receipt_unverified", operation_id=op, code=result.get("code") or "no_unique_message")
    elif not published:
        record_proof(result)
    return reviewed
