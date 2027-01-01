<p align="center">
  <img src="docs/screenshots/icon.png" alt="AppShelf" width="88" height="88">
</p>

<h1 align="center">AppShelf</h1>

<p align="center">
  <strong>A self-hosted library for iPhone, iPad and Android apps.</strong><br>
  Keep the versions you rely on. Reinstall them from Safari or download an APK straight to your phone.
</p>

<p align="center">
  <a href="README.md"><strong>English</strong></a> · <a href="README.ru.md">Русский</a><br>
  <a href="#features">Features</a> · <a href="#screenshots">Screenshots</a> ·
  <a href="#getting-started">Getting started</a> · <a href="#documentation">Documentation</a>
</p>

<p align="center">
  <img alt="Self-hosted" src="https://img.shields.io/badge/self--hosted-your_server-0a84ff">
  <img alt="FastAPI" src="https://img.shields.io/badge/backend-FastAPI-009688">
  <img alt="Installable PWA" src="https://img.shields.io/badge/web-installable_PWA-5265a2">
  <img alt="IPA and APK" src="https://img.shields.io/badge/packages-IPA_·_APK-555">
</p>

[![Apple shelf with four saved apps, an update and a pinned previous version](docs/screenshots/apple.png)](docs/screenshots/apple.png)

An app can disappear from the App Store and even from your purchase history. If your Apple ID still has a license and Apple still offers the download, AppShelf can find the app by ID and save the IPA on your server. Once you have a copy, you can start the installation from Safari without a computer or cable.

On Android, you can keep APKs from several stores and developer releases together. Compare two builds, see which one fits your phone and pin a working version before trying an update.

> The web interface is in Russian. The screenshots use fictional accounts and apps. The [English guide](docs/guide.md) includes the Russian labels you'll see on screen.

## Features

### iPhone and iPad

- **Choose what to save.** Search your purchases by name, bundle ID or App Store link. Select several apps and review the list and Apple ID before adding them to your shelf.
- **Find delisted apps.** Check your licenses against the [catalog of removed apps](appshelf/data/removed_apps.json), including banking apps released under different names. Paste a store URL or numeric ID for an app outside the catalog.
- **Install from Safari.** Check the minimum iOS version and device support on the card. Tap **Установить** (Install) on your phone or scan a saved version's [QR code](docs/screenshots/install.png) on your computer.
- **Update an installed app.** Check that a compatible version is on the shelf first. [Offload the app](docs/guide.md#updating-an-installed-app) to keep its data, then install the saved version from Safari.

AppShelf keeps Apple's DRM intact. Use the Apple ID that owns the app under **Media & Purchases** on the device. AppShelf is independent of Apple.

### Android

- **Choose a source.** Search RuStore, F-Droid, IzzyOnDroid, Google Play, AppGallery and APKPure. Add releases from GitHub, Codeberg or GitLab, select a 4PDA attachment, paste an HTTPS link or upload your own APK up to 1 GiB. Interrupted uploads can resume.
- **Compare builds.** See the source, size, signing key, Android requirements and CPU architecture side by side. Save device profiles in your browser to check compatibility and get F-Droid build suggestions. On Android you can fill in the OS version locally when the browser provides it.
- **Review signing changes.** AppShelf checks each APK with AOSP’s `apksig` verifier before publishing. If the signing key changes, the new build waits for review while the existing APK stays available.
- **Download a single APK.** Split packages, XAPK and APKS are unsupported. [Google Play downloads](docs/guide.md#google-play) require a separate connection. Paid apps stay on the purchaser's personal shelf.

### People, updates and sharing

- Sign in with an Apple ID or, when configured, Google. Switch between members in one browser. Each Apple ID has its own IPA shelf and each member has a personal Android shelf.
- Keep the current and previous versions and **pin one version** per app across future updates. Check for new releases on demand or overnight. An optional weekly email lists what changed on your shelves.
- Add AppShelf to your Home Screen. Search saved apps, filter recent updates and review downloads that need your attention.
- The owner can copy selected APK versions to a [public Android shelf](docs/guide.md#public-shelf). Guests open `/p` with a six-digit PIN and have read-only access. The PIN protects the page. Anyone with a direct file link can download that file.

## Screenshots

Open any image at full size or browse the [gallery and capture instructions](docs/screenshots/README.md).

| Purchase history | Removed apps and license status |
| --- | --- |
| [![Choosing apps from purchase history](docs/screenshots/purchases.png)](docs/screenshots/purchases.png) | [![Removed apps filtered by Apple ID license status](docs/screenshots/removed.png)](docs/screenshots/removed.png) |
| Saved IPA versions | Android shelf |
| [![Current and pinned IPA versions with installation links](docs/screenshots/versions.png)](docs/screenshots/versions.png) | [![Android apps with a device profile and release notes](docs/screenshots/android.png)](docs/screenshots/android.png) |
| APK source search | Guest access |
| [![Three stores offering the same Android app](docs/screenshots/search.png)](docs/screenshots/search.png) | [![Public APK shelf after PIN entry](docs/screenshots/guest.png)](docs/screenshots/guest.png) |
| Build comparison | Settings |
| [![Comparing two APKs and their device requirements](docs/screenshots/compare.png)](docs/screenshots/compare.png) | [![Account connections, theme and Android device profile](docs/screenshots/settings.png)](docs/screenshots/settings.png) |

<p align="center">
  <a href="docs/screenshots/apple-mobile.png"><img src="docs/screenshots/apple-mobile.png" alt="Apple shelf on a phone" width="260"></a>
  &nbsp;
  <a href="docs/screenshots/android-mobile.png"><img src="docs/screenshots/android-mobile.png" alt="Android shelf on a phone" width="260"></a>
</p>

## Getting started

The [installation guide](docs/guide.md#installation) walks through a first deployment with the supplied scripts.

| Component | Requirements |
| --- | --- |
| Server | Linux with systemd, Python 3.11+ and `venv`. The supplied setup targets Debian 13. |
| Web access | Apache 2.4, a domain name and a trusted HTTPS certificate |
| Storage | Local disk for SQLite and temporary files. The IPA and APK archive can also live on a mounted share. |
| Apple | An Apple ID for the owner and Docker to build the ipatool clients on the server or a separate build host |
| Android | AOSP `apksigner` and a JDK, installed by the Debian deployment script |
| Optional | Google sign-in, a Google Play connection, 4PDA and local `sendmail` for alerts and digests |

1. Clone the repository with `git clone https://github.com/guru431/appshelf.git`.
2. Follow the [server setup](docs/guide.md#installation) to create the service account, directories and virtual environment. Configure the server using [appshelf.env.example](deploy/appshelf.env.example). Set `APPSHELF_OWNER` to your Apple ID.
3. On your deployment machine, copy [.env.example](.env.example) to `.env` and set the SSH target. Run `bash deploy/deploy.sh` from the repository root, enable the services as described in the guide, then run `bash deploy/build-ipatool.sh`.
4. Configure HTTPS using the [Apache example](deploy/apache-appshelf.conf). Check that `/healthz` returns HTTP 200 and sign in as the owner.
5. Open **Покупки** (Purchases) to save your first IPA or **Android → Добавить** (Add) to find an APK.

### Development

On Windows, run the fast tests from the repository root with Python 3.11 or later.

```powershell
python -m venv .venv
.venv\Scripts\python -m pip install -e ".[test]"
.venv\Scripts\python -m pytest -q
```

The fast suite uses temporary databases and simulated services. [Integration tests](docs/guide.md#development) and [screenshot capture](docs/screenshots/README.md#reproduce) run separately.
On Windows, pytest and `native\build.py` put temporary files in `.work\.tmp` inside the checkout. See [test setup](docs/testing.md#временные-файлы-в-windows) for standalone Cargo commands.

To run the server with the Rust extension, install a current stable Rust toolchain, Cargo and a linker. Build from the repository root and select the engine before starting Python.

```powershell
.venv\Scripts\python native\build.py
$env:APPSHELF_ENGINE = "rust"
.venv\Scripts\python -m pytest -q
```

The default `auto` loads the extension when present. Set `APPSHELF_ENGINE=python` to run the compatibility implementation. See [deployment and rollback](docs/guide.md#deploy-and-build).

## Architecture

The [Rust extension](native/src/lib.rs) runs in the same process as FastAPI. It handles session checks, shelf selection, SQLite operations on the caller's connection, scheduling, store responses, IPA and APK metadata, resumable uploads and recovery checks. Python runs the HTTP server, templates, database transactions and external tools.

```mermaid
flowchart LR
    UI["Browser or Home Screen app"] -->|HTTPS| WEB["Apache"]
    WEB -->|Unix socket| APP["FastAPI and Jinja2"]
    WEB -->|Files| FILES["IPA and APK archive"]
    APP --> DB[("Local SQLite")]
    APP --> JOBS["Download jobs"]
    TIMER["Nightly checks"] --> JOBS
    JOBS -->|ipatool| APPLE["Apple"]
    JOBS -->|HTTPS| APK["Android sources"]
    JOBS --> FILES
```

A single Uvicorn process serves the panel and runs the download worker. A dedicated client handles Apple sign-in and keeps each Apple ID's session separate. The Apple ID password stays in memory for up to ten minutes during sign-in. Apache serves manifests, icons and packages directly from the archive.

## Documentation

| Guide | What it covers |
| --- | --- |
| [Русское описание](README.ru.md) | Full project overview in Russian |
| [Installation and operations](docs/guide.md) | Server setup, deployments, accounts, mail and troubleshooting |
| [Apple](docs/guide.md#apple-catalog) · [Android](docs/guide.md#android) | Finding, saving, installing and updating apps |
| [Integrity checks](docs/guide.md#integrity-check) · [Backups](docs/guide.md#backups) | Checking IPA and APK hashes, taking daily or one-off database snapshots with optional `age` encryption and restoring the server |
| [Screenshot gallery](docs/screenshots/README.md) | Desktop and mobile views, demo data and reproduction |
| [ipatool fork](ipatool/README.md) · [Sign-in client](ipatool/auth/README.md) | Upstream versions, patches and builds (Russian) |
| [Design documents](docs/superpowers/specs/) | Original design and subsequent changes (Russian) |

## License

[MIT](LICENSE)

## Contributors

[Codex](https://github.com/codex) and [Claude](https://github.com/claude) assist with this project.
