"""统一返回结构与通用依赖。

需求 6.2：统一返回结构包含 code、message、data 三个字段；
写接口携带幂等键；分页统一使用 page 与 size。
"""
from __future__ import annotations

from typing import Any

from fastapi import HTTPException, Request
from fastapi.responses import JSONResponse


async def json_object(request: Request) -> dict:
    try:
        payload = await request.json()
    except (ValueError, UnicodeError):
        raise bad("请求体不是有效的 JSON")
    if not isinstance(payload, dict):
        raise bad("请求体必须是 JSON 对象")
    return payload


def ok(data: Any = None, message: str = "ok") -> JSONResponse:
    return JSONResponse({"code": 0, "message": message, "data": data})


def fail(code: int, message: str, data: Any = None, status: int = 400) -> JSONResponse:
    return JSONResponse({"code": code, "message": message, "data": data}, status_code=status)


# 错误码
E_INVALID = 1001        # 参数不合法
E_UNAUTHORIZED = 1002   # 未登录/令牌无效
E_FORBIDDEN = 1003      # 无权限
E_NOT_FOUND = 1004      # 资源不存在
E_CONFLICT = 1005       # 状态冲突（重复提交、已发布等）
E_INTERNAL = 2000       # 内部错误


class ApiError(HTTPException):
    def __init__(self, code: int, message: str, status: int = 400, data: Any = None):
        super().__init__(status_code=status, detail={"code": code, "message": message,
                                                     "data": data})


def bad(message: str, data: Any = None) -> ApiError:
    return ApiError(E_INVALID, message, 400, data)


def forbidden(message: str = "无权执行该操作", data: Any = None) -> ApiError:
    return ApiError(E_FORBIDDEN, message, 403, data)


def not_found(message: str = "资源不存在") -> ApiError:
    return ApiError(E_NOT_FOUND, message, 404)


def conflict(message: str) -> ApiError:
    return ApiError(E_CONFLICT, message, 409)


def paginate(rows: list, page: int, size: int) -> dict:
    page = max(1, page)
    size = max(1, min(100, size))
    start = (page - 1) * size
    return {"list": rows[start:start + size], "total": len(rows), "page": page, "size": size}
