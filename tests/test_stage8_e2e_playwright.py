from __future__ import annotations

import os
import re
import socket
import subprocess
import sys
import time
from pathlib import Path
from urllib.request import urlopen

import pytest
from playwright.sync_api import sync_playwright


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def _wait_server(url: str, timeout: float = 15.0) -> None:
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            with urlopen(url + "/health", timeout=1) as resp:
                if resp.status == 200:
                    return
        except Exception:
            time.sleep(0.2)
    raise RuntimeError(f"Server did not start at {url}")


@pytest.fixture(scope="module")
def live_server(tmp_path_factory):
    tmp_dir: Path = tmp_path_factory.mktemp("e2e_dshi1")
    db_path = tmp_dir / "e2e_dshi1.db"
    uploads_dir = tmp_dir / "uploads"
    uploads_dir.mkdir(parents=True, exist_ok=True)
    port = _free_port()
    base_url = f"http://127.0.0.1:{port}"

    env = os.environ.copy()
    env["DSHI_DB_PATH"] = str(db_path)
    env["DSHI_UPLOADS_DIR"] = str(uploads_dir)

    # Инициализация и сидирование изолированной БД
    seed_res = subprocess.run(
        [sys.executable, "seed.py"],
        cwd=str(Path(__file__).resolve().parent.parent),
        env=env,
        capture_output=True,
        text=True,
        check=True,
    )
    assert seed_res.returncode == 0

    proc = subprocess.Popen(
        [sys.executable, "-m", "uvicorn", "app.main:app", "--host", "127.0.0.1", "--port", str(port)],
        cwd=str(Path(__file__).resolve().parent.parent),
        env=env,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    try:
        _wait_server(base_url)
        yield base_url, tmp_dir
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()


def test_e2e_responsive_offline_keyboard_and_nojs(live_server):
    base_url, _ = live_server
    with sync_playwright() as p:
        browser = p.chromium.launch(channel="chrome")

        # 1. Проверяем 4 брейкпоинта из плана (360 / 768 / 1024 / 1440), офлайн и 0 ошибок консоли
        context = browser.new_context(viewport={"width": 1440, "height": 900})
        page = context.new_page()
        console_errors = []
        external_requests = []
        failed_requests = []
        page.on("console", lambda m: console_errors.append(m.text) if m.type == "error" else None)
        page.on(
            "request",
            lambda req: external_requests.append(req.url)
            if req.url.startswith("http") and not req.url.startswith(base_url)
            else None,
        )
        page.on("response", lambda r: failed_requests.append((r.status, r.url)) if r.status >= 400 else None)

        for width, height in ((360, 800), (768, 1024), (1024, 768), (1440, 900)):
            page.set_viewport_size({"width": width, "height": height})
            for path in ("/", "/departments", "/admission", "/contacts", "/svedeniya"):
                page.goto(base_url + path, wait_until="networkidle")
                overflow = page.evaluate("document.documentElement.scrollWidth > window.innerWidth")
                assert not overflow, f"Horizontal overflow on {path} at {width}x{height}"

        assert console_errors == [], f"Console errors: {console_errors}"
        assert external_requests == [], f"External requests detected (must be 100% offline): {external_requests}"
        assert failed_requests == [], f"Failed requests: {failed_requests}"

        # 2. Клавиатурная навигация (Tab -> skip-link) и панель для слабовидящих
        page.set_viewport_size({"width": 1440, "height": 900})
        page.goto(base_url + "/", wait_until="networkidle")
        page.keyboard.press("Tab")
        focused_class = page.evaluate("document.activeElement?.className || ''")
        assert "skip-link" in focused_class

        page.click("#a11y-toggle-btn")
        page.click("[data-a11y-set='font:lg']")
        page.click("[data-a11y-set='contrast:high']")
        assert page.evaluate("document.documentElement.getAttribute('data-a11y-font')") == "lg"
        assert page.evaluate("document.documentElement.getAttribute('data-a11y-contrast')") == "high"
        page.click("#a11y-reset-btn")
        context.close()

        # 3. Проверка работы серверной валидации при полностью отключённом JavaScript
        nojs_ctx = browser.new_context(java_script_enabled=False, viewport={"width": 1440, "height": 900})
        nojs_page = nojs_ctx.new_page()
        nojs_page.goto(base_url + "/contacts", wait_until="load")
        # Вводим значения, проходящие HTML5-атрибуты minlength/required, но нарушающие бизнес-правила сервера (неверный код оператора 012)
        nojs_page.fill("#field-sender_name", "Иванова Елена")
        nojs_page.fill("#field-phone", "+7 (012) 345-67-89")
        nojs_page.fill("#field-subject", "Вопрос по поступлению")
        nojs_page.fill("#field-message", "Подскажите, какие документы нужны для прослушивания?")
        nojs_page.check("#field-consent_pdn")
        nojs_page.locator("form[action='/contacts'] button[type='submit']").click()
        nojs_page.wait_for_load_state("load")
        body_text = nojs_page.inner_text("body")
        assert "Проверьте заполнение полей" in body_text
        assert nojs_page.input_value("#field-sender_name") == "Иванова Елена"
        nojs_ctx.close()
        browser.close()


def test_e2e_full_cross_role_admission_journey(live_server):
    """Полный сквозной браузерный сценарий: Регистрация родителя -> 4-шаговая заявка -> Секретарь -> Админ -> Родитель."""
    base_url, tmp_dir = live_server
    sample_pdf = tmp_dir / "spravka_e2e.pdf"
    sample_pdf.write_bytes(b"%PDF-1.4\n%E2E test document\n1 0 obj <<>> endobj\ntrailer <<>>\n%%EOF")

    with sync_playwright() as p:
        browser = p.chromium.launch(channel="chrome")
        context = browser.new_context(viewport={"width": 1440, "height": 900})
        page = context.new_page()
        console_errors = []
        page.on("console", lambda m: console_errors.append(m.text) if m.type == "error" else None)

        # --- ШАГ 1: Регистрация родителя (проверяем маску телефона при вводе с 8...) ---
        page.goto(base_url + "/auth/register", wait_until="networkidle")
        page.fill("#field-last_name", "Кириллова")
        page.fill("#field-first_name", "Ольга")
        page.fill("#field-patronymic", "Викторовна")
        page.fill("#field-phone", "89275551234")
        assert page.input_value("#field-phone") == "+7 (927) 555-12-34"
        page.fill("#field-email", "kirillova.e2e@example.ru")
        page.fill("#field-password", "Music2026!")
        page.fill("#field-password_confirm", "Music2026!")
        page.check("#field-consent_pdn")
        page.click("button[type='submit']")
        page.wait_for_url(re.compile(r"/cabinet"))

        # --- ШАГ 2: Добавление ребёнка ---
        page.goto(base_url + "/cabinet/children", wait_until="networkidle")
        page.fill("#field-last_name", "Кириллов")
        page.fill("#field-first_name", "Михаил")
        page.fill("#field-patronymic", "Сергеевич")
        page.fill("#field-birth_date", "2019-05-10")
        page.fill("#field-birth_cert_series", "IV-СД")
        page.fill("#field-birth_cert_number", "654321")
        page.fill("#field-school_info", "МОУ СОШ № 5 г. Балашова")
        page.fill("#field-address", "г. Балашов, ул. Пушкина, д. 12, кв. 4")
        page.click("form[action='/cabinet/children'] button[type='submit']")
        page.wait_for_load_state("networkidle")
        assert "Кириллов Михаил Сергеевич" in page.inner_text("body")

        # --- ШАГ 3: Мастер заявки (4 шага) ---
        page.goto(base_url + "/cabinet/apply", wait_until="networkidle")
        page.locator("a:has-text('Выбрать и перейти к программе')").first.click()
        page.wait_for_load_state("networkidle")

        # Шаг 2: выбираем первую доступную радио-кнопку программы (Фортепиано 8 лет)
        page.locator("input[name='program_id']:not([disabled])").first.check()
        page.click("form[action='/cabinet/apply/draft'] button[type='submit']")
        page.wait_for_load_state("networkidle")

        # Шаг 3: выбираем свободный слот прослушивания и переходим к шагу 4
        page.locator("input[name='slot_id']:not([disabled])").first.check()
        page.locator("form[action$='/wizard/submit'] button[type='submit']").click()
        page.wait_for_load_state("networkidle")

        # Шаг 4: загружаем PDF-документ и отправляем заявку с согласием ПДн
        page.set_input_files("#field-file", str(sample_pdf))
        page.locator("form[action$='/documents'] button[type='submit']").click()
        page.wait_for_load_state("networkidle")
        assert "spravka_e2e.pdf" in page.inner_text("body")

        page.check("#field-consent_pdn")
        page.locator("form[action$='/wizard/submit'] button[type='submit']").click()
        page.wait_for_load_state("networkidle")

        app_url = page.url
        m_id = re.search(r"/cabinet/applications/(\d+)", app_url)
        assert m_id, f"Expected redirect to application detail, got {app_url}"
        app_id = int(m_id.group(1))
        detail_text = page.inner_text("body")
        assert "Заявка зарегистрирована" in detail_text
        m_num = re.search(r"ДШИ-\d{4}-\d{4}", detail_text)
        assert m_num
        app_number = m_num.group(0)

        # Выход родителя
        page.locator("form[action='/auth/logout'] button[type='submit']").click()
        page.wait_for_load_state("networkidle")

        # --- ШАГ 4: Секретарь проверяет документ, ставит оценку и зачисляет ---
        page.goto(base_url + "/auth/login", wait_until="networkidle")
        page.fill("#field-login_id", "secretary@dshi1-balashov.ru")
        page.fill("#field-password", "Secret2026!")
        page.click("button[type='submit']")
        page.wait_for_url("**/staff")
        assert app_number in page.inner_text("body")

        page.goto(f"{base_url}/staff/applications/{app_id}", wait_until="networkidle")
        # Проверяем документ
        page.locator("form[action$='/verify'] button[type='submit']").first.click()
        page.wait_for_load_state("networkidle")
        assert "Проверен" in page.inner_text("body")

        # Т.к. слот был выбран на шаге 3, заявка в статусе audition_scheduled — ставим оценку 95
        page.fill("#aud-score", "95")
        page.fill("#aud-notes", "Чистое интонирование, отличное чувство ритма.")
        page.locator("form:has(#aud-score) button[type='submit']").click()
        page.wait_for_load_state("networkidle")
        assert "Прослушивание пройдено" in page.inner_text("body")

        # Зачисляем в учебную группу
        first_grp_val = page.locator("#enroll-group option[value]:not([value='']):not([disabled])").first.get_attribute("value")
        assert first_grp_val
        page.select_option("#enroll-group", first_grp_val)
        page.locator("form:has(#enroll-group) button[type='submit']").click()
        page.wait_for_load_state("networkidle")
        assert "Ребёнок зачислен в учебную группу" in page.inner_text("body")

        # Выход секретаря
        page.locator("form[action='/auth/logout'] button[type='submit']").click()
        page.wait_for_load_state("networkidle")

        # --- ШАГ 5: Администратор проверяет дашборд, аудит и исходящие письма ---
        page.goto(base_url + "/auth/login", wait_until="networkidle")
        page.fill("#field-login_id", "admin@dshi1-balashov.ru")
        page.fill("#field-password", "Admin2026!")
        page.click("button[type='submit']")
        page.wait_for_url("**/admin")
        assert "Зачислено учащихся: 1" in page.inner_text("body")

        page.goto(base_url + "/admin/audit", wait_until="networkidle")
        assert "status_enrolled" in page.inner_text("body")

        page.goto(base_url + "/admin/emails", wait_until="networkidle")
        assert "kirillova.e2e@example.ru" in page.inner_text("body")

        page.locator("form[action='/auth/logout'] button[type='submit']").click()
        page.wait_for_load_state("networkidle")

        # --- ШАГ 6: Родитель видит зачисление в личном кабинете ---
        page.goto(base_url + "/auth/login", wait_until="networkidle")
        page.fill("#field-login_id", "kirillova.e2e@example.ru")
        page.fill("#field-password", "Music2026!")
        page.click("button[type='submit']")
        page.wait_for_url("**/cabinet")

        page.goto(f"{base_url}/cabinet/applications/{app_id}", wait_until="networkidle")
        assert "Поздравляем! Ребёнок зачислен в школу" in page.inner_text("body")
        assert console_errors == [], f"Console errors during E2E journey: {console_errors}"

        context.close()
        browser.close()
