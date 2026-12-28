import io
import re

import pytest
import zxingcpp
from PIL import Image
from starlette.testclient import TestClient

from appshelf import jobs, store
from appshelf.config import GB
from appshelf.ipatool import LicenseNotFound
from appshelf.web.app import parse_app_id
from helpers import HOST, TOKEN, FakeTool, current_shelf, make_account, seed_app, set_session, sign_in
from ipa_factory import make_ipa


def test_healthz_without_login(web):
    r = TestClient(web.app).get("/healthz")
    assert r.status_code == 200 and r.text == "ok"


def test_apple_saved_version_has_its_own_qr(web, conn, cfg, clock, acct):
    seed_app(conn, cfg, clock, versions=("1.0", "2.0"))
    previous = store.list_apps(conn, acct.id)[0].previous
    path = f"/apps/123/qr.png?account={acct.id}&version={previous['id']}"
    assert path.replace("&", "&amp;") in web.client.get("/?os=apple").text
    response = web.client.get(path)
    assert response.status_code == 200
    code = zxingcpp.read_barcode(Image.open(io.BytesIO(response.content)))
    assert code.text == "itms-services://?action=download-manifest&url=" + cfg.shelf_url(acct, previous["dir"], "manifest.plist")
    assert web.client.get(f"/apps/124/qr.png?account={acct.id}&version={previous['id']}").status_code == 404


def test_privacy_without_login(web):
    """Политика конфиденциальности — ссылка с экрана входа Google: открывается без входа, без меню панели."""
    r = TestClient(web.app, base_url=f"https://{HOST}").get("/privacy", follow_redirects=False)
    assert r.status_code == 200 and "Google" in r.text and "openid" in r.text and "пароль" in r.text.lower()
    assert "/admin" not in r.text and "Выйти" not in r.text
    # как и форма подключения Play: ключ даёт доступ ко всему аккаунту — «доступа нет» только без Play
    assert "ко всему аккаунту" in r.text and "Пока Google Play не подключён, доступа к почте" in r.text


def test_privacy_covers_apple_id_guests_mail_and_browser_and_is_linked(web):
    """Политика — про всё, что хранится: Apple ID, гости, письма, хранилище браузера; ссылки — со входа, «Настроек»
    и формы PIN, «Назад» — только на свой путь."""
    anon = TestClient(web.app, base_url=f"https://{HOST}")
    text = anon.get("/privacy").text
    for fact in ("токен App Store", "10 минут", "история покупок", "90 дней", "по сети /64", "«Настройки» → «Письма»",
                 "адрес Google-аккаунта", "localStorage", "IndexedDB", "2 последних снимка", "APPSHELF_BACKUP_KEEP"):
        assert fact in text, fact
    assert "Назад" not in text                                             # с экрана согласия Google — без «Назад»
    assert '<a href="/settings">Назад</a>' in anon.get("/privacy?back=/settings").text
    for target in ("javascript:void(0)", "//evil.example", "/\\evil.example", "/\t/evil.example", "/\r\n/evil.example"):
        assert "Назад" not in anon.get("/privacy", params={"back": target}).text
    assert 'href="/privacy?back=/settings"' in web.client.get("/settings").text
    assert 'href="/privacy?back=/login"' in anon.get("/login").text         # форма PIN — test_web_guest


def test_pwa_manifest_and_icons_without_login(web):
    # iOS «На экран „Домой“» и браузеры берут манифест и иконку без cookie
    anon = TestClient(web.app)
    m = anon.get("/pwa/manifest.webmanifest")
    assert m.status_code == 200 and m.headers["content-type"].startswith("application/manifest+json")
    data = m.json()
    assert data["display"] == "standalone" and data["start_url"] == "/" and data["scope"] == "/"
    for icon in data["icons"]:
        assert anon.get(icon["src"]).status_code == 200
    r = anon.get("/pwa/icon-180.png")
    img = Image.open(io.BytesIO(r.content))
    assert r.headers["content-type"] == "image/png" and img.size == (180, 180) and img.mode == "RGB"  # iOS: без прозрачности
    assert anon.get("/pwa/icon-77.png").status_code == 404


def test_pages_link_pwa_manifest(web):
    r = web.client.get("/")
    assert '<link rel="manifest" href="/pwa/manifest.webmanifest">' in r.text
    assert '<link rel="apple-touch-icon" href="/pwa/icon-180.png">' in r.text
    assert '<meta name="apple-mobile-web-app-capable" content="yes">' in r.text


def test_browser_tab_icon_is_app_icon(web):
    # без rel="icon" браузер просит /favicon.ico — его нет (404), а до входа — переход на /login: вкладка без значка
    anon = TestClient(web.app)
    for page in (anon.get("/login"), web.client.get("/")):
        assert '<link rel="icon" type="image/png" sizes="32x32" href="/pwa/icon-32.png">' in page.text
    r = anon.get("/pwa/icon-32.png")
    assert r.status_code == 200 and Image.open(io.BytesIO(r.content)).size == (32, 32)


def test_catalog_banner_when_archive_unavailable(web, cfg):
    cfg.archive.rmdir()  # шара не смонтирована
    r = web.client.get("/")
    assert r.status_code == 200 and "Архив недоступен" in r.text and TOKEN not in r.text.split("<main>")[1]
    assert str(cfg.archive) not in r.text and cfg.archive.as_posix() not in r.text  # путь архива — внутренний


def test_cross_origin_post_forbidden(web, conn, cfg, clock):
    seed_app(conn, cfg, clock, versions=("1.0",))
    r = web.client.post("/apps/123/unpublish", headers={"Origin": "https://evil.example"})
    assert r.status_code == 403 and store.list_apps(conn, 1)
    # X-Forwarded-Host Apache дописывает к присланному клиентом: первым в нём идёт чужой
    r = web.client.post("/apps/123/unpublish", headers={"Origin": "https://evil.example",
                                                        "X-Forwarded-Host": f"evil.example, {HOST}"})
    assert r.status_code == 403 and store.list_apps(conn, 1)
    r = web.client.approve("/apps/123/unpublish", headers={"Origin": f"https://{HOST}"},
                        follow_redirects=False)
    assert r.status_code == 303 and store.list_apps(conn, 1) == []


def test_pages_keep_origin_of_own_posts(web, make_web, cfg, conn):
    # Safari до 16.4 не шлёт Sec-Fetch-Site: при глобальном no-referrer его POST нёс бы Origin: null и получал 403.
    # Политика самой страницы (meta сильнее заголовка) — same-origin: свой POST несёт Origin, чужим сайтам Referer нет
    for client, path in ((web.client, "/"), (make_web(cfg, conn).client, "/login")):
        r = client.get(path)
        assert r.status_code == 200 and '<meta name="referrer" content="same-origin">' in r.text.split("</head>")[0]
        assert r.headers["referrer-policy"] == "same-origin"
    r = web.client.post("/logout", headers={"Origin": "null"}, follow_redirects=False)   # без Sec-Fetch-Site
    assert r.status_code == 403


def test_catalog_shows_install_and_previous(web, conn, cfg, clock):
    seed_app(conn, cfg, clock, versions=("12.15.0", "12.16.0"))
    r = web.client.get("/")
    base = f"itms-services://?action=download-manifest&amp;url=https://apps.example/d/{TOKEN}"
    assert f"{base}/123-12.16.0/manifest.plist" in r.text
    assert f"{base}/123-12.15.0/manifest.plist" in r.text and "предыдущая" in r.text
    assert f"https://apps.example/d/{TOKEN}/123-12.16.0/icon.png" in r.text
    assert "iOS 13.0+" in r.text and "291 МБ" in r.text
    assert "сборка 18.06.2026" in r.text and clock.iso()[:10] not in r.text  # дата версии, не публикации


def test_ios_card_matches_android_card(web, conn, cfg, clock):
    """QR — значком у «Установить» и только с компьютера; «Скопировать ссылку» — в «⋯» на любом устройстве."""
    seed_app(conn, cfg, clock, versions=("1.0",))
    link = f'data-copy="itms-services://?action=download-manifest&amp;url=https://apps.example/d/{TOKEN}/123-1.0/manifest.plist"'
    desktop = web.client.get("/", headers={"User-Agent": "Mozilla/5.0 (Windows NT 10.0) Chrome/130.0"}).text
    iphone = web.client.get("/", headers={"User-Agent": "Mozilla/5.0 (iPhone; CPU iPhone OS 18_0)"}).text
    assert 'aria-label="Показать QR-код для' in desktop and "/apps/123/qr.png" in desktop
    assert 'aria-label="Показать QR-код' not in iphone and "/apps/123/qr.png" not in iphone
    for page in (desktop, iphone):
        menu = page.split('class="sheet action-list"')[1].split("</details>")[0]
        assert link in menu and "<button>" not in menu   # в «⋯» — только вторичные и опасная кнопки


IOS = "Mozilla/5.0 (iPhone; CPU iPhone OS 18_0 like Mac OS X) AppleWebKit/605.1.15 (KHTML, like Gecko)"


@pytest.mark.parametrize("ua, banner", [
    (IOS + " CriOS/130.0.6723.90 Mobile/15E148 Safari/604.1", True),          # Chrome для iOS
    (IOS + " FxiOS/132.0 Mobile/15E148 Safari/605.1.15", True),               # Firefox
    (IOS + " EdgiOS/130.0.2849.80 Version/18.0 Mobile/15E148 Safari/604.1", True),
    (IOS + " Version/18.0 YaBrowser/24.10.5.400.10 SA/3 Mobile/15E148 Safari/604.1", True),
    (IOS + " Version/18.0 Mobile/15E148 Safari/604.1", False),                # Safari
    ("Mozilla/5.0 (Linux; Android 14; Pixel 8) Chrome/130.0 Mobile Safari/537.36", False),
    ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) Chrome/130.0 Safari/537.36", False),
])
def test_ios_other_browser_banner_on_catalog_and_login(web, ua, banner):
    """Из Chrome и других браузеров iOS «Установить» (itms-services) ничего не делает — просим открыть в Safari."""
    text = "Установка работает только в Safari"
    catalog = web.client.get("/?os=apple", headers={"User-Agent": ua}).text
    login = TestClient(web.app, base_url=f"https://{HOST}", headers={"user-agent": ua}).get("/login?next=/").text
    assert (text in catalog, text in login) == (banner, banner)
    if banner:
        assert 'data-copy="https://apps.example/?os=apple">Скопировать адрес' in catalog
        assert 'data-copy="https://apps.example/login?next=/">Скопировать адрес' in login


def test_banners_for_expired_session_and_low_space(web, conn):
    set_session(conn, 1, "expired")
    web.free["bytes"] = 2 * GB
    r = web.client.get("/")
    assert "Вход в Apple ID owner@example истёк" in r.text and "Мало места" in r.text
    assert "/login?email=owner%40example&amp;next=%2F" in r.text


def test_catalog_shows_only_own_nightly_result(web, conn, cfg, clock):  # адреса чужих Apple ID участнику не видны
    petr = make_account(conn, clock, email="petr@example", role="member", legacy=False)
    store.set_state(conn, "nightly_last", clock.iso())
    store.set_state(conn, "nightly_result", "owner@example: обновлено 2, без изменений 0, ошибок 0 | "
                                            "petr@example: обновлено 0, без изменений 1, ошибок 0")
    member = TestClient(web.app, base_url=f"https://{HOST}")
    sign_in(member, cfg, conn, clock, petr.user_id)
    text = member.get("/").text
    assert "обновлено 0, без изменений 1" in text and "owner@example" not in text
    assert "обновлено 2, без изменений 0" in web.client.get("/").text


def test_catalog_explains_app_store_apple_id(web):
    assert "На iPhone в App Store должен быть выполнен вход этим же Apple ID" in web.client.get("/").text


def test_catalog_explains_update_over_installed(web):  # поверх установленного iOS не ставит: «… is Already Installed»
    assert "«Сгрузить приложение», затем «Установить» здесь" in web.client.get("/").text


def test_help_page_and_install_dialog(web, conn, cfg, clock):
    """Подсказки — на странице «Справка» из «Настроек»; у карточки — «?» с диалогом, новичку — закрываемая подсказка."""
    seed_app(conn, cfg, clock, versions=("1.0",))
    page = web.client.get("/help")
    assert page.status_code == 200 and "Сгружать неиспользуемые" in page.text and "Auto Blocker" in page.text
    assert 'id="android-add"' in page.text and 'aria-current="page"' in page.text.split("Настройки</span>")[0][-300:]
    assert 'href="/help"' in web.client.get("/settings").text
    text = web.client.get("/").text
    assert 'data-dialog="install-help"' in text and '<dialog id="install-help"' in text and 'data-tip="apple"' in text
    assert "Сгружать неиспользуемые" not in text and "<details id=\"install-help\"" not in text


def test_history_search_cyrillic_case_insensitive(web, conn, clock):
    store.upsert_purchases(conn, 1, [{"id": 1, "bundleId": "ru.sberbank.onlineiphone", "name": "СберБанк Онлайн"},
                                     {"id": 2, "bundleId": "com.vk.vkclient", "name": "VK"}], clock.iso())
    r = web.client.get("/history", params={"q": "сбер"})
    assert "СберБанк Онлайн" in r.text and "com.vk.vkclient" not in r.text


def test_publish_and_unpublish(web, conn, cfg, clock, acct):
    store.upsert_purchases(conn, 1, [{"id": 7, "bundleId": "com.vk.vkclient", "name": "VK"}], clock.iso())
    assert web.client.post("/apps/7/publish", follow_redirects=False).status_code == 303
    assert web.client.post("/apps/7/publish", follow_redirects=False).status_code == 303
    assert conn.execute("SELECT COUNT(*) FROM jobs WHERE kind='publish'").fetchone()[0] == 1
    assert "в каталоге" in web.client.get("/history").text
    root = cfg.shelf_root(acct)
    (root / "7-1.0").mkdir(parents=True)
    store.add_version(conn, 1, root, 7, store.NewVersion("1.0", "1", "900", "13.0", "iphone", 1, "7-1.0"), clock.iso())
    page = web.client.get("/apps/7/unpublish")                # «⋯» → «Снять…» — сначала вопрос со списком версий
    assert page.status_code == 200 and "Снять с публикации «VK»?" in page.text and "<li>1.0 · < 1 МБ · текущая</li>" \
        in page.text.replace("&lt;", "<") and 'name="confirm" value="1"' in page.text
    assert 'href="/?os=apple"' in page.text and store.list_apps(conn, 1)
    r = web.client.post("/apps/7/unpublish")                 # форма старой страницы без подтверждения — тот же вопрос
    assert r.status_code == 200 and "Снять с публикации «VK»?" in r.text and store.list_apps(conn, 1)
    r = web.client.approve("/apps/7/unpublish", page=page.text, follow_redirects=False)
    assert r.headers["location"] == "/?os=apple"
    assert store.list_apps(conn, 1) == [] and not (root / "7-1.0").exists()


def test_publish_returns_to_list_with_search_and_sort(web, conn, clock):
    # публикуют подряд несколько приложений из «Покупок» или «Удалённых»: поиск, фильтр и сортировка остаются
    store.upsert_purchases(conn, 1, [{"id": 7, "bundleId": "com.vk.vkclient", "name": "VK"}], clock.iso())
    page = web.client.get("/history", params={"q": "vk", "sort": "date", "dir": "asc"}).text
    assert 'name="back" value="/history?q=vk&amp;sort=date&amp;dir=asc"' in page
    r = web.client.post("/apps/7/publish", data={"back": "/history?q=vk&sort=date&dir=asc"}, follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == "/history?q=vk&sort=date&dir=asc"
    for back in ("", "//evil.example/x", "https://evil.example/"):
        r = web.client.post("/apps/7/publish", data={"back": back}, follow_redirects=False)
        assert r.headers["location"] == "/?os=apple", back


def test_api_status(web, conn, cfg, clock):
    seed_app(conn, cfg, clock)
    set_session(conn, 1, "ok")
    assert web.client.get("/api/status").json() == {"busy": True, "session": "ok", "apps": {"123": "queued"}}


def test_api_status_when_apple_id_removed_mid_request(web, conn, monkeypatch):
    # Apple ID удалили между проверкой входа и ответом: опрос получает «не занят» (страница перезагрузится), а не 500
    set_session(conn, 1, "ok")
    real = store.has_active_jobs

    def removed_first(c, aid):
        c.execute("DELETE FROM accounts WHERE id=?", (aid,))
        return real(c, aid)

    monkeypatch.setattr(store, "has_active_jobs", removed_first)
    assert web.client.get("/api/status").json()["busy"] is False


def test_history_shows_failed_refresh(web, conn, clock):
    set_session(conn, 1, "ok")
    store.enqueue_once(conn, 1, "refresh_history", None, clock.iso())
    job = store.take_job(conn)
    store.finish_job(conn, job["id"], "error", clock.iso(),
                     "ipatool: purchase history update response returned DAAP status 500")
    r = web.client.get("/history")
    assert "не удалось обновить" in r.text and "DAAP status 500" in r.text


def test_history_refreshing_only_for_refresh_jobs(web, conn, cfg, clock):
    seed_app(conn, cfg, clock)  # задание publish в очереди
    set_session(conn, 1, "ok")
    assert "обновляется" not in web.client.get("/history").text
    store.enqueue_once(conn, 1, "refresh_history", None, clock.iso())
    assert "обновляется" in web.client.get("/history").text


@pytest.mark.parametrize("ref, app_id", [
    ("492224193", 492224193),
    ("  id492224193 ", 492224193),
    ("https://apps.apple.com/ru/app/сбербанк-онлайн/id492224193", 492224193),
    ("https://apps.apple.com/ru/app/x/id492224193?l=en-GB", 492224193),
    ("", None), ("сбербанк", None), ("https://example.com/app", None), ("12", None),
])
def test_parse_app_id(ref, app_id):
    assert parse_app_id(ref) == app_id


def test_add_by_link_publishes(web, conn):
    r = web.client.post("/blocked/add", data={"ref": "https://apps.apple.com/ru/app/x/id492224193"},
                        follow_redirects=False)
    assert r.status_code == 303
    assert [a.app_id for a in store.list_apps(conn, 1)] == [492224193]
    assert conn.execute("SELECT COUNT(*) FROM jobs WHERE kind='publish'").fetchone()[0] == 1


def test_add_by_bad_link_explains(web, conn):
    r = web.client.post("/blocked/add", data={"ref": "сбербанк"})
    assert r.status_code == 400 and "ссылку App Store или ID" in r.text and store.list_apps(conn, 1) == []


def test_refresh_also_checks_removed_and_marks_them(web, conn, clock):
    web.client.post("/history/refresh")
    assert sorted(r["kind"] for r in conn.execute("SELECT kind FROM jobs WHERE status='queued'")) == \
        ["check_removed", "refresh_history"]
    store.add_known(conn, 1, 492224193, "СберБанк Онлайн", "license")
    r = web.client.get("/history", params={"q": "сбер"})
    assert "СберБанк Онлайн" in r.text and "удалено из App Store" in r.text


def test_history_says_when_only_catalog_check_runs(web, conn, clock):
    set_session(conn, 1, "ok")
    store.enqueue_once(conn, 1, "check_removed", None, clock.iso())
    assert "Проверяю справочник удалённых" in web.client.get("/history").text


def test_history_search_uses_catalog_aliases(web, conn, monkeypatch):  # «vk», «max» латиницей
    from appshelf import removed
    monkeypatch.setattr(removed, "load", lambda: [{"id": 564177498, "name": "ВКонтакте", "aliases": ["vk", "вк"]},
                                                  {"id": 6739530834, "name": "МАКС", "aliases": ["max", "макс"]}])
    store.add_known(conn, 1, 564177498, "ВКонтакте", "license")
    store.add_known(conn, 1, 6739530834, "МАКС", "license")
    assert "ВКонтакте" in web.client.get("/history", params={"q": "vk"}).text
    r = web.client.get("/history", params={"q": "MAX"})
    assert "МАКС" in r.text and "ВКонтакте" not in r.text


def test_history_search_finds_downloaded_clone_by_catalog_brand(web, conn, monkeypatch):
    """Клон банка после скачивания называется по IPA («DriveFlow»), а бренд — в названии справочника."""
    from appshelf import removed
    monkeypatch.setattr(removed, "load", lambda: [{"id": 1640000001, "name": "Банк Зенит (DriveFlow)"}])
    store.add_known(conn, 1, 1640000001, "Банк Зенит (DriveFlow)", "license")
    store.fill_names(conn, 1, 1640000001, "DriveFlow", "com.example.driveflow")
    assert "DriveFlow" in names_in(web.client.get("/history", params={"q": "Зенит"}).text)


def names_in(html: str) -> list[str]:
    return re.findall(r"<b>([^<]*)</b>", html)


def test_catalog_sorted_alphabetically(web, conn, cfg, clock):
    for app_id, name in ((1, "Яндекс"), (2, "альфа"), (3, "VK")):
        seed_app(conn, cfg, clock, app_id=app_id, name=name, bundle_id=f"b{app_id}")
    assert names_in(web.client.get("/").text) == ["VK", "альфа", "Яндекс"]


def test_history_sorts_and_shows_version(web, conn, clock):
    store.upsert_purchases(conn, 1, [
        {"id": 1, "bundleId": "b.one", "name": "Бета", "version": "2.10", "purchaseDate": "2020-01-01T00:00:00Z"},
        {"id": 2, "bundleId": "a.two", "name": "Альфа", "version": "2.9", "purchaseDate": "2024-01-01T00:00:00Z"},
        {"id": 3, "bundleId": "c.three", "name": "Гамма", "version": "10.0", "purchaseDate": "2022-01-01T00:00:00Z"}],
        clock.iso())
    assert names_in(web.client.get("/history").text) == ["Альфа", "Бета", "Гамма"]
    assert names_in(web.client.get("/history", params={"sort": "date"}).text) == ["Альфа", "Гамма", "Бета"]
    assert names_in(web.client.get("/history", params={"sort": "version"}).text) == ["Гамма", "Бета", "Альфа"]
    assert names_in(web.client.get("/history", params={"sort": "name", "dir": "desc"}).text) == \
        ["Гамма", "Бета", "Альфа"]
    assert "2.10" in web.client.get("/history").text


def test_blocked_page_marks_apps_missing_from_account(web, conn, clock, monkeypatch):
    from appshelf import removed
    monkeypatch.setattr(removed, "load", lambda: [{"id": 1, "name": "СберБанк Онлайн"}, {"id": 2, "name": "ВТБ Онлайн"},
                                                  {"id": 3, "name": "Альфа-Банк"}])
    store.add_known(conn, 1, 1, "СберБанк Онлайн", "license")
    store.mark_no_license(conn, 1, 2, clock.iso())
    r = web.client.get("/blocked")
    assert r.status_code == 200
    assert "Есть в аккаунте · 1" in r.text and "Нет в аккаунте · 1" in r.text and "Не проверено · 1" in r.text
    assert "Все · 3" in r.text and "Ошибка проверки" not in r.text
    # по умолчанию — что есть в аккаунте; остальное — своим фильтром, состояние — меткой, без серых строк
    assert "/apps/1/publish" in r.text and "ВТБ Онлайн" not in r.text and 'row inactive' not in r.text
    r = web.client.get("/blocked", params={"status": "missing"})
    assert "ВТБ Онлайн" in r.text and "СберБанк Онлайн</b>" not in r.text
    r = web.client.get("/blocked", params={"status": "all", "q": "альфа"})
    assert "Альфа-Банк" in r.text and "ВТБ Онлайн" not in r.text and 'name="status" value="all"' in r.text
    assert '<span class="tag state-unknown">не проверено' in r.text   # во «Все» состояние — меткой у строки


def test_blocked_page_without_owned_apps_shows_everything(web, monkeypatch):
    from appshelf import removed
    monkeypatch.setattr(removed, "load", lambda: [{"id": 1, "name": "СберБанк Онлайн"}])
    text = web.client.get("/blocked").text
    assert "Есть в аккаунте · 0" in text and 'class="on" aria-current="true">Все · 1' in text and "СберБанк Онлайн" in text


def test_history_and_removed_show_when_version_was_checked(web, conn, monkeypatch):
    from appshelf import removed
    monkeypatch.setattr(removed, "load", lambda: [{"id": 492224193, "name": "СберБанк Онлайн"}])
    store.add_known(conn, 1, 492224193, "СберБанк Онлайн", "license")
    store.set_purchase_version(conn, 1, 492224193, "2.0", "2026-10-21T03:00:00+00:00")
    for page in ("/history", "/blocked"):
        assert "2.0 · проверено 21.10" in web.client.get(page).text, page


CATALOG_SBER = [{"id": 492224193, "name": "СберБанк Онлайн"}]


def test_link_to_catalog_app_without_license_is_not_owned(web, conn, monkeypatch):
    from appshelf import removed
    monkeypatch.setattr(removed, "load", lambda: CATALOG_SBER)
    web.client.post("/blocked/add", data={"ref": "id492224193"})
    text = web.client.get("/blocked").text
    assert "Есть в аккаунте · 0" in text and "Не проверено · 1" in text
    assert "<b>СберБанк Онлайн</b>" in text and "App Store 492224193" not in text   # имя — из справочника
    assert "по ссылке, не подтверждено" in web.client.get("/history").text
    set_session(conn, 1, "ok")
    web.tool.errors["download"] = LicenseNotFound("license_not_found", "no license")
    web.app.state.worker.tick()
    assert store.list_apps(conn, 1)[0].status == "nolicense"                  # повторять бесполезно
    text = web.client.get("/blocked").text
    assert "Есть в аккаунте · 0" in text and "Нет в аккаунте · 1" in text and "state-missing" in text
    web.client.approve("/apps/492224193/unpublish")
    assert store.list_purchases(conn, 1) == []                                # ложной покупки в «Истории» нет


def test_link_confirmed_by_download_is_owned(web, conn, monkeypatch, tmp_path):
    from appshelf import removed
    monkeypatch.setattr(removed, "load", lambda: CATALOG_SBER)
    web.client.post("/blocked/add", data={"ref": "492224193"})
    set_session(conn, 1, "ok")
    web.tool.ipas[492224193] = make_ipa(tmp_path / "s.ipa", item_id=492224193)
    web.app.state.worker.tick()
    assert [r["source"] for r in store.list_purchases(conn, 1)] == ["license"]
    assert "Есть в аккаунте · 1" in web.client.get("/blocked").text


def test_download_clears_earlier_no_license_mark(web, conn, clock, monkeypatch, tmp_path):
    # проверка справочника когда-то сочла «нет лицензии» (в т. ч. ложный 2042), а Apple отдал IPA — есть в аккаунте
    from appshelf import removed
    monkeypatch.setattr(removed, "load", lambda: CATALOG_SBER)
    store.mark_no_license(conn, 1, 492224193, clock.iso())
    web.client.post("/blocked/add", data={"ref": "492224193"})
    set_session(conn, 1, "ok")
    web.tool.ipas[492224193] = make_ipa(tmp_path / "s.ipa", item_id=492224193)
    web.app.state.worker.tick()
    assert store.no_license_ids(conn, 1) == set()
    assert "Есть в аккаунте · 1" in web.client.get("/blocked").text


@pytest.mark.parametrize("catalog_row", [False, True])
def test_login_after_empty_history_does_not_reload_it(make_web, cfg, conn, clock, acct, catalog_row):
    wb = make_web(cfg, conn)
    tool = wb.tools.setdefault(acct.id, FakeTool())
    jobs.refresh_history(jobs.Env(cfg, lambda a: tool, now=clock.iso), conn, acct)   # DAAP пуст
    if catalog_row:                                                                   # удалённое нашёл справочник
        store.add_known(conn, 1, 492224193, "СберБанк Онлайн", "license")
    r = wb.client.post("/login", data={"email": "owner@example", "password": "pw"}, follow_redirects=False)
    assert r.status_code == 303 and conn.execute("SELECT COUNT(*) FROM jobs").fetchone()[0] == 0
    text = wb.client.get("/history").text
    assert "ещё не загружалась" not in text and f"обновлено <span class=\"date\">{clock.iso()[:16].replace('T', ' ')} UTC" in text
    assert ("СберБанк Онлайн" if catalog_row else "История загружена — покупок в ней нет") in text


def test_history_not_loaded_yet_says_so(web):
    text = web.client.get("/history").text
    assert "ещё не загружалась" in text and "покупок в ней нет" not in text


def test_theme_switch_sets_cookie(web):
    r = web.client.get("/theme", params={"set": "light"}, headers={"referer": "https://apps.example/history?q=x"},
                       follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == "/history?q=x" and "theme=light" in r.headers["set-cookie"]
    assert 'data-theme="light"' in web.client.get("/").text
    r = web.client.get("/theme", params={"set": "light"}, headers={"referer": "https://other.example/history?q=x"},
                       follow_redirects=False)
    assert r.headers["location"] == "/"  # путь со страницы чужого сайта у нас ничего не значит


def test_theme_switch_returns_without_referer(web):
    # Apache шлёт Referrer-Policy: no-referrer — браузер Referer не отправит, путь возврата — в ссылке
    page = web.client.get("/history", params={"q": "x", "sort": "date"}).text
    assert 'href="/settings"' in page
    assert '/theme?set=dark&amp;back=/settings' in web.client.get('/settings').text
    r = web.client.get("/theme", params={"set": "dark", "back": "/history?q=x&sort=date"}, follow_redirects=False)
    assert r.headers["location"] == "/history?q=x&sort=date"
    r = web.client.get("/theme", params={"set": "dark", "back": "https://evil.example/"}, follow_redirects=False)
    assert r.headers["location"] == "/"


def test_unpublish_refused_while_archive_unavailable(web, conn, cfg, clock):
    seed_app(conn, cfg, clock, versions=("1.0",))
    cfg.archive.rmdir()                                    # шара отвалилась: файлы остались бы без строк
    r = web.client.post("/apps/123/unpublish", data={"confirm": "1"})
    assert r.status_code == 503 and "снять с публикации сейчас нельзя" in r.text
    assert store.list_apps(conn, 1) and store.current_version(conn, 1, 123)


def test_settings_subpages_titles_and_shelf_menu(web, conn, clock):
    """Подстраницы «Настроек» подсвечивают «Настройки» и ведут назад; в меню «Полка» у каждой полки своё состояние."""
    make_account(conn, clock, email="work@example", user_id=1, session="expired")
    for path in ("/apple", "/admin", "/apple/add", "/fourpda/1/connect"):
        page = web.client.get(path).text
        assert '<a href="/settings" class="on" aria-current="true">' in page, path
        assert '<a class="back" href="/settings"' in page, path
    assert "<title>4PDA · appshelf</title>" in page
    page = web.client.get("/history").text
    assert "<title>Покупки · appshelf</title>" in page and "<h1>Покупки</h1>" in page
    assert '<a href="/history?account=1" class="on" aria-current="page">' in page and 'class="back"' not in page
    assert current_shelf(page) == "owner@example"
    assert '<span class="who">Иван Петров · owner</span>' in page       # у участника два Apple ID — с адресом
    assert ('<i class="dot expired"></i><span class="shelf">work@example<span class="meta err">вход истёк</span>'
            in page)
    assert '<a href="/apple">Аккаунты и полки…</a><a href="/apple/add">Добавить Apple ID</a>' in page
    page = web.client.get("/android").text
    assert '<div class="menu-heading">Общие</div>' in page and '<a href="/android/public"><span class="shelf">Публичная<' in page


def test_expired_banner_on_history_and_removed(web, conn):
    set_session(conn, 1, "expired")
    for path, back in (("/history", "%2Fhistory"), ("/blocked", "%2Fblocked")):
        text = web.client.get(path).text
        assert f'Вход в Apple ID owner@example истёк — <a href="/login?email=owner%40example&amp;next={back}">' in text
    assert '<a class="err" href="/login?email=owner%40example&amp;next=%2Fapple">вход истёк — войти заново</a>' in \
        web.client.get("/apple").text                      # в меню «Полка» — ссылка, на «Apple ID» баннера нет
    assert "задания ждут" not in web.client.get("/apple").text


def test_catalog_states_of_failed_downloads(web, conn, cfg, clock):
    seed_app(conn, cfg, clock, app_id=1, name="Работает", versions=("1.0",))
    store.set_app_status(conn, 1, 1, "ok", "ipatool: timeout")
    seed_app(conn, cfg, clock, app_id=2, name="Ошибка ID", bundle_id="b2")
    store.set_app_status(conn, 1, 2, "nolicense", "этого приложения нет в покупках Apple ID — проверьте ссылку или ID")
    text = web.client.get("/").text
    assert "не удалось обновить: ipatool: timeout" in text and "нет в покупках Apple ID" in text
    assert "/apps/1/retry" not in text and "/apps/2/retry" in text      # купили позже — можно повторить


def test_settings_turns_weekly_digest_off_and_on(web, conn):
    from appshelf import notify
    assert 'name="on" value="0"' in web.client.get("/settings").text      # по умолчанию включено
    assert web.client.post("/settings/digest", data={"user": "1", "on": "0"}).status_code == 200
    assert not notify.digest_enabled(conn, 1) and 'name="on" value="1"' in web.client.get("/settings").text
    assert web.client.post("/settings/digest", data={"user": "99", "on": "1"}).status_code == 404  # не вошёл здесь
    web.client.post("/settings/digest", data={"user": "1", "on": "1"})
    assert notify.digest_enabled(conn, 1)


def test_catalog_marks_versions_downloaded_this_week(web, conn, cfg, clock):
    seed_app(conn, cfg, clock, app_id=1, name="Новое", versions=("1.0", "1.1"))
    seed_app(conn, cfg, clock, app_id=2, name="Первая", bundle_id="b2", versions=("1.0",))
    text = web.client.get("/").text
    assert text.count("новая версия ·") == 1 and f"новая версия · {clock.iso()[8:10]}.{clock.iso()[5:7]}" in text
    clock.advance(8 * 86400)
    assert "новая версия" not in web.client.get("/").text


def test_reload_after_jobs_keeps_typed_text(web, conn, cfg, clock):
    seed_app(conn, cfg, clock)
    set_session(conn, 1, "ok")
    text = web.client.get("/blocked").text                 # пока идёт задание, страница опрашивает /api/status
    assert "/api/status" in text and "обновить страницу" in text and "i.value !== i.defaultValue" in text


def test_pwa_scripts_revalidate(web):
    """Скрипты страниц браузер сверяет при каждой загрузке: их свежесть не держится на ручном ?v= в base.html."""
    for path in ("/pwa/apk-transfers.js", "/pwa/device-profile.js"):
        r = web.client.get(path)
        assert r.status_code == 200 and r.headers.get("cache-control") == "no-cache", path


def test_selected_purchases_commit_only_after_review(web, conn, clock):
    store.upsert_purchases(conn, 1, [{"id": i, "name": f"App {i}"} for i in (12345, 12346, 12347)], clock.iso())
    page = web.client.get("/history?q=id12345")
    assert "App 12345" in page.text and "App 12346" not in page.text
    data = {"ids": ["12345", "12346"]}
    url = "/apps/batch?account=1"
    result = web.client.post(url, data=data)
    assert "App 12345" in result.text and "App 12347" not in result.text and not store.list_apps(conn, 1)
    for _ in range(2):
        web.client.post(url, data=dict(data, confirm="1"))
    assert sorted(x[0] for x in conn.execute("SELECT app_id FROM jobs WHERE kind='publish'")) == [12345, 12346]


def test_iphone_offers_compatible_saved_build_and_warns_about_ipad(web, conn, cfg, clock):
    seed_app(conn, cfg, clock, versions=("1.0", "2.0"))
    conn.execute("UPDATE versions SET device_family='ipad' WHERE role='current'")
    page = web.client.get("/", headers={"User-Agent": "iPhone"}).text
    assert "Только iPad" in page and "Для iPhone" in page
    assert "Установить 2.0" not in page and "Установить 1.0" in page
