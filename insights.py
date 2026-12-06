"""Historical decision and rule audit metrics, shared by CLI and static reports."""

import json
from collections import Counter
from pathlib import Path

from policy import rules
from round_plan import recommendation_keys


def recommendation_coverage(state):
    """Compare ID sets on the planned recommendation tabs in page-number order."""
    scope = state.get("cross_page") or {}
    keys = recommendation_keys(scope)
    if not scope.get("recommendation_only") and len(keys) < 2:
        return None
    lanes = state.get("parallel", {}).get("lanes", {})
    by_page = [set(lanes.get(key, {}).get("seen_ids", ())) for key in keys]
    if scope.get("recommendation_only") and len(keys) == 1 and not lanes:
        # A single recommendation source can also run without a native worker pool.
        by_page[0].update(state.get("seen_ids", ()))
        parked = scope.get("parked_sources", {}).get("", {}).get("progress", {})
        by_page[0].update(parked.get("seen_ids", ()))
    occurrences = Counter(job_id for ids in by_page for job_id in ids)
    earlier, pages = set(), []
    for page, (key, ids) in enumerate(zip(keys, by_page), 1):
        pages.append({"page": page, "source_key": key, "distinct": len(ids),
                      "exclusive": sum(occurrences[job_id] == 1 for job_id in ids),
                      "new_vs_previous": len(ids - earlier)})
        earlier.update(ids)
    return {"pages": pages, "sum_page_ids": sum(map(len, by_page)), "unique_ids": len(occurrences),
            "overlapping_ids": sum(n > 1 for n in occurrences.values()),
            "extra_vs_first": len(occurrences) - len(by_page[0]) if by_page else 0}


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
