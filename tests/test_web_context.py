"""Shelf mutations retain the page target when another tab changes the cookie."""
import html
import hashlib
import json
import re

import pytest

from appshelf import store
from appshelf.android import db, fetch
from helpers import confirmation_form, make_account, seed_app, set_session, sign_in

PKG = "ru.example.shared"


def form_action(page, path):
    return html.unescape(next(a for a in re.findall(r'<form[^>]*action="([^"]+)"', page) if path in a))


def link_to(page, path):
    return html.unescape(next(h for h in re.findall(r'<a[^>]*href="([^"]+)"', page) if path in h))


def android_app(conn, cfg, clock, uid):
    shelf = db.ensure_shelf(conn, uid, clock.iso())
    db.put_app(conn, shelf.id, PKG, "Shared app", "link", "https://example.org/app.apk", clock.iso())
    root = fetch.shelf_root(cfg, shelf)
    for code, signer in ((1, "a" * 64), (2, "b" * 64)):
        raw = str(code).encode() * 10
        folder = root / f"{PKG}-{code}"
        folder.mkdir(parents=True)
        (folder / db.apk_name(PKG, str(code))).write_bytes(raw)
        db.add_version(conn, root, shelf.id, PKG, db.NewApk(str(code), code, 24, 35, "", signer,
                       "link", len(raw), hashlib.sha256(raw).hexdigest(), folder.name, True), clock.iso())
    return shelf


def test_old_apple_tab_unpublishes_its_own_shelf(web, conn, cfg, clock, acct):
    other = make_account(conn, clock, email="member@example.org", role="member", legacy=False)
    sign_in(web.client, cfg, conn, clock, other.user_id)
    for target in (acct, other):
        seed_app(conn, cfg, clock, acct=target)
    page = web.client.get(link_to(web.client.get("/?os=apple").text, "/apps/123/unpublish")).text
    action, data = confirmation_form(page, "/apps/123/unpublish")
    web.client.get(f"/acct/{other.id}", follow_redirects=False)
    response = web.client.request("POST", action, data=data, follow_redirects=False)
    assert response.status_code == 303
    assert not store.has_app(conn, acct.id, 123)
    assert store.has_app(conn, other.id, 123)


def test_stale_unpublish_confirm_preserves_new_pinned_file(web, conn, cfg, clock, acct):
    seed_app(conn, cfg, clock, acct=acct, versions=("1.0",), make_dirs=True)
    path = "/apps/123/unpublish"
    confirmation = web.client.get(path).text
    clock.advance(1)
    store.add_version(conn, acct.id, cfg.shelf_root(acct), 123, store.NewVersion(
        version="2.0", build="2", external_version_id="901", min_ios="13", device_family="iphone",
        size=17, dir="123-2.0"), clock.iso())
    version = store.current_version(conn, acct.id, 123)
    assert store.pin_version(conn, acct.id, cfg.shelf_root(acct), 123, version["id"])
    result = web.client.approve(path, page=confirmation, follow_redirects=False)
    assert result.status_code == 409 and "2.0" in result.text
    assert store.current_version(conn, acct.id, 123)["pinned"]


@pytest.mark.parametrize("operation", ["remove", "source", "accept-signer", "reject-signer"])
def test_old_android_tab_keeps_target_for_all_mutations(web, conn, cfg, clock, acct, operation):
    other = make_account(conn, clock, email="member@example.org", role="member", legacy=False)
    sign_in(web.client, cfg, conn, clock, other.user_id)
    mine = android_app(conn, cfg, clock, acct.user_id)
    theirs = android_app(conn, cfg, clock, other.user_id)
    page = web.client.get("/android").text
    if operation == "remove":                                   # «Снять с полки» — ссылка, форма — на подтверждении
        page = web.client.get(link_to(page, f"/apps/{PKG}/remove")).text
    action = form_action(page, f"/apps/{PKG}/{operation}")
    pending = db.list_apps(conn, mine.id)[0].pending
    web.client.get(f"/who/{other.user_id}", follow_redirects=False)
    data = {"source": "fdroid", "version_id": pending["id"], "digest": pending["sha256"], "confirm": "1"}
    if operation == "remove":
        _, data = confirmation_form(page, action)
    response = web.client.request("POST", action, follow_redirects=False, data=data)
    assert response.status_code == 303
    original = db.get_app(conn, mine.id, PKG)
    untouched = db.list_apps(conn, theirs.id)[0]
    assert untouched.source == "link" and untouched.current["version_code"] == 1 and untouched.pending
    if operation == "remove":
        assert original is None
    elif operation == "source":
        queued = db.take_job(conn)
        assert original["source"] == "link" and queued["shelf_id"] == mine.id
        assert json.loads(queued["payload"])["source_change"]["source"] == "fdroid"
    elif operation == "accept-signer":
        assert db.current_version(conn, mine.id, PKG)["version_code"] == 2
    else:
        assert db.list_apps(conn, mine.id)[0].pending is None


def test_android_action_from_old_tab_shows_its_shelf(web, conn, cfg, clock, acct):
    # другая вкладка переключила участника: после действия — полка, на которой действовали, с новой карточкой
    other = make_account(conn, clock, email="member@example.org", role="member", legacy=False)
    sign_in(web.client, cfg, conn, clock, other.user_id)
    web.client.get(f"/who/{other.user_id}", follow_redirects=False)
    r = web.client.post("/android/add/rustore", params={"person": acct.user_id}, data={"package": "ru.example.new"})
    assert r.status_code == 200 and r.context["who"].id == acct.user_id
    assert [a.package for a in r.context["apps"]] == ["ru.example.new"]
    assert web.client.get("/android").context["who"].id == acct.user_id


def test_old_android_add_form_uses_page_owner(web, conn, cfg, clock, acct):
    other = make_account(conn, clock, email="member@example.org", role="member", legacy=False)
    sign_in(web.client, cfg, conn, clock, other.user_id)
    action = form_action(web.client.get("/android/add").text, "/android/add/link")
    web.client.get(f"/who/{other.user_id}", follow_redirects=False)
    response = web.client.request("POST", action, data={"url": "https://example.org/new.apk"}, follow_redirects=False)
    assert response.status_code == 303
    assert db.shelf_for_user(conn, acct.user_id) is not None
    assert db.shelf_for_user(conn, other.user_id) is None


def test_old_copy_to_public_keeps_explicit_owner_source(web, conn, cfg, clock, acct):
    other = make_account(conn, clock, email="member@example.org", role="member", legacy=False)
    sign_in(web.client, cfg, conn, clock, other.user_id)
    mine = android_app(conn, cfg, clock, acct.user_id)
    android_app(conn, cfg, clock, other.user_id)
    link = html.unescape(next(h for h in re.findall(r'<a[^>]*href="([^"]+)"', web.client.get('/android').text)
                              if '/android/public/add/from-shelf' in h))
    preview = web.client.get(link)
    action = form_action(preview.text, "/android/public/add/from-shelf")
    web.client.get(f"/who/{other.user_id}", follow_redirects=False)
    assert f"person={acct.user_id}" in next(h for h in re.findall(r'<a[^>]*href="([^"]+)"',
                                                                  web.client.get('/android/public/add').text)
                                          if '/android/public/add/from-shelf' in h)
    plan = preview.context["plan"]
    response = web.client.request("POST", action, data={"package": PKG, "snapshot": plan["snapshot"],
                                                       "digest": [r["v"]["sha256"] for r in plan["rows"] if r["add"]]},
                                   follow_redirects=False)
    assert response.status_code == 303
    public = db.public_shelf(conn)
    job = conn.execute("SELECT payload FROM android_jobs WHERE shelf_id=? AND kind='copy'", (public.id,)).fetchone()
    assert json.loads(job["payload"])["from_shelf"] == mine.id


def test_unbound_or_unauthorized_context_changes_nothing(web, conn, cfg, clock, acct):
    seed_app(conn, cfg, clock)
    assert web.client.request("POST", "/apps/123/unpublish").status_code == 409
    assert web.client.request("POST", "/apps/123/unpublish?account=999").status_code == 403
    assert store.has_app(conn, acct.id, 123)
    assert web.client.request("POST", "/android/add/link", data={"url": "https://example.org/new.apk"}).status_code == 409
    assert db.shelf_for_user(conn, acct.user_id) is None


def test_pending_accept_requires_confirmation_and_exact_version(web, conn, cfg, clock, acct):
    shelf = android_app(conn, cfg, clock, acct.user_id)
    pending = db.list_apps(conn, shelf.id)[0].pending
    endpoint = f"/android/apps/{PKG}/accept-signer?person={acct.user_id}"
    response = web.client.request("POST", endpoint, data={"version_id": pending["id"]})
    assert response.status_code == 400 and "Подтвердите" in response.text
    assert web.client.request("POST", endpoint, data={"version_id": pending["id"] + 1, "confirm": "1"}).status_code == 409
    assert web.client.request("POST", endpoint, data={"version_id": pending["id"], "digest": "0" * 64,
                                                       "confirm": "1"}).status_code == 409
    assert db.current_version(conn, shelf.id, PKG)["version_code"] == 1
    assert db.list_apps(conn, shelf.id)[0].pending["id"] == pending["id"]


def test_saved_shelf_filters_keep_busy_state(web, conn, cfg, clock):
    seed_app(conn, cfg, clock, app_id=123, name="Bank", bundle_id="org.example.bank")
    seed_app(conn, cfg, clock, app_id=456, name="Reader", bundle_id="org.example.reader")
    store.enqueue_once(conn, 1, "publish", 456, clock.iso())
    set_session(conn, 1, "ok")
    response = web.client.get("/?os=apple&q=EXAMPLE.BANK")
    assert [a.app_id for a in response.context["apps"]] == [123]
    assert response.context["total"] == 2 and response.context["busy"]
    response = web.client.get("/?os=apple&filter=errors")
    assert response.context["apps"] == [] and response.context["total"] == 2


def test_active_jobs_and_signature_decisions_are_independent_filters(web, conn, cfg, clock):
    seed_app(conn, cfg, clock, app_id=123, name="Ready")
    seed_app(conn, cfg, clock, app_id=456, name="Loading")
    store.set_app_status(conn, 1, 123, "ok")
    store.set_app_status(conn, 1, 456, "downloading")
    page = web.client.get('/?os=apple&filter=active')
    assert [a.app_id for a in page.context['apps']] == [456]
    assert 'pending' not in dict(page.context['filter_options'])
    shelf = android_app(conn, cfg, clock, 1)
    db.put_app(conn, shelf.id, 'ru.queued', 'Queued', 'rustore', 'ru.queued', clock.iso())
    db.set_status(conn, shelf.id, PKG, 'ok')
    page = web.client.get('/android?filter=pending')
    assert [a.package for a in page.context['apps']] == [PKG]
    page = web.client.get('/android?filter=active')
    assert [a.package for a in page.context['apps']] == ['ru.queued']


def test_platform_and_public_theme_work_without_apple_selection(web):
    web.client.get("/android")
    assert web.client.get("/apple").context["section"] == "android"
    web.client.get("/?os=apple")
    assert web.client.get("/apple").context["section"] == "apple"
    web.client.post("/logout")
    response = web.client.get("/theme?set=dark&back=/login", follow_redirects=False)
    assert response.status_code == 303 and response.headers["location"] == "/login"
    assert web.client.get("/login").context["theme"] == "dark"


def test_shelf_navigation_keeps_explicit_target_and_name(web, conn, cfg, clock, acct):
    other = make_account(conn, clock, email="other@example.org", role="member", legacy=False, name="Иван Петров")
    sign_in(web.client, cfg, conn, clock, other.user_id)
    web.client.get(f"/who/{other.user_id}", follow_redirects=False)
    page = web.client.get(f"/android?person={acct.user_id}").text
    assert f"/android/add?person={acct.user_id}" in page
    assert f"№{acct.user_id} · Иван Петров" in page and f"№{other.user_id} · Иван Петров" in page
    settings = web.client.get("/settings").text
    assert f"№{acct.user_id} · Иван Петров" in settings and f"№{other.user_id} · Иван Петров" in settings
    seed_app(conn, cfg, clock)
    page = web.client.get(f"/?os=apple&account={acct.id}&q=test").text
    assert f"/history?account={acct.id}" in page
    assert f"filter=active&amp;account={acct.id}&amp;q=test" in page


@pytest.mark.parametrize("path", ["/", "/history", "/android", "/android/add", "/android/public/add", "/admin"])
def test_rendered_post_context_without_client_fallback(web, conn, cfg, clock, acct, path):
    from urllib.parse import parse_qs, urlsplit
    from appshelf.web.common import mutation_kind, public_upload
    member = make_account(conn, clock, email="member@example.org", role="member", legacy=False)
    sign_in(web.client, cfg, conn, clock, member.user_id)
    web.client.get(f"/who/{member.user_id}", follow_redirects=False)
    android_app(conn, cfg, clock, member.user_id)
    page = web.client.get(path)
    assert page.status_code == 200 and page.headers["cache-control"] == "no-store"
    nonce = page.context["nonce"]
    assert f"'nonce-{nonce}'" in page.headers["content-security-policy"]
    for tag in re.findall(r"<script[^>]*>", page.text):
        assert "src=" in tag or f'nonce="{nonce}"' in tag, tag
    for raw in re.findall(r'(?:<form[^>]*method="post"[^>]*action|data-upload-api)="([^"]+)"', page.text):
        url = urlsplit(html.unescape(raw))
        kind = mutation_kind(url.path)
        if not kind:
            continue
        expected = page.context["acct"].id if kind == "account" else member.user_id
        if public_upload(url.path) or url.path == "/android/public/add/from-shelf":
            expected = acct.user_id
        assert parse_qs(url.query).get(kind) == [str(expected)], url


def test_pre_parser_post_limits_and_origin(web, cfg):
    for path in ("/p", "/login", "/login/code", "/login/cancel"):
        assert web.client.post(path, files={"file": ("file", b"x")}).status_code == 415
        assert web.client.post(path, data={"x": "a" * 140000}).status_code == 413
    assert web.client.post("/fourpda/1/import", files={"file": ("f", b"x" * 140000)}).status_code == 413
    for headers in ({"Sec-Fetch-Site": "cross-site"}, {"Origin": cfg.public_base.replace("https:", "http:")},
                    {"Origin": "https://["}, {"Origin": cfg.public_base + ":8443"}):
        assert web.client.post("/login", headers=headers).status_code == 403
