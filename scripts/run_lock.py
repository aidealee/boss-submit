"""Inspect the workspace writer, or safely discard metadata left by an exited writer."""

import argparse
import json
import os
import sys
from pathlib import Path

sys.dont_write_bytecode = True
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from storage import RunLocked, clear_lock, lock_info


def main():
    parser = argparse.ArgumentParser(description="查询执行占用或清理已释放的占用记录。")
    actions = parser.add_mutually_exclusive_group()
    actions.add_argument("--info", action="store_true", help="显示 PID、步骤、开始时间和当前锁状态（默认）。")
    actions.add_argument("--clear", action="store_true", help="清理已释放锁的残留说明。")
    parser.add_argument("--force", action="store_true", help="若本版本正在运行，请求当前持有者在下一个安全节点停止并释放锁。")
    parser.add_argument("--work-dir", help="数据目录，默认取 BOSS_WORK_DIR 或 ~/.boss-submit。")
    args = parser.parse_args()
    if args.force and not args.clear:
        parser.error("--force 仅能与 --clear 一起使用。")
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    directory = Path(args.work_dir or os.environ.get("BOSS_WORK_DIR") or Path.home() / ".boss-submit").expanduser().resolve()
    try:
        data = clear_lock(directory, force=args.force) if args.clear else lock_info(directory)
        payload, code = {"ok": True, "data": data}, 0
    except RunLocked as exc:
        message = str(exc)
        if not args.force and exc.info.get("supports_stop"):
            message += " 如需有序停止此步骤，请用 --clear --force。"
        payload = {"ok": False, "error": {"code": exc.code, "message": message}, "data": exc.info}
        code = 3
    except OSError as exc:
        payload, code = {"ok": False, "error": {"code": "lock_io_error", "message": str(exc)}}, 2
    print(json.dumps(payload, ensure_ascii=False, indent=2))
    return code


if __name__ == "__main__":
    raise SystemExit(main())
