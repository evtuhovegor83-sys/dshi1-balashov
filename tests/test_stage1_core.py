from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, time, timedelta
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import func, select, text
from sqlalchemy.orm import sessionmaker

from app.db import create_db_engine, get_db, init_db
from app.main import app
from app.models import (
    Application,
    AuditionSlot,
    AuditLog,
    Booking,
    Child,
    Department,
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
    STATUS_WITHDRAWN,
    User,
)
from app.security import hash_password, verify_password
from app.services.applications import (
    ApplicationError,
    create_application,
    transition_application_status,
)
from app.services.slots import SlotError, book_audition_slot, cancel_booking
from app.validators import (
    ValidationError,
    format_phone_display,
    normalize_phone,
    validate_age_for_program,
    validate_birth_cert,
    validate_birth_date,
    validate_email,
    validate_fio_part,
    validate_password,
    validate_snils,
    validate_uploaded_file,
)
from seed import seed_database


@pytest.fixture()
def db_session_factory(tmp_path: Path):
    db_file = tmp_path / "test_dshi.db"
    eng = create_db_engine(f"sqlite:///{db_file.as_posix()}")
    init_db(eng)
    factory = sessionmaker(bind=eng, autoflush=False, autocommit=False, expire_on_commit=False)
    with factory() as db:
        seed_database(db)
    yield factory, eng
    eng.dispose()


# ---------------------------------------------------------------------------
# 1. Тесты валидаторов (раздел 5 плана)
# ---------------------------------------------------------------------------
class TestValidators:
    @pytest.mark.parametrize(
        "raw,expected",
        [
            ("+7 (927) 111-22-33", "+79271112233"),
            ("89271112233", "+79271112233"),
            ("8 (84545) 4-14-89", "+78454541489"),
            ("79001234567", "+79001234567"),
            ("927-555-66-77", "+79275556677"),
        ],
    )
    def test_phone_valid(self, raw, expected):
        norm = normalize_phone(raw)
        assert norm == expected
        assert format_phone_display(norm).startswith("+7 (")

    @pytest.mark.parametrize(
        "bad",
        [
            "",
            "12345",
            "+7 (012) 345-67-89",  # код на 0
            "+7 (199) 345-67-89",  # код на 1
            "+7 (250) 345-67-89",  # код на 2
            "+1 (927) 111-22-33",
        ],
    )
    def test_phone_invalid(self, bad):
        with pytest.raises(ValidationError):
            normalize_phone(bad)

    def test_email_validation(self):
        assert validate_email("  Ivanova.Test@Mail.RU ") == "ivanova.test@mail.ru"
        with pytest.raises(ValidationError):
            validate_email("bad@@mail.ru")
        with pytest.raises(ValidationError):
            validate_email("spam@mailinator.com")

    def test_fio_validation(self):
        assert validate_fio_part("  иванов-петров  ", "last_name", "Фамилия") == "Иванов-Петров"
        assert validate_fio_part("дарья", "first_name", "Имя") == "Дарья"
        assert validate_fio_part("", "patronymic", "Отчество", required=False) == ""
        with pytest.raises(ValidationError):
            validate_fio_part("Ivanov", "last_name", "Фамилия")
        with pytest.raises(ValidationError):
            validate_fio_part("А", "first_name", "Имя")
        with pytest.raises(ValidationError):
            validate_fio_part("Иван123", "first_name", "Имя")

    def test_password_validation(self):
        assert validate_password("Music2026!", phone="+79271112233", email="a@b.ru") == "Music2026!"
        with pytest.raises(ValidationError):
            validate_password("short1")
        with pytest.raises(ValidationError):
            validate_password("onlyletters")
        with pytest.raises(ValidationError):
            validate_password("123456789")
        with pytest.raises(ValidationError):
            validate_password("user@mail.ru", email="user@mail.ru")

    def test_birth_cert_and_snils(self):
        assert validate_birth_cert("iv-аб", "123456") == ("IV-АБ", "123456")
        assert validate_birth_cert("ХI-СД", "004512") == ("XI-СД", "004512")  # кириллическая Х
        with pytest.raises(ValidationError):
            validate_birth_cert("12-АБ", "123456")
        with pytest.raises(ValidationError):
            validate_birth_cert("IV-АБ", "12345")

        assert validate_snils("") is None
        assert validate_snils("112-233-445 95") == "112-233-445 95"
        with pytest.raises(ValidationError):
            validate_snils("112-233-445 96")  # неверная контрольная сумма

    def test_age_for_program(self):
        with pytest.raises(ValidationError):
            validate_birth_date(date.today() + timedelta(days=5))
        # Ребёнку 7 лет на 01.09.2026 -> подходит для 8-летней ДПОП (78..119 мес.)
        validate_age_for_program(date(2019, 4, 10), 78, 119, date(2026, 9, 1), "Фортепиано")
        # Ребёнку 5 лет -> слишком мал для 8-летней ДПОП
        with pytest.raises(ValidationError):
            validate_age_for_program(date(2021, 4, 10), 78, 119, date(2026, 9, 1), "Фортепиано")

    def test_uploaded_file_magic_bytes(self):
        mime, ext = validate_uploaded_file(b"%PDF-1.7\nhello", "cert.pdf")
        assert (mime, ext) == ("application/pdf", ".pdf")
        mime2, ext2 = validate_uploaded_file(b"\x89PNG\r\n\x1a\nxxxx", "scan.png")
        assert (mime2, ext2) == ("image/png", ".png")
        # Подмена: текстовый/исполняемый файл с расширением .pdf
        with pytest.raises(ValidationError):
            validate_uploaded_file(b"MZ\x90\x00fake-exe", "cert.pdf")
        # Подмена: PNG с расширением .pdf
        with pytest.raises(ValidationError):
            validate_uploaded_file(b"\x89PNG\r\n\x1a\nxxxx", "fake.pdf")
        # Слишком большой файл (> 5 МБ)
        with pytest.raises(ValidationError):
            validate_uploaded_file(b"%PDF-" + b"0" * (5 * 1024 * 1024 + 10), "huge.pdf")


# ---------------------------------------------------------------------------
# 2. Тесты БД, сидов, автомата статусов и гонки за последний слот
# ---------------------------------------------------------------------------
class TestDatabaseAndWorkflow:
    def test_sqlite_pragmas_and_idempotent_seed(self, db_session_factory):
        factory, _ = db_session_factory
        with factory() as db:
            fk = db.execute(text("PRAGMA foreign_keys")).scalar()
            jm = db.execute(text("PRAGMA journal_mode")).scalar()
            assert fk == 1
            assert str(jm).lower() == "wal"

            depts_before = db.scalar(select(func.count(Department.id)))
            assert depts_before == 10
            # Повторный запуск сида не дублирует записи
            seed_database(db)
            assert db.scalar(select(func.count(Department.id))) == 10

    def test_argon2_password_hash(self):
        h = hash_password("Secret2026!")
        assert h != "Secret2026!"
        assert h.startswith("$argon2")
        assert verify_password("Secret2026!", h)
        assert not verify_password("WrongPass1!", h)

    def test_fsm_transitions_and_audit_notifications(self, db_session_factory):
        factory, _ = db_session_factory
        with factory() as db:
            parent = db.scalar(select(User).where(User.email == "parent2@example.ru"))
            secretary = db.scalar(select(User).where(User.email == "secretary@dshi1-balashov.ru"))
            app_obj = db.scalar(select(Application).where(Application.parent_id == parent.id))
            assert app_obj.status == STATUS_SUBMITTED

            # Недопустимый скачок напрямую в Зачислен запрещён
            with pytest.raises(ApplicationError):
                transition_application_status(db, application=app_obj, new_status=STATUS_ENROLLED, actor=secretary)

            # Корректный путь: Подана -> На проверке -> Нужны документы -> На проверке
            transition_application_status(db, application=app_obj, new_status=STATUS_UNDER_REVIEW, actor=secretary)
            with pytest.raises(ApplicationError):
                transition_application_status(db, application=app_obj, new_status=STATUS_DOCS_NEEDED, actor=secretary, comment="")
            transition_application_status(
                db, application=app_obj, new_status=STATUS_DOCS_NEEDED, actor=secretary,
                comment="Загрузите чёткий скан свидетельства о рождении.",
            )
            transition_application_status(db, application=app_obj, new_status=STATUS_UNDER_REVIEW, actor=parent)
            db.commit()

            # Назначение прослушивания -> Пройдено -> Зачислен в группу
            slot = db.scalar(
                select(AuditionSlot).where(AuditionSlot.department_id == app_obj.program.department_id)
            )
            book_audition_slot(db, application_id=app_obj.id, slot_id=slot.id, actor=parent)
            db.refresh(app_obj)
            assert app_obj.status == STATUS_AUDITION_SCHEDULED

            transition_application_status(
                db, application=app_obj, new_status=STATUS_AUDITION_PASSED, actor=secretary, audition_score=92
            )
            # Отказ без причины запрещён (проверим, затем зачислим)
            with pytest.raises(ApplicationError):
                transition_application_status(
                    db, application=app_obj, new_status=STATUS_REJECTED, actor=secretary, decision_reason=""
                )
            grp = db.scalar(select(Group).where(Group.program_id == app_obj.program_id))
            transition_application_status(
                db, application=app_obj, new_status=STATUS_ENROLLED, actor=secretary, group_id=grp.id
            )
            db.commit()
            assert app_obj.status == STATUS_ENROLLED
            assert app_obj.enrollment is not None

            # Из терминального статуса Зачислен переходов нет
            with pytest.raises(ApplicationError):
                transition_application_status(db, application=app_obj, new_status=STATUS_WITHDRAWN, actor=parent)

            # Аудит и уведомления записаны
            audit_cnt = db.scalar(select(func.count(AuditLog.id)).where(AuditLog.entity_id == app_obj.id))
            notif_cnt = db.scalar(select(func.count(Notification.id)).where(Notification.application_id == app_obj.id))
            assert audit_cnt >= 5
            assert notif_cnt >= 4

    def test_duplicate_application_blocked(self, db_session_factory):
        factory, _ = db_session_factory
        with factory() as db:
            parent = db.scalar(select(User).where(User.email == "parent2@example.ru"))
            existing = db.scalar(select(Application).where(Application.parent_id == parent.id))
            with pytest.raises(ApplicationError):
                create_application(
                    db,
                    parent=parent,
                    child=existing.child,
                    program=existing.program,
                    intake=existing.intake,
                    submit_immediately=True,
                    consent_pdn=True,
                )

    def test_slot_24h_rule_and_last_seat_race(self, db_session_factory):
        factory, _ = db_session_factory
        with factory() as db:
            intake = db.scalar(select(Intake).where(Intake.is_open.is_(True)))
            fp_prog = db.scalar(select(Program).where(Program.slug == "fortepiano-8"))
            parent1 = db.scalar(select(User).where(User.email == "parent1@example.ru"))
            parent2 = db.scalar(select(User).where(User.email == "parent2@example.ru"))

            # Создаём отдельный слот ёмкостью 1 место (через 2 дня)
            one_seat_slot = AuditionSlot(
                intake_id=intake.id,
                department_id=fp_prog.department_id,
                slot_date=date.today() + timedelta(days=2),
                start_time=time(12, 0),
                end_time=time(12, 30),
                room="Каб. 14",
                capacity=1,
                commission_members="Егорова О.Ю.",
                is_active=True,
            )
            db.add(one_seat_slot)

            # Два ребёнка от разных родителей подают на Фортепиано (новые дети, без активных слотов)
            cutoff_yr = intake.age_cutoff_date.year
            ch_a = Child(
                parent_id=parent1.id, last_name="Тестова", first_name="Анна", patronymic="Ивановна",
                birth_date=date(cutoff_yr - 8, 2, 10), birth_cert_series="IV-СД", birth_cert_number="111111",
            )
            ch_b = Child(
                parent_id=parent2.id, last_name="Тестов", first_name="Максим", patronymic="Андреевич",
                birth_date=date(cutoff_yr - 8, 4, 15), birth_cert_series="IV-СД", birth_cert_number="222222",
            )
            db.add_all([ch_a, ch_b])
            db.flush()

            app_a = create_application(
                db, parent=parent1, child=ch_a, program=fp_prog, intake=intake,
                submit_immediately=True, consent_pdn=True,
            )
            app_b = create_application(
                db, parent=parent2, child=ch_b, program=fp_prog, intake=intake,
                submit_immediately=True, consent_pdn=True,
            )
            db.commit()
            slot_id = one_seat_slot.id
            ids = [(app_a.id, parent1.id), (app_b.id, parent2.id)]

        # Параллельная гонка 2 потоков за последнее 1 место
        def try_book(pair):
            aid, uid = pair
            with factory() as s:
                actor = s.get(User, uid)
                try:
                    book_audition_slot(s, application_id=aid, slot_id=slot_id, actor=actor)
                    return "ok"
                except SlotError as exc:
                    return f"err:{exc}"

        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(try_book, ids))

        assert results.count("ok") == 1
        assert sum(1 for r in results if r.startswith("err:")) == 1

        # Проверка правила 24 часов при отмене родителем
        with factory() as db:
            active_booking = db.scalar(
                select(Booking).where(Booking.slot_id == slot_id, Booking.status == "active")
            )
            assert active_booking is not None
            owner = db.get(User, active_booking.application.parent_id)
            too_late = active_booking.slot.starts_at - timedelta(hours=12)
            with pytest.raises(SlotError):
                cancel_booking(db, application_id=active_booking.application_id, actor=owner, now=too_late)

            # За 30 часов — отмена разрешена, слот освобождается
            in_time = active_booking.slot.starts_at - timedelta(hours=30)
            cancel_booking(db, application_id=active_booking.application_id, actor=owner, now=in_time)
            remaining = db.scalar(
                select(func.count(Booking.id)).where(Booking.slot_id == slot_id, Booking.status == "active")
            )
            assert remaining == 0


# ---------------------------------------------------------------------------
# 3. Тесты HTTP-эндпоинтов Этапа 1
# ---------------------------------------------------------------------------
def test_http_health_and_index(db_session_factory):
    factory, _ = db_session_factory

    def _override_db():
        with factory() as db:
            yield db

    app.dependency_overrides[get_db] = _override_db
    try:
        client = TestClient(app)
        resp = client.get("/health")
        assert resp.status_code == 200
        payload = resp.json()
        assert payload["status"] == "ok"
        assert payload["sqlite_foreign_keys"] == 1
        assert payload["counts"]["departments"] == 10
        assert payload["counts"]["programs"] == 17
        assert payload["counts"]["teachers"] >= 25
        assert payload["counts"]["applications"] == 3

        home = client.get("/")
        assert home.status_code == 200
        assert "Детская школа искусств" in home.text
    finally:
        app.dependency_overrides.clear()
