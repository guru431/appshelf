import re
import sqlite3

import pytest

from appshelf import people, store

V1 = """
CREATE TABLE purchases (app_id INTEGER PRIMARY KEY, bundle_id TEXT NOT NULL DEFAULT '', name TEXT NOT NULL DEFAULT '',
    purchase_date TEXT NOT NULL DEFAULT '', refreshed_at TEXT NOT NULL, version TEXT NOT NULL DEFAULT '');
CREATE TABLE apps (app_id INTEGER PRIMARY KEY, name TEXT NOT NULL, bundle_id TEXT NOT NULL, published_at TEXT NOT NULL,
    status TEXT NOT NULL, last_error TEXT NOT NULL DEFAULT '', checked_at TEXT NOT NULL DEFAULT '');
CREATE TABLE versions (id INTEGER PRIMARY KEY, app_id INTEGER NOT NULL, version TEXT NOT NULL, build TEXT NOT NULL,
    external_version_id TEXT NOT NULL, min_ios TEXT NOT NULL, device_family TEXT NOT NULL, size INTEGER NOT NULL,
    dir TEXT NOT NULL, downloaded_at TEXT NOT NULL, role TEXT NOT NULL, built TEXT NOT NULL DEFAULT '');
CREATE TABLE jobs (id INTEGER PRIMARY KEY, kind TEXT NOT NULL, app_id INTEGER, status TEXT NOT NULL,
    created_at TEXT NOT NULL, finished_at TEXT NOT NULL DEFAULT '', error TEXT NOT NULL DEFAULT '');
CREATE TABLE state (key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE removed_checks (app_id INTEGER PRIMARY KEY, checked_at TEXT NOT NULL);
"""


def v1(path):
    """База версии 1 с одним Apple ID: покупка, опубликованное приложение, версия, задание, состояние входа."""
    c = sqlite3.connect(path)
    c.executescript("BEGIN;" + V1)
    c.execute("INSERT INTO purchases VALUES (123, 'ru.sberbank.onlineiphone', 'СберБанк', '2020-01-02', 't0', '12.15')")
    c.execute("INSERT INTO apps VALUES (123, 'СберБанк', 'ru.sberbank.onlineiphone', 't0', 'ok', '', '')")
    c.execute("INSERT INTO versions VALUES (5, 123, '12.15', '1', '900', '13.0', 'iphone', 10, '123-12.15', 't0', "
              "'current', '')")
    c.execute("INSERT INTO jobs VALUES (9, 'publish', 123, 'done', 't0', 't1', '')")
    c.execute("INSERT INTO removed_checks VALUES (564177498, 't0')")
    c.executemany("INSERT INTO state VALUES (?, ?)", [
        ("session", "ok"), ("session_since", "t2"), ("account_name", "Иван Петров"), ("storefront", "RU"),
        ("expired_mail_sent", ""), ("nightly_last", "t3"), ("nightly_result", "обновлено 0")])
    c.commit()
    c.close()


def test_v1_shelf_becomes_owner_apple_id(tmp_path):
    db = tmp_path / "appshelf.db"
    v1(db)
    c = store.connect(db, "owner@example")
    assert c.execute("PRAGMA user_version").fetchone()[0] == store.SCHEMA_VERSION
    [user] = people.list_users(c)
    assert (user.id, user.name, user.role) == (1, "Иван Петров", "owner")
    a = people.get_account(c, 1)
    assert (a.user_id, a.email, a.name, a.storefront, a.session, a.session_since, a.legacy_pub, a.device_mac) == \
        (1, "owner@example", "Иван Петров", "RU", "ok", "t2", True, "")
    for t in ("purchases", "apps", "versions", "jobs", "removed_checks"):
        assert {r[0] for r in c.execute(f"SELECT account_id FROM {t}")} == {1}, t
    assert c.execute("SELECT COUNT(*) FROM removed_retries").fetchone()[0] == 0
    assert [(r["version"], r["source"]) for r in store.list_purchases(c, 1)] == [("12.15", "daap")]
    assert a.history_at == "t0"
    assert store.current_version(c, 1, 123)["id"] == 5 and store.no_license_ids(c, 1) == {564177498}
    assert c.execute("SELECT id FROM jobs").fetchone()[0] == 9
    assert {r["key"] for r in c.execute("SELECT key FROM state")} == {"nightly_last", "nightly_result"}
    assert not c.execute("SELECT name FROM sqlite_master WHERE name LIKE '%\\_v1' ESCAPE '\\'").fetchall()
    c.close()
    c = store.connect(db, "owner@example")                        # повторное открытие ничего не меняет
    assert len(people.all_accounts(c)) == 1 and len(store.list_purchases(c, 1)) == 1
    c.close()


def test_v1_with_data_needs_owner(tmp_path):
    db = tmp_path / "appshelf.db"
    v1(db)
    with pytest.raises(store.MigrationError, match="APPSHELF_OWNER"):
        store.connect(db, "")
    c = sqlite3.connect(db)                                        # переход откатился целиком
    assert c.execute("PRAGMA user_version").fetchone()[0] == 0
    assert c.execute("SELECT COUNT(*) FROM purchases").fetchone()[0] == 1
    assert c.execute("SELECT value FROM state WHERE key='session'").fetchone()[0] == "ok"
    c.close()


def test_newer_schema_refused_unless_declared_readable(tmp_path):
    # откат кода через переход схемы: прежний код не знает новых столбцов и статусов — ясная ошибка, а не тихие
    # сбои; переход, лишь добавивший столбцы с умолчаниями, объявляет схему годной прежней версии кода
    db = tmp_path / "appshelf.db"
    store.connect(db, "").close()
    c = sqlite3.connect(db)
    c.execute(f"PRAGMA user_version = {store.SCHEMA_VERSION + 1}")
    c.close()
    with pytest.raises(store.MigrationError, match=f"версии {store.SCHEMA_VERSION + 1}"):
        store.connect(db, "")
    c = sqlite3.connect(db)
    c.execute("INSERT INTO state (key, value) VALUES (?, ?)", (store.READABLE_BY_KEY, str(store.SCHEMA_VERSION)))
    c.commit()
    c.close()
    c = store.connect(db, "")
    assert c.execute("PRAGMA user_version").fetchone()[0] == store.SCHEMA_VERSION + 1   # прежний код схему не трогает
    c.close()


def test_empty_database_gets_schema_without_owner(tmp_path):
    c = store.connect(tmp_path / "appshelf.db", "")
    assert c.execute("PRAGMA user_version").fetchone()[0] == store.SCHEMA_VERSION
    assert people.list_users(c) == [] and people.all_accounts(c) == []
    c.close()


def v3_schema() -> str:
    """Схема версии 3: нынешняя без таблиц Android (версия 5) и без столбцов версии 4."""
    schema = ";".join(s for s in store.SCHEMA.split(";") if "android_" not in s)
    for _, column in store.V4_COLUMNS:
        assert schema.count(",\n    " + column) == 1, column
        schema = schema.replace(",\n    " + column, "")
    return schema


def columns(c) -> dict:
    tables = [r[0] for r in c.execute("SELECT name FROM sqlite_master WHERE type='table' AND name != 'sqlite_sequence'")]
    return {t: sorted(r[1] for r in c.execute(f"PRAGMA table_info({t})")) for t in tables}


def test_v2_accounts_get_shelf_columns(tmp_path):
    db = tmp_path / "appshelf.db"
    shelf_columns = ",\n    shelf TEXT NOT NULL DEFAULT '',\n    shelf_next TEXT NOT NULL DEFAULT ''"
    assert shelf_columns in store.SCHEMA
    c = sqlite3.connect(db)
    c.executescript("BEGIN;" + v3_schema().replace(shelf_columns, ""))
    c.execute("INSERT INTO users (id, name, role, created_at) VALUES (2, 'Пётр', 'member', 't0')")
    c.execute("INSERT INTO accounts (id, user_id, email, created_at) VALUES (2, 2, 'petr@example', 't0')")
    c.execute("PRAGMA user_version = 2")
    c.commit()
    c.close()
    c = store.connect(db)
    a = people.get_account(c, 2)
    assert c.execute("PRAGMA user_version").fetchone()[0] == store.SCHEMA_VERSION
    assert (a.email, a.shelf, a.shelf_next) == ("petr@example", "", "")   # каталог переносит jobs.move_shelves
    c.close()


def test_v3_gets_v4_columns_and_fills_them(tmp_path):
    """Строки истории: из DAAP, найденная справочником, заглушка по ссылке, скачанная по ссылке. Время загрузки
    истории — по строкам DAAP; у Apple ID без них — пусто."""
    db = tmp_path / "appshelf.db"
    c = sqlite3.connect(db)
    c.executescript("BEGIN;" + v3_schema())
    c.execute("INSERT INTO users (id, name, role, created_at) VALUES (1, 'Иван', 'owner', 't0')")
    c.executemany("INSERT INTO accounts (id, user_id, email, created_at) VALUES (?, 1, ?, 't0')",
                  [(1, "owner@example"), (2, "second@example")])
    c.executemany("INSERT INTO purchases (account_id, app_id, bundle_id, name, refreshed_at) VALUES (?, ?, ?, ?, ?)", [
        (1, 1, "ru.a", "Из DAAP", "2026-10-01T00:00:00+00:00"),
        (1, 2, "", "СберБанк Онлайн", ""),
        (1, 3, "", "App Store 3", ""),
        (1, 4, "ru.d", "Скачано по ссылке", ""),
        (2, 5, "", "App Store 5", "")])
    c.execute("PRAGMA user_version = 3")
    c.commit()
    c.close()
    c = store.connect(db)
    assert c.execute("PRAGMA user_version").fetchone()[0] == store.SCHEMA_VERSION
    assert {r["app_id"]: r["source"] for r in c.execute("SELECT app_id, source FROM purchases")} == \
        {1: "daap", 2: "license", 3: "manual", 4: "license", 5: "manual"}
    assert {r["id"]: r["history_at"] for r in c.execute("SELECT id, history_at FROM accounts")} == \
        {1: "2026-10-01T00:00:00+00:00", 2: ""}
    fresh = store.connect(tmp_path / "fresh.db")
    assert columns(c) == columns(fresh)            # перенесённая схема — та же, что у новой базы
    fresh.close()
    c.close()


def test_v5_upgrades_to_v6_with_pin_attempts(tmp_path):
    db = tmp_path / "appshelf.db"
    c = sqlite3.connect(db)
    c.executescript("BEGIN;" + ";".join(s for s in store.SCHEMA.split(";") if "pin_attempts" not in s))
    c.execute("INSERT INTO android_shelves (id, user_id, shelf, created_at) VALUES (1, 1, 'tok', 't0')")
    c.execute("INSERT INTO android_apps (shelf_id, package, name, source, status, published_at) "
              "VALUES (1, 'ru.x', 'Икс', 'rustore', 'ok', 't0')")
    c.execute("INSERT INTO state (key, value) VALUES (?, '4')", (store.READABLE_BY_KEY,))
    c.execute("PRAGMA user_version = 5")
    c.commit()
    c.close()
    c = store.connect(db)
    assert c.execute("PRAGMA user_version").fetchone()[0] == store.SCHEMA_VERSION
    assert c.execute("SELECT COUNT(*) FROM pin_attempts").fetchone()[0] == 0
    assert [(r["shelf"], r["package"]) for r in c.execute(
        "SELECT shelf, package FROM android_shelves JOIN android_apps ON shelf_id = android_shelves.id")] == \
        [("tok", "ru.x")]
    assert store.get_state(c, store.READABLE_BY_KEY) == "4"   # pin_attempts код версий 4–5 не читает: откат возможен
    fresh = store.connect(tmp_path / "fresh.db")
    assert columns(c) == columns(fresh)
    fresh.close()
    c.close()


def test_v6_upgrades_to_v7(tmp_path):
    db = tmp_path / "appshelf.db"
    c = sqlite3.connect(db)
    c.executescript("BEGIN;" + ";".join(s for s in store.SCHEMA.split(";") if "google_accounts" not in s))
    c.execute("INSERT INTO users (id, name, role, created_at) VALUES (1, 'Иван', 'owner', 't0')")
    c.execute("INSERT INTO accounts (id, user_id, email, created_at) VALUES (1, 1, 'owner@example', 't0')")
    c.execute("INSERT INTO pin_attempts (key, count, first_at) VALUES ('all', 3, 't0')")
    c.execute("INSERT INTO state (key, value) VALUES (?, '4')", (store.READABLE_BY_KEY,))
    c.execute("PRAGMA user_version = 6")
    c.commit()
    c.close()
    c = store.connect(db)
    assert c.execute("PRAGMA user_version").fetchone()[0] == store.SCHEMA_VERSION
    assert c.execute("SELECT COUNT(*) FROM google_accounts").fetchone()[0] == 0
    assert [a.email for a in people.all_accounts(c)] == ["owner@example"]
    assert c.execute("SELECT count FROM pin_attempts").fetchone()[0] == 3
    assert store.get_state(c, store.READABLE_BY_KEY) == "4"   # участника без Apple ID код этапа 2 не видит вошедшим
    fresh = store.connect(tmp_path / "fresh.db")
    assert columns(c) == columns(fresh)
    fresh.close()
    c.close()


def v7_schema() -> str:
    """Схема версии 7: без новых столбцов Play/проверки подписи и без карантина Apple."""
    schema = store.SCHEMA
    for _, column in (*store.V8_COLUMNS, *store.V9_COLUMNS):
        schema, n = re.subn(r",\s+" + re.escape(column), "", schema)
        assert n == 1, column
    schema = re.sub(r"CREATE TABLE IF NOT EXISTS removed_retries \(.*?\);", "", schema, flags=re.S)
    return schema


def test_v7_upgrades_to_current_schema(tmp_path):
    db = tmp_path / "appshelf.db"
    c = sqlite3.connect(db)
    c.executescript("BEGIN;" + v7_schema())
    c.execute("INSERT INTO users (id, name, role, created_at) VALUES (1, 'Иван', 'owner', 't0')")
    c.execute("INSERT INTO google_accounts (id, user_id, sub, email, created_at) VALUES (1, 1, 's', 'i@g', 't0')")
    c.execute("INSERT INTO android_shelves (id, user_id, shelf, created_at) VALUES (1, 1, 'tok', 't0')")
    c.execute("INSERT INTO android_apps (shelf_id, package, name, source, status, published_at) "
              "VALUES (1, 'ru.x', 'Икс', 'rustore', 'ok', 't0')")
    c.execute("INSERT INTO state (key, value) VALUES (?, '4')", (store.READABLE_BY_KEY,))
    c.execute("PRAGMA user_version = 7")
    c.commit()
    c.close()
    c = store.connect(db)
    assert c.execute("PRAGMA user_version").fetchone()[0] == store.SCHEMA_VERSION
    g = people.get_google(c, 1)
    assert (g.email, g.play, g.play_since, g.play_country, g.proxy) == ("i@g", "none", "", "", "")
    assert tuple(c.execute("SELECT google_account_id, paid FROM android_apps").fetchone()) == (None, 0)
    assert store.get_state(c, store.READABLE_BY_KEY) == "4"   # только столбцы с умолчаниями: откат возможен
    fresh = store.connect(tmp_path / "fresh.db")
    assert columns(c) == columns(fresh)
    fresh.close()
    c.close()
    c = store.connect(db)                                     # повторное открытие ничего не меняет
    assert c.execute("PRAGMA user_version").fetchone()[0] == store.SCHEMA_VERSION
    assert people.get_google(c, 1).play == "none"
    c.close()


def test_oldest_v1_without_version_columns(tmp_path, clock):
    db = tmp_path / "old.db"
    old = sqlite3.connect(db)
    old.execute("CREATE TABLE purchases (app_id INTEGER PRIMARY KEY, bundle_id TEXT NOT NULL DEFAULT '', "
                "name TEXT NOT NULL DEFAULT '', purchase_date TEXT NOT NULL DEFAULT '', refreshed_at TEXT NOT NULL)")
    old.execute("INSERT INTO purchases VALUES (1, 'a', 'Старое', '', '')")
    old.commit()
    old.close()
    c = store.connect(db, "owner@example")
    store.upsert_purchases(c, 1, [{"id": 2, "bundleId": "b", "name": "Новое", "version": "1.2.3"}], clock.iso())
    assert {r["app_id"]: r["version"] for r in store.list_purchases(c, 1)} == {1: "", 2: "1.2.3"}
    assert people.get_account(c, 1).session == "none"
    c.close()


# Frozen pre-AUTOINCREMENT tables. Both versions predate available_at and provenance.
OLD_HISTORY = """
CREATE TABLE versions (
    id INTEGER PRIMARY KEY, account_id INTEGER NOT NULL, app_id INTEGER NOT NULL,
    version TEXT NOT NULL, build TEXT NOT NULL, external_version_id TEXT NOT NULL,
    min_ios TEXT NOT NULL, device_family TEXT NOT NULL, size INTEGER NOT NULL, dir TEXT NOT NULL,
    downloaded_at TEXT NOT NULL, role TEXT NOT NULL, built TEXT NOT NULL DEFAULT '',
    sha256 TEXT NOT NULL DEFAULT '', pinned INTEGER NOT NULL DEFAULT 0);
CREATE TABLE android_versions (
    id INTEGER PRIMARY KEY, shelf_id INTEGER NOT NULL, package TEXT NOT NULL, version_name TEXT NOT NULL,
    version_code INTEGER NOT NULL, min_sdk INTEGER NOT NULL, target_sdk INTEGER NOT NULL,
    abis TEXT NOT NULL DEFAULT '', signer TEXT NOT NULL, source TEXT NOT NULL, size INTEGER NOT NULL,
    sha256 TEXT NOT NULL, dir TEXT NOT NULL, downloaded_at TEXT NOT NULL, role TEXT NOT NULL,
    pinned INTEGER NOT NULL DEFAULT 0, signature_verified INTEGER NOT NULL DEFAULT 0,
    rotation_min_sdk INTEGER NOT NULL DEFAULT 0);
"""


@pytest.mark.parametrize("version", [10, 13])
@pytest.mark.parametrize("filled", [True, False])
def test_upgrade_real_history_tables(tmp_path, version, filled):
    from contextlib import closing
    from test_android_db import A, B, add, shelf_with_app, v
    path = tmp_path / "old.db"
    tables = ("versions", "android_versions")
    with closing(sqlite3.connect(path)) as c:
        c.executescript(OLD_HISTORY)
        c.execute(f"PRAGMA user_version={version}")
        if filled:
            c.execute("INSERT INTO versions VALUES (7,1,2,'v','7','11','12','iphone',10,'d','t','current','b','a',1)")
            c.execute("INSERT INTO android_versions VALUES "
                      "(5,7,'ru.test','v',9,23,34,'a','s','upload',14,'d','dir','t','current',1,1,28)")
        before = {table: c.execute(f"SELECT * FROM {table}").fetchall() for table in tables}
        c.commit()
    with closing(store.connect(path)) as c:
        for table in tables:
            assert c.execute("SELECT seq FROM sqlite_sequence WHERE name=?", (table,)).fetchone()[0] >= 1 << 40
            ddl = c.execute("SELECT sql FROM sqlite_master WHERE name=?", (table,)).fetchone()[0]
            assert "AUTOINCREMENT" in ddl
            extra = ("", "") if table == "android_versions" else ()
            assert [tuple(r) for r in c.execute(f"SELECT * FROM {table}")] == [r + extra for r in before[table]]
        assert {"available_at", "provenance"} <= {r[1] for r in c.execute("PRAGMA table_info(android_versions)")}
        assert store.get_state(c, store.READABLE_BY_KEY) == "4"
        people.create_user(c, "Owner", people.OWNER, None, "2026-10-28T00:00:00+00:00")
        root, sid = shelf_with_app(c, tmp_path)
        for code, signer in ((1, A), (2, B), (3, B)):
            add(c, root, sid, v(code, signer))
        assert store.get_state(c, store.READABLE_BY_KEY) == "14"
