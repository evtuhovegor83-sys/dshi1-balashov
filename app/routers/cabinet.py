from __future__ import annotations

import uuid
from datetime import date, datetime
from pathlib import Path
from typing import Optional

from fastapi import APIRouter, Depends, File, Form, HTTPException, Query, Request, UploadFile
from fastapi.responses import FileResponse, HTMLResponse, RedirectResponse
from sqlalchemy import func, select
from sqlalchemy.orm import Session, selectinload

from app.auth_deps import ensure_csrf, require_roles
from app.config import CONSENT_PDN_VERSION, UPLOADS_DIR
from app.db import get_db
from app.models import (
    Application,
    AuditionSlot,
    AuditLog,
    BENEFIT_LABELS,
    Booking,
    Child,
    DOC_TYPE_LABELS,
    Department,
    Document,
    Enrollment,
    Group,
    Intake,
    Notification,
    Program,
    ROLE_ADMIN,
    ROLE_PARENT,
    ROLE_SECRETARY,
    STATUS_AUDITION_SCHEDULED,
    STATUS_DOCS_NEEDED,
    STATUS_DRAFT,
    STATUS_NO_SHOW,
    STATUS_SUBMITTED,
    STATUS_UNDER_REVIEW,
    STATUS_WITHDRAWN,
    User,
    utcnow,
)
from app.security import hash_password, verify_password
from app.services.applications import (
    ApplicationError,
    create_application,
    transition_application_status,
)
from app.services.audit import log_audit
from app.services.slots import SlotError, book_audition_slot, cancel_booking
from app.validators import (
    ValidationError,
    calc_age_months,
    normalize_phone,
    validate_birth_cert,
    validate_birth_date,
    validate_email,
    validate_fio_part,
    validate_password,
    validate_snils,
    validate_uploaded_file,
)
from app.web import render_page

router = APIRouter(prefix="/cabinet", tags=["cabinet"])


def _get_open_intake(db: Session) -> Optional[Intake]:
    return db.scalar(
        select(Intake).where(Intake.is_open.is_(True)).order_by(Intake.start_date.desc())
    )


def _get_owned_application(db: Session, app_id: int, user: User) -> Application:
    """Строгая проверка владельца заявки: чужая заявка всегда возвращает 404."""
    app_obj = db.scalar(
        select(Application)
        .options(
            selectinload(Application.child),
            selectinload(Application.program).selectinload(Program.department),
            selectinload(Application.intake),
            selectinload(Application.bookings).selectinload(Booking.slot),
            selectinload(Application.documents),
            selectinload(Application.enrollment).selectinload(Enrollment.group),
        )
        .where(Application.id == app_id, Application.parent_id == user.id)
    )
    if app_obj is None:
        raise HTTPException(status_code=404, detail="Заявка не найдена")
    return app_obj


def _available_slots_for_department(
    db: Session, intake_id: int, department_id: int
) -> list[dict]:
    now = datetime.now()
    slots = db.scalars(
        select(AuditionSlot)
        .where(
            AuditionSlot.intake_id == intake_id,
            AuditionSlot.department_id == department_id,
            AuditionSlot.is_active.is_(True),
        )
        .order_by(AuditionSlot.slot_date, AuditionSlot.start_time)
    ).all()
    items = []
    for s in slots:
        if s.starts_at <= now:
            continue
        booked = int(
            db.scalar(
                select(func.count(Booking.id)).where(
                    Booking.slot_id == s.id, Booking.status == "active"
                )
            )
            or 0
        )
        items.append({"slot": s, "booked": booked, "free": max(s.capacity - booked, 0)})
    return items


# ---------------------------------------------------------------------------
# 1. Обзор кабинета родителя
# ---------------------------------------------------------------------------
@router.get("", response_class=HTMLResponse)
def cabinet_overview(
    request: Request,
    welcome: int = Query(default=0),
    user: User = Depends(require_roles(ROLE_PARENT)),
    db: Session = Depends(get_db),
):
    children = db.scalars(
        select(Child).where(Child.parent_id == user.id).order_by(Child.created_at.desc())
    ).all()
    applications = db.scalars(
        select(Application)
        .options(
            selectinload(Application.child),
            selectinload(Application.program).selectinload(Program.department),
            selectinload(Application.bookings).selectinload(Booking.slot),
        )
        .where(Application.parent_id == user.id)
        .order_by(Application.updated_at.desc())
    ).all()
    notifications = db.scalars(
        select(Notification)
        .where(Notification.user_id == user.id)
        .order_by(Notification.created_at.desc())
        .limit(5)
    ).all()

    upcoming_bookings = []
    now = datetime.now()
    for a in applications:
        ab = a.active_booking
        if ab and ab.slot and ab.slot.starts_at > now:
            upcoming_bookings.append((ab.slot.starts_at, a, ab))
    upcoming_bookings.sort(key=lambda x: x[0])

    return render_page(
        request,
        "cabinet/overview.html",
        {
            "welcome": bool(welcome),
            "children": children,
            "applications": applications,
            "notifications": notifications,
            "next_audition": upcoming_bookings[0] if upcoming_bookings else None,
            "active_intake": _get_open_intake(db),
        },
        db=db,
    )


# ---------------------------------------------------------------------------
# 2. Мои дети (список, добавление, редактирование)
# ---------------------------------------------------------------------------
@router.get("/children", response_class=HTMLResponse)
def children_list(
    request: Request,
    saved: int = Query(default=0),
    user: User = Depends(require_roles(ROLE_PARENT)),
    db: Session = Depends(get_db),
):
    children = db.scalars(
        select(Child).where(Child.parent_id == user.id).order_by(Child.created_at.desc())
    ).all()
    return render_page(
        request,
        "cabinet/children.html",
        {
            "children": children,
            "saved": bool(saved),
            "errors": {},
            "form_data": {},
            "benefit_labels": BENEFIT_LABELS,
        },
        db=db,
    )


def _validate_child_form(
    db: Session,
    *,
    parent_id: int,
    last_name: str,
    first_name: str,
    patronymic: str,
    birth_date_raw: str,
    birth_cert_series: str,
    birth_cert_number: str,
    snils: str,
    school_info: str,
    address: str,
    benefit_category: str,
    exclude_child_id: Optional[int] = None,
) -> tuple[dict, dict[str, str]]:
    errors: dict[str, str] = {}
    cleaned: dict = {}

    try:
        cleaned["last_name"] = validate_fio_part(last_name, "last_name", "Фамилия ребёнка", required=True)
    except ValidationError as exc:
        errors["last_name"] = exc.message

    try:
        cleaned["first_name"] = validate_fio_part(first_name, "first_name", "Имя ребёнка", required=True)
    except ValidationError as exc:
        errors["first_name"] = exc.message

    try:
        cleaned["patronymic"] = validate_fio_part(patronymic, "patronymic", "Отчество ребёнка", required=False)
    except ValidationError as exc:
        errors["patronymic"] = exc.message

    try:
        dob = date.fromisoformat(birth_date_raw.strip())
        cleaned["birth_date"] = validate_birth_date(dob, "birth_date")
    except ValueError:
        errors["birth_date"] = "Укажите корректную дату рождения."
    except ValidationError as exc:
        errors["birth_date"] = exc.message

    try:
        ser, num = validate_birth_cert(birth_cert_series, birth_cert_number)
        cleaned["birth_cert_series"] = ser
        cleaned["birth_cert_number"] = num
    except ValidationError as exc:
        errors[exc.field or "birth_cert_series"] = exc.message

    try:
        cleaned["snils"] = validate_snils(snils, "snils")
    except ValidationError as exc:
        errors["snils"] = exc.message

    cleaned["school_info"] = school_info.strip()[:150] or None
    cleaned["address"] = address.strip()[:250] or None
    cleaned["benefit_category"] = benefit_category if benefit_category in BENEFIT_LABELS else "none"

    # Проверка дубля ребёнка у одного родителя
    if not any(k in errors for k in ("last_name", "first_name", "patronymic", "birth_date")):
        stmt = select(Child).where(
            Child.parent_id == parent_id,
            Child.last_name == cleaned["last_name"],
            Child.first_name == cleaned["first_name"],
            Child.patronymic == cleaned["patronymic"],
            Child.birth_date == cleaned["birth_date"],
        )
        if exclude_child_id is not None:
            stmt = stmt.where(Child.id != exclude_child_id)
        if db.scalar(stmt) is not None:
            errors["_form"] = "Ребёнок с таким ФИО и датой рождения уже добавлен в ваш профиль."

    return cleaned, errors


@router.post("/children", response_class=HTMLResponse)
def children_create(
    request: Request,
    last_name: str = Form(default=""),
    first_name: str = Form(default=""),
    patronymic: str = Form(default=""),
    birth_date: str = Form(default=""),
    birth_cert_series: str = Form(default=""),
    birth_cert_number: str = Form(default=""),
    snils: str = Form(default=""),
    school_info: str = Form(default=""),
    address: str = Form(default=""),
    benefit_category: str = Form(default="none"),
    csrf_token: str = Form(default=""),
    user: User = Depends(require_roles(ROLE_PARENT)),
    db: Session = Depends(get_db),
):
    ensure_csrf(request, csrf_token)
    form_data = {
        "last_name": last_name,
        "first_name": first_name,
        "patronymic": patronymic,
        "birth_date": birth_date,
        "birth_cert_series": birth_cert_series,
        "birth_cert_number": birth_cert_number,
        "snils": snils,
        "school_info": school_info,
        "address": address,
        "benefit_category": benefit_category,
    }
    cleaned, errors = _validate_child_form(
        db,
        parent_id=user.id,
        last_name=last_name,
        first_name=first_name,
        patronymic=patronymic,
        birth_date_raw=birth_date,
        birth_cert_series=birth_cert_series,
        birth_cert_number=birth_cert_number,
        snils=snils,
        school_info=school_info,
        address=address,
        benefit_category=benefit_category,
    )

    if errors:
        children = db.scalars(
            select(Child).where(Child.parent_id == user.id).order_by(Child.created_at.desc())
        ).all()
        return render_page(
            request,
            "cabinet/children.html",
            {
                "children": children,
                "saved": False,
                "errors": errors,
                "form_data": form_data,
                "benefit_labels": BENEFIT_LABELS,
            },
            db=db,
            status_code=422,
        )

    child = Child(parent_id=user.id, **cleaned)
    db.add(child)
    db.flush()
    log_audit(
        db,
        action="child_created",
        entity_type="child",
        entity_id=child.id,
        actor=user,
        summary=f"Добавлен профиль ребёнка: {child.full_name}",
        ip_address=request.client.host if request.client else None,
    )
    db.commit()
    return RedirectResponse(url="/cabinet/children?saved=1", status_code=303)


@router.get("/children/{child_id}/edit", response_class=HTMLResponse)
def child_edit_page(
    request: Request,
    child_id: int,
    user: User = Depends(require_roles(ROLE_PARENT)),
    db: Session = Depends(get_db),
):
    child = db.scalar(select(Child).where(Child.id == child_id, Child.parent_id == user.id))
    if child is None:
        raise HTTPException(status_code=404, detail="Профиль ребёнка не найден")

    return render_page(
        request,
        "cabinet/child_edit.html",
        {
            "child": child,
            "errors": {},
            "form_data": {
                "last_name": child.last_name,
                "first_name": child.first_name,
                "patronymic": child.patronymic,
                "birth_date": child.birth_date.isoformat(),
                "birth_cert_series": child.birth_cert_series,
                "birth_cert_number": child.birth_cert_number,
                "snils": child.snils or "",
                "school_info": child.school_info or "",
                "address": child.address or "",
                "benefit_category": child.benefit_category,
            },
            "benefit_labels": BENEFIT_LABELS,
        },
        db=db,
    )


@router.post("/children/{child_id}/edit", response_class=HTMLResponse)
def child_edit_submit(
    request: Request,
    child_id: int,
    last_name: str = Form(default=""),
    first_name: str = Form(default=""),
    patronymic: str = Form(default=""),
    birth_date: str = Form(default=""),
    birth_cert_series: str = Form(default=""),
    birth_cert_number: str = Form(default=""),
    snils: str = Form(default=""),
    school_info: str = Form(default=""),
    address: str = Form(default=""),
    benefit_category: str = Form(default="none"),
    csrf_token: str = Form(default=""),
    user: User = Depends(require_roles(ROLE_PARENT)),
    db: Session = Depends(get_db),
):
    ensure_csrf(request, csrf_token)
    child = db.scalar(select(Child).where(Child.id == child_id, Child.parent_id == user.id))
    if child is None:
        raise HTTPException(status_code=404, detail="Профиль ребёнка не найден")

    form_data = {
        "last_name": last_name,
        "first_name": first_name,
        "patronymic": patronymic,
        "birth_date": birth_date,
        "birth_cert_series": birth_cert_series,
        "birth_cert_number": birth_cert_number,
        "snils": snils,
        "school_info": school_info,
        "address": address,
        "benefit_category": benefit_category,
    }
    cleaned, errors = _validate_child_form(
        db,
        parent_id=user.id,
        last_name=last_name,
        first_name=first_name,
        patronymic=patronymic,
        birth_date_raw=birth_date,
        birth_cert_series=birth_cert_series,
        birth_cert_number=birth_cert_number,
        snils=snils,
        school_info=school_info,
        address=address,
        benefit_category=benefit_category,
        exclude_child_id=child.id,
    )

    if errors:
        return render_page(
            request,
            "cabinet/child_edit.html",
            {
                "child": child,
                "errors": errors,
                "form_data": form_data,
                "benefit_labels": BENEFIT_LABELS,
            },
            db=db,
            status_code=422,
        )

    for k, v in cleaned.items():
        setattr(child, k, v)
    log_audit(
        db,
        action="child_updated",
        entity_type="child",
        entity_id=child.id,
        actor=user,
        summary=f"Обновлён профиль ребёнка: {child.full_name}",
        ip_address=request.client.host if request.client else None,
    )
    db.commit()
    return RedirectResponse(url="/cabinet/children?saved=1", status_code=303)


# ---------------------------------------------------------------------------
# 3. Мастер подачи заявки (4 шага: Ребёнок -> Программа -> Прослушивание -> Документы и согласие)
# ---------------------------------------------------------------------------
@router.get("/apply", response_class=HTMLResponse)
def apply_step1_or_2(
    request: Request,
    step: int = Query(default=1),
    child_id: Optional[int] = Query(default=None),
    program_id: Optional[int] = Query(default=None),
    user: User = Depends(require_roles(ROLE_PARENT)),
    db: Session = Depends(get_db),
):
    intake = _get_open_intake(db)
    children = db.scalars(
        select(Child).where(Child.parent_id == user.id).order_by(Child.created_at.desc())
    ).all()

    if not intake:
        return render_page(
            request,
            "cabinet/apply_closed.html",
            {"active_intake": None},
            db=db,
        )

    selected_child = None
    if child_id is not None:
        selected_child = db.scalar(select(Child).where(Child.id == child_id, Child.parent_id == user.id))
        if selected_child is None:
            raise HTTPException(status_code=404, detail="Профиль ребёнка не найден")

    if step == 2 and selected_child is not None:
        age_m = calc_age_months(selected_child.birth_date, intake.age_cutoff_date)
        age_years, age_rem = divmod(max(age_m, 0), 12)
        departments = db.scalars(
            select(Department)
            .options(selectinload(Department.programs))
            .where(Department.is_active.is_(True))
            .order_by(Department.sort_order)
        ).all()
        dept_programs = []
        for d in departments:
            p_rows = []
            for p in d.programs:
                if not p.is_active:
                    continue
                eligible = p.age_min_months <= age_m <= p.age_max_months
                p_rows.append({"program": p, "eligible": eligible})
            if p_rows:
                dept_programs.append({"department": d, "programs": p_rows})

        return render_page(
            request,
            "cabinet/apply_step2.html",
            {
                "intake": intake,
                "child": selected_child,
                "age_years": age_years,
                "age_rem": age_rem,
                "dept_programs": dept_programs,
                "selected_program_id": program_id,
                "errors": {},
                "form_data": {},
            },
            db=db,
        )

    # Шаг 1: выбор ребёнка
    children_with_age = []
    for ch in children:
        am = calc_age_months(ch.birth_date, intake.age_cutoff_date)
        ay, ar = divmod(max(am, 0), 12)
        children_with_age.append({"child": ch, "age_years": ay, "age_rem": ar})

    return render_page(
        request,
        "cabinet/apply_step1.html",
        {
            "intake": intake,
            "children_with_age": children_with_age,
            "program_id": program_id,
        },
        db=db,
    )


@router.post("/apply/draft", response_class=HTMLResponse)
def apply_create_draft(
    request: Request,
    child_id: int = Form(...),
    program_id: int = Form(...),
    instrument_choice: str = Form(default=""),
    parent_comment: str = Form(default=""),
    csrf_token: str = Form(default=""),
    user: User = Depends(require_roles(ROLE_PARENT)),
    db: Session = Depends(get_db),
):
    ensure_csrf(request, csrf_token)
    intake = _get_open_intake(db)
    if not intake:
        return render_page(request, "cabinet/apply_closed.html", {"active_intake": None}, db=db, status_code=400)

    child = db.scalar(select(Child).where(Child.id == child_id, Child.parent_id == user.id))
    if child is None:
        raise HTTPException(status_code=404, detail="Профиль ребёнка не найден")
    program = db.get(Program, program_id)
    if program is None or not program.is_active:
        raise HTTPException(status_code=404, detail="Программа не найдена")

    try:
        app_obj = create_application(
            db,
            parent=user,
            child=child,
            program=program,
            intake=intake,
            instrument_choice=instrument_choice,
            parent_comment=parent_comment,
            submit_immediately=False,
            consent_pdn=False,
            ip_address=request.client.host if request.client else None,
        )
        db.commit()
    except (ApplicationError, ValidationError) as exc:
        db.rollback()
        age_m = calc_age_months(child.birth_date, intake.age_cutoff_date)
        age_years, age_rem = divmod(max(age_m, 0), 12)
        departments = db.scalars(
            select(Department)
            .options(selectinload(Department.programs))
            .where(Department.is_active.is_(True))
            .order_by(Department.sort_order)
        ).all()
        dept_programs = [
            {
                "department": d,
                "programs": [
                    {"program": p, "eligible": p.age_min_months <= age_m <= p.age_max_months}
                    for p in d.programs
                    if p.is_active
                ],
            }
            for d in departments
            if any(p.is_active for p in d.programs)
        ]
        return render_page(
            request,
            "cabinet/apply_step2.html",
            {
                "intake": intake,
                "child": child,
                "age_years": age_years,
                "age_rem": age_rem,
                "dept_programs": dept_programs,
                "selected_program_id": program_id,
                "errors": {"program_id": str(exc)},
                "form_data": {"instrument_choice": instrument_choice, "parent_comment": parent_comment},
            },
            db=db,
            status_code=422,
        )

    return RedirectResponse(url=f"/cabinet/applications/{app_obj.id}/wizard/slot", status_code=303)


@router.get("/applications/{app_id}/wizard/slot", response_class=HTMLResponse)
def apply_step3_slot(
    request: Request,
    app_id: int,
    user: User = Depends(require_roles(ROLE_PARENT)),
    db: Session = Depends(get_db),
):
    app_obj = _get_owned_application(db, app_id, user)
    if app_obj.status != STATUS_DRAFT:
        return RedirectResponse(url=f"/cabinet/applications/{app_obj.id}", status_code=303)

    slots = _available_slots_for_department(db, app_obj.intake_id, app_obj.program.department_id)
    return render_page(
        request,
        "cabinet/apply_step3.html",
        {"app_obj": app_obj, "slots": slots, "error_msg": ""},
        db=db,
    )


@router.get("/applications/{app_id}/wizard/submit", response_class=HTMLResponse)
def apply_step4_page(
    request: Request,
    app_id: int,
    slot_id: Optional[int] = Query(default=None),
    doc_uploaded: int = Query(default=0),
    user: User = Depends(require_roles(ROLE_PARENT)),
    db: Session = Depends(get_db),
):
    app_obj = _get_owned_application(db, app_id, user)
    if app_obj.status != STATUS_DRAFT:
        return RedirectResponse(url=f"/cabinet/applications/{app_obj.id}", status_code=303)

    selected_slot = db.get(AuditionSlot, slot_id) if slot_id else None
    if selected_slot and selected_slot.department_id != app_obj.program.department_id:
        selected_slot = None

    return render_page(
        request,
        "cabinet/apply_step4.html",
        {
            "app_obj": app_obj,
            "selected_slot": selected_slot,
            "doc_types": DOC_TYPE_LABELS,
            "doc_uploaded": bool(doc_uploaded),
            "errors": {},
        },
        db=db,
    )


@router.post("/applications/{app_id}/wizard/submit", response_class=HTMLResponse)
def apply_step4_submit(
    request: Request,
    app_id: int,
    slot_id: Optional[int] = Form(default=None),
    consent_pdn: Optional[str] = Form(default=None),
    csrf_token: str = Form(default=""),
    user: User = Depends(require_roles(ROLE_PARENT)),
    db: Session = Depends(get_db),
):
    ensure_csrf(request, csrf_token)
    app_obj = _get_owned_application(db, app_id, user)
    if app_obj.status != STATUS_DRAFT:
        return RedirectResponse(url=f"/cabinet/applications/{app_obj.id}", status_code=303)

    errors: dict[str, str] = {}
    if not consent_pdn:
        errors["consent_pdn"] = "Для отправки заявления необходимо согласие на обработку персональных данных (152-ФЗ)."

    selected_slot = db.get(AuditionSlot, slot_id) if slot_id else None
    if errors:
        return render_page(
            request,
            "cabinet/apply_step4.html",
            {
                "app_obj": app_obj,
                "selected_slot": selected_slot,
                "doc_types": DOC_TYPE_LABELS,
                "doc_uploaded": False,
                "errors": errors,
            },
            db=db,
            status_code=422,
        )

    app_obj.consent_pdn = True
    app_obj.consent_version = CONSENT_PDN_VERSION
    app_obj.consent_at = utcnow()
    try:
        transition_application_status(
            db,
            application=app_obj,
            new_status=STATUS_SUBMITTED,
            actor=user,
            ip_address=request.client.host if request.client else None,
        )
        db.commit()
    except ApplicationError as exc:
        db.rollback()
        return render_page(
            request,
            "cabinet/apply_step4.html",
            {
                "app_obj": app_obj,
                "selected_slot": selected_slot,
                "doc_types": DOC_TYPE_LABELS,
                "doc_uploaded": False,
                "errors": {"_form": str(exc)},
            },
            db=db,
            status_code=422,
        )

    # Если на шаге 3 родитель выбрал слот — сразу бронируем его атомарно!
    slot_warning = ""
    if slot_id:
        try:
            book_audition_slot(
                db,
                application_id=app_obj.id,
                slot_id=slot_id,
                actor=user,
                ip_address=request.client.host if request.client else None,
            )
        except SlotError as exc:
            slot_warning = f"&slot_err={exc}"

    return RedirectResponse(
        url=f"/cabinet/applications/{app_obj.id}?submitted=1{slot_warning}", status_code=303
    )


# ---------------------------------------------------------------------------
# 4. Мои заявки: список, карточка с таймлайном, слоты, документы, отзыв
# ---------------------------------------------------------------------------
@router.get("/applications", response_class=HTMLResponse)
def applications_list(
    request: Request,
    user: User = Depends(require_roles(ROLE_PARENT)),
    db: Session = Depends(get_db),
):
    apps = db.scalars(
        select(Application)
        .options(
            selectinload(Application.child),
            selectinload(Application.program).selectinload(Program.department),
            selectinload(Application.bookings).selectinload(Booking.slot),
            selectinload(Application.enrollment).selectinload(Enrollment.group),
        )
        .where(Application.parent_id == user.id)
        .order_by(Application.created_at.desc())
    ).all()
    return render_page(
        request,
        "cabinet/applications.html",
        {"applications": apps, "active_intake": _get_open_intake(db)},
        db=db,
    )


@router.get("/applications/{app_id}", response_class=HTMLResponse)
def application_detail(
    request: Request,
    app_id: int,
    submitted: int = Query(default=0),
    msg: str = Query(default=""),
    err: str = Query(default=""),
    slot_err: str = Query(default=""),
    user: User = Depends(require_roles(ROLE_PARENT)),
    db: Session = Depends(get_db),
):
    app_obj = _get_owned_application(db, app_id, user)
    timeline = db.scalars(
        select(AuditLog)
        .where(AuditLog.entity_type == "application", AuditLog.entity_id == app_obj.id)
        .order_by(AuditLog.created_at.desc())
    ).all()

    can_book_slot = (
        app_obj.intake.is_open
        and (
            app_obj.status in {STATUS_SUBMITTED, STATUS_UNDER_REVIEW, STATUS_AUDITION_SCHEDULED}
            or (app_obj.status == STATUS_NO_SHOW and not app_obj.reschedule_after_noshow_used)
        )
    )
    available_slots = (
        _available_slots_for_department(db, app_obj.intake_id, app_obj.program.department_id)
        if can_book_slot
        else []
    )
    can_withdraw = app_obj.status in {
        STATUS_SUBMITTED,
        STATUS_UNDER_REVIEW,
        STATUS_DOCS_NEEDED,
        STATUS_AUDITION_SCHEDULED,
        STATUS_NO_SHOW,
    }
    can_upload_docs = app_obj.status in {
        STATUS_DRAFT,
        STATUS_SUBMITTED,
        STATUS_UNDER_REVIEW,
        STATUS_DOCS_NEEDED,
        STATUS_AUDITION_SCHEDULED,
    }

    return render_page(
        request,
        "cabinet/application_detail.html",
        {
            "app_obj": app_obj,
            "timeline": timeline,
            "available_slots": available_slots,
            "can_book_slot": can_book_slot,
            "can_withdraw": can_withdraw,
            "can_upload_docs": can_upload_docs,
            "doc_types": DOC_TYPE_LABELS,
            "submitted": bool(submitted),
            "msg": msg,
            "err": err or slot_err,
        },
        db=db,
    )


@router.post("/applications/{app_id}/book-slot")
def application_book_slot(
    request: Request,
    app_id: int,
    slot_id: int = Form(...),
    csrf_token: str = Form(default=""),
    user: User = Depends(require_roles(ROLE_PARENT)),
    db: Session = Depends(get_db),
):
    ensure_csrf(request, csrf_token)
    _get_owned_application(db, app_id, user)
    try:
        book_audition_slot(
            db,
            application_id=app_id,
            slot_id=slot_id,
            actor=user,
            ip_address=request.client.host if request.client else None,
        )
    except SlotError as exc:
        from urllib.parse import quote
        return RedirectResponse(
            url=f"/cabinet/applications/{app_id}?err={quote(str(exc))}", status_code=303
        )
    from urllib.parse import quote
    return RedirectResponse(
        url=f"/cabinet/applications/{app_id}?msg={quote('Время прослушивания успешно закреплено.')}",
        status_code=303,
    )


@router.post("/applications/{app_id}/cancel-slot")
def application_cancel_slot(
    request: Request,
    app_id: int,
    csrf_token: str = Form(default=""),
    user: User = Depends(require_roles(ROLE_PARENT)),
    db: Session = Depends(get_db),
):
    ensure_csrf(request, csrf_token)
    _get_owned_application(db, app_id, user)
    from urllib.parse import quote
    try:
        cancel_booking(
            db,
            application_id=app_id,
            actor=user,
            ip_address=request.client.host if request.client else None,
        )
    except SlotError as exc:
        return RedirectResponse(
            url=f"/cabinet/applications/{app_id}?err={quote(str(exc))}", status_code=303
        )
    return RedirectResponse(
        url=f"/cabinet/applications/{app_id}?msg={quote('Запись на слот отменена. Вы можете выбрать другое время.')}",
        status_code=303,
    )


@router.post("/applications/{app_id}/documents")
async def application_upload_document(
    request: Request,
    app_id: int,
    doc_type: str = Form(...),
    return_to: str = Form(default="detail"),
    slot_id: Optional[str] = Form(default=""),
    file: UploadFile = File(...),
    csrf_token: str = Form(default=""),
    user: User = Depends(require_roles(ROLE_PARENT)),
    db: Session = Depends(get_db),
):
    ensure_csrf(request, csrf_token)
    app_obj = _get_owned_application(db, app_id, user)
    from urllib.parse import quote

    if doc_type not in DOC_TYPE_LABELS:
        target = (
            f"/cabinet/applications/{app_id}/wizard/submit?slot_id={slot_id}"
            if return_to == "wizard"
            else f"/cabinet/applications/{app_id}"
        )
        return RedirectResponse(url=f"{target}{'&' if '?' in target else '?'}err={quote('Некорректный тип документа.')}", status_code=303)

    content = await file.read()
    try:
        mime, ext = validate_uploaded_file(content, file.filename)
    except ValidationError as exc:
        if return_to == "wizard":
            selected_slot = db.get(AuditionSlot, int(slot_id)) if (slot_id and slot_id.isdigit()) else None
            return render_page(
                request,
                "cabinet/apply_step4.html",
                {
                    "app_obj": app_obj,
                    "selected_slot": selected_slot,
                    "doc_types": DOC_TYPE_LABELS,
                    "doc_uploaded": False,
                    "errors": {"file": exc.message},
                },
                db=db,
                status_code=422,
            )
        return RedirectResponse(
            url=f"/cabinet/applications/{app_id}?err={quote(exc.message)}", status_code=303
        )

    stored_name = f"{uuid.uuid4().hex}{ext}"
    UPLOADS_DIR.mkdir(parents=True, exist_ok=True)
    dest_path = UPLOADS_DIR / stored_name
    dest_path.write_bytes(content)

    doc = Document(
        application_id=app_obj.id,
        doc_type=doc_type,
        original_filename=(file.filename or f"document{ext}")[:255],
        stored_filename=stored_name,
        mime_type=mime,
        file_size=len(content),
        is_verified=False,
    )
    db.add(doc)
    db.flush()

    log_audit(
        db,
        action="document_uploaded",
        entity_type="application",
        entity_id=app_obj.id,
        actor=user,
        summary=f"Загружен документ «{DOC_TYPE_LABELS[doc_type]}» ({len(content) // 1024 or 1} КБ)",
        after={"document_id": doc.id, "doc_type": doc_type, "mime_type": mime},
        ip_address=request.client.host if request.client else None,
    )
    db.commit()

    if return_to == "wizard":
        qs = f"?doc_uploaded=1&slot_id={slot_id}" if (slot_id and slot_id.isdigit()) else "?doc_uploaded=1"
        return RedirectResponse(url=f"/cabinet/applications/{app_id}/wizard/submit{qs}", status_code=303)
    return RedirectResponse(
        url=f"/cabinet/applications/{app_id}?msg={quote('Документ успешно загружен.')}",
        status_code=303,
    )


@router.post("/applications/{app_id}/resubmit-docs")
def application_resubmit_docs(
    request: Request,
    app_id: int,
    csrf_token: str = Form(default=""),
    user: User = Depends(require_roles(ROLE_PARENT)),
    db: Session = Depends(get_db),
):
    ensure_csrf(request, csrf_token)
    app_obj = _get_owned_application(db, app_id, user)
    from urllib.parse import quote
    try:
        transition_application_status(
            db,
            application=app_obj,
            new_status=STATUS_UNDER_REVIEW,
            actor=user,
            ip_address=request.client.host if request.client else None,
        )
        db.commit()
    except ApplicationError as exc:
        db.rollback()
        return RedirectResponse(url=f"/cabinet/applications/{app_id}?err={quote(str(exc))}", status_code=303)
    return RedirectResponse(
        url=f"/cabinet/applications/{app_id}?msg={quote('Заявка возвращена в приёмную комиссию на повторную проверку.')}",
        status_code=303,
    )


@router.post("/applications/{app_id}/withdraw")
def application_withdraw(
    request: Request,
    app_id: int,
    csrf_token: str = Form(default=""),
    user: User = Depends(require_roles(ROLE_PARENT)),
    db: Session = Depends(get_db),
):
    ensure_csrf(request, csrf_token)
    app_obj = _get_owned_application(db, app_id, user)
    from urllib.parse import quote
    try:
        transition_application_status(
            db,
            application=app_obj,
            new_status=STATUS_WITHDRAWN,
            actor=user,
            ip_address=request.client.host if request.client else None,
        )
        db.commit()
    except ApplicationError as exc:
        db.rollback()
        return RedirectResponse(url=f"/cabinet/applications/{app_id}?err={quote(str(exc))}", status_code=303)
    return RedirectResponse(
        url=f"/cabinet/applications/{app_id}?msg={quote('Заявка отозвана, связанный слот прослушивания освобождён.')}",
        status_code=303,
    )


# ---------------------------------------------------------------------------
# 5. Защищённое скачивание документов (IDOR-защита: чужой файл -> 404!)
# ---------------------------------------------------------------------------
@router.get("/documents/{doc_id}")
def download_document(
    doc_id: int,
    user: User = Depends(require_roles(ROLE_PARENT, ROLE_SECRETARY, ROLE_ADMIN)),
    db: Session = Depends(get_db),
):
    doc = db.scalar(
        select(Document)
        .options(selectinload(Document.application))
        .where(Document.id == doc_id)
    )
    if doc is None:
        raise HTTPException(status_code=404, detail="Документ не найден")
    if user.role == ROLE_PARENT and doc.application.parent_id != user.id:
        raise HTTPException(status_code=404, detail="Документ не найден")

    file_path = UPLOADS_DIR / doc.stored_filename
    if not file_path.is_file():
        raise HTTPException(status_code=404, detail="Файл отсутствует на диске")

    return FileResponse(
        path=str(file_path),
        media_type=doc.mime_type,
        filename=doc.original_filename,
    )


# ---------------------------------------------------------------------------
# 6. Уведомления
# ---------------------------------------------------------------------------
@router.get("/notifications", response_class=HTMLResponse)
def notifications_page(
    request: Request,
    user: User = Depends(require_roles(ROLE_PARENT)),
    db: Session = Depends(get_db),
):
    items = db.scalars(
        select(Notification)
        .where(Notification.user_id == user.id)
        .order_by(Notification.created_at.desc())
    ).all()
    return render_page(
        request,
        "cabinet/notifications.html",
        {"notifications": items},
        db=db,
    )


@router.post("/notifications/read-all")
def notifications_read_all(
    request: Request,
    csrf_token: str = Form(default=""),
    user: User = Depends(require_roles(ROLE_PARENT)),
    db: Session = Depends(get_db),
):
    ensure_csrf(request, csrf_token)
    unread = db.scalars(
        select(Notification).where(Notification.user_id == user.id, Notification.is_read.is_(False))
    ).all()
    for n in unread:
        n.is_read = True
    db.commit()
    return RedirectResponse(url="/cabinet/notifications", status_code=303)


# ---------------------------------------------------------------------------
# 7. Профиль родителя
# ---------------------------------------------------------------------------
@router.get("/profile", response_class=HTMLResponse)
def profile_page(
    request: Request,
    saved: int = Query(default=0),
    pwd_saved: int = Query(default=0),
    user: User = Depends(require_roles(ROLE_PARENT)),
    db: Session = Depends(get_db),
):
    return render_page(
        request,
        "cabinet/profile.html",
        {
            "saved": bool(saved),
            "pwd_saved": bool(pwd_saved),
            "errors": {},
            "pwd_errors": {},
            "form_data": {
                "last_name": user.last_name,
                "first_name": user.first_name,
                "patronymic": user.patronymic or "",
                "phone": user.phone,
                "email": user.email,
            },
        },
        db=db,
    )


@router.post("/profile", response_class=HTMLResponse)
def profile_update(
    request: Request,
    last_name: str = Form(default=""),
    first_name: str = Form(default=""),
    patronymic: str = Form(default=""),
    phone: str = Form(default=""),
    email: str = Form(default=""),
    csrf_token: str = Form(default=""),
    user: User = Depends(require_roles(ROLE_PARENT)),
    db: Session = Depends(get_db),
):
    ensure_csrf(request, csrf_token)
    form_data = {
        "last_name": last_name,
        "first_name": first_name,
        "patronymic": patronymic,
        "phone": phone,
        "email": email,
    }
    errors: dict[str, str] = {}
    try:
        clean_last = validate_fio_part(last_name, "last_name", "Фамилия", required=True)
    except ValidationError as exc:
        errors["last_name"] = exc.message
        clean_last = user.last_name
    try:
        clean_first = validate_fio_part(first_name, "first_name", "Имя", required=True)
    except ValidationError as exc:
        errors["first_name"] = exc.message
        clean_first = user.first_name
    try:
        clean_patr = validate_fio_part(patronymic, "patronymic", "Отчество", required=False)
    except ValidationError as exc:
        errors["patronymic"] = exc.message
        clean_patr = user.patronymic or ""
    try:
        clean_phone = normalize_phone(phone, "phone")
    except ValidationError as exc:
        errors["phone"] = exc.message
        clean_phone = user.phone
    try:
        clean_email = validate_email(email, "email", required=True) or ""
    except ValidationError as exc:
        errors["email"] = exc.message
        clean_email = user.email

    if not errors.get("phone"):
        dup_p = db.scalar(select(User).where(User.phone == clean_phone, User.id != user.id))
        if dup_p is not None:
            errors["phone"] = "Этот номер телефона уже используется другим пользователем."
    if not errors.get("email"):
        dup_e = db.scalar(select(User).where(User.email == clean_email, User.id != user.id))
        if dup_e is not None:
            errors["email"] = "Эта электронная почта уже используется другим пользователем."

    if errors:
        return render_page(
            request,
            "cabinet/profile.html",
            {"saved": False, "pwd_saved": False, "errors": errors, "pwd_errors": {}, "form_data": form_data},
            db=db,
            status_code=422,
        )

    db_user = db.get(User, user.id)
    assert db_user is not None
    db_user.last_name = clean_last
    db_user.first_name = clean_first
    db_user.patronymic = clean_patr or None
    db_user.phone = clean_phone
    db_user.email = clean_email
    log_audit(
        db,
        action="profile_updated",
        entity_type="user",
        entity_id=db_user.id,
        actor=db_user,
        summary=f"Обновлён профиль родителя: {db_user.full_name}",
        ip_address=request.client.host if request.client else None,
    )
    db.commit()
    return RedirectResponse(url="/cabinet/profile?saved=1", status_code=303)


@router.post("/profile/password", response_class=HTMLResponse)
def profile_change_password(
    request: Request,
    current_password: str = Form(default=""),
    new_password: str = Form(default=""),
    confirm_password: str = Form(default=""),
    csrf_token: str = Form(default=""),
    user: User = Depends(require_roles(ROLE_PARENT)),
    db: Session = Depends(get_db),
):
    ensure_csrf(request, csrf_token)
    db_user = db.get(User, user.id)
    assert db_user is not None
    pwd_errors: dict[str, str] = {}

    if not verify_password(current_password, db_user.password_hash):
        pwd_errors["current_password"] = "Текущий пароль указан неверно."
    try:
        validate_password(new_password, phone=db_user.phone, email=db_user.email, field="new_password")
    except ValidationError as exc:
        pwd_errors["new_password"] = exc.message
    if not pwd_errors.get("new_password") and new_password != confirm_password:
        pwd_errors["confirm_password"] = "Новые пароли не совпадают."

    if pwd_errors:
        return render_page(
            request,
            "cabinet/profile.html",
            {
                "saved": False,
                "pwd_saved": False,
                "errors": {},
                "pwd_errors": pwd_errors,
                "form_data": {
                    "last_name": db_user.last_name,
                    "first_name": db_user.first_name,
                    "patronymic": db_user.patronymic or "",
                    "phone": db_user.phone,
                    "email": db_user.email,
                },
            },
            db=db,
            status_code=422,
        )

    db_user.password_hash = hash_password(new_password)
    log_audit(
        db,
        action="password_changed",
        entity_type="user",
        entity_id=db_user.id,
        actor=db_user,
        summary="Родитель сменил пароль в профиле",
        ip_address=request.client.host if request.client else None,
    )
    db.commit()
    return RedirectResponse(url="/cabinet/profile?pwd_saved=1", status_code=303)
