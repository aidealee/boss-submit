"""Read a specific job card from the current Chrome list through Kimi WebBridge."""
if __package__:
    from . import standalone as cli
else:
    import standalone as cli


def read(args, root):
    if args.plan_status:
        plan = cli.Browser(daemon_url=args.daemon_url).plan
        return {"ok":True,"source":"local","plan_version":plan["plan_version"],"runtime":plan["runtime"]}
    if not args.jobId:
        raise ValueError("请输入当前列表的岗位 ID")
    full_jd = cli.profile(args, root).get("screening_mode") == "full_jd_first"
    job = {"jobId": args.jobId}
    expected_user = None
    if getattr(args, "cards_file", None):
        rows = cli.read_json(args.cards_file)
        if not isinstance(rows, list):
            raise ValueError("--cards-file 应为导出的岗位卡片数组")
        matches = [r for r in rows if isinstance(r, dict) and r.get("jobId") == args.jobId]
        if not matches:
            raise ValueError("卡片文件中没有指定的岗位 ID")
        job = matches[0]
        if (not job.get("source_url") or
                any(r.get("source_url") != job["source_url"] or r.get("source_tab_id") != job.get("source_tab_id")
                    for r in matches)):
            raise ValueError("无法从卡片文件确认该岗位的唯一来源列表")
        if full_jd:
            accounts = {row["account_name"] for row in matches if row.get("account_name")}
            if len(accounts) > 1:
                raise cli.BrowserError("account_mismatch", "导出卡片的来源账号不一致")
            expected_user = next(iter(accounts), None)
    driver, page = cli.page(args, root, source_url=job.get("source_url"),
                            source_tab_id=job.get("source_tab_id"), expected_user=expected_user)
    if full_jd:
        # Older exports and a bare job ID may lack a tab binding. Fill it only
        # after page() has verified the source and pinned the signed-in account.
        job = dict(job, source_url=job.get("source_url") or page["target_url"],
                   source_tab_id=job["source_tab_id"] if job.get("source_tab_id") is not None else page["tabId"])
        jd = driver.read_complete(job)
    else:
        jd = driver.read(driver.align_card(job, allow_rebind=False))
    result = {"ok":True,"job_id":job["jobId"],"detail":"JD 读取成功","risk_control":False,"jd":jd}
    result["profile_binding"] = args.profile_binding
    if args.output:
        cli.write_json(args.output,result)
    return result


if __name__ == "__main__":
    p = cli.parser(__doc__)
    p.add_argument("jobId", nargs="?")
    p.add_argument("--cards-file", type=cli.Path, help="从已导出的卡片按岗位 ID 绑定原列表并读取")
    p.add_argument("--output", type=cli.Path)
    p.add_argument("--plan-status", action="store_true")
    p.set_defaults(save_errors=True)
    raise SystemExit(cli.run(p,"jd-reader",read))
