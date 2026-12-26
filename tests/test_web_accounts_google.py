"""«Аккаунты» с Google-аккаунтами, удаление Google-аккаунта, «Связать», Google у участников (spec 2026-10-28 §5, §10)."""
from dataclasses import replace
import re

import pytest
from starlette.testclient import TestClient

from appshelf import people
from appshelf.android import db
from helpers import AUTH, HOST, WHO, ShelfClient, make_account, sign_in
from test_web_google import signed_uids


def google_only(conn, clock, sub="g1", name="Мария"):
    uid = people.create_user(conn, name, people.MEMBER, None, clock.iso())
    gid = people.create_google(conn, uid, sub, f"{sub}@gmail.example", name, clock.iso())
    return uid, gid


@pytest.fixture
def gweb(make_web, cfg, conn, acct):
    """Владелец вошёл; вход Google настроен."""
    gcfg = replace(cfg, google_client_id="cid", google_client_secret="s3cret")
    wb = make_web(gcfg, conn)
    return wb


def test_accounts_page_lists_google_and_add_google(gweb, conn, cfg, clock):
    sign_in(gweb.client, cfg, conn, clock, 1)
    people.create_google(conn, 1, "g-own", "owner@gmail.example", "Иван", clock.iso())
    r = gweb.client.get("/apple")
    assert r.status_code == 200 and "owner@example" in r.text and "owner@gmail.example" in r.text
    assert "/google/start?add=1&amp;next=%2Fapple" in r.text and "Добавить Apple ID" in r.text
    assert "/google/1/delete" in r.text and "Связать" not in r.text            # в браузере один участник


def test_web_link_both_apple_400_and_cookie_after_link(gweb, conn, cfg, clock):
    petr = make_account(conn, clock, email="petr@example", role="member", legacy=False, name="Иван Петров")
    uid, gid = google_only(conn, clock, name="Иван Петров")
    for u in (1, petr.user_id, uid):
        sign_in(gweb.client, cfg, conn, clock, u)
    page = gweb.client.get("/apple").text
    assert f"/apple/link?a=1&amp;b={uid}" in page and f"/apple/link?a={petr.user_id}&amp;b={uid}" in page
    assert f"b={petr.user_id}" not in page                                      # у обоих Apple ID — кнопки нет
    assert all(email in page for email in ("owner@example", petr.email, people.get_google(conn, gid).email))
    r = gweb.client.post("/apple/link", data={"a": 1, "b": petr.user_id})
    assert r.status_code == 400 and "У обоих есть Apple ID — их не связать" in r.text
    assert gweb.client.post("/apple/link", data={"a": uid, "b": uid}).status_code == 404
    confirm = gweb.client.get(f"/apple/link?a={uid}&b=1")
    assert "Связку не отменить" in confirm.text
    assert "owner@example" in confirm.text and people.get_google(conn, gid).email in confirm.text
    r = gweb.client.post("/apple/link", data={"a": uid, "b": 1}, follow_redirects=False)   # порядок полей не важен
    assert (r.status_code, r.headers["location"]) == (303, "/apple")
    assert people.get_user(conn, uid) is None and people.get_google(conn, gid).user_id == 1
    assert signed_uids(gweb.client, cfg, conn, clock) == [1, petr.user_id] and r.cookies.get(WHO) == "1"


@pytest.mark.parametrize("with_apple", [False, True])
def test_link_person_removed_after_cookie_check(gweb, conn, cfg, clock, monkeypatch, with_apple):
    first = 1 if with_apple else google_only(conn, clock, "first")[0]
    second, _ = google_only(conn, clock, "second")
    for uid in (first, second):
        sign_in(gweb.client, cfg, conn, clock, uid)
    roles = people.link_roles

    def removed(c, a, b, order):
        c.execute("DELETE FROM google_accounts WHERE user_id=?", (second,))
        c.execute("DELETE FROM users WHERE id=?", (second,))
        return roles(c, a, b, order)

    monkeypatch.setattr(people, "link_roles", removed)
    assert gweb.client.get(f"/apple/link?a={first}&b={second}").status_code == 404


def test_link_needs_both_signed_in(gweb, conn, cfg, clock):
    sign_in(gweb.client, cfg, conn, clock, 1)
    uid, _ = google_only(conn, clock)                                            # не вошёл в этом браузере
    assert gweb.client.get(f"/apple/link?a=1&b={uid}").status_code == 404
    assert gweb.client.post("/apple/link", data={"a": 1, "b": uid}).status_code == 404
    assert people.get_user(conn, uid) is not None


def test_link_lists_lost_versions_and_requires_fresh_confirmation(gweb, conn, cfg, clock):
    from test_link import put_version
    uid, _ = google_only(conn, clock)
    for person in (1, uid):
        sign_in(gweb.client, cfg, conn, clock, person)
    keep = put_version(cfg, conn, clock, 1, "ru.conflict", 5)
    gone = put_version(cfg, conn, clock, uid, "ru.conflict", 7, signer="B")
    conn.execute("UPDATE android_versions SET pinned=1 WHERE shelf_id=?", (gone.id,))
    page = gweb.client.get(f"/apple/link?a=1&b={uid}")
    assert "Вся история уходящей полки" in page.text and "закреплённых — 1" in page.text
    digest = re.search(r'name="conflicts" value="([a-f0-9]+)"', page.text).group(1)
    put_version(cfg, conn, clock, uid, "ru.conflict", 8, signer="B")
    result = gweb.client.post("/apple/link", data={"a": 1, "b": uid, "conflicts": digest})
    assert result.status_code == 409 and "подтвердите заново" in result.text
    assert people.get_user(conn, uid) is not None and db.current_version(conn, keep.id, "ru.conflict")["version_code"] == 5
    fresh = re.search(r'name="conflicts" value="([a-f0-9]+)"', result.text).group(1)
    result = gweb.client.post("/apple/link", data={"a": 1, "b": uid, "conflicts": fresh}, follow_redirects=False)
    assert result.status_code == 303 and people.get_user(conn, uid) is None


def test_delete_last_google_of_google_only_person_signs_out_only_him(gweb, conn, cfg, clock):
    uid, gid = google_only(conn, clock)
    shelf = db.ensure_shelf(conn, uid, clock.iso())
    sign_in(gweb.client, cfg, conn, clock, 1)
    sign_in(gweb.client, cfg, conn, clock, uid)
    r = gweb.client.get(f"/google/{gid}/delete")
    assert r.status_code == 200 and "g1@gmail.example" in r.text and "последний аккаунт" in r.text
    r = gweb.client.approve(f"/google/{gid}/delete", follow_redirects=False)
    assert (r.status_code, r.headers["location"]) == (303, "/apple")
    assert people.get_user(conn, uid) is None and db.get_shelf(conn, shelf.id) is None
    assert signed_uids(gweb.client, cfg, conn, clock) == [1]
    alone = ShelfClient(gweb.app, base_url=f"https://{HOST}")                    # в браузере был он один
    uid2, gid2 = google_only(conn, clock, "g2")
    sign_in(alone, cfg, conn, clock, uid2)
    r = alone.approve(f"/google/{gid2}/delete", follow_redirects=False)
    assert (r.status_code, r.headers["location"]) == (303, "/login") and not alone.cookies.get(AUTH)


def test_google_delete_reconfirms_if_it_becomes_the_last_account(gweb, conn, cfg, clock):
    uid, first = google_only(conn, clock)
    second = people.create_google(conn, uid, "other", "other@example", "Other", clock.iso())
    shelf = db.ensure_shelf(conn, uid, clock.iso())
    sign_in(gweb.client, cfg, conn, clock, uid)
    one, two = f"/google/{first}/delete", f"/google/{second}/delete"
    first_page = gweb.client.get(one).text
    second_page = gweb.client.get(two).text
    assert gweb.client.approve(one, page=first_page, follow_redirects=False).status_code == 303
    changed = gweb.client.approve(two, page=second_page, follow_redirects=False)
    assert changed.status_code == 409 and "последний аккаунт" in changed.text
    assert people.get_google(conn, second) is not None
    assert db.get_shelf(conn, shelf.id) is not None
    assert gweb.client.approve(two, page=changed.text, follow_redirects=False).status_code == 303
    assert db.get_shelf(conn, shelf.id) is None


def test_foreign_google_cannot_be_deleted(gweb, conn, cfg, clock):
    sign_in(gweb.client, cfg, conn, clock, 1)
    _, gid = google_only(conn, clock)
    assert gweb.client.get(f"/google/{gid}/delete").status_code == 404
    assert gweb.client.post(f"/google/{gid}/delete").status_code == 404 and people.get_google(conn, gid)


def test_admin_lists_google_and_deletes_google_only_person(gweb, conn, cfg, clock):
    sign_in(gweb.client, cfg, conn, clock, 1)
    uid, _ = google_only(conn, clock)
    page = gweb.client.get("/admin").text
    assert "g1@gmail.example" in page and f"/admin/users/{uid}/delete" in page
    assert "g1@gmail.example" in gweb.client.get(f"/admin/users/{uid}/delete").text
    from test_admin import deletion
    r = gweb.client.post(f"/admin/users/{uid}/delete", data=deletion(gweb.client, uid), follow_redirects=False)
    assert r.status_code == 303 and people.get_user(conn, uid) is None and people.google_of(conn, uid) == []


@pytest.mark.parametrize("operation", ["delete", "play", "play/disconnect"])
def test_previous_owner_cannot_modify_google_after_link(gweb, cfg, conn, clock, acct, monkeypatch, operation):
    from appshelf import jobs
    from appshelf.android import play

    uid, gid = google_only(conn, clock)
    sign_in(gweb.client, cfg, conn, clock, uid)
    token = play.token_dir(cfg, gid)
    token.mkdir(parents=True)
    (token / "aas").write_text("fixture")
    guard = jobs.google_guard

    def linked_before_lock(cfg, c, gid, user_id):
        jobs.link_users(cfg, c, acct.user_id, uid)
        return guard(cfg, c, gid, user_id)

    if operation == "delete":
        remove = jobs.remove_google

        def linked_before_delete(cfg, c, gid, user_id, **kwargs):
            jobs.link_users(cfg, c, acct.user_id, uid)
            return remove(cfg, c, gid, user_id, **kwargs)

        monkeypatch.setattr(jobs, "remove_google", linked_before_delete)
    else:
        monkeypatch.setattr(jobs, "google_guard", linked_before_lock)
    response = gweb.client.post(f"/google/{gid}/{operation}", data={"oauth_token": "fixture"})
    assert response.status_code == 404
    assert people.get_google(conn, gid).user_id == acct.user_id
    assert (token / "aas").read_text() == "fixture"
