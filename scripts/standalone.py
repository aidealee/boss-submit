"""Shared process lock, data directory and Chrome tab binding for individual commands."""
import argparse
import json
import sys
from pathlib import Path

sys.dont_write_bytecode = True
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from browser import Browser, BrowserError, load_local_plan
from ledger import Ledger
from policy import load_profile, parse_salary_max_k
from storage import Checkpoint, exclusive, now, read_json, work_dir, write_json


def parser(description):
    p = argparse.ArgumentParser(description=description, allow_abbrev=False)
    p.add_argument("--work-dir", help="本地画像、台账和断点目录")
    p.add_argument("--profile", type=Path, help="个人画像 JSON")
    p.add_argument("--daemon-url", help="Chrome Kimi WebBridge 的回环地址")
    return p


def run(p, action, entry):
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    args = p.parse_args()
    args.step = "status"  # inspect a serial checkpoint without initializing a second writer
    root = work_dir(args.work_dir)
    try:
        with exclusive(root, step=action):
            try:
                result = entry(args,root)
            except BrowserError as exc:
                if exc.code in {"daily_limit","comm_limit","risk_control","auth_fail","account_mismatch"}:
                    marker = root / "batch_delivery_stop.json"
                    checkpoint = Checkpoint(root).state
                    if not marker.exists() and checkpoint.get("stop_reason")!=exc.code:
                        write_json(marker,{"code":exc.code,"detail":str(exc),"at":now().isoformat()})
                raise
    except (ValueError, OSError, RuntimeError) as exc:
        code = getattr(exc,"code","step_error")
        result = {"ok":False,"error":{"code":code,"message":str(exc)}}
        if getattr(args,"save_errors",False) and args.output:
            result.update(job_id=args.jobId,jd={},detail=str(exc),risk_control=(code=="risk_control"))
            write_json(args.output, result)
    print(json.dumps(result,ensure_ascii=False,indent=2,allow_nan=False))
    return 0 if result.get("ok",True) else (3 if result.get("error",{}).get("code")=="risk_control" else 2)


def profile(args, root):
    return load_profile(args.profile or root / "user_profile.json")


def check_stop(root, *, acknowledge=False):
    state = Checkpoint(root).state
    if state.get("inflight"):
        raise BrowserError("interrupted_delivery","串行任务有待核对的沟通，请先执行 reconcile")
    stopped = str(state.get("stop_at") or state.get("date") or "")[:10]
    if state.get("stop_reason")=="daily_limit" and stopped==now().date().isoformat():
        raise BrowserError("daily_limit","串行运行已记录今天达到平台沟通上限")
    if state.get("stop_manual"):
        raise BrowserError(state.get("stop_reason") or "manual_stop","请先在串行任务中处理人工暂停，并使用 init --ack-risk 恢复")
    marker = root / "batch_delivery_stop.json"
    held = read_json(marker)
    if held:
        code = held.get("code") or "manual_stop"
        hard_today = code=="daily_limit" and str(held.get("at",""))[:10] == now().date().isoformat()
        if hard_today or not acknowledge:
            raise BrowserError(code,held.get("detail") or "请人工处理已登记的平台提示")
        marker.unlink()


def page(args, root, *, repair=False):
    """Honor the live serial tab binding; standalone tools can also borrow an explicit list."""
    data = Checkpoint(root).state
    p = profile(args, root)
    active = data.get("phase") not in (None,"finished","idle","done") and data.get("tab_id")
    if active and data.get("browser_kind") == "chrome":
        # Reuse the serial driver's legacy URL derivation and session checks.
        from workflow import Workflow
        flow = Workflow(root,args)
        driver = flow.browser()
        try:
            current = driver.resume()
        except BrowserError as exc:
            if not repair or exc.code!="stale_page":
                raise
            # Recreate only a positively missing owned tab and retain serial queue and JD.
            driver.tab_id = None
            section = data.get("page",{})
            keyword = section.get("current_keyword") if section.get("page_type")=="search" else None
            expected = driver.expected_url
            current = driver.open(p,keyword)
            if expected and current["target_url"]!=expected:
                raise BrowserError("wrong_landing","修复后的职位入口与原断点不同")
            flow.set_tab(current)
            flow.save()
    else:
        driver = Browser(session="boss-submit-tools", daemon_url=args.daemon_url)
        try:
            current = driver.attach_current()
        except BrowserError as exc:
            if not repair or exc.code != "stale_page":
                raise
            current = driver.open(p)
    driver.check_profile(current,p)
    return driver, current


def with_salary(rows):
    return [dict(row,salary_max_k=parse_salary_max_k(row.get("salary",""))) for row in rows]
