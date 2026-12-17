# AppShelf

AppShelf устанавливает IPA из покупок Apple ID через Safari (OTA) и хранит APK на личных и публичной полках Android.
Пакет [appshelf](appshelf/) содержит [веб-приложение FastAPI](appshelf/web/app.py) и [CLI](appshelf/cli.py).

## Запуск и проверка

- [Окружение Windows](README.ru.md#разработка) — Python ≥ 3.11, `python -m venv .venv`, затем `.venv\Scripts\python -m pip install -e ".[test]"`. Справка — `.venv\Scripts\python -m appshelf --help`.
- Быстрый набор из корня — `.venv\Scripts\python -m pytest -q` (до 60 с). См. [команды для модуля и полного прогона](CLAUDE.md#команды). В `integration` есть сеть и SSH. [Выбирай локальные наборы по файлам](docs/testing.md#локальные-наборы).
- Перед сдачей проверь `git diff --check`, быстрый набор и затронутые сценарии. Укажи пропуски и непроверенные условия. Отдельного линтера нет. [CI](.github/workflows/tests.yml) проверяет Linux и подписи.
- На сервере службы работают от `appshelf` с `/etc/appshelf/appshelf.env` в `/var/_sh/appshelf`. [Веб](deploy/appshelf-web.service) — `.venv/bin/uvicorn --factory appshelf.web.app:main --uds /run/appshelf/web.sock --workers 1 --log-level warning`.
- Только один процесс Uvicorn. В памяти живут входы, лимиты и обработчик заданий. [Ночная проверка](deploy/appshelf-nightly.service) — `.venv/bin/python -m appshelf nightly`. Она меняет полки и может отправлять письма.
- Из Git Bash `bash deploy/deploy.sh` [выкладывает](docs/guide.ru.md#выкладка-и-сборка) закоммиченный `HEAD`. [Сборка](docs/guide.ru.md#сборка-ipatool) `bash deploy/build-ipatool.sh` использует выложенные исходники и переключает серверный `bin/current`.

## Доступ и данные

- Вход добавляет участника к уже вошедшим. Первый вход владельца — по `APPSHELF_OWNER`. Новые Apple ID (включая общий) и Google-аккаунты — только по приглашению владельца или из «Добавить» вошедшего участника, всегда отдельным участником.
- Apple ID никогда не переносить. Google-аккаунты переходят только через «Связать». Оба участника вошли в этом браузере, хотя бы у одного нет Apple ID, участник с Apple ID остаётся.
- Личная Android-полка принадлежит участнику и удаляется вместе с ним. Единственную публичную (`user_id IS NULL`) меняет только владелец. Проверяй права на сервере. Купленное в Play доступно только на личной полке покупателя.
- Гостям доступна страница `/p` по PIN. Храни в `state` только соль и хэш. Ссылки на файлы работают без PIN. Адрес для лимитов — последний элемент `X-Forwarded-For` от Apache.
- [4PDA](docs/development.md#4pda) — только личная полка. Владелец может копировать принятые APK со своей полки на публичную без обращения к форуму.
- Для действий над выбранной полкой передавай `account` или `person` через `post_url`. Сохраняй подтверждения и проверку снимков. Cookie состояния — через [WebCtx](appshelf/web/common.py) (`__Host-` на HTTPS).
- Пароль Apple ID живёт в памяти веб-процесса ≤ 10 минут. Пароль и код 2FA передавай ipatool только через stdin (`--password-stdin`, `--auth-code-stdin`). Для каждого Apple ID нужны свои `HOME=/etc/appshelf/accounts/<id>`, блокировка и `IPATOOL_DEVICE_MAC` из `accounts.device_mac`, если задан.
- Храни `GOOGLE_CLIENT_SECRET` только в `/etc/appshelf/appshelf.env`, мастер-токен Play — в `/etc/appshelf/google/<id>/aas` (0600), `oauth_token` — только в обработчике формы. Не выводи секреты в argv, ошибки, логи и `jobs.error`.
- Запросы к источникам APK — только через [android/net.py](appshelf/android/net.py). Проверяй HTTPS и глобальный адрес на каждом переходе. `APPSHELF_PROXIES` — только для Play. До публикации APK обязателен успешный `apksigner verify`.
- Код, `.venv`, `bin/` и кэш входа принадлежат root. CLI и ipatool запускай от `appshelf`. База и `tmp/` остаются локальными даже при архиве на CIFS.

## Работа с репозиторием

- Репозиторий публичный. В коде, тестах, снимках, документах и сообщениях коммитов запрещены внутренние имена, адреса, пути, почта и учётные данные. `PUB_TOKEN` не печатать, не коммитить и не помещать в Apache.
- Значения для конкретной установки смотри в локальном `.env` ([шаблон](.env.example)) и закрытой вики. Серверные настройки описаны в [appshelf.env.example](deploy/appshelf.env.example). Журналы, локальные планы и `.work/` остаются вне Git.
- Push, публикация на GitHub, выкладка и серверная сборка — только в пределах запроса. Для удаления данных, простоя, force-push и смены видимости нужно явное согласие. На GitHub — только через `/github-push`. [Проверки и хук](docs/testing.md#перед-публикацией).
- При изменении описания или эксплуатации синхронно правь пары [README](README.md) / [RU](README.ru.md) и [руководство](docs/guide.md) / [RU](docs/guide.ru.md). [Скриншоты](docs/screenshots/README.md#повторить-съёмку) создавай только на демонстрационных данных.

## Что читать перед изменениями

- [Карта кода](docs/development.md) — перед изменением данных, входа, источников или [докачки APK](docs/development.md#докачка-apk). [История решений](docs/development.md#история-решений) поясняет отличия от первых спецификаций.
- [Правка патчей](ipatool/README.md#правка-патчей) — работай в `.work/ipatool-src` и перегенерируй `ipatool/patches/*.patch` с LF. [Адаптер входа](ipatool/auth/README.md) — перед изменением Apple-аутентификации или скачивания.
- [Операции на сервере](docs/development.md#операции-на-сервере) — перед выдачей ссылки входа, сменой токена или восстановлением. [Проверка и откат](docs/guide.ru.md#проверка-и-откат) — перед миграцией или возвратом версии.
