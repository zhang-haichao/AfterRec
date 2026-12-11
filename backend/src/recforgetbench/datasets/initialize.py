"""数据接入与管理：All Beauty 初始化命令。"""

import argparse
import json
from pathlib import Path

from .service import DatasetService

DEFAULT_STORAGE = Path(__file__).resolve().parent / ".local" / "all-beauty"


def main() -> int:
    parser = argparse.ArgumentParser(description="登记 All Beauty 为唯一初始数据集")
    parser.add_argument("--reviews", type=Path, help="All_Beauty.jsonl.gz 的本地路径")
    parser.add_argument("--metadata", type=Path, help="meta_All_Beauty.jsonl.gz 的本地路径")
    parser.add_argument("--storage-root", type=Path, default=DEFAULT_STORAGE, help="持久化目录")
    parser.add_argument("--status", action="store_true", help="查看已经登记的初始版本")
    args = parser.parse_args()
    if not args.status and (args.reviews is None or args.metadata is None):
        parser.error("初始化必须同时提供 --reviews 与 --metadata")
    service = DatasetService(args.storage_root)
    result = (
        service.get_initial_dataset()
        if args.status
        else service.initialize_all_beauty(
            {"uri": str(args.reviews)},
            {"uri": str(args.metadata)},
            request_key="all-beauty-initial-v1",
        )
    )
    print(json.dumps(result, ensure_ascii=False, indent=2, allow_nan=False))
    return 1 if "error" in result else 0


if __name__ == "__main__":
    raise SystemExit(main())
