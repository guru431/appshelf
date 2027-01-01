"""Contracts shared by the Rust archive readers and their Python adapters."""
import io
import sqlite3
import struct
import zipfile
import zlib
from contextlib import closing
from xml.etree import ElementTree

import pytest
from PIL import Image

from apk_factory import drawable_xml, make_apk
from appshelf import apk, apk_icons, integrity, ipa, removed, safezip
from ipa_factory import _chunk, cgbi_bytes, make_ipa


def compare(monkeypatch, read):
    result = read()
    if apk.core is not None:
        with monkeypatch.context() as patch:
            for module in (apk, apk_icons, integrity, ipa, removed, safezip):
                patch.setattr(module, "core", None)
            assert result == read()
    return result


def test_package_metadata_round_trip(tmp_path, monkeypatch):
    monkeypatch.setattr(removed, "load", lambda: [{"id": 42, "name": "Straße", "aliases": ["улица"]}])
    label, icon = 0x7f0e0001, 0x7f0d0000
    layers = [("background", {"drawable": ("color", 0xFF223344)}, []),
              ("foreground", {"drawable": ("ref", icon + 1)}, [])]
    vector = ("vector", {"viewportWidth": ("int", 16), "viewportHeight": ("int", 16)}, [
        ("path", {"fillColor": ("color", 0xFF123456), "pathData": ("str", "M4 4h8v8h-8z")}, [])])
    package = make_apk(tmp_path / "synthetic.apk", scheme="v2+v3", v3_cert=b"V3" * 100,
                       version_code_major=2, abis=("x86", "arm64-v8a"), label=f"@{label:#x}", icon_ref=icon,
                       resources={label: [("", 0, "test"), ("ru", 0, " Пример ")],
                                  icon: [("", 0, "res/a.xml")], icon + 1: [("", 640, "res/b.xml")]},
                       files={"res/a.xml": drawable_xml(("adaptive-icon", {}, layers)),
                              "res/b.xml": drawable_xml(vector)})
    apple = make_ipa(tmp_path / "synthetic.ipa", families=[2, 1, 2, 9], app_icon=cgbi_bytes())
    meta, text, image, info, checksum, catalog = compare(monkeypatch, lambda: (
        apk.read_apk(package), apk.resource_label(package), apk.resource_icon(package),
        ipa.read_info(apple), ipa.sha256(apple), removed.search_terms()))
    assert meta.version_code == 2**33 + 1 and meta.abis == ("arm64-v8a", "x86")
    assert text == "Пример" and Image.open(io.BytesIO(image)).getpixel((96, 96)) == (18, 52, 86, 255)
    assert info.device_family == "iphone,ipad" and len(checksum) == 64 and catalog == {42: "strasse улица"}


@pytest.mark.parametrize("channels", [3, 4])
def test_cgbi_all_filter_types_and_multiple_idat(monkeypatch, channels):
    raw = b"".join(bytes([kind]) + bytes(range(1, 1 + 3 * channels)) for kind in range(5))
    stream = zlib.compressobj(wbits=-15)
    payload = stream.compress(raw) + stream.flush()
    header = struct.pack(">IIBBBBB", 3, 5, 8, 2 if channels == 3 else 6, 0, 0, 0)
    cgbi = (b"\x89PNG\r\n\x1a\n" + _chunk(b"CgBI", b"") + _chunk(b"IHDR", header)
            + _chunk(b"IDAT", payload[:3]) + _chunk(b"IDAT", payload[3:]) + _chunk(b"IEND", b""))
    png = compare(monkeypatch, lambda: ipa._cgbi_to_png(cgbi))
    assert Image.open(io.BytesIO(png)).size == (3, 5)
    with pytest.raises(ipa.IpaError):
        ipa._cgbi_to_png(cgbi.replace(header, header[:7] + b"\x04" + header[8:]))


def test_drawable_path_stays_inside_attribute(tmp_path, monkeypatch):
    injected = 'M0 0h8v8Z"/><image href="external.png"/><path d="M1 1'
    vector = ("vector", {"viewportWidth": ("int", 8), "viewportHeight": ("int", 8)}, [
        ("path", {"fillColor": ("color", 0xFF334455), "pathData": ("str", injected)}, [])])
    icon = 0x7f0d0000
    package = make_apk(tmp_path / "vector.apk", icon_ref=icon, resources={icon: [("", 0, "res/a.xml")]},
                       files={"res/a.xml": drawable_xml(vector)})
    monkeypatch.setattr(apk_icons.resvg_py, "svg_to_bytes", lambda **kw: kw["svg_string"].encode())
    tree = ElementTree.fromstring(apk.resource_icon(package))
    assert not tree.findall(".//{*}image")
    assert tree.find(".//{*}path").get("d") == injected


def test_signature_length_past_end_rejected(tmp_path):
    package = make_apk(tmp_path / "malformed.apk", scheme="v3")
    data = bytearray(package.read_bytes())
    start = data.index(struct.pack("<I", apk.V3_ID)) + 4
    struct.pack_into("<I", data, start, 0xFFFFFFFF)
    package.write_bytes(data)
    with pytest.raises(apk.ApkError, match="подпись APK не разбирается"):
        apk.read_apk(package)


def test_zip_member_size_contract_in_both_directions():
    class Archive:
        def open(self, _info):
            return io.BytesIO(b"payload")

    member = zipfile.ZipInfo("entry")
    for member.file_size in (6, 8):
        with pytest.raises(zipfile.BadZipFile):
            safezip.read_member(Archive(), member, 8)


def test_zip64_bounds_cover_both_directory_record_locations(monkeypatch):
    def record(entries, size):
        return b"PK\x06\x06" + bytes(28) + struct.pack("<QQ", entries, size) + bytes(8)

    locator = b"PK\x06\x07" + bytes(16)
    eocd = b"PK\x05\x06" + bytes(18)
    archive = record(5, 120) + record(2, 600) + locator + eocd
    result = compare(monkeypatch, lambda: safezip.zip_directory(io.BytesIO(archive)))
    assert result == (5, 600)


def test_archive_uses_one_descriptor_even_on_errors(tmp_path, monkeypatch):
    source = make_apk(tmp_path / "source.apk")
    malformed = tmp_path / "invalid.apk"
    malformed.write_bytes(b"bad")
    opened = []

    def tracking(*args, **kwargs):
        stream = open(*args, **kwargs)
        opened.append(stream)
        return stream

    monkeypatch.setattr(safezip, "open", tracking, raising=False)
    monkeypatch.setattr(apk, "open", tracking, raising=False)
    assert apk.read_apk(source).package == "ru.example.app"
    with pytest.raises(apk.ApkError):
        apk.read_apk(malformed)
    assert len(opened) == 2 and all(stream.closed for stream in opened)


def test_snapshot_identity_and_loss_report(tmp_path, monkeypatch):
    files = []
    for phase in ("before", "after"):
        path = tmp_path / (phase + ".db")
        with closing(sqlite3.connect(path)) as db:
            db.execute("CREATE TABLE versions(account_id, app_id, external_version_id, version, "
                       "sha256, size, role, pinned)")
            db.execute("INSERT INTO versions VALUES(2, 123, ?, '1.0', '', 9, 'current', 1)", (phase,))
            db.execute("CREATE TABLE android_versions(shelf_id, package, version_name, source, "
                       "sha256, size, role, pinned)")
            db.execute("INSERT INTO android_versions VALUES(5, 'example.app', '2', 'upload', 'digest', 12, ?, 0)",
                       ("current" if phase == "before" else "pending",))
            db.commit()
        files.append(path)
    report = compare(monkeypatch, lambda: integrity.compare_snapshots(*files))
    assert report["removed_bytes"] == report["added_bytes"] == 9
    assert len(report["changed"]) == 1
    android, apple = report["applications"]
    assert android["lost_uploads"] == ["2"] and android["lost_last_accepted"]
    assert apple["current"] == "1.0" and not apple["lost_last_accepted"]
