"""智能答疑编排（FR-04-01~05）。

流程严格按需求 3.2.2、表 4-2：
1. 输入安全检查 → 2. 意图识别 → 3. 检索（前置，未命中不调模型）
→ 4. 提示词组装（片段编号注入）→ 5. 流式生成 → 6. 引用校验与输出过滤
→ 7. 落库（消息、引用、模型调用日志）

意图识别区分：概念提问 / 习题求解 / 成绩查询 / 闲聊。
习题求解进入引导模式（FR-04-03）；成绩查询与闲聊不进入生成。
"""
from __future__ import annotations

import re
import time
from dataclasses import dataclass, field
from typing import Iterator

from .. import config, db
from ..util import now_iso
from . import moderation, prompts, rate_limit
from .knowledge import RetrievedChunk, relevant, search
from .llm import gateway
from .llm.base import ChatMessage, LLMRequest

INTENT_CONCEPT = "CONCEPT"
INTENT_EXERCISE = "EXERCISE"
INTENT_SCORE = "SCORE"
INTENT_CHITCHAT = "CHITCHAT"

EXERCISE_HINTS = [
    "求", "计算", "解", "证明", "答案", "怎么做", "怎么求", "步骤", "结果是多少",
    "等于多少", "选哪个", "哪个选项", "解题",
]
EXERCISE_PAT = re.compile(
    r"(答案是什么|正确答案|选什么|哪个选项|求.{0,20}(值|解|导|积)|计算.{0,20}|"
    r"证明.{0,30}|解方程|求解|怎么做这道|这道题)",
)
SCORE_HINTS = ["我的成绩", "得分多少", "考了多少", "分数是多少", "我的分数", "批改结果", "成绩单"]
CHITCHAT_PAT = re.compile(r"^(你好|在吗|hi|hello|谢谢|再见|早上好|晚上好|嗨)$", re.I)


def detect_intent(text: str) -> str:
    q = text.strip()
    if CHITCHAT_PAT.match(q) or (len(q) <= 8 and not re.search(r"[？?]", q)):
        if any(h in q for h in SCORE_HINTS):
            return INTENT_SCORE
        if len(q) <= 8 and CHITCHAT_PAT.match(q):
            return INTENT_CHITCHAT
    if any(h in q for h in SCORE_HINTS):
        return INTENT_SCORE
    if EXERCISE_PAT.search(q) or any(h in q for h in EXERCISE_HINTS):
        return INTENT_EXERCISE
    if re.search(r"(是什么|什么是|为什么|怎么理解|区别|含义|概念|原理|作用|特点)", q):
        return INTENT_CONCEPT
    if CHITCHAT_PAT.match(q):
        return INTENT_CHITCHAT
    return INTENT_CONCEPT


@dataclass
class AnswerPlan:
    mode: str                    # answer / guide / refuse / handoff / fail
    intent: str
    chunks: list[RetrievedChunk] = field(default_factory=list)
    reason: str = ""
    degraded: bool = False
    prompt_version: str = ""


PENDING_NOTICE = "本次回答未通过内容校验，已转入人工审核，审核通过后再展示。"

# 同时兼容旧库中仅通过审核记录标识的待审、驳回消息。
VISIBLE_MESSAGE = """unverified=0 AND NOT EXISTS (
    SELECT 1 FROM moderation_record mr WHERE mr.target_type='MESSAGE'
    AND mr.target_id=message.id AND mr.status!='APPROVED'
)"""


def _history_text(conversation_id: int, limit_turns: int) -> tuple[str, str]:
    """返回 (用于提示词的最近对话文本, 压缩摘要)。"""
    rows = db.query(
        f"SELECT role, content FROM message WHERE conversation_id=? AND role IN ('user','assistant') AND {VISIBLE_MESSAGE}"
        " ORDER BY id DESC LIMIT ?",
        (conversation_id, limit_turns * 2),
    )
    rows = list(reversed(rows))
    lines = []
    for r in rows:
        who = "学生" if r["role"] == "user" else "助教"
        lines.append(f"{who}：{r['content'][:200]}")
    return "\n".join(lines), ""


def summarize_history(conversation_id: int) -> str:
    """超出窗口的历史消息以摘要形式压缩（需求 3.2.2）。"""
    rows = db.query(
        "SELECT content FROM (SELECT id, role, content FROM message"
        f" WHERE conversation_id=? AND role IN ('user','assistant') AND {VISIBLE_MESSAGE}"
        " ORDER BY id DESC LIMIT -1 OFFSET ?) WHERE role='user' ORDER BY id",
        (conversation_id, config.HISTORY_TURNS * 2),
    )
    text = "\n".join(r["content"] for r in rows)
    if not text:
        return ""
    built = prompts.build_summary_prompt(text[:2000])
    req = LLMRequest(messages=[ChatMessage("system", built.system),
                               ChatMessage("user", built.user)], scene="summary", max_tokens=200)
    res = gateway().complete(req)
    return res.text.strip()[:200] if res.text else ""


def plan(course_id: int, question: str) -> AnswerPlan:
    intent = detect_intent(question)

    if intent == INTENT_CHITCHAT:
        return AnswerPlan(mode="chitchat", intent=intent)
    if intent == INTENT_SCORE:
        return AnswerPlan(mode="refuse", intent=intent,
                          reason="成绩查询请到「我的学情」或作业详情页查看，答疑只回答课程内容问题。")

    chunks = search(course_id, question, top_n=config.RETRIEVE_TOP_N)
    # 检索为空或最高相似度低于阈值时不进入生成（需求 3.2.1）
    ok, why = relevant(question, chunks)
    if not ok:
        return AnswerPlan(mode="handoff", intent=intent, chunks=[],
                          reason=f"课程材料中未找到相关内容（{why}）")

    mode = "guide" if intent == INTENT_EXERCISE else "answer"
    return AnswerPlan(mode=mode, intent=intent, chunks=chunks)


def ensure_conversation(user_id: int, course_id: int, conversation_id: int | None,
                        title_hint: str) -> int:
    if conversation_id:
        row = db.query_one(
            "SELECT * FROM conversation WHERE id=? AND user_id=? AND course_id=? AND deleted_at IS NULL",
            (conversation_id, user_id, course_id),
        )
        if not row:
            raise PermissionError("会话不存在或无权访问")
        db.execute_rowcount("UPDATE conversation SET last_active_at=? WHERE id=?",
                            (now_iso(), conversation_id))
        return conversation_id
    title = re.sub(r"\s+", " ", title_hint).strip()[:24] or "新会话"
    return db.execute(
        "INSERT INTO conversation (user_id, course_id, title, created_at, last_active_at)"
        " VALUES (?,?,?,?,?)",
        (user_id, course_id, title, now_iso(), now_iso()),
    )


def _store_message(conversation_id: int, role: str, content: str, **kw) -> int:
    cols = ["conversation_id", "role", "content"]
    vals: list = [conversation_id, role, content]
    for k, v in kw.items():
        cols.append(k)
        vals.append(v)
    sql = f"INSERT INTO message ({','.join(cols)}, created_at) VALUES ({','.join('?' * len(cols))}, ?)"
    return db.execute(sql, (*vals, now_iso()))


def _log_citations(message_id: int, chunks: list[RetrievedChunk],
                   referenced: set[int]) -> None:
    for i, c in enumerate(chunks, start=1):
        db.execute(
            "INSERT INTO citation (message_id, chunk_id, resource_id, page_no, valid_flag,"
            " marker, excerpt) VALUES (?,?,?,?,?,?,?)",
            (message_id, c.chunk_id, c.resource_id, c.page_no,
             1 if i in referenced else 0, i, moderation.redact_pii(c.content)[:120]),
        )


def create_handoff(user_id: int, course_id: int, conversation_id: int, message_id: int,
                   question: str) -> int:
    return db.execute(
        "INSERT INTO handoff (conversation_id, message_id, course_id, user_id, question,"
        " status, created_at) VALUES (?,?,?,?,?,?,?)",
        (conversation_id, message_id, course_id, user_id, question, "PENDING", now_iso()),
    )


SSE_EVENTS = ("delta", "citation", "done", "error")


def stream_answer(principal, course_id: int, question: str,
                  conversation_id: int | None = None,
                  client_latency_probe: bool = False) -> Iterator[tuple[str, dict]]:
    """产出 (event, data) 元组，由路由层编码为 SSE。"""
    t_start = time.perf_counter()

    # 限流：短时多次注入触发后限制答疑
    locked, left = rate_limit.is_locked(principal.user_id)
    if locked:
        yield "error", {"code": "CHAT_LOCKED", "message": f"答疑已被临时限制，请 {left} 秒后再试。"}
        return

    gate = moderation.check_input(question, principal.user_id)
    if not gate.allowed:
        db.execute(
            "INSERT INTO audit_log (user_id, action, target_type, target_id, ip, created_at, detail, result)"
            " VALUES (?,?,?,?,?,?,?,?)",
            (principal.user_id, "CHAT_BLOCKED", "COURSE", course_id, None, now_iso(),
             gate.reason, "DENIED"),
        )
        yield "error", {"code": "INPUT_BLOCKED", "message": gate.reason, "tags": gate.tags}
        return

    history, summary = "", ""
    p = plan(course_id, question)
    if p.mode in ("answer", "guide") and conversation_id:
        history, _ = _history_text(conversation_id, config.HISTORY_TURNS)
        summary = summarize_history(conversation_id)
    # 被拦截的输入不进入后续提示词，当前问题也不重复出现在历史中。
    _store_message(conversation_id, "user", question, intent=p.intent)

    if p.mode == "chitchat":
        text = "我是课程助教，只回答与课程材料相关的问题。你可以在下面输入具体问题，例如某个概念的定义、公式怎么用，或者某道题的思路。"
        msg_id = _store_message(conversation_id or 0, "assistant", text, model_name="rule",
                                prompt_version="rule-v1", intent=p.intent, answer_mode="chitchat")
        yield "delta", {"text": text}
        yield "done", {"message_id": msg_id, "mode": "chitchat", "citations": [],
                       "ai_generated": True, "label": "由 AI 生成，请核对引用"}
        return

    if p.mode == "refuse":
        msg_id = _store_message(conversation_id or 0, "assistant", p.reason, model_name="rule",
                                prompt_version="rule-v1", intent=p.intent,
                                answer_mode="refuse", refused=1)
        yield "delta", {"text": p.reason}
        yield "done", {"message_id": msg_id, "mode": "refuse", "citations": [],
                       "handoff_available": False,
                       "label": "由 AI 生成，请核对引用"}
        return

    if p.mode == "handoff":
        text = (
            "课程材料中未找到相关内容。\n\n"
            "原因：这个问题涉及的内容不在本课程已入库的材料范围内，我不能用课程之外的知识作答，"
            "以免给出与教材不一致的结论。\n\n"
            "可以尝试的方向：\n"
            "1. 换用课程里出现过的术语再问一次；\n"
            "2. 指明具体章节或小节，我可以只看那一部分；\n"
            "3. 转人工，由教师补充解答。"
        )
        msg_id = _store_message(conversation_id or 0, "assistant", text, model_name="rule",
                                prompt_version="rule-v1", intent=p.intent,
                                answer_mode="handoff", refused=1)
        handoff_id = create_handoff(principal.user_id, course_id, conversation_id or 0,
                                    msg_id, question)
        db.execute_rowcount("UPDATE message SET handoff_id=? WHERE id=?", (handoff_id, msg_id))
        yield "delta", {"text": text}
        yield "done", {"message_id": msg_id, "mode": "handoff", "citations": [],
                       "handoff_id": handoff_id, "handoff_available": True,
                       "label": "由 AI 生成，请核对引用"}
        return

    # ---- 进入生成 ----
    if summary:
        history = f"（更早对话摘要）{summary}\n" + history

    built = prompts.build_answer_prompt(question, p.chunks, history,
                                        guide=(p.mode == "guide"))
    req = LLMRequest(
        messages=[ChatMessage("system", built.system), ChatMessage("user", question)],
        scene="guide" if p.mode == "guide" else "answer",
        temperature=0.1,
        max_tokens=900,
    )

    valid_markers = set(range(1, len(p.chunks) + 1))
    acc: list[str] = []
    timed_out = False
    err: str | None = None

    for ch in gateway().stream(req, user_id=principal.user_id, course_id=course_id,
                               prompt_version=built.version):
        if ch.error:
            err = ch.error
            break
        if ch.delta:
            acc.append(ch.delta)
            if time.perf_counter() - t_start > config.STREAM_TIMEOUT_SEC and not ch.done:
                timed_out = True
                break

    raw = "".join(acc)

    # 模型全部不可用：降级为仅返回检索片段（需求 7.2）
    if not raw:
        fail_text = "生成服务暂不可用，以下是本次检索到的课程片段，供你先参考："
        msg_id = _store_message(conversation_id or 0, "assistant", fail_text, model_name="none",
                                prompt_version=built.version, intent=p.intent,
                                answer_mode="retrieval_only", incomplete=1)
        _log_citations(msg_id, p.chunks, set())
        for i, c in enumerate(p.chunks, start=1):
            yield "citation", {
                "marker": i, "chunk_id": c.chunk_id, "resource_id": c.resource_id,
                "resource_title": c.resource_title, "page_no": c.page_no,
                "section_path": c.section_path, "excerpt": moderation.redact_pii(c.content)[:400],
            }
        yield "error", {"code": "GENERATION_UNAVAILABLE",
                        "message": "生成服务暂不可用，已返回检索片段。", "degraded": True,
                        "message_id": msg_id}
        return

    # 超时截断并标注不完整（表 4-2）
    if err:
        raw += "\n\n（生成中断，以上内容不完整，可重试。）"
    elif timed_out:
        raw += "\n\n（生成超时，以上内容不完整，可重试。）"

    cleaned, info = moderation.check_output(raw, valid_markers)
    referenced = {int(m) for m in re.findall(r"\[(\d{1,2})\]", cleaned) if int(m) in valid_markers}

    # 输出层命中高风险 → 进入人工审核队列，内容对用户不可见
    need_review = bool(info["unsafe"]) or len(info["invalid_citations"]) >= 3
    if need_review:
        redacted = moderation.redact_pii(raw)
        with db.transaction():
            msg_id = _store_message(conversation_id, "assistant", redacted, model_name=None,
                                    prompt_version=built.version, intent=p.intent,
                                    answer_mode="pending_review", unverified=1)
            moderation.record_output_review(msg_id, "输出未通过安全/引用校验", redacted[:300])
        yield "delta", {"text": PENDING_NOTICE}
        yield "done", {"message_id": msg_id, "mode": "pending_review", "citations": [],
                       "label": "由 AI 生成，请核对引用"}
        return

    # 无效引用被剔除后，若仍有未绑定引用的事实性表述，加注通用知识提示
    if info["invalid_citations"]:
        cleaned += "\n\n（部分引用编号无效，已剔除。）"

    # 隐私信息和引用可能跨越多个模型分片，整条校验后再通过 SSE 分段返回。
    first_token_at = time.perf_counter()
    for start in range(0, len(cleaned), 32):
        yield "delta", {"text": cleaned[start:start + 32]}

    label = "由 AI 生成，请核对引用"
    msg_id = _store_message(
        conversation_id or 0, "assistant", cleaned,
        model_name=getattr(gateway().primary, "model", "") if gateway().primary else "",
        prompt_version=built.version,
        token_usage=len(cleaned), intent=p.intent, answer_mode=p.mode,
        incomplete=int(bool(timed_out or err)),
        latency_ms=int((time.perf_counter() - t_start) * 1000),
    )
    _log_citations(msg_id, p.chunks, referenced)

    for i, c in enumerate(p.chunks, start=1):
        yield "citation", {
            "marker": i, "chunk_id": c.chunk_id, "resource_id": c.resource_id,
            "resource_title": c.resource_title, "page_no": c.page_no,
            "section_path": c.section_path, "excerpt": moderation.redact_pii(c.content)[:400],
            "valid": i in referenced,
        }

    yield "done", {
        "message_id": msg_id,
        "mode": p.mode,
        "intent": p.intent,
        "citations": len(p.chunks),
        "incomplete": bool(timed_out or err),
        "label": label,
        "prompt_version": built.version,
        "first_token_ms": int((first_token_at - t_start) * 1000),
    }
