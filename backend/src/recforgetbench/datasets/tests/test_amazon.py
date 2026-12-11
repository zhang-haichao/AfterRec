"""功能验收：使用临时合成数据验证 All Beauty 接入与管理。"""

import gzip
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from .. import DatasetService

MODULE = Path(__file__).resolve().parents[1]


class AmazonTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix=".test-", dir=MODULE)
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.service = DatasetService(self.root / "store")
        self.reviews = self.root / "reviews.jsonl.gz"
        self.metadata = self.root / "metadata.jsonl.gz"
        self.review_rows = [
            {
                "user_id": "u1",
                "parent_asin": f"p{i}",
                "asin": f"variant{i}",
                "timestamp": i * 1000,
                "rating": 4.0,
                "title": "评论标题",
                "text": "原始评论内容",
                "images": [],
                "helpful_vote": 0,
                "verified_purchase": True,
            }
            for i in (1, 2, 3)
        ]
        self.meta_rows = [
            {
                "parent_asin": f"p{i}",
                "title": f"真实商品{i}",
                "price": None,
                "images": [{"large": "https://example.com/image.png"}],
                "categories": ["原始类别"],
                "details": {"来源属性": "值"},
            }
            for i in (1, 2, 3, 4)
        ]
        self.write_sources()

    def write_sources(self):
        for path, rows in ((self.reviews, self.review_rows), (self.metadata, self.meta_rows)):
            with gzip.open(path, "wt", encoding="utf-8") as stream:
                for row in rows:
                    stream.write(json.dumps(row, ensure_ascii=False) + "\n")

    def initialize(self, service=None, key=None):
        return (service or self.service).initialize_all_beauty(
            {"uri": str(self.reviews)}, {"uri": str(self.metadata)}, request_key=key
        )

    def test_initial_empty_then_only_one_registered_dataset(self):
        self.assertEqual(self.service.get_initial_dataset()["error"]["code"], "NOT_FOUND")
        out = self.initialize()
        self.assertNotIn("error", out)
        self.assertEqual(out, self.service.get_initial_dataset())
        self.assertEqual(self.service.list_datasets()["total"], 1)
        self.assertEqual(out["statistics"]["interactions"], 3)
        self.assertEqual(out["statistics"]["items"], 3)
        self.assertEqual(out["statistics"]["attribute_rows"]["items"], 4)
        self.assertEqual(out["statistics"]["metadata_without_reviews"], 1)

    def test_parent_asin_join_ms_conversion_and_review_semantics(self):
        ref = self.initialize()["dataset_ref"]
        rows = self.service.get_interactions(ref)["items"]
        one = next(r for r in rows if r["item_id"] == "p1")
        self.assertEqual(one["asin"], "variant1")
        self.assertEqual(one["timestamp"], 1.0)
        self.assertEqual(one["interaction_type"], "review")
        self.assertNotIn("sequence_id", one)
        self.assertNotIn("event_order", one)
        attrs = self.service.get_items(ref, ["p1"])["items"][0]
        self.assertEqual(attrs["title"], "真实商品1")
        self.assertIsNone(attrs["price"])
        self.assertIsInstance(attrs["images"], list)

    def test_source_lookup_reads_original_review_not_product_title(self):
        ref = self.initialize()["dataset_ref"]
        one = self.service.get_interactions(ref)["items"][0]
        source = self.service.get_record_source(ref, one["interaction_id"])
        self.assertEqual(source["raw"]["text"], "原始评论内容")
        self.assertEqual(source["raw"]["title"], "评论标题")
        self.assertEqual(source["raw"]["timestamp"], one["timestamp"] * 1000)

    def test_idempotence_across_service_restart_and_new_request_key(self):
        out = self.initialize(key="initial")
        other = DatasetService(self.root / "store")
        self.assertEqual(self.initialize(other, "initial"), out)
        self.assertEqual(self.initialize(other, "another"), out)
        self.assertEqual(other.list_dataset_versions(out["dataset_ref"]["dataset_id"])["total"], 1)

    def test_different_sources_do_not_silently_replace_initial_dataset(self):
        out = self.initialize()
        self.review_rows[0]["rating"] = 1
        self.write_sources()
        self.assertEqual(self.initialize()["error"]["code"], "CONFLICT")
        self.assertEqual(self.service.get_initial_dataset(), out)

    def test_missing_metadata_is_reported_without_fabricating_product(self):
        self.meta_rows = self.meta_rows[1:]
        self.write_sources()
        out = self.initialize()
        self.assertEqual(out["statistics"]["review_items_missing_metadata"], 1)
        self.assertFalse(out["quality_report"]["valid"])
        self.assertEqual(self.service.get_items(out["dataset_ref"], ["p1"])["missing_ids"], ["p1"])

    def test_duplicate_metadata_and_malformed_review_roll_back(self):
        self.meta_rows.append(dict(self.meta_rows[0]))
        self.write_sources()
        self.assertEqual(self.initialize()["error"]["code"], "INVALID_ARGUMENT")
        self.assertEqual(self.service.list_datasets()["total"], 0)
        self.meta_rows.pop()
        self.review_rows[0]["timestamp"] = "bad"
        self.write_sources()
        self.assertEqual(self.initialize()["error"]["code"], "INVALID_ARGUMENT")
        self.assertEqual(self.service.list_datasets()["total"], 0)

    def test_compressed_source_copy_is_byte_identical_and_input_untouched(self):
        ref = self.initialize()["dataset_ref"]
        info = self.service.get_dataset(ref)
        for name, path in (("reviews", self.reviews), ("metadata", self.metadata)):
            self.assertEqual(
                Path(info["original_files"][name]["uri"]).read_bytes(), path.read_bytes()
            )
        self.assertEqual(self.service.delete_dataset(ref)["error"]["code"], "RESOURCE_IN_USE")

    def test_page_and_user_history_do_not_load_all_records(self):
        ref = self.initialize()["dataset_ref"]
        real_rows = self.service._rows

        def indexed_rows(dataset_ref, user_id=None, limit=None):
            self.assertTrue(user_id is not None or limit is not None)
            return real_rows(dataset_ref, user_id=user_id, limit=limit)

        with patch.object(self.service, "_rows", side_effect=indexed_rows):
            self.assertEqual(len(self.service.get_dataset(ref)["samples"]), 3)
            first = self.service.get_interactions(ref, limit=1)
            second = self.service.get_interactions(ref, cursor=first["next_cursor"], limit=1)
            self.assertNotEqual(first["items"], second["items"])
            history = self.service.get_history(ref, {"user_id": "u1"}, {"before_timestamp": 3})
            self.assertEqual(history["total"], 2)

    def test_mapping_contains_metadata_only_items_and_no_synthetic_users(self):
        ref = self.initialize()["dataset_ref"]
        mapping = self.service.get_id_mapping(ref)["mapping"]
        self.assertEqual(mapping["user_id"]["id_to_token"], [None, "u1"])
        self.assertIn("p4", mapping["item_id"]["token_to_id"])
        self.assertEqual(self.service.get_users(ref, ["u1"])["missing_ids"], ["u1"])

    def test_cleaning_inherits_lazy_metadata_mapping_and_raw_source(self):
        ref = self.initialize()["dataset_ref"]
        cleaned = self.service.prepare_dataset(
            ref, [{"type": "outliers", "field": "timestamp", "max": 2, "action": "drop"}]
        )
        self.assertNotIn("error", cleaned)
        new = cleaned["dataset_ref"]
        self.assertEqual(self.service.get_items(new, ["p1"])["items"][0]["title"], "真实商品1")
        self.assertEqual(
            self.service.get_id_mapping(new)["mapping"], self.service.get_id_mapping(ref)["mapping"]
        )
        row = self.service.get_interactions(new)["items"][0]
        self.assertEqual(
            self.service.get_record_source(new, row["interaction_id"])["raw"]["text"],
            "原始评论内容",
        )
        removed = next(
            r for r in self.service.get_interactions(ref)["items"] if r["timestamp"] == 3
        )
        self.assertEqual(
            self.service.get_record_source(new, removed["interaction_id"])["error"]["code"],
            "NOT_FOUND",
        )

    def test_no_initial_when_import_fails_after_original_files_saved(self):
        with patch.object(self.service, "_report", side_effect=OSError("模拟报告写入失败")):
            self.assertEqual(self.initialize()["error"]["code"], "EXECUTION_FAILED")
        self.assertEqual(self.service.get_initial_dataset()["error"]["code"], "NOT_FOUND")
        self.assertEqual(self.service.list_datasets()["total"], 0)
        with self.service.store.transaction() as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM records").fetchone()[0], 0)
            self.assertEqual(db.execute("SELECT COUNT(*) FROM attributes").fetchone()[0], 0)
            self.assertEqual(db.execute("SELECT COUNT(*) FROM origins").fetchone()[0], 0)
        self.assertEqual(
            [
                p
                for p in (self.root / "store").rglob("*")
                if p.is_file() and p.name != "catalog.sqlite3"
            ],
            [],
        )


if __name__ == "__main__":
    unittest.main()
