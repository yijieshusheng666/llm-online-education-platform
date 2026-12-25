"""作业与批改（FR-06-01~04；表 6-2）。"""
from __future__ import annotations

import json
from pathlib import Path

from fastapi import Depends, APIRouter, File, Form, Header, Request, UploadFile

from .. import config, db
from ..api_util import bad, conflict, forbidden, not_found, ok, paginate
from ..roles import Role
from ..security import audit, current_user, Principal
from ..util import jdumps, jloads, now_iso, parse_iso
from ..services import grading
from ..services.scope import assignment_of, class_of, course_of

router = APIRouter()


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
    payload = await request.json()

    course_id = payload.get("course_id")
    class_id = payload.get("class_id")
    title = str(payload.get("title", "")).strip()
    if not course_id or not class_id:
        raise bad("必须指定 course_id 与 class_id")
    if not title:
        raise bad("作业标题不能为空")
    course_of(user, int(course_id))
    class_of(user, int(class_id))

    atype = str(payload.get("type", "HOMEWORK")).upper()
    if atype not in grading.TYPE_LABELS:
        raise bad("作业类型必须是 PRACTICE / HOMEWORK / EXAM")

    try:
        rubric = grading.normalize_rubric(payload.get("rubric"))
    except grading.RubricError as e:
        raise bad(str(e))

    due_at = payload.get("due_at")
    if due_at:
        if parse_iso(str(due_at)) is None:
            raise bad("due_at 必须是 ISO 8601 时间")
    total_score = float(sum(r["score"] for r in rubric))
    if total_score <= 0:
        raise bad("评分标准分值之和必须大于零")

    submit_mode = str(payload.get("submit_mode", "TEXT")).upper()
    if submit_mode not in ("TEXT", "FILE", "BOTH", "ONLINE"):
        raise bad("submit_mode 必须是 TEXT / FILE / BOTH / ONLINE")

    questions = payload.get("questions") or []
    if not isinstance(questions, list):
        raise bad("questions 必须是数组")

    aid = db.execute(
        "INSERT INTO assignment (course_id, class_id, title, type, rubric_json, due_at, status,"
        " created_by, created_at, total_score, submit_mode, allow_late, ai_locked)"
        " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (int(course_id), int(class_id), title, atype, jdumps(rubric), due_at,
         "ASSIGNED", user.user_id, now_iso(), total_score, submit_mode,
         1 if payload.get("allow_late", True) else 0, 1 if atype == "EXAM" else 0),
    )

    for i, q in enumerate(questions):
        if not isinstance(q, dict) or not str(q.get("stem", "")).strip():
            continue
        db.execute(
            "INSERT INTO question (course_id, chapter_id, assignment_id, knowledge_point_id,"
            " seq, stem, qtype, options_json, answer, difficulty, score)"
            " VALUES (?,?,?,?,?,?,?,?,?,?,?)",
            (int(course_id), q.get("chapter_id"), aid, q.get("knowledge_point_id"),
             int(q.get("seq", i + 1)), str(q["stem"]).strip(),
             str(q.get("qtype", "SINGLE")).upper(),
             jdumps(q.get("options", [])) if q.get("options") else None,
             str(q.get("answer", "")).strip() or None,
             int(q.get("difficulty", 3)), float(q.get("score", 0)),
            ),
        )
    audit(user, "ASSIGNMENT_CREATE", "ASSIGNMENT", aid, request.client.host, title)
    row = db.query_one("SELECT * FROM assignment WHERE id=?", (aid,))
    return ok(_assignment_public(row), "作业已布置")


@router.get("/api/assignments")
def list_assignments(course_id: int | None = None, class_id: int | None = None,
                     page: int = 1, size: int = 20, user: Principal = Depends(current_user)):
    sql = "SELECT * FROM assignment WHERE 1=1"
    params: list = []
    if user.role is Role.STUDENT:
        ids = list(user.class_ids)
        if not ids:
            return ok({"list": [], "total": 0, "page": page, "size": size})
        sql += f" AND class_id IN ({','.join('?' * len(ids))})"
        params += ids
    elif user.role in (Role.TEACHER, Role.ASSISTANT):
        ids = list(user.class_ids)
        if not ids:
            return ok({"list": [], "total": 0, "page": page, "size": size})
        sql += f" AND class_id IN ({','.join('?' * len(ids))})"
        params += ids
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
    a = assignment_of(user, assignment_id)
    item = _assignment_public(a)
    item["questions"] = [{
        "id": q["id"], "seq": q["seq"], "stem": q["stem"], "qtype": q["qtype"],
        "options": jloads(q["options_json"], []) if q["options_json"] else [],
        "score": q["score"], "difficulty": q["difficulty"],
        # 答案不下发学生
        "answer": q["answer"] if user.role is not Role.STUDENT else None,
    } for q in db.query("SELECT * FROM question WHERE assignment_id=? ORDER BY seq",
                        (assignment_id,))]
    return ok(item)


@router.post("/api/assignments/{assignment_id}/submissions")
async def submit_assignment(
    assignment_id: int,
    request: Request,
    content: str | None = Form(None),
    file: UploadFile | None = File(None),
    idempotency_key: str | None = Header(None, alias="Idempotency-Key"),
    user: Principal = Depends(current_user),
):
    """提交作业（表 6-2）。权限：学生。支持草稿与补交、幂等键。"""
    if not user.may("assignment_submit", "write"):
        raise forbidden("仅学生可提交作业")
    a = assignment_of(user, assignment_id)
    if a["type"] == grading.TYPE_EXAM:
        # 考试类关闭 AI 作答入口，但仍允许正常提交作答
        pass

    existing = db.query_one(
        "SELECT * FROM submission WHERE assignment_id=? AND user_id=?",
        (assignment_id, user.user_id))
    if existing and existing["status"] == "PUBLISHED":
        raise conflict("成绩已发布，不能再修改提交")

    if idempotency_key and existing and existing["idempotency_key"] == idempotency_key:
        return ok({"submission_id": existing["id"], "idempotent": True,
                    "status": existing["status"]}, "重复请求，返回首次结果")

    file_path = None
    if file is not None and file.filename:
        if a["submit_mode"] in ("TEXT",):
            raise bad("该作业仅支持文本提交")
        config.ensure_dirs()
        suffix = Path(file.filename).suffix.lower()
        fname = f"sub_{assignment_id}_{user.user_id}_{now_iso().replace(':','').replace('-','')}{suffix}"
        target = config.UPLOAD_DIR / fname
        target.write_bytes(await file.read())
        if not target.stat().st_size:
            raise bad("上传文件为空")
        file_path = str(target)

    # 是否草稿：content 为空且没有文件视为草稿
    is_draft = content is None and file_path is None
    if not is_draft and a["submit_mode"] in ("FILE",) and not file_path:
        raise bad("该作业必须上传文件")

    late = 0
    if not is_draft and a["due_at"]:
        due = parse_iso(a["due_at"])
        cur = parse_iso(now_iso())
        if due and cur and cur > due:
            if not a["allow_late"]:
                raise bad("已过截止时间且该作业不允许补交")
            late = 1

    status = "DRAFT" if is_draft else ("LATE" if late else "SUBMITTED")
    submitted_at = None if is_draft else now_iso()

    if existing:
        db.execute_rowcount(
            "UPDATE submission SET content=?, file_path=COALESCE(?,file_path),"
            " submitted_at=COALESCE(?,submitted_at), status=?, idempotency_key=?, is_draft=?,"
            " late=? WHERE id=?",
            (content, file_path, submitted_at, status, idempotency_key, 1 if is_draft else 0,
             late, existing["id"]),
        )
        sid = existing["id"]
    else:
        sid = db.execute(
            "INSERT INTO submission (assignment_id, user_id, content, file_path, submitted_at,"
            " status, idempotency_key, is_draft, late) VALUES (?,?,?,?,?,?,?,?,?)",
            (assignment_id, user.user_id, content, file_path, submitted_at, status,
             idempotency_key, 1 if is_draft else 0, late),
        )

    if not is_draft and a["type"] == grading.TYPE_EXAM:
        _auto_judge_objective(sid, assignment_id, user.user_id)

    audit(user, "SUBMISSION", "SUBMISSION", sid, request.client.host, status)
    return ok({
        "submission_id": sid,
        "status": status,
        "late": bool(late),
        "received_at": now_iso(),
        "message": "草稿已保存" if is_draft else "提交成功，已进入批改流程",
        "idempotent": False,
    })


def _auto_judge_objective(submission_id: int, assignment_id: int, user_id: int) -> None:
    """客观题即时判分并写入作答记录（用于掌握度与错题本）。"""
    sub = db.query_one("SELECT * FROM submission WHERE id=?", (submission_id,))
    content = jloads(sub["content"], {}) if sub and sub["content"] else {}
    answers = content.get("objective", {}) if isinstance(content, dict) else {}
    for q in db.query("SELECT * FROM question WHERE assignment_id=?", (assignment_id,)):
        if q["qtype"] not in ("SINGLE", "MULTI", "JUDGE", "FILL"):
            continue
        raw = answers.get(str(q["id"])) if isinstance(answers, dict) else None
        correct = grading.judge_objective(q["qtype"], raw, q["answer"])
        from ..services import analytics
        analytics.record_attempt(user_id, q["id"], raw, correct,
                                 float(q["score"]) if correct else 0.0,
                                 source="ASSIGNMENT", submission_id=submission_id)


@router.get("/api/submissions/{submission_id}")
def get_submission(submission_id: int, user: Principal = Depends(current_user)):
    sub = db.query_one("SELECT * FROM submission WHERE id=?", (submission_id,))
    if not sub:
        raise not_found("提交记录不存在")
    a = assignment_of(user, sub["assignment_id"])
    if user.role is Role.STUDENT and sub["user_id"] != user.user_id:
        raise forbidden("只能查看本人提交")
    if user.role in (Role.TEACHER, Role.ASSISTANT) and a["class_id"] not in user.class_ids:
        raise forbidden("只能查看所授班级的提交")

    g = db.query_one("SELECT * FROM grading_result WHERE submission_id=?", (submission_id,))
    payload = {
        "id": sub["id"],
        "assignment_id": sub["assignment_id"],
        "user_id": sub["user_id"],
        "content": sub["content"],
        "file_path": sub["file_path"],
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
    a = assignment_of(user, assignment_id)
    if user.role is Role.STUDENT:
        raise forbidden("学生不具备查看全班提交的权限")
    if not user.may("assignment_submit", "read"):
        raise forbidden("无权限")
    rows = db.query(
        "SELECT s.*, g.id AS grading_id, g.total_score, g.published, g.reviewed_at,"
        " g.precheck_status, u.account FROM submission s"
        " LEFT JOIN grading_result g ON g.submission_id=s.id"
        " JOIN app_user u ON u.id=s.user_id"
        " WHERE s.assignment_id=? ORDER BY s.user_id", (assignment_id,))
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
        saved = grading.save_precheck_result(submission_id, outcome, user.user_id)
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
            "notice": "AI 预批改结果不合规，已丢弃并转人工批改，未计入 AI 批改统计",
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
    payload = await request.json()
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
    payload = await request.json()
    reason = str(payload.get("reason", "")).strip()
    if not reason:
        raise bad("请填写申诉理由")
    g = db.query_one(
        "SELECT g.*, s.user_id AS student_id FROM grading_result g"
        " JOIN submission s ON s.id=g.submission_id WHERE g.id=?", (grading_id,))
    if not g:
        raise not_found("批改记录不存在")
    if g["student_id"] != user.user_id:
        raise forbidden("只能申诉本人成绩")
    if not g["published"]:
        raise bad("成绩尚未发布，不能申诉")
    hid = db.execute(
        "INSERT INTO handoff (conversation_id, message_id, course_id, user_id, question,"
        " status, created_at) VALUES (?,?,?,?,?,?,?)",
        (None, None, 0, user.user_id, f"[成绩申诉] grading_id={grading_id}：{reason}",
         "PENDING", now_iso()),
    )
    audit(user, "GRADING_APPEAL", "GRADING", grading_id, detail=reason)
    return ok({"handoff_id": hid, "status": "PENDING"})
