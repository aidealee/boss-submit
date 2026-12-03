"""Screen a JSON job or array of jobs without opening a browser."""

import argparse
import json
from pathlib import Path
import sys

sys.dont_write_bytecode = True
ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from policy import (get_rule_stats, load_profile, parse_salary_max_k, parse_salary_min_k,
                    reset_rule_stats, rule_screen as screen)
from storage import work_dir


def rule_screen(job, profile=None):
    if profile is None:
        profile_path = work_dir() / "user_profile.json"
        profile = load_profile(profile_path if profile_path.is_file() else ROOT / "user_profile.example.json",
                               require_browser=False)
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
    parser.add_argument("--json", action="store_true", help="以结构化 JSON 数组返回")
    args = parser.parse_args()
    profile_path = args.profile or work_dir(args.work_dir) / "user_profile.json"
    if args.profile and not profile_path.is_file():
        parser.error("找不到指定画像")
    profile = load_profile(profile_path if profile_path.exists() else ROOT / "user_profile.example.json",
                           require_browser=False)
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
