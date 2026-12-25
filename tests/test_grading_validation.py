"""分值校验（预批改结构校验）单元测试。

对应需求：
- 3.2.3 预批改输出结构化，分项得分之和等于总分；超出分值范围或格式不合法
  直接丢弃转人工，**不做容错修补**；
- 7.5 可维护性：分值校验逻辑必须有覆盖边界条件的测试用例。

被测函数：
- app.services.grading._validate_grade(payload, rubric, total_score)
- app.services.grading.normalize_rubric(raw)
- app.services.grading.judge_objective(qtype, answer, correct)

边界覆盖：
1. 合法输入通过并回填 dimension/max_score/index；
2. 分项数量不一致（缺项、多项）；
3. 单项得分为负 / 超过上限 / 等于上限（边界）、非数字；
4. 分项之和与总分不一致（含 0.05 容差边界）；
5. 总分超出作业满分；
6. 总分缺失或非数字；
7. 分项不是对象、items 不是数组。
"""
from __future__ import annotations

import pytest

from app.services import grading
from app.services.grading import RubricError


# ---------------- 夹具 ----------------

def _rubric() -> list[dict]:
    """三条评分标准，满分 10 + 6 + 4 = 20。"""
    return [
        {"dimension": "概念准确性", "score": 10.0, "points": "定义正确", "deduction": "错一处扣 2 分"},
        {"dimension": "论证充分性", "score": 6.0, "points": "论据完整", "deduction": "缺论据扣 3 分"},
        {"dimension": "表达规范性", "score": 4.0, "points": "结构清晰", "deduction": "语病扣 1 分"},
    ]


def _payload(scores: list[float], stated: float | None = None) -> dict:
    """按分项得分构造模型输出。stated 缺省取分项之和。"""
    items = [{"score": s, "reason": f"第 {i + 1} 项理由"} for i, s in enumerate(scores)]
    return {
        "items": items,
        "total_score": round(sum(scores), 2) if stated is None else stated,
        "comment": "整体完成度良好",
        "suggestions": "加强论据",
    }


# ---------------- 1. 合法输入 ----------------

def test_valid_payload_accepted():
    ok, why = grading._validate_grade(_payload([8, 5, 3]), _rubric(), 20.0)

    assert ok is True
    assert why == ""


def test_valid_payload_backfills_fields():
    """校验通过时应回填 dimension/max_score/index，供前端逐条渲染。"""
    payload = _payload([8, 5, 3])
    grading._validate_grade(payload, _rubric(), 20.0)

    first = payload["items"][0]
    assert first["dimension"] == "概念准确性"
    assert first["max_score"] == 10.0
    assert first["index"] == 0
    assert payload["items"][2]["index"] == 2


def test_full_marks_accepted():
    """全对：每项恰好等于上限，属于合法边界。"""
    ok, _ = grading._validate_grade(_payload([10, 6, 4]), _rubric(), 20.0)

    assert ok is True


def test_zero_marks_accepted():
    """全错：每项为 0，属于合法边界。"""
    ok, _ = grading._validate_grade(_payload([0, 0, 0]), _rubric(), 20.0)

    assert ok is True


def test_float_scores_accepted():
    ok, _ = grading._validate_grade(_payload([7.5, 4.5, 3.5]), _rubric(), 20.0)

    assert ok is True


# ---------------- 2. 分项数量 ----------------

def test_missing_item_rejected():
    ok, why = grading._validate_grade(_payload([8, 5]), _rubric(), 20.0)

    assert ok is False
    assert "数量" in why


def test_extra_item_rejected():
    ok, why = grading._validate_grade(_payload([8, 5, 3, 4]), _rubric(), 20.0)

    assert ok is False
    assert "数量" in why


def test_items_not_list_rejected():
    payload = {"items": {"0": 8}, "total_score": 8}
    ok, why = grading._validate_grade(payload, _rubric(), 20.0)

    assert ok is False
    assert "数量" in why


def test_items_missing_rejected():
    ok, why = grading._validate_grade({"total_score": 10}, _rubric(), 20.0)

    assert ok is False
    assert "数量" in why


def test_item_not_dict_rejected():
    """分项不是对象 → 整体丢弃，不做兼容。"""
    payload = {"items": [8, 5, 3], "total_score": 16}
    ok, why = grading._validate_grade(payload, _rubric(), 20.0)

    assert ok is False
    assert "对象" in why


# ---------------- 3. 单项越界 ----------------

def test_negative_score_rejected():
    ok, why = grading._validate_grade(_payload([-1, 5, 3]), _rubric(), 20.0)

    assert ok is False
    assert "负" in why


def test_score_exceeds_item_max_rejected():
    """第 1 项上限 10，给 11 → 拒绝。"""
    ok, why = grading._validate_grade(_payload([11, 5, 3]), _rubric(), 20.0)

    assert ok is False
    assert "上限" in why


def test_score_exceeds_second_item_max_rejected():
    """第 2 项上限 6，给 7 → 拒绝（逐项校验而非只看总分）。"""
    ok, why = grading._validate_grade(_payload([8, 7, 3]), _rubric(), 20.0)

    assert ok is False
    assert "第 2 项" in why


def test_score_not_number_rejected():
    payload = _payload([8, 5, 3])
    payload["items"][1]["score"] = "五分"
    ok, why = grading._validate_grade(payload, _rubric(), 20.0)

    assert ok is False
    assert "不是数字" in why


def test_score_none_rejected():
    payload = _payload([8, 5, 3])
    payload["items"][0]["score"] = None
    ok, why = grading._validate_grade(payload, _rubric(), 20.0)

    assert ok is False
    assert "不是数字" in why


# ---------------- 4. 分项和与总分一致 ----------------

def test_sum_mismatch_rejected():
    """分项和 16，总分声称 18 → 拒绝。"""
    ok, why = grading._validate_grade(_payload([8, 5, 3], stated=18), _rubric(), 20.0)

    assert ok is False
    assert "不一致" in why


def test_sum_mismatch_within_tolerance_accepted():
    """差 0.04 在 0.05 容差内 → 通过（避免浮点误差误伤）。"""
    ok, _ = grading._validate_grade(_payload([8, 5, 3], stated=16.04), _rubric(), 20.0)

    assert ok is True


def test_sum_mismatch_beyond_tolerance_rejected():
    """差 0.06 超出容差 → 拒绝。"""
    ok, why = grading._validate_grade(_payload([8, 5, 3], stated=16.06), _rubric(), 20.0)

    assert ok is False
    assert "不一致" in why


def test_total_score_missing_rejected():
    payload = _payload([8, 5, 3])
    del payload["total_score"]
    ok, why = grading._validate_grade(payload, _rubric(), 20.0)

    assert ok is False
    assert "不是数字" in why


def test_total_score_not_number_rejected():
    ok, why = grading._validate_grade(_payload([8, 5, 3], stated="十六"), _rubric(), 20.0)

    assert ok is False
    assert "不是数字" in why


# ---------------- 5. 超出作业满分 ----------------

def test_total_exceeds_assignment_max_rejected():
    """主观题部分满分只有 12（作业 20 - 客观题 8），给 13 → 拒绝。"""
    ok, why = grading._validate_grade(_payload([10, 3, 0]), _rubric(), 12.0)

    assert ok is False
    assert "满分" in why


def test_total_equals_assignment_max_accepted():
    ok, _ = grading._validate_grade(_payload([10, 6, 4]), _rubric(), 20.0)

    assert ok is True


# ---------------- 6. 评分标准校验 ----------------

def test_normalize_rubric_valid():
    out = grading.normalize_rubric([
        {"dimension": "维度一", "score": 5, "points": "要点", "deduction": "扣分"},
    ])

    assert out[0]["score"] == 5.0
    assert out[0]["dimension"] == "维度一"


@pytest.mark.parametrize(
    "raw,keyword",
    [
        ([], "非空数组"),
        ("不是数组", "非空数组"),
        (None, "非空数组"),
        (["字符串"], "格式不正确"),
        ([{"score": 5, "points": "要点"}], "缺少维度"),
        ([{"dimension": "维度", "score": 5}], "缺少得分要点"),
        ([{"dimension": "维度", "score": "五分", "points": "要点"}], "不是数字"),
        ([{"dimension": "维度", "score": 0, "points": "要点"}], "大于零"),
        ([{"dimension": "维度", "score": -3, "points": "要点"}], "大于零"),
    ],
)
def test_normalize_rubric_invalid(raw, keyword: str):
    with pytest.raises(RubricError) as exc:
        grading.normalize_rubric(raw)

    assert keyword in str(exc.value)


def test_normalize_rubric_deduction_optional():
    """常见扣分情形允许为空。"""
    out = grading.normalize_rubric([{"dimension": "维度", "score": 5, "points": "要点"}])

    assert out[0]["deduction"] == ""


# ---------------- 7. 客观题判分 ----------------

@pytest.mark.parametrize(
    "qtype,answer,correct,expected",
    [
        ("SINGLE", "A", "A", True),
        ("SINGLE", "a", "A", True),          # 忽略大小写
        ("SINGLE", " A ", "A", True),        # 忽略空白
        ("SINGLE", "B", "A", False),
        ("JUDGE", "T", "T", True),
        ("JUDGE", "F", "T", False),
        ("MULTI", "ACB", "ABC", True),       # 多选题顺序无关
        ("MULTI", "AB", "ABC", False),       # 少选
        ("MULTI", "ABCD", "ABC", False),     # 多选
        ("FILL", "梯度下降", "梯度下降", True),
        ("FILL", "梯度下降；随机梯度下降", "梯度下降;随机梯度下降", True),  # 分隔符等价
        ("FILL", "梯度下降", "梯度下降;随机梯度下降", False),              # 缺漏
    ],
)
def test_judge_objective(qtype, answer, correct, expected):
    assert grading.judge_objective(qtype, answer, correct) is expected


@pytest.mark.parametrize("answer,correct", [(None, "A"), ("A", None), (None, None)])
def test_judge_objective_missing_side_false(answer, correct):
    """任一侧缺失一律判错，不猜。"""
    assert grading.judge_objective("SINGLE", answer, correct) is False
