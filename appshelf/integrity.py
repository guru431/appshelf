"""Проверка целостности полок (appshelf check) и снимок базы для восстановления (appshelf backup).

Проверка — только чтение: ни одной записи в базу и архив, сироты не удаляются (автоматическая уборка отклонена —
IDEAS-archive.md). По каждой строке versions — каталог, файлы, размер, ссылки manifest; deep — ещё SHA-256 и
содержимое IPA. Сироты — каталоги без строк, .partial, незавершённые переносы, чужие каталоги архива.
В отчёте Apple ID — по номеру (accounts.id), не по почте; токенов полок нет: каталог полки — «<токен>»,
неизвестный каталог архива — маской. Android-полки (spec 2026-10-28 §7) — по номеру полки: строки android_versions
против каталогов <пакет>-<versionCode>, deep — ещё SHA-256 APK."""
from __future__ import annotations

import hashlib
import os
import plistlib
import re
import shutil
import sqlite3
import tempfile
from collections import Counter, defaultdict
from contextlib import closing, suppress
from dataclasses import asdict, dataclass, field, replace
from datetime import date, datetime, timezone
from importlib.metadata import version as package_version
from pathlib import Path

from . import apk, ipa, jobs, people, store, webauth
from .android import db as android_db, fetch as android_fetch
from .config import TOKEN_RE, Config

DAILY_RE = re.compile(r"^appshelf-\d{4}-\d{2}-\d{2}\.db$")
STAMP = "backup.stamp"  # status/: время последнего удачного ночного снимка — для мониторинга, как nightly.stamp
REBUILD_DAYS = 90       # ipatool пересобирается раз в квартал (и после DSA openssl)

KINDS = {  # вид проблемы → подпись в кратком итоге; порядок — порядок итога
    "no_shelf": "нет каталога полки, а версии в базе есть",
    "no_dir": "нет каталога версии",
    "bad_dir": "недопустимое имя каталога версии в базе",
    "no_ipa": "нет app.ipa",
    "size": "размер app.ipa не совпадает с базой",
    "no_icon": "нет icon.png",
    "no_manifest": "нет manifest.plist",
    "bad_manifest": "manifest.plist не разбирается",
    "manifest_url": "ссылка в manifest.plist не та",
    "manifest_version": "bundle-version в manifest.plist не совпадает с базой",
    "sha256": "SHA-256 app.ipa не совпадает с базой",
    "bad_ipa": "app.ipa не разбирается",
    "ipa_item_id": "itemId в IPA не совпадает с базой",
    "ipa_external_id": "external version id в IPA не совпадает с базой",
    "ipa_bundle_id": "bundle id в IPA не совпадает с manifest.plist",
    "no_apk": "нет файла APK",
    "apk_size": "размер APK не совпадает с базой",
    "apk_sha256": "SHA-256 APK не совпадает с базой",
    "pending_name": "версия ждёт решения по подписи под угадываемым именем каталога (переименует старт appshelf-web)",
    "orphan": "в полке, но нет строки в базе",
    "partial": "незавершённое скачивание (.partial)",
    "shelf_next": "незавершённый перенос каталога полки (доделает старт appshelf-web)",
    "no_account": "строки версий без Apple ID",
    "no_android_shelf": "строки APK без Android-полки",
    "unknown": "каталог архива не принадлежит ни одному Apple ID",
    "orphan_home": "HOME ipatool без Apple ID в базе (учётка и cookies; сам не удаляется — сверьте базу, удалите вручную)",
}


class DbError(Exception):
    """Базу или снимок не открыть на чтение: нет файла, не SQLite, другая версия схемы."""


class BackupError(Exception):
    pass


@dataclass(frozen=True)
class Problem:
    kind: str
    account: int | None  # accounts.id; None — архив целиком или Android-полка
    path: str = ""       # от каталога полки: <dir>/app.ipa; у unknown — маска имени
    detail: str = ""
    shelf: int | None = None  # android_shelves.id — проблема Android-полки


@dataclass
class Report:
    deep: bool = False
    versions: int = 0
    accounts: int = 0
    no_sha256: int = 0   # deep: версии без сохранённой SHA-256 (скачаны до версии 4 схемы)
    apks: int = 0
    android_shelves: int = 0
    problems: list[Problem] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return not self.problems

    def add(self, kind: str, account: int | None, path: str = "", detail: str = "", shelf: int | None = None) -> None:
        # страховка: ни одного токена полки в отчёте, что бы ни лежало в именах и manifest
        self.problems.append(Problem(kind, account, TOKEN_RE.sub("<токен>", path), TOKEN_RE.sub("<токен>", detail),
                                     shelf))

    def as_dict(self) -> dict:
        return {"ok": self.ok, "deep": self.deep, "versions": self.versions, "accounts": self.accounts,
                "no_sha256": self.no_sha256, "apks": self.apks, "android_shelves": self.android_shelves,
                "counts": dict(Counter(p.kind for p in self.problems)),
                "problems": [asdict(p) for p in self.problems]}

    def text(self) -> str:
        head = f"проверено версий: {self.versions}, Apple ID: {self.accounts}"
        if self.android_shelves or self.apks:
            head += f"; APK: {self.apks}, Android-полок: {self.android_shelves}"
        head += f"; без сохранённой SHA-256: {self.no_sha256}" if self.deep else \
            "; SHA-256 и содержимое IPA не проверялись (--deep)"
        if self.ok:
            return f"{head}\nпроблем нет"
        lines = [head, f"проблем: {len(self.problems)}"]
        by_kind = defaultdict(list)
        for p in self.problems:
            by_kind[p.kind].append(p)
        for kind in KINDS:
            if kind not in by_kind:
                continue
            lines.append(f"{KINDS[kind]} — {len(by_kind[kind])}:")
            for p in by_kind[kind]:
                who = f"Apple ID №{p.account}: " if p.account is not None else                     f"Android-полка №{p.shelf}: " if p.shelf is not None else ""
                lines.append(f"  {who}{p.path}{' — ' + p.detail if p.detail else ''}")
        return "\n".join(lines)


def open_ro(path: Path, any_schema: bool = False) -> sqlite3.Connection:
    """База только на чтение (URI mode=ro): ни перехода схемы, ни записи в WAL. Схема — ровно этой версии appshelf;
    any_schema — любой (снимку не нужно её читать: после отката кода база бывает новее)."""
    if not path.is_file():
        raise DbError("файл базы не найден")
    c = sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, timeout=30)
    c.row_factory = sqlite3.Row
    try:
        version = c.execute("PRAGMA user_version").fetchone()[0]
        if version != store.SCHEMA_VERSION and not any_schema:
            raise DbError(f"схема версии {version}, а этой версии appshelf нужна {store.SCHEMA_VERSION}")
    except sqlite3.DatabaseError:
        c.close()
        raise DbError("не удалось прочитать заголовок базы SQLite") from None
    except BaseException:
        c.close()
        raise
    return c


def check(cfg: Config, c, deep: bool = False, homes: bool = False) -> Report:
    """Полки всех Apple ID против строк versions и чужое в архиве. Архив недоступен — ArchiveUnavailable. homes —
    ещё HOME ipatool без строки Apple ID: только для живой базы (снимок не знает Apple ID, добавленных после него)."""
    jobs._archive(cfg)
    rep = Report(deep=deep)
    if homes:
        _homes(cfg, c, rep)
    rows = defaultdict(list)
    for r in c.execute("SELECT * FROM versions ORDER BY account_id, app_id, id"):
        rows[r["account_id"]].append(r)
        rep.versions += 1
    owned = set()
    for acct in people.all_accounts(c):
        rep.accounts += 1
        owned.add(cfg.shelf_token(acct))
        if acct.shelf_next:
            owned.add(acct.shelf_next)
            rep.add("shelf_next", acct.id)
        try:
            _shelf(cfg, acct, rows.pop(acct.id, []), deep, rep)
        except OSError:
            raise jobs.ArchiveUnavailable(f"не удалось прочитать архив Apple ID №{acct.id}") from None
    for aid, vs in rows.items():
        rep.add("no_account", aid, detail=f"строк: {len(vs)}")
    apks = defaultdict(list)
    for r in c.execute("SELECT * FROM android_versions ORDER BY shelf_id, package, id"):
        apks[r["shelf_id"]].append(r)
        rep.apks += 1
    for shelf in android_db.all_shelves(c):
        rep.android_shelves += 1
        owned.add(shelf.shelf)
        if shelf.shelf_next:
            owned.add(shelf.shelf_next)
            rep.add("shelf_next", None, shelf=shelf.id)
        try:
            _android_shelf(cfg, shelf, apks.pop(shelf.id, []), deep, rep)
        except OSError:
            raise jobs.ArchiveUnavailable(f"не удалось прочитать архив Android-полки №{shelf.id}") from None
    for sid, versions in apks.items():
        rep.add("no_android_shelf", None, detail=f"строк: {len(versions)}", shelf=sid)
    for p in sorted(cfg.archive.iterdir()):
        if p.name not in owned:
            rep.add("unknown", None, p.name[:4] + "…")
    return rep


def restore_report(cfg: Config, db: Path, secrets_dir: Path, cookie_key: Path, *, deep=False) -> dict:
    """Inspect an isolated set without reading credentials or contacting any provider.

    Connection credentials are deliberately excluded from archive backups: restore the
    protected environment/key separately and reconnect providers after restoring the DB.
    """
    with closing(open_ro(db)) as c:
        report = check(cfg, c, deep=deep)
        apple = c.execute("SELECT COUNT(*) FROM accounts").fetchone()[0]
        google = c.execute("SELECT COUNT(*) FROM google_accounts WHERE play!='none'").fetchone()[0]
        users = c.execute("SELECT COUNT(*) FROM users").fetchone()[0]
        schema = c.execute("PRAGMA user_version").fetchone()[0]
    files = {"appshelf.env": _nonempty(secrets_dir / "appshelf.env"),
             # другой длины ключ appshelf-web не примет и не стартует (webauth.load_key)
             "cookie-key": cookie_key.is_file() and cookie_key.stat().st_size == webauth.KEY_LEN}
    if cfg.sources_ca is not None:  # корни НУЦ: без них RuStore не скачивает; в наборе — рядом с appshelf.env
        files["APPSHELF_SOURCES_CA"] = _nonempty(secrets_dir / cfg.sources_ca.name)
    return {"code_version": package_version("appshelf"), "schema_version": schema,
            "offline_ok": report.ok and all(files.values()), "archive": report.as_dict(),
            "protected_files": files,
            "connections_policy": "reconnect", "manual_steps": [
                {"provider": "Apple", "accounts": apple, "action": "повторный вход каждого Apple ID на новом сервере"},
                {"provider": "Google Play", "accounts": google, "action": "повторное подключение личных аккаунтов Play"},
                {"provider": "4PDA", "participants": users, "action": "повторный импорт личной сессии при необходимости"}],
            "external_connections_verified": False}


def _homes(cfg: Config, c, rep: Report) -> None:
    """accounts/<id> без строки Apple ID. Сначала каталоги, потом строки: новый Apple ID получает HOME после своей
    строки, удаляемый теряет его имя (метка .deleted-) до удаления строки — в обычном порядке ложной сироты нет."""
    if not cfg.accounts_dir.is_dir():
        return
    found = sorted(int(p.name) for p in cfg.accounts_dir.iterdir() if re.fullmatch(r"[0-9]+", p.name))
    known = {a.id for a in people.all_accounts(c)}
    for aid in found:
        if aid not in known:
            rep.add("orphan_home", aid)


def _nonempty(path: Path) -> bool:
    return path.is_file() and path.stat().st_size > 0


def _shelf(cfg: Config, acct, versions: list, deep: bool, rep: Report) -> None:
    root = cfg.shelf_root(acct)
    if not root.is_dir():
        if versions:
            rep.add("no_shelf", acct.id, detail=f"версий в базе: {len(versions)}")
        return
    for v in versions:
        _version(cfg, acct, root, v, deep, rep)
    known = {v["dir"] for v in versions}
    for p in sorted(root.iterdir()):
        if p.name not in known:
            rep.add("partial" if p.name.startswith(".") and p.name.endswith(".partial") else "orphan", acct.id, p.name)


def _version(cfg: Config, acct, root: Path, v, deep: bool, rep: Report) -> None:
    d, aid = v["dir"], acct.id
    if not store.DIR_RE.fullmatch(d):  # имя из базы — к пути не приклеиваем без проверки формы
        rep.add("bad_dir", aid, d)
        return
    vd = root / d
    if not vd.is_dir():
        rep.add("no_dir", aid, d)
        return
    app = vd / "app.ipa"
    if not app.is_file():
        rep.add("no_ipa", aid, f"{d}/app.ipa")
    elif (size := app.stat().st_size) != v["size"]:
        rep.add("size", aid, f"{d}/app.ipa", f"на диске {size}, в базе {v['size']}")
    if not (vd / "icon.png").is_file():
        rep.add("no_icon", aid, f"{d}/icon.png")
    bundle = _manifest(cfg, acct, vd, v, rep)
    if deep and app.is_file():
        _deep(app, v, bundle, aid, f"{d}/app.ipa", rep)


def _manifest(cfg: Config, acct, vd: Path, v, rep: Report) -> str | None:
    """Ссылки и bundle-version manifest.plist; bundle-identifier — для сверки с IPA (None — не разобран)."""
    path, aid = f"{v['dir']}/manifest.plist", acct.id
    m = vd / "manifest.plist"
    if not m.is_file():
        rep.add("no_manifest", aid, path)
        return None
    raw = m.read_bytes()
    try:
        item = plistlib.loads(raw)["items"][0]
        urls = {a["kind"]: a["url"] for a in item["assets"]}
        bundle, version = str(item["metadata"]["bundle-identifier"]), str(item["metadata"]["bundle-version"])
    except Exception as e:  # битый plist или не та структура
        rep.add("bad_manifest", aid, path, type(e).__name__)
        return None
    token = cfg.shelf_token(acct)
    for kind, file in (("software-package", "app.ipa"), ("display-image", "icon.png")):
        want, got = cfg.shelf_url(acct, v["dir"], file), str(urls.get(kind) or "")
        if got != want:  # свой токен — «<токен>», любой другой — «<другой токен>»: видно, что ссылка устарела
            got = TOKEN_RE.sub("<другой токен>", got.replace(token, "<токен>")) or "нет"
            rep.add("manifest_url", aid, path, f"{kind}: {got}, нужно {want.replace(token, '<токен>')}")
    if version != v["version"]:
        rep.add("manifest_version", aid, path, f"{version}, в базе {v['version']}")
    return bundle


def _deep(app: Path, v, bundle: str | None, aid: int, path: str, rep: Report) -> None:
    if not v["sha256"]:
        rep.no_sha256 += 1
    elif ipa.sha256(app) != v["sha256"]:
        rep.add("sha256", aid, path)
    try:
        info = ipa.read_info(app)
    except Exception as e:  # IpaError, битый zip или plist
        rep.add("bad_ipa", aid, path, str(e)[:200] if isinstance(e, ipa.IpaError) else type(e).__name__)
        return
    if info.item_id != v["app_id"]:
        rep.add("ipa_item_id", aid, path, f"в IPA {info.item_id}, в базе {v['app_id']}")
    if info.external_version_id != v["external_version_id"]:
        rep.add("ipa_external_id", aid, path, f"в IPA {info.external_version_id}, в базе {v['external_version_id']}")
    if bundle is not None and info.bundle_id != bundle:
        rep.add("ipa_bundle_id", aid, path, f"в IPA {info.bundle_id}, в manifest {bundle}")


def _android_shelf(cfg: Config, shelf, versions: list, deep: bool, rep: Report) -> None:
    root = cfg.archive / shelf.shelf
    if not root.is_dir():
        if versions:
            rep.add("no_shelf", None, detail=f"версий в базе: {len(versions)}", shelf=shelf.id)
        return
    for v in versions:
        _apk(root, shelf.id, v, deep, rep)
    known = {v["dir"] for v in versions}
    for p in sorted(root.iterdir()):
        if p.name not in known:
            rep.add("partial" if p.name.startswith(".") and p.name.endswith(".partial") else "orphan", None, p.name,
                    shelf=shelf.id)


def _apk(root: Path, sid: int, v, deep: bool, rep: Report) -> None:
    d = v["dir"]
    if not android_db.ANDROID_DIR_RE.fullmatch(d):  # имя из базы — к пути не приклеиваем без проверки формы
        rep.add("bad_dir", None, d, shelf=sid)
        return
    vd = root / d
    if not vd.is_dir():
        rep.add("no_dir", None, d, shelf=sid)
        return
    if v["role"] == "pending" and not android_db.PENDING_DIR_RE.search(d):  # до решения — не по ссылке /d/
        rep.add("pending_name", None, d, shelf=sid)
    name = android_fetch.apk_name(v["package"], v["version_name"])
    f = vd / name
    if not f.is_file():
        rep.add("no_apk", None, f"{d}/{name}", shelf=sid)
    elif (size := f.stat().st_size) != v["size"]:
        rep.add("apk_size", None, f"{d}/{name}", f"на диске {size}, в базе {v['size']}", shelf=sid)
    elif deep and ipa.sha256(f) != v["sha256"]:
        rep.add("apk_sha256", None, f"{d}/{name}", shelf=sid)
    if not (vd / "icon.png").is_file():
        rep.add("no_icon", None, f"{d}/icon.png", shelf=sid)


def backup(db: Path, out: Path) -> Path:
    """Согласованный снимок живой базы (sqlite3 backup API) в out/appshelf.db, 0600; out создаётся или пуст.
    Перечень версий и SHA-256 — в самом снимке (versions); проверка копии — check по снимку и копии архива.
    Снимок — один файл без WAL; пишется во временный и переименовывается: оборванный или не прошедший
    PRAGMA quick_check не выглядит готовым. Версия схемы любая: после отката кода база бывает новее его."""
    out.mkdir(parents=True, exist_ok=True)
    if any(out.iterdir()):
        raise BackupError(f"каталог {out} не пуст — нужен новый или пустой")
    tmp, dst = out / ".appshelf.db.tmp", out / "appshelf.db"
    os.close(os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600))  # 0600 сразу: в снимке люди и токены полок
    try:
        with closing(open_ro(db, any_schema=True)) as src, closing(sqlite3.connect(tmp)) as d:
            src.backup(d)
            d.execute("PRAGMA journal_mode=DELETE")  # живая база в WAL — флаг переехал бы в снимок
            try:
                bad = [r[0] for r in d.execute("PRAGMA quick_check")] != ["ok"]
            except sqlite3.DatabaseError:
                bad = True
            if bad:
                raise BackupError(f"снимок {db} не прошёл PRAGMA quick_check — база повреждена, прежние снимки "
                                  "не тронуты")
        os.replace(tmp, dst)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise
    return dst


def daily_backup(db: Path, dest: Path, work: Path, day: str, keep: int) -> Path:
    """Ночной снимок (appshelf-backup.timer): dest/appshelf-<день>.db, хранятся keep последних, чужие файлы dest не
    трогаются. Снимок — локально в work, на шару — готовой копией: SQLite на CIFS пишет ненадёжно. dest должен уже
    быть: при несмонтированной шаре его нет, и снимок не ляжет на локальный диск под пустой точкой монтирования."""
    if not dest.is_dir():
        raise BackupError(f"нет каталога {dest} — смонтирована ли шара? Каталог создаётся один раз, при установке")
    final = dest / f"appshelf-{day}.db"
    tmp = dest / f".{final.name}.tmp"
    shutil.rmtree(work, ignore_errors=True)
    try:
        shutil.copyfile(backup(db, work), tmp)
        with suppress(OSError):  # на шаре с noperm права задаёт монтирование
            tmp.chmod(0o600)
        os.replace(tmp, final)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise
    finally:
        shutil.rmtree(work, ignore_errors=True)
    for old in sorted(p for p in dest.iterdir() if DAILY_RE.fullmatch(p.name))[:-keep]:
        old.unlink()
    return final


def _restore_inventory(cfg: Config, c) -> dict[Path, str]:
    accounts = {a.id: a for a in people.all_accounts(c)}
    shelves = {s.id: s for s in android_db.all_shelves(c)}
    if any(a.shelf_next for a in accounts.values()) or any(s.shelf_next for s in shelves.values()):
        raise BackupError("переносится каталог полки — повторите после переноса")
    files = {}
    for v in c.execute("SELECT * FROM versions"):
        acct = accounts.get(v["account_id"])
        if (acct is None or not TOKEN_RE.fullmatch(cfg.shelf_token(acct))
                or not store.DIR_RE.fullmatch(v["dir"])):
            raise BackupError("некорректная запись IPA в базе — сначала выполните appshelf check")
        folder = Path(cfg.shelf_token(acct)) / v["dir"]
        files.update({folder / "app.ipa": v["sha256"], folder / "icon.png": "", folder / "manifest.plist": ""})
    for v in c.execute("SELECT * FROM android_versions"):
        shelf = shelves.get(v["shelf_id"])
        if (shelf is None or not TOKEN_RE.fullmatch(shelf.shelf)
                or not android_db.ANDROID_DIR_RE.fullmatch(v["dir"]) or not apk.PACKAGE_RE.fullmatch(v["package"])):
            raise BackupError("некорректная запись APK в базе — сначала выполните appshelf check")
        folder = Path(shelf.shelf) / v["dir"]
        files.update({folder / android_fetch.apk_name(v["package"], v["version_name"]): v["sha256"],
                      folder / "icon.png": ""})
    return files


def _clean_restore_archive(root: Path, files: dict[Path, str]) -> None:
    """Remove obsolete files from this command's private staging archive before reuse."""
    dirs = {root / parent for file in files for parent in file.parents}
    paths = {root / file for file in files}

    def prune(folder: Path) -> None:
        for entry in folder.iterdir():
            if entry.resolve() != entry:
                raise BackupError("в рабочем каталоге набора обнаружена ссылка")
            if entry.is_dir():
                prune(entry)
                if entry not in dirs:
                    entry.rmdir()
            elif entry not in paths:
                entry.unlink()
    prune(root)


@dataclass(frozen=True)
class RestoreSpace:
    files: int
    total: int
    reused: int
    to_copy: int
    required: int
    free: int

    def text(self) -> str:
        return (f"Файлов: {self.files}, объём: {self.total} байт, пригодная копия: {self.reused} байт, "
                f"к копированию: {self.to_copy} байт, требуется свободных: {self.required} байт, "
                f"свободно: {self.free} байт")


def _restore_plan(files, source: Path, archive: Path, snapshot: Path):
    remaining = []
    total = reused = growth = peak = 0
    for relative, digest in files.items():
        src, target = source / relative, archive / relative
        if not src.is_file() or src.resolve() != src:
            raise BackupError("файл архива недоступен или изменился — повторите подготовку")
        if target.resolve() != target or (target.exists() and not target.is_file()):
            raise BackupError("в рабочем каталоге набора обнаружен посторонний объект")
        size = src.stat().st_size
        total += size
        expected = digest or ipa.sha256(src)
        old_size = target.stat().st_size if target.is_file() else 0
        if target.is_file() and old_size == size and ipa.sha256(target) == expected:
            reused += size
            continue
        remaining.append((src, target, expected))
        peak = max(peak, growth + size)  # старый файл ещё занимает место до os.replace
        growth += size - old_size
    database_size = snapshot.stat().st_size
    peak = max(peak, growth + database_size)
    volume = archive
    while not volume.exists():
        volume = volume.parent
    estimate = RestoreSpace(len(files) + 1, total + database_size, reused, total + database_size - reused,
                            peak, shutil.disk_usage(volume).free)
    return remaining, estimate


def prepare_restore(cfg: Config, out: Path, *, estimate_only: bool = False, report_space=None) -> Path | RestoreSpace:
    """Copy the snapshot's archive files and atomically publish a verified, resumable recovery set."""
    out = out.parent.resolve() / out.name
    if not out.parent.is_dir():
        raise BackupError("родительский каталог назначения должен существовать")
    stage = out.with_name(f".{out.name}.appshelf-partial")
    outside_archive(cfg, out)
    outside_archive(cfg, stage)
    cfg.tmp_dir.mkdir(parents=True, exist_ok=True)
    with jobs.hold(cfg.locks_dir / "restore-set.lock"), tempfile.TemporaryDirectory(dir=cfg.tmp_dir) as tmp:
        if out.exists() or out.is_symlink():
            raise BackupError("для набора нужен новый каталог назначения")
        marker = stage / ".appshelf-restore"
        if not estimate_only and not stage.exists() and not stage.is_symlink():
            stage.mkdir(mode=0o700)
            marker.touch(mode=0o600, exist_ok=False)
        if (stage.exists() or stage.is_symlink()) and (
                not stage.is_dir() or stage.resolve() != stage or marker.is_symlink() or not marker.is_file()
                or os.name != "nt" and (stage.stat().st_uid != os.geteuid() or stage.stat().st_mode & 0o077)):
            raise BackupError("нужен закрытый рабочий каталог, созданный командой restore-set")
        archive = stage / "pub"
        if not estimate_only:
            archive.mkdir(exist_ok=True)
        if archive.resolve() != archive:
            raise BackupError("в рабочем каталоге набора обнаружена ссылка")
        snapshot = backup(cfg.db, Path(tmp))
        with closing(open_ro(snapshot)) as c:
            files = _restore_inventory(cfg, c)
        source = jobs._archive(cfg).resolve()
        part = stage / ".file.partial"
        if part.is_symlink() or (part.exists() and not part.is_file()):
            raise BackupError("в рабочем каталоге набора обнаружен посторонний объект")
        if not estimate_only:
            _clean_restore_archive(archive, files)
            part.unlink(missing_ok=True)
        plan, space = _restore_plan(files, source, archive, snapshot)
        if estimate_only:
            return space
        if report_space is not None:
            report_space(space)
        if space.required > space.free:
            raise BackupError("на целевом томе недостаточно места для набора восстановления")
        try:
            for src, target, expected in plan:
                target.parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(src, part)
                if ipa.sha256(part) != expected:
                    raise BackupError("содержимое архива изменилось или повреждено — повторите подготовку")
                os.replace(part, target)
            with closing(open_ro(snapshot)) as c:
                report = check(replace(cfg, pub_dir=archive), c, deep=True)
            if not report.ok:
                raise BackupError(f"набор не прошёл проверку архива ({len(report.problems)} замечаний)")
            with closing(open_ro(cfg.db)) as live:
                live.execute("BEGIN")
                if _restore_inventory(cfg, live) != files:
                    raise BackupError("архив изменился во время копирования — повторите подготовку")
            shutil.copyfile(snapshot, part)
            if ipa.sha256(part) != ipa.sha256(snapshot):
                raise BackupError("копия снимка базы не совпала с проверенным файлом")
            part.chmod(0o600)
            os.replace(part, stage / "appshelf.db")
        finally:
            part.unlink(missing_ok=True)
        os.rename(stage, out)
        (out / marker.name).unlink()
    return out


def builds(cfg: Config, today: date) -> list[str]:
    """Собраны ли bin/ipatool и bin/ipatool-auth из выложенных исходников и когда — для appshelf check, на его код
    возврата не влияет. Отпечаток — как в deploy/install.sh: SHA-256 подряд UPSTREAM и патчей (у ipatool-auth —
    UPSTREAM и *.go), дата сборки — время файла отпечатка. Исходников рядом с bin/ нет (не сервер) — пусто."""
    src = cfg.ipatool_bin.parent.parent / "ipatool"
    tool = cfg.ipatool_executable
    bin_dir = tool.parent
    if not src.is_dir():
        return []
    lines = []
    for name, parts in (("ipatool", [src / "UPSTREAM", *sorted(src.glob("patches/*.patch"), key=lambda p: p.name)]),
                        ("ipatool-auth", [src / "auth" / "UPSTREAM",
                                          *sorted((src / "auth").glob("*.go"), key=lambda p: p.name)])):
        h = hashlib.sha256()
        try:
            for p in parts:
                h.update(p.read_bytes())
        except FileNotFoundError:  # исходников этой сборки в выложенном коде нет — сверять не с чем
            continue
        stamp = bin_dir / f"{name}.src-sha256"
        executable = tool if name == "ipatool" else bin_dir / name
        if not executable.is_file() or not os.access(executable, os.X_OK):
            lines.append(f"{name}: исполняемый файл отсутствует или недоступен — пересоберите")
            continue
        try:
            built = datetime.fromtimestamp(stamp.stat().st_mtime, timezone.utc).date()
            same = stamp.read_text(encoding="ascii", errors="replace").strip() == h.hexdigest()
        except FileNotFoundError:
            lines.append(f"{name}: не собран")
            continue
        line = f"{name}: собран {built}" + (" из выложенных исходников" if same else
                                             " НЕ из выложенных исходников — пересоберите")
        if (today - built).days > REBUILD_DAYS:
            line += f"; старше {REBUILD_DAYS} дней"
        lines.append(line)
    return lines + ["пересборка — после DSA openssl или раз в квартал: bash deploy/build-ipatool.sh (со своей машины)"]


def outside_archive(cfg: Config, path: Path) -> None:
    """Снимок внутри архива Apache раздал бы через /d/ без входа по предсказуемому имени: токены всех полок, адреса
    Apple ID, соль и хэш PIN."""
    if path.resolve().is_relative_to(cfg.archive.resolve()):
        raise BackupError(f"{path} — внутри архива {cfg.archive}, а его раздаёт Apache: снимки — вне архива")
