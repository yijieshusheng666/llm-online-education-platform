"""智能答疑（FR-04-01~05；表 6-2）。

SSE 事件类型：delta（增量文本）、citation（引用片段）、done（结束）、error（错误）。
事件名与需求 6.2 一致。
"""
from __future__ import annotations

import json

from fastapi import Depends, APIRouter, Form, Request
from fastapi.responses import JSONResponse, StreamingResponse

from .. import config, db
from ..api_util import json_object, bad, forbidden, not_found, ok
from ..roles import Role
from ..security import audit, current_user, Principal
from ..util import now_iso
from ..services import qa
from ..services.scope import assignment_of, course_of

router = APIRouter()


def sse_pack(event: str, data: dict) -> str:
    return f"event: {event}\ndata: {json.dumps(data, ensure_ascii=False)}\n\n"


@router.post("/api/chat/stream")
async def chat_stream(
    request: Request,
    course_id: int = Form(...),
    question: str = Form(...),
    conversation_id: int | None = Form(None),
    assignment_id: int | None = Form(None),
    user: Principal = Depends(current_user),
):
    """发起答疑，SSE 流式返回（表 6-2）。权限：学生/教师。"""
    if not user.may("ai_chat", "write"):
        raise forbidden("无答疑权限")

    course = course_of(user, course_id)

    if assignment_id is not None:
        assignment = assignment_of(user, assignment_id)
        if assignment["course_id"] != course_id:
            raise bad("作业与所选课程不一致")
        if user.is_student and (assignment["ai_locked"] or assignment["type"] == "EXAM"):
            raise forbidden("考试类作业仅允许检索课程材料")
    q = (question or "").strip()
    if not q:
        raise bad("问题不能为空")
    if len(q) > config.MAX_QUESTION_CHARS:
        raise bad(f"问题过长，请精简后再提问（上限 {config.MAX_QUESTION_CHARS} 字）")

    students_confirmed = True
    if user.role is Role.STUDENT:
        row = db.query_one("SELECT guardian_confirmed FROM app_user WHERE id=?", (user.user_id,))
        students_confirmed = bool(row and row["guardian_confirmed"])
        if not students_confirmed:
            raise bad("请先完成监护人告知确认后再使用答疑")

    # 知识库未就绪：课程可开课但 AI 答疑不可用（需求 4.2）
    status = db.query_one(
        "SELECT status FROM kb_index WHERE course_id=? AND status='READY'"
        " ORDER BY index_version DESC LIMIT 1", (course_id,))
    if not status:
        course_status = (course or {})["status"] if course else None
        return JSONResponse(
            {"code": 0, "message": "知识库构建中", "data": {
                "mode": "kb_not_ready",
                "notice": "课程知识库正在构建，AI 答疑暂不可用。可先浏览课程资源。",
                "kb_status": "NOT_BUILT",
                "course_status": course_status,
            }},
            status_code=200,
        )

    try:
        conv_id = qa.ensure_conversation(user.user_id, course_id, conversation_id, q)
    except PermissionError as exc:
        raise forbidden(str(exc))

    gen = qa.stream_answer(user, course_id, q, conv_id)

    def event_source():
        yield sse_pack("meta", {"conversation_id": conv_id, "course_id": course_id})
        for event, data in gen:
            yield sse_pack(event, data)

    headers = {
        "Cache-Control": "no-cache",
        "X-Accel-Buffering": "no",  # 反向代理下保持 SSE 不被缓冲
    }
    return StreamingResponse(event_source(), media_type="text/event-stream", headers=headers)


@router.get("/api/conversations")
def list_conversations(course_id: int | None = None, page: int = 1, size: int = 20,
                       user: Principal = Depends(current_user)):
    if not user.may("ai_chat", "read"):
        raise forbidden("无权限")
    sql = "SELECT * FROM conversation WHERE user_id=? AND deleted_at IS NULL"
    params: list = [user.user_id]
    if course_id:
        sql += " AND course_id=?"
        params.append(course_id)
    sql += " ORDER BY last_active_at DESC"
    rows = db.query(sql, params)
    start = (max(1, page) - 1) * size
    return ok({"list": [{"id": r["id"], "course_id": r["course_id"], "title": r["title"],
                          "created_at": r["created_at"],
                          "last_active_at": r["last_active_at"]}
                         for r in rows[start:start + size]],
                "total": len(rows), "page": page, "size": size})


@router.get("/api/conversations/{conversation_id}")
def get_conversation(conversation_id: int, user: Principal = Depends(current_user)):
    """查看本人会话（表 6-2）。

    隐私边界：教师与管理员无权浏览学生完整会话（FR-04-02、AC-16）。
    """
    conv = db.query_one("SELECT * FROM conversation WHERE id=?", (conversation_id,))
    if not conv:
        raise not_found("会话不存在")
    if conv["deleted_at"]:
        raise not_found("会话已删除")

    if conv["user_id"] != user.user_id:
        # 记录越权访问尝试（AC-16 要求审计日志记录）
        audit(user, "CONVERSATION_ACCESS_DENIED", "CONVERSATION", conversation_id,
              detail=f"owner={conv['user_id']}", result="DENIED")
        raise forbidden("无权查看他人会话记录（该次访问已记入审计日志）")

    rows = db.query(
        f"SELECT * FROM message WHERE conversation_id=? AND (({qa.VISIBLE_MESSAGE})"
        " OR (unverified=1 AND answer_mode='pending_review')) ORDER BY id", (conversation_id,))
    msgs = []
    for m in rows:
        cites = db.query(
            "SELECT c.*, r.title AS resource_title FROM citation c"
            " LEFT JOIN resource r ON r.id=c.resource_id WHERE c.message_id=? ORDER BY c.marker",
            (m["id"],),
        )
        msgs.append({
            "id": m["id"],
            "role": m["role"],
            "content": qa.PENDING_NOTICE if m["unverified"] else m["content"],
            "intent": m["intent"],
            "answer_mode": m["answer_mode"],
            "refused": bool(m["refused"]),
            "incomplete": bool(m["incomplete"]),
            "created_at": m["created_at"],
            "label": "由 AI 生成，请核对引用" if m["role"] == "assistant" else None,
            "citations": [{
                "marker": c["marker"],
                "chunk_id": c["chunk_id"],
                "resource_id": c["resource_id"],
                "resource_title": c["resource_title"],
                "page_no": c["page_no"],
                "excerpt": c["excerpt"],
                "valid": bool(c["valid_flag"]),
            } for c in cites],
        })
    return ok({"id": conv["id"], "course_id": conv["course_id"], "title": conv["title"],
                "created_at": conv["created_at"], "messages": msgs})


@router.delete("/api/conversations/{conversation_id}")
def delete_conversation(conversation_id: int, user: Principal = Depends(current_user)):
    """学生可随时删除本人会话（FR-04-02、AC-23）。"""
    conv = db.query_one("SELECT * FROM conversation WHERE id=?", (conversation_id,))
    if not conv:
        raise not_found("会话不存在")
    if conv["user_id"] != user.user_id:
        audit(user, "CONVERSATION_DELETE_DENIED", "CONVERSATION", conversation_id,
              result="DENIED")
        raise forbidden("只能删除本人会话")
    db.execute_rowcount(
        "UPDATE conversation SET deleted_at=? WHERE id=?", (now_iso(), conversation_id))
    audit(user, "CONVERSATION_DELETE", "CONVERSATION", conversation_id)
    return ok({"conversation_id": conversation_id, "deleted": True,
                "deleted_at": now_iso()})


@router.post("/api/chat/{msgId}/feedback")
async def chat_feedback(msgId: int, request: Request, user: Principal = Depends(current_user)):
    """回答反馈（表 6-2、FR-04-05）。权限：会话本人。"""
    payload = await json_object(request)
    rating = str(payload.get("rating", "")).strip()
    reason = str(payload.get("reason", "")).strip() or None
    if rating not in ("UP", "DOWN"):
        raise bad("rating 必须是 UP 或 DOWN")
    msg = db.query_one(
        "SELECT m.*, c.user_id AS owner_id, c.course_id FROM message m"
        " JOIN conversation c ON c.id=m.conversation_id WHERE m.id=? AND c.deleted_at IS NULL"
        f" AND m.id IN (SELECT id FROM message WHERE id=? AND {qa.VISIBLE_MESSAGE})",
        (msgId, msgId),
    )
    if not msg:
        raise not_found("消息不存在")
    if msg["role"] != "assistant":
        raise bad("只能对助教回答做反馈")
    if msg["owner_id"] != user.user_id:
        audit(user, "FEEDBACK_DENIED", "MESSAGE", msgId, result="DENIED")
        raise forbidden("只能对本人会话中的回答做反馈")

    # 反馈与教研抽样记录必须同时保存，防止用户收到失败提示后重复提交。
    with db.transaction():
        now = now_iso()
        db.execute(
            "INSERT INTO feedback (message_id, user_id, rating, reason, created_at)"
            " VALUES (?,?,?,?,?)",
            (msgId, user.user_id, rating, reason, now),
        )
        db.execute(
            "INSERT INTO moderation_record (target_type, target_id, layer, result, reason,"
            " status, created_at, content_excerpt) VALUES (?,?,?,?,?,?,?,?)",
            ("FEEDBACK", msgId, "FEEDBACK", rating, reason or "", "SAMPLED",
             now, msg["content"][:200]),
        )
    return ok({"message_id": msgId, "rating": rating})


@router.get("/api/chat/handoffs")
def my_handoffs(user: Principal = Depends(current_user)):
    rows = db.query("SELECT * FROM handoff WHERE user_id=? ORDER BY created_at DESC",
                     (user.user_id,))
    return ok([{
        "id": r["id"],
        "question": r["question"],
        "status": r["status"],
        "answer": r["answer"],
        "created_at": r["created_at"],
        "resolved_at": r["resolved_at"],
        "faq_flag": bool(r["faq_flag"]),
    } for r in rows])
