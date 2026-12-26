"""作业与 AI 辅助批改（FR-06-01~04）。

需求 3.2.3：
- 评分标准以条目形式描述，每条含维度、分值、得分要点与常见扣分情形；
- 客观题由规则直接判分，主观题进入 AI 预批改队列；
- 预批改输出结构化，分项得分之和等于总分；超出分值范围或格式不合法直接
  丢弃转人工，不做容错修补；
- 教师复核是成绩生效的必经环节，修改前后差异留痕；未经教师确认对学员不可见。
"""
from __future__ import annotations

import json
import math
import re
from dataclasses import dataclass
from typing import Any

from .. import db
from ..util import jdumps, jloads, now_iso, parse_iso
from . import analytics, prompts
from .llm import gateway
from .llm.base import ChatMessage, LLMRequest

TYPE_PRACTICE = "PRACTICE"     # 练习类：允许完整思路
TYPE_HOMEWORK = "HOMEWORK"     # 作业类：思路提示但限制直接答案
TYPE_EXAM = "EXAM"             # 考试类：关闭 AI 作答入口

TYPE_LABELS = {
    TYPE_PRACTICE: "练习类",
    TYPE_HOMEWORK: "作业类",
    TYPE_EXAM: "考试类",
}


class RubricError(Exception):
    pass


def _finite(value) -> float:
    try:
        number = float(value)
    except (TypeError, ValueError, OverflowError):
        raise ValueError("分值不是数字")
    if isinstance(value, bool) or not math.isfinite(number):
        raise ValueError("分值必须是有限数字")
    return number


def normalize_rubric(raw: Any) -> list[dict]:
    """校验评分标准：条目形式，每条含维度、分值、得分要点、常见扣分情形。"""
    if not isinstance(raw, list) or not raw:
        raise RubricError("评分标准必须是非空数组")
    out = []
    for i, item in enumerate(raw):
        if not isinstance(item, dict):
            raise RubricError(f"第 {i + 1} 条评分标准格式不正确")
        dim = str(item.get("dimension") or "").strip()
        if not dim:
            raise RubricError(f"第 {i + 1} 条缺少维度")
        try:
            score = _finite(item.get("score"))
        except (TypeError, ValueError):
            raise RubricError(f"第 {i + 1} 条分值不是数字")
        if score <= 0:
            raise RubricError(f"第 {i + 1} 条分值必须大于零")
        points = str(item.get("points") or "").strip()
        if not points:
            raise RubricError(f"第 {i + 1} 条缺少得分要点")
        out.append({
            "dimension": dim,
            "score": score,
            "points": points,
            "deduction": str(item.get("deduction", "")).strip(),
        })
    return out


def subjective_rubric(rubric: list[dict], remaining: float) -> list[dict]:
    """按原维度权重分配主观题分数，最后一项吸收舍入差额。"""
    if remaining <= 0:
        return []
    original = sum(r["score"] for r in rubric)
    if original == remaining:
        return rubric
    result = []
    budget = remaining
    for i, r in enumerate(rubric):
        amount = round(r["score"] / original * remaining, 2)
        score = budget if i == len(rubric) - 1 else min(budget, amount)
        result.append({**r, "score": score})
        budget = round(budget - score, 2)
    return result


# ---------------- 客观题判分 ----------------

def judge_objective(qtype: str, answer: str | None, correct: str | None) -> bool:
    """客观题规则判分。"""
    if answer is None or correct is None:
        return False
    a = re.sub(r"\s+", "", str(answer)).upper()
    c = re.sub(r"\s+", "", str(correct)).upper()
    if qtype in ("SINGLE", "JUDGE"):
        return a == c
    if qtype == "MULTI":
        return "".join(sorted(a)) == "".join(sorted(c))
    if qtype == "FILL":
        # 填空：忽略大小写与空白，允许按分号分段的等价写法
        parts_a = [p for p in re.split(r"[;；,，]", a) if p]
        parts_c = [p for p in re.split(r"[;；,，]", c) if p]
        if len(parts_a) != len(parts_c):
            return False
        return all(x == y for x, y in zip(parts_a, parts_c))
    return a == c


# ---------------- 预批改 ----------------

@dataclass
class GradeOutcome:
    ok: bool
    total_score: float = 0.0
    items: list[dict] | None = None
    comment: str = ""
    suggestions: str = ""
    reason: str = ""
    raw: str = ""
    model: str = ""


def _validate_grade(payload: dict, rubric: list[dict], total_score: float) -> tuple[bool, str]:
    """结构校验：分项和为总分、不越界、不缺项。任一不满足即整体丢弃。"""
    if not isinstance(payload, dict):
        return False, "输出必须是 JSON 对象"
    items = payload.get("items")
    if not isinstance(items, list) or len(items) != len(rubric):
        return False, "分项数量与评分标准不一致"
    acc = 0.0
    for idx, item in enumerate(items):
        if not isinstance(item, dict):
            return False, f"第 {idx + 1} 项不是对象"
        try:
            score = _finite(item.get("score"))
        except (TypeError, ValueError):
            return False, f"第 {idx + 1} 项得分不是数字"
        max_score = float(rubric[idx].get("score", 0))
        if score < 0:
            return False, f"第 {idx + 1} 项得分为负"
        if score > max_score + 1e-9:
            return False, f"第 {idx + 1} 项得分超出分值上限"
        item["score"] = score
        item["max_score"] = max_score
        item["dimension"] = rubric[idx]["dimension"]
        item["index"] = idx
        acc += score
    acc = round(acc, 2)
    try:
        stated = _finite(payload.get("total_score"))
    except (TypeError, ValueError):
        return False, "总分不是数字"
    if abs(acc - stated) > 0.051:
        return False, f"分项之和 {acc} 与总分 {stated} 不一致"
    if stated < 0 or max(stated, acc) > float(total_score) + 1e-9:
        return False, "总分超出作业满分"
    return True, ""


def precheck(submission_id: int, operator_id: int | None = None) -> GradeOutcome:
    sub = db.query_one(
        "SELECT s.*, a.rubric_json, a.title, a.type, a.total_score AS asg_total,"
        " a.course_id, a.class_id FROM submission s JOIN assignment a ON a.id=s.assignment_id"
        " WHERE s.id=?",
        (submission_id,),
    )
    if not sub:
        raise ValueError("提交记录不存在")
    if sub["status"] not in ("SUBMITTED", "LATE"):
        raise ValueError("仅已提交的作业可预批改")

    existing = db.query_one("SELECT * FROM grading_result WHERE submission_id=?", (submission_id,))
    if existing and (existing["published"] or existing["reviewed_at"]):
        raise ValueError("成绩已复核，不能再预批改")

    rubric = normalize_rubric(jloads(sub["rubric_json"], []))

    # 客观题先由规则判分
    questions = db.query("SELECT * FROM question WHERE assignment_id=? ORDER BY seq",
                         (sub["assignment_id"],))
    obj_total = 0.0
    obj_max = 0.0
    obj_items: list[dict] = []
    subjective_max = float(sub["asg_total"])

    if questions:
        answers = jloads(sub["content"], {}) or {}
        answers_map = answers.get("objective", answers) if isinstance(answers, dict) else {}
        for q in questions:
            if q["qtype"] in ("SINGLE", "MULTI", "JUDGE", "FILL"):
                raw_ans = answers_map.get(str(q["id"])) if isinstance(answers_map, dict) else None
                correct = judge_objective(q["qtype"], raw_ans, q["answer"])
                obj_max += float(q["score"])
                got = float(q["score"]) if correct else 0.0
                obj_total += got
                obj_items.append({
                    "index": len(obj_items),
                    "dimension": f"客观题 {q['seq']}",
                    "score": got,
                    "max_score": float(q["score"]),
                    "reason": "规则判分：" + ("正确" if correct else "错误"),
                    "qtype": "OBJECTIVE",
                    "question_id": q["id"],
                    "correct": correct,
                })
        subjective_max = max(0.0, float(sub["asg_total"]) - obj_max)

    answer_text = _submission_text(sub)

    # 无主观部分（纯客观题）：直接合成结果
    if obj_max > float(sub["asg_total"]) + 1e-9:
        raise ValueError("客观题满分之和超过作业满分，请核对题目配置")
    if subjective_max <= 0 and not sub["file_path"]:
        total = round(obj_total, 2)
        return GradeOutcome(
            ok=True, total_score=total, items=obj_items,
            comment="客观题已由规则自动判分，请教师复核。",
            suggestions="",
            raw=jdumps({"source": "rule", "items": obj_items}),
            model="rule-objective",
        )

    # 混合题型只向模型分配主观部分，保持评分维度原有权重。
    rubric = subjective_rubric(rubric, subjective_max)

    def manual(reason, raw="", model=""):
        items = obj_items + [
            {"index": len(obj_items) + i, "dimension": r["dimension"],
             "score": None, "max_score": r["score"], "reason": "待人工评分"}
            for i, r in enumerate(rubric)
        ]
        return GradeOutcome(ok=False, items=items, reason=reason, raw=raw, model=model)

    if sub["file_path"]:
        for item in obj_items:
            item.update(score=None, correct=None, reason="请核对附件")
        return manual("作答包含附件，请下载文件后人工评分")

    built = prompts.build_grade_prompt(
        stem=sub["title"],
        answer=answer_text,
        rubric=rubric,
        total_score=subjective_max,
    )
    req = LLMRequest(
        messages=[ChatMessage("system", built.system), ChatMessage("user", built.user)],
        scene="grade",
        json_mode=True,
        temperature=0.0,
        max_tokens=700,
    )
    res = gateway().complete(req, user_id=operator_id, course_id=sub["course_id"],
                             prompt_version=built.version)
    if res.error_code or not res.text:
        return manual(f"模型调用失败：{res.error_code}", res.text or "", res.model)

    text = res.text.strip()
    text = re.sub(r"^```(?:json)?|```$", "", text, flags=re.M).strip()
    try:
        payload = json.loads(text)
    except json.JSONDecodeError:
        return manual("输出无法解析为结构化 JSON", res.text, res.model)

    ok, why = _validate_grade(payload, rubric, subjective_max)
    if not ok:
        return manual(why, res.text, res.model)

    items = obj_items + [
        {"index": len(obj_items) + i, "dimension": item["dimension"], "score": item["score"],
         "max_score": item["max_score"], "reason": str(item.get("reason", ""))}
        for i, item in enumerate(payload["items"])
    ]
    total = round(sum(item["score"] for item in items), 2)
    return GradeOutcome(
        ok=True,
        total_score=total,
        items=items,
        comment=str(payload.get("comment", ""))[:500],
        suggestions=str(payload.get("suggestions", ""))[:500],
        raw=res.text,
        model=res.model,
    )


def _submission_text(sub) -> str:
    content = sub["content"] or ""
    if content.startswith("{"):
        obj = jloads(content, {})
        if isinstance(obj, dict):
            parts = []
            if obj.get("text"):
                parts.append(str(obj["text"]))
            return "\n".join(parts) if "objective" in obj or "text" in obj else content
    return content


@db.transaction()
def save_precheck_result(submission_id: int, outcome: GradeOutcome,
                         operator_id: int | None = None, *, original=None) -> dict:
    current = db.query_one("SELECT * FROM submission WHERE id=?", (submission_id,))
    if not current or current["status"] not in ("SUBMITTED", "LATE"):
        raise ValueError("提交状态已改变，请刷新后重试")
    if original is not None and dict(current) != dict(original):
        raise ValueError("学生已重新提交，请重新预批改")
    existing = db.query_one("SELECT * FROM grading_result WHERE submission_id=?", (submission_id,))
    if existing and (existing["published"] or existing["reviewed_at"]):
        raise ValueError("成绩已复核，不能再修改预批改结果")

    status = "READY" if outcome.ok else "FALLBACK"
    values = (
        jdumps(outcome.items or []),
        outcome.total_score if outcome.ok else None,
        outcome.comment,
        outcome.raw[:4000],
        status,
        now_iso(),
        outcome.model,
        outcome.comment,
        outcome.total_score if outcome.ok else None,
        outcome.reason,
    )
    if existing:
        db.execute_rowcount(
            "UPDATE grading_result SET item_scores_json=?, ai_total_score=?, ai_comment=?,"
            " ai_raw_json=?, precheck_status=?, precheck_at=?, precheck_model=?, comment=?,"
            " total_score=?, review_source=? WHERE id=?",
            (*values, existing["id"]),
        )
        gid = existing["id"]
    else:
        gid = db.execute(
            "INSERT INTO grading_result (item_scores_json, ai_total_score, ai_comment,"
            " ai_raw_json, precheck_status, precheck_at, precheck_model, comment, total_score,"
            " review_source, submission_id) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
            (*values, submission_id),
        )
    if outcome.ok:
        db.execute_rowcount("UPDATE submission SET status='PRECHECKED' WHERE id=?",
                            (submission_id,))
    return {"grading_id": gid, "status": status,
            "total_score": outcome.total_score if outcome.ok else None,
            "reason": outcome.reason}


@db.transaction()
def review(grading_id: int, reviewer_id: int, items: list[dict] | None,
           comment: str | None, total_score: float | None) -> dict:
    """教师复核：逐条接受/修改，记录修改前后差异。"""
    g = db.query_one(
        "SELECT g.*, s.assignment_id, a.total_score AS asg_total, a.class_id, a.course_id"
        " FROM grading_result g JOIN submission s ON s.id=g.submission_id"
        " JOIN assignment a ON a.id=s.assignment_id WHERE g.id=?",
        (grading_id,),
    )
    if not g:
        raise ValueError("批改记录不存在")
    if g["published"]:
        raise ValueError("成绩已发布，如需改动请走成绩申诉流程")

    before = jloads(g["item_scores_json"], []) or []
    requested = before if items is None else items
    if not before or not isinstance(requested, list) or len(requested) != len(before):
        raise ValueError("复核分项数量与评分标准不一致")
    if comment is not None and not isinstance(comment, str):
        raise ValueError("评语必须是文本")
    after = []
    for i, (src, item) in enumerate(zip(before, requested)):
        if not isinstance(item, dict) or item.get("score") is None:
            raise ValueError(f"请填写第 {i + 1} 项得分")
        max_score = _finite(src["max_score"])
        sc = _finite(item["score"])
        if sc < 0 or sc > max_score + 1e-9:
            raise ValueError(f"第 {i + 1} 条得分超出 0~{max_score} 范围")
        after.append({**src, "index": i, "score": sc, "reason": str(item.get("reason", src.get("reason", "")))})

    computed = round(sum(i["score"] for i in after), 2)
    if total_score is not None and abs(_finite(total_score) - computed) > 0.051:
        raise ValueError("总分与分项之和不一致")
    if computed > float(g["asg_total"]) + 1e-9:
        raise ValueError("总分超出作业满分")

    diff = _diff_items(before, after)
    db.execute_rowcount(
        "UPDATE grading_result SET item_scores_json=?, total_score=?, comment=?,"
        " reviewer_id=?, reviewed_at=?, review_diff_json=?, review_source='TEACHER' WHERE id=?",
        (jdumps(after), computed, comment if comment is not None else g["comment"],
         reviewer_id, now_iso(), jdumps(diff), grading_id),
    )
    return {"grading_id": grading_id, "total_score": computed, "diff": diff}


def _diff_items(before: list[dict], after: list[dict]) -> list[dict]:
    diffs = []
    for i, item in enumerate(after):
        old = before[i] if i < len(before) else {}
        old_score = old.get("score")
        new_score = item.get("score")
        if old_score is None or abs(float(old_score) - float(new_score)) > 1e-9:
            diffs.append({
                "index": i,
                "dimension": item.get("dimension", old.get("dimension", "")),
                "before": old_score,
                "after": new_score,
                "reason": item.get("reason", old.get("reason", "")),
            })
    return diffs


@db.transaction()
def publish(grading_id: int, operator_id: int) -> dict:
    g = db.query_one("SELECT * FROM grading_result WHERE id=?", (grading_id,))
    if not g:
        raise ValueError("批改记录不存在")
    if not g["reviewed_at"]:
        raise ValueError("成绩须经教师复核后才能发布")
    if g["published"]:
        return {"grading_id": grading_id, "published": True, "already": True,
                "total_score": g["total_score"]}
    db.execute_rowcount(
        "UPDATE grading_result SET published=1, published_at=? WHERE id=?",
        (now_iso(), grading_id),
    )
    db.execute_rowcount("UPDATE submission SET status='PUBLISHED' WHERE id=?",
                        (g["submission_id"],))
    # 仅在首次发布时写入学情与错题本，避免重交重复计分和提前透露考试结果。
    sub = db.query_one("SELECT * FROM submission WHERE id=?", (g["submission_id"],))
    answers = jloads(sub["content"], {})
    answers = answers.get("objective", answers) if isinstance(answers, dict) else {}
    marks = {i["question_id"]: i for i in jloads(g["item_scores_json"], []) if "question_id" in i}
    courses = set()
    for q in db.query("SELECT * FROM question WHERE assignment_id=?", (sub["assignment_id"],)):
        if q["qtype"] not in ("SINGLE", "MULTI", "JUDGE", "FILL"):
            continue
        if db.query_one("SELECT 1 FROM attempt WHERE submission_id=? AND question_id=?", (sub["id"], q["id"])):
            continue
        raw = answers.get(str(q["id"])) if isinstance(answers, dict) else None
        raw = str(raw) if raw is not None else None
        mark = marks.get(q["id"])
        if not mark:
            continue
        score = float(mark["score"])
        correct = score >= float(q["score"]) if q["score"] else judge_objective(q["qtype"], raw, q["answer"])
        analytics.record_attempt(sub["user_id"], q["id"], raw, correct, score,
                                 source="ASSIGNMENT", submission_id=sub["id"])
        courses.add(q["course_id"])
    for course_id in courses:
        analytics.refresh_mastery(sub["user_id"], course_id)
    return {"grading_id": grading_id, "published": True, "total_score": g["total_score"]}


# ---------------- 提交 ----------------

@db.transaction()
def submit(assignment_id: int, user_id: int, content: str | None,
           file_path: str | None, idem_key: str | None, is_draft: bool | None = None) -> dict:
    from ..api_util import bad, conflict

    asg = db.query_one("SELECT * FROM assignment WHERE id=?", (assignment_id,))
    if not asg:
        raise bad("作业不存在")
    existing = db.query_one("SELECT * FROM submission WHERE assignment_id=? AND user_id=?",
                            (assignment_id, user_id))
    if existing and idem_key and existing["idempotency_key"] == idem_key:
        return {"submission_id": existing["id"], "idempotent": True, "status": existing["status"]}
    if existing and existing["status"] == "PUBLISHED":
        raise conflict("成绩已发布，不能再修改提交")

    if is_draft is None:
        is_draft = content is None and file_path is None
    if existing and not existing["is_draft"] and is_draft:
        raise conflict("已正式提交的作业不能改回草稿")
    if file_path and asg["submit_mode"] not in ("FILE", "BOTH"):
        raise bad("该作业不支持附件")
    if not file_path and existing:
        file_path = existing["file_path"]
    if not is_draft and not file_path:
        if asg["submit_mode"] == "FILE":
            raise bad("该作业必须上传文件")
        if not content or not content.strip():
            raise bad("作答内容不能为空")

    now = now_iso()
    due = parse_iso(asg["due_at"])
    late = bool(not is_draft and due and parse_iso(now) > due)
    if late and not asg["allow_late"]:
        raise bad("已过截止时间且该作业不允许补交")
    status = "DRAFT" if is_draft else ("LATE" if late else "SUBMITTED")
    values = (content, file_path, None if is_draft else now, status, idem_key, is_draft, late)
    if existing:
        sid = existing["id"]
        # 删除旧版本未发布的结果，旧复核页面不能再操作新作答。
        db.execute_rowcount("DELETE FROM grading_result WHERE submission_id=? AND published=0", (sid,))
        db.execute_rowcount(
            "UPDATE submission SET content=?, file_path=?, submitted_at=?, status=?,"
            " idempotency_key=?, is_draft=?, late=? WHERE id=?", (*values, sid))
    else:
        sid = db.execute(
            "INSERT INTO submission (assignment_id, user_id, content, file_path, submitted_at,"
            " status, idempotency_key, is_draft, late) VALUES (?,?,?,?,?,?,?,?,?)",
            (assignment_id, user_id, *values))
    return {"submission_id": sid, "status": status, "late": late,
            "received_at": now, "idempotent": False,
            "message": "草稿已保存" if is_draft else "提交成功，已进入批改流程"}
