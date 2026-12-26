"""学情分析：掌握度、错题本、报告快照（FR-05-02、FR-07-01、FR-07-02）。

需求 3.2.4：
- 掌握度由作答记录计算，规则确定且可复现；
- 每个知识点关联若干题目，按难度加权，正确得正分、错误得负分，
  结合最近若干次作答的时间衰减，归一化到零至一百；
- 规则参数可配置，配置变更需记录版本，历史报告不因参数变更而重算；
- 错题本自动收录，重做正确标记已掌握，连续两次正确后移出；
- 报告分个人与班级两级，数据可下钻到原始作答；快照一旦生成不再变更。
"""
from __future__ import annotations

import math
from datetime import datetime

from .. import config, db
from ..util import jdumps, jloads, now_iso, parse_iso, today


class CalcError(Exception):
    pass


# ---------------- 配置版本 ----------------

def current_params() -> tuple[dict, str]:
    """返回 (参数, 版本号)。版本号随参数变更递增，历史报告绑定旧版本。"""
    row = db.query_one(
        "SELECT * FROM config_item WHERE key='mastery_params' ORDER BY version DESC LIMIT 1"
    )
    if not row:
        params = dict(config.MASTERY_DEFAULT_PARAMS)
        db.execute(
            "INSERT INTO config_item (key, value_json, version, updated_at) VALUES (?,?,?,?)",
            ("mastery_params", jdumps(params), 1, now_iso()),
        )
        return params, "v1"
    return jloads(row["value_json"], dict(config.MASTERY_DEFAULT_PARAMS)), f"v{row['version']}"


@db.transaction()
def update_params(new_params: dict, operator_id: int | None = None) -> dict:
    """更新参数并记录新版本（不重算历史报告）。"""
    cur, ver = current_params()
    if not new_params or set(new_params) - set(config.MASTERY_DEFAULT_PARAMS):
        raise CalcError("请提供有效的掌握度参数")
    merged = {**cur, **new_params}

    def positive(key, value):
        try:
            number = float(value)
        except (TypeError, ValueError, OverflowError):
            raise CalcError(f"{key} 必须是数字")
        if isinstance(value, bool) or not math.isfinite(number) or number <= 0:
            raise CalcError(f"{key} 必须是有限正数")
        return number

    for key in ("half_life_days", "scale_k", "window_attempts"):
        merged[key] = positive(key, merged[key])
    if not merged["window_attempts"].is_integer():
        raise CalcError("window_attempts 必须是正整数")
    merged["window_attempts"] = int(merged["window_attempts"])
    weights = merged["difficulty_weights"]
    if not isinstance(weights, dict) or not weights or set(weights) - set("12345"):
        raise CalcError("difficulty_weights 必须是以难度 1 到 5 为键的对象")
    merged["difficulty_weights"] = {
        **cur["difficulty_weights"], **{k: positive("难度权重", v) for k, v in weights.items()}
    }
    version = int(ver.lstrip("v")) + 1
    db.execute(
        "INSERT INTO config_item (key, value_json, version, updated_by, updated_at)"
        " VALUES (?,?,?,?,?)",
        ("mastery_params", jdumps(merged), version, operator_id, now_iso()),
    )
    return {"params": merged, "calc_version": f"v{version}"}


# ---------------- 掌握度计算 ----------------

def compute_mastery(user_id: int, course_id: int, params: dict | None = None,
                    calc_version: str | None = None) -> list[dict]:
    """按知识点计算掌握度。纯函数式：只依赖作答记录与参数，结果可复现。"""
    if params is None:
        params, _ = current_params()
    if calc_version is None:
        _, calc_version = current_params()

    rows = db.query(
        "SELECT a.id, a.question_id, a.is_correct, a.attempted_at, q.knowledge_point_id,"
        " q.difficulty FROM attempt a JOIN question q ON q.id=a.question_id"
        " WHERE a.user_id=? AND q.course_id=?"
        " AND (a.submission_id IS NULL OR EXISTS (SELECT 1 FROM submission s"
        " WHERE s.id=a.submission_id AND s.status='PUBLISHED'))"
        " ORDER BY a.attempted_at DESC, a.id DESC",
        (user_id, course_id),
    )
    weights = {str(k): float(v) for k, v in params.get("difficulty_weights", {}).items()}
    half_life = float(params.get("half_life_days", 14.0))
    scale_k = float(params.get("scale_k", 2.0))
    window = int(params.get("window_attempts", 50))

    by_kp: dict[int, list] = {}
    for r in rows:
        kp = r["knowledge_point_id"]
        if kp is None:
            continue
        by_kp.setdefault(kp, []).append(r)

    now = datetime.now().astimezone()
    out: list[dict] = []
    for kp, attempts in by_kp.items():
        attempts = attempts[:window]
        total = 0.0
        weight_sum = 0.0
        for r in attempts:
            w = weights.get(str(r["difficulty"]), float(r["difficulty"]))
            ts = parse_iso(r["attempted_at"])
            if ts is None:
                decay = 1.0
            else:
                days = max(0.0, (now - ts).total_seconds() / 86400.0)
                decay = 0.5 ** (days / half_life) if half_life > 0 else 1.0
            sign = 1.0 if r["is_correct"] else -1.0
            total += sign * w * decay
            weight_sum += w * decay
        if weight_sum <= 1e-12:
            score = 0.0
        else:
            ratio = total / weight_sum
            score = 50.0 + 50.0 * math.tanh(ratio * scale_k)
        score = max(0.0, min(100.0, score))
        out.append({
            "knowledge_point_id": kp,
            "score": round(score, 2),
            "attempts": len(attempts),
            "correct": sum(1 for r in attempts if r["is_correct"]),
            "calc_version": calc_version,
        })
    return out


@db.transaction()
def refresh_mastery(user_id: int, course_id: int) -> dict:
    params, version = current_params()
    rows = compute_mastery(user_id, course_id, params, version)
    stat = today()
    for r in rows:
        db.execute(
            "INSERT INTO mastery (user_id, knowledge_point_id, score, calc_version, stat_date)"
            " VALUES (?,?,?,?,?) ON CONFLICT(user_id, knowledge_point_id, calc_version, stat_date)"
            " DO UPDATE SET score=excluded.score",
            (user_id, r["knowledge_point_id"], r["score"], version, stat),
        )
    return {"calc_version": version, "updated": len(rows)}


def mastery_view(user_id: int, course_id: int | None, class_id: int | None = None) -> dict:
    params, version = current_params()
    # 跨日或计算参数更新后，首次查看时补齐当日数据，不改动已生成的报告。
    missing = db.query(
        "SELECT DISTINCT q.course_id FROM attempt a JOIN question q ON q.id=a.question_id"
        " JOIN knowledge_point kp ON kp.id=q.knowledge_point_id AND kp.course_id=q.course_id"
        " WHERE a.user_id=? AND (? IS NULL OR q.course_id=?)"
        " AND (? IS NULL OR q.course_id IN (SELECT course_id FROM class_course WHERE class_id=?))"
        " AND NOT EXISTS (SELECT 1 FROM mastery m WHERE m.user_id=a.user_id"
        " AND m.knowledge_point_id=kp.id AND m.calc_version=? AND m.stat_date=?)",
        (user_id, course_id, course_id, class_id, class_id, version, today()))
    for course in missing:
        refresh_mastery(user_id, course["course_id"])
    rows = db.query(
        "SELECT m.*, kp.name, kp.chapter_id, ch.title AS chapter_title, ch.parent_id"
        " FROM mastery m JOIN knowledge_point kp ON kp.id=m.knowledge_point_id"
        " LEFT JOIN chapter ch ON ch.id=kp.chapter_id"
        " WHERE m.user_id=? AND m.calc_version=? AND m.stat_date=?"
        " AND (? IS NULL OR kp.course_id=?)"
        " AND (? IS NULL OR kp.course_id IN (SELECT course_id FROM class_course WHERE class_id=?))"
        " ORDER BY kp.seq",
        (user_id, version, today(), course_id, course_id, class_id, class_id),
    )
    if not rows:
        return {"calc_version": version, "items": [], "by_chapter": [], "overall": None}

    chapter_map: dict[str, list[dict]] = {}
    items = []
    for r in rows:
        chapter_name = r["chapter_title"] or "未归章"
        items.append({
            "knowledge_point_id": r["knowledge_point_id"],
            "name": r["name"],
            "score": r["score"],
            "chapter": chapter_name,
            "calc_version": r["calc_version"],
        })
        chapter_map.setdefault(chapter_name, []).append(r["score"])

    by_chapter = [
        {"chapter": name, "score": round(sum(v) / len(v), 2), "points": len(v)}
        for name, v in chapter_map.items()
    ]
    overall = round(sum(i["score"] for i in items) / len(items), 2)
    return {"calc_version": version, "items": items, "by_chapter": by_chapter,
            "overall": overall, "params": params}


# ---------------- 错题本 ----------------

@db.transaction()
def record_attempt(user_id: int, question_id: int, answer_text: str | None,
                   is_correct: bool, score: float | None = None,
                   source: str = "PRACTICE", submission_id: int | None = None) -> dict:
    db.execute(
        "INSERT INTO attempt (user_id, question_id, source, submission_id, answer_text,"
        " is_correct, score, attempted_at) VALUES (?,?,?,?,?,?,?,?)",
        (user_id, question_id, source, submission_id, answer_text,
         1 if is_correct else 0, score, now_iso()),
    )

    if not is_correct:
        existing = db.query_one("SELECT * FROM mistake WHERE user_id=? AND question_id=?",
                                (user_id, question_id))
        if existing:
            db.execute_rowcount(
                "UPDATE mistake SET wrong_answer=?, error_at=?, mastered_flag=0,"
                " consecutive_correct=0 WHERE id=?",
                (answer_text, now_iso(), existing["id"]),
            )
        else:
            db.execute(
                "INSERT INTO mistake (user_id, question_id, wrong_answer, error_at,"
                " mastered_flag, consecutive_correct) VALUES (?,?,?,?,0,0)",
                (user_id, question_id, answer_text, now_iso()),
            )
        return {"added_to_mistake": True, "removed": False}

    mk = db.query_one("SELECT * FROM mistake WHERE user_id=? AND question_id=?",
                      (user_id, question_id))
    if not mk:
        return {"added_to_mistake": False, "removed": False}

    streak = int(mk["consecutive_correct"]) + 1
    if streak >= 2:
        # 连续两次正确后移出错题本（需求 3.2.4）
        db.execute_rowcount("DELETE FROM mistake WHERE id=?", (mk["id"],))
        return {"added_to_mistake": False, "removed": True, "streak": streak}
    db.execute_rowcount(
        "UPDATE mistake SET consecutive_correct=?, mastered_flag=1 WHERE id=?",
        (streak, mk["id"]),
    )
    return {"added_to_mistake": False, "removed": False, "streak": streak}


# 练习、重做、错题本必须同时检查课程和作业归属，避免提前下发标准答案。
PRACTICE_VISIBLE = """EXISTS (
    SELECT 1 FROM class_member cm
    JOIN class_course cc ON cc.class_id=cm.class_id
    LEFT JOIN assignment a ON a.id=q.assignment_id AND a.class_id=cm.class_id
    LEFT JOIN submission s ON s.assignment_id=a.id AND s.user_id=cm.user_id
    WHERE cm.user_id=? AND cm.role_in_class='STUDENT' AND cc.course_id=q.course_id
      AND (q.assignment_id IS NULL OR a.type='PRACTICE' OR s.status='PUBLISHED')
)"""


def mistake_list(user_id: int, *, enrolled_only: bool = False, course_id: int | None = None) -> list[dict]:
    scope = f" AND {PRACTICE_VISIBLE}" if enrolled_only else ""
    rows = db.query(
        "SELECT m.*, q.stem, q.answer, q.qtype, q.knowledge_point_id, kp.name AS point_name"
        " FROM mistake m JOIN question q ON q.id=m.question_id"
        " LEFT JOIN knowledge_point kp ON kp.id=q.knowledge_point_id"
        f" WHERE m.user_id=? AND (? IS NULL OR q.course_id=?){scope} ORDER BY m.error_at DESC",
        (user_id, course_id, course_id) + ((user_id,) if enrolled_only else ()),
    )
    return [{
        "id": r["id"],
        "question_id": r["question_id"],
        "stem": r["stem"],
        "qtype": r["qtype"],
        "wrong_answer": r["wrong_answer"],
        "correct_answer": r["answer"],
        "error_at": r["error_at"],
        "mastered_flag": bool(r["mastered_flag"]),
        "consecutive_correct": r["consecutive_correct"],
        "knowledge_point": r["point_name"],
        "status": "已掌握，待再次正确后移出" if r["mastered_flag"] else "待重做",
    } for r in rows]


def class_mistake_distribution(class_id: int, course_id: int | None = None) -> list[dict]:
    rows = db.query(
        "SELECT q.knowledge_point_id, kp.name, COUNT(*) AS cnt,"
        " COUNT(DISTINCT m.user_id) AS students"
        " FROM mistake m JOIN question q ON q.id=m.question_id"
        " JOIN class_member cm ON cm.user_id=m.user_id AND cm.role_in_class='STUDENT'"
        " JOIN class_course cc ON cc.class_id=cm.class_id AND cc.course_id=q.course_id"
        " LEFT JOIN assignment a ON a.id=q.assignment_id"
        " LEFT JOIN knowledge_point kp ON kp.id=q.knowledge_point_id"
        " WHERE cm.class_id=? AND (a.id IS NULL OR a.class_id=cm.class_id)"
        " AND (? IS NULL OR q.course_id=?)"
        " GROUP BY q.knowledge_point_id ORDER BY cnt DESC LIMIT 20",
        (class_id, course_id, course_id),
    )
    return [{"knowledge_point_id": r["knowledge_point_id"], "name": r["name"],
             "count": r["cnt"], "students": r["students"]} for r in rows]


# ---------------- 报告 ----------------

def build_report(scope_type: str, scope_id: int, course_id: int | None = None) -> dict:
    """生成报告内容。scope_type: PERSONAL / CLASS。"""
    if scope_type == "PERSONAL":
        return _personal_report(scope_id, course_id)
    return _class_report(scope_id, course_id)


def _personal_report(user_id: int, course_id: int | None) -> dict:
    mv = mastery_view(user_id, course_id)
    version = mv["calc_version"]
    params = (user_id, course_id, course_id)
    progress = db.query_one(
        "SELECT COUNT(*) AS total, COUNT(s.id) AS done FROM assignment a"
        " JOIN class_member cm ON cm.class_id=a.class_id AND cm.role_in_class='STUDENT'"
        " LEFT JOIN submission s ON s.assignment_id=a.id AND s.user_id=cm.user_id AND s.is_draft=0"
        " WHERE cm.user_id=? AND (? IS NULL OR a.course_id=?)", params)
    total, done = progress["total"], progress["done"]
    attempts = db.query_one(
        "SELECT COUNT(*) AS c, COALESCE(SUM(a.is_correct),0) AS ok"
        " FROM attempt a JOIN question q ON q.id=a.question_id"
        " WHERE a.user_id=? AND (? IS NULL OR q.course_id=?)", params)
    stay = db.query_one(
        "SELECT COALESCE(SUM(p.stay_seconds),0) AS s FROM learning_progress p"
        " JOIN resource r ON r.id=p.resource_id JOIN chapter ch ON ch.id=r.chapter_id"
        " WHERE p.user_id=? AND (? IS NULL OR ch.course_id=?)", params)

    weak = sorted(mv["items"], key=lambda i: i["score"])[:3] if mv["items"] else []
    return {
        "scope_type": "PERSONAL",
        "scope_id": user_id,
        "stat_date": today(),
        "calc_version": version,
        "mastery_overall": mv.get("overall"),
        "mastery_by_chapter": mv.get("by_chapter", []),
        "weak_points": [{"name": w["name"], "score": w["score"], "chapter": w["chapter"]}
                        for w in weak],
        "assignment": {"total": total, "completed": done,
                       "completion_rate": round(done / total * 100, 1) if total else 0.0},
        "practice": {"attempts": attempts["c"] if attempts else 0,
                     "accuracy": round((attempts["ok"] / attempts["c"]) * 100, 1)
                     if attempts and attempts["c"] else 0.0},
        "study_seconds": stay["s"] if stay else 0,
        "drilldown": {
            "attempts_path": "/api/analytics/mastery",
            "submissions_path": "/api/analytics/report",
        },
    }


def _class_report(class_id: int, course_id: int | None) -> dict:
    params, version = current_params()
    cls = db.query_one("SELECT * FROM class_group WHERE id=?", (class_id,))
    if not cls:
        raise ValueError("班级不存在")

    members = db.query(
        "SELECT DISTINCT user_id FROM class_member WHERE class_id=? AND role_in_class='STUDENT'",
        (class_id,),
    )
    scores_by_student = []
    for m in members:
        mv = mastery_view(m["user_id"], course_id, class_id)
        if mv["items"]:
            scores_by_student.append(mv["overall"])

    dist = {"0-59": 0, "60-69": 0, "70-79": 0, "80-89": 0, "90-100": 0}
    for s in scores_by_student:
        if s < 60:
            dist["0-59"] += 1
        elif s < 70:
            dist["60-69"] += 1
        elif s < 80:
            dist["70-79"] += 1
        elif s < 90:
            dist["80-89"] += 1
        else:
            dist["90-100"] += 1

    subs = db.query_one(
        "SELECT COUNT(*) AS total, COUNT(s.id) AS submitted FROM assignment a"
        " JOIN class_member cm ON cm.class_id=a.class_id AND cm.role_in_class='STUDENT'"
        " LEFT JOIN submission s ON s.assignment_id=a.id AND s.user_id=cm.user_id AND s.is_draft=0"
        " WHERE a.class_id=? AND (? IS NULL OR a.course_id=?)", (class_id, course_id, course_id))
    common = class_mistake_distribution(class_id, course_id)

    return {
        "scope_type": "CLASS",
        "scope_id": class_id,
        "class_name": cls["name"],
        "stat_date": today(),
        "calc_version": version,
        "student_count": len(members),
        "mastery_average": round(sum(scores_by_student) / len(scores_by_student), 2)
        if scores_by_student else None,
        "mastery_distribution": dist,
        "common_mistakes": common,
        "assignment": {"total": subs["total"] if subs else 0,
                       "submitted": subs["submitted"] if subs else 0},
        "progress_gap": _progress_gap(class_id, course_id),
        "drilldown": {"mistakes_path": "/api/analytics/report",
                      "mastery_path": "/api/analytics/mastery"},
    }


def _progress_gap(class_id: int, course_id: int | None) -> list[dict]:
    rows = db.query(
        "SELECT a.id, a.title, COUNT(s.id) AS submitted, COUNT(cm.user_id) AS total"
        " FROM assignment a LEFT JOIN class_member cm ON cm.class_id=a.class_id AND cm.role_in_class='STUDENT'"
        " LEFT JOIN submission s ON s.assignment_id=a.id AND s.user_id=cm.user_id AND s.is_draft=0"
        " WHERE a.class_id=? AND (? IS NULL OR a.course_id=?)"
        " GROUP BY a.id ORDER BY a.created_at DESC LIMIT 10",
        (class_id, course_id, course_id),
    )
    return [{"assignment_id": r["id"], "title": r["title"],
             "submitted": r["submitted"], "students": r["total"],
             "gap": r["total"] - r["submitted"]} for r in rows]


@db.transaction()
def snapshot(scope_type: str, scope_id: int, course_id: int | None = None) -> dict:
    """同一个范围和课程每天只生成一次，不覆盖历史快照。"""
    stat = today()
    key = (scope_type, scope_id, course_id or 0, stat)
    existing = db.query_one(
        "SELECT * FROM report_snapshot WHERE scope_type=? AND scope_id=? AND course_id=? AND stat_date=?",
        key)
    if existing:
        return {"snapshot_id": existing["id"], "stat_date": existing["stat_date"],
                "content": jloads(existing["content_json"], {}), "reused": True,
                "calc_version": existing["calc_version"]}
    content = build_report(scope_type, scope_id, course_id)
    content["course_id"] = course_id
    sid = db.execute(
        "INSERT INTO report_snapshot (scope_type, scope_id, course_id, stat_date, content_json,"
        " generated_at, calc_version) VALUES (?,?,?,?,?,?,?)",
        (*key, jdumps(content), now_iso(), content["calc_version"]))
    return {"snapshot_id": sid, "stat_date": stat, "content": content,
            "reused": False, "calc_version": content["calc_version"]}
