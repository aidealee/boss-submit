"""Read the two public JSON history formats without modifying their source files."""

import hashlib
import json
from collections import Counter
from datetime import datetime, timedelta, timezone
from pathlib import Path


def legacy_serial(value):
    return isinstance(value, dict) and isinstance(value.get("results"), list) and not (
        value.get("phase") or value.get("bridge_session") or value.get("schema_version")
    )


def legacy_stream(value):
    return isinstance(value, dict) and any(k in value for k in ("delivered", "failed")) and not (
        value.get("producer") == "boss-submit" or
        ("generated_at" in value and all(k in value for k in ("rejected", "skipped", "unknown")))
    )


def serial_outcome(row):
    status = str(row.get("deliver_status") or "").strip().lower()
    detail = str(row.get("deliver_detail") or "")
    reject = str(row.get("decision") or "").upper() == "REJECT"
    if status in {"success", "delivered", "ok"}:
        return "success"
    if status in {"fail", "failed", "error"}:
        return "failed"
    if status in {"skip", "skipped", "already", "dup", "duplicate"}:
        return "rejected" if reject or "规则排除" in detail else "skipped"
    if "投递成功" in detail or "已发送招呼" in detail:
        return "success"
    return "rejected" if reject else "unknown"


def _load(path):
    if path.exists():
        return json.loads(path.read_text(encoding="utf-8-sig"))
    return {}


def _digest(value):
    encoded = json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(",", ":"), allow_nan=False)
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()


def read_history(source, *, allow_export=False):
    buckets = ("delivered", "failed", "skipped", "rejected", "unknown")
    source = Path(source)
    if source.is_file():
        root, selected = source.parent, _load(source)
        if legacy_serial(selected):
            stream, serial = _load(root / "stream_progress.json"), selected
        elif legacy_stream(selected) or (allow_export and isinstance(selected, dict) and any(k in selected for k in buckets)):
            stream, serial = selected, _load(root / "serial_progress.json")
        else:
            raise ValueError("指定的文件不是受支持的历史进度 JSON。")
    else:
        root = source
        stream, serial = _load(root / "stream_progress.json"), _load(root / "serial_progress.json")
    use_stream, use_serial = legacy_stream(stream), legacy_serial(serial)
    if allow_export and isinstance(stream, dict) and any(k in stream for k in buckets):
        use_stream = True
    rows = []
    if not use_stream and not use_serial:
        return rows, "", False, False
    cache = _load(root / "surface_cache.json")
    cards = {str(j.get("jobId") or j.get("job_id")): j for j in cache if isinstance(j, dict)} if isinstance(cache, list) else {}
    # The serial file represents one session. Its ordered operations identify it even
    # when the directory is moved. A growing file reuses its first observation.
    serial_rows = serial["results"] if use_serial else []
    session = "legacy-serial-" + _digest(serial_rows[0])[:20] if serial_rows else ""
    occurrences = Counter()

    def collect(items, bucket):
        if not isinstance(items, list):
            raise ValueError(f"历史进度中 {bucket} 必须是数组")
        for item in items:
            if not isinstance(item, dict):
                raise ValueError(f"历史进度中 {bucket} 包含无效记录")
            status = serial_outcome(item) if bucket == "serial" else {
                "delivered": "success", "failed": "failed", "rejected": "rejected", "skipped": "skipped", "unknown": "unknown"
            }[bucket]
            digest = _digest((bucket, session if bucket == "serial" else "", item))
            occurrences[digest] += 1
            op = f"legacy-{digest}-{occurrences[digest]}"
            if allow_export and bucket != "serial" and item.get("operation_id"):
                op = str(item["operation_id"])
            key = str(item.get("jobId") or item.get("job_id") or "").strip() or op
            stamp = str(item.get("attempted_at") or item.get("timestamp") or item.get("date") or "")
            day = ""
            if stamp:
                try:
                    dt = datetime.fromisoformat(stamp.replace("Z", "+00:00"))
                    china = timezone(timedelta(hours=8))
                    day = (dt if dt.tzinfo else dt.replace(tzinfo=china)).astimezone(china).date().isoformat()
                except ValueError:
                    pass
            row = dict(item)
            for field in ("title", "salary", "company", "industry", "city"):
                row.setdefault(field, "")
            row.update(jobId=key, operation_id=op, session_id=session if bucket == "serial" else "legacy-stream",
                       status=status, date=day, timestamp=stamp, attempted_at=stamp, legacy_source=bucket,
                       detail=item.get("deliver_detail") or item.get("detail") or item.get("reason") or item.get("result") or "",
                       legacy_record=item, legacy_surface={k: cards[key][k] for k in
                           ("title", "salary", "company", "industry", "city") if key in cards and k in cards[key]})
            rows.append(row)

    if use_stream:
        for bucket in buckets:
            if bucket in stream:
                collect(stream[bucket], bucket)
    if use_serial:
        collect(serial_rows, "serial")
    return rows, session, use_stream, use_serial
