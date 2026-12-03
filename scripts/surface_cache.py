"""Export the current Chrome list with its visible card positions and salary distribution."""
if __package__:
    from . import standalone as cli
else:
    import standalone as cli


def collect(args, root):
    cli.check_stop(root)
    driver, _ = cli.page(args,root)
    cards = cli.with_salary(driver.surface())
    if not cards:
        raise cli.BrowserError("empty_list","当前职位列表没有可缓存的岗位")
    ledger = cli.Ledger(root)
    output = args.output or ledger.cache_path
    if output.resolve() == ledger.cache_path.resolve():
        ledger.cache_surface(cards)
    else:
        cli.write_json(output,cards)
    brackets = ("未知","<5K","5-10K","10-15K","15-20K","20K+")
    counts = dict.fromkeys(brackets,0)
    for card in cards:
        ceiling = card["salary_max_k"] or 0
        band = 0 if ceiling <= 0 else 1 + sum(ceiling >= edge for edge in (5,10,15,20))
        counts[brackets[band]] += 1
    return {"ok":True,"output":str(output),"total":len(cards),"salary_ranges":counts,"preview":cards[:10]}


if __name__ == "__main__":
    p = cli.parser(__doc__)
    p.add_argument("--output",type=cli.Path)
    raise SystemExit(cli.run(p,"surface-cache",collect))
