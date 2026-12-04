"""Screen a JSON job or array of jobs without opening a browser."""

import argparse
import json
from pathlib import Path
import sys

sys.dont_write_bytecode = True
ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from policy import (get_rule_stats, parse_salary_max_k, parse_salary_min_k,
                    reset_rule_stats, rule_screen as screen)
from storage import load_run_profile, profile_source, work_dir


def rule_screen(job, profile=None):
    if profile is None:
        profile = load_run_profile(profile_source(work_dir(), independent=True), require_browser=False)
    return screen(job, profile)


def is_hard_reject(job, profile=None):
    return rule_screen(job, profile)["verdict"] == "REJECT"


def report_rule_stats(verbose=True):
    result = get_rule_stats()
    if verbose:
        print(json.dumps(result, ensure_ascii=False, indent=2))
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    source = parser.add_mutually_exclusive_group()
    source.add_argument("jobs", nargs="?", help="一个 JSON 岗位或数组，缺省时从标准输入读取")
    source.add_argument("--input", type=Path, help="UTF-8 岗位 JSON 文件")
    parser.add_argument("--work-dir")
    parser.add_argument("--profile", type=Path)
    parser.add_argument("--location-mode", choices=("any", "target_city"))
    parser.add_argument("--json", action="store_true", help="以结构化 JSON 数组返回")
    args = parser.parse_args()
    binding = profile_source(work_dir(args.work_dir), args.profile, independent=True, location_mode=args.location_mode)
    try:
        profile = load_run_profile(binding, require_browser=False)
    finally:
        print(json.dumps({"profile_binding": binding}, ensure_ascii=False), file=sys.stderr)
    if args.input:
        payload = args.input.read_text(encoding="utf-8-sig")
    else:
        payload = args.jobs if args.jobs is not None else sys.stdin.buffer.read().decode("utf-8-sig")
    jobs = json.loads(payload)
    jobs = jobs if isinstance(jobs, list) else [jobs]
    if not all(isinstance(job, dict) for job in jobs):
        raise ValueError("每个岗位须为 JSON 对象。")
    results = [rule_screen(job, profile) for job in jobs]
    if args.json:
        print(json.dumps(results, ensure_ascii=False, indent=2))
    else:
        for job, result in zip(jobs, results):
            print(f"[{result['verdict']:<6}] {str(job.get('title') or '')[:24]:<24} | {result['reason']}")


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8")
    try:
        main()
    except (OSError, ValueError) as error:
        print(str(error), file=sys.stderr)
        raise SystemExit(1)
