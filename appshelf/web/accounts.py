"""«Аккаунты» (spec 2026-10-08 §10.4, 2026-10-12 §6, 2026-10-28 §5, §6.4, §10): Apple ID и Google-аккаунты людей,
вошедших в этом браузере, — по человеку: состояние, место, вход заново, добавить, удалить полку или Google-аккаунт,
подключить Google-аккаунт к Google Play и отключить, убрать человека с устройства, «Связать» двух вошедших, если хотя бы
у одного нет Apple ID. oauth_token подключения — только в памяти обработки формы: не в ответе, журнале, базе."""
from __future__ import annotations

import sys
from contextlib import contextmanager

from fastapi import FastAPI, Form, Request
from fastapi.responses import HTMLResponse, PlainTextResponse

from .. import jobs, people, store, webauth
from .._native import core
from ..android import net, play
from ..config import GB
from .common import ACCT_COOKIE, WHO_COOKIE, WebCtx, back, relogin_query
from .signin import label, login_page, submit

ARCHIVE_DOWN = "Архив недоступен — удалить сейчас нельзя"
ACCOUNT_BUSY = "Идёт скачивание или проверка Apple ID либо Android-полки — удалить можно, когда закончится"
LAST_OWNER_ID = "Последний Apple ID владельца удалить нельзя"
ANDROID_BUSY = "Идёт скачивание на Android-полку — попробуйте через минуту"
BOTH_APPLE = "У обоих есть Apple ID — их не связать"
LINK_ARCHIVE_DOWN = "Архив недоступен — связать сейчас нельзя"
NO_TOKEN = "Вставьте значение cookie oauth_token со страницы Google"
NO_PROXY = "Такого прокси нет в APPSHELF_PROXIES"
OWNER_PROXY = "Прокси выбирает владелец сервера"


def owner_here(request: Request, uid: int | None = None) -> bool:
    if core is not None:
        return core.db_owner_here(request.state.users, uid)
    return any((uid is None or u.id == uid) and u.role == people.OWNER for u in request.state.users)


def register_routes(app: FastAPI, w: WebCtx) -> None:
    def own(request: Request, aid: int):
        if core is not None:
            return core.db_find_signed(request.state.accounts, aid)
        return next((a for a in request.state.accounts if a.id == aid), None)

    def refusal(request: Request, a) -> str:
        """Последний Apple ID владельца: решает человек полки, а не число полок в браузере."""
        if core is not None:
            last = core.db_last_owner_apple(request.state.users, request.state.accounts, a.user_id)
            return LAST_OWNER_ID if last else ""
        person = next(u for u in request.state.users if u.id == a.user_id)
        last = sum(1 for x in request.state.accounts if x.user_id == a.user_id) == 1
        return LAST_OWNER_ID if person.role == people.OWNER and last else ""

    def confirm(request: Request, a, error: str = "", status_code: int = 200, refused: bool = False):
        with w.conn() as c, store.tx(c):
            size = store.shelf_size(c, a.id)
            snapshot, last, _, _ = jobs.account_removal(c, a.user_id, aid=a.id)
        tail = " Это последний аккаунт участника: участник и его Android-полка тоже удалятся." if last else ""
        return w.page(request, "confirm.html", "apple", status_code,
                      question=f"Удалить полку {a.email} ({size / GB:.1f} ГБ)? Приложения, история и вход этого "
                               f"Apple ID на сервере удалятся.{tail}",
                      action=f"/apple/{a.id}/delete", button="Удалить", cancel="/apple", error=error, refused=refused,
                      hidden={"snapshot": snapshot})

    def signed_here(request: Request, uid: int):
        if core is not None:
            return core.db_find_signed(request.state.users, uid)
        return next((u for u in request.state.users if u.id == uid), None)

    def without(request: Request, uid: int, resp):
        """Человека больше нет — его запись из cookie прочь; вошедших не осталось — как «Выйти»."""
        with w.conn() as c:
            value = webauth.without_user(w.signed(c, request), uid)
        if value:
            w.set_cookie(resp, webauth.COOKIE, value, webauth.COOKIE_AGE)
            return resp
        resp = back("/login")
        w.delete_cookie(resp, webauth.COOKIE)
        w.delete_cookie(resp, ACCT_COOKIE)
        return resp

    @app.get("/apple", response_class=HTMLResponse)
    def my_apple_ids(request: Request):
        users = request.state.users
        with w.conn() as c:
            if core is not None:
                groups, links = core.db_account_groups(c, users, request.state.accounts, relogin_query, label)
            else:
                order = [u.id for u in users]
                groups = [{"user": u, "rows": [{"a": a, "size": store.shelf_size(c, a.id),
                                                "space": store.version_space(c.execute(
                                                    "SELECT role, size, pinned FROM versions WHERE account_id=?", (a.id,))),
                                                "relogin": relogin_query(a, "/apple")}
                                               for a in request.state.accounts if a.user_id == u.id],
                           "google": people.google_of(c, u.id)}
                          for u in users]
                pairs = [people.link_roles(c, a.id, b.id, order) for i, a in enumerate(users) for b in users[i + 1:]]
                labels = {u.id: label(c, u) for u in users} if any(pairs) else {}
                links = [{"keep": k, "gone": g, "keep_label": labels[k], "gone_label": labels[g]}
                         for k, g in filter(None, pairs)]
        return w.page(request, "apple.html", "apple", groups=groups, links=links)

    def link_page(request: Request, keep, gone, error: str = "", status_code: int = 200, refused: bool = False):
        with w.conn() as c:
            conflicts, digest = jobs.link_conflicts(c, keep.id, gone.id)
            keep_label, gone_label = label(c, keep), label(c, gone)
            try:
                space = jobs.link_space(w.cfg, c, keep.id, gone.id, disk_free=w.env.disk_free)
            except (jobs.ArchiveUnavailable, OSError):
                space = None
                error = error or "Архив не прочитан полностью. Оценка места сейчас недоступна."
        return w.page(request, "confirm.html", "apple", status_code,
                      question=f"Связать {gone_label} с {keep_label}? Google-аккаунты и Android-полка {gone_label} "
                               f"перейдут к {keep_label}. Вход любым из этих аккаунтов откроет полки {keep_label}. "
                               "Связку не отменить; аккаунт, которым пользуются несколько человек, не связывайте.",
                      action="/apple/link", button="Связать", cancel="/apple", error=error, refused=refused,
                      hidden={"a": keep.id, "b": gone.id, "conflicts": digest}, conflicts=conflicts, link_space=space,
                      upload_people=(keep, gone) if status_code == 409 and "передачу" in error else ())

    def link_pair(request: Request, a: int, b: int):
        """Оба — среди вошедших в этом браузере: так человек доказал, что владеет обоими. → (A, B, роли) или None."""
        ua, ub = signed_here(request, a), signed_here(request, b)
        if ua is None or ub is None or a == b:
            return None
        with w.conn() as c:
            roles = people.link_roles(c, a, b, [u.id for u in request.state.users])
            if roles is None and (people.get_user(c, a) is None or people.get_user(c, b) is None):
                return None
            return ua, ub, roles

    @app.get("/apple/link", response_class=HTMLResponse)
    def link_form(request: Request, a: int = 0, b: int = 0):
        found = link_pair(request, a, b)
        if found is None:
            return PlainTextResponse("not found", status_code=404)
        ua, ub, roles = found
        if roles is None:
            return link_page(request, ua, ub, BOTH_APPLE, 400, refused=True)
        keep, gone = (ua, ub) if roles[0] == a else (ub, ua)
        return link_page(request, keep, gone)

    @app.post("/apple/link", response_class=HTMLResponse)
    def link(request: Request, a: int = Form(0), b: int = Form(0), conflicts: str = Form(""),
             selected: list[int] = Form([]), pins: list[int] = Form([])):
        found = link_pair(request, a, b)
        if found is None:
            return PlainTextResponse("not found", status_code=404)
        ua, ub, roles = found
        if roles is None:
            return link_page(request, ua, ub, BOTH_APPLE, 400, refused=True)
        keep, gone = (ua, ub) if roles[0] == a else (ub, ua)
        try:
            with w.conn() as c:
                jobs.link_users(w.cfg, c, keep.id, gone.id, confirmed_conflicts=conflicts,
                                selected=selected, pins=pins, disk_free=w.env.disk_free)
        except jobs.LinkConfirmationChanged:
            return link_page(request, keep, gone, "Список удаляемых версий изменился. Проверьте его и подтвердите заново", 409)
        except jobs.LinkRefused as e:  # у уходящего появился Apple ID, пока шёл запрос
            return link_page(request, keep, gone, str(e), 400, refused=True)
        except (jobs.ArchiveUnavailable, OSError):
            return link_page(request, keep, gone, LINK_ARCHIVE_DOWN, 503)
        except jobs.LinkUploadBusy as e:
            return link_page(request, keep, gone, str(e), 409)
        except jobs.AccountBusy:
            return link_page(request, keep, gone, ANDROID_BUSY, 409)
        resp = without(request, gone.id, back("/apple"))
        w.set_cookie(resp, WHO_COOKIE, str(keep.id), webauth.COOKIE_AGE)
        return resp

    def own_google(request: Request, gid: int):
        with w.conn() as c:
            g = people.get_google(c, gid)
        return g if g is not None and signed_here(request, g.user_id) is not None else None

    def google_confirm(request: Request, g, error: str = "", status_code: int = 200):
        with w.conn() as c, store.tx(c):
            snapshot, last, apps, used = jobs.account_removal(c, g.user_id, gid=g.id)
        person = signed_here(request, g.user_id)
        tail = (f" Это последний аккаунт участника «{person.name}»: участник и его Android-полка (приложений: "
                f"{apps}) удалятся." if last else "")
        if used:
            tail += f" Приложений из Google Play этим аккаунтом: {used}; для их обновлений понадобится другой источник."
        return w.page(request, "confirm.html", "apple", status_code,
                      question=f"Удалить Google-аккаунт {g.email}? Входить им в панель станет нельзя.{tail}",
                      action=f"/google/{g.id}/delete", button="Удалить", cancel="/apple", error=error,
                      hidden={"snapshot": snapshot})

    @app.get("/google/{gid}/delete", response_class=HTMLResponse)
    def google_delete_form(request: Request, gid: int):
        g = own_google(request, gid)
        if g is None:
            return PlainTextResponse("not found", status_code=404)
        return google_confirm(request, g)

    @app.post("/google/{gid}/delete", response_class=HTMLResponse)
    def google_delete(request: Request, gid: int, snapshot: str = Form("")):
        g = own_google(request, gid)
        if g is None:
            return PlainTextResponse("not found", status_code=404)
        try:
            with w.conn() as c:
                gone = jobs.remove_google(w.cfg, c, gid, g.user_id, snapshot=snapshot)
        except jobs.RemovalChanged:
            return google_confirm(request, g, "Последствия удаления изменились. Проверьте и подтвердите заново.", 409)
        except jobs.GoogleOwnershipChanged:
            return PlainTextResponse("not found", status_code=404)
        except jobs.ArchiveUnavailable:
            return google_confirm(request, g, ARCHIVE_DOWN, 503)
        except jobs.AccountBusy:
            return google_confirm(request, g, ANDROID_BUSY, 409)
        return without(request, g.user_id, back("/apple")) if gone else back("/apple")

    def connect_page(request: Request, g, error: str = "", status_code: int = 200):
        """Подключение к Google Play: инструкция, предупреждение, поле oauth_token (без значения — его не отдаём
        назад), прокси — если владелец среди вошедших."""
        owner = owner_here(request)
        return w.page(request, "play_connect.html", "apple", status_code, page_title="Google Play", g=g, error=error,
                      proxies=sorted(w.cfg.proxies) if owner else [])

    @app.get("/google/{gid}/play", response_class=HTMLResponse)
    def play_form(request: Request, gid: int):
        g = own_google(request, gid)
        if g is None:
            return PlainTextResponse("not found", status_code=404)
        return connect_page(request, g)

    @app.post("/google/{gid}/play", response_class=HTMLResponse)
    def play_connect(request: Request, gid: int, oauth_token: str = Form(""), proxy: str = Form("")):
        g = own_google(request, gid)
        if g is None:
            return PlainTextResponse("not found", status_code=404)
        owner = owner_here(request)
        if core is not None:
            proxy, status = core.db_play_proxy(owner, proxy, w.cfg.proxies.keys())
            if status:
                return connect_page(request, g, NO_PROXY if status == 400 else OWNER_PROXY, status)
        elif owner:
            proxy = proxy.strip()
            if proxy and proxy not in w.cfg.proxies:
                return connect_page(request, g, NO_PROXY, 400)
        elif proxy:
            return connect_page(request, g, OWNER_PROXY, 403)
        if not oauth_token.strip():
            return connect_page(request, g, NO_TOKEN, 400)

        try:
            with w.conn() as c, jobs.google_guard(w.cfg, c, g.id, g.user_id) as current:
                if not owner:
                    proxy = current.proxy  # выбрал владелец раньше

            @contextmanager
            def save_guard():
                with w.conn() as c, jobs.google_guard(w.cfg, c, g.id, g.user_id) as fresh:
                    if core is not None:
                        unchanged = core.db_google_unchanged(fresh, current)
                    else:
                        unchanged = (fresh.sub, fresh.email, fresh.proxy, fresh.play, fresh.play_since) == (
                            current.sub, current.email, current.proxy, current.play, current.play_since)
                    if not unchanged:
                        raise jobs.GoogleOwnershipChanged()
                    yield

            def connected(country):
                with w.conn() as c, store.tx(c):
                    people.set_proxy(c, g.id, proxy)
                    people.set_play(c, g.id, "ok", w.now(), country)

            play.connect(w.cfg, g.id, current.email, oauth_token.strip(), proxy,
                         on_saved=connected, save_guard=save_guard)
        except jobs.GoogleOwnershipChanged:
            return PlainTextResponse("not found", status_code=404)
        except jobs.AccountBusy:
            return connect_page(request, g, ANDROID_BUSY, 409)
        except play.PlayError as e:  # тексты без токенов (play.py)
            return connect_page(request, g, str(e), 400)
        except net.FetchError as e:
            print(f"appshelf: подключение Google-аккаунта #{g.id} к Play: {e}", file=sys.stderr)
            return connect_page(request, g, f"Google недоступен: {e}", 502)
        return back("/apple")

    @app.get("/google/{gid}/play/disconnect", response_class=HTMLResponse)
    def play_disconnect_form(request: Request, gid: int):
        g = own_google(request, gid)
        if g is None:
            return PlainTextResponse("not found", status_code=404)
        return w.page(request, "confirm.html", "apple", question=f"Отключить Google Play {g.email}? Ключ доступа "
                      "удалится. Скачивание и проверка обновлений из Play остановятся до повторного подключения.",
                      action=f"/google/{g.id}/play/disconnect", button="Отключить Google Play", cancel="/apple")

    @app.post("/google/{gid}/play/disconnect", response_class=HTMLResponse)
    def play_disconnect(request: Request, gid: int):
        """Мастер-токен и профиль устройства — с диска, токен Play — из памяти; задания аккаунта ждут нового."""
        g = own_google(request, gid)
        if g is None:
            return PlainTextResponse("not found", status_code=404)
        try:
            with w.conn() as c, jobs.google_guard(w.cfg, c, g.id, g.user_id):
                play.disconnect(w.cfg, g.id, on_removed=lambda: people.set_play(c, g.id, "none", w.now()))
        except jobs.GoogleOwnershipChanged:
            return PlainTextResponse("not found", status_code=404)
        except jobs.AccountBusy:
            return PlainTextResponse(ANDROID_BUSY, status_code=409)
        return back("/apple")

    @app.get("/apple/add", response_class=HTMLResponse)
    def add_form(request: Request):
        return login_page(w, request, next_="/apple", action="/apple/add", add=True)

    @app.post("/apple/add", response_class=HTMLResponse)
    def add(request: Request, email: str = Form(""), password: str = Form("")):
        return submit(w, request, email, password, "/apple", user_id=request.state.user.id, action="/apple/add")

    @app.get("/apple/{aid}/delete", response_class=HTMLResponse)
    def delete_form(request: Request, aid: int):
        a = own(request, aid)
        if a is None:
            return PlainTextResponse("not found", status_code=404)
        why = refusal(request, a)
        return confirm(request, a, why, refused=bool(why))

    @app.post("/apple/{aid}/delete", response_class=HTMLResponse)
    def delete(request: Request, aid: int, snapshot: str = Form("")):
        a = own(request, aid)
        if a is None:
            return PlainTextResponse("not found", status_code=404)
        why = refusal(request, a)
        if why:
            return confirm(request, a, why, 400, refused=True)
        try:
            with w.conn() as c:
                jobs.remove_account(w.cfg, c, a, snapshot)
        except jobs.RemovalChanged:
            return confirm(request, a, "Последствия удаления изменились. Проверьте и подтвердите заново.", 409)
        except jobs.ArchiveUnavailable:
            return confirm(request, a, ARCHIVE_DOWN, 503)
        except jobs.AccountBusy:
            return confirm(request, a, ACCOUNT_BUSY, 409)
        except jobs.LastOwnerAccount:  # другую полку владельца удалили, пока шёл этот запрос
            return confirm(request, a, LAST_OWNER_ID, 400, refused=True)
        with w.conn() as c:
            left = w.signed(c, request)  # человек ушёл, только если у него не осталось и Google-аккаунтов
        if left:
            return back("/apple")
        resp = back("/login")  # в браузере не осталось вошедших
        w.delete_cookie(resp, webauth.COOKIE)
        w.delete_cookie(resp, ACCT_COOKIE)
        return resp
