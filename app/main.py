"""应用入口。

启动方式见 README。默认离线确定性生成器，无需外部模型凭据即可跑通全流程。
"""
from __future__ import annotations

import json
import traceback

from fastapi import FastAPI, HTTPException, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates

from . import config, db
from .api_util import E_FORBIDDEN, E_INTERNAL, E_INVALID, E_NOT_FOUND, E_UNAUTHORIZED
from .routers import analytics, assignments, auth, chat, courses, moderation, ops, practice, pages

app = FastAPI(
    title="基于LLM的在线教育辅助平台",
    version="1.0.0",
    description="课程内容—智能答疑—作业批改—学情分析一体化辅助平台（第一版实现）",
)

app.mount("/static", StaticFiles(directory=str(config.BASE_DIR / "app" / "static")), name="static")

for r in (auth.router, courses.router, chat.router, assignments.router,
          analytics.router, moderation.router, practice.router, ops.router):
    app.include_router(r)

app.include_router(pages.router)


@app.on_event("startup")
def _startup() -> None:
    db.init_db()


@app.exception_handler(HTTPException)
async def http_exc_handler(request: Request, exc: HTTPException):
    detail = exc.detail
    if isinstance(detail, dict) and "code" in detail:
        return JSONResponse({"code": detail["code"], "message": detail["message"],
                             "data": detail.get("data")}, status_code=exc.status_code)
    code = {401: E_UNAUTHORIZED, 403: E_FORBIDDEN, 404: E_NOT_FOUND}.get(
        exc.status_code, E_INVALID)
    return JSONResponse({"code": code, "message": str(detail), "data": None},
                        status_code=exc.status_code)


@app.exception_handler(RequestValidationError)
async def validation_handler(request: Request, exc: RequestValidationError):
    return JSONResponse({"code": E_INVALID, "message": "参数校验失败", "data": exc.errors()},
                        status_code=422)


@app.exception_handler(Exception)
async def unhandled_handler(request: Request, exc: Exception):
    # 未知异常不向前端抛栈，日志留痕
    traceback.print_exc()
    return JSONResponse({"code": E_INTERNAL, "message": "服务内部错误", "data": None},
                        status_code=500)
