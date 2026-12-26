"""练习与自测（FR-05-01）、错题重做（FR-05-02）。

说明：表 6-2 主要接口清单未列出练习相关接口，但 FR-05-01（P1，首版应交付）
与 FR-05-02（P0）明确要求"按章节生成或选取练习题，提交后即时判分"以及
"错题可重做"。为实现这两项功能，补充了 /api/practice 与 /api/mistakes 两个
接口，路径不与表 6-2 冲突。
"""
from __future__ import annotations

from fastapi import Depends, APIRouter, Request

from .. import db
from ..api_util import bad, forbidden, json_object, not_found, ok, paginate
from ..roles import Role
from ..security import audit, current_user, Principal
from ..util import jloads
from ..services import analytics, grading
from ..services.scope import course_of

router = APIRouter()


@router.get("/api/practice/questions")
def practice_questions(course_id: int, chapter_id: int | None = None,
                       knowledge_point_id: int | None = None, count: int = 5,
                       user: Principal = Depends(current_user)):
    """按章节选取练习题（FR-05-01）。"""
    if user.role is not Role.STUDENT:
        raise forbidden("练习自测面向学生")
    course_of(user, course_id)
    sql = f"SELECT * FROM question q WHERE course_id=? AND {analytics.PRACTICE_VISIBLE}"
    params: list = [course_id, user.user_id]
    if chapter_id:
        sql += " AND chapter_id=?"
        params.append(chapter_id)
    if knowledge_point_id:
        sql += " AND knowledge_point_id=?"
        params.append(knowledge_point_id)
    sql += " ORDER BY seq, id LIMIT ?"
    params.append(max(1, min(30, count)))
    rows = db.query(sql, params)
    if not rows:
        raise not_found("本章节暂无可练习的题目")
    return ok([{
        "id": r["id"],
        "seq": r["seq"],
        "stem": r["stem"],
        "qtype": r["qtype"],
        "options": jloads(r["options_json"], []) if r["options_json"] else [],
        "difficulty": r["difficulty"],
        "score": r["score"],
        "knowledge_point_id": r["knowledge_point_id"],
    } for r in rows])


def _question(user: Principal, qid):
    if isinstance(qid, bool) or not str(qid).isascii() or not str(qid).isdigit() or len(str(qid)) > 18:
        raise bad("每条作答必须包含有效的 question_id")
    row = db.query_one(f"SELECT q.*, {analytics.PRACTICE_VISIBLE} AS allowed FROM question q WHERE q.id=?",
                       (user.user_id, int(qid)))
    if not row:
        raise not_found("题目不存在")
    if not row["allowed"] or row["course_id"] not in user.course_ids:
        raise forbidden("该题目暂不可练习")
    return row


def _answer(item):
    if not isinstance(item, dict) or not isinstance(item.get("answer"), str):
        raise bad("每条作答必须包含文本答案")
    return item["answer"]


@router.post("/api/practice/submit")
async def practice_submit(request: Request, user: Principal = Depends(current_user)):
    """提交练习，即时判分。请求体 {question_id, answer} 或 {answers: [{question_id, answer}]}"""
    if user.role is not Role.STUDENT:
        raise forbidden("练习自测面向学生")
    payload = await json_object(request)
    answers = payload.get("answers")
    if answers is None:
        answers = [{"question_id": payload.get("question_id"),
                    "answer": payload.get("answer")}]
    if not isinstance(answers, list) or not answers:
        raise bad("answers 必须是非空数组")

    results = []
    with db.transaction():
        courses = set()
        for item in answers:
            ans = _answer(item)
            q = _question(user, item.get("question_id"))
            is_correct = grading.judge_objective(q["qtype"], ans, q["answer"])
            score = float(q["score"]) if is_correct else 0.0
            outcome = analytics.record_attempt(user.user_id, q["id"], ans, is_correct, score,
                                               source="PRACTICE")
            courses.add(q["course_id"])
            results.append({
                "question_id": q["id"],
                "correct": is_correct,
                "score": score,
                "max_score": q["score"],
                "correct_answer": q["answer"],
                "mistake_action": outcome,
            })
        for cid in courses:
            analytics.refresh_mastery(user.user_id, cid)

    earned = sum(r["score"] for r in results)
    total = sum(r["max_score"] for r in results)
    audit(user, "PRACTICE_SUBMIT", "USER", user.user_id,
          detail=f"questions={len(results)} score={earned}/{total}")
    return ok({
        "results": results,
        "earned": round(earned, 2),
        "total": round(total, 2),
        "accuracy": round(sum(1 for r in results if r["correct"]) / len(results) * 100, 1),
    })


@router.post("/api/mistakes/{mistake_id}/redo")
async def redo_mistake(mistake_id: int, request: Request, user: Principal = Depends(current_user)):
    """重做错题。重做正确标记已掌握，连续两次正确后移出（FR-05-02）。"""
    if user.role is not Role.STUDENT:
        raise forbidden("错题重做面向学生")
    mk = db.query_one("SELECT * FROM mistake WHERE id=? AND user_id=?",
                      (mistake_id, user.user_id))
    if not mk:
        raise not_found("错题记录不存在或不属于本人")
    payload = await json_object(request)
    ans = _answer(payload)
    q = _question(user, mk["question_id"])

    is_correct = grading.judge_objective(q["qtype"], ans, q["answer"])
    score = float(q["score"]) if is_correct else 0.0
    outcome = analytics.record_attempt(user.user_id, q["id"], ans, is_correct, score,
                                       source="REDO")
    analytics.refresh_mastery(user.user_id, q["course_id"])
    return ok({
        "mistake_id": mistake_id,
        "correct": is_correct,
        "correct_answer": q["answer"],
        "removed": outcome.get("removed", False),
        "message": ("连续两次正确，已移出错题本" if outcome.get("removed")
                    else ("已标记为已掌握，再正确一次即移出" if is_correct
                          else "仍未答对，错题保留")),
    })


@router.get("/api/mistakes/questions")
def mistake_questions(page: int = 1, size: int = 20, user: Principal = Depends(current_user)):
    """错题重做所需题目内容（不含正确答案之外的敏感信息）。"""
    if user.role is not Role.STUDENT:
        raise forbidden("错题重做面向学生")
    rows = db.query(
        "SELECT m.id AS mistake_id, m.wrong_answer, m.error_at, q.*"
        " FROM mistake m JOIN question q ON q.id=m.question_id"
        f" WHERE m.user_id=? AND {analytics.PRACTICE_VISIBLE} ORDER BY m.error_at DESC",
        (user.user_id, user.user_id))
    items = [{
        "mistake_id": r["mistake_id"],
        "question_id": r["id"],
        "stem": r["stem"],
        "qtype": r["qtype"],
        "options": jloads(r["options_json"], []) if r["options_json"] else [],
        "wrong_answer": r["wrong_answer"],
        "error_at": r["error_at"],
    } for r in rows]
    return ok(paginate(items, page, size))
