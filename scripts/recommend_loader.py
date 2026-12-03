"""Collect successive recommendation windows and checkpoint each completed batch."""
from uuid import uuid4

if __package__:
    from . import standalone as cli
else:
    import standalone as cli


def collect(args, root):
    cli.check_stop(root)
    if args.batch_size is not None and args.batch_size < 1:
        raise ValueError("--batch-size 须为正整数")
    p = cli.profile(args,root)
    if args.city and str(args.city) != str(p["city_code"]):
        raise ValueError("--city 与当前画像的城市编码不一致")
    path = root / "recommend_progress.json"
    state = {} if args.reset else cli.read_json(path,{})
    if not isinstance(state,dict):
        raise ValueError("推荐页采集断点格式无效")
    if state and state["city_code"] != str(p["city_code"]):
        raise ValueError("推荐页断点属于其他城市；请使用 --reset 新建采集轮次")
    driver = cli.Browser(tab_id=state.get("tab_id"),session=state.get("session") or "boss-submit-recommend",
                         expected_url=state.get("target_url"),daemon_url=args.daemon_url)
    if args.batch_size:
        driver.timing["batch_size"] = args.batch_size
    if state.get("batch",{}).get("exhausted"):
        return summary(state, path)
    if state:
        driver.expected_user = state.get("account_name","")
        try:
            page = driver.resume()
        except cli.BrowserError as exc:
            if exc.code!="stale_page":
                raise
            driver.tab_id = None
            page = driver.open(p)
        driver.check_profile(page,p)
    else:
        page = driver.open(p)
        state = {"run_id":uuid4().hex,"session":driver.session,"city_code":str(p["city_code"]),
                 "seen_ids":[],"batch":{"batch_num":0},"account_name":page["user"]}
    state.update(tab_id=driver.tab_id,target_url=driver.expected_url)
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
        batch.update(batch_num=previous["batch_num"]+1,total_extracted=extracted,
                     total_cards=len(result["jobs"]),new_count=len(result["new_jobs"]))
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
