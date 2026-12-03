"""Windows CLI for WorkBuddy and the independent boss-submit skill."""
import argparse
import json
import os
import sys
from contextlib import nullcontext
from pathlib import Path

SKILL_DIR = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(SKILL_DIR))
sys.dont_write_bytecode = True

from browser import BrowserError
from storage import exclusive
from workflow import Workflow

STEPS = ("setup", "doctor", "probe-read", "rules", "rule-stats", "plan-status", "cache",
         "init", "confirm", "resume", "next-batch", "build-queue", "read", "write-decision",
         "decide", "evolve", "add-keyword", "navigate-search", "reconcile", "reset-failed", "finish", "status")


def parser():
    p = argparse.ArgumentParser(description="通过 Chrome Kimi WebBridge 按画像逐条读取和投递 BOSS 直聘岗位。",
                                allow_abbrev=False)
    p.add_argument("--step", required=True, choices=STEPS)
    p.add_argument("--work-dir", help="本地画像、工作状态及历史台账目录，默认 ~/.boss-submit。")
    p.add_argument("--profile", help="指定个人画像 JSON。")
    p.add_argument("--daemon-url", help="已连接 Chrome 的 Kimi 本地桥接地址。")
    p.add_argument("--index", type=int, help="当前队列的序号，从 1 开始。")
    p.add_argument("--decision", choices=("APPROVE","REJECT","NEED_JD"))
    p.add_argument("--decision-file", help="WorkBuddy 对当前岗位的完整 JSON 决策。")
    p.add_argument("--reason", default="", help="判定、人工核对或结束的具体理由。")
    p.add_argument("--sub-file", help="地点、职能、薪资、方向四项判定 JSON。")
    p.add_argument("--sub-json", help="四项判定 JSON 字符串。")
    p.add_argument("--evidence-file", help="分项证据文件。")
    p.add_argument("--evidence-json", help="分项证据 JSON 字符串。")
    p.add_argument("--keyword", "--kw", default="", help="职位搜索词。")
    p.add_argument("--city", help="校验本次投递的画像城市编码。")
    p.add_argument("--groups-file", help="同权方向与关键词的映射 JSON 文件。")
    p.add_argument("--direction", help="本次新增词所属的求职方向。")
    p.add_argument("--direction-makeup", action="store_true", help="确认画像时明确启用达标后的同权方向补投。")
    p.add_argument("--outcome", choices=("success","failed","unknown"), help="人工核对的中断投递结果。")
    p.add_argument("--job-id", help="人工核对已记账的未知回执时指定岗位 ID。")
    p.add_argument("--operation-id", help="同一岗位有多个待核对回执时，指定本次核对的操作号。")
    p.add_argument("--include-terminal", action="store_true", help="reset-failed 同时归档并清除终止类失败。")
    p.add_argument("--ack-risk", action="store_true", help="本人已处理页面提示，允许重新初始化。")
    return p


def main():
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8", errors="replace")
    args = parser().parse_args()
    directory = Path(args.work_dir or os.environ.get("BOSS_WORK_DIR") or Path.home()/".boss-submit").expanduser().resolve()
    try:
        if args.ack_risk and args.step != "init":
            raise ValueError("--ack-risk 仅用于 init。")
        if args.include_terminal and args.step != "reset-failed":
            raise ValueError("--include-terminal 仅用于 reset-failed。")
        guard = nullcontext() if args.step in {"status", "probe-read"} else exclusive(directory, step=args.step)
        with guard:
            result = Workflow(directory, args).run()
        code = result.get("code")
        blocked = code and code != "target_reached"
        payload = {"ok":not bool(blocked), "data":result}
        if blocked:
            payload["error"] = {"code":code, "message":result.get("detail",code)}
        exit_code = 3 if code == "risk_control" and args.step == "read" else (2 if blocked else 0)
    except (OSError, ValueError, BrowserError, RuntimeError) as exc:
        payload = {"ok":False, "error":{"code":getattr(exc,"code","step_error"), "message":str(exc)}}
        exit_code = 2
    print(json.dumps(payload, ensure_ascii=False, indent=2, allow_nan=False))
    return exit_code


if __name__ == "__main__":
    raise SystemExit(main())

