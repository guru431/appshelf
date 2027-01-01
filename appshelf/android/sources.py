"""Источники APK (spec 2026-10-28 §6.1–6.2, §6.4–6.5): RuStore, прямая ссылка, Google Play (подключённым
Google-аккаунтом, android/play.py), AppGallery, F-Droid, APKPure, выпуски GitHub, Codeberg и GitLab; свой файл приходит
из браузера и источника не имеет. Запросы — последовательно, с паузой между ними (правила источников запрещают
выкачку, §11)."""
from __future__ import annotations

import io
import time
import threading
import urllib.parse
from copy import copy
from dataclasses import dataclass
from pathlib import Path

from PIL import Image

from .. import apk
from .._native import core
from . import apkpure, appgallery, fdroid, fdroid_index, forge, fourpda, github, links, rustore
from .net import FetchError, Http, Meta, SourceError, StatusError

__all__ = ["Got", "Latest", "SourceError", "Sources"]
RELEASES = ("github", *forge.SOURCES)   # ref — репозиторий, версия — последний стабильный выпуск с APK
ICON_MAX = 1 << 20
ICON_FORMATS = ("PNG", "WEBP", "JPEG")  # JPEG — на случай фото-иконок Play: декодер общий и безопасный
SPLIT_TEXT = "набором файлов — из браузера не ставится"
RUSTORE_DOWN = "RuStore не ответил — подпись не с чем сверить, повторите позже"
NOT_OWNED = "платное — не куплено этим аккаунтом"
PAID_ELSEWHERE = "купленное в Google Play — только на личную полку того, чей аккаунт его купил"
ACCOUNT_GONE = "Google-аккаунт удалён — смените источник"


class SplitOnly(SourceError):
    """Google Play отдаёт приложение только набором файлов (splits, OBB): браузер его не поставит."""

    def __init__(self, text: str, alternatives=()):
        super().__init__(text)
        self.alternatives = list(alternatives)


@dataclass(frozen=True)
class Latest:
    version_code: int | None   # RuStore — из сведений; у ссылки версия известна только из самого APK
    etag: str                  # ссылка: "<ETag>|<Last-Modified>|<Content-Length>"; RuStore — ""
    changed: bool              # стоит ли скачивать (у RuStore решает сравнение version_code)


@dataclass(frozen=True)
class Got:
    name: str                  # название в источнике — подсказка, если в манифесте ссылка на ресурс
    expected_signer: str       # подпись, которую обещал источник ("" — сверять не с чем)
    icon: bytes | None         # PNG из источника
    etag: str = ""             # признаки файла по ссылке — чтобы первая ночь не качала его заново
    paid: bool = False         # Google Play: купленное
    ref: str = ""              # ref карточки, если источник его уточнил (AppGallery: пакет вместо ID со страницы)
    page_url: str = ""         # публичная страница AppGallery: ID теряется после уточнения ref до пакета
    whats_new: str = ""        # «Что нового» этой версии из источника — недоверенный текст


def _etag(meta: Meta) -> str:
    return f"{meta.etag}|{meta.last_modified}|{'' if meta.length is None else meta.length}"


def _fdroid_mark(pkg: fdroid.FdPackage) -> str:
    """Метка F-Droid в source_etag: сменилась рекомендуемая версия — качать."""
    return f"fd:{pkg.suggested}"


class Sources:
    def __init__(self, http: Http, *, play=None, sleep=time.sleep, pause: float = 2.0, clock=time.monotonic,
                 appgallery_host: str = "", fourpda=None, cache_dir: Path | None = None):
        """play — android.play.PlayPool (или подмена): client(Google-аккаунт) → клиент Play; appgallery_host —
        APPSHELF_APPGALLERY_HOST ("" — appgallery.HOST)."""
        self.http, self.play, self.sleep, self.pause, self.clock = http, play, sleep, pause, clock
        self.appgallery_host = appgallery_host or appgallery.HOST
        self.fourpda = fourpda
        self._last: float | None = None
        self._pace_lock = threading.Lock()
        self.fdroid_catalog = fdroid_index.Catalog(http, clock=clock, cache_dir=cache_dir)
        self.fdroid_archive = fdroid_index.Catalog(http, archive=True, clock=clock, cache_dir=cache_dir)
        self.izzy_catalog = fdroid_index.Catalog(http, repository="izzy", clock=clock, cache_dir=cache_dir)
        self._github_cache = {}
        self._github_lock = threading.Lock()

    def search(self, query: str) -> list[rustore.StoreApp]:
        self._wait()
        return rustore.search(self.http, query)

    def search_all(self, query: str, *, accounts=(), split_packages=(), user_id=None):
        from .search import Results
        result = Results((), ())
        for update in self.search_events(query, accounts=accounts, split_packages=split_packages, user_id=user_id):
            if update.result is not None:
                result = update.result
        return result

    def search_events(self, query: str, *, accounts=(), split_packages=(), user_id=None,
                      only="", packages=(), all_architectures=False, cancel=None):
        from .search import events
        # Обычное скачивание может ждать дольше; поиск должен вернуть хотя бы частичные
        # результаты до тайм-аута веб-сервера. Настройки общего HTTP-клиента не меняются.
        budget = 90.0
        deadline = self.clock() + budget
        bounded = copy(self)
        bounded._deadline = deadline
        bounded.http = bounded.search_http(self.http)

        def wait():
            self._wait(deadline=deadline, cancel=cancel)
            return deadline - self.clock()

        bounded._wait = wait
        updates = events(bounded, query, accounts=accounts, split_packages=split_packages, user_id=user_id,
                         only=only, packages=packages, all_architectures=all_architectures)

        def active():
            for update in updates:
                if cancel.is_set():
                    break
                yield update

        return active() if cancel is not None else updates

    def search_http(self, http):
        if not isinstance(http, Http):
            return http
        bounded = copy(http)
        bounded.timeout = min(http.timeout, 10.0)
        bounded.deadline = http.clock() + max(0, self._deadline - self.clock())
        return bounded

    def github_app(self, ref: str) -> github.GithubApp:
        return self.release_app("github", ref)

    def release_app(self, source: str, ref: str) -> github.GithubApp:
        """Выпуск GitHub, Codeberg или GitLab; повторный поиск и ночная проверка не расходуют квоту для того же
        выпуска."""
        with self._github_lock:
            now = self.clock()
            for expired in [key for key, (until, _) in self._github_cache.items() if until <= now]:
                del self._github_cache[expired]
            key = (source, ref.lower())
            cached = self._github_cache.get(key)
            if cached is not None:
                return cached[1]
            if source == "github":
                app = github.info(self.http, ref, wait=self._wait)
            else:
                app = forge.info(self.http, source, ref, wait=self._wait)
            self._github_cache[key] = (self.clock() + 900, app)
            return app

    def latest(self, source: str, ref: str, stored_etag: str, *, account=None) -> Latest:
        if source == "fourpda":
            # Выбранное вложение закреплено; обновление выбирают в теме вручную.
            return Latest(None, "fourpda:file", False)
        if source == "rustore":
            self._wait()
            return Latest(rustore.info(self.http, ref).version_code, "", True)
        if source == "link":
            self._wait()
            etag = _etag(self.http.head(ref))
            return Latest(None, etag, etag != stored_etag or etag == "||")
        if source == "play":
            client = self._play(account)
            self._wait()
            return Latest(client.details(ref).version_code, "", True)
        if source == "appgallery":
            return Latest(self._appgallery(ref).version_code, "", True)
        if source in RELEASES:
            self._wait()
            mark = self.release_app(source, ref).mark
            if source == "github":
                return Latest(None, *github.compare_marks(stored_etag, mark))
            return Latest(None, mark, mark != stored_etag)
        if source in fdroid_index.REPOSITORIES:
            # не versionCode: рекомендуемая сборка бывает x86_64, а на полке — ARM с другим кодом
            if source != "fdroid" or "@" in ref:
                _, build = self._fdroid_index(source).info(ref, self._wait)
                mark = f"{source}:{build.code}"
            else:
                self._wait()
                try:
                    mark = _fdroid_mark(fdroid.info(self.http, ref))
                except fdroid.MissingPackage:
                    _, build = self.fdroid_archive.info(ref, self._wait)
                    mark = f"fdroid_archive:{build.code}"
            return Latest(None, mark, mark != stored_etag)
        if source == "apkpure":
            self._wait()
            return Latest(apkpure.info(self.http, ref).version_code, "", True)
        raise SourceError(f"источник «{source}» не проверяется")

    def download_url(self, source: str, ref: str) -> str:
        """Ссылка для браузера на сборку источника; без доставки Play и личной сессии 4PDA."""
        if source == "fourpda":
            return fourpda.file_url(ref)
        if source == "link":
            return ref
        if source in RELEASES:
            return self.release_app(source, ref).asset_url
        if source == "rustore":
            self._wait()
            app = rustore.info(self.http, ref)
            if app.price > 0:
                raise SourceError("платное — недоступно")
            self._wait()
            return rustore.apk_url(self.http, app.app_id)
        if source == "appgallery":
            return self._appgallery(ref).apk_url
        if source == "apkpure":
            return self.apkpure_app(ref).url
        if source in fdroid_index.REPOSITORIES:
            if source == "fdroid" and "@" not in ref:
                try:
                    _, _, build = self._recommended_fdroid(ref)
                    return self.fdroid_catalog.repo + urllib.parse.quote(build.filename)
                except fdroid.MissingPackage:
                    _, build = self.fdroid_archive.info(ref, self._wait)
                    return self.fdroid_archive.repo + urllib.parse.quote(build.filename)
            catalog = self._fdroid_index(source)
            _, build = catalog.info(ref, self._wait)
            return catalog.repo + urllib.parse.quote(build.filename)
        raise SourceError("У этого источника нет прямой ссылки на APK")

    def fetch(self, source: str, ref: str, dest: Path, *, account=None, allow_paid: bool = False,
              user_id: int | None = None) -> Got:
        """APK в dest. rustore, play — ref: пакет; link — ref: адрес; appgallery — пакет или ID со страницы (Got.ref —
        пакет). play — Google-аккаунтом account; купленное — только при allow_paid (полка того, чей аккаунт купил),
        отказ — до доставки."""
        if source == "fourpda":
            if not isinstance(user_id, int) or user_id <= 0:
                raise SourceError("4PDA доступен только на личной полке")
            if self.fourpda is None:
                raise SourceError("Подключите свой аккаунт 4PDA")
            self._wait()
            self.fourpda.client(user_id).download(ref, dest)
            return Got("", "", None, "fourpda:file")
        if source == "play":
            return self._fetch_play(ref, dest, account, allow_paid)
        if source == "rustore":
            self._wait()
            app = rustore.info(self.http, ref)
            if app.price > 0:
                raise SourceError("платное — недоступно")
            if not app.signature:
                raise SourceError("RuStore не сообщил подпись приложения")
            self._wait()
            url = rustore.apk_url(self.http, app.app_id)
            self._wait()
            self.http.download(url, dest)
            return Got(app.name, app.signature, self._icon(app.icon_url, dest), whats_new=app.whats_new)
        if source == "link":
            self._wait()
            return Got("", "", None, _etag(self.http.download(ref, dest)))
        if source == "appgallery":
            app = self._appgallery(ref)
            self._wait()
            appgallery.download(self.http, app, dest)
            return Got(app.name, "", self._icon(app.icon_url, dest), ref=app.package,
                       page_url=links.page_url("appgallery", app.app_id))
        if source in fdroid_index.REPOSITORIES:
            if source != "fdroid" or "@" in ref:
                return self._fetch_fdroid_index(source, ref, dest)
            try:
                return self._fetch_fdroid(ref, dest)
            except fdroid.MissingPackage:
                return self._fetch_fdroid_index("fdroid_archive", ref, dest)
        if source in RELEASES:
            self._wait()
            app = self.release_app(source, ref)
            self._wait()
            self.http.download(app.asset_url, dest)
            info = apk.read_apk(dest)
            if info.abis and not any(a in info.abis for a in ("arm64-v8a", "armeabi-v7a", "armeabi")):
                raise SourceError(f"в {links.NAMES[source]} нет сборки для ARM")
            return Got(app.name, "", None, app.mark, whats_new=app.whats_new)
        if source == "apkpure":
            app = self.apkpure_app(ref)
            self._wait()
            apkpure.download(self.http, app, dest)
            return Got(app.name, "", self._icon(app.icon_url, dest))
        raise SourceError(f"источник «{source}» не скачивается")

    def apkpure_app(self, package: str) -> apkpure.PureApp:
        """Сведения APKPure; только набор файлов (XAPK) — SplitOnly с подсказкой, где пакет есть одним APK."""
        self._wait()
        app = apkpure.info(self.http, package)
        if app.kind != "apk":
            raise self._split(package)
        return app

    def rustore_signature(self, package: str) -> str | None:
        """Подпись пакета в RuStore — образец для AppGallery, F-Droid и APKPure. Пакета нет (404) — None; RuStore не
        ответил или ответил не то — SourceError(RUSTORE_DOWN): «нет» и «не знаю» — не одно и то же."""
        try:
            self._wait()
            return rustore.info(self.http, package).signature or None
        except StatusError as e:
            if e.status == 404:
                return None
            raise SourceError(RUSTORE_DOWN) from None
        except (FetchError, SourceError):
            raise SourceError(RUSTORE_DOWN) from None

    def elsewhere(self, package: str) -> list[str]:
        """Где ещё пакет есть одним бесплатным APK — для подсказки к набору файлов (spec §6.4): RuStore (не платное),
        AppGallery, F-Droid. Сбой источника — «нет»."""
        return [links.NAMES[a["source"]] for a in self._alternatives(package)]

    def _alternatives(self, package: str) -> list[dict]:
        found = []
        for source, check in (("rustore", lambda: rustore.info(self.http, package)),
                              ("appgallery", lambda: appgallery.info(self.http, self.appgallery_host, package)),
                              ("fdroid", lambda: fdroid.info(self.http, package))):
            try:
                self._wait()
                app = check()
                if source != "rustore" or app.price == 0:
                    found.append({"source": source, "signature": app.signature if source == "rustore" else ""})
            except (FetchError, SourceError):
                pass
        return found

    def _split(self, package: str) -> SplitOnly:
        alternatives = self._alternatives(package)
        names = [links.NAMES[a["source"]] for a in alternatives]
        hint = f"; есть в {', '.join(names)} — смените источник" if names else ""
        return SplitOnly(SPLIT_TEXT + hint, alternatives)

    def _fdroid_index(self, source: str) -> fdroid_index.Catalog:
        return {"fdroid": self.fdroid_catalog, "fdroid_archive": self.fdroid_archive, "izzy": self.izzy_catalog}[source]

    def _fetch_fdroid_index(self, source: str, ref: str, dest: Path) -> Got:
        catalog = self._fdroid_index(source)
        app, build = catalog.info(ref, self._wait)
        catalog.download(build, dest, self._wait)
        info = apk.read_apk(dest)
        if info.package != app.package or info.version_code != build.code:
            raise SourceError("APK из F-Droid не совпал с пакетом и версией в каталоге")
        if "@" not in ref and info.abis and not any(a in info.abis for a in ("arm64-v8a", "armeabi-v7a", "armeabi")):
            raise SourceError("в F-Droid нет сборки для ARM")
        return Got(app.name, build.signer, None, f"{source}:{build.code}", whats_new=app.notes(build))

    def _recommended_fdroid(self, package: str):
        """Сборка рекомендуемой версии по ABI из проверенного каталога: универсальная или arm64-v8a, иначе armeabi;
        нет ни одной — отказ. Качается только выбранная: у VLC иначе сначала шли x86_64 и x86 — около 80 МБ."""
        self._wait()
        pkg = fdroid.info(self.http, package)
        codes = list(dict.fromkeys(fdroid.candidates(pkg)))
        for force in (False, True):
            app = self.fdroid_catalog.apps(self._wait, force=force).get(package)
            if core is not None:
                i = core.src_fd_recommended(codes, app.builds if app else ())
                if i is not None:
                    build = app.builds[i]
                    break
                continue
            builds = {}
            for build in app.builds if app else ():
                builds.setdefault(build.code, []).append(build)
            trusted = [b for code in codes for b in builds.get(code, ())]
            if trusted:
                build = min(trusted, key=lambda b: b.arm_rank)  # при равенстве — раньше в порядке кандидатов
                break
        else:
            raise SourceError("сборки APK нет в проверенном каталоге F-Droid")
        if build.arm_rank == 3:
            raise SourceError("в F-Droid нет сборки для ARM")
        return pkg, app, build

    def _fetch_fdroid(self, package: str, dest: Path) -> Got:
        pkg, app, build = self._recommended_fdroid(package)
        self.fdroid_catalog.download(build, dest, self._wait)  # SHA-256 из каталога; не совпал — файла нет
        return Got("", build.signer, None, _fdroid_mark(pkg), whats_new=app.notes(build))

    def _appgallery(self, ref: str) -> appgallery.AgApp:
        """ref — пакет или ID со страницы AppGallery (тогда сначала пакет по ID)."""
        if links.APPGALLERY_ID_RE.fullmatch(ref):
            self._wait()
            ref = appgallery.package_of(self.http, ref)
        self._wait()
        return appgallery.info(self.http, self.appgallery_host, ref)

    def _play(self, account):
        if account is None:
            raise SourceError(ACCOUNT_GONE)
        if self.play is None:
            raise SourceError("Google Play на этом сервере не настроен")
        client = self.play.client(account)
        if hasattr(self, "_deadline") and hasattr(client, "http"):
            client = copy(client)
            client.http = self.search_http(client.http)
        return client

    def play_app(self, package: str, *, account=None, allow_paid: bool = False):
        """До создания карточки: приложение доступно аккаунту и полке, доставка — одним APK. Файл не скачивается."""
        return self._play_delivery(package, account, allow_paid)[1]

    def _play_delivery(self, package: str, account, allow_paid: bool):
        client = self._play(account)
        self._wait()
        app = client.details(package)
        if app.paid and not app.owned:
            raise SourceError(NOT_OWNED)
        if app.paid and not allow_paid:
            raise SourceError(PAID_ELSEWHERE)
        self._wait()
        delivery = client.delivery(app)
        if delivery.splits or delivery.extra_files:
            raise SplitOnly(SPLIT_TEXT)
        return client, app, delivery

    def _fetch_play(self, package: str, dest: Path, account, allow_paid: bool) -> Got:
        # Повторная проверка при скачивании: версия и права могли измениться после добавления.
        try:
            client, app, delivery = self._play_delivery(package, account, allow_paid)
        except SplitOnly:
            raise self._split(package) from None
        self._wait()
        client.download(delivery, dest)
        return Got(app.name, "", self._icon(app.icon_url, dest), paid=app.paid)

    def _icon(self, url: str, dest: Path) -> bytes | None:
        """Иконка источника как PNG; не скачалась или не картинка — None (будет из APK или заглушка)."""
        if not url:
            return None
        tmp = dest.with_name(dest.name + ".icon")
        try:
            self._wait()
            self.http.download(url, tmp, max_bytes=ICON_MAX)
            # RuStore, APKPure и Play отдают PNG, AppGallery — WebP; прочие декодеры Pillow (EPS и т. п.) — не для
            # чужих ответов: формат Pillow выбирает по содержимому
            with Image.open(tmp, formats=ICON_FORMATS) as img:
                if img.width * img.height > apk.ICON_PIXELS:  # картинка-бомба: размер из заголовка, до load()
                    return None
                img.load()
                out = io.BytesIO()
                img.convert("RGBA").save(out, "PNG")
            return out.getvalue()
        except (FetchError, SourceError, OSError, ValueError, Image.DecompressionBombError):
            return None
        finally:
            tmp.unlink(missing_ok=True)

    def _wait(self, *, deadline: float | None = None, cancel=None) -> None:
        """Пауза между запросами к источникам: с прошлого запроса прошло меньше pause — доспать."""
        with self._pace_lock:
            if cancel is not None and cancel.is_set():
                raise fdroid_index.SearchTimeout(fdroid_index.SEARCH_EXPIRED)
            now = self.clock()
            left = max(0.0, self.pause - (now - self._last)) if self._last is not None else 0.0
            if deadline is not None and now + left >= deadline:
                raise fdroid_index.SearchTimeout(fdroid_index.SEARCH_EXPIRED)
            if left and cancel is not None:
                if cancel.wait(left):
                    raise fdroid_index.SearchTimeout(fdroid_index.SEARCH_EXPIRED)
            elif left:
                self.sleep(left)
            if deadline is not None and self.clock() >= deadline:
                raise fdroid_index.SearchTimeout(fdroid_index.SEARCH_EXPIRED)
            self._last = now + left
