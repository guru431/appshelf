"""Black-box compatibility checks across the Python/Rust source boundary."""
import gzip
import hashlib
import json

import pytest

from appshelf._native import core
from appshelf.android import fdroid_index as index, fourpda, github, links, net, pb, play

pytestmark = pytest.mark.skipif(core is None, reason="requires the AppShelf Rust extension")


def test_play_checkin_and_noncanonical_wire_match(monkeypatch):
    class Http:
        def request(self, *args, body, **kwargs):
            self.request_body = body
            return 200, {}, pb.encode([(7, 2**64 - 1), (12, "ok")])

    def sample():
        http = Http()
        device = play._checkin(http, 1800000000)
        data = pb.encode([(1, [(1, 2**64 - 1), (1, "π")]), (2, False), (9, None)])
        noncanonical = b"\x08" + b"\xff" * 9 + b"\x7f"
        return device, http.request_body, data, pb.path(data, 1, 1), pb.decode(noncanonical)

    native = sample()
    monkeypatch.setattr(pb, "core", None)
    monkeypatch.setattr(play, "core", None)
    assert native == sample()


def test_v2_signed_gzip_and_cache_interoperate(monkeypatch, tmp_path):
    digest = "a" * 64
    package = "org.example.client"
    metadata = {"name": {"de": "App", "ru": "Полка"}, "preferredSigner": digest}
    version = {"file": {"name": "/app.apk", "sha256": digest}, "whatsNew": {"ru": "Текст"},
               "manifest": {"signer": {"sha256": [digest]}, "versionName": "v", "versionCode": "4"}}
    versions = {"beta": {"releaseChannels": ["beta"]}, "v": version,
                "bad": {**version, "file": {"name": "/../bad.apk", "sha256": digest}}}
    raw = json.dumps({"packages": {package: {"metadata": metadata, "versions": versions}}}).encode()
    packed = gzip.compress(raw, mtime=0)
    args = (hashlib.sha256(raw).hexdigest(), index.App, index.Build)
    native = core.src_fd_verified(packed, True, len(raw), len(raw), *args)
    with pytest.raises(ValueError, match="SHA-256"):
        core.src_fd_verified(packed, True, len(raw) - 2, len(raw), *args)
    with pytest.raises(ValueError, match="повреждён"):
        core.src_fd_verified(packed[:-1], True, len(raw), len(raw), *args)
    now = 1800000000
    catalog = index.Catalog(None, cache_dir=tmp_path, wall_clock=lambda: now, clock=lambda: 0)
    catalog._save_cache(native, now * 1000, now)
    with monkeypatch.context() as py:
        py.setattr(index, "core", None)
        assert native == index.parse_v2(raw)
        catalog._load_cache()
        assert native == catalog._apps
        catalog._save_cache(native, now * 1000, now)
    catalog._apps = None
    catalog._load_cache()
    assert native == catalog._apps


def test_public_and_private_references_and_redirects(monkeypatch):
    def sample():
        refs = ["https://github.com/acme/mobile/releases/latest", "https://play.google.com/store/apps/details?id=&id=org.app",
                "https://f-droid.org/archive/a.b_3.apk", "https://appgallery.huawei.com/#/app/C123456"]
        files = ["https://4pda.to/forum/dl/post/42/пример+(2).apk", "https://4pda.to/forum/dl/post/10/A.APK"]
        for path in ["/x/%2e./a.apk", "/x/%255C/a.apk", "/x/%252f/a.apk"]:
            assert not net.safe_project_path(path)
        with pytest.raises(net.SourceError):
            fourpda.file_url("https://4pda.to/forum/dl/post/42/app.apk?dlsess=temporary")
        return [links.parse(r) for r in refs], [fourpda.file_url(f) for f in files]

    headers = {"aUtHoRiZaTiOn": "omitted", "COOKIE": "omitted", "Accept": "text/html"}
    assert core.src_redirect(("a.example", 443), ("a.example", 444), 303, "POST", headers) == ({"Accept": "text/html"}, True)
    native = sample()
    for module in (github, links, net, index, fourpda):
        monkeypatch.setattr(module, "core", None)
    assert native == sample()


def test_browser_input_and_session_limits():
    assert core.src_browser_input("scroll", {"delta": "-800"}) == ("", -700)
    assert core.src_browser_input("key", {"key": "Shift+Tab"}) == ("Shift+Tab", 0)
    size = {"width": 390, "height": 800}
    visual = {"left": 30, "top": 4, "width": 980, "height": 1600, "dpr": 2}
    assert core.src_browser_click(390, 800, size, visual) == (520.0, 804.0)
    assert core.src_browser_click(float("nan"), 800, size, visual) is None
    assert not core.src_browser_route("https", "4pda.to", 443, "websocket")
    assert core.src_forum_cookies([{"domain": "other.example", "name": "member_id", "value": "1"}]) is None
    assert core.src_forum_cookies([{"domain": ".4pda.to", "name": "member_id", "value": "1"}]) == {"member_id": "1"}


def test_v2_bad_shapes_cannot_produce_a_partial_catalog(monkeypatch):
    digest = "d" * 64
    version = {"file": {"name": "/app.apk", "sha256": digest},
               "manifest": {"signer": {"sha256": [digest]}, "versionName": "v", "versionCode": 12}}
    for bad in [{"metadata": {"name": []}},
                {"metadata": {}, "versions": {"v": {**version, "manifest": None}}},
                {"metadata": {}, "versions": {"v": {**version, "manifest": {**version["manifest"], "signer": None}}}}]:
        raw = json.dumps({"packages": {"a.b": {"metadata": {}}, "x.y": bad}}).encode()
        for engine in (None, core):
            monkeypatch.setattr(index, "core", engine)
            with pytest.raises(net.SourceError, match="неизвестном формате"):
                index.parse_v2(raw)


def test_web_jobs_do_not_disclose_a_direct_link_or_retarget_a_store_page(monkeypatch):
    from appshelf.web import android
    job = {"id": 12, "kind": "add", "status": "error", "error": "https://example.org/private.apk",
           "payload": json.dumps({"source": "link", "ref": "https://example.org/private.apk"})}
    private = android._job_view(job, edit=False)
    assert private["query"] == "" and "private.apk" not in repr(private)
    assert android._job_view(job)["query"] == job["error"]
    monkeypatch.setattr(android, "core", None)
    assert private == android._job_view(job, edit=False)
    with pytest.raises(ValueError, match="На странице"):
        core.src_change("fdroid_archive", "other.app@3", "https://f-droid.org/archive/other.app_3.apk",
                        "org.app", "")
    assert core.src_public_selection("s", "s", {"a"}, [("a", "cert")], "cert") == ""
    assert core.src_public_selection("s", "stale", {"a"}, [("a", "cert")], "cert")
    assert core.src_public_selection("s", "s", {"a", "b"}, [("a", "bad"), ("b", "bad")], "cert")
