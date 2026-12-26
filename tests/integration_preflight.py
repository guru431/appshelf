"""Short local readiness check for the AppShelf integration suites."""
import argparse
import os
import shutil
import socket
import subprocess
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import Thread


def chromium_executable():
    explicit = os.environ.get("APPSHELF_FOURPDA_BROWSER")
    if explicit:
        return explicit if Path(explicit).is_file() else None
    installed = shutil.which("chromium") or shutil.which("google-chrome")
    if installed:
        return installed
    chrome = Path(os.environ.get("ProgramFiles", "C:/Program Files")) / "Google/Chrome/Application/chrome.exe"
    return str(chrome) if chrome.is_file() else None


def browser_probe(launch_args=(), host="127.0.0.1", *, network=True):
    from playwright.sync_api import sync_playwright

    class Probe(BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(200)
            self.send_header("Content-Type", "text/html")
            self.end_headers()
            self.wfile.write(b"<title>AppShelf local probe</title>")

        def log_message(self, *_):
            pass

    class LocalHTTPServer(ThreadingHTTPServer):
        address_family = socket.AF_INET6 if ":" in host else socket.AF_INET

    with LocalHTTPServer((host, 0), Probe) as server:
        worker = Thread(target=server.serve_forever, daemon=True)
        worker.start()
        try:
            with sync_playwright() as pw:
                executable = chromium_executable()
                browser = pw.chromium.launch(executable_path=executable, headless=True, timeout=8000,
                                             args=list(launch_args))
                try:
                    page = browser.new_page()
                    if network:
                        address = f"[{host}]" if ":" in host else host
                        page.goto(f"http://{address}:{server.server_port}", timeout=5000)
                    else:
                        page.set_content("<title>AppShelf local probe</title>")
                    if page.title() != "AppShelf local probe":
                        raise RuntimeError("Unexpected response from the local HTTP server")
                finally:
                    browser.close()
        finally:
            server.shutdown()
            worker.join()


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--apksigner", type=Path, help="path to apksigner.jar or the apksigner executable")
    args = parser.parse_args(argv)
    from test_live import available_file, deploy_env

    env = deploy_env()
    if args.apksigner:
        os.environ["APPSHELF_APKSIGNER"] = str(args.apksigner.resolve())
    elif executable := env.get("APPSHELF_APKSIGNER"):
        os.environ["APPSHELF_APKSIGNER"] = executable
    from appshelf.apk import verifier_command

    failed = False
    checks = [
        ("Chromium UI and 4PDA", lambda: browser_probe(network=False)),
        ("Browser uploads over local HTTP", browser_probe),
        ("APK signatures", lambda: subprocess.run(
            [*verifier_command(), "version"], capture_output=True, check=True, timeout=8)),
        ("F-Droid signatures", lambda: [
            subprocess.run([program, *arguments], capture_output=True, check=True, timeout=8)
            for program, arguments in (("java", ["-version"]), ("javac", ["-version"]),
                                       ("keytool", ["-help"]), ("jarsigner", ["-help"]))]),
    ]
    for label, check in checks:
        try:
            check()
        except Exception as error:
            failed = True
            print(f"{label} — {error}")
        else:
            print(f"{label} — OK")
    for key in ("APPSHELF_SSH_KEY", "APPSHELF_BUILD_SSH_KEY", "APPSHELF_SOURCES_CA"):
        if env.get(key):
            available = available_file(env[key]) is not None
            print(f"{key} — {'OK' if available else 'file unavailable'}")
            failed |= not available
    if args.apksigner:
        print(f"APPSHELF_APKSIGNER={args.apksigner.resolve()} (set in .env or in the pytest environment)")
    return int(failed)


if __name__ == "__main__":
    raise SystemExit(main())
