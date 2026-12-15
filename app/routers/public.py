from __future__ import annotations

from datetime import datetime
from typing import Optional

from fastapi import APIRouter, Depends, Form, HTTPException, Query, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from sqlalchemy import func, select
from sqlalchemy.orm import Session, selectinload

from app.auth_deps import ensure_csrf
from app.db import get_db
from app.models import (
    AuditionSlot,
    Booking,
    Department,
    EventItem,
    FeedbackMessage,
    Intake,
    NewsItem,
    Program,
    Teacher,
)
from app.services.audit import log_audit
from app.services.notifications import log_email
from app.validators import ValidationError, normalize_phone, validate_email, validate_fio_part
from app.web import render_page

router = APIRouter(tags=["public"])


def _get_active_intake(db: Session) -> Optional[Intake]:
    return db.scalar(
        select(Intake).where(Intake.is_open.is_(True)).order_by(Intake.start_date.desc())
    )


def _upcoming_slots_with_free(
    db: Session,
    *,
    intake_id: Optional[int] = None,
    department_id: Optional[int] = None,
    limit: int = 20,
) -> list[dict]:
    now = datetime.now()
    stmt = (
        select(AuditionSlot)
        .options(selectinload(AuditionSlot.department))
        .where(AuditionSlot.is_active.is_(True))
        .order_by(AuditionSlot.slot_date, AuditionSlot.start_time)
    )
    if intake_id is not None:
        stmt = stmt.where(AuditionSlot.intake_id == intake_id)
    if department_id is not None:
        stmt = stmt.where(AuditionSlot.department_id == department_id)

    slots = db.scalars(stmt).all()
    result = []
    for s in slots:
        if s.starts_at <= now:
            continue
        booked = int(
            db.scalar(
                select(func.count(Booking.id)).where(
                    Booking.slot_id == s.id,
                    Booking.status == "active",
                )
            )
            or 0
        )
        result.append(
            {
                "slot": s,
                "booked": booked,
                "free": max(s.capacity - booked, 0),
            }
        )
        if len(result) >= limit:
            break
    return result


@router.get("/", response_class=HTMLResponse)
def home_page(request: Request, db: Session = Depends(get_db)):
    departments = db.scalars(
        select(Department)
        .options(selectinload(Department.programs))
        .where(Department.is_active.is_(True))
        .order_by(Department.sort_order)
    ).all()
    events = db.scalars(
        select(EventItem)
        .options(selectinload(EventItem.department))
        .where(EventItem.is_published.is_(True))
        .order_by(EventItem.event_date)
        .limit(4)
    ).all()
    news_items = db.scalars(
        select(NewsItem)
        .where(NewsItem.is_published.is_(True))
        .order_by(NewsItem.published_at.desc())
        .limit(5)
    ).all()
    active_intake = _get_active_intake(db)
    total_quota = int(
        db.scalar(select(func.sum(Program.quota_places)).where(Program.is_active.is_(True))) or 0
    )

    return render_page(
        request,
        "public/home.html",
        {
            "departments": departments,
            "events": events,
            "news_lead": news_items[0] if news_items else None,
            "news_rest": news_items[1:] if len(news_items) > 1 else [],
            "active_intake": active_intake,
            "total_quota": total_quota,
        },
        db=db,
    )


@router.get("/about", response_class=HTMLResponse)
def about_page(request: Request, db: Session = Depends(get_db)):
    dept_count = int(db.scalar(select(func.count(Department.id)).where(Department.is_active.is_(True))) or 0)
    teacher_count = int(db.scalar(select(func.count(Teacher.id)).where(Teacher.is_active.is_(True))) or 0)
    return render_page(
        request,
        "public/about.html",
        {
            "dept_count": dept_count,
            "teacher_count": teacher_count,
        },
        db=db,
    )


@router.get("/departments", response_class=HTMLResponse)
def departments_page(
    request: Request,
    ptype: str = Query(default="all"),
    db: Session = Depends(get_db),
):
    if ptype not in ("all", "dpop", "dop"):
        ptype = "all"
    departments = db.scalars(
        select(Department)
        .options(selectinload(Department.programs), selectinload(Department.teachers))
        .where(Department.is_active.is_(True))
        .order_by(Department.sort_order)
    ).all()

    filtered = []
    for d in departments:
        progs = [p for p in d.programs if p.is_active]
        if ptype != "all":
            progs = [p for p in progs if p.program_type == ptype]
        if progs:
            filtered.append({"department": d, "programs": progs})

    return render_page(
        request,
        "public/departments.html",
        {
            "dept_blocks": filtered,
            "ptype": ptype,
            "active_intake": _get_active_intake(db),
        },
        db=db,
    )


@router.get("/departments/{slug}", response_class=HTMLResponse)
def department_detail_page(request: Request, slug: str, db: Session = Depends(get_db)):
    dept = db.scalar(
        select(Department)
        .options(selectinload(Department.programs), selectinload(Department.teachers))
        .where(Department.slug == slug, Department.is_active.is_(True))
    )
    if not dept:
        raise HTTPException(status_code=404, detail="Отделение не найдено")

    active_intake = _get_active_intake(db)
    slots = _upcoming_slots_with_free(
        db,
        intake_id=active_intake.id if active_intake else None,
        department_id=dept.id,
        limit=8,
    )
    programs = [p for p in dept.programs if p.is_active]
    teachers = sorted(
        [t for t in dept.teachers if t.is_active],
        key=lambda t: (not t.is_department_head, t.sort_order, t.full_name),
    )

    return render_page(
        request,
        "public/department_detail.html",
        {
            "department": dept,
            "programs": programs,
            "teachers": teachers,
            "slots": slots,
            "active_intake": active_intake,
        },
        db=db,
    )


@router.get("/teachers", response_class=HTMLResponse)
def teachers_page(
    request: Request,
    dept: str = Query(default=""),
    q: str = Query(default=""),
    db: Session = Depends(get_db),
):
    departments = db.scalars(
        select(Department).where(Department.is_active.is_(True)).order_by(Department.sort_order)
    ).all()
    stmt = (
        select(Teacher)
        .options(selectinload(Teacher.department))
        .where(Teacher.is_active.is_(True))
        .order_by(Teacher.sort_order, Teacher.full_name)
    )
    if dept:
        stmt = stmt.join(Department).where(Department.slug == dept)

    teachers = db.scalars(stmt).all()
    q_clean = q.strip().lower()
    if q_clean:
        teachers = [
            t
            for t in teachers
            if q_clean in t.full_name.lower() or q_clean in t.subjects.lower()
        ]

    return render_page(
        request,
        "public/teachers.html",
        {
            "departments": departments,
            "teachers": teachers,
            "selected_dept": dept,
            "q": q.strip(),
        },
        db=db,
    )


@router.get("/events", response_class=HTMLResponse)
def events_page(
    request: Request,
    filter_type: str = Query(default="all"),
    db: Session = Depends(get_db),
):
    if filter_type not in ("all", "free", "pushkin"):
        filter_type = "all"
    stmt = (
        select(EventItem)
        .options(selectinload(EventItem.department))
        .where(EventItem.is_published.is_(True))
        .order_by(EventItem.event_date)
    )
    if filter_type == "free":
        stmt = stmt.where(EventItem.is_free.is_(True))
    elif filter_type == "pushkin":
        stmt = stmt.where(EventItem.pushkin_card.is_(True))

    events = db.scalars(stmt).all()
    return render_page(
        request,
        "public/events.html",
        {"events": events, "filter_type": filter_type},
        db=db,
    )


@router.get("/news", response_class=HTMLResponse)
def news_list_page(
    request: Request,
    q: str = Query(default=""),
    db: Session = Depends(get_db),
):
    items = db.scalars(
        select(NewsItem)
        .where(NewsItem.is_published.is_(True))
        .order_by(NewsItem.published_at.desc())
    ).all()
    q_clean = q.strip().lower()
    if q_clean:
        items = [
            n
            for n in items
            if q_clean in n.title.lower() or q_clean in n.summary.lower() or q_clean in n.body.lower()
        ]
    return render_page(
        request,
        "public/news.html",
        {"news_items": items, "q": q.strip()},
        db=db,
    )


@router.get("/news/{slug}", response_class=HTMLResponse)
def news_detail_page(request: Request, slug: str, db: Session = Depends(get_db)):
    item = db.scalar(
        select(NewsItem).where(NewsItem.slug == slug, NewsItem.is_published.is_(True))
    )
    if not item:
        raise HTTPException(status_code=404, detail="Новость не найдена")
    recent = db.scalars(
        select(NewsItem)
        .where(NewsItem.is_published.is_(True), NewsItem.id != item.id)
        .order_by(NewsItem.published_at.desc())
        .limit(4)
    ).all()
    return render_page(
        request,
        "public/news_detail.html",
        {"item": item, "recent": recent},
        db=db,
    )


@router.get("/admission", response_class=HTMLResponse)
def admission_page(request: Request, db: Session = Depends(get_db)):
    active_intake = _get_active_intake(db)
    programs = db.scalars(
        select(Program)
        .options(selectinload(Program.department))
        .where(Program.is_active.is_(True))
        .order_by(Program.department_id, Program.duration_years.desc())
    ).all()
    slots = _upcoming_slots_with_free(
        db,
        intake_id=active_intake.id if active_intake else None,
        limit=12,
    )
    return render_page(
        request,
        "public/admission.html",
        {
            "active_intake": active_intake,
            "programs": programs,
            "slots": slots,
        },
        db=db,
    )


@router.get("/svedeniya", response_class=HTMLResponse)
def svedeniya_page(request: Request, db: Session = Depends(get_db)):
    departments = db.scalars(
        select(Department).where(Department.is_active.is_(True)).order_by(Department.sort_order)
    ).all()
    programs = db.scalars(
        select(Program)
        .options(selectinload(Program.department))
        .where(Program.is_active.is_(True))
        .order_by(Program.department_id, Program.duration_years.desc())
    ).all()
    return render_page(
        request,
        "public/svedeniya.html",
        {"departments": departments, "programs": programs},
        db=db,
    )


@router.get("/contacts", response_class=HTMLResponse)
def contacts_page(
    request: Request,
    sent: int = Query(default=0),
    db: Session = Depends(get_db),
):
    return render_page(
        request,
        "public/contacts.html",
        {
            "sent": bool(sent),
            "errors": {},
            "form_data": {},
        },
        db=db,
    )


@router.post("/contacts", response_class=HTMLResponse)
def contacts_submit(
    request: Request,
    sender_name: str = Form(default=""),
    phone: str = Form(default=""),
    email: str = Form(default=""),
    subject: str = Form(default=""),
    message: str = Form(default=""),
    consent_pdn: Optional[str] = Form(default=None),
    website: str = Form(default=""),  # honeypot против спам-ботов
    csrf_token: str = Form(default=""),
    db: Session = Depends(get_db),
):
    ensure_csrf(request, csrf_token)
    # Молчаливая защита honeypot: если скрытое поле заполнено ботом, возвращаем успех без сохранения
    if website.strip():
        return RedirectResponse(url="/contacts?sent=1", status_code=303)

    form_data = {
        "sender_name": sender_name,
        "phone": phone,
        "email": email,
        "subject": subject,
        "message": message,
        "consent_pdn": bool(consent_pdn),
    }
    errors: dict[str, str] = {}

    clean_name = ""
    try:
        # Допускаем имя или ФИО через пробел — валидируем каждое слово
        parts = [p for p in sender_name.strip().split() if p]
        if not parts:
            raise ValidationError("Укажите, как к вам обращаться (кириллицей).", "sender_name")
        clean_name = " ".join(validate_fio_part(p, "sender_name", "Имя и фамилия") for p in parts)
    except ValidationError as exc:
        errors["sender_name"] = exc.message

    clean_phone = ""
    try:
        clean_phone = normalize_phone(phone, field="phone")
    except ValidationError as exc:
        errors["phone"] = exc.message

    clean_email: Optional[str] = None
    try:
        clean_email = validate_email(email, field="email", required=False)
    except ValidationError as exc:
        errors["email"] = exc.message

    clean_subject = subject.strip()
    if len(clean_subject) < 3 or len(clean_subject) > 160:
        errors["subject"] = "Укажите тему обращения (от 3 до 160 символов)."

    clean_message = message.strip()
    if len(clean_message) < 10 or len(clean_message) > 2000:
        errors["message"] = "Текст обращения должен содержать от 10 до 2000 символов."

    if not consent_pdn:
        errors["consent_pdn"] = "Необходимо согласие на обработку персональных данных (152-ФЗ)."

    if errors:
        return render_page(
            request,
            "public/contacts.html",
            {
                "sent": False,
                "errors": errors,
                "form_data": form_data,
            },
            db=db,
            status_code=422,
        )

    fb = FeedbackMessage(
        sender_name=clean_name,
        phone=clean_phone,
        email=clean_email,
        subject=clean_subject,
        message=clean_message,
        status="new",
    )
    db.add(fb)
    db.flush()

    log_audit(
        db,
        action="feedback_created",
        entity_type="feedback",
        entity_id=fb.id,
        actor_role="guest",
        summary=f"Обращение с сайта от {clean_name}: «{clean_subject}»",
        after={"phone": clean_phone, "email": clean_email, "subject": clean_subject},
        ip_address=request.client.host if request.client else None,
    )

    if clean_email:
        log_email(
            db,
            to_email=clean_email,
            subject="ДШИ № 1 г. Балашова: обращение принято",
            body=(
                f"Здравствуйте, {clean_name}! Ваше обращение по теме «{clean_subject}» "
                f"зарегистрировано под номером #{fb.id}. Секретарь школы ответит в рабочее время."
            ),
            related_type="feedback",
            related_id=fb.id,
        )

    db.commit()
    return RedirectResponse(url="/contacts?sent=1", status_code=303)
