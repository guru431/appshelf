"""Actual AOSP verifier contract, separate from synthetic pipeline fixtures.

Set APPSHELF_APKSIGNER in the environment or local .env, or install apksigner on PATH.
"""

import shutil
import struct
import zipfile
from pathlib import Path
from types import SimpleNamespace

import pytest

from appshelf import apk
from appshelf.android import db, fetch
from test_live import deploy_env


@pytest.fixture(scope="module", autouse=True)
def configured_apksigner():
    with pytest.MonkeyPatch.context() as patch:
        if executable := deploy_env().get("APPSHELF_APKSIGNER"):
            patch.setenv("APPSHELF_APKSIGNER", executable)
        yield


@pytest.mark.integration
@pytest.mark.timeout(120)
def test_resumable_chunks_preserve_real_signature_and_reject_tampering(web, conn, tmp_path):
    from test_web_android import work
    from test_uploads import payload, post_part
    raw = (DATA / "v2-5.apk").read_bytes()
    item = web.client.post("/android/uploads", json=payload(raw)).json()
    endpoint = "/android/uploads/" + item["id"]
    assert post_part(web.client, endpoint, 1, 0, raw).status_code == 200
    assert web.client.post(endpoint + "/finish").status_code == 200
    work(web, conn)
    current = conn.execute("SELECT * FROM android_versions WHERE role='current'").fetchone()
    assert current["signature_verified"] == 1 and current["signer"] == OLD
    candidate = tmp_path / "bad.apk"
    shutil.copyfile(DATA / "v2-6.apk", candidate)
    damaged(candidate, "v2")
    raw = candidate.read_bytes()
    item = web.client.post("/android/uploads", json=payload(raw, client_id="b"*32)).json()
    endpoint = "/android/uploads/" + item["id"]
    assert post_part(web.client, endpoint, 1, 0, raw).status_code == 200
    assert web.client.post(endpoint + "/finish").status_code == 200
    work(web, conn)
    assert conn.execute("SELECT COUNT(*) FROM android_versions").fetchone()[0] == 1
    assert conn.execute("SELECT status FROM android_jobs ORDER BY id DESC LIMIT 1").fetchone()[0] == "error"

DATA = Path(__file__).parent / "data" / "apk-signatures"
OLD = "6cb0d638923096bfd175cfa91e16404980f5f706eb8dfde5ba37e5528040f186"
NEW = "e08de9a9f6987978aafa11b24c4276f7146e72c29306bf16dd99bebbbe561d65"
PACKAGE = "ru.example.app"


def damaged(path: Path, scheme: str) -> None:
    if scheme == "v1":
        with zipfile.ZipFile(path) as z:
            entries = [(entry, z.read(entry)) for entry in z.infolist()]
        with zipfile.ZipFile(path, "w") as z:
            for entry, contents in entries:
                z.writestr(entry, b"changed-dex" if entry.filename == "classes.dex" else contents)
    else:
        raw = bytearray(path.read_bytes())
        with zipfile.ZipFile(path) as z:
            start = z.getinfo("classes.dex").header_offset
        name_len, extra_len = struct.unpack_from("<HH", raw, start + 26)
        raw[start + 30 + name_len + extra_len] ^= 1
        path.write_bytes(raw)


@pytest.mark.integration
@pytest.mark.timeout(120)
@pytest.mark.parametrize("scheme", ["v1", "v2", "v3"])
def test_real_signatures_and_tamper_preserve_working_version(ctx, cfg, conn, clock, tmp_path, scheme, acct):
    shelf = db.ensure_shelf(conn, 1, clock.iso())
    good = tmp_path / "good.apk"
    shutil.copyfile(DATA / f"{scheme}-5.apk", good)
    args = dict(source="upload", source_ref="", expected_package=None, expected_signer="", name_hint="", icon=None)
    assert apk.verify_apk(good) == OLD
    assert fetch.store_apk(ctx.env, conn, shelf, good, **args) == (PACKAGE, "updated")
    current = dict(db.current_version(conn, shelf.id, PACKAGE))
    assert current["signature_verified"] == 1
    candidate = tmp_path / "bad.apk"
    shutil.copyfile(DATA / f"{scheme}-6.apk", candidate)
    damaged(candidate, scheme)
    # The former certificate-only check accepts this same signer although the content was changed.
    assert apk.read_apk(candidate).signer == OLD
    with pytest.raises(apk.ApkError, match="криптографическая"):
        fetch.store_apk(ctx.env, conn, shelf, candidate, **args)
    assert dict(db.current_version(conn, shelf.id, PACKAGE)) == current
    assert len(list((cfg.archive / shelf.shelf).iterdir())) == 1


@pytest.mark.integration
@pytest.mark.timeout(120)
def test_manual_old_build_is_verified_and_preserves_latest(web, cfg, conn, clock, tmp_path):
    from test_web_android import work
    env = web.app.state.w.env
    shelf = db.ensure_shelf(conn, 1, clock.iso())
    args = dict(source="upload", source_ref="", expected_package=None, expected_signer="", name_hint="", icon=None,
                allow_older=True)
    candidate = tmp_path / "candidate.apk"
    shutil.copyfile(DATA / "v2-6.apk", candidate)
    assert fetch.store_apk(env, conn, shelf, candidate, **args) == (PACKAGE, "updated")
    current = dict(db.current_version(conn, shelf.id, PACKAGE))
    shutil.copyfile(DATA / "v2-5.apk", candidate)
    assert fetch.store_apk(env, conn, shelf, candidate, **args) == (PACKAGE, "saved")
    assert [v["version_code"] for v in db.list_apps(conn, shelf.id)[0].versions] == [6, 5]
    endpoint = "/android/public/add/from-shelf"
    preview = web.client.get(endpoint, params={"package": PACKAGE})
    assert preview.status_code == 200
    plan = preview.context["plan"]
    selected = [row["v"]["sha256"] for row in plan["rows"] if row["add"]]
    response = web.client.post(endpoint, data={"package": PACKAGE, "snapshot": plan["snapshot"], "digest": selected},
                               follow_redirects=False)
    assert response.status_code == 303
    work(web, conn)
    public = db.public_shelf(conn)
    copies = db.list_apps(conn, public.id)[0].versions
    assert [v["version_code"] for v in copies] == [6, 5]
    for version in copies:
        copied = fetch.shelf_root(cfg, public) / version["dir"] / fetch.apk_name(PACKAGE, version["version_name"])
        assert version["signature_verified"] and apk.verify_apk(copied) == OLD
    shutil.copyfile(DATA / "v2-5.apk", candidate)
    damaged(candidate, "v2")
    with pytest.raises(apk.ApkError, match="криптографическая"):
        fetch.store_apk(env, conn, shelf, candidate, **args)
    assert dict(db.current_version(conn, shelf.id, PACKAGE)) == current
    assert len(list((cfg.archive / shelf.shelf).iterdir())) == 2


@pytest.mark.integration
@pytest.mark.timeout(120)
def test_verified_rotation_is_manual_pending_with_android_9_compatibility(ctx, cfg, conn, clock, tmp_path, acct):
    shelf = db.ensure_shelf(conn, 1, clock.iso())
    old, rotated = tmp_path / "old.apk", tmp_path / "rotated.apk"
    shutil.copyfile(DATA / "v3-5.apk", old)
    shutil.copyfile(DATA / "v3-rotated-6.apk", rotated)
    args = dict(source="upload", source_ref="", expected_package=None, expected_signer="", name_hint="", icon=None)
    fetch.store_apk(ctx.env, conn, shelf, old, **args)
    assert apk.verify_apk(rotated) == NEW
    assert apk.verified_rotation(rotated, OLD, NEW) == 28
    assert apk.verified_rotation(rotated, "f" * 64, NEW) == 0
    assert apk.verified_rotation(DATA / "v3-6.apk", OLD, NEW) == 0
    assert fetch.store_apk(ctx.env, conn, shelf, rotated, **args) == (PACKAGE, "pending")
    view = db.list_apps(conn, shelf.id)[0]
    assert view.current["signer"] == OLD
    assert view.pending["signer"] == NEW
    assert view.pending["rotation_min_sdk"] == 28
    assert view.pending["signature_verified"] == 1


@pytest.mark.integration
@pytest.mark.timeout(120)
def test_corrupted_rotation_proof_never_establishes_trust(tmp_path):
    path = tmp_path / "corrupt-lineage.apk"
    raw = bytearray((DATA / "v3-rotated-6.apk").read_bytes())
    with (DATA / "v3-5.apk").open("rb") as f:
        old_cert = apk._block_cert(f)
    start = raw.index(old_cert)
    raw[start + len(old_cert) - 1] ^= 1
    path.write_bytes(raw)
    assert apk.verified_rotation(path, OLD, NEW) == 0
    with pytest.raises(apk.ApkError, match="криптографическая"):
        apk.verify_apk(path)


def test_missing_verifier_and_timeout_fail_closed(tmp_path, monkeypatch):
    monkeypatch.delenv("APPSHELF_APKSIGNER", raising=False)
    monkeypatch.setattr(shutil, "which", lambda _: None)
    with pytest.raises(apk.ApkError, match="установите apksigner"):
        apk.verify_apk(DATA / "v2-5.apk")
    monkeypatch.setenv("APPSHELF_APKSIGNER", "apksigner")
    import subprocess

    def timeout(*args, **kw):
        raise subprocess.TimeoutExpired("apksigner", 120)

    monkeypatch.setattr(subprocess, "run", timeout)
    with pytest.raises(apk.ApkError, match="не удалось проверить"):
        apk.verify_apk(DATA / "v2-5.apk")


@pytest.mark.integration
@pytest.mark.timeout(120)
def test_v31_rotation_keeps_original_signer(tmp_path):
    """v3.1 (--rotation-min-sdk-version 33): до API 32 действует прежний ключ — им APK и встаёт на полку."""
    rotated = DATA / "v31-rotated-6.apk"
    assert apk.verify_apk(rotated) == OLD
    assert apk.verified_rotation(rotated, OLD, NEW) == 33
    assert apk.verified_rotation(rotated, "f" * 64, NEW) == 0


# Сохранённый вывод apksigner 0.9 (Build Tools) для v3-rotated-6.apk (v3.0) и v31-rotated-6.apk (v3.1), без SHA-1/MD5.
V30_VERIFY = f"""Signer #1 certificate DN: CN=Appshelf Test Fixture
Signer #1 certificate SHA-256 digest: {NEW}
"""
V31_VERIFY = f"""Signer (minSdkVersion=33, maxSdkVersion=2147483647) certificate DN: CN=Appshelf Test Fixture
Signer (minSdkVersion=33, maxSdkVersion=2147483647) certificate SHA-256 digest: {NEW}
Signer (minSdkVersion=24, maxSdkVersion=32) certificate DN: CN=Appshelf Test Fixture
Signer (minSdkVersion=24, maxSdkVersion=32) certificate SHA-256 digest: {OLD}
"""
V31_VERIFY_28 = f"""Signer #1 certificate DN: CN=Appshelf Test Fixture
Signer #1 certificate SHA-256 digest: {OLD}
"""
LINEAGE = f"""Signer #1 in lineage certificate DN: CN=Appshelf Test Fixture
Signer #1 in lineage certificate SHA-256 digest: {OLD}
Has installed data capability: true
Signer #2 in lineage certificate DN: CN=Appshelf Test Fixture
Signer #2 in lineage certificate SHA-256 digest: {NEW}
Has installed data capability: true
"""


def fake_apksigner(monkeypatch, verify: str, per_sdk: dict[str, str]):
    import subprocess
    monkeypatch.setenv("APPSHELF_APKSIGNER", "apksigner")

    def run(args, **kw):
        if "lineage" in args:
            out = LINEAGE
        elif "--min-sdk-version" in args:
            out = per_sdk[args[args.index("--min-sdk-version") + 1]]
        else:
            out = verify
        return SimpleNamespace(returncode=0, stdout=out)

    monkeypatch.setattr(subprocess, "run", run)


@pytest.mark.parametrize("verify, per_sdk, signer, rotation", [
    (V30_VERIFY, {"28": V30_VERIFY, "33": V30_VERIFY}, NEW, 28),
    (V31_VERIFY, {"28": V31_VERIFY_28, "33": V31_VERIFY}, OLD, 33),
], ids=["v3.0", "v3.1"])
def test_rotation_output_formats(monkeypatch, verify, per_sdk, signer, rotation):
    fake_apksigner(monkeypatch, verify, per_sdk)
    path = DATA / "v3-rotated-6.apk"
    assert apk.verify_apk(path) == signer
    assert apk.verified_rotation(path, OLD, NEW) == rotation


def test_v31_two_signers_for_one_range_refused(monkeypatch):
    twice = V31_VERIFY.replace("minSdkVersion=33, maxSdkVersion=2147483647", "minSdkVersion=24, maxSdkVersion=32")
    fake_apksigner(monkeypatch, twice, {})
    with pytest.raises(apk.ApkError, match="ровно одного"):
        apk.verify_apk(DATA / "v3-rotated-6.apk")


def test_multiple_verified_signers_are_not_reduced_to_first(tmp_path, monkeypatch):
    import subprocess
    monkeypatch.setenv("APPSHELF_APKSIGNER", "apksigner")
    monkeypatch.setattr(subprocess, "run", lambda *a, **kw: SimpleNamespace(returncode=0, stdout=
        f"Signer #1 certificate SHA-256 digest: {OLD}\nSigner #2 certificate SHA-256 digest: {NEW}\n"))
    with pytest.raises(apk.ApkError, match="ровно одного"):
        apk.verify_apk(DATA / "v2-5.apk")
