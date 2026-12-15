from __future__ import annotations

from datetime import date, datetime, time, timezone
from typing import Optional

from sqlalchemy import (
    Boolean,
    CheckConstraint,
    Date,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    Time,
    UniqueConstraint,
)
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.db import Base


def utcnow() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


# ---------------------------------------------------------------------------
# Константы ролей и статусов (единый источник истины)
# ---------------------------------------------------------------------------
ROLE_PARENT = "parent"
ROLE_SECRETARY = "secretary"
ROLE_ADMIN = "admin"

ROLE_LABELS = {
    ROLE_PARENT: "Родитель",
    ROLE_SECRETARY: "Секретарь приёмной комиссии",
    ROLE_ADMIN: "Администратор",
}

STATUS_DRAFT = "draft"
STATUS_SUBMITTED = "submitted"
STATUS_UNDER_REVIEW = "under_review"
STATUS_DOCS_NEEDED = "docs_needed"
STATUS_AUDITION_SCHEDULED = "audition_scheduled"
STATUS_AUDITION_PASSED = "audition_passed"
STATUS_NO_SHOW = "no_show"
STATUS_ENROLLED = "enrolled"
STATUS_REJECTED = "rejected"
STATUS_WITHDRAWN = "withdrawn"

STATUS_LABELS = {
    STATUS_DRAFT: "Черновик",
    STATUS_SUBMITTED: "Подана",
    STATUS_UNDER_REVIEW: "На проверке",
    STATUS_DOCS_NEEDED: "Нужны документы",
    STATUS_AUDITION_SCHEDULED: "Прослушивание назначено",
    STATUS_AUDITION_PASSED: "Прослушивание пройдено",
    STATUS_NO_SHOW: "Неявка",
    STATUS_ENROLLED: "Зачислен",
    STATUS_REJECTED: "Отказ",
    STATUS_WITHDRAWN: "Отозвана",
}

ACTIVE_APPLICATION_STATUSES = {
    STATUS_DRAFT,
    STATUS_SUBMITTED,
    STATUS_UNDER_REVIEW,
    STATUS_DOCS_NEEDED,
    STATUS_AUDITION_SCHEDULED,
    STATUS_AUDITION_PASSED,
    STATUS_NO_SHOW,
    STATUS_ENROLLED,
}

DOC_TYPE_LABELS = {
    "birth_cert": "Свидетельство о рождении",
    "parent_passport": "Паспорт родителя",
    "snils": "СНИЛС ребёнка",
    "medical_cert": "Медицинская справка",
    "benefit_doc": "Документ о льготе",
    "other": "Дополнительный документ",
}

BENEFIT_LABELS = {
    "none": "На общих основаниях",
    "orphan": "Ребёнок-сирота / без попечения родителей",
    "disabled_ovz": "Ребёнок-инвалид / ОВЗ",
    "svo_family": "Семья участника СВО",
    "multi_child": "Многодетная семья",
}


# ---------------------------------------------------------------------------
# 1. Пользователи и сессии
# ---------------------------------------------------------------------------
class User(Base):
    __tablename__ = "users"
    __table_args__ = (
        CheckConstraint("role IN ('parent', 'secretary', 'admin')", name="user_role_valid"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    role: Mapped[str] = mapped_column(String(20), nullable=False, default=ROLE_PARENT, index=True)
    phone: Mapped[str] = mapped_column(String(20), nullable=False, unique=True, index=True)
    email: Mapped[str] = mapped_column(String(120), nullable=False, unique=True, index=True)
    password_hash: Mapped[str] = mapped_column(String(255), nullable=False)
    last_name: Mapped[str] = mapped_column(String(60), nullable=False)
    first_name: Mapped[str] = mapped_column(String(60), nullable=False)
    patronymic: Mapped[Optional[str]] = mapped_column(String(60), nullable=True)
    is_active: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    consent_pdn: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    consent_version: Mapped[Optional[str]] = mapped_column(String(40), nullable=True)
    consent_at: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True)
    failed_login_attempts: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    locked_until: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, nullable=False, default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime, nullable=False, default=utcnow, onupdate=utcnow)

    children: Mapped[list["Child"]] = relationship(back_populates="parent", cascade="all, delete-orphan")
    applications: Mapped[list["Application"]] = relationship(back_populates="parent")
    notifications: Mapped[list["Notification"]] = relationship(back_populates="user", cascade="all, delete-orphan")

    @property
    def full_name(self) -> str:
        parts = [self.last_name, self.first_name]
        if self.patronymic:
            parts.append(self.patronymic)
        return " ".join(parts)

    @property
    def role_label(self) -> str:
        return ROLE_LABELS.get(self.role, self.role)


class UserSession(Base):
    __tablename__ = "user_sessions"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    token_hash: Mapped[str] = mapped_column(String(64), nullable=False, unique=True, index=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True)
    csrf_token: Mapped[str] = mapped_column(String(64), nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime, nullable=False, default=utcnow)
    last_activity_at: Mapped[datetime] = mapped_column(DateTime, nullable=False, default=utcnow)
    expires_at: Mapped[datetime] = mapped_column(DateTime, nullable=False)
    ip_address: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    user_agent: Mapped[Optional[str]] = mapped_column(String(255), nullable=True)

    user: Mapped["User"] = relationship()


class PasswordResetToken(Base):
    __tablename__ = "password_reset_tokens"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True)
    token_hash: Mapped[str] = mapped_column(String(64), nullable=False, unique=True, index=True)
    expires_at: Mapped[datetime] = mapped_column(DateTime, nullable=False)
    used_at: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, nullable=False, default=utcnow)

    user: Mapped["User"] = relationship()


# ---------------------------------------------------------------------------
# 2. Дети (профили поступающих)
# ---------------------------------------------------------------------------
class Child(Base):
    __tablename__ = "children"
    __table_args__ = (
        UniqueConstraint(
            "parent_id",
            "last_name",
            "first_name",
            "patronymic",
            "birth_date",
            name="child_unique_per_parent",
        ),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    parent_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True)
    last_name: Mapped[str] = mapped_column(String(60), nullable=False)
    first_name: Mapped[str] = mapped_column(String(60), nullable=False)
    patronymic: Mapped[str] = mapped_column(String(60), nullable=False, default="")
    birth_date: Mapped[date] = mapped_column(Date, nullable=False)
    birth_cert_series: Mapped[str] = mapped_column(String(20), nullable=False)
    birth_cert_number: Mapped[str] = mapped_column(String(12), nullable=False)
    snils: Mapped[Optional[str]] = mapped_column(String(20), nullable=True)
    school_info: Mapped[Optional[str]] = mapped_column(String(150), nullable=True)
    address: Mapped[Optional[str]] = mapped_column(String(250), nullable=True)
    benefit_category: Mapped[str] = mapped_column(String(30), nullable=False, default="none")
    created_at: Mapped[datetime] = mapped_column(DateTime, nullable=False, default=utcnow)

    parent: Mapped["User"] = relationship(back_populates="children")
    applications: Mapped[list["Application"]] = relationship(back_populates="child")

    @property
    def full_name(self) -> str:
        parts = [self.last_name, self.first_name]
        if self.patronymic:
            parts.append(self.patronymic)
        return " ".join(parts)

    @property
    def benefit_label(self) -> str:
        return BENEFIT_LABELS.get(self.benefit_category, self.benefit_category)


# ---------------------------------------------------------------------------
# 3. Отделения, программы, преподаватели
# ---------------------------------------------------------------------------
class Department(Base):
    __tablename__ = "departments"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    slug: Mapped[str] = mapped_column(String(60), nullable=False, unique=True, index=True)
    name: Mapped[str] = mapped_column(String(120), nullable=False)
    short_name: Mapped[str] = mapped_column(String(60), nullable=False)
    head_name: Mapped[str] = mapped_column(String(120), nullable=False)
    description: Mapped[str] = mapped_column(Text, nullable=False)
    creative_ensembles: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    audition_requirements: Mapped[str] = mapped_column(Text, nullable=False)
    hero_image: Mapped[Optional[str]] = mapped_column(String(200), nullable=True)
    sort_order: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    is_active: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)

    programs: Mapped[list["Program"]] = relationship(back_populates="department", cascade="all, delete-orphan")
    teachers: Mapped[list["Teacher"]] = relationship(back_populates="department")
    slots: Mapped[list["AuditionSlot"]] = relationship(back_populates="department")


class Program(Base):
    __tablename__ = "programs"
    __table_args__ = (
        CheckConstraint("program_type IN ('dpop', 'dop')", name="program_type_valid"),
        CheckConstraint("funding_type IN ('budget', 'paid')", name="funding_type_valid"),
        CheckConstraint("duration_years >= 1 AND duration_years <= 10", name="duration_valid"),
        CheckConstraint("quota_places >= 0", name="quota_non_negative"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    department_id: Mapped[int] = mapped_column(ForeignKey("departments.id", ondelete="CASCADE"), nullable=False, index=True)
    slug: Mapped[str] = mapped_column(String(80), nullable=False, unique=True, index=True)
    name: Mapped[str] = mapped_column(String(160), nullable=False)
    program_type: Mapped[str] = mapped_column(String(10), nullable=False, default="dpop")
    funding_type: Mapped[str] = mapped_column(String(10), nullable=False, default="budget")
    duration_years: Mapped[int] = mapped_column(Integer, nullable=False)
    age_min_months: Mapped[int] = mapped_column(Integer, nullable=False)
    age_max_months: Mapped[int] = mapped_column(Integer, nullable=False)
    quota_places: Mapped[int] = mapped_column(Integer, nullable=False, default=10)
    instruments: Mapped[Optional[str]] = mapped_column(String(255), nullable=True)
    requires_medical_cert: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    description: Mapped[str] = mapped_column(Text, nullable=False)
    is_active: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)

    department: Mapped["Department"] = relationship(back_populates="programs")
    applications: Mapped[list["Application"]] = relationship(back_populates="program")
    groups: Mapped[list["Group"]] = relationship(back_populates="program")

    @property
    def type_label(self) -> str:
        return "Предпрофессиональная (ДПОП)" if self.program_type == "dpop" else "Общеразвивающая (ДОП)"

    @property
    def funding_label(self) -> str:
        return "Бюджет" if self.funding_type == "budget" else "Платное обучение"

    @property
    def age_range_label(self) -> str:
        min_y, min_m = divmod(self.age_min_months, 12)
        max_y = self.age_max_months // 12
        min_str = f"{min_y},5" if min_m == 6 else f"{min_y}"
        return f"от {min_str} до {max_y} лет"


class Teacher(Base):
    __tablename__ = "teachers"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    department_id: Mapped[int] = mapped_column(ForeignKey("departments.id", ondelete="RESTRICT"), nullable=False, index=True)
    full_name: Mapped[str] = mapped_column(String(140), nullable=False)
    position: Mapped[str] = mapped_column(String(100), nullable=False, default="Преподаватель")
    subjects: Mapped[str] = mapped_column(Text, nullable=False)
    education: Mapped[str] = mapped_column(Text, nullable=False)
    category: Mapped[str] = mapped_column(String(40), nullable=False, default="высшая")
    experience_years: Mapped[int] = mapped_column(Integer, nullable=False, default=10)
    is_department_head: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    bio: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    photo_path: Mapped[Optional[str]] = mapped_column(String(200), nullable=True)
    sort_order: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    is_active: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)

    department: Mapped["Department"] = relationship(back_populates="teachers")

    @property
    def initials(self) -> str:
        parts = [p for p in self.full_name.split() if p]
        if len(parts) >= 2:
            return (parts[0][0] + parts[1][0]).upper()
        return self.full_name[:2].upper()


# ---------------------------------------------------------------------------
# 4. Наборы, слоты прослушиваний, заявки, бронирования, документы
# ---------------------------------------------------------------------------
class Intake(Base):
    __tablename__ = "intakes"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    title: Mapped[str] = mapped_column(String(160), nullable=False)
    academic_year: Mapped[str] = mapped_column(String(20), nullable=False)
    start_date: Mapped[date] = mapped_column(Date, nullable=False)
    end_date: Mapped[date] = mapped_column(Date, nullable=False)
    age_cutoff_date: Mapped[date] = mapped_column(Date, nullable=False)
    is_open: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    notes: Mapped[Optional[str]] = mapped_column(Text, nullable=True)

    slots: Mapped[list["AuditionSlot"]] = relationship(back_populates="intake", cascade="all, delete-orphan")
    applications: Mapped[list["Application"]] = relationship(back_populates="intake")


class AuditionSlot(Base):
    __tablename__ = "audition_slots"
    __table_args__ = (
        CheckConstraint("capacity >= 1", name="slot_capacity_positive"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    intake_id: Mapped[int] = mapped_column(ForeignKey("intakes.id", ondelete="CASCADE"), nullable=False, index=True)
    department_id: Mapped[int] = mapped_column(ForeignKey("departments.id", ondelete="RESTRICT"), nullable=False, index=True)
    slot_date: Mapped[date] = mapped_column(Date, nullable=False, index=True)
    start_time: Mapped[time] = mapped_column(Time, nullable=False)
    end_time: Mapped[time] = mapped_column(Time, nullable=False)
    room: Mapped[str] = mapped_column(String(80), nullable=False)
    capacity: Mapped[int] = mapped_column(Integer, nullable=False, default=4)
    commission_members: Mapped[str] = mapped_column(Text, nullable=False)
    is_active: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)

    intake: Mapped["Intake"] = relationship(back_populates="slots")
    department: Mapped["Department"] = relationship(back_populates="slots")
    bookings: Mapped[list["Booking"]] = relationship(back_populates="slot")

    @property
    def starts_at(self) -> datetime:
        return datetime.combine(self.slot_date, self.start_time)


class Application(Base):
    __tablename__ = "applications"
    __table_args__ = (
        CheckConstraint(
            "status IN ('draft','submitted','under_review','docs_needed',"
            "'audition_scheduled','audition_passed','no_show','enrolled','rejected','withdrawn')",
            name="application_status_valid",
        ),
        Index("ix_applications_child_program_intake", "child_id", "program_id", "intake_id"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    number: Mapped[str] = mapped_column(String(30), nullable=False, unique=True, index=True)
    parent_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="RESTRICT"), nullable=False, index=True)
    child_id: Mapped[int] = mapped_column(ForeignKey("children.id", ondelete="RESTRICT"), nullable=False, index=True)
    program_id: Mapped[int] = mapped_column(ForeignKey("programs.id", ondelete="RESTRICT"), nullable=False, index=True)
    intake_id: Mapped[int] = mapped_column(ForeignKey("intakes.id", ondelete="RESTRICT"), nullable=False, index=True)
    status: Mapped[str] = mapped_column(String(30), nullable=False, default=STATUS_DRAFT, index=True)
    instrument_choice: Mapped[Optional[str]] = mapped_column(String(120), nullable=True)
    parent_comment: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    staff_comment: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    docs_needed_comment: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    audition_score: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    audition_notes: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    decision_reason: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    reschedule_after_noshow_used: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    consent_pdn: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    consent_version: Mapped[Optional[str]] = mapped_column(String(40), nullable=True)
    consent_at: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, nullable=False, default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime, nullable=False, default=utcnow, onupdate=utcnow)
    submitted_at: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True)

    parent: Mapped["User"] = relationship(back_populates="applications")
    child: Mapped["Child"] = relationship(back_populates="applications")
    program: Mapped["Program"] = relationship(back_populates="applications")
    intake: Mapped["Intake"] = relationship(back_populates="applications")
    bookings: Mapped[list["Booking"]] = relationship(back_populates="application", cascade="all, delete-orphan")
    documents: Mapped[list["Document"]] = relationship(back_populates="application", cascade="all, delete-orphan")
    enrollment: Mapped[Optional["Enrollment"]] = relationship(back_populates="application", uselist=False)

    @property
    def status_label(self) -> str:
        return STATUS_LABELS.get(self.status, self.status)

    @property
    def active_booking(self) -> Optional["Booking"]:
        for b in self.bookings:
            if b.status == "active":
                return b
        return None


class Booking(Base):
    __tablename__ = "bookings"
    __table_args__ = (
        CheckConstraint("status IN ('active', 'cancelled', 'completed', 'no_show')", name="booking_status_valid"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    application_id: Mapped[int] = mapped_column(ForeignKey("applications.id", ondelete="CASCADE"), nullable=False, index=True)
    slot_id: Mapped[int] = mapped_column(ForeignKey("audition_slots.id", ondelete="RESTRICT"), nullable=False, index=True)
    status: Mapped[str] = mapped_column(String(20), nullable=False, default="active", index=True)
    booked_by_user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="RESTRICT"), nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime, nullable=False, default=utcnow)
    cancelled_at: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True)

    application: Mapped["Application"] = relationship(back_populates="bookings")
    slot: Mapped["AuditionSlot"] = relationship(back_populates="bookings")
    booked_by: Mapped["User"] = relationship()


class Document(Base):
    __tablename__ = "documents"
    __table_args__ = (
        CheckConstraint(
            "doc_type IN ('birth_cert','parent_passport','snils','medical_cert','benefit_doc','other')",
            name="doc_type_valid",
        ),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    application_id: Mapped[int] = mapped_column(ForeignKey("applications.id", ondelete="CASCADE"), nullable=False, index=True)
    doc_type: Mapped[str] = mapped_column(String(30), nullable=False)
    original_filename: Mapped[str] = mapped_column(String(255), nullable=False)
    stored_filename: Mapped[str] = mapped_column(String(120), nullable=False, unique=True)
    mime_type: Mapped[str] = mapped_column(String(80), nullable=False)
    file_size: Mapped[int] = mapped_column(Integer, nullable=False)
    is_verified: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    reject_reason: Mapped[Optional[str]] = mapped_column(String(255), nullable=True)
    uploaded_at: Mapped[datetime] = mapped_column(DateTime, nullable=False, default=utcnow)

    application: Mapped["Application"] = relationship(back_populates="documents")

    @property
    def type_label(self) -> str:
        return DOC_TYPE_LABELS.get(self.doc_type, self.doc_type)


# ---------------------------------------------------------------------------
# 5. Группы и зачисление
# ---------------------------------------------------------------------------
class Group(Base):
    __tablename__ = "groups"
    __table_args__ = (
        CheckConstraint("capacity >= 1", name="group_capacity_positive"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    program_id: Mapped[int] = mapped_column(ForeignKey("programs.id", ondelete="RESTRICT"), nullable=False, index=True)
    academic_year: Mapped[str] = mapped_column(String(20), nullable=False)
    name: Mapped[str] = mapped_column(String(80), nullable=False)
    teacher_id: Mapped[Optional[int]] = mapped_column(ForeignKey("teachers.id", ondelete="SET NULL"), nullable=True)
    capacity: Mapped[int] = mapped_column(Integer, nullable=False, default=12)
    schedule_note: Mapped[Optional[str]] = mapped_column(String(200), nullable=True)

    program: Mapped["Program"] = relationship(back_populates="groups")
    teacher: Mapped[Optional["Teacher"]] = relationship()
    enrollments: Mapped[list["Enrollment"]] = relationship(back_populates="group")


class Enrollment(Base):
    __tablename__ = "enrollments"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    application_id: Mapped[int] = mapped_column(
        ForeignKey("applications.id", ondelete="RESTRICT"), nullable=False, unique=True
    )
    child_id: Mapped[int] = mapped_column(ForeignKey("children.id", ondelete="RESTRICT"), nullable=False, index=True)
    group_id: Mapped[int] = mapped_column(ForeignKey("groups.id", ondelete="RESTRICT"), nullable=False, index=True)
    enrolled_by_user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="RESTRICT"), nullable=False)
    order_number: Mapped[Optional[str]] = mapped_column(String(80), nullable=True)
    enrolled_at: Mapped[datetime] = mapped_column(DateTime, nullable=False, default=utcnow)

    application: Mapped["Application"] = relationship(back_populates="enrollment")
    child: Mapped["Child"] = relationship()
    group: Mapped["Group"] = relationship(back_populates="enrollments")
    enrolled_by: Mapped["User"] = relationship()


# ---------------------------------------------------------------------------
# 6. Контент, обращения, уведомления, e-mail, аудит, настройки
# ---------------------------------------------------------------------------
class NewsItem(Base):
    __tablename__ = "news"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    slug: Mapped[str] = mapped_column(String(120), nullable=False, unique=True, index=True)
    title: Mapped[str] = mapped_column(String(200), nullable=False)
    summary: Mapped[str] = mapped_column(Text, nullable=False)
    body: Mapped[str] = mapped_column(Text, nullable=False)
    published_at: Mapped[datetime] = mapped_column(DateTime, nullable=False, default=utcnow, index=True)
    image_path: Mapped[Optional[str]] = mapped_column(String(200), nullable=True)
    is_published: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)


class EventItem(Base):
    __tablename__ = "events"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    slug: Mapped[str] = mapped_column(String(120), nullable=False, unique=True, index=True)
    title: Mapped[str] = mapped_column(String(200), nullable=False)
    department_id: Mapped[Optional[int]] = mapped_column(ForeignKey("departments.id", ondelete="SET NULL"), nullable=True)
    event_date: Mapped[datetime] = mapped_column(DateTime, nullable=False, index=True)
    location: Mapped[str] = mapped_column(String(200), nullable=False)
    description: Mapped[str] = mapped_column(Text, nullable=False)
    pushkin_card: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    is_free: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    image_path: Mapped[Optional[str]] = mapped_column(String(200), nullable=True)
    is_published: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)

    department: Mapped[Optional["Department"]] = relationship()


class FeedbackMessage(Base):
    __tablename__ = "feedback_messages"
    __table_args__ = (
        CheckConstraint("status IN ('new', 'in_progress', 'resolved')", name="feedback_status_valid"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    sender_name: Mapped[str] = mapped_column(String(140), nullable=False)
    phone: Mapped[str] = mapped_column(String(20), nullable=False)
    email: Mapped[Optional[str]] = mapped_column(String(120), nullable=True)
    subject: Mapped[str] = mapped_column(String(160), nullable=False)
    message: Mapped[str] = mapped_column(Text, nullable=False)
    status: Mapped[str] = mapped_column(String(20), nullable=False, default="new", index=True)
    staff_reply: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    handled_by_user_id: Mapped[Optional[int]] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, nullable=False, default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime, nullable=False, default=utcnow, onupdate=utcnow)

    handled_by: Mapped[Optional["User"]] = relationship()


class Notification(Base):
    __tablename__ = "notifications"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True)
    application_id: Mapped[Optional[int]] = mapped_column(ForeignKey("applications.id", ondelete="SET NULL"), nullable=True)
    title: Mapped[str] = mapped_column(String(180), nullable=False)
    body: Mapped[str] = mapped_column(Text, nullable=False)
    is_read: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, index=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, nullable=False, default=utcnow, index=True)

    user: Mapped["User"] = relationship(back_populates="notifications")


class EmailOutbox(Base):
    __tablename__ = "email_outbox"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    to_email: Mapped[str] = mapped_column(String(120), nullable=False, index=True)
    subject: Mapped[str] = mapped_column(String(200), nullable=False)
    body: Mapped[str] = mapped_column(Text, nullable=False)
    status: Mapped[str] = mapped_column(String(20), nullable=False, default="logged")
    related_type: Mapped[Optional[str]] = mapped_column(String(40), nullable=True)
    related_id: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, nullable=False, default=utcnow, index=True)


class AuditLog(Base):
    __tablename__ = "audit_log"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    actor_user_id: Mapped[Optional[int]] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"), nullable=True, index=True)
    actor_role: Mapped[str] = mapped_column(String(30), nullable=False, default="system")
    action: Mapped[str] = mapped_column(String(80), nullable=False, index=True)
    entity_type: Mapped[str] = mapped_column(String(40), nullable=False, index=True)
    entity_id: Mapped[Optional[int]] = mapped_column(Integer, nullable=True, index=True)
    summary: Mapped[str] = mapped_column(String(255), nullable=False)
    before_json: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    after_json: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    ip_address: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, nullable=False, default=utcnow, index=True)

    actor: Mapped[Optional["User"]] = relationship()


class SiteSetting(Base):
    __tablename__ = "site_settings"

    key: Mapped[str] = mapped_column(String(80), primary_key=True)
    value: Mapped[str] = mapped_column(Text, nullable=False)
    label: Mapped[str] = mapped_column(String(140), nullable=False)
    group_name: Mapped[str] = mapped_column(String(60), nullable=False, default="general")
    updated_at: Mapped[datetime] = mapped_column(DateTime, nullable=False, default=utcnow, onupdate=utcnow)
