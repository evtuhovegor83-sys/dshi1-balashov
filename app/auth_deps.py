from __future__ import annotations

from datetime import timedelta
from typing import Callable, Optional
from urllib.parse import quote

from fastapi import Depends, HTTPException, Request, Response
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.config import (
    SESSION_COOKIE_NAME,
    SESSION_IDLE_MINUTES,
    SESSION_MAX_HOURS,
)
from app.db import SessionLocal, get_db
from app.models import Notification, User, UserSession, utcnow
from app.security import generate_token, hash_token, verify_csrf

GUEST_CSRF_COOKIE = "dshi_csrf"


class LoginRequiredRedirect(Exception):
    """Исключение для перенаправления неавторизованного пользователя на /auth/login."""

    def __init__(self, next_url: str, reason: str = ""):
        self.next_url = next_url
        self.reason = reason


def is_safe_next_url(url: str | None) -> bool:
    if not url:
        return False
    return url.startswith("/") and not url.startswith("//") and not url.startswith("/\\")


def create_user_session(
    db: Session,
    *,
    user: User,
    request: Request,
) -> tuple[str, UserSession]:
    """Создаёт серверную сессию в БД и возвращает (сырой_токен_для_куки, запись)."""
    raw_token = generate_token(32)
    csrf = generate_token(24)
    now = utcnow()
    sess = UserSession(
        token_hash=hash_token(raw_token),
        user_id=user.id,
        csrf_token=csrf,
        created_at=now,
        last_activity_at=now,
        expires_at=now + timedelta(hours=SESSION_MAX_HOURS),
        ip_address=request.client.host if request.client else None,
        user_agent=(request.headers.get("user-agent") or "")[:255],
    )
    db.add(sess)
    db.flush()
    return raw_token, sess


def set_session_cookie(response: Response, raw_token: str) -> None:
    response.set_cookie(
        key=SESSION_COOKIE_NAME,
        value=raw_token,
        httponly=True,
        samesite="lax",
        secure=False,  # Локальный HTTP для практикума; в проде за HTTPS включается True
        max_age=SESSION_MAX_HOURS * 3600,
        path="/",
    )


def clear_session_cookie(response: Response) -> None:
    response.delete_cookie(key=SESSION_COOKIE_NAME, path="/")


def load_session_into_request(request: Request, db: Session) -> bool:
    """Загружает текущую сессию и пользователя в request.state. Возвращает True если сессия истекла."""
    request.state.user = None
    request.state.session = None
    request.state.unread_count = 0
    request.state.session_expired = False

    raw_cookie = request.cookies.get(SESSION_COOKIE_NAME)
    if raw_cookie:
        sess = db.scalar(
            select(UserSession).where(UserSession.token_hash == hash_token(raw_cookie))
        )
        now = utcnow()
        if sess is None:
            request.state.session_expired = True
        else:
            idle_deadline = sess.last_activity_at + timedelta(minutes=SESSION_IDLE_MINUTES)
            user = db.get(User, sess.user_id)
            if sess.expires_at <= now or idle_deadline <= now or not user or not user.is_active:
                db.delete(sess)
                db.commit()
                request.state.session_expired = True
            else:
                sess.last_activity_at = now
                db.commit()
                request.state.user = user
                request.state.session = sess
                request.state.csrf_token = sess.csrf_token
                request.state.unread_count = int(
                    db.scalar(
                        select(func.count(Notification.id)).where(
                            Notification.user_id == user.id,
                            Notification.is_read.is_(False),
                        )
                    )
                    or 0
                )
                return False

    # Для гостя используем стабильный CSRF-токен из HttpOnly куки (или создаём новый)
    guest_csrf = request.cookies.get(GUEST_CSRF_COOKIE)
    if not guest_csrf:
        guest_csrf = generate_token(24)
        request.state.new_guest_csrf = guest_csrf
    request.state.csrf_token = guest_csrf
    return request.state.session_expired


def get_optional_user(request: Request) -> Optional[User]:
    return getattr(request.state, "user", None)


def require_user(request: Request) -> User:
    user = getattr(request.state, "user", None)
    if user is None:
        next_path = request.url.path
        if request.url.query:
            next_path = f"{next_path}?{request.url.query}"
        reason = "expired" if getattr(request.state, "session_expired", False) else ""
        raise LoginRequiredRedirect(next_url=next_path, reason=reason)
    return user


def require_roles(*allowed_roles: str) -> Callable[[Request], User]:
    def _dep(request: Request) -> User:
        user = require_user(request)
        if user.role not in allowed_roles:
            raise HTTPException(status_code=403, detail="Недостаточно прав доступа")
        return user

    return _dep


def ensure_csrf(request: Request, provided_token: Optional[str]) -> None:
    expected = getattr(request.state, "csrf_token", None)
    if not verify_csrf(expected, provided_token):
        raise HTTPException(status_code=403, detail="Ошибка проверки CSRF-токена. Обновите страницу и повторите действие.")


def role_home_url(role: str) -> str:
    if role == "admin":
        return "/admin"
    if role == "secretary":
        return "/staff"
    return "/cabinet"


def build_login_redirect_url(next_url: str, reason: str = "") -> str:
    q = f"?next={quote(next_url, safe='/')}"
    if reason:
        q += f"&reason={quote(reason)}"
    return f"/auth/login{q}"
