"""Bound directory allocation and member reads before decoding application metadata."""
import io
import struct
import zipfile

from ._native import core


def zip_directory(f) -> tuple[int, int] | None:
    """(записей, байт) оглавления zip — до zipfile.ZipFile, который строит ZipInfo (~490 Б) на каждую запись
    оглавления (от 46 Б) до любых проверок. EOCD и ZIP64 ищутся так же, как их находит zipfile (без комментария —
    в конце, иначе последняя сигнатура); EOCD нет — None: не zip, решает сам zipfile."""
    if core is not None:
        try:
            return core.pkg_zip_directory(f)
        except ValueError as exc:
            raise zipfile.BadZipFile(str(exc)) from None
    size = f.seek(0, 2)
    start = max(size - 0xFFFF - 22, 0)
    f.seek(start)
    tail = f.read(size - start)
    if len(tail) != size - start:
        raise zipfile.BadZipFile("truncated binary metadata")
    eocd = len(tail) - 22 if tail[-22:-18] == b"PK\x05\x06" and tail[-2:] == b"\0\0" \
        else tail.rfind(b"PK\x05\x06")
    if not 0 <= eocd <= len(tail) - 22:
        return None
    if eocd + 22 + struct.unpack_from("<H", tail, eocd + 20)[0] != len(tail):
        raise zipfile.BadZipFile("invalid ZIP comment length")
    entries, cd_size = struct.unpack_from("<HI", tail, eocd + 10)
    eocd += start
    if eocd >= 20:
        f.seek(eocd - 20)
        locator = f.read(20)
        if locator[:4] == b"PK\x06\x07":  # ZIP64: размеры — в записи перед указателем
            record = eocd - 20 - 56
            limits = []
            # Разные версии zipfile выбирают запись по указателю или в фиксированной позиции.
            for pos in {struct.unpack_from("<Q", locator, 8)[0], record}:
                if 0 <= pos <= record:
                    f.seek(pos)
                    data = f.read(56)
                    if data[:4] == b"PK\x06\x06":
                        limits.append(struct.unpack_from("<QQ", data, 32))
            if limits:
                entries, cd_size = map(max, zip(*limits))
    return entries, cd_size


class _PackageZip(zipfile.ZipFile):
    """Keep the preflighted descriptor through parsing, including certificate reads."""

    def __init__(self, stream):
        self.stream = stream
        super().__init__(stream)

    def close(self):
        try:
            super().close()
        finally:
            self.stream.close()


def open_zip(path, error, max_entries=100_000, max_cd=16 << 20):
    stream = open(path, "rb")
    try:
        found = zip_directory(stream)
        if found is not None and (found[0] > max_entries or found[1] > max_cd):
            raise error("в архиве слишком много файлов — это не похоже на приложение")
        return _PackageZip(stream)
    except BaseException:
        stream.close()
        raise


def read_member(z, member, limit):
    info = z.getinfo(member) if isinstance(member, str) else member
    if info.compress_type not in (zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED) or info.file_size > limit:
        raise zipfile.BadZipFile("unsupported or oversized ZIP member")
    with z.open(info) as stream:
        if core is not None:
            try:
                return core.pkg_zip_read(stream, info.file_size, limit)
            except ValueError as exc:
                raise zipfile.BadZipFile(str(exc)) from None
        data = io.BytesIO()
        while chunk := stream.read(min(65536, limit + 1 - data.tell())):
            data.write(chunk)
            if data.tell() > limit:
                raise zipfile.BadZipFile("oversized ZIP member")
    if data.tell() != info.file_size:
        raise zipfile.BadZipFile("invalid ZIP member size")
    return data.getvalue()
