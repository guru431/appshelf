"""Страницы appshelf (spec 2026-10-05 §8, 2026-10-08 §10). Вход — Apple ID (signin.py); cookie человека проверяет
само приложение (webauth: к сокету ходят все процессы www-data). Страницы полки — активного Apple ID.
Слушает только unix-сокет /run/appshelf/web.sock, один процесс uvicorn."""
from __future__ import annotations

import json
import re
import tempfile
import time
from contextlib import asynccontextmanager, closing
from datetime import datetime, timedelta
from pathlib import Path
from urllib.parse import urlencode

from fastapi import FastAPI, Form, HTTPException, Query, Request
from fastapi.responses import HTMLResponse, JSONResponse, PlainTextResponse, RedirectResponse, Response
from starlette.concurrency import run_in_threadpool

from .._native import core
from .. import ipatool, jobs, notify, people, removed, store, webauth
from ..android import net, play
from ..android.sources import Sources
from ..config import GB, Config, from_env
from ..nightly import result_for
from . import accounts, admin, android, google_signin, pwa, signin
from .common import ACCT_COOKIE, THEMES, WebCtx, back, back_to, filter_shelf, mutation_kind, parse_app_id, qr_png, safe_next
from .common import CSP, origin_of, public_upload
from .login import Limiter, LoginFlow

PUBLIC = ("/healthz", "/login", "/login/code", "/login/cancel", "/p", "/p/forget", "/theme",
          "/google/start", "/google/callback", "/privacy")  # /privacy — ссылка с экрана входа Google
PUBLIC_PREFIXES = ("/pwa/", "/join/", "/l/", "/apk/")  # /apk/ — постоянная ссылка на APK, секрет — токен полки
# страницы и действия полки Apple ID: у вошедших нет Apple ID — GET уводит на «Аккаунты», остальное — 409
APPLE_PATHS = ("/history", "/blocked", "/api/status")
APPLE_PREFIXES = ("/apps/", "/history/", "/blocked/", "/acct/")
NO_APPLE_ID = "409: Нет Apple ID — добавьте его на странице «Аккаунты» (/apple)"
UPLOAD_FORM_RE = re.compile(r"/android(/public)?/(add|apps/[^/]+)/upload")  # как LocationMatch в deploy/apache-appshelf.conf
MULTIPART_OVERHEAD = 64 * 1024  # границы, заголовки и название сверх лимита самого APK
NEW_VERSION_DAYS = 7  # метка «новая версия» в каталоге: удалённое из App Store обновляют только отсюда
UNPUBLISH_ARCHIVE_DOWN = "Архив недоступен — снять с публикации сейчас нельзя"
PIN_ARCHIVE_DOWN = "Архив недоступен — изменить закрепление сейчас нельзя"
SHELF_BUSY = "Полка занята скачиванием — повторите через минуту"
APPLE_HOME = "/?os=apple"  # каталог Apple после действий и «Отмена»: «/» с телефона Android ведёт в Android-раздел
STATE_LINKS = (("recent", "новые за неделю"), ("errors", "ошибки"), ("active", "в очереди"))  # значения filter_shelf
BLOCKED_FILTERS = {"owned": "Есть в аккаунте", "unknown": "Не проверено", "missing": "Нет в аккаунте",  # «Удалённые»
                   "failed": "Ошибка проверки", "all": "Все"}


def version_key(v: str) -> tuple:
    """Части версии сравниваются как числа: 10.0 > 2.10 > 2.9."""
    return tuple((0, int(p)) if p.isdigit() else (1, p) for p in re.split(r"[.\-_ ]+", v or "") if p)


HISTORY_SORTS = {  # ключ → (подпись, направление по умолчанию, ключ сортировки)
    "name": ("Название", "asc", lambda r: (r["name"].casefold(),)),
    "date": ("Дата покупки", "desc", lambda r: (r["purchase_date"],)),
    "version": ("Версия", "desc", lambda r: version_key(r["version"])),
    "bundle": ("Bundle ID", "asc", lambda r: (r["bundle_id"].casefold(),)),
    "status": ("В каталоге", "desc", lambda r: (bool(r["published"]),)),
}


def progress_text(p: dict) -> str:
    """Ход проверки справочника для «Удалённых», «Покупок» и опроса /api/status."""
    return f"проверено {p['done']} из {p['total']}: " + counts_text(p)


def counts_text(p: dict) -> str:
    return f"найдено {p['added']}, нет лицензии {p['missing']}, ошибок {p['errors']}"


def create_app(cfg: Config, tools, *, new_tool=None, now=jobs.now_iso, clock=time.monotonic, send=notify.send_mail,
               disk_free=jobs.free_bytes, start_worker: bool = True, sources=None, google_http=None,
               fourpda_sessions=None, fourpda_browser=None) -> FastAPI:
    """tools(acct) — ipatool Apple ID; new_tool(home, device_mac) — ipatool первого входа нового Apple ID;
    sources — источники APK (по умолчанию RuStore, ссылки и Google Play, с доп. корнями APPSHELF_SOURCES_CA);
    google_http — HTTP к token endpoint Google (по умолчанию android.net.Http: только https и глобальные адреса)."""
    from ..android.fourpda import Sessions
    from ..fourpda_login import BrowserLogin
    from . import fourpda as fourpda_web
    fourpda_sessions = fourpda_sessions or Sessions(cfg)
    fourpda_browser = fourpda_browser or BrowserLogin(cfg, clock=clock)
    env = jobs.Env(cfg, tools, now=now, send=send, disk_free=disk_free,
                   sources=sources or Sources(net.Http(cfg.sources_ca), play=play.PlayPool(cfg),
                                              appgallery_host=cfg.appgallery_host, fourpda=fourpda_sessions,
                                              cache_dir=cfg.data_dir / "cache" / "fdroid"))
    flow = LoginFlow(clock=clock)
    w = WebCtx(cfg, env, new_tool or (lambda home, mac: ipatool.for_new(cfg, home, mac)), flow, Limiter(clock), now,
               webauth.load_key(cfg.cookie_key))
    worker = jobs.Worker(env, lambda: store.connect(cfg.db, cfg.owner_email), purge=flow.purge)

    @asynccontextmanager
    async def lifespan(app):
        if start_worker:
            await run_in_threadpool(worker.recover)
            worker.start()
        yield
        fourpda_browser.close()

    app = FastAPI(title="appshelf", docs_url=None, redoc_url=None, openapi_url=None, lifespan=lifespan)
    app.state.w, app.state.worker = w, worker

    def gone(request: Request, text: str = "Приложение не найдено: его сняли с публикации или удалили."):
        """Нет того, с чем работала страница (удалили в другой вкладке, чужое): 404 страницей с путём назад."""
        android = request.url.path.startswith("/android")
        return w.page(request, "confirm.html", "a_catalog" if android else "catalog", 404, refused=True,
                      cancel="/android" if android else APPLE_HOME, question=text)

    @app.exception_handler(store.AppGone)
    async def app_gone(request, error):
        return gone(request, "Полка или приложение больше не существует.")

    @app.exception_handler(store.AccountGone)
    async def account_gone(request, error):
        return w.page(request, "confirm.html", "catalog", 404, refused=True, cancel="/apple",
                      question="Apple ID больше не существует.")

    site = origin_of(cfg.public_base)
    app.state.uploading = set()  # участники, чей файл сейчас идёт запасной формой

    def upload_form_fits(size: int) -> bool:
        spool = Path(tempfile.gettempdir())
        copy_dir = cfg.tmp_dir / "web"
        copy_dir.mkdir(parents=True, exist_ok=True)
        copy_size = min(size, net.MAX_APK)
        if spool.stat().st_dev == copy_dir.stat().st_dev:
            return env.disk_free(copy_dir) - size - copy_size >= jobs.RESERVE
        return env.disk_free(spool) - size >= jobs.RESERVE and env.disk_free(copy_dir) - copy_size >= jobs.RESERVE

    def upload_form_gate(app):
        # Starlette пишет multipart во временный файл до вызова обработчика. Ограничиваем поток на входе в парсер.
        async def gate(scope, receive, send):
            if scope["type"] != "http" or scope["method"] != "POST":
                return await app(scope, receive, send)
            request = Request(scope)
            path = scope["path"]
            types = request.headers.getlist("content-type")
            if core is not None:
                kind = core.request_kind(path, types)
                upload, part, forbidden = kind == "file", kind == "part", kind == "forbidden"
            else:
                upload = UPLOAD_FORM_RE.fullmatch(path)
                part = re.fullmatch(r"/android/(public/)?uploads/[^/]+/parts/[^/]+", path)
                forbidden = not upload and not re.fullmatch(r"/fourpda/[^/]+/import", path) and any(
                    value.lower().lstrip().startswith("multipart/") for value in types)
            if part:
                return await app(scope, receive, send)  # raw body capped by limited_body(CHUNK_SIZE)
            if forbidden:
                return await PlainTextResponse("Файлы здесь не принимаются", 415)(scope, receive, send)
            remaining = net.MAX_APK + MULTIPART_OVERHEAD if upload else 128 * 1024
            too_big = android.TOO_BIG if upload else "Слишком большой запрос"
            length = request.headers.get("content-length")
            if length is not None:
                if core is not None:
                    code, remaining = core.request_length(length, remaining)
                elif not length.isascii() or not length.isdigit():
                    code = 400
                else:
                    length = length.lstrip("0") or "0"
                    code = 413 if len(length) > 10 or int(length) > remaining else 200
                    if code == 200:
                        remaining = int(length)
                if code == 400:
                    return await PlainTextResponse("Неверный Content-Length", 400)(scope, receive, send)
                if code == 413:
                    return await PlainTextResponse(too_big, 413)(scope, receive, send)

            async def limited_receive():
                nonlocal remaining
                message = await receive()
                remaining -= len(message.get("body", b""))
                if remaining < 0:
                    raise HTTPException(413, too_big)
                return message

            if not upload:
                return await app(scope, limited_receive, send)
            who, uploading = request.state.who.id, request.app.state.uploading
            if who in uploading:
                busy = PlainTextResponse("Предыдущий файл ещё загружается — дождитесь его", status_code=429)
                return await busy(scope, receive, send)
            uploading.add(who)
            try:
                if not await run_in_threadpool(upload_form_fits, remaining):
                    return await PlainTextResponse(android.NO_ROOM, 507)(scope, receive, send)
                return await app(scope, limited_receive, send)
            finally:
                uploading.discard(who)

        return gate

    app.add_middleware(upload_form_gate)  # добавлен первым, выполняется после auth

    @app.middleware("http")
    async def csrf_guard(request: Request, call_next):
        # cookie браузер подставляет и в межсайтовые запросы: POST сверяем по Origin с адресом сайта. Не с
        # X-Forwarded-Host: Apache дописывает свой к присланному клиентом, а Host от Apache — localhost сокета
        origin = request.headers.get("origin")
        if request.method == "POST":
            fetch_site = request.headers.get("sec-fetch-site")
            if core is not None:
                allowed = core.same_origin(fetch_site, origin, site, origin_of)
            else:
                if origin == "null" and fetch_site == "same-origin":
                    # Старые страницы с Referrer-Policy: no-referrer (Sec-Fetch-Site ставит браузер).
                    origin = None
                allowed = fetch_site in (None, "same-origin", "none") and (origin is None or origin_of(origin) == site)
            if not allowed:
                return PlainTextResponse("Forbidden: cross-origin POST", status_code=403)
        response = await call_next(request)
        # и для ответов без страницы (скрипт service worker); глобальный заголовок Apache может его заменить —
        # тогда страницы держит meta
        response.headers.setdefault("Content-Security-Policy", CSP.format(nonce=""))
        if "text/html" in response.headers.get("content-type", ""):
            response.headers["Cache-Control"] = "no-store"
        response.headers.setdefault("Referrer-Policy", "same-origin")
        return response

    @app.middleware("http")
    async def auth(request: Request, call_next):
        # добавлен последним — выполняется первым. Без входа: /healthz (мониторинг), /pwa/ (манифест и иконку iOS
        # берёт без cookie), сам вход (/login, /join/, /l/).
        path = request.url.path
        if path in PUBLIC or path.startswith(PUBLIC_PREFIXES):
            return await call_next(request)
        found = await run_in_threadpool(w.person, request)
        if found is None:
            if request.method == "GET" and not path.startswith("/api/"):
                target = path + (f"?{request.url.query}" if request.url.query else "")
                return RedirectResponse("/login?" + urlencode({"next": target}), status_code=303)
            # без WWW-Authenticate: окно Basic Auth в браузере не нужно, вход — формой
            return PlainTextResponse("401: нужен вход — /login", status_code=401)
        request.state.users, request.state.user, request.state.accounts, request.state.acct, request.state.who = found
        if request.state.acct is None and (path in APPLE_PATHS or path.startswith(APPLE_PREFIXES)):
            if request.method == "GET" and not path.startswith("/api/"):
                return RedirectResponse("/apple", status_code=303)
            return PlainTextResponse(NO_APPLE_ID, status_code=409)
        if (kind := mutation_kind(path)) and (request.method == "POST" or kind in request.query_params):
            values = request.query_params.getlist(kind)
            targets = request.state.accounts if kind == "account" else request.state.users
            if core is not None:
                code, index = core.shelf_target(values, [x.id for x in targets])
                target = targets[index] if code == 200 else None
            else:
                code = 409 if len(values) != 1 or not re.fullmatch("[0-9]{1,19}", values[0]) else 200
                target = next((x for x in targets if x.id == int(values[0])), None) if code == 200 else None
            if code == 409:
                return PlainTextResponse("Контекст полки устарел. Обновите страницу и повторите действие.", status_code=409)
            if target is None:
                return PlainTextResponse("Нет доступа к указанной полке. Обновите страницу.", status_code=403)
            if kind == "account":
                request.state.acct = target
                request.state.user = next(u for u in request.state.users if u.id == target.user_id)
            else:
                request.state.who = target
        if public_upload(path):
            owner = next((u for u in request.state.users if u.role == people.OWNER), None)
            if owner is None:
                return PlainTextResponse("Только владельцу", 403)
            request.state.who = owner
        return await call_next(request)

    def not_found():
        return PlainTextResponse("not found", status_code=404)

    def done(request: Request, path: str = APPLE_HOME):
        """Действие выполнено на полке из ?account= — она и становится активной: иначе ответ показал бы полку из
        cookie, которую могла переключить другая вкладка, и действие выглядело бы несработавшим. Каталог — с ?os=apple:
        «/» с телефона Android увёл бы в Android-раздел."""
        resp = back(path)
        w.set_cookie(resp, ACCT_COOKIE, str(request.state.acct.id), webauth.COOKIE_AGE)
        return resp

    @app.get("/healthz")
    def healthz():
        with w.conn() as c:
            c.execute("SELECT 1")
        return PlainTextResponse("ok")

    @app.get("/privacy", response_class=HTMLResponse)
    def privacy(request: Request, back_: str = Query("", alias="back")):
        """Без шапки и вкладок (её открывают и без входа); «Назад» — только по своему back=: в веб-приложении с
        экрана «Домой» кнопки браузера нет, а Referer с экрана согласия Google — чужой."""
        return w.page(request, "privacy.html", "guest", page_title="Конфиденциальность",
                      back=back_ if back_ and safe_next(back_) == back_ else "")

    @app.get("/settings", response_class=HTMLResponse)
    def settings(request: Request):
        with w.conn() as c:
            digest = {u.id: notify.digest_enabled(c, u.id) for u in request.state.users}
            delivery = {u.id: (store.get_state(c, notify.DIGEST_SENT + str(u.id)),
                               store.get_state(c, notify.DIGEST_RESULT + str(u.id))) for u in request.state.users}
        return w.page(request, "settings.html", "settings", digest=digest, delivery=delivery,
                      next_digest=lambda last: (datetime.fromisoformat(last).date() + timedelta(days=7)).isoformat())

    @app.get("/help", response_class=HTMLResponse)
    def help_page(request: Request):
        """Справка — подстраница «Настроек»: всё, что раньше стояло абзацами под каталогами и на «Добавить»."""
        return w.page(request, "help.html", "settings")

    @app.post("/settings/digest")
    def settings_digest(request: Request, user: int = Form(0), on: int = Form(0)):
        """Еженедельное письмо об обновлениях — вкл/выкл для одного из вошедших в этом браузере."""
        if user not in {u.id for u in request.state.users}:
            return not_found()
        with w.conn() as c:
            notify.set_digest(c, user, bool(on))
        return back("/settings")

    @app.get("/pwa/device-profile.js")
    def device_profile_script():
        return Response((Path(__file__).parent / "templates" / "device-profile.js").read_text(encoding="utf-8"),
                        media_type="application/javascript", headers={"Cache-Control": "no-cache"})

    @app.get("/pwa/public.webmanifest")
    def guest_manifest():
        return JSONResponse({**pwa.MANIFEST, "id": "/p", "start_url": "/p", "scope": "/p",
                             "name": "Публичная полка", "short_name": "Публичная полка"},
                            media_type="application/manifest+json")

    @app.get("/pwa/manifest.webmanifest")
    def pwa_manifest():
        return JSONResponse(pwa.MANIFEST, media_type="application/manifest+json")

    @app.get("/pwa/apk-transfers.js")
    def apk_transfer_script():
        return Response((Path(__file__).parent / "templates" / "apk_transfers.js").read_text(encoding="utf-8"),
                        media_type="application/javascript", headers={"Cache-Control": "no-cache"})

    @app.get("/pwa/upload-worker.js")
    def apk_upload_worker():
        return Response("importScripts('/pwa/apk-transfers.js?v=3');", media_type="application/javascript",
                        headers={"Cache-Control": "no-cache", "Service-Worker-Allowed": "/"})

    @app.get("/pwa/icon-{size:int}.png")
    def pwa_icon(size: int):
        if size not in pwa.SIZES:
            return PlainTextResponse("not found", status_code=404)
        return Response(pwa.icon_png(size), media_type="image/png", headers={"Cache-Control": "public, max-age=86400"})

    def catalog_page(request: Request, status_code: int = 200, error: str = ""):
        a = request.state.acct
        with w.conn() as c:
            apps = store.list_apps(c, a.id)
            nightly = (store.get_state(c, "nightly_last"), result_for(store.get_state(c, "nightly_result"), a.email))
            busy = store.has_active_jobs(c, a.id)
            waiting = {x.app_id: store.waiting_reason(c, a.id, x.app_id) for x in apps if x.status == "queued"}
            refreshing, refresh_error, _ = store.refresh_status(c, a.id)
            checking, last = store.removed_progress(c, a.id)
            updated = store.updated_ids(c, a.id)
        banners = [error] if error else []
        try:
            free = jobs.free_space(env)
        except jobs.ArchiveUnavailable:
            banners.append("Архив недоступен: установка и скачивание не работают — смонтирован ли он?")
        else:
            if free < jobs.BANNER_FREE:
                banners.append(f"Мало места: свободно {free / GB:.1f} ГБ.")
        since = datetime.fromisoformat(now()) - timedelta(days=NEW_VERSION_DAYS)
        if core is not None:
            status_map, fresh, counts, checkable = core.apple_status(apps, updated, since)
            statuses = json.dumps(status_map)
        else:
            statuses = json.dumps({str(x.app_id): x.status for x in apps})
            fresh = {x.app_id for x in apps if (x.previous is not None or x.app_id in updated)
                     and datetime.fromisoformat(x.current["downloaded_at"]) >= since}
            # метки над списком — те же условия, что у фильтров filter_shelf; только ненулевые
            counts = {"recent": len(fresh),
                      "errors": sum(x.status in ("error", "nolicense") or x.check_result == "error" for x in apps),
                      "active": sum(x.status in ("queued", "downloading") for x in apps)}
            checkable = any(x.current is not None and x.status in ("ok", "error") for x in apps)
        state_links = [(mode, label, counts[mode]) for mode, label in STATE_LINKS if counts[mode]]
        apps, filters = filter_shelf(apps, request, fresh)
        return w.page(request, "catalog.html", "catalog", status_code, apps=apps, banners=banners, nightly=nightly,
                      refreshing=refreshing, refresh_error=refresh_error, last=last,
                      progress=progress_text(checking) if checking else "",
                      busy=busy, statuses=statuses, fresh=fresh, waiting=waiting, status_url=f"/api/status?account={a.id}", **filters,
                      public_url=lambda d, f: cfg.shelf_url(a, d, f), state_links=state_links, checkable=checkable,
                      pin_snapshot=store.pin_snapshot, filter_action="/", filter_target={"os": "apple", "account": a.id},
                      page_url="/?" + urlencode({**dict(request.query_params), "os": "apple", "account": a.id}))

    @app.get("/", response_class=HTMLResponse)
    def catalog(request: Request, explicit: str = Query("", alias="os")):
        """Раздел по умолчанию (spec 2026-10-28 §5): телефон Android — Android-раздел; ?os=apple — Apple и на нём.
        Apple ID у вошедших нет — Apple-раздел пуст: «Аккаунты» с «Добавить Apple ID»."""
        if android.default_section(request.headers.get("user-agent", ""), request.cookies.get(android.OS_COOKIE),
                                   explicit or None) == "android":
            return back("/android")
        if request.state.acct is None and not explicit and not request.cookies.get(android.OS_COOKIE):
            return back("/android")
        resp = catalog_page(request) if request.state.acct else back("/apple")
        if explicit == "apple":
            android.set_section(w, resp, "apple")
        return resp

    @app.get("/theme")
    def theme(request: Request, set: str = "", back_url: str = Query("", alias="back")):
        """Тема: light / dark / auto (как в системе). Возврат на ту же страницу."""
        resp = back(back_to(request, back_url))
        if set in THEMES:
            resp.set_cookie("theme", set, max_age=10 * 365 * 86400, samesite="lax", secure=w.secure)
        else:
            resp.delete_cookie("theme")
        return resp

    @app.get("/apps/{app_id}/qr.png")
    def apple_qr(request: Request, app_id: int, version: int = 0):
        if not 0 < app_id < 1 << 63 or not 0 <= version < 1 << 63:
            return not_found()
        a = request.state.acct
        with w.conn() as c:
            saved = (store._version_row(c, a.id, app_id, version) if version else
                     store.current_version(c, a.id, app_id))
        if saved is None:
            return not_found()
        url = "itms-services://?action=download-manifest&url=" + cfg.shelf_url(a, saved["dir"], "manifest.plist")
        return Response(qr_png(url), media_type="image/png", headers={"Cache-Control": "private, no-store"})

    def matches(needle: str, alias: dict, app_id: int, *texts: str) -> bool:
        if exact := parse_app_id(needle):
            return app_id == exact
        return any(needle in t.casefold() for t in texts) or needle in alias.get(app_id, "")

    @app.get("/history", response_class=HTMLResponse)
    def history(request: Request, q: str = "", sort: str = "name", dir: str = ""):
        aid = request.state.acct.id
        with w.conn() as c:
            rows = store.list_purchases(c, aid)
            published = {x.app_id: x for x in store.list_apps(c, aid)}
            refreshed = store.history_refreshed_at(c, aid)
            refreshing, refresh_error, refresh_error_at = store.refresh_status(c, aid)
            busy = store.has_active_jobs(c, aid)
            checking, _ = store.removed_progress(c, aid)
        needle = q.strip().casefold()  # в Python: lower()/LIKE SQLite кириллицу не понимают
        alias = removed.search_terms() if needle else {}
        sort = sort if sort in HISTORY_SORTS else "name"
        label, default_dir, key = HISTORY_SORTS[sort]
        dir = dir if dir in ("asc", "desc") else default_dir
        if core is not None:
            rows = core.history(rows, needle, alias, sort, dir == "desc", parse_app_id(needle))
        else:
            if needle:
                rows = [r for r in rows if matches(needle, alias, r["app_id"], r["name"], r["bundle_id"])]
            rows = sorted(rows, key=lambda r: (r["name"].casefold(),))  # стабильный второй ключ — название
            rows = sorted(rows, key=key, reverse=dir == "desc")
        links = []
        for k, (lbl, kdir, _) in HISTORY_SORTS.items():
            ndir = ("asc" if dir == "desc" else "desc") if k == sort else kdir
            links.append((lbl, "/history?" + urlencode({"q": q, "sort": k, "dir": ndir, "account": aid}),
                          ("↓" if dir == "desc" else "↑") if k == sort else ""))
        return w.page(request, "history.html", "history", published=published, rows=rows, q=q, refreshed=refreshed, busy=busy,
                      refreshing=refreshing, refresh_error=refresh_error, refresh_error_at=refresh_error_at,
                      progress=progress_text(checking) if checking else "", sort=sort, dir=dir, sort_links=links,
                      status_url=f"/api/status?account={aid}",
                      page_url="/history?" + urlencode({"account": aid, "q": q, "sort": sort, "dir": dir}))

    def blocked_page(request: Request, q: str = "", status_code: int = 200, add_error: str = "", add_ref: str = "",
                     shown: str = ""):
        aid = request.state.acct.id
        catalog = removed.load()
        with w.conn() as c:
            rows = {r["app_id"]: r for r in store.list_purchases(c, aid)}
            no_license = store.no_license_ids(c, aid)
            published = {x.app_id: x for x in store.list_apps(c, aid)}
            refreshing, _, _ = store.refresh_status(c, aid)
            busy = store.has_active_jobs(c, aid)
            progress, last = store.removed_progress(c, aid)
            deferred = store.removed_retry_status(c, aid)
        # техническая ошибка в последней проверке и в идущей: до id, ещё не спрошенного заново, идущая не дошла;
        # спрошенный заново стал «есть» или «нет в аккаунте» — эти статусы сильнее
        failed = set(deferred) | {i for p in (last, progress) if p for i in p.get("failed", [])}
        if core is not None:
            items = core.blocked_rows(catalog, rows, no_license, failed, published, deferred)
            needle = q.strip().casefold()
            items, counts, shown = core.blocked(items, shown, needle, parse_app_id(needle))
        else:
            items = []
            for e in catalog:
                row = rows.get(e["id"])
                # добавленное по ссылке (manual) — не покупка, пока лицензию не подтвердит скачивание или справочник
                if row is not None and row["source"] != "manual" and e["id"] not in no_license:
                    status = "owned"
                else:
                    status = "missing" if e["id"] in no_license else "failed" if e["id"] in failed else "unknown"
                # имя строки — только из IPA или DAAP (есть bundle id); заглушка по ссылке — «App Store <id>»
                items.append({"id": e["id"], "name": row["name"] if row is not None and row["bundle_id"] else e["name"],
                              "catalog_name": e["name"], "aliases": " ".join(e.get("aliases", [])),
                              "version": row["version"] if row is not None else "",
                              "version_at": row["version_at"] if row is not None else "", "status": status,
                              "published": e["id"] in published, "deferred": deferred.get(e["id"], "")})
            counts = {s: sum(1 for i in items if i["status"] == s) for s in ("owned", "missing", "unknown", "failed")}
            # фильтр по состоянию; по умолчанию — что есть в аккаунте, если есть, иначе всё
            if shown not in BLOCKED_FILTERS:
                shown = "owned" if counts["owned"] else "all"
            if shown != "all":
                items = [i for i in items if i["status"] == shown]
            needle = q.strip().casefold()
            if exact := parse_app_id(needle):
                items = [i for i in items if i["id"] == exact]
            elif needle:
                items = [i for i in items if needle in i["name"].casefold() or needle in i["catalog_name"].casefold()
                         or needle in i["aliases"]]
            order = {"owned": 0, "failed": 1, "unknown": 1, "missing": 2}
            items.sort(key=lambda i: (order[i["status"]], i["name"].casefold()))
        filters = [(s, label, counts[s] if s != "all" else sum(counts.values()))
                   for s, label in BLOCKED_FILTERS.items() if s != "failed" or counts[s] or shown == s]
        return w.page(request, "blocked.html", "blocked", status_code, items=items, counts=counts, q=q,
                      shown=shown, filters=filters, published=published,
                      checking=refreshing == "check_removed", busy=busy, add_error=add_error, add_ref=add_ref,
                      progress=progress_text(progress) if progress else "",
                      last=last and {"at": last["at"], "text": counts_text(last)},
                      status_url=f"/api/status?account={aid}",
                      page_url="/blocked?" + urlencode({"account": aid, "q": q, "status": shown}))

    @app.get("/blocked", response_class=HTMLResponse)
    def blocked(request: Request, q: str = "", status: str = ""):
        return blocked_page(request, q, shown=status)

    @app.post("/blocked/check")
    def blocked_check(request: Request):
        with w.conn() as c:
            store.enqueue_once(c, request.state.acct.id, "check_removed", None, now())
        return done(request, f"/blocked?account={request.state.acct.id}")

    @app.post("/blocked/add", response_class=HTMLResponse)
    def add_by_link(request: Request, ref: str = Form(""), q: str = Form(""), status: str = Form("")):
        app_id = parse_app_id(ref)
        if app_id is None:
            return blocked_page(request, q, 400, shown=status, add_ref=ref,
                                add_error="Не похоже на ссылку App Store или ID — пример: apps.apple.com/ru/app/…/id492224193")
        with w.conn() as c:
            store.add_manual(c, request.state.acct.id, app_id, now())
        return done(request)

    @app.post("/history/refresh")
    def refresh(request: Request):
        aid = request.state.acct.id
        with w.conn() as c:
            store.enqueue_once(c, aid, "refresh_history", None, now())
            store.enqueue_once(c, aid, "check_removed", None, now())  # удалённые из App Store — по справочнику
        return done(request, f"/history?account={aid}")

    @app.post("/apps/batch")
    def publish_selected(request: Request, ids: list[int] = Form([]), confirm: str = Form(""),
                         target: str = Form("", alias="back")):
        a = request.state.acct
        target = safe_next(target)
        with w.conn() as c:
            wanted = set(ids)
            if core is not None:
                rows = core.publish_batch(c, store, a.id, wanted, confirm == "1", now)
            else:
                rows = [r for r in store.list_purchases(c, a.id) if r["app_id"] in wanted and not r["published"]]
                if confirm == "1":
                    for row in rows:
                        store.publish(c, a.id, row["app_id"], now())
            if confirm == "1":
                return done(request, target)
        return w.page(request, "confirm.html", "history", question=f"Публикация для {a.email}",
                      batch=rows, action="/apps/batch", button=f"Опубликовать {len(rows)}", cancel=target,
                      hidden={"back": target, "confirm": 1}, refused=not rows,
                      error="" if rows else "Нет выбранных покупок, которые ещё можно опубликовать.")

    @app.post("/apps/{app_id}/publish")
    def publish(request: Request, app_id: int, back_url: str = Form("", alias="back")):
        """Возврат — на список, с которого публиковали («Покупки», «Удалённые» с поиском, фильтром и сортировкой):
        публикуют подряд несколько. Только свой путь; без него — каталог."""
        aid = request.state.acct.id
        with w.conn() as c:
            if not store.has_purchase(c, aid, app_id):  # чужое или несуществующее — как нет
                return gone(request, "Покупка не найдена на этой полке.")
            store.publish(c, aid, app_id, now())
        target = safe_next(back_url)
        return done(request, target) if target != "/" else done(request)

    @app.post("/apps/{app_id}/retry")
    def retry(request: Request, app_id: int):
        aid = request.state.acct.id
        with w.conn() as c:
            if not store.has_app(c, aid, app_id):
                return gone(request)
            store.retry(c, aid, app_id, now())
        return done(request)

    @app.post("/apps/check")
    def check_all(request: Request):
        """«Проверить обновления всех» активной полки: повторное нажатие заданий не плодит."""
        with w.conn() as c:
            store.check_updates(c, request.state.acct.id, now())
        return done(request)

    @app.post("/apps/{app_id}/check")
    def check_update(request: Request, app_id: int):
        aid = request.state.acct.id
        with w.conn() as c:
            if not store.has_app(c, aid, app_id):  # чужое или не опубликованное — как нет
                return gone(request)
            store.check_update(c, aid, app_id, now())
        return done(request)

    def unpublish_page(request: Request, app_id: int, changed: bool = False):
        """Подтверждение «Снять с публикации»: удаляются все версии, и закреплённые тоже, — их список с размерами."""
        aid = request.state.acct.id
        with w.conn() as c:
            item, rows = store.app_removal(c, aid, app_id)
        if item is None:
            return gone(request)
        roles = {"current": "текущая", "previous": "предыдущая", "kept": "сохранённая"}
        versions = [{"name": v["version"], "size": v["size"],
                     "notes": [roles[v["role"]]] + (["закреплена"] if v["pinned"] else [])}
                    for v in rows]
        name = item["name"]
        return w.page(request, "confirm.html", "catalog", 409 if changed else 200,
                      error="Публикация изменилась. Проверьте версии и подтвердите снятие заново." if changed else "",
                      question=f"Снять с публикации «{name}»? Файлы IPA и ссылки установки всех версий удалятся, "
                               "включая закреплённые." if versions else f"Снять с публикации «{name}»?",
                      versions=versions, action=f"/apps/{app_id}/unpublish", button="Снять с публикации",
                      cancel=APPLE_HOME, hidden={"confirm": "1", "snapshot": store.removal_snapshot(aid, app_id, item, rows)})

    @app.get("/apps/{app_id}/unpublish", response_class=HTMLResponse)
    def confirm_unpublish(request: Request, app_id: int):
        return unpublish_page(request, app_id)

    @app.post("/apps/{app_id}/unpublish", response_class=HTMLResponse)
    def unpublish(request: Request, app_id: int, confirm: str = Form(""), snapshot: str = Form("")):
        if confirm != "1":  # форма открытой до подтверждения страницы — сначала вопрос
            return unpublish_page(request, app_id)
        a = request.state.acct
        with w.conn() as c:
            if not store.has_app(c, a.id, app_id):
                return gone(request)
            try:
                if not jobs.unpublish(cfg, c, a, app_id, snapshot):
                    return unpublish_page(request, app_id, changed=True)
            except jobs.ArchiveUnavailable:
                return catalog_page(request, 503, UNPUBLISH_ARCHIVE_DOWN)
            except jobs.AccountBusy:  # общий замок скачивания держит чужая загрузка IPA или APK
                return catalog_page(request, 503, SHELF_BUSY)
        return done(request)

    def change_version(request: Request, app_id: int, version_id: int, fn, *, archive_error=PIN_ARCHIVE_DOWN,
                       missing=None):
        """Изменение версии может удалить файл: архив недоступен — 503 и ничего не тронуто."""
        a = request.state.acct
        try:
            jobs._archive(cfg)
        except jobs.ArchiveUnavailable:
            return catalog_page(request, 503, archive_error)
        with w.conn() as c:
            try:
                if not fn(cfg, c, a, app_id, version_id):
                    return missing() if missing else gone(request, "Версия не найдена: её уже удалили или заменили.")
            except jobs.ArchiveUnavailable:  # шара отвалилась во время доделки прерванного переноса полки
                return catalog_page(request, 503, archive_error)
            except jobs.AccountBusy:
                return catalog_page(request, 503, SHELF_BUSY)
        return done(request)

    def change_pin(request, app_id, version_id, snapshot, confirm, *, unpin):
        action, fn, label = (("unpin", jobs.unpin_version, "Снять закрепление") if unpin
                             else ("pin", jobs.pin_version, "Закрепить"))

        def verify():
            aid = request.state.acct.id
            with w.conn() as c:
                row = store._version_row(c, aid, app_id, version_id)
                pinned = store.pinned_versions(c, aid, app_id)
            if row is None:
                return gone(request, "Версия не найдена: её уже удалили или заменили.")
            current = store.pin_snapshot(row, pinned)
            versions = [{"name": v["version"], "size": v["size"], "notes": ["файл IPA будет удалён"]}
                        for v in store.pin_drops(row, pinned, unpin=unpin)]
            changed = current != snapshot
            return w.page(request, "confirm.html", "catalog", 409 if changed else 200,
                          question=f"{label} версию {row['version']}?", button=label, versions=versions,
                          error="Версия или закрепление изменились. Подтвердите действие заново." if changed else "",
                          action=f"/apps/{app_id}/versions/{version_id}/{action}", cancel=APPLE_HOME,
                          hidden={"snapshot": current, "confirm": "1"})

        return change_version(request, app_id, version_id,
                              lambda cfg, c, a, app_id, vid: fn(cfg, c, a, app_id, vid, snapshot,
                                                                  confirm_drop=confirm == "1"),
                              missing=verify)

    @app.post("/apps/{app_id}/versions/{version_id}/pin", response_class=HTMLResponse)
    def pin(request: Request, app_id: int, version_id: int, snapshot: str = Form(""), confirm: str = Form("")):
        return change_pin(request, app_id, version_id, snapshot, confirm, unpin=False)

    @app.post("/apps/{app_id}/versions/{version_id}/unpin", response_class=HTMLResponse)
    def unpin(request: Request, app_id: int, version_id: int, snapshot: str = Form(""), confirm: str = Form("")):
        return change_pin(request, app_id, version_id, snapshot, confirm, unpin=True)

    def remove_page(request: Request, app_id: int, version_id: int, changed: bool = False):
        """Подтверждение удаления старой версии. changed — подтверждали другой снимок (версию закрепили или заменили
        в другой вкладке): 409 и вопрос заново, с текущим снимком. Версии нет — страница 404 с путём назад."""
        with w.conn() as c:
            row = store.old_version(c, request.state.acct.id, app_id, version_id)
        if row is None:
            return w.page(request, "confirm.html", "catalog", 404, refused=True, cancel=APPLE_HOME,
                          question="Версия не найдена: её уже удалили, или она стала текущей.")
        pinned = " Закрепление будет снято." if row["pinned"] else ""
        return w.page(request, "confirm.html", "catalog", 409 if changed else 200,
                      question=f"Удалить версию {row['version']} приложения «{row['app_name']}»? "
                               f"Файл IPA и ссылка установки этой версии удалятся.{pinned}",
                      error="Версия изменилась, пока страница была открыта, — проверьте и подтвердите снова."
                      if changed else "",
                      action=f"/apps/{app_id}/versions/{version_id}/remove", button="Удалить версию",
                      cancel=APPLE_HOME,
                      hidden={"snapshot": store.version_snapshot(row)})

    @app.get("/apps/{app_id}/versions/{version_id}/remove", response_class=HTMLResponse)
    def remove_version_page(request: Request, app_id: int, version_id: int):
        return remove_page(request, app_id, version_id)

    @app.post("/apps/{app_id}/versions/{version_id}/remove", response_class=HTMLResponse)
    def remove_version(request: Request, app_id: int, version_id: int, snapshot: str = Form("")):
        if not snapshot:
            return PlainTextResponse("Подтвердите удаление на странице версии", status_code=400)
        return change_version(request, app_id, version_id,
                              lambda cfg, c, acct, aid, vid: jobs.remove_version(cfg, c, acct, aid, vid, snapshot),
                              archive_error="Архив недоступен — удалить версию сейчас нельзя",
                              missing=lambda: remove_page(request, app_id, version_id, changed=True))

    @app.get("/api/status")
    def api_status(request: Request):
        aid = request.state.acct.id
        with w.conn() as c:  # session — из проверки входа: Apple ID могли удалить до этой строки
            status = {"busy": store.has_active_jobs(c, aid), "session": request.state.acct.session,
                      "apps": {str(x.app_id): x.status for x in store.list_apps(c, aid)}}
            progress, _ = store.removed_progress(c, aid)  # только активной полки: чужие Apple ID не видны
            refreshing = store.refresh_status(c, aid)[0]
            if refreshing:
                status["refreshing"] = refreshing
        if progress:
            status["progress"] = {**{k: progress[k] for k in ("done", "total", "added", "missing", "errors")},
                                  "text": progress_text(progress)}
        return JSONResponse(status)

    signin.register_routes(app, w)
    # TLS-контекст Http — десятки мс: без настроек Google он не нужен, маршруты /google/* тогда отвечают 404
    google_signin.register_routes(app, w, google_http or (net.Http() if cfg.google_enabled else None))
    accounts.register_routes(app, w)
    fourpda_web.register_routes(app, w, fourpda_sessions, fourpda_browser)
    admin.register_routes(app, w)
    android.register_routes(app, w)
    return app


def main() -> FastAPI:
    """uvicorn --factory appshelf.web.app:main — окружение читается при старте службы, не при импорте. Переход схемы —
    тоже при старте: данные версии 1 без APPSHELF_OWNER не дают службе подняться (MigrationError в журнале).
    До обработчика заданий — перенос каталогов полок на случайные токены (jobs.move_shelves)."""
    cfg = from_env()
    jobs.check_user(cfg)
    with closing(store.connect(cfg.db, cfg.owner_email)) as c:
        jobs.move_shelves(cfg, c)
    return create_app(cfg, lambda acct: ipatool.for_account(cfg, acct))
