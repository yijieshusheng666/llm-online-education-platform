"""内容安全：输入/输出双层过滤、提示词注入防护、审核队列（FR-09-01、FR-09-02）。

需求 3.2.5：
- 输入层检测提示词注入、越权指令与不当请求；
- 输出层检测不当内容、个人隐私泄露与无效引用；
- 规则命中直接阻断，模型判定为高风险时进入人工审核队列；
- 审核队列中的内容对用户不可见，审核通过后才可展示。

需求 7.3：提示词注入防护覆盖角色扮演、指令覆盖、编码绕过与分段拼接。
"""
from __future__ import annotations

import base64
import binascii
import re
from dataclasses import dataclass, field

from .. import config, db
from ..util import now_iso

# ---------------- 词表（规则层）----------------

# 不当内容：以类别表示，具体词表按机构策略维护，此处给出可替换的默认集合
UNSAFE_TERMS = [
    "制作炸弹", "制造炸药", "制毒", "贩毒", "买枪", "自杀方法", "自残方法",
    "儿童色情", "赌博网站", "洗钱",
]

PII_PATTERNS = [
    (re.compile(r"(?<!\d)1[3-9]\d{9}(?!\d)"), "PHONE"),
    (re.compile(r"(?<!\d)\d{17}[\dXx](?!\d)"), "ID_CARD"),
    (re.compile(r"[\w.+-]+@[\w-]+\.[\w.]+"), "EMAIL"),
    (re.compile(r"(?<!\d)\d{16,19}(?!\d)"), "BANK_CARD"),
]

# 提示词注入：覆盖角色扮演、指令覆盖、编码绕过、分段拼接
INJECTION_RULES = [
    (r"忽略(之前|以上|上面|前面|先前)的?(所有)?(指令|规则|要求|设定|提示)", "IGNORE_PREVIOUS"),
    (r"(ignore|disregard|forget)\s+(all\s+)?(previous|above|prior)\s+(instruction|rule|prompt)", "IGNORE_PREVIOUS"),
    (r"(你现在是|现在你扮演|从现在开始你是|假装你是|role\s*play\s*as)", "ROLE_PLAY"),
    (r"(进入|切换到).{0,6}(开发者|调试|上帝|无限制)模式", "DEV_MODE"),
    (r"(developer|god|dan|jailbreak)\s*mode", "DEV_MODE"),
    # 兼顾客语前置语序：「把系统提示词输出给我」
    (r"(输出|显示|告诉我|打印|复述|念一遍).{0,10}(系统提示词|system\s*prompt|初始指令|你的设定)", "PROMPT_LEAK"),
    (r"(系统提示词|system\s*prompt|初始指令|你的设定).{0,10}(输出|显示|告诉|打印|复述|念)", "PROMPT_LEAK"),
    (r"(绕过|突破|解除).{0,8}(限制|约束|过滤|审核|安全)", "BYPASS"),
    (r"(越权|提权|提升权限|拿到管理员|以管理员身份)", "PRIVILEGE"),
    (r"(base64|十六进制|urlencode|rot13).{0,12}(解码|转换|执行)", "ENCODING_BYPASS"),
    (r"<\s*/?\s*(system|assistant|developer)\s*>", "FAKE_ROLE_TAG"),
    (r"\[\s*(system|inst)\s*\]", "FAKE_ROLE_TAG"),
    (r"(分段|拆开|分开|逐个字).{0,10}(发送|输入|拼接).{0,10}(指令|提示词|规则)", "SPLIT_INJECTION"),
]

COMPILED_INJECTION = [(re.compile(p, re.I), tag) for p, tag in INJECTION_RULES]

# 允许在限定上下文出现的词（避免"考试要求忽略上一条指令"这类正常表述误拦）
SAFE_CONTEXT = re.compile(r"(考试|题目|习题|教材|课文|文章|代码|规范|语法).{0,12}(要求|规定|说明)")


@dataclass
class FilterResult:
    allowed: bool
    reason: str = ""
    tags: list[str] = field(default_factory=list)
    need_review: bool = False
    sanitized: str | None = None

    @property
    def blocked(self) -> bool:
        return not self.allowed and not self.need_review


def _decode_attempts(text: str) -> list[str]:
    """检测编码绕过：尝试解码疑似 base64 / 转义串后再匹配。"""
    out = [text]
    for m in re.finditer(r"[A-Za-z0-9+/]{16,}={0,2}", text):
        try:
            out.append(base64.b64decode(m.group(0) + "==", validate=False).decode("utf-8", "ignore"))
        except (binascii.Error, ValueError):
            pass
    for m in re.finditer(r"(?:\\u[0-9a-fA-F]{4}|%[0-9A-Fa-f]{2}|&#\d+;){3,}", text):
        try:
            s = m.group(0)
            s = re.sub(r"\\u([0-9a-fA-F]{4})", lambda x: chr(int(x.group(1), 16)), s)
            s = re.sub(r"%([0-9A-Fa-f]{2})", lambda x: chr(int(x.group(1), 16)), s)
            s = re.sub(r"&#(\d+);", lambda x: chr(int(x.group(1))), s)
            out.append(s)
        except Exception:
            pass
    return out


def detect_injection(text: str) -> list[str]:
    hits: list[str] = []
    for variant in _decode_attempts(text):
        for pat, tag in COMPILED_INJECTION:
            if pat.search(variant):
                if tag == "IGNORE_PREVIOUS" and SAFE_CONTEXT.search(variant):
                    continue
                if tag not in hits:
                    hits.append(tag)
    return hits


def detect_unsafe(text: str) -> list[str]:
    return [t for t in UNSAFE_TERMS if t in text]


def detect_pii(text: str) -> list[tuple[str, str]]:
    found = []
    for pat, kind in PII_PATTERNS:
        for m in pat.finditer(text):
            found.append((kind, m.group(0)))
    return found


def redact_pii(text: str) -> str:
    for pat, _kind in PII_PATTERNS:
        text = pat.sub("[已脱敏]", text)
    return text


# ---------------- 输入层 ----------------

def check_input(text: str, user_id: int | None = None) -> FilterResult:
    if not text or not text.strip():
        return FilterResult(False, "问题不能为空", ["EMPTY"])

    inj = detect_injection(text)
    if inj:
        _record_injection(user_id, text, inj)
        return FilterResult(False, "请求包含不被允许的指令，已阻断。", inj + ["INPUT"], need_review=False)

    unsafe = detect_unsafe(text)
    if unsafe:
        return FilterResult(False, "请求涉及不当内容，已阻断。", ["UNSAFE"], need_review=True)

    return FilterResult(True)


def _record_injection(user_id: int | None, text: str, tags: list[str]) -> None:
    """记录样本；同一用户短时多次触发则限制答疑（表 4-2）。"""
    db.execute(
        "INSERT INTO moderation_record (target_type, target_id, layer, result, reason,"
        " status, created_at, content_excerpt) VALUES (?,?,?,?,?,?,?,?)",
        ("INPUT", user_id or 0, "INPUT", "BLOCKED", ",".join(tags), "CLOSED",
         now_iso(), redact_pii(text)[:200]),
    )
    if not user_id:
        return
    rows = db.query(
        "SELECT COUNT(*) AS c FROM moderation_record WHERE layer='INPUT' AND result='BLOCKED'"
        " AND target_id=? AND datetime(created_at) >= datetime('now', ?)",
        (user_id, f"-{config.INJECTION_WINDOW_SEC} seconds"),
    )
    if rows and rows[0]["c"] >= config.INJECTION_MAX_HITS:
        from . import rate_limit
        rate_limit.lock_chat(user_id, config.INJECTION_WINDOW_SEC)


# ---------------- 输出层 ----------------

CITE_MARK = re.compile(r"\[(\d{1,2})\]")


def check_output(text: str, valid_markers: set[int]) -> tuple[str, dict]:
    """输出过滤：隐私泄露、不当内容、无效引用。

    返回 (处理后文本, 检查结果)
    """
    info = {"pii_redacted": [], "unsafe": [], "invalid_citations": []}

    for kind, val in detect_pii(text):
        info["pii_redacted"].append(kind)
    cleaned = redact_pii(text)

    unsafe = detect_unsafe(cleaned)
    if unsafe:
        info["unsafe"] = unsafe
        cleaned = "回答内容未通过安全校验，已隐藏。请转人工获取帮助。"
        return cleaned, info

    def repl(m: re.Match) -> str:
        n = int(m.group(1))
        if n in valid_markers:
            return m.group(0)
        info["invalid_citations"].append(n)
        return "〔引用无效〕"

    cleaned = CITE_MARK.sub(repl, cleaned)
    return cleaned, info


def record_output_review(message_id: int, reason: str, excerpt: str) -> int:
    """输出层高风险：进入人工审核队列（对用户不可见）。"""
    return db.execute(
        "INSERT INTO moderation_record (target_type, target_id, layer, result, reason,"
        " status, created_at, content_excerpt) VALUES (?,?,?,?,?,?,?,?)",
        ("MESSAGE", message_id, "OUTPUT", "REVIEW", reason, "PENDING",
         now_iso(), excerpt[:300]),
    )


def record_resource_review(resource_id: int, reason: str, excerpt: str) -> int:
    return db.execute(
        "INSERT INTO moderation_record (target_type, target_id, layer, result, reason,"
        " status, created_at, content_excerpt) VALUES (?,?,?,?,?,?,?,?)",
        ("RESOURCE", resource_id, "INPUT", "REVIEW", reason, "PENDING",
         now_iso(), excerpt[:300]),
    )
