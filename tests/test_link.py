"""«Связать» двух участников (spec 2026-10-28 §5 «Связка»): кто остаётся, перенос Google-аккаунтов и Android-полки."""
import os

import pytest

from appshelf import ipa, ipatool, jobs, people
from appshelf.android import db
from helpers import make_account, owner


@pytest.fixture(autouse=True)
def archive_room(monkeypatch):
    estimate = jobs.link_space
    monkeypatch.setattr(jobs, "link_space", lambda *args, **kwargs: estimate(*args, disk_free=lambda _: 20 * jobs.GB))


def google_only(conn, clock, sub, name="Гость", role=people.MEMBER):
    uid = people.create_user(conn, name, role, None, clock.iso())
    people.create_google(conn, uid, sub, f"{sub}@gmail.example", name, clock.iso())
    return uid


def put_version(cfg, conn, clock, uid, package, code, signer="A"):
    """Карточка и версия на Android-полке участника; каталог версии с файлом, в котором — чей он."""
    shelf = db.ensure_shelf(conn, uid, clock.iso())
    root = cfg.archive / shelf.shelf
    name = db.version_dir(conn, shelf.id, root, package, code)
    (root / name).mkdir(parents=True)
    apk = root / name / db.apk_name(package, str(code))
    apk.write_text(f"{uid}:{package}:{code}")
    (root / name / "icon.png").write_bytes(b"png")
    db.put_app(conn, shelf.id, package, package, "rustore", package, clock.iso())
    db.add_version(conn, root, shelf.id, package, db.NewApk(str(code), code, 24, 34, "", signer, "rustore", apk.stat().st_size,
                                                            ipa.sha256(apk), name), clock.iso())
    return shelf


def files(cfg, shelf) -> dict:
    root = cfg.archive / shelf.shelf
    return {p.parent.name: p.read_text() for p in root.glob("*/*.apk")} if root.exists() else {}


def rows(conn, shelf) -> list:
    return sorted((r["package"], r["version_code"], r["dir"]) for r in conn.execute(
        "SELECT package, version_code, dir FROM android_versions WHERE shelf_id=?", (shelf.id,)))


def test_link_space_refuses_a_selected_version_missing_from_source(cfg, conn, clock):
    keep = owner(conn, clock).user_id
    gone = google_only(conn, clock, "g1")
    db.ensure_shelf(conn, keep, clock.iso())
    db.ensure_shelf(conn, gone, clock.iso())
    with pytest.raises(jobs.LinkConfirmationChanged):
        jobs.link_space(cfg, conn, keep, gone, [99])


def test_link_roles(conn, clock):
    own = owner(conn, clock)
    petr = make_account(conn, clock, email="petr@example", role="member", legacy=False)
    g1, g2 = google_only(conn, clock, "g1"), google_only(conn, clock, "g2")
    assert people.link_roles(conn, own.user_id, g1, [own.user_id, g1]) == (own.user_id, g1)  # Apple остаётся
    assert people.link_roles(conn, g1, petr.user_id, [g1, petr.user_id]) == (petr.user_id, g1)
    assert people.link_roles(conn, own.user_id, petr.user_id, [own.user_id, petr.user_id]) is None
    assert people.link_roles(conn, g1, g2, [g2, g1]) == (g2, g1)                 # без Apple — чья запись раньше
    assert people.link_roles(conn, g1, g2, [g1, g2]) == (g1, g2)
    boss = google_only(conn, clock, "g3", role=people.OWNER)                      # без Apple ID — владелец
    assert people.link_roles(conn, g1, boss, [g1, boss]) == (boss, g1)
    assert people.link_roles(conn, g1, g1, [g1]) is None


def test_link_moves_google_and_android_shelf(ctx, cfg, conn, clock):
    own = owner(conn, clock)
    g = google_only(conn, clock, "g1")
    shelf = put_version(cfg, conn, clock, g, "ru.x", 5)
    token = people.create_link(conn, people.LOGIN, "", g, clock.iso())
    jobs.link_users(cfg, conn, own.user_id, g)
    assert people.get_user(conn, g) is None and people.google_by_sub(conn, "g1").user_id == own.user_id
    assert db.shelf_for_user(conn, own.user_id) == db.Shelf(shelf.id, own.user_id, shelf.shelf, "")
    assert files(cfg, shelf) == {"ru.x-5": f"{g}:ru.x:5"}                         # полка просто перешла
    assert people.login_link_user(conn, token, clock.iso()) is None               # запасной вход ушедшего — прочь
    assert people.get_account(conn, own.id) is not None


def test_link_merges_shelves_conflict_keeps_keeper(ctx, cfg, conn, clock):
    own = owner(conn, clock)
    g = google_only(conn, clock, "g1")
    keep = put_version(cfg, conn, clock, own.user_id, "ru.x", 5)
    gone = put_version(cfg, conn, clock, g, "ru.x", 7, signer="B")
    put_version(cfg, conn, clock, g, "ru.y", 1)
    db.enqueue(conn, gone.id, "check", clock.iso(), package="ru.y")
    db.enqueue(conn, gone.id, "add", clock.iso(), payload={"source": "link", "ref": "https://a.example/z.apk"})
    jobs.link_users(cfg, conn, own.user_id, g)
    assert rows(conn, keep) == [("ru.x", 5, "ru.x-5"), ("ru.y", 1, "ru.y-1")]
    assert files(cfg, keep) == {"ru.x-5": f"{own.user_id}:ru.x:5", "ru.y-1": f"{g}:ru.y:1"}
    assert db.get_app(conn, keep.id, "ru.x")["signer"] == "A"                     # совпавший — у остающегося
    assert db.get_shelf(conn, gone.id) is None and not (cfg.archive / gone.shelf).exists()
    for table in ("android_apps", "android_versions", "android_jobs"):
        assert conn.execute(f"SELECT COUNT(*) FROM {table} WHERE shelf_id=?", (gone.id,)).fetchone()[0] == 0
    assert sorted((j["kind"], j["package"]) for j in conn.execute(
        "SELECT * FROM android_jobs WHERE shelf_id=? AND status='queued'", (keep.id,))) == \
        [("add", ""), ("check", "ru.y")]                                         # ждущие задания — за полкой


def test_link_merges_into_existing_empty_shelf(ctx, cfg, conn, clock):
    own = owner(conn, clock)
    g = google_only(conn, clock, "g1")
    keep = db.ensure_shelf(conn, own.user_id, clock.iso())
    gone = put_version(cfg, conn, clock, g, "ru.x", 5)
    db.enqueue(conn, gone.id, "check", clock.iso(), package="ru.x")
    jobs.link_users(cfg, conn, own.user_id, g)
    assert rows(conn, keep) == [("ru.x", 5, "ru.x-5")]
    assert files(cfg, keep) == {"ru.x-5": f"{g}:ru.x:5"}
    assert db.get_shelf(conn, gone.id) is None
    queued = conn.execute("SELECT shelf_id, package FROM android_jobs WHERE status='queued'").fetchone()
    assert tuple(queued) == (keep.id, "ru.x")


def test_link_carries_signature_decisions_with_package(ctx, cfg, conn, clock):
    own = owner(conn, clock)
    g = google_only(conn, clock, "g1")
    keep = put_version(cfg, conn, clock, own.user_id, "ru.x", 5)
    gone = put_version(cfg, conn, clock, g, "ru.y", 1)
    for key in (db._rejected_key, db.pending_mail_key):
        conn.execute("INSERT INTO state (key, value) VALUES (?, '1')", (key(gone.id, "ru.y"),))
    # забытая строка у остающейся полки (карточки ru.y там нет) не срывает связку
    conn.execute("INSERT INTO state (key, value) VALUES (?, 'old')", (db.updated_key(keep.id, "ru.y"),))
    conn.execute("INSERT INTO state (key, value) VALUES (?, '2')", (db.updated_key(gone.id, "ru.y"),))
    jobs.link_users(cfg, conn, own.user_id, g)
    assert conn.execute("SELECT value FROM state WHERE key=?", (db.updated_key(keep.id, "ru.y"),)).fetchone()[0] == "2"
    for key in (db._rejected_key, db.pending_mail_key):   # отклонённый ключ подписи не скачается заново
        assert conn.execute("SELECT 1 FROM state WHERE key=?", (key(keep.id, "ru.y"),)).fetchone() is not None
        assert conn.execute("SELECT 1 FROM state WHERE key=?", (key(gone.id, "ru.y"),)).fetchone() is None


def test_link_moves_dirs_with_rename(ctx, cfg, conn, clock):
    own = owner(conn, clock)
    g = google_only(conn, clock, "g1")
    keep = put_version(cfg, conn, clock, own.user_id, "ru.z", 1)
    (cfg.archive / keep.shelf / "ru.x-5").mkdir()                                # каталог без строки — занят
    (cfg.archive / keep.shelf / "ru.x-5" / "ru.x-5.apk").write_text("чужой")
    put_version(cfg, conn, clock, g, "ru.x", 5)
    jobs.link_users(cfg, conn, own.user_id, g)
    assert ("ru.x", 5, "ru.x-5-2") in rows(conn, keep)
    assert files(cfg, keep)["ru.x-5-2"] == f"{g}:ru.x:5" and files(cfg, keep)["ru.x-5"] == "чужой"


def test_link_restores_dirs_when_move_fails(ctx, cfg, conn, clock, monkeypatch):
    own = owner(conn, clock)
    g = google_only(conn, clock, "g1")
    keep = put_version(cfg, conn, clock, own.user_id, "ru.z", 1)
    gone = put_version(cfg, conn, clock, g, "ru.a", 1)
    put_version(cfg, conn, clock, g, "ru.b", 1)
    before = (files(cfg, keep), files(cfg, gone), rows(conn, keep), rows(conn, gone))
    real, calls = os.replace, []

    def flaky(src, dst):
        calls.append(src)
        if len(calls) == 2:
            raise OSError("обрыв шары")
        return real(src, dst)

    monkeypatch.setattr(os, "replace", flaky)
    with pytest.raises(OSError):
        jobs.link_users(cfg, conn, own.user_id, g)
    monkeypatch.setattr(os, "replace", real)
    assert (files(cfg, keep), files(cfg, gone), rows(conn, keep), rows(conn, gone)) == before
    assert people.get_user(conn, g) is not None and people.google_by_sub(conn, "g1").user_id == g


def test_link_refused_while_downloading(ctx, cfg, conn, clock, monkeypatch):
    own = owner(conn, clock)
    g = google_only(conn, clock, "g1")
    gone = put_version(cfg, conn, clock, g, "ru.x", 5)
    db.enqueue(conn, gone.id, "check", clock.iso(), package="ru.x")
    db.take_job(conn)                                                            # задание полки уходящего идёт
    with pytest.raises(jobs.AccountBusy):
        jobs.link_users(cfg, conn, own.user_id, g)
    db.requeue_running(conn)
    monkeypatch.setattr(jobs, "REMOVE_LOCK_WAIT", 0)
    with ipatool.hold(cfg.download_lock):                                        # чьё-то скачивание
        with pytest.raises(jobs.AccountBusy):
            jobs.link_users(cfg, conn, own.user_id, g)
    assert people.get_user(conn, g) is not None and db.get_shelf(conn, gone.id) == gone
    assert files(cfg, gone) == {"ru.x-5": f"{g}:ru.x:5"}


def test_link_refused_when_gone_has_apple(ctx, cfg, conn, clock):
    owner(conn, clock)
    petr = make_account(conn, clock, email="petr@example", role="member", legacy=False)
    g = google_only(conn, clock, "g1")
    with pytest.raises(jobs.LinkRefused):
        jobs.link_users(cfg, conn, g, petr.user_id)                             # Apple ID не переходит никогда
    assert people.get_account(conn, petr.id).user_id == petr.user_id and people.get_user(conn, g) is not None


@pytest.mark.parametrize("legacy_move", [False, True])
def test_link_recovers_verified_copy_after_crash(cfg, conn, clock, legacy_move):
    import shutil
    from contextlib import closing
    from appshelf import store

    own = owner(conn, clock)
    uid = google_only(conn, clock, "g1")
    keep = put_version(cfg, conn, clock, own.user_id, "ru.z", 1)
    gone = put_version(cfg, conn, clock, uid, "ru.x", 1)
    src = cfg.archive / gone.shelf / "ru.x-1"
    taken = cfg.archive / keep.shelf / src.name
    taken.mkdir()
    target = taken.with_name("ru.x-1-2")
    if legacy_move:
        os.replace(src, target)
    else:
        shutil.copytree(src, target)

    with closing(store.connect(cfg.db)) as resumed:
        jobs.link_users(cfg, resumed, own.user_id, uid)
    assert ("ru.x", 1, target.name) in rows(conn, keep)
    assert files(cfg, keep)[target.name] == f"{uid}:ru.x:1"
    assert not (cfg.archive / gone.shelf).exists()
    assert not taken.with_name("ru.x-1-3").exists()


def test_empty_card_cannot_swallow_only_copy(cfg, conn, clock):
    own = owner(conn, clock)
    uid = google_only(conn, clock, "x")
    dst = db.ensure_shelf(conn, own.user_id, clock.iso())
    db.put_app(conn, dst.id, "ru.x", "X", "rustore", "ru.x", clock.iso())
    src = put_version(cfg, conn, clock, uid, "ru.x", 2)
    with pytest.raises(jobs.LinkRefused, match="ru.x"):
        jobs.link_users(cfg, conn, own.user_id, uid)
    assert files(cfg, src) and people.google_of(conn, uid)


def test_select_history_and_pin(cfg, conn, clock):
    own = owner(conn, clock)
    uid = google_only(conn, clock, "x")
    dst = put_version(cfg, conn, clock, own.user_id, "ru.x", 5)
    src = put_version(cfg, conn, clock, uid, "ru.x", 3)
    v = db.current_version(conn, src.id, "ru.x")
    db.set_paid(conn, src.id, "ru.x", True)
    digest = jobs.link_conflicts(conn, own.user_id, uid)[1]
    jobs.link_users(cfg, conn, own.user_id, uid, confirmed_conflicts=digest, selected=[v["id"]], pins=[v["id"]])
    assert db.current_version(conn, dst.id, "ru.x")["version_code"] == 5
    assert db.get_app(conn, dst.id, "ru.x")["paid"]
    assert conn.execute("SELECT id FROM android_versions WHERE pinned").fetchone()[0] == v["id"]
    assert len(files(cfg, dst)) == 2


def test_link_never_hides_newer_build_in_history_or_reads_busy_target(cfg, conn, clock):
    own, uid = owner(conn, clock), google_only(conn, clock, "x")
    dst = put_version(cfg, conn, clock, own.user_id, "ru.x", 3)
    put_version(cfg, conn, clock, uid, "ru.x", 4)
    conflicts, _ = jobs.link_conflicts(conn, own.user_id, uid)
    assert not conflicts[0]["versions"][0]["eligible"]
    db.enqueue(conn, dst.id, "check", clock.iso(), package="ru.x")
    db.take_job(conn)
    with pytest.raises(jobs.AccountBusy):
        jobs.link_users(cfg, conn, own.user_id, uid)
