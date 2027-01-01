import os
import shutil
import sqlite3
import tempfile
from contextlib import ExitStack
from functools import cached_property
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.routing import APIRoute
from starlette.routing import BaseRoute, Match, compile_path, get_route_path
from starlette.testclient import TestClient

from appshelf import apk, jobs, nightly, removed, store
from appshelf.config import GB, Config
from appshelf.web.app import create_app
from appshelf.web.common import TEMPLATES
from android_fakes import FakeSources
from helpers import HOST, TOKEN, Clock, FakeTool, ShelfClient, owner, sign_in


def pytest_configure(config):
    if os.name == "nt":
        # Set the root before xdist allocates worker directories. Keep pytest's numbered runs.
        tmp = config.rootpath / ".work" / ".tmp"
        tmp.mkdir(parents=True, exist_ok=True)
        patch = pytest.MonkeyPatch()
        config.add_cleanup(patch.undo)
        for name in ("TEMP", "TMP", "TMPDIR"):
            patch.setenv(name, str(tmp))
        patch.setattr(tempfile, "tempdir", str(tmp))  # capture may have cached the system directory


@pytest.fixture(autouse=True)
def temporary_sqlite_sync(request, monkeypatch, tmp_path_factory):
    """Keep real files/transactions, without flushing every WAL commit to disk.

    Only disposable pytest databases use NORMAL; integration keeps production settings.
    These tests check commit/rollback and reopen, not durability across a power loss.
    """
    if request.node.get_closest_marker("integration"):
        return
    root, connect = tmp_path_factory.getbasetemp(), sqlite3.connect

    def temporary_connect(database, *args, **kwargs):
        c = connect(database, *args, **kwargs)
        if isinstance(database, (str, Path)) and Path(database).is_relative_to(root):
            c.execute("PRAGMA synchronous=NORMAL")
        return c

    monkeypatch.setattr(sqlite3, "connect", temporary_connect)


@pytest.fixture(autouse=True)
def synthetic_apk_verifier(request, monkeypatch):
    """Only immutable hashes from make_apk use a fake. Real crypto tests opt out by module."""
    if request.module.__name__ == "test_apk_verification":
        return
    import hashlib
    from apk_factory import SYNTHETIC_SIGNATURES

    def verify(path):
        digest = hashlib.sha256(path.read_bytes()).hexdigest()
        if digest not in SYNTHETIC_SIGNATURES:
            raise apk.ApkError("криптографическая проверка APK не пройдена")
        return SYNTHETIC_SIGNATURES[digest]

    monkeypatch.setattr(apk, "verify_signature", lambda path: apk.Signature(verify(path)))
    monkeypatch.setattr(apk, "verified_rotation", lambda path, old_signer, new_signer: 0)


@pytest.fixture(autouse=True)
def synthetic_fdroid_index_verifier(monkeypatch):
    import io
    import zipfile
    from appshelf.android import fdroid_index

    real_verify = fdroid_index.verify

    def verify(raw, signer=None, **kwargs):
        try:
            with zipfile.ZipFile(io.BytesIO(raw)) as z:
                if z.comment == b"appshelf-test-index":
                    return
        except zipfile.BadZipFile:
            pass
        return real_verify(raw, signer, **kwargs)

    monkeypatch.setattr(fdroid_index, "verify", verify)
    monkeypatch.setattr(fdroid_index, "wall_time", lambda: 1800000000.0, raising=False)


@pytest.fixture(autouse=True)
def empty_removed_catalog(request, monkeypatch):
    """Настоящий справочник (~480 id) — только в test_removed; остальным он бы добавлял вызовы ipatool."""
    if request.module.__name__ != "test_removed":
        monkeypatch.setattr(removed, "load", lambda: [])


@pytest.fixture(autouse=True)
def no_nightly_integrity(monkeypatch):
    """Сводка appshelf check в итоге ночи — только в своих тестах (test_nightly возвращает настоящую): полки
    остальных — заготовки без файлов, а их итоги и письма сверяются целиком."""
    monkeypatch.setattr(nightly, "_integrity", lambda env, c: "")


@pytest.fixture
def cfg(tmp_path) -> Config:
    """Архив — отдельно от data_dir, как на сервере с архивом на шаре; каталог архива уже есть."""
    (tmp_path / "share" / "pub").mkdir(parents=True)
    return Config(data_dir=tmp_path / "data", pub_token=TOKEN, public_base="https://apps.example",
                  ipatool_bin=tmp_path / "no-ipatool", ipatool_home=tmp_path / "home",
                  ipatool_proxy="", mail_to="owner@example", pub_dir=tmp_path / "share" / "pub")


@pytest.fixture
def conn(cfg, request):
    if request.node.get_closest_marker("integration") is None and not cfg.db.exists():
        cfg.db.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(request.getfixturevalue("empty_db_template"), cfg.db)
    c = store.connect(cfg.db)
    yield c
    c.close()


@pytest.fixture(scope="session")
def empty_db_template(tmp_path_factory):
    """Each fast test opens its own DB. The worker initializes the common empty schema once."""
    path = tmp_path_factory.getbasetemp() / "empty.sqlite"
    # Closing the only connection checkpoints the schema into the file before it is copied.
    # Keep WAL mode so each copy can open without switching journal modes again.
    store.connect(path).close()
    return path


@pytest.fixture
def clock() -> Clock:
    return Clock()


@pytest.fixture
def acct(conn, clock):
    """Владелец и его Apple ID №1 (legacy_pub: каталог архива — <TOKEN>)."""
    return owner(conn, clock)


@pytest.fixture
def ctx(cfg, clock):
    """Env с подменами: ipatool на каждый Apple ID (tools[id]; tool — у Apple ID №1), письма (только темы),
    свободное место, источники APK (sources — FakeSources)."""
    tools, sent, free, sources = {}, [], {"bytes": 50 * GB}, FakeSources()
    env = jobs.Env(cfg, lambda acct: tools.setdefault(acct.id, FakeTool()), now=clock.iso,
                   send=lambda subject, body, to: sent.append(subject), disk_free=lambda path: free["bytes"],
                   sources=sources)
    return SimpleNamespace(env=env, tools=tools, sent=sent, free=free, tool=tools.setdefault(1, FakeTool()),
                           sources=sources)


class DeferredRoute(BaseRoute):
    """Build FastAPI's dependency graph and form models only for paths exercised by this client."""

    def __init__(self, path, endpoint, **options):
        self.path, self.endpoint, self.options = path, endpoint, options
        self.path_regex, self.path_format, _ = compile_path(path)

    @cached_property
    def route(self):
        return APIRoute(self.path, self.endpoint, **self.options)

    def matches(self, scope):
        if scope["type"] != "http" or not self.path_regex.match(get_route_path(scope)):
            return Match.NONE, {}
        return self.route.matches(scope)

    async def handle(self, scope, receive, send):
        await self.route.handle(scope, receive, send)

    def url_path_for(self, name, /, **path_params):
        return self.route.url_path_for(name, **path_params)


@pytest.fixture
def make_web(clock, request, monkeypatch):
    """Приложение с подменами. tools[id] — ipatool Apple ID (HOME — accounts/<id>); queue — ipatool первых входов
    новых Apple ID по порядку (пусто — свежий FakeTool), выданные — в new_tools (у каждого .home и .mac);
    sent — (тема, текст); sources — источники APK (FakeSources); kw — прочие параметры create_app."""
    integration = request.node.get_closest_marker("integration")
    if not integration:
        # Fast tests render real templates from the checkout, which is static during a run.
        monkeypatch.setattr(TEMPLATES.env, "auto_reload", False)

        def fast_app(**kwargs):
            app = FastAPI(**kwargs)
            app.router.route_class = DeferredRoute
            return app

        monkeypatch.setattr("appshelf.web.app.FastAPI", fast_app)

    def make(cfg, conn, **kw):
        wb = SimpleNamespace(tools={}, queue=[], new_tools=[], sent=[], free={"bytes": 50 * GB},
                             sources=FakeSources())

        def new_tool(home, mac):
            t = wb.queue.pop(0) if wb.queue else FakeTool()
            t.home, t.mac = home, mac
            wb.new_tools.append(t)
            return t

        def tool(acct):
            return wb.tools.setdefault(acct.id, FakeTool(cfg.accounts_dir / str(acct.id)))

        wb.app = create_app(cfg, tool, new_tool=new_tool,
                            now=clock.iso, clock=clock.monotonic,
                            send=lambda subject, body, to: wb.sent.append((subject, body)),
                            disk_free=lambda path: wb.free["bytes"], start_worker=False, sources=wb.sources, **kw)
        wb.client = ShelfClient(wb.app, base_url=f"https://{HOST}")
        clients.callback(wb.client.close)
        # Browser tests start the app's lifespan in their own HTTP server.
        if not integration:
            clients.enter_context(wb.client)

        def new_browser():
            # Another cookie jar on the same running server, with its existing lifespan.
            client = ShelfClient(wb.app, base_url=wb.client.base_url)
            client.portal = wb.client.portal
            clients.callback(client.close)
            return client

        wb.new_browser = new_browser
        return wb
    with ExitStack() as clients:
        yield make


@pytest.fixture
def web(make_web, cfg, conn, clock, acct):
    """Владелец вошёл: cookie человека 1, активная полка — Apple ID №1; web.tool — его ipatool."""
    wb = make_web(cfg, conn)
    sign_in(wb.client, cfg, conn, clock, acct.user_id)
    wb.tool = wb.tools.setdefault(acct.id, FakeTool(cfg.accounts_dir / str(acct.id)))
    return wb
