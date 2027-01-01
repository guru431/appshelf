"""Письма владельцу: одно на эпизод (метка в state или в accounts), через локальный sendmail (exim4). Участникам —
только еженедельное письмо об обновлениях на их полках (отключается в «Настройках»)."""
from __future__ import annotations

import socket
import subprocess
import traceback
from email.message import EmailMessage

from ._native import core
from . import store

HOST = socket.gethostname()
MAIL_FROM = f'"[{HOST}] appshelf" <appshelf@{HOST}>'
LOW_SPACE_KEY = "low_space_mail_sent"


def send_mail(subject: str, body: str, to: str) -> None:
    """EmailMessage кодирует кириллицу в теме, чего не делает `mail -s`."""
    msg = EmailMessage()
    msg["Subject"], msg["From"], msg["To"] = subject, MAIL_FROM, to
    msg.set_content(body)
    subprocess.run(["/usr/sbin/sendmail", "-t", "-oi"], input=msg.as_bytes(), check=True, timeout=60)


def once_for(claim, release, subject: str, body: str, send, to: str) -> bool:
    """Письмо, если claim() поставил метку эпизода. Не ушло — release(): повторим в следующий раз."""
    if not to or not claim():
        return False
    try:
        send(subject, body, to)
    except Exception:  # сбой почты не должен останавливать обработчик и ночную проверку
        traceback.print_exc()
        release()
        return False
    return True


def once(c, key: str, subject: str, body: str, send, to: str, now: str) -> bool:
    """Письмо на эпизод с меткой в state — общей для сервера («мало места»)."""
    return once_for(lambda: store.claim_state(c, key, now), lambda: store.set_state(c, key, ""),
                    subject, body, send, to)


def send_quietly(send, subject: str, body: str, to: str) -> None:
    """Письмо без эпизода (новый участник): сбой почты не ломает вход."""
    if not to:
        return
    try:
        send(subject, body, to)
    except Exception:
        traceback.print_exc()


def reset(c, key: str) -> None:
    store.set_state(c, key, "")


# --- еженедельное письмо участнику: что обновилось на его полках (nightly.digests) ---

DIGEST_OFF = "digest_off:"    # + id участника: письмо отключено
DIGEST_SENT = "digest_sent:"  # + id участника: когда ушло последнее
DIGEST_PENDING = "digest_pending:"
DIGEST_RESULT = "digest_result:"


def digest_enabled(c, uid: int) -> bool:
    """По умолчанию включено; участник отключает в «Настройках»."""
    return not store.get_state(c, DIGEST_OFF + str(uid))


def set_digest(c, uid: int, on: bool) -> None:
    if core is not None:
        if on:
            return core.digest_setting(c, uid, True, DIGEST_OFF, DIGEST_PENDING)
        with store.tx(c):
            return core.digest_setting(c, uid, False, DIGEST_OFF, DIGEST_PENDING)
    if on:
        c.execute("DELETE FROM state WHERE key=?", (DIGEST_OFF + str(uid),))
    else:
        with store.tx(c):
            store.set_state(c, DIGEST_OFF + str(uid), "1")
            c.execute("DELETE FROM state WHERE key=?", (DIGEST_PENDING + str(uid),))
