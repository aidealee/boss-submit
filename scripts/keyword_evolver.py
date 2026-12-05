"""Evaluate, extend and manage the same keyword state used by the serial runner."""

import argparse
from contextlib import nullcontext
import hashlib
import json
from pathlib import Path
import sys

sys.dont_write_bytecode = True
ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from browser import Browser, BrowserError
from ledger import Ledger
from policy import clean_keyword, keyword_evaluation, search_city_code, work_city
from storage import (Checkpoint, clear_location_stop, exclusive, is_location_stop, load_run_profile, now,
                     profile_source, read_json, work_dir, write_json)
from scripts.standalone import check_stop, record_browser_stop, remember_profile


def blank_page():
    return {"date": now().date().isoformat(), "page_type": "recommend", "current_keyword": "",
            "tried_keywords": [], "evolved_keywords": [], "pages_processed": 0,
            "page_delivered_count": 0, "page_start_delivered": 0, "keyword_runs": [], "direction_groups": {}}


def run(args, directory):
    cp = Checkpoint(directory)
    path = cp.view_path("page_state.json")
    stored = cp.state.get("page") if cp.state else read_json(cp.view_path("page_state.json", fallback=True), {})
    page = {**blank_page(), **(stored or {})}
    active = bool(cp.state and cp.state.get("phase") != "finished")

    def save():
        if cp.state:
            cp.state["page"] = page
            cp.state["updated_at"] = now().isoformat()
            # A manually prepared decision.json is input to the next serial step.
            # Saving an unrelated keyword change must not regenerate that view.
            write_json(cp.path, cp.state)
        write_json(path, page)

    if args.action == "status":
        return page
    if args.action == "reset":
        if active:
            check_stop(directory)
        reset = blank_page()
        if active:
            # The in-flight queue still refers to this tab, keyword and success baseline.
            for field in ("date", "page_type", "current_keyword", "page_start_delivered", "direction_groups",
                          "pages_processed"):
                reset[field] = page[field]
            if page["current_keyword"]:
                reset["tried_keywords"].append(page["current_keyword"])
                reset["keyword_runs"] = [row for row in page["keyword_runs"]
                                         if row.get("keyword") == page["current_keyword"]][-1:]
        page = reset
        save()
        return page

    binding = profile_source(directory, args.profile, state=cp.state, independent=True,
                             location_mode=getattr(args, "location_mode", None))
    args.profile_binding = binding
    profile = load_run_profile(binding, require_browser=args.action == "navigate")
    held = check_stop(directory) if args.action == "navigate" or (active and args.action == "add-keyword") else None
    if args.action in ("add-keyword", "navigate"):
        remember_profile(directory, "keyword-" + args.action, binding)
    if args.action in ("evaluate", "next-keyword"):
        stats = Ledger(directory, readonly=True).stats(cp.state.get("session_id", ""))
        result = keyword_evaluation(profile, page, stats["delivered"], stats["cumulative"]["success"])
        return result if args.action == "evaluate" else {"next_keyword": result["next_keyword"]}
    keyword = clean_keyword(args.keyword or "", work_city(profile))
    if not keyword:
        raise ValueError("须提供非空岗位关键词 --keyword。")
    if args.action == "add-keyword":
        if keyword not in page["evolved_keywords"]:
            page["evolved_keywords"].append(keyword)
            save()
        return {"keyword": keyword, "evolved_keywords": page["evolved_keywords"]}

    code = search_city_code(profile)
    if args.city and code and args.city != code:
        raise ValueError("--city 与当前画像城市编码不匹配。")
    if active:
        from scripts.serial_loop import parser
        from workflow import Workflow
        def serial(step):
            call = parser().parse_args(["--step", step, "--keyword", keyword])
            call.profile, call.city, call.daemon_url = binding["profile_path"], args.city, args.daemon_url
            call.location_mode = binding.get("location_mode_override")
            return Workflow(directory, call).run()

        if cp.state.get("phase") == "halted" and is_location_stop(cp.state.get("stop_reason"), cp.state.get("stop_detail")):
            resumed = serial("resume")
            if resumed.get("code") or Checkpoint(directory).state.get("phase") != "keyword":
                return resumed
        elif cp.state.get("phase") != "keyword":
            raise ValueError("串行任务保留了当前页面。请按 status.next 继续，待换词阶段再导航。")
        result = serial("navigate-search")
        if result.get("code"):
            raise ValueError(result.get("detail") or result["code"])
        return {"keyword": keyword, "next": result.get("next")}
    tab = page.get("keyword_tab") or {}
    session = "boss-submit-keyword-" + hashlib.sha256(str(directory).encode()).hexdigest()[:12]
    browser = Browser(session=session, daemon_url=args.daemon_url, tab_id=tab.get("tab_id"),
                      expected_url=tab.get("url"))
    browser.expected_user = cp.state.get("account_name") or tab.get("account_name") or ""
    info = browser.open(profile, keyword)
    clear_location_stop(directory, held)
    if keyword not in page["tried_keywords"]:
        page["tried_keywords"].append(keyword)
    page.update(current_keyword=keyword, page_type="search",
                keyword_tab={"tab_id": info["tabId"], "url": info["target_url"], "account_name": info["user"]})
    save()
    return {"keyword": keyword, "page_type": "search"}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--action", choices=("evaluate", "next-keyword", "navigate", "add-keyword", "reset", "status"),
                        required=True)
    parser.add_argument("--keyword", "--kw")
    parser.add_argument("--city")
    parser.add_argument("--work-dir")
    parser.add_argument("--profile", type=Path)
    parser.add_argument("--location-mode", choices=("any", "target_city"))
    parser.add_argument("--daemon-url")
    args = parser.parse_args()
    directory = work_dir(args.work_dir)
    read_only = args.action in ("evaluate", "next-keyword", "status")
    with nullcontext() if read_only else exclusive(directory, step="keyword-" + args.action):
        try:
            result = run(args, directory)
        except (BrowserError, ValueError, OSError) as error:
            if isinstance(error, BrowserError):
                record_browser_stop(directory, error, getattr(args, "profile_binding", None))
            if hasattr(args, "profile_binding"):
                print(json.dumps({"profile_binding": args.profile_binding}, ensure_ascii=False), file=sys.stderr)
            raise
    if hasattr(args, "profile_binding"):
        result["profile_binding"] = args.profile_binding
    print(json.dumps(result, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8")
    try:
        main()
    except (OSError, ValueError, BrowserError, RuntimeError) as error:
        print(str(error), file=sys.stderr)
        raise SystemExit(1)
