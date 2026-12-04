"""Shared process lock, data directory and Chrome tab binding for individual commands."""
import argparse
import json
import sys
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

sys.dont_write_bytecode = True
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from browser import Browser, BrowserError, load_local_plan
from ledger import Ledger
from policy import parse_salary_max_k, search_city_code
from storage import (Checkpoint, append_log, clear_location_stop, exclusive, is_location_stop,
                     load_run_profile, now, profile_source, read_json, work_dir, write_json)


class PriorStop(BrowserError):
    """The current invocation observed an existing stop, not a new browser event."""


def parser(description):
    p = argparse.ArgumentParser(description=description, allow_abbrev=False)
    p.add_argument("--work-dir", help="本地画像、台账和断点目录")
    p.add_argument("--profile", type=Path, help="个人画像 JSON")
    p.add_argument("--location-mode", choices=("any", "target_city"), help="本次工作的岗位地点范围")
    p.add_argument("--daemon-url", help="Chrome Kimi WebBridge 的回环地址")
    return p


def remember_profile(root, action, binding):
    write_json(root / "standalone_profile_binding.json", binding)
    append_log(root / "run.jsonl", {"event": "profile_loaded", "entry": action, "profile_binding": binding})


def record_browser_stop(root, exc, binding):
    if isinstance(exc, PriorStop) or exc.code not in {
        "daily_limit","comm_limit","risk_control","auth_fail","account_mismatch","city_mismatch"
    }:
        return
    marker = root / "batch_delivery_stop.json"
    held = read_json(marker, {})
    if not held or is_location_stop(held.get("code"), held.get("detail")):
        write_json(marker, {"code":exc.code, "detail":str(exc), "at":now().isoformat(), "profile_binding":binding})


def run(p, action, entry):
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    args = p.parse_args()
    args.entry = action
    args.step = "status"  # inspect a serial checkpoint without initializing a second writer
    root = work_dir(args.work_dir)
    try:
        with exclusive(root, step=action):
            try:
                if not getattr(args, "plan_status", False):
                    try:
                        profile(args, root)
                    except (ValueError, OSError):
                        if hasattr(args, "profile_binding"):
                            append_log(root / "run.jsonl", {"event":"profile_load_failed", "entry":action,
                                                            "profile_binding":args.profile_binding})
                        raise
                    remember_profile(root, action, args.profile_binding)
                result = entry(args,root)
            except BrowserError as exc:
                record_browser_stop(root, exc, getattr(args, "profile_binding", None))
                raise
    except (ValueError, OSError, RuntimeError) as exc:
        code = getattr(exc,"code","step_error")
        result = {"ok":False,"error":{"code":code,"message":str(exc)}}
        if getattr(args,"save_errors",False) and args.output:
            result.update(job_id=args.jobId,jd={},detail=str(exc),risk_control=(code=="risk_control"))
    if hasattr(args, "profile_binding"):
        result["profile_binding"] = args.profile_binding
    if not result.get("ok", True) and getattr(args, "save_errors", False) and args.output:
        write_json(args.output, result)
    print(json.dumps(result,ensure_ascii=False,indent=2,allow_nan=False))
    return 0 if result.get("ok",True) else (3 if result.get("error",{}).get("code")=="risk_control" else 2)


def profile(args, root):
    if not hasattr(args, "effective_profile"):
        args.profile_binding = profile_source(root, args.profile, independent=True,
                                              use_checkpoint=getattr(args,"entry","") != "env-check",
                                              location_mode=getattr(args, "location_mode", None))
        args.effective_profile = load_run_profile(args.profile_binding)
    return args.effective_profile


def check_stop(root, *, acknowledge=False):
    state = Checkpoint(root).state
    if state.get("inflight"):
        raise PriorStop("interrupted_delivery","串行任务有待核对的沟通，请先执行 reconcile")
    stopped = str(state.get("stop_at") or state.get("date") or "")[:10]
    if state.get("stop_reason")=="daily_limit" and stopped==now().date().isoformat():
        raise PriorStop("daily_limit","串行运行已记录今天达到平台沟通上限")
    if state.get("stop_manual") and not is_location_stop(state.get("stop_reason"), state.get("stop_detail")):
        raise PriorStop(state.get("stop_reason") or "manual_stop","请先在串行任务中处理人工暂停，并使用 init --ack-risk 恢复")
    marker = root / "batch_delivery_stop.json"
    held = read_json(marker)
    if held:
        code = held.get("code") or "manual_stop"
        if is_location_stop(code, held.get("detail")):
            return held
        hard_today = code=="daily_limit" and str(held.get("at",""))[:10] == now().date().isoformat()
        if hard_today or not acknowledge:
            raise PriorStop(code,held.get("detail") or "请人工处理已登记的平台提示")
        marker.unlink()


def page(args, root, *, repair=False, source_url=None, source_tab_id=None, expected_user=None, require_source=False):
    """Honor the live serial tab binding; standalone tools can also borrow an explicit list."""
    data = Checkpoint(root).state
    p = profile(args, root)
    held = check_stop(root)
    saved_user = data.get("account_name")
    if expected_user and saved_user and expected_user != saved_user:
        raise BrowserError("account_mismatch", "审批账号与该数据目录记录的账号不一致")
    active = data.get("phase") not in (None,"finished","idle","done") and data.get("tab_id")
    same_profile = args.profile_binding["profile_hash"] == data.get("profile_hash")
    if active and same_profile and data.get("browser_kind") == "chrome":
        # Reuse the serial driver's legacy URL derivation and session checks.
        from workflow import Workflow
        flow = Workflow(root,args)
        flow.profile = p
        driver = flow.browser()
        if expected_user:
            driver.expected_user = expected_user
        if source_url or source_tab_id is not None:
            bound_url = driver._page_key(source_url)
            if (not bound_url or bound_url != driver.expected_url or
                    (source_tab_id is not None and (type(source_tab_id) is not int or source_tab_id != driver.tab_id))):
                raise BrowserError("wrong_landing", "审批来源与活动串行断点绑定的标签或列表不一致")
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
        driver.expected_user = saved_user or expected_user or ""
        if require_source or source_url or source_tab_id is not None:
            current = driver.attach_source(source_url, source_tab_id)
        else:
            try:
                current = driver.attach_current()
            except BrowserError as exc:
                if not repair or exc.code != "stale_page":
                    raise
                current = driver.open(p)
    verify_list_profile(driver, current, p)
    clear_location_stop(root, held)
    return driver, current


def verify_list_profile(driver, page, profile):
    query = parse_qs(urlsplit(page.get("url") or page.get("target_url") or "").query)
    return driver.check_profile(page, profile, search=bool(query.get("query")))


def with_salary(rows):
    return [dict(row,salary_max_k=parse_salary_max_k(row.get("salary",""))) for row in rows]
