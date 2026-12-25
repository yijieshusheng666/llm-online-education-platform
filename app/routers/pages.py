"""页面路由。

页面范围严格对应需求文档明确要求的功能：
- 学生端「提问—看引用—追问」主线（需求 7.4）
- 教师端复核界面（需求 3.2.3、7.4）
- 内容审核队列（FR-09-01）
- 运营用量与审计（FR-10-01、FR-10-02）

不新增文档之外的独立页面。
"""
from __future__ import annotations

from pathlib import Path

from fastapi import APIRouter, Request
from fastapi.responses import HTMLResponse, RedirectResponse

from .. import config
from ..security import decode_token, load_principal

router = APIRouter()

TEMPLATES = None


def _templates():
    global TEMPLATES
    if TEMPLATES is None:
        from fastapi.templating import Jinja2Templates
        TEMPLATES = Jinja2Templates(directory=str(config.BASE_DIR / "app" / "templates"))
    return TEMPLATES


def _principal_from_cookie(request: Request):
    token = request.cookies.get("edu_token") or ""
    if not token:
        return None
    try:
        body = decode_token(token)
        return load_principal(int(body["uid"]), str(body["role"]), int(body["org"]))
    except Exception:
        return None


@router.get("/", response_class=HTMLResponse)
def index(request: Request):
    user = _principal_from_cookie(request)
    # Starlette 1.x 起 TemplateResponse(request, name, context)，request 需单独传入
    return _templates().TemplateResponse(request, "index.html", {
        "user": user,
        "page": "home",
    })


@router.get("/login", response_class=HTMLResponse)
def login_page(request: Request):
    return _templates().TemplateResponse(request, "login.html", {"page": "login"})
