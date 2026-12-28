"""页面渲染冒烟测试。

需求 7.4 要求提供学生端答疑主线与教师端复核界面。页面本身由 Jinja2 模板
渲染，属于「关键链路」——模板变量缺失或框架签名不兼容都会直接导致 500，
而接口测试覆盖不到，因此单列一组冒烟用例。

覆盖：
1. 未登录访问 / 与 /login 返回 200 且模板已渲染；
2. 携带有效令牌时首页注入当前用户；
3. 令牌无效时首页降级为未登录（不抛 500）；
4. 静态资源可访问。
"""
from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from app.main import app
from app.util import now_iso


@pytest.fixture()
def client(clean_db):
    return TestClient(app)


def _make_user(account: str = "stu_page", role_mask: int = 1) -> int:
    from app import db

    return db.execute(
        "INSERT INTO app_user (org_id, account, role_mask, password_hash, created_at)"
        " VALUES (?,?,?,?,?)",
        (1, account, role_mask, "x", now_iso()),
    )


@pytest.mark.parametrize("path", ["/", "/login"])
def test_pages_render(client, path: str):
    r = client.get(path)

    assert r.status_code == 200
    assert "text/html" in r.headers["content-type"]
    # 模板已被渲染：不应残留 Jinja 定界符
    assert "{{" not in r.text


def test_login_page_excludes_demo_credentials(client):
    """检查实际返回的 HTML 和脚本，避免仅通过样式隐藏演示凭据。"""
    from scripts.seed import DEMO_PASSWORD

    text = client.get("/login").text
    assert 'autocomplete="username"' in text
    assert 'autocomplete="current-password"' in text
    assert 'id="btnLogin"' in text

    for marker in ["演示账号", "演示密码", "demoChips", "selectDemo", DEMO_PASSWORD,
                   "student01", "teacher01", "assistant01", "courseadmin", "moderator01", "admin"]:
        assert marker not in text


def test_index_without_cookie_renders(client):
    """未登录访问首页应正常渲染（前端再引导跳转），不能 500。"""
    r = client.get("/")

    assert r.status_code == 200


def test_index_with_valid_cookie_renders(client):
    """首页是前端壳，用户信息由 app.js 调 /api/auth/me 填充；
    服务端只需保证带令牌时不报错。"""
    from app.roles import Role
    from app.security import issue_token

    uid = _make_user("stu_cookie")
    token = issue_token(uid, Role.STUDENT, 1)

    r = client.get("/", cookies={"edu_token": token})

    assert r.status_code == 200
    assert 'id="userName"' in r.text


def test_index_with_invalid_cookie_degrades(client):
    """伪造令牌 → 降级为未登录，不抛 500。"""
    r = client.get("/", cookies={"edu_token": "not-a-valid-token"})

    assert r.status_code == 200


def test_static_assets_served(client):
    for asset in ["app.css", "app.js", "mark.svg", "campus.svg", "flight.svg"]:
        response = client.get(f"/static/{asset}")
        assert response.status_code == 200, asset
        if asset.endswith(".svg"):
            assert response.headers["content-type"].startswith("image/svg+xml")
