"""F-Droid (spec 2026-10-28 §3, §6.5): официальный репозиторий f-droid.org — пакетный API (рекомендуемая версия и
список версий) и APK по HTTPS. Подписанный каталог (entry.jar → index-v2) проверяет fdroid_index, APK сверяется с
его SHA-256; подпись приложения задаёт первая версия на полке, как у ссылки. У одной версии бывает несколько сборок по ABI, и
рекомендуемая — не обязательно ARM (VLC 3.7.2 — x86_64): сборку выбирает Sources.fetch по nativecode проверенного
каталога (fdroid_index) и качает только её. Живая проверка
2026-10-29 — tests/data/fdroid/README.md."""
from __future__ import annotations

import json
import urllib.parse
from dataclasses import dataclass

from .._native import core
from .net import FetchError, Http, SourceError

API = "https://f-droid.org/api/v1/packages/"
REPO = "https://f-droid.org/repo/"
UNKNOWN = "F-Droid ответил в неизвестном формате"


class MissingPackage(SourceError):
    """Пакета нет в основном репозитории: можно проверить архив."""


@dataclass(frozen=True)
class FdPackage:
    package: str
    suggested: int                              # рекомендуемый versionCode
    versions: tuple[tuple[str, int], ...]       # (versionName, versionCode), как в ответе — новые сверху


def info(http: Http, package: str) -> FdPackage:
    status, _, body = http.request("GET", API + urllib.parse.quote(package), headers={"Accept": "application/json"})
    if status == 404:
        raise MissingPackage("нет в F-Droid")
    if status != 200:
        raise FetchError(f"f-droid.org ответил {status}")
    try:
        if core is not None:
            suggested, versions = core.src_fd_package(body)
            return FdPackage(package, suggested, tuple(versions))
        d = json.loads(body)
        return FdPackage(package=package, suggested=int(d["suggestedVersionCode"]),
                         versions=tuple((str(v["versionName"]), int(v["versionCode"])) for v in d["packages"]))
    except (KeyError, TypeError, ValueError):
        raise SourceError(UNKNOWN) from None


def candidates(pkg: FdPackage) -> list[int]:
    """versionCode для скачивания по порядку: рекомендуемый, затем другие сборки той же версии."""
    if core is not None:
        return core.src_fd_candidates(pkg.suggested, pkg.versions)
    name = next((n for n, code in pkg.versions if code == pkg.suggested), None)
    same = [code for n, code in pkg.versions if n == name and code != pkg.suggested]
    return [pkg.suggested] + same


def apk_url(package: str, version_code: int) -> str:
    return f"{REPO}{urllib.parse.quote(package)}_{version_code}.apk"
