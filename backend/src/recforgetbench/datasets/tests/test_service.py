"""功能验收：使用临时合成数据验证数据接入、清洗、划分与查询。"""

import hashlib
import json
import tempfile
import unittest
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any
from unittest.mock import patch

from .. import DatasetService
from .._types import JsonObject

MODULE = Path(__file__).resolve().parents[1]


class DatasetTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix=".test-", dir=MODULE)
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.service = DatasetService(self.root / "store")
        self.source = self.root / "input.csv"
        self.source.write_text(
            "uid,iid,time,rating,session,order\n"
            + "\n".join(
                ",".join((u, f"i{i}", str(i * 60), "4", f"s-{u}", str(i)))
                for u in ("u1", "u2")
                for i in range(1, 11)
            )
            + "\n"
        )
        self.file = {"uri": str(self.source), "format": "csv"}
        self.mapping = {
            "uid": "user_id",
            "iid": "item_id",
            "time": "timestamp",
            "rating": "rating",
            "session": "sequence_id",
            "order": "event_order",
        }
        self.options = {"name": "临时合成测试", "source": {"name": "unit-test", "synthetic": True}}

    def imported(self, **changes):
        result = self.service.import_dataset(self.file, self.mapping, self.options | changes)
        self.assertNotIn("error", result, result)
        return result["dataset_ref"]

    def split(self, ref, **changes):
        spec = {
            "method": "ratio",
            "group_by": "user_id",
            "order": "chronological",
            "sort_by": ["timestamp"],
            "ratios": {"train": 0.8, "validation": 0.1, "test": 0.1},
            "seed": 42,
        }
        result = self.service.create_split(ref, spec | changes)
        self.assertNotIn("error", result, result)
        return result

    def error(self, result, code):
        self.assertIn("error", result, result)
        self.assertEqual(result["error"]["code"], code)

    def test_empty_service_has_no_initial_dataset(self):
        self.assertEqual(self.service.list_datasets()["total"], 0)

    def test_template_all_formats_contains_no_example_rows(self):
        for fmt in ("csv", "tsv", "inter"):
            result = self.service.get_dataset_template(fmt)
            self.assertNotIn("error", result)
            text = Path(result["file_ref"]["uri"]).read_text()
            self.assertEqual(len(text.splitlines()), 1)
            self.assertIn("user_id:token" if fmt == "inter" else "user_id", text)
        self.assertEqual(self.service.list_datasets()["total"], 0)

    def test_preview_limit_and_import_provenance(self):
        preview = self.service.preview_dataset(self.file)
        self.assertEqual(len(preview["items"]), 10)
        ref = self.imported()
        detail = self.service.get_dataset(ref)
        self.assertEqual(len(detail["samples"]), 10)
        record = self.service.get_interactions(ref)["items"][0]
        source = self.service.get_record_source(ref, record["interaction_id"])
        self.assertEqual(source["raw"]["uid"], record["user_id"])
        self.assertEqual(self.source.read_bytes(), Path(detail["original_ref"]["uri"]).read_bytes())
        self.assertEqual(self.service.get_dataset_statistics(ref)["interactions"], 20)

    def test_import_idempotence_and_request_conflict(self):
        first = self.service.import_dataset(self.file, self.mapping, self.options, "same")
        second = self.service.import_dataset(self.file, self.mapping, self.options, "same")
        self.assertEqual(first, second)
        self.error(
            self.service.import_dataset(
                self.file, self.mapping, self.options | {"name": "changed"}, "same"
            ),
            "CONFLICT",
        )
        self.assertEqual(first, self.service.import_dataset(self.file, self.mapping, self.options))

    def test_restart_persists_catalog_and_retries(self):
        ref = self.imported()
        other = DatasetService(self.root / "store")
        self.assertEqual(other.get_dataset_statistics(ref)["interactions"], 20)
        self.assertEqual(
            other.import_dataset(self.file, self.mapping, self.options)["dataset_ref"], ref
        )

    def test_concurrent_same_source_is_single_version(self):
        def run(_):
            return DatasetService(self.root / "store").import_dataset(
                self.file, self.mapping, self.options
            )["dataset_ref"]

        with ThreadPoolExecutor(max_workers=3) as pool:
            refs = list(pool.map(run, range(6)))
        self.assertTrue(all(ref == refs[0] for ref in refs))
        self.assertEqual(self.service.list_dataset_versions(refs[0]["dataset_id"])["total"], 1)

    def test_invalid_rows_error_or_skip_and_no_partial_import(self):
        self.source.write_text(
            "uid,iid,time,rating,session,order\nu1,i1,1,4,s,1\n,broken,no,4,s,2\nwrong,width\n"
        )
        self.error(
            self.service.import_dataset(self.file, self.mapping, self.options), "INVALID_ARGUMENT"
        )
        self.assertEqual(self.service.list_datasets()["total"], 0)
        result = self.service.import_dataset(
            self.file, self.mapping, self.options | {"invalid_row_policy": "skip"}
        )
        self.assertEqual(result["statistics"]["interactions"], 1)
        self.assertEqual(result["quality_report"]["skipped_rows"], 2)

    def test_invalid_file_mapping_and_encoding(self):
        self.error(
            self.service.import_dataset(self.file, {"uid": "user_id"}, self.options),
            "INVALID_ARGUMENT",
        )
        self.error(
            self.service.preview_dataset(self.file, {"encoding": "no-such-codec"}),
            "INVALID_ARGUMENT",
        )
        self.error(
            self.service.preview_dataset({"uri": "https://example.com/d.csv"}), "INVALID_ARGUMENT"
        )
        self.error(
            self.service.preview_dataset({"uri": str(self.root / "absent.csv")}), "NOT_FOUND"
        )

    def test_no_header_and_bom(self):
        self.source.write_text(chr(0xFEFF) + "u1,i1,10\nu1,i2,20\n")
        opts = self.options | {"has_header": False, "fieldnames": ["uid", "iid", "time"]}
        result = self.service.import_dataset(
            self.file, {"uid": "user_id", "iid": "item_id", "time": "timestamp"}, opts
        )
        self.assertEqual(result["statistics"]["interactions"], 2)

    def test_inter_types_tsv_and_export_roundtrip(self):
        path = self.root / "input.inter"
        path.write_text(
            "user_id:token\titem_id:token\ttimestamp:float\ttags:token_seq\n"
            "u\ti\t100\ta b\nu\tj\t200\tc\n"
        )
        result = self.service.import_dataset(
            {"uri": str(path)},
            {f: f for f in ("user_id", "item_id", "timestamp", "tags")},
            self.options,
        )
        ref = result["dataset_ref"]
        self.assertEqual(
            next(r for r in self.service.get_interactions(ref)["items"] if r["item_id"] == "i")[
                "tags"
            ],
            ["a", "b"],
        )
        for fmt in ("csv", "tsv", "inter", "json"):
            exported = self.service.export_dataset(ref, format=fmt)
            self.assertNotIn("error", exported)
            data = Path(exported["file_ref"]["uri"]).read_bytes()
            self.assertEqual(
                exported["file_ref"]["checksum"], "sha256:" + hashlib.sha256(data).hexdigest()
            )
        inter = self.service.export_dataset(ref, format="inter")
        again = self.service.import_dataset(
            inter["file_ref"], {f: f for f in self.service.get_dataset(ref)["fields"]}, self.options
        )
        self.assertEqual(
            self.service.get_interactions(ref)["items"],
            self.service.get_interactions(again["dataset_ref"])["items"],
        )

    def test_timestamp_units_and_timezone(self):
        self.source.write_text("uid,iid,time\nu,i,1700000000000\n")
        mapping = {"uid": "user_id", "iid": "item_id", "time": "timestamp"}
        out = self.service.import_dataset(
            self.file, mapping, self.options | {"timestamp_unit": "ms"}
        )
        rows = self.service.get_interactions(out["dataset_ref"])["items"]
        self.assertEqual(rows[0]["timestamp"], 1700000000)
        self.source.write_text("uid,iid,time\nu,i,2024-01-01T08:00:00\n")
        out = self.service.import_dataset(
            self.file,
            mapping,
            self.options | {"timestamp_unit": "iso", "source_timezone": "Asia/Shanghai"},
        )
        self.assertEqual(
            self.service.get_interactions(out["dataset_ref"])["items"][0]["timestamp"], 1704067200
        )

    def test_nonfinite_time_and_duplicate_record_ids(self):
        self.source.write_text("id,uid,iid,time\ne,u,i,NaN\n")
        mapping = {"id": "interaction_id", "uid": "user_id", "iid": "item_id", "time": "timestamp"}
        self.error(
            self.service.import_dataset(self.file, mapping, self.options), "INVALID_ARGUMENT"
        )
        self.source.write_text("id,uid,iid,time\ne,u,i,1\ne,u,j,2\n")
        self.error(
            self.service.import_dataset(self.file, mapping, self.options), "INVALID_ARGUMENT"
        )

    def test_attribute_queries_preserve_order_and_report_missing(self):
        ref = self.imported(
            items=[{"item_id": "i1", "title": "真实标题"}], users=[{"user_id": "u1", "age": 20}]
        )
        items = self.service.get_items(ref, ["missing", "i1", "i1"], ["title", "image"])
        self.assertEqual(items["missing_ids"], ["missing"])
        self.assertEqual(len(items["items"]), 2)
        self.assertEqual(items["missing_fields"][0]["fields"], ["image"])
        self.assertEqual(self.service.get_users(ref, ["u1"])["items"][0]["age"], 20)
        self.error(self.service.get_items(ref, ["i"] * 1001), "INVALID_ARGUMENT")

    def test_attribute_file_and_missing_table(self):
        path = self.root / "item.tsv"
        path.write_text("iid\ttitle\ni1\t灯\n")
        ref = self.imported(
            items={"file_ref": {"uri": str(path)}, "mapping": {"iid": "item_id", "title": "title"}}
        )
        self.assertEqual(self.service.get_items(ref, ["i1"])["items"][0]["title"], "灯")
        ref2 = self.imported(name="无属性")
        self.assertEqual(self.service.get_items(ref2, ["i1"])["missing_ids"], ["i1"])

    def test_search_versioning_and_unknown_filters(self):
        ref = self.imported(dataset_id="chosen")
        self.assertEqual(self.service.list_datasets({"keyword": "临时"})["total"], 1)
        self.assertEqual(self.service.list_datasets({"keyword": "不存在"})["total"], 0)
        self.error(self.service.list_datasets({"typo": "x"}), "INVALID_ARGUMENT")
        self.error(self.service.get_dataset({"dataset_id": "chosen"}), "INVALID_ARGUMENT")
        self.assertEqual(self.service.list_dataset_versions(ref["dataset_id"])["total"], 1)

    def test_paging_is_bound_to_query_limit_and_version(self):
        ref = self.imported()
        one = self.service.get_interactions(ref, limit=3)
        two = self.service.get_interactions(ref, cursor=one["next_cursor"], limit=3)
        self.assertFalse(
            {r["interaction_id"] for r in one["items"]}
            & {r["interaction_id"] for r in two["items"]}
        )
        self.error(
            self.service.get_interactions(ref, cursor=one["next_cursor"], limit=4),
            "INVALID_ARGUMENT",
        )
        self.error(
            self.service.get_interactions(ref, {"user_ids": ["u1"]}, one["next_cursor"], 3),
            "INVALID_ARGUMENT",
        )
        self.error(self.service.get_interactions(ref, cursor="invalid"), "INVALID_ARGUMENT")

    def test_filters_intersect_and_wrong_split_version_rejected(self):
        ref = self.imported()
        split = self.split(ref)
        chosen = self.service.get_interactions(ref, {"user_ids": ["u1"], "item_ids": ["i1"]})
        self.assertEqual(len(chosen["items"]), 1)
        self.error(
            self.service.get_interactions(ref, {"split_id": split["split_ref"]["split_id"]}),
            "INVALID_ARGUMENT",
        )
        other = self.imported(name="other")
        self.error(
            self.service.get_interactions(
                other, {"split_id": split["split_ref"]["split_id"], "subset": "train"}
            ),
            "DATA_INCOMPATIBLE",
        )

    def test_cleaning_creates_version_and_keeps_ids_mapping_and_parent(self):
        ref = self.imported()
        rules = [{"type": "outliers", "field": "timestamp", "max": 300, "action": "drop"}]
        out = self.service.prepare_dataset(ref, rules, "clean")
        self.assertEqual(out["before"], 20)
        self.assertEqual(out["after"], 10)
        self.assertEqual(out, self.service.prepare_dataset(ref, rules, "clean"))
        self.assertEqual(self.service.get_dataset_statistics(ref)["interactions"], 20)
        self.assertEqual(
            self.service.get_id_mapping(ref)["mapping"],
            self.service.get_id_mapping(out["dataset_ref"])["mapping"],
        )
        old_ids = {r["interaction_id"] for r in self.service.get_interactions(ref)["items"]}
        self.assertTrue(
            {
                r["interaction_id"]
                for r in self.service.get_interactions(out["dataset_ref"])["items"]
            }
            <= old_ids
        )
        self.assertEqual(self.service.list_dataset_versions(ref["dataset_id"])["total"], 2)
        self.error(self.service.delete_dataset(ref), "RESOURCE_IN_USE")

    def test_missing_drop_fill_and_outlier_clip(self):
        self.source.write_text("uid,iid,time,rating\nu,i,1,\nu,j,2,8\n")
        self.mapping = {
            k: v for k, v in self.mapping.items() if k in ("uid", "iid", "time", "rating")
        }
        ref = self.imported()
        self.assertFalse(self.service.validate_dataset(ref)["valid"])
        out = self.service.prepare_dataset(
            ref,
            [
                {"type": "missing", "fields": ["rating"], "action": "fill", "value": 3},
                {"type": "outliers", "field": "rating", "min": 1, "max": 5, "action": "clip"},
            ],
        )
        self.assertEqual(
            sorted(r["rating"] for r in self.service.get_interactions(out["dataset_ref"])["items"]),
            [3, 5],
        )
        dropped = self.service.prepare_dataset(ref, [{"type": "missing", "fields": ["rating"]}])
        self.assertEqual(dropped["after"], 1)

    def test_repeated_user_item_are_not_duplicate_events(self):
        self.source.write_text("uid,iid,time\nu,i,1\nu,i,2\nu,i,2\n")
        self.mapping = {k: v for k, v in self.mapping.items() if k in ("uid", "iid", "time")}
        ref = self.imported()
        report = self.service.validate_dataset(ref)
        self.assertEqual(report["counts"]["DUPLICATE_EVENT"], 1)
        self.assertEqual(report, self.service.get_quality_report(report["report_id"]))
        bad = self.service.prepare_dataset(
            ref, [{"type": "duplicates", "fields": ["user_id", "item_id"]}]
        )
        self.error(bad, "INVALID_ARGUMENT")
        good = self.service.prepare_dataset(
            ref,
            [
                {
                    "type": "duplicates",
                    "fields": ["user_id", "item_id", "timestamp"],
                    "keep": "first",
                }
            ],
        )
        self.assertEqual(good["after"], 2)

    def test_low_frequency_iterative_convergence(self):
        self.source.write_text("uid,iid,time\nu1,i1,1\nu1,i2,2\nu2,i2,3\nu2,i3,4\n")
        self.mapping = {k: v for k, v in self.mapping.items() if k in ("uid", "iid", "time")}
        ref = self.imported()
        out = self.service.prepare_dataset(
            ref,
            [
                {
                    "type": "low_frequency",
                    "group_by": "user_id",
                    "min_count": 2,
                    "mode": "iterative",
                },
                {
                    "type": "low_frequency",
                    "group_by": "item_id",
                    "min_count": 2,
                    "mode": "iterative",
                },
            ],
        )
        self.assertEqual(out["after"], 0)

    def test_invalid_cleaning_rolls_back_new_version(self):
        ref = self.imported()
        self.error(self.service.prepare_dataset(ref, [{"type": "unknown"}]), "INVALID_ARGUMENT")
        self.assertEqual(self.service.list_dataset_versions(ref["dataset_id"])["total"], 1)

    def test_split_exact_partition_counts_reproducible_after_restart(self):
        ref = self.imported()
        split = self.split(ref)
        self.assertEqual(split["counts"], {"train": 16, "validation": 2, "test": 2, "excluded": 0})
        ids = [i for part in split["members"].values() for i in part]
        self.assertEqual(len(ids), len(set(ids)))
        other = DatasetService(self.root / "store")
        self.assertEqual(other.create_split(ref, split["rules"]), split)
        self.assertEqual(other.get_split(split["split_ref"]["split_id"]), split)
        for part, file in split["manifests"].items():
            self.assertEqual(json.loads(Path(file["uri"]).read_text()), split["members"][part])
        for fmt in ("json", "csv"):
            self.assertNotIn(
                "error", self.service.export_split(split["split_ref"]["split_id"], fmt)
            )

    def test_split_random_seed_and_request_conflict(self):
        ref = self.imported()
        first = self.split(ref, order="random", seed=11)
        self.assertEqual(first, self.service.create_split(ref, first["rules"], "split"))
        second = self.split(ref, order="random", seed=12)
        self.assertNotEqual(first["members"], second["members"])
        self.error(self.service.create_split(ref, second["rules"], "split"), "CONFLICT")

    def test_leave_last_and_short_policies(self):
        ref = self.imported()
        split = self.split(ref, method="leave_last", holdout={"validation": 1, "test": 1})
        self.assertEqual(split["counts"]["test"], 2)
        small = self.service.prepare_dataset(
            ref, [{"type": "outliers", "field": "timestamp", "max": 180, "action": "drop"}]
        )["dataset_ref"]
        spec = split["rules"] | {
            "method": "ratio",
            "ratios": {"train": 0.8, "validation": 0.1, "test": 0.1},
        }
        self.error(self.service.create_split(small, spec), "INVALID_ARGUMENT")
        for policy in ("train_only", "exclude"):
            out = self.service.create_split(small, spec | {"short_group_policy": policy})
            self.assertEqual(out["counts"]["train" if policy == "train_only" else "excluded"], 6)
            self.assertTrue(out["report"]["warnings"])

    def test_invalid_split_ratios_order_and_seed(self):
        ref = self.imported()
        spec = self.split(ref)["rules"]
        for changed in (
            {"seed": -1},
            {"ratios": {"train": 1, "validation": 1, "test": 0}},
            {"method": "leave_last", "order": "random", "holdout": {"validation": 1, "test": 1}},
        ):
            self.error(self.service.create_split(ref, spec | changed), "INVALID_ARGUMENT")

    def test_history_exclusive_cutoff_full_manifest_and_pagination(self):
        ref = self.imported()
        first = self.service.get_history(ref, {"user_id": "u1"}, {"before_timestamp": 300}, limit=2)
        second = self.service.get_history(
            ref, {"user_id": "u1"}, {"before_timestamp": 300}, cursor=first["next_cursor"], limit=2
        )
        self.assertEqual(first["total"], 4)
        self.assertEqual(first["history_ref"], second["history_ref"])
        self.assertEqual(len(json.loads(Path(first["history_ref"]["manifest_uri"]).read_text())), 4)
        self.assertTrue(all(r["timestamp"] < 300 for r in first["items"] + second["items"]))
        target = self.service.get_history(ref, {"user_id": "u1"}, {"before_event_order": 5})
        self.assertEqual(target["total"], 4)
        row = self.service.get_history(ref, {"user_id": "u1"}, {"before_timestamp": 360})["items"][
            -1
        ]
        by_id = self.service.get_history(
            ref, {"user_id": "u1"}, {"before_interaction_id": row["interaction_id"]}
        )
        self.assertEqual(by_id["total"], 4)

    def test_history_never_uses_validation_or_test_when_train_requested(self):
        ref = self.imported()
        split = self.split(ref)
        out = self.service.get_history(
            ref,
            {"user_id": "u1"},
            {
                "before_timestamp": 10000,
                "split_id": split["split_ref"]["split_id"],
                "subset": "train",
            },
        )
        allowed = set(split["members"]["train"])
        self.assertEqual(out["total"], 8)
        self.assertTrue({r["interaction_id"] for r in out["items"]} <= allowed)

    def test_unknown_history_and_wrong_boundary(self):
        ref = self.imported()
        self.error(
            self.service.get_history(ref, {"user_id": "absent"}, {"before_timestamp": 10}),
            "UNKNOWN_ID",
        )
        self.error(self.service.get_history(ref, {"user_id": "u1"}, {}), "INVALID_ARGUMENT")
        foreign = self.service.get_history(ref, {"user_id": "u2"}, {"before_timestamp": 1000})[
            "items"
        ][0]
        self.error(
            self.service.get_history(
                ref, {"user_id": "u1"}, {"before_interaction_id": foreign["interaction_id"]}
            ),
            "INVALID_ARGUMENT",
        )

    def test_sessions_must_not_be_concatenated(self):
        self.source.write_text("uid,iid,time,session\nu,i,1,a\nu,j,2,b\n")
        self.mapping = {
            k: v for k, v in self.mapping.items() if k in ("uid", "iid", "time", "session")
        }
        ref = self.imported(group_by=["user_id", "sequence_id"])
        self.error(
            self.service.get_history(ref, {"user_id": "u"}, {"before_timestamp": 10}),
            "AMBIGUOUS_HISTORY",
        )
        self.assertEqual(
            self.service.get_history(
                ref, {"user_id": "u", "sequence_id": "a"}, {"before_timestamp": 10}
            )["total"],
            1,
        )

    def test_tied_timestamps_need_source_order(self):
        self.source.write_text("uid,iid,time\nu,i,1\nu,j,1\n")
        self.mapping = {k: v for k, v in self.mapping.items() if k in ("uid", "iid", "time")}
        ref = self.imported()
        self.error(
            self.service.get_history(ref, {"user_id": "u"}, {"before_timestamp": 2}),
            "ORDER_UNDEFINED",
        )
        self.source.write_text("uid,iid,time,order\nu,i,1,2\nu,j,1,1\n")
        self.mapping["order"] = "event_order"
        ref2 = self.imported()
        self.assertEqual(
            [
                r["item_id"]
                for r in self.service.get_history(ref2, {"user_id": "u"}, {"before_timestamp": 2})[
                    "items"
                ]
            ],
            ["j", "i"],
        )

    def test_order_only_without_session_or_timestamp(self):
        self.source.write_text("uid,iid,order\nu,i,1\nu,j,2\n")
        self.mapping = {"uid": "user_id", "iid": "item_id", "order": "event_order"}
        ref = self.imported(sequence_required=True)
        out = self.service.get_history(ref, {"user_id": "u"}, {"before_event_order": 2})
        self.assertEqual(out["total"], 1)
        self.assertNotIn("sequence_id", out["items"][0])

    def test_deletion_external_references_and_shared_files(self):
        ref = self.imported()
        source = self.service.get_dataset(ref)["original_ref"]["uri"]
        other = self.imported(name="共享同一原文件的另一版本")
        self.assertTrue(self.service.register_reference(ref, "model", "m1")["registered"])
        blocked = self.service.delete_dataset(ref)
        self.error(blocked, "RESOURCE_IN_USE")
        self.assertEqual(blocked["error"]["details"]["references"][0]["id"], "m1")
        self.service.release_reference(ref, "model", "m1")
        self.assertTrue(self.service.delete_dataset(ref)["deleted"])
        self.error(self.service.get_dataset(ref), "NOT_FOUND")
        self.assertTrue(Path(source).is_file())
        self.assertEqual(self.service.get_dataset_statistics(other)["interactions"], 20)
        self.assertTrue(self.service.delete_dataset(other)["deleted"])
        self.assertFalse(Path(source).exists())
        self.assertTrue(self.source.exists())

    def test_history_and_split_protect_version(self):
        ref = self.imported()
        self.service.get_history(ref, {"user_id": "u1"}, {"before_timestamp": 120})
        self.split(ref)
        result = self.service.delete_dataset(ref)
        self.error(result, "RESOURCE_IN_USE")
        self.assertEqual(
            {r["type"] for r in result["error"]["details"]["references"]}, {"history", "split"}
        )

    def test_history_snapshot_integrity_and_full_length(self):
        ref = self.imported()
        page = self.service.get_history(ref, {"user_id": "u1"}, {"before_timestamp": 500}, limit=1)
        history = page["history_ref"]
        out = self.service.get_history_snapshot(history)
        self.assertEqual(len(out["items"]), 8)
        self.error(
            self.service.get_history_snapshot(history | {"source_count": 1}), "DATA_INCOMPATIBLE"
        )
        Path(history["manifest_uri"]).write_text("[]")
        self.error(self.service.get_history_snapshot(history), "DATA_INCOMPATIBLE")

    def test_deleted_version_number_never_reused(self):
        ref = self.imported(dataset_id="stable")
        self.assertTrue(self.service.delete_dataset(ref)["deleted"])
        new = self.imported(dataset_id="stable")
        self.assertEqual(new["version"], "v2")
        self.error(self.service.get_dataset(ref), "NOT_FOUND")

    def test_bad_inputs_have_serializable_errors_without_catalog_writes(self):
        ref = self.imported()
        invalid_list: Any = []
        missing_ref: Any = None
        calls: list[Callable[[], JsonObject]] = [
            lambda: self.service.get_dataset_template(
                "csv", {"user_id": "invalid", "item_id": "token"}
            ),
            lambda: self.service.list_datasets({"keyword": 1}),
            lambda: self.service.get_interactions(ref, {"user_ids": 1}),
            lambda: self.service.get_history(ref, invalid_list, {"before_timestamp": 10}),
            lambda: self.service.get_history(ref, {"user_id": "u1"}, {"before_timestamp": "NaN"}),
            lambda: self.service.get_interactions(ref, limit=True),
            lambda: self.service.prepare_dataset(
                ref, [{"type": "missing", "fields": ["nonexistent"]}]
            ),
            lambda: self.service.validate_dataset(ref, {"outliers": 5}),
            lambda: self.service.validate_dataset(
                ref, {"outliers": {"rating": {"min": 5, "max": 1}}}
            ),
            lambda: self.service.create_split(ref, invalid_list),
            lambda: self.service.import_dataset(self.file, invalid_list, self.options),
            lambda: self.service.get_history_snapshot(missing_ref),
        ]
        for call in calls:
            result = call()
            self.error(result, "INVALID_ARGUMENT")
            json.dumps(result, allow_nan=False)
        self.assertEqual(self.service.list_dataset_versions(ref["dataset_id"])["total"], 1)

    def test_request_defaults_are_normalized(self):
        ref = self.imported()
        again = self.service.import_dataset(
            self.file,
            self.mapping,
            self.options
            | {
                "encoding": "utf-8-sig",
                "delimiter": ",",
                "has_header": True,
                "group_by": "user_id",
                "sequence_required": False,
                "seq_separator": " ",
                "timestamp_unit": "s",
                "source_timezone": "UTC",
                "invalid_row_policy": "error",
            },
        )
        self.assertEqual(again["dataset_ref"], ref)

    def test_file_checksum_and_original_name_do_not_change_event_ids(self):
        self.error(
            self.service.preview_dataset(self.file | {"checksum": "sha256:wrong"}),
            "DATA_INCOMPATIBLE",
        )
        ref = self.imported()
        moved = self.root / "moved.csv"
        moved.write_bytes(self.source.read_bytes())
        out = self.service.import_dataset({"uri": str(moved)}, self.mapping, self.options)
        self.assertEqual(out["dataset_ref"], ref)

    def test_attribute_only_items_have_fixed_public_mapping(self):
        ref = self.imported(items=[{"item_id": "catalog-only", "title": "已有商品"}])
        mapping = self.service.get_id_mapping(ref)["mapping"]["item_id"]
        self.assertIn("catalog-only", mapping["token_to_id"])
        self.assertEqual(mapping["padding_id"], 0)
        self.assertIsNone(mapping["id_to_token"][0])

    def test_no_false_cleaning_version_after_report_error(self):
        ref = self.imported()
        out = self.service.prepare_dataset(
            ref, [{"type": "outliers", "field": "rating", "max": 3, "action": "error"}]
        )
        self.error(out, "INVALID_ARGUMENT")
        self.assertEqual(self.service.list_dataset_versions(ref["dataset_id"])["total"], 1)
        self.assertEqual(self.service.get_dataset_statistics(ref)["interactions"], 20)

    def test_split_ties_and_missing_order_are_rejected(self):
        self.source.write_text("uid,iid,time,order\nu,i,1,1\nu,j,1,2\nu,k,2,3\n")
        self.mapping = {
            k: v for k, v in self.mapping.items() if k in ("uid", "iid", "time", "order")
        }
        ref = self.imported()
        spec = {
            "method": "leave_last",
            "group_by": "user_id",
            "order": "chronological",
            "sort_by": ["timestamp"],
            "holdout": {"validation": 1, "test": 1},
            "seed": 1,
        }
        self.error(self.service.create_split(ref, spec), "ORDER_UNDEFINED")
        out = self.service.create_split(ref, spec | {"sort_by": ["timestamp", "event_order"]})
        self.assertEqual(out["counts"]["train"], 1)
        self.assertEqual(out["counts"]["test"], 1)

    def test_cleaning_audit_keeps_real_repeated_clicks(self):
        self.source.write_text("uid,iid,time\nu,i,1\nu,i,2\n")
        self.mapping = {"uid": "user_id", "iid": "item_id", "time": "timestamp"}
        ref = self.imported()
        report = self.service.validate_dataset(ref)
        self.assertTrue(report["valid"])
        self.assertEqual(report["frequency"]["item_id"]["i"], 2)
        self.assertEqual(self.service.validate_dataset(ref, {})["issues"], [])

    def test_daylight_saving_ambiguous_time_is_not_silently_guessed(self):
        self.source.write_text("uid,iid,time\nu,i,2024-11-03T01:30:00\n")
        mapping = {"uid": "user_id", "iid": "item_id", "time": "timestamp"}
        self.error(
            self.service.import_dataset(
                self.file,
                mapping,
                self.options | {"timestamp_unit": "iso", "source_timezone": "America/New_York"},
            ),
            "INVALID_ARGUMENT",
        )

    def test_import_io_failure_rolls_back_files_version_and_request(self):
        with patch.object(self.service, "_report", side_effect=OSError("模拟存储失败")):
            failed = self.service.import_dataset(self.file, self.mapping, self.options, "retry")
        self.error(failed, "EXECUTION_FAILED")
        self.assertEqual(self.service.list_datasets()["total"], 0)
        leftovers = [
            p
            for p in (self.root / "store").rglob("*")
            if p.is_file() and p.name != "catalog.sqlite3"
        ]
        self.assertEqual(leftovers, [])
        retried = self.service.import_dataset(self.file, self.mapping, self.options, "retry")
        self.assertEqual(retried["dataset_ref"]["version"], "v1")

    def test_delete_io_failure_restores_catalog_and_staged_files(self):
        ref = self.imported()
        original = self.service.get_dataset(ref)["original_ref"]["uri"]
        real_remove = self.service.store.remove_file
        count = [0]

        def failing_remove(path):
            count[0] += 1
            if count[0] == 2:
                raise OSError("模拟删除失败")
            real_remove(path)

        with patch.object(self.service.store, "remove_file", side_effect=failing_remove):
            self.error(self.service.delete_dataset(ref), "EXECUTION_FAILED")
        self.assertEqual(self.service.get_dataset_statistics(ref)["interactions"], 20)
        self.assertTrue(Path(original).exists())
        self.assertTrue(self.service.delete_dataset(ref)["deleted"])

    def test_multiline_source_position_is_stable_and_exact(self):
        self.source.write_text('uid,iid,time,note\nu,i,1,"多行\n说明"\nu,j,2,普通\n')
        mapping = {"uid": "user_id", "iid": "item_id", "time": "timestamp", "note": "note"}
        result = self.service.import_dataset(self.file, mapping, self.options)
        ref = result["dataset_ref"]
        rows = self.service.get_interactions(ref)["items"]
        one = next(r for r in rows if r["item_id"] == "i")
        two = next(r for r in rows if r["item_id"] == "j")
        self.assertEqual(one["note"], "多行\n说明")
        self.assertEqual(
            self.service.get_record_source(ref, one["interaction_id"])["source_row"], 2
        )
        self.assertEqual(
            self.service.get_record_source(ref, two["interaction_id"])["source_row"], 4
        )

    def test_empty_history_is_valid_and_still_references_full_empty_snapshot(self):
        ref = self.imported()
        out = self.service.get_history(ref, {"user_id": "u1"}, {"before_timestamp": 0})
        self.assertEqual(out["items"], [])
        self.assertIsNone(out["next_cursor"])
        self.assertEqual(self.service.get_history_snapshot(out["history_ref"])["total"], 0)

    def test_existing_content_addressed_file_corruption_is_detected(self):
        out = self.service.get_dataset_template("csv")
        Path(out["file_ref"]["uri"]).write_text("已篡改")
        self.error(self.service.get_dataset_template("csv"), "DATA_INCOMPATIBLE")

    def test_attribute_atomic_sequences_and_user_attributes(self):
        path = self.root / "users.inter"
        path.write_text("user_id:token\tinterests:token_seq\tvalues:float_seq\nu1\ta b\t1 2\n")
        ref = self.imported(
            users={
                "file_ref": {"uri": str(path)},
                "mapping": {"user_id": "user_id", "interests": "interests", "values": "values"},
            }
        )
        row = self.service.get_users(ref, ["u1"])["items"][0]
        self.assertEqual(row["interests"], ["a", "b"])
        self.assertEqual(row["values"], [1, 2])

    def test_preview_streams_instead_of_buffering_the_whole_file(self):
        expected = "sha256:" + hashlib.sha256(self.source.read_bytes()).hexdigest()
        with patch.object(Path, "read_bytes", side_effect=AssertionError("不应整文件载入")):
            preview = self.service.preview_dataset(self.file)
        self.assertNotIn("error", preview)
        self.assertEqual(len(preview["items"]), 10)
        self.assertEqual(preview["checksum"], expected)

    def test_statistics_and_history_use_configured_composite_groups(self):
        self.source.write_text(
            "uid,iid,time,domain\nu,i1,1,a\nu,i2,2,a\nu,i3,3,b\nu,i4,4,b\nu,i5,5,b\n"
        )
        result = self.service.import_dataset(
            self.file,
            {"uid": "user_id", "iid": "item_id", "time": "timestamp", "domain": "domain"},
            self.options | {"group_by": ["user_id", "domain"]},
        )
        ref = result["dataset_ref"]
        stats = self.service.get_dataset_statistics(ref)
        self.assertEqual(stats["groups"], 2)
        self.assertEqual(stats["history_lengths"], {"min": 2, "max": 3, "mean": 2.5})
        self.error(
            self.service.get_history(ref, {"user_id": "u"}, {"before_timestamp": 6}),
            "AMBIGUOUS_HISTORY",
        )
        self.assertEqual(
            self.service.get_history(ref, {"user_id": "u", "domain": "b"}, {"before_timestamp": 6})[
                "total"
            ],
            3,
        )

    def test_search_keeps_history_names_and_shows_latest_name(self):
        self.imported(dataset_id="renamed", name="原始名称", source={"name": "历史来源"})
        self.imported(dataset_id="renamed", name="最新名称")
        for keyword in ("原始名称", "最新名称", "历史来源"):
            page = self.service.list_datasets({"keyword": keyword})
            self.assertEqual(page["total"], 1)
            self.assertEqual(page["items"][0]["name"], "最新名称")
            self.assertEqual(page["items"][0]["versions"], ["v1", "v2"])

    def test_optional_file_format_uses_extension(self):
        result = self.service.import_dataset(
            self.file | {"format": None}, self.mapping, self.options
        )
        self.assertNotIn("error", result)
        self.assertEqual(result["statistics"]["interactions"], 20)
        self.assertIn("timestamp", result["fields"])

    def test_parser_rejects_invalid_option_types(self):
        for opts in (
            {"has_header": "false"},
            {"encoding": 42},
            {"seq_separator": ""},
            {"sequence_required": "false"},
        ):
            with self.subTest(options=opts):
                self.error(
                    self.service.import_dataset(self.file, self.mapping, self.options | opts),
                    "INVALID_ARGUMENT",
                )
        self.assertEqual(self.service.list_datasets()["total"], 0)

    def test_no_header_requires_text_field_names(self):
        self.source.write_text("u,i,1\n")
        for fields in (None, ["uid", "iid", 7]):
            self.error(
                self.service.preview_dataset(
                    self.file, {"has_header": False, "fieldnames": fields}
                ),
                "INVALID_ARGUMENT",
            )

    def test_quality_rejects_unknown_duplicate_fields_and_non_boolean_switches(self):
        ref = self.imported()
        for checks in (
            {"duplicates": {"fields": ["absent"]}},
            {"duplicates": {}},
            {"duplicates": {"fields": ["timestamp"], "typo": True}},
            {"duplicates": 1},
            {"missing": "false"},
            {"frequency": []},
        ):
            with self.subTest(checks=checks):
                self.error(self.service.validate_dataset(ref, checks), "INVALID_ARGUMENT")

    def test_quality_compares_numeric_bounds_after_conversion(self):
        ref = self.imported()
        self.error(
            self.service.validate_dataset(ref, {"outliers": {"rating": {"min": "10", "max": "2"}}}),
            "INVALID_ARGUMENT",
        )
        report = self.service.validate_dataset(
            ref, {"outliers": {"rating": {"min": "2", "max": "10"}}}
        )
        self.assertTrue(report["valid"])

    def test_invalid_numeric_data_is_a_quality_issue(self):
        self.source.write_text("uid,iid,note\nu,i,文字\n")
        result = self.service.import_dataset(
            self.file, {"uid": "user_id", "iid": "item_id", "note": "note"}, self.options
        )
        report = self.service.validate_dataset(
            result["dataset_ref"], {"outliers": {"note": {"min": 0}}}
        )
        self.assertNotIn("error", report)
        self.assertFalse(report["valid"])
        self.assertEqual(report["counts"], {"FORMAT": 1})

    def test_cleaning_request_normalizes_equivalent_rules(self):
        ref = self.imported()
        first = self.service.prepare_dataset(
            ref, [{"type": "outliers", "field": "rating", "max": "3"}], "normalized-clean"
        )
        again = self.service.prepare_dataset(
            ref,
            {"steps": [{"type": "outliers", "field": "rating", "max": 3, "action": "drop"}]},
            "normalized-clean",
        )
        self.assertNotIn("error", first)
        self.assertEqual(first, again)
        self.assertEqual(self.service.list_dataset_versions(ref["dataset_id"])["total"], 2)

    def test_lexical_fields_cannot_supply_event_order(self):
        ref = self.imported()
        spec = self.split(ref)["rules"]
        for fields in (["timestamp", "item_id"], ["interaction_id", "timestamp"]):
            self.error(
                self.service.create_split(ref, spec | {"sort_by": fields}), "ORDER_UNDEFINED"
            )

    def test_random_split_normalizes_irrelevant_sort_and_holdout(self):
        ref = self.imported()
        spec = self.split(ref)["rules"] | {"order": "random"}
        first = self.service.create_split(ref, spec, "normalized-random")
        spec.pop("sort_by")
        again = self.service.create_split(
            ref, spec | {"holdout": {"validation": 99, "test": 99}}, "normalized-random"
        )
        self.assertEqual(first, again)
        self.assertNotIn("sort_by", first["rules"])
        self.assertNotIn("holdout", first["rules"])

    def test_split_report_explains_empty_sets_and_partition_checks(self):
        ref = self.imported()
        result = self.split(ref, ratios={"train": 1, "validation": 0, "test": 0})
        self.assertEqual(result["counts"]["train"], 20)
        report = result["report"]
        self.assertEqual({s["subset"] for s in report["empty_subsets"]}, {"validation", "test"})
        self.assertTrue(all(s["reason"] for s in report["empty_subsets"]))
        self.assertTrue(report["partition_check"]["valid"])
        self.assertEqual(report["partition_check"]["participating_count"], 20)
        self.assertEqual(report["order_check"]["checked_groups"], 2)

    def test_train_history_ignores_held_out_order_ambiguity(self):
        self.source.write_text("id,uid,iid,time\na,u,i,1\nb,u,j,1\n")
        result = self.service.import_dataset(
            self.file,
            {"id": "interaction_id", "uid": "user_id", "iid": "item_id", "time": "timestamp"},
            self.options,
        )
        ref = result["dataset_ref"]
        split = self.service.create_split(
            ref,
            {
                "method": "ratio",
                "group_by": "user_id",
                "order": "random",
                "ratios": {"train": 0.5, "validation": 0.5, "test": 0},
                "seed": 42,
            },
        )
        self.assertNotIn("error", split)
        self.error(
            self.service.get_history(ref, {"user_id": "u"}, {"before_timestamp": 2}),
            "ORDER_UNDEFINED",
        )
        history = self.service.get_history(
            ref,
            {"user_id": "u"},
            {"before_timestamp": 2, "split_id": split["split_ref"]["split_id"], "subset": "train"},
        )
        self.assertEqual([r["interaction_id"] for r in history["items"]], split["members"]["train"])

    def test_held_out_target_can_anchor_train_history(self):
        ref = self.imported()
        split = self.split(ref)
        targets = self.service.get_interactions(
            ref,
            {
                "user_ids": ["u1"],
                "split_id": split["split_ref"]["split_id"],
                "subset": "validation",
            },
        )["items"]
        out = self.service.get_history(
            ref,
            {"user_id": "u1"},
            {
                "before_interaction_id": targets[0]["interaction_id"],
                "split_id": split["split_ref"]["split_id"],
                "subset": "train",
            },
        )
        self.assertEqual(out["total"], 8)
        self.assertTrue(all(r["timestamp"] < targets[0]["timestamp"] for r in out["items"]))
        self.assertNotIn(targets[0]["interaction_id"], [r["interaction_id"] for r in out["items"]])

    def test_released_derived_version_allows_parent_deletion(self):
        parent = self.imported()
        child = self.service.prepare_dataset(parent, [])["dataset_ref"]
        self.error(self.service.delete_dataset(parent), "RESOURCE_IN_USE")
        self.assertTrue(self.service.delete_dataset(child)["deleted"])
        self.assertEqual(self.service.get_dataset_statistics(parent)["interactions"], 20)
        self.assertTrue(self.service.delete_dataset(parent)["deleted"])

    def test_existing_versions_are_part_of_search_snapshot(self):
        ref = self.imported(dataset_id="first")
        self.imported(dataset_id="second")
        page = self.service.list_datasets(limit=1)
        self.service.prepare_dataset(ref, [])
        self.error(
            self.service.list_datasets(cursor=page["next_cursor"], limit=1), "INVALID_ARGUMENT"
        )


if __name__ == "__main__":
    unittest.main()
