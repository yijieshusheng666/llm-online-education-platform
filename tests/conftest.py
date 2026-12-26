"""pytest 公共夹具。

需求 7.5「可维护性」要求关键链路有单元测试，且引用校验、分值校验、
掌握度计算三类逻辑必须覆盖边界条件。三个测试文件分别对应：

- tests/test_citation.py            引用校验（输出层）
- tests/test_grading_validation.py  分值校验（预批改结构校验）
- tests/test_mastery.py             掌握度计算（规则确定且可复现）

每个用例使用独立的临时数据库，避免污染 var/edu.db。
"""
from __future__ import annotations

import os
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

# 必须在导入 app 包之前设置，config 在导入时即读取环境变量
_TEST_DIR = tempfile.TemporaryDirectory(prefix="edu-test-")
_TMP_DIR = Path(_TEST_DIR.name)
os.environ["EDU_VAR_DIR"] = str(_TMP_DIR)
os.environ["EDU_DB_PATH"] = str(_TMP_DIR / "edu_test.db")

import pytest  # noqa: E402

from app import db  # noqa: E402
from app.util import now_iso  # noqa: E402


@pytest.fixture()
def clean_db():
    """每个用例一套干净的表结构。"""
    db.init_db(force=True)
    yield
    db._initialized = False


@pytest.fixture()
def seed_user(clean_db):
    """建一个可被外键引用的学员账号，返回其 id。"""

    def _make(account: str = "stu_test", role_mask: int = 1) -> int:
        return db.execute(
            "INSERT INTO app_user (org_id, account, role_mask, password_hash, created_at)"
            " VALUES (?,?,?,?,?)",
            (1, account, role_mask, "x", now_iso()),
        )

    return _make


@pytest.fixture()
def seed_course(clean_db):
    """建一门课程，返回课程 id。"""
    return db.execute(
        "INSERT INTO course (org_id, name, status, created_at) VALUES (?,?,?,?)",
        (1, "测试课程", "TEACHING", now_iso()),
    )


@pytest.fixture()
def seed_question(seed_course):
    """在指定课程下建一道题，按需绑定知识点与难度。"""

    def _make(knowledge_point_id: int | None = 1, difficulty: int = 3,
              score: float = 10.0, course_id: int | None = None) -> int:
        return db.execute(
            "INSERT INTO question (course_id, knowledge_point_id, seq, stem, qtype,"
            " answer, difficulty, score) VALUES (?,?,?,?,?,?,?,?)",
            (course_id or seed_course, knowledge_point_id, 1, "题干", "SINGLE",
             "A", difficulty, score),
        )

    return _make


@pytest.fixture()
def add_attempt(seed_user):
    """写入一条作答记录。"""

    def _make(user_id: int, question_id: int, is_correct: bool,
              attempted_at: str | None = None) -> int:
        return db.execute(
            "INSERT INTO attempt (user_id, question_id, source, answer_text, is_correct,"
            " score, attempted_at) VALUES (?,?,?,?,?,?,?)",
            (user_id, question_id, "PRACTICE", "A", 1 if is_correct else 0, None,
             attempted_at or now_iso()),
        )

    return _make
os.environ["EDU_LLM_PROVIDER"] = "offline"
os.environ["EDU_LLM_FALLBACK_PROVIDER"] = "offline"
