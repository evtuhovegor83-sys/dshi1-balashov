from __future__ import annotations

import re
from datetime import timedelta
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.orm import sessionmaker

from app.db import create_db_engine, get_db, init_db
from app.main import app
from app.models import EmailOutbox, User, UserSession, utcnow
from seed import seed_database


def _csrf(html: str) -> str:
    m = re.search(r'name="csrf_token"\s+value="([^"]+)"', html)
    assert m, "CSRF token not found"
    return m.group(1)


@pytest.fixture()
def auth_env(tmp_path: Path):
    db_file = tmp_path / "auth_test.db"
    eng = create_db_engine(f"sqlite:///{db_file.as_posix()}")
    init_db(eng)
    factory = sessionmaker(bind=eng, autoflush=False, autocommit=False, expire_on_commit=False)
    with factory() as db:
        seed_database(db)

    def _override_db():
        with factory() as db:
            yield db

    app.dependency_overrides[get_db] = _override_db
    try:
        yield factory
    finally:
        app.dependency_overrides.clear()
        eng.dispose()


def _login(client: TestClient, login_id: str, password: str):
    page = client.get("/auth/login")
    token = _csrf(page.text)
    return client.post(
        "/auth/login",
        data={"csrf_token": token, "login_id": login_id, "password": password},
        follow_redirects=False,
    )


def test_registration_csrf_validation_and_session(auth_env):
    factory = auth_env
    client = TestClient(app)

    # Без CSRF-токена POST отклоняется с 403
    no_csrf = client.post("/auth/register", data={"last_name": "Иванов"})
    assert no_csrf.status_code == 403

    csrf = _csrf(client.get("/auth/register").text)

    # Невалидная регистрация (дубликат email, плохой телефон, без 152-ФЗ) -> 422
    bad = client.post(
        "/auth/register",
        data={
            "csrf_token": csrf,
            "last_name": "соколова",
            "first_name": "мария",
            "patronymic": "123",
            "phone": "+7 (011) 222-33-44",
            "email": "parent1@example.ru",
            "password": "short",
            "password_confirm": "other",
            "consent_pdn": "",
        },
    )
    assert bad.status_code == 422
    assert "соколова" in bad.text  # значения сохраняются
    assert "уже зарегистрирован" in bad.text

    # Корректная регистрация
    ok = client.post(
        "/auth/register",
        data={
            "csrf_token": csrf,
            "last_name": "соколова",
            "first_name": "мария",
            "patronymic": "сергеевна",
            "phone": "8 (927) 888-77-66",
            "email": "Sokolova.Maria@Example.RU",
            "password": "Music2026!",
            "password_confirm": "Music2026!",
            "consent_pdn": "1",
        },
        follow_redirects=False,
    )
    assert ok.status_code == 303
    assert ok.headers["location"].startswith("/cabinet")
    set_cookie_hdr = ok.headers.get("set-cookie", "").lower()
    assert "httponly" in set_cookie_hdr
    assert "samesite=lax" in set_cookie_hdr

    with factory() as db:
        u = db.scalar(select(User).where(User.email == "sokolova.maria@example.ru"))
        assert u is not None
        assert u.full_name == "Соколова Мария Сергеевна"
        assert u.phone == "+79278887766"
        assert u.role == "parent"
        assert u.consent_pdn is True

    # Кабинет родителя открывается
    cab = client.get("/cabinet")
    assert cab.status_code == 200
    assert "Соколова Мария Сергеевна" in cab.text


def test_role_access_matrix_and_phone_login(auth_env):
    # Гость -> редирект на /auth/login
    guest = TestClient(app)
    for url in ("/cabinet", "/staff", "/admin"):
        r = guest.get(url, follow_redirects=False)
        assert r.status_code == 303
        assert r.headers["location"].startswith(f"/auth/login?next={url}")

    # Родитель (вход по телефону в формате 8...)
    parent_c = TestClient(app)
    r = _login(parent_c, "8 (927) 111-22-33", "Parent2026!")
    assert r.status_code == 303
    assert r.headers["location"] == "/cabinet"
    assert parent_c.get("/cabinet").status_code == 200
    assert parent_c.get("/staff").status_code == 403
    assert parent_c.get("/admin").status_code == 403

    # Секретарь
    sec_c = TestClient(app)
    r = _login(sec_c, "secretary@dshi1-balashov.ru", "Secret2026!")
    assert r.status_code == 303
    assert r.headers["location"] == "/staff"
    assert sec_c.get("/staff").status_code == 200
    assert sec_c.get("/cabinet").status_code == 403
    assert sec_c.get("/admin").status_code == 403

    # Администратор
    adm_c = TestClient(app)
    r = _login(adm_c, "admin@dshi1-balashov.ru", "Admin2026!")
    assert r.status_code == 303
    assert r.headers["location"] == "/admin"
    assert adm_c.get("/admin").status_code == 200
    assert adm_c.get("/staff").status_code == 200


def test_login_rate_limit_lockout_and_idle_timeout(auth_env):
    factory = auth_env
    client = TestClient(app)

    # 4 неверных попытки -> 422, 5-я -> 429 блокировка на 15 мин
    for i in range(4):
        resp = _login(client, "parent2@example.ru", f"WrongPass{i}!")
        assert resp.status_code == 422
    locked = _login(client, "parent2@example.ru", "WrongPass5!")
    assert locked.status_code == 429
    assert "заблокирован" in locked.text

    # Даже с верным паролем во время блокировки -> 429
    still_locked = _login(client, "parent2@example.ru", "Parent2026!")
    assert still_locked.status_code == 429

    # Проверка таймаута бездействия сессии на parent1
    p1 = TestClient(app)
    assert _login(p1, "parent1@example.ru", "Parent2026!").status_code == 303
    assert p1.get("/cabinet").status_code == 200

    with factory() as db:
        sess = db.scalar(select(UserSession))
        assert sess is not None
        sess.last_activity_at = utcnow() - timedelta(minutes=60)
        db.commit()

    expired = p1.get("/cabinet", follow_redirects=False)
    assert expired.status_code == 303
    assert "reason=expired" in expired.headers["location"]


def test_password_recovery_and_logout(auth_env):
    factory = auth_env
    client = TestClient(app)

    # Входим и сохраняем сессию
    assert _login(client, "parent1@example.ru", "Parent2026!").status_code == 303
    assert client.get("/cabinet").status_code == 200

    # Запрашиваем восстановление пароля другим клиентом
    anon = TestClient(app)
    csrf = _csrf(anon.get("/auth/forgot").text)
    r = anon.post(
        "/auth/forgot",
        data={"csrf_token": csrf, "email": "parent1@example.ru"},
        follow_redirects=False,
    )
    assert r.status_code == 303

    with factory() as db:
        mail = db.scalar(
            select(EmailOutbox)
            .where(EmailOutbox.to_email == "parent1@example.ru", EmailOutbox.related_type == "password_reset")
            .order_by(EmailOutbox.id.desc())
        )
        assert mail is not None
        m = re.search(r"/auth/reset/([A-Za-z0-9_\-]+)", mail.body)
        assert m, "Reset token URL not found in email outbox"
        reset_path = f"/auth/reset/{m.group(1)}"

    reset_page = anon.get(reset_path)
    assert reset_page.status_code == 200
    rc = _csrf(reset_page.text)
    done = anon.post(
        reset_path,
        data={"csrf_token": rc, "password": "NewMusic2026!", "password_confirm": "NewMusic2026!"},
        follow_redirects=False,
    )
    assert done.status_code == 303
    assert done.headers["location"] == "/auth/login?reset=1"

    # Старая сессия инвалидирована!
    assert client.get("/cabinet", follow_redirects=False).status_code == 303

    # Повторное использование токена запрещено
    assert anon.get(reset_path).status_code == 400

    # Вход с новым паролем успешен, затем выход через POST /auth/logout
    assert _login(anon, "parent1@example.ru", "NewMusic2026!").status_code == 303
    cab_html = anon.get("/cabinet").text
    logout_csrf = _csrf(cab_html)
    out = anon.post("/auth/logout", data={"csrf_token": logout_csrf}, follow_redirects=False)
    assert out.status_code == 303
    assert anon.get("/cabinet", follow_redirects=False).status_code == 303
