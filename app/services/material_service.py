from __future__ import annotations

from html.parser import HTMLParser
from urllib.parse import quote

import httpx

from ..errors import NotFoundError, ValidationError
from ..permissions import require_course_role


def list_materials(conn, course_id: int) -> list[dict]:
    return conn.execute(
        """SELECT r.*, m.conversation_id AS source_conversation, kp.name AS point_name
             FROM app.course_materials r LEFT JOIN app.messages m ON m.id=r.source_message_id
             LEFT JOIN app.knowledge_points kp ON kp.id=r.knowledge_point_id
            WHERE r.course_id=%s ORDER BY r.id DESC""",
        (course_id,),
    ).fetchall()


def add_book(conn, course_id: int, user: dict, title: str, citation: str, excerpt: str):
    require_course_role(conn, course_id, user, "editor")
    if (
        not citation.strip()
        or not title.strip()
        or len(title) > 200
        or len(citation) > 800
        or len(excerpt) > 8000
    ):
        raise ValidationError("请填写书名，并核对书目和正文长度")
    conn.execute(
        """INSERT INTO app.course_materials(course_id,kind,title,citation,excerpt,created_by)
           VALUES (%s,'textbook',%s,%s,%s,%s)""",
        (course_id, title.strip(), citation.strip(), excerpt.strip(), user["id"]),
    )


def is_reference_answer(content: str) -> bool:
    return bool(content.strip()) and not content.startswith(
        (
            "模型暂时不可用，这次没有生成回答",
            "当前为离线规则模式（未配置大模型）。这门课还没有可用",
        )
    )


def save_answer(conn, session: dict, user: dict, message_id: int, point: int | None):
    course = session["course_id"]
    require_course_role(conn, course, user, "editor")
    message = conn.execute(
        "SELECT content FROM app.messages WHERE conversation_id=%s AND id=%s AND sender='assistant'",
        (session["id"], message_id),
    ).fetchone()
    if not message or not is_reference_answer(message["content"]):
        raise ValidationError("请选择有解答内容的消息；系统状态提示不能作为课程资料。")
    if (
        point
        and not conn.execute(
            "SELECT 1 FROM app.knowledge_points WHERE course_id=%s AND id=%s", (course, point)
        ).fetchone()
    ):
        raise ValidationError("请选择本课程的知识点")
    result = conn.execute(
        """INSERT INTO app.course_materials
              (course_id,kind,title,question,excerpt,citation,source_message_id,knowledge_point_id,created_by)
           SELECT %s,'answer',left(q.content,160),q.content,a.content,%s,a.id,%s,%s
             FROM app.messages a JOIN app.messages q
               ON q.conversation_id=a.conversation_id AND q.seq_no=a.seq_no-1
            WHERE a.id=%s AND a.conversation_id=%s AND a.sender='assistant' AND q.sender='user'
           ON CONFLICT (source_message_id) DO NOTHING RETURNING id""",
        (
            course,
            f"理论答疑 #{session['id']} · 回答 #{message_id}",
            point,
            user["id"],
            message_id,
            session["id"],
        ),
    ).fetchone()
    if (
        not result
        and not conn.execute(
            "SELECT 1 FROM app.course_materials WHERE course_id=%s AND source_message_id=%s",
            (course, message_id),
        ).fetchone()
    ):
        raise NotFoundError("找不到可保存的问答")


def evidence(
    conn, user_id: int, course_id: int, point: int | None, query: str | None
) -> list[dict]:
    return conn.execute(
        """SELECT concat(CASE kind WHEN 'textbook' THEN '教材' ELSE '已保存问答' END,
                         ' · ',title,' · ',citation) AS title, 'assistant' AS sender, excerpt AS content
             FROM app.course_materials
            WHERE course_id=%s AND app.can_read_course(course_id,%s) AND excerpt<>''
              AND (%s::bigint IS NULL OR knowledge_point_id=%s OR
                   (kind='textbook' AND EXISTS (SELECT 1 FROM app.knowledge_points kp
                    WHERE kp.id=%s AND kp.course_id=course_materials.course_id
                    AND strpos(title||excerpt,kp.name)>0)))
            ORDER BY word_similarity(%s, title||' '||excerpt) DESC, id DESC LIMIT 4""",
        (course_id, user_id, point, point, point, query or ""),
    ).fetchall()


class _PlainText(HTMLParser):
    def __init__(self):
        super().__init__()
        self.parts: list[str] = []

    def handle_data(self, data: str):
        self.parts.append(data)


async def web_sources(query: str) -> list[dict]:
    """Look up scholarly publications without sending any course context."""
    async with httpx.AsyncClient(timeout=10) as client:
        response = await client.get(
            "https://api.crossref.org/works",
            params={"query.bibliographic": query[:300], "rows": 3, "select": "DOI,title,abstract"},
            headers={"User-Agent": "LearningSpace/1.0 (github.com/ycl-berserk/2026Database)"},
        )
        response.raise_for_status()
        hits = response.json()["message"]["items"]
    sources = []
    for hit in hits[:3]:
        titles = hit.get("title") or []
        doi = hit.get("DOI")
        if not titles or not doi:
            continue
        parser = _PlainText()
        parser.feed(hit.get("abstract") or "")
        sources.append(
            {
                "title": titles[0],
                "text": "".join(parser.parts)[:600] or "仅有书目信息，未提供摘要或正文。",
                "url": "https://doi.org/" + quote(doi, safe="/"),
            }
        )
    return sources
