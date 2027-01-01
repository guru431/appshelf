"""Выбор реализации на весь процесс. Существующее расширение должно загружаться без ошибок."""
from hashlib import sha256
from importlib.util import find_spec
import os
from pathlib import Path


def source_id(root):
    digest = sha256()
    for path in (root / "Cargo.toml", root / "Cargo.lock", *sorted((root / "src").rglob("*.rs"))):
        digest.update(path.relative_to(root).as_posix().encode() + b"\0")
        digest.update(path.read_bytes() + b"\0")
    return digest.hexdigest()


mode = os.environ.get("APPSHELF_ENGINE", "auto").strip().lower()
if mode not in ("auto", "rust", "python"):
    raise RuntimeError("APPSHELF_ENGINE must be auto, rust or python")

core = None
if mode != "python" and (mode == "rust" or find_spec("appshelf._appshelf") is not None):
    if find_spec("appshelf._appshelf") is None:
        raise RuntimeError("APPSHELF_ENGINE=rust requires the extension built by native/build.py")
    from . import _appshelf as core

    root = Path(__file__).resolve().parents[1] / "native"
    if (getattr(core, "API_VERSION", None) != 1 or
            (root / "Cargo.toml").is_file() and getattr(core, "SOURCE_ID", None) != source_id(root)):
        raise RuntimeError("Rebuild AppShelf with native/build.py")
