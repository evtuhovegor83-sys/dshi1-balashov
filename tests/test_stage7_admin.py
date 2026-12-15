from __future__ import annotations

import re
from datetime import date, timedelta
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.orm import sessionmaker

from app.db import create_db_engine, get_db, init_db
from app.main import app
from app.models import (
    AuditLog,
    Department,
    EmailOutbox,
    EventItem,
    Intake,
    NewsItem,
    Program,
    ROLE_ADMIN,
    ROLE_PARENT,
    ROLE_SECRETARY,
    Teacher,
    User,
)
from seed import seed_database


def _csrf(html: str) -> str:
    m = re.search(r'name="csrf_token"\s+value="([^"]+)"', html)
    assert m, "CSRF token not found"
    return m.group(1)


@pytest.fixture()
def admin_env(tmp_path: Path):
    db_file = tmp_path / "admin_test.db"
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


def _login(email: str, password: str) -> TestClient:
    c = TestClient(app)
    csrf = _csrf(c.get("/auth/login").text)
    r = c.post(
        "/auth/login",
        data={"csrf_token": csrf, "login_id": email, "password": password},
        follow_redirects=False,
    )
    assert r.status_code == 303
    return c


def test_admin_access_control(admin_env):
    admin_paths = (
        "/admin",
        "/admin/users",
        "/admin/content",
        "/admin/departments",
        "/admin/intakes",
        "/admin/audit",
        "/admin/emails",
        "/admin/settings",
        "/admin/export/applications.csv",
        "/admin/export/audit.csv",
    )
    guest = TestClient(app)
    for p in admin_paths:
        r = guest.get(p, follow_redirects=False)
        assert r.status_code == 303
        assert "/auth/login" in r.headers["location"]

    parent = _login("parent1@example.ru", "Parent2026!")
    sec = _login("secretary@dshi1-balashov.ru", "Secret2026!")
    for client in (parent, sec):
        for p in admin_paths:
            assert client.get(p).status_code == 403

    adm = _login("admin@dshi1-balashov.ru", "Admin2026!")
    for p in admin_paths:
        assert adm.get(p).status_code == 200


def test_admin_users_guards_and_session_revocation(admin_env):
    adm = _login("admin@dshi1-balashov.ru", "Admin2026!")
    p2 = _login("parent2@example.ru", "Parent2026!")
    assert p2.get("/cabinet").status_code == 200

    users_html = adm.get("/admin/users").text
    csrf = _csrf(users_html)

    with admin_env() as db:
        admin_user = db.scalar(select(User).where(User.email == "admin@dshi1-balashov.ru"))
        parent2 = db.scalar(select(User).where(User.email == "parent2@example.ru"))
        admin_id = admin_user.id
        parent2_id = parent2.id

    # 1. Админ не может разжаловать или заблокировать самого себя
    r_self_role = adm.post(
        f"/admin/users/{admin_id}/role",
        data={"csrf_token": csrf, "new_role": ROLE_SECRETARY},
        follow_redirects=False,
    )
    assert "err=" in r_self_role.headers["location"]
    r_self_block = adm.post(
        f"/admin/users/{admin_id}/toggle-active",
        data={"csrf_token": csrf},
        follow_redirects=False,
    )
    assert "err=" in r_self_block.headers["location"]
    with admin_env() as db:
        u = db.get(User, admin_id)
        assert u.role == ROLE_ADMIN and u.is_active is True

    # 2. Создание нового администратора -> смена роли второго -> защита последнего админа
    r_create = adm.post(
        "/admin/users/create",
        data={
            "csrf_token": csrf,
            "last_name": "Соколова",
            "first_name": "Мария",
            "patronymic": "Игоревна",
            "phone": "+7 (927) 555-66-77",
            "email": "admin2@dshi1-balashov.ru",
            "role": ROLE_ADMIN,
            "password": "Strong2026!",
        },
        follow_redirects=False,
    )
    assert "msg=" in r_create.headers["location"]
    with admin_env() as db:
        adm2 = db.scalar(select(User).where(User.email == "admin2@dshi1-balashov.ru"))
        assert adm2 is not None and adm2.role == ROLE_ADMIN
        adm2_id = adm2.id

    # Разжалуем adm2 до секретаря (остаётся 1 активный админ)
    r_demote = adm.post(
        f"/admin/users/{adm2_id}/role",
        data={"csrf_token": csrf, "new_role": ROLE_SECRETARY},
        follow_redirects=False,
    )
    assert "msg=" in r_demote.headers["location"]
    with admin_env() as db:
        assert db.get(User, adm2_id).role == ROLE_SECRETARY

    # 3. Блокировка parent2 немедленно завершает его активную сессию!
    r_block_p2 = adm.post(
        f"/admin/users/{parent2_id}/toggle-active",
        data={"csrf_token": csrf},
        follow_redirects=False,
    )
    assert "msg=" in r_block_p2.headers["location"]
    r_p2_after = p2.get("/cabinet", follow_redirects=False)
    assert r_p2_after.status_code == 303
    assert "/auth/login" in r_p2_after.headers["location"]


def test_admin_content_departments_intakes_and_settings(admin_env):
    adm = _login("admin@dshi1-balashov.ru", "Admin2026!")
    p1 = _login("parent1@example.ru", "Parent2026!")
    csrf = _csrf(adm.get("/admin/content").text)

    # 1. Создание и скрытие новости + создание события
    r_news = adm.post(
        "/admin/news",
        data={
            "csrf_token": csrf,
            "title": "Весенний концерт фортепианного отделения",
            "summary": "Приглашаем родителей и гостей на весенний отчётный концерт учащихся школы.",
            "body": "В концертном зале выступят учащиеся младших и старших классов фортепианного отделения.",
            "image_path": "/static/img/school_building.jpg",
            "is_published": "1",
        },
        follow_redirects=False,
    )
    assert "msg=" in r_news.headers["location"]
    assert "Весенний концерт фортепианного отделения" in adm.get("/news").text

    with admin_env() as db:
        nw = db.scalar(select(NewsItem).where(NewsItem.title == "Весенний концерт фортепианного отделения"))
        assert nw is not None
        nw_id = nw.id
    adm.post(f"/admin/news/{nw_id}/toggle", data={"csrf_token": csrf})
    assert "Весенний концерт фортепианного отделения" not in adm.get("/news").text

    r_ev = adm.post(
        "/admin/events",
        data={
            "csrf_token": csrf,
            "title": "Вечер гитарной музыки",
            "event_date": (date.today() + timedelta(days=15)).isoformat(),
            "event_time": "17:30",
            "location": "Малый концертный зал",
            "description": "Выступление ансамблей гитаристов народного отделения школы искусств.",
            "is_free": "1",
            "is_published": "1",
        },
        follow_redirects=False,
    )
    assert "msg=" in r_ev.headers["location"]
    assert "Вечер гитарной музыки" in adm.get("/events").text

    # 2. Обновление квоты программы и добавление преподавателя
    with admin_env() as db:
        prog = db.scalar(select(Program))
        dept = db.scalar(select(Department))
        prog_id, dept_id = prog.id, dept.id

    r_prog = adm.post(
        f"/admin/programs/{prog_id}/update",
        data={"csrf_token": csrf, "quota_places": "24", "is_active": "1"},
        follow_redirects=False,
    )
    assert "msg=" in r_prog.headers["location"]
    with admin_env() as db:
        assert db.get(Program, prog_id).quota_places == 24

    r_teacher = adm.post(
        "/admin/teachers",
        data={
            "csrf_token": csrf,
            "department_id": str(dept_id),
            "full_name": "Морозова Светлана Павловна",
            "position": "Преподаватель",
            "subjects": "Фортепиано, концертмейстерский класс",
            "education": "СГК им. Л.В. Собинова",
            "category": "высшая",
            "experience_years": "14",
        },
        follow_redirects=False,
    )
    assert "msg=" in r_teacher.headers["location"]
    assert "Морозова Светлана Павловна" in adm.get("/teachers").text

    # 3. Закрытие набора мгновенно закрывает /cabinet/apply для родителя
    with admin_env() as db:
        open_intake = db.scalar(select(Intake).where(Intake.is_open.is_(True)))
        intake_id = open_intake.id

    adm.post(f"/admin/intakes/{intake_id}/toggle", data={"csrf_token": csrf})
    apply_closed = p1.get("/cabinet/apply")
    assert apply_closed.status_code == 200
    assert "закрыт" in apply_closed.text.lower()

    adm.post(f"/admin/intakes/{intake_id}/toggle", data={"csrf_token": csrf})
    apply_open = p1.get("/cabinet/apply")
    assert "Шаг 1" in apply_open.text or "Выберите ребёнка" in apply_open.text

    # 4. Настройки сайта обновляются в реальном времени и пишутся в аудит
    r_set = adm.post(
        "/admin/settings",
        data={"csrf_token": csrf, "setting__schedule": "Пн–Сб: 08:30 – 20:00, Вс — выходной"},
        follow_redirects=False,
    )
    assert "msg=" in r_set.headers["location"]
    assert "08:30 – 20:00" in adm.get("/contacts").text

    # 5. CSV-экспорты, аудит и исходящие письма
    csv_apps = adm.get("/admin/export/applications.csv")
    assert csv_apps.status_code == 200 and csv_apps.content.decode("utf-8").startswith("\ufeff")
    csv_audit = adm.get("/admin/export/audit.csv")
    assert csv_audit.status_code == 200 and "site_settings_updated" in csv_audit.content.decode("utf-8")

    audit_html = adm.get("/admin/audit").text
    assert "Обновлены настройки сайта" in audit_html

    emails_html = adm.get("/admin/emails").text
    assert "Журнал исходящих писем" in emails_html
