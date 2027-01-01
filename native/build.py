"""Build and smoke-test the CPython extension before switching the local package."""
import argparse
import ast
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile

ROOT = Path(__file__).resolve().parent


def required_exports(package):
    for path in package.rglob("*.py"):
        for node in ast.walk(ast.parse(path.read_bytes(), filename=str(path))):
            if isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name) and node.value.id == "core":
                yield node.attr


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--debug", action="store_true", help="use the development profile")
    args = parser.parse_args()
    os.environ["APPSHELF_ENGINE"] = "python"
    sys.path.insert(0, str(ROOT.parent))
    from appshelf._native import source_id

    stamp = source_id(ROOT)
    target = Path(os.environ.get("CARGO_TARGET_DIR", ROOT / "target")).resolve()
    if sys.platform == "win32":
        tmp = ROOT.parent / ".work" / ".tmp"
        tmp.mkdir(parents=True, exist_ok=True)
        os.environ.update(TEMP=str(tmp), TMP=str(tmp), TMPDIR=str(tmp))
    profile = "debug" if args.debug else "release"
    subprocess.run(["cargo", "build", "--locked", "--lib", "--features", "pyo3/extension-module",
                    "--target-dir", str(target), *([] if args.debug else ["--release"])],
                   cwd=ROOT, env=dict(os.environ, PYO3_PYTHON=sys.executable, APPSHELF_SOURCE_ID=stamp), check=True)
    if build_target := os.environ.get("CARGO_BUILD_TARGET"):
        target /= build_target
    lib = {"win32": "appshelf_native.dll", "darwin": "libappshelf_native.dylib"}.get(
        sys.platform, "libappshelf_native.so")
    package = ROOT.parent / "appshelf"
    binary = "_appshelf.pyd" if sys.platform == "win32" else "_appshelf.abi3.so"
    with tempfile.TemporaryDirectory(dir=package) as stage:
        staged = Path(stage) / binary
        shutil.copyfile(target / profile / lib, staged)
        staged.chmod(0o644)
        subprocess.run([sys.executable, "-I", "-c",
                        "import sys; sys.path.insert(0, sys.argv[1]); import _appshelf as lib; "
                        "missing = set(sys.argv[3:]) - set(dir(lib)); "
                        "sys.exit('Missing exports: ' + str(sorted(missing)) if missing else "
                        "lib.API_VERSION != 1 or lib.SOURCE_ID != sys.argv[2])",
                        stage, stamp, *sorted(set(required_exports(package)))], check=True, timeout=30)
        if stamp != source_id(ROOT):
            raise SystemExit("Rust sources changed during build. Run native/build.py again.")
        staged.replace(package / binary)
    print(f"{package / binary} ({stamp[:12]})")


if __name__ == "__main__":
    main()
