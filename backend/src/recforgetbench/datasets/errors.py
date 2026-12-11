"""公共支撑：参数校验、统一错误与接口事务。"""

import sqlite3
from functools import wraps
from typing import TYPE_CHECKING, Callable, ParamSpec, cast

from ._types import JsonObject

if TYPE_CHECKING:
    from ._types import DatasetBackend

P = ParamSpec("P")


class DatasetError(Exception):
    def __init__(
        self, code: str, message: str, field: str | None = None, details: JsonObject | None = None
    ) -> None:
        super().__init__(message)
        self.error = {
            "code": code,
            "message": message,
            "field": field,
            "details": details or {},
            "retryable": False,
        }


def require(
    condition: object,
    message: str,
    field: str | None = None,
    code: str = "INVALID_ARGUMENT",
    details: JsonObject | None = None,
) -> None:
    if not condition:
        raise DatasetError(code, message, field, details)


def endpoint(function: Callable[P, JsonObject]) -> Callable[P, JsonObject]:

    @wraps(function)
    def wrapped(*args: P.args, **kwargs: P.kwargs) -> JsonObject:
        service = cast("DatasetBackend", args[0])
        try:
            with service.store.transaction() as connection:
                service.db = connection
                try:
                    return function(*args, **kwargs)
                finally:
                    service.db = None
        except DatasetError as error:
            return {"error": error.error}
        except (ValueError, TypeError, KeyError, OverflowError) as error:
            return {
                "error": {
                    "code": "INVALID_ARGUMENT",
                    "message": "参数结构或取值无效",
                    "field": None,
                    "details": {"reason": str(error)},
                    "retryable": False,
                }
            }
        except (OSError, sqlite3.Error, UnicodeError) as error:
            return {
                "error": {
                    "code": "EXECUTION_FAILED",
                    "message": str(error),
                    "field": None,
                    "details": {},
                    "retryable": False,
                }
            }

    return wrapped
