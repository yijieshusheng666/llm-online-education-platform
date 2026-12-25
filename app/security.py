"""鉴权、口令哈希、敏感字段加密、审计。

对应需求：
- 6.2 鉴权采用令牌机制，令牌载荷包含用户标识、角色与机构
- 7.3 敏感字段在数据库中加密存储，密钥与数据分离管理
- 7.3 学生手机号、真实姓名在界面与日志中脱敏
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import secrets
import time
from dataclasses import dataclass
from typing import Any

from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from fastapi import Header, HTTPException

from . import config, db
from .roles import Role, ROLE_BY_NAME, permissions_for

# ---------------- 口令 ----------------

def hash_password(password: str) -> str:
    salt = os.urandom(16)
    dk = hashlib.pbkdf2_hmac("sha256", password.encode(), salt, 120_000)
    return f"pbkdf2$120000${salt.hex()}${dk.hex()}"


def verify_password(password: str, stored: str) -> bool:
    try:
        _, iters, salt_hex, dk_hex = stored.split("$")
        dk = hashlib.pbkdf2_hmac("sha256", password.encode(), bytes.fromhex(salt_hex), int(iters))
        return hmac.compare_digest(dk.hex(), dk_hex)
    except Exception:
        return False


# ---------------- 字段加密（AES-GCM）----------------

def _key() -> bytes:
    config.ensure_dirs()
    if not config.SECRET_KEY_FILE.exists():
        config.SECRET_KEY_FILE.write_bytes(secrets.token_bytes(32))
        try:
            os.chmod(config.SECRET_KEY_FILE, 0o600)
        except OSError:
            pass
    return config.SECRET_KEY_FILE.read_bytes()


def encrypt(plain: str | None) -> str | None:
    if plain is None or plain == "":
        return None
    nonce = os.urandom(12)
    ct = AESGCM(_key()).encrypt(nonce, plain.encode(), None)
    return "v1:" + base64.urlsafe_b64encode(nonce + ct).decode()


def decrypt(token: str | None) -> str | None:
    if not token:
        return None
    if not token.startswith("v1:"):
        return token
    raw = base64.urlsafe_b64decode(token[3:])
    return AESGCM(_key()).decrypt(raw[:12], raw[12:], None).decode()


def mask_name(name: str | None) -> str:
    """真实姓名脱敏：张三 -> 张*；欧阳修 -> 欧*修。"""
    if not name:
        return ""
    if len(name) <= 1:
        return name + "*"
    if len(name) == 2:
        return name[0] + "*"
    return name[0] + "*" * (len(name) - 2) + name[-1]


def mask_phone(phone: str | None) -> str:
    """手机号脱敏：13812345678 -> 138****5678。"""
    if not phone:
        return ""
    if len(phone) < 7:
        return "*" * len(phone)
    return phone[:3] + "****" + phone[-4:]


# ---------------- 令牌 ----------------

def _sign(payload: bytes) -> str:
    return hmac.new(_key(), payload, hashlib.sha256).hexdigest()


def issue_token(user_id: int, role: Role, org_id: int) -> str:
    body = {
        "uid": user_id,
        "role": role.name,
        "org": org_id,
        "exp": int(time.time()) + config.TOKEN_TTL_SECONDS,
        "jti": secrets.token_hex(8),
    }
    payload = base64.urlsafe_b64encode(json.dumps(body, separators=(",", ":")).encode())
    return payload.decode() + "." + _sign(payload)


def decode_token(token: str) -> dict[str, Any]:
    try:
        payload_s, sig = token.rsplit(".", 1)
        payload = payload_s.encode()
        if not hmac.compare_digest(_sign(payload), sig):
            raise ValueError("bad signature")
        body = json.loads(base64.urlsafe_b64decode(payload))
        if body.get("exp", 0) < int(time.time()):
            raise ValueError("expired")
        return body
    except Exception:
        raise HTTPException(status_code=401, detail="令牌无效或已过期")


@dataclass
class Principal:
    user_id: int
    role: Role
    org_id: int
    account: str = ""
    class_ids: tuple[int, ...] = ()
    course_ids: tuple[int, ...] = ()

    @property
    def is_student(self) -> bool:
        return self.role is Role.STUDENT

    @property
    def can_write_grading(self) -> bool:
        return self.role in (Role.TEACHER, Role.ASSISTANT)

    def may(self, feature: str, need: str = "read") -> bool:
        have = permissions_for(self.role, feature)
        if have is None:
            return False
        if have == "write":
            return True
        return need == "read" and have == "read"


def load_principal(user_id: int, role_name: str, org_id: int) -> Principal:
    row = db.query_one("SELECT account FROM app_user WHERE id=? AND status='ACTIVE'", (user_id,))
    if not row:
        raise HTTPException(status_code=401, detail="账号不可用")
    role = ROLE_BY_NAME.get(role_name)
    if role is None:
        raise HTTPException(status_code=401, detail="角色无效")
    class_ids: tuple[int, ...] = ()
    course_ids: tuple[int, ...] = ()
    if role in (Role.STUDENT, Role.TEACHER, Role.ASSISTANT):
        rows = db.query(
            "SELECT class_id FROM class_member WHERE user_id=? AND role_in_class=?",
            (user_id, "STUDENT" if role is Role.STUDENT else role.name),
        )
        class_ids = tuple(r["class_id"] for r in rows)
        if role is Role.STUDENT:
            crs = db.query(
                "SELECT DISTINCT cc.course_id FROM class_course cc "
                "JOIN class_member cm ON cm.class_id=cc.class_id "
                "WHERE cm.user_id=? AND cm.role_in_class='STUDENT'",
                (user_id,),
            )
        else:
            crs = db.query(
                "SELECT DISTINCT cc.course_id FROM class_course cc "
                "JOIN class_group cg ON cg.id=cc.class_id "
                "WHERE cg.teacher_id=?",
                (user_id,),
            )
        course_ids = tuple(r["course_id"] for r in crs)
    return Principal(user_id=user_id, role=role, org_id=org_id,
                     account=row["account"], class_ids=class_ids, course_ids=course_ids)


async def current_user(authorization: str | None = Header(default=None)) -> Principal:
    if not authorization:
        raise HTTPException(status_code=401, detail="缺少令牌")
    token = authorization[7:] if authorization.lower().startswith("bearer ") else authorization
    body = decode_token(token.strip())
    return load_principal(int(body["uid"]), str(body["role"]), int(body["org"]))


# ---------------- 审计 ----------------

def audit(principal: Principal | None, action: str, target_type: str | None = None,
          target_id: int | None = None, ip: str | None = None,
          detail: str | None = None, result: str = "OK") -> None:
    db.execute(
        "INSERT INTO audit_log (user_id, action, target_type, target_id, ip, created_at, detail, result)"
        " VALUES (?,?,?,?,?,?,?,?)",
        (principal.user_id if principal else None, action, target_type, target_id, ip,
         now_iso(), detail, result),
    )


def now_iso() -> str:
    from datetime import datetime, timezone
    return datetime.now(timezone.utc).astimezone().replace(microsecond=0).isoformat()
