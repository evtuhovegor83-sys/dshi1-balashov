from __future__ import annotations

from datetime import datetime, timedelta
from typing import Optional

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.config import RESCHEDULE_MIN_HOURS, SCHOOL_PHONE
from app.db import immediate_write_transaction
from app.models import (
    Application,
    AuditionSlot,
    Booking,
    Intake,
    ROLE_PARENT,
    STATUS_AUDITION_SCHEDULED,
    STATUS_NO_SHOW,
    STATUS_SUBMITTED,
    STATUS_UNDER_REVIEW,
    User,
    utcnow,
)
from app.services.audit import log_audit
from app.services.notifications import notify_user


class SlotError(ValueError):
    pass


def get_slot_booked_count(db: Session, slot_id: int) -> int:
    stmt = select(func.count(Booking.id)).where(
        Booking.slot_id == slot_id,
        Booking.status == "active",
    )
    return int(db.scalar(stmt) or 0)


def check_slot_reschedule_window(slot: AuditionSlot, now: Optional[datetime] = None) -> None:
    current = now or datetime.now()
    if slot.starts_at - current < timedelta(hours=RESCHEDULE_MIN_HOURS):
        raise SlotError(
            f"Отмена и перенос записи возможны не позднее чем за {RESCHEDULE_MIN_HOURS} часа "
            f"до начала прослушивания. Позвоните в учебную часть: {SCHOOL_PHONE}."
        )


def book_audition_slot(
    db: Session,
    *,
    application_id: int,
    slot_id: int,
    actor: User,
    now: Optional[datetime] = None,
    ip_address: Optional[str] = None,
    bypass_24h_for_staff: bool = True,
) -> Booking:
    """Атомарное бронирование или перенос слота в транзакции BEGIN IMMEDIATE (защита от гонки)."""
    current = now or datetime.now()

    with immediate_write_transaction(db):
        app = db.get(Application, application_id)
        if not app:
            raise SlotError("Заявка не найдена.")

        if actor.role == ROLE_PARENT and app.parent_id != actor.id:
            raise SlotError("Нет доступа к указанной заявке.")

        intake = db.get(Intake, app.intake_id)
        if not intake or not intake.is_open:
            raise SlotError("Приёмная кампания закрыта — запись на прослушивание недоступна.")

        slot = db.get(AuditionSlot, slot_id)
        if not slot or not slot.is_active:
            raise SlotError("Выбранный слот прослушивания недоступен.")

        if slot.intake_id != app.intake_id:
            raise SlotError("Слот относится к другому набору.")

        if slot.department_id != app.program.department_id:
            raise SlotError("Слот относится к другому отделению школы.")

        if slot.starts_at <= current:
            raise SlotError("Нельзя записаться на прошедшую дату или время.")

        # Проверка допустимости статуса заявки
        if app.status == STATUS_NO_SHOW:
            if app.reschedule_after_noshow_used:
                raise SlotError("Повторная запись после неявки допускается только один раз.")
        elif app.status not in {
            STATUS_SUBMITTED,
            STATUS_UNDER_REVIEW,
            STATUS_AUDITION_SCHEDULED,
        }:
            raise SlotError(
                f"Нельзя записаться на прослушивание для заявки в статусе «{app.status_label}»."
            )

        # Проверяем, нет ли у ребёнка другого активного слота в рамках этого набора
        child_other_active = db.scalar(
            select(Booking)
            .join(Application, Booking.application_id == Application.id)
            .where(
                Application.child_id == app.child_id,
                Application.intake_id == app.intake_id,
                Booking.status == "active",
                Booking.application_id != app.id,
            )
        )
        if child_other_active is not None:
            raise SlotError(
                "У ребёнка уже есть активная запись на прослушивание по другой заявке в этом наборе."
            )

        # Если по этой заявке уже есть активная бронь — перенос
        existing = db.scalar(
            select(Booking).where(
                Booking.application_id == app.id,
                Booking.status == "active",
            )
        )
        old_slot_id: Optional[int] = None
        if existing is not None:
            if existing.slot_id == slot.id:
                raise SlotError("Вы уже записаны на этот слот.")
            old_slot = db.get(AuditionSlot, existing.slot_id)
            if old_slot and (actor.role == ROLE_PARENT or not bypass_24h_for_staff):
                check_slot_reschedule_window(old_slot, current)
            old_slot_id = existing.slot_id
            existing.status = "cancelled"
            existing.cancelled_at = utcnow()
            db.flush()

        # Ключевая проверка ёмкости под эксклюзивной блокировкой BEGIN IMMEDIATE
        booked = get_slot_booked_count(db, slot.id)
        if booked >= slot.capacity:
            raise SlotError("Все места в этом слоте уже заняты. Выберите другое время.")

        booking = Booking(
            application_id=app.id,
            slot_id=slot.id,
            status="active",
            booked_by_user_id=actor.id,
        )
        db.add(booking)

        old_status = app.status
        if old_status == STATUS_NO_SHOW:
            app.reschedule_after_noshow_used = True
        if old_status in {STATUS_UNDER_REVIEW, STATUS_NO_SHOW, STATUS_SUBMITTED}:
            app.status = STATUS_AUDITION_SCHEDULED
        app.updated_at = utcnow()
        db.flush()

        slot_label = f"{slot.slot_date.strftime('%d.%m.%Y')} {slot.start_time.strftime('%H:%M')} ({slot.room})"
        action_name = "slot_rescheduled" if old_slot_id else "slot_booked"
        summary = (
            f"Заявка {app.number}: перенос прослушивания на {slot_label}"
            if old_slot_id
            else f"Заявка {app.number}: запись на прослушивание {slot_label}"
        )

        log_audit(
            db,
            action=action_name,
            entity_type="application",
            entity_id=app.id,
            actor=actor,
            summary=summary,
            before={"status": old_status, "slot_id": old_slot_id},
            after={"status": app.status, "slot_id": slot.id, "booking_id": booking.id},
            ip_address=ip_address,
        )

        parent = db.get(User, app.parent_id)
        if parent:
            notify_user(
                db,
                user=parent,
                application_id=app.id,
                title="Назначено время прослушивания" if not old_slot_id else "Прослушивание перенесено",
                body=(
                    f"По заявке {app.number} ({app.child.full_name}, «{app.program.name}») "
                    f"закреплено время прослушивания: {slot_label}. "
                    f"Комиссия: {slot.commission_members}."
                ),
            )

        return booking


def cancel_booking(
    db: Session,
    *,
    application_id: int,
    actor: User,
    now: Optional[datetime] = None,
    ip_address: Optional[str] = None,
    bypass_24h_for_staff: bool = True,
) -> None:
    """Отмена активной брони с проверкой 24-часового порога для родителя."""
    current = now or datetime.now()

    with immediate_write_transaction(db):
        app = db.get(Application, application_id)
        if not app:
            raise SlotError("Заявка не найдена.")
        if actor.role == ROLE_PARENT and app.parent_id != actor.id:
            raise SlotError("Нет доступа к указанной заявке.")

        booking = db.scalar(
            select(Booking).where(
                Booking.application_id == app.id,
                Booking.status == "active",
            )
        )
        if not booking:
            raise SlotError("Активная запись на прослушивание не найдена.")

        slot = db.get(AuditionSlot, booking.slot_id)
        if slot and (actor.role == ROLE_PARENT or not bypass_24h_for_staff):
            check_slot_reschedule_window(slot, current)

        booking.status = "cancelled"
        booking.cancelled_at = utcnow()
        old_status = app.status
        if app.status == STATUS_AUDITION_SCHEDULED:
            app.status = STATUS_UNDER_REVIEW
        app.updated_at = utcnow()

        log_audit(
            db,
            action="slot_cancelled",
            entity_type="application",
            entity_id=app.id,
            actor=actor,
            summary=f"Заявка {app.number}: отменена запись на слот #{booking.slot_id}",
            before={"status": old_status, "slot_id": booking.slot_id},
            after={"status": app.status, "slot_id": None},
            ip_address=ip_address,
        )

        parent = db.get(User, app.parent_id)
        if parent:
            notify_user(
                db,
                user=parent,
                application_id=app.id,
                title="Запись на прослушивание отменена",
                body=f"Запись на прослушивание по заявке {app.number} отменена. Вы можете выбрать другой слот.",
            )
