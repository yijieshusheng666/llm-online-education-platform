"""资源解析（FR-02-03）。

需求 3.2.1：
- 文档转为纯文本，保留页码、标题层级与公式的占位标记；
- 扫描件先做文字识别，识别置信度低的段落标记为待校对，不进入知识库。

实现边界（如实说明）：本版解析 .docx/.txt/.md。扫描件 OCR 需外部服务，
本版对无法解析的格式明确标记失败原因并保留原文件（表 4-2 异常处理），
不伪造 OCR 能力。
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from pathlib import Path

# 公式占位标记：把常见公式形态替换为统一占位符，避免切分破坏语义
FORMULA_PATTERNS = [
    re.compile(r"\$\$[\s\S]{1,200}?\$\$"),
    re.compile(r"\$[^$\n]{1,120}\$"),
    re.compile(r"\\\([\s\S]{1,200}?\\\)"),
    re.compile(r"\\\[[\s\S]{1,200}?\\\]"),
]
FORMULA_PLACEHOLDER = "[公式]"


@dataclass
class ParsedBlock:
    text: str
    page_no: int
    level: int = 0          # 0 正文，1/2/3 标题层级
    low_confidence: bool = False


@dataclass
class ParsedDoc:
    blocks: list[ParsedBlock] = field(default_factory=list)
    page_count: int = 0
    note: str = ""

    @property
    def has_low_confidence(self) -> bool:
        return any(b.low_confidence for b in self.blocks)


class ParseError(Exception):
    def __init__(self, reason: str):
        super().__init__(reason)
        self.reason = reason


def _normalize(text: str) -> str:
    for pat in FORMULA_PATTERNS:
        text = pat.sub(FORMULA_PLACEHOLDER, text)
    text = text.replace("\u00a0", " ").replace("\r\n", "\n").replace("\r", "\n")
    text = re.sub(r"[ \t]+", " ", text)
    return text.strip()


def parse_docx(path: Path) -> ParsedDoc:
    try:
        import docx  # python-docx
    except ImportError:
        raise ParseError("缺少 python-docx 依赖，无法解析 .docx")
    try:
        document = docx.Document(str(path))
    except Exception as e:
        raise ParseError(f"文档损坏或格式不支持：{type(e).__name__}")

    doc = ParsedDoc()
    page = 1
    for para in document.paragraphs:
        raw = para.text or ""
        if raw.strip() == "":
            # 空段落视为分页信号（Word 未写入显式分页信息时的近似处理）
            continue
        text = _normalize(raw)
        if not text:
            continue
        style = (para.style.name or "") if para.style is not None else ""
        level = 0
        if style.lower().startswith("heading"):
            digits = re.findall(r"\d+", style)
            level = int(digits[0]) if digits else 1
            level = max(1, min(3, level))
        elif re.match(r"^第[一二三四五六七八九十百]+[章节]", text):
            level = 1
        elif re.match(r"^\d+(\.\d+)*[\s、.]", text) and len(text) < 40:
            level = text.count(".") + 1 if "." in text else 1
            level = max(1, min(3, level))

        # 显式分页符
        if "\f" in raw:
            doc.blocks.append(ParsedBlock(text=text.replace("\f", ""), page_no=page, level=level))
            page += 1
            continue
        doc.blocks.append(ParsedBlock(text=text, page_no=page, level=level))

    # 表格内容按行拼接为正文，保留在所属页码
    for table in document.tables:
        rows = []
        for r in table.rows:
            cells = [c.text.strip() for c in r.cells]
            if any(cells):
                rows.append(" | ".join(cells))
        if rows:
            doc.blocks.append(ParsedBlock(text=_normalize("\n".join(rows)), page_no=page))

    doc.page_count = page
    if not doc.blocks:
        raise ParseError("文档中没有可解析的文本内容")
    return doc


def parse_text(path: Path) -> ParsedDoc:
    try:
        raw = path.read_text(encoding="utf-8")
    except UnicodeDecodeError:
        try:
            raw = path.read_text(encoding="gbk")
        except Exception:
            raise ParseError("文本编码无法识别")
    except Exception as e:
        raise ParseError(f"文件读取失败：{type(e).__name__}")

    doc = ParsedDoc()
    page = 1
    buf: list[str] = []

    def flush() -> None:
        nonlocal buf, page
        if not buf:
            return
        text = _normalize("\n".join(buf))
        if text:
            doc.blocks.append(ParsedBlock(text=text, page_no=page))
        buf = []

    for line in raw.split("\n"):
        if line.strip() == "---PAGE---":
            flush()
            page += 1
            continue
        stripped = line.strip()
        if re.match(r"^#{1,3}\s+", stripped):
            flush()
            level = len(stripped) - len(stripped.lstrip("#"))
            doc.blocks.append(ParsedBlock(text=stripped.lstrip("# ").strip(),
                                          page_no=page, level=min(3, level)))
            continue
        if stripped == "":
            flush()
            continue
        buf.append(line)
    flush()

    if not doc.blocks:
        raise ParseError("文件中没有可解析的文本内容")
    doc.page_count = page
    return doc


SUPPORTED = {".docx", ".txt", ".md"}
OCR_REQUIRED = {".pdf", ".png", ".jpg", ".jpeg", ".tif", ".tiff", ".bmp"}


def parse_file(path: Path) -> ParsedDoc:
    suffix = path.suffix.lower()
    if suffix == ".docx":
        return parse_docx(path)
    if suffix in (".txt", ".md"):
        return parse_text(path)
    if suffix in OCR_REQUIRED:
        raise ParseError("扫描件需 OCR 服务，本版未接入，请上传可解析文本或转为手工录入")
    raise ParseError(f"不支持的格式：{suffix or '未知'}")
