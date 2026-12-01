"""Historical decision and rule audit metrics, shared by CLI and static reports."""

import json
from collections import Counter
from pathlib import Path

from policy import rules


def _read_rows(path, kind, invalid, failed):
    try:
        with path.open("rb") as stream:
            for line in stream:
                if not line.strip():
                    continue
                try:
                    record = json.loads(line.decode("utf-8-sig"))
                except (ValueError, UnicodeError):
                    invalid[kind] += 1
                    continue
                if isinstance(record, dict):
                    yield record
                else:
                    invalid[kind] += 1
    except FileNotFoundError:
        return
    except OSError as exc:
        failed[path.name] = str(exc)


def _valid_counts(histogram):
    return isinstance(histogram, dict) and all(
        isinstance(key, str) and bool(key) and type(n) is int and n >= 0
        for key, n in histogram.items()
    )


def audit_summary(data_dir):
    directory = Path(data_dir)
    invalid = {"rules": 0, "decision": 0}
    unavailable = {}
    total = approved = unsupported = batches = 0
    for row in _read_rows(directory / "decision_audit.jsonl", "decision", invalid, unavailable):
        decision = str(row.get("decision", "")).upper()
        if decision not in {"APPROVE", "REJECT", "NEED_JD"}:
            invalid["decision"] += 1
            continue
        total += 1
        if decision == "APPROVE":
            approved += 1
            if row.get("evidence_ok") is not True:
                unsupported += 1

    hits, verdicts = Counter(), Counter()
    for row in _read_rows(directory / "rule_audit.jsonl", "rules", invalid, unavailable):
        counts, distribution = row.get("counts"), row.get("verdicts")
        if not (_valid_counts(counts) and _valid_counts(distribution)):
            invalid["rules"] += 1
            continue
        hits.update(counts)
        verdicts.update(distribution)
        batches += 1
    config = rules()
    registry = config["rule_names"]
    return {
        "decision": {"total": total, "approve": approved, "approve_no_evidence": unsupported,
                     "approve_no_evidence_ratio": round(unsupported / approved, 4) if approved else 0.0},
        "rules": {"batches": batches, "calls": sum(hits.values()), "source": "rules.json@" + config["version"],
                  "hits": dict(hits), "verdicts": dict(verdicts), "registry": registry,
                  "zero_trigger": [rule for rule in registry if not hits[rule]],
                  "critical_zero_trigger": [rule for rule in config["critical_rules"] if not hits[rule]]},
        "unreadable_lines": invalid,
        "unavailable_files": unavailable,
    }
