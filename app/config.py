from __future__ import annotations

import os
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent.parent
APP_DIR = BASE_DIR / "app"
DATA_DIR = BASE_DIR / "data"
UPLOADS_DIR = Path(os.getenv("DSHI_UPLOADS_DIR", str(DATA_DIR / "uploads")))
TEMPLATES_DIR = APP_DIR / "templates"
STATIC_DIR = APP_DIR / "static"

DATA_DIR.mkdir(parents=True, exist_ok=True)
UPLOADS_DIR.mkdir(parents=True, exist_ok=True)

DATABASE_PATH = Path(os.getenv("DSHI_DB_PATH", str(DATA_DIR / "dshi1.db")))
DATABASE_URL = f"sqlite:///{DATABASE_PATH.as_posix()}"

SECRET_KEY = os.getenv("DSHI_SECRET_KEY", "dshi1-balashov-local-practice-secret-2026-change-in-prod")

# Сессии и безопасность
SESSION_COOKIE_NAME = "dshi_session"
SESSION_IDLE_MINUTES = 45
SESSION_MAX_HOURS = 12
LOGIN_MAX_ATTEMPTS = 5
LOGIN_LOCK_MINUTES = 15

# Документы и приём
MAX_UPLOAD_BYTES = 5 * 1024 * 1024  # 5 МБ
ALLOWED_UPLOAD_MIMES = {
    "application/pdf": ".pdf",
    "image/jpeg": ".jpg",
    "image/png": ".png",
}
RESCHEDULE_MIN_HOURS = 24
CONSENT_PDN_VERSION = "1.0 (2026)"

# Статус организации (актуально с 2021 г.)
SCHOOL_SHORT_NAME = "ГУ ДО «ДШИ № 1» г. Балашова"
SCHOOL_FULL_NAME = "Государственное учреждение дополнительного образования «Детская школа искусств № 1» г. Балашова"
SCHOOL_PHONE = "+7 (84545) 4-14-89"
SCHOOL_DIRECTOR_PHONE = "+7 (84545) 4-38-02"
SCHOOL_EMAIL = "dshi1-balashov@yandex.ru"
SCHOOL_ADDRESS = "412309, Саратовская область, г. Балашов, ул. Пушкина, д. 88"
