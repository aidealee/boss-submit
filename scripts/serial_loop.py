"""Windows CLI for Dot and the independent boss-submit skill."""
import argparse
import atexit
import json
import sys
from contextlib import nullcontext
from pathlib import Path

SKILL_DIR = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(SKILL_DIR))
sys.dont_write_bytecode = True

from browser import BrowserError
from ledger import Ledger
from policy import startup_selfcheck
from reporting import refresh_report_on_exit
from storage import RunLocked, exclusive, work_dir
from workflow import Workflow

STEPS = ("setup", "doctor", "probe-read", "rules", "rule-stats", "plan-status", "cache",
         "init", "revise-round", "confirm", "resume", "parallel-discover", "subagent-dispatch", "subagent-join", "subagent-cancel", "subagent-register", "subagent-inbox",
         "next-batch", "build-queue", "read", "write-decision",
         "decide", "evolve", "add-keyword", "navigate-search", "reconcile", "reset-failed",
         "set-keywords", "seal-discovery", "revisit-source", "start-delivery", "import-history", "finish", "status")


def parser():
    p = argparse.ArgumentParser(description="通过 Chrome Kimi WebBridge 按画像逐条读取和投递 BOSS 直聘岗位。",
                                allow_abbrev=False)
    p.add_argument("--step", required=True, choices=STEPS)
    p.add_argument("--additional", type=int, metavar="N",
                   help="init 时为本轮指定新增确认送达的岗位数；画像中的累计目标保留原值。")
    p.add_argument("--work-dir", help="本地画像、工作状态及历史台账目录，默认 ~/.boss-submit。")
    p.add_argument("--profile", help="本轮使用的画像 JSON，可与历史台账目录分开指定。")
    p.add_argument("--round-plan", type=Path, help="init 时读取本轮页面筛选及可选跨页分档计划 JSON。")
    p.add_argument("--revision-file", type=Path, help="revise-round 的同轮增量要求 JSON。")
    p.add_argument("--wave-id", help="subagent-inbox 查询的当前工单批次。")
    p.add_argument("--agents-file", type=Path, help="登记 Dot 启动的分身或汇总本批回执的 JSON 文件。")
    p.add_argument("--keywords-file", type=Path, help="set-keywords 的有序 JSON 字符串数组，替换本轮尚未打开的搜索词。")
    p.add_argument("--location-mode", choices=("any", "target_city"), help="本轮岗位所在地范围：不限或画像指定城市。")
    p.add_argument("--source-dir", help="import-history 要读取的旧 stream/serial 台账目录。")
    p.add_argument("--daemon-url", help="已连接 Chrome 的 Kimi 本地桥接地址。")
    # Older launchers explicitly requested the workflow that is now unconditional.
    p.add_argument("--screening-mode", choices=("full_jd_first",), help=argparse.SUPPRESS)
    p.add_argument("--index", type=int, help="read、write-decision 或 decide 的当前岗位序号。")
    p.add_argument("--decision", choices=("APPROVE","REJECT"))
    p.add_argument("--priority", type=int, help="完整 JD 核查通过岗位的投递优先级，正整数，1 最先。")
    p.add_argument("--reread", action="store_true", help="在当前岗位重新读取完整 JD 以补充判断依据。")
    p.add_argument("--decision-file", help="Dot 对当前岗位的完整 JSON 决策。")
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
    p.add_argument("--job-id", help="reconcile 指定原岗位，或在分档受阻时用 resume 选择一个待重核的岗位。")
    p.add_argument("--operation-id", help="同一岗位有多个待核对回执时，指定本次核对的操作号。")
    p.add_argument("--include-terminal", action="store_true", help="reset-failed 同时归档并清除终止类失败。")
    p.add_argument("--ack-risk", action="store_true", help="本人已处理页面提示，允许重新初始化。")
    return p


def main():
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8", errors="replace")
    args = parser().parse_args()
    flow = None
    try:
        directory = work_dir(args.work_dir)
        if (args.step == "revise-round") != (args.revision_file is not None):
            raise ValueError("revise-round 需要 --revision-file，其他步骤不能使用该参数。")
        if args.round_plan is not None and args.step != "init":
            raise ValueError("--round-plan 仅用于 init；后续步骤沿用本轮计划。")
        if args.screening_mode and args.step != "init":
            raise ValueError("旧版完整 JD 启动参数只适用于 init。")
        if args.index is not None and (args.step not in {"read", "write-decision", "decide"} or args.index < 1):
            raise ValueError("--index 只能指定当前读岗或决策的正整数序号。")
        if args.job_id and args.step not in {"reconcile", "resume"}:
            raise ValueError("--job-id 用于核账或选择受阻的待重核岗位。")
        if (args.step == "subagent-inbox") != bool(args.wave_id):
            raise ValueError("subagent-inbox 需要 --wave-id，其他步骤不能指定该参数。")
        if (args.step in {"subagent-join", "subagent-register"}) != (args.agents_file is not None):
            raise ValueError("subagent-register 和 subagent-join 需要 --agents-file，其他步骤不能使用该参数。")
        if (args.step == "set-keywords") != (args.keywords_file is not None):
            raise ValueError("set-keywords 需要 --keywords-file，其他步骤不能使用该参数。")
        if args.priority is not None and (args.step != "write-decision" or args.priority < 1):
            raise ValueError("--priority 用于 write-decision，需要一个正整数。")
        if args.additional is not None and (args.step != "init" or args.additional <= 0):
            raise ValueError("--additional 只用于 init，需要一个正整数。")
        if args.ack_risk and args.step != "init":
            raise ValueError("--ack-risk 仅用于 init。")
        if args.reread and args.step != "read":
            raise ValueError("--reread 仅用于 read。")
        if args.include_terminal and args.step != "reset-failed":
            raise ValueError("--include-terminal 仅用于 reset-failed。")
        if args.step == "status" and directory.is_dir():
            atexit.register(refresh_report_on_exit, directory)
            try:
                with exclusive(directory, step="status"):
                    current = Workflow(directory, args)
                    Ledger(directory).write_unified(current.s.get("session_id", ""), stream=False)
            except RunLocked:
                pass  # Readers can still inspect the committed snapshot during an active step.
        operational = {"init", "revise-round", "confirm", "resume", "parallel-discover", "next-batch", "build-queue", "read", "decide",
                       "write-decision", "evolve", "add-keyword", "navigate-search", "reconcile",
                       "subagent-dispatch", "subagent-join", "subagent-cancel", "subagent-register",
                       "set-keywords", "seal-discovery", "revisit-source", "start-delivery", "reset-failed", "import-history", "finish"}
        if args.step in operational:
            check = startup_selfcheck()
            if check["critical"]:
                raise ValueError("启动自检失败：" + "；".join(map(str, check["critical"])))
            if check["warnings"]:
                print("启动自检：" + "；".join(map(str, check["warnings"])), file=sys.stderr)
            atexit.register(refresh_report_on_exit, directory)
        guard = nullcontext() if args.step in {"status", "probe-read"} else exclusive(directory, step=args.step)
        with guard:
            flow = Workflow(directory, args)
            result = flow.run()
        code = result.get("code")
        blocked = code and code != "target_reached"
        payload = {"ok":not bool(blocked), "data":result}
        if blocked:
            payload["error"] = {"code":code, "message":result.get("detail",code)}
        exit_code = 3 if code == "risk_control" and args.step == "read" else (2 if blocked else 0)
    except (OSError, ValueError, BrowserError, RuntimeError) as exc:
        payload = {"ok":False, "error":{"code":getattr(exc,"code","step_error"), "message":str(exc)}}
        exit_code = 2
    if flow is not None:
        payload["profile_binding"] = flow.binding
    print(json.dumps(payload, ensure_ascii=False, indent=2, allow_nan=False))
    return exit_code


if __name__ == "__main__":
    raise SystemExit(main())

