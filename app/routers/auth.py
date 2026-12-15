from __future__ import annotations

from datetime import timedelta
from typing import Optional

from fastapi import APIRouter, Depends, Form, Query, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from sqlalchemy import delete, select
from sqlalchemy.orm import Session

from app.auth_deps import (
    clear_session_cookie,
    create_user_session,
    ensure_csrf,
    is_safe_next_url,
    role_home_url,
    set_session_cookie,
)
from app.config import CONSENT_PDN_VERSION, LOGIN_LOCK_MINUTES, LOGIN_MAX_ATTEMPTS
from app.db import get_db
from app.models import PasswordResetToken, ROLE_PARENT, User, UserSession, utcnow
from app.security import generate_token, hash_password, hash_token, verify_password
from app.services.audit import log_audit
from app.services.notifications import log_email, notify_user
from app.validators import (
    ValidationError,
    normalize_phone,
    validate_email,
    validate_fio_part,
    validate_password,
)
from app.web import render_page

router = APIRouter(prefix="/auth", tags=["auth"])


@router.get("/login", response_class=HTMLResponse)
def login_page(
    request: Request,
    next: str = Query(default=""),
    reason: str = Query(default=""),
    reset: int = Query(default=0),
    db: Session = Depends(get_db),
):
    if getattr(request.state, "user", None) is not None:
        return RedirectResponse(url=role_home_url(request.state.user.role), status_code=303)

    info_msg = ""
    if reason == "expired":
        info_msg = "Время вашей сессии истекло из-за бездействия. Войдите снова."
    elif reason == "logout":
        info_msg = "Вы успешно вышли из учётной записи."
    elif reset:
        info_msg = "Пароль успешно обновлён. Войдите с новым паролем."

    return render_page(
        request,
        "auth/login.html",
        {
            "next_url": next if is_safe_next_url(next) else "",
            "info_msg": info_msg,
            "errors": {},
            "form_data": {},
        },
        db=db,
    )


@router.post("/login", response_class=HTMLResponse)
def login_submit(
    request: Request,
    login_id: str = Form(default=""),
    password: str = Form(default=""),
    next_url: str = Form(default=""),
    csrf_token: str = Form(default=""),
    db: Session = Depends(get_db),
):
    ensure_csrf(request, csrf_token)
    raw_id = login_id.strip()
    errors: dict[str, str] = {}
    form_data = {"login_id": raw_id}
    safe_next = next_url if is_safe_next_url(next_url) else ""

    if not raw_id:
        errors["login_id"] = "Укажите e-mail или номер телефона."
    if not password:
        errors["password"] = "Введите пароль."

    if errors:
        return render_page(
            request,
            "auth/login.html",
            {"next_url": safe_next, "info_msg": "", "errors": errors, "form_data": form_data},
            db=db,
            status_code=422,
        )

    # Определяем, введён e-mail или телефон
    user: Optional[User] = None
    if "@" in raw_id:
        user = db.scalar(select(User).where(User.email == raw_id.lower()))
    else:
        try:
            norm_phone = normalize_phone(raw_id)
            user = db.scalar(select(User).where(User.phone == norm_phone))
        except ValidationError:
            user = None

    now = utcnow()
    ip = request.client.host if request.client else None

    if user is not None:
        if not user.is_active:
            log_audit(
                db,
                action="login_blocked_inactive",
                entity_type="user",
                entity_id=user.id,
                actor=user,
                summary=f"Попытка входа в заблокированную учётную запись {user.email}",
                ip_address=ip,
            )
            db.commit()
            errors["_form"] = "Учётная запись заблокирована администратором. Обратитесь в учебную часть."
            return render_page(
                request,
                "auth/login.html",
                {"next_url": safe_next, "info_msg": "", "errors": errors, "form_data": form_data},
                db=db,
                status_code=403,
            )

        if user.locked_until and user.locked_until > now:
            mins = max(int((user.locked_until - now).total_seconds() // 60) + 1, 1)
            errors["_form"] = (
                f"Слишком много неудачных попыток входа. Попробуйте снова через {mins} мин. "
                f"или воспользуйтесь восстановлением пароля."
            )
            return render_page(
                request,
                "auth/login.html",
                {"next_url": safe_next, "info_msg": "", "errors": errors, "form_data": form_data},
                db=db,
                status_code=429,
            )

        if verify_password(password, user.password_hash):
            user.failed_login_attempts = 0
            user.locked_until = None
            raw_token, _ = create_user_session(db, user=user, request=request)
            log_audit(
                db,
                action="login_success",
                entity_type="user",
                entity_id=user.id,
                actor=user,
                summary=f"Вход в систему: {user.full_name} ({user.role})",
                ip_address=ip,
            )
            db.commit()
            target = safe_next or role_home_url(user.role)
            resp = RedirectResponse(url=target, status_code=303)
            set_session_cookie(resp, raw_token)
            return resp

        # Неверный пароль -> инкремент счётчика попыток и блокировка на 15 мин после 5 неудач
        user.failed_login_attempts += 1
        if user.failed_login_attempts >= LOGIN_MAX_ATTEMPTS:
            user.locked_until = now + timedelta(minutes=LOGIN_LOCK_MINUTES)
            user.failed_login_attempts = 0
            log_audit(
                db,
                action="login_locked",
                entity_type="user",
                entity_id=user.id,
                actor=user,
                summary=f"Временная блокировка входа на {LOGIN_LOCK_MINUTES} мин. после {LOGIN_MAX_ATTEMPTS} ошибок",
                ip_address=ip,
            )
            db.commit()
            errors["_form"] = (
                f"Превышено число попыток входа ({LOGIN_MAX_ATTEMPTS}). "
                f"Вход заблокирован на {LOGIN_LOCK_MINUTES} минут."
            )
            return render_page(
                request,
                "auth/login.html",
                {"next_url": safe_next, "info_msg": "", "errors": errors, "form_data": form_data},
                db=db,
                status_code=429,
            )

        remaining = LOGIN_MAX_ATTEMPTS - user.failed_login_attempts
        log_audit(
            db,
            action="login_failed",
            entity_type="user",
            entity_id=user.id,
            actor_role=user.role,
            summary=f"Неудачная попытка входа ({user.email}), осталось попыток: {remaining}",
            ip_address=ip,
        )
        db.commit()

    errors["_form"] = "Неверный e-mail, телефон или пароль."
    return render_page(
        request,
        "auth/login.html",
        {"next_url": safe_next, "info_msg": "", "errors": errors, "form_data": form_data},
        db=db,
        status_code=422,
    )


@router.get("/register", response_class=HTMLResponse)
def register_page(request: Request, db: Session = Depends(get_db)):
    if getattr(request.state, "user", None) is not None:
        return RedirectResponse(url=role_home_url(request.state.user.role), status_code=303)
    return render_page(
        request,
        "auth/register.html",
        {"errors": {}, "form_data": {}},
        db=db,
    )


@router.post("/register", response_class=HTMLResponse)
def register_submit(
    request: Request,
    last_name: str = Form(default=""),
    first_name: str = Form(default=""),
    patronymic: str = Form(default=""),
    phone: str = Form(default=""),
    email: str = Form(default=""),
    password: str = Form(default=""),
    password_confirm: str = Form(default=""),
    consent_pdn: Optional[str] = Form(default=None),
    website: str = Form(default=""),  # honeypot
    csrf_token: str = Form(default=""),
    db: Session = Depends(get_db),
):
    ensure_csrf(request, csrf_token)
    if website.strip():
        return RedirectResponse(url="/auth/login", status_code=303)

    form_data = {
        "last_name": last_name,
        "first_name": first_name,
        "patronymic": patronymic,
        "phone": phone,
        "email": email,
        "consent_pdn": bool(consent_pdn),
    }
    errors: dict[str, str] = {}

    clean_last = clean_first = clean_patr = clean_phone = clean_email = ""
    try:
        clean_last = validate_fio_part(last_name, "last_name", "Фамилия", required=True)
    except ValidationError as exc:
        errors["last_name"] = exc.message

    try:
        clean_first = validate_fio_part(first_name, "first_name", "Имя", required=True)
    except ValidationError as exc:
        errors["first_name"] = exc.message

    try:
        clean_patr = validate_fio_part(patronymic, "patronymic", "Отчество", required=False)
    except ValidationError as exc:
        errors["patronymic"] = exc.message

    try:
        clean_phone = normalize_phone(phone, field="phone")
    except ValidationError as exc:
        errors["phone"] = exc.message

    try:
        clean_email = validate_email(email, field="email", required=True) or ""
    except ValidationError as exc:
        errors["email"] = exc.message

    try:
        validate_password(password, phone=clean_phone or phone, email=clean_email or email)
    except ValidationError as exc:
        errors["password"] = exc.message

    if not errors.get("password") and password != password_confirm:
        errors["password_confirm"] = "Пароли не совпадают."

    if not consent_pdn:
        errors["consent_pdn"] = "Для регистрации необходимо согласие на обработку персональных данных (152-ФЗ)."

    # Проверка уникальности телефона и e-mail
    if not errors.get("phone") and db.scalar(select(User).where(User.phone == clean_phone)) is not None:
        errors["phone"] = "Пользователь с таким номером телефона уже зарегистрирован."
    if not errors.get("email") and db.scalar(select(User).where(User.email == clean_email)) is not None:
        errors["email"] = "Пользователь с такой электронной почтой уже зарегистрирован."

    if errors:
        return render_page(
            request,
            "auth/register.html",
            {"errors": errors, "form_data": form_data},
            db=db,
            status_code=422,
        )

    now = utcnow()
    user = User(
        role=ROLE_PARENT,
        last_name=clean_last,
        first_name=clean_first,
        patronymic=clean_patr or None,
        phone=clean_phone,
        email=clean_email,
        password_hash=hash_password(password),
        is_active=True,
        consent_pdn=True,
        consent_version=CONSENT_PDN_VERSION,
        consent_at=now,
    )
    db.add(user)
    db.flush()

    raw_token, _ = create_user_session(db, user=user, request=request)
    log_audit(
        db,
        action="user_registered",
        entity_type="user",
        entity_id=user.id,
        actor=user,
        summary=f"Регистрация родителя: {user.full_name} ({user.email})",
        after={"role": user.role, "phone": user.phone, "consent_version": CONSENT_PDN_VERSION},
        ip_address=request.client.host if request.client else None,
    )
    notify_user(
        db,
        user=user,
        title="Добро пожаловать в личный кабинет ДШИ № 1",
        body=(
            f"Здравствуйте, {user.full_name}! Ваша учётная запись родителя создана. "
            f"Добавьте профиль ребёнка в разделе «Мои дети» и подайте заявку на вступительное прослушивание."
        ),
        related_type="registration",
        related_id=user.id,
    )
    db.commit()

    resp = RedirectResponse(url="/cabinet?welcome=1", status_code=303)
    set_session_cookie(resp, raw_token)
    return resp


@router.post("/logout")
def logout_submit(
    request: Request,
    csrf_token: str = Form(default=""),
    db: Session = Depends(get_db),
):
    ensure_csrf(request, csrf_token)
    sess: Optional[UserSession] = getattr(request.state, "session", None)
    user: Optional[User] = getattr(request.state, "user", None)
    if sess is not None:
        db.execute(delete(UserSession).where(UserSession.id == sess.id))
        if user:
            log_audit(
                db,
                action="logout",
                entity_type="user",
                entity_id=user.id,
                actor=user,
                summary=f"Выход из системы: {user.full_name}",
                ip_address=request.client.host if request.client else None,
            )
        db.commit()
    resp = RedirectResponse(url="/auth/login?reason=logout", status_code=303)
    clear_session_cookie(resp)
    return resp


@router.get("/forgot", response_class=HTMLResponse)
def forgot_page(request: Request, sent: int = Query(default=0), db: Session = Depends(get_db)):
    return render_page(
        request,
        "auth/forgot.html",
        {"sent": bool(sent), "errors": {}, "form_data": {}},
        db=db,
    )


@router.post("/forgot", response_class=HTMLResponse)
def forgot_submit(
    request: Request,
    email: str = Form(default=""),
    csrf_token: str = Form(default=""),
    db: Session = Depends(get_db),
):
    ensure_csrf(request, csrf_token)
    errors: dict[str, str] = {}
    clean_email = ""
    try:
        clean_email = validate_email(email, field="email", required=True) or ""
    except ValidationError as exc:
        errors["email"] = exc.message

    if errors:
        return render_page(
            request,
            "auth/forgot.html",
            {"sent": False, "errors": errors, "form_data": {"email": email}},
            db=db,
            status_code=422,
        )

    user = db.scalar(select(User).where(User.email == clean_email, User.is_active.is_(True)))
    if user is not None:
        raw_reset = generate_token(32)
        prt = PasswordResetToken(
            user_id=user.id,
            token_hash=hash_token(raw_reset),
            expires_at=utcnow() + timedelta(hours=1),
        )
        db.add(prt)
        reset_link = f"{str(request.base_url).rstrip('/')}/auth/reset/{raw_reset}"
        log_email(
            db,
            to_email=user.email,
            subject="ДШИ № 1 г. Балашова: восстановление пароля",
            body=(
                f"Здравствуйте, {user.full_name}!\n"
                f"Для установки нового пароля перейдите по ссылке (действует 1 час):\n{reset_link}"
            ),
            related_type="password_reset",
            related_id=user.id,
        )
        log_audit(
            db,
            action="password_reset_requested",
            entity_type="user",
            entity_id=user.id,
            actor=user,
            summary=f"Запрошено восстановление пароля для {user.email}",
            ip_address=request.client.host if request.client else None,
        )
        db.commit()

    return RedirectResponse(url="/auth/forgot?sent=1", status_code=303)


@router.get("/reset/{token}", response_class=HTMLResponse)
def reset_page(request: Request, token: str, db: Session = Depends(get_db)):
    prt = db.scalar(
        select(PasswordResetToken).where(PasswordResetToken.token_hash == hash_token(token))
    )
    now = utcnow()
    invalid = prt is None or prt.used_at is not None or prt.expires_at <= now
    return render_page(
        request,
        "auth/reset.html",
        {"token": token, "invalid_token": invalid, "errors": {}},
        db=db,
        status_code=400 if invalid else 200,
    )


@router.post("/reset/{token}", response_class=HTMLResponse)
def reset_submit(
    request: Request,
    token: str,
    password: str = Form(default=""),
    password_confirm: str = Form(default=""),
    csrf_token: str = Form(default=""),
    db: Session = Depends(get_db),
):
    ensure_csrf(request, csrf_token)
    prt = db.scalar(
        select(PasswordResetToken).where(PasswordResetToken.token_hash == hash_token(token))
    )
    now = utcnow()
    if prt is None or prt.used_at is not None or prt.expires_at <= now:
        return render_page(
            request,
            "auth/reset.html",
            {"token": token, "invalid_token": True, "errors": {}},
            db=db,
            status_code=400,
        )

    user = db.get(User, prt.user_id)
    if not user or not user.is_active:
        return render_page(
            request,
            "auth/reset.html",
            {"token": token, "invalid_token": True, "errors": {}},
            db=db,
            status_code=400,
        )

    errors: dict[str, str] = {}
    try:
        validate_password(password, phone=user.phone, email=user.email)
    except ValidationError as exc:
        errors["password"] = exc.message
    if not errors.get("password") and password != password_confirm:
        errors["password_confirm"] = "Пароли не совпадают."

    if errors:
        return render_page(
            request,
            "auth/reset.html",
            {"token": token, "invalid_token": False, "errors": errors},
            db=db,
            status_code=422,
        )

    user.password_hash = hash_password(password)
    user.failed_login_attempts = 0
    user.locked_until = None
    prt.used_at = now
    # Завершаем все активные сессии пользователя после смены пароля
    db.execute(delete(UserSession).where(UserSession.user_id == user.id))
    log_audit(
        db,
        action="password_reset_completed",
        entity_type="user",
        entity_id=user.id,
        actor=user,
        summary=f"Пароль успешно сброшен для {user.email}",
        ip_address=request.client.host if request.client else None,
    )
    db.commit()
    return RedirectResponse(url="/auth/login?reset=1", status_code=303)
