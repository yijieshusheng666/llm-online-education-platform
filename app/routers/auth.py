"""账号与班级（FR-01-01、FR-01-02）。

补充说明：表 6-2 未列出登录接口，但 FR-01-01 要求"机构账号或手机号登录"，
且 FR-01-02 要求"批量导入与调班"。按需求实现这两项功能所必需的接口在此
提供，路径统一挂在 /api/auth 与 /api/classes 下，与表 6-2 的业务接口不冲突。
"""
from __future__ import annotations

import csv
import io

from fastapi import Depends, APIRouter, Form, Request
from fastapi.responses import JSONResponse

from .. import db
from ..api_util import bad, conflict, fail, forbidden, not_found, ok
from ..roles import ROLE_BY_NAME, ROLE_LABELS, Role
from ..security import (audit, current_user, decrypt, encrypt, hash_password, issue_token,
                        load_principal, mask_name, mask_phone, now_iso, verify_password, Principal)
from ..util import now_iso as _now

router = APIRouter()


@router.post("/api/auth/login")
def login(account: str = Form(...), password: str = Form(...), request: Request = None):
    row = db.query_one("SELECT * FROM app_user WHERE account=?", (account.strip(),))
    if not row or not verify_password(password, row["password_hash"]):
        db.execute(
            "INSERT INTO audit_log (user_id, action, target_type, target_id, ip, created_at, detail, result)"
            " VALUES (?,?,?,?,?,?,?,?)",
            (row["id"] if row else None, "LOGIN_FAILED", "USER",
             row["id"] if row else None, request.client.host if request else None,
             now_iso(), account, "DENIED"),
        )
        return fail(1002, "账号或口令不正确", status=401)
    if row["status"] != "ACTIVE":
        return fail(1003, "账号已停用", status=403)
    role = _role_of(row["role_mask"])
    if role is None:
        return fail(1003, "账号角色配置异常", status=403)
    token = issue_token(row["id"], role, row["org_id"])
    audit(load_principal(row["id"], role.name, row["org_id"]), "LOGIN", "USER", row["id"],
          request.client.host if request else None)
    return ok({
        "token": token,
        "user": {
            "id": row["id"],
            "account": row["account"],
            "role": role.name,
            "role_label": _role_label(role),
            "name": mask_name(decrypt(row["real_name_enc"])),
            "phone": mask_phone(decrypt(row["phone_enc"])),
            "org_id": row["org_id"],
            "guardian_confirmed": bool(row["guardian_confirmed"]),
        },
    })


def _role_of(mask: int) -> Role | None:
    """role_mask 存位掩码；单角色账号取最低置位。"""
    for i, r in enumerate(list(Role)):
        if mask & (1 << i):
            return r
    return None


def _role_label(role: Role) -> str:
    from ..roles import ROLE_LABELS
    return ROLE_LABELS.get(role, role.name)


def role_bit(role: Role) -> int:
    return 1 << list(Role).index(role)


@router.post("/api/auth/guardian-confirm")
def guardian_confirm(user: Principal = Depends(current_user)):
    if user.role is not Role.STUDENT:
        raise forbidden("仅学生账号需要完成监护人告知确认")
    db.execute_rowcount("UPDATE app_user SET guardian_confirmed=1 WHERE id=?", (user.user_id,))
    audit(user, "GUARDIAN_CONFIRM", "USER", user.user_id)
    return ok({"guardian_confirmed": True})


@router.get("/api/auth/me")
def me(user: Principal = Depends(current_user)):
    row = db.query_one("SELECT * FROM app_user WHERE id=?", (user.user_id,))
    return ok({
        "id": row["id"],
        "account": row["account"],
        "role": user.role.name,
        "role_label": _role_label(user.role),
        "name": mask_name(decrypt(row["real_name_enc"])),
        "phone": mask_phone(decrypt(row["phone_enc"])),
        "org_id": row["org_id"],
        "guardian_confirmed": bool(row["guardian_confirmed"]),
        "class_ids": list(user.class_ids),
        "course_ids": list(user.course_ids),
    })


@router.post("/api/classes/{class_id}/import")
async def import_members(class_id: int, request: Request, user: Principal = Depends(current_user)):
    """批量导入学生（CSV：account,name,phone[,password]）。"""
    if user.role not in (Role.COURSE_ADMIN, Role.ADMIN):
        raise forbidden("仅课程管理员或平台管理员可编排班级")
    cls = db.query_one("SELECT * FROM class_group WHERE id=?", (class_id,))
    if not cls:
        raise not_found("班级不存在")

    form = await request.form()
    upload = form.get("file")
    csv_text = ""
    if upload is not None and hasattr(upload, "read"):
        raw = await upload.read()
        csv_text = raw.decode("utf-8-sig", errors="ignore")
    else:
        csv_text = str(form.get("csv", ""))

    if not csv_text.strip():
        raise bad("缺少导入文件或 CSV 内容")

    reader = csv.DictReader(io.StringIO(csv_text))
    created, skipped, errors = 0, 0, []
    for i, row in enumerate(reader, start=2):
        account = (row.get("account") or "").strip()
        name = (row.get("name") or "").strip()
        phone = (row.get("phone") or "").strip()
        pwd = (row.get("password") or "").strip() or "Init@12345"
        if not account or not name:
            errors.append(f"第 {i} 行缺少 account 或 name")
            continue
        if db.query_one("SELECT id FROM app_user WHERE account=?", (account,)):
            skipped += 1
            continue
        uid = db.execute(
            "INSERT INTO app_user (org_id, account, phone_enc, role_mask, real_name_enc, status,"
            " password_hash, guardian_confirmed, created_at) VALUES (?,?,?,?,?,?,?,?,?)",
            (cls["org_id"], account, encrypt(phone) if phone else None,
             role_bit(Role.STUDENT), encrypt(name), "ACTIVE",
             hash_password(pwd), 0, _now()),
        )
        db.execute(
            "INSERT INTO class_member (class_id, user_id, role_in_class, joined_at)"
            " VALUES (?,?,?,?)",
            (class_id, uid, "STUDENT", _now()),
        )
        created += 1

    audit(user, "CLASS_IMPORT", "CLASS", class_id, request.client.host,
          f"created={created} skipped={skipped}")
    return ok({"created": created, "skipped": skipped, "errors": errors})


@router.post("/api/classes/{class_id}/members/{user_id}/move")
def move_member(class_id: int, user_id: int, to_class_id: int = Form(...), user: Principal = Depends(current_user)):
    """调班（FR-01-02）。"""
    if user.role not in (Role.COURSE_ADMIN, Role.ADMIN):
        raise forbidden("仅课程管理员或平台管理员可调班")
    if not db.query_one("SELECT id FROM class_group WHERE id=?", (to_class_id,)):
        raise not_found("目标班级不存在")
    exists = db.query_one("SELECT id FROM class_member WHERE class_id=? AND user_id=?",
                          (class_id, user_id))
    if not exists:
        raise not_found("该学生不在原班级")
    if db.query_one("SELECT id FROM class_member WHERE class_id=? AND user_id=?",
                    (to_class_id, user_id)):
        raise conflict("该学生已在目标班级")
    db.execute_rowcount("UPDATE class_member SET class_id=? WHERE id=?",
                        (to_class_id, exists["id"]))
    audit(user, "CLASS_MOVE", "CLASS", class_id, detail=f"user={user_id} -> {to_class_id}")
    return ok({"class_id": to_class_id, "user_id": user_id})


@router.post("/api/classes/{class_id}/bind-course")
def bind_course(class_id: int, course_id: int = Form(...), user: Principal = Depends(current_user)):
    """开课：班级绑定课程（表 4-1 开课阶段）。"""
    if user.role not in (Role.COURSE_ADMIN, Role.ADMIN, Role.TEACHER):
        raise forbidden("无权限绑定课程")
    if not db.query_one("SELECT id FROM class_group WHERE id=?", (class_id,)):
        raise not_found("班级不存在")
    if not db.query_one("SELECT id FROM course WHERE id=?", (course_id,)):
        raise not_found("课程不存在")
    if db.query_one("SELECT id FROM class_course WHERE class_id=? AND course_id=?",
                    (class_id, course_id)):
        return ok({"class_id": class_id, "course_id": course_id, "already": True})
    db.execute("INSERT INTO class_course (class_id, course_id, bound_at) VALUES (?,?,?)",
               (class_id, course_id, _now()))
    audit(user, "CLASS_BIND_COURSE", "CLASS", class_id, detail=f"course={course_id}")
    return ok({"class_id": class_id, "course_id": course_id, "already": False})
