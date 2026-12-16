# appshelf — своя полка приложений iPhone

IPA из истории покупок основного Apple ID владельца скачиваются на сервер и ставятся на iPhone из
Safari по `itms-services` (OTA). Дизайн — `docs/superpowers/specs/2026-10-05-appshelf-design.md`.
Вход и несколько Apple ID — `docs/superpowers/specs/2026-10-08-multi-apple-id-design.md`.
Несколько участников в одном браузере — `docs/superpowers/specs/2026-10-12-multi-signin-design.md`.
Android-полки, вход Google, публичная полка — `docs/superpowers/specs/2026-10-28-android-design.md` (этапы 1–5 реализованы;
Google Play, AppGallery, F-Droid, APKPure — [руководство](docs/guide.ru.md#android); протокол Play — приватная вики проекта,
google-play-protocol; форматы источников — `tests/data/*/README.md`). Локальные планы не входят в публичный checkout.

## Устройство
- `appshelf/` — пакет: `ipatool.py` (запуск bin/ipatool), `ipa.py` (IPA, иконка, manifest), `store.py` (SQLite),
  `people.py` (люди, Apple ID, ссылки), `jobs.py` (задания, обработчик, общий путь скачивания), `nightly.py`,
  `removed.py` (справочник удалённых из App Store), `integrity.py` (проверка целостности полок, снимки базы),
  `notify.py`, `webauth.py` (cookie вошедших людей), `google.py` (OpenID Connect входа через Google), `web/` (вход —
  `signin.py`, вход Google — `google_signin.py`, «Аккаунты» и «Связать» — `accounts.py`, раздел Android — `android.py`),
  `cli.py`.
- `apk.py` (разбор APK: манифест AXML, подпись v1/v2/v3, иконка), `apk_icons.py` (векторные/адаптивные иконки → PNG),
  `android/` — `db.py` (таблицы android_*), `net.py`
  (HTTP источников: только https и глобальные адреса; прокси — только для Play), `rustore.py`, `play.py` (клиент Google
  Play: обмен токена, details, delivery) и `pb.py` (protobuf без зависимостей), `appgallery.py` (updateCheck по пакету),
  `fdroid.py` (пакетный API, сборки по ABI), `fdroid_index.py` (основной и архивный каталоги, версии, SHA-256),
  `github.py` (стабильные выпуски с APK), `forge.py` (то же для codeberg.org и gitlab.com), `upstream.py`
  (репозиторий по ссылкам автора), `uploads.py` (докачка своего APK),
  `search.py` (поток состояний и результатов поиска), `discovery.py` (публичный поиск Play),
  `apkpure.py` (app_version, protobuf), `links.py` (страница магазина →
  источник и пакет), `sources.py`, `fetch.py` (конвейер, задания, сверка подписи с RuStore), `pin.py` (PIN публичной
  полки, перебор, cookie гостя); гостевая страница `/p` — в `web/android.py`.
- `ipatool/` — `UPSTREAM` и `patches/*.patch` форка ipatool-cpp; `auth/` — клиент входа `bin/ipatool-auth`
  (закреплённый Go-ipatool в `auth/UPSTREAM` и адаптер; ему `auth login --password-stdin` передаёт патч 11).
  Правка и обновление обоих — `ipatool/README.md`, устройство входа — `ipatool/auth/README.md`.
- `deploy/` — юниты systemd, образец vhost Apache и `appshelf.env`, `deploy.sh` (git archive HEAD → сервер),
  `install.sh` (установка на сервере от root: отказ во время ночной проверки, автооткат, если `/healthz` не ответил),
  `build-ipatool.sh` (сборка `bin/ipatool` и `bin/ipatool-auth` → сервер) и его шаг в Docker `build-ipatool-docker.sh`.
- Сервер: код `/var/_sh/appshelf`, данные `/var/lib/appshelf`, секреты `/etc/appshelf`;
  архив IPA — `APPSHELF_PUB` (сетевая шара, CIFS). База и `tmp/` — только локально: SQLite на CIFS портится,
  а `os.replace` из `tmp/` в архив — EXDEV.
- Боевые значения (хост, домен, путь архива, мониторинг, откат) — не в репозитории: `.env` (не в git,
  образец `.env.example`) и вики проекта.

## Команды
- Тесты (Windows): `.venv/Scripts/python -m pytest -q`; живые на сервере: `.venv/Scripts/python -m pytest -q -m integration`.
- Только ipatool и Google Play по SSH: `.venv/Scripts/python -m pytest -q tests/test_live.py tests/test_android_play_live.py -m integration`.
  Для явно заданного `APPSHELF_SSH_KEY` нужен доступный файл. Переменные окружения имеют приоритет над `.env`.
- Офлайн-контракт записи учётки ipatool (Linux/WSL, g++, исходники с применёнными патчами):
  `g++ -std=c++20 -pthread -I<patched-upstream> ipatool/tests/account_contract.cpp -o <task-dir>/account-contract`,
  затем `timeout 30 <task-dir>/account-contract <task-dir>/account-data`; полный — также шаг `build-ipatool-docker.sh`.
  На Windows: `zig c++ -std=c++20 -I <patched-upstream> ipatool/tests/account_contract.cpp -o <task-dir>/account-contract.exe`,
  затем `.venv/Scripts/python -c "import subprocess; subprocess.run([r'<task-dir>/account-contract.exe', r'<task-dir>/account-data'], check=True, timeout=30)"`.
- Проверка браузерного ввода 4PDA (Windows, локальный Chromium и extra `fourpda`, без внешней сети):
  `.venv/Scripts/python -m pytest -q tests/test_fourpda.py -m integration`.
- Реальные криптографические проверки APK и каталогов F-Droid (Windows, JDK и apksigner, без внешней сети):
  `.venv/Scripts/python -m pytest -q tests/test_apk_verification.py tests/test_fdroid_verification.py -m integration`.
- Локальная проверка среды перед интеграционными наборами:
  `.venv/Scripts/python tests/integration_preflight.py [--apksigner <путь к apksigner.jar>]`.
  Для pytest задайте `APPSHELF_APKSIGNER` тем же путём. Для отдельной JDK добавьте её `bin` в PATH только текущего процесса.
- Геометрия, диалоги, клавиатура и контраст (Windows, локальный Chromium, без внешней сети):
  `.venv/Scripts/python -m pytest -q tests/test_web_browser.py -m integration`.
- Докачка, пауза и фоновая отправка APK (Windows, Chromium и локальный HTTP-сервер, без внешней сети):
  `.venv/Scripts/python -m pytest -q tests/test_upload_browser.py -m integration`.
- Откат установки юнитов и публикация комплекта ipatool (локальные подмены Git Bash, без сервера):
  `.venv/Scripts/python -m pytest -q tests/test_deploy.py -m integration`.
- Выкладка: `bash deploy/deploy.sh` (куда — `.env`). Сборка ipatool — после выкладки, тоже со своей машины:
  `bash deploy/build-ipatool.sh` (Docker на сервере нет — сборка на хосте `APPSHELF_BUILD_SSH` из `.env`).
- Запасная ссылка входа: `appshelf login-link --email <Apple ID>`, новый токен полки: `appshelf rotate-token --email
  <Apple ID>` (Android-полки участника — `--email <Apple ID> --android` или `--user-id <№> --android`, публичной —
  `--public`; при сбое — повторить ту же команду), проверка
  целостности: `appshelf check [--deep]` (только чтение), снимок базы: `appshelf backup --out <каталог>` (ночной —
  `appshelf-backup.timer`) — на сервере, от `appshelf`, с `appshelf.env`; от root CLI откажется.

## Правила
- Докачка APK: `android/uploads.py`, `web/uploads.py`, `apk_transfers.js`; части по 1 МиБ, два потока,
  авторизация и явный `person` на каждом запросе, SHA-256 частей и штатный apksigner после сборки.
  Файлы и квитанции — `data_dir/uploads/` и `android_uploads`, срок 7 дней без новых частей, без единой части —
  час (затихшая на час держит в резерве только полученное). Резерв — 2 ГБ на сервер плюс место для сборки одного
  APK, участнику — до 1 ГБ и не больше 2 незавершённых; продолжение без места — 507. Квоты учётные: создание,
  каждая часть и сборка ещё сверяют свободное место `data_dir` с остатком файла и сборкой плюс `jobs.RESERVE`
  (`Uploads.room`, 507). Запасная форма без JS — одна на участника за раз (429). До разбора multipart
  сверяем Content-Length и резерв на фактических томах временного файла и копии в `tmp/web` (`web/app.py`).
  На общем томе учитываем место для обоих файлов. Список и отмена — на
  «Добавить» (владелец — всех). Это вне `tmp/web`: recover не должен удалять докачку.
  Service worker не кэширует страницы; файл в IndexedDB удаляется после передачи или отмены. Android может
  остановить браузер: поддерживается продолжение при возвращении, постоянная работа в фоне не гарантируется.
- 4PDA: `android/fourpda.py`, `fourpda_login.py`, `web/fourpda.py`; только личная Android-полка. Исключение
  (решение 2026-11-10): владелец копирует приложение 4PDA со своей полки на публичную — копия без обращений к 4PDA,
  «Повторить» и проверки у неё нет, новые версии — тем же копированием («Сравнить и добавить версии»).
  Сессии — `ipatool_home/fourpda/<user_id>.json` (0600), не БД/логи/задания. Вход и капчу проходит человек;
  окно изолировано, живёт 10 минут, требует Chromium + Xvfb и extra `fourpda` ([настройка](docs/guide.ru.md#личный-аккаунт-4pda)).
  Cloudflare может зациклить проверку в Playwright; новый вход через окно не считается подтверждённым.
  Запасной путь — импорт JSON из своего браузера (вставка или файл), только после проверки с сервера.
  Темы входят в общий SSE-поиск: `user_id` берётся из текущего участника, для публичной полки — None.
  Из результата открывается выбор APK; gateway отдаёт HTML с dlsess либо сразу APK через редирект.
  Выбранное вложение закреплено; новую версию выбирает участник. Ссылки dlsess не сохраняются.
- Репозиторий публикуется на GitHub: внутренних имён, адресов, путей, почты и учётных данных в git нет нигде
  (код, тесты, документы, сообщения коммитов). Публикация — только `/github-push`.
- Пароль Apple ID — только stdin ipatool и память appshelf-web (≤ 10 мин); не в файлы, логи, `jobs.error`, argv.
- ipatool запускать только от `appshelf` с `HOME=/etc/appshelf/accounts/<id>` (и `IPATOOL_DEVICE_MAC` из
  `accounts.device_mac`, если не пуст): HOME выбирает учётку Apple ID (путь в ключ не входит), ключ — от
  machine-id, а у root ещё и от product_uuid: файл, сохранённый root'ом, служба не расшифрует. Вход — только с
  `--password-stdin` (иначе прежний C++-вход, его Apple отклоняет): его выполняет `bin/ipatool-auth`, состояние
  устройства — `HOME/.ipatool/adi-state`. Кэш библиотек входа — `bin/ipatool-auth-cache`, root (appshelf только
  читает: helper сверяет SHA-256 и загружает библиотеку раздельно); готовит его `build-ipatool.sh` (`--prepare`).
- appshelf-web — строго один процесс uvicorn: незавершённые входы, счётчики лимитов и обработчик заданий живут в его памяти.
- Cookie с состоянием — только через `WebCtx.cookie` / `set_cookie` / `delete_cookie`: на https имена из
  `HOST_COOKIES` получают префикс `__Host-`, старые имена читаются до 2028-01-01 (`web/common.py`).
- PUB_TOKEN — только в `/etc/appshelf/appshelf.env` и имени каталога Apple ID, перенесённого из первой версии;
  каталоги остальных Apple ID — свои случайные токены (`accounts.shelf`); не в git, конфиге Apache, выводе команд.
- Вход в панель — Apple ID (пароля страниц нет); новый Apple ID — только по приглашению или из «Добавить» уже
  вошедшего участника. `APPSHELF_OWNER` и адреса участников — только в `/etc/appshelf/appshelf.env` и базе, не в git.
- Вход добавляет участника к вошедшим в браузере, а не заменяет их (cookie — список записей, по одной на
  участника). Каждый Apple ID — отдельный участник: общий — тоже, новый из «Добавить» — тоже (решение 2026-10-13).
  К чужому участнику Apple ID не привязывать и не переносить, иначе вход им откроет и личные полки. Новый
  Google-аккаунт — тоже всегда новый участник; к другому участнику он переходит только через «Связать»: оба вошли в
  этом браузере, хотя бы у одного нет Apple ID, остаётся участник с Apple ID (`people.link_roles`) — Apple ID не
  переходит никогда (`jobs.link_users` → `LinkRefused`).
- `GOOGLE_CLIENT_SECRET` — только в `/etc/appshelf/appshelf.env`: не в git, журнале, ответах, cookie, тексте ошибок.
  Ключ Google-аккаунта — `sub`; адрес и имя — только для показа и писем.
- Мастер-токен Google Play (AAS) — только файлом `/etc/appshelf/google/<id>/aas` (`appshelf`, 0600, каталог 0700),
  токен Play — в памяти процесса, `oauth_token` — только в обработке формы подключения: не в базе, журнале,
  `jobs.error`, argv, тексте ошибок и страниц. Удаление Google-аккаунта и «Отключить Google Play» удаляют каталог.
- Прокси — `APPSHELF_PROXIES` в `/etc/appshelf/appshelf.env` (`имя=url`, пароль — только там; у аккаунта — имя),
  только для запросов к Google Play; источник «ссылка» — всегда напрямую с проверкой адреса.
- Купленное в Google Play — только на Android-полку участника, чей аккаунт купил: проверка — на сервере
  (`fetch._own_shelf`), до доставки; на публичную и чужую — отказ.
- Каталог кода на сервере получает групповые права по расписанию — данные и секреты там не держать. Код, `.venv`
  и `bin/` — root (`deploy/install.sh`): appshelf только читает и исполняет, иначе его код стал бы root при выкладке.
- Патчи форка — LF (`*.patch -text`); правка — в `.work/ipatool-src` и перегенерация (`ipatool/README.md`).
- Сеть к источникам APK — только через `android/net.py`: адрес проверяется перед каждым запросом и после каждого
  редиректа, проверка сертификата не отключается (доп. корни НУЦ — файл `APPSHELF_SOURCES_CA`).
- Публикация APK требует успешного AOSP `apksigner verify`; одного извлечённого сертификата недостаточно.
  Каталог F-Droid проверяется Java JarFile с закреплённым сертификатом, кэш — только локально в `data_dir/cache/fdroid`.
- Android-полка — у участника (`android_shelves.user_id`); удаление участника удаляет и её (`jobs._remove`).
- Публичная Android-полка — одна (`user_id IS NULL`), менять её — только владельцу (проверка на сервере).
- PIN публичной полки — только соль и хэш в `state`; сам PIN не в git, базе, журнале, `jobs.error`, письмах. Адрес
  гостя для счётчиков перебора — последний элемент `X-Forwarded-For` (его дописывает Apache), не первый.
