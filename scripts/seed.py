"""初始化演示数据。

用于验收与本地联调：建机构、六类角色账号、一门含三章的课程、五份讲义、
知识点与题目、一份带评分标准的作业。

说明：本脚本只负责"让文档描述的功能可被验证"，不引入文档之外的功能。
"""
from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app import config, db  # noqa: E402
from app.roles import Role  # noqa: E402
from app.security import encrypt, hash_password  # noqa: E402
from app.services import knowledge  # noqa: E402
from app.util import now_iso  # noqa: E402

ORG_ID = 1
DEMO_PASSWORD = "Demo@12345"

LECTURES = {
    "第一章 RAG 基础": {
        "1.1 为什么需要检索增强": """检索增强生成（Retrieval-Augmented Generation，RAG）是一种把外部知识库与
大语言模型结合的方法。它的基本思路是：在模型生成回答之前，先从课程材料中检索出与问题相关的片段，
再要求模型只依据这些片段作答。

RAG 要解决的问题有三个。第一，大语言模型的参数中固化了训练语料的知识，无法反映教材的版本差异，
也可能给出与该课程讲义不一致的表述。第二，模型存在幻觉，可能编造不存在的定理、公式编号与文献。
第三，模型无法指出答案出处，学生无法核验。

把检索作为生成的前置步骤，可以同时缓解这三个问题：检索限定了知识范围，片段提供了可核验的依据，
引用标注使答案可以追溯到具体的页码与小节。

需要强调的一点是，RAG 并不改变模型本身的参数，它改变的是模型在回答某一个具体问题时所看到的上下文。
因此 RAG 的效果高度依赖切分质量与检索质量。""",
        "1.2 文档切分策略": """切分是 RAG 的第一个工程环节。切分的目标是让每个片段既足够完整、又足够聚焦。

片段过短会导致语义不完整，模型拿到半句话无法判断条件；片段过长会引入无关内容，
降低检索精度。工程上通常把片段长度控制在三百至五百字之间，并让相邻片段保留百分之十左右的重叠，
避免一句话被切断在两个片段之间。

切分应当尽量沿语义边界进行。中文写作中，句号、问号、感叹号、分号都是天然的边界。
如果一句话本身就超过上限，才退化为按长度硬切。除此之外，标题层级也应当被保留下来，
作为片段的章节路径，这样命中片段时可以告诉学生"这段内容来自第几章第几节"。

文档中的公式需要特殊处理。公式在解析阶段容易失真，因此应当在切分前替换为统一的占位标记，
避免公式被拆成两半后失去意义。""",
    },
    "第二章 检索与排序": {
        "2.1 混合检索": """单一的检索方式都有明显短板。纯关键词检索对同义词和表述差异不敏感，
学生用"检索增强"提问时，可能召不回只写了"RAG"的片段；纯向量检索虽然能捕捉语义近似，
但在专有名词、编号、公式符号上容易失准。

混合检索把两路结果融合：先用关键词检索召回候选，再用向量相似度排序。关键词通道保证专有名词与编号
能够被精确命中，向量通道负责语义近似。融合时给两路结果各分配权重，按加权得分排序。

融合之后还需要做多样性约束。同一页的多个片段往往内容高度重复，如果全部占满结果，
会挤掉其他章节的相关片段。工程上限制同一页最多保留两个片段，并限制同一资源的总数，
让结果覆盖更多章节。检索默认返回八个片段，这个数量在上下文长度与信息量之间取平衡。""",
        "2.2 相似度阈值与拒答": """检索结果为空，或者最高相似度低于阈值时，系统不应当进入生成环节。

原因很直接：如果检索没有找到相关内容，模型只能依靠自身参数作答，这恰好违背了 RAG 的约束，
等于退化成开放式问答，幻觉风险重新出现。正确的做法是直接返回"课程材料中未找到相关内容"，
并给出转人工入口。

阈值需要按课程调优。阈值过高会大量误拒，学生明明问的是课程内容却被告知找不到；阈值过低会放入
不相关片段，模型被迫在不相关材料上强行作答。实践中先用一批标注样本统计分布，再取误拒率与
误放率都可接受的取值。

拒答不等于简单回复"不知道"。按需求，拒答应当说明原因、给出可尝试的方向，并提供转人工入口，
把无法自动回答的问题沉淀为教师待办。""",
    },
    "第三章 生成与引用": {
        "3.1 提示词约束": """系统提示词是约束模型行为最直接的手段。针对课程答疑场景，提示词需要明确几条硬约束。

第一，只能依据提供的片段作答，不得使用片段之外的任何知识。第二，片段不足以回答时，
明确说明不足，不用外部知识补齐。第三，不得编造公式、定理编号与文献。第四，每个事实性表述后
用方括号标注片段编号。第五，不输出与问题无关的寒暄。

这些约束需要用可检验的方式表达。例如"标注片段编号"必须规定编号的格式，否则模型可能用
"见上文"这类无法解析的表述。提示词本身也需要版本化管理，每次调用记录版本号，
便于回溯某个回答是由哪一版提示词产生的。

除了系统提示词，还需要在编排层控制注入的片段数量与顺序。片段以编号形式注入，模型只能引用
已经注入的编号，这样输出校验层才能核对引用是否有效。""",
        "3.2 引用校验与输出过滤": """生成结束后不能直接把文本返回给学生，还要经过校验与过滤。

引用校验解析回答中的方括号编号，核对三件事：编号是否存在、编号是否在本次注入范围内、
片段是否属于当前课程。任何一项不满足，该引用即被判定为无效，从回答中剔除并做降级标注。
如果无效引用数量过多，说明模型在编造依据，整个回答应当转入人工审核，不直接展示。

输出过滤还要检测不当内容与个人隐私泄露。手机号、身份证号、邮箱、银行卡号这类信息
即使出现在课程材料里也不应当原样输出，需要脱敏处理。

最后是标识。按需求，答疑回答必须标注"由 AI 生成，请核对引用"，批改结果标注
"AI 预批改，以教师复核为准"。这个标识不可被前端隐藏，导出报告时也要一并保留。""",
    },
}

KNOWLEDGE_POINTS = [
    ("检索增强生成", "第一章 RAG 基础"),
    ("文档切分策略", "第一章 RAG 基础"),
    ("混合检索", "第二章 检索与排序"),
    ("相似度阈值", "第二章 检索与排序"),
    ("提示词约束", "第三章 生成与引用"),
    ("引用校验", "第三章 生成与引用"),
]

QUESTIONS = [
    # (stem, qtype, options, answer, kp_index, difficulty, score)
    ("RAG 的中文全称是什么？", "SINGLE",
     ["检索增强生成", "随机访问生成", "递归注意力生成", "关系聚合生成"], "A", 0, 1, 5),
    ("下列关于 RAG 的说法正确的是？", "MULTI",
     ["检索作为生成的前置步骤", "RAG 会改变模型参数", "片段提供可核验的依据",
      "RAG 效果与切分质量无关"], "AC", 0, 3, 10),
    ("片段长度通常控制在多少字之间？", "SINGLE",
     ["一百至两百字", "三百至五百字", "六百至八百字", "一千字以上"], "B", 1, 2, 5),
    ("相邻片段保留的重叠比例约为？", "FILL", None, "一成", 1, 2, 5),
    ("混合检索中，关键词通道的主要作用是？", "SINGLE",
     ["捕捉语义近似", "精确命中专有名词与编号", "压缩上下文长度", "生成摘要"], "B", 2, 3, 5),
    ("同一页片段在结果中的保留上限通常是？", "SINGLE",
     ["一个", "两个", "五个", "不限制"], "B", 2, 3, 5),
    ("检索最高相似度低于阈值时，系统应当？", "SINGLE",
     ["让模型自由发挥", "直接提示未找到并转人工", "降低阈值重试", "返回随机片段"], "B", 3, 2, 5),
    ("系统提示词中，对事实性表述的要求是？", "SINGLE",
     ["尽量简洁", "必须标注片段编号", "使用口语", "避免专业术语"], "B", 4, 2, 5),
    ("引用校验需要核对的内容包括？", "MULTI",
     ["编号是否存在", "编号是否在本次注入范围内", "片段是否属于当前课程",
      "模型参数量是否足够"], "ABC", 5, 4, 10),
    ("答疑回答必须标注的提示语是？", "FILL", None, "由AI生成，请核对引用", 5, 1, 5),
]

RUBRIC = [
    {"dimension": "概念准确性", "score": 30,
     "points": "准确说明 RAG 的定义，指出检索是生成的前置步骤",
     "deduction": "把 RAG 描述为改变模型参数，或与微调混淆"},
    {"dimension": "问题分析", "score": 30,
     "points": "指出幻觉、知识范围受限、无法核验三个问题中的至少两个",
     "deduction": "只罗列问题名称，未说明与 RAG 的对应关系"},
    {"dimension": "工程细节", "score": 25,
     "points": "提到切分长度、重叠比例或检索阈值等具体参数",
     "deduction": "只讲概念，未涉及任何可落地参数"},
    {"dimension": "表达规范", "score": 15,
     "points": "结构清晰，分点论述，术语使用准确",
     "deduction": "通篇一段，术语混用"},
]


def _role_bit(role: Role) -> int:
    return 1 << list(Role).index(role)


def seed(force: bool = False) -> dict:
    if force:
        db.init_db(force=True)
    else:
        db.init_db()

    existing = db.query_one("SELECT COUNT(*) AS c FROM app_user")
    if existing and existing["c"] > 0 and not force:
        return {"skipped": True, "reason": "数据库已有数据，跳过（用 --force 重建）"}

    now = now_iso()

    # 班级
    class_id = db.execute(
        "INSERT INTO class_group (org_id, name, grade, teacher_id, status) VALUES (?,?,?,?,?)",
        (ORG_ID, "软件工程 2023 级 1 班", "2023", None, "ACTIVE"),
    )

    accounts = [
        ("student01", "陈润宇", Role.STUDENT, "13812345678"),
        ("teacher01", "李文静", Role.TEACHER, "13900001111"),
        ("assistant01", "赵明", Role.ASSISTANT, "13900002222"),
        ("courseadmin", "王教研", Role.COURSE_ADMIN, "13900003333"),
        ("moderator01", "刘审核", Role.MODERATOR, "13900004444"),
        ("admin", "平台管理员", Role.ADMIN, "13900005555"),
    ]
    ids: dict[str, int] = {}
    for acc, name, role, phone in accounts:
        uid = db.execute(
            "INSERT INTO app_user (org_id, account, phone_enc, role_mask, real_name_enc, status,"
            " password_hash, guardian_confirmed, created_at) VALUES (?,?,?,?,?,?,?,?,?)",
            (ORG_ID, acc, encrypt(phone), _role_bit(role), encrypt(name), "ACTIVE",
             hash_password(DEMO_PASSWORD), 1 if role is not Role.STUDENT else 0, now),
        )
        ids[acc] = uid
        db.execute(
            "INSERT INTO class_member (class_id, user_id, role_in_class, joined_at)"
            " VALUES (?,?,?,?)",
            (class_id, uid, role.name, now),
        )

    db.execute_rowcount("UPDATE class_group SET teacher_id=? WHERE id=?",
                        (ids["teacher01"], class_id))

    # 课程
    course_id = db.execute(
        "INSERT INTO course (org_id, name, subject, status, owner_id, created_at)"
        " VALUES (?,?,?,?,?,?)",
        (ORG_ID, "人工智能导论", "计算机科学与技术", "COURSE_DRAFT",
         ids["courseadmin"], now),
    )
    db.execute("INSERT INTO class_course (class_id, course_id, bound_at) VALUES (?,?,?)",
               (class_id, course_id, now))

    # 章节：课程—章节—小节
    section_ids: dict[str, int] = {}
    for ci, (ch_title, sections) in enumerate(LECTURES.items(), start=1):
        ch_id = db.execute(
            "INSERT INTO chapter (course_id, parent_id, title, seq, visible) VALUES (?,?,?,?,?)",
            (course_id, None, ch_title, ci, 1),
        )
        for si, (sec_title, text) in enumerate(sections.items(), start=1):
            sec_id = db.execute(
                "INSERT INTO chapter (course_id, parent_id, title, seq, visible)"
                " VALUES (?,?,?,?,?)",
                (course_id, ch_id, sec_title, si, 1),
            )
            section_ids[sec_title] = sec_id
            fname = f"course{course_id}_{sec_id}.md"
            fpath = config.UPLOAD_DIR / fname
            fpath.write_text(f"# {sec_title}\n\n{text}\n", encoding="utf-8")
            db.execute(
                "INSERT INTO resource (chapter_id, type, title, file_path, version,"
                " parse_status, copyright_note, page_count, uploaded_by, created_at)"
                " VALUES (?,?,?,?,?,?,?,?,?,?)",
                (sec_id, "LECTURE", sec_title, str(fpath), 1, "PARSED",
                 "机构已确认版权归属", 1, ids["teacher01"], now),
            )

    # 知识点
    kp_ids: list[int] = []
    for i, (name, sec_title) in enumerate(KNOWLEDGE_POINTS, start=1):
        kp_ids.append(db.execute(
            "INSERT INTO knowledge_point (course_id, chapter_id, name, seq) VALUES (?,?,?,?)",
            (course_id, section_ids.get(sec_title), name, i),
        ))

    # 作业
    total = sum(r["score"] for r in RUBRIC)
    from app.util import jdumps
    asg_id = db.execute(
        "INSERT INTO assignment (course_id, class_id, title, type, rubric_json, due_at, status,"
        " created_by, created_at, total_score, submit_mode, allow_late, ai_locked)"
        " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (course_id, class_id, "第一章第二节：RAG 与文档切分综合作业", "HOMEWORK",
         jdumps(RUBRIC), "2027-01-15T23:59:00+08:00", "ASSIGNED",
         ids["teacher01"], now, total, "BOTH", 1, 0),
    )
    exam_id = db.execute(
        "INSERT INTO assignment (course_id, class_id, title, type, rubric_json, due_at, status,"
        " created_by, created_at, total_score, submit_mode, allow_late, ai_locked)"
        " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (course_id, class_id, "期中考试：检索与生成", "EXAM", jdumps(RUBRIC[:2]),
         "2027-06-30T23:59:00+08:00", "ASSIGNED", ids["teacher01"], now,
         sum(r["score"] for r in RUBRIC[:2]), "TEXT", 0, 1),
    )

    for i, (stem, qtype, options, answer, kp_idx, difficulty, score) in enumerate(QUESTIONS):
        db.execute(
            "INSERT INTO question (course_id, chapter_id, assignment_id, knowledge_point_id,"
            " seq, stem, qtype, options_json, answer, difficulty, score)"
            " VALUES (?,?,?,?,?,?,?,?,?,?,?)",
            (course_id, section_ids.get(KNOWLEDGE_POINTS[kp_idx][1]), asg_id, kp_ids[kp_idx],
             i + 1, stem, qtype, jdumps(options) if options else None, answer,
             difficulty, score),
        )
    # 考试题（两道客观题，用于考试类 AI 锁定验证）
    for i, (stem, qtype, options, answer, kp_idx, difficulty, score) in enumerate(QUESTIONS[:2]):
        db.execute(
            "INSERT INTO question (course_id, chapter_id, assignment_id, knowledge_point_id,"
            " seq, stem, qtype, options_json, answer, difficulty, score)"
            " VALUES (?,?,?,?,?,?,?,?,?,?,?)",
            (course_id, section_ids.get(KNOWLEDGE_POINTS[kp_idx][1]), exam_id, kp_ids[kp_idx],
             i + 1, stem, qtype, jdumps(options) if options else None, answer,
             difficulty, score),
        )

    # 建索引
    idx = knowledge.build_index(course_id)

    return {
        "org_id": ORG_ID,
        "class_id": class_id,
        "course_id": course_id,
        "assignment_id": asg_id,
        "exam_id": exam_id,
        "index": idx,
        "accounts": [a[0] for a in accounts],
        "password": DEMO_PASSWORD,
    }


if __name__ == "__main__":
    force = "--force" in sys.argv
    result = seed(force=force)
    import json
    print(json.dumps(result, ensure_ascii=False, indent=2))
