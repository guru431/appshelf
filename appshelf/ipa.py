"""Разбор IPA и manifest.plist для OTA-установки (itms-services), spec §6."""
from __future__ import annotations

import hashlib
import io
import plistlib
import re
import struct
import zipfile
import zlib
from dataclasses import dataclass
from pathlib import Path

from PIL import Image

from ._native import core
from .safezip import open_zip, read_member

INFO_RE = re.compile(r"^Payload/[^/]+\.app/Info\.plist$")
ICON_RE = re.compile(r"^Payload/[^/]+\.app/AppIcon[^/]*\.png$")
FAMILIES = {1: "iphone", 2: "ipad"}
PLACEHOLDER_RGB = (142, 142, 147)
MAX_PLIST = 2 * 1024**2
MAX_ICON = 16 * 1024**2
MAX_ICON_PIXELS = 2048**2


class IpaError(ValueError):
    pass


@dataclass(frozen=True)
class IpaInfo:
    item_id: int
    bundle_id: str
    version: str               # CFBundleShortVersionString — bundle-version в manifest
    build: str
    title: str                 # CFBundleDisplayName
    min_ios: str
    device_family: str         # "iphone", "ipad", "iphone,ipad"
    external_version_id: str   # iTunesMetadata softwareVersionExternalIdentifier
    built: str = ""            # YYYY-MM-DD — время Info.plist в zip; releaseDate Apple — дата первого выпуска


def _read_plist(z: zipfile.ZipFile, entry: zipfile.ZipInfo) -> dict:
    try:
        value = plistlib.loads(read_member(z, entry, MAX_PLIST))
    except (ValueError, KeyError, OSError, zipfile.BadZipFile, zlib.error, RuntimeError, EOFError, OverflowError, RecursionError) as e:
        raise IpaError("не удалось прочитать метаданные IPA") from e
    if not isinstance(value, dict):
        raise IpaError("метаданные IPA должны быть словарём")
    return value


def read_info(path: Path) -> IpaInfo:
    with open_zip(path, IpaError) as z:
        names = z.namelist()
        info_name = core.pkg_ipa_plist(names) if core is not None else next((n for n in names if INFO_RE.match(n)), None)
        if info_name is None:
            raise IpaError("в IPA нет Payload/*.app/Info.plist")
        if "iTunesMetadata.plist" not in names:
            raise IpaError("в IPA нет iTunesMetadata.plist")
        entry = z.getinfo(info_name)
        info = _read_plist(z, entry)
        meta = _read_plist(z, z.getinfo("iTunesMetadata.plist"))
        y, m, d = entry.date_time[:3]
    if core is not None:
        try:
            return IpaInfo(*core.pkg_ipa_fields(info, meta, (y, m, d)))
        except ValueError as exc:
            raise IpaError(str(exc)) from None
    version = str(info.get("CFBundleShortVersionString") or "")
    if not version:
        raise IpaError("в Info.plist нет CFBundleShortVersionString")
    bundle_id = str(info.get("CFBundleIdentifier") or "")
    if not bundle_id:
        raise IpaError("в Info.plist нет CFBundleIdentifier")
    item_id = int(meta.get("itemId") or 0)
    if item_id <= 0:
        raise IpaError("в iTunesMetadata.plist нет itemId")
    # пустой external id ночь сочла бы новой версией — и качала бы IPA каждую ночь
    external_id = str(meta.get("softwareVersionExternalIdentifier") or "")
    if not external_id:
        raise IpaError("в iTunesMetadata.plist нет softwareVersionExternalIdentifier")
    fam = info.get("UIDeviceFamily", [1])
    fam = [fam] if isinstance(fam, int) else fam
    if not isinstance(fam, list) or any(type(f) is not int for f in fam):
        raise IpaError("в Info.plist UIDeviceFamily должен содержать целые номера устройств")
    return IpaInfo(
        item_id=item_id,
        bundle_id=bundle_id,
        version=version,
        build=str(info.get("CFBundleVersion", "")),
        title=str(info.get("CFBundleDisplayName") or info.get("CFBundleName") or meta.get("itemName") or ""),
        min_ios=str(info.get("MinimumOSVersion", "")),
        device_family=",".join(FAMILIES[f] for f in sorted(set(fam)) if f in FAMILIES) or "iphone",
        external_version_id=external_id,
        built=f"{y:04d}-{m:02d}-{d:02d}" if y > 1980 else "",
    )


def sha256(path: Path) -> str:
    """SHA-256 файла кусками по 1 МБ: IPA бывают в гигабайты."""
    if core is not None:
        return core.file_digest(path)
    h = hashlib.sha256()
    with open(path, "rb") as f:
        while chunk := f.read(1 << 20):
            h.update(chunk)
    return h.hexdigest()


def extract_icon(path: Path) -> bytes:
    """PNG иконки: iTunesArtwork → самая большая AppIcon*.png (часто CgBI) → нейтральная заглушка."""
    with open_zip(path, IpaError) as z:
        if core is not None:
            candidates = core.pkg_ipa_icons(z.infolist(), MAX_ICON)
        else:
            icons = sorted((entry for entry in z.infolist()
                            if ICON_RE.fullmatch(entry.filename) and entry.file_size <= MAX_ICON),
                           key=lambda entry: entry.file_size, reverse=True)
            candidates = ([z.getinfo("iTunesArtwork")] if "iTunesArtwork" in z.namelist() else []) + icons[:6]
        for entry in candidates:
            try:
                return _to_png(read_member(z, entry, MAX_ICON))
            except Exception:  # битая, слишком большая или незнакомая картинка — следующий источник
                continue
    return placeholder_png()


def placeholder_png() -> bytes:
    out = io.BytesIO()
    Image.new("RGB", (512, 512), PLACEHOLDER_RGB).save(out, "PNG")
    return out.getvalue()


def manifest(ipa_url: str, icon_url: str, bundle_id: str, version: str, title: str) -> bytes:
    return plistlib.dumps({"items": [{
        "assets": [
            {"kind": "software-package", "url": ipa_url},
            {"kind": "display-image", "url": icon_url},
        ],
        "metadata": {"bundle-identifier": bundle_id, "bundle-version": version, "kind": "software", "title": title},
    }]}, fmt=plistlib.FMT_XML)


def _to_png(raw: bytes) -> bytes:
    if raw[12:16] == b"CgBI":  # первый чанк после сигнатуры PNG
        return _cgbi_to_png(raw)
    img = Image.open(io.BytesIO(raw), formats=("PNG", "JPEG"))  # iTunesArtwork бывает и JPEG; прочие декодеры — нет
    _check_icon_size(*img.size)
    img.load()
    out = io.BytesIO()
    img.convert("RGBA").save(out, "PNG")
    return out.getvalue()


def _check_icon_size(width: int, height: int) -> None:
    if width <= 0 or height <= 0 or width * height > MAX_ICON_PIXELS:
        raise IpaError("размеры иконки IPA превышают предел")


def _chunk(ctype: bytes, data: bytes) -> bytes:
    return struct.pack(">I", len(data)) + ctype + data + struct.pack(">I", zlib.crc32(ctype + data) & 0xFFFFFFFF)


def _cgbi_to_png(raw: bytes) -> bytes:
    """Apple CgBI → обычный PNG: zlib-заголовок для IDAT, BGRA → RGBA, снять premultiplied alpha."""
    if core is not None:
        try:
            width, height, rgba = core.pkg_cgbi(raw, MAX_ICON_PIXELS)
        except ValueError as exc:
            raise IpaError(str(exc)) from None
        out = io.BytesIO()
        Image.frombytes("RGBA", (width, height), rgba).save(out, "PNG")
        return out.getvalue()
    ihdr, idat, pos = b"", bytearray(), 8
    while pos + 8 <= len(raw):
        length, ctype = struct.unpack(">I4s", raw[pos:pos + 8])
        if pos + 12 + length > len(raw):
            raise IpaError("обрезанный чанк иконки CgBI")
        data = raw[pos + 8:pos + 8 + length]
        if ctype == b"IHDR":
            ihdr = data
        elif ctype == b"IDAT":
            idat += data
        elif ctype == b"IEND":
            break
        pos += 12 + length
    width, height, depth, color, compression, filtering, interlace = struct.unpack(">IIBBBBB", ihdr)
    _check_icon_size(width, height)
    if depth != 8 or color not in (2, 6) or any((compression, filtering, interlace)):
        raise IpaError("неподдерживаемый формат иконки CgBI")
    expected = (1 + width * (4 if color == 6 else 3)) * height
    stream = zlib.decompressobj(-15)
    filtered = stream.decompress(idat, expected + 1)
    if len(filtered) != expected or not stream.eof:
        raise IpaError("неверный объём данных иконки CgBI")
    png = b"\x89PNG\r\n\x1a\n" + _chunk(b"IHDR", ihdr) + _chunk(b"IDAT", zlib.compress(filtered)) + _chunk(b"IEND", b"")
    b, g, r, a = Image.open(io.BytesIO(png)).convert("RGBA").split()  # Pillow видит BGRA как RGBA
    px = bytearray(Image.merge("RGBA", (r, g, b, a)).tobytes())
    for i in range(0, len(px), 4):
        alpha = px[i + 3]
        if 0 < alpha < 255:
            for k in range(3):
                px[i + k] = min(255, px[i + k] * 255 // alpha)
    out = io.BytesIO()
    Image.frombytes("RGBA", (width, height), bytes(px)).save(out, "PNG")
    return out.getvalue()
