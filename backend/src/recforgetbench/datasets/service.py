"""数据集服务：数据接入与管理、数据清洗、数据划分。"""

import base64
import json
import sqlite3
import uuid
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from ._types import DatasetReference, FileReference, JsonObject, Record
from .amazon import AmazonBeautyMixin
from .errors import DatasetError, endpoint, require
from .formats import DESCRIPTIONS, encode_table, finite_number, local_file, normalize, read_table
from .processing import (
    clean,
    cleaning_rules,
    fields_list,
    history_order,
    quality,
    split_records,
    statistics,
)
from .storage import Storage, canonical, checksum, digest


# 公共支撑：版本引用与分页
def reference(value: Any) -> DatasetReference:
    if hasattr(value, "model_dump"):
        value = value.model_dump()
    require(isinstance(value, dict), "需要明确的数据版本引用", "dataset_ref")
    require(
        all(isinstance(value.get(k), str) and value[k].strip() for k in ("dataset_id", "version")),
        "dataset_id/version 不能为空",
        "dataset_ref",
    )
    return {k: value[k] for k in ("dataset_id", "version")}


def cursor_offset(cursor: str | None, signature: str, total: int) -> int:
    if cursor is None:
        return 0
    try:
        decoded = json.loads(base64.urlsafe_b64decode(cursor.encode()).decode())
        require(decoded["signature"] == signature, "游标与查询条件或快照不匹配", "cursor")
        offset = decoded["offset"]
        require(type(offset) is int and 0 <= offset <= total, "游标位置无效", "cursor")
        return offset
    except (ValueError, TypeError, KeyError, AttributeError, UnicodeError) as error:
        raise DatasetError("INVALID_ARGUMENT", "分页游标格式无效", "cursor") from error


def next_cursor(offset: int, total: int, signature: str) -> str | None:
    if offset >= total:
        return None
    return base64.urlsafe_b64encode(
        canonical({"signature": signature, "offset": offset}).encode()
    ).decode()


class DatasetService(AmazonBeautyMixin):
    # 公共支撑：持久化、版本与请求管理
    def __init__(self, storage_root: str | Path) -> None:
        self.store = Storage(storage_root)
        self._connection: sqlite3.Connection | None = None

    @property
    def db(self) -> sqlite3.Connection:
        connection = self._connection
        if connection is None:
            raise RuntimeError("数据库连接只能在公开接口的事务内使用")
        return connection

    @db.setter
    def db(self, connection: sqlite3.Connection | None) -> None:
        self._connection = connection

    def _put(self, kind: str, identity: str, value: Any) -> None:
        old = self.db.execute(
            "SELECT payload FROM objects WHERE kind=? AND id=?", (kind, identity)
        ).fetchone()
        payload = canonical(value)
        require(old is None or old[0] == payload, "对象编号已存在", code="CONFLICT")
        self.db.execute("INSERT OR IGNORE INTO objects VALUES (?,?,?)", (kind, identity, payload))

    def _get(self, kind: str, identity: str) -> JsonObject:
        require(isinstance(identity, str) and identity, "资源编号不能为空", "id")
        row = self.db.execute(
            "SELECT payload FROM objects WHERE kind=? AND id=?", (kind, identity)
        ).fetchone()
        if row is None:
            raise DatasetError("NOT_FOUND", "资源不存在", details={"type": kind, "id": identity})
        return json.loads(row[0])

    def _objects(self, kind: str) -> list[JsonObject]:
        return [
            json.loads(r[0])
            for r in self.db.execute(
                "SELECT payload FROM objects WHERE kind=? ORDER BY id", (kind,)
            )
        ]

    def _version(self, dataset_ref: Any) -> JsonObject:
        return self._get("version", digest(reference(dataset_ref)))

    def _rows(
        self, dataset_ref: Any, user_id: str | None = None, limit: int | None = None
    ) -> list[Record]:
        ref = reference(dataset_ref)
        self._version(ref)
        sql = "SELECT payload FROM records WHERE version_key=?"
        args: list[Any] = [digest(ref)]
        if user_id is not None:
            sql += " AND user_id=?"
            args.append(user_id)
        sql += " ORDER BY interaction_id"
        if limit is not None:
            sql += " LIMIT ?"
            args.append(limit)
        return [json.loads(r[0]) for r in self.db.execute(sql, args)]

    def _dependency(self, dataset_ref: Any, kind: str, owner: str) -> None:
        key = digest(reference(dataset_ref))
        self.db.execute("INSERT OR IGNORE INTO dependencies VALUES (?,?,?)", (key, kind, owner))

    def _replay(self, operation: str, key: str | None, value: Any) -> JsonObject | None:
        if key is None:
            return None
        require(isinstance(key, str) and key.strip(), "request_key 必须是非空字符串", "request_key")
        old = self.db.execute(
            "SELECT fingerprint,result FROM requests WHERE operation=? AND key=?", (operation, key)
        ).fetchone()
        if old:
            require(old[0] == digest(value), "相同请求键对应了不同输入", "request_key", "CONFLICT")
            return json.loads(old[1])
        return None

    def _remember(
        self, operation: str, key: str | None, value: Any, result: JsonObject
    ) -> JsonObject:
        if key is not None:
            self.db.execute(
                "INSERT INTO requests VALUES (?,?,?,?)",
                (operation, key, digest(value), canonical(result)),
            )
        return result

    def _page(
        self, items: list[Any], cursor: str | None, limit: int, context: JsonObject
    ) -> JsonObject:
        require(type(limit) is int and 1 <= limit <= 1000, "limit 必须为 1～1000", "limit")
        signature = digest({"context": context, "snapshot": digest(items), "limit": limit})
        offset = cursor_offset(cursor, signature, len(items))
        end = offset + limit
        return {
            "items": items[offset:end],
            "next_cursor": next_cursor(end, len(items), signature),
            "total": len(items),
        }

    def _query(self, query: Any, allowed: set[str]) -> JsonObject:
        query = {} if query is None else query
        require(
            isinstance(query, dict) and not set(query) - set(allowed), "查询包含未知字段", "query"
        )
        return query

    def _report(self, ref: DatasetReference, content: JsonObject) -> JsonObject:
        report_id = "quality-" + uuid.uuid4().hex
        report = {"report_id": report_id, "dataset_ref": ref, **content}
        report["details_ref"] = self.store.put_json("reports", report)
        self._put("report", report_id, report)
        return report

    # 数据版本管理：分配新版本编号。
    def _next_ref(self, dataset_id: str) -> DatasetReference:
        entry = self.db.execute(
            "SELECT payload FROM objects WHERE kind='counter' AND id=?", (dataset_id,)
        ).fetchone()
        number = json.loads(entry[0]) + 1 if entry else 1
        self.db.execute(
            "INSERT INTO objects VALUES ('counter',?,?) "
            "ON CONFLICT(kind,id) DO UPDATE SET payload=excluded.payload",
            (dataset_id, canonical(number)),
        )
        return {"dataset_id": dataset_id, "version": f"v{number}"}

    # 数据版本管理：保存标准记录、元数据及来源关系。
    def _save_version(
        self,
        ref: DatasetReference,
        rows: list[Record],
        metadata: JsonObject,
        attributes: JsonObject,
        field_types: dict[str, str],
        origins: list[JsonObject],
        parent: DatasetReference | None = None,
    ) -> JsonObject:
        key = digest(ref)
        require(
            not self.db.execute(
                "SELECT 1 FROM objects WHERE kind='version' AND id=?", (key,)
            ).fetchone(),
            "数据版本已存在",
            code="CONFLICT",
        )
        parent_info: JsonObject = self._version(parent) if parent else {}
        if parent:
            mappings = parent_info["id_mapping"]
            if parent_info.get("mapping_external"):
                metadata["mapping_external"] = True
            for field in (
                "attribute_backend",
                "attribute_version",
                "origin_backend",
                "origin_version",
                "original_files",
            ):
                if field in parent_info:
                    metadata[field] = parent_info[field]
        else:
            mappings = {}
            for field in ("user_id", "item_id"):
                tokens = sorted(
                    {r[field] for r in rows}
                    | set(attributes["users" if field == "user_id" else "items"])
                )
                mappings[field] = {
                    "padding_id": 0,
                    "id_to_token": [None, *tokens],
                    "token_to_id": {v: i + 1 for i, v in enumerate(tokens)},
                }
        mapping_ref = (
            parent_info["id_mapping_ref"]
            if metadata.get("mapping_external")
            else self.store.put_json("mappings", mappings)
        )
        standard = self.store.put_file(
            "records", encode_table(rows, list(field_types), "csv"), ".csv"
        )
        for row in rows:
            self.db.execute(
                "INSERT INTO records VALUES (?,?,?,?,?,?,?,?)",
                (
                    key,
                    row["interaction_id"],
                    row["user_id"],
                    row["item_id"],
                    row.get("sequence_id"),
                    row.get("timestamp"),
                    row.get("event_order"),
                    canonical(row),
                ),
            )
        info: JsonObject = {
            "dataset_ref": ref,
            "created_at": datetime.now(timezone.utc).isoformat(),
            "status": "ready",
            "parent": parent,
            "fields": field_types,
            "records_ref": standard,
            "origins_ref": parent_info["origins_ref"]
            if metadata.get("origin_backend") == "sqlite"
            else self.store.put_json("origins", origins),
            "statistics": statistics(rows, attributes, metadata.get("group_by")),
            "attributes": attributes,
            "id_mapping": mappings,
            "id_mapping_ref": mapping_ref,
            **metadata,
        }
        if metadata.get("attribute_backend") == "sqlite":
            info["statistics"]["attribute_rows"] = parent_info["statistics"]["attribute_rows"]
        info["metadata_ref"] = self.store.put_json("versions", info)
        self._put("version", key, info)
        if parent:
            self._dependency(parent, "derived_version", key)
        return info

    def _attribute_input(self, spec: Any, id_field: str) -> tuple[JsonObject, FileReference | None]:
        if spec is None:
            return {}, None
        if isinstance(spec, list):
            records, source = spec, None
        else:
            require(
                isinstance(spec, dict) and "file_ref" in spec,
                "属性表需要记录列表或 file_ref/mapping",
                id_field,
            )
            table = read_table(spec["file_ref"], spec.get("options"))
            require(not table["issues"], "属性表存在格式问题", id_field)
            mapping = spec.get("mapping", {f: f for f in table["fields"]})
            require(
                isinstance(mapping, dict)
                and id_field in mapping.values()
                and set(mapping) <= set(table["fields"])
                and len(set(mapping.values())) == len(mapping),
                "属性字段映射无效",
                id_field,
            )
            records = []
            for _, row in table["records"]:
                record = {}
                for src, dst in mapping.items():
                    value = row[src]
                    kind = table["types"][src]
                    if value == "":
                        record[dst] = None
                    elif kind == "float":
                        record[dst] = finite_number(value, dst)
                    elif kind.endswith("_seq"):
                        values = value.split((spec.get("options") or {}).get("seq_separator", " "))
                        record[dst] = (
                            [finite_number(v, dst) for v in values if v]
                            if kind == "float_seq"
                            else [v for v in values if v]
                        )
                    else:
                        record[dst] = value
                records.append(record)
            source = self.store.put_file("sources", table["raw"], "." + table["format"])
        result = {}
        for row in records:
            require(
                isinstance(row, dict)
                and isinstance(row.get(id_field), str)
                and row[id_field].strip(),
                "属性表缺少公开标识",
                id_field,
            )
            require(row[id_field] not in result, "属性标识重复", id_field)
            try:
                canonical(row)
            except (ValueError, TypeError) as error:
                raise DatasetError("INVALID_ARGUMENT", "属性必须可序列化且数值有限") from error
            result[row[id_field]] = row
        return result, source

    # 数据接入与管理：样板、预览、导入与版本查询
    # 格式说明与样板下载
    @endpoint
    def get_dataset_template(self, format: str, fields: Any = None) -> JsonObject:
        """接口：接收文件格式与字段配置，返回空样板文件和字段说明。"""
        if fields is None:
            fields = {
                "interaction_id": "token",
                "user_id": "token",
                "item_id": "token",
                "timestamp": "float",
            }
        elif isinstance(fields, list):
            fields = {
                f: "float" if f in {"timestamp", "event_order", "rating"} else "token"
                for f in fields
            }
        require(
            isinstance(fields, dict)
            and {"user_id", "item_id"} <= set(fields)
            and all(
                isinstance(k, str) and k and v in {"token", "float", "token_seq", "float_seq"}
                for k, v in fields.items()
            ),
            "字段说明必须包含用户、商品及合法类型",
            "fields",
        )
        file_ref = self.store.put_file(
            "templates", encode_table([], list(fields), format, fields), "." + format
        )
        return {
            "file_ref": file_ref,
            "fields": [
                {
                    "name": f,
                    "type": t,
                    "required": f in {"user_id", "item_id"},
                    "description": DESCRIPTIONS.get(f, "已有数据集的可选属性字段"),
                }
                for f, t in fields.items()
            ],
        }

    # 文件预览
    @endpoint
    def preview_dataset(self, file_ref: Any, options: JsonObject | None = None) -> JsonObject:
        """接口：接收本地文件与解析配置，返回表头、前十条记录和格式问题。"""
        table = read_table(file_ref, options, preview=True)
        return {
            "fields": table["fields"],
            "field_types": table["types"],
            "items": [r for _, r in table["records"]],
            "format": table["format"],
            "valid": not table["issues"],
            "issues": table["issues"],
            "checksum": table["checksum"],
        }

    # 字段映射与导入
    @endpoint
    def import_dataset(
        self,
        file_ref: Any,
        mapping: dict[str, str],
        options: JsonObject,
        request_key: str | None = None,
    ) -> JsonObject:
        """接口：接收文件、字段映射与接入配置，返回版本引用、统计和质量报告。"""
        require(isinstance(options, dict), "options 必须为对象", "options")
        allowed = {
            "name",
            "dataset_id",
            "source",
            "encoding",
            "delimiter",
            "has_header",
            "fieldnames",
            "timestamp_unit",
            "source_timezone",
            "timestamp_format",
            "invalid_row_policy",
            "seq_separator",
            "sequence_required",
            "items",
            "users",
            "group_by",
        }
        require(not set(options) - allowed, "导入选项包含未知字段", "options")
        require(
            isinstance(options.get("name"), str) and options["name"].strip(),
            "需要数据集名称",
            "name",
        )
        require(
            isinstance(options.get("source"), dict) and options["source"],
            "必须记录真实数据来源",
            "source",
        )
        require(
            type(options.get("sequence_required", False)) is bool,
            "sequence_required 必须为布尔值",
            "sequence_required",
        )
        table = read_table(file_ref, options)
        require(
            isinstance(mapping, dict)
            and mapping
            and set(mapping) <= set(table["fields"])
            and all(isinstance(v, str) and v and not v.startswith("_") for v in mapping.values())
            and len(mapping.values()) == len(set(mapping.values()))
            and {"user_id", "item_id"} <= set(mapping.values()),
            "字段映射无效",
            "mapping",
        )
        policy = options.get("invalid_row_policy", "error")
        require(
            policy in {"error", "skip"}, "invalid_row_policy 需为 error/skip", "invalid_row_policy"
        )
        items, item_source = self._attribute_input(options.get("items"), "item_id")
        users, user_source = self._attribute_input(options.get("users"), "user_id")
        normalized_options = {k: v for k, v in options.items() if k not in {"items", "users"}}
        normalized_options.setdefault("invalid_row_policy", "error")
        normalized_options.setdefault("timestamp_unit", "s")
        normalized_options.setdefault("source_timezone", "UTC")
        normalized_options.setdefault("encoding", "utf-8-sig")
        normalized_options.setdefault("delimiter", "," if table["format"] == "csv" else "\t")
        normalized_options.setdefault("has_header", True)
        normalized_options.setdefault("seq_separator", " ")
        normalized_options.setdefault("sequence_required", False)
        normalized_options["group_by"] = fields_list(
            normalized_options.get("group_by", "user_id"), "group_by"
        )
        signature = {
            "checksum": table["checksum"],
            "format": table["format"],
            "mapping": mapping,
            "options": normalized_options,
            "items": items,
            "users": users,
        }
        replay = self._replay("import_dataset", request_key, signature)
        if replay is not None:
            return replay
        identity = digest(signature)
        old = self.db.execute(
            "SELECT payload FROM objects WHERE kind='import' AND id=?", (identity,)
        ).fetchone()
        if old:
            return self._remember("import_dataset", request_key, signature, json.loads(old[0]))
        rows, origins, seen = [], [], set()
        issues = list(table["issues"])
        for line, raw in table["records"]:
            try:
                row = normalize(
                    raw,
                    mapping,
                    table["types"],
                    normalized_options,
                    "event-" + digest([table["checksum"], line]),
                )
                require(row["interaction_id"] not in seen, "interaction_id 重复", "interaction_id")
                seen.add(row["interaction_id"])
                rows.append(row)
                origins.append(
                    {
                        "interaction_id": row["interaction_id"],
                        "source_row": line,
                        "file_checksum": table["checksum"],
                        "raw": raw,
                    }
                )
            except DatasetError as error:
                issues.append(
                    {
                        "code": error.error["code"],
                        "message": error.error["message"],
                        "field": error.error["field"],
                        "row": line,
                    }
                )
        require(
            not issues or policy == "skip",
            "数据含非法记录，导入已回滚",
            "file_ref",
            details={"issues": issues},
        )
        require(bool(rows), "没有有效交互记录", "file_ref")
        dataset_id = options.get("dataset_id", "dataset-" + identity[:20])
        require(
            isinstance(dataset_id, str) and dataset_id.strip(), "dataset_id 不能为空", "dataset_id"
        )
        ref = self._next_ref(dataset_id)
        types = {
            dst: (
                "float"
                if dst in {"timestamp", "event_order", "rating"}
                else "token"
                if dst in {"interaction_id", "user_id", "item_id", "sequence_id"}
                else table["types"][src]
            )
            for src, dst in mapping.items()
        }
        types.setdefault("interaction_id", "token")
        group_by = fields_list(options.get("group_by", "user_id"), "group_by")
        require(
            "user_id" in group_by and set(group_by) <= set(types),
            "历史分组必须包含 user_id 且字段已映射",
            "group_by",
        )
        original = self.store.put_file("sources", table["raw"], "." + table["format"])
        info = self._save_version(
            ref,
            rows,
            {
                "name": options["name"],
                "source": options["source"],
                "original_ref": original,
                "mapping": mapping,
                "import_options": normalized_options,
                "group_by": group_by,
                "attribute_sources": {"items": item_source, "users": user_source},
                "import_fingerprint": identity,
            },
            {"items": items, "users": users},
            types,
            origins,
        )
        assessment = quality(rows)
        all_issues = issues + assessment["issues"]
        report = self._report(
            ref,
            {
                **assessment,
                "valid": not all_issues,
                "issues": all_issues,
                "invalid_rows": len(issues),
                "imported_rows": len(rows),
                "skipped_rows": len(issues),
                "counts": dict(Counter((i["code"] for i in all_issues))),
                "rules": normalized_options,
            },
        )
        result = {
            "dataset_ref": ref,
            "fields": info["fields"],
            "records_ref": info["records_ref"],
            "source": options["source"],
            "statistics": info["statistics"],
            "quality_report": report,
            "metadata_ref": info["metadata_ref"],
            "id_mapping_ref": info["id_mapping_ref"],
        }
        self._put("import", identity, result)
        return self._remember("import_dataset", request_key, signature, result)

    # 数据集搜索与详情：按条件搜索数据集。
    @endpoint
    def list_datasets(
        self, query: JsonObject | None = None, cursor: str | None = None, limit: int = 100
    ) -> JsonObject:
        """接口：按检索条件分页返回数据集列表及可用版本。"""
        query = self._query(query, {"keyword", "dataset_id", "status"})
        require(
            all(isinstance(v, str) for v in query.values()), "搜索条件的值必须是字符串", "query"
        )
        groups: dict[str, JsonObject] = {}
        searchable: dict[str, list[Any]] = {}
        for info in self._objects("version"):
            ref = info["dataset_ref"]
            entry = groups.setdefault(
                ref["dataset_id"],
                {
                    "dataset_id": ref["dataset_id"],
                    "name": info["name"],
                    "status": info["status"],
                    "versions": [],
                },
            )
            entry["versions"].append(ref["version"])
            searchable.setdefault(ref["dataset_id"], []).extend([info["name"], info["source"]])
            if ref["version"] == max(entry["versions"], key=lambda v: int(v[1:])):
                entry.update(name=info["name"], status=info["status"])
        items = []
        for identity, entry in sorted(groups.items()):
            if (
                query.get("keyword", "").casefold()
                not in canonical([entry, searchable[identity]]).casefold()
            ):
                continue
            if any(entry[k] != query[k] for k in ("dataset_id", "status") if k in query):
                continue
            entry["versions"].sort(key=lambda v: int(v[1:]))
            items.append(entry)
        return self._page(items, cursor, limit, {"method": "list_datasets", "query": query})

    # 数据版本管理：查询历史版本。
    @endpoint
    def list_dataset_versions(
        self, dataset_id: str, cursor: str | None = None, limit: int = 100
    ) -> JsonObject:
        """接口：按数据集编号分页返回版本、来源关系和处理摘要。"""
        require(isinstance(dataset_id, str) and dataset_id, "dataset_id 不能为空", "dataset_id")
        items: list[JsonObject] = [
            {k: v.get(k) for k in ("dataset_ref", "parent", "created_at", "rules", "statistics")}
            for v in self._objects("version")
            if v["dataset_ref"]["dataset_id"] == dataset_id
        ]
        require(bool(items), "数据集不存在", code="NOT_FOUND")
        items.sort(key=lambda v: int(v["dataset_ref"]["version"][1:]))
        return self._page(
            items, cursor, limit, {"method": "list_versions", "dataset_id": dataset_id}
        )

    # 数据集搜索与详情：读取指定版本的详情。
    @endpoint
    def get_dataset(self, dataset_ref: Any) -> JsonObject:
        """接口：按精确版本返回字段、来源、文件引用及前十条样例。"""
        info = dict(self._version(dataset_ref))
        info.pop("attributes")
        info.pop("id_mapping")
        # 数据统计与样例查看：读取前十条样例。
        info["samples"] = self._rows(dataset_ref, limit=10)
        info["quality_reports"] = [
            r["report_id"]
            for r in self._objects("report")
            if r["dataset_ref"] == reference(dataset_ref)
        ]
        return info

    # 数据统计与样例查看：读取已保存的版本统计。
    @endpoint
    def get_dataset_statistics(self, dataset_ref: Any) -> JsonObject:
        """接口：按精确版本返回用户、商品、交互及历史长度等统计。"""
        return {"dataset_ref": reference(dataset_ref), **self._version(dataset_ref)["statistics"]}

    # 数据接入与管理：交互、属性与历史查询
    def _selection_sql(
        self, dataset_ref: Any, selection: JsonObject | None = None
    ) -> tuple[str, list[Any]]:
        selection = self._query(
            selection,
            {"interaction_ids", "user_ids", "item_ids", "sequence_ids", "split_id", "subset"},
        )
        ref = reference(dataset_ref)
        self._version(ref)
        sql = "version_key=?"
        args: list[Any] = [digest(ref)]
        for plural, singular in (
            ("interaction_ids", "interaction_id"),
            ("user_ids", "user_id"),
            ("item_ids", "item_id"),
            ("sequence_ids", "sequence_id"),
        ):
            if plural in selection:
                values = selection[plural]
                require(
                    isinstance(values, list) and all(isinstance(v, str) for v in values),
                    "选择条件必须是标识列表",
                    plural,
                )
                sql += f" AND {singular} IN (SELECT value FROM json_each(?))"
                args.append(canonical(values))
        require(
            ("split_id" in selection) == ("subset" in selection),
            "split_id/subset 必须同时提供",
            "selection",
        )
        if "split_id" in selection:
            split = self._get("split", selection["split_id"])
            require(
                split["split_ref"]["dataset"] == ref,
                "划分与数据版本不匹配",
                "split_id",
                "DATA_INCOMPATIBLE",
            )
            subset = selection["subset"]
            require(subset in {"train", "validation", "test"}, "未知集合", "subset")
            sql += " AND interaction_id IN (SELECT value FROM json_each(?))"
            args.append(canonical(split["members"][subset]))
        return sql, args

    def _select(self, dataset_ref: Any, selection: JsonObject | None = None) -> list[Record]:
        sql, args = self._selection_sql(dataset_ref, selection)
        return [
            json.loads(r[0])
            for r in self.db.execute(
                "SELECT payload FROM records WHERE " + sql + " ORDER BY interaction_id", args
            )
        ]

    # 记录、属性与历史查询：分页读取交互记录。
    @endpoint
    def get_interactions(
        self,
        dataset_ref: Any,
        selection: JsonObject | None = None,
        cursor: str | None = None,
        limit: int = 100,
    ) -> JsonObject:
        """接口：按版本和选择条件分页返回标准交互记录。"""
        require(type(limit) is int and 1 <= limit <= 1000, "limit 必须为 1～1000", "limit")
        sql, args = self._selection_sql(dataset_ref, selection)
        signature = digest(
            {
                "method": "interactions",
                "dataset_ref": reference(dataset_ref),
                "selection": selection,
                "limit": limit,
            }
        )
        total = self.db.execute("SELECT COUNT(*) FROM records WHERE " + sql, args).fetchone()[0]
        offset = cursor_offset(cursor, signature, total)
        items = [
            json.loads(r[0])
            for r in self.db.execute(
                "SELECT payload FROM records WHERE "
                + sql
                + (" ORDER BY interaction_id LIMIT ? OFFSET ?"),
                [*args, limit, offset],
            )
        ]
        end = offset + limit
        return {"items": items, "total": total, "next_cursor": next_cursor(end, total, signature)}

    def _attributes(
        self, dataset_ref: Any, ids: list[str], fields: Any, kind: str, id_field: str
    ) -> JsonObject:
        require(
            isinstance(ids, list)
            and len(ids) <= 1000
            and all(isinstance(i, str) and i for i in ids),
            "单次需要 0～1000 个公开标识",
            id_field,
        )
        if fields is not None:
            fields = fields_list(fields, "fields")
        info = self._version(dataset_ref)
        if info.get("attribute_backend") == "sqlite":
            available = {
                r[0]: json.loads(r[1])
                for r in self.db.execute(
                    "SELECT id,payload FROM attributes WHERE version_key=? AND kind=? "
                    "AND id IN (SELECT value FROM json_each(?))",
                    (info["attribute_version"], kind, canonical(ids)),
                )
            }
        else:
            available = info["attributes"][kind]
        items, missing, missing_fields = [], [], []
        for identity in ids:
            row = available.get(identity)
            if row is None:
                missing.append(identity)
                continue
            requested = fields or list(row)
            items.append({id_field: identity, **{f: row[f] for f in requested if f in row}})
            absent = [f for f in requested if f not in row or row[f] is None]
            if absent:
                missing_fields.append({id_field: identity, "fields": absent})
        return {"items": items, "missing_ids": missing, "missing_fields": missing_fields}

    # 记录、属性与历史查询：批量读取商品和用户属性。
    @endpoint
    def get_items(self, dataset_ref: Any, item_ids: list[str], fields: Any = None) -> JsonObject:
        """接口：按商品 ID 顺序返回已有属性，并报告缺失项。"""
        return self._attributes(dataset_ref, item_ids, fields, "items", "item_id")

    @endpoint
    def get_users(self, dataset_ref: Any, user_ids: list[str], fields: Any = None) -> JsonObject:
        """接口：按用户 ID 顺序返回已有属性，并报告缺失项。"""
        return self._attributes(dataset_ref, user_ids, fields, "users", "user_id")

    # 记录、属性与历史查询：读取截止范围内的有序历史。
    @endpoint
    def get_history(
        self,
        dataset_ref: Any,
        selector: JsonObject,
        boundary: JsonObject,
        cursor: str | None = None,
        limit: int = 100,
    ) -> JsonObject:
        """接口：按用户、分组和截止范围返回有序历史分页及完整快照引用。"""
        ref = reference(dataset_ref)
        info = self._version(ref)
        group_fields = info["group_by"]
        selector = self._query(selector, set(group_fields) | {"sequence_id"})
        require(
            isinstance(selector.get("user_id"), str) and selector["user_id"],
            "历史查询必须包含 user_id",
            "selector.user_id",
        )
        user_rows = self._rows(ref, user_id=selector["user_id"])
        require(bool(user_rows), "用户不属于该版本", "user_id", "UNKNOWN_ID")
        for field, value in selector.items():
            user_rows = [r for r in user_rows if r.get(field) == value]
        require(bool(user_rows), "用户分组不存在", "selector", "UNKNOWN_ID")
        if any(r.get("sequence_id") is not None for r in user_rows):
            require(
                len({r.get("sequence_id") for r in user_rows}) == 1,
                "同一用户有多场会话，需指定 sequence_id",
                "selector",
                "AMBIGUOUS_HISTORY",
            )
        require(
            len({canonical([r.get(f) for f in group_fields]) for r in user_rows}) == 1,
            "选择条件匹配多段历史",
            "selector",
            "AMBIGUOUS_HISTORY",
        )
        boundary = self._query(
            boundary,
            {
                "before_timestamp",
                "before_interaction_id",
                "before_event_order",
                "split_id",
                "subset",
            },
        )
        cutoff = [k for k in boundary if k.startswith("before_")]
        require(len(cutoff) == 1, "截止点必须且只能提供一种", "boundary")
        require(
            ("split_id" in boundary) == ("subset" in boundary),
            "split_id/subset 必须同时提供",
            "boundary",
        )
        candidates = user_rows
        if "split_id" in boundary:
            visible = self._select(
                ref,
                {
                    "user_ids": [selector["user_id"]],
                    "split_id": boundary["split_id"],
                    "subset": boundary["subset"],
                },
            )
            allowed = {r["interaction_id"] for r in visible}
            candidates = [r for r in user_rows if r["interaction_id"] in allowed]
        kind, value = cutoff[0], boundary[cutoff[0]]
        if kind == "before_interaction_id":
            target = next((r for r in user_rows if r["interaction_id"] == value), None)
            if target is None:
                raise DatasetError(
                    "INVALID_ARGUMENT", "截止记录不属于该用户或会话", "before_interaction_id"
                )
            anchored = candidates if target in candidates else [*candidates, target]
            sorted_rows, sort_by = history_order(anchored)
            positions = [i for i, r in enumerate(sorted_rows) if r["interaction_id"] == value]
            rows = sorted_rows[: positions[0]]
        else:
            field = "timestamp" if kind == "before_timestamp" else "event_order"
            value = finite_number(value, kind)
            boundary = {**boundary, kind: value}
            require(
                all(r.get(field) is not None for r in candidates),
                "历史缺少截止字段",
                field,
                "ORDER_UNDEFINED",
            )
            rows, sort_by = history_order([r for r in candidates if r[field] < value])
        signature = {
            "dataset": ref,
            "selector": selector,
            "boundary": boundary,
            "sort_by": sort_by,
            "ids": [r["interaction_id"] for r in rows],
        }
        history_id = "history-" + digest(signature)
        manifest = self.store.put_json("histories", rows)
        history_ref = {
            "history_id": history_id,
            "dataset": ref,
            "selector": selector,
            "boundary": boundary,
            "sort_by": sort_by,
            "manifest_uri": manifest["uri"],
            "checksum": manifest["checksum"],
            "source_count": len(rows),
        }
        self._put("history", history_id, history_ref)
        self._dependency(ref, "history", history_id)
        result = self._page(rows, cursor, limit, {"method": "history", "history_id": history_id})
        return {
            **result,
            "history_ref": history_ref,
            "sort_by": sort_by,
            "range": {"count": len(rows), "exclusive_boundary": boundary},
        }

    # 数据接入与管理：数据导出与删除
    # 数据导出
    @endpoint
    def export_dataset(
        self, dataset_ref: Any, selection: JsonObject | None = None, format: str = "csv"
    ) -> JsonObject:
        """接口：按版本、选择条件和格式生成导出文件，返回文件及来源引用。"""
        info = self._version(dataset_ref)
        rows = self._select(dataset_ref, selection)
        if format == "json":
            file_ref = self.store.put_json("exports", rows)
        else:
            file_ref = self.store.put_file(
                "exports",
                encode_table(rows, list(info["fields"]), format, info["fields"]),
                "." + format,
            )
        metadata = {
            "dataset_ref": reference(dataset_ref),
            "selection": selection,
            "source": info["source"],
            "field_mapping": info["mapping"],
            "fields": info["fields"],
            "record_count": len(rows),
            "file_ref": file_ref,
        }
        meta_ref = self.store.put_json("exports", metadata)
        self._dependency(dataset_ref, "export", meta_ref["checksum"])
        return {**metadata, "metadata_ref": meta_ref}

    def _artifact_uris(self, value: Any) -> set[str]:
        uris = set()
        if isinstance(value, dict):
            for key, item in value.items():
                if key in {"uri", "manifest_uri"} and isinstance(item, str):
                    uris.add(item)
                else:
                    uris.update(self._artifact_uris(item))
        elif isinstance(value, list):
            for item in value:
                uris.update(self._artifact_uris(item))
        return uris

    # 数据删除：检查引用后删除指定版本。
    @endpoint
    def delete_dataset(self, dataset_ref: Any) -> JsonObject:
        """接口：删除无引用的数据版本；存在引用时返回拒绝原因。"""
        ref = reference(dataset_ref)
        info = self._version(ref)
        key = digest(ref)
        dependencies = [
            {"type": r[0], "id": r[1]}
            for r in self.db.execute(
                "SELECT kind,owner FROM dependencies WHERE version_key=? ORDER BY kind,owner",
                (key,),
            )
        ]
        require(
            not dependencies,
            "该版本仍被引用",
            code="RESOURCE_IN_USE",
            details={"references": dependencies},
        )
        candidates = self._artifact_uris(info)
        for report in self._objects("report"):
            if report["dataset_ref"] == ref:
                candidates.update(self._artifact_uris(report))
                self.db.execute(
                    "DELETE FROM objects WHERE kind='report' AND id=?", (report["report_id"],)
                )
        self.db.execute("DELETE FROM records WHERE version_key=?", (key,))
        self.db.execute("DELETE FROM attributes WHERE version_key=?", (key,))
        self.db.execute("DELETE FROM origins WHERE version_key=?", (key,))
        self.db.execute("DELETE FROM objects WHERE kind='version' AND id=?", (key,))
        self.db.execute("DELETE FROM dependencies WHERE kind='derived_version' AND owner=?", (key,))
        for row in self.db.execute("SELECT operation,key,result FROM requests").fetchall():
            if json.loads(row[2]).get("dataset_ref") == ref:
                self.db.execute(
                    "DELETE FROM requests WHERE operation=? AND key=?", (row[0], row[1])
                )
        for row in self.db.execute("SELECT id,payload FROM objects WHERE kind='import'").fetchall():
            if json.loads(row[1])["dataset_ref"] == ref:
                self.db.execute("DELETE FROM objects WHERE kind='import' AND id=?", (row[0],))
        remaining = set()
        for row in self.db.execute("SELECT payload FROM objects"):
            remaining.update(self._artifact_uris(json.loads(row[0])))
        removed = []
        for uri in sorted(candidates - remaining):
            path = Path(uri)
            categories = {"sources", "records", "origins", "mappings", "versions", "reports"}
            if (
                path.parent.name in categories
                and path.parent.parent == self.store.root
                and len(path.stem) == 64
                and all(c in "0123456789abcdef" for c in path.stem)
            ):
                self.store.remove_file(path)
                removed.append(uri)
        return {
            "deleted": True,
            "dataset_ref": ref,
            "shared_files_preserved": True,
            "removed_files": removed,
        }

    # 数据清洗：质量检查、报告查询与清洗版本
    # 数据质量检查
    @endpoint
    def validate_dataset(self, dataset_ref: Any, checks: JsonObject | None = None) -> JsonObject:
        """接口：按检查配置生成质量报告，不创建清洗版本。"""
        ref = reference(dataset_ref)
        return self._report(ref, quality(self._rows(ref), checks))

    # 数据质量检查：查询已保存的质量报告。
    @endpoint
    def get_quality_report(self, report_id: str) -> JsonObject:
        """接口：按报告编号返回已保存的问题统计与明细引用。"""
        return self._get("report", report_id)

    # 清洗规则配置与执行：应用规则并生成新版本。
    @endpoint
    def prepare_dataset(
        self, dataset_ref: Any, rules: Any, request_key: str | None = None
    ) -> JsonObject:
        """接口：按清洗规则生成新版本，返回处理数量、统计和质量报告。"""
        ref = reference(dataset_ref)
        parent = self._version(ref)
        rules = cleaning_rules(rules)
        signature = {"dataset_ref": ref, "rules": rules}
        replay = self._replay("prepare_dataset", request_key, signature)
        if replay is not None:
            return replay
        rows, audit = clean(self._rows(ref), rules)
        new_ref = self._next_ref(ref["dataset_id"])
        origins = (
            []
            if parent.get("origin_backend") == "sqlite"
            else json.loads(local_file(parent["origins_ref"]).read_text(encoding="utf-8"))
        )
        kept = {r["interaction_id"] for r in rows}
        info = self._save_version(
            new_ref,
            rows,
            {
                k: parent[k]
                for k in (
                    "name",
                    "source",
                    "original_ref",
                    "mapping",
                    "import_options",
                    "group_by",
                    "attribute_sources",
                )
            }
            | {"rules": rules},
            parent["attributes"],
            parent["fields"],
            [o for o in origins if o["interaction_id"] in kept],
            parent=ref,
        )
        report = self._report(new_ref, {**quality(rows), "cleaning": audit, "rules": rules})
        result = {
            "dataset_ref": new_ref,
            "parent": ref,
            "rules": rules,
            "before": audit["before"],
            "after": audit["after"],
            "statistics": info["statistics"],
            "records_ref": info["records_ref"],
            "quality_report": report,
            "id_mapping_ref": info["id_mapping_ref"],
        }
        return self._remember("prepare_dataset", request_key, signature, result)

    # 数据划分：配置执行、结果查询与清单导出
    # 划分执行：生成并保存固定成员清单。
    @endpoint
    def create_split(
        self, dataset_ref: Any, split_spec: JsonObject, request_key: str | None = None
    ) -> JsonObject:
        """接口：按指定版本和规则生成固定划分，返回划分引用、数量及校验值。"""
        ref = reference(dataset_ref)
        rows = self._rows(ref)
        members, report = split_records(rows, split_spec)
        signature = {"dataset_ref": ref, "split_spec": report["rules"]}
        replay = self._replay("create_split", request_key, signature)
        if replay is not None:
            return replay
        split_id = "split-" + digest(signature)
        old = self.db.execute(
            "SELECT payload FROM objects WHERE kind='split' AND id=?", (split_id,)
        ).fetchone()
        if old:
            return self._remember("create_split", request_key, signature, json.loads(old[0]))
        files = {k: self.store.put_json("splits", v) for k, v in members.items()}
        split_ref = {
            "split_id": split_id,
            "dataset": ref,
            "seed": report["rules"]["seed"],
            **{f"{k}_manifest_uri": files[k]["uri"] for k in ("train", "validation", "test")},
        }
        result = {
            "split_ref": split_ref,
            "rules": report["rules"],
            "counts": report["counts"],
            "members": members,
            "manifests": files,
            "checksums": {k: f["checksum"] for k, f in files.items()},
            "report": report,
            "report_ref": self.store.put_json("split_reports", report),
        }
        self._put("split", split_id, result)
        self._dependency(ref, "split", split_id)
        return self._remember("create_split", request_key, signature, result)

    # 划分结果管理：查询固定划分。
    @endpoint
    def get_split(self, split_id: str) -> JsonObject:
        """接口：按划分编号返回固定成员、规则、数量和校验值。"""
        return self._get("split", split_id)

    # 划分结果管理：导出已保存的划分。
    @endpoint
    def export_split(self, split_id: str, format: str = "json") -> JsonObject:
        """接口：将已保存划分导出为 JSON 或 CSV，返回文件引用。"""
        require(format in {"json", "csv"}, "划分仅支持 json/csv 导出", "format")
        split = self._get("split", split_id)
        if format == "json":
            file_ref = self.store.put_json("exports", split)
        else:
            records = [
                {
                    "interaction_id": identity,
                    "subset": subset,
                    "dataset_id": split["split_ref"]["dataset"]["dataset_id"],
                    "version": split["split_ref"]["dataset"]["version"],
                    "split_id": split_id,
                }
                for subset, ids in split["members"].items()
                for identity in ids
            ]
            file_ref = self.store.put_file(
                "exports",
                encode_table(
                    records,
                    ["interaction_id", "subset", "dataset_id", "version", "split_id"],
                    "csv",
                ),
                ".csv",
            )
        return {
            "file_ref": file_ref,
            "split_ref": split["split_ref"],
            "rules": split["rules"],
            "counts": split["counts"],
            "checksums": split["checksums"],
        }

    # 数据接入与管理：引用保护、映射与来源回查
    @endpoint
    def register_reference(self, dataset_ref: Any, kind: str, owner_id: str) -> JsonObject:
        """辅助接口：登记任务、模型等外部引用，保护正在使用的数据版本。"""
        self._version(dataset_ref)
        require(
            kind in {"training_run", "model", "ranking", "external"}, "未知外部引用类型", "kind"
        )
        require(isinstance(owner_id, str) and owner_id, "owner_id 不能为空", "owner_id")
        self._dependency(dataset_ref, kind, owner_id)
        return {"registered": True, "type": kind, "id": owner_id}

    @endpoint
    def release_reference(self, dataset_ref: Any, kind: str, owner_id: str) -> JsonObject:
        """辅助接口：解除指定消费者登记的外部引用。"""
        self._version(dataset_ref)
        require(
            kind in {"training_run", "model", "ranking", "external"}, "只能释放外部引用", "kind"
        )
        self.db.execute(
            "DELETE FROM dependencies WHERE version_key=? AND kind=? AND owner=?",
            (digest(reference(dataset_ref)), kind, owner_id),
        )
        return {"released": True, "type": kind, "id": owner_id}

    @endpoint
    def get_id_mapping(self, dataset_ref: Any) -> JsonObject:
        """辅助接口：按版本返回固定用户与商品 ID 映射及文件引用。"""
        info = self._version(dataset_ref)
        mapping = (
            json.loads(local_file(info["id_mapping_ref"]).read_text(encoding="utf-8"))
            if info.get("mapping_external")
            else info["id_mapping"]
        )
        return {
            "dataset_ref": reference(dataset_ref),
            "mapping": mapping,
            "file_ref": info["id_mapping_ref"],
        }

    @endpoint
    def get_record_source(self, dataset_ref: Any, interaction_id: str) -> JsonObject:
        """辅助接口：按版本和记录 ID 返回原文件、源行号及原始字段。"""
        info = self._version(dataset_ref)
        if info.get("origin_backend") == "sqlite":
            exists = self.db.execute(
                "SELECT 1 FROM records WHERE version_key=? AND interaction_id=?",
                (digest(reference(dataset_ref)), interaction_id),
            ).fetchone()
            require(exists is not None, "记录不属于指定版本", "interaction_id", "NOT_FOUND")
            row = self.db.execute(
                ("SELECT source_row,raw FROM origins WHERE version_key=? AND interaction_id=?"),
                (info["origin_version"], interaction_id),
            ).fetchone()
            if row is None:
                raise DatasetError("NOT_FOUND", "原始记录不存在", "interaction_id")
            return {
                "dataset_ref": reference(dataset_ref),
                "original_ref": info["original_ref"],
                "interaction_id": interaction_id,
                "source_row": row[0],
                "raw": json.loads(row[1]),
                "file_checksum": info["original_ref"]["checksum"],
            }
        origins = json.loads(local_file(info["origins_ref"]).read_text(encoding="utf-8"))
        origin = next((o for o in origins if o["interaction_id"] == interaction_id), None)
        if origin is None:
            raise DatasetError("NOT_FOUND", "记录不属于指定版本", "interaction_id")
        return {
            "dataset_ref": reference(dataset_ref),
            "original_ref": info["original_ref"],
            **origin,
        }

    @endpoint
    def get_history_snapshot(self, history_ref: JsonObject) -> JsonObject:
        """辅助接口：核验历史引用与文件校验值后，读取完整冻结历史。"""
        require(
            isinstance(history_ref, dict) and history_ref.get("history_id"),
            "需要已冻结的 history_ref",
            "history_ref",
        )
        saved = self._get("history", history_ref["history_id"])
        require(
            saved == history_ref, "历史引用与登记内容不匹配", "history_ref", "DATA_INCOMPATIBLE"
        )
        self._version(saved["dataset"])
        data = local_file({"uri": saved["manifest_uri"]}).read_bytes()
        require(
            checksum(data) == saved["checksum"],
            "历史文件校验失败",
            "history_ref",
            "DATA_INCOMPATIBLE",
        )
        rows = json.loads(data)
        require(len(rows) == saved["source_count"], "历史成员数量不匹配", code="DATA_INCOMPATIBLE")
        return {"items": rows, "history_ref": saved, "total": len(rows)}
