"""Раздел Android панели (spec 2026-10-28 §5 «Раздел по умолчанию», §6, §8, §10): каталог Android-полки, «Добавить»
(RuStore, Google Play, ссылка, свой файл), действия карточки. Две области с одними обработчиками (Scope): своя полка — активного
участника раздела (request.state.who, выбор — /who/<id>), публичная — одна на сервер: читают все вошедшие, меняет и задаёт PIN только
владелец. Пакет ищется только на полке области, чужой — 404. Скачивает обработчик заданий (android.fetch.run_job),
страница проверяет доступ и состав доставки Google Play перед постановкой задания."""
from __future__ import annotations

import base64
import json
import re
import secrets
import threading
import urllib.parse
from contextlib import nullcontext
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path

from anyio import to_thread
from fastapi import Depends, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import HTMLResponse, JSONResponse, PlainTextResponse, RedirectResponse, Response, StreamingResponse

from .._native import core
from .. import apk, ipatool, jobs, notify, people, store, webauth
from ..android import db, fdroid_index, fetch, forge, github, links, net, pin, play
from ..config import GB
from ..nightly import SEP
from .admin import owner_only
from .common import TEMPLATES, WHO_COOKIE, back, filter_shelf, mutation_url, qr_png

OS_COOKIE = "appshelf_os"   # раздел, открытый последним: apple | android — для компьютера (spec §5)
SOURCES = {"rustore": "RuStore", "link": "сайт", "upload": "свой файл", "play": "Google Play",
           "appgallery": "AppGallery", "fdroid": "F-Droid", "fdroid_archive": "Архив F-Droid",
           "izzy": "F-Droid · IzzyOnDroid", "github": "GitHub", "apkpure": "APKPure", "fourpda": "4PDA",
           **forge.NAMES}
NEW_VERSION_DAYS = 7
ARCHIVE_DOWN = "Архив недоступен — изменить полку сейчас нельзя"
TOO_BIG = "Файл больше 1 ГБ — такой не принимается"
NO_ROOM = "На сервере сейчас мало места для этого файла — повторите позже"
MAX_URL = 2000
PIN_FORMAT = "PIN — 6 цифр, только цифры 0–9"
PIN_BUSY = "Идёт скачивание — попробуйте через минуту: PIN не изменён"
NEED_PLAY = "Сначала подключите Google-аккаунт к Google Play на странице «Аккаунты»"
PLAY_PACKAGE = "Не похоже на ссылку Google Play или имя пакета"
BY_PACKAGE = ("rustore", "appgallery", "fdroid", "fdroid_archive", "izzy", "apkpure")
NOTICES = {fetch.SIGNER_DIFFERS: "подпись не как в RuStore", fetch.NOT_VERIFIED: "подпись не сверена"}
TOKEN_RE = re.compile(r"^[0-9a-f]{32}$")   # токен каталога полки (db.ensure_shelf)


@dataclass(frozen=True)
class Scope:
    prefix: str    # адреса страниц и форм области
    nav: str       # вкладка каталога
    public: bool   # публичная полка: менять — только владельцу


MINE = Scope("/android", "a_catalog", False)
PUBLIC = Scope("/android/public", "a_public", True)


def is_owner(request: Request) -> bool:
    return any(u.role == people.OWNER for u in request.state.users)


def _owner_shelf(c, request: Request):
    owner = next((u for u in request.state.users if u.role == people.OWNER), None)
    return db.shelf_for_user(c, owner.id) if owner is not None else None


def default_section(user_agent: str, cookie: str | None, explicit: str | None) -> str:
    """?os= → он; телефон Android → android, iPhone/iPad/iPod → apple; иначе раздел, открытый последним, или apple."""
    if core is not None:
        return core.section(user_agent, cookie, explicit)
    if explicit in ("apple", "android"):
        return explicit
    if "Android" in user_agent:
        return "android"
    if any(d in user_agent for d in ("iPhone", "iPad", "iPod")):
        return "apple"
    return cookie if cookie in ("apple", "android") else "apple"


def set_section(w, resp, section: str) -> None:
    resp.set_cookie(OS_COOKIE, section, max_age=10 * 365 * 86400, samesite="lax", secure=w.secure)


def play_package(text: str) -> str:
    """Ссылка Google Play (https://play.google.com/store/apps/details?id=<пакет>) или само имя пакета → пакет; не
    то — ""."""
    text = text.strip()
    if "://" in text:
        try:
            u = urllib.parse.urlsplit(text)
        except ValueError:
            return ""
        if u.scheme != "https" or u.hostname != "play.google.com" or u.path.rstrip("/") != "/store/apps/details":
            return ""
        text = urllib.parse.parse_qs(u.query).get("id", [""])[0]
    return text if apk.PACKAGE_RE.fullmatch(text) else ""


def nightly_part(result: str) -> str:
    return next((p for p in result.split(SEP) if p.startswith("Android:")), "")


def _app_file(token: str, file: str) -> str | None:
    if core is not None:
        return core.src_app_file(token, file)
    package = file.removesuffix(".apk")
    if file.endswith(".apk") and apk.PACKAGE_RE.fullmatch(package) and TOKEN_RE.fullmatch(token):
        return package
    return None


def _job_view(j, filename: str = "", *, edit: bool = True) -> dict:
    """filename — имя файла докачки (android_uploads), если в задании его нет: подпись вместо «Свой файл»."""
    p = db.job_payload(j)
    if core is not None:
        return core.src_job_view(j, p, filename, edit)
    private_link = not edit and p.get("source") == "link"
    ref = p.get("ref", "") if j["kind"] == "add" and not private_link else ""
    title = (p.get("name") or ref or p.get("filename") or filename or ("APK по ссылке" if private_link else "Свой файл"))
    return {"id": j["id"], "status": j["status"], "error": "источник недоступен" if private_link else j["error"],
            "title": title, "query": ref,
            "split_only": p.get("split_only", False), "alternatives": p.get("alternatives", [])}


def _fresh(apps, now: str, updated: set[str]) -> set[str]:
    """Метка «новая версия»: текущая скачана за NEW_VERSION_DAYS и пришла обновлением — есть предыдущая или
    (её удалили вручную) метка ротации db.updated_packages."""
    since = datetime.fromisoformat(now) - timedelta(days=NEW_VERSION_DAYS)
    if core is not None:
        return core.src_fresh(apps, updated, since, datetime.fromisoformat)
    return {a.package for a in apps if (a.previous is not None or a.package in updated)
            and datetime.fromisoformat(a.current["available_at"] or a.current["downloaded_at"]) >= since}


def _lock_mail(until: str, base: str) -> str:
    return (f"За сутки на публичной Android-полке введено {pin.ALL_LIMIT} неверных PIN с разных адресов: ввод PIN "
            f"закрыт для новых гостей до {until[:16].replace('T', ' ')} UTC. Гости, уже вводившие PIN, полку видят.\n\n"
            f"Открыть сразу — «Открыть ввод PIN» на публичной полке: Android → меню «Полка» → «Публичная» ({base}/android/public) или смена "
            f"PIN там же; если PIN мог утечь — смените его.")



def register_routes(app, w) -> None:
    app.state.searches = {}
    _register_scope(app, w, MINE)
    public_page = _register_scope(app, w, PUBLIC)
    cfg, owner = w.cfg, [Depends(owner_only)]

    def preview_page(request, package, error='', status=200, selected=None):
        with w.conn() as c:
            c.execute("BEGIN")  # One read snapshot for the comparison, without creating or modifying shelves.
            source = _owner_shelf(c, request)
            original = db.get_app(c, source.id, package) if source else None
            if original is None:
                return PlainTextResponse('not found', status_code=404)
            plan = db.copy_preview(c, source, db.public_shelf(c), package)
        return w.page(request, 'public_copy.html', 'a_public_add', status, package=package, plan=plan,
                      error=error, sources=SOURCES, selected=db.copy_default(plan) if selected is None else selected,
                      incoming=db.copy_client_versions(row["v"] for row in plan["rows"] if row["add"]),
                      saved=db.copy_client_versions(plan["saved"]))

    @app.get('/android/public/add/from-shelf', dependencies=owner)
    def preview_from_shelf(request: Request, package: str = ''):
        return preview_page(request, package)

    @app.post("/android/public/add/from-shelf", dependencies=owner)
    def add_from_shelf(request: Request, package: str = Form(""), snapshot: str = Form(""),
                       digest: list[str] = Form(default=[])):
        with w.conn() as c, store.tx(c):
            source = db.shelf_for_user(c, request.state.who.id) if request.state.who.role == people.OWNER else None
            original = db.get_app(c, source.id, package) if source is not None else None
            if original is None:
                return PlainTextResponse("not found", status_code=404)
            if original["paid"]:
                return public_page(request, 400, "Купленное в Google Play нельзя добавлять на публичную полку")
            if db.current_version(c, source.id, package) is None:
                return public_page(request, 409, "Сначала дождитесь скачивания приложения на свою полку")
            target = db.public_shelf(c)
            plan = db.copy_preview(c, source, target, package)
            selected = db.copy_selection(plan, set(digest))
            if core is not None:
                error = core.src_public_selection(
                    plan["snapshot"], snapshot, set(digest), [(v["sha256"], v["signer"]) for v in selected],
                    db.copy_signer(plan, selected) if selected else "")
            elif not snapshot or plan["snapshot"] != snapshot or {v["sha256"] for v in selected} != set(digest):
                error = "Версии изменились. Проверьте сравнение и подтвердите заново"
            elif not selected:
                error = "Выберите версии для копирования"
            elif sum(v["signer"] != db.copy_signer(plan, selected) for v in selected) > 1:
                error = "Можно скопировать только один APK с другой подписью за раз. Измените выбор"
            else:
                error = ""
            if not error:
                target = db.ensure_public_shelf(c, w.now())
                payload = {"from_shelf": source.id, "snapshot": snapshot, "digests": sorted(set(digest)),
                           "name": original["name"], "labels": {v["sha256"]: db.build_label(v) for v in selected}}
                active = c.execute("SELECT kind, payload FROM android_jobs WHERE shelf_id=? AND package=? "
                                   "AND status IN ('queued','running')", (target.id, package)).fetchall()
                if not active:
                    db.enqueue(c, target.id, "copy", w.now(), package=package, payload=payload)
                duplicate = len(active) == 1 and active[0]["kind"] == "copy" and db.job_payload(active[0]) == payload
                error = "Дождитесь завершения задания по этому приложению, затем повторите копирование" if active and not duplicate else ""
        if error:
            return preview_page(request, package, error, 409, selected=set(digest))
        return back(PUBLIC.prefix)

    @app.post("/android/public/pin", response_class=HTMLResponse, dependencies=owner)
    def set_pin(request: Request, value: str = Form("", alias="pin")):
        """PIN и намерение сменить токен каталога — одной транзакцией; перенос файлов после COMMIT.
        Занята полка или архив недоступен — PIN прежний, прерванный перенос доделает запуск службы."""
        if not pin.valid_pin(value):
            return public_page(request, 400, PIN_FORMAT)
        error = None
        with w.conn() as c:
            shelf = db.public_shelf(c)
            try:
                if pin.is_set(c) and shelf is not None:
                    fetch.rotate_shelf(cfg, c, shelf.id, transaction=pin.setting(c, value, w.now()))
                else:
                    pin.set_pin(c, value, w.now())
            except jobs.AccountBusy:
                error = (409, PIN_BUSY)
            except jobs.ArchiveUnavailable:
                error = (503, ARCHIVE_DOWN)
        return public_page(request, *error) if error else back(PUBLIC.prefix)

    @app.post("/android/public/pin/reopen", dependencies=owner)
    def reopen(request: Request):
        with w.conn() as c:
            pin.reopen(c)
        return back(PUBLIC.prefix)

    def guest_target(request):
        query = urllib.parse.urlencode({k: request.query_params[k] for k in ("q", "filter", "source")
                                        if k in request.query_params})
        return "/p?" + query if query else "/p"

    def guest_page(request: Request, status_code: int = 200, error: str = ""):
        """Страница гостя (spec §8): вне входа в панель — middleware её пропускает, request.state пуст. Список видят
        гость с действующей cookie и вошедший участник; остальным — форма PIN, пока ввод не закрыт всем."""
        with w.conn() as c:
            shelf = db.public_shelf(c)
            if shelf is None or not pin.is_set(c):
                return w.page(request, "guest.html", "guest", status_code, configured=False, page_url="/p")
            if shelf.shelf_next:
                return PlainTextResponse("Полка временно недоступна, попробуйте позже", status_code=503)
            guest = pin.guest_ok(w.key, w.cookie(request, pin.COOKIE), pin.epoch(c), w.now())
            closed = pin.closed_until(c, w.now())
            if not guest and w.person(request) is None:
                return w.page(request, "guest.html", "guest", status_code, configured=True, allowed=False,
                              closed=closed, error=error, guest_target=guest_target(request), page_url=guest_target(request))
            apps = [a for a in db.list_apps(c, shelf.id) if fetch.available(cfg, shelf, a.current)]
            updated = db.updated_packages(c, shelf.id)
        fresh = _fresh(apps, w.now(), updated)
        apps, filters = filter_shelf(apps, request, fresh, android=True)
        return w.page(request, "guest.html", "guest", status_code, configured=True, allowed=True, guest=guest, page_url=guest_target(request), **filters,
                      closed=closed, error=error, apps=apps, fresh=fresh,
                      sources=SOURCES, notices=NOTICES, android_version=apk.android_version,
                      apk_name=fetch.apk_name, build_label=db.build_label,
                      missing={v["id"] for a in apps for v in a.versions if not fetch.available(cfg, shelf, v)},
                      app_url=lambda package: fetch.app_url(cfg, shelf, package),
                      url=lambda d, f: fetch.file_url(cfg, shelf, d, f))

    @app.get("/p", response_class=HTMLResponse)
    def guest(request: Request):
        return guest_page(request)

    @app.post("/p/forget")
    def guest_forget():
        resp = back("/p")
        w.delete_cookie(resp, pin.COOKIE)
        return resp

    @app.post("/p", response_class=HTMLResponse)
    def guest_pin(request: Request, value: str = Form("", alias="pin")):
        key = pin.client_key(request.headers.get("x-forwarded-for"), request.client.host if request.client else None)
        with w.conn() as c:
            shelf = db.public_shelf(c)
            if shelf is None or shelf.shelf_next or not pin.is_set(c):
                return guest_page(request)
            epoch = pin.epoch(c)  # до проверки: PIN сменили посередине — cookie прежней эпохи, гость введёт заново
            a = pin.try_pin(c, key, value, w.now())
            if a.just_closed:
                notify.once(c, pin.MAIL_KEY, "appshelf: ввод PIN публичной полки закрыт",
                            _lock_mail(a.until, cfg.public_base), w.env.send, cfg.mail_to, w.now())
        if a.result == "ok":
            resp = back(guest_target(request))
            w.set_cookie(resp, pin.COOKIE, pin.guest_cookie(w.key, epoch, w.now()), pin.GUEST_DAYS * 86400)
            return resp
        if a.result == "wrong":
            return guest_page(request, 401, f"Неверный PIN, осталось попыток: {a.left}")
        if a.result == "format":
            return guest_page(request, 400, "PIN — 6 цифр")
        if a.result == "ip_blocked":
            left = datetime.fromisoformat(a.until) - datetime.fromisoformat(w.now())
            minutes = max(1, -(-int(left.total_seconds()) // 60))
            return guest_page(request, 429, f"Слишком много попыток с этого адреса, попробуйте через {minutes} мин")
        return guest_page(request, 429)  # closed: страница сама скажет «ввод временно закрыт»

    @app.get("/apk/{token}/{file}")
    def app_link(token: str, file: str, version: int = 0):
        """Ссылка на приложение: последняя версия либо явно выбранная сохранённая. Без входа,
        как сами файлы /d/: секрет — токен каталога полки, его смена (rotate-token, смена PIN) гасит и ссылку."""
        package = _app_file(token, file)
        if not package:
            return PlainTextResponse("not found", status_code=404)
        with w.conn() as c:
            shelf = db.shelf_by_token(c, token)
            v = db.downloadable_version(c, shelf.id, package, version) if shelf is not None and not shelf.shelf_next else None
        if v is None:
            return PlainTextResponse("not found", status_code=404)
        if not fetch.available(cfg, shelf, v):
            return PlainTextResponse("Файл APK отсутствует или повреждён", status_code=503)
        return RedirectResponse(fetch.file_url(cfg, shelf, v["dir"], fetch.apk_name(package, v["version_name"])),
                                status_code=302)

    @app.get("/apk/{token}/{file}/qr.png")
    def app_qr(token: str, file: str, version: int = 0):
        package = _app_file(token, file)
        if not package:
            return PlainTextResponse("not found", status_code=404)
        with w.conn() as c:
            shelf = db.shelf_by_token(c, token)
            if (shelf is None or shelf.shelf_next
                    or not fetch.available(cfg, shelf, db.downloadable_version(c, shelf.id, package, version))):
                return PlainTextResponse("not found", status_code=404)
        link = fetch.app_url(cfg, shelf, package) + (f"?version={version}" if version else "")
        return Response(qr_png(link), media_type="image/png",
                        headers={"Cache-Control": "private, no-store"})

    @app.get("/api/android/status")
    def api_status(request: Request, public: int = 0):
        with w.conn() as c:
            shelf = db.public_shelf(c) if public else db.shelf_for_user(c, request.state.who.id)
            if shelf is None:
                return JSONResponse({"busy": False, "apps": {}})
            return JSONResponse({"busy": db.has_active(c, shelf.id),
                                 "apps": {a.package: a.status for a in db.list_apps(c, shelf.id)}})


def _register_scope(app, w, scope: Scope):
    """Маршруты области; возвращает страницу её каталога (для ответов с ошибкой)."""
    cfg, p = w.cfg, scope.prefix
    deps = [Depends(owner_only)] if scope.public else []  # POST публичной — только владельцу, иначе 403

    def not_found():
        return PlainTextResponse("not found", status_code=404)

    def shelf_back(request: Request):
        """Действие выполнено на полке из ?person= — её участник и становится активным: иначе ответ показал бы полку
        из cookie, которую могла переключить другая вкладка (как done() Apple-полок). Публичная полка одна — выбор
        участника она не трогает."""
        resp = back(p)
        if not scope.public:
            w.set_cookie(resp, WHO_COOKIE, str(request.state.who.id), webauth.COOKIE_AGE)
        return resp

    def shelf_of(c, request: Request):
        return db.public_shelf(c) if scope.public else db.shelf_for_user(c, request.state.who.id)

    def ensure(c, request: Request):
        """Полка появляется при первом добавлении."""
        if scope.public:
            return db.ensure_public_shelf(c, w.now())
        return db.ensure_shelf(c, request.state.who.id, w.now())

    from . import uploads as upload_web
    upload_web.register(app, w, scope, shelf_of, ensure)

    def google_accounts(c, request: Request) -> list:
        """Google-аккаунты, которыми качают из Play на полку области: своя — активного участника, публичная —
        владельца (spec §6.4)."""
        if not scope.public:
            return people.google_of(c, request.state.who.id)
        return [g for u in people.list_users(c) if u.role == people.OWNER for g in people.google_of(c, u.id)]

    def play_account(c, request, account, *, single=False):
        accounts = google_accounts(c, request)
        if core is not None:
            return core.src_play_account(accounts, account, single)
        choices = [g for g in accounts if g.play == "ok"]
        return next((g for g in choices if g.id == account or single and not account and len(choices) == 1), None)

    def own(c, request: Request, package: str):
        """(полка области, карточка пакета на ней); полки или карточки нет — None на их месте."""
        shelf = shelf_of(c, request)
        return shelf, db.get_app(c, shelf.id, package) if shelf is not None else None

    def catalog_page(request: Request, status_code: int = 200, error: str = ""):
        edit = not scope.public or is_owner(request)
        guest = None
        with w.conn() as c:
            shelf = shelf_of(c, request)
            apps = db.list_apps(c, shelf.id) if shelf is not None else []
            updated = db.updated_packages(c, shelf.id) if shelf is not None else set()
            space = store.version_space(c.execute("SELECT role, size, pinned, source FROM android_versions WHERE shelf_id=?",
                                                  (shelf.id,))) if shelf and edit and apps else None
            cards = {a.package for a in apps}
            # задания без карточки: ссылка и свой файл, пока пакет не известен, и их ошибки — до «Скрыть»
            files = dict(c.execute("SELECT job_id, filename FROM android_uploads WHERE shelf_id=? AND job_id IS NOT NULL",
                                   (shelf.id,)).fetchall()) if shelf else {}
            pending = [_job_view(j, files.get(j["id"], ""), edit=edit) for j in db.open_jobs(c, shelf.id)
                       if j["package"] not in cards or db.job_payload(j).get("split_only")] if shelf else []
            busy = shelf is not None and db.has_active(c, shelf.id)
            waiting = {a.package: store.android_waiting_reason(c, shelf.id, a.package)
                       for a in apps if a.status == "queued"} if shelf else {}
            nightly = (store.get_state(c, "nightly_last"), nightly_part(store.get_state(c, "nightly_result")))
            if scope.public and edit:  # блок «Гостевой доступ» — владельцу; в QR — только адрес, без PIN
                guest = {"url": f"{cfg.public_base}/p", "closed": pin.closed_until(c, w.now()),
                         "set_at": store.get_state(c, pin.SET_AT_KEY) if pin.is_set(c) else "",
                         "qr": base64.b64encode(qr_png(f"{cfg.public_base}/p")).decode()}
            used = {r[0] for r in c.execute("SELECT google_account_id FROM android_apps WHERE shelf_id=? "
                                           "AND source='play'", (shelf.id,))} if shelf else set()
            expired = [g.email for g in google_accounts(c, request)
                       if g.play == "expired" and (not scope.public or g.id in used)] if edit else []
            can_publish = not scope.public and request.state.who.role == people.OWNER
            public_shelf = db.public_shelf(c) if can_publish else None
            public_apps = db.list_apps(c, public_shelf.id) if public_shelf else []
            public_packages = {a.package for a in public_apps if fetch.available(cfg, public_shelf, a.current)}
            unpublished = {a.package for a in public_apps} - public_packages
            missing = {v["id"] for a in apps for v in a.versions if not fetch.available(cfg, shelf, v)}
            play_accounts = [g for g in google_accounts(c, request) if g.play == "ok"] if edit else []
            operations, changes, copies, reports = {}, {}, {}, {}
            card_jobs = db.card_jobs(c, shelf.id) if shelf else []
            if core is not None:
                operations, changes, reports = core.src_card_jobs(
                    [(job, db.job_payload(job)) for job in card_jobs], edit, apps, missing)
            else:
                for job in card_jobs:
                    pkg = job["package"]
                    payload = db.job_payload(job)
                    switch = payload.get("source_change")
                    if job["status"] in ("queued", "running"):
                        title = "смена источника" if switch else {"upload": "загрузка файла", "check": "проверка",
                                "copy": "копирование", "add": "добавление сборки"}.get(job["kind"], job["kind"])
                        operations.setdefault(pkg, []).append(title + (" · в очереди" if job["status"] == "queued"
                                                                      else " · выполняется"))
                    if edit and switch:
                        changes[pkg] = {**switch, "error": job["error"], "status": job["status"]}
                    if edit and job["kind"] == "copy":
                        copies[pkg] = (job, payload)
            paused = {pkg for pkg in operations if db.paused_checks(c, shelf.id, pkg)}
            for pkg, (job, payload) in copies.items():
                if job["status"] != "error":
                    continue
                accepted = {v["sha256"] for a in apps if a.package == pkg for v in a.versions if v["id"] not in missing}
                reports[pkg] = [(payload.get("labels", {}).get(h, h[:12]), h in accepted)
                                for h in payload.get("digests", [])]
        banners = [error] if error else []
        banners += [f"Подключение Google Play {email} истекло — подключите заново на странице «Аккаунты»"
                    for email in expired]
        try:
            free = jobs.free_space(w.env)
        except jobs.ArchiveUnavailable:
            banners.append("Архив недоступен: скачивание и установка не работают — смонтирован ли он?")
        else:
            if free < jobs.BANNER_FREE:
                banners.append(f"Мало места: свободно {free / GB:.1f} ГБ.")
        fresh = _fresh(apps, w.now(), updated)
        statuses = json.dumps({a.package: a.status for a in apps})
        apps, filters = filter_shelf(apps, request, fresh, android=True)
        resp = w.page(request, "android.html", scope.nav, status_code, apps=apps, jobs=pending, banners=banners, **filters,
                      busy=busy, nightly=nightly, fresh=fresh, statuses=statuses, waiting=waiting,
                      status_url=f"/api/android/status?person={request.state.who.id}" + ("&public=1" if scope.public else ""), sources=SOURCES,
                      notices=NOTICES, source_page=links.page_url,
                      android_version=apk.android_version, apk_name=fetch.apk_name, build_label=db.build_label,
                      url=lambda d, f: fetch.file_url(cfg, shelf, d, f),
                      app_url=lambda package: fetch.app_url(cfg, shelf, package), prefix=p, public=scope.public,
                      edit=edit, guest=guest, operations=operations, changes=changes, reports=reports,
                      paused=paused, play_accounts=play_accounts, missing=missing, unpublished=unpublished,
                      can_publish=can_publish, public_packages=public_packages,
                      pin_snapshot=store.pin_snapshot, filter_action=p, filter_target={"person": request.state.who.id},
                      space=space,
                      page_url=p + "?" + urllib.parse.urlencode({**dict(request.query_params), "person": request.state.who.id}))
        set_section(w, resp, "android")
        return resp

    def add_page(request: Request, q: str = "", status_code: int = 200, error: str = "", link_url: str = ""):
        found, search_errors = [], []
        q = q.strip()[:200]
        with w.conn() as c:
            shelf = shelf_of(c, request)
            existing = db.list_apps(c, shelf.id) if shelf else []
            on_shelf = {a.package for a in existing if fetch.available(cfg, shelf, a.current)}
            saved = {v["sha256"] for a in existing for v in a.versions if fetch.available(cfg, shelf, v)}
            awaiting = {a.pending["sha256"] for a in existing if a.pending}
            accounts = google_accounts(c, request)
            mine = _owner_shelf(c, request) if scope.public else None
            own_apps = [a for a in db.list_apps(c, mine.id) if a.current is not None] if mine else []
        play_accounts = [g for g in accounts if g.play == "ok"]
        return w.page(request, "android_add.html", "a_public_add" if scope.public else "a_add", status_code, q=q,
                      found=found, search_errors=search_errors, sources=SOURCES,
                      on_shelf=on_shelf, error=error, link_url=link_url,
                      prefix=p, public=scope.public, play_accounts=play_accounts, has_google=bool(accounts),
                      own_apps=own_apps, saved=saved, awaiting=awaiting,
                      page_url=mutation_url(p + "/add", request.state.acct, request.state.who),
                      input_name=getattr(request.state, "input_name", ""),
                      input_package=getattr(request.state, "input_package", ""),
                      input_account=getattr(request.state, "input_account", 0))

    @app.get(f"{p}/search", dependencies=deps)
    def search_stream(request: Request, q: str = "", only: str = "", all_architectures: bool = False):
        """SSE: состояние источника отправляется до его запроса, результаты — по мере получения."""
        q = q.strip()[:200]
        if not q:
            return PlainTextResponse("Введите название приложения", status_code=400)
        if only and only not in {*SOURCES, "fourpda"}:
            return PlainTextResponse("Неизвестный источник поиска", status_code=400)
        requested_packages = request.query_params.getlist("package")[:5]
        with w.conn() as c:
            shelf = shelf_of(c, request)
            apps = db.list_apps(c, shelf.id) if shelf else []
            on_shelf = {a.package for a in apps if fetch.available(cfg, shelf, a.current)}
            saved_hashes = {v["sha256"] for v in c.execute(
                "SELECT sha256 FROM android_versions WHERE shelf_id=?", (shelf.id,))} if shelf else set()
            google = google_accounts(c, request)
            accounts = [g for g in google if g.play == "ok"]
            open_jobs = db.open_jobs(c, shelf.id) if shelf else []
            if core is not None:
                packages, not_ready, split_packages = core.src_search_shelf(
                    requested_packages, apps, on_shelf, [(job, db.job_payload(job)) for job in open_jobs])
                packages = tuple(packages)
            else:
                packages = tuple(pkg for pkg in requested_packages if apk.PACKAGE_RE.fullmatch(pkg))
                not_ready = {a.package: a.status for a in apps if a.package not in on_shelf}
                split_packages = {a.package for a in apps if "набором файлов" in a.last_error}
                for job in open_jobs:
                    ref = db.job_payload(job).get("ref", "")
                    if "набором файлов" in job["error"] and apk.PACKAGE_RE.fullmatch(ref):
                        split_packages.add(ref)

        requested = {}
        try:
            src, ref = links.parse(q)
            if src in fdroid_index.REPOSITORIES:
                requested[src] = fdroid_index.split_ref(ref)[1]
        except (net.FetchError, net.SourceError):
            pass

        def message(kind, data):
            return f"event: {kind}\ndata: {json.dumps(data, ensure_ascii=False)}\n\n"

        cancel = threading.Event()

        def stream():
            previous = None
            try:
                choices = {"only": only, "packages": packages, "all_architectures": all_architectures} if only or all_architectures else {}
                for update in w.env.sources.search_events(q, cancel=cancel, accounts=accounts, split_packages=split_packages,
                                                         user_id=None if scope.public else request.state.who.id, **choices):
                    if update.kind == "status":
                        yield message("status", {"source": update.source, "state": update.state,
                                                 "detail": update.detail})
                    if update.result is not None and (update.result != previous or update.kind == "done"):
                        result = update.result
                        html = TEMPLATES.get_template("android_search_results.html").render(
                            found=result.options, search_errors=result.errors, on_shelf=on_shelf, saved_hashes=saved_hashes,
                            not_ready=not_ready, requested=requested, google_available=w.cfg.google_enabled or bool(google),
                            sources=SOURCES, prefix=p, complete=update.kind == "done",
                            play_labels={g.id: g.email for g in accounts} if len(accounts) > 1 else {},
                            post_url=lambda path: mutation_url(path, request.state.acct, request.state.who))
                        yield message(update.kind, {"html": html, "count": len(result.options),
                                                   "errors": len(result.errors)})
                        previous = result
            except Exception:
                import logging
                logging.getLogger(__name__).exception("Android source search failed")
                yield message("failed", {"message": "Поиск прервался — повторите запрос. Найденные варианты сохранены."})

        async def watch():
            # Registry access stays on the event loop. Closing a tab interrupts the pacing wait as well.
            active, uid = request.app.state.searches, request.state.who.id
            if uid in active:
                active[uid].set()
            active[uid] = cancel
            updates = stream()
            try:
                while not cancel.is_set():
                    event = await to_thread.run_sync(next, updates, None, abandon_on_cancel=True)
                    if event is None or cancel.is_set():
                        break
                    yield event
            finally:
                cancel.set()
                if active.get(uid) is cancel:
                    del active[uid]

        return StreamingResponse(watch(), media_type="text/event-stream",
                                 headers={"Cache-Control": "no-cache, no-transform", "X-Accel-Buffering": "no"})

    def save_upload(file: UploadFile | None) -> tuple[Path | None, tuple[int, str] | None]:
        """Загрузка — потоком во временный файл (tmp/web, локально); (путь, None) или (None, (код, текст))."""
        if file is None:
            return None, (400, "Выберите файл APK")
        dest = cfg.tmp_dir / "web" / f"up-{secrets.token_hex(8)}.apk"
        dest.parent.mkdir(parents=True, exist_ok=True)
        # Спул Starlette уже создан. Проверяем место на томе, куда пишем копию APK.
        if w.env.disk_free(dest.parent) - min(file.size or net.MAX_APK, net.MAX_APK) < jobs.RESERVE:
            return None, (507, NO_ROOM)
        n = 0
        try:
            with open(dest, "wb") as out:
                while chunk := file.file.read(1 << 20):
                    n += len(chunk)
                    if n > net.MAX_APK:
                        break
                    out.write(chunk)
        except BaseException:
            dest.unlink(missing_ok=True)
            raise
        if n > net.MAX_APK or n == 0:
            dest.unlink(missing_ok=True)
            return None, (413, TOO_BIG) if n else (400, "Файл пустой")
        return dest, None

    @app.post(p + "/check-all", dependencies=deps)
    def check_all(request: Request):
        queued = active = manual = offline = 0
        with w.conn() as c, store.tx(c):
            shelf = shelf_of(c, request)
            connected = {g.id for g in google_accounts(c, request) if g.play == "ok"}
            rows = [(db.get_app(c, shelf.id, a.package), db.active_for(c, shelf.id, a.package))
                    for a in db.list_apps(c, shelf.id)] if shelf else []
            if core is not None:
                queue, active, manual, offline = core.src_bulk_check(rows, connected)
            else:
                queue = []
                for i, (row, busy) in enumerate(rows):
                    if busy:
                        active += 1
                    elif row["source"] in ("upload", "fourpda") or (
                            row["source"] in fdroid_index.REPOSITORIES and "@" in row["source_ref"]):
                        manual += 1
                    elif row["source"] == "play" and row["google_account_id"] not in connected:
                        offline += 1
                    else:
                        queue.append(i)
            for i in queue:
                requeue(c, shelf, rows[i][0])
            queued = len(queue)
        return catalog_page(request, error=f"В очередь добавлено {queued}, уже проверяется {active}, "
                            f"ручной выбор {manual}, требуется подключение {offline}.")

    def requeue(c, shelf, app) -> None:
        """«Повторить» и «Проверить обновление»: есть текущая — проверка, нет — добавление заново (APKPure — с
        подтверждением при необходимости); свой файл без источника, проверка вложения 4PDA и уже ждущее задание —
        ничего."""
        package = app["package"]
        with nullcontext() if c.in_transaction else store.tx(c):
            if db.active_for(c, shelf.id, package):
                return
            current = db.has_current(c, shelf.id, package)
            if core is not None:
                plan = core.src_requeue(app, current, scope.public)
                if plan is None:
                    return
                kind, payload = plan
            elif app["source"] == "upload" or app["source"] == "fourpda" and (current or scope.public):
                return  # Вложение закреплено. Публичная копия не обращается к форуму.
            elif current:
                kind, payload = "check", {}
            else:
                kind = "add"
                payload = {"source": app["source"], "ref": app["source_ref"], "name": app["name"],
                           "source_page": app["source_page"]}
            db.set_status(c, shelf.id, package, "queued")
            db.enqueue(c, shelf.id, kind, w.now(), package=package, payload=payload)

    @app.get(p, response_class=HTMLResponse)
    def android_catalog(request: Request):
        return catalog_page(request)

    @app.get(p + "/apps/{package}/source/{action}")
    def open_source(request: Request, package: str, action: str):
        with w.conn() as c:
            _, original = own(c, request, package)
        if original is None or action not in ("download", "page"):
            return not_found()
        source, ref = original["source"], original["source_ref"]
        if source == "link" and scope.public and not is_owner(request):
            return not_found()
        try:
            if action == "download":
                if source in ("upload", "play"):
                    return not_found()
                target = w.env.sources.download_url(source, ref)
            else:
                target = links.page_url(source, ref, original["source_page"])
                if not target and source == "appgallery":
                    target = links.page_url(source, w.env.sources._appgallery(ref).app_id)
                if not target:
                    return not_found()
            net.check_url(target)
        except (net.SourceError, net.FetchError) as e:
            return catalog_page(request, 502, f"Не удалось открыть источник: {e}")
        return RedirectResponse(target, status_code=302,
                                headers={"Cache-Control": "private, no-store", "Referrer-Policy": "no-referrer"})

    @app.get(f"{p}/add", response_class=HTMLResponse, dependencies=deps)
    def android_add(request: Request, q: str = "", url: str = ""):
        return add_page(request, q, link_url=url[:MAX_URL])

    def add_package(request: Request, source: str, package: str, name: str, payload: dict,
                    account: int | None = None, ref: str | None = None, paid: bool = False, rotation: str = ""):
        """Карточка пакета и задание add (payload — к source и ref); пакет уже на полке — второго не ставим."""
        with w.conn() as c:
            with store.tx(c):
                shelf = ensure(c, request)
                existing = db.get_app(c, shelf.id, package)
                historical = source in fdroid_index.REPOSITORIES and ref is not None and "@" in ref
                if existing is None:
                    db.put_app(c, shelf.id, package, name or package, source, ref or package, w.now(),
                               google_account_id=account, paid=paid)
                    db.enqueue(c, shelf.id, "add", w.now(), package=package,
                               payload={"source": source, "ref": ref or package, **payload})
                elif historical:
                    if db.active_for(c, shelf.id, package):
                        return add_page(request, status_code=409, error="Сначала дождитесь завершения задания по приложению")
                    _, code = fdroid_index.split_ref(ref)
                    current = db.current_version(c, shelf.id, package)
                    if current and code > current["version_code"]:
                        app, rows = db.app_removal(c, shelf.id, package)
                        snapshot = store.removal_snapshot(shelf.id, package, app, rows)
                        if snapshot != rotation:
                            lost = [v for v in rows if v["role"] in ("previous", "kept") and not v["pinned"]]
                            return w.page(request, "confirm.html", scope.nav, 409 if rotation else 200,
                                          question=f"{app['name']} · сборка {code} станет текущей при совпадении "
                                                   "подписи. Источник обновлений сохранится.",
                                          warning="Будут удалены перечисленные файлы. Нужный APK можно закрепить "
                                                  "до подтверждения." if lost else "Файлы не удалятся.",
                                          rotation_files=lost, package=package, prefix=p, build_label=db.build_label,
                                          error="Состав версий изменился. Проверьте заново." if rotation else "",
                                          action=p + "/add/source", cancel=p, button="Подтвердить замену",
                                          hidden={"rotation": snapshot, "package": package, "source": source,
                                                  "name": name, "ref": ref})
                        payload["rotation"] = snapshot
                    db.enqueue(c, shelf.id, "add", w.now(), package=package,
                               payload={"source": source, "ref": ref, **payload, "keep_current": True})
                elif not db.has_current(c, shelf.id, package):
                    return incomplete(request, package, existing)
        return shelf_back(request)

    def incomplete(request, package, existing):
        state = ("Загрузка уже идёт" if existing["status"] in ("queued", "downloading") else
                 "APK не загружен. Повторите загрузку или смените источник")
        return w.page(request, "confirm.html", scope.nav, 409, refused=True, question=f"{package} · {state}",
                      cancel=f"{p}?person={request.state.who.id}&q={package}", back_label="Открыть карточку")

    def add_checked_play(request: Request, package: str, acct, link_url: str = ""):
        """Все способы добавления из Play проверяют доступ и состав APK до записи карточки и задания."""
        with w.conn() as c:
            _, existing = own(c, request, package)
            if existing is not None:
                if not db.has_current(c, existing["shelf_id"], package):
                    return incomplete(request, package, existing)
                return shelf_back(request)
        try:
            checked = w.env.sources.play_app(package, account=acct,
                                             allow_paid=not scope.public and acct.user_id == request.state.who.id)
        except play.PlayAuthError as e:
            with w.conn() as c:
                fetch.play_expired(w.env, c, acct.id)
            return add_page(request, status_code=400, error=str(e), link_url=link_url)
        except net.SourceError as e:
            return add_page(request, status_code=400, error=str(e), link_url=link_url)
        except net.FetchError as e:
            return add_page(request, status_code=502, error=str(e), link_url=link_url)
        return add_package(request, "play", package, checked.name, {"account": acct.id}, acct.id, paid=checked.paid)

    @app.post(f"{p}/add/source", response_class=HTMLResponse, dependencies=deps)
    def add_source(request: Request, source: str = Form(""), ref: str = Form(""), package: str = Form(""),
                   name: str = Form(""), ack: str = Form(""), account: int = Form(0), rotation: str = Form("")):
        """Выбранный результат поиска: поля проверяются независимо от формы."""
        ref, name = ref.strip(), name.strip()[:200]
        try:
            if core is not None:
                try:
                    core.src_validate_result(source, ref, package, MAX_URL)
                except ValueError as e:
                    raise net.SourceError(str(e)) from None
            elif len(ref) > MAX_URL or package and not apk.PACKAGE_RE.fullmatch(package):
                raise net.SourceError("не похоже на приложение Android")
            elif source in fdroid_index.REPOSITORIES:
                expected, _ = fdroid_index.split_ref(ref)
                if package != expected:
                    raise net.SourceError("пакет не совпал с выбранным результатом")
            elif source == "github":
                if not github.parse_ref(ref) or github.parse_ref(ref) != ref:
                    raise net.SourceError("не похоже на репозиторий GitHub")
            elif source in forge.SOURCES:
                if not forge.parse_ref(source, ref) or forge.parse_ref(source, ref) != ref:
                    raise net.SourceError(f"не похоже на репозиторий {forge.NAMES[source]}")
            elif source in ("rustore", "appgallery", "apkpure", "play"):
                if not apk.PACKAGE_RE.fullmatch(ref) or ref != package:
                    raise net.SourceError("не похоже на имя пакета Android")
            else:
                raise net.SourceError("неизвестный источник")
        except net.SourceError as e:
            return add_page(request, status_code=400, error=str(e))
        if source == "play":
            return add_play(request, package, account)
        payload = {"source": source, "ref": ref, "name": name}
        if source == "apkpure":
            payload["ack"] = ack == "1"
        if package and source != "apkpure":
            return add_package(request, source, package, name, payload, ref=ref, rotation=rotation)
        with w.conn() as c, store.tx(c):
            db.enqueue(c, ensure(c, request).id, "add", w.now(), payload=payload)
        return shelf_back(request)

    @app.post(f"{p}/add/rustore", response_class=HTMLResponse, dependencies=deps)
    def add_rustore(request: Request, package: str = Form(""), name: str = Form("")):
        if not apk.PACKAGE_RE.fullmatch(package):
            return add_page(request, status_code=400, error="Не похоже на имя пакета Android")
        name = name.strip()[:200]
        return add_package(request, "rustore", package, name, {"name": name})

    @app.post(f"{p}/add/play", response_class=HTMLResponse, dependencies=deps)
    def add_play(request: Request, package: str = Form(""), account: int = Form(0)):
        """Из Google Play подключённым аккаунтом области, после проверки доступности и доставки."""
        request.state.input_package, request.state.input_account = package[:MAX_URL], account
        package = play_package(package)
        if not package:
            return add_page(request, status_code=400, error=PLAY_PACKAGE)
        with w.conn() as c:
            acct = play_account(c, request, account)
        if acct is None:
            return add_page(request, status_code=400, error=NEED_PLAY)
        return add_checked_play(request, package, acct)

    def check_fourpda(request):
        if scope.public:
            raise net.SourceError("4PDA доступен только на личной полке")
        sessions = w.env.sources.fourpda
        if sessions is None:
            raise net.SourceError("Подключите свой аккаунт 4PDA на странице «Аккаунты»")
        sessions.client(request.state.who.id).who()

    @app.post(f"{p}/add/link", response_class=HTMLResponse, dependencies=deps)
    def add_link(request: Request, url: str = Form(""), name: str = Form(""), ack: str = Form(""),
                 account: int = Form(0)):
        """Страница приложения в магазине (links.parse) или прямая ссылка на APK. Google Play — выбранным
        аккаунтом области; ссылка и ID AppGallery — без карточки, пока обработчик не узнает пакет; APKPure — тоже без
        карточки (до сверки подписи), с галочкой ack."""
        request.state.input_name, request.state.input_account = name[:200], account
        url, name = url.strip(), name.strip()[:200]
        try:
            if len(url) > MAX_URL:
                raise net.FetchError("ссылка слишком длинная")
            source, ref = links.parse(url)
            if source == "fourpda":
                check_fourpda(request)
        except (net.FetchError, net.SourceError) as e:
            return add_page(request, status_code=400, error=f"{url[:200]}: {e}", link_url=url[:MAX_URL])
        if source == "play":
            with w.conn() as c:
                acct = play_account(c, request, account, single=True)
            if acct is None:
                return add_page(request, status_code=400, error=NEED_PLAY, link_url=url)
            return add_checked_play(request, ref, acct, link_url=url)
        if source in fdroid_index.REPOSITORIES and "@" in ref:
            package, _ = fdroid_index.split_ref(ref)
            return add_package(request, source, package, name, {"name": name}, ref=ref)
        if source not in ("link", "appgallery", "apkpure", "github", "fourpda", *forge.SOURCES):
            return add_package(request, source, ref, name, {"name": name})
        payload = {"source": source, "ref": ref, "name": name}
        if source == "apkpure":
            payload["ack"] = ack == "1"
        with w.conn() as c, store.tx(c):
            shelf = ensure(c, request)
            db.enqueue(c, shelf.id, "add", w.now(), payload=payload)
        return shelf_back(request)

    @app.post(f"{p}/add/upload", response_class=HTMLResponse, dependencies=deps)
    def add_upload(request: Request, file: UploadFile | None = File(None), name: str = Form("")):
        path, err = save_upload(file)
        if err:
            return add_page(request, status_code=err[0], error=err[1])
        try:
            with w.conn() as c, store.tx(c):
                shelf = ensure(c, request)
                db.enqueue(c, shelf.id, "upload", w.now(), payload={"path": str(path), "name": name.strip()[:200],
                                                                    "filename": (file.filename or "")[:255]})
        except BaseException:
            path.unlink(missing_ok=True)
            raise
        return shelf_back(request)

    @app.post(p + "/apps/{package}/upload", response_class=HTMLResponse, dependencies=deps)
    def upload_version(request: Request, package: str, file: UploadFile | None = File(None)):
        with w.conn() as c:
            shelf, app_row = own(c, request, package)
        if app_row is None:
            return not_found()
        path, err = save_upload(file)
        if err:
            return catalog_page(request, err[0], err[1])
        try:
            with w.conn() as c, store.tx(c):
                current, app_row = own(c, request, package)
                if app_row is None or current.id != shelf.id:
                    raise store.AppGone(package)
                db.enqueue(c, shelf.id, "upload", w.now(), package=package, payload={"path": str(path), "name": ""})
        except BaseException:
            path.unlink(missing_ok=True)
            raise
        return shelf_back(request)

    @app.post(p + "/apps/{package}/retry", dependencies=deps)
    @app.post(p + "/apps/{package}/check", dependencies=deps)
    def retry(request: Request, package: str):
        with w.conn() as c:
            shelf, app_row = own(c, request, package)
            if app_row is None:
                return not_found()
            requeue(c, shelf, app_row)
        return shelf_back(request)

    def change(request: Request, package: str, fn, missing=not_found):
        """Действие, которое может удалить каталоги на полке: архив недоступен — 503 и ничего не тронуто.
        fn(c, root, shelf_id) → False — нет такой версии: ответ missing() (по умолчанию 404)."""
        try:
            with jobs.hold(cfg.download_lock, jobs.REMOVE_LOCK_WAIT), w.conn() as c:
                jobs._archive(cfg)
                shelf, app_row = own(c, request, package)
                if app_row is None:
                    return not_found()
                shelf = fetch.finish_move(cfg, c, shelf)  # смена токена прервалась — удалять из нового каталога
                done = fn(c, fetch.shelf_root(cfg, shelf), shelf.id)
        except jobs.ArchiveUnavailable:
            return catalog_page(request, 503, ARCHIVE_DOWN)
        except ipatool.IpatoolError:
            return catalog_page(request, 409, "Полка занята скачиванием — повторите через минуту")
        return shelf_back(request) if done else missing()

    def remove_page(request: Request, package: str, changed: bool = False):
        """Подтверждение «Снять с полки»: удаляются все версии, и закреплённые, и свои файлы, которых больше нигде
        нет, — их список с размерами; с публичной приложение пропадёт и у гостей."""
        with w.conn() as c:
            shelf, app_row = own(c, request, package)
            if app_row is not None:
                app_row, rows = db.app_removal(c, shelf.id, package)
        cancel = p if scope.public else p + f"?person={request.state.who.id}"
        if app_row is None:
            return w.page(request, "confirm.html", scope.nav, 404, refused=True, cancel=cancel,
                          question="Этого приложения уже нет на полке: его сняли в другой вкладке.")
        roles = {"current": "текущая", "previous": "предыдущая", "kept": "сохранённая", "pending": "ждёт решения", "candidate": "вторая на рассмотрении"}
        versions = [{"name": r["version_name"], "size": r["size"],
                     "notes": [roles.get(r["role"], r["role"])] + (["закреплена"] if r["pinned"] else [])
                     + (["свой файл: единственная копия на этой полке"] if r["source"] == "upload" else [])}
                    for r in rows]
        name = app_row["name"]
        return w.page(request, "confirm.html", scope.nav, 409 if changed else 200,
                      error="Публикация изменилась. Проверьте версии и подтвердите снятие заново." if changed else "",
                      question=f"Снять с полки «{name}»? Файлы APK и ссылки установки всех версий удалятся, включая "
                               "закреплённые." if versions else f"Снять с полки «{name}»?",
                      versions=versions, action=f"{p}/apps/{package}/remove", button="Снять с полки", cancel=cancel,
                      warning="Приложение пропадёт с публичной полки и у гостей: их ссылки установки перестанут "
                              "работать." if scope.public else "",
                      hidden={"confirm": "1",
                              "snapshot": store.removal_snapshot(shelf.id, package, app_row, rows)})

    @app.get(p + "/apps/{package}/remove", response_class=HTMLResponse, dependencies=deps)
    def confirm_remove(request: Request, package: str):
        return remove_page(request, package)

    @app.post(p + "/apps/{package}/remove", response_class=HTMLResponse, dependencies=deps)
    def remove(request: Request, package: str, confirm: str = Form(""), snapshot: str = Form("")):
        if confirm != "1":  # форма открытой до подтверждения страницы — сначала вопрос
            return remove_page(request, package)

        return change(request, package, lambda c, root, sid: db.remove_app(c, root, sid, package, snapshot),
                      lambda: remove_page(request, package, changed=True))

    @app.post(p + "/apps/{package}/choose-signer", dependencies=deps)
    def choose_signer(request: Request, package: str, pending: int = Form(...), candidate: int = Form(...),
                      choice: str = Form(...)):
        if choice not in ("keep", "replace"):
            return not_found()

        def choose(c, root, sid):
            if not db.choose_pending(c, root, sid, package, pending, candidate, choice == "replace"):
                return False
            if choice == "replace":
                fetch._pending_mail(w.env, c, db.get_shelf(c, sid), package)
            return True

        return change(request, package, choose, missing=lambda: signer_changed(request))

    @app.post(p + "/apps/{package}/accept-signer", response_class=HTMLResponse, dependencies=deps)
    def accept_signer(request: Request, package: str, version_id: int = Form(0), digest: str = Form(""),
                      confirm: str = Form("")):
        def accept(c, root, sid):
            if confirm != "1":
                raise HTTPException(400, "Подтвердите смену подписи")
            return db.accept_pending(c, root, sid, package, (version_id, digest), now=w.now())
        try:
            return change(request, package, accept, lambda: signer_changed(request))
        except (db.PendingUnavailable, OSError):
            return catalog_page(request, 409, "Ожидающий APK недоступен или повреждён. Версии и подпись сохранены")

    def signer_changed(request: Request):
        return catalog_page(request, 409, "Ожидающая сборка изменилась. Проверьте её версию и подпись заново")

    @app.post(p + "/apps/{package}/reject-signer", response_class=HTMLResponse, dependencies=deps)
    def reject_signer(request: Request, package: str, version_id: int = Form(0), digest: str = Form("")):
        return change(request, package, lambda c, root, sid: db.reject_pending(c, root, sid, package, version_id, digest),
                      lambda: signer_changed(request))

    @app.post(p + "/apps/{package}/versions/{version_id}/pin", response_class=HTMLResponse, dependencies=deps)
    def pin_version(request: Request, package: str, version_id: int, snapshot: str = Form("")):
        return change(request, package, lambda c, root, sid: db.pin_version(c, root, sid, package, version_id, snapshot),
                      lambda: catalog_page(request, 409, "Версия или закрепление изменились. Проверьте карточку заново"))

    @app.post(p + "/apps/{package}/versions/{version_id}/unpin", response_class=HTMLResponse, dependencies=deps)
    def unpin_version(request: Request, package: str, version_id: int, snapshot: str = Form("")):
        return change(request, package, lambda c, root, sid: db.unpin_version(c, root, sid, package, version_id, snapshot),
                      lambda: catalog_page(request, 409, "Версия или закрепление изменились. Проверьте карточку заново"))

    def remove_version_page(request: Request, package: str, version_id: int, status_code: int = 200, error: str = ""):
        """Подтверждение удаления; после устаревшего подтверждения — та же страница с новым снимком (409) или,
        если версии уже нет, страница 404 с «Назад»."""
        with w.conn() as c:
            shelf, app_row = own(c, request, package)
            row = db.old_version(c, shelf.id, package, version_id) if app_row is not None else None
        cancel = p + f"?person={request.state.who.id}"
        if row is None:
            return w.page(request, "confirm.html", scope.nav, 404, refused=True, cancel=cancel,
                          question="Этой версии уже нет на полке: её удалили или заменили.")
        pinned = " Закрепление будет снято." if row["pinned"] else ""
        return w.page(request, "confirm.html", scope.nav, status_code, error=error,
                      question=f"Удалить версию {row['version_name']} приложения «{row['app_name']}»? "
                               f"{db.build_label(row)}. Файл APK и ссылка установки этой версии удалятся.{pinned}",
                      action=f"{p}/apps/{package}/versions/{version_id}/remove", button="Удалить версию",
                      cancel=cancel, hidden={"snapshot": store.version_snapshot(row)})

    @app.get(p + "/apps/{package}/versions/{version_id}/remove", response_class=HTMLResponse, dependencies=deps)
    def confirm_remove_version(request: Request, package: str, version_id: int):
        return remove_version_page(request, package, version_id)

    @app.post(p + "/apps/{package}/versions/{version_id}/remove", response_class=HTMLResponse, dependencies=deps)
    def remove_version(request: Request, package: str, version_id: int, snapshot: str = Form("")):
        if not snapshot:
            return PlainTextResponse("Подтвердите удаление на странице версии", status_code=400)
        return change(request, package,
                      lambda c, root, sid: db.remove_version(c, root, sid, package, version_id, snapshot),
                      missing=lambda: remove_version_page(
                          request, package, version_id, 409,
                          "Версия изменилась, пока страница была открыта (например, её закрепили в другой вкладке). "
                          "Проверьте и подтвердите удаление заново."))

    @app.post(p + "/apps/{package}/source", response_class=HTMLResponse, dependencies=deps)
    def change_source(request: Request, package: str, source: str = Form(""), ref: str = Form(""),
                      ack: str = Form(""), account: int = Form(0), cancel_wait: str = Form("")):
        """Сменить источник: закрепление остаётся, первая версия из нового источника — по правилу подписи и ротации.
        Ссылка — страница магазина (links.parse) или прямая на APK; страница другого пакета — отказ. Новый источник
        записывается только после проверки скачиванием."""
        with w.conn() as c:
            shelf, app_row = own(c, request, package)
        if app_row is None:
            return not_found()
        ref = ref.strip()
        original_link = ref if source == "link" else ""
        if source == "link":
            try:
                if len(ref) > MAX_URL:
                    raise net.FetchError("ссылка слишком длинная")
                source, ref = links.parse(ref)
                if source == "fourpda":
                    check_fourpda(request)
            except (net.FetchError, net.SourceError) as e:
                return catalog_page(request, 400, f"{ref[:200]}: {e}")
        if core is not None:
            try:
                change_data = core.src_change(source, ref, original_link, package, ack)
            except ValueError as e:
                return catalog_page(request, 400, str(e))
        else:
            if original_link:
                want = fdroid_index.split_ref(ref)[0] if source in fdroid_index.REPOSITORIES else ref
                if source not in ("link", "appgallery", "github", "fourpda", *forge.SOURCES) and want != package:
                    return catalog_page(request, 400, f"На странице — приложение {ref}, а на карточке — {package}")
            elif source in (*BY_PACKAGE, "play"):
                ref = package
            else:
                return catalog_page(request, 400, "Источник — магазин, его страница или ссылка на APK")
            change_data = {"source": source, "ref": ref, "ack": ack == "1"}
            if original_link:
                change_data["link"] = original_link
        if source == "play":
            with w.conn() as c:
                acct = play_account(c, request, account)
            if acct is None:
                return catalog_page(request, 400, NEED_PLAY)
            change_data["account"] = acct.id
        with w.conn() as c, store.tx(c):
            old = db.get_app(c, shelf.id, package)
            if old is None:
                return not_found()
            paused = db.paused_checks(c, shelf.id, package)
            if paused and cancel_wait == "1":
                for jid in paused:
                    db.finish_job(c, jid, "cancelled", w.now(), "Отменено при смене источника")
            if db.active_for(c, shelf.id, package):
                return catalog_page(request, 409, "Идёт проверка или скачивание — смените источник после завершения")
            db.set_status(c, shelf.id, package, "queued")
            db.enqueue(c, shelf.id, "check", w.now(), package=package,
                       payload={"source_change": change_data})
        return shelf_back(request)

    @app.post(p + "/jobs/{job_id}/dismiss", dependencies=deps)
    def dismiss(request: Request, job_id: int):
        with w.conn() as c:
            shelf = shelf_of(c, request)
            if shelf is not None:
                db.dismiss_job(c, shelf.id, job_id)
        return shelf_back(request)

    @app.post(p + "/jobs/{job_id}/alternative", dependencies=deps)
    def alternative(request: Request, job_id: int, source: str = Form("")):
        """После набора файлов — повторное добавление того же пакета из выбранного доступного источника."""
        with w.conn() as c, store.tx(c):
            shelf = shelf_of(c, request)
            job = c.execute("SELECT * FROM android_jobs WHERE id=? AND shelf_id=? AND kind='add' AND status='error'",
                            (job_id, shelf.id)).fetchone() if shelf else None
            payload = json.loads(job["payload"] or "{}") if job else {}
            if core is not None:
                package = core.src_alternative(source, payload)
                if not package:
                    return not_found()
            else:
                package = payload.get("ref", "")
                allowed = {a["source"] for a in payload.get("alternatives", [])}
                if not payload.get("split_only") or source not in allowed or source not in ("rustore", "appgallery", "fdroid") \
                        or not apk.PACKAGE_RE.fullmatch(package):
                    return not_found()
            if db.has_current(c, shelf.id, package) or db.active_for(c, shelf.id, package):
                return shelf_back(request)
            db.put_app(c, shelf.id, package, payload.get("name") or package, source, package, w.now())
            db.set_source(c, shelf.id, package, source, package)
            db.set_status(c, shelf.id, package, "queued", "")
            db.enqueue(c, shelf.id, "add", w.now(), package=package,
                       payload={"source": source, "ref": package, "name": payload.get("name", "")})
            db.dismiss_job(c, shelf.id, job_id)
        return shelf_back(request)

    return catalog_page
