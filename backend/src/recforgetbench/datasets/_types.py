"""公共支撑：数据引用、记录与服务协议类型。"""

from __future__ import annotations

import sqlite3
from typing import TYPE_CHECKING, Any, Protocol

if TYPE_CHECKING:
    from .storage import Storage

JsonObject = dict[str, Any]
Record = dict[str, Any]
DatasetReference = dict[str, str]
FileReference = dict[str, Any]


class DatasetBackend(Protocol):
    store: Storage

    @property
    def db(self) -> sqlite3.Connection:
        """内部接口：取得当前事务连接。"""
        ...

    @db.setter
    def db(self, connection: sqlite3.Connection | None) -> None:
        """内部接口：绑定或解除当前事务连接。"""
        ...

    def _get(self, kind: str, identity: str) -> JsonObject:
        """内部接口：按类型和编号读取登记对象。"""
        ...

    def _put(self, kind: str, identity: str, value: Any) -> None:
        """内部接口：按类型和编号保存不可变对象。"""
        ...

    def _version(self, dataset_ref: Any) -> JsonObject:
        """内部接口：读取指定数据版本的元数据。"""
        ...

    def _replay(self, operation: str, key: str | None, value: Any) -> JsonObject | None:
        """内部接口：查找同一请求键已保存的结果。"""
        ...

    def _remember(
        self, operation: str, key: str | None, value: Any, result: JsonObject
    ) -> JsonObject:
        """内部接口：保存成功请求的幂等结果。"""
        ...

    def _next_ref(self, dataset_id: str) -> DatasetReference:
        """内部接口：为数据集分配新版本引用。"""
        ...

    def _report(self, ref: DatasetReference, content: JsonObject) -> JsonObject:
        """内部接口：保存质量报告并返回报告引用。"""
        ...

    def _dependency(self, dataset_ref: Any, kind: str, owner: str) -> None:
        """内部接口：登记数据版本的消费者引用。"""
        ...
