from __future__ import annotations

from typing import Optional

from sqlalchemy.orm import Session

from app.models import EmailOutbox, Notification, User


def notify_user(
    db: Session,
    *,
    user: User,
    title: str,
    body: str,
    application_id: Optional[int] = None,
    send_email_copy: bool = True,
    related_type: Optional[str] = None,
    related_id: Optional[int] = None,
) -> Notification:
    """Создаёт уведомление в личном кабинете и записывает копию в журнал исходящих e-mail (имитация)."""
    notif = Notification(
        user_id=user.id,
        application_id=application_id,
        title=title[:180],
        body=body,
        is_read=False,
    )
    db.add(notif)

    if send_email_copy and user.email:
        log_email(
            db,
            to_email=user.email,
            subject=f"ДШИ № 1 г. Балашова: {title}",
            body=body,
            related_type=related_type or ("application" if application_id else "notification"),
            related_id=related_id or application_id,
        )

    return notif


def log_email(
    db: Session,
    *,
    to_email: str,
    subject: str,
    body: str,
    related_type: Optional[str] = None,
    related_id: Optional[int] = None,
) -> EmailOutbox:
    mail = EmailOutbox(
        to_email=to_email,
        subject=subject[:200],
        body=body,
        status="logged",
        related_type=related_type,
        related_id=related_id,
    )
    db.add(mail)
    return mail
