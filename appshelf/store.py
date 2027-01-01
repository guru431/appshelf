"""SQLite appshelf (spec 2026-10-05 §6, 2026-10-08 §5–6): люди и их Apple ID, полки — история покупок, каталог,
версии, задания (у каждого Apple ID свои, account_id), общее состояние ночной проверки.

База на локальном диске (/var/lib/appshelf), пишут два процесса — appshelf-web и ночная проверка:
WAL, busy_timeout и явные транзакции BEGIN IMMEDIATE (tx). Версия схемы — PRAGMA user_version."""
from __future__ import annotations

import errno
import hashlib
import json
import re
import shutil
import sqlite3
import sys
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path

from ._native import core

SCHEMA_VERSION = 14
# Откат — выложить прежний коммит: базу новее себя код берёт, только если её переход записал в state
# schema_readable_by самую старую годную ей версию кода, иначе MigrationError. Правило для переходов с версии 4:
# лишь добавляющий столбцы с умолчаниями или таблицы, которых прежний код не читает, пишет туда прежний
# SCHEMA_VERSION (или значение, что уже там) — откат остаётся рабочим. Переходы до версии 4 ключ не пишут: код
# версий 1–3 базу новее себя не проверяет.
READABLE_BY_KEY = "schema_readable_by"
SCHEMA = """
CREATE TABLE IF NOT EXISTS users (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL,
    role TEXT NOT NULL,
    invite_id INTEGER,
    created_at TEXT NOT NULL,
    epoch INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS accounts (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id INTEGER NOT NULL,
    email TEXT NOT NULL UNIQUE,
    name TEXT NOT NULL DEFAULT '',
    storefront TEXT NOT NULL DEFAULT '',
    session TEXT NOT NULL DEFAULT 'none',
    session_since TEXT NOT NULL DEFAULT '',
    expired_mail_sent TEXT NOT NULL DEFAULT '',
    device_mac TEXT NOT NULL DEFAULT '',
    legacy_pub INTEGER NOT NULL DEFAULT 0,
    last_login_at TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    shelf TEXT NOT NULL DEFAULT '',
    shelf_next TEXT NOT NULL DEFAULT '',
    history_at TEXT NOT NULL DEFAULT ''
);
CREATE TABLE IF NOT EXISTS links (
    id INTEGER PRIMARY KEY,
    kind TEXT NOT NULL,
    token_hash TEXT NOT NULL UNIQUE,
    label TEXT NOT NULL DEFAULT '',
    user_id INTEGER,
    created_at TEXT NOT NULL,
    expires_at TEXT NOT NULL DEFAULT '',
    used_at TEXT NOT NULL DEFAULT '',
    disabled_at TEXT NOT NULL DEFAULT ''
);
CREATE TABLE IF NOT EXISTS purchases (
    account_id INTEGER NOT NULL,
    app_id INTEGER NOT NULL,
    bundle_id TEXT NOT NULL DEFAULT '',
    name TEXT NOT NULL DEFAULT '',
    purchase_date TEXT NOT NULL DEFAULT '',
    refreshed_at TEXT NOT NULL,
    version TEXT NOT NULL DEFAULT '',
    source TEXT NOT NULL DEFAULT 'daap',
    version_at TEXT NOT NULL DEFAULT '',
    PRIMARY KEY (account_id, app_id)
);
CREATE TABLE IF NOT EXISTS apps (
    account_id INTEGER NOT NULL,
    app_id INTEGER NOT NULL,
    name TEXT NOT NULL,
    bundle_id TEXT NOT NULL,
    published_at TEXT NOT NULL,
    status TEXT NOT NULL,
    last_error TEXT NOT NULL DEFAULT '',
    checked_at TEXT NOT NULL DEFAULT '',
    check_result TEXT NOT NULL DEFAULT '',
    PRIMARY KEY (account_id, app_id)
);
CREATE TABLE IF NOT EXISTS versions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    account_id INTEGER NOT NULL,
    app_id INTEGER NOT NULL,
    version TEXT NOT NULL,
    build TEXT NOT NULL,
    external_version_id TEXT NOT NULL,
    min_ios TEXT NOT NULL,
    device_family TEXT NOT NULL,
    size INTEGER NOT NULL,
    dir TEXT NOT NULL,
    downloaded_at TEXT NOT NULL,
    role TEXT NOT NULL,
    built TEXT NOT NULL DEFAULT '',
    sha256 TEXT NOT NULL DEFAULT '',
    pinned INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS jobs (
    id INTEGER PRIMARY KEY,
    account_id INTEGER NOT NULL,
    kind TEXT NOT NULL,
    app_id INTEGER,
    status TEXT NOT NULL,
    created_at TEXT NOT NULL,
    finished_at TEXT NOT NULL DEFAULT '',
    error TEXT NOT NULL DEFAULT '',
    progress TEXT NOT NULL DEFAULT ''
);
CREATE TABLE IF NOT EXISTS removed_checks (
    account_id INTEGER NOT NULL,
    app_id INTEGER NOT NULL,
    checked_at TEXT NOT NULL,
    PRIMARY KEY (account_id, app_id)
);
CREATE TABLE IF NOT EXISTS removed_retries (
    account_id INTEGER NOT NULL,
    app_id INTEGER NOT NULL,
    attempts INTEGER NOT NULL,
    session_at TEXT NOT NULL,
    retry_at TEXT NOT NULL,
    PRIMARY KEY (account_id, app_id)
);
CREATE TABLE IF NOT EXISTS android_shelves (id INTEGER PRIMARY KEY AUTOINCREMENT, user_id INTEGER UNIQUE,
    shelf TEXT NOT NULL, shelf_next TEXT NOT NULL DEFAULT '', created_at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS android_apps (shelf_id INTEGER NOT NULL, package TEXT NOT NULL, name TEXT NOT NULL,
    source TEXT NOT NULL, source_ref TEXT NOT NULL DEFAULT '', signer TEXT NOT NULL DEFAULT '', status TEXT NOT NULL,
    last_error TEXT NOT NULL DEFAULT '', checked_at TEXT NOT NULL DEFAULT '', check_result TEXT NOT NULL DEFAULT '',
    source_etag TEXT NOT NULL DEFAULT '', published_at TEXT NOT NULL, google_account_id INTEGER,
    paid INTEGER NOT NULL DEFAULT 0, source_page TEXT NOT NULL DEFAULT '', PRIMARY KEY (shelf_id, package));
CREATE TABLE IF NOT EXISTS android_versions (id INTEGER PRIMARY KEY AUTOINCREMENT, shelf_id INTEGER NOT NULL, package TEXT NOT NULL,
    version_name TEXT NOT NULL, version_code INTEGER NOT NULL, min_sdk INTEGER NOT NULL, target_sdk INTEGER NOT NULL,
    abis TEXT NOT NULL DEFAULT '', signer TEXT NOT NULL, source TEXT NOT NULL, size INTEGER NOT NULL,
    sha256 TEXT NOT NULL, dir TEXT NOT NULL, downloaded_at TEXT NOT NULL, role TEXT NOT NULL,
    pinned INTEGER NOT NULL DEFAULT 0, signature_verified INTEGER NOT NULL DEFAULT 0,
    rotation_min_sdk INTEGER NOT NULL DEFAULT 0, available_at TEXT NOT NULL DEFAULT '', provenance TEXT NOT NULL DEFAULT '');
CREATE TABLE IF NOT EXISTS android_jobs (id INTEGER PRIMARY KEY, shelf_id INTEGER NOT NULL, kind TEXT NOT NULL,
    package TEXT NOT NULL DEFAULT '', payload TEXT NOT NULL DEFAULT '', status TEXT NOT NULL, created_at TEXT NOT NULL,
    finished_at TEXT NOT NULL DEFAULT '', error TEXT NOT NULL DEFAULT '');
CREATE TABLE IF NOT EXISTS android_uploads (id TEXT PRIMARY KEY, user_id INTEGER NOT NULL, shelf_id INTEGER NOT NULL,
    client_id TEXT NOT NULL, package TEXT NOT NULL DEFAULT '', name TEXT NOT NULL DEFAULT '', filename TEXT NOT NULL,
    size INTEGER NOT NULL, fingerprint TEXT NOT NULL, parts TEXT NOT NULL DEFAULT '{}', created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL, job_id INTEGER, UNIQUE(user_id, client_id));
CREATE TABLE IF NOT EXISTS android_upload_clients (
    user_id INTEGER NOT NULL, client_id TEXT NOT NULL, upload_id TEXT NOT NULL, PRIMARY KEY (user_id, client_id));
CREATE INDEX IF NOT EXISTS android_upload_clients_upload ON android_upload_clients (upload_id);
CREATE TABLE IF NOT EXISTS android_upload_cancellations (
    user_id INTEGER NOT NULL, client_id TEXT NOT NULL, upload_id TEXT NOT NULL, shelf_id INTEGER,
    cancelled_at TEXT NOT NULL, PRIMARY KEY (user_id, client_id));
CREATE INDEX IF NOT EXISTS android_upload_cancelled_upload ON android_upload_cancellations (upload_id);
CREATE TABLE IF NOT EXISTS pin_attempts (key TEXT PRIMARY KEY, count INTEGER NOT NULL, first_at TEXT NOT NULL,
    blocked_until TEXT NOT NULL DEFAULT '');
CREATE TABLE IF NOT EXISTS google_accounts (id INTEGER PRIMARY KEY AUTOINCREMENT, user_id INTEGER NOT NULL,
    sub TEXT NOT NULL UNIQUE, email TEXT NOT NULL, name TEXT NOT NULL DEFAULT '', created_at TEXT NOT NULL,
    last_login_at TEXT NOT NULL DEFAULT '', play TEXT NOT NULL DEFAULT 'none', play_since TEXT NOT NULL DEFAULT '',
    play_country TEXT NOT NULL DEFAULT '', proxy TEXT NOT NULL DEFAULT '', play_mail_sent TEXT NOT NULL DEFAULT '');
CREATE TABLE IF NOT EXISTS state (key TEXT PRIMARY KEY, value TEXT NOT NULL)
"""
# появились в версии 4: время успешной загрузки истории Apple ID; происхождение строки истории (daap — DAAP,
# license — лицензия подтверждена Apple, manual — добавлено по ссылке и не подтверждено) и время проверки её версии;
# итог проверки обновления; SHA-256 IPA и закрепление версии; ход задания
V4_COLUMNS = (
    ("accounts", "history_at TEXT NOT NULL DEFAULT ''"),
    ("purchases", "source TEXT NOT NULL DEFAULT 'daap'"),
    ("purchases", "version_at TEXT NOT NULL DEFAULT ''"),
    ("apps", "check_result TEXT NOT NULL DEFAULT ''"),
    ("versions", "sha256 TEXT NOT NULL DEFAULT ''"),
    ("versions", "pinned INTEGER NOT NULL DEFAULT 0"),
    ("jobs", "progress TEXT NOT NULL DEFAULT ''"),
)
# появились в версии 8 (Google Play): подключение Google-аккаунта к Play, его прокси и письмо об истечении; каким
# аккаунтом качать приложение из Play и купленное ли оно
V8_COLUMNS = (
    ("google_accounts", "play TEXT NOT NULL DEFAULT 'none'"),
    ("google_accounts", "play_since TEXT NOT NULL DEFAULT ''"),
    ("google_accounts", "play_country TEXT NOT NULL DEFAULT ''"),
    ("google_accounts", "proxy TEXT NOT NULL DEFAULT ''"),
    ("google_accounts", "play_mail_sent TEXT NOT NULL DEFAULT ''"),
    ("android_apps", "google_account_id INTEGER"),
    ("android_apps", "paid INTEGER NOT NULL DEFAULT 0"),
)
V9_COLUMNS = (
    ("android_versions", "signature_verified INTEGER NOT NULL DEFAULT 0"),
    ("android_versions", "rotation_min_sdk INTEGER NOT NULL DEFAULT 0"),
)
V10_COLUMNS = (("android_apps", "source_page TEXT NOT NULL DEFAULT ''"),)
V14_COLUMNS = (
    ("android_versions", "available_at TEXT NOT NULL DEFAULT ''"),
    ("android_versions", "provenance TEXT NOT NULL DEFAULT ''"),
)
SHELF_TABLES = ("purchases", "apps", "versions", "jobs", "removed_checks", "removed_retries")
LEGACY_STATE = ("session", "session_since", "account_name", "storefront", "expired_mail_sent")
DIR_RE = re.compile(r"^\d+-[A-Za-z0-9._-]+$")
WORKER_KINDS = ("publish", "refresh_history", "check_removed")
RUNNABLE = "account_id IN (SELECT id FROM accounts WHERE session = 'ok')"  # задания Apple ID, у которых есть вход


class MigrationError(RuntimeError):
    """Схему не перевести: данным версии 1 нужен владелец (APPSHELF_OWNER) или база новее этого кода (откат)."""


class AppGone(Exception):
    """Приложение сняли с публикации, пока качалась версия."""


class AccountGone(Exception):
    """Apple ID удалили, пока шла операция: итог не записываем (строки полки без строки accounts)."""


def _require_account(c, aid: int) -> None:
    if c.execute("SELECT 1 FROM accounts WHERE id=?", (aid,)).fetchone() is None:
        raise AccountGone(aid)


@dataclass(frozen=True)
class NewVersion:
    version: str
    build: str
    external_version_id: str
    min_ios: str
    device_family: str
    size: int
    dir: str
    built: str = ""
    sha256: str = ""


@dataclass
class AppView:
    app_id: int
    name: str
    bundle_id: str
    status: str
    last_error: str
    current: sqlite3.Row | None
    previous: sqlite3.Row | None
    kept: sqlite3.Row | None  # закреплённая версия, вышедшая из двух слотов
    checked_at: str = ""      # последняя проверка обновления и её итог: same | updated | error
    check_result: str = ""


def connect(path: Path, owner_email: str = "") -> sqlite3.Connection:
    """owner_email (APPSHELF_OWNER) нужен только переходу с версии 1, в которой уже есть данные."""
    path.parent.mkdir(parents=True, exist_ok=True)
    c = sqlite3.connect(path, timeout=30, isolation_level=None)  # транзакции — явно, через tx()
    c.row_factory = sqlite3.Row
    try:
        if core is not None:
            upgrade = core.db_prepare(c, SCHEMA_VERSION, READABLE_BY_KEY)
        else:
            c.execute("PRAGMA journal_mode=WAL")
            c.execute("PRAGMA busy_timeout=30000")
            version = _version(c)
            if version > SCHEMA_VERSION and _readable_by(c, version) > SCHEMA_VERSION:  # откат через переход схемы
                raise MigrationError(f"база — схемы версии {version}, а этот appshelf знает только {SCHEMA_VERSION}: "
                                     "выложите версию, создавшую базу, или новее")
            upgrade = version < SCHEMA_VERSION
        if upgrade:
            _upgrade(c, owner_email)
    except BaseException:
        c.close()
        raise
    return c


def _version(c) -> int:
    return c.execute("PRAGMA user_version").fetchone()[0]


def _readable_by(c, version: int) -> int:
    """Самая старая версия кода, которой годится схема базы; переход её не записал — только своя."""
    return int(get_state(c, READABLE_BY_KEY) or version)


def _create(c) -> None:
    # executescript сам делает COMMIT — внутри транзакции перехода нельзя
    for stmt in SCHEMA.split(";"):
        c.execute(stmt)


def _upgrade(c, owner_email: str) -> None:
    """Одной транзакцией: второй процесс ждёт и, проверив версию внутри, видит готовую схему."""
    with tx(c):
        if core is not None:
            return core.db_upgrade(c, owner_email, lambda: datetime.now(timezone.utc).isoformat(timespec="seconds"))
        version = _version(c)
        if version >= SCHEMA_VERSION:
            return
        tables = {r["name"] for r in c.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        if 4 <= version < SCHEMA_VERSION:
            _create(c)
            for table, column in V8_COLUMNS:
                if column.split()[0] not in {r["name"] for r in c.execute(f"PRAGMA table_info({table})")}:
                    c.execute(f"ALTER TABLE {table} ADD COLUMN {column}")
            if not get_state(c, READABLE_BY_KEY):
                set_state(c, READABLE_BY_KEY, "4")
        elif version in (2, 3):
            if version == 2:  # токен каталога полки — в базе; каталоги переносит jobs.move_shelves
                c.execute("ALTER TABLE accounts ADD COLUMN shelf TEXT NOT NULL DEFAULT ''")
                c.execute("ALTER TABLE accounts ADD COLUMN shelf_next TEXT NOT NULL DEFAULT ''")
            for table, column in V4_COLUMNS:
                c.execute(f"ALTER TABLE {table} ADD COLUMN {column}")
            _fill_v4(c)
            _create(c)
        elif "purchases" in tables:
            _from_v1(c, tables, owner_email)
            _fill_v4(c)
        else:
            _create(c)
        c.execute("""CREATE TRIGGER IF NOT EXISTS android_upload_clients_cleanup AFTER DELETE ON android_uploads
                     BEGIN DELETE FROM android_upload_clients WHERE upload_id=old.id; END""")
        # Старые схемы 1–3 имеют отдельный путь перехода: новые столбцы нужны и им.
        for table, column in V9_COLUMNS + V10_COLUMNS + V14_COLUMNS:
            if column.split()[0] not in {r["name"] for r in c.execute(f"PRAGMA table_info({table})")}:
                c.execute(f"ALTER TABLE {table} ADD COLUMN {column}")
        for table in ("versions", "android_versions"):
            ddl = c.execute("SELECT sql FROM sqlite_master WHERE name=?", (table,)).fetchone()[0]
            if "AUTOINCREMENT" not in ddl.upper():
                c.execute(f"ALTER TABLE {table} RENAME TO {table}_legacy_ids")
                statement = next(stmt for stmt in SCHEMA.split(";") if f"EXISTS {table} " in stmt)
                c.execute(statement)
                columns = ", ".join(r["name"] for r in c.execute(f"PRAGMA table_info({table}_legacy_ids)"))
                c.execute(f"INSERT INTO {table} ({columns}) SELECT {columns} FROM {table}_legacy_ids")
                c.execute(f"DROP TABLE {table}_legacy_ids")
                # У версий, удалённых старым кодом, не сохранилась верхняя граница выданных номеров.
                c.execute("DELETE FROM sqlite_sequence WHERE name=?", (table,))
                c.execute(f"INSERT INTO sqlite_sequence SELECT ?, max(1099511627776, coalesce(max(id), 0)) FROM {table}",
                          (table,))
        c.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")


def _fill_v4(c) -> None:
    """Столбцы версии 4 для прежних данных. Строка истории не из DAAP (refreshed_at пуст): заглушка «App Store <id>»
    без bundle id — добавлена по ссылке и не подтверждена, остальные нашла проверка справочника или подтвердило
    скачивание. История загружалась — когда, видно по её строкам."""
    c.execute("""UPDATE purchases SET source = CASE WHEN bundle_id = '' AND name = 'App Store ' || app_id
                     THEN 'manual' ELSE 'license' END WHERE refreshed_at = ''""")
    c.execute("""UPDATE accounts SET history_at = COALESCE((SELECT MAX(refreshed_at) FROM purchases p
                     WHERE p.account_id = accounts.id), '')""")


def _from_v1(c, tables: set[str], owner_email: str) -> None:
    """База версии 1 (один Apple ID): полка — Apple ID №1 владельца, состояние входа — из state в accounts."""
    old = [t for t in SHELF_TABLES if t in tables]
    for t in old:
        c.execute(f"ALTER TABLE {t} RENAME TO {t}_v1")
    _create(c)
    for t in old:
        new = {r["name"] for r in c.execute(f"PRAGMA table_info({t})")}
        keep = ", ".join(r["name"] for r in c.execute(f"PRAGMA table_info({t}_v1)") if r["name"] in new)
        c.execute(f"INSERT INTO {t} (account_id, {keep}) SELECT 1, {keep} FROM {t}_v1")
        c.execute(f"DROP TABLE {t}_v1")
    state = {r["key"]: r["value"] for r in c.execute("SELECT key, value FROM state")}
    has_data = c.execute("SELECT EXISTS (SELECT 1 FROM purchases) OR EXISTS (SELECT 1 FROM apps)").fetchone()[0]
    if has_data or state.get("session"):
        if not owner_email:
            raise MigrationError("задайте APPSHELF_OWNER в appshelf.env — Apple ID владельца нынешних данных")
        now = datetime.now(timezone.utc).isoformat(timespec="seconds")
        name = state.get("account_name", "")
        c.execute("INSERT INTO users (id, name, role, created_at) VALUES (1, ?, 'owner', ?)", (name or owner_email, now))
        c.execute("""INSERT INTO accounts (id, user_id, email, name, storefront, session, session_since,
                         expired_mail_sent, legacy_pub, created_at) VALUES (1, 1, ?, ?, ?, ?, ?, ?, 1, ?)""",
                  (owner_email, name, state.get("storefront", ""), state.get("session") or "none",
                   state.get("session_since", ""), state.get("expired_mail_sent", ""), now))
    for key in LEGACY_STATE:
        c.execute("DELETE FROM state WHERE key=?", (key,))


@contextmanager
def tx(c):
    """BEGIN IMMEDIATE: запись сразу берёт блокировку, второй процесс ждёт (busy_timeout)."""
    c.execute("BEGIN IMMEDIATE")
    try:
        yield
        c.execute("COMMIT")
    except BaseException:
        if c.in_transaction:
            c.execute("ROLLBACK")
        raise


# --- общее состояние (ночная проверка, письмо о месте) -----------------------

def get_state(c, key: str, default: str = "") -> str:
    if core is not None:
        return core.db_get_state(c, key, default)
    row = c.execute("SELECT value FROM state WHERE key=?", (key,)).fetchone()
    return row["value"] if row else default


def set_state(c, key: str, value: str) -> None:
    if core is not None:
        return core.db_set_state(c, key, value)
    c.execute("INSERT INTO state (key, value) VALUES (?, ?) "
              "ON CONFLICT(key) DO UPDATE SET value=excluded.value", (key, value))


def claim_state(c, key: str, value: str) -> bool:
    """Поставить метку, если её нет. True — поставили мы: «одно письмо на эпизод» из двух процессов."""
    with tx(c):
        if core is not None:
            return core.db_claim_state(c, key, value)
        if get_state(c, key):
            return False
        set_state(c, key, value)
    return True


# --- история покупок ---------------------------------------------------------

def upsert_purchases(c, aid: int, items: list[dict], now: str) -> int:
    """Ответ DAAP: строки — source 'daap', и прежние по ссылке или из справочника тоже, прежняя отметка «нет лицензии»
    снимается; время успешной загрузки — в accounts.history_at, и для пустого ответа. Apple ID удалили, пока шёл
    запрос (замок ipatool уже отпущен), — AccountGone."""
    with tx(c):
        if core is not None:
            return core.db_upsert_purchases(c, aid, items, now)
        n = 0
        _require_account(c, aid)
        c.execute("UPDATE accounts SET history_at=? WHERE id=?", (now, aid))
        for it in items:
            app_id = int(it.get("id") or 0)
            if app_id <= 0:
                continue
            c.execute("""INSERT INTO purchases (account_id, app_id, bundle_id, name, purchase_date, refreshed_at, version,
                             source) VALUES (?, ?, ?, ?, ?, ?, ?, 'daap')
                         ON CONFLICT(account_id, app_id) DO UPDATE SET bundle_id=excluded.bundle_id,
                             name=excluded.name, purchase_date=excluded.purchase_date,
                             refreshed_at=excluded.refreshed_at, version=excluded.version, source='daap',
                             version_at=''""",
                      (aid, app_id, str(it.get("bundleId", "")), str(it.get("name", "")),
                       str(it.get("purchaseDate", "")), now, str(it.get("version", ""))))
            clear_no_license(c, aid, app_id)
            _licensed(c, aid, app_id, now)
            n += 1
    return n


def list_purchases(c, aid: int) -> list[sqlite3.Row]:
    if core is not None:
        return core.db_list_purchases(c, aid)
    return c.execute("""SELECT p.*, a.app_id IS NOT NULL AS published FROM purchases p
                        LEFT JOIN apps a ON a.account_id = p.account_id AND a.app_id = p.app_id
                        WHERE p.account_id = ? ORDER BY p.purchase_date DESC, p.name""", (aid,)).fetchall()


def has_purchase(c, aid: int, app_id: int) -> bool:
    if core is not None:
        return core.db_has_purchase(c, aid, app_id)
    return c.execute("SELECT 1 FROM purchases WHERE account_id=? AND app_id=?", (aid, app_id)).fetchone() is not None


def history_refreshed_at(c, aid: int) -> str:
    """Время последней успешной загрузки истории (в том числе пустой); '' — ещё не загружалась."""
    if core is not None:
        return core.db_history_refreshed_at(c, aid)
    row = c.execute("SELECT history_at FROM accounts WHERE id=?", (aid,)).fetchone()
    return row["history_at"] if row is not None else ""


# --- каталог -----------------------------------------------------------------

def _active(c, aid: int, kind: str, app_id) -> bool:
    return c.execute("SELECT 1 FROM jobs WHERE account_id=? AND kind=? AND app_id IS ? "
                     "AND status IN ('queued', 'running')", (aid, kind, app_id)).fetchone() is not None


def _enqueue(c, aid: int, kind: str, app_id, now: str) -> int:
    return c.execute("INSERT INTO jobs (account_id, kind, app_id, status, created_at) VALUES (?, ?, ?, 'queued', ?)",
                     (aid, kind, app_id, now)).lastrowid


def publish(c, aid: int, app_id: int, now: str) -> bool:
    """Строка apps (queued) и задание publish. False — уже в каталоге или нет в истории этого Apple ID."""
    with tx(c):
        if core is not None:
            return core.db_publish(c, aid, app_id, now)
        p = c.execute("SELECT name, bundle_id FROM purchases WHERE account_id=? AND app_id=?", (aid, app_id)).fetchone()
        if p is None:
            return False
        cur = c.execute("INSERT OR IGNORE INTO apps (account_id, app_id, name, bundle_id, published_at, status) "
                        "VALUES (?, ?, ?, ?, ?, 'queued')", (aid, app_id, p["name"], p["bundle_id"], now))
        if cur.rowcount == 0:
            return False
        _enqueue(c, aid, "publish", app_id, now)
    return True


def add_manual(c, aid: int, app_id: int, now: str) -> bool:
    """Публикация по ссылке или ID App Store: удалённые из магазина приложения (СберБанк, VK, банки)
    Apple не отдаёт в истории покупок DAAP, хотя по id они скачиваются. Строка истории — заглушка
    без bundle id, не подтверждённая (manual), пока лицензию не подтвердит скачивание или справочник; имя и
    bundle id подставит первое скачивание (fill_names)."""
    add_known(c, aid, app_id, f"App Store {app_id}", "manual")
    return publish(c, aid, app_id, now)


def has_app(c, aid: int, app_id: int) -> bool:
    if core is not None:
        return core.db_has_app(c, aid, app_id)
    return c.execute("SELECT 1 FROM apps WHERE account_id=? AND app_id=?", (aid, app_id)).fetchone() is not None


def no_license_ids(c, aid: int) -> set[int]:
    """Приложения справочника, на которые у Apple ID нет лицензии (проверены раньше)."""
    if core is not None:
        return core.db_no_license_ids(c, aid)
    return {r["app_id"] for r in c.execute("SELECT app_id FROM removed_checks WHERE account_id=?", (aid,))}


def mark_no_license(c, aid: int, app_id: int, now: str) -> bool:
    """Одной инструкцией с проверкой Apple ID: удалённому строку не вставляем — AccountGone."""
    if core is not None:
        return core.db_mark_no_license(c, aid, app_id, now)
    cur = c.execute("INSERT INTO removed_checks (account_id, app_id, checked_at) SELECT ?, ?, ? "
                    "WHERE EXISTS (SELECT 1 FROM accounts WHERE id=?) "
                    "AND NOT EXISTS (SELECT 1 FROM purchases WHERE account_id=? AND app_id=? AND source='daap') "
                    "ON CONFLICT(account_id, app_id) DO UPDATE SET checked_at=excluded.checked_at",
                    (aid, app_id, now, aid, aid, app_id))
    if cur.rowcount == 0:
        _require_account(c, aid)
        return False
    clear_removed_retry(c, aid, app_id)
    return True


def removed_retry_allowed(c, aid: int, app_id: int, session_at: str, now: str) -> bool:
    """Неопределённый отказ Apple: одна попытка на свежий вход, не более двух до недельного карантина.
    Карантин не означает отсутствие лицензии и не мешает проверять остальные приложения."""
    if core is not None:
        return core.db_removed_retry_allowed(c, aid, app_id, session_at, now)
    row = c.execute("SELECT * FROM removed_retries WHERE account_id=? AND app_id=?", (aid, app_id)).fetchone()
    return row is None or now >= row["retry_at"] or (session_at != row["session_at"] and row["attempts"] < 2)


def removed_retry_status(c, aid: int) -> dict[int, str]:
    """Причины временно непроверенных лицензий для справочника; это не отметка «нет в аккаунте»."""
    if core is not None:
        return core.db_removed_retry_status(c, aid)
    return {r["app_id"]: ("Apple не подтвердил лицензию — повторим после нового входа или " + r["retry_at"][:10]
                          if r["attempts"] < 2 else
                          "Проверка временно отложена после двух отказов Apple — повторим " + r["retry_at"][:10])
            for r in c.execute("SELECT app_id, attempts, retry_at FROM removed_retries WHERE account_id=?", (aid,))}


def mark_removed_retry(c, aid: int, app_id: int, session_at: str, now: str) -> None:
    retry_at = (datetime.fromisoformat(now) + timedelta(days=7)).isoformat(timespec="seconds")
    with tx(c):
        if core is not None:
            return core.db_mark_removed_retry(c, aid, app_id, session_at, now, retry_at)
        _require_account(c, aid)
        if c.execute("SELECT 1 FROM purchases WHERE account_id=? AND app_id=? AND source='daap'",
                     (aid, app_id)).fetchone():
            return
        c.execute("INSERT INTO removed_retries (account_id, app_id, attempts, session_at, retry_at) "
                  "VALUES (?, ?, 1, ?, ?) ON CONFLICT(account_id, app_id) DO UPDATE SET "
                  "attempts=CASE WHEN retry_at<=? THEN 1 ELSE attempts+1 END, "
                  "session_at=excluded.session_at, retry_at=excluded.retry_at",
                  (aid, app_id, session_at, retry_at, now))


def clear_removed_retry(c, aid: int, app_id: int) -> None:
    if core is not None:
        return core.db_clear_removed_retry(c, aid, app_id)
    c.execute("DELETE FROM removed_retries WHERE account_id=? AND app_id=?", (aid, app_id))


def set_purchase_version(c, aid: int, app_id: int, version: str, now: str) -> None:
    """Версия строки не из DAAP — последняя доступная, с временем проверки."""
    if core is not None:
        return core.db_set_purchase_version(c, aid, app_id, version, now, False)
    c.execute("UPDATE purchases SET version=?, version_at=? WHERE account_id=? AND app_id=? AND source!='daap'",
              (version, now, aid, app_id))


def set_downloaded(c, aid: int, app_id: int, version: str, now: str) -> None:
    """Apple отдал IPA: лицензия подтверждена (manual → license, прежняя отметка «нет лицензии» — прочь), версия из
    него — в строку «Покупок» не из DAAP (свои строки DAAP обновляет сам)."""
    with tx(c):
        if core is not None:
            core.db_set_purchase_version(c, aid, app_id, version, now, True)
        else:
            c.execute("UPDATE purchases SET version=?, version_at=?, source='license' "
                      "WHERE account_id=? AND app_id=? AND source != 'daap'", (version, now, aid, app_id))
        clear_no_license(c, aid, app_id)


def confirm_license(c, aid: int, app_id: int, now: str) -> None:
    """Добавленное по ссылке подтвердила проверка справочника: Apple отдаёт его версии этому Apple ID."""
    with tx(c):
        if core is not None:
            return core.db_confirm_license(c, aid, app_id, now)
        c.execute("UPDATE purchases SET source='license' WHERE account_id=? AND app_id=? AND source='manual'",
                  (aid, app_id))
        _licensed(c, aid, app_id, now)


def _licensed(c, aid: int, app_id: int, now: str) -> None:
    """В транзакции вызывающего: лицензия подтверждена — приложение «нет в покупках» (nolicense) снова в очередь
    публикации, иначе оно так и висело бы без кнопки, а ночь его пропускает."""
    if c.execute("UPDATE apps SET status='queued', last_error='' WHERE account_id=? AND app_id=? "
                 "AND status='nolicense'", (aid, app_id)).rowcount and not _active(c, aid, "publish", app_id):
        _enqueue(c, aid, "publish", app_id, now)


def clear_no_license(c, aid: int, app_id: int) -> None:
    if core is not None:
        return core.db_clear_no_license(c, aid, app_id, clear_removed_retry)
    c.execute("DELETE FROM removed_checks WHERE account_id=? AND app_id=?", (aid, app_id))
    clear_removed_retry(c, aid, app_id)


def add_known(c, aid: int, app_id: int, name: str, source: str) -> None:
    """Строка «Покупок» для приложения, которого нет в DAAP (удалено из App Store): bundle id пуст. source —
    'license' (лицензию нашла проверка справочника) или 'manual' (добавлено по ссылке); прежнюю строку и её source
    не трогаем. Удалённому Apple ID строку не вставляем — AccountGone."""
    if core is not None:
        return core.db_add_known(c, aid, app_id, name, source)
    cur = c.execute("INSERT OR IGNORE INTO purchases (account_id, app_id, name, refreshed_at, source) "
                    "SELECT ?, ?, ?, '', ? WHERE EXISTS (SELECT 1 FROM accounts WHERE id=?)",
                    (aid, app_id, name, source, aid))
    if cur.rowcount == 0:  # строка уже была — или Apple ID нет
        _require_account(c, aid)


def unconfirmed(c, aid: int, app_id: int) -> bool:
    """Строка «Покупок» добавлена по ссылке, и лицензию Apple не подтвердил (ни скачивание, ни справочник)."""
    if core is not None:
        return core.db_unconfirmed(c, aid, app_id)
    return c.execute("SELECT 1 FROM purchases WHERE account_id=? AND app_id=? AND source='manual'",
                     (aid, app_id)).fetchone() is not None


def drop_purchase(c, aid: int, app_id: int) -> None:
    if core is not None:
        return core.db_drop_purchase(c, aid, app_id)
    c.execute("DELETE FROM purchases WHERE account_id=? AND app_id=?", (aid, app_id))


def fill_names(c, aid: int, app_id: int, name: str, bundle_id: str) -> None:
    """Имя и bundle id из IPA — для строк, добавленных по ссылке (bundle id пуст)."""
    with tx(c):
        if core is not None:
            return core.db_fill_names(c, aid, app_id, name, bundle_id)
        for table in ("apps", "purchases"):
            c.execute(f"UPDATE {table} SET name=?, bundle_id=? WHERE account_id=? AND app_id=? AND bundle_id=''",
                      (name, bundle_id, aid, app_id))


def retry(c, aid: int, app_id: int, now: str) -> bool:
    """«Повторить» — после ошибки и после «нет в покупках» (купили позже, а историю ещё не обновляли)."""
    with tx(c):
        if core is not None:
            return core.db_retry(c, aid, app_id, now)
        if c.execute("SELECT 1 FROM apps WHERE account_id=? AND app_id=? AND status IN ('error', 'nolicense')",
                     (aid, app_id)).fetchone() is None:
            return False
        c.execute("UPDATE apps SET status='queued', last_error='' WHERE account_id=? AND app_id=?", (aid, app_id))
        if not _active(c, aid, "publish", app_id):
            _enqueue(c, aid, "publish", app_id, now)
    return True


def check_update(c, aid: int, app_id: int, now: str) -> bool:
    """«Проверить обновление» приложения с рабочей current: задание publish, если такого нет в очереди или в работе,
    приложение — queued. False — нет рабочей версии или приложение уже в очереди или скачивается."""
    with tx(c):
        if core is not None:
            return core.db_check_update(c, aid, app_id, now)
        return _check_update(c, aid, app_id, now)


def check_updates(c, aid: int, now: str) -> int:
    """«Проверить обновления всех»: check_update каждого приложения полки одной транзакцией; повторное нажатие
    заданий не плодит (_active). Число поставленных."""
    with tx(c):
        if core is not None:
            return core.db_check_updates(c, aid, now)
        ids = [r["app_id"] for r in c.execute("SELECT app_id FROM apps WHERE account_id=?", (aid,))]
        return sum(_check_update(c, aid, app_id, now) for app_id in ids)


def _check_update(c, aid: int, app_id: int, now: str) -> bool:
    if c.execute("SELECT 1 FROM apps WHERE account_id=? AND app_id=? AND status IN ('ok', 'error')",
                 (aid, app_id)).fetchone() is None or current_version(c, aid, app_id) is None:
        return False
    if _active(c, aid, "publish", app_id):
        return False
    c.execute("UPDATE apps SET status='queued' WHERE account_id=? AND app_id=?", (aid, app_id))
    _enqueue(c, aid, "publish", app_id, now)
    return True


def app_removal(c, aid: int, app_id: int):
    if core is not None:
        return core.db_app_removal(c, aid, app_id, False)
    app = c.execute("SELECT * FROM apps WHERE account_id=? AND app_id=?", (aid, app_id)).fetchone()
    rows = c.execute("SELECT * FROM versions WHERE account_id=? AND app_id=? ORDER BY id", (aid, app_id)).fetchall()
    return app, rows


def _change_versions(c, root, remove, change, *args) -> bool:
    """Rust проверяет снимок и меняет строки. Каталоги можно трогать только после COMMIT."""
    with tx(c):
        dirs = change(c, *args)
    if dirs is None:
        return False
    remove(root, dirs)
    return True


def unpublish(c, aid: int, root: Path, app_id: int, snapshot: str | None = None) -> bool:
    """Каталоги версий и строка apps; история покупок остаётся (spec 2026-10-05 §7.3)."""
    if core is not None:
        return _change_versions(c, root, remove_dirs, core.db_remove_app, aid, app_id, False, snapshot)
    with tx(c):
        app, versions = app_removal(c, aid, app_id)
        if app is None or snapshot is not None and snapshot != removal_snapshot(aid, app_id, app, versions):
            return False
        dirs = [r["dir"] for r in versions]
        c.execute("DELETE FROM versions WHERE account_id=? AND app_id=?", (aid, app_id))
        c.execute("DELETE FROM apps WHERE account_id=? AND app_id=?", (aid, app_id))
        c.execute("UPDATE jobs SET status='cancelled', error='снято с публикации' "
                  "WHERE account_id=? AND app_id=? AND status='queued'", (aid, app_id))
    remove_dirs(root, dirs)
    return True


def list_apps(c, aid: int) -> list[AppView]:
    if core is not None:
        return core.db_list_apps(c, aid, AppView)
    out = []
    for a in c.execute("SELECT * FROM apps WHERE account_id=?", (aid,)).fetchall():
        vs = {r["role"]: r for r in c.execute("SELECT * FROM versions WHERE account_id=? AND app_id=?",
                                              (aid, a["app_id"]))}
        out.append(AppView(a["app_id"], a["name"], a["bundle_id"], a["status"], a["last_error"],
                           vs.get("current"), vs.get("previous"), vs.get("kept"), a["checked_at"], a["check_result"]))
    # по алфавиту в Python: COLLATE NOCASE в SQLite не знает кириллицу («альфа» после «Яндекс»)
    return sorted(out, key=lambda v: (v.name.casefold(), v.app_id))


def updated_ids(c, aid: int) -> set[int]:
    """Приложения, чья current — не первая версия с публикации: до её записи успешно завершилось задание скачивания
    (publish или ночное update) этой публикации. По previous нельзя — её удаляют вручную («Удалить <версию>»)."""
    if core is not None:
        return core.db_updated_ids(c, aid)
    return {r["app_id"] for r in c.execute(
        """SELECT v.app_id FROM versions v JOIN apps a ON a.account_id = v.account_id AND a.app_id = v.app_id
           WHERE v.account_id = ? AND v.role = 'current' AND EXISTS (
               SELECT 1 FROM jobs j WHERE j.account_id = v.account_id AND j.app_id = v.app_id
               AND j.kind IN ('publish', 'update') AND j.status = 'done'
               AND j.created_at >= a.published_at AND j.finished_at < v.downloaded_at)""", (aid,))}


def apps_to_check(c, aid: int) -> list[sqlite3.Row]:
    if core is not None:
        return core.db_apps_to_check(c, aid)
    return c.execute("SELECT * FROM apps WHERE account_id=? AND status IN ('ok', 'error') ORDER BY app_id",
                     (aid,)).fetchall()


def set_app_status(c, aid: int, app_id: int, status: str, error: str = "") -> None:
    if core is not None:
        return core.db_set_app_status(c, aid, app_id, status, error)
    c.execute("UPDATE apps SET status=?, last_error=? WHERE account_id=? AND app_id=?",
              (status, error[:500], aid, app_id))


def set_checked(c, aid: int, app_id: int, now: str, result: str) -> None:
    """Итог проверки обновления: same — новее нет, updated — скачана новая версия, error — не удалось (текст — в
    last_error, current остаётся)."""
    if core is not None:
        return core.db_set_checked(c, aid, app_id, now, result)
    c.execute("UPDATE apps SET checked_at=?, check_result=? WHERE account_id=? AND app_id=?",
              (now, result, aid, app_id))


# --- версии ------------------------------------------------------------------

def current_version(c, aid: int, app_id: int):
    if core is not None:
        return core.db_current_version(c, aid, app_id)
    return c.execute("SELECT * FROM versions WHERE account_id=? AND app_id=? AND role='current'",
                     (aid, app_id)).fetchone()


def dir_in_use(c, aid: int, name: str) -> bool:
    if core is not None:
        return core.db_dir_in_use(c, aid, name)
    return c.execute("SELECT 1 FROM versions WHERE account_id=? AND dir=?", (aid, name)).fetchone() is not None


def add_version(c, aid: int, root: Path, app_id: int, v: NewVersion, now: str) -> None:
    """Новая версия — current, прежняя current — previous, прежняя previous — с диска (spec 2026-10-05 §7.4),
    а закреплённая — в kept, каталог остаётся."""
    if core is not None:
        with tx(c):
            old = core.db_add_ipa(c, aid, app_id, v, now)
        remove_dirs(root, old)
        return
    with tx(c):
        if not has_app(c, aid, app_id):
            raise AppGone(app_id)
        old = [r["dir"] for r in c.execute(
            "SELECT dir FROM versions WHERE account_id=? AND app_id=? AND role='previous' AND NOT pinned", (aid, app_id))]
        c.execute("DELETE FROM versions WHERE account_id=? AND app_id=? AND role='previous' AND NOT pinned", (aid, app_id))
        c.execute("UPDATE versions SET role='kept' WHERE account_id=? AND app_id=? AND role='previous'", (aid, app_id))
        c.execute("UPDATE versions SET role='previous' WHERE account_id=? AND app_id=? AND role='current'", (aid, app_id))
        c.execute("""INSERT INTO versions (account_id, app_id, version, build, external_version_id, min_ios,
                         device_family, size, dir, downloaded_at, built, sha256, role)
                     VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'current')""",
                  (aid, app_id, v.version, v.build, v.external_version_id, v.min_ios, v.device_family,
                   v.size, v.dir, now, v.built, v.sha256))
        c.execute("UPDATE apps SET status='ok', last_error='' WHERE account_id=? AND app_id=?", (aid, app_id))
    remove_dirs(root, old)


def _version_row(c, aid: int, app_id: int, version_id: int):
    if core is not None:
        return core.db_version_row(c, aid, app_id, version_id, False)
    return c.execute("SELECT * FROM versions WHERE id=? AND account_id=? AND app_id=?",
                     (version_id, aid, app_id)).fetchone()


def repair_version(c, aid: int, root: Path, app_id: int, previous, v: NewVersion) -> None:
    if core is not None:
        with tx(c):
            core.db_repair_ipa(c, aid, app_id, previous, v)
        remove_dirs(root, [previous["dir"]])
        return
    with tx(c):
        result = c.execute("""UPDATE versions SET version=?, build=?, min_ios=?, device_family=?,
                              size=?, dir=?, built=?, sha256=? WHERE id=? AND account_id=? AND app_id=?
                              AND role='current' AND dir=?""",
                           (v.version, v.build, v.min_ios, v.device_family, v.size, v.dir, v.built,
                            v.sha256, previous["id"], aid, app_id, previous["dir"]))
        if not result.rowcount:
            raise AppGone(app_id)
        set_app_status(c, aid, app_id, "ok")
    remove_dirs(root, [previous["dir"]])


def _unpin(c, rows) -> list[str]:
    """Снять закрепление: kept — строка (каталог — вызывающему после COMMIT), current/previous — только флаг."""
    dirs = []
    for r in rows:
        if r["role"] == "kept":
            c.execute("DELETE FROM versions WHERE id=?", (r["id"],))
            dirs.append(r["dir"])
        else:
            c.execute("UPDATE versions SET pinned=0 WHERE id=?", (r["id"],))
    return dirs


def pin_version(c, aid: int, root: Path, app_id: int, version_id: int, snapshot: str | None = None,
                *, confirm_drop: bool = False) -> bool:
    """Закрепить версию: переживёт ротацию в роли kept. Не больше одной на приложение — прежнее закрепление снимается
    (прежняя kept — с диска). False — нет такой версии у приложения этой полки."""
    if core is not None:
        return _change_versions(c, root, remove_dirs, core.db_pin_version, aid, app_id, version_id,
                                False, False, confirm_drop, snapshot)
    with tx(c):
        row = _version_row(c, aid, app_id, version_id)
        if row is None:
            return False
        pinned = pinned_versions(c, aid, app_id)
        if snapshot is not None and (snapshot != pin_snapshot(row, pinned)
                                     or not confirm_drop and pin_drops(row, pinned, unpin=False)):
            return False
        old = [] if row["pinned"] else _unpin(c, pinned)
        c.execute("UPDATE versions SET pinned=1 WHERE id=?", (version_id,))
    remove_dirs(root, old)
    return True


def unpin_version(c, aid: int, root: Path, app_id: int, version_id: int, snapshot: str | None = None,
                  *, confirm_drop: bool = False) -> bool:
    """Снять закрепление: kept — строка и каталог, current/previous — только флаг. False — нет такой версии."""
    if core is not None:
        return _change_versions(c, root, remove_dirs, core.db_pin_version, aid, app_id, version_id,
                                False, True, confirm_drop, snapshot)
    with tx(c):
        row = _version_row(c, aid, app_id, version_id)
        if row is None:
            return False
        pinned = pinned_versions(c, aid, app_id)
        if snapshot is not None and (snapshot != pin_snapshot(row, pinned)
                                     or not confirm_drop and pin_drops(row, pinned, unpin=True)):
            return False
        old = _unpin(c, [row]) if row["pinned"] else []
    remove_dirs(root, old)
    return True


def version_snapshot(row) -> str:
    """Подтверждение относится к этому файлу: SQLite может повторно выдать удалённый id."""
    if core is not None:
        return core.db_version_snapshot(row)
    return snapshot([row[k] for k in ("id", "dir", "sha256", "downloaded_at", "role", "pinned")])


def snapshot(value) -> str:
    if core is not None:
        return core.db_snapshot(value)
    return hashlib.sha256(json.dumps(value).encode("utf-8")).hexdigest()


def removal_snapshot(owner, app_id, app, versions) -> str:
    if core is not None:
        return core.db_removal_snapshot(owner, app_id, app, versions)
    return snapshot([owner, app_id, app["published_at"], [version_snapshot(v) for v in versions]])


def pin_snapshot(row, pinned) -> str:
    if core is not None:
        return core.db_pin_snapshot(row, pinned)
    return snapshot([version_snapshot(row), sorted(version_snapshot(v) for v in pinned)])


def pinned_versions(c, aid: int, app_id: int):
    if core is not None:
        return core.db_pinned_versions(c, aid, app_id, False)
    return c.execute("SELECT * FROM versions WHERE account_id=? AND app_id=? AND pinned", (aid, app_id)).fetchall()


def pin_drops(row, pinned, *, unpin: bool):
    if core is not None:
        return core.db_pin_drops(row, pinned, unpin)
    return [v for v in pinned if v["role"] == "kept" and ((v["id"] == row["id"]) if unpin else not row["pinned"])]


def old_version(c, aid: int, app_id: int, version_id: int):
    if core is not None:
        return core.db_old_version(c, aid, app_id, version_id, False)
    return c.execute("SELECT v.*, a.name AS app_name FROM versions v JOIN apps a "
                     "ON a.account_id=v.account_id AND a.app_id=v.app_id "
                     "WHERE v.id=? AND v.account_id=? AND v.app_id=? AND v.role IN ('previous', 'kept')",
                     (version_id, aid, app_id)).fetchone()


def remove_version(c, aid: int, root: Path, app_id: int, version_id: int, snapshot: str) -> bool:
    """Явное удаление старой версии, включая закреплённую; текущая остаётся на полке."""
    if core is not None:
        return _change_versions(c, root, remove_dirs, core.db_remove_version, aid, app_id, version_id, False, snapshot)
    with tx(c):
        row = old_version(c, aid, app_id, version_id)
        if row is None or version_snapshot(row) != snapshot:
            return False
        c.execute("DELETE FROM versions WHERE id=?", (version_id,))
    remove_dirs(root, [row["dir"]])
    return True


def remove_dirs(root: Path, names) -> None:
    for name in names:
        if DIR_RE.fullmatch(name):  # имя из базы, но rmtree без проверки формы не делаем
            rmtree_logged(root / name, f"версия {name}")


def fs_error(exc: OSError) -> str:
    """Описание системной ошибки без имён файлов и текста составных ошибок shutil."""
    code = errno.errorcode.get(exc.errno)
    return f"{type(exc).__name__} ({code})" if code else type(exc).__name__


def rmtree_logged(path: Path, label: str = "каталог архива") -> None:
    """Удаление каталога на шаре после коммита: строк в базе уже нет, повторить удаление нечем — ошибка
    (EBUSY, EIO, шара отвалилась) идёт в журнал службы, чтобы остаток было видно. Каталога нет — не ошибка."""
    def log(func, p, exc):
        if not isinstance(exc, FileNotFoundError):
            print(f"appshelf: не удалось удалить ({label}): {fs_error(exc)}", file=sys.stderr)

    if sys.version_info >= (3, 12):
        shutil.rmtree(path, onexc=log)
    else:
        shutil.rmtree(path, onerror=lambda func, p, info: log(func, p, info[1]))


def shelf_size(c, aid: int) -> int:
    if core is not None:
        return core.db_shelf_size(c, aid)
    return c.execute("SELECT COALESCE(SUM(size), 0) AS s FROM versions WHERE account_id=?", (aid,)).fetchone()["s"]


def version_space(rows) -> dict:
    if core is not None:
        return core.db_version_space(rows)
    report = dict.fromkeys(("current", "previous", "kept", "pending", "pinned", "upload", "rotation"), 0)
    for row in rows:
        role, size = row["role"], row["size"]
        report["pending" if role == "candidate" else role] += size
        if row["pinned"]:
            report["pinned"] += size
        if "source" in row.keys() and row["source"] == "upload":
            report["upload"] += size
        if role in ("previous", "kept") and not row["pinned"]:
            report["rotation"] += size
    return report


def delete_shelf(c, aid: int) -> None:
    """Строки полки Apple ID. Без транзакции: вызывающий удаляет их вместе со строкой accounts."""
    if core is not None:
        return core.db_delete_shelf(c, aid)
    for t in SHELF_TABLES:
        c.execute(f"DELETE FROM {t} WHERE account_id=?", (aid,))


# --- задания -----------------------------------------------------------------

def enqueue_once(c, aid: int, kind: str, app_id, now: str) -> bool:
    """Задание, если такого же нет в очереди или в работе: двойной клик — одно задание."""
    with tx(c):
        if core is not None:
            return core.db_enqueue_once(c, aid, kind, app_id, now)
        _require_account(c, aid)
        if _active(c, aid, kind, app_id):
            return False
        _enqueue(c, aid, kind, app_id, now)
    return True


def take_job(c, kinds=WORKER_KINDS):
    """Задание Apple ID, у которого есть вход. Публикация — раньше фоновых заданий: её ждут у экрана, а проверка
    справочника — минуты; внутри вида — кто раньше нажал."""
    with tx(c):
        if core is not None:
            return core.db_take_job(c, kinds)
        marks = ",".join("?" * len(kinds))
        job = c.execute(f"""SELECT * FROM jobs WHERE status='queued' AND kind IN ({marks}) AND {RUNNABLE}
                            ORDER BY CASE kind WHEN 'publish' THEN 0 WHEN 'refresh_history' THEN 1 ELSE 2 END, id
                            LIMIT 1""", tuple(kinds)).fetchone()
        if job is not None:
            c.execute("UPDATE jobs SET status='running' WHERE id=?", (job["id"],))
    return job


def start_job(c, aid: int, kind: str, app_id: int, now: str) -> int | None:
    """Задание ночной проверки: сразу running, для истории в таблице jobs. Только пока приложение в каталоге Apple ID:
    строки apps нет и после снятия с публикации, и после удаления Apple ID, — None, задание не вставлено."""
    if core is not None:
        return core.db_start_job(c, aid, kind, app_id, now)
    cur = c.execute("INSERT INTO jobs (account_id, kind, app_id, status, created_at) SELECT ?, ?, ?, 'running', ? "
                    "WHERE EXISTS (SELECT 1 FROM apps WHERE account_id=? AND app_id=?)",
                    (aid, kind, app_id, now, aid, app_id))
    return cur.lastrowid if cur.rowcount else None


def finish_job(c, job_id: int, status: str, now: str, error: str = "") -> None:
    """Один атомарный UPDATE. Для совместного изменения задания и приложения вызывающий открывает tx."""
    if core is not None:
        return core.db_finish_job(c, job_id, status, now, error, False)
    c.execute("UPDATE jobs SET status=?, finished_at=?, error=? WHERE id=?", (status, now, error[:500], job_id))


def has_runnable(c, kind: str) -> bool:
    """Есть ли в очереди задание kind, которое обработчик возьмёт (Apple ID с входом). Проверка справочника
    уступает только таким: публикация Apple ID без входа прерывала бы её на каждом шаге."""
    if core is not None:
        return core.db_has_runnable(c, kind)
    return c.execute(f"SELECT 1 FROM jobs WHERE status='queued' AND kind=? AND {RUNNABLE} LIMIT 1",
                     (kind,)).fetchone() is not None


def queue_waiting_reason(c) -> str:
    """Причина ожидания отдельно от ошибки; обе платформы обслуживает один обработчик."""
    if core is not None:
        return core.db_queue_waiting_reason(c)
    running = c.execute("SELECT kind FROM jobs WHERE status='running' ORDER BY id LIMIT 1").fetchone()
    if running is not None and running["kind"] == "check_removed":
        return "Ждёт завершения проверки текущего приложения"
    if running is not None or c.execute("SELECT 1 FROM android_jobs WHERE status='running' LIMIT 1").fetchone():
        return "Ждёт завершения текущего задания"
    return "В очереди — задания Apple и Android выполняются по очереди"


def waiting_reason(c, aid: int, app_id: int) -> str:
    if core is not None:
        return core.db_waiting_reason(c, aid, app_id)
    row = c.execute("SELECT a.session FROM jobs j JOIN accounts a ON a.id=j.account_id "
                    "WHERE j.account_id=? AND j.app_id=? AND j.status='queued' LIMIT 1", (aid, app_id)).fetchone()
    if row is None:
        return ""
    return "Ждёт входа в Apple ID" if row["session"] != "ok" else queue_waiting_reason(c)


def android_waiting_reason(c, shelf_id: int, package: str) -> str:
    if core is not None:
        return core.db_android_waiting_reason(c, shelf_id, package)
    from .android import db as android_db

    row = c.execute(f"SELECT {android_db.RUNNABLE} AS runnable FROM android_jobs j "
                    "WHERE shelf_id=? AND package=? AND status='queued' LIMIT 1",
                    (shelf_id, package)).fetchone()
    if row is None:
        return ""
    return queue_waiting_reason(c) if row["runnable"] else "Ждёт подключения Google Play"


def requeue_job(c, job_id: int) -> None:
    if core is not None:
        return core.db_requeue_job(c, job_id, False)
    c.execute("UPDATE jobs SET status='queued' WHERE id=?", (job_id,))


def set_progress(c, job_id: int, progress: dict) -> None:
    if core is not None:
        return core.db_set_progress(c, job_id, progress)
    c.execute("UPDATE jobs SET progress=? WHERE id=?", (json.dumps(progress), job_id))


def removed_progress(c, aid: int) -> tuple[dict | None, dict | None]:
    """Проверка справочника Apple ID: (ход идущей или ждущей в очереди — None, пока не начата; итог последней
    завершённой — с временем окончания at)."""
    if core is not None:
        return core.db_removed_progress(c, aid)
    active = c.execute("SELECT progress FROM jobs WHERE account_id=? AND kind='check_removed' "
                       "AND status IN ('queued', 'running') ORDER BY id DESC LIMIT 1", (aid,)).fetchone()
    last = c.execute("SELECT progress, finished_at FROM jobs WHERE account_id=? AND kind='check_removed' "
                     "AND status='done' AND progress != '' ORDER BY finished_at DESC, id DESC LIMIT 1", (aid,)).fetchone()
    return (json.loads(active["progress"]) if active is not None and active["progress"] else None,
            {**json.loads(last["progress"]), "at": last["finished_at"]} if last is not None else None)


def requeue_running(c) -> None:
    """Перезапуск appshelf-web: прерванные задания обработчика — снова в очередь, их приложения — queued.
    Задания ночной проверки (update) не трогаем: она может идти прямо сейчас."""
    with tx(c):
        if core is not None:
            return core.db_requeue_running(c, False)
        c.execute("""UPDATE jobs SET status='cancelled', error='Apple ID удалён'
                     WHERE status IN ('queued','running') AND NOT EXISTS
                     (SELECT 1 FROM accounts a WHERE a.id=jobs.account_id)""")
        c.execute("""UPDATE apps SET status='queued' WHERE (account_id, app_id) IN
                     (SELECT account_id, app_id FROM jobs WHERE status='running' AND kind='publish'
                      AND app_id IS NOT NULL)""")
        c.execute("UPDATE jobs SET status='queued' WHERE status='running' AND kind IN ('publish', 'refresh_history', "
                  "'check_removed')")
        c.execute("""UPDATE apps SET
                     status=CASE WHEN EXISTS (SELECT 1 FROM versions v WHERE v.account_id=apps.account_id
                         AND v.app_id=apps.app_id AND v.role='current') THEN 'ok' ELSE 'error' END,
                     last_error='предыдущая загрузка не завершилась'
                     WHERE status IN ('queued','downloading') AND NOT EXISTS (
                         SELECT 1 FROM jobs j WHERE j.account_id=apps.account_id AND j.app_id=apps.app_id
                         AND j.kind IN ('publish','update') AND j.status IN ('queued','running'))""")


def fail_stale_updates(c, now: str) -> None:
    """Начало ночной проверки: остатки прошлой, упавшей на середине."""
    with tx(c):
        if core is not None:
            return core.db_fail_stale_updates(c, now)
        c.execute("UPDATE jobs SET status='error', finished_at=?, error='прервано' "
                  "WHERE status='running' AND kind='update'", (now,))
        stale = c.execute("""SELECT a.account_id, a.app_id, EXISTS (SELECT 1 FROM versions v
                                 WHERE v.account_id = a.account_id AND v.app_id = a.app_id
                                 AND v.role = 'current') AS has_current
                             FROM apps a WHERE a.status = 'downloading' AND NOT EXISTS
                                 (SELECT 1 FROM jobs j WHERE j.account_id = a.account_id AND j.app_id = a.app_id
                                  AND j.kind = 'publish' AND j.status IN ('queued', 'running'))""").fetchall()
        for r in stale:
            if r["has_current"]:
                set_app_status(c, r["account_id"], r["app_id"], "ok")
            else:
                set_app_status(c, r["account_id"], r["app_id"], "error", "скачивание прервано")


def has_running(c, kind: str) -> bool:
    if core is not None:
        return core.db_has_running(c, kind)
    return c.execute("SELECT 1 FROM jobs WHERE kind=? AND status='running' LIMIT 1", (kind,)).fetchone() is not None


def account_running(c, aid: int) -> bool:
    """Идёт ли задание Apple ID (скачивание обработчика или ночной проверки, история, справочник)."""
    if core is not None:
        return core.db_account_running(c, aid)
    return c.execute("SELECT 1 FROM jobs WHERE account_id=? AND status='running' LIMIT 1",
                     (aid,)).fetchone() is not None


def refresh_status(c, aid: int) -> tuple[str, str, str]:
    """Для страницы «Покупки» (/history): (что идёт — "refresh_history" | "check_removed" | "", ошибка последнего
    обновления истории, её время)."""
    if core is not None:
        return core.db_refresh_status(c, aid)
    active = next((k for k in ("refresh_history", "check_removed") if _active(c, aid, k, None)), "")
    last = c.execute("SELECT status, error, finished_at FROM jobs WHERE account_id=? AND kind='refresh_history' "
                     "AND status IN ('done', 'error') ORDER BY id DESC LIMIT 1", (aid,)).fetchone()
    if last is not None and last["status"] == "error" and last["finished_at"] > history_refreshed_at(c, aid):
        return active, last["error"], last["finished_at"]
    return active, "", ""


def has_active_jobs(c, aid: int) -> bool:
    """Есть ли что ждать странице: running — всегда, queued — только когда у Apple ID есть вход."""
    if core is not None:
        return core.db_has_active_jobs(c, aid)
    row = c.execute("SELECT session FROM accounts WHERE id=?", (aid,)).fetchone()
    statuses = ("queued", "running") if row is not None and row["session"] == "ok" else ("running",)
    marks = ",".join("?" * len(statuses))
    return c.execute(f"SELECT 1 FROM jobs WHERE account_id=? AND status IN ({marks}) LIMIT 1",
                     (aid, *statuses)).fetchone() is not None
