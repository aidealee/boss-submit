"""Execute an already approved JSON batch with durable per-contact receipts."""
from uuid import uuid4

if __package__:
    from . import standalone as cli
else:
    import standalone as cli

from browser import approved_detail_matches
from ledger import is_confirmed_delivery, terminal_failure
from policy import approval_reject_reason
from storage import check_stop_requested


BUCKETS = {"success":"delivered","unknown":"unknown","failed":"failed","skipped":"skipped","rejected":"rejected"}
PLATFORM_STOPS = {"daily_limit","comm_limit","risk_control","auth_fail","account_mismatch","city_mismatch"}
IDENTITY_ERRORS = {"job_identity_unverified", "stale_job"}


def approved(path):
    rows = cli.read_json(path)
    if not isinstance(rows,list):
        raise ValueError("岗位文件应为 JSON 数组")
    jobs = {}
    for row in rows:
        if not isinstance(row,dict) or row.get("decision")!="APPROVE" or not isinstance(row.get("jobId"),str) or not row["jobId"].strip():
            raise ValueError("整批每条岗位均须含非空 jobId 和明确的 APPROVE 决策")
        key = row["jobId"]
        if key in jobs and row != jobs[key]:
            raise ValueError("相同岗位 ID 在审批文件中出现多份不同决策")
        jobs[key] = row
    return list(jobs.values())


def read_progress(path):
    data = cli.read_json(path,{})
    if not isinstance(data,dict):
        raise ValueError("进度文件应为 JSON 对象")
    for bucket in BUCKETS.values():
        items = data.get(bucket,[])
        if not isinstance(items,list) or any(not isinstance(row,dict) or not row.get("jobId") for row in items):
            raise ValueError("进度文件的岗位记录无效："+bucket)
    return data


def save_item(progress, row):
    if not progress:
        progress["producer"] = "boss-submit"
    op = row["operation_id"]
    for bucket in BUCKETS.values():
        if bucket in progress:
            progress[bucket] = [r for r in progress[bucket] if r.get("operation_id")!=op]
    bucket = BUCKETS[row["status"]]
    progress.setdefault(bucket,[]).append({
        key:row.get(key) for key in ("jobId","title","company","salary","industry","operation_id","status","date",
                                      "attempted_at","reason","detail","evidence","evidence_kind","outcome_code")
    })


def run_batch(args, root):
    profile = cli.profile(args,root)
    state = cli.Checkpoint(root).state
    active_full_review = state.get("screening_mode") == "full_jd_first" and state.get("phase") != "finished"
    if active_full_review or profile.get("screening_mode") == "full_jd_first":
        return {"ok": False, "error": {"code": "full_jd_first_requires_serial",
                "message": "完整 JD 模式由串行流程逐个核查本批岗位，并按确认的优先级投递。"},
                "next": "status" if active_full_review else "init --screening-mode full_jd_first"}
    if state.get("round_plan") and state.get("phase") != "finished":
        return {"ok": False, "error": {"code": "round_plan_requires_serial",
                "message": "本轮已指定页面筛选，请使用串行断点核验最终列表后继续。"}, "next": "status"}
    rows = approved(args.jobs_file)
    if args.max < 0:
        raise ValueError("--max 必须为非负数")
    default = cli.Ledger(root,readonly=True).stream_path().resolve()
    path = (args.progress or default).expanduser().resolve()
    if path == args.jobs_file.resolve():
        raise ValueError("进度文件不能与审批文件相同")
    if path == cli.Path(args.profile_binding["profile_path"]):
        raise ValueError("进度文件不能覆盖当前个人画像")
    if path.parent == root and path.name in {"serial_progress.json","surface_cache.json","user_profile.json",
            "batch_delivery_stop.json","batch_delivery_runtime.json","standalone_profile_binding.json","delivery_unified.json","decision.json",
            "page_state.json","current_jd.json","page_window.json","jd_to_read.json","batch_state.json","recommend_progress.json"}:
        raise ValueError("指定的进度文件已由其他岗位数据占用")
    # A foreign legacy stream remains the import source. The native side-by-side
    # stream carries its merged rows plus all new results.
    if path == (root / "stream_progress.json").resolve():
        path = default
    progress = read_progress(path)
    if progress and path != default and not any(key in progress for key in BUCKETS.values()):
        raise ValueError("指定文件已有内容，不能将其他数据当作批投进度覆盖")
    cli.check_stop(root,acknowledge=args.ack_risk)
    ledger = cli.Ledger(root)
    round_id = state.get("round_id") if state.get("phase") != "finished" else None
    if round_id:
        from workflow import digest
        if digest(profile) != state.get("profile_hash"):
            raise ValueError("本轮增量目标已有确认的画像，请沿用相同画像。")
        if state.get("date") != cli.now().date().isoformat():
            raise ValueError("本轮串行任务已跨日，请先在主流程恢复。")
    custom = path != default
    if custom:
        # A process can exit after SQL commit and before updating its optional JSON mirror.
        for row in list(progress.get("unknown",[])):
            op = row.get("operation_id")
            saved = (ledger.get_operation(op+"/review") or ledger.get_operation(op)) if op else None
            if saved and saved["status"]!="unknown":
                progress["unknown"].remove(row)
                save_item(progress,saved)
                cli.write_json(path,progress)
    done = {str(r["jobId"]) for b in ("delivered","unknown") for r in progress.get(b,[])}
    done.update(str(r["jobId"]) for b in ("failed","skipped") for r in progress.get(b,[]) if terminal_failure(r))
    pending = [j for j in rows if j["jobId"] not in done and not ledger.seen(j["jobId"])]
    batch = pending[:args.max] if args.max else pending
    result = {"ok":True,"approved":len(rows),"already_done":len(rows)-len(pending),"selected":len(batch),
              "success":0,"skip":0,"fail":0,"unknown":0,"total":0,"progress":str(path)}
    session = "batch-"+uuid4().hex

    def store(row):
        stats = ledger.write_unified(session)
        if custom:
            save_item(progress,row)
            if round_id:
                progress["round_progress"] = stats["round_progress"]
            else:
                progress.pop("round_progress", None)
            cli.write_json(path,progress)

    driver = None
    bound_source = None
    batch_account = None
    runtime_path = root / "batch_delivery_runtime.json"
    runtime = cli.read_json(runtime_path,{})
    unknown_streak = 0 if args.ack_risk else int(runtime.get("unknown_streak",0))
    fatal = cli.load_local_plan()[0]["limits"]["fatal"]
    for approval in batch:
        check_stop_requested()
        if ledger.today_success() >= fatal:
            detail = f"今日成功数已达本地指令包登记的沟通硬顶 {fatal}"
            cli.write_json(root / "batch_delivery_stop.json",{"code":"daily_limit","detail":detail,"at":cli.now().isoformat(),
                                                             "profile_binding":args.profile_binding})
            result.update(ok=False,error={"code":"daily_limit","message":detail})
            break
        if round_id:
            confirmed = ledger.confirmed_round_success(round_id)
            if confirmed + len(ledger.pending_round_contacts(round_id)) >= state["round_target"]:
                break
        elif ledger.cumulative_success() >= profile["daily_target"]:
            result["stop"] = "target_reached"
            break
        if round_id and state.get("phase") in {"opening", "confirm", "sending", "halted"}:
            raise ValueError("请先在串行任务中完成当前的确认或恢复步骤。")
        job = {"jobId":approval["jobId"], **{k:approval[k] for k in ("title","company","source_url") if approval.get(k)}}
        op = uuid4().hex
        reason = approval.get("reason","")
        reserved = False
        code = ""

        def reserve():
            nonlocal reserved
            intent = ledger.record(session,job,"unknown","APPROVE",reason,"已登记发送意图，等待回执",
                                   operation_id=op,pending_receipt=True,round_id=round_id)
            reserved = True
            store(intent)

        try:
            prior = approval.get("jd")
            evidence = prior if isinstance(prior, dict) else {}
            source_url = evidence.get("source_url") or job.get("source_url")
            source_tab_id = evidence.get("source_tab_id", approval.get("source_tab_id"))
            if source_tab_id is not None and (type(source_tab_id) is not int or source_tab_id <= 0):
                raise cli.BrowserError("wrong_landing", "审批来源标签编号无效")
            if (approval.get("source_tab_id") is not None and source_tab_id != approval["source_tab_id"]):
                raise cli.BrowserError("wrong_landing", "审批卡片与已读 JD 记录了不同的来源标签")
            account = evidence.get("account_name")
            if batch_account and account and account != batch_account:
                raise cli.BrowserError("account_mismatch", "审批账号与本次批投账号不一致")
            source = (source_url, source_tab_id)
            if driver is None or source != bound_source:
                driver, page = cli.page(args, root, source_url=source_url, source_tab_id=source_tab_id,
                                        expected_user=batch_account or account, require_source=True)
                batch_account = page.get("user") or batch_account or account
                bound_source = source
                driver.wait_for_confirmation = bool(round_id)
            if (job.get("source_url") and evidence.get("source_url") and job["source_url"] != source_url
                    and driver._page_key(job["source_url"]) != driver._page_key(source_url)):
                raise cli.BrowserError("wrong_landing", "审批卡片的来源与原列表不一致")
            job = driver.align_card(job,allow_rebind=False)
            jd = driver.read(job)
            # A supplied prior JD must still describe the same employer, account and role.
            if isinstance(prior, dict) and not approved_detail_matches(prior, jd):
                raise cli.BrowserError("stale_job","审批文件中的原岗位详情与现场不一致，请重新审核")
            blocked = approval_reject_reason(job, profile, jd, approval)
            outcome = ({"status":"skip","detail":blocked} if blocked else driver.deliver(job,jd,before_contact=reserve))
        except cli.BrowserError as exc:
            code = exc.code
            if reserved and getattr(exc,"attempted",True):
                status = "unknown"
            else:
                status = "skipped" if code in IDENTITY_ERRORS else "failed"
            outcome = {"status":status,"detail":str(exc)}
        finally:
            if driver:
                driver.attempted = False
        status = {"skip":"skipped"}.get(outcome["status"],outcome["status"])
        detail = outcome["detail"]
        if round_id and status == "success" and not (reserved and is_confirmed_delivery(outcome)):
            status = "unknown"
            detail += "。缺少可归属的送达确认，待核对。"
        fields = {k:v for k,v in outcome.items() if k not in {"status","detail","evidence"}}
        if code:
            fields["outcome_code"] = code
        if reserved:
            record = ledger.finalize_attempt(op,status,detail=detail,evidence=outcome.get("evidence"),**fields)
        elif code not in PLATFORM_STOPS:
            record = ledger.record(session,job,status,"APPROVE",reason,detail,outcome.get("evidence"),
                                   operation_id=op,round_id=round_id,**fields)
        else:
            record = None
        if record:
            store(record)
        result[{"skipped":"skip","failed":"fail"}.get(status,status)] += 1
        result["total"] += 1
        unknown_streak = unknown_streak+1 if status=="unknown" else 0
        cli.write_json(runtime_path,{"unknown_streak":unknown_streak,"last_operation":op})
        if code in PLATFORM_STOPS or unknown_streak>=3:
            stop = code or "unknown_streak"
            cli.write_json(root / "batch_delivery_stop.json",{"code":stop,"detail":detail,"at":cli.now().isoformat(),
                                                             "profile_binding":args.profile_binding})
            result.update(ok=False,error={"code":stop,"message":detail})
            break
        if code and code not in IDENTITY_ERRORS:
            result.update(ok=False,error={"code":code,"message":detail})
            break
    result["cumulative_success"] = ledger.cumulative_success()
    if round_id:
        confirmed = ledger.confirmed_round_success(round_id)
        pending = ledger.pending_round_contacts(round_id)
        result.update(round_id=round_id, round_target=state["round_target"], round_confirmed=confirmed,
                      round_remaining=max(0, state["round_target"] - confirmed), round_pending=pending)
        if confirmed >= state["round_target"]:
            result["stop"] = "target_reached"
        elif confirmed + len(pending) >= state["round_target"]:
            result.update(stop="awaiting_round_receipts", needs_user=True,
                          instructions="请本人核对待确认岗位后，用 reconcile 登记逐条结果。")
    result["delivered_total"] = (len({r["jobId"] for r in progress.get("delivered",[])}) if custom
                                 else result["cumulative_success"])
    return result


if __name__ == "__main__":
    p = cli.parser(__doc__)
    p.add_argument("jobs_file",type=cli.Path)
    p.add_argument("--progress",type=cli.Path)
    p.add_argument("--max",type=int,default=0)
    p.add_argument("--ack-risk",action="store_true",help="人工处理批投安全暂停后重新核验")
    raise SystemExit(cli.run(p,"deliver-batch",run_batch))
