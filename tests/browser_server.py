"""Use real loopback HTTP for browser redirects and service workers."""
import socket
import threading
from contextlib import asynccontextmanager, contextmanager
from dataclasses import replace
from types import SimpleNamespace

import uvicorn

from helpers import sign_in


@contextmanager
def browser_server(make_web, cfg, conn, clock, acct, *, middleware=None):
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        listener.listen()
        base = f"http://127.0.0.1:{listener.getsockname()[1]}"
        local_cfg = replace(cfg, public_base=base)
        web = make_web(local_cfg, conn)
        sign_in(web.client, local_cfg, conn, clock, acct.user_id)
        if middleware is not None:
            web.app.middleware("http")(middleware)

        ready = threading.Event()
        original_lifespan = web.app.router.lifespan_context

        @asynccontextmanager
        async def lifespan(app):
            async with original_lifespan(app):
                ready.set()
                yield

        web.app.router.lifespan_context = lifespan
        server = uvicorn.Server(uvicorn.Config(web.app, log_level="critical", access_log=False,
                                               timeout_graceful_shutdown=2))
        thread = threading.Thread(target=lambda: server.run(sockets=[listener]), daemon=True)
        thread.start()
        try:
            assert ready.wait(5)
            yield SimpleNamespace(base=base, web=web, cfg=local_cfg)
        finally:
            server.should_exit = True
            thread.join(5)
            assert not thread.is_alive()


def browser_context(browser, server, width=390):
    context = browser.new_context(viewport={"width": width, "height": 844})
    context.add_cookies([{"name": cookie.name, "value": cookie.value, "url": server.base}
                         for cookie in server.web.client.cookies.jar])
    return context
