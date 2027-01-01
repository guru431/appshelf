"""Real service-worker transfers: interrupted multipart-free chunks, persisted file, closed tab and retry."""
import asyncio
import json
import random
import re
import socket
import threading
from collections import Counter
from contextlib import asynccontextmanager
from dataclasses import replace
from types import SimpleNamespace

import pytest
import uvicorn
from fastapi.responses import JSONResponse

from apk_factory import make_apk
from appshelf.android import uploads
from helpers import sign_in
from test_fourpda import local_chromium, wait_until
from test_web_android import work

pytestmark = [pytest.mark.integration, pytest.mark.browser]


@pytest.fixture
def upload_server(make_web, cfg, conn, clock, acct):
    listener = socket.socket()
    listener.bind(("127.0.0.1", 0))
    listener.listen()
    base = f"http://127.0.0.1:{listener.getsockname()[1]}"
    local_cfg = replace(cfg, public_base=base)
    web = make_web(local_cfg, conn)
    sign_in(web.client, local_cfg, conn, clock, acct.user_id)
    state = SimpleNamespace(hold=True, hold_first=False, accepted=Counter(), requests=Counter(), lost_ack=False,
                            finish_lost_ack=False, finished=threading.Event(), ready=threading.Event(),
                            cancel_status=None)

    @web.app.middleware("http")
    async def controlled_transport(request, call_next):
        path = request.url.path
        if state.cancel_status and "/uploads/" in path:
            if path.endswith("/cancel"):
                return JSONResponse({"error": "conflict"}, status_code=409)
            if request.method == "GET":
                return JSONResponse({"error": "status unavailable"}, status_code=state.cancel_status)
        if "/parts/" in path:
            index = int(path.rsplit("/", 1)[-1])
            state.requests[index] += 1
            if getattr(state, "no_room", False):
                return JSONResponse({"error": "Server storage full"}, status_code=507)
            if index >= 2 or (index == 0 and state.hold_first):
                while state.hold:
                    await asyncio.sleep(0.01)
            response = await call_next(request)
            if response.status_code == 200:
                state.accepted[index] += 1
                if index == 2 and not state.lost_ack:
                    state.lost_ack = True
                    return JSONResponse({"error": "test reply lost after durable acceptance"}, status_code=503)
            return response
        response = await call_next(request)
        if path.endswith("/finish") and response.status_code == 200:
            state.finished.set()
            if state.finish_lost_ack:
                state.finish_lost_ack = False
                return JSONResponse({"error": "test finish response lost"}, status_code=503)
        return response

    original_lifespan = web.app.router.lifespan_context
    @asynccontextmanager
    async def lifespan(app):
        async with original_lifespan(app):
            state.ready.set()
            yield
    web.app.router.lifespan_context = lifespan

    server = uvicorn.Server(uvicorn.Config(web.app, log_level="critical", access_log=False, timeout_graceful_shutdown=2))
    thread = threading.Thread(target=lambda: server.run(sockets=[listener]), daemon=True)
    thread.start()
    assert state.ready.wait(5)
    try:
        yield SimpleNamespace(base=base, web=web, state=state, cfg=local_cfg)
    finally:
        state.hold = False
        server.should_exit = True
        thread.join(5)
        listener.close()
        assert not thread.is_alive()


def browser_context(browser, server, width=390):
    context = browser.new_context(viewport={"width": width, "height": 844})
    context.add_cookies([{"name": cookie.name, "value": cookie.value, "url": server.base}
                         for cookie in server.web.client.cookies.jar])
    return context


def test_worker_coalesces_wakeups_for_upload_leased_by_another_tab(upload_server, local_chromium):
    playwright, executable = local_chromium
    with playwright.sync_playwright() as runtime:
        browser = runtime.chromium.launch(executable_path=executable, headless=True)
        try:
            context = browser_context(browser, upload_server)
            page = context.new_page()
            page.goto(upload_server.base + "/android/add")
            with context.expect_event("serviceworker") as started:
                page.evaluate("() => navigator.serviceWorker.register('/pwa/upload-worker.js', {scope: '/'})")
            page.evaluate("() => navigator.serviceWorker.ready")
            counts = started.value.evaluate("""async () => {
              const db = await new Promise((resolve, reject) => {
                const req = indexedDB.open('appshelf-apk-uploads', 1);
                req.onsuccess = () => resolve(req.result);
                req.onerror = () => reject(req.error);
              });
              const key = 'another-tab', now = 1900000000000;
              await new Promise((resolve, reject) => {
                const tx = db.transaction('uploads', 'readwrite');
                tx.objectStore('uploads').put({key, owner: 2, state: 'uploading', updated: now,
                                                lease: 'tab', leaseUntil: now + 20000});
                tx.oncomplete = resolve;
                tx.onerror = () => reject(tx.error);
              });
              db.close();
              const original = Date.now, put = IDBObjectStore.prototype.put, tx = IDBDatabase.prototype.transaction;
              let writes = 0, attempts = 0;
              Date.now = () => now;
              IDBObjectStore.prototype.put = function (...args) { writes++; return put.apply(this, args); };
              IDBDatabase.prototype.transaction = function (...args) {
                if (args[1] === 'readwrite') attempts++;
                return tx.apply(this, args);
              };
              try {
                const tasks = [];
                for (let i = 0; i < 4; i++) {
                  self.dispatchEvent(Object.assign(new Event('message'), {
                    source: {url: self.location.href}, data: {type: 'apk-upload', key},
                    waitUntil: task => tasks.push(task)
                  }));
                }
                await Promise.all(tasks);
                return [tasks.length, attempts, writes];
              } finally {
                Date.now = original;
                IDBObjectStore.prototype.put = put;
                IDBDatabase.prototype.transaction = tx;
              }
            }""")
            assert counts == [4, 1, 0]
        finally:
            browser.close()


def test_owner_sees_other_local_upload_and_its_latest_progress(upload_server, local_chromium):
    playwright, executable = local_chromium
    transfer = {"id": "a" * 32, "filename": "member.apk", "person": "Мария", "mine": False,
                "received": 8192, "size": 40960, "updated_at": "2026-11-18T10:00:00+00:00"}
    with playwright.sync_playwright() as pw:
        browser = pw.chromium.launch(executable_path=executable, headless=True)
        context = browser_context(browser, upload_server)
        try:
            page = context.new_page()
            own = dict(transfer, id="b" * 32, filename="mine.apk", mine=True, public=True, package="ru.example.app")
            page.route("**/android/uploads?*", lambda route: route.fulfill(json={"uploads": [transfer, own]}))
            page.goto(upload_server.base + "/android/add")
            rows = page.locator("[data-pending-list] .row")
            row = rows.filter(has_text="member.apk")
            playwright.expect(row).to_contain_text("10:00 UTC")
            assert row.get_by_role("link", name="Выбрать тот же файл и продолжить").count() == 0
            resume = rows.filter(has_text="mine.apk").get_by_role("link", name="Выбрать тот же файл и продолжить")
            assert resume.get_attribute("href") == "/android/public?person=1#source-ru.example.app"
            page.evaluate("""session => new Promise((resolve, reject) => {
              const req = indexedDB.open('appshelf-apk-uploads', 1);
              req.onerror = () => reject(req.error);
              req.onsuccess = () => {
                const tx = req.result.transaction('uploads', 'readwrite');
                tx.objectStore('uploads').put({key: 'from-member', owner: 2, session, state: 'paused'});
                tx.oncomplete = () => { req.result.close(); resolve(); };
                tx.onerror = () => reject(tx.error);
              };
            })""", transfer["id"])
            cancel = row.get_by_role("button", name="Отменить загрузку member.apk")
            cancel.focus()
            transfer.update(received=20480, updated_at="2026-11-18T10:02:00+00:00")
            page.evaluate("document.dispatchEvent(new Event('visibilitychange'))")
            playwright.expect(row).to_contain_text("10:02 UTC")
            playwright.expect(row).to_contain_text("20 КБ")
            playwright.expect(cancel).to_be_focused()
        finally:
            context.close()
            browser.close()


@pytest.mark.timeout(45)
@pytest.mark.parametrize("width,theme", [(320, "light"), (320, "dark"), (1280, "dark")])
def test_resumable_browser_pause_reload_and_retry(upload_server, conn, tmp_path, local_chromium, acct, width, theme):
    server = upload_server
    # Part 1 can arrive before part 0 because the browser sends them concurrently.
    server.state.hold_first = True
    apk = make_apk(tmp_path / "large.apk", files={"assets/padding": random.Random(42).randbytes(5 * 1024 * 1024)})
    assert apk.stat().st_size > uploads.CHUNK_SIZE * 5
    playwright, executable = local_chromium
    with playwright.sync_playwright() as runtime:
        browser = runtime.chromium.launch(executable_path=executable, headless=True, args=["--disable-gpu"])
        try:
            context = browser_context(browser, server, width)
            page = context.new_page()
            page.set_default_timeout(5000)
            errors = []
            page.on("pageerror", lambda error: errors.append(str(error)))
            page.goto(server.base + "/theme?set=" + theme)
            page.goto(server.base + "/android/add#add-file")  # сегмент «Файл»
            page.locator('form[data-apk-upload] input[type="file"]').set_input_files(apk)
            page.locator("form[data-apk-upload]").get_by_role("button", name="Загрузить", exact=True).click()
            wait_until(page, "document.querySelector('form[data-apk-upload] progress').value > 0", timeout=10000)
            page.get_by_role("button", name="Пауза", exact=True).click()
            wait_until(page, "document.querySelector('form[data-apk-upload] [data-upload-status]').textContent.includes('На паузе')")
            row = conn.execute("SELECT id,parts FROM android_uploads").fetchone()
            saved = json.loads(row["parts"])
            assert saved.keys() == {"1"}
            server.web.app.state.worker.recover()
            page.reload()
            region = page.get_by_role("region", name="Загрузки APK")
            assert "На паузе" in region.inner_text()
            assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
            page.screenshot(path=str(server.cfg.data_dir / f"resumable-{width}-{theme}.png"), full_page=True)
            resume = region.get_by_role("button", name=re.compile("^Продолжить · "))
            playwright.expect(resume).to_be_enabled()
            # Preserve the file's fingerprint but change a byte inside an already accepted part.
            offset = int(next(iter(saved))) * uploads.CHUNK_SIZE + 100000
            page.evaluate("""async offset => {
              const db = await new Promise((resolve, reject) => {
                const r = indexedDB.open('appshelf-apk-uploads'); r.onsuccess = () => resolve(r.result); r.onerror = reject;
              });
              const record = await new Promise(resolve => {
                const r = db.transaction('uploads').objectStore('uploads').getAll(); r.onsuccess = () => resolve(r.result[0]);
              });
              const bytes = new Uint8Array(await record.blob.arrayBuffer()); bytes[offset] ^= 1;
              record.blob = new Blob([bytes]);
              await new Promise((resolve, reject) => {
                const tx = db.transaction('uploads','readwrite'); tx.objectStore('uploads').put(record);
                tx.oncomplete = resolve; tx.onerror = reject;
              }); db.close();
            }""", offset)
            resume.click()
            wait_until(page, "document.querySelector('[aria-label=\"Загрузки APK\"] [data-upload-status]').textContent.includes('Файл отличается')")
            server.state.hold = False
            page.locator('form[data-apk-upload] input[type="file"]').set_input_files(apk)
            page.locator("form[data-apk-upload]").get_by_role("button", name="Загрузить", exact=True).click()
            assert server.state.finished.wait(12)
            # The server acknowledges finish before the client navigates away from the upload form.
            page.wait_for_url(server.base + f"/android?person={acct.user_id}", timeout=10000)
            playwright.expect(page.locator('[aria-label="Загрузки APK"]')).to_be_hidden()
            assert not errors
            assert server.state.lost_ack
            assert all(server.state.accepted[int(index)] == 1 for index in saved)
            assert conn.execute("SELECT COUNT(*) FROM android_jobs WHERE kind='upload'").fetchone()[0] == 1
            work(server.web, conn)
            assert conn.execute("SELECT COUNT(*) FROM android_versions").fetchone()[0] == 1
        finally:
            server.state.hold = False
            browser.close()


@pytest.mark.timeout(30)
def test_worker_cancel_conflict_retries_failed_status_and_forgets_gone_upload(upload_server, local_chromium):
    server = upload_server
    playwright, executable = local_chromium
    with playwright.sync_playwright() as runtime:
        browser = runtime.chromium.launch(executable_path=executable, headless=True, args=["--disable-gpu"])
        try:
            page = browser_context(browser, server).new_page()
            page.set_default_timeout(5000)
            page.goto(server.base + "/android/add#add-file")
            form = page.locator('form[data-apk-upload]')
            form.locator('input[type="file"]').set_input_files(
                {"name": "pause.apk", "mimeType": "application/octet-stream", "buffer": bytes(3 * uploads.CHUNK_SIZE)})
            form.get_by_role("button", name="Загрузить", exact=True).click()
            wait_until(page, "document.querySelector('form[data-apk-upload] progress').value > 0")
            wait_until(page, "!!navigator.serviceWorker.controller")
            server.state.cancel_status = 503
            form.locator('[data-upload-cancel]').click()
            playwright.expect(form.locator('[data-upload-status]')).to_contain_text("Не удалось отменить")
            page.reload()
            tray = page.get_by_role("region", name="Загрузки APK")
            playwright.expect(tray).to_contain_text("Не удалось отменить")
            server.state.cancel_status = 410
            tray.locator('[data-upload-cancel]').click()
            playwright.expect(tray).to_be_hidden()
            assert not server.state.finished.is_set()
        finally:
            server.state.hold = False
            browser.close()


@pytest.mark.timeout(30)
def test_malformed_hash_and_pending_reply_do_not_break_uploads(upload_server, conn, tmp_path, local_chromium):
    server = upload_server
    server.state.hold = False
    apk = make_apk(tmp_path / "malformed-hash.apk")
    playwright, executable = local_chromium
    with playwright.sync_playwright() as runtime:
        browser = runtime.chromium.launch(executable_path=executable, headless=True, args=["--disable-gpu"])
        try:
            page = browser_context(browser, server).new_page()
            errors = []
            page.on("pageerror", lambda error: errors.append(str(error)))
            page.add_init_script("Object.defineProperty(navigator, 'serviceWorker', {value: undefined})")
            page.set_default_timeout(5000)
            page.route("**/android/uploads?*", lambda route: route.fulfill(json={"uploads": None})
                       if route.request.method == "GET" else route.continue_())
            page.goto(server.base + "/android/add#source-%zz")
            page.locator('[data-pending-error]').wait_for()
            assert not errors
            page.unroute("**/android/uploads?*")
            page.locator('[data-pending-retry]').click()
            wait_until(page, "document.querySelector('[data-pending-error]').hidden")
            page.get_by_role("link", name="Файл", exact=True).click()
            form = page.locator('form[data-apk-upload]')
            form.locator('input[type="file"]').set_input_files(apk)
            form.get_by_role("button", name="Загрузить", exact=True).click()
            assert server.state.finished.wait(5)
            assert conn.execute("SELECT COUNT(*) FROM android_jobs WHERE kind='upload'").fetchone()[0] == 1
            assert not errors
        finally:
            browser.close()


@pytest.mark.timeout(30)
def test_inconsistent_parts_waits_for_explicit_retry(upload_server, conn, tmp_path, local_chromium):
    server = upload_server
    server.state.hold = False
    apk = make_apk(tmp_path / "parts.apk")
    playwright, executable = local_chromium
    with playwright.sync_playwright() as runtime:
        browser = runtime.chromium.launch(executable_path=executable, headless=True, args=["--disable-gpu"])
        try:
            page = browser_context(browser, server).new_page()
            page.add_init_script("Object.defineProperty(navigator, 'serviceWorker', {value: undefined})")
            page.set_default_timeout(5000)

            def corrupt_parts(route):
                if route.request.method != "POST":
                    route.continue_()
                    return
                response = route.fetch()
                state = response.json()
                state["parts"][str(state["size"] // state["chunk_size"] + 1)] = "a" * 64
                route.fulfill(response=response, json=state)

            page.route("**/android/uploads?*", corrupt_parts)
            page.goto(server.base + "/android/add#add-file")
            form = page.locator("form[data-apk-upload]")
            form.locator('input[type="file"]').set_input_files(apk)
            form.get_by_role("button", name="Загрузить", exact=True).click()
            page.get_by_text("Список полученных частей не совпал с размером файла", exact=False).first.wait_for()
            assert not server.state.finished.is_set()
            assert conn.execute("SELECT COUNT(*) FROM android_jobs WHERE kind='upload'").fetchone()[0] == 0
            page.unroute("**/android/uploads?*", corrupt_parts)
            form.get_by_role("button", name="Продолжить", exact=True).click()
            assert server.state.finished.wait(5)
            assert server.state.accepted == Counter({0: 1})  # подтверждённая часть не пересылается
        finally:
            browser.close()


@pytest.mark.timeout(45)
def test_service_worker_upload_continues_without_open_page(upload_server, conn, tmp_path, local_chromium):
    server = upload_server
    apk = make_apk(tmp_path / "background.apk", files={"assets/padding": random.Random(43).randbytes(4 * 1024 * 1024)})
    playwright, executable = local_chromium
    with playwright.sync_playwright() as runtime:
        browser = runtime.chromium.launch(executable_path=executable, headless=True, args=["--disable-gpu"])
        try:
            context = browser_context(browser, server)
            page = context.new_page()
            page.set_default_timeout(5000)
            page.goto(server.base + "/android/add#add-file")  # сегмент «Файл»
            page.locator('form[data-apk-upload] input[type="file"]').set_input_files(apk)
            page.locator("form[data-apk-upload]").get_by_role("button", name="Загрузить", exact=True).click()
            wait_until(page, "document.querySelector('form[data-apk-upload] progress').value > 0", timeout=10000)
            assert page.evaluate("navigator.serviceWorker.controller !== null")
            assert conn.execute("SELECT COUNT(*) FROM android_jobs WHERE kind='upload'").fetchone()[0] == 0
            page.get_by_role("button", name="Пауза", exact=True).click()
            page.locator("form[data-apk-upload]").get_by_role("button", name="Продолжить", exact=True).click()
            page.close()
            server.state.hold = False
            assert server.state.finished.wait(12)
            assert conn.execute("SELECT COUNT(*) FROM android_jobs WHERE kind='upload'").fetchone()[0] == 1
            page = context.new_page()
            page.goto(server.base + "/android")
            wait_until(page, "document.querySelector('[aria-label=\"Загрузки APK\"]') === null || document.querySelector('[aria-label=\"Загрузки APK\"]').hidden")
            work(server.web, conn)
            assert conn.execute("SELECT COUNT(*) FROM android_versions").fetchone()[0] == 1
        finally:
            server.state.hold = False
            browser.close()


@pytest.mark.timeout(45)
def test_tray_reports_finished_transfer_with_link_to_shelf(upload_server, conn, acct, tmp_path, local_chromium):
    """Передача, продолженная из лотка, не исчезает молча: строка сообщает итог и ведёт на полку, фокус не теряется."""
    server = upload_server
    apk = make_apk(tmp_path / "tray.apk", files={"assets/padding": random.Random(45).randbytes(4 * 1024 * 1024)})
    playwright, executable = local_chromium
    with playwright.sync_playwright() as runtime:
        browser = runtime.chromium.launch(executable_path=executable, headless=True, args=["--disable-gpu"])
        try:
            page = browser_context(browser, server).new_page()
            page.set_default_timeout(5000)
            errors = []
            page.on("pageerror", lambda error: errors.append(str(error)))
            page.goto(server.base + "/android/add#add-file")
            form = page.locator("form[data-apk-upload]")
            form.locator('input[type="file"]').set_input_files(apk)
            form.get_by_role("button", name="Загрузить", exact=True).click()
            wait_until(page, "document.querySelector('form[data-apk-upload] progress').value > 0", timeout=10000)
            page.get_by_role("button", name="Пауза", exact=True).click()
            wait_until(page, "document.querySelector('form[data-apk-upload] [data-upload-status]').textContent.includes('На паузе')")
            page.reload()
            region = page.get_by_role("region", name="Загрузки APK")
            server.state.hold = False
            region.get_by_role("button", name=re.compile("^Продолжить · ")).focus()
            page.keyboard.press("Enter")
            assert server.state.finished.wait(12)
            link = region.get_by_role("link", name="Открыть полку", exact=True)
            link.wait_for(timeout=10000)
            assert "Файл передан на обработку" in region.get_by_role("status").inner_text()
            assert region.get_by_role("button", name=re.compile("^Отменить · ")).is_hidden()
            assert link.evaluate("a => a === document.activeElement")
            assert link.get_attribute("href") == f"/android?person={acct.user_id}"
            assert conn.execute("SELECT COUNT(*) FROM android_jobs WHERE kind='upload'").fetchone()[0] == 1
            page.keyboard.press("Enter")
            page.wait_for_url(server.base + f"/android?person={acct.user_id}")
            wait_until(page, "document.querySelector('[aria-label=\"Загрузки APK\"]') === null || document.querySelector('[aria-label=\"Загрузки APK\"]').hidden")
            assert not errors
        finally:
            server.state.hold = False
            browser.close()


@pytest.mark.timeout(45)
def test_quota_fallback_reselects_file_without_reuploading_saved_parts(upload_server, conn, tmp_path, local_chromium):
    server = upload_server
    apk = make_apk(tmp_path / "quota.apk", files={"assets/padding": random.Random(44).randbytes(4 * 1024 * 1024)})
    playwright, executable = local_chromium
    with playwright.sync_playwright() as runtime:
        browser = runtime.chromium.launch(executable_path=executable, headless=True, args=["--disable-gpu"])
        try:
            context = browser_context(browser, server)
            context.add_init_script("""Object.defineProperty(navigator, 'serviceWorker', {value:undefined});
              const put = IDBObjectStore.prototype.put;
              IDBObjectStore.prototype.put = function(value) {
                if (value.blob) throw new DOMException('forced file quota', 'QuotaExceededError');
                return put.apply(this, arguments);
              };""")
            page = context.new_page()
            page.set_default_timeout(5000)
            page.goto(server.base + "/android/add#add-file")  # сегмент «Файл»
            form = page.locator("form[data-apk-upload]")
            form.locator('input[type="file"]').set_input_files(apk)
            form.get_by_role("button", name="Загрузить", exact=True).click()
            wait_until(page, "document.querySelector('form[data-apk-upload] progress').value > 0", timeout=10000)
            assert "Файл не сохранён в браузере" in form.inner_text()
            page.get_by_role("button", name="Пауза", exact=True).click()
            wait_until(page, "document.querySelector('form[data-apk-upload] [data-upload-status]').textContent.includes('На паузе')")
            row = conn.execute("SELECT parts FROM android_uploads").fetchone()
            accepted = json.loads(row["parts"])
            page.reload()
            assert page.get_by_role("link", name="Выбрать тот же файл для продолжения").is_visible()
            renamed = tmp_path / "renamed.apk"
            renamed.write_bytes(apk.read_bytes())
            server.state.hold = False
            server.state.finish_lost_ack = True
            page.locator('form[data-apk-upload] input[type="file"]').set_input_files(renamed)
            page.locator("form[data-apk-upload]").get_by_role("button", name="Загрузить", exact=True).click()
            assert server.state.finished.wait(12)
            wait_until(page, "document.querySelector('form[data-apk-upload] [data-upload-status]').textContent.includes('test finish response lost')")
            page.reload()   # лоток узнаёт у сервера, что сборка уже принята, и сообщает итог, а не исчезает молча
            page.get_by_role("region", name="Загрузки APK").get_by_role("link", name="Открыть полку", exact=True).wait_for()
            assert all(server.state.accepted[int(index)] == 1 for index in accepted)
            assert conn.execute("SELECT COUNT(*) FROM android_jobs WHERE kind='upload'").fetchone()[0] == 1
        finally:
            server.state.hold = False
            browser.close()


@pytest.mark.parametrize("failure", [
    "indexedDB.open = () => { throw new DOMException('Denied', 'SecurityError'); }",
    "IDBObjectStore.prototype.put = () => { throw new DOMException('Full', 'QuotaExceededError'); }",
])
def test_unavailable_indexeddb_submits_selected_file_as_multipart(upload_server, conn, tmp_path, local_chromium, failure):
    playwright, executable = local_chromium
    file = make_apk(tmp_path / "fallback.apk")
    with playwright.sync_playwright() as pw:
        browser = pw.chromium.launch(executable_path=executable, headless=True)
        context = browser_context(browser, upload_server)
        try:
            page = context.new_page()
            page.set_default_timeout(5000)
            page.add_init_script(failure)
            page.goto(upload_server.base + "/android/add#add-file")
            form = page.locator("form[data-apk-upload]")
            form.locator("input[type=file]").set_input_files(file)
            with page.expect_response(lambda response: response.request.method == "POST"
                                      and "/android/add/upload" in response.url) as reply:
                form.get_by_role("button", name="Загрузить", exact=True).click()
            assert reply.value.status == 303
            assert conn.execute("SELECT COUNT(*) FROM android_uploads").fetchone()[0] == 0
            assert conn.execute("SELECT COUNT(*) FROM android_jobs WHERE kind='upload'").fetchone()[0] == 1
        finally:
            context.close()
            browser.close()


def test_no_space_resume_csp_and_logout(upload_server, tmp_path, local_chromium):
    server = upload_server
    server.state.no_room = True
    apk = make_apk(tmp_path / "space.apk", files={"assets/padding": random.Random(72).randbytes(3 * 1024 * 1024)})
    playwright, executable = local_chromium
    with playwright.sync_playwright() as runtime:
        browser = runtime.chromium.launch(executable_path=executable, headless=True)
        try:
            page = browser_context(browser, server).new_page()
            page.set_default_timeout(5000)
            page.add_init_script("""Object.defineProperty(navigator, 'serviceWorker', {value:undefined});
              window.violations = [];
              addEventListener('securitypolicyviolation', e => violations.push(e.violatedDirective));""")
            page.goto(server.base + "/android/add#add-file")
            form = page.locator("form[data-apk-upload]")
            form.locator("input[type=file]").set_input_files(apk)
            form.get_by_role("button", name="Загрузить", exact=True).click()
            playwright.expect(form).to_contain_text("Server storage full")
            assert 0 < sum(server.state.requests.values()) <= 2 and max(server.state.requests.values()) == 1
            assert not page.evaluate("window.violations")
            server.state.no_room = False
            form.get_by_role("button", name="Продолжить", exact=True).click()
            playwright.expect(form).to_contain_text("Пауза")
            form.get_by_role("button", name="Пауза", exact=True).click()
            playwright.expect(form).to_contain_text("На паузе")
            page.goto(server.base + "/settings")
            page.locator('form[action="/logout"] button').click()
            page.wait_for_url("**/login**")
            assert page.evaluate("""() => new Promise(resolve => {
                const req = indexedDB.open('appshelf-apk-uploads');
                req.onsuccess = () => {
                    const count = req.result.transaction('uploads').objectStore('uploads').count();
                    count.onsuccess = () => resolve(count.result);
                };
            })""") == 0
        finally:
            server.state.hold = False
            browser.close()
