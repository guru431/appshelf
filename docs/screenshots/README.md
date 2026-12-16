# AppShelf screenshots · Скриншоты AppShelf

[English overview](../../README.md) · [Русское описание](../../README.ru.md)

These are browser captures of AppShelf in Russian with the dark theme. The accounts, apps, icons, versions and store responses are fictional. The installation QR code points to a demo address under `.example`.

На снимках показан русский интерфейс AppShelf в тёмной теме. Аккаунты, приложения, их иконки, версии и ответы магазинов вымышлены. QR-код установки ведёт на демонстрационный адрес в домене `.example`.

## Gallery · Галерея

| Screen / Экран | English | Русский |
| --- | --- | --- |
| [Apple](apple.png) | Atlas Trails has an update. The previous release is pinned. | Для Atlas Trails пришло обновление. Прошлая версия закреплена. |
| [Purchases / Покупки](purchases.png) | Choose which purchases to save. Bloom is already on the shelf. | Выбор покупок для сохранения. Bloom уже на полке. |
| [Removed / Удалённые](removed.png) | Check which delisted apps the selected Apple ID owns. | Проверка лицензий выбранного Apple ID на удалённые приложения. |
| [Versions / Версии](versions.png) | Review build details and pin a release. | Сведения о сборках и закрепление версии. |
| [Install / Установка](install.png) | Display a version's QR code on a computer. | QR-код установки выбранной версии на экране компьютера. |
| [Android](android.png) | Check release notes and device requirements before downloading an APK. | Описание обновления и требования к устройству перед скачиванием APK. |
| [Search / Поиск](search.png) | Choose between releases of Coastline from three stores. | Выбор версии Coastline из трёх магазинов. |
| [Compare / Сравнение](compare.png) | Both builds have the same signing key but different minimum Android versions. | У двух сборок одинаковый ключ подписи и разные требования к версии Android. |
| [Guest shelf / Гостевая полка](guest.png) | Guests see only the apps the owner shared. | Гостям видны только приложения, которые выбрал владелец. |
| [Settings / Настройки](settings.png) | Account connections, theme and a device profile saved in this browser. | Подключения аккаунтов, оформление и профиль устройства в браузере. |
| [Apple on mobile / Apple на телефоне](apple-mobile.png) | Install a saved IPA from the catalog. | Установка сохранённого IPA из каталога. |
| [Android on mobile / Android на телефоне](android-mobile.png) | Choose a version and download it on a phone. | Выбор версии и скачивание APK на телефон. |

## Reproduce

From the repository root, use the [development environment](../../README.md#development) and a local Chrome or Chromium installation. Playwright is part of the project's `fourpda` extra.

```powershell
.venv\Scripts\python -m pip install -e ".[test,fourpda]"
.venv\Scripts\python tools/capture_screenshots.py
```

Use `--output <directory>` for a preview. Set `APPSHELF_FOURPDA_BROWSER` to the browser executable if automatic discovery fails.

The [script](../../tools/capture_screenshots.py) renders the application with FastAPI's test client and a temporary SQLite database. It intercepts browser requests, serves the demo archive locally and blocks other hosts. No running server, store accounts or `.env` file are needed.

Desktop views are 880 CSS pixels wide, with heights adjusted to fit the content. Phone views use a 390 × 884 viewport with touch emulation. Chromium writes the PNGs at 2× resolution. The [AppShelf icon](icon.png) comes from the application's [PWA icon generator](../../appshelf/web/pwa.py).

## Повторить съёмку

В [окружении разработки](../../README.ru.md#разработка) нужен установленный Chrome или Chromium. Playwright входит в набор зависимостей `fourpda`. Запустите из корня репозитория две команды.

```powershell
.venv\Scripts\python -m pip install -e ".[test,fourpda]"
.venv\Scripts\python tools/capture_screenshots.py
```

Для предварительного просмотра укажите `--output <каталог>`. Если браузер не нашёлся автоматически, задайте путь к его исполняемому файлу в `APPSHELF_FOURPDA_BROWSER`.

[Скрипт](../../tools/capture_screenshots.py) открывает страницы приложения через тестовый клиент FastAPI с временной базой SQLite. Он перехватывает запросы браузера, обслуживает демонстрационный архив локально и блокирует обращения к другим узлам. Для съёмки не нужны запущенный сервер, аккаунты магазинов или файл `.env`.

Ширина окна на компьютере составляет 880 CSS-пикселей, высота зависит от содержимого. На телефоне используется окно 390 × 884 с эмуляцией касаний. Chromium сохраняет PNG в двойном разрешении. [Иконку AppShelf](icon.png) создаёт [тот же код](../../appshelf/web/pwa.py), что и для веб-приложения.
