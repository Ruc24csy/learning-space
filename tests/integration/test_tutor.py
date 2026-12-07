from __future__ import annotations

import asyncio
import re

import psycopg
import pytest
from fastapi.testclient import TestClient
from psycopg.rows import dict_row

from app.config import settings
from app.db import get_conn
from app.errors import ConflictError, NotFoundError, ValidationError
from app.main import app
from app.services import tutor_service


@pytest.fixture
def tutor_off():
    original = settings.tutor_mode
    object.__setattr__(settings, "tutor_mode", "off")
    yield
    object.__setattr__(settings, "tutor_mode", original)


def _student(base, name: str) -> dict:
    return {"id": base["users"][name], "system_role": "student"}


@pytest.fixture
def client(conn, base):
    app.dependency_overrides[get_conn] = lambda: conn
    yield TestClient(app)
    app.dependency_overrides.clear()


def _login(client: TestClient) -> None:
    html = client.get("/login").text
    match = re.search(r'name="csrf-token" content="([^"]+)"', html)
    assert match, "登录页缺少 CSRF 令牌"
    response = client.post(
        "/login",
        data={
            "username": "alice",
            "password": "Passw0rd!",
            "csrf_token": match.group(1),
        },
        follow_redirects=False,
    )
    assert response.status_code == 303


def test_book_form_and_answer_page(client,base,tutor_off):
    _login(client)
    course_id = base["courses"]["DB"]
    url = f"/courses/{course_id}"
    html = client.get(url).text
    token = re.search(r'name="csrf-token" content="([^"]+)"', html)
    assert token
    data = {"csrf_token":token.group(1), "title":"数据库教材","citation":"微人大课程大纲 · 第2版 · 第3章",
            "excerpt":"事务具有原子性。"}
    assert client.post(url+"/materials/book",data=data).status_code == 200
    assert "数据库教材" in client.get(url).text
    session = client.post("/tutor/session",data={"csrf_token":token.group(1),"course_id":course_id,"mode":"theory"},follow_redirects=False)
    path=session.headers["location"]
    result=client.post(path+"/message",data={"csrf_token":token.group(1),"content":"事务是什么？"})
    assert result.status_code==200
    action=re.search(r'action="(/tutor/\d+/materials/\d+)"',result.text)
    assert action
    assert client.post(action.group(1),data={"csrf_token":token.group(1),"point":base["knowledge_point"]}).status_code==200
    detail=client.get(url)
    assert detail.status_code==200 and "查看原问答" in detail.text


def test_tutor_redirects_to_course_and_creates_sessions(client, base, tutor_off):
    _login(client)

    # AI 学习已经并入课程详情：/tutor 只做跳转，旧书签仍然可用
    redirect = client.get("/tutor", follow_redirects=False)
    assert redirect.status_code == 303
    assert redirect.headers["location"] == "/courses"
    redirect = client.get(
        f"/tutor?course_id={base['courses']['DB']}", follow_redirects=False
    )
    assert redirect.status_code == 303
    assert redirect.headers["location"] == f"/courses/{base['courses']['DB']}"

    course_page = client.get(f"/courses/{base['courses']['DB']}")
    assert course_page.status_code == 200
    assert "理论答疑" in course_page.text
    assert "出题练习" in course_page.text

    match = re.search(r'name="csrf-token" content="([^"]+)"', course_page.text)
    assert match
    response = client.post(
        "/tutor/session",
        data={
            "csrf_token": match.group(1),
            "course_id": base["courses"]["DB"],
            "mode": "theory",
        },
        follow_redirects=False,
    )
    assert response.status_code == 303
    detail = client.get(response.headers["location"])
    assert detail.status_code == 200
    assert "理论答疑" in detail.text
    assert "返回课程" in detail.text

    quiz = client.post(
        "/tutor/session",
        data={
            "csrf_token": match.group(1),
            "course_id": base["courses"]["DB"],
            "mode": "quiz",
            "knowledge_point_id": base["knowledge_point"],
        },
        follow_redirects=False,
    )
    assert quiz.status_code == 303
    quiz_page = client.get(quiz.headers["location"])
    assert quiz_page.status_code == 200
    assert "作答" in quiz_page.text


def test_quiz_session_commits_before_generating_question(base, tutor_off, db_url, conn):
    """出题会话在调用模型前就要提交 source/conversation，不能把事务留到请求结束。"""
    alice = _student(base, "alice")
    with psycopg.connect(db_url, autocommit=False, row_factory=dict_row) as worker:
        conversation_id = asyncio.run(
            tutor_service.create_session(
                worker,
                alice,
                course_id=base["courses"]["DB"],
                session_mode="quiz",
                knowledge_point_id=base["knowledge_point"],
            )
        )
        assert worker.info.transaction_status == psycopg.pq.TransactionStatus.IDLE

    with psycopg.connect(db_url, autocommit=True, row_factory=dict_row) as observer:
        row = observer.execute(
            "SELECT count(*) AS n FROM app.conversations "
            "WHERE id = %s AND mode = 'quiz'",
            (conversation_id,),
        ).fetchone()
        assert row["n"] == 1


def _quiz_conversation(conn, base, user_id: int) -> int:
    source = conn.execute(
        "INSERT INTO app.sources (owner_id, platform, account_label) "
        "VALUES (%s, 'learning_space', 'default') RETURNING id",
        (user_id,),
    ).fetchone()
    row = conn.execute(
        "INSERT INTO app.conversations "
        "(source_id, course_id, external_id, title, started_at, mode) "
        "VALUES (%s, %s, %s, '出题练习', now(), 'quiz') RETURNING id",
        (source["id"], base["courses"]["DB"], f"quiz-{user_id}"),
    ).fetchone()
    return row["id"]


def test_theory_session_uses_imported_context(conn, base, tutor_off):
    alice = _student(base, "alice")
    conversation_id = asyncio.run(
        tutor_service.create_session(
            conn,
            alice,
            course_id=base["courses"]["DB"],
            session_mode="theory",
        )
    )
    detail = tutor_service.session_detail(conn, alice, conversation_id)
    assert detail["session"]["mode"] == "theory"
    assert any("理论对话上下文" in message["content"] for message in detail["messages"])

    result = asyncio.run(
        tutor_service.send_theory_message(conn, alice, conversation_id, "隔离级别有哪些？")
    )
    assert "离线规则" in result["message"]["content"]

    with pytest.raises(NotFoundError):
        tutor_service.session_detail(conn, _student(base, "bob"), conversation_id)


def test_theory_context_excludes_ai_sessions(conn, base, tutor_off):
    """AI 学习会话不能成为自己的上下文：问题只出现在当前会话时，仍回退到导入对话。"""
    alice = _student(base, "alice")
    conversation_id = asyncio.run(
        tutor_service.create_session(
            conn,
            alice,
            course_id=base["courses"]["DB"],
            session_mode="theory",
        )
    )
    detail = tutor_service.session_detail(conn, alice, conversation_id)
    greeting = detail["messages"][0]["content"]
    assert "理论对话上下文" in greeting
    assert "AI 学习会话本身不计入上下文" in greeting

    marker = "ZZZ仅当前AI会话出现的关键词"
    asyncio.run(
        tutor_service.send_theory_message(
            conn, alice, conversation_id, f"{marker}隔离级别有哪些？"
        )
    )

    # 词法匹配只命中刚插入的 AI 会话消息时，必须回退到导入对话，而不是只剩自己。
    context = tutor_service.build_context(
        conn, alice["id"], base["courses"]["DB"], query=marker
    )
    assert context["snippets"], "导入的理论对话应作为上下文"
    assert all(marker not in item["content"] for item in context["snippets"])
    assert {item["title"] for item in context["snippets"]} == {"事务与隔离级别"}


def test_quiz_answer_updates_mastery_and_creates_next_question(conn, base, tutor_off):
    alice = _student(base, "alice")
    conversation_id = asyncio.run(
        tutor_service.create_session(
            conn,
            alice,
            course_id=base["courses"]["DB"],
            session_mode="quiz",
            knowledge_point_id=base["knowledge_point"],
        )
    )
    detail = tutor_service.session_detail(conn, alice, conversation_id)
    assert detail["pending"] is not None
    assert detail["pending"]["knowledge_point"] == "事务"

    with pytest.raises(ValidationError):
        asyncio.run(
            tutor_service.ask_question(
                conn, alice, conversation_id, knowledge_point_id=base["knowledge_point"]
            )
        )

    with pytest.raises(ValidationError, match="未更新掌握度"):
        asyncio.run(tutor_service.answer_question(
            conn, alice, detail["pending"]["id"], "这是一段无法用离线词组匹配可靠地确认是否答对的长回答。"
        ))
    assert tutor_service.course_mastery(conn, alice["id"], base["courses"]["DB"]) == []
    first = asyncio.run(
        tutor_service.answer_question(
            conn,
            alice,
            detail["pending"]["id"],
            "SQL 标准定义了读未提交、读已提交、可重复读和串行化四种隔离级别。在 PostgreSQL 的可重复读下，幻读也不会出现。",
        )
    )
    assert 1 <= first["score"] <= 10
    assert first["mastery"]["sample_count"] == 1

    asyncio.run(
        tutor_service.ask_question(conn, alice, conversation_id, knowledge_point_id=base["knowledge_point"])
    )
    pending = tutor_service.session_detail(conn, alice, conversation_id)["pending"]
    assert pending is not None
    asyncio.run(
        tutor_service.answer_question(
            conn,
            alice,
            pending["id"],
            "可重复读通过快照隔离避免幻读，串行化则要求事务完全串行。",
        )
    )

    mastery = conn.execute(
        "SELECT score, last_score, sample_count FROM app.knowledge_mastery "
        "WHERE user_id = %s AND course_id = %s AND knowledge_point_id = %s",
        (alice["id"], base["courses"]["DB"], base["knowledge_point"]),
    ).fetchone()
    assert mastery["sample_count"] == 2
    assert 1 <= mastery["score"] <= 10

    with pytest.raises(ConflictError):
        asyncio.run(
            tutor_service.answer_question(
                conn, alice, detail["pending"]["id"], "重复提交"
            )
        )


@pytest.mark.parametrize("mode", ["theory", "quiz"])
def test_delete_ai_session_from_course(client, conn, base, tutor_off, mode):
    alice = _student(base, "alice")
    course_id = base["courses"]["DB"]
    conversation_id = asyncio.run(
        tutor_service.create_session(
            conn, alice, course_id=course_id, session_mode=mode,
            knowledge_point_id=base["knowledge_point"] if mode == "quiz" else None,
        )
    )
    if mode == "quiz":
        pending = tutor_service.session_detail(conn, alice, conversation_id)["pending"]
        assert pending is not None
        asyncio.run(tutor_service.answer_question(conn, alice, pending["id"], "事务的四个特性是 ACID。"))
    before = tutor_service.course_mastery(conn, alice["id"], course_id)

    _login(client)
    course = client.get(f"/courses/{course_id}")
    action = f"/conversations/{conversation_id}/delete"
    session_url = f"/tutor/{conversation_id}"
    assert f'action="{action}"' in course.text
    session = client.get(session_url)
    assert f'action="{action}"' in session.text
    if mode == "quiz":
        assert "已计入的掌握度会保留" in session.text
    token = re.search(r'name="csrf-token" content="([^"]+)"', course.text)
    assert token
    deleted = client.post(action, data={"csrf_token": token[1]}, follow_redirects=False)
    assert deleted.status_code == 303 and deleted.headers["location"] == f"/courses/{course_id}"
    assert client.get(session_url).status_code == 404
    assert f'href="{session_url}"' not in client.get(f"/courses/{course_id}").text
    assert conn.execute(
        "SELECT count(*) AS n FROM app.quiz_attempts WHERE conversation_id = %s",
        (conversation_id,),
    ).fetchone()["n"] == 0
    assert tutor_service.course_mastery(conn, alice["id"], course_id) == before


def test_viewer_can_practice_shared_course(conn, base, tutor_off):
    bob = _student(base, "bob")
    conversation_id = asyncio.run(
        tutor_service.create_session(
            conn,
            bob,
            course_id=base["courses"]["DB"],
            session_mode="quiz",
            knowledge_point_id=base["knowledge_point"],
        )
    )
    pending = tutor_service.session_detail(conn, bob, conversation_id)["pending"]
    assert pending is not None
    result = asyncio.run(
        tutor_service.answer_question(conn, bob, pending["id"], "事务的四个特性是 ACID。")
    )
    assert 1 <= result["score"] <= 10

    mastery = conn.execute(
        "SELECT count(*) AS n FROM app.knowledge_mastery WHERE user_id = %s",
        (bob["id"],),
    ).fetchone()
    assert mastery["n"] == 1


def test_mastery_trigger_uses_ewma(conn, base):
    alice = _student(base, "alice")
    conversation_id = _quiz_conversation(conn, base, alice["id"])
    questions = [
        conn.execute(
            "INSERT INTO app.messages (conversation_id, seq_no, sender, content) "
            "VALUES (%s, %s, 'assistant', %s) RETURNING id",
            (conversation_id, seq, "题目"),
        ).fetchone()["id"]
        for seq in (1, 2)
    ]
    attempt_ids = [
        conn.execute(
            "INSERT INTO app.quiz_attempts "
            "(user_id, course_id, knowledge_point_id, conversation_id, question_message_id, reference_answer) "
            "VALUES (%s, %s, %s, %s, %s, '参考答案') RETURNING id",
            (
                alice["id"],
                base["courses"]["DB"],
                base["knowledge_point"],
                conversation_id,
                question_id,
            ),
        ).fetchone()["id"]
        for question_id in questions
    ]

    conn.execute(
        "UPDATE app.quiz_attempts SET score = 7, answered_at = now() WHERE id = %s",
        (attempt_ids[0],),
    )
    first = conn.execute(
        "SELECT score, last_score, sample_count FROM app.knowledge_mastery "
        "WHERE user_id = %s AND course_id = %s AND knowledge_point_id = %s",
        (alice["id"], base["courses"]["DB"], base["knowledge_point"]),
    ).fetchone()
    assert first == {"score": 7, "last_score": 7, "sample_count": 1}

    conn.execute(
        "UPDATE app.quiz_attempts SET score = 9, answered_at = now() WHERE id = %s",
        (attempt_ids[1],),
    )
    second = conn.execute(
        "SELECT score, last_score, sample_count FROM app.knowledge_mastery "
        "WHERE user_id = %s AND course_id = %s AND knowledge_point_id = %s",
        (alice["id"], base["courses"]["DB"], base["knowledge_point"]),
    ).fetchone()
    assert second == {"score": 8, "last_score": 9, "sample_count": 2}


def test_mastery_requires_knowledge_point_in_course_and_membership(conn, base):
    bob = _student(base, "bob")
    foreign_point = conn.execute(
        "INSERT INTO app.knowledge_points (course_id, name, origin) "
        "VALUES (%s, '操作系统知识点', 'manual') RETURNING id",
        (base["courses"]["OS"],),
    ).fetchone()["id"]

    # 知识点属于另一门课程：不能写入本课程掌握度
    with pytest.raises(psycopg.errors.CheckViolation):
        conn.execute(
            "INSERT INTO app.knowledge_mastery "
            "(user_id, course_id, knowledge_point_id, score) VALUES (%s, %s, %s, 5)",
            (bob["id"], base["courses"]["DB"], foreign_point),
        )

    # 不是课程成员：不能写自己的掌握度
    with pytest.raises(psycopg.errors.InsufficientPrivilege):
        conn.execute(
            "INSERT INTO app.knowledge_mastery "
            "(user_id, course_id, knowledge_point_id, score) VALUES (%s, %s, %s, 5)",
            (base["users"]["admin"], base["courses"]["DB"], base["knowledge_point"]),
        )


def test_app_views_split_theory_and_quiz(conn, base, tutor_off):
    alice = _student(base, "alice")
    conversation_id = asyncio.run(
        tutor_service.create_session(
            conn,
            alice,
            course_id=base["courses"]["DB"],
            session_mode="quiz",
            knowledge_point_id=base["knowledge_point"],
        )
    )
    quiz = conn.execute(
        "SELECT count(*) AS n FROM app.v_quiz_dialogues WHERE conversation_id = %s",
        (conversation_id,),
    ).fetchone()
    theory = conn.execute(
        "SELECT count(*) AS n FROM app.v_theory_dialogues WHERE conversation_id = %s",
        (conversation_id,),
    ).fetchone()
    assert quiz["n"] == 1
    assert theory["n"] == 0


def test_t2s_views_are_scoped_by_user(conn, base, t2s_conn, tutor_off):
    alice = _student(base, "alice")
    conversation_id = asyncio.run(
        tutor_service.create_session(
            conn,
            alice,
            course_id=base["courses"]["DB"],
            session_mode="quiz",
            knowledge_point_id=base["knowledge_point"],
        )
    )
    pending = tutor_service.session_detail(conn, alice, conversation_id)["pending"]
    asyncio.run(
        tutor_service.answer_question(
            conn, alice, pending["id"], "SQL 标准定义了读未提交、读已提交、可重复读和串行化四种隔离级别。在 PostgreSQL 的可重复读下，幻读也不会出现。"
        )
    )

    t2s_conn.execute("SELECT set_config('app.user_id', %s, true)", (str(alice["id"]),))
    quiz_rows = t2s_conn.execute(
        "SELECT count(*) AS n FROM t2s.v_my_quiz_conversations"
    ).fetchone()["n"]
    mastery_rows = t2s_conn.execute(
        "SELECT count(*) AS n FROM t2s.v_my_knowledge_mastery"
    ).fetchone()["n"]
    assert quiz_rows >= 1
    assert mastery_rows >= 1
    t2s_conn.rollback()

    t2s_conn.execute(
        "SELECT set_config('app.user_id', %s, true)", (str(base["users"]["admin"]),)
    )
    assert (
        t2s_conn.execute(
            "SELECT count(*) AS n FROM t2s.v_my_quiz_conversations"
        ).fetchone()["n"]
        == 0
    )
    assert (
        t2s_conn.execute(
            "SELECT count(*) AS n FROM t2s.v_my_knowledge_mastery"
        ).fetchone()["n"]
        == 0
    )
    t2s_conn.rollback()


def test_empty_course_creates_no_quiz_or_mastery(conn, base, tutor_off):
    course_id = base["courses"]["DB"]
    conn.execute("UPDATE app.messages SET content='无回答', sender='user'")
    with pytest.raises(ValidationError, match="缺少参考资料"):
        asyncio.run(tutor_service.create_session(
            conn, _student(base, "alice"), course_id=course_id, session_mode="quiz",
            knowledge_point_id=base["knowledge_point"],
        ))
    for table in ("quiz_attempts", "knowledge_mastery"):
        assert not conn.execute(f"SELECT 1 FROM app.{table}").fetchone()
