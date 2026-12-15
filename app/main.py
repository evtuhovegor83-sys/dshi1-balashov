from __future__ import annotations

from contextlib import asynccontextmanager

from fastapi import Depends, FastAPI, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from sqlalchemy import func, select, text
from sqlalchemy.orm import Session
from starlette.exceptions import HTTPException as StarletteHTTPException

from app.auth_deps import (
    GUEST_CSRF_COOKIE,
    LoginRequiredRedirect,
    build_login_redirect_url,
    clear_session_cookie,
    load_session_into_request,
)
from app.config import SCHOOL_FULL_NAME, SCHOOL_SHORT_NAME, STATIC_DIR
from app.db import SessionLocal, get_db, init_db
from app.models import (
    Application,
    AuditionSlot,
    Department,
    EventItem,
    Group,
    Intake,
    NewsItem,
    Program,
    Teacher,
    User,
)
from app.routers import admin as admin_router
from app.routers import auth as auth_router
from app.routers import cabinet as cabinet_router
from app.routers import public as public_router
from app.routers import staff as staff_router
from app.schemas import HealthResponse
from app.web import render_page

STATIC_DIR.mkdir(parents=True, exist_ok=True)
(STATIC_DIR / "css").mkdir(exist_ok=True)
(STATIC_DIR / "js").mkdir(exist_ok=True)
(STATIC_DIR / "fonts").mkdir(exist_ok=True)
(STATIC_DIR / "img").mkdir(exist_ok=True)


@asynccontextmanager
async def lifespan(_app: FastAPI):
    init_db()
    yield


app = FastAPI(
    title=f"{SCHOOL_SHORT_NAME} — портал и онлайн-приём",
    description=SCHOOL_FULL_NAME,
    version="0.4.0",
    lifespan=lifespan,
)


def _open_middleware_db() -> tuple[Session, object | None]:
    """Использует override get_db в тестах, иначе штатный SessionLocal."""
    override = app.dependency_overrides.get(get_db)
    if override is not None:
        gen = override()
        return next(gen), gen
    return SessionLocal(), None


def _close_middleware_db(db: Session, gen: object | None) -> None:
    if gen is not None:
        try:
            next(gen)  # type: ignore[arg-type]
        except StopIteration:
            pass
    else:
        db.close()


@app.middleware("http")
async def session_auth_middleware(request: Request, call_next):
    if request.url.path.startswith("/static/"):
        return await call_next(request)

    db, gen = _open_middleware_db()
    try:
        expired = load_session_into_request(request, db)
    finally:
        _close_middleware_db(db, gen)

    response = await call_next(request)

    if expired:
        clear_session_cookie(response)
    new_guest_csrf = getattr(request.state, "new_guest_csrf", None)
    if new_guest_csrf:
        response.set_cookie(
            key=GUEST_CSRF_COOKIE,
            value=new_guest_csrf,
            httponly=True,
            samesite="lax",
            secure=False,
            path="/",
        )
    return response


app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")
app.include_router(public_router.router)
app.include_router(auth_router.router)
app.include_router(cabinet_router.router)
app.include_router(staff_router.router)
app.include_router(admin_router.router)


# ---------------------------------------------------------------------------
# Обработчики редиректа на логин и фирменных страниц ошибок 403 / 404 / 500
# ---------------------------------------------------------------------------
@app.exception_handler(LoginRequiredRedirect)
async def login_redirect_handler(_request: Request, exc: LoginRequiredRedirect):
    return RedirectResponse(url=build_login_redirect_url(exc.next_url, exc.reason), status_code=303)


@app.exception_handler(StarletteHTTPException)
async def http_exception_handler(request: Request, exc: StarletteHTTPException):
    db, gen = _open_middleware_db()
    try:
        if exc.status_code == 403:
            return render_page(request, "errors/403.html", db=db, status_code=403)
        if exc.status_code == 404:
            return render_page(request, "errors/404.html", db=db, status_code=404)
        return render_page(request, "errors/500.html", db=db, status_code=exc.status_code)
    finally:
        _close_middleware_db(db, gen)


@app.exception_handler(Exception)
async def unhandled_exception_handler(request: Request, _exc: Exception):
    db, gen = _open_middleware_db()
    try:
        return render_page(request, "errors/500.html", db=db, status_code=500)
    finally:
        _close_middleware_db(db, gen)


# ---------------------------------------------------------------------------
# Системные и сервисные маршруты
# ---------------------------------------------------------------------------
@app.get("/health", response_model=HealthResponse, tags=["system"])
def health_check(db: Session = Depends(get_db)) -> HealthResponse:
    fk = int(db.execute(text("PRAGMA foreign_keys")).scalar() or 0)
    jm = str(db.execute(text("PRAGMA journal_mode")).scalar() or "")
    counts = {
        "departments": int(db.scalar(select(func.count(Department.id))) or 0),
        "programs": int(db.scalar(select(func.count(Program.id))) or 0),
        "teachers": int(db.scalar(select(func.count(Teacher.id))) or 0),
        "intakes": int(db.scalar(select(func.count(Intake.id))) or 0),
        "slots": int(db.scalar(select(func.count(AuditionSlot.id))) or 0),
        "groups": int(db.scalar(select(func.count(Group.id))) or 0),
        "users": int(db.scalar(select(func.count(User.id))) or 0),
        "applications": int(db.scalar(select(func.count(Application.id))) or 0),
        "news": int(db.scalar(select(func.count(NewsItem.id))) or 0),
        "events": int(db.scalar(select(func.count(EventItem.id))) or 0),
    }
    return HealthResponse(
        status="ok",
        school=SCHOOL_SHORT_NAME,
        sqlite_foreign_keys=fk,
        sqlite_journal_mode=jm,
        counts=counts,
    )


@app.get("/ui-kit", response_class=HTMLResponse, tags=["design"])
def ui_kit_page(request: Request, db: Session = Depends(get_db)):
    return render_page(request, "ui_kit.html", db=db)
