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
    driver, _ = cli.page(args, root)
    card = driver.align_card({"jobId":args.jobId}, allow_rebind=False)
    result = {"ok":True,"job_id":card["jobId"],"detail":"JD 读取成功","risk_control":False,"jd":driver.read(card)}
    result["profile_binding"] = args.profile_binding
    if args.output:
        cli.write_json(args.output,result)
    return result


if __name__ == "__main__":
    p = cli.parser(__doc__)
    p.add_argument("jobId", nargs="?")
    p.add_argument("--output", type=cli.Path)
    p.add_argument("--plan-status", action="store_true")
    p.set_defaults(save_errors=True)
    raise SystemExit(cli.run(p,"jd-reader",read))
