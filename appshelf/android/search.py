"""Общий поиск с промежуточными результатами и состоянием каждого источника.

GitHub проверяется только по явной ссылке или ссылке автора приложения, которое
пришло набором файлов; Codeberg и GitLab — только по явной ссылке. Поиска репозиториев по названию здесь нет.
"""
from __future__ import annotations

import re
import urllib.parse
from dataclasses import dataclass

from .._native import core
from ..apk import PACKAGE_RE
from . import apkpure, appgallery, discovery, fdroid_index, forge, fourpda, github, links, play, rustore
from .net import FetchError, SourceError, StatusError

NAMES = {**links.NAMES, "fdroid_archive": "Архив F-Droid", "github": "GitHub автора", "fourpda": "4PDA",
         "link": "Прямая ссылка"}
DOMAINS = {"rustore": "backapi.rustore.ru", "play": "play.google.com", "appgallery": appgallery.HOST,
           "apkpure": "api.pureapk.com", "fdroid": "f-droid.org", "fdroid_archive": "f-droid.org",
           "izzy": "apt.izzysoft.de", "github": "github.com", "fourpda": "4pda.to", **forge.HOSTS}
MAX_PACKAGES = 5


@dataclass(frozen=True)
class Option:
    source: str
    ref: str
    package: str
    name: str
    version: str = ""
    reason: str = ""
    versions: tuple[tuple[str, str], ...] = ()
    account: int = 0
    related_package: str = ""   # APK автора может иметь другой пакет: не подменять карточку магазина
    builds: tuple[fdroid_index.Build, ...] = ()


@dataclass(frozen=True)
class Results:
    options: tuple[Option, ...]
    errors: tuple[str, ...]


@dataclass(frozen=True)
class Update:
    kind: str                  # status | results | done
    source: str = ""
    state: str = ""            # running | done | error | skipped
    detail: str = ""
    result: Results | None = None


def events(src, query: str, *, accounts=(), split_packages=(), user_id=None, only="", packages=(), all_architectures=False):
    """user_id — участник личной полки (его 4PDA); None — публичная полка: без 4PDA и без купленного в Play."""
    query = query.strip()[:200]
    options, errors, candidates, author_links, descriptions = {}, {}, {}, {}, {}
    split = set(split_packages)
    exact = query if PACKAGE_RE.fullmatch(query) else ""
    direct_repo = github.parse_ref(query)
    repo_source = "github"
    direct_topic = ""
    direct_gallery = ""
    direct_apk = ""
    if query.startswith(fourpda.BASE + "/"):
        try:
            direct_topic = fourpda.topic_url(query)
        except SourceError:
            pass
    if query.startswith("https://"):
        try:
            kind, ref = links.parse(query)
            if kind == "appgallery" and links.APPGALLERY_ID_RE.fullmatch(ref):
                direct_gallery = ref
            elif kind in ("rustore", "play", "appgallery", "apkpure", *fdroid_index.REPOSITORIES):
                exact = fdroid_index.split_ref(ref)[0] if kind in fdroid_index.REPOSITORIES else ref
                query = exact
            elif kind in forge.SOURCES:
                repo_source, direct_repo = kind, ref
            elif kind == "link" and urllib.parse.urlsplit(ref).path.lower().endswith(".apk"):
                direct_apk, direct_repo = ref, ""
        except (FetchError, SourceError):
            pass
    if exact:
        candidates[exact] = exact
    for package in packages:
        candidates.setdefault(package, package)
    if only == "github":
        split.update(packages)

    def add(option):
        options[(option.source, option.ref, option.account)] = option
        if option.package:
            candidates.setdefault(option.package, option.name)

    def snapshot():
        if core is not None:
            order = core.src_order(options, query.casefold(), exact, list(NAMES))
            rows = tuple(options.values())
            return Results(tuple(rows[i] for i in order), tuple(errors.values()))

        def rank(option):
            name, term = option.name.casefold(), query.casefold()
            return (0 if option.package == exact and exact or name == term else 1 if name.startswith(term)
                    else 2 if term in name else 3)
        group_rank = {}
        for option in options.values():
            key = option.package or option.related_package or option.ref
            group_rank[key] = min(group_rank.get(key, 9), rank(option))
        ordered = sorted(options.values(), key=lambda o: (group_rank[o.package or o.related_package or o.ref],
                         o.package or o.related_package or o.ref, list(NAMES).index(o.source)))
        return Results(tuple(ordered), tuple(errors.values()))

    def request(fn):
        src._wait()
        return fn()

    def run(source, detail, fn, *, missing="", report_missing=False):
        if only and source != only:
            return None
        # Первый yield обязательно до сетевого запроса: браузер уже видит, чего ждёт.
        yield Update("status", source, "running", detail)
        try:
            result = fn()
        except (FetchError, SourceError) as exc:
            absent = (isinstance(exc, (play.PlayGone, StatusError)) and getattr(exc, "status", 404) == 404
                      or isinstance(exc, SourceError) and str(exc).startswith(("нет в ", "AppGallery не нашёл")))
            if absent and not report_missing:
                yield Update("status", source, "done", "не найдено")
            else:
                message = str(exc)
                if core is not None:
                    message = core.src_search_error(message, DOMAINS[source])
                elif "TimeoutError" in message or "timed out" in message:
                    match = re.search(r"\b(?:[a-zA-Z0-9-]+\.)+[a-zA-Z]{2,}\b", message)
                    host = match.group() if match else DOMAINS[source]
                    message = f"{host}: источник не ответил вовремя — повторите поиск позже"
                errors.setdefault(source, f"{NAMES[source]}: {message[:200]}")
                yield Update("status", source, "error", message[:200])
            return None
        yield Update("status", source, "skipped" if result is None and missing else "done",
                     missing if result is None and missing else "проверено")
        return result

    def forum():
        if user_id is None:
            if direct_topic:
                yield Update("status", "fourpda", "skipped", "доступен только на личной полке")
            return

        def lookup():
            session = src.fourpda.load(user_id) if src.fourpda is not None else None
            if session is None:
                return None
            return request(lambda: fourpda.Client(src.search_http(src.fourpda.http), session).search(direct_topic or query))

        found = yield from run("fourpda", "поиск тем — 4pda.to", lookup,
                               missing="подключите свой аккаунт 4PDA в «Аккаунтах»")
        for topic in found or ():
            add(Option("fourpda", topic.url, "", topic.name))
        yield Update("results", result=snapshot())

    if direct_apk:
        add(Option("link", direct_apk, "", "Файл APK по указанной ссылке"))
        yield Update("done", result=snapshot())
        return

    if direct_repo:
        release = yield from run(repo_source, direct_repo, lambda: request(
            lambda: src.release_app(repo_source, direct_repo)))
        if release:
            add(Option(repo_source, release.repository, "", release.name, release.version_name))
        yield Update("done", result=snapshot())
        return

    if direct_topic:
        yield from forum()
        yield Update("done", result=snapshot())
        return

    if direct_gallery:
        package = yield from run("appgallery", f"карточка {direct_gallery} — {DOMAINS['appgallery']}",
                                 lambda: request(lambda: appgallery.package_of(src.http, direct_gallery)),
                                 report_missing=True)
        if not package:
            yield Update("done", result=snapshot())
            return
        exact = query = package
        candidates[package] = package

    found = yield from run("rustore", "поиск — backapi.rustore.ru", lambda: request(
        lambda: [rustore.info(src.http, exact)] if exact else rustore.search(src.http, query)))
    for app in found or ():
        add(Option("rustore", app.package, app.package, app.name, app.version_name,
                   "платное — недоступно" if app.price > 0 else ""))
    yield Update("results", result=snapshot())

    yield from forum()

    for source, catalog in (("fdroid", src.fdroid_catalog), ("fdroid_archive", src.fdroid_archive),
                            ("izzy", src.izzy_catalog)):
        detail = f"загрузка каталога — {DOMAINS[source]}" if getattr(catalog, "_apps", True) is None else "поиск в каталоге"
        architecture = {"all_architectures": True} if all_architectures else {}
        found = yield from run(source, detail, lambda: catalog.search(query, src._wait, **architecture))
        if found is not None and getattr(catalog, "stale", False):
            errors[source] = f"{NAMES[source]}: показан устаревший кэш; перед скачиванием каталог будет проверен заново"
            yield Update("status", source, "error", "устаревший кэш — источник недоступен")
        for app in found or ():
            build = app.select() if app.choices() else None
            choices = tuple((b.name, f"{app.package}@{b.code}") for b in app.choices())
            add(Option(source, app.package, app.package, app.name, build.name if build and source != "fdroid" else "",
                       versions=choices,
                       builds=tuple(sorted(app.builds, key=lambda b: (-b.code, b.arm_rank)))))
            if app.upstream:
                author_links.setdefault(app.package, []).append(app.upstream)
        yield Update("results", result=snapshot())

    public_play = {}
    if not exact:
        found = yield from run("play", "поиск пакетов — play.google.com", lambda: discovery.discover(
            src.http, query, wait=src._wait))
        for package, name in found or ():
            public_play[package] = name
            candidates.setdefault(package, name)
        yield Update("results", result=snapshot())

    if core is not None:
        packages = core.src_packages(candidates, public_play, exact, query.casefold(), MAX_PACKAGES)
    else:
        packages = sorted(candidates, key=lambda p: (p != exact, candidates[p].casefold() != query.casefold(),
                                                    p not in public_play, len(candidates[p])))[:MAX_PACKAGES]
    for position, package in enumerate(packages, 1):
        counter = f"{position}/{len(packages)} · {package}"
        for source, check in (("appgallery", lambda: appgallery.info(src.http, src.appgallery_host, package)),
                              ("apkpure", lambda: apkpure.info(src.http, package))):
            app = yield from run(source, f"{counter} — {DOMAINS[source]}", lambda: request(check))
            if app is not None:
                bundled = source == "apkpure" and app.kind != "apk"
                if bundled:
                    split.add(package)
                    descriptions[package] = getattr(app, "description", "")
                add(Option(source, package, package, app.name, app.version_name,
                           "набором файлов — из браузера не ставится" if bundled else ""))
            yield Update("results", result=snapshot())
        if not accounts and (package in public_play or package == exact):
            add(Option("play", package, package, candidates[package], reason="подключите Google Play в «Аккаунтах»"))
        for account in accounts:
            app = yield from run("play", counter, lambda: request(lambda: src._play(account).details(package)))
            if app is not None:
                # купленное — только на личную полку того, чей аккаунт купил (fetch._own_shelf): на публичной — без кнопки
                reason = ("платное — не куплено этим аккаунтом" if app.paid and not app.owned
                          else "купленное — только на личную полку" if app.paid and user_id is None else "")
                add(Option("play", package, package, app.name, app.version_name, reason, account=account.id))
        yield Update("results", result=snapshot())

    checked = set()
    for package in packages:
        if package not in split:
            continue
        from . import upstream
        repos = yield from run("github", f"ссылки автора в описании {package}", lambda: upstream.repositories(
            src.http, package, metadata_links=author_links.get(package, ()),
            description=descriptions.get(package, ""), wait=src._wait))
        for repo in repos or ():
            if repo.lower() in checked:
                continue
            checked.add(repo.lower())
            release = yield from run("github", f"проверка выпусков {repo}", lambda: request(lambda: src.github_app(repo)))
            if release:
                add(Option("github", release.repository, "", candidates[package], release.version_name,
                           related_package=package))
            yield Update("results", result=snapshot())
    if not checked and "github" not in errors and (not only or only == "github"):
        yield Update("status", "github", "skipped", "нет набора файлов со ссылкой на репозиторий автора")
    yield Update("done", result=snapshot())
