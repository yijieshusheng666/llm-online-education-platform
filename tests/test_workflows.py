"""覆盖多班级、草稿、成绩发布和答疑审核的接口回归用例。"""
import io
import json
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from app import config, db
from app.main import app
from app.roles import Role
from app.security import issue_token
from app.services import analytics, grading, knowledge, moderation, qa
from app.services.llm.base import ChatMessage, LLMChunk, LLMRequest
from app.services.llm.http_provider import OpenAICompatProvider
from app.util import now_iso


@pytest.fixture()
def school(seed_user, seed_course):
    s = SimpleNamespace(client=TestClient(app), course=seed_course)
    for name, role, cls in [
        ("student", Role.STUDENT, 1), ("teacher", Role.TEACHER, 1),
        ("assistant", Role.ASSISTANT, 1), ("other", Role.STUDENT, 2),
        ("admin", Role.ADMIN, None), ("moderator", Role.MODERATOR, None),
    ]:
        uid = seed_user(name, 1 << list(Role).index(role))
        setattr(s, name, {"Authorization": "Bearer " + issue_token(uid, role, 1)})
        setattr(s, name + "_id", uid)
        if cls:
            db.execute("INSERT OR IGNORE INTO class_group(id,org_id,name) VALUES (?,1,?)", (cls, str(cls)))
            db.execute("INSERT INTO class_member(class_id,user_id,role_in_class,joined_at)"
                       " VALUES (?,?,?,?)", (cls, uid, role.name, now_iso()))
    db.execute("UPDATE app_user SET guardian_confirmed=1")
    db.execute("UPDATE class_group SET teacher_id=? WHERE id=1", (s.teacher_id,))
    for cls in (1, 2):
        db.execute("INSERT INTO class_course VALUES(NULL,?,?,?)", (cls, s.course, now_iso()))
    s.assignment = db.execute(
        "INSERT INTO assignment(course_id,class_id,title,rubric_json,created_at,total_score)"
        " VALUES (?,1,'作业',?,?,10)",
        (s.course, json.dumps([dict(dimension="表述", score=10, points="要点")]), now_iso()))
    s.submit = f"/api/assignments/{s.assignment}/submissions"
    return s


def test_assistant_courses_and_role_change(school):
    s = school
    me = s.client.get("/api/auth/me", headers=s.assistant).json()["data"]
    assert me["course_ids"] == [s.course]
    db.execute("UPDATE app_user SET role_mask=1 WHERE id=?", (s.assistant_id,))
    assert s.client.get("/api/auth/me", headers=s.assistant).status_code == 401


def test_answer_feedback_and_sampling(school):
    s = school
    cid = qa.ensure_conversation(s.student_id, s.course, None, "课程问题")
    mid = qa._store_message(cid, "assistant", "答疑内容")
    url = f"/api/chat/{mid}/feedback"
    payload = {"rating": "UP", "reason": "有帮助"}
    assert s.client.post(url, headers=s.other, json=payload).status_code == 403
    assert s.client.post(url, headers=s.student, json=payload).status_code == 200
    assert len(db.query("SELECT id FROM feedback WHERE message_id=?", (mid,))) == 1
    record = db.query_one(
        "SELECT * FROM moderation_record WHERE target_type='FEEDBACK' AND target_id=?", (mid,))
    assert record["status"] == "SAMPLED" and record["result"] == "UP"
    assert record["content_excerpt"] == "答疑内容" and record["reason"] == "有帮助"


def test_feedback_rolls_back_if_sampling_fails(school):
    s = school
    cid = qa.ensure_conversation(s.student_id, s.course, None, "课程问题")
    mid = qa._store_message(cid, "assistant", "答疑内容")
    db.execute("CREATE TRIGGER fail_sampling BEFORE INSERT ON moderation_record "
               "WHEN NEW.target_type='FEEDBACK' BEGIN SELECT RAISE(ABORT, 'sampling failed'); END")
    client = TestClient(app, raise_server_exceptions=False)
    r = client.post(f"/api/chat/{mid}/feedback", headers=s.student, json={"rating": "DOWN"})
    assert r.status_code == 500
    assert len(db.query("SELECT id FROM feedback WHERE message_id=?", (mid,))) == 0


def test_teacher_scope(school):
    s = school
    snap = analytics.snapshot("PERSONAL", s.other_id)
    assert s.client.get(f"/api/analytics/report?snapshot_id={snap['snapshot_id']}",
                        headers=s.teacher).status_code == 403
    assert s.client.get(f"/api/analytics/report/history?scope_id={s.other_id}",
                        headers=s.teacher).status_code == 403
    assert s.client.get("/api/analytics/report/history", headers=s.moderator).status_code == 403
    assert s.client.post("/api/classes/2/bind-course", data={"course_id": s.course},
                         headers=s.teacher).status_code == 403
    hid = qa.create_handoff(s.other_id, s.course, None, None, "其他班级")
    assert s.client.get("/api/handoffs", headers=s.teacher).json()["data"] == []
    assert s.client.post(f"/api/handoffs/{hid}/resolve", json={"answer": "回复"},
                         headers=s.teacher).status_code == 403
    own = qa.create_handoff(s.student_id, s.course, None, None, "本班问题")
    url = f"/api/handoffs/{own}/resolve"
    assert s.client.post(url, json={"answer": "回复"}, headers=s.assistant).status_code == 200
    assert s.client.post(url, json={"answer": "重复"}, headers=s.teacher).status_code == 409


def test_params_api(school):
    s = school
    url = "/api/config/mastery-params"
    r = s.client.put(url, json={"half_life_days": 30}, headers=s.admin)
    assert r.status_code == 200 and r.json()["data"]["calc_version"] == "v2"
    for invalid in ({"window_attempts": 0}, {"scale_k": "NaN"}, {"difficulty_weights": {"1": "x"}}, []):
        assert s.client.put(url, json=invalid, headers=s.admin).status_code == 400
    assert analytics.current_params()[1] == "v2"


def test_draft_roundtrip_and_publish(school):
    s = school
    detail = s.client.get(f"/api/assignments/{s.assignment}", headers=s.student)
    assert detail.json()["data"]["id"] == s.assignment
    response = s.client.post(s.submit, data={"content": "未完成", "is_draft": "true"}, headers=s.student)
    data = response.json()["data"]
    assert data["status"] == "DRAFT"
    path = f"/api/submissions/{data['submission_id']}"
    draft = s.client.get(path, headers=s.student).json()["data"]
    assert draft["content"] == "未完成" and draft["submitted_at"] is None
    assert s.client.get(s.submit, headers=s.teacher).json()["data"]["total"] == 0
    assert s.client.get(path, headers=s.teacher).status_code == 403
    assert s.client.post(path + "/precheck", headers=s.teacher).status_code == 409
    assert s.client.post(s.submit, data={"content": " ", "is_draft": "false"},
                         headers=s.student).status_code == 400
    assert s.client.post(s.submit, data={"content": "要点"}, headers=s.student).json()["data"]["status"] == "SUBMITTED"
    assert s.client.post(s.submit, data={"content": "草稿", "is_draft": "true"},
                         headers=s.student).status_code == 409
    gid = s.client.post(path + "/precheck", headers=s.teacher).json()["data"]["grading_id"]
    grading_url = f"/api/grading/{gid}"
    assert s.client.put(grading_url + "/review", json={"items": []}, headers=s.teacher).status_code == 400
    assert s.client.put(grading_url + "/review", json={"total_score": "NaN"}, headers=s.teacher).status_code == 400
    assert s.client.put(grading_url + "/review", json={}, headers=s.teacher).status_code == 200
    assert s.client.post(s.submit, data={"content": "重交"}, headers=s.student).status_code == 200
    assert s.client.post(grading_url + "/publish", headers=s.teacher).status_code != 200
    assert s.client.get(path, headers=s.student).json()["data"]["grading"] is None


def test_manual_grading_after_invalid_model_response(school, monkeypatch):
    s = school
    monkeypatch.setattr(grading.gateway(), "complete", lambda *a, **kw: SimpleNamespace(
        text="[]", model="test", error_code=None))
    sid = s.client.post(s.submit, data={"content": "作答"}, headers=s.student).json()["data"]["submission_id"]
    path = f"/api/submissions/{sid}"
    pre = s.client.post(path + "/precheck", headers=s.teacher).json()["data"]
    assert pre["precheck_status"] == "FALLBACK"
    g = s.client.get(path, headers=s.teacher).json()["data"]["grading"]
    assert g["items"][0]["max_score"] == 10 and g["items"][0]["score"] is None
    url = f"/api/grading/{g['id']}/review"
    assert s.client.put(url, json={}, headers=s.teacher).status_code == 400
    result = s.client.put(url, json={"items": [{"score": 6}]}, headers=s.teacher)
    assert result.json()["data"]["total_score"] == 6


def test_exam_not_practice_and_no_partial_batch(school, seed_question):
    s = school
    regular = seed_question()
    qid = seed_question()
    db.execute("UPDATE assignment SET type='EXAM' WHERE id=?", (s.assignment,))
    db.execute("UPDATE question SET assignment_id=? WHERE id=?", (s.assignment, qid))
    chat = s.client.post("/api/chat/stream", headers=s.student, data={
        "course_id": s.course, "assignment_id": s.assignment, "question": "题目"})
    assert chat.status_code == 403
    questions = s.client.get(f"/api/practice/questions?course_id={s.course}", headers=s.student)
    assert [q["id"] for q in questions.json()["data"]] == [regular]
    batch = [{"question_id": q, "answer": "B"} for q in (regular, qid)]
    resp = s.client.post("/api/practice/submit", json={"answers": batch}, headers=s.student)
    assert resp.status_code == 403
    assert db.query("SELECT * FROM attempt") == []
    s.client.post(s.submit, data={"content": json.dumps({"objective": {str(qid): "B"}})}, headers=s.student)
    assert s.client.get("/api/analytics/mistakes", headers=s.student).json()["data"] == []
    assert s.client.get("/api/analytics/mastery", headers=s.student).json()["data"]["drilldown_attempts"] == []


def test_chat_checks_before_display_and_history(school, monkeypatch):
    s = school
    db.execute("INSERT INTO kb_index(course_id,built_at,status) VALUES (?,?,'READY')", (s.course, now_iso()))
    monkeypatch.setattr(qa, "plan", lambda *a: qa.AnswerPlan("answer", "concept"))
    def ask(*parts, conv=None):
        monkeypatch.setattr(qa.gateway(), "stream", lambda *a, **kw: iter(
            [LLMChunk(delta=p) for p in parts] + [LLMChunk(done=True)]))
        data = {"question": "请解释", "course_id": s.course}
        if conv:
            data["conversation_id"] = conv
        return s.client.post("/api/chat/stream", data=data, headers=s.student)

    answer = ask("电话 138123", "45678 [8]")
    assert "138123" not in answer.text and "已脱敏" in answer.text and "引用无效" in answer.text
    cid = db.query_one("SELECT id FROM conversation")["id"]
    monkeypatch.setattr(moderation, "UNSAFE_TERMS", ["需审核的示例"])
    blocked = ask("需审核", "的示例", conv=cid)
    assert "pending_review" in blocked.text and "需审核" not in blocked.text
    history = f"/api/conversations/{cid}"
    assert "需审核" not in s.client.get(history, headers=s.student).text
    assert "需审核" not in qa._history_text(cid, 6)[0]
    review = db.query_one("SELECT id FROM moderation_record WHERE target_type='MESSAGE'")
    assert s.client.post(f"/api/moderation/{review['id']}/review", json={"decision": "APPROVE"},
                         headers=s.moderator).status_code == 200
    approved = s.client.get(history, headers=s.student).json()["data"]["messages"]
    assert approved[-1]["content"] == "需审核的示例" and approved[-1]["answer_mode"] == "reviewed"
    assert not any(m["answer_mode"] == "pending_review" for m in approved)
    assert ask("无效", conv=999).status_code in (403, 404)
    s.client.delete(history, headers=s.student)
    assert ask("无效", conv=cid).status_code in (403, 404)


def test_course_reports_and_progress(school, seed_question):
    s = school
    extra = db.execute("INSERT INTO course(org_id,name,created_at) VALUES(1,'二',?)", (now_iso(),))
    db.execute("INSERT INTO class_course VALUES(NULL,1,?,?)", (extra, now_iso()))
    for cid in [s.course, extra]:
        kp = db.execute("INSERT INTO knowledge_point(course_id,name) VALUES(?,?)", (cid, str(cid)))
        qid = seed_question(knowledge_point_id=kp, course_id=cid)
        r = s.client.post("/api/practice/submit", json={"question_id": qid, "answer": "B"}, headers=s.student)
        assert r.status_code == 200
    mastery = s.client.get(f"/api/analytics/mastery?course_id={s.course}", headers=s.student).json()["data"]
    assert len(mastery["items"]) == len(mastery["drilldown_attempts"]) == 1
    first, second = [s.client.get(f"/api/analytics/report?course_id={cid}", headers=s.student).json()["data"]
                     for cid in [s.course, extra]]
    assert first["snapshot_id"] != second["snapshot_id"]
    assert first["content"]["assignment"]["total"] == 1
    assert first["content"]["assignment"]["completed"] == 0
    assert second["content"]["assignment"]["total"] == 0
    assert first["content"]["practice"]["attempts"] == 1
    mistakes = s.client.get(f"/api/analytics/mistakes?course_id={extra}", headers=s.student)
    assert [m["question_id"] for m in mistakes.json()["data"]] == [qid]


def test_class_selector_and_report_scope(school, seed_user):
    s = school
    url = f"/api/analytics/classes?course_id={s.course}"
    assert s.client.get(url, headers=s.student).status_code == 403
    assert s.client.get(url, headers=s.moderator).status_code == 403
    for staff in (s.teacher, s.assistant):
        assert s.client.get(url, headers=staff).json()["data"] == [{"id": 1, "name": "1"}]
    uid = seed_user("courseadmin", 1 << list(Role).index(Role.COURSE_ADMIN))
    headers = {"Authorization": "Bearer " + issue_token(uid, Role.COURSE_ADMIN, 1)}
    assert [c["id"] for c in s.client.get(url, headers=headers).json()["data"]] == [1, 2]
    report = f"/api/analytics/report?course_id={s.course}&scope_type=CLASS&scope_id="
    assert s.client.get(report + "2", headers=s.teacher).status_code == 403
    content = s.client.get(report + "1", headers=s.assistant).json()["data"]["content"]
    assert content["student_count"] == 1
    assert content["assignment"] == {"total": 1, "submitted": 0}
    assert content["progress_gap"][0]["gap"] == 1


def test_view_recalculates_after_parameter_change(school, seed_question):
    s = school
    kid = db.execute("INSERT INTO knowledge_point(course_id,name) VALUES(?,'知识点')", (s.course,))
    qid = seed_question(knowledge_point_id=kid)
    analytics.record_attempt(s.student_id, qid, "A", True)
    before = analytics.mastery_view(s.student_id, s.course)
    analytics.update_params({"scale_k": 1})
    after = analytics.mastery_view(s.student_id, s.course)
    assert before["overall"] > after["overall"] > 50
    assert after["calc_version"] == "v2"


def test_mixed_assignment_publishes_once_and_uses_teacher_marks(school, seed_question):
    s = school
    qid = seed_question(score=4)
    db.execute("UPDATE question SET assignment_id=? WHERE id=?", (s.assignment, qid))
    detail = s.client.get(f"/api/assignments/{s.assignment}", headers=s.student).json()["data"]
    assert sum(r["score"] for r in detail["subjective_rubric"]) == 6
    answers = json.dumps({"objective": {str(qid): "B"}, "text": "要点"})
    sub = grading.submit(s.assignment, s.student_id, answers, None, "mixed")
    pre = grading.precheck(sub["submission_id"])
    assert pre.ok and sum(r["max_score"] for r in pre.items) == 10
    gid = grading.save_precheck_result(sub["submission_id"], pre)["grading_id"]
    grading.review(gid, s.teacher_id, [{"score": 4}, {"score": 5}], None, 9)
    grading.publish(gid, s.teacher_id)
    assert grading.publish(gid, s.teacher_id)["already"]
    attempts = db.query("SELECT * FROM attempt WHERE submission_id=?", (sub["submission_id"],))
    assert len(attempts) == 1 and attempts[0]["score"] == 4 and attempts[0]["is_correct"]


def test_report_migration_preserves_snapshot(clean_db):
    # 用旧表的唯一约束模拟已有库，连续启动两次仍应保留历史 ID 和正文。
    with db.db() as conn:
        conn.execute("DROP TABLE report_snapshot")
        conn.execute("CREATE TABLE report_snapshot (id INTEGER PRIMARY KEY, scope_type TEXT,"
                     "scope_id INTEGER, stat_date TEXT, content_json TEXT, generated_at TEXT,"
                     "calc_version TEXT, UNIQUE(scope_type,scope_id,stat_date))")
        conn.execute("INSERT INTO report_snapshot VALUES (12,'PERSONAL',7,'2026-01-01',?,'t','v2')",
                     ('{"value":10}',))
    db.init_db()
    db.init_db()
    row = db.query_one("SELECT * FROM report_snapshot WHERE id=12")
    assert row["course_id"] == 0 and row["content_json"] == '{"value":10}'
    assert row["calc_version"] == "v2"
    assert db.query_one("PRAGMA integrity_check")[0] == "ok"


def test_failed_index_rebuild_keeps_previous_chunks(school, tmp_path, monkeypatch):
    cid = school.course
    chapter = db.execute("INSERT INTO chapter(course_id,title) VALUES(?,'课程')", (cid,))
    path = tmp_path / "course.txt"
    path.write_text("课程检索与文档切分，结合向量检索与关键词检索。" * 18, encoding="utf-8")
    db.execute("INSERT INTO resource(chapter_id,type,title,file_path,parse_status,created_at)"
               " VALUES(?,'LECTURE','讲义',?,'PARSED',?)", (chapter, str(path), now_iso()))
    assert knowledge.build_index(cid)["status"] == "READY"
    hits = knowledge.search(cid, "文档切分")
    assert hits
    path.write_text("这是一份完全不同的课程文本。" * 22, encoding="utf-8")
    monkeypatch.setattr(knowledge, "_selfcheck", lambda *args: {"passed": False})
    with pytest.raises(knowledge.IndexError_):
        knowledge.build_index(cid)
    knowledge.clear_cache()
    assert knowledge.index_status(cid)["index_version"] == 1
    assert knowledge.search(cid, "文档切分") == hits
    knowledge.clear_cache()


def test_attachment_permission_and_idempotency(school):
    s = school
    db.execute("UPDATE assignment SET submit_mode='FILE' WHERE id=?", (s.assignment,))
    files = {"file": ("作业.txt", b"test")}
    draft = s.client.post(s.submit, data={"is_draft": True}, files=files, headers=s.student).json()["data"]
    path = f"/api/submissions/{draft['submission_id']}"
    url = s.client.get(path, headers=s.student).json()["data"]["file_path"]
    assert s.client.get(url, headers=s.teacher).status_code == 403
    assert s.client.get(url, headers=s.student).content == b"test"
    headers = {**s.student, "Idempotency-Key": "file-submit"}
    assert s.client.post(s.submit, data={"is_draft": False}, headers=headers).status_code == 200
    assert s.client.post(s.submit, files=files, headers=headers).json()["data"]["idempotent"]
    assert s.client.get(url, headers=s.teacher).content == b"test"
    assert s.client.get(url, headers=s.other).status_code == 403
    assert s.client.post(path + "/precheck", headers=s.teacher).json()["data"]["precheck_status"] == "FALLBACK"


def test_assignment_rolls_back_and_rejects_bad_json(school):
    s = school
    url = "/api/assignments"
    body = {"title": "新作业", "class_id": 1, "course_id": s.course,
            "rubric": [{"dimension": "测试", "points": "测试", "score": 10}],
            "questions": [{"stem": "题一", "score": 5}, {"stem": "题二", "score": "错"}]}
    assert s.client.post(url, json=body, headers=s.teacher).status_code == 400
    assert db.query_one("SELECT COUNT(*) FROM assignment")[0] == 1
    assert db.query("SELECT * FROM question") == []
    assert s.client.post(url, content="{", headers=s.teacher).status_code == 400
    assert s.client.get(url, headers=s.moderator).status_code == 403


def test_concurrent_retry_and_precheck_on_old_content(school):
    s = school
    def submit(_):
        return grading.submit(s.assignment, s.student_id, "原作答", None, "retry")

    with ThreadPoolExecutor(max_workers=3) as pool:
        results = list(pool.map(submit, range(3)))
    assert sum(r["idempotent"] for r in results) == 2
    original = db.query_one("SELECT * FROM submission")
    outcome = grading.precheck(original["id"])
    grading.submit(s.assignment, s.student_id, "新作答", None, "new")
    with pytest.raises(ValueError, match="重新提交"):
        grading.save_precheck_result(original["id"], outcome, original=original)
    assert not db.query("SELECT * FROM grading_result")


@pytest.mark.parametrize("number", ["NaN", "inf", "-inf", True])
def test_invalid_scores(number):
    rubric = [{"dimension": "维度", "score": 10, "points": "要点"}]
    with pytest.raises(grading.RubricError):
        grading.normalize_rubric([{**rubric[0], "score": number}])
    assert not grading._validate_grade({"items": [{"score": number}], "total_score": 1}, rubric, 10)[0]
    assert not grading._validate_grade({"items": [{"score": 1}], "total_score": number}, rubric, 10)[0]


@pytest.mark.parametrize("usage", [None, {"prompt_tokens": 17, "completion_tokens": 4}])
def test_http_model_response(monkeypatch, usage):
    data = {"choices": [{"message": {"content": "正常返回"}}], "usage": usage}
    def respond(request, timeout):
        assert timeout == config.LLM_TIMEOUT_SEC
        assert json.loads(request.data)["model"] == "test-model"
        return io.BytesIO(json.dumps(data).encode())

    monkeypatch.setattr("urllib.request.urlopen", respond)
    provider = OpenAICompatProvider("openai", "test-model")
    result = provider.complete(LLMRequest([ChatMessage("user", "测试")]))
    assert result.text == "正常返回"
    assert result.prompt_tokens == (17 if usage else 2)
