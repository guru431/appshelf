import io
import plistlib

import pytest
from PIL import Image

from appshelf import ipa
from ipa_factory import cgbi_bytes, jpeg_bytes, make_ipa, png_bytes

PNG_SIG = b"\x89PNG\r\n\x1a\n"


def pixel(png: bytes):
    assert png[:8] == PNG_SIG
    return Image.open(io.BytesIO(png)).convert("RGBA").getpixel((0, 0))


def test_read_info(tmp_path):
    info = ipa.read_info(make_ipa(tmp_path / "a.ipa", families=(1, 2)))
    assert info == ipa.IpaInfo(item_id=123, bundle_id="ru.example.app", version="1.2.3", build="45",
                               title="Пример & Ко", min_ios="15.0", device_family="iphone,ipad",
                               external_version_id="900", built="2026-06-18")


def test_read_info_without_metadata_fails(tmp_path):
    with pytest.raises(ipa.IpaError):
        ipa.read_info(make_ipa(tmp_path / "a.ipa", metadata=False))


@pytest.mark.parametrize("families", ["1,2", [1, "2"], [True], {"phone": 1}])
def test_read_info_rejects_invalid_device_family(tmp_path, families):
    with pytest.raises(ipa.IpaError, match="UIDeviceFamily"):
        ipa.read_info(make_ipa(tmp_path / "a.ipa", families=families))


def test_read_info_accepts_integer_device_family(tmp_path):
    assert ipa.read_info(make_ipa(tmp_path / "a.ipa", families=2)).device_family == "ipad"


@pytest.mark.parametrize("missing, text", [
    ({"external_id": None}, "softwareVersionExternalIdentifier"),
    ({"item_id": None}, "itemId"),
    ({"item_id": 0}, "itemId"),
    ({"bundle_id": None}, "CFBundleIdentifier"),
    ({"bundle_id": ""}, "CFBundleIdentifier"),
])
def test_read_info_requires_ids(tmp_path, missing, text):
    """Без external id ночь качала бы IPA каждую ночь, без itemId и bundle id версию не сверить."""
    with pytest.raises(ipa.IpaError, match=text):
        ipa.read_info(make_ipa(tmp_path / "a.ipa", **missing))


def test_manifest_contract_with_ios():
    m = plistlib.loads(ipa.manifest("https://apps.example/d/t/1-2.0/app.ipa", "https://apps.example/d/t/1-2.0/icon.png",
                                    "ru.example.app", "2.0", "Пример & Ко"))
    [item] = m["items"]
    assert item["assets"] == [
        {"kind": "software-package", "url": "https://apps.example/d/t/1-2.0/app.ipa"},
        {"kind": "display-image", "url": "https://apps.example/d/t/1-2.0/icon.png"},
    ]
    assert item["metadata"] == {"bundle-identifier": "ru.example.app", "bundle-version": "2.0",
                                "kind": "software", "title": "Пример & Ко"}


def test_icon_from_itunes_artwork_jpeg(tmp_path):
    r, g, b, a = pixel(ipa.extract_icon(make_ipa(tmp_path / "a.ipa", artwork=jpeg_bytes((0, 0, 255)))))
    assert b > 240 and r < 15 and a == 255


def test_icon_from_cgbi_app_icon(tmp_path):
    assert pixel(ipa.extract_icon(make_ipa(tmp_path / "a.ipa", app_icon=cgbi_bytes((200, 100, 50, 255))))) \
        == (200, 100, 50, 255)


def test_cgbi_alpha_is_unpremultiplied(tmp_path):
    r, g, b, a = pixel(ipa.extract_icon(make_ipa(tmp_path / "a.ipa", app_icon=cgbi_bytes((200, 100, 50, 128)))))
    assert a == 128 and abs(r - 200) <= 3 and abs(g - 100) <= 3 and abs(b - 50) <= 3


def test_icon_falls_back_to_app_icon_then_placeholder(tmp_path):
    png = ipa.extract_icon(make_ipa(tmp_path / "a.ipa", artwork=b"not an image", app_icon=png_bytes((0, 255, 0, 255))))
    assert pixel(png) == (0, 255, 0, 255)
    assert ipa.extract_icon(make_ipa(tmp_path / "b.ipa")) == ipa.placeholder_png()


def test_icon_opens_only_png_and_jpeg(tmp_path):
    """iTunesArtwork — PNG или JPEG; прочие декодеры Pillow (EPS вызвал бы Ghostscript) не пробуются."""
    gif = io.BytesIO()
    Image.new("RGB", (8, 8), (255, 0, 0)).save(gif, "GIF")
    png = ipa.extract_icon(make_ipa(tmp_path / "a.ipa", artwork=gif.getvalue(), app_icon=png_bytes((0, 255, 0, 255))))
    assert pixel(png) == (0, 255, 0, 255)


def test_oversized_metadata_fails_without_reading_payload(tmp_path, monkeypatch):
    monkeypatch.setattr(ipa, "MAX_PLIST", 64)
    with pytest.raises(ipa.IpaError, match="метаданные IPA"):
        ipa.read_info(make_ipa(tmp_path / "large.ipa"))


def test_oversized_artwork_and_cgbi_fall_back(tmp_path, monkeypatch):
    import struct

    cgbi = cgbi_bytes((200, 100, 50, 255))
    ihdr = cgbi.index(b"IHDR") + 4
    invalid = cgbi[:ihdr] + struct.pack(">I", 65536) + cgbi[ihdr + 4:]
    monkeypatch.setattr(ipa, "MAX_ICON", 1024)
    app = make_ipa(tmp_path / "large.ipa", artwork=b"x" * 2048, app_icon=invalid)
    assert ipa.extract_icon(app) == ipa.placeholder_png()


def test_icon_uses_smaller_decodable_candidate(tmp_path):
    import zipfile
    path = make_ipa(tmp_path / "icons.ipa", app_icon=b"x"*500)
    with zipfile.ZipFile(path, "a") as z:
        z.writestr("Payload/Example.app/AppIcon40x40.png", png_bytes(size=(12, 12)))
    assert Image.open(io.BytesIO(ipa.extract_icon(path))).size == (12, 12)


def test_refuse_unsupported_member_compression_before_open(tmp_path, monkeypatch):
    import zipfile
    from appshelf.safezip import read_member
    path = tmp_path / "archive.zip"
    with zipfile.ZipFile(path, "w", zipfile.ZIP_BZIP2) as z:
        z.writestr("metadata", b"sample")
    with zipfile.ZipFile(path) as z:
        monkeypatch.setattr(z, "open", lambda *a: pytest.fail("unexpected decoder"))
        with pytest.raises(zipfile.BadZipFile):
            read_member(z, "metadata", 100)
    path.write_bytes(path.read_bytes() + b"x")
    with pytest.raises(zipfile.BadZipFile, match="comment"):
        ipa.read_info(path)
