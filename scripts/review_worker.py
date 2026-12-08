"""Read and submit a semantic review for one host-native child agent's leased page."""
import argparse
import json
import re
import sys
from pathlib import Path

sys.dont_write_bytecode = True
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from storage import read_json
from subagent_worker import mailbox, run_worker


def main(argv=None):
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("--ticket", type=Path, required=True)
    parser.add_argument("--lease", required=True)
    parser.add_argument("--agent-id", help="本宿主提供给当前分身的真实执行 ID。")
    parser.add_argument("--step", choices=("identity", "read", "submit", "next"), required=True)
    parser.add_argument("--wait-seconds", type=int, metavar="S", help="identity 或 next 的本地轮询上限（0–60 秒）。")
    parser.add_argument("--decision-file", help="本工单的 decision.input.json；也可用 - 从标准输入读取 JSON。")
    # Earlier versions issued 32-character URL-safe leases, including leading dashes.
    argv = list(sys.argv[1:] if argv is None else argv)
    for i, value in enumerate(argv[:-1]):
        if value == "--lease" and re.fullmatch(r"-[A-Za-z0-9_-]{31}", argv[i + 1]):
            argv[i:i + 2] = ["--lease=" + argv[i + 1]]
            break
    args = parser.parse_args(argv)
    try:
        decision = None
        if args.step == "submit":
            default = args.ticket.resolve().parent / "decision.input.json"
            if args.decision_file == "-":
                decision = json.loads(sys.stdin.buffer.read().decode("utf-8-sig"))
            else:
                source = Path(args.decision_file).expanduser().resolve() if args.decision_file else default
                if source != default:
                    raise ValueError("请把本分身的判断写入 read 返回的本工单 decision_file，或通过标准输入提交。")
                decision = read_json(source)
        elif args.decision_file:
            raise ValueError("--decision-file 只用于 submit。")
        if args.step in {"identity", "next"}:
            result = mailbox(args.ticket, args.lease, args.step, agent_id=args.agent_id, wait_seconds=args.wait_seconds or 0)
        else:
            if args.wait_seconds is not None:
                raise ValueError("--wait-seconds 仅用于 identity 和 next。")
            result = run_worker(args.ticket, args.lease, args.step, agent_id=args.agent_id, decision=decision)
        payload = {"ok": result["status"] != "incident", "data": result}
    except (OSError, RuntimeError, ValueError) as exc:
        payload = {"ok": False, "error": {"code": getattr(exc, "code", "worker_error"), "message": str(exc)}}
    print(json.dumps(payload, ensure_ascii=False, allow_nan=False))
    return 0 if payload["ok"] else 2


if __name__ == "__main__":
    raise SystemExit(main())
