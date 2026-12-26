"""学情分析（FR-07-01、FR-07-02；表 6-2）。"""
from __future__ import annotations

from fastapi import Depends, APIRouter, Query

from .. import db
from ..api_util import bad, forbidden, not_found, ok
from ..roles import Role
from ..security import audit, current_user, Principal
from ..services import analytics
from ..services.scope import class_of, course_of
from ..util import jloads

router = APIRouter()


def _report_scope(user: Principal, scope_type: str, scope_id: int, course_id: int | None):
    """生成、读取快照、查询历史与下钻使用相同的权限判断。"""
    if not user.may("analytics"):
        raise forbidden("无学情查看权限")
    if course_id is not None:
        course_of(user, course_id)
    if scope_type == "CLASS":
        if user.is_student:
            raise forbidden("学生只能查看本人报告")
        class_of(user, scope_id)
        if course_id is not None and not db.query_one(
            "SELECT 1 FROM class_course WHERE class_id=? AND course_id=?", (scope_id, course_id)
        ):
            raise forbidden("该班级未绑定此课程")
        return
    if scope_type != "PERSONAL":
        raise bad("scope_type 必须是 PERSONAL 或 CLASS")
    if scope_id == user.user_id:
        return
    if user.is_student:
        raise forbidden("只能查看本人学情")
    if not db.query_one("SELECT 1 FROM app_user WHERE id=? AND org_id=?", (scope_id, user.org_id)):
        raise forbidden("只能查看本机构学情")
    rows = db.query(
        "SELECT cm.class_id, cc.course_id FROM class_member cm"
        " LEFT JOIN class_course cc ON cc.class_id=cm.class_id"
        " WHERE cm.user_id=? AND cm.role_in_class='STUDENT' AND (? IS NULL OR cc.course_id=?)",
        (scope_id, course_id, course_id))
    if not rows or (user.role in (Role.TEACHER, Role.ASSISTANT)
                    and any(r["class_id"] not in user.class_ids for r in rows)):
        raise forbidden("只能查看所授班级学生的学情，请指定所授课程")


@router.get("/api/analytics/classes")
def report_classes(course_id: int, user: Principal = Depends(current_user)):
    """只列出当前账号可查看班级报告的班级。"""
    if user.role not in (Role.TEACHER, Role.ASSISTANT, Role.COURSE_ADMIN):
        raise forbidden("无班级学情查看权限")
    course_of(user, course_id)
    rows = db.query(
        "SELECT cg.id, cg.name FROM class_group cg JOIN class_course cc ON cc.class_id=cg.id"
        " WHERE cg.org_id=? AND cc.course_id=? ORDER BY cg.name, cg.id",
        (user.org_id, course_id))
    return ok([dict(r) for r in rows if user.role is Role.COURSE_ADMIN or r["id"] in user.class_ids])


@router.get("/api/analytics/mastery")
def get_mastery(user_id: int | None = None, course_id: int | None = None,
                refresh: bool = False, user: Principal = Depends(current_user)):
    """查询掌握度（表 6-2）。权限：本人/教师。

    学生只能查本人；教师可查所授班级学生。
    计算规则见 services/analytics.compute_mastery：难度加权 + 时间衰减 + tanh 归一化。
    """
    target = user_id if user_id is not None else user.user_id
    if user.is_student and target != user.user_id:
        audit(user, "MASTERY_ACCESS_DENIED", "USER", target, result="DENIED")
    _report_scope(user, "PERSONAL", target, course_id)
    if refresh:
        courses = [course_id] if course_id is not None else [
            r["course_id"] for r in db.query(
                "SELECT DISTINCT course_id FROM class_course WHERE class_id IN"
                " (SELECT class_id FROM class_member WHERE user_id=? AND role_in_class='STUDENT')",
                (target,))]
        if not courses:
            raise bad("未找到该学生所属课程")
        for cid in courses:
            analytics.refresh_mastery(target, cid)
        audit(user, "MASTERY_REFRESH", "USER", target, detail=f"courses={courses}")

    mv = analytics.mastery_view(target, course_id)
    mv["user_id"] = target
    # 下钻：附上原始作答记录，保证结论可追溯（需求 3.2.4）
    attempts = db.query(
        "SELECT a.*, q.stem, q.difficulty, q.knowledge_point_id, kp.name AS point_name"
        " FROM attempt a JOIN question q ON q.id=a.question_id"
        " LEFT JOIN knowledge_point kp ON kp.id=q.knowledge_point_id"
        " WHERE a.user_id=? AND (? IS NULL OR q.course_id=?)"
        " AND (a.submission_id IS NULL OR EXISTS (SELECT 1 FROM submission s"
        " WHERE s.id=a.submission_id AND s.status='PUBLISHED'))"
        " ORDER BY a.attempted_at DESC, a.id DESC LIMIT 200",
        (target, course_id, course_id),
    )
    mv["drilldown_attempts"] = [{
        "attempt_id": r["id"],
        "question_id": r["question_id"],
        "stem": r["stem"],
        "knowledge_point": r["point_name"],
        "difficulty": r["difficulty"],
        "is_correct": bool(r["is_correct"]),
        "score": r["score"],
        "source": r["source"],
        "attempted_at": r["attempted_at"],
    } for r in attempts]
    return ok(mv)


@router.get("/api/analytics/report")
def get_report(scope_type: str = Query("PERSONAL"), scope_id: int | None = None,
               course_id: int | None = None, snapshot_id: int | None = None,
               user: Principal = Depends(current_user)):
    """学情报告与快照（表 6-2）。权限：本人/教师。

    - 读取预生成快照（需求 4.2：快照一经生成不再变更）；
    - 不传 snapshot_id 时返回当日快照，不存在则生成。
    """
    if not user.may("analytics", "read"):
        raise forbidden("无学情查看权限")

    if snapshot_id:
        snap = db.query_one("SELECT * FROM report_snapshot WHERE id=?", (snapshot_id,))
        if not snap:
            raise not_found("快照不存在")
        _report_scope(user, snap["scope_type"], snap["scope_id"], snap["course_id"] or None)
        return ok({"snapshot_id": snap["id"], "scope_type": snap["scope_type"],
                    "scope_id": snap["scope_id"], "stat_date": snap["stat_date"],
                    "content": jloads(snap["content_json"]),
                    "calc_version": snap["calc_version"],
                    "generated_at": snap["generated_at"], "reused": True})

    st = scope_type.upper()
    sid = scope_id if scope_id is not None else user.user_id
    _report_scope(user, st, sid, course_id)
    result = analytics.snapshot(st, sid, course_id)
    audit(user, "REPORT_VIEW", st, sid, detail=f"snapshot={result['snapshot_id']}")
    return ok(result)


@router.get("/api/analytics/report/history")
def report_history(scope_type: str = Query("PERSONAL"), scope_id: int | None = None,
                    user: Principal = Depends(current_user)):
    sid = scope_id if scope_id is not None else user.user_id
    _report_scope(user, scope_type.upper(), sid, None)
    rows = db.query(
        "SELECT id, scope_type, scope_id, NULLIF(course_id,0) AS course_id, stat_date, calc_version, generated_at"
        " FROM report_snapshot WHERE scope_type=? AND scope_id=? ORDER BY stat_date DESC",
        (scope_type.upper(), sid),
    )
    return ok([dict(r) for r in rows])


@router.get("/api/analytics/mistakes")
def get_mistakes(course_id: int | None = None, user: Principal = Depends(current_user)):
    """错题本（FR-05-02）。学生本人。"""
    if user.role is not Role.STUDENT:
        raise forbidden("错题本为学生学习数据")
    if course_id is not None:
        course_of(user, course_id)
    return ok(analytics.mistake_list(user.user_id, enrolled_only=True, course_id=course_id))


@router.get("/api/analytics/mistakes/class")
def class_mistakes(class_id: int, user: Principal = Depends(current_user)):
    """班级错题分布（FR-05-02：教师可查看班级错题分布）。"""
    if user.role not in (Role.TEACHER, Role.ASSISTANT, Role.COURSE_ADMIN):
        raise forbidden("无权限")
    class_of(user, class_id)
    return ok(analytics.class_mistake_distribution(class_id))
