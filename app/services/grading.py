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
import re
from dataclasses import dataclass
from typing import Any

from .. import config, db
from ..util import jdumps, jloads, now_iso, parse_iso
from . import prompts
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


def normalize_rubric(raw: Any) -> list[dict]:
    """校验评分标准：条目形式，每条含维度、分值、得分要点、常见扣分情形。"""
    if not isinstance(raw, list) or not raw:
        raise RubricError("评分标准必须是非空数组")
    out = []
    for i, item in enumerate(raw):
        if not isinstance(item, dict):
            raise RubricError(f"第 {i + 1} 条评分标准格式不正确")
        dim = str(item.get("dimension", "")).strip()
        if not dim:
            raise RubricError(f"第 {i + 1} 条缺少维度")
        try:
            score = float(item.get("score"))
        except (TypeError, ValueError):
            raise RubricError(f"第 {i + 1} 条分值不是数字")
        if score <= 0:
            raise RubricError(f"第 {i + 1} 条分值必须大于零")
        points = str(item.get("points", "")).strip()
        if not points:
            raise RubricError(f"第 {i + 1} 条缺少得分要点")
        out.append({
            "dimension": dim,
            "score": score,
            "points": points,
            "deduction": str(item.get("deduction", "")).strip(),
        })
    return out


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
    items = payload.get("items")
    if not isinstance(items, list) or len(items) != len(rubric):
        return False, "分项数量与评分标准不一致"
    acc = 0.0
    for idx, item in enumerate(items):
        if not isinstance(item, dict):
            return False, f"第 {idx + 1} 项不是对象"
        try:
            score = float(item.get("score"))
        except (TypeError, ValueError):
            return False, f"第 {idx + 1} 项得分不是数字"
        max_score = float(rubric[idx].get("score", 0))
        if score < 0:
            return False, f"第 {idx + 1} 项得分为负"
        if score > max_score + 1e-9:
            return False, f"第 {idx + 1} 项得分超出分值上限"
        item["max_score"] = max_score
        item["dimension"] = rubric[idx]["dimension"]
        item["index"] = idx
        acc += score
    acc = round(acc, 2)
    try:
        stated = float(payload.get("total_score"))
    except (TypeError, ValueError):
        return False, "总分不是数字"
    if abs(acc - stated) > 0.051:
        return False, f"分项之和 {acc} 与总分 {stated} 不一致"
    if stated > float(total_score) + 1e-9:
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
    if existing and existing["published"]:
        raise ValueError("成绩已发布，不能再预批改")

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
    if not rubric or subjective_max <= 0:
        total = round(obj_total, 2)
        return GradeOutcome(
            ok=True, total_score=total, items=obj_items,
            comment="客观题已由规则自动判分，请教师复核。",
            suggestions="",
            raw=jdumps({"source": "rule", "items": obj_items}),
            model="rule-objective",
        )

    built = prompts.build_grade_prompt(
        stem=sub["title"],
        answer=answer_text,
        rubric=rubric,
        total_score=float(sub["asg_total"]),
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
        return GradeOutcome(ok=False, reason=f"模型调用失败：{res.error_code}",
                            raw=res.text, model=res.model)

    text = res.text.strip()
    text = re.sub(r"^```(?:json)?|```$", "", text, flags=re.M).strip()
    try:
        payload = json.loads(text)
    except json.JSONDecodeError:
        return GradeOutcome(ok=False, reason="输出无法解析为结构化 JSON", raw=res.text,
                            model=res.model)

    ok, why = _validate_grade(payload, rubric, subjective_max)
    if not ok:
        return GradeOutcome(ok=False, reason=why, raw=res.text, model=res.model)

    items = obj_items + [dict(i) for i in payload["items"]]
    total = round(obj_total + float(payload["total_score"]), 2)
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
            if obj.get("objective"):
                parts.append("客观题作答：" + json.dumps(obj["objective"], ensure_ascii=False))
            return "\n".join(parts) or content
    return content


def save_precheck_result(submission_id: int, outcome: GradeOutcome,
                         operator_id: int | None = None) -> dict:
    existing = db.query_one("SELECT id, published FROM grading_result WHERE submission_id=?",
                            (submission_id,))
    if existing and existing["published"]:
        raise ValueError("成绩已发布，不能再修改预批改结果")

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
    else:
        db.execute_rowcount("UPDATE submission SET status='SUBMITTED' WHERE id=?",
                            (submission_id,))
    return {"grading_id": gid, "status": status,
            "total_score": outcome.total_score if outcome.ok else None,
            "reason": outcome.reason}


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
    after = items if items is not None else before

    # 校验：每条得分不越界，且总和与总分一致
    for i, item in enumerate(after):
        src = before[i] if i < len(before) else {}
        max_score = float(src.get("max_score", item.get("max_score", 0)) or 0)
        try:
            sc = float(item.get("score", 0))
        except (TypeError, ValueError):
            raise ValueError(f"第 {i + 1} 条得分不是数字")
        if sc < 0 or sc > max_score + 1e-9:
            raise ValueError(f"第 {i + 1} 条得分超出 0~{max_score} 范围")
        item["score"] = sc
        item["max_score"] = max_score
        item["index"] = i

    computed = round(sum(float(i.get("score", 0)) for i in after), 2)
    if total_score is not None and abs(float(total_score) - computed) > 0.051:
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
    return {"grading_id": grading_id, "published": True, "total_score": g["total_score"]}


# ---------------- 提交 ----------------

def submit(assignment_id: int, user_id: int, content: str | None,
           file_path: str | None, idem_key: str | None) -> dict:
    asg = db.query_one("SELECT * FROM assignment WHERE id=?", (assignment_id,))
    if not asg:
        raise ValueError("作业不存在")
    if asg["type"] == TYPE_EXAM and asg["ai_locked"] and content and "AI" in (content or ""):
        pass  # 占位：考试类禁止走下文的 AI 作答接口，见 chat 路由

    now = now_iso()
    late = 0
    if asg["due_at"]:
        due = parse_iso(asg["due_at"])
        cur = parse_iso(now)
        if due and cur and cur > due:
            if not asg["allow_late"]:
                raise ValueError("已过截止时间且该作业不允许补交")
            late = 1

    existing = db.query_one("SELECT * FROM submission WHERE assignment_id=? AND user_id=?",
                            (assignment_id, user_id))
    if existing:
        if existing["status"] == "PUBLISHED":
            raise ValueError("成绩已发布，不能再修改提交")
    if existing and idem_key and existing["idempotency_key"] == idem_key:
        return {"submission_id": existing["id"], "idempotent": True,
                "status": existing["status"]}

    is_draft = 1 if content is None else 0
    status = "DRAFT" if is_draft else ("LATE" if late else "SUBMITTED")

    if existing:
        db.execute_rowcount(
            "UPDATE submission SET content=?, file_path=COALESCE(?,file_path), submitted_at=?,"
            " status=?, idempotency_key=?, is_draft=?, late=? WHERE id=?",
            (content, file_path, None if is_draft else now, status, idem_key, is_draft, late,
             existing["id"]),
        )
        sid = existing["id"]
    else:
        sid = db.execute(
            "INSERT INTO submission (assignment_id, user_id, content, file_path, submitted_at,"
            " status, idempotency_key, is_draft, late) VALUES (?,?,?,?,?,?,?,?,?)",
            (assignment_id, user_id, content, file_path, None if is_draft else now,
             status, idem_key, is_draft, late),
        )
    return {"submission_id": sid, "status": status, "late": bool(late),
            "idempotent": False}
