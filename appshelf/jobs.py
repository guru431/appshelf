"""Задания и общий путь скачивания версии (spec 2026-10-05 §7, 2026-10-08 §8). Обработчик — поток в appshelf-web;
ночная проверка (nightly.py) вызывает fetch_version в своём процессе. Каталоги tmp/web и tmp/nightly у каждого
свои. Всё — по Apple ID: свой ipatool (Env.tools), своя полка в архиве (cfg.shelf_root)."""
from __future__ import annotations

import hashlib
import json
import os
import plistlib
import re
import shutil
import sys
import threading
import time
import traceback
from contextlib import ExitStack, contextmanager, suppress
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable

from ._native import core
from . import ipa, notify, people, removed, store
from .android import db as android_db, fetch as android_fetch, fourpda, play, sources as android_sources
from .config import GB, Config
from .ipatool import IpatoolError, LicenseNotFound, SessionExpired, gate_path, hold, try_lock

RESERVE = 3 * GB         # неприкосновенный запас места: архив — общая шара
FREE_MIN = RESERVE + GB  # + 1 ГБ на файл: размер IPA до скачивания неизвестен
BANNER_FREE = RESERVE    # баннер на каталоге
SAFE_RE = re.compile(r"[^A-Za-z0-9._-]")
EXPIRED_SUBJECT = "appshelf: нужен вход в Apple ID"
LOW_SPACE_SUBJECT = f"appshelf: мало места на {notify.HOST}"
REMOVE_LOCK_WAIT = 10.0  # идёт вызов ipatool этого Apple ID — ждём, как вход; скачивание отсекает проверка заданий
NOT_PURCHASED = "этого приложения нет в покупках Apple ID — проверьте ссылку или ID"
ACCOUNT_GONE = "Apple ID удалён"
INTERACTIVE_BATCH = 8   # после восьми действий — один шаг фоновой проверки, чтобы она тоже продвигалась
DELETED_HOME = ".deleted-"  # accounts/.deleted-<id> — HOME удаляемого Apple ID (_remove, Worker.recover)
# state: надгробие Apple ID, удалённого этой базой (id не повторяются — AUTOINCREMENT): его HOME, появившийся после
# удаления (вызов ipatool, начатый раньше), Worker.recover удаляет; HOME прочих id без строки — нет
BURIED = "account_deleted:"


class LowSpace(Exception):
    pass


class ArchiveUnavailable(Exception):
    """Каталога архива нет: шара не смонтирована. Писать под пустую точку монтирования — забить локальный диск."""


class AccountBusy(Exception):
    """У Apple ID идёт задание или вызов ipatool: удали его сейчас — каталог полки и HOME появятся снова без хозяина."""


class LastOwnerAccount(Exception):
    """Последний Apple ID владельца: с ним удалился бы и владелец — сервер остался бы без него."""


class LinkRefused(Exception):
    """«Связать» не по правилам: у уходящего есть Apple ID (к другому участнику он не переходит никогда) или одного
    из участников уже нет."""


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def free_bytes(path: Path) -> int:
    return shutil.disk_usage(path).free


def _archive(cfg: Config) -> Path:
    if not cfg.archive.is_dir():
        # без пути: текст доходит до карточек и писем, а путь архива — внутренний (он есть в appshelf.env)
        raise ArchiveUnavailable("архив недоступен — смонтирован ли он?")
    return cfg.archive


def free_space(env: Env) -> int:
    """Меньшее из свободного места: локальный tmp (скачивание) и архив (может быть сетевой шарой)."""
    # tmp может быть отдельной точкой монтирования; до первого скачивания каталога ещё нет.
    local = env.cfg.tmp_dir if env.cfg.tmp_dir.is_dir() else env.cfg.data_dir
    return min(env.disk_free(local), env.disk_free(_archive(env.cfg)))


def check_user(cfg: Config) -> None:
    """Запуск только от владельца accounts/ (appshelf). У root ipatool подмешивает в ключ учётки product_uuid — ни одна
    учётка не расшифруется, и ночь пометила бы все Apple ID «вход истёк»; файлы базы, созданные root, служба потом
    не откроет."""
    euid = getattr(os, "geteuid", lambda: None)()
    if euid is None:  # Windows: тесты
        return
    try:
        owner = cfg.accounts_dir.stat().st_uid
    except FileNotFoundError:
        owner = euid
    if euid == 0 or euid != owner:
        raise SystemExit("appshelf: запускайте от пользователя appshelf — sudo -u appshelf … "
                         "или systemctl start appshelf-nightly")


@contextmanager
def nightly_lock(cfg: Config):
    """Замок ночной проверки на весь её прогон; yield True — взяли, значит другой проверки нет.
    Ядро снимает flock со смертью процесса, поэтому свободный замок = упавшая проверка не идёт."""
    cfg.data_dir.mkdir(parents=True, exist_ok=True)
    fd = os.open(cfg.data_dir / "nightly.lock", os.O_RDWR | os.O_CREAT, 0o600)
    try:
        yield try_lock(fd)
    finally:
        os.close(fd)


@dataclass
class Env:
    cfg: Config
    tools: Callable[[people.Account], object]      # ipatool Apple ID: ipatool.for_account(cfg, acct) или подмена
    now: Callable[[], str] = now_iso
    send: Callable[[str, str, str], None] = notify.send_mail
    disk_free: Callable[[Path], int] = free_bytes
    sources: object = None                          # источники APK: android.sources.Sources или подмена


def describe(e: Exception) -> str:
    """Текст ошибки для карточки и jobs.error (пароль сюда не попадает: вход — не задание)."""
    if isinstance(e, LicenseNotFound):
        return "у Apple ID нет лицензии на это приложение"
    if isinstance(e, IpatoolError):
        return f"ipatool: {e.message}"[:500]
    if isinstance(e, (LowSpace, ArchiveUnavailable, ipa.IpaError)):
        return str(e)[:500]
    if isinstance(e, OSError) and (e.filename is not None or e.filename2 is not None or isinstance(e, shutil.Error)):
        # путь в архиве несёт токен полки, а текст видят на карточке — только причина (как android/net.py)
        return f"{type(e).__name__}: {e.strerror or 'сбой файловой операции'}"[:500]
    return f"{type(e).__name__}: {e}"[:500]


def stub(c, aid: int, app_id: int) -> bool:
    """Добавлено по ссылке или ID, и лицензию Apple не подтвердил — в справочнике ID или нет."""
    return store.unconfirmed(c, aid, app_id)


def app_failed(c, aid: int, app_id: int, e: Exception, now: str) -> None:
    """Ошибка скачивания — у карточки. Есть рабочая версия — приложение остаётся «ok», ошибка — строкой «не удалось
    обновить»: ставить можно, повторит ночь или «Проверить обновление» (итог проверки — error). Добавленное по ссылке
    без лицензии — nolicense (повторять бесполезно) и отметка «нет лицензии» (на «Удалённых» — «нет в аккаунте»)."""
    if isinstance(e, LicenseNotFound) and stub(c, aid, app_id):
        store.set_app_status(c, aid, app_id, "nolicense", NOT_PURCHASED)
        with suppress(store.AccountGone):  # Apple ID удалили, пока шёл запрос, — отмечать нечего
            store.mark_no_license(c, aid, app_id, now)
    elif store.current_version(c, aid, app_id) is not None:
        store.set_app_status(c, aid, app_id, "ok", describe(e))
        store.set_checked(c, aid, app_id, now, "error")
    else:
        store.set_app_status(c, aid, app_id, "error", describe(e))


def mark_expired(env: Env, c, acct) -> None:
    """Токен Apple ID истёк: его задания ждут входа. Письмо — только владельцу о его Apple ID, одно на эпизод;
    участники видят баннер в панели и раздел «Требует входа» еженедельного письма (nightly.digests)."""
    people.set_expired(c, acct.id, env.now())
    mail_expired(env, c, acct)


def mail_expired(env: Env, c, acct) -> None:
    if people.is_owner_account(c, acct):
        notify.once_for(lambda: people.claim_expired_mail(c, acct.id, env.now()),
                        lambda: people.release_expired_mail(c, acct.id), EXPIRED_SUBJECT,
                        f"Токен App Store для {acct.email} истёк: публикация и ночная проверка этого Apple ID стоят, "
                        f"задания ждут.\nВойти: {env.cfg.public_base}/apple\n", env.send, env.cfg.mail_to)


def low_space(env: Env, c, e: LowSpace) -> None:
    notify.once(c, notify.LOW_SPACE_KEY, LOW_SPACE_SUBJECT, f"{e}\nКаталог: {env.cfg.public_base}/\n",
                env.send, env.cfg.mail_to, env.now())


def refresh_history(env: Env, c, acct) -> int:
    return store.upsert_purchases(c, acct.id, env.tools(acct).list_purchases(), env.now())


def version_dir_name(c, aid: int, root: Path, app_id: int, version: str, external_id: str) -> str:
    """<app_id>-<version>; занято (версия этого Apple ID в базе или каталог на диске) — с external id, затем -2, -3…
    Каталог на диске без строки не перезаписываем: его может ещё удалять завершающееся снятие с публикации
    (store.unpublish удаляет каталоги после COMMIT). Остаток жёсткого падения между os.replace и COMMIT поэтому
    остаётся сиротой на полке."""
    if core is not None:
        return core.version_dir_name(c, store.dir_in_use, aid, root, app_id, version, external_id)
    base = f"{app_id}-{SAFE_RE.sub('_', version) or 'v'}"
    name, n = base, 1
    while store.dir_in_use(c, aid, name) or (root / name).exists():
        name = f"{base}-{SAFE_RE.sub('_', external_id)}" if n == 1 else f"{base}-{n}"
        n += 1
    return name


def fetch_version(env: Env, c, acct, app_id: int, work_root: Path) -> str:
    """Скачать последнюю версию на полку Apple ID. "updated" — новая current, "same" — такая уже есть.
    На сервере качается один IPA за раз (download_lock): иначе два скачивания вместе пройдут проверку места."""
    cfg = env.cfg
    with hold(cfg.download_lock):
        fresh = people.get_account(c, acct.id)  # каталог полки мог переехать, пока ждали замок (move_shelf)
        if fresh is None:  # Apple ID удалили, пока ждали замок: каталог полки в архиве заново не создаём
            raise store.AccountGone(acct.id)
        acct = _finish_move(cfg, c, fresh)
        if not store.has_app(c, acct.id, app_id):  # сняли с публикации, пока ждали замок: не держать его скачиванием
            raise store.AppGone(app_id)
        free = free_space(env)
        if free < FREE_MIN:
            raise LowSpace(f"мало места: свободно {free / GB:.1f} ГБ, для скачивания нужно {FREE_MIN / GB:g} ГБ")
        root = cfg.shelf_root(acct)
        root.mkdir(exist_ok=True)
        root.chmod(0o711)  # UMask служб 0077, а в каталог Apple ID заходит Apache (www-data)
        work = work_root / f"dl-{acct.id}-{app_id}"
        shutil.rmtree(work, ignore_errors=True)
        work.mkdir(parents=True)
        try:
            src = env.tools(acct).download(app_id, work)
            info = ipa.read_info(src)
            if info.item_id != app_id:
                raise ipa.IpaError(f"в IPA itemId {info.item_id}, ожидался {app_id}")
            if info.title and info.bundle_id:
                store.fill_names(c, acct.id, app_id, info.title, info.bundle_id)  # добавленное по ссылке — с именем
            store.set_downloaded(c, acct.id, app_id, info.version, env.now())
            cur = store.current_version(c, acct.id, app_id)
            repair = cur is not None and cur["external_version_id"] == info.external_version_id
            if repair and ipa_complete(cfg, acct, cur):
                notify.reset(c, notify.LOW_SPACE_KEY)  # архиву не нужна ещё одна копия
                store.set_app_status(c, acct.id, app_id, "ok")
                return "same"
            size = src.stat().st_size
            digest = ipa.sha256(src)  # по локальному файлу в tmp: с шары читать вдвое дольше
            free = env.disk_free(_archive(cfg))  # размер теперь известен: запас шары не трогаем и большим IPA
            if free - size < RESERVE:
                raise LowSpace(f"мало места в архиве: свободно {free / GB:.1f} ГБ, IPA — {size / GB:.1f} ГБ, "
                               f"запас — {RESERVE // GB} ГБ")
            notify.reset(c, notify.LOW_SPACE_KEY)  # tmp и архив вместят версию — эпизод закончился
            name = version_dir_name(c, acct.id, root, app_id, info.version, info.external_version_id)
            final, partial = root / name, root / f".{name}.partial"
            shutil.rmtree(partial, ignore_errors=True)
            try:
                partial.mkdir(parents=True)
                shutil.move(src, partial / "app.ipa")  # tmp локально, архив на шаре: os.replace дал бы EXDEV
                (partial / "icon.png").write_bytes(ipa.extract_icon(partial / "app.ipa"))
                (partial / "manifest.plist").write_bytes(ipa.manifest(
                    cfg.shelf_url(acct, name, "app.ipa"), cfg.shelf_url(acct, name, "icon.png"),
                    info.bundle_id, info.version, info.title))
                for f in partial.iterdir():
                    f.chmod(0o644)  # UMask служб 0077, а файлы отдаёт Apache (www-data)
                partial.chmod(0o755)
                os.replace(partial, final)
                version = store.NewVersion(
                    version=info.version, build=info.build, external_version_id=info.external_version_id,
                    min_ios=info.min_ios, device_family=info.device_family, size=size, dir=name,
                    built=info.built, sha256=digest)
                if repair:
                    store.repair_version(c, acct.id, root, app_id, cur, version)
                else:
                    store.add_version(c, acct.id, root, app_id, version, env.now())
            except BaseException:
                # обрыв шары, ENOSPC, «database is locked», сняли с публикации (AppGone): строки версии нет, а
                # .partial с частью IPA или каталог без строки потом не убрал бы никто
                shutil.rmtree(partial, ignore_errors=True)
                shutil.rmtree(final, ignore_errors=True)
                raise
            return "same" if repair else "updated"
        finally:
            shutil.rmtree(work, ignore_errors=True)


def ipa_complete(cfg, acct, version) -> bool:
    root = cfg.shelf_root(acct) / version["dir"]
    if core is not None:
        return core.ipa_complete(root, version["size"])
    app = root / "app.ipa"
    return (app.is_file() and app.stat().st_size == version["size"]
            and all((root / name).is_file() and (root / name).stat().st_size > 0
                    for name in ("icon.png", "manifest.plist")))


def unpublish(cfg: Config, c, acct, app_id: int, snapshot: str | None = None) -> bool:
    """Снять с публикации. Архив недоступен — ArchiveUnavailable и ничего не тронуто: файлы остались бы на шаре без
    строк, и удалить их из панели было бы нечем. Добавленное по ссылке, лицензию на которое Apple не подтвердил,
    уходит и из «Покупок»."""
    with shelf_change(cfg, c, acct) as fresh:
        if fresh is None or not store.unpublish(c, fresh.id, cfg.shelf_root(fresh), app_id, snapshot):
            return False
        if stub(c, fresh.id, app_id):
            store.drop_purchase(c, fresh.id, app_id)
        return True


@contextmanager
def shelf_change(cfg: Config, c, acct):
    """Файловое изменение полки — под общим замком скачивания/переноса, с её актуальным каталогом."""
    try:
        with hold(cfg.download_lock, REMOVE_LOCK_WAIT):
            _archive(cfg)
            yield _finish_move(cfg, c, people.get_account(c, acct.id))
    except IpatoolError as e:
        raise AccountBusy(acct.email) from e


def pin_version(cfg: Config, c, acct, app_id: int, version_id: int, snapshot: str | None = None,
                *, confirm_drop: bool = False) -> bool:
    with shelf_change(cfg, c, acct) as fresh:
        return fresh is not None and store.pin_version(c, fresh.id, cfg.shelf_root(fresh), app_id, version_id, snapshot,
                                                        confirm_drop=confirm_drop)


def unpin_version(cfg: Config, c, acct, app_id: int, version_id: int, snapshot: str | None = None,
                  *, confirm_drop: bool = False) -> bool:
    with shelf_change(cfg, c, acct) as fresh:
        return fresh is not None and store.unpin_version(c, fresh.id, cfg.shelf_root(fresh), app_id, version_id, snapshot,
                                                          confirm_drop=confirm_drop)


def remove_version(cfg: Config, c, acct, app_id: int, version_id: int, snapshot: str) -> bool:
    with shelf_change(cfg, c, acct) as fresh:
        return fresh is not None and store.remove_version(c, fresh.id, cfg.shelf_root(fresh), app_id,
                                                         version_id, snapshot)


class RemovalChanged(Exception):
    """Последствия удаления изменились после показа подтверждения."""


def account_removal(c, uid: int, *, aid: int | None = None, gid: int | None = None):
    apple = [a.id for a in people.accounts_of(c, uid)]
    google = [g.id for g in people.google_of(c, uid)]
    last = len(apple) + len(google) == 1
    shelf = android_db.shelf_for_user(c, uid)
    apps, versions = [], []
    if core is not None:
        return core.account_removal(c, store, uid, aid, gid, (apple, google), shelf.id if shelf else None)
    if last and shelf is not None:
        apps = sorted(r[0] for r in c.execute("SELECT package FROM android_apps WHERE shelf_id=?", (shelf.id,)))
        versions = sorted(store.version_snapshot(r) for r in c.execute(
            "SELECT * FROM android_versions WHERE shelf_id=?", (shelf.id,)))
    use = sorted(tuple(r) for r in c.execute(
        "SELECT shelf_id, package FROM android_apps WHERE source='play' AND google_account_id=?", (gid,))) if gid else []
    ipa_versions = sorted(store.version_snapshot(r) for r in c.execute(
        "SELECT * FROM versions WHERE account_id=?", (aid,))) if aid else []
    value = store.snapshot([uid, aid, gid, sorted(apple), sorted(google), shelf.id if shelf else None,
                            apps, versions, use, ipa_versions])
    return value, last, len(apps), len(use)


def remove_account(cfg: Config, c, acct, snapshot: str | None = None) -> None:
    """Apple ID целиком: строки полки, каталог в архиве, HOME ipatool (учётка и cookies). Был последним у
    человека — удаляется и человек. Архив недоступен — ArchiveUnavailable и ничего не удалено: IPA с данными
    покупателя не должен остаться без хозяина. Идёт задание или вызов ipatool этого Apple ID — AccountBusy.
    Последний Apple ID владельца — LastOwnerAccount: проверка здесь, под транзакцией, — два удаления разных его
    полок в один момент оба видели бы «не последний»."""
    def last_owner_id():
        fresh = people.get_account(c, acct.id)
        last = [a.id for a in people.accounts_of(c, acct.user_id)] == [acct.id]
        if last and people.is_owner_account(c, acct):
            raise LastOwnerAccount(acct.email)
        if snapshot is not None and (fresh is None or fresh.user_id != acct.user_id
                                     or account_removal(c, acct.user_id, aid=acct.id)[0] != snapshot):
            raise RemovalChanged()

    _remove(cfg, c, [acct], last_owner_id)


def _remove(cfg: Config, c, accts, check: Callable[[], None] = lambda: None, user_id: int | None = None) -> None:
    """Apple ID под замками их ipatool, строки — одной транзакцией: обработчик не возьмёт задание посередине, и
    занятость любого — AccountBusy до удаления первого. Каталоги полок — по строкам из той же транзакции:
    rotate-token мог перенести полку, пока ждали замок. Участник уходит, когда у него не осталось ни Apple ID, ни
    Google-аккаунтов (spec 2026-10-28 §4); user_id — участник целиком: и его Google-аккаунты."""
    _archive(cfg)
    locks = [cfg.locks_dir / f"{a.id}.lock" for a in accts]
    with ExitStack() as held:
        try:
            held.enter_context(hold(cfg.download_lock, REMOVE_LOCK_WAIT))
            if user_id is not None:
                held.enter_context(_google_owner_lock(cfg))
        except IpatoolError as e:
            raise AccountBusy("Android-полка") from e
        for a, lock in zip(accts, locks):
            try:
                held.enter_context(hold(lock, REMOVE_LOCK_WAIT))
            except IpatoolError as e:  # hold не дождался вызова ipatool этого Apple ID
                raise AccountBusy(a.email) from e
        marked: list[tuple[Path, Path]] = []  # (HOME, его метка удаления) — вернуть, если COMMIT не прошёл
        try:
            with store.tx(c):
                busy = next((a for a in accts if store.account_running(c, a.id)), None)
                if busy is not None:
                    raise AccountBusy(busy.email)
                check()
                fresh = [a for a in (people.get_account(c, a.id) for a in accts) if a is not None]
                uids = dict.fromkeys([a.user_id for a in fresh] + ([user_id] if user_id is not None else []))
                removing = {a.id for a in fresh}
                for uid in uids:
                    last = user_id is not None or not people.google_of(c, uid) and not any(
                        a.id not in removing for a in people.accounts_of(c, uid))
                    shelf = android_db.shelf_for_user(c, uid)
                    if last and shelf is not None and _android_running(c, shelf.id):
                        raise AccountBusy("Android-полка")
                for a in fresh:
                    store.delete_shelf(c, a.id)
                    c.execute("DELETE FROM accounts WHERE id=?", (a.id,))
                    c.execute("INSERT OR REPLACE INTO state(key, value) VALUES (?, '')", (f"{BURIED}{a.id}",))
                gids = []
                if user_id is not None:
                    gids = [g.id for g in people.google_of(c, user_id)]
                    if any(_google_running(c, gid) for gid in gids):
                        raise AccountBusy("Google Play")
                    c.execute("DELETE FROM google_accounts WHERE user_id=?", (user_id,))
                for gid in gids:
                    _google_apps_gone(c, gid)
                gone = [s for s in (_drop_user_if_empty(c, uid) for uid in uids) if s is not None]
                # HOME — под метку последним шагом: Worker.recover удаляет только помеченные и без строки Apple ID,
                # а сбой до COMMIT (строка осталась) возвращает имя — здесь или при старте
                for a in fresh:
                    home = cfg.accounts_dir / str(a.id)
                    mark = home.with_name(f"{DELETED_HOME}{a.id}")
                    if home.is_dir():
                        if mark.exists():  # след прежнего неудачного удаления: учётка в HOME — новее
                            shutil.rmtree(mark)
                        home.replace(mark)
                        marked.append((home, mark))
        except BaseException:
            for home, mark in reversed(marked):
                try:
                    mark.replace(home)
                except OSError as e:  # вернёт Worker.recover при старте: строка Apple ID осталась
                    print(f"appshelf: HOME Apple ID №{home.name} не возвращён: {e.strerror}", file=sys.stderr)
            raise
        for shelf in gone:
            _drop_android_dirs(cfg, shelf)
        for uid in uids:
            if people.get_user(c, uid) is None:
                from .android.uploads import Uploads
                Uploads(cfg).remove_user(c, uid)
                fourpda.Sessions(cfg).forget(uid)
        for gid in gids:
            play.disconnect(cfg, gid)  # вместе с незавершёнными поколениями токена, под замком подключения
        for a in fresh:
            store.rmtree_logged(cfg.shelf_root(a), f"полка Apple ID №{a.id}")
            if a.shelf_next:  # перенос прервался после переименования каталога
                store.rmtree_logged(cfg.archive / a.shelf_next, f"полка Apple ID №{a.id}")
        for _, mark in marked:
            store.rmtree_logged(mark)
    for lock in locks:
        _drop_lock(lock)


def _drop_user_if_empty(c, uid: int):
    """В транзакции вызывающего: у участника не осталось аккаунтов — строка участника и его Android-полки прочь (spec
    2026-10-28 §4: полка — у участника). Ушла полка — она (каталоги — вызывающему после COMMIT), иначе None."""
    if people.has_apple(c, uid) or people.google_of(c, uid):
        return None
    people.delete_user_row(c, uid)
    shelf = android_db.shelf_for_user(c, uid)
    if shelf is not None:
        android_db.delete_shelf(c, shelf.id)
    return shelf


def _drop_android_dirs(cfg: Config, shelf) -> None:
    store.rmtree_logged(cfg.archive / shelf.shelf, f"Android-полка №{shelf.id}")
    if shelf.shelf_next:
        store.rmtree_logged(cfg.archive / shelf.shelf_next, f"Android-полка №{shelf.id}")


def _drop_lock(lock) -> None:
    """Файл блокировки и её очереди. Открыт другим процессом — останется пустым, Apple ID уже нет."""
    for path in (lock, gate_path(lock)):
        try:
            path.unlink(missing_ok=True)
        except OSError:
            pass


def drop_account_files(cfg: Config, aid: int) -> None:
    """HOME ipatool и блокировка Apple ID, строки которого уже нет (удалили посреди входа)."""
    shutil.rmtree(cfg.accounts_dir / str(aid), ignore_errors=True)
    _drop_lock(cfg.locks_dir / f"{aid}.lock")


def user_removal(c, uid: int):
    shelf = android_db.shelf_for_user(c, uid)
    apple = [(a.id, a.shelf, a.shelf_next) for a in people.accounts_of(c, uid)]
    google = sorted(g.id for g in people.google_of(c, uid))
    if core is not None:
        return core.user_removal(c, store, uid, apple, google, (shelf.id, shelf.shelf, shelf.shelf_next) if shelf else None)
    apps, versions = [], []
    for aid, *_ in apple:
        apps.extend((aid, r[0]) for r in c.execute("SELECT app_id FROM apps WHERE account_id=?", (aid,)))
        versions.extend(store.version_snapshot(r) for r in c.execute(
            "SELECT * FROM versions WHERE account_id=?", (aid,)))
    if shelf:
        apps.extend((0, r[0]) for r in c.execute("SELECT package FROM android_apps WHERE shelf_id=?", (shelf.id,)))
        versions.extend(store.version_snapshot(r) for r in c.execute(
            "SELECT * FROM android_versions WHERE shelf_id=?", (shelf.id,)))
    return store.snapshot([uid, sorted(apple), google, [shelf.id, shelf.shelf, shelf.shelf_next] if shelf else None,
                           sorted(apps), sorted(versions)]), len(apps), len(versions)


def remove_user(cfg: Config, c, uid: int, snapshot: str | None = None) -> None:
    """Человек со всеми Apple ID, Google-аккаунтами и Android-полкой — разом (_remove), и участник без Apple ID тоже:
    задание или вызов ipatool у любого его Apple ID — AccountBusy, и не удалено ничего."""
    def check():
        if snapshot is not None and snapshot != user_removal(c, uid)[0]:
            raise RemovalChanged()

    _remove(cfg, c, people.accounts_of(c, uid), check, user_id=uid)


class GoogleOwnershipChanged(Exception):
    pass


def _google_owner_lock(cfg: Config):
    return hold(cfg.locks_dir / "google-owner.lock", REMOVE_LOCK_WAIT)


@contextmanager
def google_guard(cfg: Config, c, gid: int, user_id: int | None):
    """Связывание, удаление и правки Play сериализуются до изменений базы и файлов."""
    with ExitStack() as held:
        try:
            held.enter_context(_google_owner_lock(cfg))
        except IpatoolError as e:
            raise AccountBusy(f"Google-аккаунт №{gid}") from e
        google = people.get_google(c, gid)
        if user_id is not None and (google is None or google.user_id != user_id):
            raise GoogleOwnershipChanged()
        yield google


def remove_google(cfg: Config, c, gid: int, user_id: int | None = None, *, snapshot: str | None = None) -> bool:
    """Google-аккаунт; был последним аккаунтом участника — уходят и участник, и его Android-полка (True). Полка
    уходит — под замком скачивания, как rotate_shelf: store_apk не пишет в удаляемый каталог; не дождались или у
    полки либо аккаунта (включая публичную полку) идёт задание — AccountBusy. Архив недоступен при удалении личной
    полки — ArchiveUnavailable, и не удалено ничего. Уже удалён — False."""
    with ExitStack() as held:
        try:
            held.enter_context(hold(cfg.download_lock, REMOVE_LOCK_WAIT))
        except IpatoolError as e:
            raise AccountBusy(f"Google-аккаунт №{gid}") from e
        g = held.enter_context(google_guard(cfg, c, gid, user_id))
        if g is None:
            return False
        if android_db.shelf_for_user(c, g.user_id) is not None:
            _archive(cfg)
        with store.tx(c):
            if snapshot is not None and account_removal(c, g.user_id, gid=gid)[0] != snapshot:
                raise RemovalChanged()
            if _google_running(c, gid):
                raise AccountBusy(g.email)
            _google_apps_gone(c, gid)
            c.execute("DELETE FROM google_accounts WHERE id=?", (gid,))
            last = not people.has_apple(c, g.user_id) and not people.google_of(c, g.user_id)
            shelf = android_db.shelf_for_user(c, g.user_id)
            if last and shelf is not None and _android_running(c, shelf.id):
                raise AccountBusy(g.email)
            gone = _drop_user_if_empty(c, g.user_id)
        if gone is not None:
            _drop_android_dirs(cfg, gone)
        if last:
            from .android.uploads import Uploads
            Uploads(cfg).remove_user(c, g.user_id)
            fourpda.Sessions(cfg).forget(g.user_id)
        play.disconnect(cfg, gid)
    return last


def _google_running(c, gid: int) -> bool:
    """Включая задание публичной полки, уже взятое обработчиком и ещё ждущее замка скачивания."""
    return c.execute(f"SELECT 1 FROM android_jobs j WHERE j.status='running' AND {android_db.JOB_ACCOUNT}=? LIMIT 1",
                     (gid,)).fetchone() is not None


def _google_apps_gone(c, gid: int) -> None:
    """Существующие APK остаются доступны, но источник удалённого аккаунта больше не проверяется."""
    for app in c.execute("SELECT * FROM android_apps WHERE source='play' AND google_account_id=?", (gid,)).fetchall():
        current = android_db.has_current(c, app["shelf_id"], app["package"])
        note = android_fetch._notice(app["last_error"]) if current else ""
        android_db.set_status(c, app["shelf_id"], app["package"], "ok" if current else "error",
                              (note + "\n" if note else "") + android_sources.ACCOUNT_GONE)


def link_conflicts(c, keep_uid: int, gone_uid: int) -> tuple[list[dict], str]:
    """Подтверждение относится к обеим историям, включая закрепления и решения по подписи."""
    rows = []
    src, dst = android_db.shelf_for_user(c, gone_uid), android_db.shelf_for_user(c, keep_uid)
    if src is None or dst is None:
        return [], ""

    if core is not None:
        rows = core.link_conflicts(c, src.id, dst.id)
    else:
        def history(sid, pkg):
            return [dict(v) for v in c.execute("SELECT * FROM android_versions WHERE shelf_id=? AND package=? ORDER BY id",
                                               (sid, pkg))]

        for app in c.execute("SELECT a.* FROM android_apps a JOIN android_apps b ON a.package=b.package "
                             "WHERE a.shelf_id=? AND b.shelf_id=? ORDER BY a.package", (src.id, dst.id)):
            pkg = app["package"]
            versions, kept = history(src.id, pkg), history(dst.id, pkg)
            current = next((v for v in kept if v["role"] == "current"), None)
            known = {v["sha256"] for v in kept}
            for v in versions:
                v["eligible"] = bool(current and v["role"] not in ("pending", "candidate") and v["sha256"] not in known
                                     and v["signer"] == current["signer"] and v["version_code"] <= current["version_code"])
                known.add(v["sha256"])
            rows.append({"package": pkg, "name": app["name"], "paid": app["paid"], "versions": versions, "kept": kept,
                         "current": current, "count": len(versions), "pinned": sum(v["pinned"] for v in versions)})
    digest = hashlib.sha256(json.dumps(rows, sort_keys=True).encode()).hexdigest() if rows else ""
    return rows, digest


def link_space(cfg, c, keep_uid: int, gone_uid: int, selected=(), *, disk_free=None) -> dict | None:
    src, dst = android_db.shelf_for_user(c, gone_uid), android_db.shelf_for_user(c, keep_uid)
    if src is None or dst is None:
        return None
    root = _archive(cfg)
    if core is not None:
        result = core.link_space(
            c, src.id, dst.id, list(selected),
            lambda v: _link_destination(c, root / src.shelf, root / dst.shelf, dst.id, v),
            lambda: disk_free(root) if disk_free is not None else shutil.disk_usage(root).free, RESERVE)
        if result is None:
            raise LinkConfirmationChanged()
        return result
    versions = c.execute("""SELECT v.* FROM android_versions v JOIN android_apps a
        ON a.shelf_id=v.shelf_id AND a.package=v.package
        WHERE v.shelf_id=? AND NOT EXISTS (
            SELECT 1 FROM android_apps b WHERE b.shelf_id=? AND b.package=v.package)""",
                         (src.id, dst.id)).fetchall()
    for vid in selected:
        version = c.execute("SELECT * FROM android_versions WHERE shelf_id=? AND id=?", (src.id, vid)).fetchone()
        if version is None:
            raise LinkConfirmationChanged()
        versions.append(version)
    copied = reuse = required = 0
    for version in versions:
        source, _, existing = _link_destination(c, root / src.shelf, root / dst.shelf, dst.id, version)
        if existing:
            reuse += 1
        else:
            copied += 1
            required += version["size"] + (source / "icon.png").stat().st_size
    available = disk_free(root) if disk_free is not None else shutil.disk_usage(root).free
    return {"copied": copied, "reused": reuse, "required": required, "free": available,
            "fits": not required or available - required >= RESERVE}


class LinkUploadBusy(AccountBusy):
    pass


class LinkConfirmationChanged(Exception):
    pass


def link_users(cfg: Config, c, keep_uid: int, gone_uid: int, *, confirmed_conflicts: str | None = None,
               selected=(), pins=(), disk_free=None) -> None:
    """«Связать» (spec 2026-10-28 §5): Google-аккаунты и Android-полка уходящего — остающемуся; уходящий удаляется
    вместе со своими запасными ссылками входа. Под замком скачивания — store_apk не пишет в полки посреди переноса
    (не дождались — AccountBusy); строки — одной транзакцией. Каталоги версий копируются до COMMIT,
    исходные удаляются после него. Повтор после прерывания может использовать уже проверенную копию.
    У уходящего Apple ID — LinkRefused; у его полки идёт задание или не доделана смена токена — AccountBusy; архив
    недоступен — ArchiveUnavailable."""
    _archive(cfg)
    try:
        with hold(cfg.download_lock, REMOVE_LOCK_WAIT), _google_owner_lock(cfg):
            moved: list[tuple[Path, Path]] = []  # сессия 4PDA
            copied: list[Path] = []
            try:
                with store.tx(c):
                    for uid in (keep_uid, gone_uid):
                        shelf = android_db.shelf_for_user(c, uid)
                        if shelf and (shelf.shelf_next or _android_running(c, shelf.id)):
                            raise AccountBusy(f"Android-полка №{shelf.id}")
                    conflicts, digest = link_conflicts(c, keep_uid, gone_uid)
                    if confirmed_conflicts is not None and digest != confirmed_conflicts:
                        raise LinkConfirmationChanged()
                    selected, pins = set(selected) | set(pins), set(pins)
                    if core is not None:
                        valid = core.link_selection(conflicts, selected, pins)
                    else:
                        valid = selected <= {v["id"] for app in conflicts for v in app["versions"] if v["eligible"]}
                    if not valid:
                        raise LinkConfirmationChanged()
                    dst = android_db.shelf_for_user(c, keep_uid)
                    for app in conflicts:
                        v = app["current"]
                        if app["versions"] and (not v or not android_fetch._matches_version(
                                cfg.archive / dst.shelf / v["dir"], v)):
                            raise LinkRefused(f"{app['package']} — восстановите APK или снимите пустую карточку "
                                              "с принимающей полки и повторите связку.")
                        if sum(item["id"] in pins for item in app["versions"]) > 1:
                            raise LinkRefused("Выберите одно закрепление для каждого приложения.")
                    if c.execute("SELECT 1 FROM android_uploads WHERE user_id IN (?,?) AND job_id IS NULL LIMIT 1",
                                 (keep_uid, gone_uid)).fetchone():
                        raise LinkUploadBusy("загрузка APK: завершите или отмените передачу перед связыванием")
                    drop = _link(cfg, c, keep_uid, gone_uid, moved, copied, selected, pins, disk_free=disk_free)
            except BaseException:
                for folder in copied:
                    store.rmtree_logged(folder, "копия APK при связывании")
                for src, dst in reversed(moved):
                    try:
                        os.replace(dst, src)
                    except OSError as e:
                        print(f"appshelf: сессия 4PDA №{gone_uid} не возвращена: {store.fs_error(e)}",
                              file=sys.stderr)
                raise
            if drop is not None:
                _drop_android_dirs(cfg, drop)
    except IpatoolError as e:  # не дождались замка скачивания
        raise AccountBusy(f"участник №{gone_uid}") from e


def _link(cfg: Config, c, keep_uid: int, gone_uid: int, moved: list, copied: list[Path], selected, pins,
          *, disk_free=None) -> android_db.Shelf | None:
    """Строки связки — в транзакции link_users. → полка уходящего, если её каталоги надо удалить после COMMIT."""
    if people.get_user(c, keep_uid) is None or people.get_user(c, gone_uid) is None:
        raise LinkRefused("участника уже нет")
    if people.has_apple(c, gone_uid):
        raise LinkRefused("у уходящего есть Apple ID")
    sessions = fourpda.Sessions(cfg)
    old_session, new_session = sessions.path(gone_uid), sessions.path(keep_uid)
    if old_session.exists() and new_session.exists():
        raise LinkRefused("У обоих участников подключён 4PDA — отключите один аккаунт перед связкой")
    src, dst = android_db.shelf_for_user(c, gone_uid), android_db.shelf_for_user(c, keep_uid)
    c.execute("UPDATE google_accounts SET user_id=? WHERE user_id=?", (keep_uid, gone_uid))
    c.execute("DELETE FROM links WHERE user_id=? AND kind=?", (gone_uid, people.LOGIN))
    drop = None
    if src is not None and dst is None:  # у остающегося полки нет — полка переходит целиком, каталог на месте
        c.execute("UPDATE android_shelves SET user_id=? WHERE id=?", (keep_uid, src.id))
    elif src is not None:
        space = link_space(cfg, c, keep_uid, gone_uid, selected, disk_free=disk_free)
        if space is not None and not space["fits"]:
            raise LinkRefused("На архивном томе не хватает места для копирования APK с учётом резерва")
        for vid in selected:
            v = c.execute("SELECT * FROM android_versions WHERE id=?", (vid,)).fetchone()
            name = _copy_link_version(c, cfg.archive / src.shelf, cfg.archive / dst.shelf, dst.id, v, copied)
            if vid in pins:
                c.execute("UPDATE android_versions SET pinned=0 WHERE shelf_id=? AND package=?", (dst.id, v["package"]))
            c.execute("UPDATE android_versions SET shelf_id=?, dir=?, role='kept', pinned=? WHERE id=?",
                      (dst.id, name, int(vid in pins), vid))
            if android_db.get_app(c, src.id, v["package"])["paid"]:
                android_db.set_paid(c, dst.id, v["package"], True)
            android_db.copy_whats_new(c, src.id, dst.id, v["package"], v)
        _merge_shelves(cfg, c, src, dst, copied)
        android_db.delete_shelf(c, src.id)  # остались совпавшие пакеты и задания — их строки прочь
        drop = src
    if old_session.exists():
        os.replace(old_session, new_session)
        moved.append((old_session, new_session))
    people.delete_user_row(c, gone_uid)
    return drop


def _merge_shelves(cfg: Config, c, src, dst, copied: list[Path]) -> None:
    """Пакеты src, которых нет на dst: карточка, версии и ждущие задания — на dst, каталоги — в корень dst (занятое
    строкой или на диске имя — android_db.version_dir). Совпавшие остаются у dst как были."""
    src_root, dst_root = cfg.archive / src.shelf, cfg.archive / dst.shelf
    if core is not None:
        return core.merge_shelves(c, android_db, src.id, dst.id,
                                  lambda v: _copy_link_version(c, src_root, dst_root, dst.id, v, copied))
    theirs = {r["package"] for r in c.execute("SELECT package FROM android_apps WHERE shelf_id=?", (dst.id,))}
    for (pkg,) in c.execute("SELECT package FROM android_apps WHERE shelf_id=?", (src.id,)).fetchall():
        if pkg in theirs:
            continue
        c.execute("UPDATE android_apps SET shelf_id=? WHERE shelf_id=? AND package=?", (dst.id, src.id, pkg))
        # решения о подписи, метка обновления и «Что нового» — вместе с пакетом
        for key in (android_db._rejected_key, android_db.pending_mail_key, android_db.updated_key,
                    android_db._whats_new_key, android_db._pending_source_key):
            # у dst карточки этого пакета нет; забытая строка прежних версий кода не должна сорвать связку
            c.execute("UPDATE OR REPLACE state SET key=? WHERE key=?", (key(dst.id, pkg), key(src.id, pkg)))
        for v in c.execute("SELECT * FROM android_versions WHERE shelf_id=? AND package=?",
                           (src.id, pkg)).fetchall():
            name = _copy_link_version(c, src_root, dst_root, dst.id, v, copied)
            c.execute("UPDATE android_versions SET shelf_id=?, dir=? WHERE id=?", (dst.id, name, v["id"]))
    c.execute(f"UPDATE android_jobs SET shelf_id=? WHERE shelf_id=? AND status='queued' "
              f"AND package NOT IN ({','.join('?' * len(theirs))})", (dst.id, src.id, *theirs))


def _link_destination(c, src_root: Path, dst_root: Path, shelf_id: int, v):
    name = v["dir"]
    if not android_db.ANDROID_DIR_RE.fullmatch(name):
        raise ArchiveUnavailable("некорректный каталог версии Android-полки")
    source = src_root / name
    # With a legacy interrupted move the source may already be gone. A destination copy
    # belongs to this version only if it matches the stored size and digest.
    taken = {r[0] for r in c.execute("SELECT dir FROM android_versions WHERE shelf_id=?", (shelf_id,))}
    target = dst_root / name
    if name in taken or target.exists() or not source.is_dir():
        candidates = [target]
        base = f'{v["package"]}-{v["version_code"]}'
        suffix = r"-p[0-9a-f]{32}" if v["role"] in ("pending", "candidate") else r"(?:-\d+)?"
        candidates.extend(p for p in sorted(dst_root.glob(f"{base}*"))
                          if p != target and re.fullmatch(re.escape(base) + suffix, p.name))
        for candidate in candidates:
            if candidate.name not in taken and android_fetch._matches_version(candidate, v):
                return source, candidate, True
        if not source.is_dir():
            raise ArchiveUnavailable("версия на исходной Android-полке отсутствует, проверенной копии нет")
        target = dst_root / android_db.version_dir(c, shelf_id, dst_root, v["package"], v["version_code"],
                                                    pending=v["role"] in ("pending", "candidate"))
    return source, target, False


def _copy_link_version(c, src_root: Path, dst_root: Path, shelf_id: int, v, copied: list[Path]) -> str:
    source, target, existing = _link_destination(c, src_root, dst_root, shelf_id, v)
    if existing:
        return target.name
    dst_root.mkdir(exist_ok=True)
    dst_root.chmod(0o711)
    partial = dst_root / f".link-{v['id']}.partial"
    if partial.exists():
        shutil.rmtree(partial)
    try:
        shutil.copytree(source, partial)
        if not android_fetch._matches_version(partial, v):
            raise ArchiveUnavailable("копия APK при связывании не совпала со снимком версии")
        os.replace(partial, target)
        copied.append(target)
    finally:
        if partial.exists():
            store.rmtree_logged(partial, "временная копия APK при связывании")
    return target.name


def _android_running(c, shelf_id: int) -> bool:
    return c.execute("SELECT 1 FROM android_jobs WHERE shelf_id=? AND status='running'",
                     (shelf_id,)).fetchone() is not None


def move_shelf(cfg: Config, c, acct) -> None:
    """Новый случайный токен каталога полки: каталог в архиве переименовать, ссылки в manifest.plist — поправить.
    appshelf rotate-token (ссылки полки утекли) и перенос каталогов версии 2 (move_shelves). Новый токен сначала
    ложится в shelf_next: сбой посередине доделает следующий вызов. На время переноса держим замок скачивания —
    fetch_version не начнёт писать в прежний каталог — и замок Apple ID: удаление не пройдёт посреди переноса.
    Apple ID удалили, пока ждали замки, — переносить нечего. Архив недоступен — ArchiveUnavailable; идёт задание,
    удаление или вызов ipatool Apple ID или чьё-то скачивание — AccountBusy."""
    _archive(cfg)
    try:
        with hold(cfg.download_lock, REMOVE_LOCK_WAIT), hold(cfg.locks_dir / f"{acct.id}.lock", REMOVE_LOCK_WAIT):
            with store.tx(c):
                if store.account_running(c, acct.id):
                    raise AccountBusy(acct.email)
                cur = people.get_account(c, acct.id)
                if cur is None:
                    return
                if not cur.shelf_next:
                    people.set_shelf_next(c, acct.id, people.new_shelf_token())
            _move_files(cfg, c, people.get_account(c, acct.id))
    except IpatoolError as e:  # не дождались замка скачивания или Apple ID
        raise AccountBusy(acct.email) from e


def _move_files(cfg: Config, c, acct) -> people.Account:
    """Сменить токен только после вывода старого каталога из раздачи и обновления manifest.plist."""
    old, new = cfg.shelf_token(acct), acct.shelf_next
    src, dst = cfg.archive / old, cfg.archive / new
    if src.exists() and not dst.exists():
        if not src.is_dir():
            raise ArchiveUnavailable("вместо старого каталога полки найден файл")
        os.replace(src, dst)
    elif src.exists():
        versions = {v["dir"]: v for v in c.execute("SELECT dir, size, sha256 FROM versions WHERE account_id=?",
                                                   (acct.id,))}
        for d in src.iterdir():
            if not store.DIR_RE.fullmatch(d.name) or not d.is_dir():
                continue
            target = dst / d.name
            if target.exists():
                _resolve_ipa_collision(d, target, versions.get(d.name))
            else:
                os.replace(d, target)
        src.rmdir()  # непустой или недоступный корень — перенос всё ещё не завершён
    for m in dst.glob("*/manifest.plist"):
        _relink(m, f"{cfg.public_base}/d/{new}/{m.parent.name}")
    people.set_shelf(c, acct.id, new)
    return people.get_account(c, acct.id)


def _resolve_ipa_collision(src: Path, dst: Path, version) -> None:
    def digest(folder: Path) -> str:
        f = folder / "app.ipa"
        if not all((folder / name).is_file() for name in ("app.ipa", "manifest.plist", "icon.png")):
            return ""
        if version is not None and f.stat().st_size != version["size"]:
            return ""
        return ipa.sha256(f)

    old, new = digest(src), digest(dst)
    expected = version["sha256"] if version is not None else ""
    if (expected and new == expected) or (not expected and old and old == new):
        shutil.rmtree(src)
    elif expected and old == expected:
        shutil.rmtree(dst)
        os.replace(src, dst)
    else:
        raise ArchiveUnavailable("копии IPA расходятся со снимком версии или друг с другом")


def _finish_move(cfg: Config, c, acct):
    """Под замком скачивания: перенос полки прервался (shelf_next) — доделать, прежде чем писать в её каталог или
    удалять из него, иначе файлы лягут в прежний каталог, а строки — к новому. Сбой шары — ArchiveUnavailable."""
    if acct is None or not acct.shelf_next:
        return acct
    _archive(cfg)
    try:
        return _move_files(cfg, c, acct)
    except OSError as e:
        raise ArchiveUnavailable(f"перенос каталога полки не завершён: {store.fs_error(e)}") from e


def _relink(manifest: Path, base: str) -> None:
    names = {"software-package": "app.ipa", "display-image": "icon.png"}
    try:
        doc = plistlib.loads(manifest.read_bytes())
        assets = doc["items"][0]["assets"]
        if not names.keys() <= {a["kind"] for a in assets}:
            raise ValueError("assets")
    except (ValueError, KeyError, TypeError, IndexError, plistlib.InvalidFileException):
        raise ArchiveUnavailable("некорректный манифест версии; перенос полки не завершён") from None
    before = [a.get("url") for a in assets]
    for asset in assets:
        if asset["kind"] in names:
            asset["url"] = f"{base}/{names[asset['kind']]}"
    if before != [a.get("url") for a in assets]:
        tmp = manifest.with_name(".manifest.plist.tmp")
        tmp.write_bytes(plistlib.dumps(doc))
        tmp.chmod(0o644)
        os.replace(tmp, manifest)


def move_shelves(cfg: Config, c) -> None:
    """При старте appshelf-web и ночной проверки: доделать прерванные переносы (и Android-полок) и перенести каталоги Apple ID
    версии 2 (HMAC от PUB_TOKEN) на случайные токены. Полка владельца из версии 1 остаётся <PUB_TOKEN>. Архив
    недоступен, Apple ID занят, сбой шары — в журнал, повторит следующий запуск: служба из-за этого не встаёт."""
    for acct in people.all_accounts(c):
        if acct.shelf_next or not (acct.legacy_pub or acct.shelf):
            try:
                move_shelf(cfg, c, acct)
            except (ArchiveUnavailable, AccountBusy, OSError) as e:
                why = ("идёт задание или скачивание" if isinstance(e, AccountBusy)
                       else store.fs_error(e) if isinstance(e, OSError) else str(e))
                print(f"appshelf: каталог полки Apple ID №{acct.id} не перенесён: {why}", file=sys.stderr)
    for shelf in android_db.all_shelves(c):
        if shelf.shelf_next:  # смена токена Android-полки прервалась (rotate-token, смена PIN)
            try:
                android_fetch.rotate_shelf(cfg, c, shelf.id)
            except (ArchiveUnavailable, AccountBusy, OSError) as e:
                why = ("идёт задание или скачивание" if isinstance(e, AccountBusy)
                       else store.fs_error(e) if isinstance(e, OSError) else str(e))
                print(f"appshelf: каталог Android-полки №{shelf.id} не перенесён: {why}", file=sys.stderr)


def merge_progress(prev: dict | None, cur: dict) -> dict:
    """Ход проверки справочника для jobs.progress — накопительно по проходам задания (уступила очередь, ждала входа,
    перезапуск службы). id с технической ошибкой нигде не запоминаются, и следующий проход спрашивает их снова:
    прежние ошибки из счёта уходят, остаются ошибки этого прохода."""
    if core is not None:
        return core.merge_progress(prev, cur)
    if prev:
        base = prev["done"] - prev["errors"]
        cur = {**cur, "done": base + cur["done"], "total": base + cur["total"],
               "added": prev["added"] + cur["added"], "missing": prev["missing"] + cur["missing"]}
    return cur


class Worker:
    """Один поток: интерактивные Apple/Android задания чередуются, фоновая проверка уступает между приложениями."""

    def __init__(self, env: Env, connect: Callable, purge: Callable[[], None] = lambda: None,
                 interval: float = 2.0, sleep: Callable[[float], None] = time.sleep):
        self.env, self.connect, self.purge = env, connect, purge
        self.interval, self.sleep = interval, sleep
        self._unfinished = None
        self._last_platform = "android"
        self._interactive_count = 0
        self._background_slice = False

    def start(self) -> threading.Thread:
        t = threading.Thread(target=self.run_forever, name="appshelf-worker", daemon=True)
        t.start()
        return t

    def run_forever(self) -> None:
        while True:
            try:
                self.tick()
            except Exception:  # сбой одного прохода не останавливает обработчик
                traceback.print_exc()
            self.sleep(self.interval)

    def recover(self) -> None:
        """После перезапуска: прерванные задания — снова в очередь, свой tmp — прочь, как и временные HOME входов
        новых Apple ID (их пароли ушли вместе с прежним процессом) и HOME с меткой удаления (_remove), чьей строки
        Apple ID нет; есть строка — удаление не дошло до COMMIT, имя возвращается. HOME без метки удаляется, только
        если этот Apple ID удалила сама база (надгробие BURIED): прочие без Apple ID не трогаются — база могла их
        временно не видеть (не тот data_dir, старый снимок), их показывает appshelf check.
        Версии Android, ждущие решения по подписи под угадываемым именем каталога, — под случайное."""
        c = self.connect()
        try:
            store.requeue_running(c)
            known = {str(a.id) for a in people.all_accounts(c)}
            buried = {r[0].removeprefix(BURIED) for r in
                      c.execute("SELECT key FROM state WHERE key LIKE ?", (BURIED + "%",)).fetchall()}
            cfg = self.env.cfg
            shutil.rmtree(cfg.tmp_dir / "web", ignore_errors=True)
            from .android.uploads import Uploads
            try:
                Uploads(cfg).cleanup(c, self.env.now())
            except Exception:  # уборка загрузок APK не останавливает обработчик
                traceback.print_exc()
            android_fetch.recover(c, self.env.now())  # после очистки tmp/web: загрузки без файла — ошибка
            android_fetch.hide_pending(cfg, c)
        finally:
            c.close()
        deleted = set()
        for home in cfg.accounts_dir.glob("*"):
            aid = home.name.removeprefix(DELETED_HOME)
            if core is not None:
                action = core.home_recovery(home.name, DELETED_HOME, aid in known, aid in buried,
                                            aid in known and (cfg.accounts_dir / aid).exists())
                if action == "restore":
                    home.replace(cfg.accounts_dir / aid)
                elif action in ("temporary", "deleted"):
                    shutil.rmtree(home, ignore_errors=True)
                    if action == "deleted":
                        deleted.add(aid)
            elif home.name.startswith(".new-"):
                shutil.rmtree(home, ignore_errors=True)
            elif home.name.startswith(DELETED_HOME) and aid.isdigit():
                if aid not in known:  # удаление Apple ID дошло до COMMIT, а каталог убрать не успели
                    shutil.rmtree(home, ignore_errors=True)
                    deleted.add(aid)
                elif not (cfg.accounts_dir / aid).exists():  # сбой до COMMIT: Apple ID остался — и его учётка
                    home.replace(cfg.accounts_dir / aid)
                else:  # Apple ID остался и уже вошёл заново в новый HOME — метка хранит прежнюю учётку
                    shutil.rmtree(home, ignore_errors=True)
            elif aid.isdigit() and aid in buried and aid not in known:  # HOME появился после удаления Apple ID
                shutil.rmtree(home, ignore_errors=True)
                deleted.add(aid)
        # Блокировки — как HOME: только временных входов и Apple ID с меткой удаления. Блокировку Apple ID, которого
        # база не видит, не трогаем: её может держать ночная проверка, а новый файл на том же пути её бы не заметил.
        for lock in [*cfg.locks_dir.glob("*.lock"), *cfg.locks_dir.glob("*.wait")]:
            if lock.stem.startswith(".new-") or lock.stem in deleted:
                lock.unlink(missing_ok=True)

    def tick(self) -> bool:
        """Одно задание Apple ID с входом. True — что-то сделано; задания Apple ID без входа ждут (spec §7.6)."""
        self.purge()  # пароль шага входа живёт не дольше TTL, даже если страницу бросили
        c = self.connect()
        try:
            from .android.uploads import Uploads
            try:
                Uploads(self.env.cfg).cleanup(c, self.env.now())
            except Exception:  # сбой уборки загрузок не должен останавливать задания Apple и Android
                traceback.print_exc()
            self.retry_unfinished(c)
            if store.has_running(c, "update"):
                with nightly_lock(self.env.cfg) as idle:
                    if idle:  # ночную проверку убили посреди скачивания — не ждать следующей ночи
                        store.fail_stale_updates(c, self.env.now())
            platform, job = self.take_job(c)
            if job is None:
                return False
            if platform == "android":
                self._unfinished = ("android_jobs", job["id"])
                android_fetch.run_job(self.env, c, job)
                self._unfinished = None
                return True
            self._unfinished = ("jobs", job["id"])
            acct = people.get_account(c, job["account_id"])
            if acct is None:  # Apple ID удалили между постановкой задания и его взятием
                store.finish_job(c, job["id"], "cancelled", self.env.now(), ACCOUNT_GONE)
                self._unfinished = None
                return True
            self.run_job(c, job, acct)
            self._unfinished = None
            return True
        finally:
            c.close()

    def take_job(self, c):
        """Приоритет человеку; платформы по очереди, фону — минимум один ID за ограниченный пакет действий."""
        if core is not None:
            platform, job, self._last_platform, self._interactive_count, self._background_slice = core.take_job(
                c, store.take_job, android_db.take_job, self._last_platform, self._interactive_count, INTERACTIVE_BATCH)
            return platform, job
        self._background_slice = False
        if self._interactive_count >= INTERACTIVE_BATCH:
            job = store.take_job(c, ("check_removed",))
            if job is not None:
                self._interactive_count = 0
                self._background_slice = True
                return "apple", job
        order = ("android", "apple") if self._last_platform == "apple" else ("apple", "android")
        for platform in order:
            job = (store.take_job(c, ("publish", "refresh_history")) if platform == "apple"
                   else android_db.take_job(c))
            if job is not None:
                self._last_platform = platform
                self._interactive_count += 1
                return platform, job
        self._interactive_count = 0
        return "apple", store.take_job(c, ("check_removed",))

    @staticmethod
    def interactive_waiting(c) -> bool:
        return (store.has_runnable(c, "publish") or store.has_runnable(c, "refresh_history") or
                c.execute(f"SELECT 1 FROM android_jobs j WHERE status='queued' AND {android_db.RUNNABLE} LIMIT 1"
                          ).fetchone() is not None)

    def retry_unfinished(self, c) -> None:
        """Запись итога могла не пройти из-за сбоя БД: повторяем только своё задание на следующем тике.
        Ночь и другие обработчики не затрагиваются; при новой ошибке id остаётся до успешной транзакции."""
        if self._unfinished is None:
            return
        table, job_id = self._unfinished
        with store.tx(c):
            if core is not None:
                core.retry_job(c, table, job_id, store, android_db, android_fetch, self.env.now)
            else:
                job = c.execute(f"SELECT * FROM {table} WHERE id=? AND status IN ('queued', 'running')",
                                (job_id,)).fetchone()
                if job is not None:
                    if table == "jobs":
                        store.requeue_job(c, job_id)
                        if job["app_id"] is not None:
                            store.set_app_status(c, job["account_id"], job["app_id"], "queued")
                    else:
                        lost = False
                        if job["kind"] == "upload":
                            try:
                                path = json.loads(job["payload"] or "{}").get("path", "")
                                lost = not path or not Path(path).exists()
                            except (ValueError, TypeError, AttributeError):
                                lost = True
                        if lost:
                            android_db.finish_job(c, job_id, "error", self.env.now(), android_fetch.UPLOAD_LOST)
                        else:
                            android_db.requeue_job(c, job_id)
                        if job["package"]:
                            if lost:
                                android_fetch.app_failed(c, job["shelf_id"], job["package"],
                                                         android_fetch.SourceError(android_fetch.UPLOAD_LOST), self.env.now())
                            else:
                                android_db.set_status(c, job["shelf_id"], job["package"], "queued")
        self._unfinished = None

    def run_job(self, c, job, acct) -> None:
        env, app_id = self.env, job["app_id"]
        try:
            if job["kind"] == "refresh_history":
                refresh_history(env, c, acct)
            elif job["kind"] == "check_removed":
                prev = json.loads(job["progress"]) if job["progress"] else None
                first = True

                def stop():
                    nonlocal first
                    if first and self._background_slice:
                        first = False
                        return False
                    return self.interactive_waiting(c)

                try:
                    removed.check(env, c, acct, stop=stop, cursor=prev.get("cursor", 0) if prev else 0,
                                  progress=lambda p: store.set_progress(c, job["id"], merge_progress(prev, p)))
                except removed.Interrupted:  # публикация вперёд, проверка — следом с того же места
                    store.requeue_job(c, job["id"])
                    return
            else:
                store.set_app_status(c, acct.id, app_id, "downloading")
                cur = store.current_version(c, acct.id, app_id)
                if (cur is not None and removed.checked_latest(env.tools(acct), app_id) == cur["external_version_id"]
                        and ipa_complete(env.cfg, acct, cur)):
                    store.set_app_status(c, acct.id, app_id, "ok")  # «Повторить» при той же версии — IPA не качаем
                    result = "same"
                else:
                    result = fetch_version(env, c, acct, app_id, env.cfg.tmp_dir / "web")
                if cur is not None:  # проверка обновления («Проверить обновление»), а не первое скачивание
                    store.set_checked(c, acct.id, app_id, env.now(), result)
            store.finish_job(c, job["id"], "done", env.now())
        except SessionExpired as e:
            print(f"appshelf: Apple ID #{acct.id}: вход истёк в задании {job['kind']} {app_id or ''} — {e.message}",
                  file=sys.stderr)
            store.requeue_job(c, job["id"])
            if app_id is not None:
                store.set_app_status(c, acct.id, app_id, "queued")
            mark_expired(env, c, acct)
        except store.AppGone:
            store.finish_job(c, job["id"], "cancelled", env.now(), "снято с публикации во время скачивания")
        except store.AccountGone:  # строки задания может уже не быть — UPDATE ничего не тронет
            store.finish_job(c, job["id"], "cancelled", env.now(), ACCOUNT_GONE)
        except Exception as e:  # ошибка задания — текст у карточки
            if isinstance(e, LowSpace):
                low_space(env, c, e)
            with store.tx(c):
                store.finish_job(c, job["id"], "error", env.now(), describe(e))
                if app_id is not None:
                    app_failed(c, acct.id, app_id, e, env.now())
