"""数据范围校验（需求 6.2：教师只能访问所授班级，学生只能访问本人数据）。"""
from __future__ import annotations

from .. import db
from ..api_util import forbidden, not_found
from ..roles import Role
from ..security import Principal


def course_of(principal: Principal, course_id: int):
    row = db.query_one("SELECT * FROM course WHERE id=?", (course_id,))
    if not row:
        raise not_found("课程不存在")
    if row["org_id"] != principal.org_id:
        raise forbidden("课程不属于当前机构")
    if principal.role in (Role.ADMIN, Role.MODERATOR, Role.COURSE_ADMIN):
        return row
    if principal.role in (Role.TEACHER, Role.ASSISTANT):
        if course_id not in principal.course_ids:
            raise forbidden("只能操作所授班级范围内的课程")
        return row
    if principal.role is Role.STUDENT:
        if course_id not in principal.course_ids:
            raise forbidden("只能访问本人所选课程")
        return row
    raise forbidden()


def class_of(principal: Principal, class_id: int):
    row = db.query_one("SELECT * FROM class_group WHERE id=?", (class_id,))
    if not row:
        raise not_found("班级不存在")
    if row["org_id"] != principal.org_id:
        raise forbidden("班级不属于当前机构")
    if principal.role in (Role.ADMIN, Role.COURSE_ADMIN):
        return row
    if principal.role in (Role.TEACHER, Role.ASSISTANT):
        if class_id not in principal.class_ids:
            raise forbidden("只能访问所授班级")
        return row
    if principal.role is Role.STUDENT:
        if class_id not in principal.class_ids:
            raise forbidden("只能访问本人所在班级")
        return row
    raise forbidden()


def assignment_of(principal: Principal, assignment_id: int, need: str = "read"):
    row = db.query_one("SELECT * FROM assignment WHERE id=?", (assignment_id,))
    if not row:
        raise not_found("作业不存在")
    if principal.role not in (Role.STUDENT, Role.TEACHER, Role.ASSISTANT, Role.COURSE_ADMIN):
        raise forbidden("无作业访问权限")
    class_of(principal, row["class_id"])
    course_of(principal, row["course_id"])
    return row
