"""Durable, owner-bound APK chunks on local disk; finalization enqueues exactly one existing upload job."""
from __future__ import annotations

import hashlib
import json
import math
import os
import re
import secrets
import shutil
import threading
from contextlib import contextmanager
from datetime import datetime, timedelta
from pathlib import Path

from .._native import core
from .. import jobs, store
from ..config import GB
from . import db, net

CHUNK_SIZE = 1024 * 1024
MAX_RESERVED = 2 * GB
USER_RESERVED = GB  # один участник не занимает всё место для загрузок
TTL = timedelta(days=7)
EMPTY_TTL = timedelta(hours=1)  # без единой части загрузка брошена; затихшая на этот срок держит только полученное
LOCK = threading.RLock()  # One web process; also shared with user deletion and recovery.
IDLE = threading.Condition(LOCK)
WRITING: dict[str, int] = {}


@contextmanager
def writing(upload_id, size):
    """Called under LOCK after validation. Keep the reservation but release LOCK for disk I/O."""
    WRITING[upload_id] = size
    LOCK.release()
    try:
        yield
    finally:
        LOCK.acquire()
        del WRITING[upload_id]
        IDLE.notify_all()


NO_ROOM = "На сервере сейчас мало места для этого файла. Отправка продолжится позже"
NO_ROOM_PART = "На сервере сейчас нет места, чтобы продолжить загрузку. Полученные части сохранены; отправка продолжится позже"
HEX = re.compile(r"[a-f0-9]{32}")
DIGEST = re.compile(r"[a-f0-9]{64}")
CANCELLED = "Эту передачу отменили на сервере"
INSERT_CANCELLATION = ("INSERT OR IGNORE INTO android_upload_cancellations "
                       "(user_id, client_id, upload_id, shelf_id, cancelled_at) ")


class UploadError(Exception):
    def __init__(self, status: int, message: str):
        self.status, self.message = status, message
        super().__init__(message)


class Uploads:
    def __init__(self, cfg, disk_free=None):
        self.cfg = cfg
        self.root = cfg.data_dir / "uploads"
        self.disk_free = disk_free or jobs.free_bytes

    def room(self, need: int, message: str) -> None:
        """Квоты — учётные, а на том же диске база: после записи остаётся запас, как у скачиваний (jobs.RESERVE)."""
        if self.disk_free(self.cfg.data_dir) - need - sum(WRITING.values()) < jobs.RESERVE:
            raise UploadError(507, message)

    def folder(self, upload_id: str) -> Path:
        if not HEX.fullmatch(upload_id):
            raise UploadError(404, "Загрузка не найдена")
        return self.root / upload_id

    def cleanup(self, c, now: str) -> None:
        moment = datetime.fromisoformat(now)
        cutoff, empty = (moment - TTL).isoformat(), (moment - EMPTY_TTL).isoformat()
        with LOCK:
            c.execute("DELETE FROM android_upload_cancellations WHERE cancelled_at<? OR "
                      "NOT EXISTS (SELECT 1 FROM users WHERE id=android_upload_cancellations.user_id)", (cutoff,))
            # Квитанции из снимка SQLite не содержат локальных файлов докачки.
            for (upload_id,) in c.execute("SELECT id FROM android_uploads WHERE job_id IS NULL").fetchall():
                if upload_id not in WRITING and not self.folder(upload_id).is_dir():
                    c.execute("DELETE FROM android_uploads WHERE id=?", (upload_id,))
            for row in c.execute("SELECT u.* FROM android_uploads u WHERE "
                                 "(u.updated_at < ? OR (u.job_id IS NULL AND u.parts='{}' AND u.updated_at < ?) "
                                 "OR NOT EXISTS (SELECT 1 FROM users WHERE id=u.user_id) "
                                 "OR NOT EXISTS (SELECT 1 FROM android_shelves WHERE id=u.shelf_id) "
                                 "OR (u.package<>'' AND NOT EXISTS (SELECT 1 FROM android_apps a "
                                 "WHERE a.shelf_id=u.shelf_id AND a.package=u.package)))",
                                 (cutoff, empty)).fetchall():
                if row["id"] in WRITING or self.active(c, row):
                    continue
                shutil.rmtree(self.folder(row["id"]), ignore_errors=True)
                c.execute("DELETE FROM android_uploads WHERE id=?", (row["id"],))
            if self.root.is_dir():
                known = {r[0] for r in c.execute("SELECT id FROM android_uploads")}
                for folder in self.root.iterdir():
                    if folder.is_dir() and HEX.fullmatch(folder.name) and folder.name not in known and folder.name not in WRITING:
                        store.rmtree_logged(folder)  # сбой удаления не останавливает обработчик заданий

    def remove_user(self, c, user_id: int) -> None:
        with LOCK:
            for row in c.execute("SELECT * FROM android_uploads WHERE user_id=?", (user_id,)).fetchall():
                IDLE.wait_for(lambda: row["id"] not in WRITING)
                row = c.execute("SELECT * FROM android_uploads WHERE id=?", (row["id"],)).fetchone()
                if row is None or self.active(c, row):
                    continue
                shutil.rmtree(self.folder(row["id"]), ignore_errors=True)
                c.execute("DELETE FROM android_uploads WHERE id=?", (row["id"],))

    def active(self, c, row) -> bool:
        if row["job_id"] is None:
            return False
        job = c.execute("SELECT status,payload FROM android_jobs WHERE id=?", (row["job_id"],)).fetchone()
        return bool(job and job["status"] in ("queued", "running") and db.job_payload(job).get("path")
                    == str(self.folder(row["id"]) / "complete.apk"))

    def get(self, c, upload_id: str, user_id: int, shelf_id: int, now: str):
        self.folder(upload_id)
        row = c.execute("SELECT * FROM android_uploads u WHERE id=? AND user_id=? AND shelf_id=? "
                        "AND EXISTS (SELECT 1 FROM users WHERE id=u.user_id) "
                        "AND EXISTS (SELECT 1 FROM android_shelves WHERE id=u.shelf_id)",
                        (upload_id, user_id, shelf_id)).fetchone()
        if row is None and c.execute("SELECT 1 FROM android_upload_cancellations WHERE user_id=? AND shelf_id=? "
                                     "AND upload_id=?", (user_id, shelf_id, upload_id)).fetchone():
            raise UploadError(410, CANCELLED)
        if row is None or row["job_id"] is None and not self.folder(upload_id).is_dir():
            raise UploadError(404, "Загрузка недоступна. Отмените эту передачу и выберите файл заново")
        age = datetime.fromisoformat(now) - datetime.fromisoformat(row["updated_at"])
        if row["job_id"] is None and (age > TTL or age > EMPTY_TTL and not json.loads(row["parts"])):
            raise UploadError(410, "Срок докачки истёк. Отмените эту передачу и загрузите файл заново")
        return row

    @staticmethod
    def view(row) -> dict:
        return {"id": row["id"], "size": row["size"], "fingerprint": row["fingerprint"],
                "chunk_size": CHUNK_SIZE, "parts": json.loads(row["parts"]), "job_id": row["job_id"],
                "expires_at": Uploads.expires(row)}

    @staticmethod
    def expires(row) -> str:
        ttl = TTL if json.loads(row["parts"]) else EMPTY_TTL
        return (datetime.fromisoformat(row["updated_at"]) + ttl).isoformat()

    @staticmethod
    def received(row) -> int:
        if core is not None:
            return core.upload_received(row["size"], row["parts"], CHUNK_SIZE)
        return sum(min(CHUNK_SIZE, row["size"] - int(index) * CHUNK_SIZE) for index in json.loads(row["parts"]))

    def reserved(self, row, moment: datetime) -> int:
        """Место загрузки: идущая — заявленный размер, затихшая — полученные части, переданная — файл до обработки."""
        if row["job_id"] is not None:
            folder = self.folder(row["id"])
            return row["size"] if folder.is_dir() and any(folder.iterdir()) else 0
        if row["id"] in WRITING or moment - datetime.fromisoformat(row["updated_at"]) < EMPTY_TTL:
            return row["size"]
        return self.received(row)

    def _quota(self, rows, user_id, moment, size, *, resuming):
        if core is not None:
            reserved = [(item["user_id"] == user_id and item["job_id"] is None, self.reserved(item, moment))
                        for item in rows]
            return core.upload_quota(reserved, size, USER_RESERVED, MAX_RESERVED, resuming)
        mine = [item for item in rows if item["user_id"] == user_id and item["job_id"] is None]
        if (not resuming and len(mine) >= 2) or sum(self.reserved(item, moment) for item in mine) + size > USER_RESERVED:
            return "user"
        return "server" if sum(self.reserved(item, moment) for item in rows) + size > MAX_RESERVED else ""

    def pending(self, c, user_id: int, everyone: bool, now: str) -> list[dict]:
        """Незавершённые загрузки участника (владельцу — всех) для страницы «Добавить»."""
        with LOCK, store.tx(c):
            self.cleanup(c, now)
            rows = c.execute("SELECT u.*, p.name AS person, s.user_id IS NULL AS public FROM android_uploads u "
                             "JOIN users p ON p.id=u.user_id JOIN android_shelves s ON s.id=u.shelf_id "
                             "WHERE u.job_id IS NULL AND (? OR (u.user_id=? AND s.user_id=?)) ORDER BY u.created_at",
                             (everyone, user_id, user_id)).fetchall()
        return [{"id": r["id"], "filename": r["filename"], "name": r["name"], "package": r["package"],
                 "size": r["size"], "received": self.received(r), "updated_at": r["updated_at"], "expires_at": self.expires(r),
                 "person": r["person"], "mine": r["user_id"] == user_id, "public": bool(r["public"])} for r in rows]

    def by_id(self, c, upload_id: str):
        """Любая загрузка — для отмены владельцем со страницы «Добавить»."""
        self.folder(upload_id)
        row = c.execute("SELECT * FROM android_uploads WHERE id=?", (upload_id,)).fetchone()
        if row is None:
            raise UploadError(404, "Загрузка уже отменена или завершена")
        return row

    @staticmethod
    def _client_upload(c, user_id: int, client_id: str):
        return c.execute("SELECT * FROM android_uploads WHERE user_id=? AND (client_id=? OR id=(SELECT upload_id "
                         "FROM android_upload_clients WHERE user_id=? AND client_id=?))",
                         (user_id, client_id, user_id, client_id)).fetchone()

    def cancel_client(self, c, user_id: int, shelf_id: int | None, client_id, now: str) -> dict:
        """Отмена передачи, чей ответ на создание не дошёл до браузера: по её client_id, без номера загрузки."""
        if not isinstance(client_id, str) or not HEX.fullmatch(client_id):
            raise UploadError(400, "Неверные сведения о файле")
        with LOCK:
            row = self._client_upload(c, user_id, client_id)
            if row is not None and row["shelf_id"] != shelf_id:
                raise UploadError(409, "Эта передача закреплена за другой полкой")
            if row is not None and row["job_id"] is not None:
                return {"job_id": row["job_id"]}
            if row is not None:
                self.cancel(c, row, now)
            else:
                c.execute(INSERT_CANCELLATION + "VALUES (?,?,?,?,?)", (user_id, client_id, "", shelf_id, now))
        return {"cancelled": True}

    def create(self, c, user_id: int, shelf_id: int, payload: dict, now: str) -> dict:
        if core is not None:
            if error := core.upload_metadata(payload, net.MAX_APK):
                raise UploadError(*error)
        elif not isinstance(payload, dict):
            raise UploadError(400, "Неверные сведения о файле")
        size, client = payload.get("size"), payload.get("client_id", "")
        fingerprint, package = payload.get("fingerprint", ""), payload.get("package", "")
        name, filename = payload.get("name", ""), payload.get("filename", "")
        if core is None:
            if type(size) is not int or not 0 < size <= net.MAX_APK:
                raise UploadError(413, "Выберите непустой APK до 1 ГБ")
            if (not isinstance(client, str) or not HEX.fullmatch(client)
                    or not isinstance(fingerprint, str) or not DIGEST.fullmatch(fingerprint)
                    or not isinstance(package, str) or len(package) > 200):
                raise UploadError(400, "Неверные сведения о файле")
            if not isinstance(name, str) or not isinstance(filename, str) or not filename or len(filename) > 255:
                raise UploadError(400, "Неверное имя файла")
        with LOCK, store.tx(c):
            self.cleanup(c, now)
            if (not c.execute("SELECT 1 FROM users WHERE id=?", (user_id,)).fetchone()
                    or not c.execute("SELECT 1 FROM android_shelves WHERE id=?", (shelf_id,)).fetchone()
                    or package and not db.get_app(c, shelf_id, package)):
                raise UploadError(404, "Полка или приложение больше не существует")
            if c.execute("SELECT 1 FROM android_upload_cancellations WHERE user_id=? AND client_id=?",
                         (user_id, client)).fetchone():
                raise UploadError(410, CANCELLED)
            previous = self._client_upload(c, user_id, client)
            if previous is not None:
                if (previous["shelf_id"], previous["size"], previous["fingerprint"], previous["package"]) != (
                        shelf_id, size, fingerprint, package):
                    raise UploadError(409, "Эта передача уже закреплена за другим файлом или полкой")
                return self.view(previous)
            previous = c.execute("SELECT * FROM android_uploads WHERE user_id=? AND shelf_id=? AND size=? "
                                 "AND fingerprint=? AND package=? AND job_id IS NULL ORDER BY created_at DESC LIMIT 1",
                                 (user_id, shelf_id, size, fingerprint, package)).fetchone()
            if previous is not None:
                c.execute("INSERT INTO android_upload_clients VALUES (?,?,?)", (user_id, client, previous["id"]))
                return self.view(previous)
            moment, rows = datetime.fromisoformat(now), c.execute("SELECT * FROM android_uploads").fetchall()
            quota = self._quota(rows, user_id, moment, size, resuming=False)
            if quota == "user":
                raise UploadError(429, "Завершите или отмените предыдущую загрузку перед началом новой. "
                                       "Незавершённые загрузки — на странице «Добавить»")
            if quota == "server":
                raise UploadError(429, "Место для загрузок на сервере сейчас занято другими передачами. Повторите "
                                       "позже; владелец может отменить брошенные загрузки на странице «Добавить»")
            self.room(2 * size, NO_ROOM)  # части и собранный из них файл
            self.root.mkdir(parents=True, exist_ok=True, mode=0o700)
            upload_id = secrets.token_hex(16)
            folder = self.folder(upload_id)
            folder.mkdir(mode=0o700)
            try:
                c.execute("INSERT INTO android_uploads (id,user_id,shelf_id,client_id,package,name,filename,size,"
                          "fingerprint,created_at,updated_at) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                          (upload_id, user_id, shelf_id, client, package, name.strip()[:200], filename,
                           size, fingerprint, now, now))
            except BaseException:
                shutil.rmtree(folder)
                raise
            return self.view(self.get(c, upload_id, user_id, shelf_id, now))

    def part(self, c, row, index: int, raw: bytes, digest: str, now: str) -> dict:
        with LOCK:
            IDLE.wait_for(lambda: row["id"] not in WRITING)
            row = self.get(c, row["id"], row["user_id"], row["shelf_id"], now)
            if row["job_id"] is not None:
                return self.view(row)
            if core is not None:
                status = core.check_part(row["size"], index, CHUNK_SIZE, raw, digest)
            elif not 0 <= index < math.ceil(row["size"] / CHUNK_SIZE) or len(raw) != min(
                    CHUNK_SIZE, row["size"] - index * CHUNK_SIZE):
                status = 400
            elif not DIGEST.fullmatch(digest) or hashlib.sha256(raw).hexdigest() != digest:
                status = 422
            else:
                status = 200
            if status == 400:
                raise UploadError(400, "Неверный размер или номер части файла")
            if status == 422:
                raise UploadError(422, "Контрольная сумма части файла не совпала")
            parts = json.loads(row["parts"])
            key = str(index)
            if key in parts:
                if parts[key] != digest:
                    raise UploadError(409, "Сохранённая часть отличается. Выберите исходный файл")
                return self.view(row)
            moment = datetime.fromisoformat(now)
            if moment - datetime.fromisoformat(row["updated_at"]) >= EMPTY_TTL:
                # затихшая держала только полученное: продолжить — снова занять весь размер, если место есть
                others = c.execute("SELECT * FROM android_uploads WHERE id<>?", (row["id"],)).fetchall()
                quota = self._quota(others, row["user_id"], moment, row["size"], resuming=True)
                if quota == "user":
                    raise UploadError(429, "Завершите или отмените другую загрузку перед продолжением этой")
                if quota == "server":
                    raise UploadError(507, NO_ROOM_PART)
            self.room(row["size"] - self.received(row) + row["size"], NO_ROOM_PART)  # оставшиеся части и сборка
            folder = self.folder(row["id"])
            temp, dest = folder / f"{index}.tmp", folder / f"{index}.part"
            try:
                with writing(row["id"], len(raw)):
                    with temp.open("wb") as stream:
                        stream.write(raw)
                        stream.flush()
                        os.fsync(stream.fileno())
                    os.replace(temp, dest)
                parts[key] = digest
                c.execute("UPDATE android_uploads SET parts=?,updated_at=? WHERE id=?",
                          (json.dumps(parts, sort_keys=True), now, row["id"]))
            finally:
                temp.unlink(missing_ok=True)
            return self.view(self.get(c, row["id"], row["user_id"], row["shelf_id"], now))

    @staticmethod
    def _assemble(folder, parts, size):
        if core is not None:
            return core.assemble_upload(folder, size, CHUNK_SIZE, parts)
        with (folder / "assembled.tmp").open("xb") as output:
            for index in range(math.ceil(size / CHUNK_SIZE)):
                path = folder / f"{index}.part"
                raw = path.read_bytes() if path.is_file() else b""
                if hashlib.sha256(raw).hexdigest() != parts[str(index)]:
                    return index
                output.write(raw)
            output.flush()
            os.fsync(output.fileno())

    def finish(self, c, row, now: str) -> dict:
        with LOCK:
            IDLE.wait_for(lambda: row["id"] not in WRITING)
            row = self.get(c, row["id"], row["user_id"], row["shelf_id"], now)
            if row["job_id"] is not None:
                return self.view(row)
            parts, count = json.loads(row["parts"]), math.ceil(row["size"] / CHUNK_SIZE)
            if len(parts) != count:
                raise UploadError(409, "Не все части файла получены. Продолжите загрузку")
            folder = self.folder(row["id"])
            temp, dest = folder / "assembled.tmp", folder / "complete.apk"
            # После обрыва до COMMIT квитанции частей остаются единственной привязкой к передаче.
            dest.unlink(missing_ok=True)
            temp.unlink(missing_ok=True)
            self.room(row["size"], NO_ROOM_PART)
            queued = False
            try:
                with writing(row["id"], row["size"]):
                    bad = self._assemble(folder, parts, row["size"])
                    if bad is not None:
                        del parts[str(bad)]
                        with LOCK:
                            c.execute("UPDATE android_uploads SET parts=?,updated_at=? WHERE id=?",
                                      (json.dumps(parts), now, row["id"]))
                        raise UploadError(409, "Сохранённая часть повреждена. Продолжите загрузку: повторится только эта часть")
                    os.replace(temp, dest)
                with store.tx(c):
                    if (not c.execute("SELECT 1 FROM users WHERE id=?", (row["user_id"],)).fetchone()
                            or not c.execute("SELECT 1 FROM android_shelves WHERE id=?", (row["shelf_id"],)).fetchone()
                            or row["package"] and not db.get_app(c, row["shelf_id"], row["package"])):
                        raise UploadError(404, "Полка или приложение больше не существует")
                    job_id = db.enqueue(c, row["shelf_id"], "upload", now, package=row["package"],
                                        payload={"path": str(dest), "name": row["name"],
                                                 # подпись задания без названия: строка докачки уйдёт по сроку
                                                 "filename": row["filename"]})
                    c.execute("UPDATE android_uploads SET job_id=?,updated_at=? WHERE id=?", (job_id, now, row["id"]))
                queued = True
            finally:
                temp.unlink(missing_ok=True)
                if not queued:
                    dest.unlink(missing_ok=True)
            for part in folder.glob("*.part"):
                part.unlink(missing_ok=True)
            return self.view(self.get(c, row["id"], row["user_id"], row["shelf_id"], now))

    def cancel(self, c, row, now: str) -> None:
        with LOCK:
            IDLE.wait_for(lambda: row["id"] not in WRITING)
            self._cancel(c, row, now)

    def _cancel(self, c, row, now):
        with store.tx(c):
            current = c.execute("SELECT job_id FROM android_uploads WHERE id=?", (row["id"],)).fetchone()
            if current is not None and current["job_id"] is not None:
                raise UploadError(409, "Файл уже передан на обработку")
            c.execute(INSERT_CANCELLATION + "VALUES (?,?,?,?,?)",
                      (row["user_id"], row["client_id"], row["id"], row["shelf_id"], now))
            c.execute(INSERT_CANCELLATION +
                      "SELECT user_id, client_id, upload_id, ?, ? FROM android_upload_clients WHERE upload_id=?",
                      (row["shelf_id"], now, row["id"]))
            c.execute("DELETE FROM android_uploads WHERE id=?", (row["id"],))
        shutil.rmtree(self.folder(row["id"]), ignore_errors=True)
