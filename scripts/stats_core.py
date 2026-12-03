"""Compute the public cumulative and session statistics using the local ledger."""

import argparse
import json
import sys
from pathlib import Path

sys.dont_write_bytecode = True
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from ledger import Ledger
from storage import Checkpoint, exclusive, work_dir as resolve_dir, write_json


def compute(work_dir=None, surface_patch=True):
    root = resolve_dir(work_dir)
    session = Checkpoint(root).state.get("session_id", "")
    return Ledger(root, readonly=True).stats(session, include_audit=False, surface_patch=surface_patch)


def summary_line(stats):
    total, current = stats["cumulative"], stats["session"]
    text = f"累计投递成功 {total['success']} 份，失败 {total['failed']} 份"
    if stats["session_available"]:
        text += f"。本次会话成功 {current['success']} 份，排除 {current['rejected']} 个岗位。"
    return text


def save_unified(stats, work_dir=None):
    root = resolve_dir(work_dir)
    with exclusive(root, "stats-export"):
        path = root / "delivery_unified.json"
        write_json(path, stats)
    return str(path)


def report_payload(work_dir=None):
    stats = compute(work_dir)
    return stats["delivered"], stats["failed"], stats


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="查看按岗位去重的投递统计")
    parser.add_argument("work_dir", nargs="?", help="运行目录")
    args = parser.parse_args()
    data = compute(args.work_dir)
    print(summary_line(data))
    print(json.dumps({k: data[k] for k in ("cumulative", "session", "session_available", "sources", "conflicts")},
                     ensure_ascii=False, indent=2))
