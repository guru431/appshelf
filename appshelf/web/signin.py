"""Вход в панель Apple ID (spec 2026-10-08 §4, 2026-10-12 §4). Известный Apple ID — сразу в Apple; новый — только
по приглашению (cookie после /join/), как APPSHELF_OWNER, пока владельца нет, или из панели уже вошедшего человека
(«Мои Apple ID» → «Добавить») — и всегда отдельным человеком. Пока не решено «пускать», к Apple не обращаемся.
Успешный вход добавляет человека к вошедшим в этом браузере, а не заменяет их. Пароль — в памяти LoginFlow не
дольше 10 минут."""
from __future__ import annotations

import os
import re
import secrets
import sqlite3
import sys
from math import ceil
from urllib.parse import parse_qsl, urlencode, urlsplit

from fastapi import FastAPI, Form, Query, Request
from fastapi.responses import HTMLResponse, PlainTextResponse

from .._native import core
from .. import jobs, notify, people, store, webauth
from ..android import db as android_db, pin
from ..ipatool import IpatoolError
from .common import ACCT_COOKIE, INVITE_COOKIE, LOGIN_COOKIE, WHO_COOKIE, WebCtx, back, back_to, safe_next
from .login import (TTL, Intent, LoginBusy, LoginCodeMismatch, LoginExpired, LoginFinished, LoginInProgress,
                    LoginJoined, drop_home)

LOGIN_ERRORS = {
    "edge_rejected": "Apple отклонил запрос входа — попробуйте позже или сообщите владельцу",
    "invalid_credentials": "Неверный пароль или код",
    "account_disabled": "Apple отказал во входе — проверьте пароль: после нескольких неверных попыток Apple на время "
                        "закрывает вход этим Apple ID",
    "busy": "Этот Apple ID сейчас занят (вход, скачивание или проверка) — попробуйте через пару минут",
    "timeout": "Apple не ответил за 2 минуты — попробуйте позже",
    "bad_device_mac": "Сбой настройки сервера — сообщите владельцу",
    "save_failed": "Apple впустил, но сервер не смог сохранить вход — сообщите владельцу",
}
WRONG_PASSWORD = ("invalid_credentials", "account_disabled")  # «account is disabled» Apple отвечал на неверный пароль
NOT_REGISTERED = "Этот Apple ID на сервере не зарегистрирован — нужна ссылка-приглашение от владельца"
NOT_CONFIGURED = "Сервер не настроен: не задан APPSHELF_OWNER"
INVITE_GONE = "Ссылка-приглашение недействительна — попросите новую"
LINK_GONE = "Ссылка недействительна — попросите новую"
TAKEN = "Этот Apple ID уже зарегистрирован — войдите ещё раз"
SIGNED_OUT = "Вход участника на этом устройстве завершён — войдите и добавьте Apple ID заново"
IN_PROGRESS = "Вход этим Apple ID уже выполняется — дождитесь кода на устройствах или попробуйте через пару минут"
EXPIRED_STEP = "Срок шага истёк — введите Apple ID и пароль заново"
TOO_MANY = "Слишком много неудачных попыток — подождите минуту"
JOINED_SUBJECT = "appshelf: новый участник"
NEW_DEVICE_SUBJECT = "appshelf: вход владельца на новом устройстве"
INVITE_AGE = 86400  # cookie принятого приглашения: сутки на первый вход


class Refused(Exception):
    """Apple ID не впускаем: приглашение отключили, владелец уже есть, адрес заняли."""


class SaveFailed(Exception):
    """Apple впустил новый Apple ID, но учётку не перенесли в его HOME или не отметили готовой."""


def login_error_text(e: IpatoolError) -> str:
    return LOGIN_ERRORS.get(e.error, f"Ошибка входа: {e.message}")


def log_login_error(e: IpatoolError, step: int) -> None:
    """Только известный код и HTTP-статус; ответ Apple может содержать секреты."""
    if core is not None:
        print(core.login_log(step, e.error, e.message, LOGIN_ERRORS), file=sys.stderr, flush=True)
        return
    code = e.error if e.error in LOGIN_ERRORS else "error"
    status = re.search(r"\b(?:HTTP |status=)([1-5][0-9]{2})\b", e.message)
    print(f"appshelf: Apple login step={step} error={code} http={status[1] if status else 'unknown'}",
          file=sys.stderr, flush=True)


def login_page(w: WebCtx, request: Request, *, step: int = 1, email: str = "", next_: str = "/", error: str = "",
               status_code: int = 200, action: str = "/login", add: bool = False, link: str = "",
               google_retry: int | None = None):
    """Форма входа. Страницы входа открыты без cookie, но человек может быть уже вошедшим: «Добавить Apple ID»
    рисуется с шапкой, а приглашение предупреждает, что новый Apple ID станет другим участником."""
    if not hasattr(request.state, "user"):  # middleware сюда не заходил — вошедших ищем сами
        found = w.person(request)
        if found is not None:
            (request.state.users, request.state.user, request.state.accounts, request.state.acct,
             request.state.who) = found
    # гость, знающий только адрес сайта, попадает сюда с «/» — ему ссылка на /p (spec 2026-10-28 §10)
    with w.conn() as c:
        public_pin = not add and pin.is_set(c) and android_db.public_shelf(c) is not None
    return w.page(request, "login.html", "apple" if add else "login", status_code, step=step, email=email,
                  next=safe_next(next_), page_url="/login?" + urlencode({"next": safe_next(next_)}),
                  error=error, action=action, add=add, link=link,
                  invited=bool(w.cookie(request, INVITE_COOKIE)), public_pin=public_pin, google_retry=google_retry)


def signed_in(w: WebCtx, request: Request, resp, user, aid: int | None, how: str = ""):
    """Человек добавлен к вошедшим в этом браузере (spec 2026-10-12 §4): его запись — на год, записи остальных —
    как были; активная полка — aid (None — у человека нет Apple ID, выбор полки не меняется).
    Владелец вошёл (how — чем) там, где его годной записи не было, — письмо ему: так видна кража пароля или ссылки."""
    with w.conn() as c:
        signed = w.signed(c, request)
        value = webauth.with_user(w.key, signed, user, w.epoch())
    w.set_cookie(resp, webauth.COOKIE, value, webauth.COOKIE_AGE)
    if aid is not None:
        w.set_cookie(resp, ACCT_COOKIE, str(aid), webauth.COOKIE_AGE)
    if how and user.role == people.OWNER and all(u.id != user.id for u, _ in signed):
        address = request.headers.get("x-forwarded-for", "").split(",")[-1].strip()  # последний дописал Apache
        notify.send_quietly(w.env.send, NEW_DEVICE_SUBJECT,
                            f"Владелец «{user.name}» вошёл в браузере, где его входа не было: {how}.\n"
                            f"Время: {w.now()}\nАдрес: {address or '—'}\n"
                            f"Браузер: {request.headers.get('user-agent', '')[:200] or '—'}\n"
                            "Если это были не вы — смените пароль и нажмите «Выйти везде» у себя в «Участниках»: "
                            f"{w.cfg.public_base}/admin\n", w.cfg.mail_to)
    return resp


def label(c, user) -> str:
    """Человек в письмах: имя и первый Apple ID, без него — первый Google-адрес (тёзок различает адрес)."""
    accounts, googles = people.accounts_of(c, user.id), people.google_of(c, user.id)
    email = accounts[0].email if accounts else googles[0].email if googles else ""
    return f"«{user.name}»" + (f" ({email})" if email else "")


def new_intent(w: WebCtx, email: str, **kw) -> Intent:
    """Новый Apple ID: временный HOME ipatool (accounts/.new-*) и свой MAC."""
    home = w.cfg.accounts_dir / f".new-{secrets.token_hex(8)}"
    home.mkdir(mode=0o700, parents=True)
    return Intent(email, home=home, device_mac=people.new_device_mac(), **kw)


def decide(w: WebCtx, c, request: Request, email: str, user_id: int | None) -> Intent | None:
    """До обращения к Apple: кого пускаем. None — неизвестный Apple ID без права на регистрацию. Apple ID, который
    на сервере есть, пускаем и из «Добавить», чей бы он ни был: его человек не меняется, а после входа добавится
    к вошедшим в этом браузере — так подключают общий Apple ID."""
    if core is not None:
        kind, ref = core.apple_intent(c, people, email, user_id, w.cookie(request, INVITE_COOKIE), w.cfg.owner_email)
        if kind == "known":
            return Intent(email, account_id=ref, user_id=user_id)
        if kind == "add":
            return new_intent(w, email, user_id=ref)
        if kind == "invite":
            return new_intent(w, email, invite_id=ref)
        return new_intent(w, email, owner=True) if kind == "owner" else None
    acct = people.account_by_email(c, email)
    if acct is not None:
        return Intent(email, account_id=acct.id, user_id=user_id)
    if user_id is not None:
        return new_intent(w, email, user_id=user_id)
    invite = people.active_invite(c, w.cookie(request, INVITE_COOKIE))
    if invite is not None:
        return new_intent(w, email, invite_id=invite["id"])
    if w.cfg.owner_email and email == w.cfg.owner_email and not people.owner_exists(c):
        return new_intent(w, email, owner=True)
    return None


def register(w: WebCtx, c, request: Request, intent: Intent, info: dict, now: str) -> tuple[int, int]:
    """Новый Apple ID после успешного входа — всегда отдельный человек, и из «Добавить» тоже: чужой связке он не
    достаётся. Строки users/accounts одной транзакцией с session=none — обработчик и ночь Apple ID без учётки не
    берут, — затем временный HOME → accounts/<id> и отметка «готов»; о новом участнике — письмо владельцу (кроме него
    самого при первом входе). Перенос не удался — строки прочь, SaveFailed. Сбой базы на отметке — SaveFailed, Apple
    ID остаётся session=none с учёткой в HOME: следующий вход им — вход известного Apple ID — всё доделает (как и
    после падения процесса до переноса: временный HOME уберёт Worker.recover). Apple ID удалили до отметки — его
    HOME прочь, Refused."""
    name, how = str(info.get("name") or intent.email), ""
    try:
        with store.tx(c):
            if core is not None:
                decision, aid, uid, adder = core.register_apple(
                    c, people, intent, info, lambda: w.signed(c, request), name, now)
                if decision != "ok":
                    raise Refused({"expired": INVITE_GONE, "taken": NOT_REGISTERED, "signed_out": SIGNED_OUT}[decision])
                if adder is not None:
                    how = f"добавлен из панели участника {label(c, adder)}"
            else:
                if intent.invite_id is not None and not people.invite_active(c, intent.invite_id):
                    raise Refused(INVITE_GONE)
                if intent.owner and people.owner_exists(c):
                    raise Refused(NOT_REGISTERED)
                adder = next((u for u, _ in w.signed(c, request) if u.id == intent.user_id), None)
                if intent.user_id is not None and adder is None:
                    # пока человек добавлял Apple ID, его удалили или погасили его вход («Выйти на всех устройствах»,
                    # «Выйти»): иначе верный код завёл бы участника и вход тому, у кого осталась прежняя cookie
                    raise Refused(SIGNED_OUT)
                if adder is not None:
                    how = f"добавлен из панели участника {label(c, adder)}"
                role = people.OWNER if intent.owner else people.MEMBER
                uid = people.create_user(c, name, role, intent.invite_id, now)
                aid = people.create_account(c, uid, intent.email, info, intent.device_mac, now, session="none")
    except sqlite3.IntegrityError:  # тот же новый Apple ID успел войти из другого браузера
        raise Refused(TAKEN) from None
    try:
        os.replace(intent.home, w.cfg.accounts_dir / str(aid))
    except OSError as e:
        print(f"appshelf: учётка нового Apple ID №{aid} не перенесена: {e}", file=sys.stderr)  # без адреса
        try:
            with store.tx(c):
                if people.drop_unready(c, aid) and not people.accounts_of(c, uid):
                    people.delete_user_row(c, uid)
        except sqlite3.Error as db:  # строки остались session=none — следующий вход доделает
            print(f"appshelf: строки Apple ID №{aid} не удалены: {db}", file=sys.stderr)
        raise SaveFailed() from None
    try:
        ready = people.mark_ready(c, aid, now)
    except sqlite3.Error as e:
        print(f"appshelf: Apple ID №{aid} не отмечен готовым: {e}", file=sys.stderr)
        raise SaveFailed() from None
    if not ready:  # владелец удалил участника, пока шла регистрация: учётка легла в HOME уже после удаления
        jobs.drop_account_files(w.cfg, aid)
        raise Refused(NOT_REGISTERED)
    if not intent.owner:
        how = how or f"приглашение «{people.invite_label(c, intent.invite_id)}»"
        notify.send_quietly(w.env.send, JOINED_SUBJECT,
                            f"{name}, Apple ID {intent.email}, {how}.\nУчастники: {w.cfg.public_base}/admin\n",
                            w.cfg.mail_to)
    return aid, uid


def admitted(w: WebCtx, request: Request, user, aid: int, next_: str, how: str = ""):
    """Вход Apple ID состоялся: человек — к вошедшим в браузере, cookie шага кода и приглашения — прочь."""
    resp = signed_in(w, request, back(safe_next(next_)), user, aid, how)
    w.delete_cookie(resp, LOGIN_COOKIE)
    w.delete_cookie(resp, INVITE_COOKIE)
    return resp


def complete(w: WebCtx, request: Request, intent: Intent, info: dict, next_: str, done=None):
    """Apple впустил: известному Apple ID — свежий токен, новому — регистрация; устройству — cookie на год.
    Историю Apple ID ещё не загружали — история и справочник удалённых ставятся сразу, не ждут ночи.
    done((user_id, account_id)) — после успеха: итог для повторного «Войти» (LoginFlow.settle)."""
    now = w.now()
    with w.conn() as c:
        if intent.account_id is not None:
            acct = people.get_account(c, intent.account_id)
            if acct is None:  # Apple ID удалили, пока Apple проверял код: учётка уже легла в его HOME
                jobs.drop_account_files(w.cfg, intent.account_id)
                return login_page(w, request, email=intent.email, next_=next_, error=NOT_REGISTERED, status_code=403)
            people.mark_login(c, acct.id, info, now)
            aid, uid = acct.id, acct.user_id
        else:
            try:
                aid, uid = register(w, c, request, intent, info, now)
            except Refused as e:
                drop_home(intent)
                return login_page(w, request, email=intent.email, next_=next_, error=str(e), status_code=403)
            except SaveFailed:
                drop_home(intent)
                return login_page(w, request, email=intent.email, next_=next_, error=LOGIN_ERRORS["save_failed"],
                                  status_code=500)
        try:
            if not store.history_refreshed_at(c, aid):
                store.enqueue_once(c, aid, "refresh_history", None, now)
                store.enqueue_once(c, aid, "check_removed", None, now)
            user = people.get_user(c, uid)
        except store.AccountGone:
            user = None
        if user is None:
            return login_page(w, request, email=intent.email, next_=next_, error=NOT_REGISTERED, status_code=403)
    if done is not None:
        done((uid, aid, user.epoch))
    # первый вход владельца — его регистрация, а не новое устройство
    return admitted(w, request, user, aid, next_, "" if intent.owner else f"Apple ID {intent.email}")


def submit(w: WebCtx, request: Request, email: str, password: str, next_: str, *, user_id: int | None = None,
           action: str = "/login"):
    """Шаг 1 входа (и «Добавить Apple ID» — с user_id человека, из панели которого добавляют)."""
    add = user_id is not None
    email = people.normalize_email(email)

    def again(error: str, status_code: int):
        return login_page(w, request, email=email, next_=next_, error=error, status_code=status_code,
                          action=action, add=add)

    if not email or not password:
        return again("Нужны Apple ID и пароль", 400)
    if w.limiter.blocked():
        return again(TOO_MANY, 429)
    wait = w.limiter.email_wait(email)
    if wait:
        return again(f"Слишком много неверных паролей — вход этим Apple ID закрыт, попробуйте через "
                     f"{ceil(wait / 60)} мин", 429)
    with w.conn() as c:
        intent = decide(w, c, request, email, user_id)
        if intent is None:
            configured = bool(w.cfg.owner_email) or people.owner_exists(c)
            return again(NOT_REGISTERED if configured else NOT_CONFIGURED, 403)
        tool = (w.env.tools(people.get_account(c, intent.account_id)) if intent.account_id is not None
                else w.new_tool(intent.home, intent.device_mac))
    try:
        intent, flow_id, info = w.flow.start(tool, intent, password)
    except LoginBusy:
        return again("Сейчас входят слишком многие — попробуйте через минуту", 503)
    except LoginInProgress:
        return again(IN_PROGRESS, 409)
    except LoginJoined as e:  # отказ первого из двух одинаковых запросов: неудача уже посчитана
        return again(login_error_text(e.error), 400)
    except IpatoolError as e:
        log_login_error(e, 1)
        if e.error in WRONG_PASSWORD:
            w.limiter.fail()
            w.limiter.email_fail(email)
        elif e.error in ("bad_device_mac", "save_failed"):
            print(f"appshelf: ipatool {e}", file=sys.stderr)
        return again(login_error_text(e), 400)
    if info is None:
        resp = login_page(w, request, step=2, email=email, next_=next_, add=add)
        w.set_cookie(resp, LOGIN_COOKIE, flow_id, int(TTL))
        return resp
    return complete(w, request, intent, info, next_)


def register_routes(app: FastAPI, w: WebCtx) -> None:
    @app.get("/login", response_class=HTMLResponse)
    def login_form(request: Request, next: str = "/", email: str = ""):
        pending = w.flow.pending(w.cookie(request, LOGIN_COOKIE))
        if pending is not None:  # вернулись на страницу посреди шага кода
            return login_page(w, request, step=2, email=pending.email, next_=next, add=pending.user_id is not None)
        return login_page(w, request, email=email, next_=next)

    @app.post("/login", response_class=HTMLResponse)
    def login(request: Request, email: str = Form(""), password: str = Form(""), next: str = Form("/")):
        return submit(w, request, email, password, next)

    @app.post("/login/code", response_class=HTMLResponse)
    def login_code(request: Request, code: str = Form(""), next: str = Form("/")):
        flow_id = w.cookie(request, LOGIN_COOKIE)
        pending = w.flow.pending(flow_id)
        # ошибка шага кода при «Добавить Apple ID» — снова та же форма добавления, а не вход с приглашением
        add = pending.user_id is not None if pending is not None else w.person(request) is not None

        def again(error: str, status_code: int, step: int = 1):
            return login_page(w, request, step=step, email=pending.email if pending is not None else "",
                              next_="/apple" if add else next, error=error, status_code=status_code,
                              action="/apple/add" if add else "/login", add=add)

        # шага нет — возможно, это повторное «Войти»: finish отдаст итог первого запроса, если код тот же
        code = "".join(code.split())
        if pending is not None:
            if not (code.isascii() and code.isdigit() and len(code) == 6):  # опечатка в форме — не попытка входа, шаг не расходуем
                return again("Код — 6 цифр", 400, step=2)
        if pending is not None and pending.account_id is not None:
            with w.conn() as c:
                gone = people.get_account(c, pending.account_id) is None
            if gone:  # Apple ID удалили, пока ждали код: в Apple не идём — иначе его HOME появится снова
                w.flow.cancel(flow_id)
                return again(NOT_REGISTERED, 403)
        try:
            intent, info = w.flow.finish(flow_id, code)
        except LoginFinished as e:  # браузер бросил ответ первого запроса вместе с cookie входа
            uid, aid, epoch = e.outcome
            with w.conn() as c:
                user = people.get_user(c, uid)
                account = people.get_account(c, aid)
            if user is None or user.epoch != epoch or account is None or account.user_id != uid:
                return again(EXPIRED_STEP, 400)
            return admitted(w, request, user, aid, next)
        except LoginCodeMismatch as e:  # чужой запрос с тем же flow_id — как неверный код
            w.limiter.fail()
            w.limiter.email_fail(e.email)
            return again(EXPIRED_STEP, 400)
        except LoginExpired:
            return again(EXPIRED_STEP, 400)
        except LoginJoined as e:  # отказ первого из двух одинаковых запросов: неудача уже посчитана
            return again(login_error_text(e.error), 400)
        except IpatoolError as e:
            log_login_error(e, 2)
            if e.error in WRONG_PASSWORD:
                w.limiter.fail()
                w.limiter.email_fail(pending.email)
            return again(login_error_text(e), 400)
        outcome = []
        try:
            return complete(w, request, intent, info, next, outcome.append)
        finally:
            w.flow.settle(flow_id, outcome[0] if outcome else None)

    @app.post("/login/cancel")
    def login_cancel(request: Request, next: str = Form("/")):
        """«Начать заново» на шаге кода: незавершённый вход забыт, форма шага 1 с тем же адресом."""
        flow_id = w.cookie(request, LOGIN_COOKIE)
        pending = w.flow.pending(flow_id)
        w.flow.cancel(flow_id)
        if pending is not None and pending.user_id is not None:
            resp = back("/apple/add")
        else:
            email = pending.email if pending is not None else ""
            resp = back("/login?" + urlencode({"email": email, "next": safe_next(next)}))
        w.delete_cookie(resp, LOGIN_COOKIE)
        return resp

    @app.get("/join/{token}", response_class=HTMLResponse)
    def join(request: Request, token: str):
        with w.conn() as c:
            invite = people.active_invite(c, token)
        if invite is None:
            return login_page(w, request, error=INVITE_GONE, status_code=400)
        resp = back("/login")
        w.set_cookie(resp, INVITE_COOKIE, token, INVITE_AGE)
        return resp

    @app.get("/l/{token}", response_class=HTMLResponse)
    def login_link_page(request: Request, token: str):
        """Запасная ссылка: GET только показывает кнопку входа. Telegram, iMessage и WhatsApp сами открывают
        ссылку ради превью — расходуй её GET, войти успел бы их робот, а человек увидел бы «недействительна».
        Лимит неудач ссылок не касается: токен не подобрать, а запасной вход нужен и во время перебора паролей."""
        with w.conn() as c:
            uid = people.login_link_user(c, token, w.now())
            user = people.get_user(c, uid) if uid is not None else None
        if user is None:
            return login_page(w, request, error=LINK_GONE, status_code=400)
        return login_page(w, request, link=user.name)

    @app.post("/l/{token}", response_class=HTMLResponse)
    def login_link(request: Request, token: str):
        with w.conn() as c:
            uid = people.use_login_link(c, token, w.now())
            user = people.get_user(c, uid) if uid is not None else None
            accounts = people.accounts_of(c, uid) if user is not None else []
        if user is None:
            return login_page(w, request, error=LINK_GONE, status_code=400)
        return signed_in(w, request, back("/"), user, accounts[0].id if accounts else None, "запасная ссылка")

    def logged_out():
        resp = back("/login")
        w.delete_cookie(resp, webauth.COOKIE)
        w.delete_cookie(resp, ACCT_COOKIE)
        return resp

    def forget(request: Request, uid: int):
        """Человек убран из этого браузера: cookie без его записи; был последним — как «Выйти»."""
        with w.conn() as c:
            value = webauth.without_user(w.signed(c, request), uid)
        if not value:
            return logged_out()
        resp = back("/apple")
        w.set_cookie(resp, webauth.COOKIE, value, webauth.COOKIE_AGE)
        return resp

    def signed_here(request: Request, uid: int) -> bool:
        return any(u.id == uid for u in request.state.users)

    @app.post("/logout")
    def logout():
        """«Выйти»: все люди этого браузера."""
        return logged_out()

    @app.post("/logout/{uid}")
    def logout_person(request: Request, uid: int):
        """«Убрать с этого устройства»: один человек, остальные вошедшие остаются."""
        if not signed_here(request, uid):
            return PlainTextResponse("not found", status_code=404)
        return forget(request, uid)

    @app.post("/logout-all/{uid}")
    def logout_all(request: Request, uid: int):
        """«Выйти на всех устройствах» — одного человека: соседи по этому браузеру остаются."""
        if not signed_here(request, uid):
            return PlainTextResponse("not found", status_code=404)
        with w.conn() as c:
            people.bump_epoch(c, uid)
        return forget(request, uid)

    @app.get("/acct/{aid}")
    def switch_shelf(request: Request, aid: int, back_url: str = Query("", alias="back")):
        target = back_to(request, back_url)
        # GET с cookie приходит и по ссылке с чужого сайта — такая полку не переключает (Sec-Fetch-Site ставит браузер)
        if request.headers.get("sec-fetch-site") != "cross-site" and any(a.id == aid for a in request.state.accounts):
            parts = urlsplit(target)
            parameters = parse_qsl(parts.query, keep_blank_values=True)
            if any(name == "account" for name, _ in parameters):
                parameters = [(name, value) for name, value in parameters if name != "account"]
                target = parts._replace(query=urlencode([*parameters, ("account", aid)])).geturl()
            resp = back(target)
            w.set_cookie(resp, ACCT_COOKIE, str(aid), webauth.COOKIE_AGE)
            return resp
        return back(target)

    @app.get("/who/{uid}")
    def switch_who(request: Request, uid: int, back_url: str = Query("", alias="back")):
        """Участник Android-раздела — как /acct/{aid}: только среди вошедших и не по ссылке с чужого сайта."""
        resp = back(back_to(request, back_url))
        if request.headers.get("sec-fetch-site") != "cross-site" and signed_here(request, uid):
            w.set_cookie(resp, WHO_COOKIE, str(uid), webauth.COOKIE_AGE)
        return resp
