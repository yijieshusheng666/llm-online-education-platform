"""课程结构、资源上传、知识库（FR-02-01~03、FR-03-01~03；表 6-2）。"""
from __future__ import annotations

import json
from uuid import uuid4
from pathlib import Path

from fastapi import Depends, APIRouter, Form, Request, UploadFile, File

from .. import config, db
from ..api_util import json_object, bad, forbidden, not_found, ok
from ..roles import Role
from ..security import audit, current_user, Principal
from ..util import now_iso
from ..services import knowledge, moderation
from ..services.parser import ParseError, parse_file
from ..services.scope import course_of

router = APIRouter()

RESOURCE_TYPES = {"LECTURE", "TEXTBOOK", "SLIDE", "EXERCISE", "REFERENCE"}
RESOURCE_TYPE_LABELS = {
    "LECTURE": "讲义", "TEXTBOOK": "教材章节", "SLIDE": "课件",
    "EXERCISE": "习题与解析", "REFERENCE": "参考文献",
}


def course_payload(course_id: int) -> dict:
    course = db.query_one("SELECT * FROM course WHERE id=?", (course_id,))
    if not course:
        raise not_found("课程不存在")
    chapters = db.query(
        "SELECT * FROM chapter WHERE course_id=? ORDER BY parent_id IS NOT NULL, seq",
        (course_id,),
    )
    children: dict[int, list] = {}
    roots = []
    for c in chapters:
        if c["parent_id"] is None:
            roots.append(c)
        else:
            children.setdefault(c["parent_id"], []).append(c)
    structure = []
    for ch in roots:
        structure.append({
            "id": ch["id"], "title": ch["title"], "seq": ch["seq"],
            "visible": bool(ch["visible"]),
            "sections": [{"id": s["id"], "title": s["title"], "seq": s["seq"],
                          "visible": bool(s["visible"])}
                         for s in children.get(ch["id"], [])],
        })
    return {
        "id": course["id"],
        "name": course["name"],
        "subject": course["subject"],
        "status": course["status"],
        "owner_id": course["owner_id"],
        "chapters": structure,
    }


@router.post("/api/courses")
async def create_course(request: Request, user: Principal = Depends(current_user)):
    """创建课程与章节结构。权限：课程管理员（表 6-2）。"""
    if user.role is not Role.COURSE_ADMIN:
        raise forbidden("仅课程管理员可创建课程结构")

    payload = await json_object(request)
    if not isinstance(payload.get("name"), str) or not isinstance(payload.get("subject") or "", str):
        raise bad("课程名称和学科必须是文本")
    name = payload["name"].strip()
    if not name:
        raise bad("课程名称不能为空")
    subject = (payload.get("subject") or "").strip() or None
    chapters = payload.get("chapters")
    if chapters is None:
        raise bad("必须提供章节结构")
    if not isinstance(chapters, list) or not chapters:
        raise bad("章节结构必须是非空数组")

    # 结构校验：三维「课程—章节—小节」
    def sequence(value):
        try:
            seq = int(str(value))
        except ValueError:
            raise bad("章节序号必须是整数")
        if not 0 <= seq < 2**63:
            raise bad("章节序号超出范围")
        return seq

    normalized = []
    for i, ch in enumerate(chapters):
        if not isinstance(ch, dict) or not str(ch.get("title", "")).strip():
            raise bad(f"第 {i + 1} 个章节缺少标题")
        sections = ch.get("sections", [])
        if not isinstance(sections, list):
            raise bad(f"第 {i + 1} 个章节的 sections 必须是数组")
        norm_secs = []
        for j, s in enumerate(sections):
            if not isinstance(s, dict) or not str(s.get("title", "")).strip():
                raise bad(f"第 {i + 1} 章第 {j + 1} 个小节缺少标题")
            norm_secs.append({"title": str(s["title"]).strip(),
                              "seq": sequence(s.get("seq", j + 1)),
                              "visible": 0 if s.get("visible") is False else 1})
        normalized.append({"title": str(ch["title"]).strip(),
                           "seq": sequence(ch.get("seq", i + 1)),
                           "visible": 0 if ch.get("visible") is False else 1,
                           "sections": norm_secs})

    course_id = db.execute(
        "INSERT INTO course (org_id, name, subject, status, owner_id, created_at)"
        " VALUES (?,?,?,?,?,?)",
        (user.org_id, name, subject, "COURSE_DRAFT", user.user_id, now_iso()),
    )
    for ch in normalized:
        ch_id = db.execute(
            "INSERT INTO chapter (course_id, parent_id, title, seq, visible) VALUES (?,?,?,?,?)",
            (course_id, None, ch["title"], ch["seq"], ch["visible"]),
        )
        for s in ch["sections"]:
            db.execute(
                "INSERT INTO chapter (course_id, parent_id, title, seq, visible) VALUES (?,?,?,?,?)",
                (course_id, ch_id, s["title"], s["seq"], s["visible"]),
            )
    audit(user, "COURSE_CREATE", "COURSE", course_id, request.client.host, name)
    return ok(course_payload(course_id), "课程已创建")


@router.get("/api/courses/{course_id}")
def get_course(course_id: int, user: Principal = Depends(current_user)):
    course_of(user, course_id)
    return ok(course_payload(course_id))


@router.get("/api/courses")
def list_courses(user: Principal = Depends(current_user)):
    if user.role in (Role.STUDENT, Role.TEACHER, Role.ASSISTANT):
        ids = list(user.course_ids)
        if not ids:
            return ok([])
        rows = db.query(
            f"SELECT * FROM course WHERE id IN ({','.join('?' * len(ids))}) ORDER BY id",
            ids,
        )
    else:
        rows = db.query("SELECT * FROM course WHERE org_id=? ORDER BY id", (user.org_id,))
    return ok([{"id": r["id"], "name": r["name"], "subject": r["subject"],
                "status": r["status"]} for r in rows])


@router.get("/api/resources")
def list_resources(course_id: int, chapter_id: int | None = None, user: Principal = Depends(current_user)):
    course_of(user, course_id)
    rows = db.query(
        "SELECT r.*, c.title AS section_title, p.title AS chapter_title "
        "FROM resource r JOIN chapter c ON c.id=r.chapter_id "
        "LEFT JOIN chapter p ON p.id=c.parent_id "
        "WHERE c.course_id=?" + (" AND r.chapter_id=?" if chapter_id else "") +
        (" AND r.parse_status='PARSED'" if user.is_student else "") +
        " ORDER BY p.seq, c.seq, r.version DESC, r.id",
        [course_id] + ([chapter_id] if chapter_id else []),
    )
    return ok([{
        "id": r["id"],
        "chapter_id": r["chapter_id"],
        "chapter": f"{r['chapter_title']} / {r['section_title']}",
        "type": r["type"],
        "type_label": RESOURCE_TYPE_LABELS.get(r["type"], r["type"]),
        "title": r["title"],
        "version": r["version"],
        "parse_status": r["parse_status"],
        "parse_note": r["parse_note"],
        "page_count": r["page_count"],
        "created_at": r["created_at"],
        "copyright_note": r["copyright_note"],
        "indexable": r["parse_status"] == "PARSED",
    } for r in rows])


@router.post("/api/resources")
async def upload_resource(
    request: Request,
    chapter_id: int = Form(...),
    type: str = Form(...),
    title: str = Form(...),
    copyright_note: str = Form(""),
    replace_resource_id: int | None = Form(None),
    file: UploadFile | None = File(None),
    user: Principal = Depends(current_user),
):
    """上传资源并触发解析（表 6-2）。权限：教师、课程管理员。"""
    if not user.may("resource_upload", "write"):
        raise forbidden("无资源上传权限")
    if type not in RESOURCE_TYPES:
        raise bad(f"资源类型必须是 {', '.join(sorted(RESOURCE_TYPES))} 之一")

    section = db.query_one("SELECT * FROM chapter WHERE id=?", (chapter_id,))
    if not section:
        raise not_found("章节不存在")
    if section["parent_id"] is None:
        raise bad("资源必须挂载在小节下（课程—章节—小节三级结构）")
    course = course_of(user, section["course_id"])

    if not title.strip():
        raise bad("资源标题不能为空")
    if not copyright_note.strip():
        raise bad("必须填写版权说明（业务约束：资源须确认版权归属或已获授权）")

    config.ensure_dirs()
    version = 1
    if replace_resource_id:
        prev = db.query_one("SELECT * FROM resource WHERE id=?", (replace_resource_id,))
        if not prev:
            raise not_found("待替换的资源不存在")
        if prev["chapter_id"] != chapter_id:
            raise bad("替换资源必须属于当前小节")
        version = int(prev["version"]) + 1

    stored_name = ""
    saved_path: Path | None = None
    raw_bytes = b""
    if file is not None and file.filename:
        raw_bytes = await file.read()
        suffix = Path(file.filename).suffix.lower()
        stored_name = f"{course['id']}_{chapter_id}_{uuid4().hex}{suffix}"
        saved_path = config.UPLOAD_DIR / stored_name
        if not raw_bytes:
            raise bad("上传文件为空")
        saved_path.write_bytes(raw_bytes)

    if file is None or not file.filename:
        raise bad("必须上传资源文件")

    # 输入层内容审核：命中不当内容则进入审核队列，资源不可见
    res_id = db.execute(
        "INSERT INTO resource (chapter_id, type, title, file_path, version, parse_status,"
        " copyright_note, parse_note, page_count, uploaded_by, created_at)"
        " VALUES (?,?,?,?,?,?,?,?,?,?,?)",
        (chapter_id, type, title.strip(), str(saved_path), version, "PARSING",
         copyright_note.strip(), None, 0, user.user_id, now_iso()),
    )

    try:
        doc = parse_file(saved_path)
    except ParseError as e:
        # 解析失败：保留原文件并标记失败原因（表 4-2）
        db.execute_rowcount(
            "UPDATE resource SET parse_status='FAILED', parse_note=? WHERE id=?",
            (e.reason, res_id),
        )
        audit(user, "RESOURCE_UPLOAD", "RESOURCE", res_id, request.client.host,
              f"parse failed: {e.reason}", "FAILED")
        return ok({"resource_id": res_id, "parse_status": "FAILED", "parse_note": e.reason},
                  "资源已保存，解析失败")

    db.execute_rowcount(
        "UPDATE resource SET page_count=? WHERE id=?",
        (doc.page_count, res_id),
    )

    # 敏感内容检测（FR-09-01）
    flat = "\n".join(b.text for b in doc.blocks)
    unsafe = moderation.detect_unsafe(flat)
    if unsafe:
        moderation.record_resource_review(res_id, "资源含敏感内容：" + ",".join(unsafe), flat)
        db.execute_rowcount("UPDATE resource SET parse_status='REVIEW' WHERE id=?", (res_id,))
        audit(user, "RESOURCE_UPLOAD", "RESOURCE", res_id, request.client.host,
              "pending moderation", "PENDING")
        return ok({"resource_id": res_id, "parse_status": "REVIEW",
                   "message": "资源已上传，进入内容审核队列，审核通过前不可见"}, "待审核")

    db.execute_rowcount("UPDATE resource SET parse_status='PARSED' WHERE id=?", (res_id,))
    audit(user, "RESOURCE_UPLOAD", "RESOURCE", res_id, request.client.host, title)
    return ok({
        "resource_id": res_id,
        "parse_status": "PARSED",
        "page_count": doc.page_count,
        "version": version,
        "note": "解析完成，请重建知识库索引后答疑才能检索到该资源",
    })


@router.post("/api/kb/{courseId}/rebuild")
def rebuild_index(courseId: int, request: Request, user: Principal = Depends(current_user)):
    """重建知识库索引（表 6-2）。权限：课程管理员。"""
    if user.role not in (Role.COURSE_ADMIN, Role.ADMIN):
        raise forbidden("仅课程管理员可重建索引")
    course_of(user, courseId)
    try:
        result = knowledge.build_index(courseId)
    except knowledge.IndexError_ as e:
        raise bad(str(e))
    audit(user, "KB_REBUILD", "COURSE", courseId, request.client.host,
          json.dumps(result, ensure_ascii=False))
    return ok(result, "索引重建完成")


@router.get("/api/kb/{courseId}/status")
def kb_status(courseId: int, user: Principal = Depends(current_user)):
    """查询索引状态（表 6-2）。权限：教师。"""
    course_of(user, courseId)
    status = knowledge.index_status(courseId)
    status["course_id"] = courseId
    status["parsed_resources"] = db.query_one(
        "SELECT COUNT(*) AS c FROM resource r JOIN chapter c ON c.id=r.chapter_id"
        " WHERE c.course_id=? AND r.parse_status='PARSED'", (courseId,))["c"]
    return ok(status)


@router.get("/api/kb/{courseId}/search")
def kb_search(courseId: int, q: str, top_n: int = 8, chapter_id: int | None = None,
              user: Principal = Depends(current_user)):
    """检索预览：便于验收 AC-02「返回片段均来自本课程，页码可定位」。"""
    course_of(user, courseId)
    chunks = knowledge.search(courseId, q, top_n=top_n, chapter_id=chapter_id)
    return ok({"query": q, "threshold": config.SIM_THRESHOLD,
                "best_score": chunks[0].score if chunks else 0.0,
                "hit": knowledge.relevant(q, chunks)[0],
                "chunks": [c.public() for c in chunks]})
