from __future__ import annotations

from datetime import date

from fastapi import APIRouter, Depends, Request
from fastapi.responses import RedirectResponse

from ..auth import require_learner, require_user, verify_csrf
from ..db import get_conn
from ..services import annotation_service, error_book_service
from ..web import add_flash, form_text, render

router = APIRouter(prefix="/error-book")


def _require_student(user: dict) -> None:
    require_learner(user, "管理员不阅读他人消息正文与批注")


def _to_int(value) -> int | None:
    try:
        return int(value) if value not in (None, "") else None
    except (TypeError, ValueError):
        return None


@router.get("")
def error_book(
    request: Request, user=Depends(require_user), conn=Depends(get_conn)
):
    _require_student(user)
    course_id = _to_int(request.query_params.get("course_id"))
    data = error_book_service.collect(conn, user["id"], course_id)
    return render(
        request,
        "error_book/list.html",
        **data,
        courses=error_book_service.course_options(conn, user["id"]),
        course_id=course_id,
        today_date=date.today(),
    )


@router.post("/annotations/{annotation_id}/resolve")
async def resolve_annotation(
    annotation_id: int,
    request: Request,
    user=Depends(require_user),
    conn=Depends(get_conn),
):
    _require_student(user)
    form = await request.form()
    verify_csrf(request, form_text(form, "csrf_token"))
    annotation_service.resolve_annotation(conn, annotation_id, user)
    add_flash(request, "已标记为弄懂了", "success")
    return RedirectResponse("/error-book", status_code=303)
