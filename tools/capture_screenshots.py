"""Capture the real AppShelf pages with an isolated, offline demo library."""
import argparse
import sys
from contextlib import closing
from hashlib import sha256
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch
from urllib.parse import urlsplit

import resvg_py
from playwright.sync_api import sync_playwright
from starlette.testclient import TestClient

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT), str(ROOT / "tests")]

from android_fakes import FakeSources
from helpers import HOST, TOKEN, Clock, FakeTool, make_account, sign_in
from integration_preflight import chromium_executable

from appshelf import removed, store
from appshelf.android import db, fetch, pin
from appshelf.android.search import Option, Results, Update
from appshelf.config import GB, Config
from appshelf.web import pwa
from appshelf.web.app import create_app

SITE = f"https://{HOST}"
MIB = 1024 ** 2
APPS = [
    ("Atlas Trails", "atlas", ("3.7.2", "3.8.0"), 48, "fdroid"),
    ("Bloom", "bloom", ("1.6.1",), 23, "rustore"),
    ("Drift Radio", "drift", ("5.2", "5.3"), 36, "fdroid"),
    ("Luma Notes", "luma", ("2.4.3",), 19, "rustore"),
]
REMOVED = [{"id": 810000000 + i, "name": name} for i, name in enumerate(
    ["Bloom", "Coastline", "Ember Wallet", "Harbor Guide", "Skyline Pay"])]


class DemoSources(FakeSources):
    def search_events(self, query, **kwargs):
        package = "org.example.coastline"
        results = []
        for source, version in (("rustore", "2.1"), ("fdroid", "2.0"), ("appgallery", "2.1")):
            results.append(Option(source, package, package, "Coastline", version))
            yield Update("status", source, "done", "найдено")
        yield Update("done", result=Results(tuple(results), ()))


def icon(slug):
    """Original sample app icons, served as archive data like the extracted PNGs."""
    start, end, glyph = {
        "atlas": ("32D4CD", "194DC7", '<circle cx="45" cy="18" r="6" fill="#ffe090"/>'
                  '<path d="M5 49 25 15 38 37 45 26 59 49Z" fill="white"/>'
                  '<path d="M17 49 26 34 35 49Z" fill="#3296cc"/>'),
        "bloom": ("FFB432", "E63475", ''.join(
            f'<ellipse cx="32" cy="20" rx="8" ry="13" fill="#fff" fill-opacity=".85" '
            f'transform="rotate({angle} 32 32)"/>' for angle in range(0, 360, 60)) +
            '<circle cx="32" cy="32" r="7" fill="#ffb332"/>'),
        "drift": ("BD75FF", "5324D9", '<path d="M11 28v8m10-17v26m11-34v42m11-31v20m10-15v10" '
                  'stroke="white" stroke-width="5" stroke-linecap="round"/>'),
        "luma": ("A9DE53", "008B66", '<rect x="14" y="11" width="36" height="42" rx="6" fill="white"/>'
                 '<path d="M22 22h20M22 32h20M22 42h11" stroke="#1bac81" stroke-width="4"/>'),
    }[slug]
    svg = f"""<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 64 64" width="128" height="128">
      <linearGradient id="g" x2="0" y2="1"><stop stop-color="#{start}"/>
      <stop offset="1" stop-color="#{end}"/></linearGradient>
      <rect width="64" height="64" fill="url(#g)"/>{glyph}</svg>"""
    return resvg_py.svg_to_bytes(svg_string=svg, skip_system_fonts=True)


def populate(c, cfg, clock):
    now = clock.iso()
    before = Clock(clock.t - 21 * 86400).iso()
    acct = make_account(c, clock, email="alex@example.com", session="ok", name="Алекс")
    root = cfg.shelf_root(acct)
    personal = db.ensure_shelf(c, acct.user_id, now)
    public = db.ensure_public_shelf(c, now)
    pin.set_pin(c, "123456", now)
    for app in REMOVED[:3]:
        store.add_known(c, acct.id, app["id"], app["name"], "license")
    store.mark_no_license(c, acct.id, REMOVED[-1]["id"], now)
    for i, (name, slug, versions, mb, source) in enumerate(APPS):
        package = f"org.example.{slug}"
        app_id = REMOVED[0]["id"] if slug == "bloom" else 820000000 + i
        if slug != "bloom":
            store.upsert_purchases(c, acct.id, [dict(id=app_id, name=name, bundleId=package,
                                   version=versions[-1], purchaseDate=f"2024-0{i + 1}-12")], now)
        store.publish(c, acct.id, app_id, before)
        store.finish_job(c, store.take_job(c)["id"], "done", before)
        for j, version in enumerate(versions):
            date = now if j and slug == "atlas" else before
            size = (mb + j * 2) * MIB
            folder = f"{app_id}-{version}"
            (root / folder).mkdir(parents=True)
            (root / folder / "icon.png").write_bytes(icon(slug))
            ipa = store.NewVersion(version, str(210 + j), str(900 + j), f"{15 + i % 3}.0",
                                   "iphone,ipad" if i % 2 == 0 else "iphone", size, folder, date[:10])
            store.add_version(c, acct.id, root, app_id, ipa, date)
            if not j and slug == "atlas":
                store.pin_version(c, acct.id, root, app_id, store.current_version(c, acct.id, app_id)["id"])
            shelves = (personal, public) if i < 3 else (personal,)
            for shelf in shelves:
                if not j:
                    db.put_app(c, shelf.id, package, name, source, package, before)
                archive = fetch.shelf_root(cfg, shelf)
                code = 320 + j
                directory = f"{package}-{code}"
                (archive / directory).mkdir(parents=True)
                (archive / directory / "icon.png").write_bytes(icon(slug))
                # Only file sizes are used for availability. No installable packages.
                with (archive / directory / db.apk_name(package, version)).open("wb") as file:
                    file.truncate(size)
                apk = db.NewApk(version, code, 26 + j * 3, 35, "arm64-v8a", sha256(slug.encode()).hexdigest(),
                                source, size, sha256(directory.encode()).hexdigest(), directory)
                db.add_version(c, archive, shelf.id, package, apk, date)
                if j and slug == "atlas":
                    db.set_whats_new(c, shelf.id, package, code, "Карты теперь доступны офлайн.")


def capture(browser, client, cfg, output):
    errors = []

    def route(target):
        url = urlsplit(target.request.url)
        if url.netloc != HOST or url.scheme != "https" or target.request.method != "GET":
            errors.append(f"Unexpected request to {url.netloc}")
            return target.abort()
        if url.path.startswith("/d/") and url.path.endswith("/icon.png"):
            return target.fulfill(path=cfg.archive / url.path[3:], content_type="image/png")
        response = client.get(url.path + ("?" + url.query if url.query else ""),
                              headers={"user-agent": target.request.headers["user-agent"]})
        if response.status_code != 200:
            errors.append(f"{response.status_code} on {url.path}")
        target.fulfill(status=response.status_code, headers=dict(response.headers), body=response.content)

    def open_page(url, height=840, mobile=None):
        options = dict(viewport={"width": 880, "height": height})
        if mobile:
            options = dict(viewport={"width": 390, "height": 884}, is_mobile=True, has_touch=True,
                           user_agent=f"Mozilla/5.0 ({mobile}) AppleWebKit/605.1.15 Mobile Safari/605.1.15")
        page = browser.new_page(**options, device_scale_factor=2, color_scheme="dark", service_workers="block")
        page.set_default_timeout(5000)
        page.route("**/*", route)
        page.on("pageerror", lambda error: errors.append(str(error)))
        page.add_init_script("""localStorage.setItem('appshelf-device-profile', JSON.stringify({
          profiles: [{name:'Pixel',sdk:35,abi:'arm64-v8a'}],active:'Pixel'}));""")
        page.goto(SITE + url)
        if page.locator("[data-tip-close]").count():
            page.locator("[data-tip-close]").click()
        return page

    def save(page, name, through=None):
        page.mouse.move(0, 0)
        page.evaluate("document.fonts.ready")
        if through:
            page.evaluate("window.scrollTo(0, 0)")
            bottom = through.evaluate("el => Math.ceil(el.getBoundingClientRect().bottom)")
            page.set_viewport_size({"width": 880, "height": bottom + 12})
        page.wait_for_function("""[...document.images].every(img =>
            img.closest('details:not([open])') || !img.checkVisibility() || img.naturalWidth > 0)""")
        if not page.evaluate("document.documentElement.scrollWidth <= innerWidth") or errors:
            raise RuntimeError(f"Check layout or requests on {name}: {errors}")
        page.screenshot(path=output / f"{name}.png", animations="disabled")
        page.close()

    page = open_page("/?os=apple")
    save(page, "apple", page.locator(".app").last)
    page = open_page("/history")
    page.get_by_label("Выбрать Coastline").check()
    save(page, "purchases", page.locator(".card.list"))
    page = open_page("/blocked?status=all")
    save(page, "removed", page.locator(".card.list"))
    page = open_page("/?os=apple")
    page.locator("[data-qr-toggle]").first.click()
    save(page, "install", page.locator(".app").first)
    page = open_page("/?os=apple", 800)
    page.locator(".more > summary").first.click()
    page.get_by_role("button", name="Версии и закрепления").click()
    save(page, "versions")
    page = open_page("/android")
    page.locator(".whats-new summary").first.click()
    save(page, "android", page.locator(".app").nth(1))
    page = open_page("/android/add?q=Coastline")
    page.locator(".source-results").wait_for()
    save(page, "search", page.locator(".source-results"))
    page = open_page("/android", 1100)
    page.locator("[data-apk-comparison] summary").first.click()
    save(page, "compare", page.locator(".app").first)
    save(open_page("/?os=apple", mobile="iPhone"), "apple-mobile")
    page = open_page("/android", mobile="Android 15")
    page.locator(".whats-new summary").first.click()
    save(page, "android-mobile")
    page = open_page("/settings")
    save(page, "settings", page.locator("[data-device-profile]"))
    client.cookies.clear()
    client.post("/p", data={"pin": "123456"}).raise_for_status()
    page = open_page("/p")
    page.locator("main > .shelf-search > summary").click()
    save(page, "guest", page.locator(".app").last)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, default=ROOT / "docs" / "screenshots")
    output = parser.parse_args().output
    output.mkdir(parents=True, exist_ok=True)
    (output / "icon.png").write_bytes(pwa.icon_png(192))
    with TemporaryDirectory() as tmp, patch.object(removed, "load", return_value=REMOVED):
        base, clock = Path(tmp), Clock()
        cfg = Config(base / "data", TOKEN, SITE, base / "no-ipatool", base / "home", "", "")
        cfg.archive.mkdir(parents=True)
        app = create_app(cfg, lambda account: FakeTool(), now=clock.iso, clock=clock.monotonic,
                         disk_free=lambda path: 50 * GB, sources=DemoSources(), start_worker=False)
        with TestClient(app, base_url=SITE) as client, closing(store.connect(cfg.db)) as c:
            populate(c, cfg, clock)
            sign_in(client, cfg, c, clock)
            with sync_playwright() as runtime:
                browser = runtime.chromium.launch(executable_path=chromium_executable())
                try:
                    capture(browser, client, cfg, output)
                finally:
                    browser.close()


if __name__ == "__main__":
    main()
