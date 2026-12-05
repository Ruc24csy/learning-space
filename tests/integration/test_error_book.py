from __future__ import annotations

import re

import pytest
from fastapi.testclient import TestClient

from app.db import get_conn
from app.errors import PermissionDenied, ValidationError
from app.main import app
from app.services import annotation_service, error_book_service


def _student(user_id: int) -> dict:
    return {"id": user_id, "system_role": "student"}


def _add_quiz_attempt(conn, base) -> int:
    alice = base["users"]["alice"]
    source = conn.execute(
        "SELECT id FROM app.sources WHERE owner_id = %s ORDER BY id LIMIT 1", (alice,)
    ).fetchone()
    conversation = conn.execute(
        "INSERT INTO app.conversations "
        "(source_id, course_id, external_id, title, mode) "
        "VALUES (%s, %s, 'quiz-error-book', '事务出题练习', 'quiz') RETURNING id",
        (source["id"], base["courses"]["DB"]),
    ).fetchone()
    question = conn.execute(
        "INSERT INTO app.messages (conversation_id, seq_no, sender, content) "
        "VALUES (%s, 1, 'user', '可重复读能避免幻读吗？') RETURNING id",
        (conversation["id"],),
    ).fetchone()
    answer = conn.execute(
        "INSERT INTO app.messages (conversation_id, seq_no, sender, content) "
        "VALUES (%s, 2, 'assistant', '可重复读不能避免幻读。') RETURNING id",
        (conversation["id"],),
    ).fetchone()
    row = conn.execute(
        "INSERT INTO app.quiz_attempts "
        "(user_id, course_id, knowledge_point_id, conversation_id, "
        " question_message_id, answer_message_id, reference_answer, key_points, score, answered_at) "
        "VALUES (%s, %s, %s, %s, %s, %s, %s, '{}', 4, now()) RETURNING id",
        (
            alice,
            base["courses"]["DB"],
            base["knowledge_point"],
            conversation["id"],
            question["id"],
            answer["id"],
            "PostgreSQL 的可重复读使用快照，幻读也不会出现。",
        ),
    ).fetchone()
    return row["id"]


def test_error_book_collects_four_signal_types(conn, base):
    alice = _student(base["users"]["alice"])
    annotation_service.create_annotation(
        conn, base["messages"]["db-1"], alice, "question", "可重复读真的不会幻读吗？"
    )
    annotation_service.create_annotation(
        conn, base["messages"]["db-3"], alice, "correction", "AI 把隔离级别的顺序说反了。"
    )
    conn.execute(
        "UPDATE app.review_items SET fsrs_lapses = 1 WHERE user_id = %s",
        (alice["id"],),
    )
    _add_quiz_attempt(conn, base)

    data = error_book_service.collect(conn, alice["id"])

    assert data["total"] == 4
    assert data["counts"] == {"question": 1, "correction": 1, "quiz": 1, "review": 1}
    assert data["group_count"] == 1
    group = data["groups"][0]
    assert group["kp_name"] == "事务"
    assert group["course_code"] == "DB"
    # 疑问 3 + AI 答错 2 + 复习卡 2（今天到期再 +1）+ 低分题 2
    assert group["score"] == 10
    assert {item["category"] for item in group["signals"]} == {
        "question",
        "correction",
        "quiz",
        "review",
    }


def test_error_book_skips_resolved_and_other_users(conn, base):
    alice = _student(base["users"]["alice"])
    bob = _student(base["users"]["bob"])
    created = annotation_service.create_annotation(
        conn, base["messages"]["db-1"], alice, "question", "待解决的问题"
    )
    annotation_service.create_annotation(
        conn, base["messages"]["os-1"], bob, "question", "只属于 bob 的问题"
    )

    assert error_book_service.collect(conn, alice["id"])["total"] == 1
    annotation_service.resolve_annotation(conn, created["id"], alice)
    assert error_book_service.collect(conn, alice["id"])["total"] == 0


def test_error_book_course_filter(conn, base):
    alice = _student(base["users"]["alice"])
    annotation_service.create_annotation(
        conn, base["messages"]["db-1"], alice, "question", "数据库问题"
    )
    annotation_service.create_annotation(
        conn, base["messages"]["os-1"], alice, "question", "操作系统问题"
    )

    db_rows = error_book_service.collect(conn, alice["id"], base["courses"]["DB"])
    os_rows = error_book_service.collect(conn, alice["id"], base["courses"]["OS"])

    assert [row["course_code"] for row in db_rows["groups"]] == ["DB"]
    assert [row["course_code"] for row in os_rows["groups"]] == ["OS"]
    assert db_rows["total"] == os_rows["total"] == 1


def test_resolve_only_own_question_or_correction(conn, base):
    alice = _student(base["users"]["alice"])
    bob = _student(base["users"]["bob"])
    question = annotation_service.create_annotation(
        conn, base["messages"]["db-1"], alice, "question", "需要标记弄懂的问题"
    )

    with pytest.raises(ValidationError):
        annotation_service.resolve_annotation(conn, base["annotation"], alice)
    with pytest.raises(PermissionDenied):
        annotation_service.resolve_annotation(conn, question["id"], bob)

    annotation_service.resolve_annotation(conn, question["id"], alice)
    row = conn.execute(
        "SELECT status FROM app.annotations WHERE id = %s", (question["id"],)
    ).fetchone()
    assert row["status"] == "resolved"


def test_error_book_page_and_resolve(conn, base):
    app.dependency_overrides[get_conn] = lambda: conn
    client = TestClient(app)
    try:
        html = client.get("/login").text
        token = re.search(r'name="csrf-token" content="([^"]+)"', html)
        assert token
        response = client.post(
            "/login",
            data={"username": "alice", "password": "Passw0rd!", "csrf_token": token.group(1)},
            follow_redirects=False,
        )
        assert response.status_code == 303

        annotation = annotation_service.create_annotation(
            conn, base["messages"]["db-1"], _student(base["users"]["alice"]),
            "question", "页面里应该出现的疑问",
        )
        page = client.get("/error-book")
        assert page.status_code == 200
        assert "错题本" in page.text
        assert "页面里应该出现的疑问" in page.text

        token = re.search(r'name="csrf-token" content="([^"]+)"', page.text)
        assert token
        resolved = client.post(
            f"/error-book/annotations/{annotation['id']}/resolve",
            data={"csrf_token": token.group(1)},
            follow_redirects=False,
        )
        assert resolved.status_code == 303
        assert conn.execute(
            "SELECT status FROM app.annotations WHERE id = %s", (annotation["id"],)
        ).fetchone()["status"] == "resolved"
    finally:
        app.dependency_overrides.clear()
