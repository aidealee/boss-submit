"""Generate an offline HTML report from the same ledger used by the status command."""

from __future__ import annotations

import argparse
import json
import tempfile
from collections import Counter
from html import escape
from pathlib import Path

from ledger import Ledger, atomic_text
from policy import keyword_evaluation
from insights import recommendation_coverage, recommendation_rotation
from round_plan import recommendation_keys, source_label
import tiers
from storage import Checkpoint, exclusive, read_json, work_dir


LABELS = {
    "success": "投递成功", "failed": "投递失败", "skipped": "跳过",
    "rejected": "排除", "unknown": "结果待确认", "total": "岗位数",
}

STYLE = """
:root { color-scheme: light; font-family: "Microsoft YaHei UI", "Microsoft YaHei", sans-serif;
  color: #182e33; background: #edf3f1; }
* { box-sizing: border-box; }
body { margin: 0; }
main { width: min(1080px, 100%); margin: auto; padding: 24px; }
header, section { margin: 0 0 16px; padding: 22px 26px; border-radius: 10px; background: white; }
header { background: #104d48; color: white; }
h1, h2, p { margin: 0 0 10px; }
h1 { font-size: 1.8rem; } h2 { font-size: 1.15rem; } p, li { line-height: 1.65; }
p:last-child { margin-bottom: 0; } .muted, .metadata { color: #485e61; }
header p { color: #d6eeea; } .metrics { display: flex; flex-wrap: wrap; gap: 12px; margin-bottom: 16px; }
.metric { flex: 1 1 150px; background: white; border: 1px solid #d9e4e0; border-radius: 8px; padding: 14px 20px; }
.metric b { display: block; color: #105d51; font-size: 1.8rem; }
.scroller { overflow-x: auto; } table { width: 100%; border-collapse: collapse; font-size: .9rem; }
th, td { padding: 9px 10px; text-align: left; vertical-align: top; border-bottom: 1px solid #e3eae7; }
th { color: #355953; background: #f2f7f5; white-space: nowrap; }
td { overflow-wrap: anywhere; } th:first-child, td:first-child { padding-left: 6px; }
.narrow { white-space: nowrap; } summary { color: #17594d; cursor: pointer; }
dl { display: grid; grid-template-columns: max-content 1fr; gap: 8px 15px; margin: 0; }
dd { margin: 0; overflow-wrap: anywhere; }
pre { white-space: pre-wrap; overflow-wrap: anywhere; font: inherit; background: #f2f7f5; padding: 8px; }
details > p { margin-top: 5px; }
@media (max-width: 600px) { main { padding: 10px; } header, section { padding: 14px; } }
@media print { :root { background: white; } main { width: 100%; padding: 0; }
  header { color: black; background: white; } header p { color: black; }
  .scroller { overflow: visible; } tr { break-inside: avoid; } }
"""


def _text(value):
    return escape("" if value is None else str(value))


def _table(headings, rows):
    heads = "".join(f'<th scope="col">{_text(label)}</th>' for label in headings)
    body = "".join("<tr>" + "".join(f"<td>{cell}</td>" for cell in row) + "</tr>" for row in rows)
    return f'<div class="scroller"><table><thead><tr>{heads}</tr></thead><tbody>{body}</tbody></table></div>'


def _metric(value, label):
    return f'<div class="metric"><b>{_text(value)}</b>{_text(label)}</div>'


def _receipt_kind(row):
    receipt = row.get("receipt") or {}
    return (receipt.get("evidence_kind") if isinstance(receipt, dict) else None) or row.get("evidence_kind")


def _note(row):
    reason = row.get("reason") or ""
    detail = row.get("detail") or ""
    evidence = row.get("evidence") or {}
    parts = []
    kind = _receipt_kind(row)
    if kind == "send_button":
        parts.append('<p>回执类型 send_button。页面记录了发送按钮点击，未观察到独立的送达确认。</p>')
    elif kind:
        parts.append(f'<p>回执类型 {_text(kind)}</p>')
    if row["status"] == "unknown":
        parts.append(f'<p>人工核对所需的岗位 ID 为 {_text(row["jobId"])}，操作 ID 为 {_text(row["operation_id"])}。</p>')
    if row.get("failure_class") == "terminal":
        parts.append('<p>终止态失败，后续自动跳过。</p>')
    elif row.get("failure_class") == "retryable":
        parts.append('<p>临时失败，后续可重新处理。</p>')
    if reason:
        parts.append(f"<p>{_text(reason)}</p>")
    if detail and detail != reason:
        parts.append(f"<p>{_text(detail)}</p>")
    for title, value in (("四项判定", row.get("sub_verdicts") or row.get("sub")),
                         ("岗位原文依据" if isinstance(evidence, dict) else "页面回执", evidence)):
        if value:
            rendered = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False, indent=2)
            parts.append(f"<details><summary>{title}</summary><pre>{_text(rendered)}</pre></details>")
    return "".join(parts) or "—"


def _jobs(title, rows, *, empty=False, fold=False):
    if not rows and not empty:
        return ""
    if rows:
        content = _table(
            ("序号", "岗位 / 公司", "薪资", "行业", "结果", "判定与回执"),
            ((str(i), f'<b>{_text(r.get("title") or r["jobId"])}</b><br>{_text(r.get("company"))}',
              _text(r.get("salary")), _text(r.get("industry") or "未知"),
              f'{_text("按点击计入成功" if r["status"] == "success" and _receipt_kind(r) == "send_button" else LABELS[r["status"]])}<br><small>{_text(r["date"])}</small>', _note(r))
             for i, r in enumerate(rows, 1)),
        )
    else:
        content = '<p class="muted">暂无成功投递记录。</p>'
    if fold:
        return f'<section><details><summary>{title}（{len(rows)}）</summary>{content}</details></section>'
    return f"<section><h2>{title}</h2>{content}</section>"


def _status(state, plan_version):
    page = state.get("page") or {}
    batch = state.get("batch") or {}
    stop = state.get("stop") or {}
    if not isinstance(stop, dict):
        stop = {}
    key = page.get("current_keyword")
    scope = state.get("cross_page") or {}
    source = ("关键词", key)
    if page.get("page_type") == "recommend" and len(recommendation_keys(scope)) > 1:
        source = ("推荐来源", source_label(key, scope))
    fields = [
        ("本地指令包", plan_version), ("运行阶段", state.get("phase")),
        ("页面", page.get("page_type")), source,
        ("已处理页面", page.get("pages_processed")), ("批次", batch.get("batch_num")),
        ("当前页卡片", batch.get("total_cards")), ("当前页已采集", batch.get("total_extracted")),
        ("当前页滚动", batch.get("total_scrolls")), ("本次停止采集原因", batch.get("exhaust_reason")),
        ("会话累计采集", state.get("total_new_all")), ("会话累计滚动", state.get("total_scrolls_all")),
        ("会话累计批次", state.get("total_batches_all")), ("结束说明", state.get("finish_note")),
        ("岗位序号", state.get("current_index")),
        ("停止原因", state.get("stop_label") or state.get("stop_reason") or stop.get("label") or stop.get("code")),
        ("停止详情", state.get("stop_detail") or stop.get("detail")),
        ("停止时间", state.get("stop_at") or stop.get("at")),
    ]
    items = "".join(f"<dt>{name}</dt><dd>{_text(value)}</dd>" for name, value in fields
                    if value is not None and value != "")
    return f"<section><h2>运行状态</h2><dl>{items}</dl></section>" if items else ""


def _jd_review(state):
    if state.get("screening_mode") != "full_jd_first":
        return ""
    reviews = list(state.get("jd_reviews", {}).values())
    counts = Counter(item["status"] for item in reviews)
    incomplete = [item for item in reviews if item["status"] == "incomplete"]
    summary = _table(("核查通过", "核查排除", "去重", "未完成核查"),
                     [[str(counts[key]) for key in ("approved", "rejected", "duplicate", "incomplete")]])
    stage = state.get("jd_batch_stage")
    batch_status = ""
    if stage == "review":
        total = len(state.get("queue", []))
        reviewed = len(state.get("jd_batch_reviews", {}))
        batch_status = f"<p>本批逐岗核查中，已归档 {reviewed} / {total} 条。</p>"
    elif stage == "collect_more":
        batch_status = "<p>本窗口的岗位已核查，继续采集同一批次的岗位。</p>"
    elif stage == "verify_window":
        batch_status = "<p>正在核对列表中是否有阅读期间新加载的岗位。</p>"
    elif stage == "immediate":
        batch_status = "<p>当前岗位符合本轮指定的即时类别，正在复核岗位或核对回执。</p>"
    elif stage == "delivery" and not tiers.enabled(state):
        batch_status = "<p>本批核查已结束，当前按批准项的优先级处理投递。</p>"
    detail = ""
    if incomplete:
        detail = _table(("岗位", "公司", "岗位 ID", "原因", "错误代码", "来源列表"),
                        ((_text(item.get("title") or "未取得标题"), _text(item.get("company")),
                          _text(item.get("jobId") or "未核实"), _text(item.get("reason")),
                          _text(item.get("code")), _text(item.get("source_url"))) for item in incomplete))
    exclusions = state.get("card_exclusions", {})
    cards = ""
    if exclusions:
        records = _table(("岗位 ID", "岗位", "实际雇主", "名片原文", "本轮排除依据", "来源列表"),
                         ((_text(row["jobId"]), _text(row["title"]), _text(row["company"]),
                           _text("；".join(f"{k} = {v}" for k, v in row["evidence"].items())),
                           _text(row["reason"]), _text(row["source_url"])) for row in exclusions.values()))
        cards = f"<details><summary>名片明确排除，未读 JD（{len(exclusions)}）</summary>{records}</details>"
    return (f"<section><h2>完整 JD 核查（当前会话）</h2>{batch_status}{summary}"
            f"<h3>未完成核查（{len(incomplete)}）</h3>{detail}{cards}</section>")


def _cross_page(state):
    if not tiers.enabled(state):
        return ""
    progress = tiers.summary(state)
    counts = _table(("本轮档位", "符合条件", "已确认送达（含历史）"),
                    ((_text(row["tier"]), _text(row["eligible"]), _text(row["confirmed"])) for row in progress["tiers"]))
    plan = state["cross_page"]
    keys = recommendation_keys(plan)
    scope = [(key, source_label(key, plan) if len(keys) > 1 else "推荐页") for key in keys]
    scope.extend((word, word) for word in progress["planned_keywords"])
    paused = {s["keyword"]: s for s in progress.get("unfinished_sources", [])}
    rows = []
    lanes = state.get("parallel", {}).get("lanes", {})
    for key, label in scope:
        lane = lanes.get(key)
        if lane and lane.get("status") == "parked":
            phase = "未查完，已保存断点。" + str(lane.get("reason") or "")
        elif key in progress["finished_pages"]:
            phase = "已核实页尾"
        elif key in paused:
            phase = f'已保存断点，当前窗口待处理 {len(paused[key]["pending_job_ids"])} 个岗位，来源尚未核完'
        elif key in progress.get("pending_keywords", []):
            phase = "尚未打开"
        else:
            phase = "尚未核完"
        row = [_text(label), _text(phase)]
        if lanes:
            row.extend((str(len((lane or {}).get("seen_ids", []))), str(len((lane or {}).get("pending", [])))))
        rows.append(row)
    columns = ("本轮页面", "核查进度", "本页已发现岗位", "本页待处理名片") if lanes else ("本轮页面", "核查进度")
    pages = _table(columns, rows)
    rotation = recommendation_rotation(state)
    if rotation:
        pages += (f'<p>推荐页补位已用 {rotation["used"]} 次，本轮上限 {rotation["limit"]} 次，'
                  f'剩余 {rotation["remaining"]} 次。</p>')
        successors = plan.get("recommendation_successors", {})
        if successors:
            pages += _table(("已保存断点的来源", "接替的推荐来源"),
                            ((_text(source_label(old, plan)), _text(source_label(new, plan)))
                             for old, new in successors.items()))
        held = rotation.get("paused_without_new_ids", [])
        if held:
            labels = "、".join(source_label(key, plan) for key in held)
            pages += f"<p>以下补位来源已暂缓，本轮未记录到由它们首次发现的岗位：{_text(labels)}。</p>"
    coverage = recommendation_coverage(state)
    if coverage:
        pages += (f'<h3>推荐页覆盖</h3><p>各推荐页岗位数合计 {coverage["sum_page_ids"]}，'
                  f'合并后共 {coverage["unique_ids"]} 个不同岗位。其中 {coverage["overlapping_ids"]} 个出现在多页，'
                  f'其余页面比第 1 页多覆盖 {coverage["extra_vs_first"]} 个岗位。</p>')
        pages += _table(("推荐页", "页内不同岗位", "仅此页出现", "相比前面各页新增"),
                        ((str(row["page"]), str(row["distinct"]), str(row["exclusive"]), str(row["new_vs_previous"]))
                         for row in coverage["pages"]))
    events = progress.get("condition_events", [])
    transitions = ""
    if events:
        actions = {"defer_coverage": "未核实页尾，暂缓续查", "switch": "按条件换词", "deliver": "转入投递", "revisit": "恢复暂缓来源"}
        entries = []
        for event in events:
            observed = event.get("counts", {})
            reason = event.get("reason") or ""
            if reason == "numeric_threshold":
                reason = "达到本轮数值条件"
            entries.append((_text(actions.get(event["action"], event["action"])), _text(source_label(event.get("keyword"), plan)),
                            _text(reason), _text(observed.get("no_new_top", "—")),
                            _text("、".join(f"{tier} {n}" for tier, n in event.get("ready_by_tier", {}).items()) or "—")))
        transitions = _table(("调度动作", "来源", "触发依据", "连续无新增首档", "当时可投"), entries)
    blocked = ""
    if progress["blockers"]:
        blocked = _table(("待核岗位或页面", "阻塞原因"), (
            (_text(item.get("jobId") or (source_label(item["keyword"], plan) if "keyword" in item else "来源列表")), _text(item["reason"]))
            for item in progress["blockers"]))
    return f"<section><h2>跨页分档投递</h2>{pages}{counts}{transitions}{blocked}</section>"


def _audit(audit):
    if audit.get("error"):
        return f'<section><h2>筛选依据</h2><p>读取审计记录失败。{_text(audit["error"])}</p></section>'
    decision, rules = audit["decision"], audit["rules"]
    empty = decision["approve_no_evidence"]
    share = f"{decision['approve_no_evidence_ratio']:.1%}" if decision["approve"] else "—"
    explanation = (
        f'累计审核记录 {_text(decision["total"])} 次，其中判为通过 {_text(decision["approve"])} 次。'
        f'证据未达要求的通过记录 {_text(empty)} 次，占通过记录的 {share}。'
        f'规则初筛 {_text(rules["calls"])} 次，覆盖 {_text(rules["batches"])} 个批次。'
    )
    verdicts = rules.get("verdicts") or {}
    hits = rules.get("hits") or {}
    blocks = [f'<section><h2>筛选依据</h2><p>{explanation}</p>']
    if verdicts:
        blocks.append("<p>初筛结果　" + "、".join(f"{_text(k)}（{_text(v)}）" for k, v in verdicts.items()) + "</p>")
    if hits:
        blocks.append('<details><summary>规则触发次数</summary>' +
                      _table(("规则", "触发次数"), ((_text(name), _text(n)) for name, n in hits.items())) +
                      '</details>')
    zero = rules.get("zero_trigger") or []
    if zero:
        blocks.append('<details><summary>尚无触发记录的规则</summary><p>' +
                      "、".join(_text(item) for item in zero) + '</p></details>')
    critical = rules.get("critical_zero_trigger") or []
    if critical:
        blocks.append('<p class="metadata">关键规则中尚未触发的有 ' +
                      "、".join(_text(name) for name in critical) + '。</p>')
    bad = sum((audit.get("unreadable_lines") or {}).values())
    if bad:
        blocks.append(f'<p>另有 {bad} 条格式异常的审计记录未纳入统计。</p>')
    for filename, problem in (audit.get("unavailable_files") or {}).items():
        blocks.append(f'<p>未能读取 {_text(filename)}，上述数字仅含可读记录。{_text(problem)}</p>')
    blocks.append('</section>')
    return "".join(blocks)


def _directions(state):
    page = dict(state.get("page") or {})
    groups = page.get("direction_groups") or {}
    runs = page.get("keyword_runs") or []
    if not groups and not runs:
        return ""
    page["date"] = state.get("date") or page.get("date")
    runs = [r for r in runs if isinstance(r, dict) and r.get("keyword")
            and (not page["date"] or not r.get("date") or r["date"] == page["date"])]
    known = {word: name for name, words in groups.items() for word in words}
    unknown = [r for r in runs if (r.get("direction") or known.get(r["keyword"])) not in groups]
    try:
        result = keyword_evaluation({}, page, [])
    except ValueError as exc:
        return f'<section><h2>搜索方向覆盖</h2><p>无法汇总当前方向分组。{_text(exc)}</p></section>'
    coverage = result["direction_coverage"]
    rows = []
    for name, numbers in coverage.items():
        configured = groups[name]
        short = max(0, 2 - numbers["completed"]) if len(coverage) > 1 else 0
        note = []
        if short:
            note.append(f"还需完整搜索 {short} 个不同关键词")
        if not configured:
            note.append("尚未配置关键词")
        rows.append([_text(name), _text("、".join(configured) or "—"), str(numbers["started"]),
                     str(numbers["in_first_four"]), str(numbers["completed"]), str(numbers["delivered"]),
                     _text("。".join(note) or "—")])
    content = ['<section><h2>搜索方向覆盖</h2>']
    if rows:
        content += ['<p class="muted">按本次任务日期累计。每个方向按不同关键词计数；搜索到页面穷尽计作一次完整搜索。</p>',
                    _table(("求职方向", "已配置关键词", "已搜索", "前四词占位", "完整搜索", "投递成功", "尚缺"), rows)]
    if unknown:
        terms = list(dict.fromkeys(r["keyword"] for r in unknown))
        successes = sum(int(r.get("delivered") or 0) for r in unknown)
        content.append('<p>未归入方向的搜索词　' + _text("、".join(terms)) +
                       f'；这些搜索共成功投递 {successes} 份。</p>')
    deferred = [(_text(run["keyword"]), _text(run["incomplete_reason"])) for run in runs
                if run.get("incomplete_reason") and not run.get("exhausted")]
    if deferred:
        content.append(_table(("未查完的搜索词", "暂缓原因"), deferred))
    content.append('</section>')
    return "".join(content)


def write_report(data_dir, session_id="", *, target=None, state=None, plan_version="", output=None, progress=None, stats=None):
    root = Path(data_dir)
    path = Path(output) if output is not None else root / "投递汇总.html"
    if progress is not None:
        source = Path(progress).expanduser().resolve()
        if not source.is_file():
            raise ValueError(f"找不到进度文件 {source}")
        if source == path.resolve():
            raise ValueError("汇报输出路径与输入的进度文件相同。")
        exported = read_json(source)
        round_progress = exported.get("round_progress") if isinstance(exported, dict) else None
        unified = isinstance(exported, dict) and all(key in exported for key in (
            "session_id", "session_decisions", "cumulative", "session", "today", "unresolved_attempts", "industries"))
        if unified:
            # Aggregation deliberately keeps one cumulative row per job. Re-importing those
            # rows as raw history loses other sessions' observations and unsettled operations.
            if session_id and session_id != exported["session_id"]:
                raise ValueError("该统一快照只含导出会话的统计。查看其他会话时请指定台账目录和 --session-id。")
            stats = exported
        else:
            with tempfile.TemporaryDirectory(prefix="boss-submit-report-") as tmp:
                ledger = Ledger(tmp)
                imported = ledger._import_history(source, required=True, allow_export=True)
                stats = ledger.stats(session_id or imported["session_id"], include_audit=False)
        if "audit" not in stats:
            from insights import audit_summary
            stats["audit"] = audit_summary(source.parent)
        if state is None:
            state = Checkpoint(source.parent).state
            if unified and state.get("session_id") != stats["session_id"]:
                state = {}
    else:
        if state is None:
            state = Checkpoint(root).state
        if stats is None:
            stats = Ledger(root).write_unified(session_id or state.get("session_id", ""), state=state)
        round_progress = stats.get("round_progress")
    target = target if target is not None else state.get("daily_target")
    total, today = stats["cumulative"], stats["today"]
    rows = []
    for label, scope in (("今日", "today"), ("当前会话", "session"), ("全部会话", "cumulative")):
        rows.append([_text(label)] + [_text(stats[scope][key]) for key in LABELS])
    headline = _table(["统计范围", *LABELS.values()], rows)
    if (isinstance(round_progress, dict) and type(round_progress.get("confirmed")) is int
            and type(round_progress.get("target")) is int):
        goal = _metric(f'{round_progress["confirmed"]} / {round_progress["target"]}', "本轮新增确认送达 / 本轮目标")
    elif target is not None:
        goal = _metric(f'{total["success"]} / {target}', "累计成功 / 画像目标")
    else:
        goal = _metric(today["success"], "今日已投")
    metrics = "".join([
        _metric(total["success"], "累计成功投递"), _metric(total["failed"], "累计投递失败"),
        _metric(len(stats["industries"]), "已投递行业分组"), goal,
    ])
    split = stats["session_decisions"]
    decision_scope = "本次会话的投递台账已记录通过" if state.get("screening_mode") == "full_jd_first" else "本次会话通过"
    paragraph = (f'{decision_scope} {_text(split["approved"])} 个岗位，规则排除 {_text(split["rule_rejected"])} 个，'
                 f'语义判定排除 {_text(split["semantic_rejected"])} 个。')
    if stats["conflicts"]:
        paragraph += f' 有 {_text(stats["conflicts"])} 次状态与同岗位既有记录不同，累计统计采用优先级最高的结果。'
    clicks = sum(_receipt_kind(row) == "send_button" for row in stats["delivered"])
    if clicks:
        paragraph += f' 累计成功数中有 {clicks} 份按发送按钮点击计入，未观察到独立的送达确认。'
    outstanding = list(stats["unresolved_attempts"])
    intent = state.get("inflight") or {}
    if intent.get("operation_id") and all(r["operation_id"] != intent["operation_id"] for r in outstanding):
        stored = Ledger(source.parent if progress is not None else root, readonly=True).get_operation(intent["operation_id"])
        if stored is None:
            job = next((j for j in state.get("queue", []) if j["jobId"] == intent["jobId"]), {})
            outstanding.append(dict(job, **{"jobId": intent["jobId"], "operation_id": intent["operation_id"],
                                    "date": str(intent.get("started_at") or "")[:10], "status": "unknown",
                                    "detail": "运行断点保存了发送意图，等待本人核对。"}))
    industry_detail = ""
    if stats["industries"]:
        items = "、".join(f"{_text(name)}（{_text(count)}）" for name, count in stats["industries"].items())
        industry_detail = f'<p class="metadata">行业分布　{items}</p>'
    html = "".join([
        '<!doctype html><html lang="zh-CN"><head><meta charset="utf-8">',
        '<meta name="viewport" content="width=device-width,initial-scale=1">',
        '<title>BOSS 直聘 · 投递汇报</title><style>', STYLE, '</style></head><body><main>',
        '<header><h1>BOSS 直聘 · 投递汇报</h1><p>',
        _text(stats["generated_at"][:19].replace("T", " ")), '（北京时间）</p></header>',
        '<div class="metrics">', metrics, '</div><section><h2>投递统计</h2>', headline,
        '<p class="metadata">', paragraph, '</p>', industry_detail, '</section>',
        _status(state, plan_version), _jd_review(state), _cross_page(state), _directions(state), _audit(stats["audit"]),
        _jobs("成功投递明细", stats["delivered"], empty=True),
        _jobs("失败记录", stats["failed"]),
        _jobs("结果待确认的操作", outstanding),
        _jobs("排除的岗位", stats["rejected"], fold=True),
        _jobs("跳过的岗位", stats["skipped"], fold=True),
        '</main></body></html>',
    ])
    atomic_text(path, html)
    return path


def main(argv=None):
    parser = argparse.ArgumentParser(description="从本地账本生成离线投递汇报")
    parser.add_argument("--data-dir", "--work-dir", type=Path, help="boss-submit 运行数据目录")
    parser.add_argument("--progress", type=Path, help="指定原版或导出的进度 JSON 文件")
    parser.add_argument("--output", type=Path, help="汇报 HTML 输出路径")
    parser.add_argument("--session-id", help="要显示的会话，默认读取当前进度")
    parser.add_argument("--target", type=int, help="每日目标份数")
    args = parser.parse_args(argv)
    root = work_dir(args.data_dir or (args.progress.parent if args.progress else None))
    try:
        with exclusive(root, "report"):
            print(write_report(root, args.session_id or "", target=args.target,
                               progress=args.progress, output=args.output))
    except (OSError, ValueError) as exc:
        parser.exit(2, f"{exc}\n")


if __name__ == "__main__":
    main()
