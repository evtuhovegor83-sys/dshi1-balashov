from __future__ import annotations

import csv
import io
from datetime import date, datetime, time
from typing import Optional
from urllib.parse import quote

from fastapi import APIRouter, Depends, Form, HTTPException, Query, Request
from fastapi.responses import HTMLResponse, RedirectResponse, Response
from sqlalchemy import func, or_, select
from sqlalchemy.orm import Session, selectinload

from app.auth_deps import ensure_csrf, is_safe_next_url, require_roles
from app.db import get_db
from app.models import (
    Application,
    AuditionSlot,
    AuditLog,
    Booking,
    Child,
    Department,
    Document,
    Enrollment,
    FeedbackMessage,
    Group,
    Intake,
    Program,
    ROLE_ADMIN,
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
    Teacher,
    User,
    utcnow,
)
from app.services.applications import ApplicationError, transition_application_status
from app.services.audit import log_audit
from app.services.notifications import log_email
from app.services.slots import SlotError, book_audition_slot, cancel_booking, get_slot_booked_count
from app.validators import calc_age_months, format_phone_display
from app.web import render_page

router = APIRouter(prefix="/staff", tags=["staff"])

FEEDBACK_STATUS_LABELS = {
    "new": "Новое",
    "in_progress": "В работе",
    "resolved": "Решено",
}

ENTITY_TYPE_LABELS = {
    "application": "Заявка",
    "slot": "Слот прослушивания",
    "group": "Учебная группа",
    "document": "Документ",
    "feedback": "Обращение",
    "user": "Пользователь",
    "child": "Ребёнок",
    "intake": "Набор",
    "news": "Новость",
    "event": "Афиша",
    "settings": "Настройки",
}


def _staff_nav_counts(db: Session) -> dict[str, int]:
    pending_apps = int(
        db.scalar(
            select(func.count(Application.id)).where(
                Application.status.in_([STATUS_SUBMITTED, STATUS_UNDER_REVIEW])
            )
        )
        or 0
    )
    new_feedback = int(
        db.scalar(
            select(func.count(FeedbackMessage.id)).where(FeedbackMessage.status == "new")
        )
        or 0
    )
    return {
        "staff_pending_apps": pending_apps,
        "staff_new_feedback": new_feedback,
    }


def _parse_optional_int(raw: str | None) -> Optional[int]:
    if not raw:
        return None
    s = raw.strip()
    if not s:
        return None
    try:
        return int(s)
    except ValueError:
        return None


def _build_applications_query(
    *,
    status: str = "",
    department_id: Optional[int] = None,
    intake_id: Optional[int] = None,
    q: str = "",
):
    stmt = (
        select(Application)
        .join(Child, Application.child_id == Child.id)
        .join(User, Application.parent_id == User.id)
        .join(Program, Application.program_id == Program.id)
        .options(
            selectinload(Application.child),
            selectinload(Application.parent),
            selectinload(Application.program).selectinload(Program.department),
            selectinload(Application.intake),
            selectinload(Application.bookings).selectinload(Booking.slot),
            selectinload(Application.enrollment).selectinload(Enrollment.group),
        )
    )
    if status and status in STATUS_LABELS:
        stmt = stmt.where(Application.status == status)
    else:
        # Черновики родителей в общей очереди не показываем, если явно не выбран фильтр "draft"
        stmt = stmt.where(Application.status != STATUS_DRAFT)

    if department_id:
        stmt = stmt.where(Program.department_id == department_id)
    if intake_id:
        stmt = stmt.where(Application.intake_id == intake_id)

    search = (q or "").strip()
    if search:
        like = f"%{search}%"
        stmt = stmt.where(
            or_(
                Application.number.ilike(like),
                Child.last_name.ilike(like),
                Child.first_name.ilike(like),
                User.last_name.ilike(like),
                User.first_name.ilike(like),
                User.phone.ilike(like),
                Program.name.ilike(like),
            )
        )

    return stmt.order_by(Application.created_at.desc())


def _safe_csv_cell(value: object) -> str:
    text = "" if value is None else str(value)
    text = text.replace("\r\n", " ").replace("\n", " ").strip()
    if text and text[0] in ("=", "@", "\t", "\r"):
        return "'" + text
    if len(text) >= 2 and text[0] in ("+", "-") and not text[1].isdigit():
        return "'" + text
    return text


# ---------------------------------------------------------------------------
# 1. Очередь заявок, массовые действия и экспорт CSV
# ---------------------------------------------------------------------------
@router.get("", response_class=HTMLResponse)
def staff_queue(
    request: Request,
    status: str = Query(default=""),
    department_id: str = Query(default=""),
    intake_id: str = Query(default=""),
    q: str = Query(default=""),
    msg: str = Query(default=""),
    err: str = Query(default=""),
    user: User = Depends(require_roles(ROLE_SECRETARY, ROLE_ADMIN)),
    db: Session = Depends(get_db),
):
    dept_id_int = _parse_optional_int(department_id)
    intake_id_int = _parse_optional_int(intake_id)

    apps = db.scalars(
        _build_applications_query(
            status=status,
            department_id=dept_id_int,
            intake_id=intake_id_int,
            q=q,
        )
    ).all()

    # Сводные KPI по всей приёмной кампании (без черновиков)
    status_counts_rows = db.execute(
        select(Application.status, func.count(Application.id))
        .where(Application.status != STATUS_DRAFT)
        .group_by(Application.status)
    ).all()
    status_counts = {st: int(cnt) for st, cnt in status_counts_rows}

    departments = db.scalars(
        select(Department).where(Department.is_active.is_(True)).order_by(Department.sort_order)
    ).all()
    intakes = db.scalars(select(Intake).order_by(Intake.start_date.desc())).all()

    ctx = {
        **_staff_nav_counts(db),
        "applications": apps,
        "status_labels": STATUS_LABELS,
        "departments": departments,
        "intakes": intakes,
        "filters": {
            "status": status,
            "department_id": dept_id_int,
            "intake_id": intake_id_int,
            "q": q,
        },
        "kpi": {
            "submitted": status_counts.get(STATUS_SUBMITTED, 0),
            "review_docs": status_counts.get(STATUS_UNDER_REVIEW, 0) + status_counts.get(STATUS_DOCS_NEEDED, 0),
            "scheduled": status_counts.get(STATUS_AUDITION_SCHEDULED, 0),
            "enrolled": status_counts.get(STATUS_ENROLLED, 0),
            "total": sum(status_counts.values()),
        },
        "msg": msg,
        "err": err,
    }
    return render_page(request, "staff/queue.html", ctx, db=db)


@router.post("/bulk-action")
def staff_bulk_action(
    request: Request,
    bulk_action: str = Form(default=""),
    app_ids: list[int] = Form(default=[]),
    csrf_token: str = Form(default=""),
    user: User = Depends(require_roles(ROLE_SECRETARY, ROLE_ADMIN)),
    db: Session = Depends(get_db),
):
    ensure_csrf(request, csrf_token)
    if not app_ids:
        return RedirectResponse(
            url=f"/staff?err={quote('Выберите хотя бы одну заявку для массового действия.')}",
            status_code=303,
        )
    if bulk_action != "take_review":
        return RedirectResponse(
            url=f"/staff?err={quote('Выберите допустимое массовое действие.')}",
            status_code=303,
        )

    processed = 0
    skipped = 0
    ip_addr = request.client.host if request.client else None
    apps = db.scalars(select(Application).where(Application.id.in_(app_ids))).all()
    for app_obj in apps:
        if app_obj.status != STATUS_SUBMITTED:
            skipped += 1
            continue
        try:
            transition_application_status(
                db,
                application=app_obj,
                new_status=STATUS_UNDER_REVIEW,
                actor=user,
                ip_address=ip_addr,
            )
            processed += 1
        except ApplicationError:
            skipped += 1

    db.commit()
    if processed == 0:
        return RedirectResponse(
            url=f"/staff?err={quote('Ни одна из выбранных заявок не находится в статусе «Подана».')}",
            status_code=303,
        )
    summary = f"Взято на проверку заявок: {processed}."
    if skipped:
        summary += f" Пропущено (другой статус): {skipped}."
    return RedirectResponse(url=f"/staff?msg={quote(summary)}", status_code=303)


@router.get("/export.csv")
def staff_export_csv(
    request: Request,
    status: str = Query(default=""),
    department_id: str = Query(default=""),
    intake_id: str = Query(default=""),
    q: str = Query(default=""),
    user: User = Depends(require_roles(ROLE_SECRETARY, ROLE_ADMIN)),
    db: Session = Depends(get_db),
):
    dept_id_int = _parse_optional_int(department_id)
    intake_id_int = _parse_optional_int(intake_id)
    apps = db.scalars(
        _build_applications_query(
            status=status,
            department_id=dept_id_int,
            intake_id=intake_id_int,
            q=q,
        )
    ).all()

    buf = io.StringIO()
    buf.write("\ufeff")  # UTF-8 BOM для корректного открытия кириллицы в Excel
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
            "Инструмент",
            "Набор",
            "ФИО родителя",
            "Телефон родителя",
            "E-mail родителя",
            "Слот прослушивания",
            "Оценка (баллы)",
            "Группа зачисления",
            "Причина решения / комментарий",
        ]
    )
    for a in apps:
        ab = a.active_booking
        slot_str = (
            f"{ab.slot.slot_date.strftime('%d.%m.%Y')} {ab.slot.start_time.strftime('%H:%M')} ({ab.slot.room})"
            if ab and ab.slot
            else ""
        )
        group_str = a.enrollment.group.name if a.enrollment and a.enrollment.group else ""
        note_str = a.decision_reason or a.docs_needed_comment or a.staff_comment or ""
        writer.writerow(
            [
                _safe_csv_cell(a.number),
                _safe_csv_cell((a.submitted_at or a.created_at).strftime("%d.%m.%Y %H:%M")),
                _safe_csv_cell(a.status_label),
                _safe_csv_cell(a.child.full_name),
                _safe_csv_cell(a.child.birth_date.strftime("%d.%m.%Y")),
                _safe_csv_cell(a.program.department.name),
                _safe_csv_cell(a.program.name),
                _safe_csv_cell(a.instrument_choice or ""),
                _safe_csv_cell(a.intake.academic_year),
                _safe_csv_cell(a.parent.full_name),
                _safe_csv_cell(format_phone_display(a.parent.phone)),
                _safe_csv_cell(a.parent.email),
                _safe_csv_cell(slot_str),
                _safe_csv_cell(a.audition_score if a.audition_score is not None else ""),
                _safe_csv_cell(group_str),
                _safe_csv_cell(note_str),
            ]
        )

    log_audit(
        db,
        action="applications_exported_csv",
        entity_type="application",
        entity_id=None,
        actor=user,
        summary=f"Экспорт заявок в CSV ({len(apps)} записей)",
        after={"count": len(apps), "status": status or "all", "department_id": dept_id_int},
        ip_address=request.client.host if request.client else None,
    )
    db.commit()

    filename = f"dshi1_applications_{date.today().strftime('%Y%m%d')}.csv"
    return Response(
        content=buf.getvalue().encode("utf-8"),
        media_type="text/csv; charset=utf-8",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


# ---------------------------------------------------------------------------
# 2. Карточка заявки и действия приёмной комиссии (FSM)
# ---------------------------------------------------------------------------
def _load_staff_application(db: Session, app_id: int) -> Application:
    app_obj = db.scalar(
        select(Application)
        .options(
            selectinload(Application.child),
            selectinload(Application.parent),
            selectinload(Application.program).selectinload(Program.department),
            selectinload(Application.intake),
            selectinload(Application.documents),
            selectinload(Application.bookings).selectinload(Booking.slot),
            selectinload(Application.enrollment).selectinload(Enrollment.group).selectinload(Group.teacher),
        )
        .where(Application.id == app_id)
    )
    if app_obj is None:
        raise HTTPException(status_code=404, detail="Заявка не найдена")
    return app_obj


@router.get("/applications/{app_id}", response_class=HTMLResponse)
def staff_application_detail(
    request: Request,
    app_id: int,
    msg: str = Query(default=""),
    err: str = Query(default=""),
    user: User = Depends(require_roles(ROLE_SECRETARY, ROLE_ADMIN)),
    db: Session = Depends(get_db),
):
    app_obj = _load_staff_application(db, app_id)

    # Возраст ребёнка на дату отсечки набора
    age_months = calc_age_months(app_obj.child.birth_date, app_obj.intake.age_cutoff_date)
    age_years, age_rem = divmod(max(age_months, 0), 12)
    age_fits = app_obj.program.age_min_months <= age_months <= app_obj.program.age_max_months

    # Доступные будущие слоты отделения для этого набора
    now = datetime.now()
    raw_slots = db.scalars(
        select(AuditionSlot)
        .where(
            AuditionSlot.intake_id == app_obj.intake_id,
            AuditionSlot.department_id == app_obj.program.department_id,
            AuditionSlot.is_active.is_(True),
            AuditionSlot.slot_date >= date.today(),
        )
        .order_by(AuditionSlot.slot_date, AuditionSlot.start_time)
    ).all()
    available_slots = []
    for s in raw_slots:
        if s.starts_at <= now:
            continue
        booked = get_slot_booked_count(db, s.id)
        available_slots.append({"slot": s, "booked": booked, "free": max(0, s.capacity - booked)})

    # Учебные группы программы (для зачисления)
    raw_groups = db.scalars(
        select(Group)
        .options(selectinload(Group.teacher), selectinload(Group.enrollments))
        .where(Group.program_id == app_obj.program_id)
        .order_by(Group.academic_year.desc(), Group.name)
    ).all()
    program_groups = [
        {
            "group": g,
            "enrolled": len(g.enrollments),
            "free": max(0, g.capacity - len(g.enrollments)),
        }
        for g in raw_groups
    ]

    timeline = db.scalars(
        select(AuditLog)
        .options(selectinload(AuditLog.actor))
        .where(AuditLog.entity_type == "application", AuditLog.entity_id == app_obj.id)
        .order_by(AuditLog.created_at.desc())
    ).all()

    return render_page(
        request,
        "staff/application_card.html",
        {
            **_staff_nav_counts(db),
            "app_obj": app_obj,
            "age_years": age_years,
            "age_rem": age_rem,
            "age_fits": age_fits,
            "available_slots": available_slots,
            "program_groups": program_groups,
            "timeline": timeline,
            "default_order_number": f"Приказ № {app_obj.id:03d}-у от {date.today().strftime('%d.%m.%Y')}",
            "msg": msg,
            "err": err,
        },
        db=db,
    )


@router.post("/applications/{app_id}/transition")
def staff_application_transition(
    request: Request,
    app_id: int,
    new_status: str = Form(...),
    comment: str = Form(default=""),
    decision_reason: str = Form(default=""),
    audition_score: str = Form(default=""),
    audition_notes: str = Form(default=""),
    group_id: str = Form(default=""),
    order_number: str = Form(default=""),
    next_url: str = Form(default=""),
    csrf_token: str = Form(default=""),
    user: User = Depends(require_roles(ROLE_SECRETARY, ROLE_ADMIN)),
    db: Session = Depends(get_db),
):
    ensure_csrf(request, csrf_token)
    app_obj = _load_staff_application(db, app_id)
    back = next_url if is_safe_next_url(next_url) else f"/staff/applications/{app_id}"
    sep = "&" if "?" in back else "?"

    # Парсим и проверяем оценку прослушивания
    score_int: Optional[int] = None
    if audition_score.strip() != "":
        try:
            score_int = int(audition_score.strip())
        except ValueError:
            return RedirectResponse(
                url=f"{back}{sep}err={quote('Оценка прослушивания должна быть целым числом от 0 до 100.')}",
                status_code=303,
            )
    elif new_status == STATUS_AUDITION_PASSED:
        return RedirectResponse(
            url=f"{back}{sep}err={quote('Укажите оценку прослушивания (от 0 до 100 баллов).')}",
            status_code=303,
        )

    group_id_int = _parse_optional_int(group_id)

    try:
        transition_application_status(
            db,
            application=app_obj,
            new_status=new_status,
            actor=user,
            comment=comment or None,
            decision_reason=decision_reason or None,
            audition_score=score_int,
            audition_notes=audition_notes or None,
            group_id=group_id_int,
            order_number=order_number or None,
            ip_address=request.client.host if request.client else None,
        )
        db.commit()
    except ApplicationError as exc:
        db.rollback()
        return RedirectResponse(url=f"{back}{sep}err={quote(str(exc))}", status_code=303)

    ok_text = f"Статус заявки {app_obj.number} изменён на «{STATUS_LABELS.get(new_status, new_status)}». Уведомление отправлено родителю."
    return RedirectResponse(url=f"{back}{sep}msg={quote(ok_text)}", status_code=303)


@router.post("/applications/{app_id}/book-slot")
def staff_book_slot(
    request: Request,
    app_id: int,
    slot_id: str = Form(default=""),
    csrf_token: str = Form(default=""),
    user: User = Depends(require_roles(ROLE_SECRETARY, ROLE_ADMIN)),
    db: Session = Depends(get_db),
):
    ensure_csrf(request, csrf_token)
    slot_id_int = _parse_optional_int(slot_id)
    if not slot_id_int:
        return RedirectResponse(
            url=f"/staff/applications/{app_id}?err={quote('Выберите слот прослушивания.')}",
            status_code=303,
        )
    try:
        book_audition_slot(
            db,
            application_id=app_id,
            slot_id=slot_id_int,
            actor=user,
            bypass_24h_for_staff=True,
            ip_address=request.client.host if request.client else None,
        )
    except SlotError as exc:
        return RedirectResponse(
            url=f"/staff/applications/{app_id}?err={quote(str(exc))}",
            status_code=303,
        )
    return RedirectResponse(
        url=f"/staff/applications/{app_id}?msg={quote('Время прослушивания назначено. Родителю отправлено уведомление.')}",
        status_code=303,
    )


@router.post("/applications/{app_id}/cancel-slot")
def staff_cancel_slot(
    request: Request,
    app_id: int,
    csrf_token: str = Form(default=""),
    user: User = Depends(require_roles(ROLE_SECRETARY, ROLE_ADMIN)),
    db: Session = Depends(get_db),
):
    ensure_csrf(request, csrf_token)
    try:
        cancel_booking(
            db,
            application_id=app_id,
            actor=user,
            bypass_24h_for_staff=True,
            ip_address=request.client.host if request.client else None,
        )
    except SlotError as exc:
        return RedirectResponse(
            url=f"/staff/applications/{app_id}?err={quote(str(exc))}",
            status_code=303,
        )
    return RedirectResponse(
        url=f"/staff/applications/{app_id}?msg={quote('Запись на слот отменена, место освобождено.')}",
        status_code=303,
    )


@router.post("/applications/{app_id}/documents/{doc_id}/verify")
def staff_toggle_doc_verify(
    request: Request,
    app_id: int,
    doc_id: int,
    csrf_token: str = Form(default=""),
    user: User = Depends(require_roles(ROLE_SECRETARY, ROLE_ADMIN)),
    db: Session = Depends(get_db),
):
    ensure_csrf(request, csrf_token)
    doc = db.scalar(
        select(Document).where(Document.id == doc_id, Document.application_id == app_id)
    )
    if doc is None:
        raise HTTPException(status_code=404, detail="Документ не найден")

    prev = doc.is_verified
    doc.is_verified = not prev
    log_audit(
        db,
        action="document_verified" if doc.is_verified else "document_unverified",
        entity_type="application",
        entity_id=app_id,
        actor=user,
        summary=(
            f"Документ «{doc.type_label}» ({doc.original_filename}) отмечен как проверенный"
            if doc.is_verified
            else f"Снята отметка проверки документа «{doc.type_label}» ({doc.original_filename})"
        ),
        before={"document_id": doc.id, "is_verified": prev},
        after={"document_id": doc.id, "is_verified": doc.is_verified},
        ip_address=request.client.host if request.client else None,
    )
    db.commit()
    note = "Документ отмечен как проверенный." if doc.is_verified else "Отметка проверки снята."
    return RedirectResponse(url=f"/staff/applications/{app_id}?msg={quote(note)}", status_code=303)


@router.post("/applications/{app_id}/comment")
def staff_save_comment(
    request: Request,
    app_id: int,
    staff_comment: str = Form(default=""),
    csrf_token: str = Form(default=""),
    user: User = Depends(require_roles(ROLE_SECRETARY, ROLE_ADMIN)),
    db: Session = Depends(get_db),
):
    ensure_csrf(request, csrf_token)
    app_obj = _load_staff_application(db, app_id)
    cleaned = staff_comment.strip()[:1000]
    prev = app_obj.staff_comment
    app_obj.staff_comment = cleaned or None
    app_obj.updated_at = utcnow()
    log_audit(
        db,
        action="staff_comment_updated",
        entity_type="application",
        entity_id=app_obj.id,
        actor=user,
        summary=f"Обновлён комментарий комиссии по заявке {app_obj.number}",
        before={"staff_comment": prev},
        after={"staff_comment": app_obj.staff_comment},
        ip_address=request.client.host if request.client else None,
    )
    db.commit()
    return RedirectResponse(
        url=f"/staff/applications/{app_id}?msg={quote('Служебный комментарий сохранён.')}",
        status_code=303,
    )


# ---------------------------------------------------------------------------
# 3. Расписание прослушиваний (слоты, явка, оценки)
# ---------------------------------------------------------------------------
@router.get("/slots", response_class=HTMLResponse)
def staff_slots(
    request: Request,
    department_id: str = Query(default=""),
    intake_id: str = Query(default=""),
    show_inactive: int = Query(default=0),
    msg: str = Query(default=""),
    err: str = Query(default=""),
    user: User = Depends(require_roles(ROLE_SECRETARY, ROLE_ADMIN)),
    db: Session = Depends(get_db),
):
    dept_id_int = _parse_optional_int(department_id)
    intake_id_int = _parse_optional_int(intake_id)

    stmt = (
        select(AuditionSlot)
        .options(
            selectinload(AuditionSlot.department),
            selectinload(AuditionSlot.intake),
            selectinload(AuditionSlot.bookings)
            .selectinload(Booking.application)
            .selectinload(Application.child),
            selectinload(AuditionSlot.bookings)
            .selectinload(Booking.application)
            .selectinload(Application.program),
        )
        .order_by(AuditionSlot.slot_date, AuditionSlot.start_time)
    )
    if dept_id_int:
        stmt = stmt.where(AuditionSlot.department_id == dept_id_int)
    if intake_id_int:
        stmt = stmt.where(AuditionSlot.intake_id == intake_id_int)
    if not show_inactive:
        stmt = stmt.where(AuditionSlot.is_active.is_(True))

    raw_slots = db.scalars(stmt).all()
    slots_data = []
    for s in raw_slots:
        relevant_bookings = [b for b in s.bookings if b.status in ("active", "completed", "no_show")]
        active_count = sum(1 for b in s.bookings if b.status == "active")
        pct = min(100, int(round((active_count / s.capacity) * 100))) if s.capacity else 0
        slots_data.append(
            {
                "slot": s,
                "active_count": active_count,
                "free": max(0, s.capacity - active_count),
                "pct": pct,
                "bookings": relevant_bookings,
            }
        )

    departments = db.scalars(
        select(Department).where(Department.is_active.is_(True)).order_by(Department.sort_order)
    ).all()
    intakes = db.scalars(select(Intake).order_by(Intake.start_date.desc())).all()

    return render_page(
        request,
        "staff/slots.html",
        {
            **_staff_nav_counts(db),
            "slots_data": slots_data,
            "departments": departments,
            "intakes": intakes,
            "today_iso": date.today().isoformat(),
            "filters": {
                "department_id": dept_id_int,
                "intake_id": intake_id_int,
                "show_inactive": bool(show_inactive),
            },
            "msg": msg,
            "err": err,
        },
        db=db,
    )


@router.post("/slots")
def staff_create_slot(
    request: Request,
    intake_id: int = Form(...),
    department_id: int = Form(...),
    slot_date: str = Form(...),
    start_time: str = Form(...),
    end_time: str = Form(...),
    room: str = Form(...),
    capacity: int = Form(...),
    commission_members: str = Form(...),
    csrf_token: str = Form(default=""),
    user: User = Depends(require_roles(ROLE_SECRETARY, ROLE_ADMIN)),
    db: Session = Depends(get_db),
):
    ensure_csrf(request, csrf_token)
    intake = db.get(Intake, intake_id)
    dept = db.get(Department, department_id)
    if not intake or not dept:
        return RedirectResponse(
            url=f"/staff/slots?err={quote('Выберите корректный набор и отделение.')}",
            status_code=303,
        )

    try:
        parsed_date = date.fromisoformat(slot_date.strip())
        parsed_start = time.fromisoformat(start_time.strip())
        parsed_end = time.fromisoformat(end_time.strip())
    except ValueError:
        return RedirectResponse(
            url=f"/staff/slots?err={quote('Проверьте формат даты и времени слота.')}",
            status_code=303,
        )

    if parsed_date < date.today():
        return RedirectResponse(
            url=f"/staff/slots?err={quote('Дата прослушивания не может быть в прошлом.')}",
            status_code=303,
        )
    if parsed_end <= parsed_start:
        return RedirectResponse(
            url=f"/staff/slots?err={quote('Время окончания должно быть позже времени начала.')}",
            status_code=303,
        )
    if capacity < 1 or capacity > 50:
        return RedirectResponse(
            url=f"/staff/slots?err={quote('Вместимость слота должна быть от 1 до 50 мест.')}",
            status_code=303,
        )
    clean_room = room.strip()
    clean_comm = commission_members.strip()
    if len(clean_room) < 2 or len(clean_room) > 80:
        return RedirectResponse(
            url=f"/staff/slots?err={quote('Укажите кабинет / аудиторию (от 2 до 80 символов).')}",
            status_code=303,
        )
    if len(clean_comm) < 3 or len(clean_comm) > 400:
        return RedirectResponse(
            url=f"/staff/slots?err={quote('Укажите состав приёмной комиссии (не менее 3 символов).')}",
            status_code=303,
        )

    slot = AuditionSlot(
        intake_id=intake.id,
        department_id=dept.id,
        slot_date=parsed_date,
        start_time=parsed_start,
        end_time=parsed_end,
        room=clean_room,
        capacity=capacity,
        commission_members=clean_comm,
        is_active=True,
    )
    db.add(slot)
    db.flush()

    log_audit(
        db,
        action="slot_created",
        entity_type="slot",
        entity_id=slot.id,
        actor=user,
        summary=(
            f"Создан слот прослушивания: {dept.short_name}, "
            f"{parsed_date.strftime('%d.%m.%Y')} {parsed_start.strftime('%H:%M')}–{parsed_end.strftime('%H:%M')} ({clean_room})"
        ),
        after={"slot_id": slot.id, "department_id": dept.id, "capacity": capacity},
        ip_address=request.client.host if request.client else None,
    )
    db.commit()
    return RedirectResponse(
        url=f"/staff/slots?msg={quote('Новый слот прослушивания добавлен в расписание.')}",
        status_code=303,
    )


@router.post("/slots/{slot_id}/toggle")
def staff_toggle_slot(
    request: Request,
    slot_id: int,
    csrf_token: str = Form(default=""),
    user: User = Depends(require_roles(ROLE_SECRETARY, ROLE_ADMIN)),
    db: Session = Depends(get_db),
):
    ensure_csrf(request, csrf_token)
    slot = db.get(AuditionSlot, slot_id)
    if not slot:
        raise HTTPException(status_code=404, detail="Слот не найден")

    if slot.is_active:
        active_cnt = get_slot_booked_count(db, slot.id)
        if active_cnt > 0:
            return RedirectResponse(
                url=f"/staff/slots?err={quote(f'Нельзя отключить слот, на который есть активные записи ({active_cnt}). Сначала перенесите их.')}",
                status_code=303,
            )

    prev = slot.is_active
    slot.is_active = not prev
    log_audit(
        db,
        action="slot_activated" if slot.is_active else "slot_deactivated",
        entity_type="slot",
        entity_id=slot.id,
        actor=user,
        summary=f"Слот #{slot.id} ({slot.slot_date.strftime('%d.%m.%Y')}) {'включён' if slot.is_active else 'отключён'}",
        before={"is_active": prev},
        after={"is_active": slot.is_active},
        ip_address=request.client.host if request.client else None,
    )
    db.commit()
    note = "Слот снова открыт для записи." if slot.is_active else "Слот скрыт из записи."
    return RedirectResponse(url=f"/staff/slots?msg={quote(note)}", status_code=303)


# ---------------------------------------------------------------------------
# 4. Учебные группы и списки зачисленных
# ---------------------------------------------------------------------------
@router.get("/groups", response_class=HTMLResponse)
def staff_groups(
    request: Request,
    department_id: str = Query(default=""),
    msg: str = Query(default=""),
    err: str = Query(default=""),
    user: User = Depends(require_roles(ROLE_SECRETARY, ROLE_ADMIN)),
    db: Session = Depends(get_db),
):
    dept_id_int = _parse_optional_int(department_id)
    stmt = (
        select(Group)
        .join(Program, Group.program_id == Program.id)
        .options(
            selectinload(Group.program).selectinload(Program.department),
            selectinload(Group.teacher),
            selectinload(Group.enrollments).selectinload(Enrollment.child),
            selectinload(Group.enrollments)
            .selectinload(Enrollment.application)
            .selectinload(Application.parent),
        )
        .order_by(Group.academic_year.desc(), Program.department_id, Group.name)
    )
    if dept_id_int:
        stmt = stmt.where(Program.department_id == dept_id_int)

    groups_raw = db.scalars(stmt).all()
    groups_data = []
    for g in groups_raw:
        cnt = len(g.enrollments)
        pct = min(100, int(round((cnt / g.capacity) * 100))) if g.capacity else 0
        groups_data.append(
            {
                "group": g,
                "enrolled": cnt,
                "free": max(0, g.capacity - cnt),
                "pct": pct,
            }
        )

    departments = db.scalars(
        select(Department).where(Department.is_active.is_(True)).order_by(Department.sort_order)
    ).all()
    programs = db.scalars(
        select(Program)
        .options(selectinload(Program.department))
        .where(Program.is_active.is_(True))
        .order_by(Program.department_id, Program.name)
    ).all()
    teachers = db.scalars(
        select(Teacher).where(Teacher.is_active.is_(True)).order_by(Teacher.full_name)
    ).all()

    return render_page(
        request,
        "staff/groups.html",
        {
            **_staff_nav_counts(db),
            "groups_data": groups_data,
            "departments": departments,
            "programs": programs,
            "teachers": teachers,
            "selected_department_id": dept_id_int,
            "msg": msg,
            "err": err,
        },
        db=db,
    )


@router.post("/groups")
def staff_create_group(
    request: Request,
    program_id: int = Form(...),
    academic_year: str = Form(...),
    name: str = Form(...),
    teacher_id: str = Form(default=""),
    capacity: int = Form(...),
    schedule_note: str = Form(default=""),
    csrf_token: str = Form(default=""),
    user: User = Depends(require_roles(ROLE_SECRETARY, ROLE_ADMIN)),
    db: Session = Depends(get_db),
):
    ensure_csrf(request, csrf_token)
    program = db.get(Program, program_id)
    if not program:
        return RedirectResponse(
            url=f"/staff/groups?err={quote('Выберите образовательную программу.')}",
            status_code=303,
        )

    clean_year = academic_year.strip()
    clean_name = name.strip()
    clean_sched = schedule_note.strip()[:200] or None
    if len(clean_year) < 4 or len(clean_year) > 20:
        return RedirectResponse(
            url=f"/staff/groups?err={quote('Укажите учебный год (например, 2026/2027).')}",
            status_code=303,
        )
    if len(clean_name) < 2 or len(clean_name) > 80:
        return RedirectResponse(
            url=f"/staff/groups?err={quote('Укажите название учебной группы (от 2 до 80 символов).')}",
            status_code=303,
        )
    if capacity < 1 or capacity > 40:
        return RedirectResponse(
            url=f"/staff/groups?err={quote('Вместимость группы должна быть от 1 до 40 учеников.')}",
            status_code=303,
        )

    teacher_id_int = _parse_optional_int(teacher_id)
    if teacher_id_int and db.get(Teacher, teacher_id_int) is None:
        teacher_id_int = None

    group = Group(
        program_id=program.id,
        academic_year=clean_year,
        name=clean_name,
        teacher_id=teacher_id_int,
        capacity=capacity,
        schedule_note=clean_sched,
    )
    db.add(group)
    db.flush()

    log_audit(
        db,
        action="group_created",
        entity_type="group",
        entity_id=group.id,
        actor=user,
        summary=f"Создана учебная группа «{group.name}» ({program.name}, {clean_year})",
        after={"group_id": group.id, "program_id": program.id, "capacity": capacity},
        ip_address=request.client.host if request.client else None,
    )
    db.commit()
    return RedirectResponse(
        url=f"/staff/groups?msg={quote(f'Учебная группа «{group.name}» создана.')}",
        status_code=303,
    )


# ---------------------------------------------------------------------------
# 5. Обращения с формы обратной связи
# ---------------------------------------------------------------------------
@router.get("/feedback", response_class=HTMLResponse)
def staff_feedback(
    request: Request,
    status: str = Query(default=""),
    msg: str = Query(default=""),
    err: str = Query(default=""),
    user: User = Depends(require_roles(ROLE_SECRETARY, ROLE_ADMIN)),
    db: Session = Depends(get_db),
):
    stmt = (
        select(FeedbackMessage)
        .options(selectinload(FeedbackMessage.handled_by))
        .order_by(FeedbackMessage.created_at.desc())
    )
    if status in FEEDBACK_STATUS_LABELS:
        stmt = stmt.where(FeedbackMessage.status == status)

    items = db.scalars(stmt).all()
    return render_page(
        request,
        "staff/feedback.html",
        {
            **_staff_nav_counts(db),
            "feedback_items": items,
            "status_filter": status,
            "feedback_status_labels": FEEDBACK_STATUS_LABELS,
            "msg": msg,
            "err": err,
        },
        db=db,
    )


@router.post("/feedback/{fb_id}/update")
def staff_feedback_update(
    request: Request,
    fb_id: int,
    status: str = Form(...),
    staff_reply: str = Form(default=""),
    csrf_token: str = Form(default=""),
    user: User = Depends(require_roles(ROLE_SECRETARY, ROLE_ADMIN)),
    db: Session = Depends(get_db),
):
    ensure_csrf(request, csrf_token)
    fb = db.get(FeedbackMessage, fb_id)
    if fb is None:
        raise HTTPException(status_code=404, detail="Обращение не найдено")

    if status not in FEEDBACK_STATUS_LABELS:
        return RedirectResponse(
            url=f"/staff/feedback?err={quote('Недопустимый статус обращения.')}",
            status_code=303,
        )

    cleaned_reply = staff_reply.strip()
    if status == "resolved" and len(cleaned_reply) < 5:
        return RedirectResponse(
            url=f"/staff/feedback?err={quote('Чтобы закрыть обращение как «Решено», введите ответ (не менее 5 символов).')}",
            status_code=303,
        )

    prev_status = fb.status
    fb.status = status
    fb.staff_reply = cleaned_reply or fb.staff_reply
    fb.handled_by_user_id = user.id
    fb.updated_at = utcnow()

    log_audit(
        db,
        action="feedback_updated",
        entity_type="feedback",
        entity_id=fb.id,
        actor=user,
        summary=f"Обращение #{fb.id} («{fb.subject}»): {FEEDBACK_STATUS_LABELS.get(prev_status, prev_status)} → {FEEDBACK_STATUS_LABELS[status]}",
        before={"status": prev_status},
        after={"status": status, "has_reply": bool(fb.staff_reply)},
        ip_address=request.client.host if request.client else None,
    )

    if cleaned_reply and fb.email:
        log_email(
            db,
            to_email=fb.email,
            subject=f"Ответ на обращение в ДШИ № 1 г. Балашова: {fb.subject}",
            body=(
                f"Здравствуйте, {fb.sender_name}!\n\n"
                f"Ответ по вашему обращению «{fb.subject}»:\n{cleaned_reply}\n\n"
                f"С уважением, приёмная комиссия ГУ ДО «ДШИ № 1» г. Балашова."
            ),
            related_type="feedback",
            related_id=fb.id,
        )

    db.commit()
    return RedirectResponse(
        url=f"/staff/feedback?msg={quote(f'Обращение #{fb.id} обновлено.')}",
        status_code=303,
    )


# ---------------------------------------------------------------------------
# 6. Журнал действий (просмотр, только чтение — по матрице прав раздела 3)
# ---------------------------------------------------------------------------
@router.get("/audit", response_class=HTMLResponse)
def staff_audit_view(
    request: Request,
    entity_type: str = Query(default=""),
    q: str = Query(default=""),
    user: User = Depends(require_roles(ROLE_SECRETARY, ROLE_ADMIN)),
    db: Session = Depends(get_db),
):
    stmt = (
        select(AuditLog)
        .options(selectinload(AuditLog.actor))
        .order_by(AuditLog.created_at.desc())
    )
    if entity_type and entity_type in ENTITY_TYPE_LABELS:
        stmt = stmt.where(AuditLog.entity_type == entity_type)
    search = q.strip()
    if search:
        like = f"%{search}%"
        stmt = stmt.where(or_(AuditLog.summary.ilike(like), AuditLog.action.ilike(like)))

    logs = db.scalars(stmt.limit(150)).all()
    return render_page(
        request,
        "staff/audit.html",
        {
            **_staff_nav_counts(db),
            "logs": logs,
            "entity_type_labels": ENTITY_TYPE_LABELS,
            "filters": {"entity_type": entity_type, "q": q},
        },
        db=db,
    )
