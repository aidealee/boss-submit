"""Windows CLI for Dot and the independent boss-submit skill."""
import argparse
import json
import sys
import time
from pathlib import Path

SKILL_DIR = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(SKILL_DIR))
sys.dont_write_bytecode = True

from browser import BrowserError
import execution_roles
from ledger import Ledger
from policy import startup_selfcheck
from reporting import write_report
from storage import Checkpoint, RunLocked, exclusive, file_stamp, work_dir
from workflow import Workflow

STEPS = ("setup", "doctor", "probe-read", "rules", "rule-stats", "plan-status", "cache", "acknowledge-quota", "retain-tab", "recheck-source-slots", "recheck-receipt-slot", "subagent-expand-receipt-slot",
         "init", "revise-round", "recheck-job", "confirm", "resume", "executor-next", "executor-revoke", "audit-request", "audit-read", "audit-submit", "audit-witness", "delivery-preflight", "parallel-discover", "subagent-dispatch", "subagent-join", "subagent-cancel", "subagent-register", "subagent-inbox", "subagent-pump",
         "next-batch", "build-queue", "read", "write-decision",
         "decide", "deliver-reviewed", "defer-delivery", "evolve", "add-keyword", "navigate-search", "reconcile", "reset-failed",
         "set-keywords", "seal-discovery", "revisit-source", "start-delivery", "drain-approved", "import-history", "finish", "end-round", "seal-previous-day", "status")


def parser():
    p = argparse.ArgumentParser(description="通过 Chrome Kimi WebBridge 按画像逐条读取和投递 BOSS 直聘岗位。",
                                allow_abbrev=False)
    p.add_argument("--step", required=True, choices=STEPS)
    p.add_argument("--new-round", action="store_true", help="用户明确结束旧任务并要求重新开始。旧回执仍归原轮。")
    p.add_argument("--old-round-id", help="指定应封存的现有批次，不能用作新批身份。")
    p.add_argument("--archive-saturated-risk", action="store_true", help="只归档经验证的未达标轮；不核旧单，不发送。")
    p.add_argument("--additional", type=int, metavar="N",
                   help="init 时为本轮指定新增确认送达的岗位数；画像中的累计目标保留原值。")
    p.add_argument("--tab-id", type=int, help="需保留的本轮来源，或已归档待核页的精确标签编号。")
    p.add_argument("--advisory-button", choices=("好","知道了"), help="本次明确允许确认的120软提醒按钮。")
    p.add_argument("--clear-retention", action="store_true", help="撤销本轮对该标签的额外保留要求。")
    p.add_argument("--work-dir", help="本地画像、工作状态及历史台账目录，默认 ~/.boss-submit。")
    p.add_argument("--profile", help="本轮使用的画像 JSON，可与历史台账目录分开指定。")
    p.add_argument("--round-plan", type=Path, help="init 时读取本轮页面筛选及可选跨页分档计划 JSON。")
    p.add_argument("--revision-file", type=Path, help="本轮增量修订或指定岗位复审的 JSON 文件。")
    p.add_argument("--wave-id", help="当前活动工单组。")
    p.add_argument("--wait-seconds", type=int, help="subagent-pump 最多服务的秒数（0 至 60），空闲时释放协调锁。")
    p.add_argument("--drain", action="store_true", help="收回在途审核，保留结果，返回协调入口再调整搜索或转投。")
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
    p.add_argument("--job-id", help="指定需复核发送、核账或恢复的原岗位 ID。")
    p.add_argument("--archived-reviews", action="store_true", help="status 列出本轮规则修订前可追溯的审核，可用 --job-id 限定。")
    p.add_argument("--operation-id", help="同一岗位有多个待核对回执时，指定本次核对的操作号。")
    p.add_argument("--include-terminal", action="store_true", help="reset-failed 同时归档并清除终止类失败。")
    p.add_argument("--ack-risk", action="store_true", help="本人已处理页面提示，允许重新初始化。")
    p.add_argument("--execution-grant-file", type=Path, help="新轮的宿主角色授权清单；只含真实 ID 和凭据摘要。")
    p.add_argument("--role-stdin", action="store_true", help="从私有标准输入读取角色身份及一次授权凭据，不记命令行。")
    p.add_argument("--audit-id", help="本岗位独审工单编号。")
    p.add_argument("--audit-file", type=Path, help="独审判定 JSON。")
    p.add_argument("--actor-id", help="流程分工角色标签；不是账户或宿主权限。")
    p.add_argument("--audit-origin", help="执行者在真实原生消息上看到的独审发送者。")
    p.add_argument("--audit-digest", help="独审者在原生消息上提供的本岗公开回执摘要。")
    return p


# Options that change a decision or scope must never be silently ignored by a different step.
OPTION_STEPS = {
    "tab_id": ("retain-tab", "recheck-receipt-slot", "acknowledge-quota"), "advisory_button": ("acknowledge-quota",), "clear_retention": ("retain-tab",),
    "new_round": ("init",), "old_round_id": ("seal-previous-day","end-round"), "revision_file": ("revise-round", "recheck-job"), "round_plan": ("init",), "screening_mode": ("init",),
    "additional": ("init",), "ack_risk": ("init",),
    "execution_grant_file": ("init",), "audit_id": ("audit-read", "audit-submit", "audit-witness"), "audit_file": ("audit-submit",),
    "audit_origin": ("audit-witness",), "audit_digest": ("audit-witness",), "index": ("read", "write-decision", "decide"),
    "priority": ("write-decision",), "decision": ("write-decision",), "decision_file": ("write-decision",),
    "evidence_json": ("write-decision",), "evidence_file": ("write-decision",),
    "sub_json": ("write-decision",), "sub_file": ("write-decision",),
    "reason": ("recheck-job", "write-decision", "reconcile", "defer-delivery", "evolve", "revisit-source", "start-delivery", "drain-approved", "subagent-cancel", "finish", "end-round", "seal-previous-day"),
    "job_id": ("recheck-job", "reconcile", "resume", "deliver-reviewed", "defer-delivery", "audit-request", "audit-read", "audit-submit", "audit-witness", "delivery-preflight"), "operation_id": ("reconcile",), "outcome": ("reconcile",),
    "wave_id": ("subagent-inbox", "subagent-pump"), "drain": ("subagent-pump",), "wait_seconds": ("subagent-pump",), "agents_file": ("subagent-register", "subagent-join", "subagent-expand-receipt-slot"),
    "keywords_file": ("set-keywords",), "groups_file": ("evolve", "confirm"),
    "keyword": ("probe-read", "navigate-search", "add-keyword", "revisit-source", "evolve"),
    "direction_makeup": ("confirm",), "direction": ("add-keyword",), "reread": ("read",),
    "include_terminal": ("reset-failed",), "source_dir": ("import-history",),
}
REQUIRED_INPUT = {"seal-previous-day":"old_round_id", "retain-tab": "tab_id", "acknowledge-quota":"tab_id", "recheck-receipt-slot":"tab_id", "subagent-expand-receipt-slot":"agents_file", "recheck-job": "job_id", "deliver-reviewed": "job_id", "defer-delivery": "job_id", "revise-round": "revision_file", "subagent-inbox": "wave_id", "subagent-pump": "wave_id", "subagent-register": "agents_file",
                  "subagent-join": "agents_file", "set-keywords": "keywords_file", "import-history": "source_dir"}


def validate_options(args):
    for name, steps in OPTION_STEPS.items():
        value = getattr(args, name)
        if value is not None and value is not False and value != "" and args.step not in steps:
            option = "--" + name.replace("_", "-")
            raise ValueError(f"{option} 仅用于 {', '.join(steps)}。当前步骤 {args.step} 尚未执行。")
    required = REQUIRED_INPUT.get(args.step)
    if required and not getattr(args, required):
        raise ValueError(f"{args.step} 需要 --{required.replace('_', '-')}。")
    if (args.archive_saturated_risk and (args.step != "end-round" or not args.old_round_id)
            or args.step == "end-round" and args.old_round_id and not args.archive_saturated_risk):
        raise ValueError("部分归档只允许 end-round --archive-saturated-risk --old-round-id 原轮。")
    if args.step == "seal-previous-day" and not args.reason.strip():
        raise ValueError("只在原宿主已收到明确收尾指令时封存，并填写依据。")
    if args.step == "acknowledge-quota" and not args.advisory_button:
        raise ValueError("acknowledge-quota 需明确本次允许点击的 --advisory-button。")
    for name in ("index", "priority", "additional"):
        value = getattr(args, name)
        if value is not None and value < 1:
            raise ValueError(f"--{name} 需要正整数。")
    if args.step in {"audit-request", "audit-read", "audit-submit", "audit-witness", "delivery-preflight"} and not args.job_id:
        raise ValueError("独审步骤须指定当前岗位 --job-id。")
    if args.step in {"audit-read", "audit-submit", "audit-witness"} and not args.audit_id:
        raise ValueError("独审须指定原工单 --audit-id。")
    if args.step == "audit-witness" and not (args.audit_origin and args.audit_digest):
        raise ValueError("audit-witness 须提供原生消息的 --audit-origin 和 --audit-digest。")
    if args.step == "audit-submit" and not args.audit_file:
        raise ValueError("audit-submit 须指定 --audit-file。")
    if args.wait_seconds is not None and not 0 <= args.wait_seconds <= 60:
        raise ValueError("--wait-seconds 须介于 0 和 60 之间。")
    if args.decision_file and (args.decision or args.reason):
        raise ValueError("请在决策文件中提供 decision 和 reason，或直接使用命令行决策。")
    for key in ("sub", "evidence"):
        if getattr(args, key + "_file") and getattr(args, key + "_json"):
            raise ValueError(f"--{key}-file 和 --{key}-json 只接受一种输入。")


def status_snapshot(directory, args):
    if directory.is_dir() and not execution_roles.enabled(Checkpoint(directory).state):
        try:
            with exclusive(directory, step="status"):
                flow = Workflow(directory, args)
                if execution_roles.enabled(flow.s):
                    return flow, flow.status()
                stats = Ledger(directory).write_unified(flow.s.get("session_id", ""), state=flow.s)
                write_report(directory, state=flow.s, stats=stats, plan_version=flow.plan["plan_version"])
            return flow, flow.status(stats=stats)
        except RunLocked:
            pass  # A reader can inspect the last committed snapshot during an active step.
    flow = Workflow(directory, args)
    return flow, flow.status()


def check_startup(directory):
    check = startup_selfcheck(cache_dir=directory)
    if check["critical"]:
        raise ValueError("启动自检失败：" + "；".join(check["critical"]))
    if check["warnings"]:
        print("启动自检：" + "；".join(check["warnings"]), file=sys.stderr)


def serve_pump(directory, args):
    # Keep the coordinator available to revisions and stops during idle waits.
    from subagent_worker import has_result
    deadline = time.monotonic() + (args.wait_seconds or 0)
    summaries = []
    first = True
    while True:
        with exclusive(directory, step=args.step):
            if first:
                check_startup(directory)
                first = False
            flow = Workflow(directory, args)
            result = flow.run()
            watched = (flow.cp.path, directory / "batch_delivery_stop.json")
            stamp = tuple(file_stamp(path) for path in watched)
        summaries.extend(result.get("results", []))
        result["results"] = summaries
        if result.get("waiting_for_reader_exit") and time.monotonic() < deadline:
            # A receipt already exists; polling has_result() would spin. Do
            # not hold the coordinator lock while a bounded reader finishes.
            time.sleep(max(0, min(0.2, deadline - time.monotonic())))
            continue
        if (result.get("next") != "subagent-pump" or not result.get("tickets") or result.get("control_point")
                or result.get("draining") == "platform_stop" or time.monotonic() >= deadline):
            return flow, result
        tickets = result["tickets"]
        while time.monotonic() < deadline:
            if tuple(file_stamp(path) for path in watched) != stamp or any(has_result(t) for t in tickets):
                break
            time.sleep(min(0.2, max(0, deadline - time.monotonic())))
        else:
            return flow, result


def main():
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8", errors="replace")
    args = parser().parse_args()
    flow = None
    try:
        validate_options(args)
        if args.role_stdin:
            if getattr(sys.stdin, "isatty", lambda: False)() or args.decision_file == "-":
                raise ValueError("请经私有管道提供角色凭据；不得将凭据写到参数或日志。")
            try:
                args.role_proof = json.loads(sys.stdin.buffer.read(4097).decode("utf-8-sig"))
            except (UnicodeError, ValueError):
                raise ValueError("无有效的私有角色凭据 JSON。") from None
        directory = work_dir(args.work_dir)
        if args.step == "subagent-pump":
            flow, result = serve_pump(directory, args)
        elif args.step == "status":
            flow, result = status_snapshot(directory, args)
        elif args.step == "executor-next":
            # Advisory only: no startup/cache write, lock acquisition or Kimi call.
            flow = Workflow(directory, args)
            result = flow.run()
        else:
            with exclusive(directory, step=args.step):
                if args.step not in {"setup", "doctor", "probe-read", "rules", "rule-stats", "cache",
                                     "plan-status", "subagent-inbox", "seal-previous-day"}:
                    check_startup(directory)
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

