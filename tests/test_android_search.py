from types import SimpleNamespace

from android_fakes import FakeHttp
from appshelf.android import apkpure, appgallery, discovery, fdroid_index, fourpda, github, net, rustore, sources

PKG = "com.example.app"


def setup_search(monkeypatch):
    src = sources.Sources(FakeHttp(), sleep=lambda s: None)
    app = fdroid_index.App(PKG, "Example", "https://github.com/example/android", 2, (
        fdroid_index.Build("2.0", 2, "app.apk", "a" * 64, "", ()),
        fdroid_index.Build("1.0", 1, "old.apk", "b" * 64, "", ())))
    src.fdroid_catalog = SimpleNamespace(search=lambda *a: [])
    src.fdroid_archive = SimpleNamespace(search=lambda *a: [app])
    src.izzy_catalog = SimpleNamespace(search=lambda *a: [])
    monkeypatch.setattr(rustore, "search", lambda *a: [])
    monkeypatch.setattr(rustore, "info", lambda *a: (_ for _ in ()).throw(net.StatusError("404", 404)))
    monkeypatch.setattr(discovery, "discover", lambda *a, **kw: [(PKG, "Example")])
    monkeypatch.setattr(appgallery, "info", lambda *a: (_ for _ in ()).throw(net.SourceError("AppGallery не нашёл")))
    monkeypatch.setattr(apkpure, "info", lambda *a: SimpleNamespace(name="Example", version_name="3.0", kind="xapk"))
    release = github.GithubApp("example/android", "android", "v2.1", "https://github.com/example/android/releases/download/v2/app.apk", "app.apk", "gh:1")
    monkeypatch.setattr(github, "info", lambda *a, **kw: release)
    return src


def test_search_archive_versions_upstream_github_and_xapk(monkeypatch):
    src = setup_search(monkeypatch)
    result = src.search_all("Example")
    assert not result.errors
    found = {o.source: o for o in result.options}
    assert found["fdroid_archive"].versions == (("2.0", PKG + "@2"), ("1.0", PKG + "@1"))
    assert found["github"].package == "" and found["github"].related_package == PKG
    assert len([o for o in result.options if o.source == "github"]) == 1
    assert "набором" in found["apkpure"].reason
    assert "подключите" in found["play"].reason


def test_partial_source_failure_keeps_other_results(monkeypatch):
    src = setup_search(monkeypatch)
    monkeypatch.setattr(rustore, "search", lambda *a: (_ for _ in ()).throw(net.FetchError("503")))
    result = src.search_all("Example")
    assert result.errors == ("RuStore: 503",)
    assert any(o.source == "fdroid_archive" for o in result.options)


def test_appgallery_card_id_resolves_before_package_search(monkeypatch):
    src = setup_search(monkeypatch)
    resolved, checked = [], []
    monkeypatch.setattr(appgallery, "package_of", lambda http, app_id: resolved.append(app_id) or PKG)

    def lookup(http, host, package):
        checked.append(package)
        return SimpleNamespace(name="Example", version_name="2.0")
    monkeypatch.setattr(appgallery, "info", lookup)
    url = "https://appgallery.huawei.com/app/C102312137"
    result = src.search_all(url)
    assert resolved == ["C102312137"] and checked == [PKG]
    assert any(o.source == "appgallery" and o.package == PKG for o in result.options)
    monkeypatch.setattr(appgallery, "package_of",
                        lambda *a: (_ for _ in ()).throw(net.SourceError("AppGallery не нашёл карточку")))
    result = src.search_all(url)
    assert not result.options and "AppGallery не нашёл карточку" in result.errors[0]


def test_izzy_search_keeps_repository_and_version_choices(monkeypatch):
    src = setup_search(monkeypatch)
    src.izzy_catalog = src.fdroid_archive
    result = src.search_all("https://apt.izzysoft.de/fdroid/index/apk/" + PKG)
    option = next(o for o in result.options if o.source == "izzy")
    assert not result.errors and option.package == PKG
    assert option.versions == (("2.0", PKG + "@2"), ("1.0", PKG + "@1"))


def test_exact_package_and_play_account_are_used(monkeypatch):
    src = setup_search(monkeypatch)
    account = SimpleNamespace(id=7)
    src.play = SimpleNamespace(client=lambda a: SimpleNamespace(details=lambda p: SimpleNamespace(
        name="Example", version_name="3.1", paid=True, owned=False)))
    result = src.search_all("https://f-droid.org/app/" + PKG, accounts=[account])
    play = next(o for o in result.options if o.source == "play")
    assert play.account == 7 and "не куплено" in play.reason


def test_owned_play_app_has_no_add_button_on_public_search(monkeypatch):
    """Купленное сервер на публичную полку не пустит (fetch._own_shelf): кнопки «Добавить» нет, причина видна."""
    src = setup_search(monkeypatch)
    account = SimpleNamespace(id=7)
    src.play = SimpleNamespace(client=lambda a: SimpleNamespace(details=lambda p: SimpleNamespace(
        name="Example", version_name="3.1", paid=True, owned=True)))
    def play_reason(**scope):
        result = src.search_all(PKG, accounts=[account], **scope)
        return next(o for o in result.options if o.source == "play").reason
    assert play_reason(user_id=1) == ""
    assert play_reason() == "купленное — только на личную полку"


def test_search_deadline_preserves_results(monkeypatch):
    src = setup_search(monkeypatch)
    now = [0.0]
    src.clock = lambda: now[0]

    def slow_search(*args):
        now[0] = 100.0
        return []

    monkeypatch.setattr(rustore, "search", slow_search)
    result = src.search_all("Example")
    assert any(o.source == "fdroid_archive" for o in result.options)
    assert any("слишком долго" in e for e in result.errors)


def test_timeout_keeps_the_domain_for_network_exceptions(monkeypatch):
    src = setup_search(monkeypatch)
    monkeypatch.setattr(apkpure, "info", lambda *a: (_ for _ in ()).throw(
        net.FetchError("api.pureapk.com: TimeoutError: timed out")))
    result = src.search_all("Example")
    assert any("api.pureapk.com" in e and "вовремя" in e for e in result.errors)


def test_search_does_not_start_request_after_pause_exhausts_budget(monkeypatch):
    src = setup_search(monkeypatch)
    now, requested = [0.0], []
    src.clock = lambda: now[0]
    src.sleep = lambda seconds: now.__setitem__(0, now[0] + seconds)
    monkeypatch.setattr(rustore, "search", lambda *args: requested.append(True) or [])
    updates = src.search_events("Example")
    now[0] = src._last = 89.5
    result = list(updates)[-1].result
    assert requested == []
    assert any("слишком долго" in error for error in result.errors)


def test_single_apk_does_not_query_github(monkeypatch):
    src = setup_search(monkeypatch)
    monkeypatch.setattr(apkpure, "info", lambda *a: SimpleNamespace(name="Example", version_name="3.0", kind="apk"))

    def forbidden(*args, **kwargs):
        raise AssertionError("single APK must not trigger GitHub lookups")

    monkeypatch.setattr(github, "info", forbidden)
    src.search_all("Example")


def test_status_and_partial_results_arrive_before_later_source_calls(monkeypatch):
    src = setup_search(monkeypatch)
    called = []
    monkeypatch.setattr(rustore, "search", lambda *a: called.append("rustore") or [])
    updates = src.search_events("Example")
    first = next(updates)
    assert (first.kind, first.source, first.state) == ("status", "rustore", "running") and not called
    assert next(updates).state == "done" and called == ["rustore"]
    assert next(updates).kind == "results"


def test_github_release_is_cached_between_searches(monkeypatch):
    src = setup_search(monkeypatch)
    now, calls = [0.0], []
    src.clock = lambda: now[0]
    release = github.GithubApp("example/android", "Example", "2", "https://github.com/example/android/releases/download/2/app.apk", "app.apk", "mark")
    monkeypatch.setattr(github, "info", lambda *a, **kw: calls.append(a[1]) or release)
    assert src.github_app("example/android") == release
    assert src.github_app("example/android") == release and calls == ["example/android"]
    now[0] = 901
    src.github_app("example/other")
    assert ("github", "example/android") not in src._github_cache
    assert src.github_app("EXAMPLE/OTHER") == release and len(calls) == 2
    src.github_app("example/android")
    assert len(calls) == 3


def test_known_split_still_checks_author_when_apkpure_is_unavailable(monkeypatch):
    src = setup_search(monkeypatch)
    monkeypatch.setattr(apkpure, "info", lambda *a: (_ for _ in ()).throw(net.FetchError("api.pureapk.com: timed out")))
    result = src.search_all(PKG, split_packages=(PKG,))
    assert any(o.source == "github" and o.related_package == PKG for o in result.options)


def test_personal_search_streams_fourpda_topics_before_slow_catalogs(monkeypatch):
    src = setup_search(monkeypatch)
    seen = []
    topic = fourpda.Link("Example", fourpda.FORUM + "?showtopic=123")
    session = fourpda.Session("Mine", "Browser", {"member_id": "1", "pass_hash": "private"})
    src.fourpda = SimpleNamespace(load=lambda uid: seen.append(uid) or session, http=FakeHttp())
    monkeypatch.setattr(fourpda.Client, "search", lambda self, q: seen.append(q) or [topic])
    updates = src.search_events("Example", user_id=7)
    while (update := next(updates)).source != "fourpda":
        pass
    assert update.state == "running" and not seen
    assert next(updates).state == "done" and seen == [7, "Example"]
    result = next(updates).result
    assert [(o.source, o.ref, o.package) for o in result.options] == [("fourpda", topic.url, "")]
    assert any(o.source == "fdroid_archive" for o in list(updates)[-1].result.options)


def test_fourpda_missing_expired_and_public_connections_do_not_break_other_sources(monkeypatch):
    src = setup_search(monkeypatch)
    seen = []
    src.fourpda = SimpleNamespace(load=lambda uid: seen.append(uid), http=FakeHttp())
    public = list(src.search_events("Example"))
    assert not seen and not any(u.source == "fourpda" for u in public)
    missing = list(src.search_events("Example", user_id=8))
    assert any(u.source == "fourpda" and u.state == "skipped" for u in missing)
    assert not missing[-1].result.errors
    src.fourpda.load = lambda uid: (_ for _ in ()).throw(fourpda.AuthError(fourpda.EXPIRED))
    expired = list(src.search_events("Example", user_id=8))
    assert any(u.source == "fourpda" and u.state == "error" for u in expired)
    assert any(o.source == "fdroid_archive" for o in expired[-1].result.options)


def test_direct_fourpda_topic_only_queries_personal_forum(monkeypatch):
    src = setup_search(monkeypatch)
    topic = fourpda.FORUM + "?showtopic=123&view=findpost&p=456"
    src.fourpda = SimpleNamespace(load=lambda uid: object(), http=FakeHttp())
    seen = []
    monkeypatch.setattr(fourpda.Client, "search", lambda self, q: seen.append(q) or [fourpda.Link("Example", q)])
    result = src.search_all(topic, user_id=7)
    assert seen == [topic] and [(o.source, o.ref) for o in result.options] == [("fourpda", topic)]
    assert not src.http.calls


def test_cancel_before_request_and_ignore_stale_flag_on_failure(monkeypatch):
    from threading import Event
    src = setup_search(monkeypatch)
    calls, cancel = [], Event()
    monkeypatch.setattr(rustore, "search", lambda *a: calls.append(True))
    stream = src.search_events("Example", only="rustore", cancel=cancel)
    assert next(stream).state == "running"
    cancel.set()
    assert not list(stream) and not calls
    src.fdroid_catalog.stale = True
    src.fdroid_catalog.search = lambda *a: (_ for _ in ()).throw(net.SourceError("invalid signature"))
    result = list(src.search_events("Example", only="fdroid"))[-1].result
    assert "invalid signature" in result.errors[0]


def test_search_bounds_play_and_forum_without_changing_shared_clients(monkeypatch):
    from appshelf.android import search
    src = setup_search(monkeypatch)
    src.clock = lambda: 10
    http = net.Http(timeout=60, clock=lambda: 42)
    src.fourpda = SimpleNamespace(http=http)
    src.play = SimpleNamespace(client=lambda account: SimpleNamespace(http=http))

    def capture(bounded, *args, **kwargs):
        for request in [bounded.search_http(src.fourpda.http), bounded._play(SimpleNamespace()).http]:
            assert request.timeout == 10 and request.deadline == 132
        return iter(())

    monkeypatch.setattr(search, "events", capture)
    list(src.search_events("Example"))
    assert http.timeout == 60 and http.deadline is None
