"""Живые проверки bin/ipatool на сервере (-m integration). Куда ходить — APPSHELF_SSH* из .env, как у
deploy/deploy.sh; нужен вход Apple ID №1 (владельца) от appshelf. flock и IPATOOL_DEVICE_MAC — те же, что у
appshelf-web и ночной проверки: без своего MAC Apple ID пошёл бы в Apple с MAC сервера, как второй «Mac»."""
import json
import os
import subprocess
from pathlib import Path

import pytest

pytestmark = pytest.mark.integration


def deploy_env() -> dict:
    """.env в корне проекта (строки KEY=VALUE); переменные окружения важнее."""
    env = {}
    f = Path(__file__).resolve().parent.parent / ".env"
    if f.is_file():
        for line in f.read_text(encoding="utf-8").splitlines():
            key, sep, value = line.strip().partition("=")
            if sep and not key.startswith("#"):
                env[key] = value.strip("\"'")
    return {**env, **os.environ}


def available_file(value: str) -> Path | None:
    try:
        path = Path(value).expanduser()
        return path if path.is_file() and os.access(path, os.R_OK) else None
    except (OSError, RuntimeError):
        return None


ENV = deploy_env()
BIN = "/var/_sh/appshelf/bin/current/ipatool"
# accounts.device_mac Apple ID №1: '' у перенесённого из версии 1 (настоящий MAC сервера), иначе — свой
DEVICE_MAC = ("sudo -u appshelf /var/_sh/appshelf/.venv/bin/python -c \"import sqlite3; print(sqlite3.connect("
              "'file:/var/lib/appshelf/appshelf.db?mode=ro', uri=True).execute("
              "'SELECT device_mac FROM accounts WHERE id=1').fetchone()[0])\"")


def remote(cmd: str, *, input: str | None = None) -> subprocess.CompletedProcess:
    if not ENV.get("APPSHELF_SSH"):
        pytest.skip("нет APPSHELF_SSH в .env")
    ssh = ["ssh", "-o", "BatchMode=yes", "-p", ENV.get("APPSHELF_SSH_PORT", "22")]
    if ENV.get("APPSHELF_SSH_KEY"):
        key = available_file(ENV["APPSHELF_SSH_KEY"])
        if key is None:
            pytest.fail("Недоступен файл APPSHELF_SSH_KEY. Проверьте путь в окружении и .env.", pytrace=False)
        ssh.extend(["-i", str(key), "-o", "IdentitiesOnly=yes"])
    return subprocess.run([*ssh, ENV["APPSHELF_SSH"], cmd], input=input, capture_output=True, text=True,
                          encoding="utf-8", timeout=200)


def as_appshelf() -> str:
    """ipatool Apple ID №1 — как его зовёт служба: HOME, MAC (если задан) и flock."""
    r = remote(DEVICE_MAC)
    assert r.returncode == 0, r.stdout + r.stderr
    mac = r.stdout.strip()
    return (f"sudo -u appshelf env HOME=/etc/appshelf/accounts/1 {f'IPATOOL_DEVICE_MAC={mac} ' if mac else ''}"
            f"flock /var/lib/appshelf/locks/1.lock {BIN} --format json")


def last_json(out: str):
    return json.loads(out.strip().splitlines()[-1])


def test_kbsync_without_apple():
    r = remote(f"HOME=$(mktemp -d) {BIN} --format json kbsync --dsid 1")
    assert r.returncode == 0 and last_json(r.stdout)["success"] is True


def test_device_mac_override_without_apple():
    r = remote(f"HOME=$(mktemp -d) IPATOOL_DEVICE_MAC=00:03:93:12:34:56 {BIN} --format json kbsync --dsid 1 --debug")
    assert r.returncode == 0 and "device ID: OK (IPATOOL_DEVICE_MAC)" in r.stderr, r.stdout + r.stderr
    r = remote(f"HOME=$(mktemp -d) IPATOOL_DEVICE_MAC=00:00:00:00:00:00 {BIN} --format json kbsync --dsid 1")
    assert r.returncode == 1 and last_json(r.stdout)["error"] == "bad_device_mac"


def test_password_not_stored():
    r = remote(f"{as_appshelf()} auth info")
    assert r.returncode == 0, r.stdout + r.stderr
    assert last_json(r.stdout)["passwordStored"] is False


def test_list_purchases_live():
    r = remote(f"{as_appshelf()} list-purchases")
    assert r.returncode == 0, r.stdout + r.stderr
    apps = last_json(r.stdout)
    assert apps and {"id", "bundleId", "name", "version", "purchaseDate"} <= set(apps[0])
