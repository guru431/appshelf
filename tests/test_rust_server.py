"""State that must be readable before and after switching the server implementation."""
import importlib.util
import runpy
from datetime import datetime, timezone
from types import SimpleNamespace

import pytest

import appshelf
from appshelf import _native, google, jobs, people, store, webauth
from appshelf._native import core
from appshelf.android import db, pin, uploads
from appshelf.web import common
from helpers import seed_app


@pytest.mark.skipif(core is None, reason="requires the AppShelf Rust extension")
def test_session_and_google_flow_survive_engine_change(monkeypatch):
    now = 1_800_000_000
    iso = datetime.fromtimestamp(now, timezone.utc).isoformat()
    key = bytes(range(32))
    people = {i: SimpleNamespace(id=i, epoch=3) for i in (1, 2)}
    flow = google.Flow("state", "nonce", "verifier", "/history?q=Банк", None, now + 600)

    def cookies():
        first = webauth.make_entry(key, people[1], now)
        signed = webauth.signed_users(key, first, now, people.get)
        return (webauth.with_user(key, signed, people[2], now + 4), pin.guest_cookie(key, 5, iso),
                google.flow_cookie(key, flow))

    def verify(values):
        auth, guest, oidc = values
        items = webauth.signed_users(key, f"invalid|{auth}|{auth}", now + 5, people.get)
        assert [u.id for u, _ in items] == [1, 2]
        assert pin.guest_ok(key, guest, 5, iso) and not pin.guest_ok(key, guest, 6, iso)
        assert google.read_flow(key, oidc, now) == flow
        assert google.read_flow(key, oidc, now + 600) is None

    native = cookies()
    with monkeypatch.context() as patch:
        for module in (webauth, google, pin):
            patch.setattr(module, "core", None)
        verify(native)
        legacy = cookies()
    assert legacy == native
    verify(legacy)


@pytest.mark.skipif(core is None, reason="requires the AppShelf Rust extension")
def test_shelf_filters_and_queue_progress_match(monkeypatch):
    apps = [SimpleNamespace(app_id=i, bundle_id=f"org.demo.a{i}", name=name, status=status, check_result="")
            for i, name, status in [(12345, "Straße", "ok"), (12346, "Почта", "queued"), (12347, "Банк", "error")]]
    request = SimpleNamespace(query_params={})

    def read():
        result = []
        for query in ({"q": "STRASSE"}, {"q": "почт"}, {"q": "id12347"}, {"filter": "active"},
                      {"filter": "errors"}, {"filter": "recent"}):
            request.query_params = query
            rows, _ = common.filter_shelf(apps, request, {12345})
            result.append([row.app_id for row in rows])
        progress = jobs.merge_progress({"done": 5, "errors": 2, "added": 1, "missing": 2},
                                       {"done": 3, "total": 9, "added": 1, "missing": 1, "failed": [77], "errors": 1})
        return result, progress

    native = read()
    assert native[0] == [[12345], [12346], [12347], [12346], [12347], [12345]]
    monkeypatch.setattr(common, "core", None)
    monkeypatch.setattr(jobs, "core", None)
    assert native == read()


@pytest.mark.skipif(core is None, reason="requires the AppShelf Rust extension")
def test_catalog_polling_keeps_the_order_of_large_apple_ids():
    # base.html compares JSON.stringify results. IDs above the JS array-index range keep insertion order.
    apps = [SimpleNamespace(app_id=5_000_000_000 + i, status="ok", current=None, previous=None, check_result="")
            for i in reversed(range(12))]
    statuses, *_ = core.apple_status(apps, set(), datetime(2026, 1, 1, tzinfo=timezone.utc))
    assert list(statuses) == [str(app.app_id) for app in apps]


@pytest.mark.skipif(core is None, reason="requires the AppShelf Rust extension")
def test_resumable_transfer_preserves_receipts_in_both_engines(monkeypatch, cfg):
    manager = uploads.Uploads(cfg)
    row = {"size": 9, "parts": '{"0":"a","2":"c"}'}
    monkeypatch.setattr(uploads, "CHUNK_SIZE", 4)
    native = manager.received(row)
    assert core.check_part(9, 2**128, 4, b"a", "0" * 64) == 400
    assert core.check_part(9, -1, 4, b"a", "0" * 64) == 400
    monkeypatch.setattr(uploads, "core", None)
    assert native == manager.received(row) == 5


def test_only_absent_extension_permits_automatic_fallback(monkeypatch):
    def load(mode):
        monkeypatch.setenv("APPSHELF_ENGINE", mode)
        return runpy.run_path(_native.__file__, run_name="appshelf._engine_probe")["core"]

    monkeypatch.setattr(importlib.util, "find_spec", lambda name: None)
    assert load("auto") is None
    with pytest.raises(RuntimeError, match="native/build.py"):
        load("rust")
    monkeypatch.setattr(importlib.util, "find_spec", lambda name: object())
    monkeypatch.setattr(appshelf, "_appshelf", SimpleNamespace(API_VERSION=-1), raising=False)
    with pytest.raises(RuntimeError, match="native/build.py"):
        load("auto")
    assert load("python") is None
    with pytest.raises(RuntimeError, match="APPSHELF_ENGINE"):
        load("typo")


@pytest.mark.skipif(core is None, reason="requires the AppShelf Rust extension")
def test_removal_and_link_confirmations_are_portable(monkeypatch, acct, cfg, conn, clock, tmp_path):
    now = clock.iso()
    seed_app(conn, cfg, clock, app_id=42, name="Пример", versions=("1", "2"))
    other = people.create_user(conn, "Member", people.MEMBER, None, now)
    google_id = people.create_google(conn, other, "sub", "other@example", "Member", now)
    for uid, code in ((other, 2), (acct.user_id, 3)):
        shelf = db.ensure_shelf(conn, uid, now)
        db.put_app(conn, shelf.id, "org.example.app", "App", "upload", "", now)
        version = db.NewApk("1", code, 26, 34, "", "signer", "upload", 12, str(code) * 64, f"org.example.app-{code}")
        db.add_version(conn, tmp_path, shelf.id, "org.example.app", version, now)

    def snapshots():
        return (jobs.account_removal(conn, acct.user_id, aid=acct.id),
                jobs.account_removal(conn, other, gid=google_id),
                jobs.user_removal(conn, acct.user_id), jobs.link_conflicts(conn, acct.user_id, other))

    native = snapshots()
    assert native[3][0][0]["versions"][0]["eligible"]
    for module in (jobs, people, store, db):
        monkeypatch.setattr(module, "core", None)
    assert snapshots() == native
