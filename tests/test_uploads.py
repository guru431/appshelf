"""Durable upload boundaries: retries, restart, write failure, owner isolation and exactly-once handoff."""
import hashlib
import json
import sqlite3
from concurrent.futures import ThreadPoolExecutor

import pytest

from appshelf import jobs, store
from appshelf.android import db, uploads
from helpers import make_account, sign_in
from apk_factory import make_apk
from test_web_android import work


@pytest.fixture(autouse=True)
def roomy_disk(monkeypatch):
    # Uploads(cfg) сверяется с диском: в тестах — подставное место, а не свободное на машине
    monkeypatch.setattr(jobs, "free_bytes", lambda path: 50 * jobs.GB)


def payload(raw, **extra):
    return {"client_id": "a" * 32, "size": len(raw), "fingerprint": hashlib.sha256(raw).hexdigest(),
            "filename": "example.apk", **extra}


def post_part(client, endpoint, uid, index, raw):
    return client.post(f"{endpoint}/parts/{index}?person={uid}", content=raw,
                       headers={"Content-Type": "application/octet-stream", "X-Chunk-SHA256": hashlib.sha256(raw).hexdigest()})


@pytest.mark.parametrize("prefix", ["/android", "/android/public"])
def test_parts_out_of_order_retry_restart_and_finish_once(web, conn, cfg, clock, acct, tmp_path, prefix):
    raw = make_apk(tmp_path / "good.apk").read_bytes()
    create = prefix + "/uploads"
    response = web.client.post(create, json=payload(raw))
    assert response.status_code == 200
    transfer = response.json()
    endpoint = create + "/" + transfer["id"]
    assert web.client.post(create, json=payload(raw)).json()["id"] == transfer["id"]
    assert post_part(web.client, endpoint, acct.user_id, 0, raw).status_code == 200
    assert post_part(web.client, endpoint, acct.user_id, 0, raw).status_code == 200
    web.app.state.worker.recover()
    state = web.client.get(endpoint + f"?person={acct.user_id}").json()
    assert state["parts"] == {"0": hashlib.sha256(raw).hexdigest()}
    completed = web.client.post(endpoint + "/finish").json()
    assert web.client.post(endpoint + "/finish").json()["job_id"] == completed["job_id"]
    assert conn.execute("SELECT COUNT(*) FROM android_jobs WHERE kind='upload'").fetchone()[0] == 1
    # имя файла — в самом задании: строка докачки уйдёт по сроку, а подпись ошибки останется
    assert json.loads(conn.execute("SELECT payload FROM android_jobs").fetchone()[0])["filename"] == "example.apk"
    web.app.state.worker.recover()
    assert conn.execute("SELECT status FROM android_jobs").fetchone()[0] == "queued"
    work(web, conn)
    assert conn.execute("SELECT COUNT(*) FROM android_versions").fetchone()[0] == 1
    assert web.client.post(endpoint + "/finish").json()["job_id"] == completed["job_id"]
    assert not (uploads.Uploads(cfg).folder(transfer["id"]) / "complete.apk").exists()


def test_part_boundaries_hashes_and_partial_finalize(web, conn, cfg, acct, monkeypatch):
    raw = b"firstlast"
    monkeypatch.setattr(uploads, "CHUNK_SIZE", 5)
    transfer = web.client.post("/android/uploads", json=payload(raw)).json()
    endpoint = "/android/uploads/" + transfer["id"]
    assert post_part(web.client, endpoint, acct.user_id, 1, raw[5:]).status_code == 200
    assert web.client.post(endpoint + "/finish").status_code == 409
    assert post_part(web.client, endpoint, acct.user_id, 2, b"abc").status_code == 400
    assert post_part(web.client, endpoint, acct.user_id, 0, b"tiny").status_code == 400
    bad = web.client.post(endpoint + f"/parts/0?person={acct.user_id}", content=raw[:5],
                          headers={"X-Chunk-SHA256": "0" * 64})
    assert bad.status_code == 422
    assert post_part(web.client, endpoint, acct.user_id, 0, raw[:5]).status_code == 200
    assert post_part(web.client, endpoint, acct.user_id, 0, b"other").status_code == 409
    result = web.client.post(endpoint + "/finish")
    assert result.status_code == 200
    job = conn.execute("SELECT payload FROM android_jobs").fetchone()
    from pathlib import Path
    assert Path(json.loads(job[0])["path"]).read_bytes() == raw


def test_chunk_and_finalize_disk_failures_are_recoverable(conn, cfg, clock, acct, monkeypatch):
    manager = uploads.Uploads(cfg)
    shelf = db.ensure_shelf(conn, acct.user_id, clock.iso())
    raw = b"example"
    state = manager.create(conn, acct.user_id, shelf.id, payload(raw), clock.iso())
    row = manager.get(conn, state["id"], acct.user_id, shelf.id, clock.iso())
    digest = hashlib.sha256(raw).hexdigest()
    with monkeypatch.context() as patch:
        patch.setattr(uploads.os, "replace", lambda *args: (_ for _ in ()).throw(OSError("forced rename failure")))
        with pytest.raises(OSError):
            manager.part(conn, row, 0, raw, digest, clock.iso())
    assert manager.view(manager.get(conn, row["id"], acct.user_id, shelf.id, clock.iso()))["parts"] == {}
    manager.part(conn, row, 0, raw, digest, clock.iso())
    with monkeypatch.context() as patch:
        patch.setattr(uploads.db, "enqueue", lambda *args, **kwargs: (_ for _ in ()).throw(sqlite3.OperationalError("forced commit failure")))
        with pytest.raises(sqlite3.OperationalError):
            manager.finish(conn, row, clock.iso())
    assert conn.execute("SELECT COUNT(*) FROM android_jobs").fetchone()[0] == 0
    assert manager.get(conn, row["id"], acct.user_id, shelf.id, clock.iso())["job_id"] is None
    manager.finish(conn, row, clock.iso())
    assert conn.execute("SELECT COUNT(*) FROM android_jobs").fetchone()[0] == 1


def test_upload_owner_scope_and_stale_tab_are_enforced(web, make_web, conn, cfg, clock, acct):
    member = make_account(conn, clock, email="member@example.org", role="member", legacy=False)
    from helpers import sign_in
    sign_in(web.client, cfg, conn, clock, member.user_id)
    first = web.client.post(f"/android/uploads?person={acct.user_id}", json=payload(b"a")).json()
    url = "/android/uploads/" + first["id"]
    web.client.get(f"/who/{member.user_id}")
    assert post_part(web.client, url, acct.user_id, 0, b"a").status_code == 200
    assert web.client.get(url + f"?person={member.user_id}").status_code == 404
    assert web.client.post(url + f"/finish?person={member.user_id}").status_code == 404
    assert web.client.post(url + f"/cancel?person={member.user_id}").status_code == 404
    assert web.client.request("POST", "/android/uploads", json=payload(b"a")).status_code == 409
    other = make_web(cfg, conn)
    sign_in(other.client, cfg, conn, clock, member.user_id)
    assert other.client.post("/android/public/uploads", json=payload(b"x")).status_code == 403
    assert other.client.get(url + f"?person={acct.user_id}").status_code == 403
    assert other.client.post(url + f"/parts/0?person={member.user_id}", content=b"a").status_code == 404


def test_expiry_cancel_and_limits(web, conn, cfg, clock, acct, monkeypatch):
    monkeypatch.setattr(uploads, "MAX_RESERVED", 16)
    assert web.client.post("/android/uploads", json=payload(b"x", size=0)).status_code == 413
    first = web.client.post("/android/uploads", json=payload(b"12345678")).json()
    second = web.client.post("/android/uploads", json=payload(b"abcdefgh", client_id="b"*32)).json()
    assert web.client.post("/android/uploads", json=payload(b"x", client_id="c"*32)).status_code == 429
    assert web.client.post("/android/uploads/" + first["id"] + "/cancel").status_code == 200
    assert not uploads.Uploads(cfg).folder(first["id"]).exists()
    old = "2025-01-01T00:00:00+00:00"
    conn.execute("UPDATE android_uploads SET updated_at=? WHERE id=?", (old, second["id"]))
    assert web.client.get("/android/uploads/" + second["id"] + f"?person={acct.user_id}").status_code == 410
    uploads.Uploads(cfg).cleanup(conn, clock.iso())
    assert conn.execute("SELECT COUNT(*) FROM android_uploads").fetchone()[0] == 0


def test_concurrent_finish_enqueues_only_one_job(cfg, conn, clock, acct):
    manager = uploads.Uploads(cfg)
    shelf = db.ensure_shelf(conn, acct.user_id, clock.iso())
    raw = b"one APK"
    transfer = manager.create(conn, acct.user_id, shelf.id, payload(raw), clock.iso())
    row = manager.get(conn, transfer["id"], acct.user_id, shelf.id, clock.iso())
    manager.part(conn, row, 0, raw, hashlib.sha256(raw).hexdigest(), clock.iso())
    def finish():
        c = store.connect(cfg.db)
        try:
            return manager.finish(c, manager.get(c, transfer["id"], acct.user_id, shelf.id, clock.iso()), clock.iso())["job_id"]
        finally:
            c.close()
    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(lambda _: finish(), range(2)))
    assert results[0] == results[1]
    assert conn.execute("SELECT COUNT(*) FROM android_jobs").fetchone()[0] == 1


def test_user_deletion_cleans_private_and_public_pending_files(cfg, conn, clock):
    account = make_account(conn, clock, email="remove@example.org", role="member", legacy=False)
    manager = uploads.Uploads(cfg)
    shelves = [db.ensure_shelf(conn, account.user_id, clock.iso()), db.ensure_public_shelf(conn, clock.iso())]
    transfers = []
    for index, shelf in enumerate(shelves):
        item = manager.create(conn, account.user_id, shelf.id, payload(b"private", client_id=str(index)*32), clock.iso())
        row = manager.get(conn, item["id"], account.user_id, shelf.id, clock.iso())
        manager.part(conn, row, 0, b"private", hashlib.sha256(b"private").hexdigest(), clock.iso())
        transfers.append(item)
    jobs.remove_user(cfg, conn, account.user_id)
    assert not conn.execute("SELECT 1 FROM android_uploads WHERE user_id=?", (account.user_id,)).fetchone()
    assert all(not manager.folder(item["id"]).exists() for item in transfers)


def test_identity_reselection_reuses_pending_session_and_limits_raw_chunk(web, conn, acct, monkeypatch):
    raw = b"abcdef"
    first = web.client.post("/android/uploads", json=payload(raw)).json()
    second = web.client.post("/android/uploads", json=payload(raw, client_id="b"*32, filename="renamed.apk")).json()
    assert second["id"] == first["id"]
    from appshelf.web import uploads as upload_web
    monkeypatch.setattr(upload_web, "CHUNK_SIZE", 5)
    assert post_part(web.client, "/android/uploads/" + first["id"], acct.user_id, 0, raw).status_code == 413
    assert web.client.get("/android/public/uploads/" + first["id"] + f"?person={acct.user_id}").status_code == 404


def test_removal_preserves_handed_off_public_file_but_not_reused_job_id(cfg, conn, clock):
    account = make_account(conn, clock, email="transfer@example.org", role="member", legacy=False)
    manager = uploads.Uploads(cfg)
    shelf = db.ensure_public_shelf(conn, clock.iso())
    item = manager.create(conn, account.user_id, shelf.id, payload(b"public"), clock.iso())
    row = manager.get(conn, item["id"], account.user_id, shelf.id, clock.iso())
    manager.part(conn, row, 0, b"public", hashlib.sha256(b"public").hexdigest(), clock.iso())
    done = manager.finish(conn, row, clock.iso())
    jobs.remove_user(cfg, conn, account.user_id)
    path = manager.folder(item["id"])
    assert (path / "complete.apk").exists()
    manager.cleanup(conn, clock.iso())
    assert path.exists()
    conn.execute("DELETE FROM android_jobs WHERE id=?", (done["job_id"],))
    unrelated = db.enqueue(conn, shelf.id, "check", clock.iso(), package="ru.example.other")
    assert unrelated == done["job_id"]
    manager.cleanup(conn, clock.iso())
    assert not path.exists() and conn.execute("SELECT 1 FROM android_jobs WHERE id=?", (unrelated,)).fetchone()


def test_fsync_failure_does_not_acknowledge_chunk(conn, cfg, clock, acct, monkeypatch):
    manager = uploads.Uploads(cfg)
    shelf = db.ensure_shelf(conn, acct.user_id, clock.iso())
    transfer = manager.create(conn, acct.user_id, shelf.id, payload(b"abc"), clock.iso())
    row = manager.get(conn, transfer["id"], acct.user_id, shelf.id, clock.iso())
    with monkeypatch.context() as patch:
        patch.setattr(uploads.os, "fsync", lambda *args: (_ for _ in ()).throw(OSError("forced fsync failure")))
        with pytest.raises(OSError):
            manager.part(conn, row, 0, b"abc", hashlib.sha256(b"abc").hexdigest(), clock.iso())
    assert not manager.view(manager.get(conn, row["id"], acct.user_id, shelf.id, clock.iso()))["parts"]
    assert not list(manager.folder(row["id"]).iterdir())


def test_schema_10_migration_preserves_data_and_is_reopenable(cfg, conn, acct):
    old = [tuple(row) for row in conn.execute("SELECT * FROM users ORDER BY id")]
    conn.execute("DROP TABLE android_uploads")
    conn.execute("PRAGMA user_version=10")
    reopened = store.connect(cfg.db)
    try:
        assert reopened.execute("PRAGMA user_version").fetchone()[0] == store.SCHEMA_VERSION
        assert [tuple(row) for row in reopened.execute("SELECT * FROM users ORDER BY id")] == old
        assert reopened.execute("SELECT COUNT(*) FROM android_uploads").fetchone()[0] == 0
    finally:
        reopened.close()


def test_upload_without_parts_expires_after_an_hour(cfg, conn, clock, acct):
    manager = uploads.Uploads(cfg)
    shelf = db.ensure_shelf(conn, acct.user_id, clock.iso())
    empty = manager.create(conn, acct.user_id, shelf.id, payload(b"empty"), clock.iso())
    started = manager.create(conn, acct.user_id, shelf.id, payload(b"start", client_id="b"*32), clock.iso())
    row = manager.get(conn, started["id"], acct.user_id, shelf.id, clock.iso())
    manager.part(conn, row, 0, b"start", hashlib.sha256(b"start").hexdigest(), clock.iso())
    clock.advance(2 * 3600)
    with pytest.raises(uploads.UploadError) as gone:
        manager.get(conn, empty["id"], acct.user_id, shelf.id, clock.iso())
    assert gone.value.status == 410
    manager.cleanup(conn, clock.iso())
    assert [r[0] for r in conn.execute("SELECT id FROM android_uploads")] == [started["id"]]
    assert not manager.folder(empty["id"]).exists()


def test_idle_upload_reserves_only_received_parts(cfg, conn, clock, acct, monkeypatch):
    monkeypatch.setattr(uploads, "CHUNK_SIZE", 4)
    monkeypatch.setattr(uploads, "MAX_RESERVED", 16)
    manager = uploads.Uploads(cfg)
    member = make_account(conn, clock, email="member@example.org", role="member", legacy=False)
    mine = db.ensure_shelf(conn, acct.user_id, clock.iso())
    theirs = db.ensure_shelf(conn, member.user_id, clock.iso())
    raw = b"abcdefghijkl"
    item = manager.create(conn, acct.user_id, mine.id, payload(raw), clock.iso())
    row = manager.get(conn, item["id"], acct.user_id, mine.id, clock.iso())
    manager.part(conn, row, 0, raw[:4], hashlib.sha256(raw[:4]).hexdigest(), clock.iso())
    clock.advance(2 * 3600)  # брошена: держит только полученные 4 байта
    other = manager.create(conn, member.user_id, theirs.id, payload(b"x" * 12), clock.iso())
    with pytest.raises(uploads.UploadError) as full:
        manager.part(conn, row, 1, raw[4:8], hashlib.sha256(raw[4:8]).hexdigest(), clock.iso())
    assert full.value.status == 507
    manager.cancel(conn, manager.get(conn, other["id"], member.user_id, theirs.id, clock.iso()), clock.iso())
    assert manager.part(conn, row, 1, raw[4:8], hashlib.sha256(raw[4:8]).hexdigest(), clock.iso())["parts"].keys() == {"0", "1"}


def test_disk_space_checked_at_create_part_and_finish(cfg, conn, clock, acct):
    # квоты учётные: на почти полном диске части и сборка (ещё одна копия) съедали место базы на том же диске
    free = {"bytes": 0}
    checked = []
    manager = uploads.Uploads(cfg, lambda path: checked.append(path) or free["bytes"])
    shelf = db.ensure_shelf(conn, acct.user_id, clock.iso())
    raw = b"abcdef"
    free["bytes"] = jobs.RESERVE + 2 * len(raw) - 1   # части и собранный файл
    with pytest.raises(uploads.UploadError) as low:
        manager.create(conn, acct.user_id, shelf.id, payload(raw), clock.iso())
    assert low.value.status == 507
    assert conn.execute("SELECT COUNT(*) FROM android_uploads").fetchone()[0] == 0
    assert not manager.root.exists() or not list(manager.root.iterdir())
    free["bytes"] += 1
    item = manager.create(conn, acct.user_id, shelf.id, payload(raw), clock.iso())
    row = manager.get(conn, item["id"], acct.user_id, shelf.id, clock.iso())
    free["bytes"] -= 1
    with pytest.raises(uploads.UploadError) as low:
        manager.part(conn, row, 0, raw, hashlib.sha256(raw).hexdigest(), clock.iso())
    assert low.value.status == 507 and "Полученные части сохранены" in low.value.message
    assert not list(manager.folder(item["id"]).iterdir())
    free["bytes"] += 1
    manager.part(conn, row, 0, raw, hashlib.sha256(raw).hexdigest(), clock.iso())
    free["bytes"] = jobs.RESERVE + len(raw) - 1      # части уже на диске: сборке нужна ещё одна копия
    with pytest.raises(uploads.UploadError) as low:
        manager.finish(conn, row, clock.iso())
    assert low.value.status == 507
    assert manager.view(manager.get(conn, row["id"], acct.user_id, shelf.id, clock.iso()))["parts"].keys() == {"0"}
    assert conn.execute("SELECT COUNT(*) FROM android_jobs").fetchone()[0] == 0
    free["bytes"] += 1
    assert manager.finish(conn, row, clock.iso())["job_id"] is not None
    assert set(checked) == {cfg.data_dir}


def test_web_upload_create_reports_low_disk(web, conn):
    web.free["bytes"] = 0
    response = web.client.post("/android/uploads", json=payload(b"apk"))
    assert response.status_code == 507 and "мало места" in response.json()["error"]
    assert conn.execute("SELECT COUNT(*) FROM android_uploads").fetchone()[0] == 0


def test_reserve_limit_per_member_and_server_wide_text(cfg, conn, clock, acct, monkeypatch):
    monkeypatch.setattr(uploads, "MAX_RESERVED", 16)
    monkeypatch.setattr(uploads, "USER_RESERVED", 8)
    manager = uploads.Uploads(cfg)
    people_ = [acct.user_id] + [make_account(conn, clock, email=f"m{i}@example.org", role="member", legacy=False).user_id
                                for i in range(2)]
    shelves = [db.ensure_shelf(conn, uid, clock.iso()) for uid in people_]
    manager.create(conn, people_[0], shelves[0].id, payload(b"x" * 8), clock.iso())
    with pytest.raises(uploads.UploadError) as own:
        manager.create(conn, people_[0], shelves[0].id, payload(b"y", client_id="b"*32), clock.iso())
    assert own.value.status == 429 and "Завершите или отмените" in own.value.message
    manager.create(conn, people_[1], shelves[1].id, payload(b"z" * 8), clock.iso())
    with pytest.raises(uploads.UploadError) as server:
        manager.create(conn, people_[2], shelves[2].id, payload(b"w"), clock.iso())
    assert server.value.status == 429 and "Завершите" not in server.value.message and "на сервере" in server.value.message


def test_pending_list_and_owner_cancel(web, conn, cfg, clock, acct):
    member = make_account(conn, clock, email="member@example.org", role="member", legacy=False, name="Мария")
    sign_in(web.client, cfg, conn, clock, member.user_id)
    theirs = web.client.post(f"/android/uploads?person={member.user_id}", json=payload(b"member")).json()
    mine = web.client.post(f"/android/uploads?person={acct.user_id}", json=payload(b"owner")).json()
    listed = web.client.get(f"/android/uploads?person={member.user_id}")
    assert listed.status_code == 200
    assert [(u["id"], u["filename"], u["received"], u["size"], u["mine"]) for u in listed.json()["uploads"]] == [
        (theirs["id"], "example.apk", 0, 6, True)]
    everyone = web.client.get(f"/android/uploads?person={acct.user_id}").json()["uploads"]
    assert {(u["id"], u["person"], u["mine"]) for u in everyone} == {(theirs["id"], "Мария", False),
                                                                    (mine["id"], "Иван Петров", True)}
    assert web.client.post(f"/android/uploads/{mine['id']}/cancel?person={member.user_id}").status_code == 404
    assert web.client.post(f"/android/uploads/{theirs['id']}/cancel?person={acct.user_id}").status_code == 200
    assert web.client.get(f"/android/uploads?person={member.user_id}").json()["uploads"] == []


def test_resume_checks_participant_reserve_without_losing_parts(web, conn, clock, acct, monkeypatch):
    monkeypatch.setattr(uploads, "USER_RESERVED", 10)
    monkeypatch.setattr(uploads, "CHUNK_SIZE", 4)
    first = web.client.post("/android/uploads", json=payload(b"abcdefgh")).json()
    url = f"/android/uploads/{first['id']}"
    assert post_part(web.client, url, acct.user_id, 0, b"abcd").status_code == 200
    clock.advance(int(uploads.EMPTY_TTL.total_seconds()) + 1)
    second = web.client.post("/android/uploads", json=payload(b"123456", client_id="b" * 32)).json()
    assert post_part(web.client, url, acct.user_id, 1, b"efgh").status_code == 429
    assert web.client.get(url, params={"person": acct.user_id}).json()["parts"] == {
        "0": hashlib.sha256(b"abcd").hexdigest()}
    assert web.client.post(f"/android/uploads/{second['id']}/cancel").status_code == 200
    assert post_part(web.client, url, acct.user_id, 1, b"efgh").status_code == 200


def test_cancel_before_create_remembers_client_without_upload_id(web, conn, acct, clock):
    shelf = db.ensure_shelf(conn, acct.user_id, clock.iso())
    client = "c" * 32
    assert web.client.post("/android/uploads/cancel", json={"client_id": client}).json() == {"cancelled": True}
    row = conn.execute("SELECT * FROM android_upload_cancellations WHERE user_id=? AND client_id=?",
                       (acct.user_id, client)).fetchone()
    assert (row["upload_id"], row["shelf_id"], row["cancelled_at"]) == ("", shelf.id, clock.iso())
    assert web.client.post("/android/uploads", json=payload(b"late", client_id=client)).status_code == 410


def test_cancel_by_client_id_without_session(web, conn, acct):
    raw = b"cancel me"
    item = web.client.post("/android/uploads", json=payload(raw)).json()
    cancel = {"client_id": "a" * 32}
    assert web.client.post(f"/android/uploads/cancel?person={acct.user_id}", json=cancel).json() == {"cancelled": True}
    assert not uploads.Uploads(web.app.state.worker.env.cfg).folder(item["id"]).exists()
    assert web.client.post(f"/android/uploads/cancel?person={acct.user_id}", json=cancel).json() == {"cancelled": True}
    assert web.client.post("/android/uploads", json=payload(raw)).status_code == 410
    cancel = {"client_id": "b" * 32}
    item = web.client.post("/android/uploads", json=payload(raw, client_id=cancel["client_id"])).json()
    post_part(web.client, "/android/uploads/" + item["id"], acct.user_id, 0, raw)
    done = web.client.post("/android/uploads/" + item["id"] + "/finish").json()
    assert web.client.post(f"/android/uploads/cancel?person={acct.user_id}", json=cancel).json() == {"job_id": done["job_id"]}
    assert web.client.post(f"/android/uploads/cancel?person={acct.user_id}", json={"client_id": "x"}).status_code == 400


def test_upload_cleanup_failure_does_not_stop_worker(web, cfg, conn, capsys, monkeypatch):
    import os
    import shutil
    orphan = cfg.data_dir / "uploads" / ("f" * 32)
    orphan.mkdir(parents=True)
    real = shutil.rmtree

    def busy(path, ignore_errors=False, onerror=None, onexc=None, **kwargs):
        if str(path) != str(orphan):
            return real(path, ignore_errors=ignore_errors, onerror=onerror, onexc=onexc, **kwargs)
        error = PermissionError(13, "busy", str(orphan))
        if ignore_errors:
            return None
        if onexc:
            return onexc(os.rmdir, path, error)
        if onerror:
            return onerror(os.rmdir, path, (PermissionError, error, None))
        raise error

    monkeypatch.setattr(shutil, "rmtree", busy)
    uploads.Uploads(cfg).cleanup(conn, web.app.state.worker.env.now())
    err = capsys.readouterr().err
    assert "EACCES" in err and orphan.name not in err
    monkeypatch.setattr(uploads.Uploads, "cleanup", lambda *args: (_ for _ in ()).throw(OSError("uploads root")))
    worker = web.app.state.worker
    worker.recover()
    assert worker.tick() is False


@pytest.mark.parametrize("lost", ["missing", "changed"])
def test_lost_part_is_invalidated_for_retry_without_losing_other_parts(cfg, conn, clock, acct, monkeypatch, lost):
    monkeypatch.setattr(uploads, "CHUNK_SIZE", 3)
    manager = uploads.Uploads(cfg)
    shelf = db.ensure_shelf(conn, acct.user_id, clock.iso())
    item = manager.create(conn, acct.user_id, shelf.id, payload(b"abcdef"), clock.iso())
    row = manager.get(conn, item["id"], acct.user_id, shelf.id, clock.iso())
    for index, raw in enumerate((b"abc", b"def")):
        manager.part(conn, row, index, raw, hashlib.sha256(raw).hexdigest(), clock.iso())
    part = manager.folder(row["id"]) / "1.part"
    if lost == "missing":
        part.unlink()
    else:
        part.write_bytes(b"bad")
    with pytest.raises(uploads.UploadError, match="часть повреждена"):
        manager.finish(conn, row, clock.iso())
    state = manager.view(manager.get(conn, row["id"], acct.user_id, shelf.id, clock.iso()))
    assert state["parts"] == {"0": hashlib.sha256(b"abc").hexdigest()}
    manager.part(conn, row, 1, b"def", hashlib.sha256(b"def").hexdigest(), clock.iso())
    assert manager.finish(conn, row, clock.iso())["job_id"] is not None


def test_backup_receipt_without_local_chunks_can_restart(web, conn, cfg, clock, acct, tmp_path):
    from contextlib import closing
    from dataclasses import replace
    from appshelf import integrity

    raw = b"old chunk"
    initial = web.client.post("/android/uploads", json=payload(raw)).json()
    assert post_part(web.client, "/android/uploads/" + initial["id"], acct.user_id, 0, raw).status_code == 200
    restored = replace(cfg, data_dir=tmp_path / "restored")
    integrity.backup(cfg.db, restored.data_dir)
    with closing(store.connect(restored.db)) as c:
        manager = uploads.Uploads(restored)
        shelf = db.shelf_for_user(c, acct.user_id)
        with pytest.raises(uploads.UploadError) as expired:
            manager.get(c, initial["id"], acct.user_id, shelf.id, clock.iso())
        assert expired.value.status == 404
        fresh = manager.create(c, acct.user_id, shelf.id, payload(raw), clock.iso())
        assert fresh["id"] != initial["id"] and not fresh["parts"]
        row = manager.get(c, fresh["id"], acct.user_id, shelf.id, clock.iso())
        manager.part(c, row, 0, raw, hashlib.sha256(raw).hexdigest(), clock.iso())
        assert manager.finish(c, row, clock.iso())["job_id"]


def test_cancel_reselected_upload_by_client_id_releases_parts(web, conn, cfg, acct):
    raw = b"same file"
    initial = web.client.post("/android/uploads", json=payload(raw)).json()
    endpoint = "/android/uploads/" + initial["id"]
    assert post_part(web.client, endpoint, acct.user_id, 0, raw).status_code == 200
    second = web.new_browser()
    second.cookies.update(web.client.cookies)
    alias = "b" * 32
    assert second.post("/android/uploads", json=payload(raw, client_id=alias)).json()["id"] == initial["id"]
    assert second.post("/android/public/uploads/cancel", json={"client_id": alias}).status_code == 409
    assert second.post("/android/uploads/cancel", json={"client_id": alias}).json() == {"cancelled": True}
    assert not web.client.get("/android/uploads").json()["uploads"]
    assert not uploads.Uploads(cfg).folder(initial["id"]).exists()
    assert conn.execute("SELECT COUNT(*) FROM android_upload_clients").fetchone()[0] == 0


def test_multipart_reserves_person_before_disk_check(web, acct, monkeypatch):
    from threading import Event

    checked, release = Event(), Event()
    env = web.app.state.w.env

    def disk_free(path):
        if not checked.is_set():
            checked.set()
            assert release.wait(5)
            return jobs.RESERVE
        return 50 * jobs.GB

    monkeypatch.setattr(env, "disk_free", disk_free)

    def send():
        return web.client.post(f"/android/add/upload?person={acct.user_id}", files={"file": ("sample.apk", b"sample")},
                               follow_redirects=False)

    with ThreadPoolExecutor(max_workers=2) as pool:
        first = pool.submit(send)
        try:
            assert checked.wait(5)
            assert pool.submit(send).result(timeout=5).status_code == 429
        finally:
            release.set()
        assert first.result(timeout=5).status_code == 507
    assert send().status_code == 303


def test_public_upload_belongs_to_owner_even_when_member_active(web, make_web, conn, cfg, clock, acct):
    member = make_account(conn, clock, email="member@example.org", role="member", legacy=False)
    sign_in(web.client, cfg, conn, clock, member.user_id)
    web.client.get(f"/who/{member.user_id}", follow_redirects=False)
    page = web.client.get("/android/public/add")
    assert f'data-upload-user="{acct.user_id}"' in page.text
    assert f'data-upload-api="/android/public/uploads?person={acct.user_id}"' in page.text
    api = "/android/public/uploads"
    item = web.client.post(f"{api}?person={member.user_id}", json=payload(b"public")).json()
    assert conn.execute("SELECT user_id FROM android_uploads").fetchone()[0] == acct.user_id
    other = make_web(cfg, conn)
    sign_in(other.client, cfg, conn, clock, member.user_id)
    assert other.client.get(f"/android/uploads?person={member.user_id}").json()["uploads"] == []
    assert web.client.post(f"{api}/{item['id']}/cancel?person={acct.user_id}").status_code == 200


def test_fsync_allows_other_transfers(cfg, conn, clock, acct, monkeypatch):
    from threading import Event
    from contextlib import closing
    manager = uploads.Uploads(cfg)
    shelf = db.ensure_shelf(conn, acct.user_id, clock.iso())
    manager.create(conn, acct.user_id, shelf.id, payload(b"abc"), clock.iso())
    row = conn.execute("SELECT * FROM android_uploads").fetchone()
    started, release = Event(), Event()

    def save():
        with closing(store.connect(cfg.db)) as c:
            manager.part(c, row, 0, b"abc", hashlib.sha256(b"abc").hexdigest(), clock.iso())

    monkeypatch.setattr(uploads.os, "fsync", lambda fd: started.set() or release.wait(5))
    with ThreadPoolExecutor() as pool:
        future = pool.submit(save)
        try:
            assert started.wait(2)
            assert uploads.LOCK.acquire(timeout=0.5)
            uploads.LOCK.release()
            assert manager.pending(conn, acct.user_id, False, clock.iso())
        finally:
            release.set()
        future.result()
