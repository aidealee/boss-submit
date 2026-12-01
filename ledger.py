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
from storage import CHINA, now as local_now, read_json, write_json


# A later dedup rejection has no bearing on whether a prior contact went through.
STATUS_ORDER = ("rejected", "skipped", "failed", "unknown", "success")
CARD_FIELDS = ("title", "salary", "company", "industry", "city")

TERMINAL_FAILURE_TEXT = (
    "重复投递", "已投递", "已经投递", "已沟通", "已经沟通", "继续沟通", "已达上线",
    "达到上限", "沟通上限", "今日上限", "不感兴趣", "职位已关闭", "岗位已关闭",
    "职位已下线", "岗位已下线", "停止招聘", "职位不存在", "职位已失效",
)
TRANSIENT_FAILURE_TEXT = ("标签页", "tab", "webbridge", "落点", "选择器", "超时", "网络")


def terminal_failure(row):
    """Classify a confirmed failure using its delivery response, ahead of the AI rationale."""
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


def _review_target(row):
    op = row["operation_id"]
    if (row.get("manual_review") is True and row["status"] in {"success", "failed"}
            and op.endswith("/review")):
        return op[:-len("/review")], row["jobId"], row["session_id"]
    return None


def _paired_unknown(row, targets):
    return (row["status"] == "unknown"
            and (row["operation_id"], row["jobId"], row["session_id"]) in targets)


def _current_outcomes(rows):
    targets = {_review_target(row) for row in rows if row.get("manual_review")}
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
        for field in CARD_FIELDS:
            if not current.get(field) and previous.get(field):
                current[field] = previous[field]
    return list(best.values())


def _counts(rows):
    numbers = dict.fromkeys(STATUS_ORDER, 0)
    numbers.update(Counter(row["status"] for row in rows))
    numbers["total"] = len(rows)
    return numbers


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
            """)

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

    def cache_surface(self, jobs, reset=False):
        self._require_writer()
        rows = [] if reset else self.surface()
        indexed = {_job_id(row): row for row in rows}
        for raw in jobs:
            key = _job_id(raw)
            if not key:
                continue
            row = indexed.get(key)
            if row is None:
                row = {"jobId": key, "page_order": len(rows)}
                rows.append(row)
                indexed[key] = row
            for field, value in raw.items():
                if field not in {"jobId", "job_id", "page_order"} and value not in ("", None):
                    row[field] = value
            for field in CARD_FIELDS:
                row.setdefault(field, "")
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
        return json.loads(found[0][0]) if found else None

    def seen(self, job_id, include_retryable_failed=False):
        records = self._read(
            "SELECT payload FROM records WHERE job_id=? AND outcome IN ('success','failed','skipped','unknown')",
            (str(job_id),),
        )
        for row in _current_outcomes([json.loads(raw[0]) for raw in records]):
            outcome = row["status"]
            if outcome in {"success", "unknown"} or (include_retryable_failed and outcome == "failed"):
                return True
            if terminal_failure(row):
                return True
        return False

    def reset_failed(self, include_terminal=False):
        """Archive selected failed attempts before removing them from the active ledger."""
        self._require_writer()
        checkpoint = read_json(self.directory / "serial_progress.json", {})
        if checkpoint.get("inflight"):
            raise ValueError("有一次已登记的沟通尚未核对，处理后才能归档失败记录。")
        with closing(self._connect()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            selected = []
            kept = 0
            for (payload,) in db.execute("SELECT payload FROM records WHERE outcome='failed' ORDER BY rowid"):
                row = json.loads(payload)
                if not include_terminal and terminal_failure(row):
                    kept += 1
                    continue
                selected.append(row)
            operations = [row["operation_id"] for row in selected]
            archive = None
            if selected:
                targets = {target for row in selected if (target := _review_target(row)) is not None}
                originals = []
                for op, jid, sid in sorted(targets):
                    raw = db.execute(
                        "SELECT payload FROM records WHERE operation_id=? AND job_id=? AND session_id=? AND outcome='unknown'",
                        (op, jid, sid),
                    ).fetchone()
                    if raw:
                        originals.append(json.loads(raw[0]))
                now = local_now()
                name = f"failed_archive_{now:%Y%m%d_%H%M%S_%f}_{uuid.uuid4().hex[:8]}.json"
                archive = self.directory / name
                write_json(archive, {
                    "archived_at": now.isoformat(), "include_terminal": bool(include_terminal), "records": selected,
                    "reviewed_unknowns": originals,
                })
                db.executemany("DELETE FROM records WHERE operation_id=? AND outcome='failed'",
                               ((item,) for item in operations))
                db.executemany("DELETE FROM records WHERE operation_id=? AND outcome='unknown'",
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
        document = json.dumps(row, ensure_ascii=False, allow_nan=False)
        with closing(self._connect()) as db, db:
            db.execute(
                "INSERT INTO records VALUES(?,?,?,?,?,?) ON CONFLICT(operation_id) DO NOTHING",
                (op, key, session_id, row["date"], status, document),
            )
            stored = json.loads(db.execute(
                "SELECT payload FROM records WHERE operation_id=?", (op,)
            ).fetchone()[0])
        if stored["jobId"] != key or stored["session_id"] != session_id:
            raise ValueError("这条操作编号已绑定到其他岗位或会话")
        return stored

    def today_success(self):
        day = local_now().date().isoformat()
        rows = self._read("SELECT COUNT(DISTINCT job_id) FROM records WHERE day=? AND outcome='success'", (day,))
        return rows[0][0] if rows else 0

    def stats(self, session_id="", *, include_audit=None):
        now = local_now()
        day = now.date().isoformat()
        history = [json.loads(raw[0]) for raw in self._read("SELECT payload FROM records ORDER BY rowid")]
        rows = _current_outcomes(history)
        selected = [row for row in rows if row["session_id"] == session_id]
        daily = [row for row in rows if row["date"] == day]
        merged = _group(rows)
        current = _group(selected)
        cache = {_job_id(job): job for job in self.surface()}
        statuses = {}
        for row in rows:
            statuses.setdefault(row["jobId"], set()).add(row["status"])
        for row in merged:
            fallback = cache.get(row["jobId"], {})
            for field in CARD_FIELDS:
                if not row.get(field):
                    row[field] = fallback.get(field, "")
        by_status = {status: [] for status in STATUS_ORDER}
        for row in merged:
            by_status[row["status"]].append(row)
        by_status["success"].sort(key=lambda row: row.get("attempted_at") or row["timestamp"])
        industries = Counter(row.get("industry") or "未知" for row in by_status["success"])
        rejected = [row for row in current if row["status"] == "rejected"]
        rule_count = sum(
            bool(row.get("rule_reject") or row.get("decision_source") == "rule"
                 or str(row.get("reason") or "").startswith(("规则", "重复", "索引漂移")))
            for row in rejected
        )
        terminal_ids = {r["jobId"] for r in rows if r["status"] == "failed" and terminal_failure(r)}
        for failure in by_status["failed"]:
            failure["failure_class"] = "terminal" if failure["jobId"] in terminal_ids else "retryable"
        result = {
            "date": day, "generated_at": now.isoformat(timespec="seconds"),
            "session_id": session_id, "session_available": bool(selected),
            "cumulative": _counts(merged), "session": _counts(current), "today": _counts(_group(daily)),
            "delivered": by_status["success"], "failed": by_status["failed"],
            "skipped": by_status["skipped"], "rejected": by_status["rejected"], "unknown": by_status["unknown"],
            "unresolved_attempts": [row for row in rows if row["status"] == "unknown"],
            "industries": dict(industries.most_common()),
            "sources": {"records_raw": len(history), "session_raw": sum(r["session_id"] == session_id for r in history),
                        "dedup_total": len(merged)},
            "session_decisions": {
                "approved": sum(row.get("decision") == "APPROVE" for row in current),
                "rule_rejected": rule_count, "semantic_rejected": len(rejected) - rule_count,
            },
            "latest_session_records": selected[-5:],
            "conflicts": sum(len(options) > 1 for options in statuses.values()),
        }
        if include_audit is None:
            include_audit = self.readonly
        if include_audit:
            from insights import audit_summary
            try:
                result["audit"] = audit_summary(self.directory)
            except (OSError, UnicodeError, ValueError) as exc:
                result["audit"] = {"error": str(exc)}
        return result

    def write_unified(self, session_id=""):
        self._require_writer()
        result = self.stats(session_id, include_audit=True)
        write_json(self.directory / "delivery_unified.json", result)
        stream = {"generated_at": result["generated_at"]}
        for bucket, code in (("delivered", "success"), ("failed", "fail"), ("skipped", "skipped"),
                             ("rejected", "rejected"), ("unknown", "unknown")):
            entries = []
            for row in result[bucket]:
                item = {field: row.get(field, "") for field in ("jobId", *CARD_FIELDS)}
                item.update(result=code, date=row["date"], operation_id=row["operation_id"])
                if code != "success":
                    item["reason"] = row.get("detail") or row.get("reason") or ""
                if code == "fail":
                    item["failure_class"] = row["failure_class"]
                entries.append(item)
            stream[bucket] = entries
        write_json(self.directory / "stream_progress.json", stream)
        return result
