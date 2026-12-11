"""数据处理：统计与排序、数据清洗和固定划分。"""

import math
import random
from collections import Counter, defaultdict
from typing import Any, cast

from ._types import JsonObject, Record
from .errors import DatasetError, require
from .formats import finite_number
from .storage import canonical, digest


# 数据接入与管理：字段、事件排序与统计
def fields_list(value: Any, field: str, allow_empty: bool = False) -> list[str]:
    if value is None and allow_empty:
        return []
    result = [value] if isinstance(value, str) else value
    require(
        isinstance(result, list)
        and (result or allow_empty)
        and all(isinstance(v, str) and v for v in result)
        and len(result) == len(set(result)),
        "需要非空且不重复的字段列表",
        field,
    )
    return cast(list[str], result)


def ordered(rows: list[Record], sort_by: Any) -> list[Record]:
    fields = fields_list(sort_by, "sort_by")
    require(
        set(fields) <= {"timestamp", "event_order"},
        "排序只能使用时间或源事件顺序，不能用商品或记录编号消除时间歧义",
        "sort_by",
        "ORDER_UNDEFINED",
    )
    keys = []
    for row in rows:
        require(
            all(row.get(f) is not None for f in fields),
            "记录缺少排序字段",
            "sort_by",
            "ORDER_UNDEFINED",
            {"interaction_id": row["interaction_id"]},
        )
        key = tuple(row[f] for f in fields)
        require(
            all(
                isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v)
                for v in key
            ),
            "事件排序值必须是有限数值",
            "sort_by",
            "ORDER_UNDEFINED",
        )
        keys.append(key)
    require(
        len({canonical(k) for k in keys}) == len(keys),
        "事件时间及顺序有歧义，需要数据源提供可靠的次序",
        "sort_by",
        "ORDER_UNDEFINED",
    )
    try:
        return [row for _, row in sorted(zip(keys, rows), key=lambda pair: pair[0])]
    except TypeError as error:
        raise DatasetError("ORDER_UNDEFINED", "排序字段类型不一致", "sort_by") from error


def history_order(rows: list[Record]) -> tuple[list[Record], list[str]]:
    if not rows:
        return [], []
    if all(row.get("timestamp") is not None for row in rows):
        fields = ["timestamp"]
        if len({row["timestamp"] for row in rows}) != len(rows):
            fields.append("event_order")
    else:
        fields = ["event_order"]
    return ordered(rows, fields), fields


# 数据统计与样例查看：计算用户、商品、交互及历史长度统计。
def statistics(
    rows: list[Record], attributes: JsonObject | None = None, group_by: list[str] | None = None
) -> JsonObject:
    fields = sorted({f for r in rows for f in r})
    users = Counter(r["user_id"] for r in rows)
    result: JsonObject = {
        "users": len(users),
        "items": len({r["item_id"] for r in rows}),
        "interactions": len(rows),
        "missing": {f: sum(r.get(f) is None for r in rows) for f in fields},
    }
    if any(r.get("timestamp") is not None or r.get("event_order") is not None for r in rows):
        groups = list(group_by or ["user_id"])
        has_sessions = any(r.get("sequence_id") is not None for r in rows)
        if has_sessions and "sequence_id" not in groups:
            groups.append("sequence_id")
        counts = Counter(canonical([r.get(f) for f in groups]) for r in rows)
        lengths = list(counts.values())
        result.update(
            {
                "groups": len(counts),
                "history_group_by": groups,
                "history_lengths": {
                    "min": min(lengths, default=0),
                    "max": max(lengths, default=0),
                    "mean": sum(lengths) / len(lengths) if lengths else 0,
                },
            }
        )
        if has_sessions:
            result["sequences"] = len(counts)
    if attributes is not None:
        result["attribute_rows"] = {k: len(v) for k, v in attributes.items()}
    return result


# 数据清洗：质量检查与清洗规则执行
# 数据质量检查
def quality(rows: list[Record], checks: JsonObject | None = None) -> JsonObject:
    if checks is None:
        checks = {
            "missing": True,
            "format": True,
            "duplicates": True,
            "outliers": {},
            "frequency": True,
        }
    require(isinstance(checks, dict), "checks 必须为对象", "checks")
    require(
        not set(checks) - {"missing", "format", "duplicates", "outliers", "frequency"},
        "包含未知检查项",
        "checks",
    )
    for switch in ("missing", "format", "frequency"):
        require(type(checks.get(switch, False)) is bool, "检查开关必须为布尔值", switch)
    available_fields = {f for row in rows for f in row}
    require(isinstance(checks.get("outliers", {}), dict), "异常检查需为字段阈值对象", "outliers")
    outliers: dict[str, JsonObject] = {}
    for field, bounds in checks.get("outliers", {}).items():
        require(
            field in available_fields
            and isinstance(bounds, dict)
            and bool(bounds)
            and not set(bounds) - {"min", "max"},
            "异常字段或阈值配置无效",
            "outliers",
        )
        bounds = {k: finite_number(v, field) for k, v in bounds.items()}
        require(
            "min" not in bounds or "max" not in bounds or bounds["min"] <= bounds["max"],
            "异常阈值上下界颠倒",
            "outliers",
        )
        outliers[field] = bounds
    duplicate_spec = checks.get("duplicates", False)
    require(
        type(duplicate_spec) is bool or isinstance(duplicate_spec, dict),
        "重复检查需为布尔值或 fields 配置",
        "duplicates",
    )
    duplicate_fields = sorted(available_fields - {"interaction_id"})
    if isinstance(duplicate_spec, dict):
        require(set(duplicate_spec) == {"fields"}, "重复检查必须显式指定 fields", "duplicates")
        duplicate_fields = fields_list(duplicate_spec["fields"], "duplicates.fields")
        require(
            set(duplicate_fields) <= available_fields,
            "重复检查引用了不存在的字段",
            "duplicates.fields",
        )
    issues = []
    for row in rows:
        for field, value in row.items():
            problem = None
            if checks.get("missing") and value is None:
                problem = "MISSING"
            if checks.get("format") and field in {"timestamp", "event_order", "rating"}:
                if value is not None and (
                    isinstance(value, bool)
                    or not isinstance(value, (int, float))
                    or not math.isfinite(value)
                ):
                    problem = "FORMAT"
            bounds = outliers.get(field)
            if bounds and value is not None:
                try:
                    number = finite_number(value, field)
                except DatasetError:
                    problem = "FORMAT"
                else:
                    if ("min" in bounds and number < bounds["min"]) or (
                        "max" in bounds and number > bounds["max"]
                    ):
                        problem = "OUTLIER"
            if problem:
                issues.append(
                    {
                        "code": problem,
                        "message": "数据质量检查发现问题",
                        "field": field,
                        "interaction_id": row["interaction_id"],
                    }
                )
    if duplicate_spec:
        fields = duplicate_fields
        seen = set()
        for row in rows:
            key = canonical([row.get(f) for f in fields])
            if key in seen:
                issues.append(
                    {
                        "code": "DUPLICATE_EVENT",
                        "message": "相同事件字段重复",
                        "interaction_id": row["interaction_id"],
                        "fields": fields,
                    }
                )
            seen.add(key)
    result: JsonObject = {
        "valid": not issues,
        "issues": issues,
        "counts": dict(Counter(i["code"] for i in issues)),
        "checks": checks,
    }
    if checks.get("frequency"):
        result["frequency"] = {f: dict(Counter(r[f] for r in rows)) for f in ("user_id", "item_id")}
    return result


# 清洗规则配置与执行：整理规则及默认值。
def cleaning_rules(rules: Any) -> list[JsonObject]:
    raw_steps = rules.get("steps") if isinstance(rules, dict) else rules
    require(
        isinstance(raw_steps, list) and all(isinstance(s, dict) for s in raw_steps),
        "rules 必须是规则列表或包含 steps 的对象",
        "rules",
    )
    if isinstance(rules, dict):
        require(set(rules) == {"steps"}, "清洗配置包含未知字段", "rules")
    steps = []
    for raw in cast(list[JsonObject], raw_steps):
        step = dict(raw)
        kind = step.get("type")
        if kind == "missing":
            step["fields"] = fields_list(step.get("fields"), "fields")
            step.setdefault("action", "drop")
        elif kind == "duplicates":
            step["fields"] = fields_list(step.get("fields"), "fields")
            step.setdefault("keep", "first")
        elif kind == "outliers":
            step.setdefault("action", "drop")
            for field in ("min", "max"):
                if field in step:
                    step[field] = finite_number(step[field], field)
        elif kind == "low_frequency":
            step["group_by"] = fields_list(step.get("group_by"), "group_by")
            step.setdefault("min_count", 0)
            step.setdefault("max_count", None)
            step.setdefault("mode", "once")
        steps.append(step)
    return steps


# 清洗规则配置与执行：处理缺失、重复、异常和低频数据。
def clean(rows: list[Record], rules: Any) -> tuple[list[Record], JsonObject]:
    steps = cleaning_rules(rules)
    current = [dict(r) for r in rows]
    available_fields = {f for r in rows for f in r}
    audit = []
    iterative = []
    for index, step in enumerate(steps):
        kind = cast(str, step.get("type"))
        allowed = {
            "missing": {"type", "fields", "action", "value"},
            "duplicates": {"type", "fields", "keep"},
            "outliers": {"type", "field", "min", "max", "action"},
            "low_frequency": {"type", "group_by", "min_count", "max_count", "mode"},
        }
        require(
            kind in allowed and not set(step) - allowed[kind], "未知清洗规则或规则字段", "rules"
        )
        raw_fields = step.get("fields", step.get("group_by", []))
        if isinstance(raw_fields, str):
            selected_fields: list[Any] = [raw_fields]
        elif isinstance(raw_fields, list):
            selected_fields = raw_fields
        else:
            raise DatasetError("INVALID_ARGUMENT", "字段配置必须为字符串或列表", "rules")
        if "field" in step:
            selected_fields = [*selected_fields, step["field"]]
        require(
            all(isinstance(f, str) and f in available_fields for f in selected_fields),
            "清洗规则引用了不存在的字段",
            "rules",
        )
        before = len(current)
        if kind == "missing":
            fields = fields_list(step.get("fields"), "fields")
            action = step.get("action", "drop")
            require(action in {"drop", "fill", "error"}, "不支持的缺失处理动作", "action")
            require("interaction_id" not in fields, "不可改写稳定记录标识", "fields")
            if action == "fill":
                require(
                    "value" in step and step["value"] is not None, "填充必须提供非空 value", "value"
                )
                require(
                    not {"user_id", "item_id", "sequence_id"} & set(fields),
                    "不允许填造用户、商品或会话标识",
                    "fields",
                )
            retained = []
            for row in current:
                missing = [f for f in fields if row.get(f) is None]
                require(
                    not missing or action != "error",
                    "记录存在缺失字段",
                    "rules",
                    details={"interaction_id": row["interaction_id"], "fields": missing},
                )
                if missing and action == "drop":
                    continue
                for field in missing:
                    row[field] = (
                        finite_number(step["value"], field)
                        if field in {"timestamp", "event_order", "rating"}
                        else step["value"]
                    )
                retained.append(row)
            current = retained
        elif kind == "duplicates":
            fields = fields_list(step.get("fields"), "fields")
            require(
                set(fields) - {"user_id", "item_id"}, "不能仅按用户商品组合删除重复行为", "fields"
            )
            keep = step.get("keep", "first")
            require(keep in {"first", "last", "none"}, "keep 需为 first/last/none", "keep")
            counts = Counter(canonical([r.get(f) for f in fields]) for r in current)
            seen, retained = set(), []
            for row in current if keep != "last" else reversed(current):
                key = canonical([row.get(f) for f in fields])
                if key not in seen and (keep != "none" or counts[key] == 1):
                    retained.append(row)
                seen.add(key)
            current = retained if keep != "last" else list(reversed(retained))
        elif kind == "outliers":
            field = cast(str, step.get("field"))
            action = step.get("action", "drop")
            require(
                isinstance(field, str)
                and field not in {"interaction_id", "user_id", "item_id", "sequence_id"},
                "异常值规则必须指定数值字段",
                "field",
            )
            require(action in {"drop", "clip", "error"}, "未知异常处理动作", "action")
            low = finite_number(step["min"], "min") if "min" in step else None
            high = finite_number(step["max"], "max") if "max" in step else None
            require(low is not None or high is not None, "必须提供异常阈值", "rules")
            require(low is None or high is None or low <= high, "上下界颠倒", "rules")
            retained = []
            for row in current:
                value = row.get(field)
                if value is not None:
                    value = finite_number(value, field)
                    bad = (low is not None and value < low) or (high is not None and value > high)
                    require(not bad or action != "error", "记录超出阈值", field)
                    if bad and action == "drop":
                        continue
                    if bad:
                        clipped = value
                        if low is not None:
                            clipped = max(low, clipped)
                        if high is not None:
                            clipped = min(high, clipped)
                        row[field] = clipped
                retained.append(row)
            current = retained
        else:
            mode = step.get("mode", "once")
            require(mode in {"once", "iterative"}, "频次规则 mode 无效", "mode")
            current = frequency_filter(current, step)
            if mode == "iterative":
                iterative.append(step)
                while True:
                    old_count = len(current)
                    for rule in iterative:
                        current = frequency_filter(current, rule)
                    if len(current) == old_count:
                        break
        audit.append({"step": index, "rule": step, "before": before, "after": len(current)})
    retained_ids = {r["interaction_id"] for r in current}
    return current, {
        "steps": audit,
        "before": len(rows),
        "after": len(current),
        "removed_ids": [
            r["interaction_id"] for r in rows if r["interaction_id"] not in retained_ids
        ],
    }


def frequency_filter(rows: list[Record], rule: JsonObject) -> list[Record]:
    fields = fields_list(rule.get("group_by"), "group_by")
    minimum, maximum = rule.get("min_count", 0), rule.get("max_count")
    require(
        type(minimum) is int
        and minimum >= 0
        and (maximum is None or (type(maximum) is int and maximum >= minimum)),
        "频次上下界无效",
        "min_count",
    )
    require(
        all(all(r.get(f) is not None for f in fields) for r in rows), "频次分组字段缺失", "group_by"
    )
    counts = Counter(canonical([r[f] for f in fields]) for r in rows)
    return [
        r
        for r in rows
        if counts[canonical([r[f] for f in fields])] >= minimum
        and (maximum is None or counts[canonical([r[f] for f in fields])] <= maximum)
    ]


# 数据划分：按比例或留出规则生成固定集合
def split_records(rows: list[Record], spec: JsonObject) -> tuple[dict[str, list[str]], JsonObject]:
    # 划分配置：检查方法、比例或留出条数、分组、顺序及种子。
    require(isinstance(spec, dict), "split_spec 必须为对象", "split_spec")
    require(
        not set(spec)
        - {
            "method",
            "group_by",
            "order",
            "sort_by",
            "ratios",
            "holdout",
            "seed",
            "short_group_policy",
        },
        "划分配置含未知字段",
        "split_spec",
    )
    spec = dict(spec)
    method, order = spec.get("method"), spec.get("order")
    seed, policy = spec.get("seed"), spec.setdefault("short_group_policy", "error")
    require(method in {"ratio", "leave_last"}, "未知划分方法", "method")
    require(order in {"random", "chronological"}, "未知排序方法", "order")
    require(type(seed) is int and seed >= 0, "seed 必须是非负整数", "seed")
    require(policy in {"error", "train_only", "exclude"}, "未知短组策略", "short_group_policy")
    group_fields = fields_list(spec.get("group_by"), "group_by", allow_empty=True)
    spec["group_by"] = group_fields or None
    if order == "chronological":
        spec["sort_by"] = fields_list(spec.get("sort_by"), "sort_by")
        require(
            set(spec["sort_by"]) <= {"timestamp", "event_order"},
            "时间划分需明确的事件排序字段",
            "sort_by",
            "ORDER_UNDEFINED",
        )
    else:
        spec.pop("sort_by", None)
    groups = defaultdict(list)
    for row in rows:
        require(all(row.get(f) is not None for f in group_fields), "分组字段缺失", "group_by")
        groups[canonical([row[f] for f in group_fields])].append(row)
    values: list[float] = []
    holdout: dict[str, int] = {}
    if method == "ratio":
        spec.pop("holdout", None)
        ratios: JsonObject = spec.get("ratios", {})
        require(
            isinstance(ratios, dict) and set(ratios) == {"train", "validation", "test"},
            "ratios 需包含 train/validation/test",
            "ratios",
        )
        values = [finite_number(ratios[k], k) for k in ("train", "validation", "test")]
        require(
            min(values) >= 0 and math.isclose(sum(values), 1, rel_tol=0, abs_tol=1e-9),
            "比例非负且总和为 1",
            "ratios",
        )
        spec["ratios"] = dict(zip(("train", "validation", "test"), values))
    else:
        spec.pop("ratios", None)
        require(order == "chronological", "leave_last 必须按时间顺序", "order")
        holdout = spec.get("holdout", {})
        require(
            isinstance(holdout, dict)
            and set(holdout) == {"validation", "test"}
            and all(type(v) is int and v >= 0 for v in holdout.values()),
            "holdout 需指定非负验证和测试条数",
            "holdout",
        )
    result: dict[str, list[str]] = {k: [] for k in ("train", "validation", "test", "excluded")}
    details = []
    # 划分执行：按分组顺序生成训练、验证和测试成员。
    for key, group in sorted(groups.items()):
        if order == "chronological":
            group = ordered(group, spec.get("sort_by"))
        else:
            group = sorted(group, key=lambda r: r["interaction_id"])
            random.Random(digest({"seed": seed, "group": key})).shuffle(group)
        size = len(group)
        if method == "ratio":
            validation, test = math.floor(size * values[1]), math.floor(size * values[2])
            counts = [size - validation - test, validation, test]
            short = any(v > 0 and n == 0 for v, n in zip(values, counts))
        else:
            counts = [size - sum(holdout.values()), holdout["validation"], holdout["test"]]
            short = counts[0] <= 0
        if short:
            require(
                policy != "error",
                "短记录组无法满足划分规则",
                "short_group_policy",
                details={"group": key, "size": size},
            )
            target = "train" if policy == "train_only" else "excluded"
            result[target].extend(r["interaction_id"] for r in group)
            details.append({"group": key, "size": size, "action": policy})
            continue
        a, b = counts[0], counts[0] + counts[1]
        for part, subset in zip(
            ("train", "validation", "test"), (group[:a], group[a:b], group[b:])
        ):
            result[part].extend(r["interaction_id"] for r in subset)
    all_ids = [i for subset in result.values() for i in subset]
    require(
        len(all_ids) == len(set(all_ids)) == len(rows)
        and set(all_ids) == {r["interaction_id"] for r in rows},
        "划分清单校验失败",
        code="DATA_INCOMPATIBLE",
    )
    empty_subsets = []
    for index, subset in enumerate(("train", "validation", "test")):
        if result[subset]:
            continue
        requested = (
            values[index] if method == "ratio" else (1 if subset == "train" else holdout[subset])
        )
        reason = (
            "输入版本没有交互"
            if not rows
            else "该集合的配置比例或留出条数为零"
            if requested == 0
            else "短记录组已按指定策略分配到训练集或排除"
            if details
            else "各分组向下取整后，该集合没有成员"
        )
        empty_subsets.append({"subset": subset, "count": 0, "reason": reason})
    return result, {
        "rules": spec,
        "counts": {k: len(v) for k, v in result.items()},
        "short_groups": details,
        "empty_subsets": empty_subsets,
        "partition_check": {
            "valid": True,
            "overlap_count": 0,
            "participating_count": len(rows) - len(result["excluded"]),
            "excluded_count": len(result["excluded"]),
        },
        "order_check": {
            "valid": True,
            "checked_groups": len(groups) if order == "chronological" else 0,
            "sort_by": spec.get("sort_by"),
        },
        "warnings": [f"{k} 集合为空" for k in ("train", "validation", "test") if not result[k]],
    }
