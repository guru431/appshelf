"""Проверка целостности полок (appshelf check) и снимок базы для восстановления (appshelf backup).

Проверка — только чтение: ни одной записи в базу и архив, сироты не удаляются (автоматическая уборка отклонена —
IDEAS-archive.md). По каждой строке versions — каталог, файлы, размер, ссылки manifest; deep — ещё SHA-256 и
содержимое IPA. Сироты — каталоги без строк, .partial, незавершённые переносы, чужие каталоги архива.
В отчёте Apple ID — по номеру (accounts.id), не по почте; токенов полок нет: каталог полки — «<токен>»,
неизвестный каталог архива — маской. Android-полки (spec 2026-10-28 §7) — по номеру полки: строки android_versions
против каталогов <пакет>-<versionCode>, deep — ещё SHA-256 APK."""
from __future__ import annotations

import hashlib
import logging
import os
import plistlib
import re
import shutil
import sqlite3
import subprocess
import tempfile
from collections import Counter, defaultdict
from contextlib import closing, suppress
from dataclasses import asdict, dataclass, field, replace
from datetime import date, datetime, timezone
from importlib.metadata import version as package_version
from pathlib import Path

from . import apk, ipa, jobs, people, store, webauth
from ._native import core
from .android import db as android_db, fetch as android_fetch
from .config import TOKEN_RE, Config

log = logging.getLogger(__name__)

DAILY_RE = re.compile(r"^appshelf-\d{4}-\d{2}-\d{2}\.db$")
STAMP = "backup.stamp"  # status/: время последнего удачного ночного снимка — для мониторинга, как nightly.stamp
REBUILD_DAYS = 90       # ipatool пересобирается раз в квартал (и после DSA openssl)

KINDS = {  # вид проблемы → подпись в кратком итоге; порядок — порядок итога
    "no_app": "версия без карточки приложения",
    "current_count": "неверное число текущих версий приложения",
    "no_job_account": "активное задание без Apple ID",
    "no_shelf": "нет каталога полки, а версии в базе есть",
    "no_dir": "нет каталога версии",
    "bad_dir": "недопустимое имя для пути в архиве",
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
    no_sha256: int = 0   # deep: версии IPA и APK без сохранённой SHA-256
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
    _check_catalog(c, rep)
    if homes:
        _homes(cfg, c, rep)
    if core is not None:
        def inspect(android, owner, versions):
            try:
                (_android_shelf if android else _shelf)(cfg, owner, versions, deep, rep)
            except OSError:
                label = "Android-полки" if android else "Apple ID"
                raise jobs.ArchiveUnavailable(f"не удалось прочитать архив {label} №{owner.id}") from None

        core.pkg_archive_check(cfg, c, rep, (people.all_accounts, android_db.all_shelves), inspect)
        return rep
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


def _check_catalog(c, rep: Report) -> None:
    if core is not None:
        return core.pkg_catalog_problems(c, rep.add)
    for apps, versions, shelf, app, owners in (
        ("apps", "versions", "account_id", "app_id", "accounts"),
        ("android_apps", "android_versions", "shelf_id", "package", "android_shelves"),
    ):
        apple = shelf == "account_id"
        for row in c.execute(f"""
            SELECT v.{shelf}, v.{app}, v.dir FROM {versions} v
            JOIN {owners} s ON s.id=v.{shelf}
            LEFT JOIN {apps} a ON a.{shelf}=v.{shelf} AND a.{app}=v.{app}
            WHERE a.{app} IS NULL
        """):
            rep.add("no_app", row[0] if apple else None, row[2],
                    f"версия без карточки приложения {row[1]}", shelf=None if apple else row[0])
        for row in c.execute(f"""
            SELECT a.{shelf}, a.{app}, count(v.id) FROM {apps} a
            LEFT JOIN {versions} v ON a.{shelf}=v.{shelf} AND a.{app}=v.{app} AND v.role='current'
            GROUP BY a.{shelf}, a.{app}
            HAVING count(v.id)>1 OR (a.status='ok' AND count(v.id)=0 AND NOT EXISTS (
                SELECT 1 FROM {versions} p WHERE p.{shelf}=a.{shelf} AND p.{app}=a.{app} AND p.role='pending'
            ))
        """):
            rep.add("current_count", row[0] if apple else None,
                    detail=f"текущих версий у {row[1]}: {row[2]}", shelf=None if apple else row[0])
    for row in c.execute("""
        SELECT j.account_id, count(*) FROM jobs j LEFT JOIN accounts a ON a.id=j.account_id
        WHERE a.id IS NULL AND j.status IN ('queued','running') GROUP BY j.account_id
    """):
        rep.add("no_job_account", row[0], detail=f"заданий без Apple ID: {row[1]}")


def restore_report(cfg: Config, db: Path, secrets_dir: Path, cookie_key: Path, *, deep=False) -> dict:
    """Inspect an isolated set without reading credentials or contacting any provider.

    Connection credentials are deliberately excluded from archive backups: restore the
    protected environment/key separately and reconnect providers after restoring the DB.
    """
    with closing(open_ro(db)) as c:
        report = check(cfg, c, deep=deep)
        if core is not None:
            apple, google, users, schema, files = core.pkg_restore_status(
                c, secrets_dir, cookie_key, webauth.KEY_LEN, (cfg.sources_ca, cfg.backup_age_recipients))
        else:
            apple = c.execute("SELECT COUNT(*) FROM accounts").fetchone()[0]
            google = c.execute("SELECT COUNT(*) FROM google_accounts WHERE play!='none'").fetchone()[0]
            users = c.execute("SELECT COUNT(*) FROM users").fetchone()[0]
            schema = c.execute("PRAGMA user_version").fetchone()[0]
            files = {"appshelf.env": _nonempty(secrets_dir / "appshelf.env"),
                     # другой длины ключ appshelf-web не примет и не стартует (webauth.load_key)
                     "cookie-key": cookie_key.is_file() and cookie_key.stat().st_size == webauth.KEY_LEN}
            if cfg.sources_ca is not None:  # корни НУЦ для RuStore, в наборе рядом с appshelf.env
                files["APPSHELF_SOURCES_CA"] = _nonempty(secrets_dir / cfg.sources_ca.name)
            if cfg.backup_age_recipients is not None:
                files["APPSHELF_BACKUP_AGE_RECIPIENTS"] = _nonempty(secrets_dir / cfg.backup_age_recipients.name)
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
    if not TOKEN_RE.fullmatch(cfg.shelf_token(acct)):
        rep.add("bad_dir", acct.id)
        return
    root = cfg.shelf_root(acct)
    if not root.is_dir():
        if versions:
            rep.add("no_shelf", acct.id, detail=f"версий в базе: {len(versions)}")
        return
    if core is not None:
        def inspect(folder, row, present):
            bundle = _manifest(cfg, acct, folder, row, rep)
            if deep and present:
                _deep(folder / "app.ipa", row, bundle, acct.id, f"{row['dir']}/app.ipa", rep)

        core.pkg_shelf_check(root, versions, (store.DIR_RE, None, None, None), rep.add, (acct.id, None), inspect, deep)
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
    if core is not None:
        want = cfg.shelf_url(acct, v["dir"], "app.ipa"), cfg.shelf_url(acct, v["dir"], "icon.png")
        for kind, detail in core.pkg_manifest_issues(urls, want, token, TOKEN_RE, version, v["version"]):
            rep.add(kind, aid, path, detail)
        return bundle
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
    if core is not None:
        for kind, detail in core.pkg_ipa_issues(info, v, bundle):
            rep.add(kind, aid, path, detail)
        return
    if info.item_id != v["app_id"]:
        rep.add("ipa_item_id", aid, path, f"в IPA {info.item_id}, в базе {v['app_id']}")
    if info.external_version_id != v["external_version_id"]:
        rep.add("ipa_external_id", aid, path, f"в IPA {info.external_version_id}, в базе {v['external_version_id']}")
    if bundle is not None and info.bundle_id != bundle:
        rep.add("ipa_bundle_id", aid, path, f"в IPA {info.bundle_id}, в manifest {bundle}")


def _android_shelf(cfg: Config, shelf, versions: list, deep: bool, rep: Report) -> None:
    if not TOKEN_RE.fullmatch(shelf.shelf):
        rep.add("bad_dir", None, shelf=shelf.id)
        return
    root = cfg.archive / shelf.shelf
    if not root.is_dir():
        if versions:
            rep.add("no_shelf", None, detail=f"версий в базе: {len(versions)}", shelf=shelf.id)
        return
    if core is not None:
        rules = android_db.ANDROID_DIR_RE, apk.PACKAGE_RE, android_db.PENDING_DIR_RE, android_fetch.apk_name
        rep.no_sha256 += core.pkg_shelf_check(root, versions, rules, rep.add, (None, shelf.id), ipa.sha256, deep)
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
    if not android_db.ANDROID_DIR_RE.fullmatch(d) or not apk.PACKAGE_RE.fullmatch(v["package"]):
        rep.add("bad_dir", None, d, shelf=sid)
        return
    vd = root / d
    if not vd.is_dir():
        rep.add("no_dir", None, d, shelf=sid)
        return
    if v["role"] in ("pending", "candidate") and not android_db.PENDING_DIR_RE.search(d):  # до решения — не по ссылке /d/
        rep.add("pending_name", None, d, shelf=sid)
    name = android_fetch.apk_name(v["package"], v["version_name"])
    f = vd / name
    if not f.is_file():
        rep.add("no_apk", None, f"{d}/{name}", shelf=sid)
    else:
        if (size := f.stat().st_size) != v["size"]:
            rep.add("apk_size", None, f"{d}/{name}", f"на диске {size}, в базе {v['size']}", shelf=sid)
        if deep:
            if not v["sha256"]:
                rep.no_sha256 += 1
            elif ipa.sha256(f) != v["sha256"]:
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


def _encrypt(snapshot: Path, recipients: Path) -> Path:
    encrypted = snapshot.with_suffix(".db.age")
    try:
        with snapshot.open("rb") as plain, os.fdopen(os.open(
                encrypted, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600), "wb") as sealed:
            subprocess.run(["age", "--encrypt", "--recipients-file", str(recipients)],
                           stdin=plain, stdout=sealed, stderr=subprocess.PIPE, check=True, timeout=120)
    except FileNotFoundError:
        raise BackupError("не найден исполняемый файл age") from None
    except subprocess.TimeoutExpired:
        raise BackupError("истекло время шифрования через age") from None
    except subprocess.CalledProcessError as e:
        # Never log recipient lines, file paths or key material echoed by age.
        reason = "проверьте файл получателей" if b"recipient" in (e.stderr or b"").lower() else "ошибка шифрования"
        raise BackupError(f"не удалось зашифровать снимок через age ({e.returncode}), {reason}") from None
    if not encrypted.stat().st_size:
        raise BackupError("age вернул пустой файл")
    return encrypted


def _publish_snapshot(snapshot: Path, final: Path):
    tmp = None
    try:
        with tempfile.NamedTemporaryFile(dir=final.parent, prefix=f".{final.name}.", suffix=".tmp", delete=False) as f:
            tmp = Path(f.name)
            with snapshot.open("rb") as src:
                shutil.copyfileobj(src, f)
        if tmp.stat().st_size != snapshot.stat().st_size or ipa.sha256(tmp) != ipa.sha256(snapshot):
            raise BackupError("копия снимка базы не совпала с проверенным файлом")
        with suppress(OSError):  # на шаре с noperm права задаёт монтирование
            tmp.chmod(0o600)
        os.replace(tmp, final)
    finally:
        if tmp is not None:
            tmp.unlink(missing_ok=True)


def encrypted_backup(cfg: Config, out: Path, recipients: Path) -> Path:
    out.mkdir(parents=True, exist_ok=True)
    if any(out.iterdir()):
        raise BackupError(f"каталог {out} не пуст — нужен новый или пустой")
    cfg.tmp_dir.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=cfg.tmp_dir, prefix="backup-") as work:
        snapshot = _encrypt(backup(cfg.db, Path(work)), recipients)
        final = out / snapshot.name
        _publish_snapshot(snapshot, final)
        return final


def daily_backup(db: Path, dest: Path, work: Path, day: str, keep: int, *, recipients: Path | None = None) -> Path:
    """Ночной снимок (appshelf-backup.timer): dest/appshelf-<день>.db, хранятся keep последних, чужие файлы dest не
    трогаются. Снимок — локально в work, на шару — готовой копией: SQLite на CIFS пишет ненадёжно. dest должен уже
    быть: при несмонтированной шаре его нет, и снимок не ляжет на локальный диск под пустой точкой монтирования.
    С recipients на шару попадают только файлы .db.age, ротация затрагивает только этот формат."""
    if not dest.is_dir():
        raise BackupError(f"нет каталога {dest} — смонтирована ли шара? Каталог создаётся один раз, при установке")
    suffix = ".age" if recipients is not None else ""
    final = dest / f"appshelf-{day}.db{suffix}"
    if not DAILY_RE.fullmatch(f"appshelf-{day}.db"):
        raise BackupError("неверное имя ночного снимка")
    if core is not None:
        try:
            retire = core.pkg_daily_rotation(dest, final.name, bool(suffix), keep)
        except ValueError as exc:
            raise BackupError(str(exc)) from None
    else:
        existing = sorted(p for p in dest.iterdir()
                          if p.name.endswith(suffix) and DAILY_RE.fullmatch(p.name.removesuffix(suffix)))
        if any(p.is_symlink() or not p.is_file() for p in existing):
            raise BackupError("имя ночного снимка занято ссылкой или файлом неподдерживаемого типа")
        if existing and existing[-1].name > final.name:
            raise BackupError("в каталоге уже есть снимок с более поздней датой — проверьте часы")
        retire = sorted({*existing, final})[:-keep]
    shutil.rmtree(work, ignore_errors=True)
    try:
        snapshot = backup(db, work)
        _publish_snapshot(_encrypt(snapshot, recipients) if recipients else snapshot, final)
    finally:
        shutil.rmtree(work, ignore_errors=True)
    for old in retire:
        old.unlink()
    return final


def _restore_inventory(cfg: Config, c) -> dict[Path, str]:
    accounts = {a.id: a for a in people.all_accounts(c)}
    shelves = {s.id: s for s in android_db.all_shelves(c)}
    if any(a.shelf_next for a in accounts.values()) or any(s.shelf_next for s in shelves.values()):
        raise BackupError("переносится каталог полки — повторите после переноса")
    if core is not None:
        tokens = ({i: cfg.shelf_token(a) for i, a in accounts.items()}, {i: s.shelf for i, s in shelves.items()})
        rules = TOKEN_RE, store.DIR_RE, android_db.ANDROID_DIR_RE, apk.PACKAGE_RE
        try:
            return core.pkg_restore_inventory(c, tokens, rules, android_fetch.apk_name)
        except ValueError as exc:
            raise BackupError(str(exc)) from None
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


def compare_snapshots(before: Path, after: Path) -> dict:
    """Сравнение версий по идентификатору полки, приложению и содержимому. Пути и токены не входят в отчёт."""
    def read(path, side):
        result = {}
        with closing(open_ro(path, any_schema=True)) as c:
            c.execute("BEGIN")
            if core is not None:
                try:
                    return core.pkg_snapshot_read(c, side)
                except ValueError as exc:
                    raise DbError(str(exc)) from None
            for platform, table, shelf, app, label in (
                ("IPA", "versions", "account_id", "app_id", "version"),
                ("APK", "android_versions", "shelf_id", "package", "version_name"),
            ):
                if platform == "APK" and not c.execute(
                        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='android_versions'").fetchone():
                    continue
                fields = {r["name"] for r in c.execute(f"PRAGMA table_info({table})")}
                required = {shelf, app, label, "sha256", "size", "role", "pinned",
                            "source" if platform == "APK" else "external_version_id"}
                if missing := required - fields:
                    version = c.execute("PRAGMA user_version").fetchone()[0]
                    raise DbError(f"--{side} · схема версии {version}, для сравнения в {table} нет полей "
                                  + ", ".join(sorted(missing)))
                for v in c.execute(f"SELECT * FROM {table}"):
                    digest = v["sha256"]
                    identity = digest or (v["external_version_id"] if platform == "IPA" else "", v[label], v["size"])
                    key = (platform, v[shelf], str(v[app]), str(identity))
                    result[key] = {"platform": platform, "shelf": v[shelf], "application": str(v[app]),
                                   "version": v[label], "sha256": digest, "size": v["size"], "role": v["role"],
                                   "pinned": bool(v["pinned"]), "own_file": platform == "APK" and v["source"] == "upload"}
        return result

    older, newer = read(before, "before"), read(after, "after")
    if core is not None:
        return core.pkg_snapshot_compare(older, newer)
    removed = [older[key] for key in sorted(older.keys() - newer.keys())]
    added = [newer[key] for key in sorted(newer.keys() - older.keys())]
    changes = [{"before": older[key], "after": newer[key]} for key in sorted(older.keys() & newer.keys())
               if older[key] != newer[key]]
    groups = {}
    for phase, records in (("before", older), ("after", newer)):
        for key, row in records.items():
            group = groups.setdefault(key[:3], {"before": [], "after": []})
            group[phase].append(row)
    apps = []
    for (platform, shelf, app), group in sorted(groups.items()):
        accepted = {"current", "previous", "kept"}
        old = [v for v in group["before"] if v["role"] in accepted]
        saved = [v for v in group["after"] if v["role"] in accepted]
        lost = [v for v in old if not any((v["sha256"], v["version"], v["size"]) ==
                                         (s["sha256"], s["version"], s["size"]) for s in saved)]
        apps.append({"platform": platform, "shelf": shelf, "application": app,
                     "current": next((v["version"] for v in saved if v["role"] == "current"), None),
                     "available": [v["version"] for v in saved],
                     "pending": [v["version"] for v in group["after"] if v["role"] not in accepted],
                     "lost_last_accepted": bool(old and not saved),
                     "lost_pinned": [v["version"] for v in lost if v["pinned"]],
                     "lost_uploads": [v["version"] for v in lost if v["own_file"]]})
    return {"applications": apps, "removed": removed, "added": added, "changed": changes,
            "removed_bytes": sum(item["size"] for item in removed),
            "added_bytes": sum(item["size"] for item in added)}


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
    remaining, estimate = _restore_files(files, source, archive, snapshot.stat().st_size)
    volume = archive
    while not volume.exists():
        volume = volume.parent
    return remaining, RestoreSpace(*estimate, shutil.disk_usage(volume).free)


def _restore_files(files, source: Path, archive: Path, database_size: int):
    if core is not None:
        try:
            return core.pkg_restore_plan(files, source, archive, database_size, ipa.sha256)
        except ValueError as exc:
            raise BackupError(str(exc)) from None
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
    peak = max(peak, growth + database_size)
    return remaining, (len(files) + 1, total + database_size, reused, total + database_size - reused, peak)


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
        try:
            (out / marker.name).unlink()
        except OSError:
            log.warning("Набор опубликован, служебный маркер остался. Проверка: appshelf check --db "
                        "<набор>/appshelf.db --archive <набор>/pub --deep")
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
        try:
            if core is not None:
                digest = core.pkg_build_digest(parts)
            else:
                h = hashlib.sha256()
                for p in parts:
                    h.update(p.read_bytes())
                digest = h.hexdigest()
        except FileNotFoundError:  # исходников этой сборки в выложенном коде нет — сверять не с чем
            continue
        stamp = bin_dir / f"{name}.src-sha256"
        executable = tool if name == "ipatool" else bin_dir / name
        if not executable.is_file() or not os.access(executable, os.X_OK):
            lines.append(f"{name}: исполняемый файл отсутствует или недоступен — пересоберите")
            continue
        try:
            built = datetime.fromtimestamp(stamp.stat().st_mtime, timezone.utc).date()
            same = stamp.read_text(encoding="ascii", errors="replace").strip() == digest
        except FileNotFoundError:
            lines.append(f"{name}: не собран")
            continue
        line = f"{name}: собран {built}" + (" из выложенных исходников" if same else
                                             " НЕ из выложенных исходников — пересоберите")
        if (today - built).days > REBUILD_DAYS:
            line += f"; старше {REBUILD_DAYS} дней"
        lines.append(line)
    return lines + ["пересборка — после DSA openssl или раз в квартал: bash deploy/build-ipatool.sh (со своей машины)"]


def build_inventory(cfg: Config, now: datetime) -> dict:
    bin_dir = cfg.ipatool_bin.parent
    release_dir = (bin_dir / "releases").resolve()
    current = (bin_dir / "current").resolve()
    dirs = [p for p in release_dir.glob("release.*") if p.is_dir() and not p.is_symlink()
            and all((p / name).is_file() for name in ("ipatool", "ipatool-auth"))]
    proc = Path("/proc")
    running, complete = set(), proc.is_dir()
    for pid in proc.glob("[0-9]*"):
        try:
            path = Path(str((pid / "exe").readlink()).removesuffix(" (deleted)"))
        except PermissionError:
            complete = False
            continue
        except OSError:
            continue
        if path.parent in dirs:
            running.add(path.parent.name)
    if core is not None:
        return core.pkg_release_report(dirs, current, running, complete, now.timestamp())
    dates = {p.name: p.stat().st_mtime for p in dirs}
    dirs.sort(key=lambda p: (dates[p.name], p.name), reverse=True)
    previous = next((p.name for p in dirs if p != current and
                     (current.name not in dates or dates[p.name] <= dates[current.name])), None)

    def release_size(directory):
        # pathlib.rglob silently suppresses PermissionError.
        total = 0
        with os.scandir(directory) as entries:
            for entry in entries:
                if entry.is_dir(follow_symlinks=False):
                    total += release_size(entry.path)
                elif entry.is_file(follow_symlinks=False):
                    total += entry.stat(follow_symlinks=False).st_size
        return total

    releases = []
    for folder in dirs:
        size = release_size(folder)
        created = datetime.fromtimestamp(dates[folder.name], timezone.utc)
        releases.append({"release": folder.name, "size": size, "age_days": max(0, (now - created).days),
                         "current": folder == current, "previous_candidate": folder.name == previous,
                         "in_use": True if folder.name in running else False if complete else None})
    return {"size": sum(r["size"] for r in releases), "releases": releases}


def outside_archive(cfg: Config, path: Path) -> None:
    """Снимок внутри архива Apache раздал бы через /d/ без входа по предсказуемому имени: токены всех полок, адреса
    Apple ID, соль и хэш PIN."""
    if path.resolve().is_relative_to(cfg.archive.resolve()):
        raise BackupError(f"{path} — внутри архива {cfg.archive}, а его раздаёт Apache: снимки — вне архива")
