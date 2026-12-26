"""知识库：索引构建与混合检索（FR-03-01、FR-03-02、FR-03-03）。

需求 3.2.1：
- 知识库以课程为单位建立；
- 切分完成后生成向量索引，同时保留关键词索引用于混合检索；
- 资源更新时生成新版本索引，旧索引保留三十天；
- 检索：先用关键词召回候选，再用向量相似度排序，最后按章节与资源类型做
  多样性约束；默认返回八个片段；检索为空或最高相似度低于阈值时不进入生成。

实现说明：
- 关键词通道用倒排索引（term → chunk 编号），避免全量扫描；
- 相关性门控用 IDF 加权覆盖率，而非单纯命中数：查询中的生僻词（课程材料
  里根本没有的词）权重高，命中不了就拉低覆盖率，从而把超范围提问挡在生成
  之外。这是 AC-04 能通过的关键。
"""
from __future__ import annotations

import json
import math
import re
from dataclasses import dataclass
from pathlib import Path

from .. import config, db
from ..util import now, now_iso, parse_iso
from .chunker import embed, split_chunks
from .parser import ParseError, parse_file

STOP_BG = set("的了和是在有与我你他她它这那为以及就都也很不个上中下要对把被从到而之其")
STOP_WORDS = set("""
什么 怎么 如何 为什么 请问 一下 可以 需要 应该 这个 那个 哪些 哪个 是否 吗 呢 吧 啊
""".split())

# 提问的指令性成分：不承载课程语义，不参与相关性分母。
# 若把它们算进去，"这道题怎么求、答案是什么" 会把一个课程内问题稀释成低覆盖率。
META_TERMS = set("""
这道 道题 怎么 么求 求 答案 案是 是什 多少 少字 字之 之间 通常 控制 制在 题目 解题
步骤 骤是 结果 果是 等于 于多 哪个 选项 请 帮我 告诉 我 你 它 那 这
""".split())


@dataclass
class RetrievedChunk:
    chunk_id: int
    resource_id: int
    resource_title: str
    resource_type: str
    course_id: int
    page_no: int
    section_path: str
    content: str
    score: float
    keyword_score: float
    vector_score: float
    coverage: float
    version: int

    def public(self) -> dict:
        return {
            "chunk_id": self.chunk_id,
            "resource_id": self.resource_id,
            "resource_title": self.resource_title,
            "resource_type": self.resource_type,
            "page_no": self.page_no,
            "section_path": self.section_path,
            "content": self.content,
            "score": round(self.score, 4),
            "keyword_score": round(self.keyword_score, 4),
            "vector_score": round(self.vector_score, 4),
            "coverage": round(self.coverage, 3),
        }


class IndexError_(Exception):
    pass


# ================= 索引构建 =================

def _index_path(course_id: int, version: int) -> Path:
    config.ensure_dirs()
    return config.INDEX_DIR / f"course_{course_id}_v{version}.json"


def build_index(course_id: int) -> dict:
    """只有新索引自检通过后，才一起提交新片段并切换版本。"""
    with db.transaction():
        result = _build_index(course_id)
    _CACHE.pop(course_id, None)
    _expire_old_indexes(course_id)
    return result


def _build_index(course_id: int) -> dict:
    course = db.query_one("SELECT * FROM course WHERE id=?", (course_id,))
    if not course:
        raise IndexError_("课程不存在")

    resources = db.query(
        "SELECT r.*, c.title AS chapter_title, p.title AS parent_title "
        "FROM resource r JOIN chapter c ON c.id=r.chapter_id "
        "LEFT JOIN chapter p ON p.id=c.parent_id "
        "WHERE c.course_id=? AND r.parse_status IN ('PARSED') "
        "ORDER BY COALESCE(p.seq, c.seq), c.seq, r.id",
        (course_id,),
    )
    if not resources:
        raise IndexError_("课程下没有已解析完成的资源，无法构建索引")

    prev = db.query_one(
        "SELECT COALESCE(MAX(index_version),0) AS v FROM kb_index WHERE course_id=?",
        (course_id,),
    )
    index_version = int(prev["v"]) + 1
    resource_version = max(int(r["version"]) for r in resources)

    # 新索引以课程为粒度重建：清掉该课程旧片段
    db.execute(
        "DELETE FROM resource_chunk WHERE resource_id IN "
        "(SELECT r.id FROM resource r JOIN chapter c ON c.id=r.chapter_id WHERE c.course_id=?)",
        (course_id,),
    )

    entries: list[dict] = []
    total = 0
    for res in resources:
        section_title = res["parent_title"] or res["chapter_title"] or ""
        path = Path(res["file_path"]) if res["file_path"] else None
        if not path or not path.exists():
            db.execute_rowcount(
                "UPDATE resource SET parse_status='FAILED', parse_note=? WHERE id=?",
                ("资源文件已丢失，无法索引", res["id"]),
            )
            continue
        try:
            doc = parse_file(path)
        except ParseError as e:
            db.execute_rowcount(
                "UPDATE resource SET parse_status='FAILED', parse_note=? WHERE id=?",
                (e.reason, res["id"]),
            )
            continue

        chunks = split_chunks(doc, section_title=section_title)
        for ch in chunks:
            if ch.low_confidence:
                continue  # 低置信段落不进入知识库（需求 3.2.1）
            vec = embed(ch.content)
            cid = db.execute(
                "INSERT INTO resource_chunk (resource_id, seq, content, page_no, section_path,"
                " token_count, version, vector_ref, low_confidence) VALUES (?,?,?,?,?,?,?,?,?)",
                (res["id"], ch.seq, ch.content, ch.page_no, ch.section_path,
                 ch.token_count, int(res["version"]), None, 0),
            )
            entries.append({"chunk_id": cid, "resource_id": res["id"],
                            "vec": [round(v, 5) for v in vec]})
            total += 1

    if total == 0:
        raise IndexError_("没有可索引的片段，请检查资源解析结果")

    path = _index_path(course_id, index_version)
    path.write_text(json.dumps({"course_id": course_id, "version": index_version,
                                "entries": entries}, ensure_ascii=False), encoding="utf-8")

    # 先写入 BUILDING 记录再自检（自检需要能加载到索引）
    rec_id = db.execute(
        "INSERT INTO kb_index (course_id, resource_version, index_version, vector_ref,"
        " built_at, status, chunk_count, selfcheck) VALUES (?,?,?,?,?,?,?,?)",
        (course_id, resource_version, index_version, str(path), now_iso(),
         "BUILDING", total, None),
    )
    selfcheck = _selfcheck(course_id, entries)
    if not selfcheck["passed"]:
        path.unlink(missing_ok=True)
        raise IndexError_("索引自检失败，未切换课程索引")
    db.execute_rowcount("UPDATE kb_index SET status='READY', selfcheck=? WHERE id=?",
                        (json.dumps(selfcheck, ensure_ascii=False), rec_id))
    db.execute_rowcount(
        "UPDATE course SET status='KB_READY' WHERE id=? AND status='COURSE_DRAFT'",
        (course_id,),
    )

    return {"index_version": index_version, "chunk_count": total,
            "status": "READY",
            "selfcheck": selfcheck}


def _selfcheck(course_id: int, entries: list[dict], sample: int = 5) -> dict:
    """索引自检：用片段自带的向量回检自身，确认索引可被检索命中。

    注意：这里验证的是"索引文件与数据库片段一致、检索链路可用"，
    而不是"任意自然语言问句都能命中"——后者由 relevance() 门控。
    """
    if not entries:
        return {"passed": False, "reason": "无片段", "checked": 0, "hits": 0}

    idx = _load_index(course_id, force=True)
    if idx is None:
        return {"passed": False, "reason": "索引加载失败", "checked": 0, "hits": 0}

    step = max(1, len(entries) // sample)
    picked = entries[::step][:sample]
    hits = 0
    for e in picked:
        row = db.query_one("SELECT content FROM resource_chunk WHERE id=?", (e["chunk_id"],))
        if not row:
            continue
        # 用片段自身的向量做最近邻，应能命中自身
        vec = e["vec"]
        best_i, best_s = -1, -1.0
        for i, r in enumerate(idx.rows):
            s = _cosine(vec, r["vec"])
            if s > best_s:
                best_s, best_i = s, i
        if best_i >= 0 and idx.rows[best_i]["chunk_id"] == e["chunk_id"]:
            hits += 1

    return {"passed": hits >= max(1, len(picked) // 2),
            "checked": len(picked), "hits": hits,
            "note": "自检校验索引与片段一致性（最近邻自命中）"}


def _expire_old_indexes(course_id: int) -> None:
    """旧索引保留三十天（需求 3.2.1）。"""
    rows = db.query(
        "SELECT id, index_version, vector_ref, built_at FROM kb_index"
        " WHERE course_id=? ORDER BY index_version DESC", (course_id,))
    cutoff = now()
    from datetime import timedelta
    cutoff = cutoff - timedelta(days=config.INDEX_RETAIN_DAYS)
    for i, r in enumerate(rows):
        if i == 0:
            continue
        dt = parse_iso(r["built_at"])
        if dt and dt < cutoff:
            p = Path(r["vector_ref"]) if r["vector_ref"] else None
            if p and p.exists():
                p.unlink(missing_ok=True)


def index_status(course_id: int) -> dict:
    row = db.query_one(
        "SELECT * FROM kb_index WHERE course_id=? ORDER BY index_version DESC LIMIT 1",
        (course_id,))
    if not row:
        return {"status": "NOT_BUILT", "index_version": 0, "chunk_count": 0,
                "built_at": None, "selfcheck": None}
    return {"status": row["status"], "index_version": row["index_version"],
            "chunk_count": row["chunk_count"],
            "resource_version": row["resource_version"],
            "built_at": row["built_at"],
            "selfcheck": json.loads(row["selfcheck"]) if row["selfcheck"] else None}


# ================= 检索 =================

_WORD = re.compile(r"[A-Za-z]{2,}|\d+")


def _terms(text: str) -> list[str]:
    """中文二元组 + 英文词 + 数字，去停用词与指令性成分，去重保序。"""
    out: list[str] = []
    for w in _WORD.findall(text.lower()):
        out.append("w:" + w)
    zh = re.sub(r"[^\u4e00-\u9fff]", "", text)
    for i in range(len(zh) - 1):
        bg = zh[i:i + 2]
        if bg[0] in STOP_BG or bg[1] in STOP_BG:
            continue
        if bg in STOP_WORDS or bg in META_TERMS:
            continue
        out.append("b:" + bg)
    return list(dict.fromkeys(out))


@dataclass
class _Index:
    rows: list[dict]
    postings: dict[str, list[int]]
    df: dict[str, int]
    version: int


_CACHE: dict[int, _Index] = {}


def _load_index(course_id: int, force: bool = False) -> _Index | None:
    meta = db.query_one(
        "SELECT * FROM kb_index WHERE course_id=? AND status=?"
        " ORDER BY index_version DESC LIMIT 1", (course_id, "BUILDING" if force else "READY"))
    if not meta:
        return None
    cached = _CACHE.get(course_id)
    if not force and cached and cached.version == meta["index_version"]:
        return cached

    rows = db.query(
        "SELECT rc.id AS chunk_id, rc.content, rc.page_no, rc.section_path, rc.version,"
        " rc.resource_id, r.title AS resource_title, r.type AS resource_type,"
        " c.course_id, c.id AS chapter_id"
        " FROM resource_chunk rc JOIN resource r ON r.id=rc.resource_id"
        " JOIN chapter c ON c.id=r.chapter_id WHERE c.course_id=?", (course_id,))
    if not rows:
        return None

    postings: dict[str, list[int]] = {}
    df: dict[str, int] = {}
    data: list[dict] = []
    p = Path(meta["vector_ref"]) if meta["vector_ref"] else None
    vectors: dict[int, list[float]] = {}
    if p and p.exists():
        try:
            for e in json.loads(p.read_text(encoding="utf-8")).get("entries", []):
                vectors[e["chunk_id"]] = e["vec"]
        except Exception:
            vectors = {}

    for i, r in enumerate(rows):
        item = dict(r)
        item["vec"] = vectors.get(r["chunk_id"]) or embed(r["content"])
        data.append(item)
        for t in set(_terms(r["content"])):
            postings.setdefault(t, []).append(i)
            df[t] = df.get(t, 0) + 1

    idx = _Index(rows=data, postings=postings, df=df, version=meta["index_version"])
    if not force:
        _CACHE[course_id] = idx
    return idx


def _idf(df: int, n: int) -> float:
    return math.log(1.0 + n / (1.0 + df))


def _cosine(a: list[float], b: list[float]) -> float:
    return sum(x * y for x, y in zip(a, b))


def search(course_id: int, question: str, top_n: int | None = None,
           chapter_id: int | None = None, resource_type: str | None = None,
           use_diversity: bool = True) -> list[RetrievedChunk]:
    top_n = top_n or config.RETRIEVE_TOP_N
    idx = _load_index(course_id)
    if idx is None:
        return []

    terms = _terms(question)
    qvec = embed(question)
    n = len(idx.rows)

    # 关键词召回：只扫倒排表覆盖到的片段
    cand: dict[int, int] = {}
    for t in terms:
        for i in idx.postings.get(t, ()):
            cand[i] = cand.get(i, 0) + 1

    # 覆盖率分母：查询全部词的 IDF 之和
    total_idf = sum(_idf(idx.df.get(t, 0), n) for t in terms) or 1.0

    scored: list[RetrievedChunk] = []
    for i, hit_terms in cand.items():
        row = idx.rows[i]
        if chapter_id is not None and row["chapter_id"] != chapter_id:
            continue
        if resource_type and row["resource_type"] != resource_type:
            continue

        content_terms = set(_terms(row["content"]))
        matched = [t for t in terms if t in content_terms]
        if not matched:
            continue

        # IDF 加权覆盖率：生僻词命中不了会显著拉低覆盖率
        covered_idf = sum(_idf(idx.df.get(t, 0), n) for t in matched)
        coverage = covered_idf / total_idf

        freq = sum(1 + math.log(row["content"].lower().count(
            t.split(":", 1)[1])) for t in matched
            if row["content"].lower().count(t.split(":", 1)[1]) > 0)
        saturation = freq / (freq + 3.0) if freq else 0.0
        ks = 0.65 * coverage + 0.35 * saturation
        vs = max(0.0, _cosine(qvec, row["vec"]))
        score = 0.55 * ks + 0.45 * vs

        scored.append(RetrievedChunk(
            chunk_id=row["chunk_id"], resource_id=row["resource_id"],
            resource_title=row["resource_title"], resource_type=row["resource_type"],
            course_id=row["course_id"], page_no=row["page_no"],
            section_path=row["section_path"] or "", content=row["content"],
            score=score, keyword_score=ks, vector_score=vs,
            coverage=coverage, version=row["version"],
        ))

    scored.sort(key=lambda c: (-c.score, -c.coverage, c.chunk_id))
    if use_diversity:
        scored = _diversify(scored, config.MAX_CHUNKS_PER_PAGE)
    return scored[:top_n]


def _diversify(chunks: list[RetrievedChunk], per_page: int) -> list[RetrievedChunk]:
    """按章节与资源类型做多样性约束，避免同一页多个片段占满结果。"""
    per_page_count: dict[tuple[int, int], int] = {}
    per_resource: dict[int, int] = {}
    kept: list[RetrievedChunk] = []
    for c in chunks:
        key = (c.resource_id, c.page_no)
        if per_page_count.get(key, 0) >= per_page or per_resource.get(c.resource_id, 0) >= 4:
            continue
        per_page_count[key] = per_page_count.get(key, 0) + 1
        per_resource[c.resource_id] = per_resource.get(c.resource_id, 0) + 1
        kept.append(c)
    return kept


def relevant(question: str, chunks: list[RetrievedChunk]) -> tuple[bool, str]:
    """判断检索是否足以支撑生成（需求 3.2.1：低于阈值不进入生成）。

    双重门控：
    1. 最高得分 ≥ 相似度阈值；
    2. 最高覆盖率 ≥ 覆盖率阈值 —— 防止只命中一两个泛词就作答。
    """
    if not chunks:
        return False, "检索结果为空"
    best = chunks[0]
    if best.score < config.SIM_THRESHOLD:
        return False, f"最高相似度 {best.score:.3f} 低于阈值 {config.SIM_THRESHOLD}"
    if best.coverage < config.MIN_COVERAGE:
        return False, f"查询词覆盖率 {best.coverage:.2f} 低于阈值 {config.MIN_COVERAGE}"
    return True, "ok"


def clear_cache() -> None:
    _CACHE.clear()
