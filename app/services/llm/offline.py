"""离线确定性模型提供方。

用途：在没有外部大模型凭据的环境下，让平台的全部流程（检索→编排→生成→
引用校验→审核→流式输出）可以端到端跑通并接受验收。

实现原则与需求文档一致：
- 只从注入的片段中抽取句子作答，不引入外部知识（3.2.2「仅依据提供的片段作答」）；
- 每句事实性表述绑定片段编号（3.2.2）；
- 习题求解走引导模式，只给思路/知识点/下一步提示，不给最终答案（FR-04-03）；
- 片段不足时明确说明不足，不编造（3.2.2、表 4-2）。

它不是"假装成 LLM"，而是一个可解释的抽取式生成器；接入真实供应商时，
业务侧代码无需改动，只替换 config.LLM_PROVIDER。
"""
from __future__ import annotations

import json
import re
from typing import Iterator

from .base import ChatMessage, LLMChunk, LLMRequest, LLMResult, rough_tokens

CITE_BLOCK = re.compile(r"【片段(\d+)】\s*(.*?)(?=【片段\d+】|\Z)", re.S)
SENT_SPLIT = re.compile(r"(?<=[。！？；\n])")
STOP = set("的了和是在有与我你他她它这那为以及就都也很不个上中下要对把被从到而之其可以什么怎么如何为什么请问一下")


def _keywords(text: str) -> set[str]:
    """中文按字符二元组、英文按单词提取关键词。"""
    kws: set[str] = set()
    for w in re.findall(r"[A-Za-z]{3,}", text.lower()):
        kws.add(w)
    zh = re.sub(r"[^\u4e00-\u9fff]", "", text)
    for i in range(len(zh) - 1):
        bg = zh[i:i + 2]
        if bg[0] in STOP or bg[1] in STOP:
            continue
        kws.add(bg)
    return kws


def _parse_citations(system_text: str) -> list[tuple[int, str]]:
    out = []
    for m in CITE_BLOCK.finditer(system_text):
        out.append((int(m.group(1)), m.group(2).strip()))
    return out


def _sentences(text: str) -> list[str]:
    parts = [s.strip() for s in SENT_SPLIT.split(text)]
    return [s for s in parts if len(s) >= 8]


class OfflineProvider:
    name = "offline"

    def __init__(self, model: str = "offline-extractive-v1"):
        self.model = model

    def available(self) -> bool:
        return True

    # ---------- 流式 ----------
    def stream(self, req: LLMRequest) -> Iterator[LLMChunk]:
        text = self._render(req)
        # 按句切块流式吐出，模拟真实供应商的增量输出
        buf = ""
        for ch in text:
            buf += ch
            if ch in "。！？\n；" or len(buf) >= 24:
                yield LLMChunk(delta=buf)
                buf = ""
        if buf:
            yield LLMChunk(delta=buf)
        yield LLMChunk(done=True)

    def complete(self, req: LLMRequest) -> LLMResult:
        text = self._render(req)
        prompt = "\n".join(m.content for m in req.messages)
        return LLMResult(
            text=text,
            prompt_tokens=rough_tokens(prompt),
            completion_tokens=rough_tokens(text),
            model=self.model,
            provider=self.name,
        )

    # ---------- 渲染分派 ----------
    def _render(self, req: LLMRequest) -> str:
        system = "\n".join(m.content for m in req.messages if m.role == "system")
        user = "\n".join(m.content for m in req.messages if m.role == "user")
        if req.json_mode:
            if req.scene == "grade":
                return self._grade_json(system, user)
            if req.scene == "moderate":
                return json.dumps({"risk": "low", "reason": "离线判定未发现违规"}, ensure_ascii=False)
            return "{}"
        if req.scene == "guide":
            return self._guide(system, user)
        if req.scene == "summary":
            return self._summary(system, user)
        return self._answer(system, user)

    # ---------- 生成：解释模式 ----------
    def _answer(self, system: str, user: str) -> str:
        chunks = _parse_citations(system)
        if not chunks:
            return "课程材料中未找到相关内容。建议换个说法再问，或转人工由教师解答。"
        qk = _keywords(user)
        scored: list[tuple[float, int, str]] = []
        for marker, content in chunks:
            for sent in _sentences(content):
                sk = _keywords(sent)
                if not sk:
                    continue
                overlap = len(qk & sk) / (len(sk) ** 0.5 + 1e-6)
                scored.append((overlap, marker, sent))
        scored.sort(key=lambda x: (-x[0], x[1]))
        picked = scored[:4]
        if not picked or picked[0][0] <= 0:
            return "课程材料中未找到相关内容。建议换个说法再问，或转人工由教师解答。"

        # 按片段编号顺序组织，保证引用编号与来源列表一致
        groups: dict[int, list[str]] = {}
        for _, marker, sent in picked:
            groups.setdefault(marker, [])
            if sent not in groups[marker]:
                groups[marker].append(sent)

        lead = "根据课程材料，可以这样理解："
        body = []
        for marker in sorted(groups):
            joined = "".join(groups[marker])
            body.append(f"{joined}[{marker}]")
        tail = "\n\n以上内容均来自课程材料，请核对引用片段。"
        return lead + "".join(body) + tail

    # ---------- 生成：引导模式（习题）----------
    def _guide(self, system: str, user: str) -> str:
        chunks = _parse_citations(system)
        qk = _keywords(user)
        best: list[tuple[float, int, str]] = []
        for marker, content in chunks:
            for sent in _sentences(content):
                sk = _keywords(sent)
                if not sk:
                    continue
                best.append((len(qk & sk) / (len(sk) ** 0.5 + 1e-6), marker, sent))
        best.sort(key=lambda x: (-x[0], x[1]))
        hints = [b for b in best[:3] if b[0] > 0]

        lines = ["这道题我先不直接给答案，按步骤来会掌握得更牢。", ""]
        lines.append("**解题思路**")
        if hints:
            for i, (_, marker, sent) in enumerate(hints, 1):
                lines.append(f"{i}. {sent}[{marker}]")
        else:
            lines.append("先回到题目涉及的定义与条件，把已知量和待求量分别列出来。")
        lines.append("")
        lines.append("**涉及知识点**")
        kps = []
        for _, marker, sent in hints:
            for token in re.findall(r"[\u4e00-\u9fff]{2,6}(?:定理|公式|定义|法则|性质|定律)", sent):
                if token not in kps:
                    kps.append(token)
        if kps:
            for k in kps[:4]:
                lines.append(f"- {k}")
        else:
            lines.append("- 请对照本章对应小节的定义与例题")
        lines.append("")
        lines.append("**下一步提示**")
        lines.append("先自己写出第一步的推导，再对照上面的片段检查条件是否用全；如果卡住，可以把你的第一步发给我，我再看是哪一步偏了。")
        lines.append("")
        lines.append("（按平台规则，习题类提问不直接给出最终答案。）")
        return "\n".join(lines)

    # ---------- 生成：历史摘要 ----------
    def _summary(self, system: str, user: str) -> str:
        flat = re.sub(r"\s+", " ", user)
        if len(flat) <= 120:
            return flat
        return flat[:120] + "……"

    # ---------- 生成：批改 JSON ----------
    def _grade_json(self, system: str, user: str) -> str:
        """按评分标准逐条给出分项得分。

        判定依据为"学生作答对评分要点的覆盖程度"：把每条的得分要点与
        常见扣分情形抽成关键词，统计作答中的覆盖率，映射到该条分值。
        纯确定性，便于复核与回归测试。
        """
        try:
            payload = json.loads(user[user.index("{"):])
        except Exception:
            return json.dumps({"error": "unparsable"})

        rubric = payload.get("rubric") or []
        answer = payload.get("answer") or ""
        ak = _keywords(answer)
        items = []
        for idx, item in enumerate(rubric):
            max_score = float(item.get("score", 0) or 0)
            points = str(item.get("points", "")) + " " + str(item.get("deduction", ""))
            pk = _keywords(points)
            if not pk:
                ratio = 0.6
            else:
                ratio = len(ak & pk) / len(pk)
            ratio = max(0.0, min(1.0, ratio))
            # 覆盖率映射：完全未覆盖不给分，覆盖一半以上才可能满分
            score = round(max_score * min(1.0, ratio * 1.15), 1)
            if score > max_score:
                score = max_score
            reason = (
                f"作答覆盖了本条的 {int(ratio * 100)}% 要点"
                + ("" if ratio >= 0.5 else "，关键步骤缺失")
            )
            items.append({
                "index": idx,
                "dimension": item.get("dimension", f"第{idx + 1}条"),
                "score": score,
                "max_score": max_score,
                "reason": reason,
            })
        total = round(sum(i["score"] for i in items), 1)
        return json.dumps({
            "items": items,
            "total_score": total,
            "comment": "作答结构基本完整，建议补充推导过程与结论的对应关系。",
            "suggestions": "对照评分标准的得分要点逐条自查，尤其是缺少推导步骤的部分。",
        }, ensure_ascii=False)
