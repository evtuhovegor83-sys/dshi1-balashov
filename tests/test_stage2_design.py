from __future__ import annotations

import re

from fastapi.testclient import TestClient

from app.main import app


client = TestClient(app)


def test_ui_kit_and_static_assets():
    resp = client.get("/ui-kit")
    assert resp.status_code == 200
    html = resp.text

    # Семантические ориентиры и язык
    assert '<html lang="ru">' in html
    assert "<header" in html
    assert "<nav" in html
    assert "<main" in html
    assert "<footer" in html
    assert "Перейти к основному содержанию" in html
    assert "Версия для слабовидящих" in html

    # Нет внешних CDN-зависимостей (100% офлайн)
    assert "fonts.googleapis.com" not in html
    assert "cdn.jsdelivr.net" not in html
    assert "unpkg.com" not in html

    # Нет эмодзи вместо иконок
    emoji_re = re.compile(r"[\U0001F300-\U0001FAFF\u2600-\u27BF]")
    assert not emoji_re.search(html), "В HTML не должно быть эмодзи-иконок"

    # Все локальные ассеты отдаются с 200 OK
    for asset in [
        "/static/css/fonts.css",
        "/static/css/tokens.css",
        "/static/css/base.css",
        "/static/css/components.css",
        "/static/css/workspace.css",
        "/static/js/ui.js",
        "/static/js/masks.js",
        "/static/img/crest.svg",
    ]:
        r = client.get(asset)
        assert r.status_code == 200, f"Не отдался ассет {asset}"
        assert len(r.content) > 50


def test_branded_404_page():
    resp = client.get("/this-page-does-not-exist-404")
    assert resp.status_code == 404
    assert "Страница не найдена" in resp.text
    assert "ДШИ № 1" in resp.text
