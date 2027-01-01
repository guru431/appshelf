"""Таблицы Android (spec 2026-10-28 §7, §9, §12): полки участников, приложения, версии APK, задания.

Полка — у участника (user_id; NULL — публичная, этап 2), каталог — <архив>/<shelf>/<пакет>-<versionCode>[-N]/.
Роли версий — current, previous, kept (закреплённая или вручную добавленная старая сборка) и pending/candidate: версия с
другой подписью ждёт «Принять новую подпись». При обновлении остаются current, previous и закреплённая версия.
Транзакции и удаление каталогов после COMMIT — как в store."""
from __future__ import annotations

import hashlib
import json
import re
import secrets
import sqlite3
from contextlib import nullcontext
from dataclasses import dataclass
from pathlib import Path

from .._native import core
from ..ipa import sha256
from ..store import (READABLE_BY_KEY, AppGone, _change_versions, pin_snapshot, removal_snapshot, rmtree_logged,
                     set_state, tx, version_snapshot)

SAFE_RE = re.compile(r"[^A-Za-z0-9._-]")


def build_label(v):
    if core is not None:
        return core.db_build_label(v)
    return f"{v['version_name']} · код {v['version_code']} · {v['abis'] or 'универсальная'} · {v['sha256'][:10]}"


def apk_name(package: str, version_name: str) -> str:
    if core is not None:
        return core.db_apk_name(package, version_name)
    return f"{package}-{SAFE_RE.sub('_', version_name) or 'v'}.apk"


class PendingUnavailable(Exception):
    pass

# <пакет>-<versionCode>[-N]; версия, ждущая решения по подписи, — <пакет>-<versionCode>-p<случайное>: каталог полки
# Apache отдаёт по /d/, а имя без секрета угадывается по versionCode из источника (переименование — accept_pending)
ANDROID_DIR_RE = re.compile(r"^[A-Za-z][A-Za-z0-9_]*(\.[A-Za-z0-9_]+)+-\d+(-\d+|-p[0-9a-f]{32})?$")
PENDING_DIR_RE = re.compile(r"-p[0-9a-f]{32}$")
PLAY_OK = "SELECT id FROM google_accounts WHERE play = 'ok'"
# Google-аккаунт задания Play: из payload add, иначе — карточки Play («Повторить», проверка); у аккаунта нет
# подключения — задание ждёт (spec §9). Аккаунта нет вовсе — задание идёт и падает ошибкой «удалён»
JOB_ACCOUNT = """CASE
    WHEN j.kind = 'add' AND (CASE WHEN json_valid(j.payload)
        THEN json_extract(j.payload, '$.source') = 'play' ELSE 0 END)
        THEN COALESCE(json_extract(j.payload, '$.account'),
                      (SELECT a.google_account_id FROM android_apps a WHERE a.shelf_id = j.shelf_id
                       AND a.package = j.package AND a.source = 'play'))
    WHEN j.kind = 'check' AND (CASE WHEN json_valid(j.payload)
        THEN json_extract(j.payload, '$.source_change.source') = 'play' ELSE 0 END)
        THEN json_extract(j.payload, '$.source_change.account')
    WHEN j.kind = 'check' AND NOT (CASE WHEN json_valid(j.payload)
        THEN json_type(j.payload, '$.source_change') IS NOT NULL ELSE 0 END)
        THEN (SELECT a.google_account_id FROM android_apps a WHERE a.shelf_id = j.shelf_id
              AND a.package = j.package AND a.source = 'play')
    END"""
RUNNABLE = f"NOT EXISTS (SELECT 1 FROM google_accounts g WHERE g.id = {JOB_ACCOUNT} AND g.play != 'ok')"
WHATS_NEW_MAX = 2000
# Управляющие символы (кроме перевода строки и табуляции) и невидимые символы направления текста
WHATS_NEW_JUNK = re.compile("[\x00-\x08\x0b-\x1f\x7f-\x9f\u200e\u200f\u202a-\u202e\u2066-\u2069]")


@dataclass(frozen=True)
class Shelf:
    id: int
    user_id: int | None
    shelf: str
    shelf_next: str


@dataclass(frozen=True)
class NewApk:
    version_name: str
    version_code: int
    min_sdk: int
    target_sdk: int
    abis: str
    signer: str
    source: str
    size: int
    sha256: str
    dir: str
    signature_verified: bool = False
    rotation_min_sdk: int = 0
    provenance: str = ""


@dataclass
class AppView:
    package: str
    name: str
    source: str
    source_ref: str
    signer: str
    status: str
    last_error: str
    checked_at: str
    check_result: str
    current: sqlite3.Row | None
    previous: sqlite3.Row | None
    kept: sqlite3.Row | None
    pending: sqlite3.Row | None
    paid: bool = False      # Google Play: купленное
    versions: tuple[sqlite3.Row, ...] = ()  # доступные APK по убыванию versionCode, без pending
    source_page: str = ""   # страница добавления, если её нельзя восстановить из source_ref (4PDA)
    whats_new: str = ""     # «Что нового» текущей версии из источника — недоверенный текст
    candidate: sqlite3.Row | None = None
    notes: dict | None = None


# --- полки -------------------------------------------------------------------

def _shelf(row) -> Shelf | None:
    return None if row is None else Shelf(row["id"], row["user_id"], row["shelf"], row["shelf_next"])


def shelf_for_user(c, user_id: int) -> Shelf | None:
    if core is not None:
        return core.db_shelf_for_user(c, user_id)
    return _shelf(c.execute("SELECT * FROM android_shelves WHERE user_id=?", (user_id,)).fetchone())


def ensure_shelf(c, user_id: int, now: str) -> Shelf:
    """Полка появляется при первом добавлении; токен каталога — случайный, как accounts.shelf."""
    if core is not None:
        return _shelf(core.db_ensure_shelf(c, user_id, secrets.token_hex(16), now))
    c.execute("INSERT OR IGNORE INTO android_shelves (user_id, shelf, created_at) "
              "SELECT ?, ?, ? WHERE EXISTS (SELECT 1 FROM users WHERE id=?)",
              (user_id, secrets.token_hex(16), now, user_id))
    shelf = shelf_for_user(c, user_id)
    if shelf is None or not c.execute("SELECT 1 FROM users WHERE id=?", (user_id,)).fetchone():
        raise AppGone("участник удалён")
    return shelf


def public_shelf(c) -> Shelf | None:
    if core is not None:
        return core.db_public_shelf(c)
    return _shelf(c.execute("SELECT * FROM android_shelves WHERE user_id IS NULL").fetchone())


def ensure_public_shelf(c, now: str) -> Shelf:
    """Публичная полка — одна; UNIQUE на NULL не срабатывает, поэтому поиск и вставка — в одной транзакции."""
    with nullcontext() if c.in_transaction else tx(c):
        if core is not None:
            return _shelf(core.db_ensure_public_shelf(c, secrets.token_hex, now))
        shelf = public_shelf(c)
        if shelf is None:
            c.execute("INSERT INTO android_shelves (user_id, shelf, created_at) VALUES (NULL, ?, ?)",
                      (secrets.token_hex(16), now))
            shelf = public_shelf(c)
    return shelf


def set_shelf_next(c, shelf_id: int, token: str) -> None:
    if core is not None:
        return core.db_set_shelf_next(c, shelf_id, token)
    c.execute("UPDATE android_shelves SET shelf_next=? WHERE id=?", (token, shelf_id))


def finish_shelf_move(c, shelf_id: int) -> None:
    if core is not None:
        return core.db_finish_shelf_move(c, shelf_id)
    c.execute("UPDATE android_shelves SET shelf=shelf_next, shelf_next='' WHERE id=? AND shelf_next != ''",
              (shelf_id,))


def get_shelf(c, shelf_id: int) -> Shelf | None:
    if core is not None:
        return core.db_get_shelf(c, shelf_id)
    return _shelf(c.execute("SELECT * FROM android_shelves WHERE id=?", (shelf_id,)).fetchone())


def shelf_by_token(c, token: str) -> Shelf | None:
    if core is not None:
        return core.db_shelf_by_token(c, token)
    return _shelf(c.execute("SELECT * FROM android_shelves WHERE shelf=?", (token,)).fetchone())


def all_shelves(c) -> list[Shelf]:
    if core is not None:
        return core.db_all_shelves(c)
    return [_shelf(r) for r in c.execute("SELECT * FROM android_shelves ORDER BY id")]


def delete_shelf(c, shelf_id: int) -> None:
    """Строки полки целиком. Без транзакции: вызывающий удаляет их вместе с участником, каталог — после COMMIT."""
    if core is not None:
        return core.db_delete_android_shelf(c, shelf_id)
    for table in ("android_versions", "android_apps", "android_jobs"):
        c.execute(f"DELETE FROM {table} WHERE shelf_id=?", (shelf_id,))
    c.execute("DELETE FROM android_shelves WHERE id=?", (shelf_id,))
    c.execute("DELETE FROM state WHERE key LIKE ?", (f"android_rejected:{shelf_id}:%",))
    c.execute("DELETE FROM state WHERE key LIKE ?", (pending_mail_key(shelf_id, "%"),))
    c.execute("DELETE FROM state WHERE key LIKE ?", (updated_key(shelf_id, "%"),))
    c.execute("DELETE FROM state WHERE key LIKE ?", (f"android_whatsnew:{shelf_id}:%",))
    c.execute("DELETE FROM state WHERE key LIKE ?", (f"android_pending_source:{shelf_id}:%",))


# --- приложения --------------------------------------------------------------

def get_app(c, shelf_id: int, package: str):
    if core is not None:
        return core.db_get_app(c, shelf_id, package)
    return c.execute("SELECT * FROM android_apps WHERE shelf_id=? AND package=?", (shelf_id, package)).fetchone()


def app_name(name: str, package: str) -> str:
    """Название из APK или формы идёт и в тему письма, в том числе из старых карточек."""
    if core is not None:
        return core.db_app_name(name, package)
    return " ".join(WHATS_NEW_JUNK.sub("", name.replace("\r", "\n")).split()) or package


def put_app(c, shelf_id: int, package: str, name: str, source: str, source_ref: str, now: str,
            google_account_id: int | None = None, paid: bool = False) -> None:
    """Карточка (queued) — до первой версии; есть — не трогаем. Google Play — каким аккаунтом качать и купленное ли."""
    if core is not None:
        return core.db_put_app(c, shelf_id, package, name, source, source_ref, now, google_account_id, paid)
    c.execute("INSERT OR IGNORE INTO android_apps (shelf_id, package, name, source, source_ref, status, published_at, "
              "google_account_id, paid) VALUES (?, ?, ?, ?, ?, 'queued', ?, ?, ?)",
              (shelf_id, package, app_name(name, package), source, source_ref, now, google_account_id, int(paid)))


def set_name(c, shelf_id: int, package: str, name: str) -> None:
    if core is not None:
        return core.db_set_name(c, shelf_id, package, name)
    c.execute("UPDATE android_apps SET name=? WHERE shelf_id=? AND package=?", (app_name(name, package), shelf_id, package))


def set_paid(c, shelf_id: int, package: str, paid: bool) -> None:
    """Купленное ли — по ответу Google Play при скачивании."""
    if core is not None:
        return core.db_set_paid(c, shelf_id, package, paid)
    c.execute("UPDATE android_apps SET paid=? WHERE shelf_id=? AND package=?", (int(paid), shelf_id, package))


def set_status(c, shelf_id: int, package: str, status: str, error: str | None = None) -> None:
    if core is not None:
        return core.db_set_android_status(c, shelf_id, package, status, error)
    if error is None and status in ("queued", "downloading"):
        # Метка подписи относится к текущему APK: ожидание задания её не отменяет.
        c.execute("UPDATE android_apps SET status=? WHERE shelf_id=? AND package=?", (status, shelf_id, package))
        return
    c.execute("UPDATE android_apps SET status=?, last_error=? WHERE shelf_id=? AND package=?",
              (status, (error or "")[:500], shelf_id, package))


def set_checked(c, shelf_id: int, package: str, now: str, result: str, etag: str | None = None) -> None:
    """Итог проверки обновления (same | updated | pending | error); etag — признаки файла по ссылке, None — прежние."""
    if core is not None:
        return core.db_set_android_checked(c, shelf_id, package, now, result, etag)
    c.execute("UPDATE android_apps SET checked_at=?, check_result=?, source_etag=COALESCE(?, source_etag) "
              "WHERE shelf_id=? AND package=?", (now, result, etag, shelf_id, package))


def set_etag(c, shelf_id: int, package: str, etag: str) -> None:
    """Признаки файла по ссылке после первого скачивания: первая ночь не качает его заново."""
    if core is not None:
        return core.db_set_etag(c, shelf_id, package, etag)
    c.execute("UPDATE android_apps SET source_etag=? WHERE shelf_id=? AND package=?", (etag, shelf_id, package))


def set_source(c, shelf_id: int, package: str, source: str, source_ref: str, source_page: str = "") -> None:
    """Сменить источник карточки: версии остаются, признаки прежней ссылки — нет."""
    if core is not None:
        return core.db_set_source(c, shelf_id, package, source, source_ref, source_page)
    c.execute("UPDATE android_apps SET source=?, source_ref=?, source_page=?, source_etag='' WHERE shelf_id=? AND package=?",
              (source, source_ref, source_page, shelf_id, package))


def list_apps(c, shelf_id: int) -> list[AppView]:
    if core is not None:
        return core.db_list_android_apps(c, shelf_id, AppView)
    out = []
    prefix = _whats_new_key(shelf_id, "")
    notes = {r["key"][len(prefix):]: json.loads(r["value"]) for r in c.execute(
        "SELECT key, value FROM state WHERE key LIKE ?", (prefix + "%",)) if r["key"].startswith(prefix)}
    active = {r["package"]: "downloading" if r["running"] else "queued" for r in c.execute(
        "SELECT package, MAX(status='running') AS running FROM android_jobs WHERE shelf_id=? "
        "AND status IN ('queued','running') GROUP BY package", (shelf_id,))}
    for a in c.execute("SELECT * FROM android_apps WHERE shelf_id=?", (shelf_id,)).fetchall():
        versions = c.execute("SELECT * FROM android_versions WHERE shelf_id=? AND package=? "
                             "ORDER BY version_code DESC, (role='current') DESC, id DESC", (shelf_id, a["package"])).fetchall()
        vs = {r["role"]: r for r in reversed(versions)}
        current = vs.get("current")
        out.append(AppView(a["package"], a["name"], a["source"], a["source_ref"], a["signer"],
                           active.get(a["package"], a["status"]),
                           a["last_error"], a["checked_at"], a["check_result"], current,
                           vs.get("previous"), vs.get("kept"), vs.get("pending"), bool(a["paid"]),
                           tuple(v for v in versions if v["role"] in ("current", "previous", "kept")), a["source_page"],
                           _version_note(notes.get(a["package"], {}), current) if current else "",
                           vs.get("candidate"), {v["id"]: _version_note(notes.get(a["package"], {}), v)
                                                 for v in versions}))
    return sorted(out, key=lambda v: (v.name.casefold(), v.package))


def has_current(c, shelf_id: int, package: str) -> bool:
    return current_version(c, shelf_id, package) is not None


def current_version(c, shelf_id: int, package: str):
    if core is not None:
        return core.db_downloadable_version(c, shelf_id, package, 0)
    return c.execute("SELECT * FROM android_versions WHERE shelf_id=? AND package=? AND role='current'",
                     (shelf_id, package)).fetchone()


def downloadable_version(c, shelf_id: int, package: str, version_id: int = 0):
    """Без выбора — последняя; явный выбор ограничен полкой, пакетом и принятыми версиями."""
    if not version_id:
        return current_version(c, shelf_id, package)
    if not 0 < version_id <= (1 << 63) - 1:
        return None
    if core is not None:
        return core.db_downloadable_version(c, shelf_id, package, version_id)
    return c.execute("SELECT * FROM android_versions WHERE id=? AND shelf_id=? AND package=? AND role IN ('current','previous','kept')",
                     (version_id, shelf_id, package)).fetchone()


def copy_preview(c, source, target, package):
    if core is not None:
        return core.db_copy_preview(c, source.id, target.id if target else None, package)
    original = get_app(c, source.id, package)
    current = get_app(c, target.id, package) if target else None
    incoming = [dict(v) for v in c.execute(
        "SELECT * FROM android_versions WHERE shelf_id=? AND package=? AND role IN ('current','previous','kept') "
        "ORDER BY (role='current') DESC,version_code DESC,id", (source.id, package))]
    saved = [dict(v) for v in c.execute(
        "SELECT * FROM android_versions WHERE shelf_id=? AND package=? ORDER BY id",
        (target.id, package))] if target else []
    for version in incoming + saved:
        version["version_code_text"] = str(version["version_code"])
    hashes = {v["sha256"] for v in saved}
    pending = any(v["role"] == "pending" for v in saved)
    signer = current["signer"] if current else ""
    rows = []
    for v in incoming:
        denied = target is not None and rejected_apk(c, target.id, package, v["sha256"])
        different = bool(signer and signer != v["signer"])
        state = ("Уже есть по SHA-256" if v["sha256"] in hashes else "Ранее отклонена" if denied else
                 "Ждёт решения по существующей подписи" if different and pending else
                 "Проверка новой подписи; возможно потребуется решение" if different else "Будет добавлена")
        rows.append({"v": v, "state": state,
                     "add": v["sha256"] not in hashes and not denied and not (different and pending)})
    fields = ("name", "source", "source_ref", "source_page", "google_account_id", "paid", "signer")
    snapshot = [dict((k, original[k]) for k in fields), dict((k, current[k]) for k in fields) if current else None,
                rows, saved]
    digest = hashlib.sha256(json.dumps(snapshot, sort_keys=True).encode()).hexdigest()
    return {"original": original, "target": current, "rows": rows, "total": sum(r["v"]["size"] for r in rows if r["add"]),
            "count": sum(r["add"] for r in rows), "snapshot": digest, "saved": saved}


def copy_selection(plan, digests) -> list:
    if core is not None:
        return core.db_copy_selection(plan, digests)
    return [row["v"] for row in plan["rows"] if row["add"] and row["v"]["sha256"] in digests]


def copy_signer(plan, selected) -> str:
    if core is not None:
        return core.db_copy_signer(plan, selected)
    return (plan["target"]["signer"] if plan["target"] else "") or selected[0]["signer"]


def copy_default(plan) -> set[str]:
    if core is not None:
        return core.db_copy_default(plan)
    selected = copy_selection(plan, {row["v"]["sha256"] for row in plan["rows"]})
    if not selected:
        return set()
    signer = copy_signer(plan, selected)
    other = next((v["sha256"] for v in selected if v["signer"] != signer), None)
    return {v["sha256"] for v in selected if v["signer"] == signer or v["sha256"] == other}


def copy_client_versions(versions) -> list:
    if core is not None:
        return core.db_copy_client_versions(versions)
    fields = ("sha256", "version_name", "version_code_text", "size", "signer", "role", "pinned")
    return [{key: version[key] for key in fields} for version in versions]


def apps_to_check(c) -> list[sqlite3.Row]:
    """Ночная проверка: все полки; свой файл (upload) не проверяется, Google Play — только аккаунтом с действующим
    подключением."""
    if core is not None:
        return core.db_android_checks(c)
    return c.execute("SELECT * FROM android_apps WHERE status IN ('ok', 'error') AND (source IN ('rustore', 'link', "
                     "'appgallery', 'fdroid', 'fdroid_archive', 'izzy', 'github', 'codeberg', 'gitlab', 'apkpure') "
                     f"OR source = 'play' AND google_account_id IN ({PLAY_OK})) ORDER BY shelf_id, package").fetchall()


def app_removal(c, shelf_id: int, package: str):
    if core is not None:
        return core.db_app_removal(c, shelf_id, package, True)
    return get_app(c, shelf_id, package), c.execute(
        "SELECT * FROM android_versions WHERE shelf_id=? AND package=? ORDER BY version_code DESC, id DESC",
        (shelf_id, package)).fetchall()


def remove_app(c, root: Path, shelf_id: int, package: str, snapshot: str | None = None) -> bool:
    """Снять с полки: строки версий и карточки, ждущие задания — cancelled, каталоги — после COMMIT."""
    if core is not None:
        return _change_versions(c, root, remove_dirs, core.db_remove_app, shelf_id, package, True, snapshot)
    with tx(c):
        app, versions = app_removal(c, shelf_id, package)
        if app is None or snapshot is not None and snapshot != removal_snapshot(shelf_id, package, app, versions):
            return False
        dirs = [r["dir"] for r in versions]
        c.execute("DELETE FROM android_versions WHERE shelf_id=? AND package=?", (shelf_id, package))
        c.execute("DELETE FROM android_apps WHERE shelf_id=? AND package=?", (shelf_id, package))
        c.execute("DELETE FROM state WHERE key IN (?, ?, ?, ?, ?)", (_rejected_key(shelf_id, package),
                  pending_mail_key(shelf_id, package), updated_key(shelf_id, package),
                  _whats_new_key(shelf_id, package), _pending_source_key(shelf_id, package)))
        c.execute("UPDATE android_jobs SET status='cancelled', error='снято с полки' "
                  "WHERE shelf_id=? AND package=? AND status='queued'", (shelf_id, package))
    remove_dirs(root, dirs)
    return True


# --- версии ------------------------------------------------------------------

def version_dir(c, shelf_id: int, root: Path, package: str, version_code: int, *, pending: bool = False) -> str:
    """<пакет>-<versionCode>; занято строкой этой полки или каталогом на диске — -2, -3…
    pending — версия ждёт решения по подписи: имя со случайной частью, до решения по ссылке её не скачать."""
    if pending:
        return f"{package}-{version_code}-p{secrets.token_hex(16)}"
    if core is not None:
        return core.db_version_dir(c, shelf_id, root, package, version_code)
    base = name = f"{package}-{version_code}"
    n = 1
    while (c.execute("SELECT 1 FROM android_versions WHERE shelf_id=? AND dir=?", (shelf_id, name)).fetchone()
           is not None or (root / name).exists()):
        n += 1
        name = f"{base}-{n}"
    return name


def _rotate(c, shelf_id: int, package: str, version_code: int, *, keep_history=False) -> list[str]:
    """Место для новой current (version_code): current — previous, из более старых остаётся только закреплённая.
    Каталоги удаляет вызывающий после COMMIT; pending не трогаем. Была current — новая пришла обновлением: метка
    updated_key, чтобы «новая версия» пережила ручное удаление previous."""
    if core is not None:
        return core.db_rotate_apk(c, shelf_id, package, version_code, keep_history)
    old = []
    if not keep_history:
        expired = "shelf_id=? AND package=? AND role IN ('previous', 'kept') AND NOT pinned"
        old = [r["dir"] for r in c.execute(f"SELECT dir FROM android_versions WHERE {expired}", (shelf_id, package))]
        c.execute(f"DELETE FROM android_versions WHERE {expired}", (shelf_id, package))
    c.execute("UPDATE android_versions SET role='kept' WHERE shelf_id=? AND package=? AND role='previous'",
              (shelf_id, package))
    if c.execute("UPDATE android_versions SET role='previous' WHERE shelf_id=? AND package=? AND role='current'",
                 (shelf_id, package)).rowcount:
        c.execute("INSERT OR REPLACE INTO state (key, value) VALUES (?, ?)",
                  (updated_key(shelf_id, package), str(version_code)))
    return old


def updated_key(shelf_id: int, package: str) -> str:
    """versionCode current, пришедшей обновлением (_rotate); метка верна, пока current та же."""
    return f"android_updated:{shelf_id}:{package}"


def updated_packages(c, shelf_id: int) -> set[str]:
    """Пакеты, чья current — обновление, а не первая версия: так и после ручного удаления previous."""
    if core is not None:
        return core.db_updated_packages(c, shelf_id)
    return {r["package"] for r in c.execute(
        "SELECT v.package FROM android_versions v JOIN state s ON s.key = ? || v.package "
        "AND s.value = CAST(v.version_code AS TEXT) WHERE v.shelf_id=? AND v.role='current'",
        (updated_key(shelf_id, ""), shelf_id))}


def add_version(c, root: Path, shelf_id: int, package: str, v: NewApk, now: str, *, keep_history=False) -> str:
    """Новее current — текущая; старая сборка — kept. Другой ключ — pending до решения человека.
    Первая версия задаёт подпись приложения. Карточки нет — AppGone."""
    if core is not None:
        with tx(c):
            role, old = core.db_add_apk(c, shelf_id, package, v, now, keep_history)
        remove_dirs(root, old)
        return role
    with tx(c):
        app = get_app(c, shelf_id, package)
        if app is None:
            raise AppGone(package)
        old = []
        if app["signer"] and app["signer"] != v.signer:
            awaiting = {r[0] for r in c.execute("SELECT role FROM android_versions WHERE shelf_id=? AND package=?",
                                                (shelf_id, package))}
            if "candidate" in awaiting:
                raise PendingUnavailable
            role = "candidate" if "pending" in awaiting else "pending"
            if role == "candidate":
                # Старые версии считали доступными все роли кроме pending.
                set_state(c, READABLE_BY_KEY, "14")
        elif (current := current_version(c, shelf_id, package)) is not None and v.version_code <= current["version_code"]:
            role = "kept"
        else:
            role = "current"
            old = _rotate(c, shelf_id, package, v.version_code, keep_history=keep_history)
            c.execute("UPDATE android_apps SET signer=? WHERE shelf_id=? AND package=?", (v.signer, shelf_id, package))
            if current is not None:  # первая публикация ещё не проверка обновления
                set_checked(c, shelf_id, package, now, "updated")
        c.execute("""INSERT INTO android_versions (shelf_id, package, version_name, version_code, min_sdk, target_sdk,
                         abis, signer, source, size, sha256, dir, downloaded_at, role, signature_verified, rotation_min_sdk, provenance)
                     VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                  (shelf_id, package, v.version_name, v.version_code, v.min_sdk, v.target_sdk, v.abis, v.signer,
                   v.source, v.size, v.sha256, v.dir, now, role, int(v.signature_verified), v.rotation_min_sdk, v.provenance))
        set_status(c, shelf_id, package, "ok", app["last_error"] if role == "kept" else "")
        if role in ("pending", "candidate"):
            set_checked(c, shelf_id, package, now, "pending")
    remove_dirs(root, old)
    return role


def choose_pending(c, root, sid, package, pending_id, candidate_id, replace):
    def intact(keep):
        path = root / keep["dir"] / apk_name(package, keep["version_name"])
        return path.is_file() and path.stat().st_size == keep["size"] and sha256(path) == keep["sha256"]

    if core is not None:
        return _change_versions(c, root, remove_dirs, core.db_choose_pending, sid, package, pending_id,
                                candidate_id, replace, intact)
    with tx(c):
        rows = {r["role"]: r for r in c.execute("SELECT * FROM android_versions WHERE shelf_id=? AND package=? "
                                               "AND role IN ('pending','candidate')", (sid, package))}
        if set(rows) != {"pending", "candidate"} or (rows["pending"]["id"], rows["candidate"]["id"]) != (
                pending_id, candidate_id):
            return False
        keep, drop = (rows["candidate"], rows["pending"]) if replace else (rows["pending"], rows["candidate"])
        if not intact(keep):
            return False
        c.execute("DELETE FROM android_versions WHERE id=?", (drop["id"],))
        if replace:
            c.execute("UPDATE android_versions SET role='pending' WHERE id=?", (keep["id"],))
            c.execute("DELETE FROM state WHERE key IN (?,?)", (pending_mail_key(sid, package),
                                                              _pending_source_key(sid, package)))
    remove_dirs(root, [drop["dir"]])
    return True


def has_candidate(c, sid, package):
    if core is not None:
        return core.db_has_candidate(c, sid, package)
    return c.execute("SELECT 1 FROM android_versions WHERE shelf_id=? AND package=? AND role='candidate'",
                     (sid, package)).fetchone() is not None


def _promote_pending(c, root: Path, shelf_id: int, package: str, p, now: str):
    if core is not None:
        return core.db_accept_pending(c, shelf_id, package, p, now, root, bool(PENDING_DIR_RE.search(p["dir"])))
    current = current_version(c, shelf_id, package)
    role = "kept" if current is not None and p["version_code"] <= current["version_code"] else "current"
    old = []
    if role == "current":
        old = _rotate(c, shelf_id, package, p["version_code"])
        c.execute("UPDATE android_apps SET signer=? WHERE shelf_id=? AND package=?", (p["signer"], shelf_id, package))
        ref = c.execute("SELECT value FROM state WHERE key=?", (_pending_source_key(shelf_id, package),)).fetchone()
        if ref:
            digest, attachment, page = json.loads(ref["value"])
            app = get_app(c, shelf_id, package)
            if digest == p["sha256"] and app["source"] == p["source"] == "fourpda":
                set_source(c, shelf_id, package, "fourpda", attachment, page)
    name = p["dir"]
    if PENDING_DIR_RE.search(name):
        name = version_dir(c, shelf_id, root, package, p["version_code"])
    c.execute("UPDATE android_versions SET role=?, dir=?, available_at=? WHERE id=?",
              (role, name, now if role == "current" else "", p["id"]))
    set_status(c, shelf_id, package, "ok", p["provenance"] if role == "current" else current["provenance"])
    set_checked(c, shelf_id, package, now or p["downloaded_at"], "accepted")
    c.execute("DELETE FROM state WHERE key=?", (pending_mail_key(shelf_id, package),))
    c.execute("DELETE FROM state WHERE key=?", (_pending_source_key(shelf_id, package),))
    return name, old


def accept_pending(c, root: Path, shelf_id: int, package: str, expected: tuple[int, str] | None = None,
                   *, now: str = "") -> bool:
    """Принять pending: новая — current с ротацией, старая — kept; последняя версия и её ключ не понижаются.
    Каталог со случайным именем получает обычное <пакет>-<versionCode>: принятая версия скачивается по ссылкам полки.
    Переименование — последним шагом транзакции; не записалась строка — каталог возвращается на место."""
    renamed = None
    try:
        with tx(c):
            if core is not None:
                p = core.db_pending(c, shelf_id, package, expected)
            else:
                p = c.execute("SELECT * FROM android_versions WHERE shelf_id=? AND package=? "
                              "AND role='pending'", (shelf_id, package)).fetchone()
                if p is not None and (has_candidate(c, shelf_id, package)
                                      or expected is not None and expected != (p["id"], p["sha256"])):
                    return False
            if p is None:
                return False
            path = root / p["dir"] / apk_name(package, p["version_name"])
            try:
                intact = path.stat().st_size == p["size"] and sha256(path) == p["sha256"]
            except OSError:
                intact = False
            if not intact:
                raise PendingUnavailable
            name, old = _promote_pending(c, root, shelf_id, package, p, now)
            if name != p["dir"]:
                (root / p["dir"]).replace(root / name)
                renamed = (root / name, root / p["dir"])
    except BaseException:
        if renamed is not None:
            renamed[0].replace(renamed[1])
        raise
    remove_dirs(root, old)
    return True


def hide_pending(c, root: Path, shelf_id: int, version_id: int) -> bool:
    """pending, скачанная до случайных имён каталогов (<пакет>-<versionCode>), — в каталог со случайным именем, как
    у новых: до решения по подписи её не скачать по угадываемой ссылке. Порядок — как у accept_pending:
    переименование последним шагом транзакции, не записалась строка — каталог возвращается. Имя уже случайное или
    каталога нет — ничего (нет каталога — покажет appshelf check). → переименована ли."""
    renamed = None
    try:
        with tx(c):
            if core is not None:
                move = core.db_hide_pending(c, root, shelf_id, version_id, ANDROID_DIR_RE, PENDING_DIR_RE,
                                            secrets.token_hex)
                if move is None:
                    return False
                old, name = move
            else:
                v = c.execute("SELECT package, version_code, dir FROM android_versions WHERE id=? AND shelf_id=? "
                              "AND role='pending'", (version_id, shelf_id)).fetchone()
                if (v is None or PENDING_DIR_RE.search(v["dir"]) or not ANDROID_DIR_RE.fullmatch(v["dir"])
                        or not (root / v["dir"]).is_dir()):
                    return False
                old = v["dir"]
                name = version_dir(c, shelf_id, root, v["package"], v["version_code"], pending=True)
                if not ANDROID_DIR_RE.fullmatch(name):
                    return False
                c.execute("UPDATE android_versions SET dir=? WHERE id=?", (name, version_id))
            (root / old).replace(root / name)
            renamed = (root / name, root / old)
    except BaseException:
        if renamed is not None:
            renamed[0].replace(renamed[1])
        raise
    return True


def _rejected_key(shelf_id: int, package: str) -> str:
    return f"android_rejected:{shelf_id}:{package}"


def pending_mail_key(shelf_id: int, package: str) -> str:
    """Метка «письмо о версии с другим ключом отправлено»: снимается решением (принять, отклонить) и снятием с полки."""
    return f"android_pending:{shelf_id}:{package}"


def _whats_new_key(shelf_id: int, package: str) -> str:
    return f"android_whatsnew:{shelf_id}:{package}"


def _pending_source_key(shelf_id: int, package: str) -> str:
    return f"android_pending_source:{shelf_id}:{package}"


def set_pending_source(c, shelf_id: int, package: str, version, ref: str, page: str) -> None:
    if core is not None:
        return core.db_set_pending_source(c, shelf_id, package, version, ref, page)
    c.execute("INSERT OR REPLACE INTO state(key, value) VALUES (?, ?)",
              (_pending_source_key(shelf_id, package), json.dumps([version["sha256"], ref, page])))


def _version_note(notes, version) -> str:
    return notes.get(version["sha256"], notes.get(str(version["version_code"]), ""))


def _notes(c, shelf_id: int, package: str) -> dict:
    row = c.execute("SELECT value FROM state WHERE key=?", (_whats_new_key(shelf_id, package),)).fetchone()
    return json.loads(row["value"]) if row else {}


def _save_notes(c, shelf_id: int, package: str, notes) -> None:
    c.execute("INSERT OR REPLACE INTO state(key, value) VALUES (?, ?)",
              (_whats_new_key(shelf_id, package), json.dumps(notes, ensure_ascii=False)))


def set_whats_new(c, shelf_id: int, package: str, version_code: int, text: str, *, digest: str = "") -> None:
    """«Что нового» из источника для конкретного APK. Текст недоверенный:
    управляющие символы убраны, длина ограничена, показ — только как текст (без HTML и Markdown)."""
    if core is not None:
        return core.db_set_whats_new(c, shelf_id, package, version_code, text, digest, WHATS_NEW_MAX)
    text = WHATS_NEW_JUNK.sub("", text.replace("\r\n", "\n").replace("\r", "\n"))
    text = re.sub(r"\n{3,}", "\n\n", "\n".join(line.rstrip() for line in text.split("\n"))).strip()
    if len(text) > WHATS_NEW_MAX:
        text = text[:WHATS_NEW_MAX].rstrip() + "…"
    if not text:
        return
    notes = _notes(c, shelf_id, package)
    if digest:
        live = {r[0] for r in c.execute("SELECT sha256 FROM android_versions WHERE shelf_id=? AND package=?",
                                        (shelf_id, package))}
        notes = {k: v for k, v in notes.items() if not (len(k) == 64 or not k.isdecimal()) or k in live}
        notes.pop(str(version_code), None)
    notes[digest or str(version_code)] = text
    numeric = sorted((k for k in notes if k.isdecimal() and len(k) != 64), key=int)
    for key in numeric[:-3]:
        del notes[key]
    _save_notes(c, shelf_id, package, notes)


def copy_whats_new(c, from_shelf: int, to_shelf: int, package: str, version) -> None:
    if core is not None:
        return core.db_copy_whats_new(c, from_shelf, to_shelf, package, version, WHATS_NEW_MAX)
    text = _version_note(_notes(c, from_shelf, package), version)
    if text:
        set_whats_new(c, to_shelf, package, version["version_code"], text, digest=version["sha256"])


def _rejected(c, shelf_id: int, package: str) -> dict:
    """{"sha256": [хэши отклонённых файлов], "codes": [[источник, versionCode], …]}; прежний формат — список хэшей."""
    row = c.execute("SELECT value FROM state WHERE key=?", (_rejected_key(shelf_id, package),)).fetchone()
    value = json.loads(row["value"]) if row is not None else {}
    return {"sha256": value, "codes": []} if isinstance(value, list) else {"sha256": [], "codes": [], **value}


def rejected_apk(c, shelf_id: int, package: str, sha256: str) -> bool:
    if core is not None:
        return core.db_rejected_apk(c, shelf_id, package, sha256)
    return sha256 in _rejected(c, shelf_id, package)["sha256"]


def rejected_code(c, shelf_id: int, package: str, source: str, version_code: int) -> bool:
    """Эту версию этого источника уже отклонили: проверка обновления не скачивает её заново (решает по-прежнему хэш
    файла — store_apk; пересобранную сборку той же версии проверка увидит со следующей версией)."""
    if core is not None:
        return core.db_rejected_code(c, shelf_id, package, source, version_code)
    return [source, version_code] in _rejected(c, shelf_id, package)["codes"]


def reject_pending(c, root: Path, shelf_id: int, package: str, version_id: int, digest: str | None = None) -> bool:
    """Удалить только выбранную pending; отказ относится к хэшу файла, а не версии или ключу. Версия источника
    запоминается, чтобы ночная проверка не качала тот же файл каждую ночь."""
    if not 0 < version_id <= (1 << 63) - 1:
        return False
    if core is not None:
        return _change_versions(c, root, remove_dirs, core.db_reject_pending, shelf_id, package, version_id, digest)
    with tx(c):
        row = c.execute("SELECT dir, sha256, source, version_code FROM android_versions WHERE id=? AND shelf_id=? "
                        "AND package=? AND role='pending'", (version_id, shelf_id, package)).fetchone()
        if row is None or has_candidate(c, shelf_id, package) or digest is not None and row["sha256"] != digest:
            return False
        c.execute("UPDATE android_apps SET check_result='rejected', last_error='' WHERE shelf_id=? AND package=?",
                  (shelf_id, package))
        rejected = _rejected(c, shelf_id, package)
        hashes = set(rejected["sha256"]) | {row["sha256"]}
        codes = {tuple(x) for x in rejected["codes"]} | {(row["source"], row["version_code"])}
        c.execute("INSERT OR REPLACE INTO state(key, value) VALUES (?, ?)",
                  (_rejected_key(shelf_id, package),
                   json.dumps({"sha256": sorted(hashes), "codes": [list(x) for x in sorted(codes)]})))
        c.execute("DELETE FROM android_versions WHERE id=?", (version_id,))
        c.execute("DELETE FROM state WHERE key=?", (pending_mail_key(shelf_id, package),))
        c.execute("DELETE FROM state WHERE key=?", (_pending_source_key(shelf_id, package),))
        notes = _notes(c, shelf_id, package)
        notes.pop(row["sha256"], None)
        notes.pop(str(row["version_code"]), None)
        _save_notes(c, shelf_id, package, notes)
    remove_dirs(root, [row["dir"]])
    return True


def _version_row(c, shelf_id: int, package: str, version_id: int):
    """Версия приложения этой полки; непринятые версии не закрепляются."""
    return c.execute("SELECT * FROM android_versions WHERE id=? AND shelf_id=? AND package=? "
                     "AND role IN ('current','previous','kept')", (version_id, shelf_id, package)).fetchone()


def pin_version(c, root: Path, shelf_id: int, package: str, version_id: int, snapshot: str | None = None) -> bool:
    """Одна защищённая от автоудаления версия на приложение; скачивание новых версий продолжается."""
    with tx(c):
        if core is not None:
            return core.db_pin_version(c, shelf_id, package, version_id, True, False, False, snapshot) is not None
        row = _version_row(c, shelf_id, package, version_id)
        if row is None or snapshot is not None and snapshot != pin_snapshot(row, pinned_versions(c, shelf_id, package)):
            return False
        c.execute("UPDATE android_versions SET pinned=0 WHERE shelf_id=? AND package=? AND pinned",
                  (shelf_id, package))
        c.execute("UPDATE android_versions SET pinned=1 WHERE id=?", (version_id,))
    return True


def unpin_version(c, root: Path, shelf_id: int, package: str, version_id: int, snapshot: str | None = None) -> bool:
    """Снять защиту: старую kept удалит следующее успешное обновление."""
    with tx(c):
        if core is not None:
            return core.db_pin_version(c, shelf_id, package, version_id, True, True, False, snapshot) is not None
        row = _version_row(c, shelf_id, package, version_id)
        if row is None or snapshot is not None and snapshot != pin_snapshot(row, pinned_versions(c, shelf_id, package)):
            return False
        c.execute("UPDATE android_versions SET pinned=0 WHERE id=?", (version_id,))
    return True


def pinned_versions(c, shelf_id: int, package: str):
    if core is not None:
        return core.db_pinned_versions(c, shelf_id, package, True)
    return c.execute("SELECT * FROM android_versions WHERE shelf_id=? AND package=? AND pinned ORDER BY id",
                     (shelf_id, package)).fetchall()


def old_version(c, shelf_id: int, package: str, version_id: int):
    if core is not None:
        return core.db_old_version(c, shelf_id, package, version_id, True)
    return c.execute("SELECT v.*, a.name AS app_name FROM android_versions v JOIN android_apps a "
                     "ON a.shelf_id=v.shelf_id AND a.package=v.package "
                     "WHERE v.id=? AND v.shelf_id=? AND v.package=? AND v.role IN ('previous', 'kept')",
                     (version_id, shelf_id, package)).fetchone()


def remove_version(c, root: Path, shelf_id: int, package: str, version_id: int, snapshot: str) -> bool:
    """Удалить подтверждённый старый APK, сохранив текущую и ожидающую решения версии."""
    if core is not None:
        return _change_versions(c, root, remove_dirs, core.db_remove_version, shelf_id, package, version_id,
                                True, snapshot)
    with tx(c):
        row = old_version(c, shelf_id, package, version_id)
        if row is None or version_snapshot(row) != snapshot:
            return False
        c.execute("DELETE FROM android_versions WHERE id=?", (version_id,))
    remove_dirs(root, [row["dir"]])
    return True


def remove_dirs(root: Path, names) -> None:
    for name in names:
        if ANDROID_DIR_RE.fullmatch(name):  # имя из базы, но rmtree без проверки формы не делаем
            rmtree_logged(root / name, f"версия {name}")


# --- задания -----------------------------------------------------------------

def enqueue(c, shelf_id: int, kind: str, now: str, package: str = "", payload: dict | None = None) -> int:
    """add — payload {source, ref, name}; upload — {path, name, package?}; check — package."""
    if core is not None:
        return core.db_enqueue_android(c, shelf_id, kind, now, package, payload)
    result = c.execute("INSERT INTO android_jobs (shelf_id, kind, package, payload, status, created_at) "
                     "SELECT ?, ?, ?, ?, 'queued', ? FROM android_shelves s WHERE s.id=? "
                     "AND (s.user_id IS NULL OR EXISTS (SELECT 1 FROM users WHERE id=s.user_id))",
                     (shelf_id, kind, package, json.dumps(payload, ensure_ascii=False) if payload else "",
                      now, shelf_id))
    if not result.rowcount:
        raise AppGone("полка удалена")
    return result.lastrowid


def take_job(c):
    with tx(c):
        if core is not None:
            return core.db_take_android_job(c)
        job = c.execute(f"SELECT * FROM android_jobs j WHERE status='queued' AND {RUNNABLE} ORDER BY id LIMIT 1"
                        ).fetchone()
        if job is not None:
            c.execute("UPDATE android_jobs SET status='running' WHERE id=?", (job["id"],))
    return job


def requeue_job(c, job_id: int) -> None:
    """Подключение к Play истекло посреди задания: снова в очередь — возьмётся, когда подключат заново."""
    if core is not None:
        return core.db_requeue_job(c, job_id, True)
    c.execute("UPDATE android_jobs SET status='queued' WHERE id=?", (job_id,))


def finish_job(c, job_id: int, status: str, now: str, error: str = "") -> None:
    if core is not None:
        return core.db_finish_job(c, job_id, status, now, error, True)
    c.execute("UPDATE android_jobs SET status=?, finished_at=?, error=? WHERE id=?", (status, now, error[:500], job_id))


def requeue_running(c) -> None:
    """Перезапуск appshelf-web: прерванные задания — снова в очередь."""
    if core is not None:
        return core.db_requeue_running(c, True)
    c.execute("UPDATE android_jobs SET status='queued' WHERE status='running'")


def job_payload(job) -> dict:
    if core is not None:
        return core.db_job_payload(job)
    try:
        payload = json.loads(job["payload"] or "{}")
    except ValueError:
        return {}
    return payload if isinstance(payload, dict) else {}


def open_jobs(c, shelf_id: int) -> list[sqlite3.Row]:
    """Задания добавления, которые видны на странице: ждут, идут или упали (до «Скрыть»)."""
    if core is not None:
        return core.db_open_jobs(c, shelf_id)
    return c.execute("SELECT * FROM android_jobs WHERE shelf_id=? AND kind IN ('add', 'upload', 'copy') "
                     "AND status IN ('queued', 'running', 'error') ORDER BY id", (shelf_id,)).fetchall()


def dismiss_job(c, shelf_id: int, job_id: int) -> bool:
    if core is not None:
        return core.db_dismiss_job(c, shelf_id, job_id)
    return c.execute("UPDATE android_jobs SET status='dismissed' WHERE id=? AND shelf_id=? AND status='error'",
                     (job_id, shelf_id)).rowcount > 0


def card_jobs(c, sid):
    """Все активные задания и последний результат копирования и смены источника по каждой карточке."""
    if core is not None:
        return core.db_card_jobs(c, sid)
    return c.execute("""
        SELECT j.* FROM android_jobs j JOIN android_apps a ON a.shelf_id=j.shelf_id AND a.package=j.package
        WHERE j.shelf_id=? AND (j.status IN ('queued','running') OR j.id IN (
            SELECT MAX(id) FROM android_jobs WHERE shelf_id=? AND (
                kind='copy' OR kind='check' AND CASE WHEN json_valid(payload)
                    THEN json_type(payload,'$.source_change') IS NOT NULL ELSE 0 END)
            GROUP BY package, kind
        ) AND j.status IN ('error','done') AND j.created_at >= a.published_at)
        ORDER BY j.id""", (sid, sid))


def paused_checks(c, sid, package):
    if core is not None:
        return core.db_paused_checks(c, sid, package)
    return [r["id"] for r in c.execute(f"SELECT j.id FROM android_jobs j WHERE j.shelf_id=? AND j.package=? "
                                       f"AND j.status='queued' AND j.kind='check' AND NOT ({RUNNABLE})",
                                       (sid, package))]


def active_for(c, shelf_id: int, package: str) -> bool:
    """Есть ли у пакета задание в очереди или в работе: двойной клик — одно задание."""
    if core is not None:
        return core.db_active_for(c, shelf_id, package)
    return c.execute("SELECT 1 FROM android_jobs WHERE shelf_id=? AND package=? AND status IN ('queued', 'running') "
                     "LIMIT 1", (shelf_id, package)).fetchone() is not None


def has_active(c, shelf_id: int) -> bool:
    if core is not None:
        return core.db_has_active(c, shelf_id)
    return c.execute("SELECT 1 FROM android_jobs WHERE shelf_id=? AND status IN ('queued', 'running') LIMIT 1",
                     (shelf_id,)).fetchone() is not None
