import json
import sqlite3
from pathlib import Path

import pytest

from android_fakes import FakeSources
from apk_factory import cert_sha, make_apk, png_bytes
from appshelf import apk, ipa, jobs, store
from appshelf.android import db, fetch, net
from appshelf.android.sources import RUSTORE_DOWN, SPLIT_TEXT, Got, Latest, SplitOnly
from appshelf.config import GB

pytestmark = pytest.mark.usefixtures("acct")

PKG = "ru.example.app"


def shelf_of(conn, clock, uid=1):
    return db.ensure_shelf(conn, uid, clock.iso())


def test_store_apk_refuses_personless_shelf(ctx, conn, clock, tmp_path):
    shelf = shelf_of(conn, clock)
    path = make_apk(tmp_path / 'orphan.apk')
    conn.execute('DELETE FROM users WHERE id=?', (shelf.user_id,))
    with pytest.raises(store.AppGone):
        fetch.store_apk(ctx.env, conn, shelf, path, source='upload', source_ref='', expected_package=None,
                        expected_signer='', name_hint='', icon=None)
    assert path.is_file() and not fetch.shelf_root(ctx.env.cfg, shelf).exists()
    assert not db.list_apps(conn, shelf.id)


def test_store_apk_refuses_apk_failing_signature_verification(ctx, cfg, conn, clock, tmp_path):
    """Публикация — только после apksigner verify: изменённый после подписи APK не ложится поверх рабочей версии."""
    shelf, _ = add_rustore(ctx, conn, clock, make_apk(tmp_path / "v1.apk"))
    before = (dict(db.current_version(conn, shelf.id, PKG)), on_shelf(cfg, shelf))
    path = make_apk(tmp_path / "v2.apk", version_code=2)
    raw = bytearray(path.read_bytes())
    raw[10] ^= 1                                       # время в заголовке первой записи: разбор цел, подпись — нет
    path.write_bytes(bytes(raw))
    with pytest.raises(apk.ApkError, match="криптографическая"):
        fetch.store_apk(ctx.env, conn, shelf, path, source="upload", source_ref="", expected_package=PKG,
                        expected_signer="", name_hint="", icon=None)
    assert (dict(db.current_version(conn, shelf.id, PKG)), on_shelf(cfg, shelf)) == before
    assert path.is_file()


def run(ctx, conn, shelf, kind, clock, package="", **payload) -> dict:
    """Задание в очередь, обработчик его берёт и выполняет; итог — строка задания."""
    job_id = db.enqueue(conn, shelf.id, kind, clock.iso(), package=package, payload=payload or None)
    job = db.take_job(conn)
    assert job["id"] == job_id
    fetch.run_job(ctx.env, conn, job)
    return dict(conn.execute("SELECT * FROM android_jobs WHERE id=?", (job_id,)).fetchone())


def add_rustore(ctx, conn, clock, apk_path, signer=None, name="Пример"):
    """Как «Добавить» из поиска RuStore: карточка сразу, задание add."""
    shelf = shelf_of(conn, clock)
    ctx.sources.apks[PKG] = apk_path
    ctx.sources.got[PKG] = Got(name, cert_sha(b"CERT-A") if signer is None else signer, None)
    db.put_app(conn, shelf.id, PKG, name, "rustore", PKG, clock.iso())
    return shelf, run(ctx, conn, shelf, "add", clock, package=PKG, source="rustore", ref=PKG, name=name)


def on_shelf(cfg, shelf) -> list[str]:
    root = cfg.archive / shelf.shelf
    return sorted(p.name for p in root.iterdir()) if root.exists() else []


def versions(conn, shelf) -> dict:
    return {r["role"]: r["version_code"] for r in conn.execute(
        "SELECT role, version_code FROM android_versions WHERE shelf_id=?", (shelf.id,))}


def test_higher_pending_does_not_block_current_updates(ctx, cfg, conn, clock, tmp_path):
    shelf, _ = add_rustore(ctx, conn, clock, make_apk(tmp_path / "a.apk", version_code=5))
    alien = make_apk(tmp_path / "alien.apk", version_code=1000, cert=b"CERT-B")
    run(ctx, conn, shelf, "upload", clock, path=str(alien), name="", package=PKG)
    assert versions(conn, shelf)["pending"] == 1000
    ctx.sources.apks[PKG] = make_apk(tmp_path / "update.apk", version_code=6)
    ctx.sources._latest[PKG] = Latest(6, "", True)
    fetch.check_app(ctx.env, conn, shelf, db.get_app(conn, shelf.id, PKG), tmp_path / "work")
    assert versions(conn, shelf) == {"current": 6, "previous": 5, "pending": 1000}


def test_pending_and_rejected_versions_are_not_downloaded_again(ctx, cfg, conn, clock, tmp_path):
    shelf, _ = add_rustore(ctx, conn, clock, make_apk(tmp_path / "a.apk", version_code=5))
    ctx.sources.apks[PKG] = make_apk(tmp_path / "alien.apk", version_code=6, cert=b"CERT-B")
    ctx.sources.got[PKG] = Got("Пример", cert_sha(b"CERT-B"), None)   # RuStore сам сменил ключ
    ctx.sources._latest[PKG] = Latest(6, "", True)

    def check():
        ctx.sources.calls.clear()
        result = fetch.check_app(ctx.env, conn, shelf, db.get_app(conn, shelf.id, PKG), tmp_path / "work")
        return result, [c for c in ctx.sources.calls if c[0] == "fetch"]

    assert check() == ("pending", [("fetch", "rustore", PKG)])
    assert check() == ("same", [])                                    # ждёт решения — не качаем
    pending = db.list_apps(conn, shelf.id)[0].pending
    assert db.reject_pending(conn, fetch.shelf_root(cfg, shelf), shelf.id, PKG, pending["id"])
    assert check() == ("same", [])                                    # отклонена — тоже
    ctx.sources.apks[PKG] = make_apk(tmp_path / "next.apk", version_code=7, cert=b"CERT-B")
    ctx.sources._latest[PKG] = Latest(7, "", True)
    assert check() == ("pending", [("fetch", "rustore", PKG)])        # следующая версия — снова решение


def test_owner_gets_one_mail_per_pending_decision(ctx, cfg, conn, clock, tmp_path):
    shelf, _ = add_rustore(ctx, conn, clock, make_apk(tmp_path / "a.apk", version_code=5))
    # Старые карточки могут содержать переводы строк и управляющие символы.
    conn.execute("UPDATE android_apps SET name=?", ("\r\nПример\u202e\x01",))
    ctx.sources.got[PKG] = Got("Пример", cert_sha(b"CERT-B"), None)

    def offer(code):
        ctx.sources.apks[PKG] = make_apk(tmp_path / f"{code}.apk", version_code=code, cert=b"CERT-B")
        ctx.sources._latest[PKG] = Latest(code, "", True)
        return fetch.check_all(ctx.env, conn, tmp_path / "work")

    assert offer(6) == "Android: обновлено 1, без изменений 0, ошибок 0, ждут решения по подписи: 1"
    assert ctx.sent == ["appshelf: другая подпись у Пример"]
    offer(7)                                                          # другая версия, решения всё ещё нет
    assert len(ctx.sent) == 1
    pending = db.list_apps(conn, shelf.id)[0].pending
    assert db.reject_pending(conn, fetch.shelf_root(cfg, shelf), shelf.id, PKG, pending["id"])
    offer(8)
    assert len(ctx.sent) == 2


def test_member_shelf_pending_does_not_mail_owner(ctx, conn, clock, tmp_path):
    from helpers import make_account
    member = make_account(conn, clock, email="member@example", role="member", legacy=False)
    shelf = shelf_of(conn, clock, member.user_id)
    ctx.sources.apks[PKG] = make_apk(tmp_path / "a.apk", version_code=5)
    db.put_app(conn, shelf.id, PKG, "Пример", "rustore", PKG, clock.iso())
    assert run(ctx, conn, shelf, "add", clock, package=PKG, source="rustore", ref=PKG, name="")["status"] == "done"
    ctx.sources.apks[PKG] = make_apk(tmp_path / "b.apk", version_code=6, cert=b"CERT-B")
    ctx.sources._latest[PKG] = Latest(6, "", True)
    assert fetch.check_app(ctx.env, conn, shelf, db.get_app(conn, shelf.id, PKG), tmp_path / "w") == "pending"
    assert ctx.sent == []


def test_rejection_stored_in_old_format_is_still_honoured(ctx, conn, clock, tmp_path):
    shelf, _ = add_rustore(ctx, conn, clock, make_apk(tmp_path / "a.apk", version_code=5))
    alien = make_apk(tmp_path / "alien.apk", version_code=6, cert=b"CERT-B")
    store.set_state(conn, f"android_rejected:{shelf.id}:{PKG}", json.dumps([ipa.sha256(alien)]))
    assert db.rejected_apk(conn, shelf.id, PKG, ipa.sha256(alien))
    assert not db.rejected_code(conn, shelf.id, PKG, "rustore", 6)
    job = run(ctx, conn, shelf, "upload", clock, path=str(alien), name="", package=PKG)
    assert job["status"] == "error" and "отклонён" in job["error"]


def test_pending_version_is_not_at_predictable_path_until_accepted(ctx, cfg, conn, clock, tmp_path):
    """Каталог полки Apache отдаёт по /d/: версия с другим ключом до решения владельца лежит под случайным именем."""
    shelf, _ = add_rustore(ctx, conn, clock, make_apk(tmp_path / "a.apk", version_code=5))
    alien = make_apk(tmp_path / "alien.apk", version_code=6, cert=b"CERT-B")
    run(ctx, conn, shelf, "upload", clock, path=str(alien), name="", package=PKG)
    root = fetch.shelf_root(cfg, shelf)
    pending = db.list_apps(conn, shelf.id)[0].pending
    assert pending["dir"].startswith(f"{PKG}-6-p") and len(pending["dir"]) == len(f"{PKG}-6-p") + 32
    assert db.ANDROID_DIR_RE.match(pending["dir"])
    assert not (root / f"{PKG}-6").exists() and (root / pending["dir"] / fetch.apk_name(PKG, "1.0")).is_file()
    assert db.accept_pending(conn, root, shelf.id, PKG)
    current = db.current_version(conn, shelf.id, PKG)
    assert current["dir"] == f"{PKG}-6" and (root / f"{PKG}-6" / fetch.apk_name(PKG, "1.0")).is_file()
    assert not (root / pending["dir"]).exists()


def legacy_pending(ctx, cfg, conn, clock, tmp_path):
    """pending, скачанная до случайных имён каталогов: <пакет>-<versionCode>, по ссылке её можно угадать."""
    shelf, _ = add_rustore(ctx, conn, clock, make_apk(tmp_path / "a.apk", version_code=5))
    run(ctx, conn, shelf, "upload", clock, path=str(make_apk(tmp_path / "b.apk", version_code=6, cert=b"CERT-B")),
        name="", package=PKG)
    root = fetch.shelf_root(cfg, shelf)
    pending = db.list_apps(conn, shelf.id)[0].pending
    (root / pending["dir"]).rename(root / f"{PKG}-6")
    conn.execute("UPDATE android_versions SET dir=? WHERE id=?", (f"{PKG}-6", pending["id"]))
    return shelf, root, pending["id"]


def test_start_moves_legacy_pending_to_random_name(ctx, cfg, conn, clock, tmp_path):
    shelf, root, vid = legacy_pending(ctx, cfg, conn, clock, tmp_path)
    worker = jobs.Worker(ctx.env, lambda: store.connect(cfg.db))
    worker.recover()
    hidden = conn.execute("SELECT dir FROM android_versions WHERE id=?", (vid,)).fetchone()["dir"]
    assert db.PENDING_DIR_RE.search(hidden) and hidden.startswith(f"{PKG}-6-p")
    assert (root / hidden / fetch.apk_name(PKG, "1.0")).is_file() and not (root / f"{PKG}-6").exists()
    worker.recover()                                                # повтор ничего не меняет
    assert conn.execute("SELECT dir FROM android_versions WHERE id=?", (vid,)).fetchone()["dir"] == hidden
    assert on_shelf(cfg, shelf) == sorted([f"{PKG}-5", hidden])


def test_failed_legacy_pending_rename_keeps_directory(ctx, cfg, conn, clock, tmp_path):
    shelf, root, vid = legacy_pending(ctx, cfg, conn, clock, tmp_path)
    conn.execute("CREATE TRIGGER fail_hide AFTER UPDATE OF dir ON android_versions "
                 "BEGIN SELECT RAISE(ABORT, 'hide failed'); END")
    with pytest.raises(sqlite3.IntegrityError, match="hide failed"):
        db.hide_pending(conn, root, shelf.id, vid)
    assert conn.execute("SELECT dir FROM android_versions WHERE id=?", (vid,)).fetchone()["dir"] == f"{PKG}-6"
    assert on_shelf(cfg, shelf) == [f"{PKG}-5", f"{PKG}-6"]


def test_failed_accept_puts_pending_directory_back(ctx, cfg, conn, clock, tmp_path):
    shelf, _ = add_rustore(ctx, conn, clock, make_apk(tmp_path / "a.apk", version_code=5))
    run(ctx, conn, shelf, "upload", clock, path=str(make_apk(tmp_path / "b.apk", version_code=6, cert=b"CERT-B")),
        name="", package=PKG)
    root = fetch.shelf_root(cfg, shelf)
    pending = db.list_apps(conn, shelf.id)[0].pending
    conn.execute("CREATE TRIGGER fail_accept AFTER UPDATE OF dir ON android_versions "
                 "BEGIN SELECT RAISE(ABORT, 'accept failed'); END")
    with pytest.raises(sqlite3.IntegrityError, match="accept failed"):
        db.accept_pending(conn, root, shelf.id, PKG)
    assert (root / pending["dir"]).is_dir() and not (root / f"{PKG}-6").exists()
    assert db.list_apps(conn, shelf.id)[0].pending["dir"] == pending["dir"]


def test_major_version_code_transition_is_stored_and_compared_in_full(ctx, conn, clock, tmp_path):
    shelf, _ = add_rustore(ctx, conn, clock, make_apk(tmp_path / "old.apk", version_code=5))
    ctx.sources.apks[PKG] = make_apk(tmp_path / "new.apk", version_code=1, version_code_major=1)
    ctx.sources._latest[PKG] = Latest((1 << 32) | 1, "", True)
    assert fetch.check_app(ctx.env, conn, shelf, db.get_app(conn, shelf.id, PKG), tmp_path / "work") == "updated"
    assert versions(conn, shelf) == {"current": (1 << 32) | 1, "previous": 5}


def test_rejected_pending_deduplicates_exact_file_but_accepts_new_candidate(ctx, cfg, conn, clock, tmp_path):
    shelf, _ = add_rustore(ctx, conn, clock, make_apk(tmp_path / "a.apk", version_code=5))
    alien = make_apk(tmp_path / "alien.apk", version_code=6, cert=b"CERT-B")
    args = dict(source="link", source_ref="https://apps.example/new.apk", expected_package=PKG,
                expected_signer="", name_hint="", icon=None)
    import shutil
    candidate = tmp_path / "candidate.apk"
    shutil.copyfile(alien, candidate)
    assert fetch.store_apk(ctx.env, conn, shelf, candidate, **args)[1] == "pending"
    pending = db.list_apps(conn, shelf.id)[0].pending
    root = cfg.archive / shelf.shelf
    assert not db.reject_pending(conn, root, shelf.id, PKG, pending["id"] + 1)
    assert db.reject_pending(conn, root, shelf.id, PKG, pending["id"])
    assert not (root / pending["dir"]).exists()
    shutil.copyfile(alien, candidate)
    assert fetch.store_apk(ctx.env, conn, shelf, candidate, **args)[1] == "same"
    assert db.list_apps(conn, shelf.id)[0].pending is None
    # Same version and signer but a different signed file is a separate owner decision.
    make_apk(candidate, version_code=6, cert=b"CERT-B", version_name="6-fixed")
    assert fetch.store_apk(ctx.env, conn, shelf, candidate, **args)[1] == "pending"
    make_apk(candidate, version_code=7, cert=b"CERT-B")
    assert fetch.store_apk(ctx.env, conn, shelf, candidate, **args)[1] == "same"
    assert db.list_apps(conn, shelf.id)[0].pending["version_code"] == 6
    assert db.current_version(conn, shelf.id, PKG)["version_code"] == 5
    db.remove_app(conn, root, shelf.id, PKG)
    assert not conn.execute("SELECT 1 FROM state WHERE key LIKE 'android_rejected:%'").fetchone()


def test_job_shelf_read_failure_finishes_job(ctx, conn, clock, monkeypatch):
    shelf = shelf_of(conn, clock)
    db.put_app(conn, shelf.id, PKG, "Пример", "rustore", PKG, clock.iso())
    jid = db.enqueue(conn, shelf.id, "check", clock.iso(), package=PKG)
    job = db.take_job(conn)

    def failed_read(*args):
        raise sqlite3.OperationalError("disk I/O error")

    monkeypatch.setattr(db, "get_shelf", failed_read)
    fetch.run_job(ctx.env, conn, job)
    assert conn.execute("SELECT status FROM android_jobs WHERE id=?", (jid,)).fetchone()[0] == "error"
    assert db.get_app(conn, shelf.id, PKG)["status"] == "error"


def test_job_invalid_payload_finishes_job(ctx, conn, clock):
    shelf = shelf_of(conn, clock)
    jid = db.enqueue(conn, shelf.id, "add", clock.iso())
    conn.execute("UPDATE android_jobs SET payload='{' WHERE id=?", (jid,))
    fetch.run_job(ctx.env, conn, db.take_job(conn))
    job = conn.execute("SELECT status, error FROM android_jobs WHERE id=?", (jid,)).fetchone()
    assert job["status"] == "error" and "JSONDecodeError" in job["error"]


def test_add_from_rustore_puts_current_version(ctx, cfg, conn, clock, tmp_path, monkeypatch):
    modes, real = {}, Path.chmod

    def chmod(self, mode, **kw):
        modes[self] = mode
        return real(self, mode, **kw)

    monkeypatch.setattr(Path, "chmod", chmod)
    src = make_apk(tmp_path / "src.apk", icon=png_bytes(96), abis=("arm64-v8a",))
    shelf, job = add_rustore(ctx, conn, clock, src)
    assert job["status"] == "done"
    app = db.get_app(conn, shelf.id, PKG)
    assert (app["status"], app["signer"], app["name"], app["last_error"]) == ("ok", cert_sha(b"CERT-A"), "Пример", "")
    root = cfg.archive / shelf.shelf
    d = root / f"{PKG}-1"
    assert sorted(p.name for p in d.iterdir()) == ["icon.png", f"{PKG}-1.0.apk"]
    assert (d / f"{PKG}-1.0.apk").read_bytes() == src.read_bytes()
    assert modes[root] == 0o711 and modes[root / f".{PKG}-1.partial"] == 0o755
    assert {p.name: m for p, m in modes.items() if p.parent.name == f".{PKG}-1.partial"} == \
        {"icon.png": 0o644, f"{PKG}-1.0.apk": 0o644}
    cur = db.list_apps(conn, shelf.id)[0].current
    assert (cur["version_name"], cur["min_sdk"], cur["abis"], cur["source"], cur["size"]) == \
        ("1.0", 26, "arm64-v8a", "rustore", src.stat().st_size)
    assert fetch.file_url(cfg, shelf, f"{PKG}-1", "icon.png") == \
        f"https://apps.example/d/{shelf.shelf}/{PKG}-1/icon.png"
    assert not (cfg.tmp_dir / "web" / f"android-{job['id']}").exists()
    assert not [p for p in root.iterdir() if p.name.startswith(".")]


def test_icon_from_source_then_placeholder(ctx, cfg, conn, clock, tmp_path):
    shelf = shelf_of(conn, clock)
    ctx.sources.apks["https://a.example/x.apk"] = make_apk(tmp_path / "x.apk")
    ctx.sources.got["https://a.example/x.apk"] = Got("", "", png_bytes(32))
    run(ctx, conn, shelf, "add", clock, source="link", ref="https://a.example/x.apk", name="")
    assert (cfg.archive / shelf.shelf / f"{PKG}-1" / "icon.png").read_bytes() == png_bytes(32)
    ctx.sources.apks["https://b.example/y.apk"] = make_apk(tmp_path / "y.apk", package="ru.other")
    run(ctx, conn, shelf, "add", clock, source="link", ref="https://b.example/y.apk", name="")
    assert (cfg.archive / shelf.shelf / "ru.other-1" / "icon.png").read_bytes() == ipa.placeholder_png()


def test_rustore_signer_mismatch_rejected(ctx, cfg, conn, clock, tmp_path):
    shelf, job = add_rustore(ctx, conn, clock, make_apk(tmp_path / "src.apk"), signer="f" * 64)
    assert (job["status"], job["error"]) == ("error", "подпись не совпала с RuStore")
    app = db.get_app(conn, shelf.id, PKG)
    assert (app["status"], app["last_error"]) == ("error", "подпись не совпала с RuStore")
    assert versions(conn, shelf) == {} and on_shelf(cfg, shelf) == []


def test_link_package_mismatch_rejected(ctx, cfg, conn, clock, tmp_path):
    shelf = shelf_of(conn, clock)
    url = "https://bank.example/a.apk"
    ctx.sources.apks[url] = make_apk(tmp_path / "a.apk", package="ru.a")
    run(ctx, conn, shelf, "add", clock, source="link", ref=url, name="А")
    ctx.sources.apks[url] = make_apk(tmp_path / "b.apk", package="ru.b", version_code=2)
    ctx.sources._latest[url] = Latest(None, "new||", True)
    job = run(ctx, conn, shelf, "check", clock, package="ru.a")
    assert job["status"] == "error" and "ru.b" in job["error"]
    app = db.get_app(conn, shelf.id, "ru.a")
    assert (app["status"], app["check_result"]) == ("ok", "error") and "ru.b" in app["last_error"]
    assert versions(conn, shelf) == {"current": 1} and db.get_app(conn, shelf.id, "ru.b") is None
    assert sorted(p.name for p in (cfg.archive / shelf.shelf).iterdir()) == ["ru.a-1"]


@pytest.mark.parametrize("code", [5, 4])
def test_same_or_lower_version_is_same(ctx, cfg, conn, clock, tmp_path, code):
    shelf, _ = add_rustore(ctx, conn, clock, make_apk(tmp_path / "v5.apk", version_code=5))
    ctx.sources.apks[PKG] = make_apk(tmp_path / "v.apk", version_code=code)
    ctx.sources._latest[PKG] = Latest(99, "", True)            # источник обещал новее — пришла та же или старее
    job = run(ctx, conn, shelf, "check", clock, package=PKG)
    assert job["status"] == "done"
    app = db.get_app(conn, shelf.id, PKG)
    assert (app["status"], app["check_result"], app["checked_at"]) == ("ok", "same", clock.iso())
    assert versions(conn, shelf) == {"current": 5}
    assert sorted(p.name for p in (cfg.archive / shelf.shelf).iterdir()) == [f"{PKG}-5"]


@pytest.mark.parametrize("kind", ["add", "upload"])
@pytest.mark.parametrize("code", [3, 5])
def test_manual_import_keeps_older_build_and_latest_source(ctx, cfg, conn, clock, tmp_path, kind, code):
    shelf = shelf_of(conn, clock)
    latest = "https://4pda.to/forum/dl/post/10/latest.apk"
    older = "https://4pda.to/forum/dl/post/11/older.apk"
    ctx.sources.apks[latest] = make_apk(tmp_path / "latest.apk", version_code=5, version_name="5.0")
    run(ctx, conn, shelf, "add", clock, source="fourpda", ref=latest)
    old = make_apk(tmp_path / "old.apk", version_code=code, version_name="old-build")
    ctx.sources.apks[older] = old

    def imported():
        if kind == "add":
            return run(ctx, conn, shelf, kind, clock, source="fourpda", ref=older)
        import shutil
        upload = tmp_path / "upload.apk"
        shutil.copyfile(old, upload)
        return run(ctx, conn, shelf, kind, clock, package=PKG, path=str(upload))

    assert imported()["status"] == "done"
    view = db.list_apps(conn, shelf.id)[0]
    assert view.current["version_name"] == "5.0" and view.source_ref == latest
    saved = [v for v in view.versions if v["version_name"] == "old-build"]
    assert len(saved) == 1 and saved[0]["role"] == "kept"
    path = cfg.archive / shelf.shelf / saved[0]["dir"] / fetch.apk_name(PKG, "old-build")
    assert path.read_bytes() == old.read_bytes()
    duplicate = imported()
    assert duplicate["status"] == "error" and "уже" in duplicate["error"]
    assert len(db.list_apps(conn, shelf.id)[0].versions) == 2


def test_rustore_check_without_newer_does_not_download(ctx, conn, clock, tmp_path):
    shelf, _ = add_rustore(ctx, conn, clock, make_apk(tmp_path / "v5.apk", version_code=5))
    ctx.sources._latest[PKG] = Latest(5, "", True)
    ctx.sources.calls.clear()
    assert run(ctx, conn, shelf, "check", clock, package=PKG)["status"] == "done"
    assert ctx.sources.calls == [("latest", "rustore", PKG)]
    assert db.get_app(conn, shelf.id, PKG)["check_result"] == "same"


def test_pending_fourpda_attachment_tracks_latest_but_not_archived_build(ctx, cfg, conn, clock, tmp_path):
    shelf = shelf_of(conn, clock)
    for code, cert in ((5, b"CERT-A"), (6, b"CERT-B"), (3, b"CERT-C")):
        ref = f"https://4pda.to/forum/dl/post/{code}/app.apk"
        ctx.sources.apks[ref] = make_apk(tmp_path / f"{code}.apk", version_code=code, cert=cert)
        assert run(ctx, conn, shelf, "add", clock, source="fourpda", ref=ref)["status"] == "done"
        if code != 5:
            assert db.accept_pending(conn, cfg.archive / shelf.shelf, shelf.id, PKG)
    view = db.list_apps(conn, shelf.id)[0]
    assert view.current["version_code"] == 6 and view.source_ref.endswith("/6/app.apk")
    assert [v["version_code"] for v in view.versions] == [6, 5, 3]


def test_check_downloads_newer_and_rotates(ctx, cfg, conn, clock, tmp_path):
    shelf, _ = add_rustore(ctx, conn, clock, make_apk(tmp_path / "v1.apk", version_code=1))
    ctx.sources.apks[PKG] = make_apk(tmp_path / "v2.apk", version_code=2, version_name="2.0")
    ctx.sources._latest[PKG] = Latest(2, "", True)
    run(ctx, conn, shelf, "check", clock, package=PKG)
    assert versions(conn, shelf) == {"current": 2, "previous": 1}
    assert db.get_app(conn, shelf.id, PKG)["check_result"] == "updated"
    assert (cfg.archive / shelf.shelf / f"{PKG}-2" / f"{PKG}-2.0.apk").exists()


class Breaking(FakeSources):
    """Обрыв посередине: часть файла записана, затем FetchError."""

    def fetch(self, source, ref, dest, **kw):
        dest.write_bytes(b"PK\x03\x04part")
        raise net.FetchError("обрыв при скачивании: ConnectionResetError")


def test_failed_download_keeps_previous(ctx, cfg, conn, clock, tmp_path):
    shelf, _ = add_rustore(ctx, conn, clock, make_apk(tmp_path / "v1.apk"))
    ctx.env.sources = Breaking(latest={PKG: Latest(2, "", True)})
    job = run(ctx, conn, shelf, "check", clock, package=PKG)
    assert (job["status"], job["error"]) == ("error", "обрыв при скачивании: ConnectionResetError")
    app = db.get_app(conn, shelf.id, PKG)
    assert (app["status"], app["check_result"]) == ("ok", "error")
    assert versions(conn, shelf) == {"current": 1}
    assert sorted(p.name for p in (cfg.archive / shelf.shelf).iterdir()) == [f"{PKG}-1"]
    assert not list((cfg.tmp_dir / "web").iterdir())


def test_low_space_refuses_before_download(ctx, cfg, conn, clock, tmp_path):
    ctx.free["bytes"] = jobs.FREE_MIN - 1
    shelf, job = add_rustore(ctx, conn, clock, make_apk(tmp_path / "src.apk"))
    assert job["status"] == "error" and job["error"].startswith("мало места")
    assert not [c for c in ctx.sources.calls if c[0] == "fetch"]
    assert ctx.sent == [jobs.LOW_SPACE_SUBJECT]
    assert db.get_app(conn, shelf.id, PKG)["status"] == "error"


def test_reserve_checked_with_known_size(ctx, cfg, conn, clock, tmp_path):
    src = make_apk(tmp_path / "src.apk")
    archive_free = iter([50 * GB, jobs.RESERVE + src.stat().st_size - 1] * 2)  # до и после, две попытки
    ctx.env.disk_free = lambda path: next(archive_free) if path == cfg.archive else 50 * GB
    shelf, job = add_rustore(ctx, conn, clock, src)
    assert job["status"] == "error" and "запас" in job["error"]
    assert versions(conn, shelf) == {} and on_shelf(cfg, shelf) == []
    run(ctx, conn, shelf, "add", clock, package=PKG, source="rustore", ref=PKG)
    assert ctx.sent == [jobs.LOW_SPACE_SUBJECT]
    ctx.env.disk_free = lambda path: 50 * GB
    assert run(ctx, conn, shelf, "add", clock, package=PKG, source="rustore", ref=PKG)["status"] == "done"
    assert store.get_state(conn, jobs.notify.LOW_SPACE_KEY) == ""


def test_other_signer_becomes_pending(ctx, cfg, conn, clock, tmp_path):
    shelf = shelf_of(conn, clock)
    url = "https://bank.example/a.apk"
    ctx.sources.apks[url] = make_apk(tmp_path / "a.apk", cert=b"CERT-A")
    run(ctx, conn, shelf, "add", clock, source="link", ref=url, name="")
    ctx.sources.apks[url] = make_apk(tmp_path / "b.apk", cert=b"CERT-B", version_code=2)
    ctx.sources._latest[url] = Latest(None, "e2||", True)
    run(ctx, conn, shelf, "check", clock, package=PKG)
    assert versions(conn, shelf) == {"current": 1, "pending": 2}
    app = db.get_app(conn, shelf.id, PKG)
    assert (app["status"], app["check_result"], app["signer"]) == ("ok", "pending", cert_sha(b"CERT-A"))
    ctx.sources._latest[url] = Latest(None, "e3||", True)          # та же pending снова — решение ещё открыто
    run(ctx, conn, shelf, "check", clock, package=PKG)
    assert db.get_app(conn, shelf.id, PKG)["check_result"] == "pending"


def test_name_falls_back_to_hint_then_package(ctx, conn, clock, tmp_path):
    shelf = shelf_of(conn, clock)
    for url, path, name in (("https://a.example/1.apk", make_apk(tmp_path / "1.apk", package="ru.one", label="@0x7f120001"), "Ба\u202eнк"),
                            ("https://a.example/2.apk", make_apk(tmp_path / "2.apk", package="ru.two", label="@0x7f120001"), ""),
                            ("https://a.example/3.apk", make_apk(tmp_path / "3.apk", package="ru.three", label="Три\r\nслова"), "Не то")):
        ctx.sources.apks[url] = path
        run(ctx, conn, shelf, "add", clock, source="link", ref=url, name=name)
    assert {a.package: a.name for a in db.list_apps(conn, shelf.id)} == \
        {"ru.one": "Банк", "ru.two": "ru.two", "ru.three": "Три слова"}
    app = db.get_app(conn, shelf.id, "ru.one")
    assert (app["source"], app["source_ref"], app["source_etag"]) == ("link", "https://a.example/1.apk", "")


def test_link_add_keeps_etag_from_download(ctx, conn, clock, tmp_path):
    shelf = shelf_of(conn, clock)
    url = "https://a.example/x.apk"
    ctx.sources.apks[url] = make_apk(tmp_path / "x.apk")
    ctx.sources.got[url] = Got("", "", None, '"e"||5')
    run(ctx, conn, shelf, "add", clock, source="link", ref=url, name="")
    assert db.get_app(conn, shelf.id, PKG)["source_etag"] == '"e"||5'


def test_appgallery_id_card_gets_package_ref(ctx, conn, clock, tmp_path):
    """Ссылка с ID AppGallery: карточка появляется с пакетом в source_ref — ночью updateCheck по пакету."""
    shelf = shelf_of(conn, clock)
    ctx.sources.apks["C102312137"] = make_apk(tmp_path / "x.apk")
    page = "https://appgallery.huawei.com/app/C102312138"
    ctx.sources.got["C102312137"] = Got("Пример", "", None, "mark-1", ref=PKG, page_url=page)
    run(ctx, conn, shelf, "add", clock, source="appgallery", ref="C102312137", name="")
    app = db.get_app(conn, shelf.id, PKG)
    assert (app["source"], app["source_ref"], app["status"]) == ("appgallery", PKG, "ok")
    assert (app["source_page"], app["source_etag"]) == (page, "mark-1")
    ctx.sources.apks["C102312137"] = make_apk(tmp_path / "y.apk", version_code=2)       # «Сменить источник» на ID
    db.set_source(conn, shelf.id, PKG, "appgallery", "C102312137")
    ctx.sources.got["C102312137"] = Got("Пример", "", None, "mark-2", ref=PKG)
    run(ctx, conn, shelf, "add", clock, package=PKG, source="appgallery", ref="C102312137", name="")
    app = db.get_app(conn, shelf.id, PKG)
    assert app["source_ref"] == PKG and versions(conn, shelf)["current"] == 2
    assert (app["source_page"], app["source_etag"]) == ("https://appgallery.huawei.com/app/C102312137", "mark-2")


def add_from(ctx, conn, clock, source, apk_path, **payload):
    """Как «По ссылке» на страницу магазина без карточки (APKPure; AppGallery по ID): задание add с ref — пакетом."""
    shelf = shelf_of(conn, clock)
    ctx.sources.apks[PKG] = apk_path
    return shelf, run(ctx, conn, shelf, "add", clock, source=source, ref=PKG, name="", **payload)


def test_apkpure_signature_must_match_rustore(ctx, conn, clock, tmp_path):
    ctx.sources.signatures[PKG] = cert_sha(b"CERT-A")
    shelf, job = add_from(ctx, conn, clock, "apkpure", make_apk(tmp_path / "b.apk", cert=b"CERT-B"))
    assert (job["status"], job["error"]) == ("error", "подпись не совпала с RuStore")
    assert db.get_app(conn, shelf.id, PKG) is None
    _, job = add_from(ctx, conn, clock, "apkpure", make_apk(tmp_path / "a.apk", cert=b"CERT-A"))  # совпала: без ack
    app = db.get_app(conn, shelf.id, PKG)
    assert (job["status"], app["source"], app["status"], app["last_error"]) == ("done", "apkpure", "ok", "")


def test_apkpure_without_reference_needs_ack(ctx, conn, clock, tmp_path):
    shelf, job = add_from(ctx, conn, clock, "apkpure", make_apk(tmp_path / "a.apk"), ack=False)
    assert job["status"] == "error" and "нужно подтверждение" in job["error"]
    assert db.get_app(conn, shelf.id, PKG) is None
    assert ("rustore_signature", PKG) in ctx.sources.calls
    _, job = add_from(ctx, conn, clock, "apkpure", make_apk(tmp_path / "a.apk"), ack=True)
    app = db.get_app(conn, shelf.id, PKG)
    assert (job["status"], app["status"], app["last_error"]) == ("done", "ok", fetch.NOT_VERIFIED)
    ctx.sources.apks[PKG] = make_apk(tmp_path / "b.apk", version_code=2)            # дальше — без галочки
    ctx.sources._latest[PKG] = Latest(2, "", True)
    run(ctx, conn, shelf, "check", clock, package=PKG)
    app = db.get_app(conn, shelf.id, PKG)
    assert (versions(conn, shelf)["current"], app["last_error"]) == (2, fetch.NOT_VERIFIED)


def test_split_only_job_and_card_fail_together(ctx, conn, clock, tmp_path, monkeypatch):
    shelf, _ = add_rustore(ctx, conn, clock, make_apk(tmp_path / "a.apk"))
    ctx.sources.fail[PKG] = SplitOnly(SPLIT_TEXT, ["fdroid"])
    change = {"source": "apkpure", "ref": PKG, "ack": True}
    jid = db.enqueue(conn, shelf.id, "check", clock.iso(), package=PKG, payload={"source_change": change})
    job = db.take_job(conn)

    def fail(*args):
        raise sqlite3.OperationalError("card write failed")

    with monkeypatch.context() as patch:
        patch.setattr(fetch, "app_failed", fail)
        with pytest.raises(sqlite3.OperationalError, match="card write failed"):
            fetch.run_job(ctx.env, conn, job)
    row = conn.execute("SELECT * FROM android_jobs WHERE id=?", (jid,)).fetchone()
    assert row["status"] == "running" and row["payload"] == job["payload"]
    fetch.run_job(ctx.env, conn, row)
    row = conn.execute("SELECT * FROM android_jobs WHERE id=?", (jid,)).fetchone()
    assert row["status"] == "error" and row["error"] == SPLIT_TEXT + fetch.NOT_CHANGED
    assert json.loads(row["payload"]) == {"source_change": change, "split_only": True, "alternatives": ["fdroid"]}
    assert db.get_app(conn, shelf.id, PKG)["check_result"] == "error"


def test_apkpure_split_refused_before_ack(ctx, conn, clock, tmp_path):
    """XAPK галочка не спасёт: отказ «набором файлов» — сразу, а не просьба добавить ещё раз с галочкой."""
    ctx.sources.fail[PKG] = SplitOnly(SPLIT_TEXT)
    shelf, job = add_from(ctx, conn, clock, "apkpure", make_apk(tmp_path / "a.apk"), ack=False)
    assert (job["status"], job["error"]) == ("error", SPLIT_TEXT)
    assert not any(call[0] == "fetch" for call in ctx.sources.calls)


@pytest.mark.parametrize("source", ["appgallery", "fdroid"])
def test_appgallery_signer_differs_from_rustore_notice(ctx, conn, clock, tmp_path, source):
    ctx.sources.signatures[PKG] = cert_sha(b"CERT-B")
    if source == "appgallery":                                  # Sources.fetch AppGallery всегда называет пакет
        ctx.sources.got[PKG] = Got("", "", None, ref=PKG)
    shelf, job = add_from(ctx, conn, clock, source, make_apk(tmp_path / "a.apk", cert=b"CERT-A"))
    app = db.get_app(conn, shelf.id, PKG)
    assert (job["status"], app["status"], app["last_error"]) == ("done", "ok", fetch.SIGNER_DIFFERS)
    assert fetch.SIGNER_DIFFERS == "подписан не так, как в RuStore: не встанет поверх версии оттуда"
    ctx.sources.signatures[PKG] = cert_sha(b"CERT-A")                               # совпала — метки нет
    ctx.sources.apks[PKG] = make_apk(tmp_path / "b.apk", version_code=2)
    ctx.sources._latest[PKG] = Latest(2, "", True)
    run(ctx, conn, shelf, "check", clock, package=PKG)
    assert db.get_app(conn, shelf.id, PKG)["last_error"] == ""


def change_source(ctx, conn, clock, shelf, source, ref):
    """Как «Сменить источник» у карточки с текущей версией: новый источник и проверка с прежним для отката."""
    app = db.get_app(conn, shelf.id, PKG)
    previous = [app["source"], app["source_ref"], app["source_etag"]]
    db.set_source(conn, shelf.id, PKG, source, ref)
    return run(ctx, conn, shelf, "check", clock, package=PKG, previous=previous)


def test_change_source_to_apkpure_checks_rustore_signature(ctx, cfg, conn, clock, tmp_path):
    shelf, _ = add_rustore(ctx, conn, clock, make_apk(tmp_path / "a.apk", cert=b"CERT-A"))
    ctx.sources.got[PKG] = Got("", "", None)
    ctx.sources.signatures[PKG] = cert_sha(b"CERT-A")
    ctx.sources.apks[PKG] = make_apk(tmp_path / "b.apk", version_code=2, cert=b"CERT-B")
    ctx.sources._latest[PKG] = Latest(2, "", True)
    job = change_source(ctx, conn, clock, shelf, "apkpure", PKG)
    app = db.get_app(conn, shelf.id, PKG)
    assert (job["status"], job["error"]) == ("error", "подпись не совпала с RuStore — источник не сменён")
    assert versions(conn, shelf) == {"current": 1} and (app["status"], app["source"]) == ("ok", "rustore")
    assert on_shelf(cfg, shelf) == [f"{PKG}-1"]


def test_change_source_verified_by_download_even_without_newer(ctx, conn, clock, tmp_path):
    """Версия в новом источнике не новее — его всё равно проверяют скачиванием; набор файлов — отказ и откат."""
    shelf, _ = add_rustore(ctx, conn, clock, make_apk(tmp_path / "a.apk"))
    ctx.sources.got[PKG] = Got("", "", None)
    ctx.sources._latest[PKG] = Latest(1, "", True)
    ctx.sources.calls.clear()
    job = change_source(ctx, conn, clock, shelf, "fdroid", PKG)
    assert job["status"] == "done" and ("fetch", "fdroid", PKG) in ctx.sources.calls
    assert db.get_app(conn, shelf.id, PKG)["source"] == "fdroid"
    ctx.sources.fail[PKG] = SplitOnly(SPLIT_TEXT)
    job = change_source(ctx, conn, clock, shelf, "apkpure", PKG)
    assert job["error"] == SPLIT_TEXT + " — источник не сменён"
    assert db.get_app(conn, shelf.id, PKG)["source"] == "fdroid" and versions(conn, shelf) == {"current": 1}


def test_rustore_down_refuses_apkpure(ctx, conn, clock, tmp_path):
    ctx.sources.signatures[PKG] = net.SourceError(RUSTORE_DOWN)
    shelf, job = add_from(ctx, conn, clock, "apkpure", make_apk(tmp_path / "a.apk"), ack=True)
    assert (job["status"], job["error"]) == ("error", RUSTORE_DOWN) and db.get_app(conn, shelf.id, PKG) is None
    _, job = add_from(ctx, conn, clock, "fdroid", make_apk(tmp_path / "a.apk"))           # метка — не отказ
    assert job["status"] == "done" and db.get_app(conn, shelf.id, PKG)["last_error"] == ""


def test_store_page_file_of_other_package_refused(ctx, conn, clock, tmp_path):
    """APKPure (или F-Droid) под пакетом страницы отдал другое приложение — не на полку: сверяли подпись не того."""
    shelf, job = add_from(ctx, conn, clock, "apkpure", make_apk(tmp_path / "a.apk", package="ru.bank"), ack=True)
    assert job["status"] == "error" and "ru.bank" in job["error"] and PKG in job["error"]
    assert db.get_app(conn, shelf.id, "ru.bank") is None


def test_newer_same_signer_keeps_pending_as_historical_option(ctx, cfg, conn, clock, tmp_path):
    """Старая pending остаётся доступна для решения, но её принятие не понижает текущую."""
    shelf, _ = add_rustore(ctx, conn, clock, make_apk(tmp_path / "a.apk"), signer="")
    for code, cert in ((2, b"CERT-B"), (3, b"CERT-A")):
        ctx.sources.apks[PKG] = make_apk(tmp_path / f"{code}.apk", version_code=code, cert=cert)
        ctx.sources._latest[PKG] = Latest(code, "", True)
        run(ctx, conn, shelf, "check", clock, package=PKG)
    assert versions(conn, shelf) == {"current": 3, "previous": 1, "pending": 2}
    dirs = on_shelf(cfg, shelf)
    assert dirs[0] == f"{PKG}-1" and dirs[1].startswith(f"{PKG}-2-p") and dirs[2] == f"{PKG}-3"
    assert db.accept_pending(conn, cfg.archive / shelf.shelf, shelf.id, PKG)
    assert versions(conn, shelf) == {"current": 3, "previous": 1, "kept": 2}
    assert on_shelf(cfg, shelf) == [f"{PKG}-1", f"{PKG}-2", f"{PKG}-3"]


def test_upload_new_card_and_new_version(ctx, cfg, conn, clock, tmp_path):
    shelf = shelf_of(conn, clock)
    up = cfg.tmp_dir / "web" / "up-1.apk"
    up.parent.mkdir(parents=True)
    make_apk(up, label="")
    job = run(ctx, conn, shelf, "upload", clock, path=str(up), name="Своё")
    assert job["status"] == "done" and not up.exists()
    app = db.get_app(conn, shelf.id, PKG)
    assert (app["name"], app["source"], app["source_ref"]) == ("Своё", "upload", "")
    make_apk(up, package="ru.other", version_code=2)
    job = run(ctx, conn, shelf, "upload", clock, path=str(up), name="", package=PKG)
    assert job["status"] == "error" and "ru.other" in job["error"] and not up.exists()
    make_apk(up, version_code=2)
    run(ctx, conn, shelf, "upload", clock, path=str(up), name="", package=PKG)
    assert versions(conn, shelf) == {"current": 2, "previous": 1}


def test_garbage_upload_is_job_error_without_card(ctx, cfg, conn, clock):
    shelf = shelf_of(conn, clock)
    up = cfg.tmp_dir / "web" / "up-2.apk"
    up.parent.mkdir(parents=True)
    up.write_bytes(b"not an apk")
    job = run(ctx, conn, shelf, "upload", clock, path=str(up), name="Мусор")
    assert job["status"] == "error" and "не APK" in job["error"]
    assert db.list_apps(conn, shelf.id) == [] and not up.exists()


def test_removed_before_download_is_cancelled_without_fetch(ctx, cfg, conn, clock, tmp_path):
    shelf = shelf_of(conn, clock)
    db.put_app(conn, shelf.id, PKG, PKG, "rustore", PKG, clock.iso())
    job_id = db.enqueue(conn, shelf.id, "add", clock.iso(), package=PKG,
                        payload={"source": "rustore", "ref": PKG})
    job = db.take_job(conn)
    db.remove_app(conn, fetch.shelf_root(cfg, shelf), shelf.id, PKG)
    fetch.run_job(ctx.env, conn, job)
    result = conn.execute("SELECT status FROM android_jobs WHERE id=?", (job_id,)).fetchone()
    assert result[0] == "cancelled" and ctx.sources.calls == []


def test_signer_notice_survives_failure_and_successful_check(ctx, conn, clock, tmp_path):
    ctx.sources.signatures[PKG] = cert_sha(b"CERT-B")
    shelf, _ = add_from(ctx, conn, clock, "fdroid", make_apk(tmp_path / "a.apk"))
    ctx.sources.fail[PKG] = net.FetchError("источник недоступен")
    run(ctx, conn, shelf, "check", clock, package=PKG)
    error = db.get_app(conn, shelf.id, PKG)["last_error"]
    assert fetch.SIGNER_DIFFERS in error and "источник недоступен" in error
    del ctx.sources.fail[PKG]
    ctx.sources._latest[PKG] = Latest(1, "", False)
    db.set_status(conn, shelf.id, PKG, "queued")
    run(ctx, conn, shelf, "check", clock, package=PKG)
    assert db.get_app(conn, shelf.id, PKG)["last_error"] == fetch.SIGNER_DIFFERS


def test_removed_while_downloading_is_cancelled(ctx, cfg, conn, clock, tmp_path):
    shelf = shelf_of(conn, clock)

    class Removing(FakeSources):
        def fetch(self, source, ref, dest, **kw):
            db.remove_app(conn, cfg.archive / shelf.shelf, shelf.id, PKG)
            return super().fetch(source, ref, dest)

    ctx.env.sources = Removing({PKG: make_apk(tmp_path / "a.apk")})
    db.put_app(conn, shelf.id, PKG, "Пример", "rustore", PKG, clock.iso())
    job = run(ctx, conn, shelf, "add", clock, package=PKG, source="rustore", ref=PKG, name="Пример")
    assert job["status"] == "cancelled"
    assert db.list_apps(conn, shelf.id) == [] and on_shelf(cfg, shelf) == []


def test_worker_takes_android_job_when_no_apple_job(ctx, cfg, conn, clock, tmp_path):
    shelf = shelf_of(conn, clock)
    ctx.sources.apks["https://a.example/x.apk"] = make_apk(tmp_path / "x.apk")
    db.enqueue(conn, shelf.id, "add", clock.iso(), payload={"source": "link", "ref": "https://a.example/x.apk",
                                                            "name": ""})
    w = jobs.Worker(ctx.env, lambda: store.connect(cfg.db))
    assert w.tick() is True
    assert db.get_app(conn, shelf.id, PKG)["status"] == "ok"
    assert w.tick() is False


def test_recover_marks_lost_upload_as_error(ctx, cfg, conn, clock, tmp_path):
    shelf = shelf_of(conn, clock)
    up = cfg.tmp_dir / "web" / "up-3.apk"
    up.parent.mkdir(parents=True)
    make_apk(up)
    lost = db.enqueue(conn, shelf.id, "upload", clock.iso(), payload={"path": str(up), "name": ""})
    running = db.enqueue(conn, shelf.id, "add", clock.iso(), payload={"source": "link", "ref": "https://a.example/x",
                                                                      "name": ""})
    conn.execute("UPDATE android_jobs SET status='running' WHERE id=?", (running,))
    jobs.Worker(ctx.env, lambda: store.connect(cfg.db)).recover()
    rows = {r["id"]: (r["status"], r["error"]) for r in conn.execute("SELECT * FROM android_jobs")}
    assert rows[running] == ("queued", "")
    assert rows[lost][0] == "error" and "загрузите" in rows[lost][1]
    assert json.loads(conn.execute("SELECT payload FROM android_jobs WHERE id=?", (lost,)).fetchone()[0])["path"]


@pytest.mark.parametrize("current", [False, True])
def test_recover_releases_card_of_lost_upload(ctx, cfg, conn, clock, tmp_path, current):
    """Новая версия своим файлом шла, когда служба перезапустилась: карточка не остаётся «скачивается…»."""
    shelf = shelf_of(conn, clock)
    if current:
        shelf, _ = add_rustore(ctx, conn, clock, make_apk(tmp_path / "v1.apk"))
    else:
        db.put_app(conn, shelf.id, PKG, "Пример", "upload", "", clock.iso())
    up = cfg.tmp_dir / "web" / "up-4.apk"
    up.parent.mkdir(parents=True, exist_ok=True)
    make_apk(up, version_code=2)
    db.enqueue(conn, shelf.id, "upload", clock.iso(), package=PKG, payload={"path": str(up), "name": ""})
    db.take_job(conn)
    db.set_status(conn, shelf.id, PKG, "downloading")               # run_job успел, затем перезапуск
    jobs.Worker(ctx.env, lambda: store.connect(cfg.db)).recover()
    app = db.get_app(conn, shelf.id, PKG)
    assert app["status"] == ("ok" if current else "error") and "загрузите" in app["last_error"]


def test_apk_name_is_safe():
    assert fetch.apk_name("ru.x", "1.0 beta/2") == "ru.x-1.0_beta_2.apk"
    assert fetch.apk_name("ru.x", "") == "ru.x-v.apk"


def test_removing_user_drops_android_shelf(ctx, cfg, conn, clock, tmp_path):
    from helpers import make_account, owner
    owner(conn, clock)
    petr = make_account(conn, clock, email="petr@example", role="member", legacy=False)
    shelf = shelf_of(conn, clock, uid=petr.user_id)
    ctx.sources.apks["https://a.example/x.apk"] = make_apk(tmp_path / "x.apk")
    run(ctx, conn, shelf, "add", clock, source="link", ref="https://a.example/x.apk", name="")
    db.enqueue(conn, shelf.id, "check", clock.iso(), package=PKG)
    mine = shelf_of(conn, clock)                                   # полка владельца не тронута
    jobs.remove_account(cfg, conn, petr)
    assert db.get_shelf(conn, shelf.id) is None and db.get_shelf(conn, mine.id) == mine
    for table in ("android_apps", "android_versions", "android_jobs"):
        assert conn.execute(f"SELECT COUNT(*) FROM {table} WHERE shelf_id=?", (shelf.id,)).fetchone()[0] == 0, table
    assert not (cfg.archive / shelf.shelf).exists()


def test_store_apk_on_deleted_shelf_is_app_gone(ctx, cfg, conn, clock, tmp_path):
    shelf = shelf_of(conn, clock)
    conn.execute("DELETE FROM android_shelves WHERE id=?", (shelf.id,))
    with pytest.raises(store.AppGone):
        fetch.store_apk(ctx.env, conn, shelf, make_apk(tmp_path / "x.apk"), source="link", source_ref="u",
                        expected_package=None, expected_signer="", name_hint="", icon=None)
    assert db.get_app(conn, shelf.id, PKG) is None


def test_upload_of_same_version_is_error_and_card_not_stuck(ctx, cfg, conn, clock, tmp_path):
    import shutil
    original = make_apk(tmp_path / "v1.apk")
    shelf, _ = add_rustore(ctx, conn, clock, original)
    up = cfg.tmp_dir / "web" / "up-same.apk"
    up.parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(original, up)
    job = run(ctx, conn, shelf, "upload", clock, path=str(up), name="", package=PKG)
    assert job["status"] == "error" and "уже на полке" in job["error"]
    app = db.get_app(conn, shelf.id, PKG)
    assert app["status"] == "ok" and "уже на полке" in app["last_error"] and versions(conn, shelf) == {"current": 1}


def test_rotate_shelf_moves_dir_and_keeps_versions(ctx, cfg, conn, clock, tmp_path):
    shelf, _ = add_rustore(ctx, conn, clock, make_apk(tmp_path / "v1.apk"))
    before = [dict(r) for r in conn.execute("SELECT * FROM android_versions")]
    new = fetch.rotate_shelf(cfg, conn, shelf.id)
    assert new.shelf != shelf.shelf and new.shelf_next == "" and db.get_shelf(conn, shelf.id) == new
    assert not (cfg.archive / shelf.shelf).exists() and on_shelf(cfg, new) == [f"{PKG}-1"]
    assert [dict(r) for r in conn.execute("SELECT * FROM android_versions")] == before
    assert fetch.file_url(cfg, new, f"{PKG}-1", "icon.png") == f"https://apps.example/d/{new.shelf}/{PKG}-1/icon.png"
    empty = db.ensure_public_shelf(conn, clock.iso())               # полка без каталога — меняется только токен
    assert fetch.rotate_shelf(cfg, conn, empty.id).shelf != empty.shelf


def test_rotate_shelf_refuses_while_downloading(ctx, cfg, conn, clock, tmp_path):
    shelf, _ = add_rustore(ctx, conn, clock, make_apk(tmp_path / "v1.apk"))
    db.enqueue(conn, shelf.id, "check", clock.iso(), package=PKG)
    db.take_job(conn)                                               # обработчик взял задание полки
    with pytest.raises(jobs.AccountBusy):
        fetch.rotate_shelf(cfg, conn, shelf.id)
    assert db.get_shelf(conn, shelf.id) == shelf and on_shelf(cfg, shelf) == [f"{PKG}-1"]
    conn.execute("UPDATE android_jobs SET status='done'")
    cfg.archive.rename(cfg.archive.with_name("gone"))                # шара не смонтирована
    with pytest.raises(jobs.ArchiveUnavailable):
        fetch.rotate_shelf(cfg, conn, shelf.id)
    assert db.get_shelf(conn, shelf.id) == shelf


@pytest.mark.parametrize("renamed", [False, True])
def test_interrupted_rotation_finished_on_start(ctx, cfg, conn, clock, tmp_path, renamed):
    """Сбой после записи shelf_next — до переименования каталога или после: move_shelves доделывает."""
    shelf, _ = add_rustore(ctx, conn, clock, make_apk(tmp_path / "v1.apk"))
    db.set_shelf_next(conn, shelf.id, "e" * 32)
    if renamed:
        (cfg.archive / shelf.shelf).rename(cfg.archive / ("e" * 32))
    jobs.move_shelves(cfg, conn)
    new = db.get_shelf(conn, shelf.id)
    assert (new.shelf, new.shelf_next) == ("e" * 32, "") and on_shelf(cfg, new) == [f"{PKG}-1"]
    assert not (cfg.archive / shelf.shelf).exists()


@pytest.mark.parametrize("kind", ["check", "upload"])
def test_interrupted_rotation_finished_before_writing(ctx, cfg, conn, clock, tmp_path, kind):
    """Смена токена прервалась после переименования каталога: новая версия ложится в новый каталог, а не
    воссоздаёт прежний, который Apache продолжает раздавать."""
    shelf, _ = add_rustore(ctx, conn, clock, make_apk(tmp_path / "v1.apk"))
    db.set_shelf_next(conn, shelf.id, "e" * 32)
    (cfg.archive / shelf.shelf).rename(cfg.archive / ("e" * 32))
    if kind == "check":
        ctx.sources.apks[PKG] = make_apk(tmp_path / "v2.apk", version_code=2)
        ctx.sources._latest[PKG] = Latest(2, "", True)
        fetch.check_app(ctx.env, conn, shelf, db.get_app(conn, shelf.id, PKG), tmp_path / "w")
    else:
        assert run(ctx, conn, shelf, "upload", clock, package=PKG, name="",
                   path=str(make_apk(tmp_path / "v2.apk", version_code=2)))["status"] == "done"
    new = db.get_shelf(conn, shelf.id)
    assert (new.shelf, new.shelf_next) == ("e" * 32, "") and on_shelf(cfg, new) == [f"{PKG}-1", f"{PKG}-2"]
    assert not (cfg.archive / shelf.shelf).exists()


def test_repeated_rotation_moves_versions_left_in_old_dir(ctx, cfg, conn, clock, tmp_path):
    """Прежний код успел положить версию в каталог отозванного токена: повтор rotate_shelf переносит её в новый."""
    shelf, _ = add_rustore(ctx, conn, clock, make_apk(tmp_path / "v1.apk"))
    db.set_shelf_next(conn, shelf.id, "e" * 32)
    old, new = cfg.archive / shelf.shelf, cfg.archive / ("e" * 32)
    old.rename(new)
    (old / f"{PKG}-2").mkdir(parents=True)
    (old / f"{PKG}-2" / "icon.png").write_bytes(b"png")
    assert fetch.rotate_shelf(cfg, conn, shelf.id).shelf == "e" * 32
    assert sorted(p.name for p in new.iterdir()) == [f"{PKG}-1", f"{PKG}-2"] and not old.exists()


def test_repeated_rotation_keeps_verified_copy(ctx, cfg, conn, clock, tmp_path):
    """Каталог с тем же именем есть в обоих: копия в отозванном каталоге записана после переименования — она новее;
    под отозванным токеном Apache не должен раздавать ничего."""
    shelf, _ = add_rustore(ctx, conn, clock, make_apk(tmp_path / "v1.apk"))
    db.set_shelf_next(conn, shelf.id, "e" * 32)
    old, new = cfg.archive / shelf.shelf, cfg.archive / ("e" * 32)
    old.rename(new)
    (old / f"{PKG}-1").mkdir(parents=True)
    (old / f"{PKG}-1" / "late.txt").write_bytes(b"late")
    fetch.rotate_shelf(cfg, conn, shelf.id)
    v = db.current_version(conn, shelf.id, PKG)
    assert fetch._matches_version(new / v["dir"], v) and not old.exists()


def test_interrupted_rotation_waits_for_unmounted_archive(ctx, cfg, conn, clock, tmp_path):
    """Шара не смонтирована: переносить нечего, но и новый токен не записывается — иначе файлы остались бы под
    прежним каталогом, а строки — у нового."""
    shelf, _ = add_rustore(ctx, conn, clock, make_apk(tmp_path / "v1.apk"))
    db.set_shelf_next(conn, shelf.id, "e" * 32)
    cfg.archive.rename(cfg.archive.with_name("gone"))
    with pytest.raises(jobs.ArchiveUnavailable):
        fetch.finish_move(cfg, conn, db.get_shelf(conn, shelf.id))
    assert db.get_shelf(conn, shelf.id).shelf_next == "e" * 32


def test_check_with_stale_shelf_writes_to_new_dir(ctx, cfg, conn, clock, tmp_path):
    """Ночная проверка взяла полку до смены токена, а замок скачивания — после: версия ложится в новый каталог."""
    shelf, _ = add_rustore(ctx, conn, clock, make_apk(tmp_path / "v1.apk"))
    new = fetch.rotate_shelf(cfg, conn, shelf.id)
    ctx.sources.apks[PKG] = make_apk(tmp_path / "v2.apk", version_code=2)
    ctx.sources._latest[PKG] = Latest(2, "", True)
    assert fetch.check_app(ctx.env, conn, shelf, db.get_app(conn, shelf.id, PKG), tmp_path / "w") == "updated"
    assert on_shelf(cfg, new) == [f"{PKG}-1", f"{PKG}-2"] and not (cfg.archive / shelf.shelf).exists()


@pytest.mark.parametrize("kind", ["add", "upload"])
def test_failed_first_apk_publication_updates_card_and_job(ctx, cfg, conn, clock, tmp_path, monkeypatch, kind):
    shelf = shelf_of(conn, clock)
    path = make_apk(tmp_path / "app.apk")
    ref = "https://example.test/app.apk"
    ctx.sources.apks[ref] = path
    payload = {"source": "link", "ref": ref} if kind == "add" else {"path": str(path)}
    real_replace = fetch.os.replace

    def fail_archive_write(src, dst):
        if dst.parent == cfg.archive / shelf.shelf:
            raise OSError("test archive write failure")
        return real_replace(src, dst)

    monkeypatch.setattr(fetch.os, "replace", fail_archive_write)
    result = run(ctx, conn, shelf, kind, clock, **payload)
    app = db.get_app(conn, shelf.id, PKG)
    assert result["package"] == PKG and result["status"] == "error"
    assert app["status"] == "error" and app["last_error"] == result["error"]
    assert db.current_version(conn, shelf.id, PKG) is None


def test_recover_marks_old_card_without_a_live_job(conn, clock):
    shelf = shelf_of(conn, clock)
    db.put_app(conn, shelf.id, PKG, "Пример", "upload", "", clock.iso())
    waiting = "ru.example.waiting"
    db.put_app(conn, shelf.id, waiting, waiting, "link", "https://example.test/next.apk", clock.iso())
    db.enqueue(conn, shelf.id, "add", clock.iso(), payload={"source": "link", "ref": "https://example.test/next.apk"})
    fetch.recover(conn, clock.iso())
    assert db.get_app(conn, shelf.id, PKG)["status"] == "error"
    assert db.get_app(conn, shelf.id, waiting)["status"] == "queued"


def test_same_apk_repairs_file_without_rotation(ctx, cfg, conn, clock, tmp_path):
    shelf, _ = add_rustore(ctx, conn, clock, make_apk(tmp_path / "a.apk", version_code=5))
    row = db.current_version(conn, shelf.id, PKG)
    root = fetch.shelf_root(cfg, shelf)
    db.pin_version(conn, root, shelf.id, PKG, row["id"])
    file = root / row["dir"] / db.apk_name(PKG, row["version_name"])
    data = file.read_bytes()
    file.unlink()
    ctx.sources._latest[PKG] = Latest(5, "", False)
    fetch.check_all(ctx.env, conn, tmp_path / "work")
    assert file.read_bytes() == data
    fresh = db.current_version(conn, shelf.id, PKG)
    assert fresh["id"] == row["id"] and fresh["pinned"]


def test_pending_mail_retries_at_night_then_digest_uses_acceptance(ctx, cfg, conn, clock, tmp_path):
    from dataclasses import replace
    from appshelf import nightly, notify
    from test_nightly import digest_env
    shelf, _ = add_rustore(ctx, conn, clock, make_apk(tmp_path / "a.apk", version_code=1))
    calls = []

    def send(*args):
        calls.append(args[0])
        if len(calls) == 1:
            raise OSError("mail down")

    ctx.env = replace(ctx.env, send=send)
    path = make_apk(tmp_path / "b.apk", version_code=2, cert=b"CERT-B")
    run(ctx, conn, shelf, "upload", clock, package=PKG, path=str(path))
    ctx.sources._latest[PKG] = Latest(1, "", False)
    assert len(calls) == 1
    for _ in range(2):
        fetch.check_all(ctx.env, conn, tmp_path / "work")
    assert len(calls) == 2
    clock.advance(10)
    store.set_state(conn, notify.DIGEST_SENT + "1", clock.iso())
    clock.advance(86400)
    assert db.accept_pending(conn, cfg.archive / shelf.shelf, shelf.id, PKG, now=clock.iso())
    clock.advance(6 * 86400)
    env, mails = digest_env(ctx)
    assert nightly.digests(env, conn) == 1 and f"/android?person=1&q={PKG}" in mails[0][1]
    fetch.check_all(ctx.env, conn, tmp_path / "work")
    assert len(calls) == 2


@pytest.mark.parametrize("code", [9, 10])
def test_change_source_after_accepting_historical_key(ctx, cfg, conn, clock, tmp_path, code):
    shelf, _ = add_rustore(ctx, conn, clock, make_apk(tmp_path / "a.apk", version_code=10))
    ctx.sources.got[PKG] = Got("", "", None)
    ctx.sources.apks[PKG] = make_apk(tmp_path / "b.apk", version_code=code, cert=b"CERT-B")
    change = {"source": "fdroid", "ref": PKG, "ack": True}

    def switch():
        return run(ctx, conn, shelf, "check", clock, package=PKG, source_change=change)["status"]

    assert switch() == "error"
    assert versions(conn, shelf) == {"current": 10, "pending": code}
    assert switch() == "error"
    assert db.accept_pending(conn, cfg.archive / shelf.shelf, shelf.id, PKG)
    assert switch() == "done"
    assert db.get_app(conn, shelf.id, PKG)["source"] == "fdroid"
    assert versions(conn, shelf) == {"current": 10, "kept": code}


def test_repeated_worker_crash_stops_retry(conn, clock):
    shelf = shelf_of(conn, clock)
    db.enqueue(conn, shelf.id, "add", clock.iso())
    for _ in range(2):
        assert db.take_job(conn)
        fetch.recover(conn, clock.iso())
    assert db.take_job(conn) is None
