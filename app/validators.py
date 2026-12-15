from __future__ import annotations

import re
from datetime import date
from typing import Optional

from app.config import MAX_UPLOAD_BYTES


class ValidationError(ValueError):
    """Ошибка валидации с привязкой к конкретному полю формы."""

    def __init__(self, message: str, field: str | None = None):
        super().__init__(message)
        self.message = message
        self.field = field


DISPOSABLE_EMAIL_DOMAINS = {
    "mailinator.com",
    "tempmail.com",
    "temp-mail.org",
    "10minutemail.com",
    "guerrillamail.com",
    "yopmail.com",
    "trashmail.com",
    "sharklasers.com",
    "dropmail.me",
    "getnada.com",
    "dispostable.com",
    "fakeinbox.com",
    "throwawaymail.com",
}

EMAIL_RE = re.compile(r"^[a-z0-9._%+-]{1,64}@[a-z0-9.-]{1,180}\.[a-z]{2,24}$")
FIO_RE = re.compile(r"^[А-Яа-яЁё][А-Яа-яЁё\s\-']*[А-Яа-яЁё]$")
BIRTH_CERT_SERIES_RE = re.compile(r"^[IVXLCM]{1,6}-[А-ЯЁ]{2}$")
BIRTH_CERT_NUMBER_RE = re.compile(r"^\d{6}$")

# Замена кириллических двойников римских цифр при вводе серии свидетельства
_CYR_TO_ROMAN = str.maketrans({"І": "I", "Х": "X", "С": "C", "М": "M"})


def normalize_phone(raw: str | None, field: str = "phone") -> str:
    """Нормализует российский номер телефона в формат +7XXXXXXXXXX."""
    if not raw or not raw.strip():
        raise ValidationError("Укажите номер телефона.", field)

    digits = re.sub(r"\D", "", raw)
    if len(digits) == 10 and digits[0] in "3456789":
        digits = "7" + digits
    elif len(digits) == 11 and digits[0] == "8":
        digits = "7" + digits[1:]
    elif len(digits) == 11 and digits[0] == "7":
        pass
    else:
        raise ValidationError(
            "Введите номер телефона в российском формате +7 (XXX) XXX-XX-XX.", field
        )

    if digits[1] in ("0", "1", "2"):
        raise ValidationError(
            "Некорректный код оператора/города: после +7 не может быть 0, 1 или 2.", field
        )

    return f"+{digits}"


def format_phone_display(normalized_phone: str | None) -> str:
    """Форматирует +7XXXXXXXXXX в +7 (XXX) XXX-XX-XX."""
    if not normalized_phone:
        return ""
    digits = re.sub(r"\D", "", normalized_phone)
    if len(digits) == 11 and digits.startswith("7"):
        return f"+7 ({digits[1:4]}) {digits[4:7]}-{digits[7:9]}-{digits[9:11]}"
    return normalized_phone


def validate_email(raw: str | None, field: str = "email", required: bool = True) -> Optional[str]:
    if not raw or not raw.strip():
        if required:
            raise ValidationError("Укажите адрес электронной почты.", field)
        return None

    value = raw.strip().lower()
    if len(value) > 120 or ".." in value or not EMAIL_RE.match(value):
        raise ValidationError("Введите корректный адрес электронной почты (например, ivanova@mail.ru).", field)

    domain = value.rsplit("@", 1)[1]
    if domain in DISPOSABLE_EMAIL_DOMAINS:
        raise ValidationError("Использование одноразовых почтовых адресов запрещено.", field)

    return value


def _capitalize_fio(text: str) -> str:
    def cap_hyphen(word: str) -> str:
        return "-".join(part[:1].upper() + part[1:].lower() if part else "" for part in word.split("-"))

    return " ".join(cap_hyphen(w) for w in text.split(" "))


def validate_fio_part(
    raw: str | None,
    field: str,
    label: str,
    required: bool = True,
) -> str:
    if not raw or not raw.strip():
        if required:
            raise ValidationError(f"Заполните поле «{label}».", field)
        return ""

    value = re.sub(r"\s+", " ", raw.strip()).replace("’", "'")
    if len(value) < 2 or len(value) > 40:
        raise ValidationError(f"Поле «{label}» должно содержать от 2 до 40 символов.", field)
    if "--" in value or "''" in value or not FIO_RE.match(value):
        raise ValidationError(
            f"Поле «{label}» допускает только кириллицу, пробел, дефис и апостроф.", field
        )

    return _capitalize_fio(value)


def validate_password(
    password: str | None,
    phone: str | None = None,
    email: str | None = None,
    field: str = "password",
) -> str:
    if not password:
        raise ValidationError("Придумайте пароль.", field)
    if len(password) < 8:
        raise ValidationError("Пароль должен содержать не менее 8 символов.", field)
    if len(password) > 128:
        raise ValidationError("Пароль слишком длинный (максимум 128 символов).", field)
    if not re.search(r"[A-Za-zА-Яа-яЁё]", password):
        raise ValidationError("Пароль должен содержать хотя бы одну букву.", field)
    if not re.search(r"\d", password):
        raise ValidationError("Пароль должен содержать хотя бы одну цифру.", field)

    low = password.strip().lower()
    if email and low == email.strip().lower():
        raise ValidationError("Пароль не должен совпадать с адресом электронной почты.", field)
    if phone:
        pwd_digits = re.sub(r"\D", "", password)
        phone_digits = re.sub(r"\D", "", phone)
        if pwd_digits and phone_digits and (
            pwd_digits == phone_digits or pwd_digits == phone_digits[-10:]
        ):
            raise ValidationError("Пароль не должен совпадать с номером телефона.", field)

    return password


def calc_age_months(birth_date: date, on_date: date) -> int:
    months = (on_date.year - birth_date.year) * 12 + (on_date.month - birth_date.month)
    if on_date.day < birth_date.day:
        months -= 1
    return months


def validate_birth_date(birth_date: date | None, field: str = "birth_date") -> date:
    if not birth_date:
        raise ValidationError("Укажите дату рождения ребёнка.", field)
    today = date.today()
    if birth_date > today:
        raise ValidationError("Дата рождения не может быть в будущем.", field)
    age_months = calc_age_months(birth_date, today)
    if age_months < 24 or age_months > 25 * 12:
        raise ValidationError("Проверьте дату рождения: возраст поступающего должен быть от 2 до 25 лет.", field)
    return birth_date


def validate_age_for_program(
    birth_date: date,
    age_min_months: int,
    age_max_months: int,
    cutoff_date: date,
    program_name: str,
    field: str = "program_id",
) -> None:
    age_months = calc_age_months(birth_date, cutoff_date)
    if age_months < age_min_months or age_months > age_max_months:
        min_y, min_m = divmod(age_min_months, 12)
        max_y = age_max_months // 12
        min_txt = f"{min_y} лет {min_m} мес." if min_m else f"{min_y} лет"
        actual_y, actual_m = divmod(max(age_months, 0), 12)
        raise ValidationError(
            f"На {cutoff_date.strftime('%d.%m.%Y')} ребёнку будет {actual_y} г. {actual_m} мес. "
            f"Для программы «{program_name}» требуется возраст от {min_txt} до {max_y} лет включительно.",
            field,
        )


def validate_birth_cert(
    series_raw: str | None,
    number_raw: str | None,
    series_field: str = "birth_cert_series",
    number_field: str = "birth_cert_number",
) -> tuple[str, str]:
    if not series_raw or not series_raw.strip():
        raise ValidationError("Укажите серию свидетельства о рождении (например, IV-АБ).", series_field)
    if not number_raw or not number_raw.strip():
        raise ValidationError("Укажите номер свидетельства о рождении (6 цифр).", number_field)

    series = re.sub(r"\s+", "", series_raw.strip().upper()).replace("—", "-").replace("–", "-")
    if "-" in series:
        left, right = series.split("-", 1)
        series = f"{left.translate(_CYR_TO_ROMAN)}-{right}"

    if not BIRTH_CERT_SERIES_RE.match(series):
        raise ValidationError(
            "Серия должна быть в формате «римские цифры - 2 русские буквы», например IV-АБ или II-СД.",
            series_field,
        )

    number = re.sub(r"\D", "", number_raw)
    if not BIRTH_CERT_NUMBER_RE.match(number):
        raise ValidationError("Номер свидетельства о рождении должен состоять ровно из 6 цифр.", number_field)

    return series, number


def validate_snils(raw: str | None, field: str = "snils") -> Optional[str]:
    """Проверяет СНИЛС (необязательное поле) по официальному алгоритму контрольного числа."""
    if not raw or not raw.strip():
        return None

    digits = re.sub(r"\D", "", raw)
    if len(digits) != 11:
        raise ValidationError("СНИЛС должен содержать 11 цифр (формат XXX-XXX-XXX YY).", field)

    base_num = int(digits[:9])
    control = int(digits[9:11])
    if base_num <= 1001998:
        raise ValidationError("Некорректный номер СНИЛС.", field)

    total = sum(int(digits[i]) * (9 - i) for i in range(9))
    if total < 100:
        expected = total
    elif total in (100, 101):
        expected = 0
    else:
        expected = total % 101
        if expected == 100:
            expected = 0

    if control != expected:
        raise ValidationError("Неверная контрольная сумма СНИЛС. Проверьте цифры.", field)

    return f"{digits[0:3]}-{digits[3:6]}-{digits[6:9]} {digits[9:11]}"


def validate_uploaded_file(
    content: bytes,
    filename: str | None,
    field: str = "file",
) -> tuple[str, str]:
    """Проверяет файл по размеру, расширению и сигнатуре (magic bytes). Возвращает (mime, ext)."""
    if not content:
        raise ValidationError("Загруженный файл пуст.", field)
    if len(content) > MAX_UPLOAD_BYTES:
        raise ValidationError("Размер файла превышает 5 МБ.", field)

    detected_mime: Optional[str] = None
    canonical_ext: Optional[str] = None
    allowed_exts: tuple[str, ...] = ()

    if content.startswith(b"%PDF-"):
        detected_mime = "application/pdf"
        canonical_ext = ".pdf"
        allowed_exts = (".pdf",)
    elif content.startswith(b"\xff\xd8\xff"):
        detected_mime = "image/jpeg"
        canonical_ext = ".jpg"
        allowed_exts = (".jpg", ".jpeg")
    elif content.startswith(b"\x89PNG\r\n\x1a\n"):
        detected_mime = "image/png"
        canonical_ext = ".png"
        allowed_exts = (".png",)

    if not detected_mime or not canonical_ext:
        raise ValidationError(
            "Допустимы только реальные файлы PDF, JPG или PNG (содержимое файла не соответствует формату).",
            field,
        )

    ext = ""
    if filename and "." in filename:
        ext = "." + filename.rsplit(".", 1)[1].lower().strip()
    if ext not in allowed_exts:
        raise ValidationError(
            f"Расширение файла ({ext or 'отсутствует'}) не соответствует его содержимому ({detected_mime}).",
            field,
        )

    return detected_mime, canonical_ext
