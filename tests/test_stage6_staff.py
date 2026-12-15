from __future__ import annotations

import re
from datetime import date, timedelta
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
    AuditLog,
    Booking,
    EmailOutbox,
    Enrollment,
    FeedbackMessage,
    Group,
    Intake,
    Notification,
    Program,
    STATUS_AUDITION_PASSED,
    STATUS_AUDITION_SCHEDULED,
    STATUS_DOCS_NEEDED,
    STATUS_ENROLLED,
    STATUS_NO_SHOW,
    STATUS_REJECTED,
    STATUS_SUBMITTED,
    STATUS_UNDER_REVIEW,
)
from seed import seed_database


def _csrf(html: str) -> str:
    m = re.search(r'name="csrf_token"\s+value="([^"]+)"', html)
    assert m, "CSRF token not found"
    return m.group(1)


@pytest.fixture()
def staff_env(tmp_path: Path):
    db_file = tmp_path / "staff_test.db"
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


def test_staff_access_control(staff_env):
    guest = TestClient(app)
    for path in ("/staff", "/staff/slots", "/staff/groups", "/staff/feedback", "/staff/audit", "/staff/export.csv"):
        r = guest.get(path, follow_redirects=False)
        assert r.status_code == 303
        assert "/auth/login" in r.headers["location"]

    parent = _login("parent1@example.ru", "Parent2026!")
    for path in ("/staff", "/staff/applications/1", "/staff/slots", "/staff/groups", "/staff/feedback", "/staff/export.csv"):
        r = parent.get(path)
        assert r.status_code == 403

    sec = _login("secretary@dshi1-balashov.ru", "Secret2026!")
    assert sec.get("/staff").status_code == 200
    assert sec.get("/admin").status_code == 403

    adm = _login("admin@dshi1-balashov.ru", "Admin2026!")
    assert adm.get("/staff").status_code == 200


def test_staff_full_admission_lifecycle_and_fsm_guards(staff_env):
    sec = _login("secretary@dshi1-balashov.ru", "Secret2026!")
    p2 = _login("parent2@example.ru", "Parent2026!")

    # Находим заявку parent2 в статусе submitted (ДШИ-2026-0003)
    with staff_env() as db:
        app3 = db.scalar(select(Application).where(Application.number == "ДШИ-2026-0003"))
        assert app3 is not None
        assert app3.status == STATUS_SUBMITTED
        app3_id = app3.id
        dept_id = app3.program.department_id
        intake_id = app3.intake_id
        parent2_id = app3.parent_id
        slots = db.scalars(
            select(AuditionSlot)
            .where(AuditionSlot.department_id == dept_id, AuditionSlot.intake_id == intake_id)
            .order_by(AuditionSlot.slot_date)
        ).all()
        assert len(slots) >= 1
        slot_id = slots[0].id
        # Добавим второй будущий слот для того же отделения, чтобы проверить повторную запись
        slot2 = AuditionSlot(
            intake_id=intake_id,
            department_id=dept_id,
            slot_date=date.today() + timedelta(days=25),
            start_time=slots[0].start_time,
            end_time=slots[0].end_time,
            room="Кабинет № 9 (тест)",
            capacity=3,
            commission_members="Комиссия теста",
            is_active=True,
        )
        db.add(slot2)
        db.commit()
        slot2_id = slot2.id

    # 1. Массовое взятие в работу (submitted -> under_review)
    queue_html = sec.get("/staff").text
    csrf = _csrf(queue_html)
    r_bulk = sec.post(
        "/staff/bulk-action",
        data={"csrf_token": csrf, "bulk_action": "take_review", "app_ids": [str(app3_id)]},
        follow_redirects=False,
    )
    assert r_bulk.status_code == 303
    with staff_env() as db:
        assert db.get(Application, app3_id).status == STATUS_UNDER_REVIEW

    # 2. Запрос документов без комментария — отклонён сервером
    card_csrf = _csrf(sec.get(f"/staff/applications/{app3_id}").text)
    r_bad_docs = sec.post(
        f"/staff/applications/{app3_id}/transition",
        data={"csrf_token": card_csrf, "new_status": STATUS_DOCS_NEEDED, "comment": "12"},
        follow_redirects=False,
    )
    assert r_bad_docs.status_code == 303
    assert "err=" in r_bad_docs.headers["location"]
    with staff_env() as db:
        assert db.get(Application, app3_id).status == STATUS_UNDER_REVIEW

    # 3. Корректный запрос документов -> docs_needed
    r_docs = sec.post(
        f"/staff/applications/{app3_id}/transition",
        data={
            "csrf_token": card_csrf,
            "new_status": STATUS_DOCS_NEEDED,
            "comment": "Прикрепите медицинскую справку установленного образца.",
        },
        follow_redirects=False,
    )
    assert r_docs.status_code == 303
    with staff_env() as db:
        assert db.get(Application, app3_id).status == STATUS_DOCS_NEEDED

    # 4. Родитель отправляет на повторную проверку -> under_review
    p2_csrf = _csrf(p2.get(f"/cabinet/applications/{app3_id}").text)
    r_resub = p2.post(
        f"/cabinet/applications/{app3_id}/resubmit-docs",
        data={"csrf_token": p2_csrf},
        follow_redirects=False,
    )
    assert r_resub.status_code == 303
    with staff_env() as db:
        assert db.get(Application, app3_id).status == STATUS_UNDER_REVIEW

    # 5. Секретарь назначает слот -> audition_scheduled
    r_book = sec.post(
        f"/staff/applications/{app3_id}/book-slot",
        data={"csrf_token": card_csrf, "slot_id": str(slot_id)},
        follow_redirects=False,
    )
    assert r_book.status_code == 303
    with staff_env() as db:
        assert db.get(Application, app3_id).status == STATUS_AUDITION_SCHEDULED

    # 6. Неявка -> повторный слот (1 раз разрешён) -> повторная неявка -> 2-я попытка запрещена!
    sec.post(
        f"/staff/applications/{app3_id}/transition",
        data={"csrf_token": card_csrf, "new_status": STATUS_NO_SHOW},
        follow_redirects=False,
    )
    with staff_env() as db:
        assert db.get(Application, app3_id).status == STATUS_NO_SHOW

    sec.post(
        f"/staff/applications/{app3_id}/book-slot",
        data={"csrf_token": card_csrf, "slot_id": str(slot2_id)},
        follow_redirects=False,
    )
    with staff_env() as db:
        a = db.get(Application, app3_id)
        assert a.status == STATUS_AUDITION_SCHEDULED
        assert a.reschedule_after_noshow_used is True

    sec.post(
        f"/staff/applications/{app3_id}/transition",
        data={"csrf_token": card_csrf, "new_status": STATUS_NO_SHOW},
        follow_redirects=False,
    )
    r_second_retry = sec.post(
        f"/staff/applications/{app3_id}/book-slot",
        data={"csrf_token": card_csrf, "slot_id": str(slot_id)},
        follow_redirects=False,
    )
    assert "err=" in r_second_retry.headers["location"]
    with staff_env() as db:
        assert db.get(Application, app3_id).status == STATUS_NO_SHOW
        notif_cnt = db.scalar(
            select(func.count(Notification.id)).where(
                Notification.user_id == parent2_id,
                Notification.application_id == app3_id,
            )
        )
        assert notif_cnt >= 5


def test_staff_grade_enroll_and_reject_with_mandatory_reason(staff_env):
    sec = _login("secretary@dshi1-balashov.ru", "Secret2026!")

    with staff_env() as db:
        app1 = db.scalar(select(Application).where(Application.number == "ДШИ-2026-0001"))
        assert app1.status == STATUS_AUDITION_SCHEDULED
        app1_id = app1.id
        grp1 = db.scalar(select(Group).where(Group.program_id == app1.program_id))
        assert grp1 is not None
        grp1_id = grp1.id

        app2 = db.scalar(select(Application).where(Application.number == "ДШИ-2026-0002"))
        assert app2.status == STATUS_UNDER_REVIEW
        app2_id = app2.id
        slot2 = db.scalar(
            select(AuditionSlot).where(
                AuditionSlot.department_id == app2.program.department_id,
                AuditionSlot.intake_id == app2.intake_id,
            )
        )
        assert slot2 is not None
        slot2_id = slot2.id

    csrf = _csrf(sec.get(f"/staff/applications/{app1_id}").text)

    # Оцениваем app1 -> audition_passed
    r_pass = sec.post(
        f"/staff/applications/{app1_id}/transition",
        data={
            "csrf_token": csrf,
            "new_status": STATUS_AUDITION_PASSED,
            "audition_score": "93",
            "audition_notes": "Отличный музыкальный слух и чувство ритма.",
        },
        follow_redirects=False,
    )
    assert r_pass.status_code == 303
    with staff_env() as db:
        a1 = db.get(Application, app1_id)
        assert a1.status == STATUS_AUDITION_PASSED
        assert a1.audition_score == 93

    # Зачисляем app1 в группу -> enrolled
    r_enroll = sec.post(
        f"/staff/applications/{app1_id}/transition",
        data={
            "csrf_token": csrf,
            "new_status": STATUS_ENROLLED,
            "group_id": str(grp1_id),
            "order_number": "Приказ № 12-у",
        },
        follow_redirects=False,
    )
    assert r_enroll.status_code == 303
    with staff_env() as db:
        a1 = db.get(Application, app1_id)
        assert a1.status == STATUS_ENROLLED
        enr = db.scalar(select(Enrollment).where(Enrollment.application_id == app1_id))
        assert enr is not None
        assert enr.group_id == grp1_id
        assert enr.order_number == "Приказ № 12-у"

    # Нельзя сменить статус уже зачисленной заявки
    r_illegal = sec.post(
        f"/staff/applications/{app1_id}/transition",
        data={"csrf_token": csrf, "new_status": STATUS_REJECTED, "decision_reason": "Тестовая причина"},
        follow_redirects=False,
    )
    assert "err=" in r_illegal.headers["location"]
    with staff_env() as db:
        assert db.get(Application, app1_id).status == STATUS_ENROLLED

    # Проверяем отказ по app2: без причины запрещён, с причиной разрешён
    sec.post(f"/staff/applications/{app2_id}/book-slot", data={"csrf_token": csrf, "slot_id": str(slot2_id)})
    sec.post(
        f"/staff/applications/{app2_id}/transition",
        data={"csrf_token": csrf, "new_status": STATUS_AUDITION_PASSED, "audition_score": "42"},
    )
    r_rej_empty = sec.post(
        f"/staff/applications/{app2_id}/transition",
        data={"csrf_token": csrf, "new_status": STATUS_REJECTED, "decision_reason": "   "},
        follow_redirects=False,
    )
    assert "err=" in r_rej_empty.headers["location"]
    with staff_env() as db:
        assert db.get(Application, app2_id).status == STATUS_AUDITION_PASSED

    r_rej_ok = sec.post(
        f"/staff/applications/{app2_id}/transition",
        data={
            "csrf_token": csrf,
            "new_status": STATUS_REJECTED,
            "decision_reason": "Недостаточно конкурсных баллов на бюджетное место.",
        },
        follow_redirects=False,
    )
    assert "msg=" in r_rej_ok.headers["location"]
    with staff_env() as db:
        a2 = db.get(Application, app2_id)
        assert a2.status == STATUS_REJECTED
        assert "Недостаточно" in a2.decision_reason


def test_staff_slots_groups_feedback_and_csv_export(staff_env):
    sec = _login("secretary@dshi1-balashov.ru", "Secret2026!")
    slots_page = sec.get("/staff/slots")
    assert slots_page.status_code == 200
    csrf = _csrf(slots_page.text)

    with staff_env() as db:
        intake = db.scalar(select(Intake).where(Intake.is_open.is_(True)))
        prog = db.scalar(select(Program).where(Program.is_active.is_(True)))
        busy_booking = db.scalar(select(Booking).where(Booking.status == "active"))
        busy_slot_id = busy_booking.slot_id
        intake_id = intake.id
        dept_id = prog.department_id
        prog_id = prog.id

    # 1. Создание нового слота + отключение пустого слота + запрет отключения занятого слота
    future_date = (date.today() + timedelta(days=30)).isoformat()
    r_slot = sec.post(
        "/staff/slots",
        data={
            "csrf_token": csrf,
            "intake_id": str(intake_id),
            "department_id": str(dept_id),
            "slot_date": future_date,
            "start_time": "14:00",
            "end_time": "16:00",
            "room": "Малый концертный зал",
            "capacity": "6",
            "commission_members": "Иванова А.А., Петрова Б.Б.",
        },
        follow_redirects=False,
    )
    assert "msg=" in r_slot.headers["location"]

    # Занятый слот нельзя отключить
    r_busy_toggle = sec.post(f"/staff/slots/{busy_slot_id}/toggle", data={"csrf_token": csrf}, follow_redirects=False)
    assert "err=" in r_busy_toggle.headers["location"]

    # Созданный пустой слот можно отключить
    with staff_env() as db:
        created_slot = db.scalar(select(AuditionSlot).where(AuditionSlot.room == "Малый концертный зал"))
        assert created_slot is not None
        created_slot_id = created_slot.id
    r_ok_toggle = sec.post(f"/staff/slots/{created_slot_id}/toggle", data={"csrf_token": csrf}, follow_redirects=False)
    assert "msg=" in r_ok_toggle.headers["location"]
    with staff_env() as db:
        assert db.get(AuditionSlot, created_slot_id).is_active is False

    # 2. Создание учебной группы
    r_grp = sec.post(
        "/staff/groups",
        data={
            "csrf_token": csrf,
            "program_id": str(prog_id),
            "academic_year": "2026/2027",
            "name": "Тестовая группа 1-Б",
            "capacity": "12",
            "schedule_note": "Вт, Пт 16:00",
        },
        follow_redirects=False,
    )
    assert "msg=" in r_grp.headers["location"]
    assert "Тестовая группа 1-Б" in sec.get("/staff/groups").text

    # 3. Ответ на обращение (без текста для resolved запрещён; с текстом пишет в email_outbox)
    with staff_env() as db:
        fb = db.scalar(select(FeedbackMessage))
        assert fb is not None
        fb.email = "visitor@example.ru"
        db.commit()
        fb_id = fb.id

    r_fb_bad = sec.post(
        f"/staff/feedback/{fb_id}/update",
        data={"csrf_token": csrf, "status": "resolved", "staff_reply": ""},
        follow_redirects=False,
    )
    assert "err=" in r_fb_bad.headers["location"]

    r_fb_ok = sec.post(
        f"/staff/feedback/{fb_id}/update",
        data={
            "csrf_token": csrf,
            "status": "resolved",
            "staff_reply": "Здравствуйте! Инструмент на период прослушивания предоставляет школа.",
        },
        follow_redirects=False,
    )
    assert "msg=" in r_fb_ok.headers["location"]
    with staff_env() as db:
        fb_ref = db.get(FeedbackMessage, fb_id)
        assert fb_ref.status == "resolved"
        mail = db.scalar(
            select(EmailOutbox).where(
                EmailOutbox.related_type == "feedback",
                EmailOutbox.related_id == fb_id,
            )
        )
        assert mail is not None
        assert mail.to_email == "visitor@example.ru"

    # 4. CSV-экспорт + журнал действий
    r_csv = sec.get("/staff/export.csv")
    assert r_csv.status_code == 200
    assert "text/csv" in r_csv.headers["content-type"]
    csv_text = r_csv.content.decode("utf-8")
    assert csv_text.startswith("\ufeff")
    assert "ДШИ-2026-0001" in csv_text

    with staff_env() as db:
        exp_audit = db.scalar(select(AuditLog).where(AuditLog.action == "applications_exported_csv"))
        assert exp_audit is not None

    audit_resp = sec.get("/staff/audit")
    assert audit_resp.status_code == 200
    assert "Экспорт заявок в CSV" in audit_resp.text
