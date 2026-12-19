"""Read caller-supplied page filters and priority tiers for a single run."""
import json
import math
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


def recommendation_keys(scope):
    """Stable logical sources. The first recommendation keeps the legacy empty key."""
    scope = scope.get("cross_page_priority", scope)
    if not scope.get("include_recommendation", True):
        return []
    count = scope.get("recommendation_source_count", scope.get("recommendation_pages", 1))
    return ["", *(f"@recommend/{n}" for n in range(2, count + 1))]


def recommendation_replacement_limit(scope, target=None):
    if not scope.get("recommendation_only"):
        return 0
    return scope.get("recommendation_replacement_limit", max(scope.get("recommendation_pages", 1), target or 0))


def recommendation_replacements_left(scope, target=None):
    return max(0, recommendation_replacement_limit(scope, target) - recommendation_replacements_used(scope))


def recommendation_replacements_used(scope):
    initial = scope.get("recommendation_pages", 1)
    return scope.get("recommendation_source_count", initial) - initial + scope.get("prior_recommendation_replacements", 0)


def reserve_recommendation(scope, target=None):
    """Allocate a durable distinct source key inside the coordinator's checkpoint lock."""
    if not recommendation_replacements_left(scope, target):
        return None
    count = scope.get("recommendation_source_count", scope.get("recommendation_pages", 1)) + 1
    scope["recommendation_source_count"] = count
    return f"@recommend/{count}"


def source_query(source_key, scope):
    """Translate a planned source to its browser query only at the browser boundary."""
    if not source_key:
        return None
    scope = scope.get("cross_page_priority", scope)
    # A reader receives the immutable round plan. Only a recommendation-only
    # plan reserves subsequent source IDs; mixed plans may use them as literal queries.
    if scope.get("recommendation_only") and re.fullmatch(r"@recommend/(?:[2-9]|[1-9][0-9]+)", source_key):
        return None
    return None if source_key in recommendation_keys(scope) else source_key


def source_label(source_key, scope):
    keys = recommendation_keys(scope)
    key = source_key or ""
    return f"推荐页 {keys.index(key) + 1}" if key in keys else key or "推荐页"


def _recommendation_options(spec, priority, pages):
    only = spec.get("recommendation_only", False)
    if type(only) is not bool:
        raise ValueError("recommendation_only 须为布尔值。")
    if only and priority["keywords"]:
        raise ValueError("仅推荐轮次不能同时指定搜索关键词。")
    if only and any(key in spec for key in ("switch_after_no_new_top", "switch_when", "switch_count_basis")):
        raise ValueError("仅推荐轮次没有可切换的搜索词。")
    if only or "recommendation_pages" in spec:
        count = spec.get("recommendation_pages", pages)
        if type(count) is not int or not 1 <= count <= pages or (only and count != pages):
            raise ValueError("推荐页数须是并行页面数以内的正整数。仅推荐时每路对应一个推荐页。")
        if spec.get("include_recommendation") is False:
            raise ValueError("推荐页计划与 include_recommendation=false 相冲突。")
        priority["recommendation_pages"] = count
        if set(priority["keywords"]).intersection(recommendation_keys(priority)):
            raise ValueError("搜索词与本轮推荐页标识重名，请更换该词。")
    if only:
        priority["recommendation_only"] = True
    if "recommendation_replacement_limit" in spec:
        limit = spec["recommendation_replacement_limit"]
        if not only or type(limit) is not int or limit < 0:
            raise ValueError("recommendation_replacement_limit 仅用于仅推荐轮次，须为非负整数。")
        priority["recommendation_replacement_limit"] = limit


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


def internship_pay_filter(value):
    """Identify the verified source option the caller explicitly accepts for ambiguous job text."""
    _fields(value, ("group", "value"), "internship_pay_filter")
    group, option = (_text(value.get(k), k) for k in ("group", "value"))
    if not re.fullmatch(r"(?:实习(?:生|岗位|岗)?|intern(?:ship)?s?)", option, re.I):
        raise ValueError("internship_pay_filter 须明确指向招聘实习岗位的选项。")
    return {"group": group, "value": option}


def _discovery_policy(spec, tiers):
    result = {}
    if "switch_after_no_new_top" in spec:
        count = spec["switch_after_no_new_top"]
        if type(count) is not int or count < 1 or "switch_when" in spec:
            raise ValueError("换词条件须为一种明确条件；连续未新增首档的岗位数须为正整数。")
        result["switch_after_no_new_top"] = count
    if "switch_count_basis" in spec:
        if "switch_after_no_new_top" not in result or spec["switch_count_basis"] not in ("screened", "full_jd"):
            raise ValueError("数值换词条件的 switch_count_basis 应为 screened 或 full_jd。")
        result["switch_count_basis"] = spec["switch_count_basis"]
    if "switch_when" in spec:
        result["switch_when"] = _text(spec["switch_when"], "本轮换词条件")
    if "start_delivery_when" in spec:
        data = spec["start_delivery_when"]
        _fields(data, ("top_ready_count", "top_ready_percent", "condition", "fill_tiers"), "提前转投条件")
        thresholds = set(data) - {"fill_tiers"}
        if len(thresholds) != 1:
            raise ValueError("转投须指定一种本轮要求的条件。")
        rule = dict(data)
        if "condition" in data:
            rule["condition"] = _text(data["condition"], "转投条件")
        if "top_ready_count" in data and (type(data["top_ready_count"]) is not int or data["top_ready_count"] < 1):
            raise ValueError("可投首档岗位数须为正整数。")
        if "top_ready_percent" in data and (type(data["top_ready_percent"]) not in (float, int) or
                                             not 0 < data["top_ready_percent"] <= 100):
            raise ValueError("可投首档占本轮目标的百分数须大于零且不大于一百。")
        if "fill_tiers" in data:
            fill = ordered_names(data["fill_tiers"], "fill_tiers")
            if fill != [t for t in tiers[1:] if t in fill]:
                raise ValueError("提前补足档位须按已声明的后续档位顺序排列。")
            rule["fill_tiers"] = fill
        result["start_delivery_when"] = rule
    if result and spec.get("source_strategy") == "fixed":
        raise ValueError("本轮换词或提前转投条件使用自适应来源调度。")
    return result


def _delivery_policy(spec, tiers):
    def members(values, name):
        names = ordered_names(values, name)
        if not names or any(name not in tiers for name in names):
            raise ValueError(f"{name} 须使用本轮声明的一个或多个档位。")
        return [name for name in tiers if name in names]

    policy = {}
    if "immediate_tiers" in spec:
        policy["immediate_tiers"] = members(spec["immediate_tiers"], "immediate_tiers")
    if "static_quota" in spec:
        if "confirmed_share" in spec:
            raise ValueError("static_quota 不与 confirmed_share 同用。")
        data = spec["static_quota"]
        _fields(data, ("target", "protected_tiers", "protected_min", "tier_caps", "carry_from_round"), "静态配额")
        target, minimum = data.get("target"), data.get("protected_min")
        if type(target) is not int or target <= 0 or type(minimum) is not int or not 1 <= minimum <= target:
            raise ValueError("静态目标和保留数须为正整数，且保留数不得超过目标。")
        group = members(data.get("protected_tiers"), "static_quota.protected_tiers")
        caps = data.get("tier_caps", {})
        _fields(caps, tiers, "逐档静态上限")
        if any(type(v) is not int or not 0 <= v <= target for v in caps.values()):
            raise ValueError("逐档上限必须为 0 至静态目标的整数。")
        room = sum(caps.get(t, target) for t in group)
        if room < minimum or sum(caps.get(t, target) for t in tiers) < target:
            raise ValueError("逐档上限与静态目标或保留数冲突。")
        fixed = dict(target=target, protected_tiers=group, protected_min=minimum, tier_caps=caps)
        if "carry_from_round" in data:
            prior = data["carry_from_round"]
            if not isinstance(prior, str) or not re.fullmatch(r"[a-f0-9]{32}", prior):
                raise ValueError("carry_from_round 必须是直接前一轮的原生轮次 ID。")
            fixed["carry_from_round"] = prior
        policy["static_quota"] = fixed
    if "confirmed_share" in spec:
        share = spec["confirmed_share"]
        _fields(share, ("tiers", "gt_percent"), "本轮确认送达占比")
        percent = share.get("gt_percent")
        if type(percent) not in (int, float) or not 0 <= percent < 100:
            raise ValueError("严格超过的百分比须在 0（含）到 100（不含）之间。")
        policy["confirmed_share"] = {"tiers": members(share.get("tiers"), "confirmed_share.tiers"),
                                     "gt_percent": percent}
    return policy


def validate_round_plan(value):
    """Return a plain JSON snapshot suitable for persisting with the checkpoint."""
    _fields(value, ("page_filters", "internship_pay_filter", "cross_page_priority", "immediate_categories", "card_exclusions", "review_criteria", "parallel_pages", "subagent_count", "execution_owner"), "本轮计划")
    result = {}
    native = "subagent_count" in value
    if "execution_owner" in value:
        if value["execution_owner"] not in ("native_executor", "operational_executor") or not native:
            raise ValueError("execution_owner 需原生找岗工单，取 native_executor 或 operational_executor。")
        result["execution_owner"] = value["execution_owner"]
    if native:
        count = value["subagent_count"]
        if type(count) is not int or count < 1:
            raise ValueError("subagent_count 须为本轮真实分身数，必须是正整数。")
        if "parallel_pages" in value and value["parallel_pages"] != count:
            raise ValueError("分身和页面须一一对应，请使用相同的 subagent_count 和 parallel_pages。")
        result["subagent_count"] = count
    pages = value.get("parallel_pages", value.get("subagent_count", 1))
    if type(pages) is not int or pages < 1:
        raise ValueError("parallel_pages 须为本轮同时使用的页面数，必须是正整数。")
    coordinated = native or pages > 1
    if coordinated:
        result["parallel_pages"] = pages
    if "review_criteria" in value:
        criteria = value["review_criteria"]
        if not isinstance(criteria, str) or not criteria.strip():
            raise ValueError("review_criteria 须为本轮筛选与分档要求的非空文本。")
        result["review_criteria"] = criteria
    if "card_exclusions" in value:
        items = value["card_exclusions"]
        if not isinstance(items, list):
            raise ValueError("card_exclusions 须为本轮明确授权的名片排除条件数组。")
        rules = []
        for item in items:
            _fields(item, ("reason", "equals_any", "monthly_max_below_k"), "名片排除规则")
            rule = {"reason": _text(item.get("reason"), "名片排除依据")}
            if "equals_any" in item:
                fields = item["equals_any"]
                _fields(fields, ("company", "city", "industry", "stage", "scale", "degree", "experience"), "名片精确字段")
                rule["equals_any"] = {field: ordered_names(values, field) for field, values in fields.items()}
                if not fields or not all(rule["equals_any"].values()):
                    raise ValueError("每个名片精确条件须明确列出至少一个完整值。")
            if "monthly_max_below_k" in item:
                threshold = item["monthly_max_below_k"]
                if type(threshold) not in (int, float) or threshold <= 0 or (isinstance(threshold, float) and not math.isfinite(threshold)):
                    raise ValueError("monthly_max_below_k 须为正的有限数，单位为千元/月。")
                rule["monthly_max_below_k"] = threshold
            if len(rule) == 1:
                raise ValueError("名片排除规则缺少可验证的条件。")
            rules.append(rule)
        if rules:
            result["card_exclusions"] = rules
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
    if "internship_pay_filter" in value:
        condition = internship_pay_filter(value["internship_pay_filter"])
        if not any(all(item[k] == v for k, v in condition.items()) for items in result.get("page_filters", {}).values()
                   for item in items):
            raise ValueError("internship_pay_filter 必须对应本轮页面实际要求核验的一项实习筛选。")
        result["internship_pay_filter"] = condition
    if "cross_page_priority" in value or coordinated:
        spec = value.get("cross_page_priority", {})
        _fields(spec, ("tiers", "keywords", "source_strategy", "include_recommendation", "switch_after_no_new_top",
                       "switch_count_basis", "switch_when", "start_delivery_when", "recommendation_only",
                       "recommendation_pages", "recommendation_replacement_limit", "immediate_tiers", "confirmed_share", "static_quota"),
                "cross_page_priority")
        implicit_sources = coordinated or spec.get("recommendation_only") is True
        tiers = ordered_names(spec.get("tiers", ["默认"] if implicit_sources else None), "tiers")
        if not tiers:
            raise ValueError("请提供本轮投递档位，按优先顺序排列。")
        priority = {"tiers": tiers, "keywords": ordered_names(spec.get("keywords", [] if implicit_sources else None), "keywords")}
        _recommendation_options(spec, priority, pages)
        if "recommendation_pages" in priority and not result.get("page_filters", {}).get("recommend"):
            raise ValueError("请在 page_filters.recommend 列出本轮各推荐页须核实的筛选条件。")
        priority.update(_discovery_policy(spec, tiers))
        priority.update(_delivery_policy(spec, tiers))
        if "static_quota" in priority and result.get("execution_owner") not in {"native_executor", "operational_executor"}:
            raise ValueError("固定配额需要本轮的单一执行者以在发送前再次核对。")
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
        if native and priority.get("source_strategy") == "fixed" and (
                len(priority["keywords"]) + len(recommendation_keys(priority)) < pages):
            raise ValueError("固定计划须提供足够的不同来源，供每个分身绑定一个页面。")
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
        quota = plan["cross_page_priority"].get("static_quota")
        if quota and ("carry_from_round" not in quota and quota["target"] != goal or
                      "carry_from_round" in quota and quota["target"] <= goal):
            raise ValueError("新增目标必须等于静态目标减去前轮确证数。")
    return plan
