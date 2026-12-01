"""Generate an offline HTML report from the same ledger used by the status command."""

from __future__ import annotations

import argparse
import json
from html import escape
from pathlib import Path

from ledger import Ledger, atomic_text
from policy import keyword_evaluation
from storage import exclusive, read_json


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


def _note(row):
    reason = row.get("reason") or ""
    detail = row.get("detail") or ""
    evidence = row.get("evidence") or {}
    parts = []
    if row.get("failure_class") == "terminal":
        parts.append('<p>终止态失败，后续自动跳过。</p>')
    elif row.get("failure_class") == "retryable":
        parts.append('<p>临时失败，后续可重新处理。</p>')
    if reason:
        parts.append(f"<p>{_text(reason)}</p>")
    if detail and detail != reason:
        parts.append(f"<p>{_text(detail)}</p>")
    for title, value in (("四项判定", row.get("sub_verdicts") or row.get("sub")),
                         ("岗位原文依据", evidence)):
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
              f'{_text(LABELS[r["status"]])}<br><small>{_text(r["date"])}</small>', _note(r))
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
    fields = [
        ("本地指令包", plan_version), ("运行阶段", state.get("phase")),
        ("页面", page.get("page_type")), ("关键词", page.get("current_keyword")),
        ("已处理页面", page.get("pages_processed")), ("批次", batch.get("batch_num")),
        ("当前页卡片", batch.get("total_cards")), ("当前页已采集", batch.get("total_extracted")),
        ("当前页滚动", batch.get("total_scrolls")), ("页面结束原因", batch.get("exhaust_reason")),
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
    content.append('</section>')
    return "".join(content)


def write_report(data_dir, session_id="", *, target=None, state=None, plan_version=""):
    root = Path(data_dir)
    stats = Ledger(root).write_unified(session_id)
    state = state or {}
    target = target if target is not None else state.get("daily_target")
    total, today = stats["cumulative"], stats["today"]
    rows = []
    for label, scope in (("今日", "today"), ("当前会话", "session"), ("全部会话", "cumulative")):
        rows.append([_text(label)] + [str(stats[scope][key]) for key in LABELS])
    headline = _table(["统计范围", *LABELS.values()], rows)
    metrics = "".join([
        _metric(total["success"], "累计成功投递"), _metric(total["failed"], "累计投递失败"),
        _metric(len(stats["industries"]), "已投递行业分组"),
        _metric(today["success"] if target is None else f'{today["success"]} / {target}', "今日已投 / 目标" if target is not None else "今日已投"),
    ])
    split = stats["session_decisions"]
    paragraph = (f'本次会话通过 {split["approved"]} 个岗位，规则排除 {split["rule_rejected"]} 个，'
                 f'语义判定排除 {split["semantic_rejected"]} 个。')
    if stats["conflicts"]:
        paragraph += f' 有 {stats["conflicts"]} 个岗位存在多种状态，累计统计采用优先级最高的结果。'
    industry_detail = ""
    if stats["industries"]:
        items = "、".join(f"{_text(name)}（{count}）" for name, count in stats["industries"].items())
        industry_detail = f'<p class="metadata">行业分布　{items}</p>'
    html = "".join([
        '<!doctype html><html lang="zh-CN"><head><meta charset="utf-8">',
        '<meta name="viewport" content="width=device-width,initial-scale=1">',
        '<title>BOSS 直聘 · 投递汇报</title><style>', STYLE, '</style></head><body><main>',
        '<header><h1>BOSS 直聘 · 投递汇报</h1><p>',
        _text(stats["generated_at"][:19].replace("T", " ")), '（北京时间）</p></header>',
        '<div class="metrics">', metrics, '</div><section><h2>投递统计</h2>', headline,
        '<p class="metadata">', paragraph, '</p>', industry_detail, '</section>',
        _status(state, plan_version), _directions(state), _audit(stats["audit"]),
        _jobs("成功投递明细", stats["delivered"], empty=True),
        _jobs("失败记录", stats["failed"]),
        _jobs("结果待确认", stats["unknown"]),
        _jobs("排除的岗位", stats["rejected"], fold=True),
        _jobs("跳过的岗位", stats["skipped"], fold=True),
        '</main></body></html>',
    ])
    path = root / "投递汇总.html"
    atomic_text(path, html)
    return path


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="从本地账本生成离线投递汇报")
    parser.add_argument("--data-dir", type=Path, required=True, help="boss-submit 运行数据目录")
    parser.add_argument("--session-id", help="要显示的会话，默认读取当前进度")
    parser.add_argument("--target", type=int, help="每日目标份数")
    args = parser.parse_args()
    try:
        with exclusive(args.data_dir):
            checkpoint = read_json(args.data_dir / "serial_progress.json", {})
            session = args.session_id or checkpoint.get("session_id", "")
            print(write_report(args.data_dir, session, target=args.target, state=checkpoint))
    except (OSError, ValueError) as exc:
        parser.exit(2, f"{exc}\n")
