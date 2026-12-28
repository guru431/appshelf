import io
import json
import re
import tempfile
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import pytest
from PIL import Image
from starlette.testclient import TestClient

from apk_factory import cert_sha, make_apk
from appshelf import ipa, jobs, people
from appshelf.android import db, fdroid_index, fetch, net, rustore
from appshelf.android.search import Option
from appshelf.config import GB
from appshelf.android.sources import Latest
from appshelf.web.app import create_app
from helpers import HOST, make_account

UA_ANDROID = "Mozilla/5.0 (Linux; Android 14; Pixel 8) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/130.0 Mobile"
UA_IPHONE = "Mozilla/5.0 (iPhone; CPU iPhone OS 18_0 like Mac OS X) AppleWebKit/605.1.15 Mobile/15E148 Safari/604.1"
UA_DESKTOP = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/130.0"
PKG = "ru.example.app"
URL = "https://bank.example/app.apk"


def work(web, conn):
    """Обработчик берёт одно Android-задание и выполняет его."""
    job = db.take_job(conn)
    assert job is not None
    fetch.run_job(web.app.state.w.env, conn, job)


def shelf(conn):
    return db.shelf_for_user(conn, 1)


def search_results(web, query):
    response = web.client.get("/android/search", params={"q": query})
    assert response.status_code == 200 and response.headers["content-type"].startswith("text/event-stream")
    messages = [json.loads(line[6:]) for line in response.text.splitlines() if line.startswith("data: ")]
    return next(m["html"] for m in reversed(messages) if "html" in m)


def add_link(web, conn, tmp_path, url=URL, **apk):
    web.sources.apks[url] = make_apk(tmp_path / f"{len(web.sources.apks)}.apk", **apk)
    assert web.client.post("/android/add/link", data={"url": url, "name": ""},
                           follow_redirects=False).status_code == 303
    work(web, conn)


def test_multipart_does_not_recreate_deleted_person(web, conn, cfg, tmp_path):
    path = make_apk(tmp_path / "deleted.apk")

    def body():
        with web.app.state.w.conn() as current:
            current.execute("DELETE FROM users WHERE id=1")
        yield (b'--boundary\r\nContent-Disposition: form-data; name="file"; filename="app.apk"\r\n'
               b'Content-Type: application/octet-stream\r\n\r\n' + path.read_bytes() + b'\r\n--boundary--\r\n')

    result = web.client.post("/android/add/upload?person=1", content=body(),
                             headers={"Content-Type": "multipart/form-data; boundary=boundary"},
                             follow_redirects=False)
    assert result.status_code == 404
    assert db.shelf_for_user(conn, 1) is None
    assert conn.execute("SELECT COUNT(*) FROM android_jobs").fetchone()[0] == 0
    assert not list((cfg.tmp_dir / "web").glob("up-*.apk"))


@pytest.mark.parametrize("status", ["queued", "running"])
def test_change_source_refuses_active_job(web, conn, tmp_path, status):
    add_link(web, conn, tmp_path)
    web.client.post(f"/android/apps/{PKG}/check")
    conn.execute("UPDATE android_jobs SET status=? WHERE status='queued'", (status,))
    result = web.client.post(f"/android/apps/{PKG}/source", data={"source": "rustore"}, follow_redirects=False)
    assert result.status_code == 409
    row = db.get_app(conn, shelf(conn).id, PKG)
    assert (row["source"], row["source_ref"]) == ("link", URL)


def test_default_section():
    from appshelf.web.android import default_section
    assert default_section(UA_ANDROID, "apple", None) == "android"
    assert default_section(UA_IPHONE, "android", None) == "apple"
    assert default_section(UA_DESKTOP, "android", None) == "android"
    assert default_section(UA_DESKTOP, None, None) == "apple"
    assert default_section(UA_ANDROID, None, "apple") == "apple"
    assert default_section(UA_IPHONE, None, "android") == "android"


def test_android_phone_opens_android_section(web):
    r = web.client.get("/", headers={"User-Agent": UA_ANDROID}, follow_redirects=False)
    assert (r.status_code, r.headers["location"]) == (303, "/android")
    r = web.client.get("/android", headers={"User-Agent": UA_ANDROID})
    assert r.status_code == 200 and "Добавьте приложение" in r.text
    assert r.cookies.get("appshelf_os") == "android"


def test_iphone_stays_on_apple_and_desktop_follows_cookie(web):
    web.client.get("/android", headers={"User-Agent": UA_DESKTOP})          # открыт последним — Android
    assert web.client.get("/", headers={"User-Agent": UA_IPHONE}, follow_redirects=False).status_code == 200
    r = web.client.get("/", headers={"User-Agent": UA_DESKTOP}, follow_redirects=False)
    assert (r.status_code, r.headers["location"]) == (303, "/android")
    web.client.get("/?os=apple", headers={"User-Agent": UA_DESKTOP})
    assert web.client.get("/", headers={"User-Agent": UA_DESKTOP}, follow_redirects=False).status_code == 200


def test_explicit_apple_on_android_phone_shows_apple(web):
    r = web.client.get("/?os=apple", headers={"User-Agent": UA_ANDROID}, follow_redirects=False)
    assert r.status_code == 200 and "Каталог пуст" in r.text
    assert r.cookies.get("appshelf_os") == "apple"
    assert 'href="/android?person=1"' in r.text and 'href="/?os=apple&amp;account=1"' in r.text      # переключатель Apple/Android


def test_add_from_rustore_search_and_install_link(web, conn, tmp_path):
    web.sources.found = [rustore.StoreApp(1, PKG, "Пример Банк", "", 1, "", 0, "", 0),
                         rustore.StoreApp(2, "ru.paid", "Платное", "", 1, "", 199, "", 0)]
    html = search_results(web, "сбер")
    assert "Пример Банк" in html and "платное — недоступно" in html and ("search", "сбер") in web.sources.calls
    web.sources.apks[PKG] = make_apk(tmp_path / "a.apk", min_sdk=26)
    r = web.client.post("/android/add/rustore", data={"package": PKG, "name": "Пример Банк"}, follow_redirects=False)
    assert (r.status_code, r.headers["location"]) == (303, "/android")
    app = db.get_app(conn, shelf(conn).id, PKG)
    assert (app["name"], app["source"], app["status"]) == ("Пример Банк", "rustore", "queued")
    page = web.client.get("/android").text
    assert "в очереди · задания Apple и Android" in page and "В очереди —" not in page  # причина без повтора
    work(web, conn)
    page = web.client.get("/android").text
    assert f"https://apps.example/d/{shelf(conn).shelf}/{PKG}-1/{PKG}-1.0.apk" in page
    assert "Android 8+" in page and "RuStore" in page and cert_sha(b"CERT-A")[:4] in page
    assert "на полке" in search_results(web, "сбер")
    web.client.post("/android/add/rustore", data={"package": PKG, "name": "x"})                  # уже на полке
    assert conn.execute("SELECT COUNT(*) FROM android_jobs").fetchone()[0] == 1


def test_search_page_returns_before_sources_are_queried(web):
    page = web.client.get("/android/add", params={"q": "Example"})
    assert page.status_code == 200
    assert ("search", "Example") not in web.sources.calls


def test_search_stream_reports_unexpected_failure_and_keeps_partial_results(web, monkeypatch):
    from appshelf.android.search import Option, Results, Update

    def interrupted(*args, **kw):
        yield Update("status", "rustore", "running", "backapi.rustore.ru")
        yield Update("results", result=Results((Option("rustore", PKG, PKG, "Example"),), ()))
        raise RuntimeError("simulated interrupted search")

    monkeypatch.setattr(web.sources, "search_events", interrupted)
    response = web.client.get("/android/search", params={"q": "Example"})
    assert "event: results" in response.text and PKG in response.text
    assert "event: failed" in response.text and "simulated interrupted search" not in response.text


def test_search_remembers_the_package_of_a_failed_bundle_job(web, conn, clock, monkeypatch):
    from appshelf.android.search import Results, Update
    sid = db.ensure_shelf(conn, 1, clock.iso()).id
    jid = db.enqueue(conn, sid, "add", clock.iso(), payload={"source": "apkpure", "ref": PKG})
    db.finish_job(conn, jid, "error", clock.iso(), "набором файлов — из браузера не ставится")
    seen = []

    def search(query, **kwargs):
        seen.append(kwargs["split_packages"])
        yield Update("done", result=Results((), ()))

    monkeypatch.setattr(web.sources, "search_events", search)
    web.client.get("/android/search", params={"q": PKG})
    assert seen == [{PKG}]


def test_add_rustore_rejects_bad_package(web, conn):
    assert web.client.post("/android/add/rustore", data={"package": "../x", "name": ""}).status_code == 400
    assert web.client.post("/android/add/rustore", data={"package": "ru.example\n", "name": ""}).status_code == 400
    assert conn.execute("SELECT COUNT(*) FROM android_jobs").fetchone()[0] == 0


@pytest.mark.parametrize("source, label", [("fdroid_archive", "Архив F-Droid"), ("izzy", "IzzyOnDroid")])
def test_search_selects_exact_archive_version_and_github(web, conn, tmp_path, source, label):
    from appshelf.android.search import Option
    ref = PKG + "@7"
    web.sources.found = [Option(source, PKG, PKG, "Telegram FOSS", "7.0",
                                versions=(("7.0", ref),)),
                         Option("github", "example/android", "", "Happ", "v4")]
    html = search_results(web, "telegram")
    assert label in html and ref in html and "GitHub" in html
    web.sources.apks[ref] = make_apk(tmp_path / "archive.apk", version_code=7, version_name="7.0")
    r = web.client.post("/android/add/source", data={"source": source, "ref": ref,
                                                    "package": PKG, "name": "Telegram FOSS"}, follow_redirects=False)
    assert r.status_code == 303
    work(web, conn)
    app = db.get_app(conn, shelf(conn).id, PKG)
    assert (app["source"], app["source_ref"]) == (source, ref)
    assert db.current_version(conn, shelf(conn).id, PKG)["version_code"] == 7
    web.sources.apks["example/android"] = make_apk(tmp_path / "github.apk", package="com.example.happ")
    web.client.post("/android/add/source", data={"source": "github", "ref": "example/android", "name": "Happ"})
    work(web, conn)
    assert db.get_app(conn, shelf(conn).id, "com.example.happ")["source"] == "github"


def test_search_selection_validates_source_ref_and_package(web, conn):
    for source, ref, package in (("fdroid_archive", PKG + "@1", "com.other.app"),
                                 ("izzy", PKG + "@1", "com.other.app"),
                                 ("github", "https://127.0.0.1/private", ""),
                                 ("link", "https://127.0.0.1/app.apk", ""),
                                 ("rustore", "../x", "../x")):
        r = web.client.post("/android/add/source", data={"source": source, "ref": ref, "package": package})
        assert r.status_code == 400
    assert conn.execute("SELECT COUNT(*) FROM android_jobs").fetchone()[0] == 0


def test_add_link_rejects_http_and_private(web, conn):
    for url in ("http://bank.example/x.apk", "https://10.0.0.1/x.apk", "https://[::1]/x.apk", "не ссылка"):
        r = web.client.post("/android/add/link", data={"url": url, "name": ""})
        assert r.status_code == 400 and url in r.text, url
    assert conn.execute("SELECT COUNT(*) FROM android_jobs").fetchone()[0] == 0


def test_add_link_names_card_after_download(web, conn, tmp_path):
    add_link(web, conn, tmp_path, label="Банк по ссылке")
    page = web.client.get("/android").text
    assert "Банк по ссылке" in page and "сайт" in page


def test_add_link_names_card_from_resources(web, conn, tmp_path, cfg):
    """Название ссылкой на ресурс и сокращённые пути ресурсов (Aurora Store из F-Droid): карточка — с названием и
    иконкой из resources.arsc, а не с именем пакета и заглушкой."""
    from test_apk import ICON, LABEL, SHORT_FILES, SHORT_RES
    add_link(web, conn, tmp_path, label=f"@{LABEL:#x}", icon_ref=ICON, resources=SHORT_RES, files=SHORT_FILES)
    assert db.get_app(conn, shelf(conn).id, PKG)["name"] == "Aurora Store"
    icon = (fetch.shelf_root(cfg, shelf(conn)) / f"{PKG}-1" / "icon.png").read_bytes()
    assert Image.open(io.BytesIO(icon)).size == (192, 192)


def test_add_link_stores_adaptive_icon_from_apk(web, conn, tmp_path, cfg):
    from test_apk import adaptive_apk
    web.sources.apks[URL] = adaptive_apk(tmp_path)
    result = web.client.post("/android/add/link", data={"url": URL}, follow_redirects=False)
    assert result.status_code == 303
    work(web, conn)
    current = db.current_version(conn, shelf(conn).id, PKG)
    icon = fetch.shelf_root(cfg, shelf(conn)) / current["dir"] / "icon.png"
    assert Image.open(icon).getpixel((96, 96)) == (41, 193, 225, 255)


def test_store_page_card_named_from_resources(web, conn, tmp_path):
    """Карточку по странице F-Droid панель заводит до скачивания с именем пакета (F-Droid названия не даёт) — название
    приходит из resources.arsc скачанного APK (Fennec с F-Droid)."""
    from test_apk import ICON, LABEL, SHORT_FILES, SHORT_RES
    web.sources.apks[PKG] = make_apk(tmp_path / "a.apk", label=f"@{LABEL:#x}", icon_ref=ICON, resources=SHORT_RES,
                                     files=SHORT_FILES)
    web.client.post("/android/add/link", data={"url": f"https://f-droid.org/packages/{PKG}/", "name": ""})
    assert db.get_app(conn, shelf(conn).id, PKG)["name"] == PKG
    work(web, conn)
    assert db.get_app(conn, shelf(conn).id, PKG)["name"] == "Aurora Store"


def test_add_link_routes_store_pages(web, conn):
    def post(url, name=""):
        return web.client.post("/android/add/link", data={"url": url, "name": name}, follow_redirects=False)

    assert post("https://f-droid.org/en/packages/org.videolan.vlc/").status_code == 303
    app = db.get_app(conn, shelf(conn).id, "org.videolan.vlc")
    assert (app["source"], app["source_ref"], app["status"]) == ("fdroid", "org.videolan.vlc", "queued")
    assert post("https://appgallery.huawei.com/app/C102312137", "ВТБ").status_code == 303   # пакет узнает обработчик
    assert post("https://www.rustore.ru/catalog/app/ru.sberbankmobile").status_code == 303
    jobs = [(j["kind"], j["package"], json.loads(j["payload"])) for j in conn.execute(
        "SELECT kind, package, payload FROM android_jobs ORDER BY id")]
    assert [(k, p, d["source"], d["ref"]) for k, p, d in jobs] == [
        ("add", "org.videolan.vlc", "fdroid", "org.videolan.vlc"), ("add", "", "appgallery", "C102312137"),
        ("add", "ru.sberbankmobile", "rustore", "ru.sberbankmobile")]
    assert jobs[1][2]["name"] == "ВТБ"
    post("https://f-droid.org/packages/org.videolan.vlc/")                               # уже на полке
    assert conn.execute("SELECT COUNT(*) FROM android_jobs").fetchone()[0] == 3
    r = post("https://f-droid.org/packages/nodots/")
    assert r.status_code == 400 and "не похоже на страницу приложения" in r.text


def test_add_link_apkpure_passes_ack_without_card(web, conn):
    for ack in ({"ack": "1"}, {}):
        r = web.client.post("/android/add/link", data={"url": "https://apkpure.com/k-9-mail/com.fsck.k9", "name": "",
                                                       **ack}, follow_redirects=False)
        assert r.status_code == 303
    jobs = [(j["package"], json.loads(j["payload"])) for j in conn.execute("SELECT * FROM android_jobs ORDER BY id")]
    assert jobs == [("", {"source": "apkpure", "ref": "com.fsck.k9", "name": "", "ack": True}),
                    ("", {"source": "apkpure", "ref": "com.fsck.k9", "name": "", "ack": False})]
    assert db.shelf_for_user(conn, 1) is not None and db.list_apps(conn, shelf(conn).id) == []


def test_apkpure_risk_box_only_for_apkpure_link_and_small_size(web):
    from appshelf.web.common import TEMPLATES
    assert "data-link-apkpure hidden" not in web.client.get("/android/add").text
    r = web.client.post("/android/add/link", data={"url": "http://downloads.apkpure.example/x.apk"})
    assert r.status_code == 400 and "data-link-apkpure hidden" not in r.text   # ошибка ссылки APKPure — галочка видна
    mb = TEMPLATES.env.filters["mb"]
    assert (mb(300_000), mb(1048576), mb(3 * 1048576 + 600_000)) == ("< 1", "1", "4")


def test_add_link_play_page_needs_connected_account(web, conn, clock, acct):
    r = web.client.post("/android/add/link", data={"url": "https://play.google.com/store/apps/details?id=com.fsck.k9"})
    assert r.status_code == 400 and "подключите Google-аккаунт к Google Play" in r.text
    gid = people.create_google(conn, acct.user_id, "sub-1", "owner@gmail.example", "Владелец", clock.iso())
    people.set_play(conn, gid, "ok", clock.iso())
    web.client.post("/android/add/link", data={"url": "https://play.google.com/store/apps/details?id=com.fsck.k9"})
    job = conn.execute("SELECT package, payload FROM android_jobs").fetchone()
    assert job["package"] == "com.fsck.k9" and json.loads(job["payload"]) == {
        "source": "play", "ref": "com.fsck.k9", "account": gid}


def test_change_source_to_store_page(web, conn, tmp_path):
    add_link(web, conn, tmp_path)
    r = web.client.post(f"/android/apps/{PKG}/source", data={"source": "link", "ref": f"https://apkpure.com/x/{PKG}"},
                        follow_redirects=False)
    assert r.status_code == 303
    assert db.get_app(conn, shelf(conn).id, PKG)["source"] == "link"
    queued = conn.execute("SELECT payload FROM android_jobs WHERE status='queued'").fetchone()
    assert json.loads(queued["payload"])["source_change"]["source"] == "apkpure"
    r = web.client.post(f"/android/apps/{PKG}/source",
                        data={"source": "link", "ref": "https://f-droid.org/packages/ru.other/"})
    assert r.status_code == 400 and "ru.other" in r.text
    r = web.client.post(f"/android/apps/{PKG}/source",
                        data={"source": "link", "ref": f"https://play.google.com/store/apps/details?id={PKG}"})
    assert r.status_code == 400
    assert db.get_app(conn, shelf(conn).id, PKG)["source"] == "link"


def test_card_shows_source_and_notices(web, conn, tmp_path):
    web.sources.signatures["ru.f"] = cert_sha(b"CERT-B")                      # в RuStore подписан иначе
    for package, url in (("ru.f", "https://f-droid.org/packages/ru.f/"), ("ru.p", "https://apkpure.com/p/ru.p")):
        web.sources.apks[package] = make_apk(tmp_path / f"{package}.apk", package=package)
        web.client.post("/android/add/link", data={"url": url, "name": "", "ack": "1"})
        work(web, conn)
    page = web.client.get("/android").text
    assert "F-Droid" in page and "APKPure" in page
    assert fetch.SIGNER_DIFFERS in page and "подпись не сверена" in page and "не удалось обновить" not in page
    for name in ("Сменить источник", "RuStore", "AppGallery", "F-Droid", "APKPure"):
        assert name in page, name
    assert 'name="ack"' in page and 'data-source-warning' in page
    r = web.client.post("/android/apps/ru.f/source", data={"source": "appgallery", "ref": ""}, follow_redirects=False)
    assert r.status_code == 303
    app = db.get_app(conn, shelf(conn).id, "ru.f")
    assert (app["source"], app["source_ref"]) == ("fdroid", "ru.f")
    assert conn.execute("SELECT kind FROM android_jobs WHERE status='queued'").fetchone()["kind"] == "check"


def test_upload_of_garbage_shows_error(web, conn, cfg):
    r = web.client.post("/android/add/upload", data={"name": "Мусор"}, files={"file": ("x.apk", b"garbage")},
                        follow_redirects=False)
    assert r.status_code == 303
    assert len(list((cfg.tmp_dir / "web").glob("up-*.apk"))) == 1
    work(web, conn)
    page = web.client.get("/android").text
    assert "Мусор" in page and "не APK" in page and not list((cfg.tmp_dir / "web").glob("up-*.apk"))
    job_id = conn.execute("SELECT id FROM android_jobs").fetchone()["id"]
    web.client.post(f"/android/jobs/{job_id}/dismiss")
    assert "не APK" not in web.client.get("/android").text


def test_unnamed_upload_job_shows_file_name(web, conn, clock):
    """Без «Названия» задание и его ошибка подписаны именем файла, а не «Свой файл»."""
    web.client.post("/android/add/upload", data={"name": ""}, files={"file": ("bank-2.1.apk", b"garbage")})
    work(web, conn)
    shelf = db.shelf_for_user(conn, 1)
    job = db.enqueue(conn, shelf.id, "upload", clock.iso(), payload={"path": "/nonexistent", "name": ""})
    conn.execute("INSERT INTO android_uploads (id, user_id, shelf_id, client_id, filename, size, fingerprint, "
                 "created_at, updated_at, job_id) VALUES (?, 1, ?, ?, 'wallet.apk', 1, ?, ?, ?, ?)",
                 ("a" * 32, shelf.id, "b" * 32, "c" * 64, clock.iso(), clock.iso(), job))
    page = web.client.get("/android").text
    assert "bank-2.1.apk" in page and "wallet.apk" in page and "Свой файл</b>" not in page


def test_upload_good_file_and_new_version(web, conn, tmp_path, clock):
    files = {"file": ("a.apk", make_apk(tmp_path / "a.apk").read_bytes())}
    web.client.post("/android/add/upload", data={"name": ""}, files=files)
    work(web, conn)
    assert "свой файл" in web.client.get("/android").text
    db.set_checked(conn, shelf(conn).id, PKG, clock.iso(), "same")
    clock.advance(60)
    files = {"file": ("b.apk", make_apk(tmp_path / "b.apk", version_code=2).read_bytes())}
    assert web.client.post(f"/android/apps/{PKG}/upload", files=files, follow_redirects=False).status_code == 303
    work(web, conn)
    view = db.list_apps(conn, shelf(conn).id)[0]
    assert (view.current["version_code"], view.previous["version_code"]) == (2, 1)
    assert (view.checked_at, view.check_result) == (clock.iso(), "updated")


def test_version_upload_loses_card_during_copy(web, conn, clock, cfg, monkeypatch):
    sid = db.ensure_shelf(conn, 1, clock.iso()).id
    db.put_app(conn, sid, PKG, "Пример", "upload", "", clock.iso())
    get_app = db.get_app

    def remove_after_read(c, shelf_id, package):
        row = get_app(c, shelf_id, package)
        c.execute("DELETE FROM android_apps WHERE shelf_id=? AND package=?", (shelf_id, package))
        monkeypatch.setattr(db, "get_app", get_app)
        return row

    monkeypatch.setattr(db, "get_app", remove_after_read)
    result = web.client.post(f"/android/apps/{PKG}/upload?person=1", files={"file": ("a.apk", b"x")})
    assert result.status_code == 404 and "больше не существует" in result.text
    assert db.take_job(conn) is None and not list((cfg.tmp_dir / "web").glob("up-*"))


def test_version_meta_shows_short_signer_in_full(web, conn, tmp_path):
    add_link(web, conn, tmp_path)
    signer = cert_sha(b"CERT-A")
    assert f"подпись {signer[:4]}…{signer[-4:]}" in web.client.get("/android").text
    for short in ("ABCD", "12345678"):
        conn.execute("UPDATE android_versions SET signer=?", (short,))
        page = web.client.get("/android").text
        assert f"подпись {short}" in page and f"подпись {short[:4]}…" not in page


def test_app_link_follows_current_version(web, conn, tmp_path, make_web, cfg):
    """«Скопировать ссылку» — постоянный адрес приложения: открывается без входа (как файлы /d/) и ведёт на текущую
    версию; другой токен, неизвестный пакет, приложение без версии — 404."""
    add_link(web, conn, tmp_path)
    s = shelf(conn)
    link = f"https://apps.example/apk/{s.shelf}/{PKG}.apk"
    assert f'data-copy="{link}"' in web.client.get("/android").text
    anon = make_web(cfg, conn).client
    r = anon.get(f"/apk/{s.shelf}/{PKG}.apk", follow_redirects=False)
    assert (r.status_code, r.headers["location"]) == (302, fetch.file_url(cfg, s, f"{PKG}-1", f"{PKG}-1.0.apk"))
    files = {"file": ("b.apk", make_apk(tmp_path / "b.apk", version_code=2, version_name="2.0").read_bytes())}
    web.client.post(f"/android/apps/{PKG}/upload", files=files)
    work(web, conn)
    r = anon.get(f"/apk/{s.shelf}/{PKG}.apk", follow_redirects=False)
    assert r.headers["location"] == fetch.file_url(cfg, s, f"{PKG}-2", f"{PKG}-2.0.apk")
    web.client.post("/android/add/rustore", data={"package": "ru.queued", "name": "В очереди"})
    for path in (f"/apk/{'0' * 32}/{PKG}.apk", f"/apk/{s.shelf}/ru.other.apk", f"/apk/{s.shelf}/ru.queued.apk",
                 f"/apk/{s.shelf}/{PKG}", f"/apk/{s.shelf[:-1]}/{PKG}.apk"):
        assert anon.get(path, follow_redirects=False).status_code == 404, path


def test_upload_too_big_and_empty(web, conn, cfg, monkeypatch):
    monkeypatch.setattr(net, "MAX_APK", 10)
    r = web.client.post("/android/add/upload", data={"name": ""}, files={"file": ("a.apk", b"x" * 11)})
    assert r.status_code == 413 and "больше" in r.text
    r = web.client.post("/android/add/upload", data={"name": ""}, files={"file": ("a.apk", b"")})
    assert r.status_code == 400
    assert conn.execute("SELECT COUNT(*) FROM android_jobs").fetchone()[0] == 0
    assert not list((cfg.tmp_dir / "web").glob("up-*"))
    # Заголовки и границы multipart не входят в лимит самого APK.
    r = web.client.post("/android/add/upload", files={"file": ("a.apk", b"x" * 10)}, follow_redirects=False)
    assert r.status_code == 303


@pytest.mark.parametrize("length", [str(net.MAX_APK + 1024 * 1024), "9" * 32])
def test_oversized_form_rejected_before_disk_check_or_parsing(web, length):
    web.free["bytes"] = jobs.RESERVE
    result = web.client.post("/android/add/upload?person=1", headers={"Content-Length": length},
                             files={"file": ("a.apk", b"x")})
    assert result.status_code == 413 and "больше" in result.text
    assert not web.app.state.uploading


@pytest.mark.parametrize("length", [None, "100"])
def test_form_stream_cannot_exceed_reserved_size(web, conn, monkeypatch, length):
    from starlette.datastructures import UploadFile

    monkeypatch.setattr(net, "MAX_APK", 1024)
    written = []
    original = UploadFile.write

    async def write(file, data):
        written.append(len(data))
        await original(file, data)

    monkeypatch.setattr(UploadFile, "write", write)
    headers = {"Content-Type": "multipart/form-data; boundary=part"}
    if length:
        headers["Content-Length"] = length
    body = iter([b'--part\r\nContent-Disposition: form-data; name="file"; filename="a.apk"\r\n\r\n',
                 bytes(128 * 1024), b'\r\n--part--\r\n'])
    result = web.client.post("/android/add/upload?person=1", content=body, headers=headers)
    assert result.status_code == 413 and sum(written) <= net.MAX_APK
    assert not web.app.state.uploading and db.take_job(conn) is None


def test_fallback_upload_checks_disk_and_allows_one_request_per_person(web, conn, cfg):
    # запасная форма шла мимо квот докачки: спул Starlette и копия в tmp/web, без предела числа запросов
    files = {"file": ("a.apk", b"x" * 100)}
    web.free["bytes"] = jobs.RESERVE + 150      # до разбора: места нет и на спул, и на копию
    r = web.client.post("/android/add/upload", data={"name": ""}, files=files)
    assert r.status_code == 507 and "мало места" in r.text
    answers = iter([50 * GB, jobs.RESERVE + 99])  # спул прошёл, а на копию места уже нет
    env = web.app.state.w.env
    checked = []

    def disk_free(path):
        checked.append(path)
        return next(answers)

    env.disk_free = disk_free
    r = web.client.post("/android/add/upload", data={"name": ""}, files=files)
    assert r.status_code == 507 and "мало места" in r.text
    assert checked == [cfg.tmp_dir / "web"] * 2
    env.disk_free = lambda path: 50 * GB
    web.app.state.uploading.add(1)                # файл участника уже идёт этой формой
    for path in ("/android/add/upload", f"/android/apps/{PKG}/upload", "/android/public/add/upload"):
        assert web.client.post(path, data={"name": ""}, files=files).status_code == 429, path
    web.app.state.uploading.discard(1)
    assert web.client.post("/android/add/upload", data={"name": ""}, files=files,
                           follow_redirects=False).status_code == 303
    assert web.app.state.uploading == set()
    assert conn.execute("SELECT COUNT(*) FROM android_jobs").fetchone()[0] == 1
    assert len(list((cfg.tmp_dir / "web").glob("up-*"))) == 1


def test_fallback_upload_reserves_space_on_each_volume(web, cfg, tmp_path, monkeypatch):
    spool = tmp_path / "spool"
    spool.mkdir()
    copy_dir = cfg.tmp_dir / "web"
    monkeypatch.setattr(tempfile, "tempdir", str(spool))
    original_stat = Path.stat

    def stat_on_other_volume(path, **kwargs):
        info = original_stat(path, **kwargs)
        if path == spool:
            return SimpleNamespace(st_dev=info.st_dev + 1, st_mode=info.st_mode)
        return info

    monkeypatch.setattr(Path, "stat", stat_on_other_volume)
    available = {spool: jobs.RESERVE + 1024, copy_dir: jobs.RESERVE + 100}
    web.app.state.w.env.disk_free = lambda path: available.get(path, 50 * GB)
    files = {"file": ("a.apk", b"x" * 100)}
    assert web.client.post("/android/add/upload", files=files).status_code == 507
    available[copy_dir] = jobs.RESERVE + 1024
    assert web.client.post("/android/add/upload", files=files, follow_redirects=False).status_code == 303


def test_other_person_package_is_404(web, conn, clock, tmp_path):
    petr = make_account(conn, clock, email="petr@example", role="member", legacy=False)
    other = db.ensure_shelf(conn, petr.user_id, clock.iso())
    db.put_app(conn, other.id, PKG, "Чужое", "rustore", PKG, clock.iso())
    add_link(web, conn, tmp_path, package="ru.mine")                    # своя полка у владельца есть
    for action in ("retry", "check", "remove", "accept-signer"):
        assert web.client.post(f"/android/apps/{PKG}/{action}").status_code == 404, action
    assert web.client.post(f"/android/apps/{PKG}/versions/1/pin").status_code == 404
    assert web.client.post(f"/android/apps/{PKG}/source", data={"source": "rustore", "ref": ""}).status_code == 404
    assert web.client.post(f"/android/apps/{PKG}/upload", files={"file": ("a.apk", b"x")}).status_code == 404
    other_job = db.enqueue(conn, other.id, "add", clock.iso(), payload={"source": "link", "ref": URL, "name": ""})
    conn.execute("UPDATE android_jobs SET status='error' WHERE id=?", (other_job,))
    web.client.post(f"/android/jobs/{other_job}/dismiss")
    assert conn.execute("SELECT status FROM android_jobs WHERE id=?", (other_job,)).fetchone()[0] == "error"
    assert db.get_app(conn, other.id, PKG) is not None and "Чужое" not in web.client.get("/android").text


def test_pending_signer_card_and_accept(web, conn, tmp_path):
    add_link(web, conn, tmp_path, cert=b"CERT-A")
    web.sources.apks[URL] = make_apk(tmp_path / "b.apk", cert=b"CERT-B", version_code=2, version_name="2.0")
    web.sources._latest[URL] = Latest(None, "e2||", True)
    web.client.post(f"/android/apps/{PKG}/check")
    work(web, conn)
    page = web.client.get("/android").text
    assert "подпись сменилась" in page and "Принять новую подпись" in page and cert_sha(b"CERT-B")[-4:] in page
    pending = db.list_apps(conn, shelf(conn).id)[0].pending
    web.client.post(f"/android/apps/{PKG}/accept-signer",
                    data={"version_id": pending["id"], "digest": pending["sha256"], "confirm": "1"})
    view = db.list_apps(conn, shelf(conn).id)[0]
    assert (view.current["version_code"], view.pending, view.signer) == (2, None, cert_sha(b"CERT-B"))
    assert "подпись сменилась" not in web.client.get("/android").text


def test_change_source_keeps_versions(web, conn, tmp_path):
    add_link(web, conn, tmp_path)
    r = web.client.post(f"/android/apps/{PKG}/source", data={"source": "rustore", "ref": ""}, follow_redirects=False)
    assert r.status_code == 303
    app = db.get_app(conn, shelf(conn).id, PKG)
    assert (app["source"], app["source_ref"], app["status"]) == ("link", URL, "queued")
    assert db.list_apps(conn, shelf(conn).id)[0].current["version_code"] == 1
    job = conn.execute("SELECT kind, package, payload FROM android_jobs WHERE status='queued'").fetchone()
    assert (job["kind"], job["package"], json.loads(job["payload"])) == (
        "check", PKG, {"source_change": {"source": "rustore", "ref": PKG, "ack": False}})
    assert web.client.post(f"/android/apps/{PKG}/source", data={"source": "link", "ref": "http://x/a.apk"}
                           ).status_code == 400
    assert web.client.post(f"/android/apps/{PKG}/source", data={"source": "upload", "ref": ""}).status_code == 400
    web.sources.apks[PKG] = web.sources.apks[URL]
    work(web, conn)
    assert db.get_app(conn, shelf(conn).id, PKG)["source"] == "rustore"
    assert db.list_apps(conn, shelf(conn).id)[0].current["version_code"] == 1


@pytest.mark.parametrize("current", [False, True])
def test_failed_first_download_keeps_previous_update_source(web, conn, tmp_path, current):
    if current:
        add_link(web, conn, tmp_path)
    else:
        web.client.post("/android/add/rustore", data={"package": PKG})
        web.sources.fail[PKG] = net.SourceError("нет в RuStore")
        work(web, conn)
    sid = shelf(conn).id
    old = db.get_app(conn, sid, PKG)
    web.free["bytes"] = 0
    assert web.client.post(f"/android/apps/{PKG}/source", data={"source": "fdroid"},
                           follow_redirects=False).status_code == 303
    work(web, conn)
    card = db.get_app(conn, sid, PKG)
    assert (card["source"], card["source_ref"], card["source_etag"]) == (
        old["source"], old["source_ref"], old["source_etag"])
    assert card["status"] == ("ok" if current else "error")
    if current:
        assert card["check_result"] == "error"
    assert fetch.NOT_CHANGED in conn.execute("SELECT error FROM android_jobs ORDER BY id DESC LIMIT 1").fetchone()[0]


@pytest.mark.parametrize("by_link", [False, True])
def test_explicit_fdroid_build_adds_history_to_existing_card(web, conn, tmp_path, by_link):
    add_link(web, conn, tmp_path, version_code=3, version_name="3.0")
    path = make_apk(tmp_path / "old.apk", version_code=1, version_name="1.0")
    web.sources.apks[PKG + "@1"] = path
    if by_link:
        endpoint, data = "/android/add/link", {"url": f"https://f-droid.org/archive/{PKG}_1.apk"}
    else:
        builds = (fdroid_index.Build("3.0", 3, "new.apk", ipa.sha256(web.sources.apks[URL]), "", ()),
                  fdroid_index.Build("1.0", 1, "old.apk", ipa.sha256(path), "", ()))
        web.sources.found = [Option("fdroid_archive", PKG, PKG, "Пример", builds=builds)]
        html = search_results(web, PKG)
        assert "уже сохранена" in html and f'value="{PKG}@1@' in html
        endpoint = "/android/add/source"
        data = {"source": "fdroid_archive", "package": PKG, "ref": PKG + "@1"}
    assert web.client.post(endpoint, data=data, follow_redirects=False).status_code == 303
    work(web, conn)
    view = db.list_apps(conn, shelf(conn).id)[0]
    assert view.source == "link" and view.current["version_code"] == 3
    assert [v["version_code"] for v in view.versions] == [3, 1]


def test_retry_and_check_queue_once(web, conn, tmp_path):
    add_link(web, conn, tmp_path)
    web.client.post(f"/android/apps/{PKG}/check")
    web.client.post(f"/android/apps/{PKG}/check")
    assert conn.execute("SELECT COUNT(*) FROM android_jobs WHERE status='queued'").fetchone()[0] == 1
    web.sources.fail[URL] = net.FetchError("сайт ответил 503")
    web.sources._latest[URL] = Latest(None, "x||", True)
    work(web, conn)
    assert "не удалось: сайт ответил 503" in web.client.get("/android").text
    web.client.post(f"/android/apps/{PKG}/retry")
    assert conn.execute("SELECT kind FROM android_jobs WHERE status='queued'").fetchone()[0] == "check"


def test_retry_failed_rustore_add(web, conn):
    web.sources.fail[PKG] = net.SourceError("платное — недоступно")
    web.client.post("/android/add/rustore", data={"package": PKG, "name": "Пример"})
    work(web, conn)
    assert "ошибка: платное — недоступно" in web.client.get("/android").text
    web.client.post(f"/android/apps/{PKG}/retry")
    job = conn.execute("SELECT * FROM android_jobs WHERE status='queued'").fetchone()
    assert (job["kind"], job["package"]) == ("add", PKG) and '"rustore"' in job["payload"]


def test_remove_and_pin(web, conn, cfg, tmp_path):
    add_link(web, conn, tmp_path)
    vid = db.list_apps(conn, shelf(conn).id)[0].current["id"]
    assert web.client.approve(f"/android/apps/{PKG}/versions/{vid}/pin", page=web.client.get("/android").text, follow_redirects=False).status_code == 303
    assert db.list_apps(conn, shelf(conn).id)[0].current["pinned"] == 1
    files = {"file": ("b.apk", make_apk(tmp_path / "b.apk", version_code=2, version_name="2").read_bytes())}
    web.client.post(f"/android/apps/{PKG}/upload", files=files)
    work(web, conn)
    assert 'class="btn danger" href="/android/apps/' + PKG + '/remove?person=1"' in web.client.get("/android").text
    page = web.client.get(f"/android/apps/{PKG}/remove?person=1")        # «Снять с полки» — сначала вопрос
    items = re.findall(r"<li>(.*?)</li>", page.text.replace("&lt;", "<"))
    assert items == ["2 · < 1 МБ · текущая · свой файл: единственная копия на этой полке",
                     "1.0 · < 1 МБ · предыдущая · закреплена"], items
    assert 'name="confirm" value="1"' in page.text and 'href="/android?person=1"' in page.text
    assert "у гостей" not in page.text
    r = web.client.post(f"/android/apps/{PKG}/remove")                   # форма старой страницы — тот же вопрос
    assert r.status_code == 200 and "Снять с полки" in r.text and len(db.list_apps(conn, shelf(conn).id)) == 1
    web.client.approve(f"/android/apps/{PKG}/versions/{vid}/unpin", page=web.client.get("/android").text)
    assert db.list_apps(conn, shelf(conn).id)[0].previous["pinned"] == 0
    web.client.approve(f"/android/apps/{PKG}/remove")
    assert db.list_apps(conn, shelf(conn).id) == [] and not list((cfg.archive / shelf(conn).shelf).iterdir())
    r = web.client.get(f"/android/apps/{PKG}/remove?person=1")
    assert r.status_code == 404 and "уже нет на полке" in r.text


def test_remove_after_interrupted_rotation_clears_new_dir(web, conn, cfg, tmp_path):
    """Смена токена прервалась после переименования: «Снять с полки» доделывает перенос и удаляет из нового каталога."""
    add_link(web, conn, tmp_path)
    old = shelf(conn)
    db.set_shelf_next(conn, old.id, "e" * 32)
    (cfg.archive / old.shelf).rename(cfg.archive / ("e" * 32))
    web.client.approve(f"/android/apps/{PKG}/remove")
    assert shelf(conn).shelf == "e" * 32 and db.list_apps(conn, old.id) == []
    assert not list((cfg.archive / ("e" * 32)).iterdir()) and not (cfg.archive / old.shelf).exists()


def test_old_target_sdk_warning(web, conn, tmp_path):
    add_link(web, conn, tmp_path, target_sdk=22, min_sdk=21)
    page = web.client.get("/android").text
    assert "Android 15+ не поставит" in page and "Android 5+" in page


def test_status_api_reports_android_apps(web, conn, tmp_path):
    assert web.client.get("/api/android/status").json() == {"busy": False, "apps": {}}
    web.client.post("/android/add/rustore", data={"package": PKG, "name": "Пример"})
    assert web.client.get("/api/android/status").json() == {"busy": True, "apps": {PKG: "queued"}}
    page = web.client.get("/android").text
    assert "/api/android/status" in page


def test_app_starts_with_broken_sources_ca(cfg, conn, tmp_path):
    ca = tmp_path / "ca.pem"  # склеено без перевода строки — load_verify_locations бросает ssl.SSLError
    ca.write_text("-----BEGIN CERTIFICATE-----\nMIIB\n-----END CERTIFICATE----------BEGIN CERTIFICATE-----\n")
    app = create_app(replace(cfg, sources_ca=ca), lambda acct: None, start_worker=False)
    assert TestClient(app, base_url=f"https://{HOST}").get("/healthz").status_code == 200


@pytest.mark.parametrize("path", ["/android", "/android/add", "/api/android/status"])
def test_android_pages_need_login(make_web, cfg, conn, path):
    r = make_web(cfg, conn).client.get(path, follow_redirects=False)
    assert r.status_code in (303, 401)


def test_fdroid_newer_build_reconfirms_after_pin(web, conn, tmp_path, cfg):
    from helpers import confirmation_form
    add_link(web, conn, tmp_path, version_code=2)
    sid = shelf(conn).id
    old = make_apk(tmp_path / "old.apk", version_code=1, version_name="1.0")
    web.client.post(f"/android/apps/{PKG}/upload", files={"file": ("old.apk", old.read_bytes())})
    work(web, conn)
    old = db.list_apps(conn, sid)[0].kept
    web.sources.apks[PKG + "@3"] = make_apk(tmp_path / "new.apk", version_code=3)
    url = "/android/add/source"
    data = {"source": "fdroid_archive", "package": PKG, "ref": PKG + "@3"}
    page = web.client.post(url, data=data)
    assert db.build_label(old) in page.text and db.take_job(conn) is None
    action, data = confirmation_form(page.text, url)
    db.pin_version(conn, cfg.archive / shelf(conn).shelf, sid, PKG, old["id"])
    stale = web.client.post(action, data=data)
    assert stale.status_code == 409 and db.take_job(conn) is None
    web.client.approve(url, page=stale.text)
    work(web, conn)
    app = db.list_apps(conn, sid)[0]
    assert app.source == "link" and [v["version_code"] for v in app.versions] == [3, 2, 1]


def test_play_switch_and_explicit_cancel_of_paused_check(web, conn, clock, tmp_path):
    add_link(web, conn, tmp_path, version_code=2)
    gid = people.create_google(conn, 1, "sub-1", "g@example", "G", clock.iso())
    people.set_play(conn, gid, "ok", clock.iso())
    url = f"/android/apps/{PKG}/source"
    web.sources.apks[PKG] = make_apk(tmp_path / "store.apk", version_code=3)
    response = web.client.post(url, data={"source": "play", "account": gid}, follow_redirects=False)
    assert response.status_code == 303
    work(web, conn)
    sid = shelf(conn).id
    app = db.get_app(conn, sid, PKG)
    assert (app["source"], app["google_account_id"]) == ("play", gid)
    checked = db.enqueue(conn, sid, "check", clock.iso(), package=PKG)
    people.set_play(conn, gid, "expired", clock.iso())
    assert web.client.post(url, data={"source": "rustore"}).status_code == 409
    assert web.client.post(url, data={"source": "rustore", "cancel_wait": "1"}, follow_redirects=False).status_code == 303
    assert conn.execute("SELECT status FROM android_jobs WHERE id=?", (checked,)).fetchone()[0] == "cancelled"
    work(web, conn)
    assert db.get_app(conn, sid, PKG)["source"] == "rustore"


def test_bulk_check_and_active_filter_keep_current_download(web, conn, tmp_path):
    add_link(web, conn, tmp_path, version_code=2)
    for count in (1, 0):
        response = web.client.post("/android/check-all")
        assert f"В очередь добавлено {count}" in response.text
    page = web.client.get("/android?filter=active").text
    assert "проверка · в очереди" in page and "Скачать APK" in page
    assert conn.execute("SELECT count(*) FROM android_jobs WHERE status='queued'").fetchone()[0] == 1


def test_exact_fdroid_link_preselects_code(web):
    builds = tuple(fdroid_index.Build(str(i), i, f"{i}.apk", str(i) * 64, "", ()) for i in (2, 1))
    web.sources.found = [Option("fdroid_archive", PKG, PKG, "Пример", builds=builds)]
    page = search_results(web, f"https://f-droid.org/archive/{PKG}_1.apk")
    assert "data-exact" in page and f'value="{PKG}@1@{"1" * 64}" selected' in page


def test_split_warning_keeps_provenance_after_repeat(web, conn, tmp_path, monkeypatch):
    web.sources.apks[PKG] = make_apk(tmp_path / "v1.apk", version_code=1)
    web.client.post("/android/add/link", data={"url": f"https://apkpure.com/x/{PKG}", "ack": "1"})
    work(web, conn)
    web.sources._latest[PKG] = Latest(2, "", True)
    def split(*args, **kwargs):
        raise fetch.SplitOnly("только XAPK")

    monkeypatch.setattr(web.sources, "fetch", split)
    for _ in range(2):
        fetch.check_all(web.app.state.w.env, conn, tmp_path / "work")
        page = web.client.get("/android").text
        assert fetch.SPLIT_UPDATE in page and fetch.NOT_VERIFIED in page
