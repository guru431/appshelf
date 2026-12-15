import base64
import io
import re

import pytest
import zxingcpp
from PIL import Image

from apk_factory import make_apk
from appshelf.android import db, fetch, pin
from appshelf.android.sources import Latest
from helpers import GUEST, HOST, make_account, sign_in

PKG = "ru.example.app"
URL = "https://bank.example/app.apk"
PIN = "482913"


def test_forget_guest_access_on_one_browser_and_skip_catalog_for_pin(anon, web, shelf, monkeypatch):
    second = web.new_browser()
    enter(anon, PIN)
    enter(second, PIN)
    assert "Забыть доступ на этом устройстве" in anon.get("/p").text
    assert anon.post("/p/forget", follow_redirects=False).status_code == 303
    assert anon.cookies.get(GUEST) is None and second.cookies.get(GUEST)

    def unexpected(*args):
        pytest.fail("PIN form should not query application versions")
    monkeypatch.setattr(db, "list_apps", unexpected)
    assert 'name="pin"' in anon.get("/p").text
    assert anon.post("/p", data={"pin": "000000"}).status_code == 401


def test_public_qr_decodes_to_current_apk_link(web, anon, cfg, conn, shelf, tmp_path):
    link = fetch.app_url(cfg, shelf, PKG)
    qr_path = link + "/qr.png"
    assert qr_path in web.client.get("/android/public").text
    assert qr_path not in anon.get("/p").text
    enter(anon, PIN)
    assert qr_path in anon.get("/p").text
    response = anon.get(qr_path)
    assert response.status_code == 200 and response.headers["content-type"] == "image/png"
    image = Image.open(io.BytesIO(response.content))
    decoded = zxingcpp.read_barcode(image)
    assert decoded is not None and decoded.text == link
    redirect = anon.get(decoded.text, follow_redirects=False)
    current = db.current_version(conn, shelf.id, PKG)
    assert redirect.headers["location"] == fetch.file_url(cfg, shelf, current["dir"], fetch.apk_name(PKG, "1.0"))
    # QR постоянный: после обновления тот же адрес выдаёт новый APK.
    web.sources.apks[URL] = make_apk(tmp_path / "new.apk", version_code=2, version_name="2.0")
    web.sources._latest[URL] = Latest(None, "v2", True)
    web.client.post(f"/android/public/apps/{PKG}/check")
    fetch.run_job(web.app.state.w.env, conn, db.take_job(conn))
    assert anon.get(qr_path).content == response.content
    assert anon.get(link, follow_redirects=False).headers["location"].endswith(f"/{PKG}-2.0.apk")
    web.client.post("/android/public/pin", data={"pin": "111111"})
    assert anon.get(qr_path).status_code == 404
    assert anon.get(link, follow_redirects=False).status_code == 404
    new_shelf = db.public_shelf(conn)
    assert anon.get(fetch.app_url(cfg, new_shelf, PKG) + "/qr.png").status_code == 200


def test_qr_unavailable_for_private_missing_and_rotating_shelves(web, anon, cfg, conn, clock, shelf):
    mine = db.ensure_shelf(conn, 1, clock.iso())
    db.put_app(conn, shelf.id, "ru.queued", "Ожидает", "upload", "", clock.iso())
    for token, package in ((mine.shelf, PKG), ("0" * 32, PKG), (shelf.shelf, "ru.missing"),
                           (shelf.shelf, "ru.queued"), (shelf.shelf[:-1], PKG)):
        assert anon.get(f"/apk/{token}/{package}.apk/qr.png").status_code == 404
    db.set_shelf_next(conn, shelf.id, "1" * 32)
    assert anon.get(fetch.app_url(cfg, shelf, PKG) + "/qr.png").status_code == 404


def test_version_links_and_qr_select_exact_build_within_shelf(web, anon, cfg, conn, clock, shelf, tmp_path):
    old = db.current_version(conn, shelf.id, PKG)
    assert web.client.approve(f"/android/public/apps/{PKG}/versions/{old['id']}/pin", page=web.client.get("/android/public").text,
                           follow_redirects=False).status_code == 303
    for code in (2, 3):
        web.sources.apks[URL] = make_apk(tmp_path / f"v{code}.apk", version_code=code, version_name=f"{code}.0")
        web.client.post("/android/public/add/link", data={"url": URL})
        fetch.run_job(web.app.state.w.env, conn, db.take_job(conn))
    link = fetch.app_url(cfg, shelf, PKG)
    selected = f"{link}?version={old['id']}"
    response = anon.get(f"{link}/qr.png?version={old['id']}")
    assert response.status_code == 200
    decoded = zxingcpp.read_barcode(Image.open(io.BytesIO(response.content)))
    assert decoded is not None and decoded.text == selected
    assert anon.get(selected, follow_redirects=False).headers["location"] == \
        fetch.file_url(cfg, shelf, old["dir"], fetch.apk_name(PKG, "1.0"))
    assert anon.get(link, follow_redirects=False).headers["location"].endswith(f"/{PKG}-3.0.apk")

    # A version ID from another shelf or a pending signature never grants access.
    web.client.post("/android/add/link", data={"url": URL})
    fetch.run_job(web.app.state.w.env, conn, db.take_job(conn))
    foreign = db.current_version(conn, db.shelf_for_user(conn, 1).id, PKG)
    web.sources.apks[URL] = make_apk(tmp_path / "pending.apk", version_code=4, cert=b"CERT-B")
    web.client.post("/android/public/add/link", data={"url": URL})
    fetch.run_job(web.app.state.w.env, conn, db.take_job(conn))
    pending = db.list_apps(conn, shelf.id)[0].pending
    for vid in (foreign["id"], pending["id"], -1, 999999, 1 << 100):
        for suffix in ("", "/qr.png"):
            assert anon.get(f"{link}{suffix}?version={vid}", follow_redirects=False).status_code == 404
    other = fetch.app_url(cfg, shelf, "ru.other")
    assert anon.get(f"{other}?version={old['id']}", follow_redirects=False).status_code == 404
    web.client.approve(f"/android/public/apps/{PKG}/versions/{old['id']}/unpin", page=web.client.get("/android/public").text)
    web.sources.apks[URL] = make_apk(tmp_path / "v5.apk", version_code=5)
    web.client.post("/android/public/add/link", data={"url": URL})
    fetch.run_job(web.app.state.w.env, conn, db.take_job(conn))
    assert anon.get(selected, follow_redirects=False).status_code == 404
    assert anon.get(f"{link}/qr.png?version={old['id']}").status_code == 404
    assert anon.get(link, follow_redirects=False).status_code == 302
    db.set_shelf_next(conn, shelf.id, "f" * 32)
    assert anon.get(selected, follow_redirects=False).status_code == 404


@pytest.fixture(autouse=True)
def fast_hash(monkeypatch):
    """Сто неверных PIN по 200 000 итераций — десятки секунд."""
    monkeypatch.setattr(pin, "ITERATIONS", 1000)


@pytest.fixture
def fewer_for_all(monkeypatch):
    monkeypatch.setattr(pin, "ALL_LIMIT", 3)


@pytest.fixture
def shelf(web, conn, tmp_path):
    """Владелец положил приложение на публичную полку и задал PIN."""
    web.sources.apks[URL] = make_apk(tmp_path / "a.apk", label="Банк")
    web.client.post("/android/public/add/link", data={"url": URL, "name": ""})
    fetch.run_job(web.app.state.w.env, conn, db.take_job(conn))
    web.client.post("/android/public/pin", data={"pin": PIN})
    return db.public_shelf(conn)


@pytest.fixture
def anon(web):
    """Браузер гостя: в панель никто не входил."""
    return web.new_browser()


def enter(client, value, ip="198.51.100.7"):
    """POST /p через Apache: адрес клиента — последний элемент X-Forwarded-For."""
    return client.post("/p", data={"pin": value}, headers={"X-Forwarded-For": ip}, follow_redirects=False)


def close_for_all(client):
    """Общий предел — в тестах страницы 3 (fewer_for_all): сто запросов через веб дольше секунды, счёт до 100 —
    в test_android_pin."""
    for i in range(pin.ALL_LIMIT):
        r = enter(client, "000000", ip=f"198.51.100.{i}")
    return r


def test_guest_without_pin_sees_only_form(shelf, anon):
    r = anon.get("/p")
    assert r.status_code == 200 and 'name="pin"' in r.text and 'inputmode="numeric"' in r.text
    assert "Скачать APK" not in r.text and shelf.shelf not in r.text
    assert "/admin" not in r.text and "/android" not in r.text and "Выйти" not in r.text
    assert 'href="/privacy?back=/p"' in r.text                                   # cookie гостя и счётчики — в политике


def test_guest_access_qr_holds_only_the_address(shelf, web, cfg):
    """QR в «Гостевом доступе» — камерой телефона мимо встроенного браузера мессенджера; PIN в нём нет."""
    page = web.client.get("/android/public").text
    data = re.search(r'src="data:image/png;base64,([^"]+)" alt="QR-код адреса для гостей"', page)[1]
    decoded = zxingcpp.read_barcode(Image.open(io.BytesIO(base64.b64decode(data))))
    assert decoded is not None and decoded.text == f"{cfg.public_base}/p"


def test_guest_form_advises_chrome_on_android(shelf, anon):
    advice = "Открывайте страницу в Chrome"
    android = anon.get("/p", headers={"User-Agent": "Mozilla/5.0 (Linux; Android 14; Pixel 8) Chrome/130.0"})
    desktop = anon.get("/p", headers={"User-Agent": "Mozilla/5.0 (Windows NT 10.0) Chrome/130.0"})
    assert advice in android.text and 'name="pin"' in android.text and advice not in desktop.text


def test_login_links_to_guest_page_only_when_pin_set(web, anon, conn, clock):
    """Гость, знающий только адрес сайта, попадает с «/» на вход — оттуда ссылка на /p, если полка открыта по PIN."""
    link = '<a href="/p">Открыть публичную полку по PIN-коду</a>'
    assert link not in anon.get("/login").text
    db.ensure_public_shelf(conn, clock.iso())
    assert link not in anon.get("/login").text                            # полка есть, PIN нет
    web.client.post("/android/public/pin", data={"pin": PIN})
    assert link in anon.get("/login").text
    assert link in web.client.get("/login").text
    assert link not in web.client.get("/apple/add").text                         # «Добавить Apple ID» — не гостю


def test_guest_right_pin_lists_apps_without_actions(shelf, anon):
    r = enter(anon, PIN)
    assert (r.status_code, r.headers["location"]) == (303, "/p")
    cookie = r.headers["set-cookie"].lower()
    assert cookie.startswith(f"{GUEST.lower()}=") and "httponly" in cookie and "secure" in cookie
    assert "samesite=lax" in cookie and f"max-age={pin.GUEST_DAYS * 86400}" in cookie
    page = anon.get("/p").text
    assert "Банк" in page and "Скачать APK" in page and f"/d/{shelf.shelf}/{PKG}-1/{PKG}-1.0.apk" in page
    assert re.findall(r'<form method="post" action="([^"]+)"', page) == ["/p/forget"]
    assert "Действия" not in page and "/admin" not in page and "/android" not in page
    assert "Установка неизвестных приложений" in page                          # подсказки по установке


def test_guest_cannot_reach_panel(shelf, anon):
    assert enter(anon, PIN).status_code == 303
    for path in ("/android", "/android/public", "/android/public/add", "/apple", "/", "/admin"):
        r = anon.get(path, follow_redirects=False)
        assert r.status_code == 303 and r.headers["location"].startswith("/login"), path
    assert anon.post("/android/public/pin/reopen").status_code == 401
    assert anon.get("/api/android/status", params={"public": 1}).status_code == 401


def test_not_configured_without_pin(web, anon, conn, clock):
    r = anon.get("/p")
    assert r.status_code == 200 and "не настроена" in r.text and 'name="pin"' not in r.text
    db.ensure_public_shelf(conn, clock.iso())                                   # полка есть, PIN нет
    assert "не настроена" in anon.get("/p").text
    assert "не настроена" in enter(anon, PIN).text
    assert conn.execute("SELECT COUNT(*) FROM pin_attempts").fetchone()[0] == 0
    assert "не настроена" in web.client.get("/p").text                          # и вошедшему участнику


def test_wrong_pin_counts_and_blocks_address(shelf, anon, conn):
    r = enter(anon, "000000")
    assert r.status_code == 401 and "Неверный PIN" in r.text and f"осталось попыток: {pin.IP_LIMIT - 1}" in r.text
    assert 'name="pin"' in r.text
    for _ in range(pin.IP_LIMIT - 1):
        r = enter(anon, "000000")
    assert r.status_code == 429 and "с этого адреса" in r.text and "60 мин" in r.text
    assert enter(anon, PIN).status_code == 429                           # и верный — в этот час нет
    forged = anon.post("/p", data={"pin": PIN}, headers={"X-Forwarded-For": "203.0.113.9, 198.51.100.7"},
                              follow_redirects=False)
    assert forged.status_code == 429                                             # подставленный слева адрес не помог
    r = enter(anon, "12a456", ip="192.0.2.1")
    assert r.status_code == 400 and "6 цифр" in r.text
    assert enter(anon, PIN, ip="203.0.113.9").status_code == 303          # другой клиент — свой счёт


def test_global_close_sends_one_mail(shelf, anon, web, make_web, cfg, conn, fewer_for_all):
    r = close_for_all(anon)
    assert r.status_code == 429 and "временно закрыт" in r.text
    assert enter(anon, PIN, ip="203.0.113.9").status_code == 429
    mails = [(s, b) for s, b in web.sent if "PIN" in s]
    assert len(mails) == 1 and PIN not in mails[0][1] and "/android/public" in mails[0][1]
    # The PIN lock also survives a new server instance.
    page = make_web(cfg, conn).client.get("/p").text
    assert "временно закрыт" in page and 'name="pin"' not in page


def test_guest_cookie_survives_global_close_but_not_pin_change(shelf, anon, web, fewer_for_all):
    assert enter(anon, PIN).status_code == 303
    close_for_all(web.new_browser())                                   # чужие браузеры закрыли ввод
    assert "Скачать APK" in anon.get("/p").text                           # гость с cookie — видит
    value = anon.cookies.get(GUEST)
    forged = web.new_browser()
    forged.cookies.set(GUEST, value[:-1] + ("0" if value[-1] != "0" else "1"), domain=HOST)
    assert "Скачать APK" not in forged.get("/p").text
    web.client.post("/android/public/pin", data={"pin": "111111"})               # смена PIN — эпоха +1
    page = anon.get("/p").text
    assert "Скачать APK" not in page and 'name="pin"' in page                    # и ввод снова открыт


def test_signed_in_member_sees_guest_list_without_pin(shelf, web, cfg, conn, clock):
    petr = make_account(conn, clock, email="petr@example", role="member", legacy=False)
    member = web.new_browser()
    sign_in(member, cfg, conn, clock, petr.user_id)
    page = member.get("/p").text
    assert "Скачать APK" in page and 'name="pin"' not in page


def test_cross_site_post_to_p_rejected(shelf, anon, conn):
    r = anon.post("/p", data={"pin": PIN}, headers={"Origin": "https://evil.example"})
    assert r.status_code == 403 and GUEST not in anon.cookies
    assert conn.execute("SELECT COUNT(*) FROM pin_attempts").fetchone()[0] == 0


def test_guest_manifest_and_filtered_link_survive_pin(anon, shelf):
    target = "/p?q=no-match&filter=all&source=link"
    assert "/pwa/public.webmanifest" in anon.get(target).text
    manifest = anon.get("/pwa/public.webmanifest").json()
    assert manifest["id"] == manifest["start_url"] == "/p"
    assert anon.get("/pwa/manifest.webmanifest").json()["start_url"] == "/"
    result = anon.post(target, data={"pin": PIN}, follow_redirects=False)
    assert result.headers["location"] == target
    assert "Нет совпадений" in anon.get(target).text
