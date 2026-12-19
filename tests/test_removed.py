import pytest

from appshelf import jobs, nightly, people, removed, store
from appshelf.ipatool import IpatoolError, SessionExpired
from appshelf.android import db as android_db
from helpers import FakeTool, assert_shelf_gone, make_account, owner, set_session, to_weekday
from ipa_factory import make_ipa

CATALOG = [{"id": 1, "name": "СберБанк Онлайн (Бюджет Онлайн)"}, {"id": 2, "name": "Т-Банк (GlossFlow)"},
           {"id": 3, "name": "ВКонтакте"}]


def test_catalog_has_unique_ids_and_known_originals():
    apps = removed.load()
    assert len(apps) == len({a["id"] for a in apps}) > 150
    by_id = {a["id"]: a["name"] for a in apps}
    assert by_id[492224193] == "СберБанк Онлайн" and by_id[564177498] == "ВКонтакте"
    assert all(a["name"].strip() for a in apps)


def test_check_adds_only_owned_apps_to_history(ctx, conn, clock):
    acct = owner(conn, clock)
    store.upsert_purchases(conn, 1, [{"id": 3, "bundleId": "com.vk.vkclient", "name": "VK"}], clock.iso())
    ctx.tool.latest[1] = "900"
    ctx.tool.no_license.add(2)
    assert removed.check(ctx.env, conn, acct, CATALOG) == (1, 1, 0)
    rows = {r["app_id"]: (r["name"], r["bundle_id"]) for r in store.list_purchases(conn, 1)}
    assert rows == {1: ("СберБанк Онлайн (Бюджет Онлайн)", ""), 3: ("VK", "com.vk.vkclient")}
    assert ("latest_version_id", 3) not in ctx.tool.calls  # уже в истории — не проверяем


def test_check_stops_on_expired_session(ctx, conn, clock):
    # Истёкший вход не доказывает отсутствие лицензии; свежий вход должен повторить этот id.
    acct = owner(conn, clock)
    ctx.tool.errors["latest_version_id"] = SessionExpired("session_expired", "")
    ctx.tool.errors["list_purchases"] = SessionExpired("session_expired", "")
    with pytest.raises(SessionExpired):
        removed.check(ctx.env, conn, acct, CATALOG)
    assert store.no_license_ids(conn, 1) == set()
    clock.advance(1)
    people.mark_login(conn, acct.id, {}, clock.iso())
    ctx.tool.latest[1] = "900"
    assert removed.check(ctx.env, conn, people.get_account(conn, acct.id), CATALOG[:1]) == (1, 0, 0)


def test_check_goes_on_when_only_one_app_refused(ctx, conn, clock):
    # Apple ответил «войдите» (2042 AuthTokenResumeFreeBuy) на одно приложение, а вход жив — не «вход истёк»
    acct = owner(conn, clock)
    ctx.tool.errors["latest_version_id"] = SessionExpired("session_expired", "")
    ctx.tool.latest[2] = "900"
    ctx.tool.no_license.add(3)
    assert removed.check(ctx.env, conn, acct, CATALOG) == (1, 1, 1)
    assert store.no_license_ids(conn, 1) == {3} and ("list_purchases",) in ctx.tool.calls


def test_repeated_session_failures_quarantine_only_that_app(ctx, conn, clock):
    acct = owner(conn, clock)

    def expire():
        ctx.tool.errors["latest_version_id"] = SessionExpired("session_expired", "2042")
        ctx.tool.errors["list_purchases"] = SessionExpired("session_expired", "expired")
        with pytest.raises(SessionExpired):
            removed.check(ctx.env, conn, acct, CATALOG)

    expire()
    ctx.tool.calls.clear()
    # Тот же вход не опрашивает проблемное приложение снова; остальные ID остаются доступны.
    ctx.tool.no_license.update({2, 3})
    assert removed.check(ctx.env, conn, acct, CATALOG) == (0, 2, 0)
    assert ("latest_version_id", 1) not in ctx.tool.calls
    clock.advance(1)
    people.mark_login(conn, acct.id, {}, clock.iso())
    expire()  # свежий вход даёт ещё одну попытку
    clock.advance(1)
    people.mark_login(conn, acct.id, {}, clock.iso())
    ctx.tool.calls.clear()
    assert removed.check(ctx.env, conn, acct, CATALOG) == (0, 0, 0)
    assert ctx.tool.calls == [] and 1 not in store.no_license_ids(conn, acct.id)
    clock.advance(7 * 86400)
    ctx.tool.latest[1] = "900"
    assert removed.check(ctx.env, conn, acct, CATALOG) == (1, 0, 0)
    assert conn.execute("SELECT 1 FROM removed_retries WHERE app_id=1").fetchone() is None


def test_failed_control_request_does_not_expire_session(ctx, cfg, conn, clock, monkeypatch):
    monkeypatch.setattr(removed, "load", lambda: CATALOG[:1])
    owner(conn, clock)
    set_session(conn, 1, "ok")
    ctx.tool.errors["latest_version_id"] = SessionExpired("session_expired", "2042")
    ctx.tool.errors["list_purchases"] = IpatoolError("network", "offline")
    store.enqueue_once(conn, 1, "check_removed", None, clock.iso())
    jobs.Worker(ctx.env, lambda: store.connect(cfg.db)).tick()
    assert people.get_account(conn, 1).session == "ok"
    assert store.no_license_ids(conn, 1) == set()
    assert conn.execute("SELECT COUNT(*) FROM removed_retries").fetchone()[0] == 1


def test_check_yields_to_android_and_resumes_cursor_after_restart(ctx, cfg, conn, clock, monkeypatch):
    monkeypatch.setattr(removed, "load", lambda: CATALOG)
    owner(conn, clock)
    set_session(conn, 1, "ok")
    ctx.tool.no_license.update({1, 2, 3})
    ctx.tool.errors["latest_version_id"] = IpatoolError("network", "temporary")
    shelf = android_db.ensure_shelf(conn, 1, clock.iso())

    def queue_android(name, *args):
        if name == "latest_version_id" and args[0] == 1:
            ctx.tool.on_call = None
            android_db.enqueue(conn, shelf.id, "copy", clock.iso(), package="example.one")

    ctx.tool.on_call = queue_android
    store.enqueue_once(conn, 1, "check_removed", None, clock.iso())
    jobs.Worker(ctx.env, lambda: store.connect(cfg.db)).tick()
    assert conn.execute("SELECT status FROM jobs").fetchone()[0] == "queued"
    seen = []

    def android(env, c, job):
        seen.append("android")
        android_db.finish_job(c, job["id"], "done", clock.iso())

    monkeypatch.setattr(jobs.android_fetch, "run_job", android)
    w = jobs.Worker(ctx.env, lambda: store.connect(cfg.db))  # перезапуск не теряет позицию
    w.tick()
    assert seen == ["android"]
    ctx.tool.calls.clear()
    w.tick()
    assert [call[1] for call in ctx.tool.calls if call[0] == "latest_version_id"] == [2, 3, 1]
    assert conn.execute("SELECT status FROM jobs").fetchone()[0] == "done"


def test_check_yields_after_wrap_before_retrying_an_id(ctx, conn, clock):
    acct = owner(conn, clock)
    ctx.tool.no_license.update({1, 2, 3})
    progress = {}
    with pytest.raises(removed.Interrupted):
        removed.check(ctx.env, conn, acct, CATALOG, cursor=2, progress=progress.update,
                      stop=lambda: progress["done"] == 2)
    # Обошли 3 и 1. Уступили до запроса 2, поэтому его нельзя пропустить.
    assert progress["cursor"] == 1
    removed.check(ctx.env, conn, acct, CATALOG, cursor=progress["cursor"])
    assert [call[1] for call in ctx.tool.calls if call[0] == "latest_version_id"] == [3, 1, 2]


def test_worker_runs_check_job(ctx, cfg, conn, clock, monkeypatch):
    monkeypatch.setattr(removed, "load", lambda: CATALOG[:1])
    owner(conn, clock)
    ctx.tool.latest[1] = "900"
    set_session(conn, 1, "ok")
    store.enqueue_once(conn, 1, "check_removed", None, clock.iso())
    jobs.Worker(ctx.env, lambda: store.connect(cfg.db)).tick()
    assert [r["app_id"] for r in store.list_purchases(conn, 1)] == [1]
    assert conn.execute("SELECT status FROM jobs").fetchone()["status"] == "done"


def test_missing_licenses_are_remembered_until_full_check(ctx, conn, clock):  # кнопка — секунды, а не минуты
    acct = owner(conn, clock)
    ctx.tool.latest[1] = "900"
    ctx.tool.no_license.update({2, 3})
    assert removed.check(ctx.env, conn, acct, CATALOG) == (1, 2, 0)
    ctx.tool.calls.clear()
    assert removed.check(ctx.env, conn, acct, CATALOG) == (0, 0, 0)
    assert ctx.tool.calls == []
    ctx.tool.no_license.discard(3)
    ctx.tool.latest[3] = "901"
    assert removed.check(ctx.env, conn, acct, CATALOG, full=True) == (1, 1, 0)


def test_nightly_full_recheck_only_on_own_weekday(ctx, cfg, conn, clock, monkeypatch):
    # ~480 запросов к Apple на Apple ID: всё заново — раз в неделю, в «свой» день (id % 7)
    monkeypatch.setattr(removed, "load", lambda: CATALOG[:1])
    acct = owner(conn, clock)
    set_session(conn, 1, "ok")
    ctx.tool.no_license.add(1)
    removed.check(ctx.env, conn, acct)                  # кнопка: нет лицензии — запомнили
    ctx.tool.no_license.discard(1)
    ctx.tool.latest[1] = "900"
    to_weekday(clock, (acct.id + 1) % 7)                # не его день — «нет лицензии» не перепроверяется
    nightly.run(ctx.env, conn)
    assert store.list_purchases(conn, 1) == []
    to_weekday(clock, acct.id % 7)                      # его день — весь справочник
    nightly.run(ctx.env, conn)
    assert [r["app_id"] for r in store.list_purchases(conn, 1)] == [1]


def test_check_yields_to_publish_clicked_meanwhile(ctx, cfg, conn, clock, tmp_path, monkeypatch):
    # проверка справочника — минуты; «Опубликовать» посреди неё не ждёт до конца
    monkeypatch.setattr(removed, "load", lambda: CATALOG)
    owner(conn, clock)
    set_session(conn, 1, "ok")
    ctx.tool.no_license.update({1, 2, 3})
    store.upsert_purchases(conn, 1, [{"id": 7, "bundleId": "ru.example.app", "name": "Seven"}], clock.iso())
    ctx.tool.ipas[7] = make_ipa(tmp_path / "7.ipa", item_id=7)
    real = ctx.tool.latest_version_id

    def latest(app_id):
        if app_id == 1:
            store.publish(conn, 1, 7, clock.iso())  # нажали «Опубликовать»
        return real(app_id)

    ctx.tool.latest_version_id = latest
    store.enqueue_once(conn, 1, "check_removed", None, clock.iso())
    w = jobs.Worker(ctx.env, lambda: store.connect(cfg.db))
    w.tick()
    job = "SELECT status FROM jobs WHERE kind='check_removed'"
    assert conn.execute(job).fetchone()["status"] == "queued"           # уступила после id 1
    w.tick()
    assert store.list_apps(conn, 1)[0].status == "ok"                    # публикация прошла раньше
    ctx.tool.calls.clear()
    w.tick()
    assert [c[1] for c in ctx.tool.calls if c[0] == "latest_version_id"] == [2, 3]  # с того же места
    assert conn.execute(job).fetchone()["status"] == "done"


def test_check_ignores_publish_of_apple_id_without_login(ctx, cfg, conn, clock, monkeypatch):  # Review Focus 1
    monkeypatch.setattr(removed, "load", lambda: CATALOG)
    owner(conn, clock)
    set_session(conn, 1, "ok")
    petr = make_account(conn, clock, email="petr@example", role="member", legacy=False, session="expired")
    store.upsert_purchases(conn, petr.id, [{"id": 7, "bundleId": "b", "name": "Seven"}], clock.iso())
    store.publish(conn, petr.id, 7, clock.iso())        # ждёт входа Петра — обработчик её не возьмёт
    ctx.tool.no_license.update({1, 2, 3})
    store.enqueue_once(conn, 1, "check_removed", None, clock.iso())
    jobs.Worker(ctx.env, lambda: store.connect(cfg.db)).tick()
    assert conn.execute("SELECT status FROM jobs WHERE kind='check_removed'").fetchone()["status"] == "done"


@pytest.mark.parametrize("licensed", [True, False])
def test_check_stops_when_apple_id_removed_meanwhile(ctx, cfg, conn, clock, licensed):
    # ночь не держит running-задания: удаление прошло между ответом Apple и записью итога
    owner(conn, clock)
    petr = make_account(conn, clock, email="petr@example", role="member", legacy=False)
    tool = ctx.tools.setdefault(petr.id, FakeTool())
    tool.latest.update({1: "900", 2: "901", 3: "902"})
    if not licensed:
        tool.no_license.add(1)
    tool.on_call = lambda name, *args: name == "latest_version_id" and people.get_account(conn, petr.id) and \
        jobs.remove_account(cfg, conn, petr)
    with pytest.raises(store.AccountGone):
        removed.check(ctx.env, conn, petr, CATALOG)
    assert [c for c in tool.calls if c[0] == "latest_version_id"] == [("latest_version_id", 1)]   # обход прекращён
    assert_shelf_gone(conn, cfg, petr)


def test_worker_cancels_check_of_removed_apple_id(ctx, cfg, conn, clock, monkeypatch):
    monkeypatch.setattr(removed, "load", lambda: CATALOG[:1])
    owner(conn, clock)
    petr = make_account(conn, clock, email="petr@example", role="member", legacy=False, session="ok")
    tool = ctx.tools.setdefault(petr.id, FakeTool())
    tool.latest[1] = "900"
    tool.on_call = lambda name, *args: conn.execute("DELETE FROM accounts WHERE id=?", (petr.id,))
    store.enqueue_once(conn, petr.id, "check_removed", None, clock.iso())
    jobs.Worker(ctx.env, lambda: store.connect(cfg.db)).tick()
    job = conn.execute("SELECT status, error FROM jobs").fetchone()
    assert (job["status"], job["error"]) == ("cancelled", "Apple ID удалён")
    assert store.list_purchases(conn, petr.id) == []


def test_catalog_aliases_for_latin_search():
    by_id = {a["id"]: a for a in removed.load()}
    assert "vk" in by_id[564177498]["aliases"] and "max" in by_id[6739530834]["aliases"]
    assert "sber" in by_id[492224193]["aliases"]
    assert by_id[6447614666]["name"] == "VK Видео" and "vk" in by_id[6447614666]["aliases"]
    assert "sber" in by_id[6769745089]["aliases"]  # «Семейный Онлайн» — клон Сбера 23.06.2026
    assert "vpn" in by_id[905953485]["aliases"]    # NordVPN — нет в RU App Store


def test_check_fills_versions_of_owned_removed_apps(ctx, conn, clock):
    acct = owner(conn, clock)
    ctx.tool.latest[1] = "900"
    ctx.tool.versions[1] = "12.15.0"
    removed.check(ctx.env, conn, acct, CATALOG[:1])
    assert [(r["app_id"], r["version"]) for r in store.list_purchases(conn, 1)] == [(1, "12.15.0")]
    ctx.tool.versions[3] = "8.1"
    ctx.tool.latest[3] = "801"
    store.add_known(conn, 1, 3, "ВКонтакте", "license")        # раньше добавлено без версии
    removed.check(ctx.env, conn, acct, [CATALOG[2]])
    assert {r["app_id"]: r["version"] for r in store.list_purchases(conn, 1)}[3] == ""   # кнопка не дозаполняет
    removed.check(ctx.env, conn, acct, [CATALOG[2]], full=True)                         # ночь — дозаполняет
    assert {r["app_id"]: r["version"] for r in store.list_purchases(conn, 1)}[3] == "8.1"


def test_check_confirms_or_refutes_links_to_catalog_apps(ctx, conn, clock):
    # добавленное по ссылке — ещё не покупка: справочник проверяет его, как не известное истории
    acct = owner(conn, clock)
    for app_id in (1, 2):
        store.add_manual(conn, 1, app_id, clock.iso())
    ctx.tool.latest[1] = "900"
    ctx.tool.versions[1] = "12.0"
    ctx.tool.no_license.add(2)
    assert removed.check(ctx.env, conn, acct, CATALOG[:2]) == (0, 1, 0)
    rows = {r["app_id"]: (r["source"], r["version"]) for r in store.list_purchases(conn, 1)}
    assert rows == {1: ("license", "12.0"), 2: ("manual", "")} and store.no_license_ids(conn, 1) == {2}


def test_full_check_refreshes_versions_of_known_removed_apps(ctx, conn, clock):
    # удалённое из App Store DAAP не обновит: версия строки — последняя доступная, с датой проверки
    acct = owner(conn, clock)
    store.upsert_purchases(conn, 1, [{"id": 3, "bundleId": "com.vk.vkclient", "name": "VK", "version": "9.0"}],
                           clock.iso())
    ctx.tool.latest.update({1: "900", 2: "800"})
    ctx.tool.versions.update({1: "1.0", 2: "5.0"})
    removed.check(ctx.env, conn, acct, CATALOG)
    store.fill_names(conn, 1, 2, "Т-Банк", "com.tbank.app")          # уже скачивали: bundle id есть
    clock.advance(86400)
    ctx.tool.latest.update({1: "901", 2: "801"})
    ctx.tool.versions.update({1: "2.0", 2: "6.0"})
    ctx.tool.calls.clear()
    removed.check(ctx.env, conn, acct, CATALOG)                       # кнопка известное не перезапрашивает
    assert ctx.tool.calls == []
    removed.check(ctx.env, conn, acct, CATALOG, full=True)
    rows = {r["app_id"]: (r["version"], r["version_at"]) for r in store.list_purchases(conn, 1)}
    assert rows == {1: ("2.0", clock.iso()), 2: ("6.0", clock.iso()), 3: ("9.0", "")}


def test_full_version_refresh_survives_one_app_refused(ctx, conn, clock):
    # 2042 на одно приложение при обновлении версии, а вход жив: проверка идёт дальше, «вход истёк» не ставится
    acct = owner(conn, clock)
    ctx.tool.latest.update({1: "900", 2: "800"})
    ctx.tool.versions.update({1: "1.0", 2: "5.0"})
    ctx.tool.no_license.add(3)
    removed.check(ctx.env, conn, acct, CATALOG)
    ctx.tool.versions.update({1: "2.0", 2: "6.0"})
    ctx.tool.errors["latest_version_id"] = SessionExpired("session_expired", "2042")
    removed.check(ctx.env, conn, acct, CATALOG, full=True)
    assert {r["app_id"]: r["version"] for r in store.list_purchases(conn, 1)} == {1: "1.0", 2: "6.0"}
    assert ("list_purchases",) in ctx.tool.calls


def test_full_version_refresh_raises_when_session_really_expired(ctx, conn, clock):
    acct = owner(conn, clock)
    ctx.tool.latest[1] = "900"
    removed.check(ctx.env, conn, acct, CATALOG[:1])
    ctx.tool.errors["latest_version_id"] = SessionExpired("session_expired", "")
    ctx.tool.errors["list_purchases"] = SessionExpired("session_expired", "")
    with pytest.raises(SessionExpired):
        removed.check(ctx.env, conn, acct, CATALOG[:1], full=True)


def test_nightly_failed_recheck_replaces_negative_and_retries(ctx, conn, clock, monkeypatch):
    monkeypatch.setattr(removed, "load", lambda: CATALOG[:1])
    acct = owner(conn, clock)
    set_session(conn, 1, "ok")
    store.mark_no_license(conn, acct.id, 1, clock.iso())
    to_weekday(clock, acct.id % 7)
    with monkeypatch.context() as m:
        def fail(_):
            raise IpatoolError("error", "сбой")
        m.setattr(ctx.tool, "latest_version_id", fail)
        assert "справочник удалённых: ошибок 1" in nightly.run(ctx.env, conn)
    assert store.removed_progress(conn, acct.id)[1]["failed"] == [1]
    ctx.tool.latest[1] = "900"
    assert removed.check(ctx.env, conn, acct) == (1, 0, 0)
