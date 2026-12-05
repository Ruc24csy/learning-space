from __future__ import annotations

import re

import pytest
from fastapi.testclient import TestClient

from app.db import get_conn
from app.main import app


@pytest.fixture
def client(conn):
    app.dependency_overrides[get_conn] = lambda: conn
    yield TestClient(app)
    app.dependency_overrides.clear()


def _login(client: TestClient, username: str = "alice") -> None:
    html = client.get("/login").text
    match = re.search(r'name="csrf-token" content="([^"]+)"', html)
    assert match, "登录页缺少 CSRF 令牌"
    response = client.post(
        "/login",
        data={
            "username": username,
            "password": "Passw0rd!",
            "csrf_token": match.group(1),
        },
        follow_redirects=False,
    )
    assert response.status_code == 303


def test_imported_conversation_delete_requires_ownership_and_csrf(client, conn, base):
    course_id = base["courses"]["OS"]
    conversation_id = base["conversations"]["os-1"]
    detail_url = f"/conversations/{conversation_id}"
    action = f"{detail_url}/delete"

    # Bob can edit this course, but the imported conversation belongs to Alice.
    _login(client, "bob")
    course = client.get(f"/courses/{course_id}")
    assert course.status_code == 200 and f'href="{detail_url}"' in course.text
    assert f'action="{action}"' not in course.text
    assert f'action="{action}"' not in client.get(detail_url).text
    token = re.search(r'name="csrf-token" content="([^"]+)"', course.text)
    assert token
    assert client.post(action, data={"csrf_token": token[1]}).status_code == 404

    _login(client)
    course = client.get(f"/courses/{course_id}")
    assert f'action="{action}"' in course.text
    assert f'action="{action}"' in client.get(detail_url).text
    assert client.get(action).status_code == 405
    assert client.post(action).status_code == 403
    token = re.search(r'name="csrf-token" content="([^"]+)"', course.text)
    assert token
    deleted = client.post(action, data={"csrf_token": token[1]}, follow_redirects=False)
    assert deleted.status_code == 303 and deleted.headers["location"] == f"/courses/{course_id}"
    assert f'href="{detail_url}"' not in client.get(f"/courses/{course_id}").text
    assert conn.execute(
        "SELECT count(*) AS n FROM app.messages WHERE conversation_id = %s",
        (conversation_id,),
    ).fetchone()["n"] == 0
    assert client.post(action, data={"csrf_token": token[1]}).status_code == 404


def _markdown_message(conn, conversation_id: int, seq_no: int) -> None:
    conn.execute(
        "INSERT INTO app.messages (conversation_id, seq_no, sender, content) "
        "VALUES (%s, %s, 'assistant', %s)",
        (
            conversation_id,
            seq_no,
            "**结论**：可重复读能避免幻读。\n\n```sql\nSELECT * FROM t;\n```\n\n"
            "| 级别 | 幻读 |\n| --- | --- |\n| 可重复读 | 否 |",
        ),
    )


def test_conversation_page_renders_markdown(client, conn, base):
    _login(client)
    _markdown_message(conn, base["conversations"]["db-1"], 5)

    page = client.get(f"/conversations/{base['conversations']['db-1']}")
    assert page.status_code == 200
    html = page.text
    assert "<strong>结论</strong>" in html
    assert "<pre><code" in html
    assert "<table>" in html
    # 正文不再作为转义后的纯文本整体输出
    assert "**结论**" not in html


def test_markdown_html_is_never_executed(client, conn, base):
    _login(client)
    conn.execute(
        "INSERT INTO app.messages (conversation_id, seq_no, sender, content) "
        "VALUES (%s, 5, 'assistant', %s)",
        (base["conversations"]["db-1"], "<script>alert(1)</script>"),
    )

    html = client.get(f"/conversations/{base['conversations']['db-1']}").text
    assert "<script>alert(1)</script>" not in html
    assert "&lt;script&gt;alert(1)&lt;/script&gt;" in html


def test_offline_snapshot_includes_rendered_html(client, conn, base):
    _login(client)
    _markdown_message(conn, base["conversations"]["db-1"], 5)

    response = client.get(f"/api/conversations/{base['conversations']['db-1']}/offline")
    assert response.status_code == 200
    messages = response.json()["messages"]
    rendered = [item for item in messages if item["seq_no"] == 5]
    assert rendered, "离线快照缺少新插入的消息"
    assert "<strong>结论</strong>" in rendered[0]["content_html"]
    assert "<table>" in rendered[0]["content_html"]
