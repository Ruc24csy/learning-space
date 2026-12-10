from __future__ import annotations

from ..errors import ConflictError, NotFoundError, PermissionDenied, ValidationError
from ..permissions import can_access_conversation, get_course_role
from ..text import clean_query

MAX_NAME = 60
MAX_DESCRIPTION = 500
SEARCH_LIMIT = 10


def _clean_name(value: str | None) -> str:
    text = " ".join(str(value or "").split())
    if not text:
        raise ValidationError("群组名称不能为空")
    if len(text) > MAX_NAME:
        raise ValidationError(f"群组名称不能超过 {MAX_NAME} 个字符")
    return text


def _clean_description(value: str | None) -> str | None:
    text = " ".join(str(value or "").split())
    return text[:MAX_DESCRIPTION] or None


def group_role(conn, group_id: int, user_id: int) -> str | None:
    row = conn.execute(
        "SELECT role FROM app.group_members WHERE group_id = %s AND user_id = %s",
        (group_id, user_id),
    ).fetchone()
    return row["role"] if row else None


def require_member(conn, group_id: int, user_id: int) -> str:
    role = group_role(conn, group_id, user_id)
    if role is None:
        raise PermissionDenied("你不是这个群组的成员")
    return role


def require_leader(conn, group_id: int, user_id: int) -> None:
    if group_role(conn, group_id, user_id) != "leader":
        raise PermissionDenied("只有组长可以执行这个操作")


def my_groups(conn, user_id: int) -> list[dict]:
    return conn.execute(
        """
        SELECT g.id, g.name, g.description, g.owner_id, gm.role, g.created_at,
               (SELECT count(*) FROM app.group_members x WHERE x.group_id = g.id) AS member_count,
               (SELECT count(*) FROM app.group_courses x WHERE x.group_id = g.id) AS course_count,
               (SELECT count(*) FROM app.group_conversations x
                 WHERE x.group_id = g.id) AS conversation_count,
               (SELECT count(*) FROM app.group_knowledge_points x
                 WHERE x.group_id = g.id) AS knowledge_point_count
          FROM app.study_groups g
          JOIN app.group_members gm ON gm.group_id = g.id
         WHERE gm.user_id = %s
         ORDER BY g.created_at DESC, g.id DESC
        """,
        (user_id,),
    ).fetchall()


def group_detail(conn, user_id: int, group_id: int) -> dict:
    role = require_member(conn, group_id, user_id)
    group = conn.execute(
        """
        SELECT g.id, g.name, g.description, g.owner_id, g.created_at, g.updated_at,
               u.display_name AS owner_name
          FROM app.study_groups g
          JOIN app.users u ON u.id = g.owner_id
         WHERE g.id = %s
        """,
        (group_id,),
    ).fetchone()
    if group is None:
        raise NotFoundError("群组不存在")

    members = conn.execute(
        """
        SELECT gm.user_id, gm.role, gm.joined_at,
               u.username, u.display_name
          FROM app.group_members gm
          JOIN app.users u ON u.id = gm.user_id
         WHERE gm.group_id = %s
         ORDER BY CASE gm.role WHEN 'leader' THEN 0 ELSE 1 END, gm.joined_at
        """,
        (group_id,),
    ).fetchall()

    shared_courses = conn.execute(
        """
        SELECT gc.course_id, gc.permission, gc.shared_at,
               c.code, c.name, c.semester,
               u.display_name AS shared_by_name, gc.shared_by
          FROM app.group_courses gc
          JOIN app.courses c ON c.id = gc.course_id
          JOIN app.users u ON u.id = gc.shared_by
         WHERE gc.group_id = %s
         ORDER BY gc.shared_at DESC
        """,
        (group_id,),
    ).fetchall()

    shared_conversations = conn.execute(
        """
        SELECT gc.conversation_id, gc.permission, gc.shared_at,
               v.title, c.code AS course_code,
               u.display_name AS shared_by_name, gc.shared_by
          FROM app.group_conversations gc
          JOIN app.conversations v ON v.id = gc.conversation_id
          LEFT JOIN app.courses c ON c.id = v.course_id
          JOIN app.users u ON u.id = gc.shared_by
         WHERE gc.group_id = %s
         ORDER BY gc.shared_at DESC
        """,
        (group_id,),
    ).fetchall()

    shared_points = conn.execute(
        """
        SELECT gkp.knowledge_point_id, gkp.permission, gkp.shared_at,
               kp.name, c.code AS course_code, c.name AS course_name,
               u.display_name AS shared_by_name, gkp.shared_by
          FROM app.group_knowledge_points gkp
          JOIN app.knowledge_points kp ON kp.id = gkp.knowledge_point_id
          JOIN app.courses c ON c.id = kp.course_id
          JOIN app.users u ON u.id = gkp.shared_by
         WHERE gkp.group_id = %s
         ORDER BY gkp.shared_at DESC
        """,
        (group_id,),
    ).fetchall()

    return {
        "group": group,
        "role": role,
        "members": members,
        "shared_courses": shared_courses,
        "shared_conversations": shared_conversations,
        "shared_points": shared_points,
        "shareable_courses": shareable_courses(conn, user_id, group_id),
    }


def create_group(conn, user: dict, name: str, description: str | None = None) -> int:
    with conn.transaction():
        row = conn.execute(
            """
            INSERT INTO app.study_groups (name, description, owner_id)
            VALUES (%s, %s, %s)
            RETURNING id
            """,
            (_clean_name(name), _clean_description(description), user["id"]),
        ).fetchone()
        # 触发器也会写入组长；这里显式再写一次，保证建群与成员记录同事务提交
        conn.execute(
            """
            INSERT INTO app.group_members (group_id, user_id, role)
            VALUES (%s, %s, 'leader')
            ON CONFLICT (group_id, user_id) DO UPDATE SET role = 'leader'
            """,
            (row["id"], user["id"]),
        )
    return row["id"]


def update_group(
    conn, user: dict, group_id: int, *, name: str | None, description: str | None
) -> None:
    require_leader(conn, group_id, user["id"])
    conn.execute(
        """
        UPDATE app.study_groups
           SET name = coalesce(%s, name),
               description = coalesce(%s, description),
               updated_at = now()
         WHERE id = %s
        """,
        (_clean_name(name) if name is not None else None,
         _clean_description(description), group_id),
    )


def delete_group(conn, user: dict, group_id: int) -> None:
    require_leader(conn, group_id, user["id"])
    conn.execute("DELETE FROM app.study_groups WHERE id = %s", (group_id,))


def search_accounts(conn, user: dict, group_id: int, query: str) -> list[dict]:
    require_leader(conn, group_id, user["id"])
    text = clean_query(query, limit=50)
    if len(text) < 1:
        return []
    escaped = (
        text.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    )
    pattern = f"%{escaped}%"
    return conn.execute(
        """
        SELECT u.id, u.username, u.display_name
          FROM app.users u
         WHERE u.is_active
           AND (u.username ILIKE %s ESCAPE '\\' OR u.display_name ILIKE %s ESCAPE '\\')
           AND NOT EXISTS (
               SELECT 1 FROM app.group_members gm
                WHERE gm.group_id = %s AND gm.user_id = u.id
           )
         ORDER BY u.username
         LIMIT %s
        """,
        (pattern, pattern, group_id, SEARCH_LIMIT),
    ).fetchall()


def add_member(conn, user: dict, group_id: int, username: str) -> dict:
    require_leader(conn, group_id, user["id"])
    row = conn.execute(
        "SELECT id, username, display_name FROM app.users WHERE username = %s",
        ((username or "").strip(),),
    ).fetchone()
    if row is None:
        raise NotFoundError(f"账号「{username}」不存在")
    if group_role(conn, group_id, row["id"]) is not None:
        raise ConflictError("该账号已经在群组里")
    conn.execute(
        "INSERT INTO app.group_members (group_id, user_id, role) VALUES (%s, %s, 'member')",
        (group_id, row["id"]),
    )
    return row


def remove_member(conn, user: dict, group_id: int, member_id: int) -> None:
    require_leader(conn, group_id, user["id"])
    if member_id == user["id"]:
        raise ValidationError("组长不能移除自己，请先转移组长")
    if group_role(conn, group_id, member_id) is None:
        raise NotFoundError("该成员不在群组里")
    conn.execute(
        "DELETE FROM app.group_members WHERE group_id = %s AND user_id = %s",
        (group_id, member_id),
    )


def transfer_leader(conn, user: dict, group_id: int, member_id: int) -> None:
    require_leader(conn, group_id, user["id"])
    if member_id == user["id"]:
        raise ValidationError("目标账号已经是组长")
    if group_role(conn, group_id, member_id) is None:
        raise NotFoundError("该成员不在群组里")
    with conn.transaction():
        conn.execute(
            "UPDATE app.group_members SET role = 'member' "
            "WHERE group_id = %s AND user_id = %s",
            (group_id, user["id"]),
        )
        conn.execute(
            "UPDATE app.group_members SET role = 'leader' "
            "WHERE group_id = %s AND user_id = %s",
            (group_id, member_id),
        )
        conn.execute(
            "UPDATE app.study_groups SET owner_id = %s, updated_at = now() WHERE id = %s",
            (member_id, group_id),
        )


# ---------------------------------------------------------------------------
# 群组掌握度：只看聚合，不暴露个人分数；少于 2 人作答视为样本不足
# ---------------------------------------------------------------------------
MIN_RATED_MEMBERS = 2
WEAK_POINTS_PER_COURSE = 5


def mastery_board(conn, user_id: int, group_id: int) -> dict:
    require_member(conn, group_id, user_id)
    rows = conn.execute(
        """
        SELECT course_id, course_code, course_name, knowledge_point_id,
               knowledge_point, rated_members, sample_count, average_score
          FROM app.v_group_mastery
         WHERE group_id = %s
         ORDER BY course_code, average_score ASC NULLS LAST, knowledge_point
        """,
        (group_id,),
    ).fetchall()

    courses: dict[int, dict] = {}
    for row in rows:
        course = courses.setdefault(
            row["course_id"],
            {
                "course_id": row["course_id"],
                "code": row["course_code"],
                "name": row["course_name"],
                "points": [],
                "insufficient": 0,
                "average": None,
            },
        )
        if row["rated_members"] < MIN_RATED_MEMBERS:
            course["insufficient"] += 1
            continue
        course["points"].append(
            {
                "knowledge_point_id": row["knowledge_point_id"],
                "name": row["knowledge_point"],
                "rated_members": row["rated_members"],
                "sample_count": row["sample_count"],
                "average": float(row["average_score"]),
            }
        )

    result = []
    for course in courses.values():
        points = course["points"][:WEAK_POINTS_PER_COURSE]
        course["rated_pairs"] = len(course["points"])
        course["points"] = points
        if points:
            course["average"] = round(
                sum(item["average"] for item in points) / len(points), 1
            )
        result.append(course)

    result.sort(key=lambda item: item["code"])
    overall = [
        item["average"] for item in result if item["average"] is not None
    ]
    return {
        "courses": result,
        "average": round(sum(overall) / len(overall), 1) if overall else None,
        "rated_pairs": sum(item["rated_pairs"] for item in result),
    }

# ---------------------------------------------------------------------------
# 共享与撤销
# ---------------------------------------------------------------------------
def _can_share_course(conn, user_id: int, course_id: int) -> bool:
    return get_course_role(conn, course_id, user_id) is not None


def share_course(conn, user: dict, group_id: int, course_id: int) -> None:
    require_member(conn, group_id, user["id"])
    if not _can_share_course(conn, user["id"], course_id):
        raise PermissionDenied("你没有这门课程的访问权限")
    conn.execute(
        """
        INSERT INTO app.group_courses (group_id, course_id, shared_by)
        VALUES (%s, %s, %s)
        ON CONFLICT (group_id, course_id) DO NOTHING
        """,
        (group_id, course_id, user["id"]),
    )


def share_conversation(conn, user: dict, group_id: int, conversation_id: int) -> None:
    require_member(conn, group_id, user["id"])
    if not can_access_conversation(conn, conversation_id, user["id"]):
        raise PermissionDenied("你没有这个会话的访问权限")
    conn.execute(
        """
        INSERT INTO app.group_conversations (group_id, conversation_id, shared_by)
        VALUES (%s, %s, %s)
        ON CONFLICT (group_id, conversation_id) DO NOTHING
        """,
        (group_id, conversation_id, user["id"]),
    )


def share_knowledge_point(conn, user: dict, group_id: int, point_id: int) -> None:
    require_member(conn, group_id, user["id"])
    row = conn.execute(
        "SELECT course_id FROM app.knowledge_points WHERE id = %s", (point_id,)
    ).fetchone()
    if row is None:
        raise NotFoundError("知识点不存在")
    if not _can_share_course(conn, user["id"], row["course_id"]):
        raise PermissionDenied("你没有这个知识点的访问权限")
    conn.execute(
        """
        INSERT INTO app.group_knowledge_points (group_id, knowledge_point_id, shared_by)
        VALUES (%s, %s, %s)
        ON CONFLICT (group_id, knowledge_point_id) DO NOTHING
        """,
        (group_id, point_id, user["id"]),
    )


def unshare(conn, user: dict, group_id: int, kind: str, resource_id: int) -> None:
    role = require_member(conn, group_id, user["id"])
    table = {
        "course": ("app.group_courses", "course_id"),
        "conversation": ("app.group_conversations", "conversation_id"),
        "knowledge_point": ("app.group_knowledge_points", "knowledge_point_id"),
    }.get(kind)
    if table is None:
        raise ValidationError("共享类型无效")
    table_name, column = table
    row = conn.execute(
        f"SELECT shared_by FROM {table_name} WHERE group_id = %s AND {column} = %s",
        (group_id, resource_id),
    ).fetchone()
    if row is None:
        raise NotFoundError("共享记录不存在")
    if role != "leader" and row["shared_by"] != user["id"]:
        raise PermissionDenied("只有分享者或组长可以撤销共享")
    conn.execute(
        f"DELETE FROM {table_name} WHERE group_id = %s AND {column} = %s",
        (group_id, resource_id),
    )


def shareable_courses(conn, user_id: int, group_id: int) -> list[dict]:
    return conn.execute(
        """
        SELECT c.id, c.code, c.name
          FROM app.courses c
          JOIN app.course_members cm ON cm.course_id = c.id
         WHERE cm.user_id = %s
           AND NOT EXISTS (
               SELECT 1 FROM app.group_courses gc
                WHERE gc.group_id = %s AND gc.course_id = c.id
           )
         ORDER BY c.code
        """,
        (user_id, group_id),
    ).fetchall()


def shareable_conversations(conn, user_id: int, group_id: int) -> list[dict]:
    return conn.execute(
        """
        SELECT v.id, v.title, c.code AS course_code
          FROM app.conversations v
          JOIN app.sources s ON s.id = v.source_id
          LEFT JOIN app.courses c ON c.id = v.course_id
         WHERE (s.owner_id = %s
                OR (v.course_id IS NOT NULL AND EXISTS (
                    SELECT 1 FROM app.course_members cm
                     WHERE cm.course_id = v.course_id AND cm.user_id = %s)))
           AND NOT EXISTS (
               SELECT 1 FROM app.group_conversations gc
                WHERE gc.group_id = %s AND gc.conversation_id = v.id
           )
         ORDER BY v.started_at DESC NULLS LAST, v.id DESC
         LIMIT 50
        """,
        (user_id, user_id, group_id),
    ).fetchall()


def shareable_points(conn, user_id: int, group_id: int) -> list[dict]:
    return conn.execute(
        """
        SELECT kp.id, kp.name, c.code AS course_code
          FROM app.knowledge_points kp
          JOIN app.courses c ON c.id = kp.course_id
          JOIN app.course_members cm ON cm.course_id = kp.course_id
         WHERE cm.user_id = %s
           AND NOT EXISTS (
               SELECT 1 FROM app.group_knowledge_points gkp
                WHERE gkp.group_id = %s AND gkp.knowledge_point_id = kp.id
           )
         ORDER BY c.code, kp.name
         LIMIT 100
        """,
        (user_id, group_id),
    ).fetchall()


def groups_for_conversation(conn, user_id: int, conversation_id: int) -> list[dict]:
    """该会话已共享到、且当前用户是成员的群组（用于组内讨论）。"""
    return conn.execute(
        """
        SELECT g.id, g.name, gc.permission
          FROM app.group_conversations gc
          JOIN app.study_groups g ON g.id = gc.group_id
          JOIN app.group_members gm ON gm.group_id = g.id
         WHERE gc.conversation_id = %s AND gm.user_id = %s
        UNION
        SELECT g.id, g.name, gc.permission
          FROM app.group_courses gc
          JOIN app.study_groups g ON g.id = gc.group_id
          JOIN app.group_members gm ON gm.group_id = g.id
          JOIN app.conversations v ON v.course_id = gc.course_id
         WHERE v.id = %s AND gm.user_id = %s
         ORDER BY name
        """,
        (conversation_id, user_id, conversation_id, user_id),
    ).fetchall()
