"""切分与向量化（FR-03-01）。

需求 3.2.1：
- 资源按语义边界切分为片段，片段长度控制在三百至五百字；
- 相邻片段保留一成重叠；
- 每个片段携带来源资源、页码、章节路径与版本号。
"""
from __future__ import annotations

import hashlib
import math
import re
from dataclasses import dataclass

from .. import config
from .parser import ParsedDoc

SENT_END = "。！？；\n"
# 优先在这些位置断开，保证语义边界
BREAK_PRIORITY = ["\n", "。", "！", "？", "；", "，", "、"]


@dataclass
class Chunk:
    seq: int
    content: str
    page_no: int
    section_path: str
    token_count: int
    low_confidence: bool = False


def _split_sentences(text: str) -> list[str]:
    parts = re.split(r"(?<=[。！？；\n])", text)
    return [p for p in (s.strip() for s in parts) if p]


def _split_long(sentence: str, limit: int) -> list[str]:
    if len(sentence) <= limit:
        return [sentence]
    out, cur = [], ""
    for ch in sentence:
        cur += ch
        if len(cur) >= limit:
            out.append(cur)
            cur = ""
    if cur:
        out.append(cur)
    return out


def split_chunks(doc: ParsedDoc, section_title: str = "") -> list[Chunk]:
    """按语义边界切块，长度 300~500 字，相邻重叠 10%。"""
    lo, hi = config.CHUNK_MIN_CHARS, config.CHUNK_MAX_CHARS
    overlap = int(config.CHUNK_MAX_CHARS * config.CHUNK_OVERLAP_RATIO)

    # 先把 block 拆成带页码/层级的句子序列，并维护章节路径
    stream: list[tuple[str, int, str, bool]] = []
    heading_stack: list[tuple[int, str]] = []
    for block in doc.blocks:
        if block.level > 0:
            while heading_stack and heading_stack[-1][0] >= block.level:
                heading_stack.pop()
            heading_stack.append((block.level, block.text))
        path_parts = [t for _, t in heading_stack]
        if section_title and (not path_parts or path_parts[0] != section_title):
            path_parts = [section_title] + path_parts
        path = " / ".join(path_parts)
        if block.level > 0:
            stream.append((block.text, block.page_no, path, block.low_confidence))
        else:
            for sent in _split_sentences(block.text):
                for piece in _split_long(sent, hi):
                    stream.append((piece, block.page_no, path, block.low_confidence))

    chunks: list[Chunk] = []
    buf: list[str] = []
    buf_len = 0
    cur_page = stream[0][1] if stream else 1
    cur_path = stream[0][2] if stream else section_title
    cur_low = False

    def emit() -> Chunk | None:
        nonlocal buf, buf_len, cur_page, cur_path, cur_low
        text = "".join(buf).strip()
        if not text:
            return None
        c = Chunk(
            seq=len(chunks),
            content=text,
            page_no=cur_page,
            section_path=cur_path,
            token_count=len(text),
            low_confidence=cur_low,
        )
        chunks.append(c)
        return c

    for text, page, path, low in stream:
        # 章节路径变化或跨页时，若已达下限就断开，保持片段归属清晰
        boundary = path != cur_path
        if buf and (buf_len + len(text) > hi or (boundary and buf_len >= lo)):
            prev = emit()
            tail = ""
            if prev:
                tail = prev.content[-overlap:] if len(prev.content) > overlap else prev.content
            buf = [tail] if tail else []
            buf_len = len(tail)
            cur_page = page
            cur_path = path
            cur_low = low
        if not buf:
            cur_page, cur_path, cur_low = page, path, low
        buf.append(text)
        buf_len += len(text)
        cur_low = cur_low or low

    emit()

    # 合并过短的尾块，避免出现几十字的碎片
    if len(chunks) >= 2 and len(chunks[-1].content) < config.CHUNK_MIN_CHARS // 2:
        last = chunks.pop()
        chunks[-1] = Chunk(
            seq=chunks[-1].seq,
            content=chunks[-1].content + last.content,
            page_no=chunks[-1].page_no,
            section_path=chunks[-1].section_path,
            token_count=chunks[-1].token_count + last.token_count,
            low_confidence=chunks[-1].low_confidence or last.low_confidence,
        )
    return [Chunk(seq=i, content=c.content, page_no=c.page_no,
                  section_path=c.section_path, token_count=c.token_count,
                  low_confidence=c.low_confidence) for i, c in enumerate(chunks)]


# ---------------- 向量化 ----------------

_TOKEN = re.compile(r"[A-Za-z]{2,}|\d+")
_VOCAB_HINT = 1 << 20


def _features(text: str) -> dict[str, float]:
    """特征抽取：中文二元组 + 英文词 + 数字。带次线性词频。"""
    feats: dict[str, float] = {}
    for w in _TOKEN.findall(text.lower()):
        feats["w:" + w] = feats.get("w:" + w, 0.0) + 1.0
    zh = re.sub(r"[^\u4e00-\u9fff]", "", text)
    for i in range(len(zh) - 1):
        bg = zh[i:i + 2]
        feats["b:" + bg] = feats.get("b:" + bg, 0.0) + 1.0
    if len(zh) >= 3:
        for i in range(len(zh) - 2):
            tg = zh[i:i + 3]
            feats["t:" + tg] = feats.get("t:" + tg, 0.0) + 0.6
    for k in list(feats):
        feats[k] = 1.0 + math.log(feats[k])
    return feats


def _bucket(key: str, dim: int) -> tuple[int, float]:
    h = hashlib.blake2b(key.encode(), digest_size=8).digest()
    val = int.from_bytes(h, "big")
    idx = val % dim
    sign = 1.0 if (val >> 63) & 1 else -1.0
    return idx, sign


def embed(text: str, dim: int | None = None) -> list[float]:
    """确定性哈希嵌入。

    说明：本版不依赖外部嵌入模型，用带符号的特征哈希把文本映射到固定维度
    单位向量，保证离线可跑、结果可复现。检索质量不如神经嵌入，但混合检索
    中的关键词通道承担了主要召回，向量通道负责语义近似排序；接入真实嵌入
    服务时只需替换本函数，接口不变。
    """
    dim = dim or config.VECTOR_DIM
    vec = [0.0] * dim
    for feat, weight in _features(text).items():
        idx, sign = _bucket(feat, dim)
        vec[idx] += sign * weight
    norm = math.sqrt(sum(v * v for v in vec))
    if norm <= 1e-12:
        return vec
    return [v / norm for v in vec]
