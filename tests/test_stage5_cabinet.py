from __future__ import annotations

import re
from datetime import date
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import func, select
from sqlalchemy.orm import sessionmaker

from app.db import create_db_engine, get_db, init_db
from app.main import app
from app.models import (
    Application,
    AuditionSlot,
    Booking,
    Child,
    Document,
    Intake,
    Program,
    STATUS_AUDITION_SCHEDULED,
    STATUS_WITHDRAWN,
)
from seed import seed_database


def _csrf(html: str) -> str:
    m = re.search(r'name="csrf_token"\s+value="([^"]+)"', html)
    assert m, "CSRF token not found"
    return m.group(1)


@pytest.fixture()
def cabinet_env(tmp_path: Path):
    db_file = tmp_path / "cabinet_test.db"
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


def _login_parent(email: str, password: str = "Parent2026!") -> TestClient:
    c = TestClient(app)
    csrf = _csrf(c.get("/auth/login").text)
    r = c.post(
        "/auth/login",
        data={"csrf_token": csrf, "login_id": email, "password": password},
        follow_redirects=False,
    )
    assert r.status_code == 303
    return c


def test_children_crud_and_duplicate_block(cabinet_env):
    p1 = _login_parent("parent1@example.ru")
    page = p1.get("/cabinet/children")
    assert page.status_code == 200
    csrf = _csrf(page.text)

    # Добавляем нового вымышленного ребёнка (8 лет на 1 сент. 2027)
    r = p1.post(
        "/cabinet/children",
        data={
            "csrf_token": csrf,
            "last_name": "иванова",
            "first_name": "дарья",
            "patronymic": "алексеевна",
            "birth_date": "2019-06-15",
            "birth_cert_series": "iv-сд",
            "birth_cert_number": "654321",
            "snils": "112-233-445 95",
            "benefit_category": "none",
        },
        follow_redirects=False,
    )
    assert r.status_code == 303
    assert r.headers["location"] == "/cabinet/children?saved=1"

    # Дубль того же ребёнка отклоняется с 422
    dup = p1.post(
        "/cabinet/children",
        data={
            "csrf_token": csrf,
            "last_name": "Иванова",
            "first_name": "Дарья",
            "patronymic": "Алексеевна",
            "birth_date": "2019-06-15",
            "birth_cert_series": "IV-СД",
            "birth_cert_number": "654321",
        },
    )
    assert dup.status_code == 422
    assert "уже добавлен" in dup.text


def test_full_4step_wizard_documents_idor_and_withdraw(cabinet_env):
    factory = cabinet_env
    p1 = _login_parent("parent1@example.ru")
    p2 = _login_parent("parent2@example.ru")

    with factory() as db:
        intake = db.scalar(select(Intake).where(Intake.is_open.is_(True)))
        cutoff_yr = intake.age_cutoff_date.year
        # Добавим ребёнка p1 подходящего под Живопись (8 лет)
        csrf = _csrf(p1.get("/cabinet/children").text)
        p1.post(
            "/cabinet/children",
            data={
                "csrf_token": csrf,
                "last_name": "Иванова",
                "first_name": "Полина",
                "patronymic": "Алексеевна",
                "birth_date": f"{cutoff_yr - 8}-04-10",
                "birth_cert_series": "IV-СД",
                "birth_cert_number": "777888",
            },
            follow_redirects=False,
        )
        child = db.scalar(select(Child).where(Child.first_name == "Полина"))
        prog = db.scalar(select(Program).where(Program.slug == "zhivopis-8"))
        slot = db.scalar(
            select(AuditionSlot).where(
                AuditionSlot.department_id == prog.department_id,
                AuditionSlot.intake_id == intake.id,
            )
        )
        child_id, prog_id, slot_id = child.id, prog.id, slot.id

    # Шаг 1 и Шаг 2
    assert p1.get("/cabinet/apply").status_code == 200
    step2 = p1.get(f"/cabinet/apply?step=2&child_id={child_id}")
    assert step2.status_code == 200
    assert "Живопись (8 лет)" in step2.text

    # Создаём черновик
    csrf2 = _csrf(step2.text)
    draft_resp = p1.post(
        "/cabinet/apply/draft",
        data={
            "csrf_token": csrf2,
            "child_id": str(child_id),
            "program_id": str(prog_id),
            "parent_comment": "Любит акварель",
        },
        follow_redirects=False,
    )
    assert draft_resp.status_code == 303
    m = re.search(r"/cabinet/applications/(\d+)/wizard/slot", draft_resp.headers["location"])
    assert m
    app_id = int(m.group(1))

    # Шаг 3 -> Шаг 4 со слотом
    assert p1.get(f"/cabinet/applications/{app_id}/wizard/slot").status_code == 200
    step4 = p1.get(f"/cabinet/applications/{app_id}/wizard/submit?slot_id={slot_id}")
    assert step4.status_code == 200
    csrf4 = _csrf(step4.text)

    # Попытка загрузить поддельный .pdf (EXE с расширением .pdf) -> 422!
    fake_upload = p1.post(
        f"/cabinet/applications/{app_id}/documents",
        data={"csrf_token": csrf4, "doc_type": "birth_cert", "return_to": "wizard", "slot_id": str(slot_id)},
        files={"file": ("fake.pdf", b"MZ\x90\x00not-a-pdf", "application/pdf")},
    )
    assert fake_upload.status_code == 422
    assert "не соответствует формату" in fake_upload.text

    # Загрузка реального PDF -> 303
    real_upload = p1.post(
        f"/cabinet/applications/{app_id}/documents",
        data={"csrf_token": csrf4, "doc_type": "birth_cert", "return_to": "wizard", "slot_id": str(slot_id)},
        files={"file": ("birth_cert.pdf", b"%PDF-1.7\n1 0 obj\n<<>>\nendobj\n", "application/pdf")},
        follow_redirects=False,
    )
    assert real_upload.status_code == 303

    # Отправка заявки без 152-ФЗ -> 422
    no_consent = p1.post(
        f"/cabinet/applications/{app_id}/wizard/submit",
        data={"csrf_token": csrf4, "slot_id": str(slot_id), "consent_pdn": ""},
    )
    assert no_consent.status_code == 422

    # Финальная отправка заявки с 152-ФЗ и бронированием слота -> 303
    submit_ok = p1.post(
        f"/cabinet/applications/{app_id}/wizard/submit",
        data={"csrf_token": csrf4, "slot_id": str(slot_id), "consent_pdn": "1"},
        follow_redirects=False,
    )
    assert submit_ok.status_code == 303
    assert f"/cabinet/applications/{app_id}?submitted=1" in submit_ok.headers["location"]

    with factory() as db:
        a = db.get(Application, app_id)
        assert a.status == STATUS_AUDITION_SCHEDULED
        doc = db.scalar(select(Document).where(Document.application_id == app_id))
        assert doc is not None
        doc_id = doc.id

    # Владелец (p1) открывает заявку и скачивает файл -> 200 OK
    det = p1.get(f"/cabinet/applications/{app_id}")
    assert det.status_code == 200
    assert p1.get(f"/cabinet/documents/{doc_id}").status_code == 200

    # IDOR-проверка: p2 пытается открыть чужую заявку, чужой документ и чужого ребёнка -> СТРОГО 404!
    assert p2.get(f"/cabinet/applications/{app_id}").status_code == 404
    assert p2.get(f"/cabinet/documents/{doc_id}").status_code == 404
    assert p2.get(f"/cabinet/children/{child_id}/edit").status_code == 404

    # Отзыв заявки освобождает слот
    w_csrf = _csrf(det.text)
    w_resp = p1.post(
        f"/cabinet/applications/{app_id}/withdraw",
        data={"csrf_token": w_csrf},
        follow_redirects=False,
    )
    assert w_resp.status_code == 303
    with factory() as db:
        a = db.get(Application, app_id)
        assert a.status == STATUS_WITHDRAWN
        active_b = db.scalar(
            select(func.count(Booking.id)).where(
                Booking.application_id == app_id, Booking.status == "active"
            )
        )
        assert active_b == 0


def test_closed_intake_blocks_apply_and_profile_notifications(cabinet_env):
    factory = cabinet_env
    p1 = _login_parent("parent1@example.ru")

    # Уведомления и профиль
    notif_page = p1.get("/cabinet/notifications")
    assert notif_page.status_code == 200
    csrf_n = _csrf(notif_page.text)
    assert p1.post("/cabinet/notifications/read-all", data={"csrf_token": csrf_n}, follow_redirects=False).status_code == 303

    prof = p1.get("/cabinet/profile")
    assert prof.status_code == 200

    # Закрываем все наборы -> /cabinet/apply показывает закрытое окно приёма
    with factory() as db:
        for i in db.scalars(select(Intake)).all():
            i.is_open = False
        db.commit()

    closed = p1.get("/cabinet/apply")
    assert closed.status_code == 200
    assert "Приёмная кампания сейчас закрыта" in closed.text
