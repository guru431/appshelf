"""Конвейер Android (spec 2026-10-28 §6, §7, §9): APK из источника или из браузера → разбор и проверки → на полку
участника. Задания add / upload / check — обработчик appshelf-web (jobs.Worker), проверка обновлений — и ночью
(nightly.py). Скачивание и запись на полку — под общей блокировкой cfg.download_lock: IPA и APK по одному, иначе два
скачивания вместе прошли бы проверку места. Место — как у IPA: FREE_MIN до, RESERVE после."""
from __future__ import annotations

import json
import os
import secrets
import shutil
import sys
from contextlib import nullcontext, suppress
from dataclasses import replace
from pathlib import Path

from .._native import core
from .. import apk, ipa, jobs, notify, people, store
from ..ipatool import IpatoolError
from . import db, fdroid_index, links, net, play
from .db import apk_name as apk_name
from .net import SourceError
from .sources import ACCOUNT_GONE, SplitOnly

SOURCE_NAMES = {"rustore": "RuStore", "link": "сайтом", "upload": "файлом", "play": "Google Play",
                "appgallery": "AppGallery", "fdroid": "F-Droid", "fdroid_archive": "архивом F-Droid",
                "izzy": "IzzyOnDroid", "github": "GitHub", "apkpure": "APKPure", "fourpda": "4PDA",
                "codeberg": "Codeberg", "gitlab": "GitLab"}
UPLOAD_LOST = "файл загрузки потерян при перезапуске сервера — загрузите его заново"
SPLIT_UPDATE = "новая версия только набором файлов — на полке прежняя"
SIGNER_DIFFERS = "подписан не так, как в RuStore: не встанет поверх версии оттуда"
NOT_VERIFIED = "подпись не сверена: пакета нет в RuStore"
NEED_ACK = ("нужно подтверждение для APKPure: пакета нет в RuStore, подпись не с чем сверить — добавьте ещё раз "
            "с галочкой")
NOTICES = (SIGNER_DIFFERS, NOT_VERIFIED)   # метки сверки у карточки: проверка «новее нет» их не стирает
PACKAGE_REFS = ("rustore", "play", "fdroid", "apkpure")   # ref — пакет: файл обязан быть им
NOT_CHANGED = " — источник не сменён"
PLAY_EXPIRED_SUBJECT = "appshelf: подключение Google Play истекло"


def shelf_root(cfg, shelf: db.Shelf) -> Path:
    return cfg.archive / shelf.shelf


def file_url(cfg, shelf: db.Shelf, dir_name: str, file: str) -> str:
    return f"{cfg.public_base}/d/{shelf.shelf}/{dir_name}/{file}"


def app_url(cfg, shelf: db.Shelf, package: str) -> str:
    """Постоянная ссылка на приложение — всегда текущая версия (web/android.py, /apk/)."""
    return f"{cfg.public_base}/apk/{shelf.shelf}/{package}.apk"


def describe(e: Exception) -> str:
    if isinstance(e, (apk.ApkError, net.FetchError, SourceError)):
        return str(e)[:500]
    return jobs.describe(e)


def _space(env) -> None:
    free = jobs.free_space(env)
    if free < jobs.FREE_MIN:
        raise jobs.LowSpace(f"мало места: свободно {free / jobs.GB:.1f} ГБ, для скачивания нужно 4 ГБ")


def available(cfg, shelf, v) -> bool:
    if v is None or not db.ANDROID_DIR_RE.fullmatch(v["dir"]):
        return False
    path = shelf_root(cfg, shelf) / v["dir"] / apk_name(v["package"], v["version_name"])
    try:
        return path.is_file() and path.stat().st_size == v["size"]
    except OSError:
        return False


def _repair(cfg, shelf, v, path):
    folder = shelf_root(cfg, shelf) / v["dir"]
    folder.mkdir(parents=True, exist_ok=True)
    folder.chmod(0o755)
    target = folder / apk_name(v["package"], v["version_name"])
    partial = folder / ".repair.partial"
    try:
        shutil.copyfile(path, partial)
        if ipa.sha256(partial) != v["sha256"]:
            raise apk.ApkError("Копия APK не совпала с сохранённой версией")
        partial.chmod(0o644)
        if not (folder / "icon.png").is_file():
            (folder / "icon.png").write_bytes(apk.extract_icon(path) or ipa.placeholder_png())
            (folder / "icon.png").chmod(0o644)
        os.replace(partial, target)
    finally:
        partial.unlink(missing_ok=True)


def _verified(path: Path) -> tuple[apk.ApkInfo, apk.Signature]:
    info = apk.read_apk(path)
    signature = apk.verify_signature(path)
    return replace(info, signer=signature.signer), signature


def store_apk(env, c, shelf: db.Shelf, path: Path, *, source: str, source_ref: str, expected_package: str | None,
               expected_signer: str, name_hint: str, icon: bytes | None, google_account_id: int | None = None,
               paid: bool = False, signer_from: str = "", allow_older: bool = False,
               job_id: int | None = None, provenance: str = "", keep_history: bool = False,
               verified: tuple[apk.ApkInfo, apk.Signature] | None = None, promote_source: bool = False) -> tuple[str, str]:
    """APK из path — на полку: (пакет, "updated" | "saved" | "pending" | "same"). path переносится на полку или остаётся
    вызывающему. expected_package — карточка уже есть (RuStore, проверка, новая версия файлом): нет её — AppGone;
    без него карточка появляется, когда пакет стал известен (ссылка, свой файл). signer_from — чья подпись
    expected_signer, если не самого источника (APKPure сверяется с RuStore)."""
    cfg, now = env.cfg, env.now()
    info, signature = verified or _verified(path)
    live = db.get_shelf(c, shelf.id)
    if (live is None or live.user_id != shelf.user_id or live.shelf != shelf.shelf
            or live.user_id is not None and people.get_user(c, live.user_id) is None):
        raise store.AppGone(info.package)
    if expected_package and info.package != expected_package:
        raise apk.ApkError(f"в файле приложение {info.package}, а на карточке — {expected_package}")
    if expected_signer and info.signer != expected_signer:
        raise apk.ApkError(f"подпись не совпала с {SOURCE_NAMES.get(signer_from or source, source)}")
    app = db.get_app(c, shelf.id, info.package)
    if app is None and expected_package:
        raise store.AppGone(info.package)
    roles = {r["role"]: r["version_code"] for r in c.execute(
        "SELECT role, version_code FROM android_versions WHERE shelf_id=? AND package=?", (shelf.id, info.package))}
    size = path.stat().st_size
    digest = ipa.sha256(path)
    existing = c.execute("SELECT * FROM android_versions WHERE shelf_id=? AND package=? AND sha256=?",
                         (shelf.id, info.package, digest)).fetchone()
    new_key = app is not None and bool(app["signer"]) and app["signer"] != info.signer
    missing = existing is not None and not available(cfg, shelf, existing)
    rejected = db.rejected_apk(c, shelf.id, info.package, digest) if existing is None or promote_source and new_key else False
    if core is not None:
        action = core.apk_action(roles, info.version_code, existing["role"] if existing is not None else None, missing,
                                 (promote_source, new_key, allow_older, rejected))
    else:
        switch_key = promote_source and new_key
        allow_older = allow_older or switch_key
        action = "store"
        if switch_key and existing is not None and existing["role"] in ("pending", "candidate"):
            action = "confirm"
        elif switch_key and rejected:
            action = "rejected"
        elif missing:
            action = "repair"
        elif (existing is not None or rejected or
              not allow_older and "current" in roles and info.version_code <= roles["current"]):
            action = "same"
        elif new_key and "pending" in roles:
            if not allow_older:
                action = "same"
            elif "candidate" in roles:
                action = "busy"
    if action == "confirm":
        raise SourceError("Сначала проверьте новую подпись и повторите смену источника")
    if action == "rejected":
        raise SourceError("Эта сборка уже была отклонена. Выберите другой источник")
    if action == "repair":
        if (existing["size"] != size or existing["signer"] != info.signer
                or not db.ANDROID_DIR_RE.fullmatch(existing["dir"])):
            raise apk.ApkError("Файл не соответствует записи APK")
        if env.disk_free(jobs._archive(cfg)) - size < jobs.RESERVE:
            raise jobs.LowSpace("Недостаточно места для восстановления APK")
        _repair(cfg, shelf, existing, path)
        db.set_status(c, shelf.id, info.package, "ok")
        db.set_checked(c, shelf.id, info.package, now, "restored")
        return info.package, "restored"
    if action == "same":
        return info.package, "same"
    if action == "busy":
        raise apk.ApkError("Сначала выберите, какой из двух APK оставить для проверки подписи")
    rotation = signature.rotation(app["signer"], info.signer) if app is not None else 0
    free = env.disk_free(jobs._archive(cfg))
    if free - size < jobs.RESERVE:
        raise jobs.LowSpace(f"мало места в архиве: свободно {free / jobs.GB:.1f} ГБ, APK — {size / jobs.GB:.1f} ГБ, "
                            f"запас — {jobs.RESERVE // jobs.GB} ГБ")
    notify.reset(c, notify.LOW_SPACE_KEY)  # известный APK помещается с запасом; до скачивания это ещё неизвестно
    if app is None:
        if db.get_shelf(c, shelf.id) is None:  # участника удалили, пока качали: карточку в ничью полку не ставим
            raise store.AppGone(info.package)
        title = info.label or name_hint.strip() or apk.resource_label(path) or info.package
        with store.tx(c):
            db.put_app(c, shelf.id, info.package, title, source, source_ref, now, google_account_id, paid)
            if job_id is not None:
                _bind_job(c, job_id, shelf.id, info.package)
    elif (job_id is not None and not expected_package and not roles
          and (app["source"], app["source_ref"]) == (source, source_ref)):
        with store.tx(c):
            _bind_job(c, job_id, shelf.id, info.package)
    elif app["name"] == info.package:  # карточка заведена по пакету (F-Droid, Play) — название из источника или файла
        if title := name_hint.strip() or info.label or apk.resource_label(path):
            db.set_name(c, shelf.id, info.package, title)
    root = shelf_root(cfg, shelf)
    root.mkdir(exist_ok=True)
    root.chmod(0o711)  # UMask служб 0077, а в каталог полки заходит Apache (www-data)
    # другой ключ — версия ляжет pending (db.add_version): каталог со случайным именем, до решения не скачать
    name = db.version_dir(c, shelf.id, root, info.package, info.version_code, pending=new_key)
    final, partial = root / name, root / f".{name}.partial"
    shutil.rmtree(partial, ignore_errors=True)
    try:
        partial.mkdir(parents=True)
        apk_file = partial / apk_name(info.package, info.version_name)
        image = apk.extract_icon(path) or icon or apk.resource_icon(path) or ipa.placeholder_png()
        shutil.move(path, apk_file)  # tmp локально, архив на шаре: os.replace дал бы EXDEV
        (partial / "icon.png").write_bytes(image)
        for f in partial.iterdir():
            f.chmod(0o644)  # UMask служб 0077, а файлы отдаёт Apache (www-data)
        partial.chmod(0o755)
        os.replace(partial, final)
        role = db.add_version(c, root, shelf.id, info.package, db.NewApk(
            version_name=info.version_name, version_code=info.version_code, min_sdk=info.min_sdk,
            target_sdk=info.target_sdk, abis=",".join(info.abis), signer=info.signer, source=source, size=size,
            sha256=digest, dir=name, signature_verified=True, rotation_min_sdk=rotation, provenance=provenance), now,
            keep_history=keep_history)
    except BaseException:
        # обрыв шары, «database is locked», сняли с полки (AppGone): строки версии нет, а .partial или каталог
        # без строки потом не убрал бы никто
        shutil.rmtree(partial, ignore_errors=True)
        shutil.rmtree(final, ignore_errors=True)
        raise
    return info.package, {"current": "updated", "kept": "saved", "pending": "pending", "candidate": "candidate"}[role]


def _bind_job(c, job_id: int, shelf_id: int, package: str) -> None:
    c.execute("UPDATE android_jobs SET package=? WHERE id=?", (package, job_id))
    db.set_status(c, shelf_id, package, "downloading")


def _account(c, source: str, gid: int | None):
    """Google-аккаунт, которым качать из Play; у прочих источников — None."""
    if source != "play":
        return None
    acct = people.get_google(c, gid) if gid else None
    if acct is None:
        raise SourceError(ACCOUNT_GONE)
    return acct


def _own_shelf(shelf: db.Shelf, account) -> bool:
    """Купленное — только на Android-полку участника, чей аккаунт купил (spec §6.4): не публичная и не чужая."""
    return account is not None and shelf.user_id is not None and shelf.user_id == account.user_id


def play_expired(env, c, gid: int) -> None:
    """Google Play не принял токен аккаунта: подключение истекло, его задания ждут нового. Письмо — только о
    Google-аккаунте владельца, одно на эпизод (как jobs.mark_expired); участники видят баннер и раздел «Требует
    входа» еженедельного письма (nightly.digests)."""
    now = env.now()
    people.set_play(c, gid, "expired", now)
    mail_play_expired(env, c, gid)


def mail_play_expired(env, c, gid: int) -> None:
    g = people.get_google(c, gid)
    user = people.get_user(c, g.user_id) if g is not None else None
    if user is not None and user.role == people.OWNER:
        notify.once_for(lambda: people.claim_play_mail(c, gid, env.now()), lambda: people.release_play_mail(c, gid),
                        PLAY_EXPIRED_SUBJECT,
                        f"Google Play не принял ключ {g.email} (сменили пароль или отозвали доступ): скачивание и "
                        f"ночная проверка из Play этим аккаунтом стоят, задания ждут.\n"
                        f"Подключить заново: {env.cfg.public_base}/apple\n", env.send, env.cfg.mail_to)


def _download(env, c, shelf: db.Shelf, source: str, ref: str, work: Path, *, expected_package: str | None,
              name_hint: str, account=None, ack: bool = False, allow_older: bool = False,
              source_page: str = "", promote_source: bool = False, keep_current: bool = False,
              job_id: int | None = None, already_locked: bool = False, rotation_snapshot: str = "") -> tuple[str, str, str]:
    """Скачать из источника в рабочий каталог и положить на полку — под замком скачивания: (пакет, итог, метка
    карточки). account — Google-аккаунт источника play. Сверка с RuStore (план этапа 5): APKPure — подпись обязана
    совпасть, нет пакета в RuStore — нужна галочка ack (у приложения на полке подпись уже задана) и метка «не
    сверена»; AppGallery и F-Droid — другая подпись не отказ, а метка."""
    with nullcontext() if already_locked else jobs.hold(env.cfg.download_lock):
        shelf = finish_move(env.cfg, c, db.get_shelf(c, shelf.id))  # токен мог смениться, пока ждали замок
        if shelf is None or expected_package and db.get_app(c, shelf.id, expected_package) is None:
            raise store.AppGone(expected_package or ref)
        _space(env)
        shutil.rmtree(work, ignore_errors=True)
        work.mkdir(parents=True)
        try:
            reference = env.sources.rustore_signature(ref) if source == "apkpure" else None  # не ответил — отказ
            if source == "apkpure" and reference is None and not ack and not db.has_current(c, shelf.id, ref):
                env.sources.apkpure_app(ref)  # только XAPK — отказ сразу: галочка его не поставит
                raise SourceError(NEED_ACK)
            # У 4PDA учётка определяется владельцем полки, не параметром формы/задания.
            private = {"user_id": shelf.user_id} if source == "fourpda" else {}
            got = env.sources.fetch(source, ref, work / "app.apk", account=account,
                                    allow_paid=_own_shelf(shelf, account), **private)
            info, signature = _verified(work / "app.apk")
            want = got.ref or (ref if source in PACKAGE_REFS else "")
            if source in fdroid_index.REPOSITORIES:
                want, code = fdroid_index.split_ref(ref)
                if code is not None and info.version_code != code:
                    raise apk.ApkError("Код версии APK не совпал с выбранной сборкой")
                if keep_current:
                    app, rows = db.app_removal(c, shelf.id, want)
                    current = db.current_version(c, shelf.id, want)
                    if current and code is not None and code > current["version_code"] and rotation_snapshot != (
                            store.removal_snapshot(shelf.id, want, app, rows)):
                        raise SourceError("Состав версий изменился. Выберите сборку заново и проверьте замену.")
            if want and (found := info.package) != want:
                # сверяли подпись и карточку этого пакета, а пришёл другой — не на полку
                raise apk.ApkError(f"в файле приложение {found}, а в {SOURCE_NAMES[source]} — {want}")
            compare = source == "appgallery" or source in fdroid_index.REPOSITORIES
            if compare:
                try:
                    reference = env.sources.rustore_signature(want)
                except SourceError:  # метка — подсказка, не защита: RuStore не ответил — без неё
                    reference = None
            if core is not None:
                expected, signer_from, notice = core.apk_reference(
                    source, compare, got.expected_signer, info.signer, reference, NOT_VERIFIED, SIGNER_DIFFERS)
            elif source == "apkpure":
                expected, signer_from, notice = (reference, "rustore", "") if reference else ("", "", NOT_VERIFIED)
            else:
                expected, signer_from = got.expected_signer, ""
                notice = SIGNER_DIFFERS if compare and reference and info.signer != reference else ""
            source_ref = got.ref or ref
            if source_ref != ref:
                # У AppGallery исходный ID позволяет сохранить страницу, даже если API вернул только пакет.
                source_page = source_page or links.page_url(source, ref)
            package, result = store_apk(env, c, shelf, work / "app.apk", source=source, source_ref=source_ref,
                                        expected_package=expected_package, expected_signer=expected,
                                        name_hint=name_hint or got.name, icon=got.icon,
                                        google_account_id=account.id if account is not None else None, paid=got.paid,
                                        signer_from=signer_from, allow_older=allow_older, job_id=job_id, provenance=notice,
                                        verified=(info, signature), promote_source=promote_source,
                                        keep_history=promote_source and source == "play")
            if promote_source and result == "pending":
                _pending_mail(env, c, shelf, package)
            if promote_source and result in ("pending", "candidate"):
                if got.paid:
                    db.set_paid(c, shelf.id, package, True)
                raise SourceError("Сначала проверьте новую подпись и повторите смену источника")
            if promote_source and not keep_current:
                with store.tx(c):
                    db.set_source(c, shelf.id, package, source, source_ref, got.page_url or source_page)
                    db.set_etag(c, shelf.id, package, got.etag or "")
                    c.execute("UPDATE android_apps SET google_account_id=?, paid=MAX(paid, ?) WHERE shelf_id=? AND package=?",
                              (account.id if account else None, int(got.paid), shelf.id, package))
            if notice and result in ("updated", "pending"):
                db.set_status(c, shelf.id, package, "ok", notice)
            row = None
            if result in ("updated", "pending", "saved", "candidate"):
                role = {"updated": "current", "pending": "pending", "saved": "kept", "candidate": "candidate"}[result]
                row = c.execute("SELECT * FROM android_versions WHERE shelf_id=? AND package=? AND role=? "
                                "ORDER BY id DESC", (shelf.id, package, role)).fetchone()
            if got.whats_new and row is not None:
                db.set_whats_new(c, shelf.id, package, row["version_code"], got.whats_new, digest=row["sha256"])
            if keep_current:
                return package, result, notice
            app = db.get_app(c, shelf.id, package)
            if source == "fourpda" and app is not None and app["source"] == "fourpda":
                if result == "pending" and row is not None:
                    db.set_pending_source(c, shelf.id, package, row, source_ref, source_page or app["source_page"])
                if result == "updated":
                    db.set_source(c, shelf.id, package, source, source_ref, source_page or app["source_page"])
            if result not in ("pending", "candidate") and source_ref != ref and app is not None and (
                    app["source"], app["source_ref"]) == (source, ref):
                db.set_source(c, shelf.id, package, source, source_ref, got.page_url or source_page or app["source_page"])
            app = db.get_app(c, shelf.id, package)
            same_source = app is not None and (app["source"], app["source_ref"]) == (source, source_ref)
            if result not in ("pending", "candidate") and same_source:
                page = links.page_url(source, source_ref, got.page_url or source_page or app["source_page"])
                if page:
                    c.execute("UPDATE android_apps SET source_page=? WHERE shelf_id=? AND package=?",
                              (page, shelf.id, package))
            if got.etag and same_source:
                db.set_etag(c, shelf.id, package, got.etag)
            if source == "play" and app is not None and not app["paid"]:
                db.set_paid(c, shelf.id, package, got.paid)
            return package, result, notice
        finally:
            shutil.rmtree(work, ignore_errors=True)


def _notice(error: str) -> str:
    return "\n".join(line for line in error.splitlines() if line in NOTICES)


def check_app(env, c, shelf: db.Shelf, app, work: Path, force: bool = False, *, retry_split: bool = False) -> str:
    """Проверка обновления карточки (кроме своего файла): "updated" | "pending" | "same". RuStore, Google Play,
    AppGallery, APKPure: versionCode не больше текущего принятого или та же версия источника ждёт решения по подписи
    либо отклонена — без скачивания; ссылка
    (ETag/Last-Modified/Length) и F-Droid (рекомендуемая версия) — метка та же — тоже. Иначе — скачать и сравнить
    versionCode самого APK. Новая версия из Play или APKPure только набором файлов — "same" и отметка у карточки
    (текущая остаётся); эту версию Play следующие ночи уже не запрашивают. Метка сверки с RuStore без скачивания
    остаётся. force (первая проверка после «Сменить источник») — скачивать, даже если новее нет, и набор файлов —
    отказ: новый источник проверяется своим файлом. retry_split — ручная проверка: повторить доставку ранее
    отклонённой версии, потому что Play мог начать отдавать её одним APK."""
    account = _account(c, app["source"], app["google_account_id"])
    latest = env.sources.latest(app["source"], app["source_ref"], app["source_etag"], account=account)
    with jobs.hold(env.cfg.download_lock):
        shelf = finish_move(env.cfg, c, db.get_shelf(c, shelf.id))
        fresh = _same_source(c, shelf.id, app) if shelf else None
        if fresh is None:
            raise store.AppGone(app["package"])
        if not retry_split and db.active_for(c, shelf.id, app["package"]):
            raise store.AppGone(app["package"])
        return _publish_check(env, c, shelf, fresh, work, latest, account, force=force, retry_split=retry_split)


def _same_source(c, shelf_id, app):
    current = db.get_app(c, shelf_id, app["package"])
    fields = ("source", "source_ref", "google_account_id", "source_etag", "published_at")
    return current if current is not None and all(app[key] == current[key] for key in fields) else None


def _publish_check(env, c, shelf, app, work, latest, account, *, force, retry_split) -> str:
    pkg = app["package"]
    current = db.current_version(c, shelf.id, pkg)
    known = current["version_code"] if current is not None else None
    split_mark = f"split:{latest.version_code}" if app["source"] == "play" else ""
    note = ""
    pending = c.execute("SELECT source, version_code FROM android_versions WHERE shelf_id=? AND package=? "
                        "AND role='pending'", (shelf.id, pkg)).fetchone()
    # та же версия того же источника уже ждёт решения по подписи или отклонена — не скачивать её каждую ночь
    decided = latest.version_code is not None and (
        pending is not None and (pending["source"], pending["version_code"]) == (app["source"], latest.version_code)
        or db.rejected_code(c, shelf.id, pkg, app["source"], latest.version_code))
    missing = current is not None and not available(env.cfg, shelf, current)
    skip_split = not retry_split and bool(split_mark) and app["source_etag"] == split_mark
    if core is not None:
        action = core.apk_check(known, latest.version_code, latest.changed, bool(decided), missing, force, skip_split)
    elif not missing and not force and known is not None and (latest.version_code is not None and latest.version_code <= known
                                                             or latest.version_code is None and not latest.changed or decided):
        action = "same"
    else:
        action = "split" if not force and known is not None and skip_split else "fetch"
    if action == "same":
        result = "same"
        note = _notice(app["last_error"])  # не скачивали — сверку с RuStore не повторяли
    elif action == "split":
        result, note = "same", SPLIT_UPDATE
    else:
        try:
            _, result, note = _download(env, c, shelf, app["source"], app["source_ref"], work, expected_package=pkg,
                                        name_hint=app["name"], account=account, already_locked=True)
        except SplitOnly:
            if known is None or force:  # первой версии нет — это ошибка добавления, а не отметка
                raise
            result, note = "same", SPLIT_UPDATE
    if missing and not available(env.cfg, shelf, db.current_version(c, shelf.id, pkg)):
        raise SourceError("Файл APK отсутствует или повреждён. Загрузите тот же APK для восстановления.")
    if current and not current["provenance"] and (legacy := _notice(app["last_error"])):
        c.execute("UPDATE android_versions SET provenance=? WHERE id=?", (legacy, current["id"]))
    db.set_status(c, shelf.id, pkg, "ok", note)
    state = "pending" if result == "same" and pending else result
    db.set_checked(c, shelf.id, pkg, env.now(), state, split_mark if note == SPLIT_UPDATE else latest.etag or None)
    if result == "pending":
        _pending_mail(env, c, shelf, pkg)
    return result


def _pending_mail(env, c, shelf: db.Shelf, package: str) -> None:
    """Проверка нашла версию с другим ключом: на публичной полке и полке владельца — письмо владельцу, одно до
    решения (db.pending_mail_key). Полки участников решают сами участники — им письма нет."""
    user = people.get_user(c, shelf.user_id) if shelf.user_id is not None else None
    if shelf.user_id is not None and (user is None or user.role != people.OWNER):
        return
    app = db.get_app(c, shelf.id, package)
    p = c.execute("SELECT version_name, version_code, rotation_min_sdk FROM android_versions WHERE shelf_id=? "
                  "AND package=? AND role='pending'", (shelf.id, package)).fetchone()
    if app is None or p is None:
        return
    where, page = (("публичной Android-полке", "/android/public") if shelf.user_id is None
                   else ("вашей Android-полке", "/android"))
    chain = ("Разработчик подтвердил смену ключа подписанной цепочкой." if p["rotation_min_sdk"]
             else "Цепочка смены ключа не подтверждена: установка может потребовать удаления приложения с данными.")
    name = db.app_name(app["name"], package)
    notify.once(c, db.pending_mail_key(shelf.id, package), f"appshelf: другая подпись у {name}",
                f"На {where} у «{name}» ({package}) новая версия {p['version_name']} ({p['version_code']}) "
                f"подписана другим ключом. {chain}\nПока решения нет, доступна прежняя версия.\n"
                f"Сравнить и решить: {env.cfg.public_base}{page}\n", env.send, env.cfg.mail_to, env.now())


def check_all(env, c, work: Path) -> str:
    """Ночная проверка всех Android-полок (spec §9): "" — проверять нечего; ошибка одного приложения не
    останавливает остальные. pending считается обновлением; в итоге — сколько версий на всех полках ждут решения по
    подписи (если есть). Google Play не принял токен аккаунта — подключение
    истекло: его приложения этой ночью пропускаются и в итог не идут, остальные аккаунты и источники — дальше."""
    for sid, package in c.execute("SELECT shelf_id, package FROM android_versions WHERE role='pending'").fetchall():
        if shelf := db.get_shelf(c, sid):
            _pending_mail(env, c, shelf, package)
    apps = db.apps_to_check(c)
    updated = same = errors = 0
    for app in apps:
        shelf = db.get_shelf(c, app["shelf_id"])
        if shelf is None:
            continue
        if app["source"] == "play":
            acct = people.get_google(c, app["google_account_id"])
            if acct is not None and acct.play != "ok":  # истекло раньше этой ночью
                continue
        try:
            if check_app(env, c, shelf, app, work / f"{shelf.id}-{app['package']}") == "same":
                same += 1
            else:
                updated += 1
        except store.AppGone:  # сняли с полки посреди проверки
            continue
        except play.PlayAuthError:
            if _same_source(c, shelf.id, app):
                play_expired(env, c, app["google_account_id"])
            continue
        except Exception as e:
            if isinstance(e, jobs.LowSpace):
                jobs.low_space(env, c, e)
            errors += 1
            with store.tx(c):
                if _same_source(c, shelf.id, app) and not db.active_for(c, shelf.id, app["package"]):
                    app_failed(c, shelf.id, app["package"], e, env.now())
    waiting = c.execute("SELECT COUNT(*) FROM android_versions WHERE role='pending'").fetchone()[0]
    if not apps and not waiting:
        return ""
    return (f"Android: обновлено {updated}, без изменений {same}, ошибок {errors}"
            + (f", ждут решения по подписи: {waiting}" if waiting else ""))


def app_failed(c, shelf_id: int, package: str, e: Exception, now: str) -> None:
    """Ошибка — у карточки. Есть текущая версия — приложение остаётся «ok» со строкой ошибки и итогом проверки error:
    ставить можно, повторит ночь или «Проверить обновление»."""
    if core is not None:
        return core.failure_android(c, db, shelf_id, package, describe(e), NOTICES, now)
    app = db.get_app(c, shelf_id, package)
    if app is None:
        return
    if db.has_current(c, shelf_id, package):
        note = _notice(app["last_error"])
        db.set_status(c, shelf_id, package, "ok", (note + "\n" if note else "") + describe(e))
        db.set_checked(c, shelf_id, package, now, "error")
    else:
        db.set_status(c, shelf_id, package, "error", describe(e))


def _copy_to_public(env, c, shelf: db.Shelf, package: str, payload: dict, work: Path) -> None:
    """Принятые APK полки владельца — независимыми копиями, без обращения к магазину.
    Повторный запуск дополняет историю, сохраняя настройки публичной карточки и проверку новой подписи."""
    with jobs.hold(env.cfg.download_lock):
        shelf = finish_move(env.cfg, c, db.get_shelf(c, shelf.id))
        if shelf is None:
            raise store.AppGone(package)
        source_id = payload["from_shelf"]
        source = finish_move(env.cfg, c, db.get_shelf(c, source_id))
        _space(env)
        with store.tx(c):
            user = people.get_user(c, source.user_id) if source is not None and source.user_id is not None else None
            owner = user is not None and user.role == people.OWNER
            original = db.get_app(c, source_id, package) if owner and shelf.user_id is None else None
            listed = original is not None and db.current_version(c, source_id, package) is not None
            if core is not None:
                error = core.copy_guard(shelf.user_id is None, owner, listed, bool(original and original["paid"]))
                if error:
                    raise SourceError(error)
            elif shelf.user_id is not None or not owner:
                raise SourceError("Копировать в публичную можно только с полки владельца")
            elif not listed:
                raise SourceError("Приложение больше не доступно на полке владельца")
            elif original["paid"]:
                raise SourceError("Купленное в Google Play нельзя добавлять на публичную полку")
            plan = db.copy_preview(c, source, shelf, package)
            chosen = set(payload.get("digests", ()))
            versions = db.copy_selection(plan, chosen)
            target = plan["target"]
            signer = db.copy_signer(plan, versions) if versions else ""
            confirmed = plan["snapshot"] == payload.get("snapshot")
            if core is not None:
                if error := core.copy_checked(versions, chosen, confirmed, signer):
                    raise SourceError(error)
            elif not chosen or not confirmed or {v["sha256"] for v in versions} != chosen:
                raise SourceError("Версии изменились — откройте сравнение на личной полке и подтвердите заново")
            elif sum(v["signer"] != signer for v in versions) > 1:
                raise SourceError("Можно скопировать только один APK с другой подписью за раз. Измените выбор")
            if target is None:
                db.put_app(c, shelf.id, package, original["name"], original["source"], original["source_ref"], env.now(),
                           google_account_id=original["google_account_id"])
                db.set_source(c, shelf.id, package, original["source"], original["source_ref"], original["source_page"])
            db.set_status(c, shelf.id, package, "downloading")
        work.mkdir(parents=True, exist_ok=True)
        path = work / "app.apk"
        for version in versions:
            if c.execute("SELECT 1 FROM android_versions WHERE shelf_id=? AND package=? AND sha256=?",
                         (shelf.id, package, version["sha256"])).fetchone() or db.rejected_apk(
                             c, shelf.id, package, version["sha256"]):
                continue
            # Дополнение истории не заменяет сборку, по которой владелец ещё не принял решение.
            current = db.current_version(c, shelf.id, package)
            if current is not None and current["signer"] != version["signer"] and c.execute(
                    "SELECT 1 FROM android_versions WHERE shelf_id=? AND package=? AND role='pending'",
                    (shelf.id, package)).fetchone():
                continue
            _space(env)
            folder = shelf_root(env.cfg, source) / version["dir"]
            try:
                shutil.copyfile(folder / apk_name(package, version["version_name"]), path)
                icon = (folder / "icon.png").read_bytes()
            except OSError:  # в пути — токен личной полки, а ошибку видят на публичной
                raise SourceError("APK на полке владельца сейчас недоступен — повторите позже") from None
            if ipa.sha256(path) != version["sha256"]:
                raise apk.ApkError("Сохранённый APK повреждён — контрольная сумма не совпала")
            _, result = store_apk(env, c, shelf, path, source=version["source"], source_ref=original["source_ref"],
                                  expected_package=package, expected_signer=version["signer"], name_hint=original["name"],
                                  icon=icon, allow_older=True, provenance=version["provenance"])
            if result != "same":
                db.copy_whats_new(c, source_id, shelf.id, package, version)
            if result == "pending":
                _pending_mail(env, c, shelf, package)
        if target is None:
            # Метка личного источника могла относиться к версии, которую не копировали или ещё не приняли.
            db.set_etag(c, shelf.id, package, "")
        notice = original["last_error"] if target is None else target["last_error"]
        failed = target is not None and db.get_app(c, shelf.id, package)["check_result"] == "error"
        db.set_status(c, shelf.id, package, "ok", notice if failed else _notice(notice))


def run_job(env, c, job) -> None:
    """Задание обработчика: add (payload source, ref, name; play — и account, apkpure — и ack), copy (from_shelf), upload (path, name,
    package?), check (package; после «Сменить источник» — payload previous: отказ нового источника возвращает
    прежний). Google Play не принял токен — задание снова в очереди, подключение истекло (ждёт нового)."""
    shelf, payload = None, {}
    package = job["package"] or ""
    work = env.cfg.tmp_dir / "web" / f"android-{job['id']}"
    gid = None
    try:
        payload = json.loads(job["payload"]) if job["payload"] else {}
        package = package or payload.get("package", "")
        shelf = db.get_shelf(c, job["shelf_id"])
        if shelf is None:
            raise store.AppGone(package)
        card = db.get_app(c, shelf.id, package) if package else None
        if card is not None and card["source"] == "play":
            gid = card["google_account_id"]
        if package and job["kind"] != "copy":
            db.set_status(c, shelf.id, package, "downloading")
        if job["kind"] == "add":
            gid = payload.get("account") or gid
            package, result, _ = _download(env, c, shelf, payload["source"], payload["ref"], work, expected_package=package or None,
                                    name_hint=payload.get("name", ""), account=_account(c, payload["source"], gid),
                                    ack=payload.get("ack") is True, allow_older=True,
                                    source_page=payload.get("source_page", ""),
                                    keep_current=payload.get("keep_current") is True, job_id=job["id"],
                                    rotation_snapshot=payload.get("rotation", ""))
            if result == "same":
                raise apk.ApkError("этот APK уже на полке или был отклонён — выберите другую сборку")
            if result == "pending":
                _pending_mail(env, c, shelf, package)
        elif job["kind"] == "copy":
            _copy_to_public(env, c, shelf, package, payload, work)
        elif job["kind"] == "upload":
            with jobs.hold(env.cfg.download_lock):
                shelf = finish_move(env.cfg, c, db.get_shelf(c, shelf.id))  # токен мог смениться, пока ждали замок
                if shelf is None:
                    raise store.AppGone(package)
                package, result = store_apk(env, c, shelf, Path(payload["path"]), source="upload", source_ref="",
                                      expected_package=package or None, expected_signer="",
                                      name_hint=payload.get("name", ""), icon=None, allow_older=True, job_id=job["id"])
            if result == "same":  # файл не лёг на полку — человек должен это увидеть, а карточка — не «скачивается»
                raise apk.ApkError("этот APK уже на полке или был отклонён — выберите другую сборку")
            if result == "pending":
                _pending_mail(env, c, shelf, package)
        elif change := payload.get("source_change"):
            gid = change.get("account")
            account = _account(c, change["source"], gid)
            if account is not None:
                user = people.get_user(c, account.user_id)
                if not _own_shelf(shelf, account) and (shelf.user_id is not None or user.role != people.OWNER):
                    raise SourceError(ACCOUNT_GONE)
            _, result, note = _download(env, c, shelf, change["source"], change["ref"], work,
                                        expected_package=package, name_hint=card["name"] if card else "",
                                        ack=change["ack"], promote_source=True, account=account)
            db.set_status(c, shelf.id, package, "ok", note)
            db.set_checked(c, shelf.id, package, env.now(), result)
        else:
            app = db.get_app(c, shelf.id, package)
            if app is None:
                raise store.AppGone(package)
            previous = payload.get("previous")  # прежние (source, ref, etag, source_page) — откатить при отказе
            try:
                check_app(env, c, shelf, app, work, force=bool(previous), retry_split=True)
            except (apk.ApkError, net.FetchError, SourceError, jobs.ArchiveUnavailable, jobs.LowSpace) as e:
                if not previous:
                    raise
                db.set_source(c, shelf.id, package, previous[0], previous[1], previous[3] if len(previous) > 3 else "")
                db.set_etag(c, shelf.id, package, previous[2] or "")
                if isinstance(e, jobs.LowSpace):
                    jobs.low_space(env, c, e)
                raise SourceError(describe(e) + NOT_CHANGED) from e
        db.finish_job(c, job["id"], "done", env.now())
    except store.AppGone:
        db.finish_job(c, job["id"], "cancelled", env.now(), "снято с полки во время скачивания")
    except play.PlayAuthError:  # как SessionExpired у Apple ID: задание ждёт, пока аккаунт не подключат заново
        if payload.get("source_change"):
            db.finish_job(c, job["id"], "error", env.now(), "Подключите Google Play заново" + NOT_CHANGED)
            db.set_status(c, shelf.id, package, "ok" if db.has_current(c, shelf.id, package) else "error",
                          "Google Play недоступен" + NOT_CHANGED)
        else:
            db.requeue_job(c, job["id"])
        if package and not payload.get("source_change"):
            db.set_status(c, shelf.id, package, "queued")
        if gid is not None:
            play_expired(env, c, gid)
    except Exception as e:  # ошибка задания — текст у карточки и у задания
        if isinstance(e, jobs.LowSpace):
            jobs.low_space(env, c, e)
        error = describe(e) + (NOT_CHANGED if isinstance(payload, dict) and payload.get("source_change") else "")
        with store.tx(c):
            if isinstance(e, SplitOnly):
                payload["split_only"], payload["alternatives"] = True, e.alternatives
                c.execute("UPDATE android_jobs SET payload=? WHERE id=?",
                          (json.dumps(payload, ensure_ascii=False), job["id"]))
            db.finish_job(c, job["id"], "error", env.now(), error)
            bound = c.execute("SELECT package FROM android_jobs WHERE id=?", (job["id"],)).fetchone()
            if package or (bound is not None and (package := bound["package"])):
                app_failed(c, job["shelf_id"], package, e, env.now())
    finally:
        if job["kind"] == "upload" and isinstance(payload, dict) and payload.get("path"):
            Path(payload["path"]).unlink(missing_ok=True)
        shutil.rmtree(work, ignore_errors=True)


def rotate_shelf(cfg, c, shelf_id: int, *, transaction=None) -> db.Shelf | None:
    """Новый случайный токен каталога Android-полки: appshelf rotate-token и смена PIN публичной полки (spec §7, §8).
    Файлы внутри не меняются — ссылки на APK строятся на странице. Как jobs.move_shelf: новый токен сначала ложится
    в shelf_next, сбой посередине доделает jobs.move_shelves или первая же запись либо удаление в каталоге полки
    (finish_move); под замком скачивания store_apk не пишет в прежний каталог. Идёт задание полки или чьё-то скачивание — AccountBusy, архив недоступен — ArchiveUnavailable; полку
    удалили, пока ждали замок, — None. transaction позволяет сменить PIN вместе с записью shelf_next:
    после COMMIT незавершённый перенос доделывается уже с новым PIN."""
    jobs._archive(cfg)
    try:
        with jobs.hold(cfg.download_lock, jobs.REMOVE_LOCK_WAIT):
            with transaction if transaction is not None else store.tx(c):
                if c.execute("SELECT 1 FROM android_jobs WHERE shelf_id=? AND status='running'",
                             (shelf_id,)).fetchone() is not None:
                    raise jobs.AccountBusy(f"Android-полка №{shelf_id}")
                shelf = db.get_shelf(c, shelf_id)
                if shelf is None:
                    return None
                if not shelf.shelf_next:
                    db.set_shelf_next(c, shelf_id, secrets.token_hex(16))
            return finish_move(cfg, c, db.get_shelf(c, shelf_id))
    except IpatoolError as e:  # не дождались замка скачивания
        raise jobs.AccountBusy(f"Android-полка №{shelf_id}") from e


def _move_dirs(cfg, c, shelf: db.Shelf) -> None:
    """Перенос под замком скачивания. При коллизии номер каталога не определяет, какая копия исправна."""
    src, dst = cfg.archive / shelf.shelf, cfg.archive / shelf.shelf_next
    if src.is_dir() and not dst.exists():
        os.replace(src, dst)
    elif src.is_dir():
        versions = {row["dir"]: row for row in c.execute("SELECT * FROM android_versions WHERE shelf_id=?", (shelf.id,))}
        for d in src.iterdir():
            if db.ANDROID_DIR_RE.fullmatch(d.name):
                target = dst / d.name
                if target.exists():
                    version = versions.get(d.name)
                    if version is not None and _matches_version(target, version):
                        shutil.rmtree(d)
                        continue
                    if version is None or not _matches_version(d, version):
                        raise jobs.ArchiveUnavailable("ни одна из копий APK не совпадает с записью версии")
                    shutil.rmtree(target)
                os.replace(d, target)
        src.rmdir()  # старый адрес должен исчезнуть до фиксации нового токена


def _matches_version(folder: Path, version) -> bool:
    path = folder / apk_name(version["package"], version["version_name"])
    return (path.is_file() and (folder / "icon.png").is_file() and path.stat().st_size == version["size"]
            and ipa.sha256(path) == version["sha256"])


def finish_move(cfg, c, shelf: db.Shelf | None) -> db.Shelf | None:
    """Под замком скачивания: смена токена прервалась (shelf_next) — доделать, прежде чем писать в каталог полки или
    удалять из него, иначе файлы лягут в каталог отозванного токена, а строки — к новому. Сбой шары —
    ArchiveUnavailable (без пути: в нём токен)."""
    if shelf is None or not shelf.shelf_next:
        return shelf
    jobs._archive(cfg)  # шара не смонтирована — не перенесли бы ничего, а новый токен записался бы
    try:
        _move_dirs(cfg, c, shelf)
    except OSError as e:
        raise jobs.ArchiveUnavailable(f"перенос каталога полки не завершён: {store.fs_error(e)}") from e
    db.finish_shelf_move(c, shelf.id)
    return db.get_shelf(c, shelf.id)


def recover(c, now: str) -> None:
    """После перезапуска appshelf-web (его tmp/web уже очищен): прерванные задания — снова в очередь, загрузки,
    чей файл пропал вместе с tmp, — ошибка с просьбой загрузить заново и у карточки (иначе «скачивается…» навсегда)."""
    with store.tx(c):
        if core is not None:
            core.recover_android(c, db, now)
        else:
            for row in c.execute("SELECT id, payload FROM android_jobs WHERE status='running'").fetchall():
                payload = db.job_payload(row)
                if payload.get("interrupted"):
                    db.finish_job(c, row["id"], "error", now, "Загрузка дважды прервана. Проверьте APK и повторите вручную")
                else:
                    payload["interrupted"] = True
                    c.execute("UPDATE android_jobs SET payload=? WHERE id=?", (json.dumps(payload), row["id"]))
            db.requeue_running(c)
    for job in c.execute("SELECT id, shelf_id, package, payload FROM android_jobs "
                         "WHERE kind='upload' AND status='queued'").fetchall():
        if core is not None:
            available = core.upload_available(job["payload"] or "{}", True)
        else:
            try:
                payload = json.loads(job["payload"] or "{}")
                path = payload.get("path") if isinstance(payload, dict) else None
                available = isinstance(path, str) and bool(path) and Path(path).is_file()
            except (ValueError, OSError):
                available = False
        if not available:
            with store.tx(c):
                db.finish_job(c, job["id"], "error", now, UPLOAD_LOST)
                if job["package"]:
                    app_failed(c, job["shelf_id"], job["package"], SourceError(UPLOAD_LOST), now)
    # Старый обработчик мог создать первую карточку и завершить задание, так и не записав её пакет.
    stalled = c.execute("""
        SELECT a.shelf_id, a.package FROM android_apps a
        WHERE a.status IN ('queued', 'downloading') AND NOT EXISTS (
            SELECT 1 FROM android_jobs j WHERE j.shelf_id=a.shelf_id AND j.status='queued'
            AND (j.package=a.package OR j.package='' AND (
                j.kind='upload' AND a.source='upload'
                OR j.kind='add' AND (CASE WHEN json_valid(j.payload)
                   THEN json_extract(j.payload, '$.ref') END)=a.source_ref
            ))
        )
        """).fetchall()
    for shelf_id, package in stalled:
        app_failed(c, shelf_id, package, SourceError("Предыдущая загрузка не завершилась. Повторите добавление"), now)


def hide_pending(cfg, c) -> None:
    """При старте appshelf-web: версии pending, скачанные до случайных имён каталогов, — под случайное имя
    (db.hide_pending), под замком скачивания. Архив недоступен, замок занят, сбой шары — в журнал (без пути: в нём
    токен), повторит следующий старт; служба из-за этого не встаёт."""
    rows = [r for r in c.execute("SELECT id, shelf_id, dir FROM android_versions WHERE role='pending'").fetchall()
            if not db.PENDING_DIR_RE.search(r["dir"])]
    if not rows:
        return
    try:
        jobs._archive(cfg)
        with jobs.hold(cfg.download_lock, jobs.REMOVE_LOCK_WAIT):
            for r in rows:
                shelf = finish_move(cfg, c, db.get_shelf(c, r["shelf_id"]))
                if shelf is not None:
                    db.hide_pending(c, shelf_root(cfg, shelf), shelf.id, r["id"])
    except (jobs.ArchiveUnavailable, IpatoolError, OSError) as e:
        if isinstance(e, IpatoolError):
            why = "идёт скачивание"
        else:
            why = (e.strerror or type(e).__name__) if isinstance(e, OSError) else str(e)
        print(f"appshelf: версии, ждущие решения по подписи, не перенесены под случайное имя: {why}", file=sys.stderr)
