from __future__ import annotations

import asyncio

import pytest

from app.errors import PermissionDenied, ValidationError
from app.services import material_service, tutor_service


def test_book_evidence_requires_excerpt_and_course_scope(conn, base):
    owner = {"id": base["users"]["alice"]}
    viewer = {"id": base["users"]["bob"]}
    course = base["courses"]["DB"]
    with pytest.raises(PermissionDenied):
        material_service.add_book(conn, course, viewer, "系统原理", "课程大纲", "")
    material_service.add_book(conn, course, owner, "系统原理", "第2版 §3", "")
    assert material_service.evidence(conn, owner["id"], course, None, None) == []
    material_service.add_book(conn, course, owner, "系统原理", "第2版 §3 p.12", "事务具有原子性。")
    ctx = tutor_service.build_context(conn, owner["id"], course)
    assert "第2版 §3 p.12" in ctx["text"] and "事务具有原子性" in ctx["text"]
    assert material_service.evidence(conn, owner["id"], base["courses"]["OS"], None, None) == []


def test_saved_answer_snapshot_is_idempotent(conn, base):
    user = {"id": base["users"]["alice"], "system_role": "student"}
    course = base["courses"]["DB"]
    cid = asyncio.run(
        tutor_service.create_session(conn, user, course_id=course, session_mode="theory")
    )
    msg = asyncio.run(tutor_service.send_theory_message(conn, user, cid, "什么是隔离级别？"))[
        "message"
    ]
    for _ in range(2):
        tutor_service.save_material(conn, user, cid, msg["id"], base["knowledge_point"])
    rows = material_service.list_materials(conn, course)
    assert len(rows) == 1 and rows[0]["question"] == "什么是隔离级别？"
    assert rows[0]["excerpt"] == msg["content"] and rows[0]["source_message_id"] == msg["id"]
    assert rows[0]["knowledge_point_id"] == base["knowledge_point"]
    assert "已保存问答" in tutor_service.build_context(conn, user["id"], course)["text"]


def test_web_opt_in_and_failure(conn, base, monkeypatch):
    user = {"id": base["users"]["alice"], "system_role": "student"}
    cid = asyncio.run(
        tutor_service.create_session(
            conn, user, course_id=base["courses"]["DB"], session_mode="theory"
        )
    )
    calls = []

    async def lookup(question):
        import httpx

        calls.append(question)
        if len(calls) > 1:
            raise httpx.TimeoutException("timeout")
        return [{"title": "事务", "text": "原子性", "url": "https://doi.org/10.0000/example"}]

    async def model(*args, **kwargs):
        return "课程解释"

    monkeypatch.setattr(tutor_service, "enabled", lambda conn: True)
    monkeypatch.setattr(tutor_service, "_chat", model)
    monkeypatch.setattr(material_service, "web_sources", lookup)
    asyncio.run(tutor_service.send_theory_message(conn, user, cid, "普通提问"))
    assert not calls

    def ask():
        return asyncio.run(
            tutor_service.send_theory_message(conn, user, cid, "事务", search_web=True)
        )["message"]["content"]

    assert "https://doi.org/10.0000/example" in ask()
    assert "联网检索暂时不可用" in ask()


def test_empty_course_notice_cannot_be_saved_as_evidence(conn, base):
    user = {"id": base["users"]["alice"], "system_role": "student"}
    course = base["courses"]["OS"]
    conn.execute("UPDATE app.conversations SET course_id=NULL WHERE course_id=%s", (course,))
    cid = asyncio.run(
        tutor_service.create_session(conn, user, course_id=course, session_mode="theory")
    )
    msg = asyncio.run(tutor_service.send_theory_message(conn, user, cid, "如何调度？"))["message"]
    with pytest.raises(ValidationError, match="系统状态提示"):
        tutor_service.save_material(conn, user, cid, msg["id"], None)
    assert not material_service.list_materials(conn, course)
