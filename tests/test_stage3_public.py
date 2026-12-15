from __future__ import annotations

from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import func, select
from sqlalchemy.orm import sessionmaker

from app.db import create_db_engine, get_db, init_db
from app.main import app
from app.models import AuditLog, EmailOutbox, FeedbackMessage
from seed import seed_database


@pytest.fixture()
def public_client(tmp_path: Path):
    db_file = tmp_path / "public_test.db"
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
        yield TestClient(app), factory
    finally:
        app.dependency_overrides.clear()
        eng.dispose()


@pytest.mark.parametrize(
    "path,expected_text",
    [
        ("/", "Детская школа искусств № 1 города Балашова"),
        ("/about", "Более семидесяти лет художественного образования"),
        ("/departments", "Фортепианное отделение"),
        ("/departments?ptype=dpop", "ДПОП"),
        ("/departments?ptype=dop", "ДОП"),
        ("/departments/fortepiano", "Егорова Ольга Юрьевна"),
        ("/departments/horeograficheskoe", "Хореографическое творчество"),
        ("/teachers", "Педагогический состав"),
        ("/teachers?dept=narodnoe", "Власов Алексей Валерьевич"),
        ("/teachers?q=фортепиано", "Егорова"),
        ("/events", "Зимняя сказка"),
        ("/events?filter_type=pushkin", "Пушкинская карта"),
        ("/news", "Театральное Приволжье"),
        ("/news/zimnyaya-skazka-2026", "Зимняя сказка"),
        ("/admission", "Правила приёма и вступительных прослушиваний"),
        ("/svedeniya", "6440012495"),
        ("/contacts", "Написать в приёмную комиссию"),
    ],
)
def test_all_public_routes_return_200(public_client, path, expected_text):
    client, _ = public_client
    r = client.get(path)
    assert r.status_code == 200
    assert expected_text in r.text


def test_unknown_department_and_news_return_404(public_client):
    client, _ = public_client
    assert client.get("/departments/nonexistent-dept").status_code == 404
    assert client.get("/news/nonexistent-slug").status_code == 404


def _extract_csrf(html: str) -> str:
    import re
    m = re.search(r'name="csrf_token"\s+value="([^"]+)"', html)
    assert m, "CSRF token not found in form"
    return m.group(1)


def test_contacts_feedback_validation_and_persistence(public_client):
    client, factory = public_client
    csrf = _extract_csrf(client.get("/contacts").text)

    # 1. Невалидные данные -> 422, ошибки рядом с полями, введённые значения сохранены
    bad = client.post(
        "/contacts",
        data={
            "csrf_token": csrf,
            "sender_name": "John123",
            "phone": "+7 (012) 345-67-89",
            "email": "spam@mailinator.com",
            "subject": "а",
            "message": "коротко",
            "consent_pdn": "",
        },
    )
    assert bad.status_code == 422
    assert "Проверьте заполнение полей" in bad.text
    assert "John123" in bad.text  # введённые данные не потеряны!
    assert "одноразовых почтовых адресов" in bad.text

    # 2. Валидная отправка -> 303 PRG, сохранение в БД + аудит + email_outbox
    ok = client.post(
        "/contacts",
        data={
            "csrf_token": csrf,
            "sender_name": "петрова анна ивановна",
            "phone": "89275554433",
            "email": "anna.petrova@example.ru",
            "subject": "Вопрос о прослушивании на скрипку",
            "message": "Здравствуйте! Подскажите, нужен ли свой инструмент на первом прослушивании?",
            "consent_pdn": "1",
        },
        follow_redirects=False,
    )
    assert ok.status_code == 303
    assert ok.headers["location"] == "/contacts?sent=1"

    with factory() as db:
        fb = db.scalar(
            select(FeedbackMessage).where(FeedbackMessage.phone == "+79275554433")
        )
        assert fb is not None
        assert fb.sender_name == "Петрова Анна Ивановна"
        assert fb.email == "anna.petrova@example.ru"
        assert db.scalar(
            select(func.count(EmailOutbox.id)).where(EmailOutbox.to_email == "anna.petrova@example.ru")
        ) == 1
        assert db.scalar(
            select(func.count(AuditLog.id)).where(AuditLog.action == "feedback_created")
        ) >= 1

    # 3. Honeypot: бот заполнил скрытое поле website -> редирект без записи в БД
    before_cnt = 0
    with factory() as db:
        before_cnt = db.scalar(select(func.count(FeedbackMessage.id)))
    bot = client.post(
        "/contacts",
        data={
            "csrf_token": csrf,
            "sender_name": "Бот Спамер",
            "phone": "+79279998877",
            "subject": "Реклама",
            "message": "Купите слона недорого прямо сейчас!",
            "consent_pdn": "1",
            "website": "http://spam.example",
        },
        follow_redirects=False,
    )
    assert bot.status_code == 303
    with factory() as db:
        assert db.scalar(select(func.count(FeedbackMessage.id))) == before_cnt
