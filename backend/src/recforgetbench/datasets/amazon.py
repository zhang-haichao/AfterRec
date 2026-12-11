"""数据接入与管理：All Beauty 初始化与来源保留，评论按原义保存。"""

import csv
import gzip
import io
import json
import sqlite3
from collections import Counter
from collections.abc import Iterator
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from ._types import DatasetBackend, JsonObject
from .errors import DatasetError, endpoint, require
from .formats import finite_number, local_file
from .storage import canonical, digest, file_blocks, file_checksum

INITIAL_DATASET_ID = "amazon-all-beauty"


# 数据接入与管理：解析评论和商品元数据
def jsonl_records(path: Path) -> Iterator[tuple[int, JsonObject]]:
    with gzip.open(path, "rt", encoding="utf-8-sig") as stream:
        for number, line in enumerate(stream, 1):
            require(
                bool(line.strip()),
                "JSONL 中存在空行",
                "file_ref",
                details={"filename": path.name, "row": number},
            )
            try:
                value = json.loads(line)
            except json.JSONDecodeError as error:
                raise DatasetError(
                    "INVALID_ARGUMENT",
                    "JSONL 行无法解析",
                    "file_ref",
                    {"filename": path.name, "row": number},
                ) from error
            require(
                isinstance(value, dict), "JSONL 每行必须为对象", "file_ref", details={"row": number}
            )
            yield number, value


def require_id(row: JsonObject, field: str, number: int) -> str:
    value = row.get(field)
    if not isinstance(value, str) or not value.strip():
        raise DatasetError("INVALID_ARGUMENT", "原记录缺少有效标识", field, {"row": number})
    return value


# 数据接入与管理：登记和查询唯一初始数据集
class AmazonBeautyMixin(DatasetBackend):
    @endpoint
    def initialize_all_beauty(
        self, reviews_file_ref: Any, metadata_file_ref: Any, request_key: str | None = None
    ) -> JsonObject:
        """接口：接收评论与商品元数据文件，登记 All Beauty 唯一初始版本。"""
        reviews_path, metadata_path = local_file(reviews_file_ref), local_file(metadata_file_ref)
        require(reviews_path != metadata_path, "评论文件与商品元数据不能是同一文件", "file_ref")
        review_hash, metadata_hash = file_checksum(reviews_path), file_checksum(metadata_path)
        for provided, actual in (
            (reviews_file_ref, review_hash),
            (metadata_file_ref, metadata_hash),
        ):
            if hasattr(provided, "model_dump"):
                provided = provided.model_dump()
            require(
                not provided.get("checksum") or provided["checksum"] == actual,
                "原文件与指定校验值不符",
                "file_ref.checksum",
                "DATA_INCOMPATIBLE",
            )
        signature = {
            "reviews_checksum": review_hash,
            "metadata_checksum": metadata_hash,
            "adapter_version": 1,
            "dataset_id": INITIAL_DATASET_ID,
            "item_key": "parent_asin",
            "timestamp_unit": "ms",
        }
        replay = self._replay("initialize_all_beauty", request_key, signature)
        if replay is not None:
            return replay
        initial = self.db.execute(
            "SELECT payload FROM objects WHERE kind='initial' AND id='primary'"
        ).fetchone()
        if initial:
            saved = json.loads(initial[0])
            require(
                saved["signature"] == signature,
                "已经登记唯一初始数据集，不允许静默换成其他文件",
                code="CONFLICT",
            )
            self._version(saved["result"]["dataset_ref"])
            return self._remember("initialize_all_beauty", request_key, signature, saved["result"])
        ref = self._next_ref(INITIAL_DATASET_ID)
        key = digest(ref)
        metadata_count = 0
        for number, raw in jsonl_records(metadata_path):
            item_id = require_id(raw, "parent_asin", number)
            attributes = {**raw, "item_id": item_id}
            try:
                self.db.execute(
                    "INSERT INTO attributes VALUES (?,?,?,?)",
                    (key, "items", item_id, canonical(attributes)),
                )
            except sqlite3.IntegrityError as error:
                raise DatasetError(
                    "INVALID_ARGUMENT",
                    "商品元数据 parent_asin 重复",
                    "parent_asin",
                    {"row": number},
                ) from error
            metadata_count += 1
        require(metadata_count > 0, "商品元数据为空", "metadata_file_ref")
        count = 0
        ratings: Counter[str] = Counter()
        low, high = None, None
        for number, raw in jsonl_records(reviews_path):
            user_id = require_id(raw, "user_id", number)
            item_id = require_id(raw, "parent_asin", number)
            asin = require_id(raw, "asin", number)
            rating = finite_number(raw.get("rating"), "rating")
            require(1 <= rating <= 5, "评分必须在 1～5 之间", "rating", details={"row": number})
            time_ms = finite_number(raw.get("timestamp"), "timestamp")
            require(time_ms >= 0, "毫秒时间戳不能为负数", "timestamp", details={"row": number})
            helpful = raw.get("helpful_vote", 0)
            verified = raw.get("verified_purchase", False)
            require(
                type(helpful) is int and helpful >= 0, "helpful_vote 必须是非负整数", "helpful_vote"
            )
            require(type(verified) is bool, "verified_purchase 必须是布尔值", "verified_purchase")
            identity = "event-" + digest([review_hash, number])
            row: JsonObject = {
                "interaction_id": identity,
                "user_id": user_id,
                "item_id": item_id,
                "asin": asin,
                "timestamp": time_ms / 1000,
                "rating": rating,
                "helpful_vote": helpful,
                "verified_purchase": verified,
                "interaction_type": "review",
            }
            self.db.execute(
                "INSERT INTO records VALUES (?,?,?,?,?,?,?,?)",
                (key, identity, user_id, item_id, None, row["timestamp"], None, canonical(row)),
            )
            self.db.execute(
                "INSERT INTO origins VALUES (?,?,?,?)", (key, identity, number, canonical(raw))
            )
            count += 1
            ratings[str(rating)] += 1
            low = row["timestamp"] if low is None else min(low, row["timestamp"])
            high = row["timestamp"] if high is None else max(high, row["timestamp"])
        require(count > 0, "评论交互文件为空", "reviews_file_ref")
        missing_metadata = self.db.execute(
            """
            SELECT COUNT(DISTINCT r.item_id) FROM records r LEFT JOIN attributes a
            ON a.version_key=r.version_key AND a.kind='items' AND a.id=r.item_id
            WHERE r.version_key=? AND a.id IS NULL
        """,
            (key,),
        ).fetchone()[0]
        orphan_metadata = self.db.execute(
            "SELECT COUNT(*) FROM attributes a "
            "WHERE a.version_key=? AND a.kind='items' "
            "AND NOT EXISTS (SELECT 1 FROM records r "
            "WHERE r.version_key=a.version_key AND r.item_id=a.id)",
            (key,),
        ).fetchone()[0]
        originals = {
            "reviews": self.store.put_stream("sources", file_blocks(reviews_path), ".jsonl.gz"),
            "metadata": self.store.put_stream("sources", file_blocks(metadata_path), ".jsonl.gz"),
        }
        require(
            originals["reviews"]["checksum"] == review_hash
            and originals["metadata"]["checksum"] == metadata_hash,
            "导入期间原文件发生变化，登记已回滚",
            code="DATA_INCOMPATIBLE",
        )
        mapping_ref = self.store.put_stream("mappings", self._amazon_mapping_chunks(key), ".json")
        field_types = {
            "interaction_id": "token",
            "user_id": "token",
            "item_id": "token",
            "asin": "token",
            "timestamp": "float",
            "rating": "float",
            "helpful_vote": "float",
            "verified_purchase": "token",
            "interaction_type": "token",
        }
        standard = self.store.put_stream(
            "records", self._amazon_csv_chunks(key, field_types), ".csv"
        )
        groups = self.db.execute(
            "SELECT COUNT(*),MIN(n),MAX(n),AVG(n),SUM(n>=3) "
            "FROM (SELECT COUNT(*) n FROM records WHERE version_key=? GROUP BY user_id)",
            (key,),
        ).fetchone()
        item_count = self.db.execute(
            "SELECT COUNT(DISTINCT item_id) FROM records WHERE version_key=?", (key,)
        ).fetchone()[0]
        stats = {
            "users": groups[0],
            "items": item_count,
            "interactions": count,
            "groups": groups[0],
            "history_lengths": {"min": groups[1], "max": groups[2], "mean": groups[3]},
            "users_at_least_3_interactions": groups[4],
            "attribute_rows": {"items": metadata_count, "users": 0},
            "missing": {field: 0 for field in field_types},
            "rating_distribution": dict(ratings),
            "timestamp_range_seconds": [low, high],
            "review_items_missing_metadata": missing_metadata,
            "metadata_without_reviews": orphan_metadata,
        }
        info: JsonObject = {
            "dataset_ref": ref,
            "name": "All Beauty",
            "status": "ready",
            "parent": None,
            "created_at": datetime.now(timezone.utc).isoformat(),
            "fields": field_types,
            "statistics": stats,
            "records_ref": standard,
            "original_ref": originals["reviews"],
            "original_files": originals,
            "origins_ref": originals["reviews"],
            "origin_backend": "sqlite",
            "origin_version": key,
            "attribute_backend": "sqlite",
            "attribute_version": key,
            "attributes": {"items": {}, "users": {}},
            "id_mapping": {},
            "mapping_external": True,
            "id_mapping_ref": mapping_ref,
            "group_by": ["user_id"],
            "mapping": {
                "user_id": "user_id",
                "parent_asin": "item_id",
                "timestamp": "timestamp",
                "rating": "rating",
                "asin": "asin",
                "helpful_vote": "helpful_vote",
                "verified_purchase": "verified_purchase",
            },
            "source": {
                "name": "All Beauty 本地评论与商品元数据",
                "interaction_type": "review",
                "synthetic": False,
                "fingerprints": signature,
            },
            "import_options": {
                "adapter": "amazon-jsonl-gzip",
                "timestamp_unit": "ms",
                "source_timezone": "UTC",
                "item_key": "parent_asin",
            },
            "attribute_sources": {"items": originals["metadata"], "users": None},
        }
        info["metadata_ref"] = self.store.put_json("versions", info)
        self._put("version", key, info)
        issues = (
            [
                {
                    "code": "MISSING_METADATA",
                    "message": "部分交互商品缺少元数据",
                    "item_count": missing_metadata,
                }
            ]
            if missing_metadata
            else []
        )
        report = self._report(
            ref,
            {
                "valid": not issues,
                "issues": issues,
                "counts": {"MISSING_METADATA": missing_metadata} if missing_metadata else {},
                "invalid_rows": 0,
                "skipped_rows": 0,
                "imported_rows": count,
                "statistics": stats,
                "rules": info["import_options"],
            },
        )
        result = {
            "dataset_ref": ref,
            "initial": True,
            "statistics": stats,
            "records_ref": standard,
            "id_mapping_ref": mapping_ref,
            "metadata_ref": info["metadata_ref"],
            "quality_report": report,
        }
        self._put("initial", "primary", {"signature": signature, "result": result})
        self._dependency(ref, "initial_dataset", "primary")
        return self._remember("initialize_all_beauty", request_key, signature, result)

    # 数据接入与管理：保存 ID 映射和标准记录
    def _amazon_mapping_chunks(self, key: str) -> Iterator[bytes]:
        yield b"{"
        for index, field in enumerate(("user_id", "item_id")):
            sql = f"SELECT DISTINCT {field} token FROM records WHERE version_key=?"
            args = [key]
            if field == "item_id":
                sql += " UNION SELECT id token FROM attributes WHERE version_key=? AND kind='items'"
                args.append(key)
            tokens = [r[0] for r in self.db.execute(sql + " ORDER BY token", args)]
            mapping = {
                "padding_id": 0,
                "id_to_token": [None, *tokens],
                "token_to_id": {v: i + 1 for i, v in enumerate(tokens)},
            }
            if index:
                yield b","
            yield (canonical(field) + ":" + canonical(mapping)).encode()
        yield b"}"

    def _amazon_csv_chunks(self, key: str, fields: dict[str, str]) -> Iterator[bytes]:
        buffer = io.StringIO(newline="")
        writer = csv.writer(buffer)
        writer.writerow(list(fields))
        yield buffer.getvalue().encode()
        buffer.seek(0)
        buffer.truncate()
        for index, row in enumerate(
            self.db.execute(
                ("SELECT payload FROM records WHERE version_key=? ORDER BY interaction_id"), (key,)
            ),
            1,
        ):
            record = json.loads(row[0])
            writer.writerow([record.get(f) for f in fields])
            if index % 1000 == 0:
                yield buffer.getvalue().encode()
                buffer.seek(0)
                buffer.truncate()
        if buffer.tell():
            yield buffer.getvalue().encode()

    @endpoint
    def get_initial_dataset(self) -> JsonObject:
        """接口：返回已登记的唯一初始版本；未初始化时返回不存在错误。"""
        initial = self._get("initial", "primary")
        self._version(initial["result"]["dataset_ref"])
        return initial["result"]
