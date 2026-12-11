"""公共支撑：SQLite 持久化、文件保存与内容校验。"""

import hashlib
import json
import sqlite3
import uuid
from collections.abc import Iterable, Iterator
from contextlib import contextmanager
from pathlib import Path
from threading import RLock
from typing import Any

from ._types import FileReference
from .errors import require


# 公共支撑：内容校验
def canonical(value: Any) -> str:
    return json.dumps(
        value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False
    )


def digest(value: Any) -> str:
    return hashlib.sha256(canonical(value).encode()).hexdigest()


def checksum(data: bytes) -> str:
    return "sha256:" + hashlib.sha256(data).hexdigest()


def file_blocks(path: Path) -> Iterator[bytes]:
    with path.open("rb") as stream:
        yield from iter(lambda: stream.read(1024 * 1024), b"")


def file_checksum(path: Path) -> str:
    hasher = hashlib.sha256()
    for block in file_blocks(path):
        hasher.update(block)
    return "sha256:" + hasher.hexdigest()


# 公共支撑：数据持久化与事务管理
class Storage:
    def __init__(self, root: str | Path) -> None:
        self.root = Path(root).expanduser().resolve()
        self.lock = RLock()
        self.pending: list[Path] = []
        self.removed: list[tuple[Path, Path]] = []
        self.root.mkdir(parents=True, exist_ok=True)
        with self.transaction() as db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS objects (
                    kind TEXT, id TEXT, payload TEXT NOT NULL,
                    PRIMARY KEY(kind,id));
                CREATE TABLE IF NOT EXISTS records (
                    version_key TEXT, interaction_id TEXT, user_id TEXT, item_id TEXT,
                    sequence_id TEXT, timestamp REAL, event_order REAL, payload TEXT,
                    PRIMARY KEY(version_key,interaction_id));
                CREATE INDEX IF NOT EXISTS history_idx
                    ON records(version_key,user_id,timestamp,event_order);
                CREATE TABLE IF NOT EXISTS dependencies (
                    version_key TEXT, kind TEXT, owner TEXT,
                    PRIMARY KEY(version_key,kind,owner));
                CREATE INDEX IF NOT EXISTS records_item_idx ON records(version_key,item_id);
                CREATE TABLE IF NOT EXISTS attributes (
                    version_key TEXT, kind TEXT, id TEXT, payload TEXT,
                    PRIMARY KEY(version_key,kind,id));
                CREATE TABLE IF NOT EXISTS origins (
                    version_key TEXT, interaction_id TEXT, source_row INTEGER, raw TEXT,
                    PRIMARY KEY(version_key,interaction_id));
                CREATE TABLE IF NOT EXISTS requests (
                    operation TEXT, key TEXT, fingerprint TEXT, result TEXT,
                    PRIMARY KEY(operation,key));
            """)

    @contextmanager
    def transaction(self) -> Iterator[sqlite3.Connection]:
        with self.lock:
            db = sqlite3.connect(self.root / "catalog.sqlite3", timeout=30)
            db.row_factory = sqlite3.Row
            self.pending = []
            self.removed = []
            committed = False
            try:
                db.execute("BEGIN IMMEDIATE")
                yield db
                db.commit()
                committed = True
            except BaseException:
                db.rollback()
                for path in self.pending:
                    path.unlink(missing_ok=True)
                for original, staged in self.removed:
                    staged.replace(original)
                raise
            finally:
                if committed:
                    for _, staged in self.removed:
                        staged.unlink(missing_ok=True)
                self.pending = []
                self.removed = []
                db.close()

    # 公共支撑：受管文件保存与清理
    def put_file(self, category: str, data: bytes, suffix: str) -> FileReference:
        directory = self.root / category
        directory.mkdir(parents=True, exist_ok=True)
        path = directory / (hashlib.sha256(data).hexdigest() + suffix)
        if not path.exists():
            with path.open("xb") as stream:
                self.pending.append(path)
                stream.write(data)
        else:
            require(
                path.is_file() and file_checksum(path) == checksum(data),
                "已有内容寻址文件校验失败",
                code="DATA_INCOMPATIBLE",
            )
        return {
            "uri": str(path),
            "filename": path.name,
            "format": suffix.lstrip("."),
            "size_bytes": len(data),
            "checksum": checksum(data),
        }

    def put_json(self, category: str, value: Any) -> FileReference:
        return self.put_file(category, canonical(value).encode(), ".json")

    def remove_file(self, path: str | Path) -> None:
        path = Path(path).resolve()
        if not path.is_relative_to(self.root) or not path.is_file():
            return
        trash = self.root / ".trash"
        trash.mkdir(exist_ok=True)
        staged = trash / uuid.uuid4().hex
        path.replace(staged)
        self.removed.append((path, staged))

    def put_stream(self, category: str, chunks: Iterable[bytes], suffix: str) -> FileReference:
        directory = self.root / category
        directory.mkdir(parents=True, exist_ok=True)
        temporary = directory / (".pending-" + uuid.uuid4().hex)
        self.pending.append(temporary)
        hasher = hashlib.sha256()
        size = 0
        with temporary.open("xb") as stream:
            for block in chunks:
                stream.write(block)
                hasher.update(block)
                size += len(block)
        path = directory / (hasher.hexdigest() + suffix)
        if path.exists():
            require(
                file_checksum(path) == "sha256:" + hasher.hexdigest(),
                "已有大文件校验失败",
                code="DATA_INCOMPATIBLE",
            )
            temporary.unlink()
        else:
            temporary.replace(path)
            self.pending.append(path)
        return {
            "uri": str(path),
            "filename": path.name,
            "format": suffix.lstrip("."),
            "size_bytes": size,
            "checksum": "sha256:" + hasher.hexdigest(),
        }
