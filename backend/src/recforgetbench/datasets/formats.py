"""数据接入与管理：文件解析、字段标准化与导出，采用 RecBole atomic 类型约定。"""

import csv
import io
import math
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, TextIO
from urllib.parse import unquote, urlparse
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from ._types import JsonObject, Record
from .errors import DatasetError, require
from .storage import canonical, checksum, file_checksum

TYPES = {"token", "float", "token_seq", "float_seq"}
DESCRIPTIONS = {
    "interaction_id": "稳定事件标识；缺省时由文件校验值与源行位置生成",
    "user_id": "公开用户标识，必需，按字符串保留",
    "item_id": "公开商品标识，必需，按字符串保留",
    "timestamp": "UTC Unix 秒；序列用途需时间或可靠 event_order",
    "event_order": "数据源提供的可靠数值事件顺序，不能由文件行号冒充",
    "sequence_id": "原数据已有的会话标识，可选",
    "rating": "原始评分，可选，不解释为点击",
}


# 数据接入与管理：文件接入与预览
def local_file(file_ref: Any) -> Path:
    if hasattr(file_ref, "model_dump"):
        file_ref = file_ref.model_dump()
    require(
        isinstance(file_ref, dict) and isinstance(file_ref.get("uri"), str),
        "file_ref.uri 必须是本地文件路径",
        "file_ref",
    )
    uri = file_ref["uri"]
    parsed = urlparse(uri)
    require(
        parsed.scheme in ("", "file") and parsed.netloc in ("", "localhost"),
        "仅支持本地文件引用",
        "file_ref.uri",
    )
    path = Path(unquote(parsed.path) if parsed.scheme else uri).expanduser().resolve()
    require(path.is_file(), "输入文件不存在", "file_ref.uri", "NOT_FOUND")
    return path


def read_table(
    file_ref: Any, options: JsonObject | None = None, preview: bool = False
) -> JsonObject:
    options = {} if options is None else options
    require(isinstance(options, dict), "解析选项必须为对象", "options")
    if hasattr(file_ref, "model_dump"):
        file_ref = file_ref.model_dump()
    path = local_file(file_ref)
    fmt = file_ref.get("format") or path.suffix.lstrip(".")
    require(isinstance(fmt, str), "文件格式必须为字符串", "format")
    fmt = fmt.lower()
    require(fmt in {"csv", "tsv", "inter"}, "仅支持 csv、tsv、inter", "format")
    delimiter = options.get("delimiter", "," if fmt == "csv" else "\t")
    require(isinstance(delimiter, str) and len(delimiter) == 1, "分隔符必须是一个字符", "delimiter")
    raw = None if preview else path.read_bytes()
    fingerprint = file_checksum(path) if raw is None else checksum(raw)
    require(
        not file_ref.get("checksum") or file_ref["checksum"] == fingerprint,
        "文件校验值与引用不一致",
        "file_ref.checksum",
        "DATA_INCOMPATIBLE",
    )
    encoding = options.get("encoding", "utf-8-sig")
    require(isinstance(encoding, str) and encoding, "编码必须为非空字符串", "encoding")
    require(type(options.get("has_header", True)) is bool, "has_header 必须为布尔值", "has_header")
    require(
        isinstance(options.get("seq_separator", " "), str) and options.get("seq_separator", " "),
        "序列分隔符不能为空",
        "seq_separator",
    )
    try:
        stream = (
            path.open("r", encoding=encoding, newline="")
            if raw is None
            else io.StringIO(raw.decode(encoding), newline="")
        )
        with stream:
            parsed = _table_records(stream, fmt, delimiter, options, preview)
    except (LookupError, UnicodeError) as error:
        raise DatasetError("INVALID_ARGUMENT", "编码无法解析文件", "encoding") from error
    return {"path": path, "raw": raw, "checksum": fingerprint, "format": fmt, **parsed}


def _table_records(
    stream: TextIO, fmt: str, delimiter: str, options: JsonObject, preview: bool
) -> JsonObject:
    reader = csv.reader(stream, delimiter=delimiter, strict=True)
    issues, records = [], []
    try:
        header = next(reader)
        if options.get("has_header", True) is False:
            fields = options.get("fieldnames")
            if (
                not isinstance(fields, list)
                or len(fields) != len(header)
                or not all(isinstance(f, str) and f for f in fields)
            ):
                raise DatasetError(
                    "INVALID_ARGUMENT", "无表头文件必须提供匹配的字段名列表", "fieldnames"
                )
            stream.seek(0)
            reader = csv.reader(stream, delimiter=delimiter, strict=True)
            header = fields
        require(header and all(header), "表头为空或包含空字段", "header")
        columns, types = [], {}
        for entry in header:
            if fmt == "inter":
                require(":" in entry, "inter 表头必须使用 字段:类型", "header")
                name, kind = entry.rsplit(":", 1)
                require(kind in TYPES and name, "不支持的 atomic 字段类型", "header")
            else:
                name, kind = entry, "token"
            columns.append(name)
            types[name] = kind
        require(len(set(columns)) == len(columns), "表头字段重复", "header")
        while True:
            start_line = reader.line_num + 1
            try:
                row = next(reader)
            except StopIteration:
                break
            if not row:
                continue
            if len(row) != len(columns):
                issues.append(
                    {"code": "ROW_WIDTH", "message": "字段数量与表头不符", "row": start_line}
                )
            else:
                records.append((start_line, dict(zip(columns, row))))
            if preview and len(records) + len(issues) >= 10:
                break
    except StopIteration as error:
        raise DatasetError("INVALID_ARGUMENT", "文件为空", "file_ref") from error
    except csv.Error as error:
        raise DatasetError(
            "INVALID_ARGUMENT",
            "文件结构无法解析",
            "file_ref",
            {"line": reader.line_num, "reason": str(error)},
        ) from error
    return {"fields": columns, "types": types, "records": records, "issues": issues}


# 数据接入与管理：字段映射与标准化
def finite_number(value: Any, field: str) -> float:
    try:
        require(not isinstance(value, bool), "数值不能为布尔值", field)
        number = float(value)
        require(math.isfinite(number), "数值必须有限", field)
        return number
    except (ValueError, TypeError) as error:
        raise DatasetError("INVALID_ARGUMENT", "字段不是有效数值", field) from error


def timestamp(value: Any, options: JsonObject) -> float:
    unit = options.get("timestamp_unit", "s")
    require(
        unit in {"s", "ms", "us", "ns", "iso", "datetime"}, "不支持的时间单位", "timestamp_unit"
    )
    if unit in {"s", "ms", "us", "ns"}:
        return finite_number(value, "timestamp") / {"s": 1, "ms": 1e3, "us": 1e6, "ns": 1e9}[unit]
    try:
        dt = (
            datetime.strptime(str(value), options["timestamp_format"])
            if options.get("timestamp_format")
            else datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        )
        if dt.tzinfo is None:
            require(
                bool(options.get("source_timezone")),
                "无时区时间需声明 source_timezone",
                "source_timezone",
            )
            zone = ZoneInfo(options["source_timezone"])
            first, second = dt.replace(tzinfo=zone, fold=0), dt.replace(tzinfo=zone, fold=1)
            require(
                first.utcoffset() == second.utcoffset(), "夏令时歧义时间需提供时区偏移", "timestamp"
            )
            require(
                first.astimezone(timezone.utc).astimezone(zone).replace(tzinfo=None) == dt,
                "该本地时间不存在",
                "timestamp",
            )
            dt = first
        return dt.timestamp()
    except (ValueError, KeyError, ZoneInfoNotFoundError) as error:
        raise DatasetError("INVALID_ARGUMENT", "时间格式或源时区无效", "timestamp") from error


def normalize(
    row: Record,
    mapping: dict[str, str],
    types: dict[str, str],
    options: JsonObject,
    generated_id: str,
) -> Record:
    result = {}
    for source, target in mapping.items():
        value = row[source]
        if value == "":
            result[target] = None
        elif target == "timestamp":
            result[target] = timestamp(value, options)
        elif target in {"rating", "event_order"} or types[source] == "float":
            result[target] = finite_number(value, target)
        elif types[source].endswith("_seq"):
            values = value.split(options.get("seq_separator", " "))
            result[target] = (
                [finite_number(v, target) for v in values if v]
                if types[source] == "float_seq"
                else [v for v in values if v]
            )
        else:
            result[target] = value
    for key in ("user_id", "item_id"):
        require(
            isinstance(result.get(key), str) and result[key].strip(), "用户与商品标识不能为空", key
        )
    if "interaction_id" not in mapping.values():
        result["interaction_id"] = generated_id
    require(
        isinstance(result.get("interaction_id"), str) and result["interaction_id"].strip(),
        "记录标识不能为空",
        "interaction_id",
    )
    if "sequence_id" in result and result["sequence_id"] is not None:
        require(
            isinstance(result["sequence_id"], str) and result["sequence_id"].strip(),
            "会话标识必须为非空字符串",
            "sequence_id",
        )
    if options.get("sequence_required"):
        require(
            result.get("timestamp") is not None or result.get("event_order") is not None,
            "序列用途需要时间或可靠事件顺序",
            "timestamp",
        )
    return result


# 数据接入与管理：标准数据导出
def encode_table(
    rows: list[Record], fields: list[str], fmt: str, types: dict[str, str] | None = None
) -> bytes:
    require(fmt in {"csv", "tsv", "inter"}, "不支持的导出格式", "format")
    stream = io.StringIO(newline="")
    writer = csv.writer(stream, delimiter="," if fmt == "csv" else "\t")
    inferred = types or {}
    header = []
    for field in fields:
        kind = inferred.get(
            field, "float" if field in {"timestamp", "event_order", "rating"} else "token"
        )
        header.append(field + ":" + kind if fmt == "inter" else field)
    writer.writerow(header)
    for row in rows:
        values = []
        for field in fields:
            value = row.get(field)
            if isinstance(value, list):
                value = " ".join(map(str, value))
            elif isinstance(value, dict):
                value = canonical(value)
            values.append("" if value is None else value)
        writer.writerow(values)
    return stream.getvalue().encode("utf-8")
