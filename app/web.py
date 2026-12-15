from __future__ import annotations

from datetime import date, datetime
from typing import Any, Optional

from fastapi import Request
from fastapi.responses import HTMLResponse
from fastapi.templating import Jinja2Templates
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.config import (
    SCHOOL_ADDRESS,
    SCHOOL_DIRECTOR_PHONE,
    SCHOOL_EMAIL,
    SCHOOL_FULL_NAME,
    SCHOOL_PHONE,
    SCHOOL_SHORT_NAME,
    TEMPLATES_DIR,
)
from app.models import SiteSetting
from app.validators import format_phone_display

RU_MONTHS_GEN = (
    "",
    "января",
    "февраля",
    "марта",
    "апреля",
    "мая",
    "июня",
    "июля",
    "августа",
    "сентября",
    "октября",
    "ноября",
    "декабря",
)


def ru_date(value: date | datetime | None) -> str:
    if not value:
        return "—"
    return f"{value.day} {RU_MONTHS_GEN[value.month]} {value.year}"


def ru_datetime(value: datetime | None) -> str:
    if not value:
        return "—"
    return f"{value.day} {RU_MONTHS_GEN[value.month]} {value.year}, {value.strftime('%H:%M')}"


def ru_short_date(value: date | datetime | None) -> str:
    if not value:
        return "—"
    return value.strftime("%d.%m.%Y")


templates = Jinja2Templates(directory=str(TEMPLATES_DIR))
templates.env.filters["ru_date"] = ru_date
templates.env.filters["ru_datetime"] = ru_datetime
templates.env.filters["ru_short_date"] = ru_short_date
templates.env.filters["phone_fmt"] = format_phone_display


DEFAULT_SITE_SETTINGS = {
    "school_full_name": SCHOOL_FULL_NAME,
    "school_short_name": SCHOOL_SHORT_NAME,
    "address": SCHOOL_ADDRESS,
    "phone_main": SCHOOL_PHONE,
    "phone_director": SCHOOL_DIRECTOR_PHONE,
    "email": SCHOOL_EMAIL,
    "schedule": "Пн–Сб: 08:00 – 20:00, Вс — выходной",
    "inn": "6440012495",
    "kpp": "644001001",
    "ogrn": "1026401587046",
    "vk_url": "https://vk.com/public217151036",
    "tg_url": "https://t.me/dshi1Balashov",
    "ok_url": "https://ok.ru/group/70000001291090",
}


def load_site_settings(db: Optional[Session]) -> dict[str, str]:
    data = dict(DEFAULT_SITE_SETTINGS)
    if db is not None:
        rows = db.scalars(select(SiteSetting)).all()
        for row in rows:
            data[row.key] = row.value
    return data


def render_page(
    request: Request,
    template_name: str,
    context: Optional[dict[str, Any]] = None,
    *,
    db: Optional[Session] = None,
    status_code: int = 200,
) -> HTMLResponse:
    ctx: dict[str, Any] = {
        "request": request,
        "site": load_site_settings(db),
        "current_path": request.url.path,
        "current_user": getattr(request.state, "user", None),
        "csrf_token": getattr(request.state, "csrf_token", ""),
        "unread_count": getattr(request.state, "unread_count", 0),
        "flash": None,
    }
    if context:
        ctx.update(context)
    return templates.TemplateResponse(request, template_name, ctx, status_code=status_code)
