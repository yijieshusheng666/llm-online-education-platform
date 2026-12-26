"""作业与批改（FR-06-01~04；表 6-2）。"""
from __future__ import annotations

import json
import math
from uuid import uuid4
from pathlib import Path

from fastapi import Depends, APIRouter, File, Form, Header, Request, UploadFile

from fastapi.responses import FileResponse
from pydantic import BaseModel, Field, ValidationError

from .. import config, db
from ..api_util import json_object, bad, conflict, forbidden, not_found, ok, paginate
from ..roles import Role
from ..security import audit, current_user, Principal
from ..util import jdumps, jloads, now_iso, parse_iso
from ..services import grading
from ..services.scope import assignment_of, class_of, course_of

router = APIRouter()


class QuestionInput(BaseModel):
    stem: str
    seq: int | None = Field(default=None, ge=1, le=2**31-1)
    chapter_id: int | None = Field(default=None, gt=0, lt=2**63)
    knowledge_point_id: int | None = Field(default=None, gt=0, lt=2**63)
    qtype: str = "SINGLE"
    options: list[str] | None = None
    answer: str | None = None
    difficulty: int = Field(default=3, ge=1, le=5)
    score: float = Field(default=0, ge=0, allow_inf_nan=False)


def _assignment_public(a) -> dict:
    rubric = jloads(a["rubric_json"], []) or []
    return {
        "id": a["id"],
        "course_id": a["course_id"],
        "class_id": a["class_id"],
        "title": a["title"],
        "type": a["type"],
        "type_label": grading.TYPE_LABELS.get(a["type"], a["type"]),
        "ai_policy": {
            "PRACTICE": "允许 AI 提供完整思路",
            "HOMEWORK": "允许思路提示，限制直接答案",
            "EXAM": "AI 作答入口已关闭，仅保留材料检索",
        }.get(a["type"], ""),
        "ai_locked": a["type"] == grading.TYPE_EXAM,
        "rubric": rubric,
        "due_at": a["due_at"],
        "status": a["status"],
        "total_score": a["total_score"],
        "submit_mode": a["submit_mode"],
        "allow_late": bool(a["allow_late"]),
        "created_at": a["created_at"],
    }


@router.post("/api/assignments")
async def create_assignment(request: Request, user: Principal = Depends(current_user)):
    """布置作业（表 6-2）。权限：教师、课程管理员。"""
    if not user.may("assignment_create", "write"):
        raise forbidden("无布置作业权限")
    payload = await json_object(request)

    try:
        course_id = int(str(payload.get("course_id")))
        class_id = int(str(payload.get("class_id")))
    except ValueError:
        raise bad("必须指定有效的 course_id 与 class_id")
    if not (0 < class_id < 2**63 and 0 < course_id < 2**63):
        raise bad("课程或班级编号无效")
    title = str(payload.get("title") or "").strip()
    if not title:
        raise bad("作业标题不能为空")
    course_of(user, course_id)
    class_of(user, class_id)
    if not db.query_one("SELECT 1 FROM class_course WHERE class_id=? AND course_id=?", (class_id, course_id)):
        raise bad("该班级未绑定指定课程")

    atype = str(payload.get("type", "HOMEWORK")).upper()
    if atype not in grading.TYPE_LABELS:
        raise bad("作业类型必须是 PRACTICE / HOMEWORK / EXAM")

    try:
        rubric = grading.normalize_rubric(payload.get("rubric"))
    except grading.RubricError as e:
        raise bad(str(e))

    due_at = payload.get("due_at")
    if due_at is not None and (not isinstance(due_at, str) or parse_iso(due_at) is None):
        raise bad("due_at 必须是 ISO 8601 时间")
    if not isinstance(payload.get("allow_late", True), bool):
        raise bad("allow_late 必须是布尔值")
    total_score = float(sum(r["score"] for r in rubric))
    if not math.isfinite(total_score) or total_score <= 0:
        raise bad("评分标准分值之和必须大于零")

    submit_mode = str(payload.get("submit_mode", "TEXT")).upper()
    if submit_mode not in ("TEXT", "FILE", "BOTH", "ONLINE"):
        raise bad("submit_mode 必须是 TEXT / FILE / BOTH / ONLINE")

    questions = payload.get("questions", [])
    if not isinstance(questions, list):
        raise bad("questions 必须是数组")
    objective_total = 0.0
    with db.transaction():
        aid = db.execute(
            "INSERT INTO assignment (course_id, class_id, title, type, rubric_json, due_at, status,"
            " created_by, created_at, total_score, submit_mode, allow_late, ai_locked)"
            " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (course_id, class_id, title, atype, jdumps(rubric), due_at,
             "ASSIGNED", user.user_id, now_iso(), total_score, submit_mode,
             bool(payload.get("allow_late", True)), atype == "EXAM"))
        for i, raw in enumerate(questions, 1):
            try:
                q = QuestionInput.model_validate(raw)
            except ValidationError:
                raise bad(f"第 {i} 题格式或分值无效")
            qtype = q.qtype.upper()
            if not q.stem.strip() or qtype not in ("SINGLE", "MULTI", "JUDGE", "FILL", "SUBJECTIVE"):
                raise bad(f"第 {i} 题题干或题型无效")
            if qtype != "SUBJECTIVE":
                objective_total += q.score
                if objective_total > total_score + 1e-9:
                    raise bad("客观题分值之和不能超过作业满分")
            if q.chapter_id and not db.query_one(
                "SELECT 1 FROM chapter WHERE id=? AND course_id=?", (q.chapter_id, course_id)
            ):
                raise bad(f"第 {i} 题章节不属于当前课程")
            if q.knowledge_point_id and not db.query_one(
                "SELECT 1 FROM knowledge_point WHERE id=? AND course_id=?", (q.knowledge_point_id, course_id)
            ):
                raise bad(f"第 {i} 题知识点不属于当前课程")
            db.execute(
                "INSERT INTO question (course_id, chapter_id, assignment_id, knowledge_point_id,"
                " seq, stem, qtype, options_json, answer, difficulty, score)"
                " VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                (course_id, q.chapter_id, aid, q.knowledge_point_id, q.seq or i, q.stem.strip(),
                 qtype, jdumps(q.options) if q.options else None, (q.answer or "").strip() or None,
                 q.difficulty, q.score))
    audit(user, "ASSIGNMENT_CREATE", "ASSIGNMENT", aid, request.client.host, title)
    row = db.query_one("SELECT * FROM assignment WHERE id=?", (aid,))
    return ok(_assignment_public(row), "作业已布置")


@router.get("/api/assignments")
def list_assignments(course_id: int | None = None, class_id: int | None = None,
                     page: int = 1, size: int = 20, user: Principal = Depends(current_user)):
    if user.role not in (Role.STUDENT, Role.TEACHER, Role.ASSISTANT, Role.COURSE_ADMIN):
        raise forbidden("无作业访问权限")
    sql = ("SELECT * FROM assignment WHERE class_id IN (SELECT id FROM class_group WHERE org_id=?)"
           " AND course_id IN (SELECT id FROM course WHERE org_id=?)")
    params: list = [user.org_id, user.org_id]
    if user.role is not Role.COURSE_ADMIN:
        if not user.class_ids:
            return ok(paginate([], page, size))
        sql += f" AND class_id IN ({','.join('?' * len(user.class_ids))})"
        params.extend(user.class_ids)
    if course_id:
        sql += " AND course_id=?"
        params.append(course_id)
    if class_id:
        sql += " AND class_id=?"
        params.append(class_id)
    sql += " ORDER BY created_at DESC, id DESC"
    rows = db.query(sql, params)

    items = []
    for a in rows:
        item = _assignment_public(a)
        if user.role is Role.STUDENT:
            sub = db.query_one(
                "SELECT * FROM submission WHERE assignment_id=? AND user_id=?",
                (a["id"], user.user_id))
            item["my_submission"] = {
                "id": sub["id"], "status": sub["status"], "is_draft": bool(sub["is_draft"]),
                "submitted_at": sub["submitted_at"], "late": bool(sub["late"]),
            } if sub else None
        else:
            c = db.query_one(
                "SELECT COUNT(*) AS total FROM class_member WHERE class_id=? AND role_in_class='STUDENT'",
                (a["class_id"],))["total"]
            s = db.query_one(
                "SELECT COUNT(*) AS c FROM submission WHERE assignment_id=? AND is_draft=0",
                (a["id"],))["c"]
            item["progress"] = {"students": c, "submitted": s}
        items.append(item)
    return ok(paginate(items, page, size))


@router.get("/api/assignments/{assignment_id}")
def get_assignment(assignment_id: int, user: Principal = Depends(current_user)):
    item = _assignment_public(assignment_of(user, assignment_id))
    item["questions"] = [{
        "id": q["id"], "seq": q["seq"], "stem": q["stem"], "qtype": q["qtype"],
        "options": jloads(q["options_json"], []) if q["options_json"] else [],
        "score": q["score"], "difficulty": q["difficulty"],
        # 答案不下发学生
        "answer": q["answer"] if user.role is not Role.STUDENT else None,
    } for q in db.query("SELECT * FROM question WHERE assignment_id=? ORDER BY seq",
                        (assignment_id,))]
    objective_total = sum(q["score"] for q in item["questions"] if q["qtype"] != "SUBJECTIVE")
    item["subjective_rubric"] = grading.subjective_rubric(item["rubric"], item["total_score"] - objective_total)
    return ok(item)


@router.post("/api/assignments/{assignment_id}/submissions")
async def submit_assignment(
    assignment_id: int,
    request: Request,
    content: str | None = Form(None),
    is_draft: bool | None = Form(None),
    file: UploadFile | None = File(None),
    idempotency_key: str | None = Header(None, alias="Idempotency-Key"),
    user: Principal = Depends(current_user),
):
    """提交作业（表 6-2）。权限：学生。支持草稿与补交、幂等键。"""
    if not user.may("assignment_submit", "write"):
        raise forbidden("仅学生可提交作业")
    assignment_of(user, assignment_id)
    target = None
    if file is not None and file.filename:
        data = await file.read()
        if not data:
            raise bad("上传文件为空")
        suffix = Path(file.filename).suffix.lower()
        if len(suffix) > 20 or (suffix and not suffix[1:].isalnum()):
            raise bad("附件扩展名无效")
        target = config.UPLOAD_DIR / f"sub_{assignment_id}_{user.user_id}_{uuid4().hex}{suffix}"
    try:
        if target:
            target.write_bytes(data)
        result = grading.submit(assignment_id, user.user_id, content, str(target) if target else None,
                                idempotency_key, is_draft)
    except Exception:
        if target:
            target.unlink(missing_ok=True)
        raise
    if result["idempotent"]:
        if target:
            target.unlink(missing_ok=True)
        return ok(result, "重复请求，返回首次结果")
    audit(user, "SUBMISSION", "SUBMISSION", result["submission_id"], request.client.host, result["status"])
    return ok(result)


def _visible_submission(submission_id: int, user: Principal):
    if not user.may("assignment_submit"):
        raise forbidden("无提交查看权限")
    sub = db.query_one("SELECT * FROM submission WHERE id=?", (submission_id,))
    if not sub:
        raise not_found("提交记录不存在")
    assignment_of(user, sub["assignment_id"])
    if sub["user_id"] != user.user_id and (user.is_student or sub["is_draft"]):
        raise forbidden("只能查看本人作答或所授班级的正式提交")
    return sub


@router.get("/api/submissions/{submission_id}/file")
def download_submission(submission_id: int, user: Principal = Depends(current_user)):
    sub = _visible_submission(submission_id, user)
    if not sub["file_path"]:
        raise not_found("没有附件")
    path = Path(sub["file_path"]).resolve()
    if path.parent != config.UPLOAD_DIR.resolve() or not path.is_file():
        raise not_found("附件不存在")
    return FileResponse(path, media_type="application/octet-stream", filename=f"作答{submission_id}{path.suffix}")


@router.get("/api/submissions/{submission_id}")
def get_submission(submission_id: int, user: Principal = Depends(current_user)):
    sub = _visible_submission(submission_id, user)
    g = db.query_one("SELECT * FROM grading_result WHERE submission_id=?", (submission_id,))
    payload = {
        "id": sub["id"],
        "assignment_id": sub["assignment_id"],
        "user_id": sub["user_id"],
        "content": sub["content"],
        "file_path": f"/api/submissions/{submission_id}/file" if sub["file_path"] else None,
        "file_name": f"作答{submission_id}{Path(sub['file_path']).suffix}" if sub["file_path"] else None,
        "submitted_at": sub["submitted_at"],
        "status": sub["status"],
        "late": bool(sub["late"]),
        "is_draft": bool(sub["is_draft"]),
        "grading": None,
    }
    if g:
        published = bool(g["published"])
        # 未经教师确认的结果对学员不可见（需求 3.2.3）
        can_see = (user.role is not Role.STUDENT) or published
        if can_see:
            payload["grading"] = {
                "id": g["id"],
                "items": jloads(g["item_scores_json"], []),
                "total_score": g["total_score"],
                "comment": g["comment"],
                "ai_comment": g["ai_comment"],
                "ai_total_score": g["ai_total_score"],
                "precheck_status": g["precheck_status"],
                "reviewed_at": g["reviewed_at"],
                "reviewed": bool(g["reviewed_at"]),
                "published": published,
                "review_diff": jloads(g["review_diff_json"], []),
                "label": "AI 预批改，以教师复核为准",
            }
        else:
            payload["grading"] = {"pending_review": True,
                                   "notice": "AI 预批改结果待教师复核，确认后可见"}
    return ok(payload)


@router.get("/api/assignments/{assignment_id}/submissions")
def list_submissions(assignment_id: int, page: int = 1, size: int = 50, user: Principal = Depends(current_user)):
    assignment_of(user, assignment_id)
    if user.role is Role.STUDENT:
        raise forbidden("学生不具备查看全班提交的权限")
    if not user.may("assignment_submit", "read"):
        raise forbidden("无权限")
    rows = db.query(
        "SELECT s.*, g.id AS grading_id, g.total_score, g.published, g.reviewed_at,"
        " g.precheck_status, u.account FROM submission s"
        " LEFT JOIN grading_result g ON g.submission_id=s.id"
        " JOIN app_user u ON u.id=s.user_id"
        " WHERE s.assignment_id=? AND s.is_draft=0 ORDER BY s.user_id", (assignment_id,))
    items = [{
        "submission_id": r["id"],
        "user_id": r["user_id"],
        "account": r["account"],
        "status": r["status"],
        "is_draft": bool(r["is_draft"]),
        "submitted_at": r["submitted_at"],
        "grading_id": r["grading_id"],
        "precheck_status": r["precheck_status"],
        "total_score": r["total_score"],
        "reviewed": bool(r["reviewed_at"]),
        "published": bool(r["published"]),
    } for r in rows]
    return ok(paginate(items, page, size))


@router.post("/api/submissions/{submission_id}/precheck")
def precheck_submission(submission_id: int, request: Request, user: Principal = Depends(current_user)):
    """触发 AI 预批改（表 6-2）。权限：教师/助教。"""
    if not user.may("grading_review", "write"):
        raise forbidden("无批改权限")
    sub = db.query_one("SELECT * FROM submission WHERE id=?", (submission_id,))
    if not sub:
        raise not_found("提交记录不存在")
    a = assignment_of(user, sub["assignment_id"])
    if a["class_id"] not in user.class_ids:
        raise forbidden("只能批改所授班级的作业")

    try:
        outcome = grading.precheck(submission_id, user.user_id)
        saved = grading.save_precheck_result(submission_id, outcome, user.user_id, original=sub)
    except ValueError as e:
        raise conflict(str(e))

    audit(user, "PRECHECK", "SUBMISSION", submission_id, request.client.host,
          saved["status"], "OK" if outcome.ok else "FALLBACK")

    if not outcome.ok:
        # 格式不合法的结果直接丢弃并转人工，不做容错修补（需求 3.2.3）
        g = db.query_one("SELECT id FROM grading_result WHERE submission_id=?", (submission_id,))
        return ok({
            "submission_id": submission_id,
            "grading_id": g["id"] if g else None,
            "precheck_status": "FALLBACK",
            "discarded": True,
            "reason": outcome.reason,
            "notice": "本次作答已转人工批改，未计入 AI 批改统计",
        })

    return ok({
        "submission_id": submission_id,
        "grading_id": saved["grading_id"],
        "precheck_status": "READY",
        "total_score": outcome.total_score,
        "items": outcome.items,
        "comment": outcome.comment,
        "suggestions": outcome.suggestions,
        "label": "AI 预批改，以教师复核为准",
        "need_review": True,
    })


@router.put("/api/grading/{grading_id}/review")
async def review_grading(grading_id: int, request: Request, user: Principal = Depends(current_user)):
    """教师复核并确认成绩（表 6-2）。权限：教师。"""
    if not user.may("grading_review", "write"):
        raise forbidden("无复核权限")
    payload = await json_object(request)
    g = db.query_one(
        "SELECT g.*, a.class_id FROM grading_result g JOIN submission s ON s.id=g.submission_id"
        " JOIN assignment a ON a.id=s.assignment_id WHERE g.id=?", (grading_id,))
    if not g:
        raise not_found("批改记录不存在")
    if g["class_id"] not in user.class_ids:
        raise forbidden("只能复核所授班级的作业")

    items = payload.get("items")
    if items is not None and not isinstance(items, list):
        raise bad("items 必须是数组")
    comment = payload.get("comment")
    total = payload.get("total_score")

    try:
        result = grading.review(grading_id, user.user_id, items, comment, total)
    except ValueError as e:
        raise bad(str(e))
    audit(user, "GRADING_REVIEW", "GRADING", grading_id, request.client.host,
          json.dumps(result["diff"], ensure_ascii=False))
    return ok({**result, "reviewed_at": now_iso(), "label": "AI 预批改，以教师复核为准"})


@router.post("/api/grading/{grading_id}/publish")
def publish_grading(grading_id: int, request: Request, user: Principal = Depends(current_user)):
    """发布成绩（表 6-2）。权限：教师。幂等：重复请求返回首次结果。"""
    if not user.may("grading_review", "write"):
        raise forbidden("无发布成绩权限")
    g = db.query_one(
        "SELECT g.*, a.class_id FROM grading_result g JOIN submission s ON s.id=g.submission_id"
        " JOIN assignment a ON a.id=s.assignment_id WHERE g.id=?", (grading_id,))
    if not g:
        raise not_found("批改记录不存在")
    if g["class_id"] not in user.class_ids:
        raise forbidden("只能发布所授班级的成绩")
    try:
        result = grading.publish(grading_id, user.user_id)
    except ValueError as e:
        raise bad(str(e))
    audit(user, "GRADING_PUBLISH", "GRADING", grading_id, request.client.host)
    return ok({**result, "label": "AI 预批改，以教师复核为准"})


@router.post("/api/grading/{grading_id}/appeal")
async def appeal_grading(grading_id: int, request: Request, user: Principal = Depends(current_user)):
    """成绩申诉（表 4-2）。学生发起，进入教师待办，结论留痕。"""
    payload = await json_object(request)
    reason = str(payload.get("reason", "")).strip()
    if not reason:
        raise bad("请填写申诉理由")
    g = db.query_one(
        "SELECT g.*, s.user_id AS student_id, a.course_id FROM grading_result g"
        " JOIN submission s ON s.id=g.submission_id JOIN assignment a ON a.id=s.assignment_id WHERE g.id=?", (grading_id,))
    if not g:
        raise not_found("批改记录不存在")
    if g["student_id"] != user.user_id:
        raise forbidden("只能申诉本人成绩")
    if not g["published"]:
        raise bad("成绩尚未发布，不能申诉")
    hid = db.execute(
        "INSERT INTO handoff (conversation_id, message_id, course_id, user_id, question,"
        " status, created_at) VALUES (?,?,?,?,?,?,?)",
        (None, None, g["course_id"], user.user_id, f"[成绩申诉] grading_id={grading_id}：{reason}",
         "PENDING", now_iso()),
    )
    audit(user, "GRADING_APPEAL", "GRADING", grading_id, detail=reason)
    return ok({"handoff_id": hid, "status": "PENDING"})
