import re

from appshelf import people, store
from helpers import HOST, current_shelf, make_account, seed_app, set_session, sign_in

BASE = f"https://{HOST}"


def deletion(client, uid):
    page = client.get(f"/admin/users/{uid}/delete").text
    return {"snapshot": re.search(r'name="snapshot" value="([a-f0-9]+)"', page)[1]}


def petr(conn, clock):
    return make_account(conn, clock, email="petr@example", role="member", legacy=False, name="Пётр")


def member_client(web, cfg, conn, clock):
    p = petr(conn, clock)
    client = web.new_browser()
    sign_in(client, cfg, conn, clock, p.user_id)
    return p, client


def test_admin_only_for_owner(web, conn, cfg, clock):
    _, member = member_client(web, cfg, conn, clock)
    assert member.get("/admin").status_code == 403
    assert member.post("/admin/invites", data={"label": "x"}).status_code == 403
    assert member.post("/admin/users/1/delete").status_code == 403 and people.get_user(conn, 1)
    assert 'href="/admin"' not in member.get('/settings').text and 'href="/admin"' in web.client.get('/settings').text


def test_invite_link_shown_once_and_stored_as_hash(web, conn):
    r = web.client.post("/admin/invites", data={"label": "коллеги"})
    [link] = re.findall(rf"{re.escape(BASE)}/join/[\w-]+", r.text)
    token = link.rsplit("/", 1)[1]
    assert people.active_invite(conn, token)["label"] == "коллеги"
    assert token not in "\n".join(conn.iterdump())
    page = web.client.get("/admin").text
    assert link not in page and "коллеги" in page and "пришло: 0" in page


def test_reload_after_creating_link_creates_nothing(web, conn, clock):
    # ответ на POST — переход на /admin: «обновить» повторяет GET, а не создаёт ещё одну ссылку
    r = web.client.post("/admin/invites", data={"label": "Кирилл"}, follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == "/admin"
    first = web.client.get("/admin").text
    assert len(re.findall(rf"{re.escape(BASE)}/join/[\w-]+", first)) == 1
    assert not re.findall(rf"{re.escape(BASE)}/join/", web.client.get("/admin").text)
    assert len(people.list_invites(conn)) == 1
    p = petr(conn, clock)
    r = web.client.post(f"/admin/users/{p.user_id}/login-link", follow_redirects=False)
    assert r.status_code == 303 and re.findall(rf"{re.escape(BASE)}/l/[\w-]+", web.client.get("/admin").text)
    assert conn.execute("SELECT COUNT(*) FROM links WHERE kind='login'").fetchone()[0] == 1


def test_new_link_has_qr_shown_once(web, conn, clock):
    # QR — в самой странице: ссылка не уходит ни в адрес картинки, ни в ещё один запрос
    import base64
    web.client.post("/admin/invites", data={"label": "коллеги"}, follow_redirects=False)
    page = web.client.get("/admin").text
    [png] = re.findall(r'<img src="data:image/png;base64,([\w+/=]+)"', page)
    assert base64.b64decode(png).startswith(b"\x89PNG") and "QR-код ссылки" in page
    assert "data:image/png" not in web.client.get("/admin").text


def test_people_show_their_numbers(web, conn, clock):
    # номер участника нужен для rotate-token --user-id; у владельца он тоже есть
    p = petr(conn, clock)
    page = web.client.get("/admin").text
    assert "№ 1" in page and f"№ {p.user_id}" in page


def test_disabled_invite_stops_working(web, conn, clock):
    token = people.create_link(conn, people.INVITE, "все", None, clock.iso())
    web.client.post(f"/admin/invites/{people.list_invites(conn)[0]['id']}/disable")
    assert web.new_browser().get(f"/join/{token}").status_code == 400
    assert "отключена" in web.client.get("/admin").text


def test_delete_invite_removes_it_from_list(web, conn, cfg, clock):
    # отключённое приглашение остаётся строкой в списке — удалённое пропадает; пришедшие им остаются участниками
    token = people.create_link(conn, people.INVITE, "Кирилл-дубль", None, clock.iso())
    invite_id = people.active_invite(conn, token)["id"]
    p, member = member_client(web, cfg, conn, clock)
    conn.execute("UPDATE users SET invite_id=? WHERE id=?", (invite_id, p.user_id))
    assert member.post(f"/admin/invites/{invite_id}/delete").status_code == 403
    r = web.client.post(f"/admin/invites/{invite_id}/delete", follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == "/admin"
    assert "Кирилл-дубль" not in web.client.get("/admin").text and people.list_invites(conn) == []
    assert web.new_browser().get(f"/join/{token}").status_code == 400
    assert people.get_user(conn, p.user_id) is not None and people.invite_of(conn, p.user_id) is None


def test_login_link_for_member(web, conn, cfg, clock):
    p = petr(conn, clock)
    r = web.client.post(f"/admin/users/{p.user_id}/login-link")
    [link] = re.findall(rf"{re.escape(BASE)}/l/[\w-]+", r.text)
    anon = web.new_browser()
    assert "Войти как Пётр" in anon.get(link.removeprefix(BASE)).text
    assert anon.post(link.removeprefix(BASE), follow_redirects=False).status_code == 303
    assert "petr@example" in anon.get("/").text


def test_logout_everywhere_for_member(web, conn, cfg, clock):
    p, member = member_client(web, cfg, conn, clock)
    assert member.get("/", follow_redirects=False).status_code == 200
    token = people.create_link(conn, people.LOGIN, "", p.user_id, clock.iso())
    r = web.client.post(f"/admin/users/{p.user_id}/logout-all", follow_redirects=False)
    assert web.new_browser().get(f"/l/{token}").status_code == 400
    assert r.status_code == 303 and r.headers["location"] == "/admin"
    assert member.get("/", follow_redirects=False).status_code == 303


def test_owner_logging_self_out_everywhere_leaves_admin(web, conn, cfg, clock):
    # владелец погасил себя, а в браузере вошёл ещё кто-то: «Участники» уже закрыты — переход на каталог
    p = petr(conn, clock)
    sign_in(web.client, cfg, conn, clock, p.user_id)
    r = web.client.post("/admin/users/1/logout-all", follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == "/"
    page = web.client.get("/", follow_redirects=False)
    assert page.status_code == 200 and "petr@example" in page.text and "owner@example" not in page.text


def test_delete_member_with_shelves(web, conn, cfg, clock):
    p = petr(conn, clock)
    seed_app(conn, cfg, clock, app_id=7, acct=p, versions=("1.0",), make_dirs=True)
    (cfg.accounts_dir / str(p.id)).mkdir(parents=True)
    assert "Удалить участника «Пётр» (petr@example)?" in web.client.get(f"/admin/users/{p.user_id}/delete").text
    assert web.client.post(f"/admin/users/{p.user_id}/delete", data=deletion(web.client, p.user_id), follow_redirects=False).status_code == 303
    assert people.get_user(conn, p.user_id) is None and people.get_account(conn, p.id) is None
    assert not cfg.shelf_root(p).exists() and not (cfg.accounts_dir / str(p.id)).exists()


def test_delete_member_can_disable_their_invite(web, conn, cfg, clock):
    # бессрочное приглашение пережило бы удаление: по той же ссылке удалённый зарегистрировался бы снова
    token = people.create_link(conn, people.INVITE, "Пете", None, clock.iso())
    invite = people.active_invite(conn, token)
    p = petr(conn, clock)
    conn.execute("UPDATE users SET invite_id=? WHERE id=?", (invite["id"], p.user_id))
    page = web.client.get(f"/admin/users/{p.user_id}/delete").text
    assert "Отключить приглашение «Пете»" in page and " checked>" in page   # пришёл им один — галочка сразу
    web.client.post(f"/admin/users/{p.user_id}/delete", data={**deletion(web.client, p.user_id), "disable_invite": "1"})
    assert people.get_user(conn, p.user_id) is None and people.active_invite(conn, token) is None
    assert web.new_browser().get(f"/join/{token}").status_code == 400


def test_shared_invite_is_not_disabled_silently(web, conn, cfg, clock):
    token = people.create_link(conn, people.INVITE, "все", None, clock.iso())
    invite_id = people.active_invite(conn, token)["id"]
    p = petr(conn, clock)
    other = people.create_user(conn, "Анна", people.MEMBER, invite_id, clock.iso())
    conn.execute("UPDATE users SET invite_id=? WHERE id=?", (invite_id, p.user_id))
    page = web.client.get(f"/admin/users/{p.user_id}/delete").text
    assert "им пришли ещё 1" in page and " checked>" not in page           # ссылкой пользуются другие
    web.client.post(f"/admin/users/{p.user_id}/delete", data=deletion(web.client, p.user_id))
    assert people.active_invite(conn, token) is not None and people.get_user(conn, other)


def test_delete_member_refused_while_downloading(web, conn, cfg, clock):
    p = petr(conn, clock)
    seed_app(conn, cfg, clock, app_id=7, acct=p)
    set_session(conn, p.id, "ok")
    store.take_job(conn)                                   # публикация Петра качается
    r = web.client.post(f"/admin/users/{p.user_id}/delete")
    assert r.status_code == 409 and "Идёт скачивание" in r.text and people.get_user(conn, p.user_id)


def test_owner_cannot_delete_self(web, conn):
    assert "Себя удалить нельзя" in web.client.get("/admin/users/1/delete").text
    assert web.client.post("/admin/users/1/delete").status_code == 400 and people.get_user(conn, 1)


def test_people_list_shows_apple_ids_and_space(web, conn, cfg, clock):
    seed_app(conn, cfg, clock, versions=("1.0",))
    page = web.client.get("/admin").text
    assert "owner@example" in page and "владелец" in page and "0.3 ГБ" in page


def test_admin_follows_the_owner_not_the_active_shelf(web, conn, cfg, clock):
    # spec 2026-10-12 §6: владелец среди вошедших — «Участники» открыты и при активной чужой полке
    p = petr(conn, clock)
    sign_in(web.client, cfg, conn, clock, p.user_id)
    web.client.get(f"/acct/{p.id}")
    page = web.client.get("/").text
    assert current_shelf(page) == "petr@example"
    assert 'href="/admin"' in web.client.get('/settings').text
    admin = web.client.get("/admin")
    assert admin.status_code == 200
    assert f"/admin/users/{p.user_id}/delete" in admin.text and "/admin/users/1/delete" not in admin.text
    assert "Себя удалить нельзя" in web.client.get("/admin/users/1/delete").text
    assert web.client.post("/admin/users/1/delete").status_code == 400 and people.get_user(conn, 1)
    r = web.client.post(f"/admin/users/{p.user_id}/delete", data=deletion(web.client, p.user_id), follow_redirects=False)   # вошедшего рядом — можно
    assert r.status_code == 303 and people.get_user(conn, p.user_id) is None
    r = web.client.get("/", follow_redirects=False)                   # запись Петра погасла, владелец на месте
    assert r.status_code == 200 and "petr@example" not in r.text


def test_delete_checks_new_shelf_contents(web, conn, cfg, clock):
    from test_link import put_version
    uid = petr(conn, clock).user_id
    data = deletion(web.client, uid)
    people.create_google(conn, uid, "g", "g@example", "G", clock.iso())
    shelf = put_version(cfg, conn, clock, uid, "ru.x", 1)
    for stale in (data, {}):
        response = web.client.post(f"/admin/users/{uid}/delete", data=stale)
        assert response.status_code == 409 and "g@example" in response.text
        assert list((cfg.archive / shelf.shelf).glob("*/*.apk"))
        assert people.google_of(conn, uid)
