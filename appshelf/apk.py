"""Разбор APK (spec 2026-10-28 §7): двоичный манифест, сертификат подписи, ABI, иконка — без JVM и aapt.

Манифест — AXML (AOSP ResourceTypes.h): пул строк UTF-8/UTF-16, resource map, узлы start/end element; атрибуты
android:* опознаются по id из resource map (имена в обфусцированных APK бывают пустыми), остальные — по имени.
Название и иконка ссылкой (@string/app_name, @mipmap/ic_launcher) — через resources.arsc: при сокращённых путях
ресурсов (res/-B.png, F-Droid, прямые ссылки) по имени ic_launcher иконку не найти.
Подпись — блок «APK Sig Block 42» перед central directory (v3 раньше v2), иначе v1 — PKCS#7 из META-INF. Отпечаток —
SHA-256 DER первого сертификата, как поле signature у RuStore."""
from __future__ import annotations

import hashlib
import io
import os
import re
import shutil
import struct
import subprocess
import zipfile
import zlib
from dataclasses import dataclass
from pathlib import Path

from PIL import Image

from ._native import core
from .safezip import open_zip, read_member

ATTRS = {0x01010001: "label", 0x01010002: "icon", 0x0101020c: "minSdkVersion", 0x0101021b: "versionCode",
         0x0101021c: "versionName", 0x01010270: "targetSdkVersion", 0x01010576: "versionCodeMajor",
         0x0101055b: "isFeatureSplit", 0x01010591: "isSplitRequired", 0x0101064e: "requiredSplitTypes"}
ELEMENTS = ("manifest", "uses-sdk", "application")
PACKAGE_RE = re.compile(r"^[A-Za-z][A-Za-z0-9_]*(\.[A-Za-z0-9_]+)+$")  # имя пакета идёт в имена каталога и файла
V1_RE = re.compile(r"^META-INF/[^/]+\.(RSA|DSA|EC)$", re.IGNORECASE)
MIPMAP_RE = re.compile(r"^res/mipmap-[^/]+/ic_launcher\.(png|webp)$")
DRAWABLE_RE = re.compile(r"^res/drawable-[^/]+/ic_launcher[^/]*\.(png|webp)$")
MAGIC = b"APK Sig Block 42"
V2_ID, V3_ID = 0x7109871a, 0xf05368c0
MAX_MANIFEST = 16 << 20
ICON_MAX = 8 << 20  # «иконка» больше — не читается: zip-бомба съела бы память appshelf-web
ICON_PIXELS = 4096 * 4096  # и картинка-бомба: мало байт, сотни Мпикс — размер из заголовка, до load()
MAX_V1 = 1 << 20     # файл подписи v1 (META-INF/*.RSA) — килобайты; больше — бомба
MAX_SIG_BLOCK = 64 << 20
MAX_ARSC = 32 << 20  # resources.arsc больших приложений — единицы МБ; больше — без названия и иконки из ресурсов
# Оглавление zip (central directory) больших APK — единицы МБ. MAX_CD — настоящий предел разбора: zipfile читает
# оглавление до его размера из EOCD, не глядя на число записей там, — не больше ~365 тыс. записей по 46 Б, ~180 МБ
# памяти. MAX_ENTRIES лишь раньше отсекает архив, честно назвавший число записей.
MAX_CD = 16 << 20
MAX_ENTRIES = 100_000  # файлов в больших APK — десятки тысяч
RASTER = (".png", ".webp")
VERSIONS = {21: "5", 22: "5.1", 23: "6", 24: "7", 25: "7.1", 26: "8", 27: "8.1", 28: "9", 29: "10", 30: "11",
            31: "12", 32: "12L", 33: "13", 34: "14", 35: "15", 36: "16"}


class ApkError(ValueError):
    """Текст — для человека: почему файл не встанет на полку."""


@dataclass(frozen=True)
class Ref:
    """Значение атрибута манифеста — ссылка на ресурс (@0x7f…)."""
    id: int


@dataclass(frozen=True)
class ApkInfo:
    package: str
    version_code: int
    version_name: str
    min_sdk: int
    target_sdk: int
    label: str                 # "" — в манифесте ссылка на ресурс: название — из источника, resource_label или пакета
    abis: tuple[str, ...]      # каталоги lib/<abi>/; пусто — без нативного кода
    signer: str                # SHA-256 DER сертификата, 64 hex


def _open_zip(path: Path):
    return open_zip(path, ApkError, MAX_ENTRIES, MAX_CD)


def read_apk(path: Path) -> ApkInfo:
    """Ограниченный разбор метаданных; доверие содержимому устанавливает только verify_apk перед публикацией."""
    try:
        with _open_zip(path) as z:
            names = z.namelist()
            if "AndroidManifest.xml" not in names:
                raise ApkError("в архиве нет AndroidManifest.xml — это не APK (наборы XAPK, APKS, APKM не подходят)")
            if z.getinfo("AndroidManifest.xml").file_size > MAX_MANIFEST:
                raise ApkError("манифест APK слишком большой")
            manifest = read_member(z, "AndroidManifest.xml", MAX_MANIFEST)
            if core is not None:
                v1, abis = core.pkg_apk_members(names)
            else:
                v1 = min((n for n in names if V1_RE.match(n)), default=None)
                abis = sorted({n.split("/")[1] for n in names if n.startswith("lib/") and n.count("/") >= 2} - {""})
            if v1 and z.getinfo(v1).file_size > MAX_V1:
                raise ApkError("файл подписи v1 в APK слишком большой")
            pkcs7 = read_member(z, v1, MAX_V1) if v1 else b""
            return _apk_info(z.stream, manifest, abis, pkcs7)
    except (zipfile.BadZipFile, zlib.error, RuntimeError, NotImplementedError, EOFError):
        raise ApkError("файл не APK: это не zip-архив или он повреждён") from None


def _apk_info(stream, manifest: bytes, abis: list[str], pkcs7: bytes) -> ApkInfo:
    try:
        tags = _manifest(manifest)
    except (struct.error, IndexError, KeyError, ValueError, UnicodeDecodeError):
        raise ApkError("манифест APK не разбирается") from None
    m, sdk, app = (tags.get(t, {}) for t in ELEMENTS)
    if core is not None:
        try:
            fields = core.pkg_apk_fields(m, sdk, app)
        except ValueError as exc:
            raise ApkError(str(exc)) from None
    else:
        fields = _apk_fields(m, sdk, app)
    try:
        signer = _signer(stream, pkcs7)
    except (struct.error, IndexError, ValueError):
        raise ApkError("подпись APK не разбирается") from None
    if signer is None:
        raise ApkError("APK без подписи — Android его не поставит")
    return ApkInfo(*fields, tuple(abis), signer)


def _apk_fields(m, sdk, app):
    if m.get("split") or _true(m.get("isFeatureSplit")):
        raise ApkError("это часть набора split APK, а не целое приложение — браузер ставит только целый APK")
    if m.get("requiredSplitTypes") or _true(app.get("isSplitRequired")):
        raise ApkError("приложению нужен набор файлов (split APK) — одним файлом из браузера не ставится")
    package = m.get("package")
    if not isinstance(package, str) or not PACKAGE_RE.fullmatch(package):
        raise ApkError("в манифесте нет годного имени пакета")
    code = m.get("versionCode")
    if not isinstance(code, int) or isinstance(code, bool):
        raise ApkError("в манифесте нет versionCode")
    major = m.get("versionCodeMajor", 0)
    if not isinstance(major, int) or isinstance(major, bool) or not 0 <= major < (1 << 31):
        raise ApkError("в манифесте неверный versionCodeMajor")
    code = (major << 32) | (code & 0xFFFFFFFF)
    min_sdk = _int(sdk.get("minSdkVersion"), 1)
    label, name = app.get("label"), m.get("versionName")
    return (package, code, name[:100] if isinstance(name, str) else "", min_sdk,
            _int(sdk.get("targetSdkVersion"), min_sdk), label.strip()[:200] if isinstance(label, str) else "")


def verifier_command() -> list[str]:
    """Locate the AOSP library in an SDK installation or the Debian package."""
    executable = os.environ.get("APPSHELF_APKSIGNER") or shutil.which("apksigner")
    if not executable:
        raise ApkError("проверка подписи APK недоступна: установите apksigner")
    tool = Path(executable).resolve()
    jar = tool if tool.suffix.lower() == ".jar" else tool.parent / "lib" / "apksigner.jar"
    if not jar.exists() and tool.suffix.lower() != ".jar":
        jar = Path("/usr/share/java/apksig.jar")
    helper = Path(__file__).parent / "data" / "VerifyApk.java"
    return ["java", "-Xmx512m", "-cp", str(jar), "--source", "11", str(helper)]


@dataclass(frozen=True)
class Signature:
    signer: str
    lineage: tuple[tuple[str, bool], ...] = ()
    ranges: tuple[tuple[int, int, str], ...] = ()

    def rotation(self, old: str, new: str) -> int:
        if core is not None:
            return core.pkg_rotation(self.lineage, self.ranges, old, new)
        if not self.lineage or self.lineage[-1][0] != new or (old, True) not in self.lineage[:-1]:
            return 0
        return next((max(28, low) for low, high, cert in self.ranges if cert == new and high >= 28), 0)


def verify_signature(path: Path) -> Signature:
    """AOSP verifies the entire APK. Accept only the helper's closed, DN-free format."""
    try:
        result = subprocess.run([*verifier_command(), str(path.resolve())], stdin=subprocess.DEVNULL,
                                 capture_output=True,
                                encoding="ascii", errors="replace", timeout=120)
    except (OSError, subprocess.TimeoutExpired):
        raise ApkError("не удалось проверить подпись APK — рабочая версия сохранена") from None
    if result.returncode:
        raise ApkError("криптографическая проверка APK не пройдена — проверьте файл и установку apksig")
    ranges, lineage = [], []
    invalid = ApkError("APK не содержит ровно одного проверенного подписанта для каждой версии Android")
    if core is not None:
        try:
            lineage, ranges = core.pkg_verifier_result(result.stdout.splitlines())
        except ValueError:
            raise invalid from None
        return Signature(ranges[0][2], tuple(lineage), tuple(ranges))
    for line in result.stdout.splitlines():
        if m := re.fullmatch(r"signer ([0-9]{1,10}) ([0-9]{1,10}) ([0-9a-f]{64})", line):
            ranges.append((int(m[1]), int(m[2]), m[3]))
        elif m := re.fullmatch(r"ancestor (true|false) ([0-9a-f]{64})", line):
            lineage.append((m[2], m[1] == "true"))
        else:
            raise invalid
    ranges.sort()
    if not ranges or any(lo > hi or i and lo <= ranges[i-1][1] for i, (lo, hi, _) in enumerate(ranges)):
        raise invalid
    return Signature(ranges[0][2], tuple(lineage), tuple(ranges))


def verify_apk(path: Path) -> str:
    return verify_signature(path).signer


def verified_rotation(path: Path, old_signer: str, new_signer: str) -> int:
    try:
        return verify_signature(path).rotation(old_signer, new_signer)
    except ApkError:
        return 0


def extract_icon(path: Path) -> bytes | None:
    """PNG самой большой ic_launcher из res/mipmap-*, иначе из res/drawable-*; нет или не читается — None."""
    with _open_zip(path) as z:
        names = z.namelist()
        groups = core.pkg_launcher_names(names) if core is not None else (
            [n for n in names if pattern.match(n)] for pattern in (MIPMAP_RE, DRAWABLE_RE))
        for group in groups:
            icon = _largest(z, group)
            if icon is not None:
                return icon
    return None


def resource_label(path: Path) -> str:
    """Название из resources.arsc, если android:label — ссылка: русское, иначе без языка, иначе любое; не ссылка, нет
    таблицы или она не разбирается — ""."""
    with _open_zip(path) as z:
        values, _ = _resolve(z, "label")
    if core is not None:
        return core.pkg_resource_label(values)
    ranked = sorted(values, key=lambda v: (v[0] != "ru", v[0] != ""))
    return next((s.strip()[:200] for _, _, s in ranked if s.strip()), "")


def resource_icon(path: Path) -> bytes | None:
    """Иконка по android:icon: PNG/WebP либо скомпилированная векторная/адаптивная иконка."""
    with _open_zip(path) as z:
        values, table = _resolve(z, "icon")
        names = sorted({s for _, _, s in values})
        raster = _largest(z, [s for s in names if s.endswith(RASTER)])
        if raster is not None:
            return raster
        from .apk_icons import render_icon, icon_budget
        budget = icon_budget()
        for name in [s for s in names if s.endswith(".xml")][:6]:
            try:
                return render_icon(z, name, table, budget)
            except (KeyError, ValueError, TypeError, IndexError, OverflowError, struct.error,
                    zipfile.BadZipFile, zlib.error, RuntimeError, NotImplementedError, EOFError):
                continue
        return None


def _largest(z: zipfile.ZipFile, names: list[str]) -> bytes | None:
    """PNG самой большой по пикселям картинки из names; ни одна не читается — None."""
    best = None
    for name in names[:32]:
        try:
            if z.getinfo(name).file_size > ICON_MAX:
                continue
            # Формат — по содержимому, а не по имени: без formats= под ic_launcher.png открылся бы и EPS (Ghostscript)
            img = Image.open(io.BytesIO(read_member(z, name, ICON_MAX)), formats=("PNG", "WEBP"))
            if img.width * img.height > ICON_PIXELS:
                continue
            img.load()
        except Exception:  # нет файла, битая или незнакомая картинка — следующая
            continue
        if best is None or img.width * img.height > best.width * best.height:
            best = img
    if best is None:
        return None
    out = io.BytesIO()
    best.convert("RGBA").save(out, "PNG")
    return out.getvalue()


def _resolve(z: zipfile.ZipFile, attr: str):
    """Return string resources and the indexed table for referenced icon layers."""
    try:
        ref = _manifest(read_member(z, "AndroidManifest.xml", MAX_MANIFEST)).get("application", {}).get(attr)
        if not isinstance(ref, Ref):
            return [], None
        data = read_member(z, "resources.arsc", MAX_ARSC)
        pool, types = _arsc_index(data)
        values = _arsc_lookup(data, pool, types.get((ref.id >> 24, (ref.id >> 16) & 0xFF), ()), ref.id)
        strings = [(lang, density, value) for lang, density, value in values if isinstance(value, str)]
        return strings, (data, pool, types)
    except (KeyError, struct.error, IndexError, ValueError, zipfile.BadZipFile, zlib.error,
            RuntimeError, NotImplementedError, EOFError):
        return [], None


def android_version(sdk: int) -> str:
    return VERSIONS.get(sdk, f"API {sdk}")


# --- AXML --------------------------------------------------------------------

def _true(v) -> bool:
    return v is True or v == "true"


def _int(v, default: int) -> int:
    if isinstance(v, int) and not isinstance(v, bool):
        return v
    if isinstance(v, str) and v.isdigit():
        return int(v)
    return default  # нет атрибута, ссылка на ресурс или кодовое имя предварительной версии


def _manifest(data: bytes) -> dict[str, dict]:
    """Атрибуты первых <manifest>, <uses-sdk>, <application>: {тег: {имя: str | int | bool | None}}."""
    if core is not None:
        return core.pkg_manifest(data, ATTRS, Ref)
    typ, header, _ = struct.unpack_from("<HHI", data, 0)
    if typ != 0x0003:
        raise ValueError("не AXML")
    strings: list[str] = []
    resmap: tuple[int, ...] = ()
    out: dict[str, dict] = {}
    pos = header
    while pos + 8 <= len(data):
        ctype, chead, size = struct.unpack_from("<HHI", data, pos)
        if size < 8:
            raise ValueError("пустой узел")
        if ctype == 0x0001:
            strings = _strings(data[pos:pos + size])
        elif ctype == 0x0180:
            resmap = struct.unpack_from(f"<{(size - 8) // 4}I", data, pos + 8)
        elif ctype == 0x0102:
            ext = pos + chead
            _, name, start, step, count = struct.unpack_from("<IIHHH", data, ext)
            tag = strings[name]
            if tag in ELEMENTS and tag not in out:
                attrs = {}
                for i in range(count):
                    _, aname, raw, _, _, dtype, value = struct.unpack_from("<IIIHBBI", data, ext + start + i * step)
                    key = ATTRS.get(resmap[aname]) if aname < len(resmap) else None
                    attrs[key or strings[aname]] = _value(strings, raw, dtype, value)
                out[tag] = attrs
        pos += size
    return out


def _value(strings: list[str], raw: int, dtype: int, value: int):
    if dtype == 0x03:
        return strings[value]
    if dtype == 0x12:
        return value != 0
    if 0x10 <= dtype <= 0x1f:
        return value
    if dtype == 0x01:
        return Ref(value)
    if raw != 0xFFFFFFFF:
        return strings[raw]
    return None  # атрибут темы, число с плавающей точкой


def _strings(chunk: bytes) -> list[str]:
    """Пул строк целиком. Смещения разных строк могут указывать на одну длинную строку: без предела пул в
    несколько МБ раздувается в гигабайты строк. В честном пуле строки не перекрываются — символов не больше байт."""
    (count,) = struct.unpack_from("<I", chunk, 8)
    out, total = [], 0
    for i in range(count):
        s = _string(chunk, i)
        total += len(s)
        if total > len(chunk):
            raise ValueError("строки пула длиннее самого пула")
        out.append(s)
    return out


def _string(chunk: bytes, i: int) -> str:
    """Строка i пула строк (чанк целиком)."""
    _, header, _, count, _, flags, start, _ = struct.unpack_from("<HHIIIIII", chunk, 0)
    if i >= count:
        raise IndexError("нет строки в пуле")
    p = start + struct.unpack_from("<I", chunk, header + 4 * i)[0]
    if flags & 0x100:  # UTF-8: длина в символах, затем в байтах
        _, p = _len8(chunk, p)
        n, p = _len8(chunk, p)
        return chunk[p:p + n].decode("utf-8", "replace")
    n, p = _len16(chunk, p)
    return chunk[p:p + 2 * n].decode("utf-16-le", "replace")


def _chunks(data: bytes, pos: int, end: int):
    """Узлы подряд с pos до end: (тип, размер заголовка, начало, конец)."""
    while pos + 8 <= end:
        ctype, chead, size = struct.unpack_from("<HHI", data, pos)
        if size < 8 or pos + size > end:
            raise ValueError("узел таблицы ресурсов")
        yield ctype, chead, pos, pos + size
        pos += size


def _arsc_index(data: bytes) -> tuple[bytes | None, dict[tuple[int, int], list[tuple[int, int, int]]]]:
    """Один проход по таблице: пул значений и чанки ResTable_type по (пакет, тип) — (заголовок, начало, конец).
    Иконка ищет в таблице сотни ресурсов: проход на каждый поиск по таблице в десятки МБ занимал бы часы."""
    typ, header = struct.unpack_from("<HH", data, 0)
    if typ != 0x0002:
        raise ValueError("не таблица ресурсов")
    if core is not None:
        return core.pkg_resource_types(data, _chunks(data, header, len(data)))
    pool, types = None, {}
    for ctype, chead, start, end in _chunks(data, header, len(data)):
        if ctype == 0x0001 and pool is None:  # пул значений — до пакетов
            pool = data[start:end]
        elif ctype == 0x0200 and pool is not None:
            package = struct.unpack_from("<I", data, start + 8)[0]
            for t, th, ts, te in _chunks(data, start + chead, end):
                if t == 0x0201:
                    types.setdefault((package, data[ts + 8]), []).append((th, ts, te))
    return pool, types


def _arsc_lookup(data: bytes, pool: bytes | None, chunks, res_id: int) -> list[tuple[str, int, str | int | Ref]]:
    """Значения res_id из чанков его типа (см. _arsc_index): [(язык, плотность, значение)]."""
    if core is not None:
        return core.pkg_resource_lookup(data, pool, chunks, res_id, Ref)
    view, out = memoryview(data), []
    for th, ts, te in chunks:
        value = _type_entry(view[ts:te], th, res_id & 0xFFFF)
        if value is not None and (value[0] in (0x01, 0x03) or 0x1C <= value[0] <= 0x1F):
            config = ts + 20  # ResTable_config: язык — с 8-го байта, плотность — с 14-го
            lang = data[config + 8:config + 10].rstrip(b"\0").decode("ascii", "replace")
            (density,) = struct.unpack_from("<H", data, config + 14)
            resolved = _string(pool, value[1]) if value[0] == 0x03 else Ref(value[1]) if value[0] == 0x01 else value[1]
            out.append((lang, density, resolved))
    return out


def _type_entry(t: bytes, header: int, index: int) -> tuple[int, int] | None:
    """(тип, данные) записи index чанка ResTable_type; записи нет или она составная (стиль, массив) — None.
    Смещения записей: u32, u16 ×4 (FLAG_OFFSET16) или пары (индекс, смещение ×4) (FLAG_SPARSE)."""
    if core is not None:
        return core.pkg_type_entry(t, header, index)
    flags = t[9]
    count, entries = struct.unpack_from("<II", t, 12)
    if flags & 0x01:  # пары упорядочены по индексу — двоичный поиск, как в AOSP: перебор шёл бы по всему чанку
        low, high = 0, count
        while low < high:
            mid = (low + high) // 2
            if struct.unpack_from("<H", t, header + 4 * mid)[0] < index:
                low = mid + 1
            else:
                high = mid
        i, o = struct.unpack_from("<HH", t, header + 4 * low) if low < count else (None, 0)
        off = o * 4 if i == index else None
    elif index >= count:
        off = None
    elif flags & 0x02:
        (o,) = struct.unpack_from("<H", t, header + 2 * index)
        off = None if o == 0xFFFF else o * 4
    else:
        (o,) = struct.unpack_from("<I", t, header + 4 * index)
        off = None if o == 0xFFFFFFFF else o
    if off is None:
        return None
    p = entries + off
    size, eflags = struct.unpack_from("<HH", t, p)
    if eflags & 0x08:  # FLAG_COMPACT: ключ, флаги (тип — в старшем байте), данные
        return eflags >> 8, struct.unpack_from("<I", t, p + 4)[0]
    if eflags & 0x01:  # FLAG_COMPLEX
        return None
    _, _, dtype, value = struct.unpack_from("<HBBI", t, p + size)
    return dtype, value


def _len8(b: bytes, p: int) -> tuple[int, int]:
    n = b[p]
    return (((n & 0x7F) << 8) | b[p + 1], p + 2) if n & 0x80 else (n, p + 1)


def _len16(b: bytes, p: int) -> tuple[int, int]:
    (n,) = struct.unpack_from("<H", b, p)
    if n & 0x8000:
        (low,) = struct.unpack_from("<H", b, p + 2)
        return ((n & 0x7FFF) << 16) | low, p + 4
    return n, p + 2


# --- подпись -----------------------------------------------------------------

def _signer(stream, pkcs7: bytes) -> str | None:
    if core is not None:
        return core.pkg_signer(stream, pkcs7, MAX_SIG_BLOCK)
    cert = _block_cert(stream)
    if cert is None and pkcs7:
        cert = _pkcs7_cert(pkcs7)
    return None if cert is None else hashlib.sha256(cert).hexdigest()


def _block_cert(f) -> bytes | None:
    """Первый сертификат первого подписанта v3, иначе v2; блока подписи нет — None."""
    if core is not None:
        return core.pkg_block_cert(f, MAX_SIG_BLOCK)
    size = f.seek(0, 2)
    tail_len = min(size, 0xFFFF + 22)
    f.seek(size - tail_len)
    tail = f.read()
    eocd = tail.rfind(b"PK\x05\x06")
    if eocd < 0:
        return None
    (cd,) = struct.unpack_from("<I", tail, eocd + 16)
    if cd < 32 or cd > size:
        return None
    f.seek(cd - 24)
    foot = f.read(24)
    if foot[8:] != MAGIC:
        return None
    (block_size,) = struct.unpack_from("<Q", foot)
    if block_size > min(cd - 8, MAX_SIG_BLOCK):
        raise ValueError("размер блока подписи")
    f.seek(cd - block_size - 8)
    block = f.read(block_size + 8)
    if struct.unpack_from("<Q", block)[0] != block_size:
        raise ValueError("размеры блока подписи не сходятся")
    pairs: dict[int, bytes] = {}
    p, end = 8, len(block) - 24
    while p + 12 <= end:
        length, pair_id = struct.unpack_from("<QI", block, p)
        if length < 4 or p + 8 + length > end:
            raise ValueError("пара блока подписи")
        pairs.setdefault(pair_id, block[p + 12:p + 8 + length])
        p += 8 + length
    for pair_id in (V3_ID, V2_ID):
        if pair_id in pairs:
            signers, _ = _lp(pairs[pair_id], 0)
            signer, _ = _lp(signers, 0)
            signed, _ = _lp(signer, 0)
            _, p = _lp(signed, 0)        # дайджесты
            certs, _ = _lp(signed, p)
            cert, _ = _lp(certs, 0)
            return cert
    return None


def _lp(buf: bytes, pos: int) -> tuple[bytes, int]:
    """Значение с длиной uint32 LE впереди."""
    (n,) = struct.unpack_from("<I", buf, pos)
    if pos + 4 + n > len(buf):
        raise ValueError("длина за пределами")
    return buf[pos + 4:pos + 4 + n], pos + 4 + n


def _tlv(buf: bytes, pos: int) -> tuple[int, int, int]:
    """DER: (тег, начало содержимого, конец). Неопределённая длина BER — ошибка."""
    tag, n = buf[pos], buf[pos + 1]
    p = pos + 2
    if n & 0x80:
        k = n & 0x7F
        if not 1 <= k <= 4:
            raise ValueError("длина DER")
        n = int.from_bytes(buf[p:p + k], "big")
        p += k
    if p + n > len(buf):
        raise ValueError("длина DER за пределами")
    return tag, p, p + n


def _pkcs7_cert(der: bytes) -> bytes | None:
    """ContentInfo → [0] → SignedData → certificates [0] → первый сертификат (DER целиком)."""
    _, start, end = _tlv(der, 0)
    _, start, end = _tlv(der, _tlv(der, start)[2])     # за OID — [0] EXPLICIT
    _, pos, end = _tlv(der, start)                       # SignedData
    while pos < end:
        tag, content, nxt = _tlv(der, pos)
        if tag == 0xA0:
            return der[content:_tlv(der, content)[2]] if content < nxt else None
        pos = nxt
    return None
