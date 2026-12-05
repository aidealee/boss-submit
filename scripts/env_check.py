"""Identify the Chrome extension, local plan, account, city and current list window."""
if __package__:
    from . import standalone as cli
else:
    import standalone as cli


def check(args, root):
    from policy import location_mode, startup_selfcheck, work_city
    p = cli.profile(args,root)
    driver, _ = cli.page(args,root,repair=args.repair)
    page = cli.verify_list_profile(driver, driver.list_page(), p)
    info = driver.check()
    result = {"ok":True,"browser":"Chrome","bridge":info,"plan_version":driver.plan["plan_version"],
              "rules":startup_selfcheck(),"signed_in":bool(page["user"]),
              "account_match":"matched" if p.get("user_name") else "unconfigured",
              "location_mode":location_mode(p), "work_city":work_city(p),
              "city_match":"unrestricted" if not work_city(p) else
                           ("matched" if page.get("city_verified") else "unknown"),
              "cards":page["rows"],"empty":page["empty"],"source_url":page["target_url"]}
    if args.screenshot or args.snapshot:
        screenshot = args.screenshot.expanduser().resolve() if args.screenshot else None
        if screenshot:
            screenshot.parent.mkdir(parents=True,exist_ok=True)
        debug = driver.diagnostics(snapshot=bool(args.snapshot),screenshot=screenshot)
        if args.snapshot:
            cli.write_json(args.snapshot,debug["snapshot"])
            result["snapshot"] = str(args.snapshot)
        if screenshot:
            result["screenshot"] = debug["screenshot"]["path"]
    return result


if __name__ == "__main__":
    p = cli.parser(__doc__)
    p.add_argument("--repair", action="store_true", help="核实失效的绑定并恢复原列表，无活动来源时可打开推荐页")
    p.add_argument("--snapshot", type=cli.Path, metavar="FILE",help="保存该页可访问性树 JSON")
    p.add_argument("--screenshot", type=cli.Path, metavar="PNG",help="保存当前职位标签页截图")
    raise SystemExit(cli.run(p,"env-check",check))
