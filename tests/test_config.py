import hashlib
import hmac
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from appshelf import config
from appshelf.config import from_env

TOKEN = "0123456789abcdef0123456789abcdef"
BASE = "https://apps.example.com"


def test_defaults_and_paths():
    cfg = from_env({"PUB_TOKEN": TOKEN, "APPSHELF_PUBLIC_BASE": BASE})
    assert cfg.data_dir == Path("/var/lib/appshelf")
    assert cfg.db == Path("/var/lib/appshelf/appshelf.db")
    assert cfg.archive == Path("/var/lib/appshelf/pub")
    assert cfg.ipatool_home == Path("/etc/appshelf")
    assert cfg.shelf_url(SimpleNamespace(id=1, legacy_pub=True, shelf=""), "123-1.0", "app.ipa") == \
        f"{BASE}/d/{TOKEN}/123-1.0/app.ipa"


def test_overrides():
    cfg = from_env({"PUB_TOKEN": TOKEN, "APPSHELF_DATA": "/tmp/a", "APPSHELF_PUBLIC_BASE": "https://x.example/",
                    "IPATOOL_PROXY": "socks5h://proxy.example:1080", "MAIL_TO": "owner@example.com"})
    assert cfg.data_dir == Path("/tmp/a")
    assert cfg.public_base == "https://x.example"
    assert cfg.ipatool_proxy == "socks5h://proxy.example:1080"
    assert cfg.mail_to == "owner@example.com"
    assert cfg.archive == Path("/tmp/a/pub")


def test_archive_on_share():
    cfg = from_env({"PUB_TOKEN": TOKEN, "APPSHELF_PUBLIC_BASE": BASE, "APPSHELF_PUB": "/mnt/archive/appshelf/pub"})
    assert cfg.archive == Path("/mnt/archive/appshelf/pub")
    assert cfg.db == Path("/var/lib/appshelf/appshelf.db")  # SQLite на CIFS портится — база остаётся локально


def test_ipatool_broken_release_link_uses_legacy_binary(tmp_path, monkeypatch):
    legacy = tmp_path / "ipatool"
    release = tmp_path / "release"
    monkeypatch.setattr(config, "DEFAULT_IPATOOL", legacy)
    cfg = from_env({"PUB_TOKEN": TOKEN, "APPSHELF_PUBLIC_BASE": BASE, "APPSHELF_IPATOOL": str(legacy)})
    # Creating symlinks requires an extra privilege on some Windows test hosts.
    with patch.object(Path, "is_symlink", return_value=True), patch.object(Path, "resolve", autospec=True) as resolve:
        resolve.return_value = release
        assert cfg.ipatool_executable == release / "ipatool"
        resolve.assert_called_once_with(tmp_path / "current", strict=True)
        resolve.side_effect = FileNotFoundError
        assert cfg.ipatool_executable == legacy
        custom = tmp_path / "custom"
        assert replace(cfg, ipatool_bin=custom).ipatool_executable == custom


@pytest.mark.parametrize("token", ["", "abc", TOKEN.upper(), "g" * 32, TOKEN + "0", TOKEN + "\n"])
def test_bad_token_rejected(token):
    with pytest.raises(ValueError):
        from_env({"PUB_TOKEN": token, "APPSHELF_PUBLIC_BASE": BASE})


@pytest.mark.parametrize("base", ["", "apps.example.com", "ftp://apps.example.com"])
def test_public_base_required(base):
    with pytest.raises(ValueError):
        from_env({"PUB_TOKEN": TOKEN, "APPSHELF_PUBLIC_BASE": base})


def test_owner_and_shelves():
    cfg = from_env({"PUB_TOKEN": TOKEN, "APPSHELF_PUBLIC_BASE": BASE, "APPSHELF_OWNER": "  Boss@Example.COM "})
    assert cfg.owner_email == "boss@example.com"
    assert cfg.archive == Path("/var/lib/appshelf/pub")
    assert cfg.accounts_dir == Path("/etc/appshelf/accounts")
    assert cfg.locks_dir == Path("/var/lib/appshelf/locks")
    assert cfg.download_lock == Path("/var/lib/appshelf/locks/download.lock")
    shelf = "fedcba9876543210fedcba9876543210"
    legacy, new = SimpleNamespace(id=1, legacy_pub=True, shelf=""), SimpleNamespace(id=2, legacy_pub=False, shelf=shelf)
    assert cfg.shelf_token(legacy) == TOKEN                  # перенесённый из версии 1 — прежний каталог
    assert cfg.shelf_token(new) == shelf and cfg.shelf_root(new) == Path("/var/lib/appshelf/pub") / shelf
    assert cfg.shelf_url(new, "5-1.0", "app.ipa") == f"{BASE}/d/{shelf}/5-1.0/app.ipa"
    # Apple ID версии 2, ещё не перенесённый на случайный токен, — прежний HMAC от PUB_TOKEN
    token = hmac.new(TOKEN.encode(), b"account:3", hashlib.sha256).hexdigest()[:32]
    assert cfg.shelf_token(SimpleNamespace(id=3, legacy_pub=False, shelf="")) == cfg.hmac_token(3) == token


def test_owner_is_optional():
    assert from_env({"PUB_TOKEN": TOKEN, "APPSHELF_PUBLIC_BASE": BASE}).owner_email == ""


def test_sources_ca_is_optional():
    assert from_env({"PUB_TOKEN": TOKEN, "APPSHELF_PUBLIC_BASE": BASE}).sources_ca is None
    cfg = from_env({"PUB_TOKEN": TOKEN, "APPSHELF_PUBLIC_BASE": BASE, "APPSHELF_SOURCES_CA": "/etc/appshelf/ca.pem"})
    assert cfg.sources_ca == Path("/etc/appshelf/ca.pem")


def test_appgallery_host_is_optional():
    assert from_env({"PUB_TOKEN": TOKEN, "APPSHELF_PUBLIC_BASE": BASE}).appgallery_host == ""
    cfg = from_env({"PUB_TOKEN": TOKEN, "APPSHELF_PUBLIC_BASE": BASE,
                    "APPSHELF_APPGALLERY_HOST": " store-dre.hispace.dbankcloud.com "})
    assert cfg.appgallery_host == "store-dre.hispace.dbankcloud.com"
    with pytest.raises(ValueError, match="APPSHELF_APPGALLERY_HOST"):
        from_env({"PUB_TOKEN": TOKEN, "APPSHELF_PUBLIC_BASE": BASE, "APPSHELF_APPGALLERY_HOST": "https://x/y"})


def test_proxies_parsed_from_env():
    env = {"PUB_TOKEN": TOKEN, "APPSHELF_PUBLIC_BASE": BASE}
    assert from_env(env).proxies == {} and from_env(env).google_dir == Path("/etc/appshelf/google")
    cfg = from_env({**env, "APPSHELF_PROXIES": " de=socks5h://u:s3cret@de.example:1080  us=http://us.example:3128\n"})
    assert cfg.proxies == {"de": "socks5h://u:s3cret@de.example:1080", "us": "http://us.example:3128"}
    assert "s3cret" not in repr(cfg)
    for bad in ("de", "=http://x.example:1", "de=ftp://u:s3cret@x.example:1", "de=http://u:s3cret@", "de=http://x",
                "de=http://x.example:1 de=http://y.example:2", "d e=http://x.example:1"):
        with pytest.raises(ValueError) as e:
            from_env({**env, "APPSHELF_PROXIES": bad})
        assert "APPSHELF_PROXIES" in str(e.value) and "s3cret" not in str(e.value)
