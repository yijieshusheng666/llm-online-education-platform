"""SQLite 数据访问层。

表结构依据需求文档表 6-1「核心数据表」。表 6-1 只列关键字段，并注明
"完整字段定义、索引与约束在数据库设计文档中给出"，因此这里按功能需要
补齐了同表内的支撑字段。文档未列出、但被 FR 明确引用到的实体（知识点、
题目、作答记录、反馈、转人工、模型调用日志、配置版本、幂等键、开课绑定）
单独建表，理由见 README「文档缺口处理」一节。
"""
from __future__ import annotations

import sqlite3
import threading
from contextlib import contextmanager
from contextvars import ContextVar
from typing import Any, Iterable, Iterator

from . import config

_init_lock = threading.Lock()
_initialized = False
_transaction = ContextVar[sqlite3.Connection | None]("transaction", default=None)

REPORT_DDL = """
CREATE TABLE IF NOT EXISTS report_snapshot (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    scope_type   TEXT    NOT NULL,
    scope_id     INTEGER NOT NULL,
    course_id    INTEGER NOT NULL DEFAULT 0,
    stat_date    TEXT    NOT NULL,
    content_json TEXT    NOT NULL,
    generated_at TEXT    NOT NULL,
    calc_version TEXT,
    UNIQUE (scope_type, scope_id, course_id, stat_date)
);
"""

DDL = """
PRAGMA journal_mode=WAL;
PRAGMA foreign_keys=ON;

-- 1 用户（表 6-1 app_user）
CREATE TABLE IF NOT EXISTS app_user (
    id                 INTEGER PRIMARY KEY AUTOINCREMENT,
    org_id             INTEGER NOT NULL,
    account            TEXT    NOT NULL UNIQUE,
    phone_enc          TEXT,
    role_mask          INTEGER NOT NULL,
    real_name_enc      TEXT,
    status             TEXT    NOT NULL DEFAULT 'ACTIVE',
    password_hash      TEXT    NOT NULL,
    guardian_confirmed INTEGER NOT NULL DEFAULT 0,
    created_at         TEXT    NOT NULL
);

-- 2 班级
CREATE TABLE IF NOT EXISTS class_group (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    org_id     INTEGER NOT NULL,
    name       TEXT    NOT NULL,
    grade      TEXT,
    teacher_id INTEGER,
    status     TEXT    NOT NULL DEFAULT 'ACTIVE'
);

-- 3 班级成员
CREATE TABLE IF NOT EXISTS class_member (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    class_id      INTEGER NOT NULL REFERENCES class_group(id),
    user_id       INTEGER NOT NULL REFERENCES app_user(id),
    role_in_class TEXT    NOT NULL DEFAULT 'STUDENT',
    joined_at     TEXT    NOT NULL,
    UNIQUE (class_id, user_id)
);

-- 4 课程
CREATE TABLE IF NOT EXISTS course (
    id        INTEGER PRIMARY KEY AUTOINCREMENT,
    org_id    INTEGER NOT NULL,
    name      TEXT    NOT NULL,
    subject   TEXT,
    cover_url TEXT,
    status    TEXT    NOT NULL DEFAULT 'COURSE_DRAFT',
    owner_id  INTEGER,
    created_at TEXT   NOT NULL
);

-- 5 章节（parent_id 为空即章，非空即小节）
CREATE TABLE IF NOT EXISTS chapter (
    id        INTEGER PRIMARY KEY AUTOINCREMENT,
    course_id INTEGER NOT NULL REFERENCES course(id),
    parent_id INTEGER REFERENCES chapter(id),
    title     TEXT    NOT NULL,
    seq       INTEGER NOT NULL DEFAULT 0,
    visible   INTEGER NOT NULL DEFAULT 1
);

-- 6 资源
CREATE TABLE IF NOT EXISTS resource (
    id             INTEGER PRIMARY KEY AUTOINCREMENT,
    chapter_id     INTEGER NOT NULL REFERENCES chapter(id),
    type           TEXT    NOT NULL,
    title          TEXT    NOT NULL,
    file_path      TEXT,
    version        INTEGER NOT NULL DEFAULT 1,
    parse_status   TEXT    NOT NULL DEFAULT 'PENDING',
    copyright_note TEXT,
    parse_note     TEXT,
    page_count     INTEGER NOT NULL DEFAULT 0,
    uploaded_by    INTEGER,
    created_at     TEXT    NOT NULL
);

-- 7 资源片段
CREATE TABLE IF NOT EXISTS resource_chunk (
    id             INTEGER PRIMARY KEY AUTOINCREMENT,
    resource_id    INTEGER NOT NULL REFERENCES resource(id),
    seq            INTEGER NOT NULL,
    content        TEXT    NOT NULL,
    page_no        INTEGER NOT NULL DEFAULT 1,
    section_path   TEXT,
    token_count    INTEGER NOT NULL DEFAULT 0,
    version        INTEGER NOT NULL DEFAULT 1,
    vector_ref     TEXT,
    low_confidence INTEGER NOT NULL DEFAULT 0
);

-- 8 知识库索引
CREATE TABLE IF NOT EXISTS kb_index (
    id               INTEGER PRIMARY KEY AUTOINCREMENT,
    course_id        INTEGER NOT NULL REFERENCES course(id),
    resource_version INTEGER NOT NULL DEFAULT 1,
    index_version    INTEGER NOT NULL DEFAULT 1,
    vector_ref       TEXT,
    built_at         TEXT    NOT NULL,
    status           TEXT    NOT NULL DEFAULT 'BUILDING',
    chunk_count      INTEGER NOT NULL DEFAULT 0,
    selfcheck        TEXT
);

-- 9 会话
CREATE TABLE IF NOT EXISTS conversation (
    id             INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id        INTEGER NOT NULL REFERENCES app_user(id),
    course_id      INTEGER NOT NULL REFERENCES course(id),
    title          TEXT,
    created_at     TEXT    NOT NULL,
    last_active_at TEXT    NOT NULL,
    deleted_at     TEXT
);

-- 10 消息
CREATE TABLE IF NOT EXISTS message (
    id             INTEGER PRIMARY KEY AUTOINCREMENT,
    conversation_id INTEGER NOT NULL REFERENCES conversation(id),
    role           TEXT    NOT NULL,
    content        TEXT    NOT NULL,
    model_name     TEXT,
    prompt_version TEXT,
    token_usage    INTEGER NOT NULL DEFAULT 0,
    created_at     TEXT    NOT NULL,
    intent         TEXT,
    answer_mode    TEXT,
    refused        INTEGER NOT NULL DEFAULT 0,
    incomplete     INTEGER NOT NULL DEFAULT 0,
    handoff_id     INTEGER,
    unverified     INTEGER NOT NULL DEFAULT 0,
    latency_ms     INTEGER
);

-- 11 引用
CREATE TABLE IF NOT EXISTS citation (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    message_id  INTEGER NOT NULL REFERENCES message(id),
    chunk_id    INTEGER,
    resource_id INTEGER,
    page_no     INTEGER,
    valid_flag  INTEGER NOT NULL DEFAULT 1,
    marker      INTEGER,
    excerpt     TEXT
);

-- 12 作业
CREATE TABLE IF NOT EXISTS assignment (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    course_id       INTEGER NOT NULL REFERENCES course(id),
    class_id        INTEGER NOT NULL REFERENCES class_group(id),
    title           TEXT    NOT NULL,
    type            TEXT    NOT NULL DEFAULT 'HOMEWORK',
    rubric_json     TEXT,
    due_at          TEXT,
    status          TEXT    NOT NULL DEFAULT 'ASSIGNED',
    created_by      INTEGER,
    created_at      TEXT    NOT NULL,
    total_score     REAL    NOT NULL DEFAULT 100,
    submit_mode     TEXT    NOT NULL DEFAULT 'TEXT',
    allow_late      INTEGER NOT NULL DEFAULT 1,
    ai_locked       INTEGER NOT NULL DEFAULT 0
);

-- 13 提交
CREATE TABLE IF NOT EXISTS submission (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    assignment_id   INTEGER NOT NULL REFERENCES assignment(id),
    user_id         INTEGER NOT NULL REFERENCES app_user(id),
    content         TEXT,
    file_path       TEXT,
    submitted_at    TEXT,
    status          TEXT    NOT NULL DEFAULT 'DRAFT',
    idempotency_key TEXT,
    is_draft        INTEGER NOT NULL DEFAULT 1,
    late            INTEGER NOT NULL DEFAULT 0,
    UNIQUE (assignment_id, user_id)
);

-- 14 批改结果
CREATE TABLE IF NOT EXISTS grading_result (
    id               INTEGER PRIMARY KEY AUTOINCREMENT,
    submission_id    INTEGER NOT NULL REFERENCES submission(id),
    item_scores_json TEXT,
    total_score      REAL,
    comment          TEXT,
    ai_raw_json      TEXT,
    reviewer_id      INTEGER,
    reviewed_at      TEXT,
    published        INTEGER NOT NULL DEFAULT 0,
    review_diff_json TEXT,
    precheck_status  TEXT,
    precheck_at      TEXT,
    precheck_model   TEXT,
    ai_comment       TEXT,
    ai_total_score   REAL,
    review_source    TEXT,
    published_at     TEXT,
    UNIQUE (submission_id)
);

-- 15 错题
CREATE TABLE IF NOT EXISTS mistake (
    id                  INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id             INTEGER NOT NULL REFERENCES app_user(id),
    question_id         INTEGER NOT NULL,
    wrong_answer        TEXT,
    error_at            TEXT    NOT NULL,
    mastered_flag       INTEGER NOT NULL DEFAULT 0,
    consecutive_correct INTEGER NOT NULL DEFAULT 0,
    UNIQUE (user_id, question_id)
);

-- 16 掌握度
CREATE TABLE IF NOT EXISTS mastery (
    id                 INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id            INTEGER NOT NULL REFERENCES app_user(id),
    knowledge_point_id INTEGER NOT NULL,
    score              REAL    NOT NULL,
    calc_version       TEXT    NOT NULL,
    stat_date          TEXT    NOT NULL,
    UNIQUE (user_id, knowledge_point_id, calc_version, stat_date)
);

-- 17 报告快照
""" + REPORT_DDL + """

-- 18 审核记录
CREATE TABLE IF NOT EXISTS moderation_record (
    id             INTEGER PRIMARY KEY AUTOINCREMENT,
    target_type    TEXT    NOT NULL,
    target_id      INTEGER NOT NULL,
    layer          TEXT    NOT NULL,
    result         TEXT    NOT NULL,
    reason         TEXT,
    handled_by     INTEGER,
    status         TEXT    NOT NULL DEFAULT 'PENDING',
    created_at     TEXT    NOT NULL,
    content_excerpt TEXT,
    decided_at     TEXT
);

-- 19 审计日志
CREATE TABLE IF NOT EXISTS audit_log (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id     INTEGER,
    action      TEXT    NOT NULL,
    target_type TEXT,
    target_id   INTEGER,
    ip          TEXT,
    created_at  TEXT    NOT NULL,
    detail      TEXT,
    result      TEXT NOT NULL DEFAULT 'OK'
);

-- === 支撑表（文档 FR 明确引用、表 6-1 未列出）===

CREATE TABLE IF NOT EXISTS knowledge_point (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    course_id  INTEGER NOT NULL REFERENCES course(id),
    chapter_id INTEGER REFERENCES chapter(id),
    name       TEXT    NOT NULL,
    seq        INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS question (
    id                 INTEGER PRIMARY KEY AUTOINCREMENT,
    course_id          INTEGER NOT NULL REFERENCES course(id),
    chapter_id         INTEGER REFERENCES chapter(id),
    assignment_id      INTEGER REFERENCES assignment(id),
    knowledge_point_id INTEGER,
    seq                INTEGER NOT NULL DEFAULT 1,
    stem               TEXT    NOT NULL,
    qtype              TEXT    NOT NULL DEFAULT 'SINGLE',
    options_json       TEXT,
    answer             TEXT,
    difficulty         INTEGER NOT NULL DEFAULT 3,
    score              REAL    NOT NULL DEFAULT 10
);

CREATE TABLE IF NOT EXISTS attempt (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id       INTEGER NOT NULL REFERENCES app_user(id),
    question_id   INTEGER NOT NULL,
    source        TEXT    NOT NULL DEFAULT 'PRACTICE',
    submission_id INTEGER,
    answer_text   TEXT,
    is_correct    INTEGER,
    score         REAL,
    attempted_at  TEXT    NOT NULL
);

CREATE TABLE IF NOT EXISTS feedback (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    message_id INTEGER NOT NULL REFERENCES message(id),
    user_id    INTEGER NOT NULL REFERENCES app_user(id),
    rating     TEXT    NOT NULL,
    reason     TEXT,
    created_at TEXT    NOT NULL
);

CREATE TABLE IF NOT EXISTS handoff (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    conversation_id INTEGER,
    message_id      INTEGER,
    course_id       INTEGER NOT NULL,
    user_id         INTEGER NOT NULL,
    question        TEXT    NOT NULL,
    status          TEXT    NOT NULL DEFAULT 'PENDING',
    answer          TEXT,
    handled_by      INTEGER,
    created_at      TEXT    NOT NULL,
    resolved_at     TEXT,
    faq_flag        INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS model_call_log (
    id                INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id           INTEGER,
    course_id         INTEGER,
    scene             TEXT    NOT NULL,
    provider          TEXT,
    model             TEXT,
    prompt_version    TEXT,
    prompt_tokens     INTEGER NOT NULL DEFAULT 0,
    completion_tokens INTEGER NOT NULL DEFAULT 0,
    latency_ms        INTEGER NOT NULL DEFAULT 0,
    error_code        TEXT,
    created_at        TEXT    NOT NULL
);

CREATE TABLE IF NOT EXISTS config_item (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    key        TEXT    NOT NULL,
    value_json TEXT    NOT NULL,
    version    INTEGER NOT NULL DEFAULT 1,
    updated_by INTEGER,
    updated_at TEXT    NOT NULL
);

CREATE TABLE IF NOT EXISTS idempotency_key (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    scope         TEXT    NOT NULL,
    key           TEXT    NOT NULL,
    response_json TEXT    NOT NULL,
    created_at    TEXT    NOT NULL,
    UNIQUE (scope, key)
);

CREATE TABLE IF NOT EXISTS class_course (
    id        INTEGER PRIMARY KEY AUTOINCREMENT,
    class_id  INTEGER NOT NULL REFERENCES class_group(id),
    course_id INTEGER NOT NULL REFERENCES course(id),
    bound_at  TEXT    NOT NULL,
    UNIQUE (class_id, course_id)
);

CREATE TABLE IF NOT EXISTS learning_progress (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id      INTEGER NOT NULL REFERENCES app_user(id),
    resource_id  INTEGER NOT NULL REFERENCES resource(id),
    percent      REAL    NOT NULL DEFAULT 0,
    stay_seconds INTEGER NOT NULL DEFAULT 0,
    updated_at   TEXT    NOT NULL,
    UNIQUE (user_id, resource_id)
);

CREATE TABLE IF NOT EXISTS discussion_post (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    class_id   INTEGER NOT NULL REFERENCES class_group(id),
    course_id  INTEGER,
    user_id    INTEGER NOT NULL REFERENCES app_user(id),
    parent_id  INTEGER REFERENCES discussion_post(id),
    content    TEXT    NOT NULL,
    pinned     INTEGER NOT NULL DEFAULT 0,
    answered   INTEGER NOT NULL DEFAULT 0,
    status     TEXT    NOT NULL DEFAULT 'VISIBLE',
    created_at TEXT    NOT NULL
);

-- === 索引 ===
CREATE INDEX IF NOT EXISTS ix_chapter_course   ON chapter(course_id, parent_id, seq);
CREATE INDEX IF NOT EXISTS ix_resource_chapter ON resource(chapter_id, version);
CREATE INDEX IF NOT EXISTS ix_chunk_resource   ON resource_chunk(resource_id, seq);
CREATE INDEX IF NOT EXISTS ix_chunk_version    ON resource_chunk(resource_id, version);
CREATE INDEX IF NOT EXISTS ix_msg_conv         ON message(conversation_id, id);
CREATE INDEX IF NOT EXISTS ix_citation_msg     ON citation(message_id);
CREATE INDEX IF NOT EXISTS ix_submission_asg   ON submission(assignment_id);
CREATE INDEX IF NOT EXISTS ix_attempt_user     ON attempt(user_id, question_id, attempted_at);
CREATE INDEX IF NOT EXISTS ix_mastery_user     ON mastery(user_id, stat_date);
CREATE INDEX IF NOT EXISTS ix_audit_created    ON audit_log(created_at);
CREATE INDEX IF NOT EXISTS ix_mclog_created    ON model_call_log(created_at);
CREATE INDEX IF NOT EXISTS ix_mod_status       ON moderation_record(status, created_at);
"""


def connect() -> sqlite3.Connection:
    config.ensure_dirs()
    conn = sqlite3.connect(str(config.DB_PATH), timeout=30, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys=ON")
    return conn


@contextmanager
def db() -> Iterator[sqlite3.Connection]:
    active = _transaction.get()
    if active is not None:
        yield active
        return
    conn = connect()
    try:
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


@contextmanager
def transaction() -> Iterator[sqlite3.Connection]:
    """在同一同步调用中复用连接，避免读写之间被并发更新打断。"""
    ready()
    with db() as conn:
        if _transaction.get() is not None:
            yield conn
            return
        conn.execute("BEGIN IMMEDIATE")
        token = _transaction.set(conn)
        try:
            yield conn
        finally:
            _transaction.reset(token)


def init_db(force: bool = False) -> None:
    global _initialized
    with _init_lock:
        config.ensure_dirs()
        if force and config.DB_PATH.exists():
            config.DB_PATH.unlink()
        conn = connect()
        try:
            conn.executescript(DDL)
            # 老版本同一天只有一份汇总快照。保留原 ID 和内容，0 表示全部课程。
            conn.execute("BEGIN IMMEDIATE")
            if "course_id" not in {r["name"] for r in conn.execute("PRAGMA table_info(report_snapshot)")}:
                conn.execute("ALTER TABLE report_snapshot RENAME TO report_snapshot_legacy")
                conn.execute(REPORT_DDL)
                fields = "id, scope_type, scope_id, stat_date, content_json, generated_at, calc_version"
                conn.execute(f"INSERT INTO report_snapshot ({fields}) SELECT {fields} FROM report_snapshot_legacy")
                conn.execute("DROP TABLE report_snapshot_legacy")
            conn.commit()
        finally:
            conn.close()
        _initialized = True


def ready() -> None:
    if not _initialized:
        init_db()


# ---------- 便捷帮助 ----------

def query(sql: str, params: Iterable[Any] = ()) -> list[sqlite3.Row]:
    ready()
    with db() as conn:
        return conn.execute(sql, tuple(params)).fetchall()


def query_one(sql: str, params: Iterable[Any] = ()) -> sqlite3.Row | None:
    rows = query(sql, params)
    return rows[0] if rows else None


def execute(sql: str, params: Iterable[Any] = ()) -> int:
    ready()
    with db() as conn:
        cur = conn.execute(sql, tuple(params))
        return cur.lastrowid


def execute_rowcount(sql: str, params: Iterable[Any] = ()) -> int:
    ready()
    with db() as conn:
        return conn.execute(sql, tuple(params)).rowcount
