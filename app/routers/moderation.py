"""内容审核队列（FR-09-01；表 6-2 /api/moderation/{id}/review）。"""
from __future__ import annotations

from fastapi import Depends, APIRouter, Request

from .. import db
from ..api_util import bad, forbidden, not_found, ok, paginate
from ..roles import Role
from ..security import audit, current_user, Principal
from ..util import now_iso

router = APIRouter()


@router.get("/api/moderation/queue")
def queue(status: str = "PENDING", page: int = 1, size: int = 20, user: Principal = Depends(current_user)):
    """审核队列（权限：审核员；课程管理员只读）。"""
    if user.role is Role.COURSE_ADMIN:
        pass  # 只读
    elif user.role is not Role.MODERATOR and user.role is not Role.ADMIN:
        raise forbidden("无内容审核权限")
    rows = db.query(
        "SELECT * FROM moderation_record WHERE status=? ORDER BY created_at ASC",
        (status.upper(),))
    items = [{
        "id": r["id"],
        "target_type": r["target_type"],
        "target_id": r["target_id"],
        "layer": r["layer"],
        "result": r["result"],
        "reason": r["reason"],
        "status": r["status"],
        "content_excerpt": r["content_excerpt"],
        "created_at": r["created_at"],
        "readonly": user.role is Role.COURSE_ADMIN,
    } for r in rows]
    return ok(paginate(items, page, size))


@router.post("/api/moderation/{record_id}/review")
async def review_record(record_id: int, request: Request, user: Principal = Depends(current_user)):
    """审核队列处置（表 6-2）。权限：审核员。

    通过后：AI 输出变为可见；资源进入知识库可参与检索。
    驳回后：内容保持不可见。
    """
    if user.role not in (Role.MODERATOR, Role.ADMIN):
        raise forbidden("仅内容审核员可处置审核队列")
    rec = db.query_one("SELECT * FROM moderation_record WHERE id=?", (record_id,))
    if not rec:
        raise not_found("审核记录不存在")
    if rec["status"] in ("CLOSED", "APPROVED", "REJECTED"):
        raise bad("该记录已处置完毕")

    payload = await request.json()
    decision = str(payload.get("decision", "")).upper()
    if decision not in ("APPROVE", "REJECT"):
        raise bad("decision 必须是 APPROVE 或 REJECT")
    note = str(payload.get("note", "")).strip()

    db.execute_rowcount(
        "UPDATE moderation_record SET status=?, handled_by=?, decided_at=?, reason=?"
        " WHERE id=?",
        ("APPROVED" if decision == "APPROVE" else "REJECTED", user.user_id, now_iso(),
         (rec["reason"] or "") + (f" | 处置说明：{note}" if note else ""), record_id),
    )

    if rec["target_type"] == "RESOURCE":
        if decision == "APPROVE":
            db.execute_rowcount("UPDATE resource SET parse_status='PARSED' WHERE id=?",
                                (rec["target_id"],))
        else:
            db.execute_rowcount("UPDATE resource SET parse_status='REJECTED' WHERE id=?",
                                (rec["target_id"],))
    elif rec["target_type"] == "MESSAGE" and decision == "APPROVE":
        db.execute_rowcount(
            "UPDATE message SET answer_mode='reviewed' WHERE id=?", (rec["target_id"],))

    audit(user, "MODERATION_REVIEW", rec["target_type"], rec["target_id"],
          request.client.host, f"{decision} {note}")
    return ok({"record_id": record_id, "decision": decision,
                "target_type": rec["target_type"], "target_id": rec["target_id"]})


@router.post("/api/handoffs/{handoff_id}/resolve")
async def resolve_handoff(handoff_id: int, request: Request, user: Principal = Depends(current_user)):
    """转人工处理（FR-04-04）：教师直接回答或沉淀为常见问题。"""
    if user.role not in (Role.TEACHER, Role.ASSISTANT):
        raise forbidden("仅教师或助教可处理转人工问题")
    h = db.query_one("SELECT * FROM handoff WHERE id=?", (handoff_id,))
    if not h:
        raise not_found("待办不存在")
    payload = await request.json()
    answer = str(payload.get("answer", "")).strip()
    if not answer:
        raise bad("请填写回答内容")
    faq = 1 if payload.get("faq") else 0
    db.execute_rowcount(
        "UPDATE handoff SET status='RESOLVED', answer=?, handled_by=?, resolved_at=?,"
        " faq_flag=? WHERE id=?",
        (answer, user.user_id, now_iso(), faq, handoff_id),
    )
    audit(user, "HANDOFF_RESOLVE", "HANDOFF", handoff_id, request.client.host,
          "faq" if faq else "answer")
    return ok({"handoff_id": handoff_id, "status": "RESOLVED", "faq": bool(faq)})


@router.get("/api/handoffs")
def teacher_handoffs(status: str = "PENDING", user: Principal = Depends(current_user)):
    """教师待办（转人工 + 成绩申诉）。"""
    if user.role not in (Role.TEACHER, Role.ASSISTANT):
        raise forbidden("无权限")
    rows = db.query("SELECT * FROM handoff WHERE status=? ORDER BY created_at ASC",
                    (status.upper(),))
    return ok([{
        "id": r["id"],
        "user_id": r["user_id"],
        "question": r["question"],
        "status": r["status"],
        "answer": r["answer"],
        "created_at": r["created_at"],
        "resolved_at": r["resolved_at"],
        "is_appeal": r["question"].startswith("[成绩申诉]"),
    } for r in rows])
