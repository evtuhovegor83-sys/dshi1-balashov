from __future__ import annotations

import csv
import io
import re
from datetime import date, datetime
from typing import Optional
from urllib.parse import quote

from fastapi import APIRouter, Depends, Form, HTTPException, Query, Request
from fastapi.responses import HTMLResponse, RedirectResponse, Response
from sqlalchemy import delete, func, or_, select
from sqlalchemy.orm import Session, selectinload

from app.auth_deps import ensure_csrf, require_roles
from app.config import CONSENT_PDN_VERSION
from app.db import get_db
from app.models import (
    Application,
    AuditionSlot,
    AuditLog,
    Booking,
    Department,
    EmailOutbox,
    Enrollment,
    EventItem,
    Group,
    Intake,
    NewsItem,
    Program,
    ROLE_ADMIN,
    ROLE_LABELS,
    ROLE_PARENT,
    ROLE_SECRETARY,
    STATUS_AUDITION_PASSED,
    STATUS_AUDITION_SCHEDULED,
    STATUS_DOCS_NEEDED,
    STATUS_DRAFT,
    STATUS_ENROLLED,
    STATUS_LABELS,
    STATUS_NO_SHOW,
    STATUS_REJECTED,
    STATUS_SUBMITTED,
    STATUS_UNDER_REVIEW,
    STATUS_WITHDRAWN,
    SiteSetting,
    Teacher,
    User,
    UserSession,
    utcnow,
)
from app.routers.staff import ENTITY_TYPE_LABELS, _build_applications_query, _parse_optional_int, _safe_csv_cell
from app.security import hash_password
from app.services.audit import log_audit
from app.validators import (
    ValidationError,
    format_phone_display,
    normalize_phone,
    validate_email,
    validate_fio_part,
    validate_password,
)
from app.web import render_page

router = APIRouter(prefix="/admin", tags=["admin"])

SETTING_GROUP_LABELS = {
    "general": "Общие сведения",
    "contacts": "Контакты и режим работы",
    "leadership": "Руководство школы",
    "requisites": "Реквизиты и учредитель",
    "social": "Официальные каналы и соцсети",
}

LOCAL_MEDIA_OPTIONS = [
    ("", "Без изображения"),
    ("/static/img/school_building.jpg", "Здание школы (ул. Пушкина, 88)"),
    ("/static/img/kollektiv.jpg", "Педагогический коллектив"),
    ("/static/img/afisha_toy.jpg", "Афиша: выставка игрушек"),
    ("/static/img/afisha_vocals.jpg", "Афиша: концерт вокального отделения"),
    ("/static/img/afisha_igraem.jpg", "Афиша: фестиваль «Играем вместе»"),
    ("/static/img/afisha_sergeev.jpg", "Афиша: творческий вечер"),
]
ALLOWED_LOCAL_IMAGES = {path for path, _ in LOCAL_MEDIA_OPTIONS if path}

STATUS_PIPELINE_SPEC = [
    (STATUS_SUBMITTED, "navy"),
    (STATUS_UNDER_REVIEW, "navy"),
    (STATUS_DOCS_NEEDED, "warning"),
    (STATUS_AUDITION_SCHEDULED, "accent"),
    (STATUS_AUDITION_PASSED, "success"),
    (STATUS_NO_SHOW, "warning"),
    (STATUS_ENROLLED, "success"),
    (STATUS_REJECTED, "error"),
    (STATUS_WITHDRAWN, "muted"),
]

EMAIL_TYPE_LABELS = {
    "application": "Заявки и статусы",
    "password_reset": "Сброс пароля",
    "feedback": "Ответы на обращения",
    "notification": "Общие уведомления",
}

_RU_TRANSLIT = {
    "а": "a", "б": "b", "в": "v", "г": "g", "д": "d", "е": "e", "ё": "e", "ж": "zh",
    "з": "z", "и": "i", "й": "y", "к": "k", "л": "l", "м": "m", "н": "n", "о": "o",
    "п": "p", "р": "r", "с": "s", "т": "t", "у": "u", "ф": "f", "х": "h", "ц": "ts",
    "ч": "ch", "ш": "sh", "щ": "sch", "ъ": "", "ы": "y", "ь": "", "э": "e", "ю": "yu", "я": "ya",
}


def _slugify_ru(text: str, fallback: str = "item") -> str:
    out = []
    for ch in text.lower():
        if ch in _RU_TRANSLIT:
            out.append(_RU_TRANSLIT[ch])
        elif ("a" <= ch <= "z") or ("0" <= ch <= "9"):
            out.append(ch)
        else:
            out.append("-")
    slug = re.sub(r"-+", "-", "".join(out)).strip("-")
    return (slug[:80] or fallback)


def _unique_slug(db: Session, model_cls, base_slug: str) -> str:
    candidate = base_slug
    idx = 2
    while db.scalar(select(model_cls.id).where(model_cls.slug == candidate)) is not None:
        candidate = f"{base_slug[:70]}-{idx}"
        idx += 1
    return candidate


def _admin_nav_counts(db: Session) -> dict[str, int]:
    emails_total = int(db.scalar(select(func.count(EmailOutbox.id))) or 0)
    return {"admin_emails_total": emails_total}


# ---------------------------------------------------------------------------
# 1. Дашборд статистики
# ---------------------------------------------------------------------------
@router.get("", response_class=HTMLResponse)
def admin_dashboard(
    request: Request,
    user: User = Depends(require_roles(ROLE_ADMIN)),
    db: Session = Depends(get_db),
):
    # Статусы заявок (без черновиков)
    st_rows = db.execute(
        select(Application.status, func.count(Application.id))
        .where(Application.status != STATUS_DRAFT)
        .group_by(Application.status)
    ).all()
    st_map = {st: int(cnt) for st, cnt in st_rows}
    total_apps = sum(st_map.values())
    enrolled_apps = st_map.get(STATUS_ENROLLED, 0)
    submitted_apps = st_map.get(STATUS_SUBMITTED, 0)
    conversion_pct = round((enrolled_apps / total_apps) * 100, 1) if total_apps else 0.0

    max_st = max(st_map.values(), default=1) or 1
    status_bars = []
    for st_key, color_mod in STATUS_PIPELINE_SPEC:
        cnt = st_map.get(st_key, 0)
        status_bars.append(
            {
                "status": st_key,
                "label": STATUS_LABELS[st_key],
                "count": cnt,
                "pct_of_total": round((cnt / total_apps) * 100, 1) if total_apps else 0.0,
                "bar_pct": int(round((cnt / max_st) * 100)) if cnt else 0,
                "color": color_mod,
            }
        )

    # Заявки, слоты и группы по отделениям
    departments = db.scalars(
        select(Department)
        .options(selectinload(Department.programs))
        .where(Department.is_active.is_(True))
        .order_by(Department.sort_order)
    ).all()

    dept_app_rows = db.execute(
        select(Program.department_id, func.count(Application.id))
        .join(Application, Application.program_id == Program.id)
        .where(Application.status != STATUS_DRAFT)
        .group_by(Program.department_id)
    ).all()
    dept_app_map = {did: int(cnt) for did, cnt in dept_app_rows}

    active_slots = db.scalars(
        select(AuditionSlot)
        .options(selectinload(AuditionSlot.bookings))
        .where(AuditionSlot.is_active.is_(True))
    ).all()
    slot_cap_by_dept: dict[int, int] = {}
    slot_booked_by_dept: dict[int, int] = {}
    slot_cnt_by_dept: dict[int, int] = {}
    total_slot_cap = 0
    total_slot_booked = 0
    for s in active_slots:
        booked = sum(1 for b in s.bookings if b.status == "active")
        total_slot_cap += s.capacity
        total_slot_booked += booked
        slot_cap_by_dept[s.department_id] = slot_cap_by_dept.get(s.department_id, 0) + s.capacity
        slot_booked_by_dept[s.department_id] = slot_booked_by_dept.get(s.department_id, 0) + booked
        slot_cnt_by_dept[s.department_id] = slot_cnt_by_dept.get(s.department_id, 0) + 1

    slot_fill_pct = round((total_slot_booked / total_slot_cap) * 100, 1) if total_slot_cap else 0.0

    groups = db.scalars(
        select(Group).options(selectinload(Group.program), selectinload(Group.enrollments))
    ).all()
    grp_cap_by_dept: dict[int, int] = {}
    grp_enr_by_dept: dict[int, int] = {}
    for g in groups:
        did = g.program.department_id
        grp_cap_by_dept[did] = grp_cap_by_dept.get(did, 0) + g.capacity
        grp_enr_by_dept[did] = grp_enr_by_dept.get(did, 0) + len(g.enrollments)

    max_dept_apps = max(dept_app_map.values(), default=1) or 1
    dept_stats = []
    for d in departments:
        acnt = dept_app_map.get(d.id, 0)
        quota = sum(p.quota_places for p in d.programs if p.is_active)
        s_cap = slot_cap_by_dept.get(d.id, 0)
        s_bk = slot_booked_by_dept.get(d.id, 0)
        dept_stats.append(
            {
                "department": d,
                "apps": acnt,
                "bar_pct": int(round((acnt / max_dept_apps) * 100)) if acnt else 0,
                "quota": quota,
                "slots_count": slot_cnt_by_dept.get(d.id, 0),
                "slot_booked": s_bk,
                "slot_cap": s_cap,
                "slot_pct": int(round((s_bk / s_cap) * 100)) if s_cap else 0,
                "grp_enrolled": grp_enr_by_dept.get(d.id, 0),
                "grp_cap": grp_cap_by_dept.get(d.id, 0),
            }
        )

    users_total = int(db.scalar(select(func.count(User.id))) or 0)
    staff_total = int(
        db.scalar(select(func.count(User.id)).where(User.role.in_([ROLE_SECRETARY, ROLE_ADMIN]))) or 0
    )
    open_intakes = int(db.scalar(select(func.count(Intake.id)).where(Intake.is_open.is_(True))) or 0)

    recent_audit = db.scalars(
        select(AuditLog)
        .options(selectinload(AuditLog.actor))
        .order_by(AuditLog.created_at.desc())
        .limit(8)
    ).all()

    return render_page(
        request,
        "admin/dashboard.html",
        {
            **_admin_nav_counts(db),
            "kpi": {
                "total_apps": total_apps,
                "submitted_apps": submitted_apps,
                "enrolled_apps": enrolled_apps,
                "conversion_pct": conversion_pct,
                "slot_booked": total_slot_booked,
                "slot_cap": total_slot_cap,
                "slot_fill_pct": slot_fill_pct,
                "users_total": users_total,
                "staff_total": staff_total,
                "open_intakes": open_intakes,
            },
            "status_bars": status_bars,
            "dept_stats": dept_stats,
            "recent_audit": recent_audit,
        },
        db=db,
    )


# ---------------------------------------------------------------------------
# 2. Пользователи и роли (с защитой себя и последнего активного админа!)
# ---------------------------------------------------------------------------
@router.get("/users", response_class=HTMLResponse)
def admin_users(
    request: Request,
    role: str = Query(default=""),
    active: str = Query(default=""),
    q: str = Query(default=""),
    msg: str = Query(default=""),
    err: str = Query(default=""),
    user: User = Depends(require_roles(ROLE_ADMIN)),
    db: Session = Depends(get_db),
):
    stmt = select(User).order_by(User.role, User.last_name, User.first_name)
    if role in ROLE_LABELS:
        stmt = stmt.where(User.role == role)
    if active == "1":
        stmt = stmt.where(User.is_active.is_(True))
    elif active == "0":
        stmt = stmt.where(User.is_active.is_(False))
    search = q.strip()
    if search:
        like = f"%{search}%"
        stmt = stmt.where(
            or_(
                User.last_name.ilike(like),
                User.first_name.ilike(like),
                User.email.ilike(like),
                User.phone.ilike(like),
            )
        )

    users = db.scalars(stmt).all()
    active_admin_count = int(
        db.scalar(
            select(func.count(User.id)).where(User.role == ROLE_ADMIN, User.is_active.is_(True))
        )
        or 0
    )

    return render_page(
        request,
        "admin/users.html",
        {
            **_admin_nav_counts(db),
            "users": users,
            "role_labels": ROLE_LABELS,
            "active_admin_count": active_admin_count,
            "filters": {"role": role, "active": active, "q": q},
            "msg": msg,
            "err": err,
        },
        db=db,
    )


@router.post("/users/create")
def admin_user_create(
    request: Request,
    last_name: str = Form(default=""),
    first_name: str = Form(default=""),
    patronymic: str = Form(default=""),
    phone: str = Form(default=""),
    email: str = Form(default=""),
    role: str = Form(default=ROLE_SECRETARY),
    password: str = Form(default=""),
    csrf_token: str = Form(default=""),
    user: User = Depends(require_roles(ROLE_ADMIN)),
    db: Session = Depends(get_db),
):
    ensure_csrf(request, csrf_token)
    if role not in ROLE_LABELS:
        return RedirectResponse(url=f"/admin/users?err={quote('Указана недопустимая роль.')}", status_code=303)

    try:
        clean_last = validate_fio_part(last_name, "last_name", "Фамилия", required=True)
        clean_first = validate_fio_part(first_name, "first_name", "Имя", required=True)
        clean_patr = validate_fio_part(patronymic, "patronymic", "Отчество", required=False)
        norm_phone = normalize_phone(phone)
        norm_email = validate_email(email)
        validate_password(password, email=norm_email, phone=norm_phone)
    except ValidationError as exc:
        return RedirectResponse(url=f"/admin/users?err={quote(exc.message)}", status_code=303)

    if db.scalar(select(User.id).where(User.email == norm_email)) is not None:
        return RedirectResponse(
            url=f"/admin/users?err={quote('Пользователь с таким e-mail уже зарегистрирован.')}",
            status_code=303,
        )
    if db.scalar(select(User.id).where(User.phone == norm_phone)) is not None:
        return RedirectResponse(
            url=f"/admin/users?err={quote('Пользователь с таким номером телефона уже зарегистрирован.')}",
            status_code=303,
        )

    new_user = User(
        role=role,
        phone=norm_phone,
        email=norm_email,
        password_hash=hash_password(password),
        last_name=clean_last,
        first_name=clean_first,
        patronymic=clean_patr or None,
        is_active=True,
        consent_pdn=True,
        consent_version=CONSENT_PDN_VERSION,
        consent_at=utcnow(),
    )
    db.add(new_user)
    db.flush()

    log_audit(
        db,
        action="user_created_by_admin",
        entity_type="user",
        entity_id=new_user.id,
        actor=user,
        summary=f"Создана учётная запись {new_user.full_name} ({ROLE_LABELS[role]})",
        after={"user_id": new_user.id, "role": role, "email": norm_email},
        ip_address=request.client.host if request.client else None,
    )
    db.commit()
    return RedirectResponse(
        url=f"/admin/users?msg={quote(f'Пользователь {new_user.full_name} ({ROLE_LABELS[role]}) создан.')}",
        status_code=303,
    )


def _count_other_active_admins(db: Session, exclude_user_id: int) -> int:
    return int(
        db.scalar(
            select(func.count(User.id)).where(
                User.role == ROLE_ADMIN,
                User.is_active.is_(True),
                User.id != exclude_user_id,
            )
        )
        or 0
    )


@router.post("/users/{uid}/role")
def admin_user_change_role(
    request: Request,
    uid: int,
    new_role: str = Form(...),
    csrf_token: str = Form(default=""),
    user: User = Depends(require_roles(ROLE_ADMIN)),
    db: Session = Depends(get_db),
):
    ensure_csrf(request, csrf_token)
    target = db.get(User, uid)
    if target is None:
        raise HTTPException(status_code=404, detail="Пользователь не найден")

    if new_role not in ROLE_LABELS:
        return RedirectResponse(url=f"/admin/users?err={quote('Недопустимая роль.')}", status_code=303)

    if target.id == user.id:
        return RedirectResponse(
            url=f"/admin/users?err={quote('Нельзя изменить собственную роль администратора.')}",
            status_code=303,
        )

    if target.role == ROLE_ADMIN and new_role != ROLE_ADMIN and _count_other_active_admins(db, target.id) == 0:
        return RedirectResponse(
            url=f"/admin/users?err={quote('Нельзя разжаловать последнего активного администратора системы.')}",
            status_code=303,
        )

    prev_role = target.role
    if prev_role == new_role:
        return RedirectResponse(url=f"/admin/users?msg={quote('Роль пользователя не изменилась.')}", status_code=303)

    target.role = new_role
    target.updated_at = utcnow()
    log_audit(
        db,
        action="user_role_changed",
        entity_type="user",
        entity_id=target.id,
        actor=user,
        summary=f"Смена роли {target.full_name}: {ROLE_LABELS[prev_role]} → {ROLE_LABELS[new_role]}",
        before={"role": prev_role},
        after={"role": new_role},
        ip_address=request.client.host if request.client else None,
    )
    db.commit()
    return RedirectResponse(
        url=f"/admin/users?msg={quote(f'Роль пользователя {target.full_name} изменена на «{ROLE_LABELS[new_role]}».')}",
        status_code=303,
    )


@router.post("/users/{uid}/toggle-active")
def admin_user_toggle_active(
    request: Request,
    uid: int,
    csrf_token: str = Form(default=""),
    user: User = Depends(require_roles(ROLE_ADMIN)),
    db: Session = Depends(get_db),
):
    ensure_csrf(request, csrf_token)
    target = db.get(User, uid)
    if target is None:
        raise HTTPException(status_code=404, detail="Пользователь не найден")

    if target.id == user.id:
        return RedirectResponse(
            url=f"/admin/users?err={quote('Нельзя заблокировать собственную учётную запись.')}",
            status_code=303,
        )

    if target.is_active and target.role == ROLE_ADMIN and _count_other_active_admins(db, target.id) == 0:
        return RedirectResponse(
            url=f"/admin/users?err={quote('Нельзя заблокировать последнего активного администратора системы.')}",
            status_code=303,
        )

    prev_active = target.is_active
    target.is_active = not prev_active
    target.updated_at = utcnow()
    if not target.is_active:
        # Немедленно завершаем все активные сессии заблокированного пользователя
        db.execute(delete(UserSession).where(UserSession.user_id == target.id))
    else:
        target.failed_login_attempts = 0
        target.locked_until = None

    log_audit(
        db,
        action="user_unblocked" if target.is_active else "user_blocked",
        entity_type="user",
        entity_id=target.id,
        actor=user,
        summary=f"Учётная запись {target.full_name} {'разблокирована' if target.is_active else 'заблокирована (сессии завершены)'}",
        before={"is_active": prev_active},
        after={"is_active": target.is_active},
        ip_address=request.client.host if request.client else None,
    )
    db.commit()
    note = (
        f"Пользователь {target.full_name} разблокирован."
        if target.is_active
        else f"Пользователь {target.full_name} заблокирован, его активные сессии завершены."
    )
    return RedirectResponse(url=f"/admin/users?msg={quote(note)}", status_code=303)


# ---------------------------------------------------------------------------
# 3. Контент: новости и афиша
# ---------------------------------------------------------------------------
@router.get("/content", response_class=HTMLResponse)
def admin_content(
    request: Request,
    msg: str = Query(default=""),
    err: str = Query(default=""),
    user: User = Depends(require_roles(ROLE_ADMIN)),
    db: Session = Depends(get_db),
):
    news_items = db.scalars(select(NewsItem).order_by(NewsItem.published_at.desc())).all()
    event_items = db.scalars(
        select(EventItem)
        .options(selectinload(EventItem.department))
        .order_by(EventItem.event_date.desc())
    ).all()
    departments = db.scalars(select(Department).order_by(Department.sort_order)).all()

    return render_page(
        request,
        "admin/content.html",
        {
            **_admin_nav_counts(db),
            "news_items": news_items,
            "event_items": event_items,
            "departments": departments,
            "media_options": LOCAL_MEDIA_OPTIONS,
            "today_iso": date.today().isoformat(),
            "msg": msg,
            "err": err,
        },
        db=db,
    )


@router.post("/news")
def admin_news_create(
    request: Request,
    title: str = Form(...),
    summary: str = Form(...),
    body: str = Form(...),
    image_path: str = Form(default=""),
    is_published: str = Form(default=""),
    csrf_token: str = Form(default=""),
    user: User = Depends(require_roles(ROLE_ADMIN)),
    db: Session = Depends(get_db),
):
    ensure_csrf(request, csrf_token)
    clean_title = title.strip()
    clean_summary = summary.strip()
    clean_body = body.strip()
    if len(clean_title) < 4 or len(clean_title) > 200:
        return RedirectResponse(url=f"/admin/content?err={quote('Заголовок новости должен быть от 4 до 200 символов.')}", status_code=303)
    if len(clean_summary) < 10:
        return RedirectResponse(url=f"/admin/content?err={quote('Краткий анонс новости должен быть не короче 10 символов.')}", status_code=303)
    if len(clean_body) < 15:
        return RedirectResponse(url=f"/admin/content?err={quote('Текст новости должен быть не короче 15 символов.')}", status_code=303)

    img = image_path.strip() if image_path.strip() in ALLOWED_LOCAL_IMAGES else None
    slug = _unique_slug(db, NewsItem, _slugify_ru(clean_title, "news"))
    item = NewsItem(
        slug=slug,
        title=clean_title,
        summary=clean_summary,
        body=clean_body,
        image_path=img,
        published_at=utcnow(),
        is_published=bool(is_published),
    )
    db.add(item)
    db.flush()

    log_audit(
        db,
        action="news_created",
        entity_type="news",
        entity_id=item.id,
        actor=user,
        summary=f"Добавлена новость «{item.title}»",
        after={"slug": item.slug, "is_published": item.is_published},
        ip_address=request.client.host if request.client else None,
    )
    db.commit()
    return RedirectResponse(url=f"/admin/content?msg={quote('Новость сохранена.')}", status_code=303)


@router.post("/news/{nid}/toggle")
def admin_news_toggle(
    request: Request,
    nid: int,
    csrf_token: str = Form(default=""),
    user: User = Depends(require_roles(ROLE_ADMIN)),
    db: Session = Depends(get_db),
):
    ensure_csrf(request, csrf_token)
    item = db.get(NewsItem, nid)
    if item is None:
        raise HTTPException(status_code=404, detail="Новость не найдена")
    prev = item.is_published
    item.is_published = not prev
    log_audit(
        db,
        action="news_published" if item.is_published else "news_hidden",
        entity_type="news",
        entity_id=item.id,
        actor=user,
        summary=f"Новость «{item.title}» {'опубликована' if item.is_published else 'скрыта'}",
        before={"is_published": prev},
        after={"is_published": item.is_published},
        ip_address=request.client.host if request.client else None,
    )
    db.commit()
    return RedirectResponse(url=f"/admin/content?msg={quote('Статус публикации новости обновлён.')}", status_code=303)


@router.post("/events")
def admin_event_create(
    request: Request,
    title: str = Form(...),
    department_id: str = Form(default=""),
    event_date: str = Form(...),
    event_time: str = Form(default="17:00"),
    location: str = Form(...),
    description: str = Form(...),
    image_path: str = Form(default=""),
    is_free: str = Form(default=""),
    pushkin_card: str = Form(default=""),
    is_published: str = Form(default=""),
    csrf_token: str = Form(default=""),
    user: User = Depends(require_roles(ROLE_ADMIN)),
    db: Session = Depends(get_db),
):
    ensure_csrf(request, csrf_token)
    clean_title = title.strip()
    clean_loc = location.strip()
    clean_desc = description.strip()
    if len(clean_title) < 4 or len(clean_title) > 200:
        return RedirectResponse(url=f"/admin/content?err={quote('Название события должно быть от 4 до 200 символов.')}", status_code=303)
    if len(clean_loc) < 3 or len(clean_desc) < 10:
        return RedirectResponse(url=f"/admin/content?err={quote('Заполните место проведения и описание события.')}", status_code=303)

    try:
        dt = datetime.fromisoformat(f"{event_date.strip()}T{event_time.strip() or '17:00'}")
    except ValueError:
        return RedirectResponse(url=f"/admin/content?err={quote('Некорректная дата или время события.')}", status_code=303)

    dept_id = _parse_optional_int(department_id)
    if dept_id and db.get(Department, dept_id) is None:
        dept_id = None
    img = image_path.strip() if image_path.strip() in ALLOWED_LOCAL_IMAGES else None
    slug = _unique_slug(db, EventItem, _slugify_ru(clean_title, "event"))

    ev = EventItem(
        slug=slug,
        title=clean_title,
        department_id=dept_id,
        event_date=dt,
        location=clean_loc,
        description=clean_desc,
        pushkin_card=bool(pushkin_card),
        is_free=bool(is_free),
        image_path=img,
        is_published=bool(is_published),
    )
    db.add(ev)
    db.flush()

    log_audit(
        db,
        action="event_created",
        entity_type="event",
        entity_id=ev.id,
        actor=user,
        summary=f"Добавлено событие афиши «{ev.title}» ({dt.strftime('%d.%m.%Y %H:%M')})",
        after={"slug": ev.slug, "is_published": ev.is_published},
        ip_address=request.client.host if request.client else None,
    )
    db.commit()
    return RedirectResponse(url=f"/admin/content?msg={quote('Событие добавлено в афишу.')}", status_code=303)


@router.post("/events/{eid}/toggle")
def admin_event_toggle(
    request: Request,
    eid: int,
    csrf_token: str = Form(default=""),
    user: User = Depends(require_roles(ROLE_ADMIN)),
    db: Session = Depends(get_db),
):
    ensure_csrf(request, csrf_token)
    ev = db.get(EventItem, eid)
    if ev is None:
        raise HTTPException(status_code=404, detail="Событие не найдено")
    prev = ev.is_published
    ev.is_published = not prev
    log_audit(
        db,
        action="event_published" if ev.is_published else "event_hidden",
        entity_type="event",
        entity_id=ev.id,
        actor=user,
        summary=f"Событие «{ev.title}» {'опубликовано' if ev.is_published else 'скрыто'}",
        before={"is_published": prev},
        after={"is_published": ev.is_published},
        ip_address=request.client.host if request.client else None,
    )
    db.commit()
    return RedirectResponse(url=f"/admin/content?msg={quote('Статус публикации события обновлён.')}", status_code=303)


# ---------------------------------------------------------------------------
# 4. Отделения, программы и преподаватели
# ---------------------------------------------------------------------------
@router.get("/departments", response_class=HTMLResponse)
def admin_departments(
    request: Request,
    msg: str = Query(default=""),
    err: str = Query(default=""),
    user: User = Depends(require_roles(ROLE_ADMIN)),
    db: Session = Depends(get_db),
):
    departments = db.scalars(
        select(Department)
        .options(selectinload(Department.programs))
        .order_by(Department.sort_order)
    ).all()
    programs = db.scalars(
        select(Program)
        .options(selectinload(Program.department))
        .order_by(Program.department_id, Program.name)
    ).all()
    teachers = db.scalars(
        select(Teacher)
        .options(selectinload(Teacher.department))
        .order_by(Teacher.department_id, Teacher.sort_order, Teacher.full_name)
    ).all()

    return render_page(
        request,
        "admin/departments.html",
        {
            **_admin_nav_counts(db),
            "departments": departments,
            "programs": programs,
            "teachers": teachers,
            "msg": msg,
            "err": err,
        },
        db=db,
    )


@router.post("/programs/{pid}/update")
def admin_program_update(
    request: Request,
    pid: int,
    quota_places: int = Form(...),
    is_active: str = Form(default=""),
    csrf_token: str = Form(default=""),
    user: User = Depends(require_roles(ROLE_ADMIN)),
    db: Session = Depends(get_db),
):
    ensure_csrf(request, csrf_token)
    prog = db.get(Program, pid)
    if prog is None:
        raise HTTPException(status_code=404, detail="Программа не найдена")
    if quota_places < 0 or quota_places > 500:
        return RedirectResponse(url=f"/admin/departments?err={quote('Квота мест должна быть от 0 до 500.')}", status_code=303)

    before = {"quota_places": prog.quota_places, "is_active": prog.is_active}
    prog.quota_places = quota_places
    prog.is_active = bool(is_active)
    log_audit(
        db,
        action="program_updated",
        entity_type="program",
        entity_id=prog.id,
        actor=user,
        summary=f"Обновлена программа «{prog.name}» (мест: {quota_places}, активна: {'да' if prog.is_active else 'нет'})",
        before=before,
        after={"quota_places": prog.quota_places, "is_active": prog.is_active},
        ip_address=request.client.host if request.client else None,
    )
    db.commit()
    return RedirectResponse(url=f"/admin/departments?msg={quote(f'Программа «{prog.name}» обновлена.')}", status_code=303)


@router.post("/programs")
def admin_program_create(
    request: Request,
    department_id: int = Form(...),
    name: str = Form(...),
    program_type: str = Form(default="dpop"),
    funding_type: str = Form(default="budget"),
    duration_years: int = Form(default=5),
    age_min_months: int = Form(default=78),
    age_max_months: int = Form(default=144),
    quota_places: int = Form(default=10),
    instruments: str = Form(default=""),
    description: str = Form(...),
    csrf_token: str = Form(default=""),
    user: User = Depends(require_roles(ROLE_ADMIN)),
    db: Session = Depends(get_db),
):
    ensure_csrf(request, csrf_token)
    dept = db.get(Department, department_id)
    if dept is None:
        return RedirectResponse(url=f"/admin/departments?err={quote('Отделение не найдено.')}", status_code=303)

    clean_name = name.strip()
    clean_desc = description.strip()
    if len(clean_name) < 3 or len(clean_name) > 160:
        return RedirectResponse(url=f"/admin/departments?err={quote('Название программы должно быть от 3 до 160 символов.')}", status_code=303)
    if program_type not in {"dpop", "dop"} or funding_type not in {"budget", "paid"}:
        return RedirectResponse(url=f"/admin/departments?err={quote('Некорректный тип программы или финансирования.')}", status_code=303)
    if not (1 <= duration_years <= 10) or not (36 <= age_min_months <= age_max_months <= 216):
        return RedirectResponse(url=f"/admin/departments?err={quote('Проверьте срок обучения (1–10 лет) и возрастные границы в месяцах.')}", status_code=303)
    if quota_places < 0 or quota_places > 500 or len(clean_desc) < 10:
        return RedirectResponse(url=f"/admin/departments?err={quote('Проверьте квоту мест (0–500) и описание программы.')}", status_code=303)

    slug = _unique_slug(db, Program, _slugify_ru(clean_name, "program"))
    prog = Program(
        department_id=dept.id,
        slug=slug,
        name=clean_name,
        program_type=program_type,
        funding_type=funding_type,
        duration_years=duration_years,
        age_min_months=age_min_months,
        age_max_months=age_max_months,
        quota_places=quota_places,
        instruments=instruments.strip()[:255] or None,
        description=clean_desc,
        is_active=True,
    )
    db.add(prog)
    db.flush()
    log_audit(
        db,
        action="program_created",
        entity_type="program",
        entity_id=prog.id,
        actor=user,
        summary=f"Добавлена образовательная программа «{prog.name}» ({dept.short_name})",
        after={"slug": prog.slug, "quota_places": quota_places},
        ip_address=request.client.host if request.client else None,
    )
    db.commit()
    return RedirectResponse(url=f"/admin/departments?msg={quote(f'Программа «{prog.name}» добавлена.')}", status_code=303)


@router.post("/teachers")
def admin_teacher_create(
    request: Request,
    department_id: int = Form(...),
    full_name: str = Form(...),
    position: str = Form(default="Преподаватель"),
    subjects: str = Form(...),
    education: str = Form(...),
    category: str = Form(default="высшая"),
    experience_years: int = Form(default=5),
    csrf_token: str = Form(default=""),
    user: User = Depends(require_roles(ROLE_ADMIN)),
    db: Session = Depends(get_db),
):
    ensure_csrf(request, csrf_token)
    dept = db.get(Department, department_id)
    if dept is None:
        return RedirectResponse(url=f"/admin/departments?err={quote('Отделение не найдено.')}", status_code=303)

    clean_name = full_name.strip()
    if len(clean_name) < 5 or len(subjects.strip()) < 3 or len(education.strip()) < 3:
        return RedirectResponse(
            url=f"/admin/departments?err={quote('Заполните ФИО преподавателя, дисциплины и образование.')}",
            status_code=303,
        )
    if experience_years < 0 or experience_years > 70:
        return RedirectResponse(url=f"/admin/departments?err={quote('Стаж работы должен быть от 0 до 70 лет.')}", status_code=303)

    t = Teacher(
        department_id=dept.id,
        full_name=clean_name[:140],
        position=position.strip()[:100] or "Преподаватель",
        subjects=subjects.strip(),
        education=education.strip(),
        category=category.strip()[:40] or "без категории",
        experience_years=experience_years,
        is_active=True,
    )
    db.add(t)
    db.flush()
    log_audit(
        db,
        action="teacher_created",
        entity_type="teacher",
        entity_id=t.id,
        actor=user,
        summary=f"Добавлен преподаватель {t.full_name} ({dept.short_name})",
        after={"teacher_id": t.id, "department_id": dept.id},
        ip_address=request.client.host if request.client else None,
    )
    db.commit()
    return RedirectResponse(url=f"/admin/departments?msg={quote(f'Преподаватель {t.full_name} добавлен.')}", status_code=303)


@router.post("/teachers/{tid}/toggle")
def admin_teacher_toggle(
    request: Request,
    tid: int,
    csrf_token: str = Form(default=""),
    user: User = Depends(require_roles(ROLE_ADMIN)),
    db: Session = Depends(get_db),
):
    ensure_csrf(request, csrf_token)
    t = db.get(Teacher, tid)
    if t is None:
        raise HTTPException(status_code=404, detail="Преподаватель не найден")
    prev = t.is_active
    t.is_active = not prev
    log_audit(
        db,
        action="teacher_activated" if t.is_active else "teacher_deactivated",
        entity_type="teacher",
        entity_id=t.id,
        actor=user,
        summary=f"Преподаватель {t.full_name} {'показан на сайте' if t.is_active else 'скрыт с сайта'}",
        before={"is_active": prev},
        after={"is_active": t.is_active},
        ip_address=request.client.host if request.client else None,
    )
    db.commit()
    return RedirectResponse(url=f"/admin/departments?msg={quote('Статус преподавателя обновлён.')}", status_code=303)


# ---------------------------------------------------------------------------
# 5. Наборы приёма (открытие/закрытие окна подачи заявок и даты)
# ---------------------------------------------------------------------------
@router.get("/intakes", response_class=HTMLResponse)
def admin_intakes(
    request: Request,
    msg: str = Query(default=""),
    err: str = Query(default=""),
    user: User = Depends(require_roles(ROLE_ADMIN)),
    db: Session = Depends(get_db),
):
    intakes = db.scalars(
        select(Intake)
        .options(selectinload(Intake.slots), selectinload(Intake.applications))
        .order_by(Intake.start_date.desc())
    ).all()
    return render_page(
        request,
        "admin/intakes.html",
        {
            **_admin_nav_counts(db),
            "intakes": intakes,
            "today_iso": date.today().isoformat(),
            "msg": msg,
            "err": err,
        },
        db=db,
    )


@router.post("/intakes")
def admin_intake_create(
    request: Request,
    title: str = Form(...),
    academic_year: str = Form(...),
    start_date: str = Form(...),
    end_date: str = Form(...),
    age_cutoff_date: str = Form(...),
    is_open: str = Form(default=""),
    notes: str = Form(default=""),
    csrf_token: str = Form(default=""),
    user: User = Depends(require_roles(ROLE_ADMIN)),
    db: Session = Depends(get_db),
):
    ensure_csrf(request, csrf_token)
    clean_title = title.strip()
    clean_year = academic_year.strip()
    if len(clean_title) < 4 or len(clean_year) < 4:
        return RedirectResponse(url=f"/admin/intakes?err={quote('Заполните название набора и учебный год.')}", status_code=303)
    try:
        sd = date.fromisoformat(start_date.strip())
        ed = date.fromisoformat(end_date.strip())
        cd = date.fromisoformat(age_cutoff_date.strip())
    except ValueError:
        return RedirectResponse(url=f"/admin/intakes?err={quote('Проверьте формат дат набора.')}", status_code=303)
    if ed < sd:
        return RedirectResponse(url=f"/admin/intakes?err={quote('Дата окончания набора не может быть раньше даты начала.')}", status_code=303)

    intake = Intake(
        title=clean_title[:160],
        academic_year=clean_year[:20],
        start_date=sd,
        end_date=ed,
        age_cutoff_date=cd,
        is_open=bool(is_open),
        notes=notes.strip() or None,
    )
    db.add(intake)
    db.flush()
    log_audit(
        db,
        action="intake_created",
        entity_type="intake",
        entity_id=intake.id,
        actor=user,
        summary=f"Создан набор «{intake.title}» ({intake.academic_year})",
        after={"is_open": intake.is_open, "start_date": sd.isoformat(), "end_date": ed.isoformat()},
        ip_address=request.client.host if request.client else None,
    )
    db.commit()
    return RedirectResponse(url=f"/admin/intakes?msg={quote('Приёмная кампания создана.')}", status_code=303)


@router.post("/intakes/{iid}/toggle")
def admin_intake_toggle(
    request: Request,
    iid: int,
    csrf_token: str = Form(default=""),
    user: User = Depends(require_roles(ROLE_ADMIN)),
    db: Session = Depends(get_db),
):
    ensure_csrf(request, csrf_token)
    intake = db.get(Intake, iid)
    if intake is None:
        raise HTTPException(status_code=404, detail="Набор не найден")
    prev = intake.is_open
    intake.is_open = not prev
    log_audit(
        db,
        action="intake_opened" if intake.is_open else "intake_closed",
        entity_type="intake",
        entity_id=intake.id,
        actor=user,
        summary=f"Набор «{intake.title}» {'открыт для подачи заявок' if intake.is_open else 'закрыт'}",
        before={"is_open": prev},
        after={"is_open": intake.is_open},
        ip_address=request.client.host if request.client else None,
    )
    db.commit()
    note = (
        f"Набор «{intake.academic_year}» открыт — форма подачи заявок доступна."
        if intake.is_open
        else f"Набор «{intake.academic_year}» закрыт — приём новых заявок остановлен."
    )
    return RedirectResponse(url=f"/admin/intakes?msg={quote(note)}", status_code=303)


@router.post("/intakes/{iid}/dates")
def admin_intake_update_dates(
    request: Request,
    iid: int,
    start_date: str = Form(...),
    end_date: str = Form(...),
    age_cutoff_date: str = Form(...),
    notes: str = Form(default=""),
    csrf_token: str = Form(default=""),
    user: User = Depends(require_roles(ROLE_ADMIN)),
    db: Session = Depends(get_db),
):
    ensure_csrf(request, csrf_token)
    intake = db.get(Intake, iid)
    if intake is None:
        raise HTTPException(status_code=404, detail="Набор не найден")
    try:
        sd = date.fromisoformat(start_date.strip())
        ed = date.fromisoformat(end_date.strip())
        cd = date.fromisoformat(age_cutoff_date.strip())
    except ValueError:
        return RedirectResponse(url=f"/admin/intakes?err={quote('Проверьте формат дат набора.')}", status_code=303)
    if ed < sd:
        return RedirectResponse(url=f"/admin/intakes?err={quote('Дата окончания не может быть раньше даты начала.')}", status_code=303)

    before = {
        "start_date": intake.start_date.isoformat(),
        "end_date": intake.end_date.isoformat(),
        "age_cutoff_date": intake.age_cutoff_date.isoformat(),
    }
    intake.start_date = sd
    intake.end_date = ed
    intake.age_cutoff_date = cd
    intake.notes = notes.strip() or None
    log_audit(
        db,
        action="intake_dates_updated",
        entity_type="intake",
        entity_id=intake.id,
        actor=user,
        summary=f"Обновлены сроки набора «{intake.academic_year}» ({sd.strftime('%d.%m.%Y')}–{ed.strftime('%d.%m.%Y')})",
        before=before,
        after={"start_date": sd.isoformat(), "end_date": ed.isoformat(), "age_cutoff_date": cd.isoformat()},
        ip_address=request.client.host if request.client else None,
    )
    db.commit()
    return RedirectResponse(url=f"/admin/intakes?msg={quote('Сроки набора обновлены.')}", status_code=303)


# ---------------------------------------------------------------------------
# 6. Журнал действий и CSV-экспорт
# ---------------------------------------------------------------------------
@router.get("/audit", response_class=HTMLResponse)
def admin_audit(
    request: Request,
    entity_type: str = Query(default=""),
    actor_role: str = Query(default=""),
    q: str = Query(default=""),
    user: User = Depends(require_roles(ROLE_ADMIN)),
    db: Session = Depends(get_db),
):
    stmt = (
        select(AuditLog)
        .options(selectinload(AuditLog.actor))
        .order_by(AuditLog.created_at.desc())
    )
    all_entity_labels = {
        **ENTITY_TYPE_LABELS,
        "program": "Программа",
        "teacher": "Преподаватель",
    }
    if entity_type and entity_type in all_entity_labels:
        stmt = stmt.where(AuditLog.entity_type == entity_type)
    if actor_role and actor_role in {ROLE_PARENT, ROLE_SECRETARY, ROLE_ADMIN, "system"}:
        stmt = stmt.where(AuditLog.actor_role == actor_role)
    search = q.strip()
    if search:
        like = f"%{search}%"
        stmt = stmt.where(or_(AuditLog.summary.ilike(like), AuditLog.action.ilike(like)))

    logs = db.scalars(stmt.limit(200)).all()
    return render_page(
        request,
        "admin/audit.html",
        {
            **_admin_nav_counts(db),
            "logs": logs,
            "entity_type_labels": all_entity_labels,
            "role_labels": {**ROLE_LABELS, "system": "Система"},
            "filters": {"entity_type": entity_type, "actor_role": actor_role, "q": q},
        },
        db=db,
    )


@router.get("/export/applications.csv")
def admin_export_applications_csv(
    request: Request,
    status: str = Query(default=""),
    department_id: str = Query(default=""),
    user: User = Depends(require_roles(ROLE_ADMIN)),
    db: Session = Depends(get_db),
):
    dept_id_int = _parse_optional_int(department_id)
    apps = db.scalars(_build_applications_query(status=status, department_id=dept_id_int)).all()

    buf = io.StringIO()
    buf.write("\ufeff")
    writer = csv.writer(buf, delimiter=";", quoting=csv.QUOTE_MINIMAL)
    writer.writerow(
        [
            "Номер заявки",
            "Дата подачи",
            "Статус",
            "ФИО ребёнка",
            "Дата рождения",
            "Отделение",
            "Программа",
            "Набор",
            "Родитель",
            "Телефон",
            "E-mail",
            "Оценка",
            "Группа",
            "Комментарий / причина",
        ]
    )
    for a in apps:
        grp = a.enrollment.group.name if a.enrollment and a.enrollment.group else ""
        writer.writerow(
            [
                _safe_csv_cell(a.number),
                _safe_csv_cell((a.submitted_at or a.created_at).strftime("%d.%m.%Y %H:%M")),
                _safe_csv_cell(a.status_label),
                _safe_csv_cell(a.child.full_name),
                _safe_csv_cell(a.child.birth_date.strftime("%d.%m.%Y")),
                _safe_csv_cell(a.program.department.name),
                _safe_csv_cell(a.program.name),
                _safe_csv_cell(a.intake.academic_year),
                _safe_csv_cell(a.parent.full_name),
                _safe_csv_cell(format_phone_display(a.parent.phone)),
                _safe_csv_cell(a.parent.email),
                _safe_csv_cell(a.audition_score if a.audition_score is not None else ""),
                _safe_csv_cell(grp),
                _safe_csv_cell(a.decision_reason or a.docs_needed_comment or a.staff_comment or ""),
            ]
        )

    log_audit(
        db,
        action="admin_exported_applications_csv",
        entity_type="application",
        entity_id=None,
        actor=user,
        summary=f"Администратор выгрузил заявки в CSV ({len(apps)} записей)",
        after={"count": len(apps)},
        ip_address=request.client.host if request.client else None,
    )
    db.commit()
    filename = f"dshi1_admin_applications_{date.today().strftime('%Y%m%d')}.csv"
    return Response(
        content=buf.getvalue().encode("utf-8"),
        media_type="text/csv; charset=utf-8",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


@router.get("/export/audit.csv")
def admin_export_audit_csv(
    request: Request,
    user: User = Depends(require_roles(ROLE_ADMIN)),
    db: Session = Depends(get_db),
):
    logs = db.scalars(
        select(AuditLog)
        .options(selectinload(AuditLog.actor))
        .order_by(AuditLog.created_at.desc())
        .limit(1000)
    ).all()

    buf = io.StringIO()
    buf.write("\ufeff")
    writer = csv.writer(buf, delimiter=";", quoting=csv.QUOTE_MINIMAL)
    writer.writerow(["ID", "Дата и время", "Пользователь", "Роль", "Действие", "Объект", "ID объекта", "Описание", "IP"])
    for ev in logs:
        writer.writerow(
            [
                ev.id,
                ev.created_at.strftime("%d.%m.%Y %H:%M:%S"),
                _safe_csv_cell(ev.actor.full_name if ev.actor else "Система"),
                _safe_csv_cell(ev.actor_role),
                _safe_csv_cell(ev.action),
                _safe_csv_cell(ev.entity_type),
                ev.entity_id or "",
                _safe_csv_cell(ev.summary),
                _safe_csv_cell(ev.ip_address or ""),
            ]
        )

    log_audit(
        db,
        action="admin_exported_audit_csv",
        entity_type="settings",
        entity_id=None,
        actor=user,
        summary=f"Экспорт журнала аудита в CSV ({len(logs)} записей)",
        ip_address=request.client.host if request.client else None,
    )
    db.commit()
    filename = f"dshi1_audit_log_{date.today().strftime('%Y%m%d')}.csv"
    return Response(
        content=buf.getvalue().encode("utf-8"),
        media_type="text/csv; charset=utf-8",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


# ---------------------------------------------------------------------------
# 7. Журнал исходящих писем (имитация e-mail)
# ---------------------------------------------------------------------------
@router.get("/emails", response_class=HTMLResponse)
def admin_emails(
    request: Request,
    related_type: str = Query(default=""),
    q: str = Query(default=""),
    user: User = Depends(require_roles(ROLE_ADMIN)),
    db: Session = Depends(get_db),
):
    stmt = select(EmailOutbox).order_by(EmailOutbox.created_at.desc())
    if related_type in EMAIL_TYPE_LABELS:
        stmt = stmt.where(EmailOutbox.related_type == related_type)
    search = q.strip()
    if search:
        like = f"%{search}%"
        stmt = stmt.where(
            or_(
                EmailOutbox.to_email.ilike(like),
                EmailOutbox.subject.ilike(like),
                EmailOutbox.body.ilike(like),
            )
        )
    emails = db.scalars(stmt.limit(150)).all()

    return render_page(
        request,
        "admin/emails.html",
        {
            **_admin_nav_counts(db),
            "emails": emails,
            "email_type_labels": EMAIL_TYPE_LABELS,
            "filters": {"related_type": related_type, "q": q},
        },
        db=db,
    )


# ---------------------------------------------------------------------------
# 8. Настройки сайта (контакты, график, реквизиты, руководство)
# ---------------------------------------------------------------------------
@router.get("/settings", response_class=HTMLResponse)
def admin_settings(
    request: Request,
    msg: str = Query(default=""),
    err: str = Query(default=""),
    user: User = Depends(require_roles(ROLE_ADMIN)),
    db: Session = Depends(get_db),
):
    rows = db.scalars(select(SiteSetting).order_by(SiteSetting.group_name, SiteSetting.key)).all()
    grouped: dict[str, list[SiteSetting]] = {k: [] for k in SETTING_GROUP_LABELS}
    for r in rows:
        grouped.setdefault(r.group_name, []).append(r)

    return render_page(
        request,
        "admin/settings.html",
        {
            **_admin_nav_counts(db),
            "grouped_settings": grouped,
            "group_labels": SETTING_GROUP_LABELS,
            "msg": msg,
            "err": err,
        },
        db=db,
    )


@router.post("/settings")
async def admin_settings_save(
    request: Request,
    user: User = Depends(require_roles(ROLE_ADMIN)),
    db: Session = Depends(get_db),
):
    form = await request.form()
    ensure_csrf(request, str(form.get("csrf_token", "")))

    rows = db.scalars(select(SiteSetting)).all()
    before_diff: dict[str, str] = {}
    after_diff: dict[str, str] = {}

    required_keys = {"school_short_name", "school_full_name", "phone_main", "email", "address", "schedule"}
    for row in rows:
        field_name = f"setting__{row.key}"
        if field_name not in form:
            continue
        new_val = str(form.get(field_name, "")).strip()
        if row.key in required_keys and len(new_val) < 3:
            return RedirectResponse(
                url=f"/admin/settings?err={quote(f'Поле «{row.label}» не может быть пустым.')}",
                status_code=303,
            )
        if new_val != row.value:
            before_diff[row.key] = row.value
            after_diff[row.key] = new_val
            row.value = new_val
            row.updated_at = utcnow()

    if after_diff:
        log_audit(
            db,
            action="site_settings_updated",
            entity_type="settings",
            entity_id=None,
            actor=user,
            summary=f"Обновлены настройки сайта ({len(after_diff)} параметров: {', '.join(after_diff.keys())})",
            before=before_diff,
            after=after_diff,
            ip_address=request.client.host if request.client else None,
        )
        db.commit()
        return RedirectResponse(
            url=f"/admin/settings?msg={quote(f'Сохранено изменений: {len(after_diff)}. Изменения сразу видны на сайте.')}",
            status_code=303,
        )

    return RedirectResponse(url=f"/admin/settings?msg={quote('Изменений не обнаружено.')}", status_code=303)
