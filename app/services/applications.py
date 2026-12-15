from __future__ import annotations

from datetime import datetime
from typing import Optional

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.config import CONSENT_PDN_VERSION
from app.models import (
    ACTIVE_APPLICATION_STATUSES,
    Application,
    Booking,
    Child,
    Enrollment,
    Group,
    Intake,
    Program,
    ROLE_PARENT,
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
    User,
    utcnow,
)
from app.services.audit import log_audit
from app.services.notifications import notify_user
from app.validators import validate_age_for_program


class ApplicationError(ValueError):
    pass


# Конечный автомат переходов строго по разделу 4 плана
ALLOWED_TRANSITIONS: dict[str, set[str]] = {
    STATUS_DRAFT: {STATUS_SUBMITTED},
    STATUS_SUBMITTED: {STATUS_UNDER_REVIEW, STATUS_WITHDRAWN},
    STATUS_UNDER_REVIEW: {STATUS_DOCS_NEEDED, STATUS_AUDITION_SCHEDULED, STATUS_WITHDRAWN},
    STATUS_DOCS_NEEDED: {STATUS_UNDER_REVIEW, STATUS_WITHDRAWN},
    STATUS_AUDITION_SCHEDULED: {
        STATUS_AUDITION_SCHEDULED,  # перенос слота >= 24 ч
        STATUS_AUDITION_PASSED,
        STATUS_NO_SHOW,
        STATUS_WITHDRAWN,
    },
    STATUS_NO_SHOW: {STATUS_AUDITION_SCHEDULED, STATUS_WITHDRAWN},
    STATUS_AUDITION_PASSED: {STATUS_ENROLLED, STATUS_REJECTED},
    STATUS_ENROLLED: set(),
    STATUS_REJECTED: set(),
    STATUS_WITHDRAWN: set(),
}


def generate_application_number(db: Session, year: Optional[int] = None) -> str:
    yr = year or datetime.now().year
    prefix = f"ДШИ-{yr}-"
    existing = db.scalars(
        select(Application.number).where(Application.number.like(f"{prefix}%"))
    ).all()
    max_seq = 0
    for num in existing:
        tail = num.replace(prefix, "")
        if tail.isdigit():
            max_seq = max(max_seq, int(tail))
    return f"{prefix}{max_seq + 1:04d}"


def check_no_duplicate_application(
    db: Session,
    *,
    child_id: int,
    program_id: int,
    intake_id: int,
    exclude_application_id: Optional[int] = None,
) -> None:
    stmt = select(Application).where(
        Application.child_id == child_id,
        Application.program_id == program_id,
        Application.intake_id == intake_id,
        Application.status.in_(ACTIVE_APPLICATION_STATUSES),
    )
    if exclude_application_id is not None:
        stmt = stmt.where(Application.id != exclude_application_id)

    duplicate = db.scalar(stmt)
    if duplicate is not None:
        raise ApplicationError(
            f"По этому ребёнку уже подана активная заявка {duplicate.number} на выбранную программу в текущем наборе."
        )


def create_application(
    db: Session,
    *,
    parent: User,
    child: Child,
    program: Program,
    intake: Intake,
    instrument_choice: Optional[str] = None,
    parent_comment: Optional[str] = None,
    submit_immediately: bool = False,
    consent_pdn: bool = False,
    ip_address: Optional[str] = None,
) -> Application:
    if child.parent_id != parent.id:
        raise ApplicationError("Вы можете подавать заявку только на своего ребёнка.")

    if not intake.is_open:
        raise ApplicationError("Приём заявок сейчас закрыт.")

    if not program.is_active:
        raise ApplicationError("Выбранная образовательная программа сейчас не ведёт набор.")

    validate_age_for_program(
        birth_date=child.birth_date,
        age_min_months=program.age_min_months,
        age_max_months=program.age_max_months,
        cutoff_date=intake.age_cutoff_date,
        program_name=program.name,
    )

    check_no_duplicate_application(
        db,
        child_id=child.id,
        program_id=program.id,
        intake_id=intake.id,
    )

    if submit_immediately and not consent_pdn:
        raise ApplicationError("Для отправки заявки необходимо согласие на обработку персональных данных (152-ФЗ).")

    now = utcnow()
    status = STATUS_SUBMITTED if submit_immediately else STATUS_DRAFT
    app = Application(
        number=generate_application_number(db),
        parent_id=parent.id,
        child_id=child.id,
        program_id=program.id,
        intake_id=intake.id,
        status=status,
        instrument_choice=(instrument_choice or "").strip() or None,
        parent_comment=(parent_comment or "").strip() or None,
        consent_pdn=consent_pdn,
        consent_version=CONSENT_PDN_VERSION if consent_pdn else None,
        consent_at=now if consent_pdn else None,
        submitted_at=now if submit_immediately else None,
    )
    db.add(app)
    db.flush()

    log_audit(
        db,
        action="application_submitted" if submit_immediately else "application_draft_created",
        entity_type="application",
        entity_id=app.id,
        actor=parent,
        summary=f"Создана заявка {app.number} ({STATUS_LABELS[status]}) — {child.full_name}, «{program.name}»",
        before=None,
        after={"number": app.number, "status": status, "program_id": program.id, "child_id": child.id},
        ip_address=ip_address,
    )

    if submit_immediately:
        notify_user(
            db,
            user=parent,
            application_id=app.id,
            title=f"Заявка {app.number} зарегистрирована",
            body=(
                f"Ваша заявка {app.number} на программу «{program.name}» для {child.full_name} "
                f"принята в обработку приёмной комиссией."
            ),
        )

    return app


def transition_application_status(
    db: Session,
    *,
    application: Application,
    new_status: str,
    actor: User,
    comment: Optional[str] = None,
    decision_reason: Optional[str] = None,
    audition_score: Optional[int] = None,
    audition_notes: Optional[str] = None,
    group_id: Optional[int] = None,
    order_number: Optional[str] = None,
    ip_address: Optional[str] = None,
) -> Application:
    """Единственная точка смены статуса заявки с проверкой графа переходов, прав, аудита и уведомления."""
    old_status = application.status
    if new_status not in ALLOWED_TRANSITIONS.get(old_status, set()):
        raise ApplicationError(
            f"Недопустимый переход статуса: «{STATUS_LABELS.get(old_status, old_status)}» "
            f"→ «{STATUS_LABELS.get(new_status, new_status)}»."
        )

    # Проверка ролевых ограничений на переходы
    if actor.role == ROLE_PARENT:
        if application.parent_id != actor.id:
            raise ApplicationError("Нет доступа к указанной заявке.")
        allowed_parent = {
            (STATUS_DRAFT, STATUS_SUBMITTED),
            (STATUS_DOCS_NEEDED, STATUS_UNDER_REVIEW),
            (STATUS_SUBMITTED, STATUS_WITHDRAWN),
            (STATUS_UNDER_REVIEW, STATUS_WITHDRAWN),
            (STATUS_DOCS_NEEDED, STATUS_WITHDRAWN),
            (STATUS_AUDITION_SCHEDULED, STATUS_WITHDRAWN),
            (STATUS_NO_SHOW, STATUS_WITHDRAWN),
        }
        if (old_status, new_status) not in allowed_parent:
            raise ApplicationError("У родителя нет прав для выполнения этого перехода статуса.")

    if new_status == STATUS_REJECTED:
        if not decision_reason or len(decision_reason.strip()) < 5:
            raise ApplicationError("При отказе необходимо указать причину решения (не менее 5 символов).")
        application.decision_reason = decision_reason.strip()

    if new_status == STATUS_DOCS_NEEDED:
        if not comment or len(comment.strip()) < 5:
            raise ApplicationError("Укажите, какие именно документы нужно догрузить или исправить.")
        application.docs_needed_comment = comment.strip()

    if new_status == STATUS_AUDITION_PASSED:
        if audition_score is not None:
            if audition_score < 0 or audition_score > 100:
                raise ApplicationError("Оценка прослушивания должна быть от 0 до 100 баллов.")
            application.audition_score = audition_score
        if audition_notes:
            application.audition_notes = audition_notes.strip()
        for b in application.bookings:
            if b.status == "active":
                b.status = "completed"

    if new_status == STATUS_NO_SHOW:
        for b in application.bookings:
            if b.status == "active":
                b.status = "no_show"

    if new_status == STATUS_WITHDRAWN:
        # При отзыве освобождаем активный слот!
        for b in application.bookings:
            if b.status == "active":
                b.status = "cancelled"
                b.cancelled_at = utcnow()

    if new_status == STATUS_SUBMITTED:
        if not application.consent_pdn:
            raise ApplicationError("Необходимо согласие на обработку персональных данных (152-ФЗ).")
        application.submitted_at = utcnow()

    if new_status == STATUS_ENROLLED:
        if not group_id:
            raise ApplicationError("Для зачисления необходимо выбрать учебную группу.")
        group = db.get(Group, group_id)
        if not group or group.program_id != application.program_id:
            raise ApplicationError("Выбранная группа не соответствует программе заявки.")
        enrolled_count = int(
            db.scalar(select(func.count(Enrollment.id)).where(Enrollment.group_id == group.id)) or 0
        )
        if enrolled_count >= group.capacity:
            raise ApplicationError(f"В группе «{group.name}» нет свободных мест ({enrolled_count}/{group.capacity}).")

        enrollment = Enrollment(
            application_id=application.id,
            child_id=application.child_id,
            group_id=group.id,
            enrolled_by_user_id=actor.id,
            order_number=(order_number or "").strip() or f"Приказ № {application.id:03d}-у",
        )
        db.add(enrollment)
        if decision_reason:
            application.decision_reason = decision_reason.strip()

    if comment and new_status != STATUS_DOCS_NEEDED:
        application.staff_comment = comment.strip()

    before_snap = {"status": old_status, "audition_score": application.audition_score}
    application.status = new_status
    application.updated_at = utcnow()
    db.flush()

    summary = (
        f"Заявка {application.number}: "
        f"«{STATUS_LABELS[old_status]}» → «{STATUS_LABELS[new_status]}»"
    )
    log_audit(
        db,
        action=f"status_{new_status}",
        entity_type="application",
        entity_id=application.id,
        actor=actor,
        summary=summary,
        before=before_snap,
        after={
            "status": new_status,
            "decision_reason": application.decision_reason,
            "audition_score": application.audition_score,
            "group_id": group_id,
        },
        ip_address=ip_address,
    )

    parent = db.get(User, application.parent_id)
    if parent:
        extra = ""
        if new_status == STATUS_DOCS_NEEDED and application.docs_needed_comment:
            extra = f" Комментарий комиссии: {application.docs_needed_comment}"
        elif new_status == STATUS_REJECTED and application.decision_reason:
            extra = f" Причина: {application.decision_reason}"
        elif new_status == STATUS_ENROLLED and group_id:
            grp = db.get(Group, group_id)
            if grp:
                extra = f" Ребёнок распределён в группу «{grp.name}»."
        elif new_status == STATUS_AUDITION_PASSED and application.audition_score is not None:
            extra = f" Итоговая оценка комиссии: {application.audition_score} б."

        notify_user(
            db,
            user=parent,
            application_id=application.id,
            title=f"Статус заявки {application.number}: {STATUS_LABELS[new_status]}",
            body=f"По заявке {application.number} установлен статус «{STATUS_LABELS[new_status]}».{extra}",
        )

    return application
