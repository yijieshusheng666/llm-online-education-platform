"""掌握度计算单元测试。

对应需求：
- 3.2.4 掌握度由作答记录计算，规则确定且可复现；按难度加权，正确得正分、
  错误得负分，结合最近若干次作答的时间衰减，归一化到 0~100；规则参数可
  配置、配置变更需记录版本，历史报告不因参数变更而重算；
- 7.5 可维护性：掌握度计算必须有覆盖边界条件的测试用例。

被测函数：
- app.services.analytics.compute_mastery(user_id, course_id, params, calc_version)
- app.services.analytics.current_params / update_params
- app.services.analytics.record_attempt（错题本收录与移出）
- app.services.analytics.snapshot（快照不可变）

边界覆盖：
1. 无作答 → 空列表；
2. 全对 → 接近 100，全错 → 接近 0，对错各半 → 约 50；
3. 难度越高的题在同等正确率下贡献更大；
4. 时间衰减：久远的作答权重更小；
5. window_attempts 截断；
6. 同一份数据两次计算结果完全一致（可复现）；
7. 无 knowledge_point 的题不计入；
8. 参数版本递增，历史快照不重算。
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from app import db
from app.services import analytics

PARAMS = {
    "difficulty_weights": {"1": 1.0, "2": 1.2, "3": 1.5, "4": 1.8, "5": 2.0},
    "half_life_days": 14.0,
    "scale_k": 2.0,
    "window_attempts": 50,
}


def _iso_days_ago(days: float) -> str:
    return (datetime.now(timezone.utc).astimezone() - timedelta(days=days)).isoformat()


def _add_kp(course_id: int, name: str = "知识点") -> int:
    return db.execute(
        "INSERT INTO knowledge_point (course_id, name, seq) VALUES (?,?,?)",
        (course_id, name, 1),
    )


def _add_question(course_id: int, kp_id: int | None, difficulty: int = 3) -> int:
    return db.execute(
        "INSERT INTO question (course_id, knowledge_point_id, seq, stem, qtype, answer,"
        " difficulty, score) VALUES (?,?,?,?,?,?,?,?)",
        (course_id, kp_id, 1, "题干", "SINGLE", "A", difficulty, 10),
    )


def _add_user(account: str = "stu") -> int:
    return db.execute(
        "INSERT INTO app_user (org_id, account, role_mask, password_hash, created_at)"
        " VALUES (?,?,?,?,?)",
        (1, account, 1, "x", _iso_days_ago(0)),
    )


def _add_attempt(user_id: int, question_id: int, correct: bool, days_ago: float = 0.0) -> None:
    db.execute(
        "INSERT INTO attempt (user_id, question_id, source, answer_text, is_correct,"
        " attempted_at) VALUES (?,?,?,?,?,?)",
        (user_id, question_id, "PRACTICE", "A", 1 if correct else 0, _iso_days_ago(days_ago)),
    )


def _course() -> int:
    return db.execute(
        "INSERT INTO course (org_id, name, status, created_at) VALUES (?,?,?,?)",
        (1, "课程", "TEACHING", _iso_days_ago(1)),
    )


# ---------------- 1. 无作答 ----------------

def test_no_attempt_returns_empty(clean_db):
    uid = _add_user()
    cid = _course()
    _add_kp(cid)

    assert analytics.compute_mastery(uid, cid, PARAMS, "v1") == []


def test_question_without_knowledge_point_ignored(clean_db):
    """未绑定知识点的题不计入掌握度（无法归属到维度）。"""
    uid = _add_user()
    cid = _course()
    qid = _add_question(cid, None)
    _add_attempt(uid, qid, True)

    assert analytics.compute_mastery(uid, cid, PARAMS, "v1") == []


# ---------------- 2. 全对 / 全错 / 各半 ----------------

def test_all_correct_scores_high(clean_db):
    uid = _add_user()
    cid = _course()
    kp = _add_kp(cid)
    q = _add_question(cid, kp, difficulty=3)
    for _ in range(5):
        _add_attempt(uid, q, True)

    rows = analytics.compute_mastery(uid, cid, PARAMS, "v1")

    assert len(rows) == 1
    # ratio = 1 → 50 + 50*tanh(2) ≈ 98.2
    assert rows[0]["score"] > 95
    assert rows[0]["correct"] == 5
    assert rows[0]["attempts"] == 5


def test_all_wrong_scores_low(clean_db):
    uid = _add_user()
    cid = _course()
    kp = _add_kp(cid)
    q = _add_question(cid, kp, difficulty=3)
    for _ in range(5):
        _add_attempt(uid, q, False)

    rows = analytics.compute_mastery(uid, cid, PARAMS, "v1")

    # ratio = -1 → 50 - 50*tanh(2) ≈ 1.8，且被截断在 0 以上
    assert rows[0]["score"] < 5
    assert rows[0]["score"] >= 0
    assert rows[0]["correct"] == 0


def test_half_correct_near_fifty(clean_db):
    uid = _add_user()
    cid = _course()
    kp = _add_kp(cid)
    q = _add_question(cid, kp, difficulty=3)
    for i in range(6):
        _add_attempt(uid, q, i % 2 == 0)

    rows = analytics.compute_mastery(uid, cid, PARAMS, "v1")

    assert rows[0]["score"] == pytest.approx(50.0, abs=0.5)


def test_score_always_in_range(clean_db):
    """归一化后被裁剪到 0~100，任何输入都不越界。"""
    uid = _add_user()
    cid = _course()
    kp = _add_kp(cid)
    q = _add_question(cid, kp, difficulty=5)
    for _ in range(40):
        _add_attempt(uid, q, True)

    rows = analytics.compute_mastery(uid, cid, PARAMS, "v1")

    assert 0.0 <= rows[0]["score"] <= 100.0


# ---------------- 3. 难度加权 ----------------

def test_difficulty_weighting_matters(clean_db):
    """同样 1 对 1 错，高难度知识点因权重不同（比例不变）得分接近，
    但混合难度时高难度的正确贡献更大。"""
    uid = _add_user()
    cid = _course()
    kp = _add_kp(cid)

    q_easy = _add_question(cid, kp, difficulty=1)
    q_hard = _add_question(cid, kp, difficulty=5)
    # 难题对、简单题错 → ratio 应为正
    _add_attempt(uid, q_hard, True)
    _add_attempt(uid, q_easy, False)

    rows = analytics.compute_mastery(uid, cid, PARAMS, "v1")

    # (2.0 - 1.0) / 3.0 = 0.333 → 50 + 50*tanh(0.667) ≈ 79.2
    assert rows[0]["score"] > 50


def test_easy_correct_hard_wrong_scores_low(clean_db):
    """反向：简单题对、难题错 → 低于 50。"""
    uid = _add_user()
    cid = _course()
    kp = _add_kp(cid)

    q_easy = _add_question(cid, kp, difficulty=1)
    q_hard = _add_question(cid, kp, difficulty=5)
    _add_attempt(uid, q_easy, True)
    _add_attempt(uid, q_hard, False)

    rows = analytics.compute_mastery(uid, cid, PARAMS, "v1")

    assert rows[0]["score"] < 50


# ---------------- 4. 时间衰减 ----------------

def test_recent_attempt_weighs_more_than_old(clean_db):
    """近期答对 + 很久前答错 → 得分高于对错各半（衰减让旧错误影响变小）。"""
    uid = _add_user()
    cid = _course()
    kp = _add_kp(cid)
    q = _add_question(cid, kp, difficulty=3)

    _add_attempt(uid, q, True, days_ago=0)
    _add_attempt(uid, q, False, days_ago=90)   # 约 6.4 个半衰期，权重≈0.011

    rows = analytics.compute_mastery(uid, cid, PARAMS, "v1")

    assert rows[0]["score"] > 90


def test_all_old_attempts_still_counted(clean_db):
    """全部久远时权重同时变小，比值不变 → 仍能反映正确率。"""
    uid = _add_user()
    cid = _course()
    kp = _add_kp(cid)
    q = _add_question(cid, kp, difficulty=3)

    for _ in range(4):
        _add_attempt(uid, q, True, days_ago=120)

    rows = analytics.compute_mastery(uid, cid, PARAMS, "v1")

    # 分子分母同时衰减，ratio 仍为 1
    assert rows[0]["score"] > 95


def test_zero_half_life_disables_decay(clean_db):
    """half_life_days=0 时不应除零，退化为不衰减。"""
    uid = _add_user()
    cid = _course()
    kp = _add_kp(cid)
    q = _add_question(cid, kp, difficulty=3)
    _add_attempt(uid, q, True, days_ago=365)

    params = {**PARAMS, "half_life_days": 0}
    rows = analytics.compute_mastery(uid, cid, params, "v1")

    assert rows[0]["score"] > 95


# ---------------- 5. 窗口截断 ----------------

def test_window_attempts_limits_sample(clean_db):
    """window_attempts=2 时只取最近两条：1 对 1 错 → 约 50。"""
    uid = _add_user()
    cid = _course()
    kp = _add_kp(cid)
    q = _add_question(cid, kp, difficulty=3)

    # 三天前全对，最近两天一错一对
    for i in range(3):
        _add_attempt(uid, q, True, days_ago=5 + i)
    _add_attempt(uid, q, False, days_ago=1)
    _add_attempt(uid, q, True, days_ago=0)

    params = {**PARAMS, "window_attempts": 2}
    rows = analytics.compute_mastery(uid, cid, params, "v1")

    assert rows[0]["attempts"] == 2
    assert rows[0]["correct"] == 1
    # 对错各一条且都极新 → 约 50；最近一次答对权重略高，故略高于 50
    assert 50.0 < rows[0]["score"] < 55.0
    # 若未截断（5 条中 4 对）得分会明显更高
    assert rows[0]["score"] < 90.0


# ---------------- 6. 可复现性 ----------------

def test_repeated_calculation_identical(clean_db):
    """同一份数据两次计算结果必须完全一致（需求 3.2.4 规则确定且可复现）。"""
    uid = _add_user()
    cid = _course()
    kp = _add_kp(cid)
    q1 = _add_question(cid, kp, difficulty=2)
    q2 = _add_question(cid, kp, difficulty=4)
    _add_attempt(uid, q1, True, days_ago=3)
    _add_attempt(uid, q2, False, days_ago=1)

    first = analytics.compute_mastery(uid, cid, PARAMS, "v1")
    second = analytics.compute_mastery(uid, cid, PARAMS, "v1")

    assert first == second


def test_multiple_knowledge_points_separated(clean_db):
    """多个知识点各自独立计算，互不干扰。"""
    uid = _add_user()
    cid = _course()
    kp1 = _add_kp(cid, "知识点一")
    kp2 = _add_kp(cid, "知识点二")
    q1 = _add_question(cid, kp1, difficulty=3)
    q2 = _add_question(cid, kp2, difficulty=3)

    for _ in range(3):
        _add_attempt(uid, q1, True)
    for _ in range(3):
        _add_attempt(uid, q2, False)

    rows = {r["knowledge_point_id"]: r for r in
            analytics.compute_mastery(uid, cid, PARAMS, "v1")}

    assert rows[kp1]["score"] > 90
    assert rows[kp2]["score"] < 10


def test_calc_version_recorded(clean_db):
    rows_uid = _add_user()
    cid = _course()
    kp = _add_kp(cid)
    q = _add_question(cid, kp)
    _add_attempt(rows_uid, q, True)

    rows = analytics.compute_mastery(rows_uid, cid, PARAMS, "v7")

    assert rows[0]["calc_version"] == "v7"


# ---------------- 7. 参数版本化 ----------------

def test_current_params_creates_v1(clean_db):
    params, version = analytics.current_params()

    assert version == "v1"
    assert params["half_life_days"] == 14.0


def test_update_params_increments_version(clean_db):
    analytics.current_params()
    out = analytics.update_params({"half_life_days": 30}, operator_id=None)

    assert out["calc_version"] == "v2"
    assert out["params"]["half_life_days"] == 30.0

    _params, version = analytics.current_params()
    assert version == "v2"


def test_update_params_rejects_bad_number(clean_db):
    analytics.current_params()
    with pytest.raises(analytics.CalcError):
        analytics.update_params({"half_life_days": "很久"})


def test_update_params_rejects_bad_difficulty_weights(clean_db):
    analytics.current_params()
    with pytest.raises(analytics.CalcError):
        analytics.update_params({"difficulty_weights": [1, 2, 3]})


# ---------------- 8. 错题本 ----------------

def test_wrong_answer_adds_to_mistake(clean_db):
    uid = _add_user()
    cid = _course()
    kp = _add_kp(cid)
    q = _add_question(cid, kp)

    out = analytics.record_attempt(uid, q, "B", False)

    assert out["added_to_mistake"] is True
    assert len(analytics.mistake_list(uid)) == 1


def test_one_correct_marks_mastered_but_keeps(clean_db):
    """连续一次正确 → 标记已掌握，但不移出。"""
    uid = _add_user()
    cid = _course()
    kp = _add_kp(cid)
    q = _add_question(cid, kp)

    analytics.record_attempt(uid, q, "B", False)
    out = analytics.record_attempt(uid, q, "A", True)

    assert out["removed"] is False
    items = analytics.mistake_list(uid)
    assert len(items) == 1
    assert items[0]["mastered_flag"] is True
    assert items[0]["status"] == "已掌握，待再次正确后移出"


def test_two_consecutive_correct_removes(clean_db):
    """连续两次正确 → 移出错题本。"""
    uid = _add_user()
    cid = _course()
    kp = _add_kp(cid)
    q = _add_question(cid, kp)

    analytics.record_attempt(uid, q, "B", False)
    analytics.record_attempt(uid, q, "A", True)
    out = analytics.record_attempt(uid, q, "A", True)

    assert out["removed"] is True
    assert analytics.mistake_list(uid) == []


def test_wrong_again_resets_streak(clean_db):
    """再次答错 → 连续正确计数清零。"""
    uid = _add_user()
    cid = _course()
    kp = _add_kp(cid)
    q = _add_question(cid, kp)

    analytics.record_attempt(uid, q, "B", False)
    analytics.record_attempt(uid, q, "A", True)
    analytics.record_attempt(uid, q, "C", False)

    items = analytics.mistake_list(uid)
    assert items[0]["consecutive_correct"] == 0
    assert items[0]["mastered_flag"] is False
    assert items[0]["wrong_answer"] == "C"


def test_correct_without_mistake_record_noop(clean_db):
    """一次就对、从未进过错题本 → 不做任何处理。"""
    uid = _add_user()
    cid = _course()
    kp = _add_kp(cid)
    q = _add_question(cid, kp)

    out = analytics.record_attempt(uid, q, "A", True)

    assert out == {"added_to_mistake": False, "removed": False}
    assert analytics.mistake_list(uid) == []


# ---------------- 9. 报告快照不可变 ----------------

def test_snapshot_reused(clean_db):
    """同一 (scope, date) 再次生成 → 复用旧快照，内容不变。"""
    uid = _add_user()
    cid = _course()
    kp = _add_kp(cid)
    q = _add_question(cid, kp)
    _add_attempt(uid, q, True)

    first = analytics.snapshot("PERSONAL", uid)
    assert first["reused"] is False

    # 快照生成后追加新作答，不应影响已生成的快照
    _add_attempt(uid, q, False)
    second = analytics.snapshot("PERSONAL", uid)

    assert second["reused"] is True
    assert second["snapshot_id"] == first["snapshot_id"]
    assert second["content"] == first["content"]
