"""Local job records, page cache and shared statistics for boss-submit."""

from __future__ import annotations

import json
import os
import sqlite3
import tempfile
import uuid
from collections import Counter
from contextlib import closing
from datetime import datetime
from pathlib import Path
from legacy_history import legacy_stream, read_history
from storage import CHINA, Checkpoint, now as local_now, read_json, write_json


# A later dedup rejection has no bearing on whether a prior contact went through.
STATUS_ORDER = ("unknown", "rejected", "skipped", "failed", "success")
CARD_FIELDS = ("title", "salary", "company", "industry", "city")

CONTACT_HISTORY_TEXT = ("重复投递", "已投递", "已经投递", "已沟通", "已经沟通", "继续沟通")
TERMINAL_FAILURE_TEXT = CONTACT_HISTORY_TEXT + (
    "已达上线",
    "达到上限", "沟通上限", "今日上限", "不感兴趣", "职位已关闭", "岗位已关闭",
    "职位已下线", "岗位已下线", "停止招聘", "职位不存在", "职位已失效",
)
TRANSIENT_FAILURE_TEXT = ("标签页", "tab", "webbridge", "落点", "选择器", "超时", "网络")


def preexisting_contact(row):
    """Positive pre-click page evidence. A button transition after a click is a pending send."""
    if row.get("status") != "skipped":
        return False
    receipt = row.get("receipt")
    if not isinstance(receipt, dict):
        receipt = {}
    if receipt.get("evidence_kind") == "preexisting_contact":
        return True
    # Previous versions recorded the initial check or the atomically guarded button text.
    return ((not receipt or receipt.get("status") == "skip")
            and (receipt.get("detail") or row.get("detail")) in {"该岗位已沟通过", "已沟通", "已沟通过", "继续沟通"})


def terminal_failure(row):
    """Classify a confirmed failure using its delivery response, ahead of the AI rationale."""
    if preexisting_contact(row):
        return True
    if row.get("legacy_source"):
        text = " ".join(str(row.get(field) or "") for field in ("detail", "deliver_detail", "reason", "deliver_status")).lower()
    else:
        text = str(row.get("detail") or row.get("deliver_detail") or row.get("reason") or "").lower()
    # Older reviews copied fields from the unknown record, including its
    # provisional stop code. Classify the reviewed outcome from the new evidence.
    if not row.get("manual_review") and row.get("outcome_code") in {"comm_limit", "daily_limit"}:
        return True
    if any(word in text for word in TRANSIENT_FAILURE_TEXT):
        return False
    return any(word in text for word in TERMINAL_FAILURE_TEXT)


def atomic_text(path, text):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(
        mode="w", encoding="utf-8", dir=path.parent, prefix="." + path.name + ".",
        delete=False,
    ) as stream:
        temporary = Path(stream.name)
        try:
            stream.write(text)
            stream.flush()
            os.fsync(stream.fileno())
        except BaseException:
            stream.close()
            temporary.unlink(missing_ok=True)
            raise
    try:
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)


def _job_id(job):
    return str(job.get("jobId") or job.get("job_id") or "").strip()


class ChatReceiptConflict(ValueError):
    """A visible message cannot be exclusively attributed to this operation."""

    def __init__(self, message, code="message_already_claimed"):
        super().__init__(message)
        self.code = code


def first_contact_witness(row):
    receipt = row.get("receipt") or {}
    if not isinstance(receipt, dict):
        return False
    if "first_contact_clicked" in receipt:
        return receipt["first_contact_clicked"] is True
    # Before this flag existed, only the guarded first-contact click and completed
    # receipt poll emitted this result. An interrupted intent is insufficient.
    return (receipt.get("status") == "unknown" and bool(row.get("identity_basis"))
            and receipt.get("detail") == "页面未提供可归属的送达证据，已保留记录防止重复联系")


FIRST_CONTACT_MAX_LEAD_MS = 2_000


def _chat_proof(receipt, operation_id, job_id, account):
    if not isinstance(receipt, dict):
        return False
    attribution = receipt.get("attribution")
    if attribution == "first_contact_card":
        card_id = receipt.get("card_message_id")
        lead = receipt.get("clock_lead_ms")
        if (not isinstance(card_id, str) or not card_id.strip() or card_id == receipt.get("message_id")
                or type(lead) is not int or not 0 < lead <= FIRST_CONTACT_MAX_LEAD_MS):
            return False
    elif attribution not in {"before_after", "send_window"}:
        return False
    return (receipt.get("status") == "confirmed"
            and receipt.get("evidence_kind") == "chat_outgoing"
            and operation_id and receipt.get("operation_id") == operation_id
            and job_id and receipt.get("jobId") == job_id
            and account and receipt.get("account_name") == account
            and receipt.get("message_status") in {"read","delivered"}
            and type(receipt.get("sent_at_ms")) is int and receipt["sent_at_ms"] > 0
            and isinstance(receipt.get("message_id"), str) and bool(receipt["message_id"].strip()))


def _check_chat_overlap(db, original, receipt):
    """Protect a skewed greeting against two plausible local sends, regardless of import order."""
    others = db.execute("SELECT payload FROM records WHERE job_id=? AND operation_id<>? "
                        "AND outcome IN ('unknown','success')",
                        (original["jobId"], original["operation_id"]))
    moment = receipt["sent_at_ms"]
    skewed = receipt["attribution"] == "first_contact_card"
    for (raw,) in others:
        other = json.loads(raw)
        if (other.get("reviewed_operation") or other.get("legacy_source") or other.get("decision") != "APPROVE"
                or other.get("account_name") not in {None, "", original["account_name"]}):
            continue
        other_click = first_contact_witness(other)
        if not skewed and not other_click:
            continue
        window = other.get("chat_window") or {}
        start = window.get("started_at") or other.get("attempted_at")
        end = window.get("finished_at") or other.get("timestamp")
        try:
            first = datetime.fromisoformat(start)
            last = datetime.fromisoformat(end)
        except (TypeError, ValueError):
            continue
        if not first.tzinfo or not last.tzinfo or last < first:
            continue
        start_ms = first.timestamp() * 1000
        # Legacy outcomes were stored to whole seconds. Include their final fraction
        # only to rule out unsafe attribution, never to establish a positive receipt.
        end_ms = last.timestamp() * 1000 + (999 if not window.get("finished_at") else 0)
        inside = start_ms <= moment <= end_ms
        early = other_click and 0 < start_ms - moment <= FIRST_CONTACT_MAX_LEAD_MS
        if (skewed and inside) or early:
            raise ChatReceiptConflict("该消息还可能来自同一岗位的另一笔发送，两笔保留原账。",
                                      code="ambiguous_operation")


def _review_target(row):
    op = row["operation_id"]
    reviewed = (row.get("manual_review") is True or row.get("receipt_review") is True
                and row["status"] == "success" and _chat_proof(row.get("receipt"), op.removesuffix("/review"), row["jobId"], row.get("account_name")))
    if reviewed and row["status"] in {"success", "failed"} and op.endswith("/review"):
        return op[:-len("/review")], row["jobId"], row["session_id"]
    return None


def _observed_receipt(row):
    """Older writers marked a changed contact button as success before seeing a message receipt."""
    receipt = row.get("receipt")
    if not isinstance(receipt, dict):
        receipt = {}
    if (row["status"] == "success" and not row.get("legacy_source") and
            receipt.get("manual") is not True and
            (receipt.get("evidence_kind") or row.get("evidence_kind")) == "contact_transition"):
        return dict(row, status="unknown")
    return row


def _paired_unknown(row, targets):
    return (row["status"] == "unknown"
            and (row["operation_id"], row["jobId"], row["session_id"]) in targets)


def _current_outcomes(rows):
    targets = {_review_target(row) for row in rows if row.get("manual_review") or row.get("receipt_review")}
    return [row for row in rows if not _paired_unknown(row, targets)]


def _group(records):
    """Group within the supplied time/session scope, retaining the strongest outcome."""
    best = {}
    for row in records:
        key = row["jobId"]
        current = best.get(key)
        if current is None:
            best[key] = dict(row)
            continue
        if STATUS_ORDER.index(row["status"]) > STATUS_ORDER.index(current["status"]):
            previous = current
            current = best[key] = dict(row)
        else:
            previous = row
        for field in (*CARD_FIELDS, "index", "page_order", "decision", "reason", "detail"):
            if current.get(field) in ("", None) and previous.get(field) not in ("", None):
                current[field] = previous[field]
    return list(best.values())


def _counts(rows):
    numbers = dict.fromkeys(STATUS_ORDER, 0)
    numbers.update(Counter(row["status"] for row in rows))
    numbers["total"] = len(rows)
    return numbers


def is_confirmed_delivery(row):
    """Accept a post-contact site acknowledgement or the user's explicit receipt review."""
    if row.get("status") != "success" or row.get("legacy_source"):
        return False
    receipt = row.get("receipt")
    if isinstance(receipt, dict):
        if receipt.get("manual") is True:
            return bool(str(row.get("detail") or "").strip())
        if row.get("receipt_review") is True:
            return bool(_chat_proof(receipt, row.get("reviewed_operation"), row.get("jobId"), row.get("account_name")))
        kind = receipt.get("evidence_kind")
    else:
        # Standalone batch receipts store the driver's kind at the top level.
        kind = row.get("evidence_kind")
    return kind == "delivery_notice"


def _explicit_action_without_delivery(row):
    """Display-only count: permit no inference of acceptance, delivery or eligibility."""
    receipt = row.get("receipt") or {}
    action = receipt.get("verified_submit_action") if isinstance(receipt, dict) else None
    if (row.get("status") != "unknown" or row.get("legacy_source")
            or not isinstance(action,dict) or action.get("kind") != "bound_explicit_send"
            or receipt.get("evidence_kind") in {"multiple_receipt_surfaces","conflicting_notices","post_click_unavailable"}):
        return False
    return all(row.get(k) and action.get(k) == row[k]
               for k in ("jobId","round_id","session_id","operation_id","account_name"))


def _reviewable_contact(row):
    if row["status"] == "unknown":
        return True
    if row["status"] == "success":
        return not is_confirmed_delivery(row)
    detail = " ".join(str(row.get(k) or "") for k in ("detail", "deliver_detail", "deliver_status"))
    return row["status"] in {"skipped", "failed"} and any(word in detail for word in CONTACT_HISTORY_TEXT)


def _confirmed_round_receipts(successes, round_id):
    confirmed = {}
    for row in successes:
        if row.get("round_id") == round_id and is_confirmed_delivery(_observed_receipt(row)):
            confirmed.setdefault(row["jobId"], row)
    return confirmed


def _confirmed_round_count(successes, round_id):
    return len(_confirmed_round_receipts(successes, round_id))


class Ledger:
    def __init__(self, data_dir, readonly=False):
        self.directory = Path(data_dir)
        self.readonly = readonly
        self.database = self.directory / "job_records.sqlite3"
        self.cache_path = self.directory / "surface_cache.json"
        if self.readonly:
            return
        self.directory.mkdir(parents=True, exist_ok=True)
        with closing(self._connect()) as db, db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS records (
                    operation_id TEXT PRIMARY KEY,
                    job_id TEXT NOT NULL,
                    session_id TEXT NOT NULL,
                    day TEXT NOT NULL,
                    outcome TEXT NOT NULL,
                    payload TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS job_outcomes ON records(job_id, outcome);
                CREATE INDEX IF NOT EXISTS day_outcomes ON records(day, outcome, job_id);
                CREATE INDEX IF NOT EXISTS session_jobs ON records(session_id, job_id);
                CREATE TABLE IF NOT EXISTS legacy_receipts (operation_id TEXT PRIMARY KEY);
                CREATE TABLE IF NOT EXISTS history_meta (name TEXT PRIMARY KEY, value TEXT NOT NULL);
            """)
        self._import_history(self.directory)

    def _import_history(self, source, *, required=False, allow_export=False):
        self._require_writer()
        rows, session, stream, serial = read_history(source, allow_export=allow_export)
        if required and not (stream or serial):
            raise ValueError("未找到可导入的原版 stream_progress.json 或 serial_progress.json。")
        inserted = 0
        if rows or serial:
            with closing(self._connect()) as db, db:
                db.execute("BEGIN IMMEDIATE")
                for row in rows:
                    op = row["operation_id"]
                    claim = db.execute("INSERT OR IGNORE INTO legacy_receipts VALUES(?)", (op,))
                    if not claim.rowcount:
                        continue
                    db.execute("INSERT INTO records VALUES(?,?,?,?,?,?)", (
                        op, row["jobId"], row["session_id"], row["date"], row["status"],
                        json.dumps(row, ensure_ascii=False, allow_nan=False),
                    ))
                    inserted += 1
                if serial:
                    db.execute("INSERT INTO history_meta VALUES('serial_session',?) "
                               "ON CONFLICT(name) DO UPDATE SET value=excluded.value WHERE value<>excluded.value",
                               (session,))
        return {"inserted": inserted, "already_imported": len(rows) - inserted,
                "stream": stream, "serial": serial, "session_id": session}

    def import_history(self, source_dir):
        return self._import_history(Path(source_dir), required=True)

    def _snapshot(self):
        rows, session, receipts = [], "", set()
        if self.database.exists():
            with closing(self._connect()) as db:
                db.execute("BEGIN")
                tables = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
                if "records" in tables:
                    rows = [_observed_receipt(json.loads(r[0])) for r in db.execute("SELECT payload FROM records ORDER BY rowid")]
                if "history_meta" in tables:
                    current = db.execute("SELECT value FROM history_meta WHERE name='serial_session'").fetchone()
                    session = current[0] if current else ""
                if self.readonly and "legacy_receipts" in tables:
                    receipts = {r[0] for r in db.execute("SELECT operation_id FROM legacy_receipts")}
        if self.readonly:
            foreign, new_session, _, has_serial = read_history(self.directory)
            rows.extend(r for r in foreign if r["operation_id"] not in receipts)
            if has_serial:
                session = new_session
        return rows, session

    def _connect(self):
        if self.readonly:
            return sqlite3.connect(self.database.resolve().as_uri() + "?mode=ro", uri=True, timeout=15)
        return sqlite3.connect(str(self.database), timeout=15)

    def _read(self, statement, parameters=()):
        if self.readonly and not self.database.exists():
            return []
        with closing(self._connect()) as db:
            if self.readonly:
                db.execute("BEGIN")
                if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='records'").fetchone():
                    return []
            return db.execute(statement, parameters).fetchall()

    def _require_writer(self):
        if self.readonly:
            raise ValueError("当前台账以只读方式打开。")

    def surface(self):
        rows = read_json(self.cache_path, [])
        if not isinstance(rows, list) or not all(isinstance(j, dict) and _job_id(j) for j in rows):
            raise ValueError("岗位表层缓存结构异常，请检查 " + str(self.cache_path))
        return rows

    def stream_path(self):
        path = self.directory / "stream_progress.json"
        alternate = self.directory / "boss_submit_stream_progress.json"
        if legacy_stream(read_json(path, {})) or (not path.exists() and alternate.exists()):
            return alternate
        return path

    def cache_surface(self, jobs, reset=False):
        self._require_writer()
        rows = [] if reset else self.surface()
        for raw in jobs:
            key = _job_id(raw)
            if not key:
                continue
            row = dict(raw, jobId=key)
            row.setdefault("page_order", len(rows))
            for field in CARD_FIELDS:
                row.setdefault(field, "")
            rows.append(row)
        write_json(self.cache_path, rows)
        return rows

    def surface_summary(self):
        rows = self.surface()
        brackets = ("未知", "<5K", "5–10K", "10–15K", "15–20K", "20K+")
        grouped = dict.fromkeys(brackets, 0)
        for row in rows:
            ceiling = row.get("salary_max_k")
            try:
                salary = float(ceiling or 0)
            except (TypeError, ValueError):
                salary = 0
            index = 0 if salary <= 0 else 1 + sum(salary >= edge for edge in (5, 10, 15, 20))
            grouped[brackets[index]] += 1
        return {"total": len(rows), "salary_ranges": grouped, "preview": rows[:10]}

    def get_operation(self, operation_id):
        found = self._read("SELECT payload FROM records WHERE operation_id=?", (operation_id,))
        return _observed_receipt(json.loads(found[0][0])) if found else None

    def checkpoint_button_receipts(self, round_id, operations):
        """Look up only the original success operations named by this legacy checkpoint."""
        found = {}
        ids = list(operations)
        for start in range(0, len(ids), 500):
            chunk = ids[start:start + 500]
            places = ",".join("?" for _ in chunk)
            query = f"""SELECT payload FROM records WHERE operation_id IN ({places}) AND outcome='success'
                        AND instr(payload, '"contact_transition"') > 0"""
            for (raw,) in self._read(query, chunk):
                row = _observed_receipt(json.loads(raw))
                op, key = row["operation_id"], row["jobId"]
                if row["status"] == "unknown" and row.get("round_id") == round_id and operations[op] == key:
                    found[op] = key
        confirmed = {r["jobId"] for r in self._job_rows(found.values(), ("success",))
                     if r.get("round_id") == round_id and is_confirmed_delivery(r)}
        return {op: key for op, key in found.items() if key not in confirmed}

    def _job_rows(self, job_ids, outcomes):
        """Read only the requested jobs, staying within SQLite's portable bind limit."""
        keys = sorted(set(map(str, job_ids)))
        flags = ",".join("?" for _ in outcomes)
        for start in range(0, len(keys), 500):
            chunk = keys[start:start + 500]
            places = ",".join("?" for _ in chunk)
            rows = self._read(f"SELECT payload FROM records WHERE job_id IN ({places}) "
                              f"AND outcome IN ({flags}) ORDER BY rowid", (*chunk, *outcomes))
            yield from (_observed_receipt(json.loads(raw[0])) for raw in rows)

    def seen_job_ids(self, job_ids, include_retryable_failed=False):
        """Return the IDs blocked by recorded contact, an unsettled attempt or a terminal failure."""
        keys = set(map(str, job_ids))
        if not keys:
            return set()
        outcomes = ("success", "failed", "skipped", "unknown")
        if self.readonly:
            # A read-only probe also honors legacy observations not yet imported by a writer.
            rows = [r for r in self._snapshot()[0] if r["jobId"] in keys and r["status"] in outcomes]
        else:
            rows = list(self._job_rows(keys, outcomes))
        return {row["jobId"] for row in _current_outcomes(rows) if row["status"] in {"success", "unknown"}
                or include_retryable_failed and row["status"] == "failed" or terminal_failure(row)}

    @staticmethod
    def _in_delivery_scope(row, state):
        if row.get("legacy_source"):
            return False
        rid = state.get("round_id")
        return row.get("round_id") == rid if rid else (
            not row.get("round_id") and row.get("session_id") == state.get("session_id"))

    def delivery_blocks(self, state, job_ids):
        """Local operation replay/receipt safety, not a historical eligibility lookup."""
        wanted = set(job_ids)
        rows = self._job_rows(wanted, ("success", "failed", "skipped", "unknown"))
        isolated = state.get("archived_receipt_hold") or {}
        blocked = {isolated["job_id"]} if isolated.get("job_id") in wanted else set()
        for row in _current_outcomes(list(rows)):
            if row.get("legacy_source"):
                continue
            if row["status"] == "unknown":
                # A real unresolved send is a transactional hold, even after a
                # restart/new batch. Never replay it based on a UI label alone.
                account = state.get("account_name")
                if not account or not row.get("account_name") or row["account_name"] == account:
                    blocked.add(row["jobId"])
            elif self._in_delivery_scope(row, state) and (
                    row["status"] == "success" or terminal_failure(row)):
                blocked.add(row["jobId"])
        return blocked

    def rejected_reviews(self, job_ids, session_id):
        """Yield archived rejection snapshots in commit order for the requested IDs."""
        return (row for row in self._job_rows(job_ids, ("rejected",)) if row.get("session_id") == session_id)

    def seen(self, job_id, include_retryable_failed=False):
        return bool(self.seen_job_ids((job_id,), include_retryable_failed))

    def precontact_skips(self, job_ids, state=None):
        """An existing conversation clears the shortlist only when no actual send remains unresolved."""
        skips = {r["jobId"] for r in self._job_rows(job_ids, ("skipped",)) if preexisting_contact(r) and (state is None or self._in_delivery_scope(r, state))}
        if not skips:
            return set()
        other = _current_outcomes(list(self._job_rows(skips, ("unknown", "success", "failed"))))
        return skips - {r["jobId"] for r in other if r["status"] == "unknown" or (
            is_confirmed_delivery(r) and (state is None or self._in_delivery_scope(r, state)))}

    def reset_failed(self, include_terminal=False):
        """Archive selected failed attempts before removing them from the active ledger."""
        self._require_writer()
        checkpoint = Checkpoint(self.directory).state
        if checkpoint.get("inflight"):
            raise ValueError("有一次已登记的沟通尚未核对，处理后才能归档失败记录。")
        with closing(self._connect()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            selected = []
            failed_snapshot = []
            kept = 0
            for (payload,) in db.execute("SELECT payload FROM records WHERE outcome='failed' ORDER BY rowid"):
                row = json.loads(payload)
                failed_snapshot.append(row)
                if not include_terminal and terminal_failure(row):
                    kept += 1
                    continue
                selected.append(row)
            operations = [row["operation_id"] for row in selected]
            archive = None
            if failed_snapshot:
                targets = {target for row in selected if (target := _review_target(row)) is not None}
                originals = []
                for op, jid, sid in sorted(targets):
                    raw = db.execute(
                        "SELECT payload FROM records WHERE operation_id=? AND job_id=? AND session_id=?",
                        (op, jid, sid),
                    ).fetchone()
                    if raw and _observed_receipt(json.loads(raw[0]))["status"] == "unknown":
                        originals.append(json.loads(raw[0]))
                now = local_now()
                name = f"failed_archive_{now:%Y%m%d_%H%M%S_%f}_{uuid.uuid4().hex[:8]}.json"
                archive = self.directory / name
                write_json(archive, {
                    "archived_at": now.isoformat(), "include_terminal": bool(include_terminal), "records": selected,
                    "reviewed_unknowns": originals,
                    "stream_failed": [r["legacy_record"] for r in failed_snapshot if r.get("legacy_source") == "failed"]
                                     + [r for r in _group(failed_snapshot) if not r.get("legacy_source")],
                    "serial_results": [r.get("legacy_record", r) for r in selected if r.get("legacy_source") in (None, "serial")],
                })
                db.executemany("DELETE FROM records WHERE operation_id=? AND outcome='failed'",
                               ((item,) for item in operations))
                db.executemany("DELETE FROM records WHERE operation_id=?",
                               ((item["operation_id"],) for item in originals))
                operations.extend(item["operation_id"] for item in originals)
        return {
            "archive": str(archive) if archive else None, "cleared": len(selected), "kept_terminal": kept,
            "job_ids": list(dict.fromkeys(row["jobId"] for row in selected)), "operation_ids": operations,
        }

    def record(self, session_id, job, status, decision="", reason="", detail="", evidence=None,
               *, attempted_at=None, **extra):
        """Persist one final observation. Replaying the same operation returns its original record."""
        self._require_writer()
        key = _job_id(job)
        if not key or not session_id or status not in STATUS_ORDER:
            raise ValueError("记录需要岗位 ID、会话 ID 与有效投递状态")
        op = str(extra.pop("operation_id", None) or uuid.uuid4().hex)
        now = local_now()
        # Reconciliation may finish on a later day. Count the contact against
        # the day it was initiated, while keeping its separate confirmation time.
        attempted = datetime.fromisoformat(str(attempted_at).replace("Z", "+00:00")) if attempted_at else now
        if attempted.tzinfo is None:
            attempted = attempted.replace(tzinfo=CHINA)
        attempted = attempted.astimezone(CHINA)
        row = dict(job)
        row.update(extra)
        for field in CARD_FIELDS:
            row.setdefault(field, "")
        row.update(
            jobId=key, status=status, decision=decision, reason=reason, detail=detail,
            evidence=evidence, session_id=session_id, operation_id=op,
            timestamp=now.isoformat(timespec="seconds"), attempted_at=attempted.isoformat(timespec="seconds"),
            date=attempted.date().isoformat(),
        )
        row = _observed_receipt(row)
        document = json.dumps(row, ensure_ascii=False, allow_nan=False)
        with closing(self._connect()) as db, db:
            db.execute(
                "INSERT INTO records VALUES(?,?,?,?,?,?) ON CONFLICT(operation_id) DO NOTHING",
                (op, key, session_id, row["date"], row["status"], document),
            )
            stored = json.loads(db.execute(
                "SELECT payload FROM records WHERE operation_id=?", (op,)
            ).fetchone()[0])
        if stored["jobId"] != key or stored["session_id"] != session_id:
            raise ValueError("这条操作编号已绑定到其他岗位或会话")
        return _observed_receipt(stored)

    def review_attempt(self, operation_id, outcome, reason, *, existing_job_id=None, receipt=None):
        """Preserve the unresolved observation and attach its verified resolution as a new event."""
        self._require_writer()
        if outcome not in {"success", "failed"} or not str(reason or "").strip():
            raise ValueError("人工核对需要 success 或 failed 及本人核对的依据。")
        review_op = operation_id + "/review"
        with closing(self._connect()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            item = db.execute("SELECT payload FROM records WHERE operation_id=?",
                              (operation_id,)).fetchone()
            if not item:
                raise ValueError("该操作没有待人工核对的结果。")
            original = _observed_receipt(json.loads(item[0]))
            if existing_job_id is not None and original["jobId"] != existing_job_id:
                raise ValueError("人工核账的岗位与原操作不一致。")
            if receipt is not None and (outcome != "success" or original["status"] != "unknown"
                    or not _chat_proof(receipt, operation_id, original["jobId"], original.get("account_name"))):
                raise ValueError("消息凭证未绑定该账号的原始待核操作。")
            if original["status"] != "unknown" and not (
                    existing_job_id and outcome == "success" and _reviewable_contact(original)):
                raise ValueError("该操作没有可核对的沟通回执。")
            previous = db.execute("SELECT payload FROM records WHERE operation_id=?", (review_op,)).fetchone()
            if previous:
                row = json.loads(previous[0])
                if row["status"] != outcome or _review_target(row) != (operation_id, original["jobId"], original["session_id"]):
                    raise ValueError("此操作已登记了另一份核对结果。")
                return row
            if receipt is not None:
                _check_chat_overlap(db, original, receipt)
                db.execute("CREATE TABLE IF NOT EXISTS chat_message_claims (account TEXT NOT NULL, "
                           "message_id TEXT NOT NULL, operation_id TEXT NOT NULL UNIQUE, PRIMARY KEY(account,message_id))")
                claim = db.execute("INSERT INTO chat_message_claims VALUES(?,?,?) ON CONFLICT DO NOTHING",
                                   (original["account_name"], receipt["message_id"], operation_id))
                if not claim.rowcount:
                    raise ChatReceiptConflict("此条消息已有归属，当前操作保留待核。")
            row = dict(original, operation_id=review_op, status=outcome, detail=str(reason).strip(),
                       pending_receipt=False, timestamp=local_now().isoformat(timespec="seconds"),
                       receipt=receipt if receipt is not None else {"manual": True}, reviewed_operation=operation_id)
            row["manual_review" if receipt is None else "receipt_review"] = True
            for prior_only in ("legacy_source", "legacy_record", "outcome_code", "evidence_kind"):
                row.pop(prior_only, None)
            if original["status"] != "unknown":
                # Confirming pre-existing communication cannot establish a *new* delivery
                # for the round that observed it on the page.
                row.pop("round_id", None)
            db.execute("INSERT INTO records VALUES(?,?,?,?,?,?)", (
                review_op, row["jobId"], row["session_id"], row["date"], outcome,
                json.dumps(row, ensure_ascii=False, allow_nan=False),
            ))
            return row

    def cumulative_success(self):
        if self.readonly:
            return self.stats(include_audit=False)["cumulative"]["success"]
        return self._success_count()

    def _success_count(self, day=None):
        # Fetch a payload only for rows that could contain the old button-only receipt.
        query = """SELECT job_id, CASE WHEN instr(payload, '"contact_transition"') > 0 THEN payload END
                   FROM records WHERE outcome='success'"""
        rows = self._read(query + (" AND day=?" if day else ""), (day,) if day else ())
        return len({key for key, raw in rows if not raw or _observed_receipt(json.loads(raw))["status"] == "success"})

    def _round_success_rows(self, round_id):
        """Discard other rounds before copying full JD receipts out of SQLite.

        Round identity is stored in the JSON, not the session: a resumed round
        can span different browser/CLI sessions. Keep the Python receipt
        predicate unchanged and use the old query on SQLite variants without
        the JSON extension (no migration, index, or database writes).
        """
        base = "SELECT payload FROM records WHERE outcome='success'"
        try:
            # Include malformed rows in the old validation path so a damaged
            # ledger is never silently treated as fewer confirmed deliveries.
            return self._read(base + """ AND CASE WHEN json_valid(payload)
                THEN json_extract(payload,'$.round_id')=? ELSE 1 END ORDER BY rowid""", (round_id,))
        except sqlite3.OperationalError as exc:
            if "no such function:" not in str(exc).lower() or not any(
                    name in str(exc).lower() for name in ("json_valid","json_extract")):
                raise
            return self._read(base + " ORDER BY rowid")

    def confirmed_round_receipts(self, round_id):
        if not round_id:
            return {}
        saved = self._round_success_rows(round_id)
        return _confirmed_round_receipts((json.loads(row[0]) for row in saved), round_id)

    def confirmed_round_success(self, round_id):
        return len(self.confirmed_round_receipts(round_id))

    def confirmed_legacy_session(self, session_id):
        # Group the original session under a temporary key for counting only.
        saved = self._read("SELECT payload FROM records WHERE outcome='success' ORDER BY rowid")
        rows = (json.loads(raw) for (raw,) in saved)
        return _confirmed_round_count((dict(row, round_id=session_id)
                if row.get("session_id") == session_id and not row.get("round_id") else row
                for row in rows), session_id)

    def confirmed_job_ids(self, state=None):
        """Jobs with a positive site receipt or a documented manual confirmation, across runs."""
        if (state or {}).get("round_id"):
            return set(self.confirmed_round_receipts(state["round_id"]))
        saved = self._read("SELECT payload FROM records WHERE outcome='success'")
        receipts = (json.loads(body) for (body,) in saved)
        return {row["jobId"] for row in receipts if is_confirmed_delivery(row)
                and (state is None or self._in_delivery_scope(row, state))}

    def reviewable_contacts(self, job_id):
        raw = self._read("SELECT payload FROM records WHERE job_id=? ORDER BY rowid", (job_id,))
        outcomes = _current_outcomes([_observed_receipt(json.loads(body)) for (body,) in raw])
        return [row for row in outcomes if _reviewable_contact(row)]

    def consecutive_unknown(self, session_id, round_id=None):
        """The old measurement, independent of page health or retry eligibility."""
        return self.receipt_streak(session_id, round_id)[0]

    def receipt_streak(self, session_id, round_id=None, *, account=None, bridge_session=None):
        """Return unknown count and its newest prefix with positive normal-page evidence."""
        if not session_id or not self.database.is_file():
            return None, 0
        # A late review resolves its own attempt in place. Its insertion time
        # cannot resolve or interrupt a sequence of more recent unknown sends.
        # A resumed round can keep its round ID across more than one session.
        # For earlier cumulative-mode checkpoints the session itself is the boundary.
        session_filter, params = ("", ()) if round_id else (" AND attempt.session_id=?", (session_id,))
        sql = """
            SELECT attempt.payload, review.payload
            FROM records AS attempt NOT INDEXED
            LEFT JOIN records AS review ON review.operation_id=attempt.operation_id || '/review'
                AND review.job_id=attempt.job_id AND review.session_id=attempt.session_id
            WHERE attempt.outcome <> 'rejected'
        """ + session_filter + " ORDER BY attempt.rowid DESC"
        streak, healthy, distinct = None, 0, set()
        with closing(self._connect()) as db:
            if self.readonly and not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='records'").fetchone():
                return None, 0
            for raw, review in db.execute(sql, params):
                row = _observed_receipt(json.loads(raw))
                if (row.get("legacy_source") or row.get("round_id") != round_id
                        or row.get("decision") != "APPROVE" or _review_target(row)):
                    continue
                # A repeat already contacted earlier or a verified pre-click
                # skip is not a new send and must not clear the receipt streak.
                if (row["status"] in {"skipped","failed"} and
                        (row.get("contact_attempted") is False or preexisting_contact(row)
                         or row.get("outcome_code") in {"contact_state_unverified","selector_broken"})):
                    continue
                key = (row["operation_id"], row["jobId"], row["session_id"])
                if row["status"] != "unknown" or (review and _review_target(json.loads(review)) == key):
                    return streak or 0, healthy
                if (healthy == (streak or 0) and row["jobId"] not in distinct and round_id and account and bridge_session):
                    receipt = row.get("receipt")
                    proof = receipt.get("verified_timeout_scope") if isinstance(receipt,dict) else None
                    if (isinstance(proof,dict) and proof.get("kind") == "normal_owned_page"
                            and row.get("account_name") == account and row.get("session_id") == session_id
                            and proof.get("bridge_session") == bridge_session
                            and type(proof.get("source_tab_id")) is int and proof["source_tab_id"] > 0
                            and proof.get("source_url") and proof.get("work_id") and not row.get("halt_after")
                            and all(row.get(k) and proof.get(k) == row[k]
                                    for k in ("jobId","operation_id","round_id","session_id","account_name"))):
                        healthy += 1
                distinct.add(row["jobId"])
                streak = (streak or 0) + 1
        return streak, healthy

    def unresolved_attempts(self, *, job_id=None, session_id=None, round_id=None, on_date=None):
        """Select the original unresolved operations and match reviews by operation, job and session."""
        where = ["""(attempt.outcome='unknown' OR
                    (attempt.outcome='success' AND instr(attempt.payload, '"contact_transition"') > 0))"""]
        params = []
        for column, value in (("job_id", job_id), ("session_id", session_id), ("day", on_date)):
            if value is not None:
                where.append("attempt." + column + "=?")
                params.append(value)
        query = """
            SELECT attempt.payload, review.payload FROM records AS attempt
            LEFT JOIN records AS review ON review.operation_id=attempt.operation_id || '/review'
                AND review.job_id=attempt.job_id AND review.session_id=attempt.session_id
            WHERE """ + " AND ".join(where) + " ORDER BY attempt.rowid"
        pending = []
        for raw, review in self._read(query, params):
            row = _observed_receipt(json.loads(raw))
            if row["status"] != "unknown":
                continue
            if round_id is not None and (row.get("round_id") != round_id or row.get("legacy_source")):
                continue
            if review and _review_target(json.loads(review)) == (row["operation_id"], row["jobId"], row["session_id"]):
                continue
            pending.append(row)
        return pending

    def unresolved_round_attempts(self, round_id):
        return self.unresolved_attempts(round_id=round_id) if round_id else []

    def pending_round_contacts(self, round_id):
        """Keep one slot per contacted job until its uncertain receipt has been resolved."""
        pending = {}
        for row in self.unresolved_round_attempts(round_id):
            pending.setdefault(row["jobId"], {"jobId": row["jobId"], "operation_id": row["operation_id"]})
        # An anomalous second pending event for a job already confirmed in this
        # round must not consume a second place. It remains in unresolved_attempts.
        for row in self._job_rows(pending, ("success",)):
            if row.get("round_id") == round_id and is_confirmed_delivery(row):
                pending.pop(row["jobId"], None)
        return list(pending.values())

    def today_success(self):
        if self.readonly:
            return self.stats(include_audit=False)["today"]["success"]
        return self._success_count(local_now().date().isoformat())

    def stats(self, session_id="", *, include_audit=None, surface_patch=True, round_id=None):
        now = local_now()
        day = now.date().isoformat()
        history, legacy_session = self._snapshot()
        session_id = session_id or legacy_session
        rows = _current_outcomes(history)
        selected = [row for row in rows if row["session_id"] == session_id]
        daily = [row for row in rows if row["date"] == day]
        merged = _group(rows)
        membership = {r["jobId"] for r in selected}
        cache = {_job_id(job): job for job in self.surface()} if surface_patch else {}
        strongest = {}
        conflicts = 0
        stream_ids = set()
        serial_ids = set()
        for row in rows:
            key = row["jobId"]
            if row.get("legacy_source") in {"delivered", "failed"}:
                stream_ids.add(key)
            elif row.get("legacy_source") == "serial":
                serial_ids.add(key)
            earlier = strongest.get(key)
            if earlier and earlier != row["status"] and row.get("legacy_source") not in {"delivered", "failed"}:
                conflicts += 1
            if not earlier or STATUS_ORDER.index(row["status"]) > STATUS_ORDER.index(earlier):
                strongest[key] = row["status"]
        for row in merged:
            key = row["jobId"]
            row["source"] = ("serial+stream" if key in serial_ids and key in stream_ids else
                             "stream" if key in stream_ids else "serial" if key in serial_ids else "ledger")
            fallback = cache.get(key) or (row.get("legacy_surface") if surface_patch else {}) or {}
            for field in CARD_FIELDS:
                if not row.get(field):
                    row[field] = fallback.get(field, "")
        by_status = {status: [] for status in STATUS_ORDER}
        for row in merged:
            by_status[row["status"]].append(row)
        def success_order(row):
            try:
                order = int(row.get("index") or 0)
            except (KeyError, ValueError, TypeError):
                order = 0
            return order, row.get("attempted_at") or row["timestamp"]
        by_status["success"].sort(key=success_order)
        industries = Counter(row.get("industry") or "未知" for row in by_status["success"])
        decisions = _group(selected)
        rejected = [row for row in decisions if row["status"] == "rejected"]
        rule_count = sum(
            bool(row.get("rule_reject") or row.get("decision_source") == "rule"
                 or str(row.get("reason") or "").startswith(("规则", "重复", "索引漂移")))
            for row in rejected
        )
        terminal_ids = {r["jobId"] for r in rows if r["status"] == "failed" and terminal_failure(r)}
        for failure in by_status["failed"]:
            failure["failure_class"] = "terminal" if failure["jobId"] in terminal_ids else "retryable"
        native_receipts = {r["jobId"] for r in rows if not r.get("legacy_source") and r["status"] in {"success", "failed"}}
        legacy_stream_count = sum(r.get("legacy_source") in {"delivered", "failed"} for r in history)
        result = {
            "date": day, "generated_at": now.isoformat(timespec="seconds"),
            "session_id": session_id, "session_available": bool(selected),
            "cumulative": _counts(merged), "session": _counts(decisions), "today": _counts(_group(daily)),
            "delivered": by_status["success"], "failed": by_status["failed"],
            "skipped": by_status["skipped"], "rejected": by_status["rejected"], "unknown": by_status["unknown"],
            "unresolved_attempts": [row for row in rows if row["status"] == "unknown"],
            "industries": dict(industries.most_common()),
            "sources": {"records_raw": len(history), "session_raw": sum(r["session_id"] == session_id for r in history),
                        "dedup_total": len(merged),
                        "stream_raw": legacy_stream_count + len(native_receipts - stream_ids),
                        "serial_raw": len(selected),
                        "stream_only": len((native_receipts | stream_ids) - membership)},
            "session_decisions": {
                "approved": sum(row.get("decision") == "APPROVE" for row in decisions),
                "rule_rejected": rule_count, "semantic_rejected": len(rejected) - rule_count,
            },
            "latest_session_records": selected[-5:],
            "conflicts": conflicts,
        }
        if round_id:
            result["round_confirmed"] = _confirmed_round_count((r for r in history if r["status"] == "success"), round_id)
            result["round_submit_actions_without_receipt"] = len({
                row["operation_id"] for row in rows if row.get("round_id") == round_id
                and _explicit_action_without_delivery(row)})
        if include_audit is None:
            include_audit = self.readonly
        if include_audit:
            from insights import audit_summary
            try:
                result["audit"] = audit_summary(self.directory)
            except (OSError, UnicodeError, ValueError) as exc:
                result["audit"] = {"error": str(exc)}
        return result

    def write_unified(self, session_id="", *, stream=True, state=None):
        self._require_writer()
        if state is None:
            state = Checkpoint(self.directory).state
        round_id = state.get("round_id")
        result = self.stats(session_id, include_audit=True, round_id=round_id)
        if round_id and state.get("round_target") is not None:
            result["round_confirmed"] += state.get("legacy_round_confirmed", 0)
            result["round_progress"] = dict(round_id=round_id, target=state["round_target"],
                                            confirmed=result["round_confirmed"],
                                            remaining=max(0, state["round_target"] - result["round_confirmed"]),
                                            pending=self.pending_round_contacts(round_id))
        write_json(self.directory / "delivery_unified.json", result)
        if not stream:
            return result
        stream = {"producer": "boss-submit", "generated_at": result["generated_at"]}
        if "round_progress" in result:
            stream["round_progress"] = result["round_progress"]
        for bucket, code in (("delivered", "success"), ("failed", "fail"), ("skipped", "skipped"),
                             ("rejected", "rejected"), ("unknown", "unknown")):
            entries = []
            for row in (result["unresolved_attempts"] if bucket == "unknown" else result[bucket]):
                item = {field: row.get(field, "") for field in ("jobId", *CARD_FIELDS)}
                item.update(result=code, date=row["date"], operation_id=row["operation_id"])
                receipt = row.get("receipt") or {}
                kind = (receipt.get("evidence_kind") if isinstance(receipt, dict) else None) or row.get("evidence_kind")
                if kind:
                    item["evidence_kind"] = kind
                for field in ("index", "attempted_at", "detail"):
                    if row.get(field) is not None:
                        item[field] = row[field]
                if code != "success":
                    item["reason"] = row.get("detail") or row.get("reason") or ""
                if code == "fail":
                    item["failure_class"] = row["failure_class"]
                entries.append(item)
            stream[bucket] = entries
        write_json(self.stream_path(), stream)
        return result
