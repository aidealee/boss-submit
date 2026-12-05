"""Read caller-supplied page filters and priority tiers for a single run."""
import json
import re
from pathlib import Path


def _fields(data, allowed, name):
    if not isinstance(data, dict):
        raise ValueError(f"{name} 须为 JSON 对象。")
    unknown = set(data) - set(allowed)
    if unknown:
        raise ValueError(f"{name} 包含未识别字段：{', '.join(sorted(unknown))}。")


def _text(value, name):
    if not isinstance(value, str) or not value.strip() or not value.strip().isprintable():
        raise ValueError(f"{name} 须为非空单行文本。")
    return value.strip()


def ordered_names(value, name):
    if not isinstance(value, list):
        raise ValueError(f"{name} 须为明确列出的有序数组。")
    result = [_text(item, name) for item in value]
    if len(set(result)) != len(result):
        raise ValueError(f"{name} 含重复项，请明确本轮顺序。")
    return result


def _filter_list(items, reserved):
    if not isinstance(items, list):
        raise ValueError("页面筛选须为条件数组。")
    result, seen = [], set()
    for item in items:
        _fields(item, ("group", "value", "query_key"), "筛选条件")
        group = _text(item.get("group"), "group")
        value = _text(item.get("value"), "value")
        if (group, value) in seen:
            raise ValueError("同页存在重复的筛选条件。")
        seen.add((group, value))
        condition = {"group": group, "value": value}
        if "query_key" in item:
            key = _text(item["query_key"], "query_key")
            if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_.-]*", key) or key.casefold() in reserved:
                raise ValueError("query_key 须为单个页面筛选参数，不能使用关键词、城市或跟踪参数。")
            condition["query_key"] = key
        result.append(condition)
    return result


def validate_round_plan(value):
    """Return a plain JSON snapshot suitable for persisting with the checkpoint."""
    _fields(value, ("page_filters", "cross_page_priority", "immediate_categories"), "本轮计划")
    result = {}
    if "immediate_categories" in value:
        categories = value["immediate_categories"]
        if not isinstance(categories, dict):
            raise ValueError("immediate_categories 应为类别名到本轮匹配条件的 JSON 对象。")
        declared = {}
        for label, criteria in categories.items():
            name = _text(label, "即时投递类别")
            if name in declared or not isinstance(criteria, str) or not criteria.strip():
                raise ValueError("即时投递类别名须唯一，每类须提供明确的本轮条件。")
            declared[name] = criteria.strip()
        if declared:
            result["immediate_categories"] = declared
    if "page_filters" in value:
        by_page = value["page_filters"]
        _fields(by_page, ("recommend", "search"), "page_filters")
        local = json.loads(Path(__file__).with_name("plan.json").read_text(encoding="utf-8-sig"))
        reserved = {"query", "city", *(key.casefold() for key in local["urls"]["tracking_query_keys"])}
        result["page_filters"] = {page: _filter_list(items, reserved) for page, items in by_page.items()}
    if "cross_page_priority" in value:
        spec = value["cross_page_priority"]
        _fields(spec, ("tiers", "keywords", "source_strategy", "include_recommendation"), "cross_page_priority")
        tiers = ordered_names(spec.get("tiers"), "tiers")
        if not tiers:
            raise ValueError("请提供本轮投递档位，按优先顺序排列。")
        priority = {"tiers": tiers, "keywords": ordered_names(spec.get("keywords"), "keywords")}
        # Leave omitted fields absent so reloading an existing round file can
        # still match its pre-upgrade checkpoint exactly.
        if "source_strategy" in spec:
            if spec["source_strategy"] not in ("adaptive", "fixed"):
                raise ValueError("source_strategy 须为 adaptive 或 fixed。")
            priority["source_strategy"] = spec["source_strategy"]
        if "include_recommendation" in spec:
            if type(spec["include_recommendation"]) is not bool:
                raise ValueError("include_recommendation 须为布尔值。")
            priority["include_recommendation"] = spec["include_recommendation"]
        if (priority.get("source_strategy") == "fixed" and priority.get("include_recommendation") is False
                and not priority["keywords"]):
            raise ValueError("固定清单至少需要一个关键词或推荐页。")
        result["cross_page_priority"] = priority
    return result


def _unique_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError(f"本轮计划含重复字段：{key}。")
        result[key] = value
    return result


def load_round_plan(path):
    if path is None:
        return {}
    try:
        data = Path(path).expanduser().read_text(encoding="utf-8-sig")
        return validate_round_plan(json.loads(data, object_pairs_hook=_unique_object))
    except (OSError, ValueError) as exc:
        raise ValueError(f"无法使用本轮计划 {path}：{exc}") from exc


def configure_round(args):
    """Validate initialization arguments before any browser or contact action."""
    path = getattr(args, "round_plan", None)
    if path is None:
        return {}
    if args.step != "init":
        raise ValueError("--round-plan 用于 init；续跑从断点读取已确认的本轮计划。")
    plan = load_round_plan(path)
    if "cross_page_priority" in plan:
        goal = getattr(args, "additional", None)
        if type(goal) is not int or goal <= 0:
            raise ValueError("跨页分档执行需要 --additional 指定本轮新增确认送达目标。")
    if plan.get("cross_page_priority") or plan.get("immediate_categories"):
        if getattr(args, "screening_mode", None) == "card_first":
            raise ValueError("跨页分档或即时投递需要逐个读取完整 JD，请使用 full_jd_first。")
        args.screening_mode = "full_jd_first"
    return plan
