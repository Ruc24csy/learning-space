from __future__ import annotations

from collections import Counter

from .conversation_service import make_snippet

# 错题本把四类“没弄明白”的信号放在一起。权重决定同一知识点内的排序，
# 和页面上的分数一致；数值沿用课程讨论里约定的 3 / 2 / 2 / 1。
CATEGORY_WEIGHTS = {
    "question": 3,
    "correction": 2,
    "quiz": 2,
    "review": 2,
}
CATEGORY_LABELS = {
    "question": "未解决疑问",
    "correction": "AI 答错",
    "quiz": "低分题",
    "review": "不稳的卡",
}
CATEGORY_ORDER = ("question", "correction", "quiz", "review")
OVERDUE_BONUS = 1
MAX_SIGNALS = 400

# 一条 SQL 取出四类信号，统一列名后在 Python 里按知识点分组。
# 批注与复习项本身不带知识点，取会话的第一关联知识点（置信度高者优先）。
_SIGNALS_SQL = """
WITH conv_kp AS (
    SELECT v.id AS conversation_id,
           (SELECT ckp.knowledge_point_id
              FROM app.conversation_knowledge_points ckp
             WHERE ckp.conversation_id = v.id
             ORDER BY ckp.confidence DESC NULLS LAST, ckp.knowledge_point_id
             LIMIT 1) AS knowledge_point_id
      FROM app.conversations v
)
SELECT *
  FROM (
        SELECT a.kind AS category,
               a.id AS source_id,
               a.content AS title,
               a.created_at,
               CASE a.kind WHEN 'question' THEN 3 ELSE 2 END AS weight,
               NULL::smallint AS score,
               m.id AS message_id,
               m.seq_no,
               m.sender,
               m.content AS message_content,
               v.id AS conversation_id,
               v.title AS conversation_title,
               v.course_id,
               c.code AS course_code,
               c.name AS course_name,
               kp.id AS kp_id,
               kp.name AS kp_name,
               NULL::bigint AS review_id,
               NULL::date AS due_date
          FROM app.annotations a
          JOIN app.messages m ON m.id = a.message_id
          JOIN app.conversations v ON v.id = m.conversation_id
          LEFT JOIN app.courses c ON c.id = v.course_id
          LEFT JOIN conv_kp ON conv_kp.conversation_id = v.id
          LEFT JOIN app.knowledge_points kp ON kp.id = conv_kp.knowledge_point_id
         WHERE a.user_id = %(uid)s
           AND a.status = 'open'
           AND a.kind IN ('question', 'correction')

        UNION ALL

        SELECT 'review' AS category,
               ri.id AS source_id,
               a.content AS title,
               coalesce(ri.last_reviewed_at, ri.created_at) AS created_at,
               %(review_weight)s + CASE WHEN ri.due_date <= current_date THEN 1 ELSE 0 END AS weight,
               NULL::smallint AS score,
               m.id AS message_id,
               m.seq_no,
               m.sender,
               m.content AS message_content,
               v.id AS conversation_id,
               v.title AS conversation_title,
               v.course_id,
               c.code AS course_code,
               c.name AS course_name,
               kp.id AS kp_id,
               kp.name AS kp_name,
               ri.id AS review_id,
               ri.due_date
          FROM app.review_items ri
          JOIN app.annotations a ON a.id = ri.annotation_id
          JOIN app.messages m ON m.id = a.message_id
          JOIN app.conversations v ON v.id = m.conversation_id
          LEFT JOIN app.courses c ON c.id = v.course_id
          LEFT JOIN conv_kp ON conv_kp.conversation_id = v.id
          LEFT JOIN app.knowledge_points kp ON kp.id = conv_kp.knowledge_point_id
         WHERE ri.user_id = %(uid)s
           AND ri.status <> 'mastered'
           AND ri.fsrs_lapses > 0

        UNION ALL

        SELECT 'quiz' AS category,
               qa.id AS source_id,
               mq.content AS title,
               coalesce(qa.answered_at, qa.created_at) AS created_at,
               %(quiz_weight)s AS weight,
               qa.score,
               coalesce(qa.answer_message_id, qa.question_message_id) AS message_id,
               coalesce(ma.seq_no, mq.seq_no) AS seq_no,
               coalesce(ma.sender, mq.sender) AS sender,
               coalesce(ma.content, mq.content) AS message_content,
               v.id AS conversation_id,
               v.title AS conversation_title,
               qa.course_id,
               c.code AS course_code,
               c.name AS course_name,
               kp.id AS kp_id,
               kp.name AS kp_name,
               NULL::bigint AS review_id,
               NULL::date AS due_date
          FROM app.quiz_attempts qa
          JOIN app.conversations v ON v.id = qa.conversation_id
          JOIN app.messages mq ON mq.id = qa.question_message_id
          LEFT JOIN app.messages ma ON ma.id = qa.answer_message_id
          LEFT JOIN app.courses c ON c.id = qa.course_id
          JOIN app.knowledge_points kp ON kp.id = qa.knowledge_point_id
         WHERE qa.user_id = %(uid)s
           AND qa.score IS NOT NULL
           AND qa.score <= 5
       ) s
 WHERE (%(course_id)s::bigint IS NULL OR s.course_id = %(course_id)s)
 ORDER BY s.course_id NULLS LAST, s.kp_id NULLS LAST,
          s.weight DESC, s.created_at DESC NULLS LAST, s.source_id DESC
 LIMIT %(limit)s
"""


def collect(conn, user_id: int, course_id: int | None = None) -> dict:
    """Return signals grouped by course + knowledge point, highest priority first."""
    rows = conn.execute(
        _SIGNALS_SQL,
        {
            "uid": user_id,
            "course_id": course_id,
            "limit": MAX_SIGNALS,
            "review_weight": CATEGORY_WEIGHTS["review"],
            "quiz_weight": CATEGORY_WEIGHTS["quiz"],
        },
    ).fetchall()

    groups: list[dict] = []
    by_key: dict[tuple[int | None, int | None], dict] = {}
    for row in rows:
        row["snippet"] = make_snippet(row["message_content"], None, 160)
        row["category_label"] = CATEGORY_LABELS[row["category"]]
        key = (row["course_id"], row["kp_id"])
        group = by_key.get(key)
        if group is None:
            group = {
                "key": f"{key[0] or 0}-{key[1] or 0}",
                "course_id": row["course_id"],
                "course_code": row["course_code"],
                "course_name": row["course_name"],
                "kp_id": row["kp_id"],
                "kp_name": row["kp_name"],
                "score": 0,
                "counts": dict.fromkeys(CATEGORY_ORDER, 0),
                "signals": [],
            }
            by_key[key] = group
            groups.append(group)
        group["score"] += row["weight"]
        group["counts"][row["category"]] += 1
        group["signals"].append(row)

    groups.sort(
        key=lambda group: (
            -group["score"],
            group["course_code"] or "",
            group["kp_name"] or "",
        )
    )
    counts = Counter(row["category"] for row in rows)
    return {
        "groups": groups,
        "total": len(rows),
        "group_count": len(groups),
        "counts": {category: counts.get(category, 0) for category in CATEGORY_ORDER},
        "category_labels": CATEGORY_LABELS,
        "category_order": CATEGORY_ORDER,
    }


def summary(conn, user_id: int) -> dict:
    data = collect(conn, user_id)
    return {
        "total": data["total"],
        "group_count": data["group_count"],
        "counts": data["counts"],
        "top": data["groups"][:3],
    }


def course_options(conn, user_id: int) -> list[dict]:
    return conn.execute(
        """
        SELECT c.id, c.code, c.name
          FROM app.courses c
          JOIN app.course_members cm ON cm.course_id = c.id
         WHERE cm.user_id = %s
         ORDER BY c.code, c.id
        """,
        (user_id,),
    ).fetchall()
