"""全局配置。

所有可调参数集中在此，支持环境变量覆盖；提示词、检索参数、过滤规则按
需求文档 7.5「可维护性」要求以配置形式管理。
"""
from __future__ import annotations

import os
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent.parent
VAR_DIR = Path(os.getenv("EDU_VAR_DIR", BASE_DIR / "var"))
DB_PATH = Path(os.getenv("EDU_DB_PATH", VAR_DIR / "edu.db"))
UPLOAD_DIR = VAR_DIR / "uploads"
INDEX_DIR = VAR_DIR / "index"
SECRET_KEY_FILE = VAR_DIR / "secret.key"

# ---- 鉴权 ----
TOKEN_TTL_SECONDS = int(os.getenv("EDU_TOKEN_TTL", 8 * 3600))

# ---- 知识库 / 检索（需求 3.2.1、表 7-1）----
CHUNK_MIN_CHARS = 300
CHUNK_MAX_CHARS = 500
CHUNK_OVERLAP_RATIO = 0.1
RETRIEVE_TOP_N = 8              # 默认返回八个片段
RETRIEVE_CANDIDATES = 40        # 关键词召回候选数
SIM_THRESHOLD = float(os.getenv("EDU_SIM_THRESHOLD", 0.12))
MIN_COVERAGE = float(os.getenv("EDU_MIN_COVERAGE", 0.30))  # 查询词 IDF 加权覆盖率下限
VECTOR_DIM = 512
INDEX_RETAIN_DAYS = 30          # 旧索引保留三十天
MAX_CHUNKS_PER_PAGE = 2         # 多样性约束：同一页片段上限

# ---- 答疑 ----
HISTORY_TURNS = 6               # 保留最近若干轮
MAX_QUESTION_CHARS = 1000
INJECTION_WINDOW_SEC = 600
INJECTION_MAX_HITS = 3          # 同一用户短时多次触发则限制答疑
STREAM_TIMEOUT_SEC = 15         # 生成超过十五秒未完成即截断

# ---- 模型适配 ----
# offline: 无外部依赖的确定性生成器（仅用于本地验证与验收演示）
LLM_PROVIDER = os.getenv("EDU_LLM_PROVIDER", "offline")
LLM_FALLBACK_PROVIDER = os.getenv("EDU_LLM_FALLBACK_PROVIDER", "offline")
LLM_TIMEOUT_SEC = float(os.getenv("EDU_LLM_TIMEOUT", 20))
LLM_PRIMARY_MODEL = os.getenv("EDU_LLM_MODEL", "glm-4.5-flash")
LLM_FALLBACK_MODEL = os.getenv("EDU_LLM_FALLBACK_MODEL", "glm-4.5-air")

# 成本估算（元 / 千 token），仅用于 FR-10-01 统计
COST_PER_1K_PROMPT = float(os.getenv("EDU_COST_PROMPT", 0.0005))
COST_PER_1K_COMPLETION = float(os.getenv("EDU_COST_COMPLETION", 0.0015))

# ---- 掌握度计算参数（可配置、可版本化，需求 3.2.4）----
MASTERY_DEFAULT_PARAMS = {
    "difficulty_weights": {"1": 1.0, "2": 1.2, "3": 1.5, "4": 1.8, "5": 2.0},
    "half_life_days": 14.0,
    "scale_k": 2.0,
    "window_attempts": 50,
}

# ---- 数据保留 ----
CONVERSATION_RETAIN_DAYS = 180
PII_DELETE_WORKDAYS = 15


def ensure_dirs() -> None:
    for d in (VAR_DIR, UPLOAD_DIR, INDEX_DIR):
        d.mkdir(parents=True, exist_ok=True)
