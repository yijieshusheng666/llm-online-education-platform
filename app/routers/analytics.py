"""学情分析（FR-07-01、FR-07-02；表 6-2）。"""
from __future__ import annotations

from fastapi import Depends, APIRouter, Query

from .. import db
from ..api_util import bad, forbidden, not_found, ok
from ..roles import Role
from ..security import audit, current_user, Principal
from ..services import analytics
from ..services.scope import class_of

router = APIRouter()


@router.get("/api/analytics/mastery")
def get_mastery(user_id: int | None = None, course_id: int | None = None,
                refresh: bool = False, user: Principal = Depends(current_user)):
    """查询掌握度（表 6-2）。权限：本人/教师。

    学生只能查本人；教师可查所授班级学生。
    计算规则见 services/analytics.compute_mastery：难度加权 + 时间衰减 + tanh 归一化。
    """
    if not user.may("analytics", "read"):
        raise forbidden("无学情查看权限")

    target = user_id or user.user_id
    if target != user.user_id:
        if user.role is Role.STUDENT:
            audit(user, "MASTERY_ACCESS_DENIED", "USER", target, result="DENIED")
            raise forbidden("只能查看本人学情")
        if user.role in (Role.TEACHER, Role.ASSISTANT):
            member = db.query_one(
                "SELECT 1 FROM class_member WHERE user_id=? AND class_id IN (SELECT class_id"
                " FROM class_member WHERE user_id=? AND role_in_class IN ('TEACHER','ASSISTANT'))",
                (target, user.user_id))
            if not member:
                raise forbidden("只能查看所授班级学生的学情")
        elif user.role not in (Role.COURSE_ADMIN, Role.ADMIN):
            raise forbidden("无权限")

    if refresh:
        # 未指定课程时取该生第一门课，避免传 0 导致算不出数据
        eff_course = course_id
        if eff_course is None:
            row = db.query_one(
                "SELECT course_id FROM class_course WHERE class_id IN"
                " (SELECT class_id FROM class_member WHERE user_id=?) LIMIT 1", (target,))
            eff_course = row["course_id"] if row else None
        if eff_course is None:
            raise bad("未找到该学生所属课程")
        analytics.refresh_mastery(target, eff_course)
        audit(user, "MASTERY_REFRESH", "USER", target, detail=f"course={eff_course}")

    mv = analytics.mastery_view(target, course_id)
    mv["user_id"] = target
    # 下钻：附上原始作答记录，保证结论可追溯（需求 3.2.4）
    attempts = db.query(
        "SELECT a.*, q.stem, q.difficulty, q.knowledge_point_id, kp.name AS point_name"
        " FROM attempt a JOIN question q ON q.id=a.question_id"
        " LEFT JOIN knowledge_point kp ON kp.id=q.knowledge_point_id"
        " WHERE a.user_id=? ORDER BY a.attempted_at DESC LIMIT 200",
        (target,),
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
        if user.role is Role.STUDENT and snap["scope_type"] != "PERSONAL":
            raise forbidden("学生只能查看本人报告")
        if user.role is Role.STUDENT and snap["scope_id"] != user.user_id:
            raise forbidden("学生只能查看本人报告")
        if user.role in (Role.TEACHER, Role.ASSISTANT) and snap["scope_type"] == "CLASS":
            if snap["scope_id"] not in user.class_ids:
                raise forbidden("只能查看所授班级的报告")
        import json as _json
        return ok({"snapshot_id": snap["id"], "scope_type": snap["scope_type"],
                    "scope_id": snap["scope_id"], "stat_date": snap["stat_date"],
                    "content": _json.loads(snap["content_json"]),
                    "calc_version": snap["calc_version"],
                    "generated_at": snap["generated_at"], "reused": True})

    st = scope_type.upper()
    if st not in ("PERSONAL", "CLASS"):
        raise bad("scope_type 必须是 PERSONAL 或 CLASS")

    sid = scope_id or user.user_id
    if st == "PERSONAL":
        if user.role is Role.STUDENT and sid != user.user_id:
            raise forbidden("学生只能查看本人报告")
        if user.role in (Role.TEACHER, Role.ASSISTANT):
            member = db.query_one(
                "SELECT 1 FROM class_member WHERE user_id=? AND class_id IN"
                " (SELECT class_id FROM class_member WHERE user_id=?)", (sid, user.user_id))
            if not member:
                raise forbidden("只能查看所授班级学生的报告")
    else:
        class_of(user, sid)
        if user.role is Role.STUDENT:
            raise forbidden("学生无权查看班级报告")

    result = analytics.snapshot(st, sid, course_id)
    audit(user, "REPORT_VIEW", st, sid, detail=f"snapshot={result['snapshot_id']}")
    return ok(result)


@router.get("/api/analytics/report/history")
def report_history(scope_type: str = Query("PERSONAL"), scope_id: int | None = None,
                    user: Principal = Depends(current_user)):
    sid = scope_id or user.user_id
    if user.role is Role.STUDENT and (scope_type.upper() != "PERSONAL" or sid != user.user_id):
        raise forbidden("学生只能查看本人报告")
    rows = db.query(
        "SELECT id, scope_type, scope_id, stat_date, calc_version, generated_at"
        " FROM report_snapshot WHERE scope_type=? AND scope_id=? ORDER BY stat_date DESC",
        (scope_type.upper(), sid),
    )
    return ok([dict(r) for r in rows])


@router.get("/api/analytics/mistakes")
def get_mistakes(user: Principal = Depends(current_user)):
    """错题本（FR-05-02）。学生本人。"""
    if user.role is not Role.STUDENT:
        raise forbidden("错题本为学生学习数据")
    return ok(analytics.mistake_list(user.user_id))


@router.get("/api/analytics/mistakes/class")
def class_mistakes(class_id: int, user: Principal = Depends(current_user)):
    """班级错题分布（FR-05-02：教师可查看班级错题分布）。"""
    if user.role not in (Role.TEACHER, Role.ASSISTANT, Role.COURSE_ADMIN):
        raise forbidden("无权限")
    class_of(user, class_id)
    return ok(analytics.class_mistake_distribution(class_id))
