"""State shared by the Python and Rust engines, including in-flight confirmations."""
import sqlite3
from contextlib import closing

import pytest

from appshelf import people, store
from appshelf.android import db
from helpers import make_account, seed_app


def compare(monkeypatch, read):
    result = read()
    if store.core is not None:
        with monkeypatch.context() as patch:
            for module in (people, store, db):
                patch.setattr(module, "core", None)
            assert result == read()
    return result


def test_history_batch_is_atomic_on_the_callers_connection(conn, clock, acct):
    conn.execute("""
        CREATE TEMP TRIGGER reject_row BEFORE INSERT ON purchases WHEN NEW.app_id=7
        BEGIN SELECT RAISE(ABORT, 'rejected purchase'); END
    """)
    store.mark_no_license(conn, acct.id, 5, clock.iso())
    with pytest.raises(sqlite3.IntegrityError, match="rejected purchase"):
        store.upsert_purchases(conn, acct.id, [{"id": 5}, {"id": 7}], clock.iso())
    assert not conn.in_transaction and store.list_purchases(conn, acct.id) == []
    assert not store.history_refreshed_at(conn, acct.id)
    assert store.no_license_ids(conn, acct.id) == {5}


def test_cross_engine_confirmation_and_copy_selection(conn, clock, acct, tmp_path, monkeypatch):
    now = clock.iso()
    source = db.ensure_shelf(conn, acct.user_id, now)
    target = db.ensure_public_shelf(conn, now)
    package = "org.example.app"
    root = tmp_path / "files"
    for shelf in (source, target):
        db.put_app(conn, shelf.id, package, "Пример 🌏", "upload", "", now)
    for shelf, code, signer, checksum in (
            (source, 2**53 + 1, "key", "0"), (source, 2, "key", "1"), (source, 5, "old", "2"),
            (target, 1, "key", "1"), (target, 3, "new", "3")):
        version = db.NewApk("1.0", code, 26, 34, "", signer, "upload", 12, checksum * 64, f"{package}-{code}")
        db.add_version(conn, root, shelf.id, package, version, now)
        db.set_whats_new(conn, shelf.id, package, code, " a\r\n\r\n\n\u202e🌏 ", digest=version.sha256)
    db.enqueue(conn, source.id, "check", now, package)

    def preview():
        app, versions = db.app_removal(conn, source.id, package)
        plan = db.copy_preview(conn, source, target, package)
        return (db.list_apps(conn, source.id), plan, db.copy_default(plan),
                store.removal_snapshot(source.id, package, app, versions),
                store.pin_snapshot(versions[0], db.pinned_versions(conn, source.id, package)),
                store.version_space(versions))

    (view,), plan, selected, before, pin, space = compare(monkeypatch, preview)
    assert view.status == "queued" and view.whats_new == "a\n\n🌏"
    assert space["pending"] == 12 and space["upload"] == 36
    assert selected == {"0" * 64} and plan["total"] == 12 and plan["count"] == 1
    assert [r["version_code_text"] for r in db.copy_selection(plan, selected)] == [str(2**53 + 1)]
    assert db.pin_version(conn, root, source.id, package, view.current["id"], pin)
    assert not db.remove_app(conn, root, source.id, package, before)


def test_catalogs_do_not_mix_people_and_keep_unicode_order(conn, cfg, clock, acct, monkeypatch):
    other = make_account(conn, clock, email="other@example", role=people.MEMBER, legacy=False)
    for app, name in [(3, "STraße"), (1, "strasse"), (2, "Альфа")]:
        seed_app(conn, cfg, clock, app_id=app, name=name, versions=("1", "2"))
        seed_app(conn, cfg, clock, app_id=app, name="Other", versions=("3",), acct=other)

    def read():
        return store.list_apps(conn, acct.id), store.list_purchases(conn, acct.id), people.all_accounts(conn)

    apps, purchases, accounts = compare(monkeypatch, read)
    assert [v.app_id for v in apps] == [1, 3, 2]
    assert all(v.current["version"] == "2" and v.previous["version"] == "1" for v in apps)
    assert len(purchases) == 3 and [a.id for a in accounts] == [acct.id, other.id]


def test_both_engines_can_use_the_same_login_links_and_queues(cfg, conn, clock, acct, monkeypatch):
    now = clock.iso()
    token = people.create_link(conn, people.LOGIN, "", acct.user_id, now)
    shelf = db.ensure_shelf(conn, acct.user_id, now)
    gid = people.create_google(conn, acct.user_id, "subject", "user@example", "", now)
    pending = db.enqueue(conn, shelf.id, "add", now, "org.example.one", {"source": "play", "account": gid})
    first = db.enqueue(conn, shelf.id, "check", now, "org.example.two")
    with monkeypatch.context() as patch:
        for module in (people, store, db):
            patch.setattr(module, "core", None)
        with closing(store.connect(cfg.db)) as other:
            assert people.use_login_link(other, token, now) == acct.user_id
            assert db.take_job(other)["id"] == first
            people.set_play(other, gid, "ok", now)
    assert people.use_login_link(conn, token, now) is None
    assert db.take_job(conn)["id"] == pending
