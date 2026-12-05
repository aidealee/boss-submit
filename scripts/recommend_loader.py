"""Collect successive recommendation windows and checkpoint each completed batch."""
from uuid import uuid4

if __package__:
    from . import standalone as cli
else:
    import standalone as cli


def collect(args, root):
    p = cli.profile(args,root)
    held = cli.check_stop(root)
    if args.batch_size is not None and args.batch_size < 1:
        raise ValueError("--batch-size 须为正整数")
    code = cli.search_city_code(p)
    if args.city and code and str(args.city) != code:
        raise ValueError("--city 与当前画像的城市编码不一致")
    path = root / "recommend_progress.json"
    state = cli.read_json(path,{})
    if not isinstance(state,dict):
        raise ValueError("推荐页采集断点格式无效")
    expected_user = state.get("account_name") or cli.Checkpoint(root).state.get("account_name") or ""
    saved = state.get("profile_binding") or {}
    if args.reset or (state and (state.get("city_code") != code or
                                 (saved and saved.get("profile_hash") != args.profile_binding["profile_hash"]))):
        state = {}
    driver = cli.Browser(tab_id=state.get("tab_id"),session=state.get("session") or "boss-submit-recommend",
                         expected_url=state.get("target_url"),daemon_url=args.daemon_url)
    driver.expected_user = expected_user
    if state.get("borrowed"):
        driver.borrowed_tab = driver.tab_id
    if state.get("batch",{}).get("exhausted") and not held and saved:
        return summary(state, path)
    if state:
        try:
            page = driver.resume()
        except cli.BrowserError as exc:
            if exc.code != "stale_page" or not state.get("target_url") or not expected_user:
                raise
            driver.recover_list_tab(state["tab_id"], state["target_url"])
            page = driver.resume()
        driver.check_profile(page,p)
    else:
        page = driver.open(p)
        state = {"run_id":uuid4().hex,"session":driver.session,"city_code":code,
                 "seen_ids":[],"batch":{"batch_num":0},"account_name":page["user"]}
    cli.clear_location_stop(root, held)
    state.update(tab_id=driver.tab_id,target_url=driver.expected_url,
                 borrowed=driver.borrowed_tab is not None, profile_binding=args.profile_binding)
    cli.write_json(path,state)
    ledger = cli.Ledger(root)
    seen = set(state["seen_ids"])
    while not state["batch"].get("exhausted"):
        result = driver.collect(seen,state["batch"])
        ledger.cache_surface(cli.with_salary(result["new_jobs"]))
        seen.update(str(row["jobId"]) for row in result["new_jobs"])
        batch = result["state"]
        previous = state["batch"]
        extracted = len(seen) if batch.get("virtualized") else previous.get("total_extracted",0)+len(result["new_jobs"])
        # Persist every observed window, even if the requested batch is still open.
        size = args.batch_size or driver.timing["batch_size"]
        count = previous.get("open_batch_count", 0) + len(result["new_jobs"])
        completed = count > 0 and (count >= size or batch.get("exhausted", False))
        batch.update(batch_num=previous["batch_num"] + int(completed), total_extracted=extracted,
                     total_cards=len(result["jobs"]), new_count=count, open_batch_count=0 if completed else count)
        state.update(seen_ids=sorted(seen),batch=batch)
        cli.write_json(path,state)
    return summary(state,path)


def summary(state, path):
    return {"ok":True,"progress":str(path),**state["batch"]}


if __name__ == "__main__":
    p = cli.parser(__doc__)
    p.add_argument("--city")
    p.add_argument("--batch-size",type=int)
    p.add_argument("--reset",action="store_true")
    raise SystemExit(cli.run(p,"recommend",collect))
