# Проверки AppShelf

Запускай команды из корня репозитория в Windows. Для [быстрого набора](../README.ru.md#разработка) нужен Python ≥ 3.11 с `.[test]`. [Выбор модуля и полный прогон](../CLAUDE.md#команды) описаны отдельно. [Настройки pytest](../pyproject.toml) исключают `integration` и `manual` по умолчанию, распределяют файлы между шестью процессами и задают таймаут 30 с. Некоторые интеграционные тесты явно задают больший таймаут.

При исправлении сначала воспроизведи сбой. Проверь затронутый модуль и быстрый набор. Для времени и внешних зависимостей используй подмены из [helpers.py](../tests/helpers.py) и [conftest.py](../tests/conftest.py). Если быстрый набор вышел за 60 с, повтори замер с `--durations=10`. Перед изменением маркеров сравни выборки `--collect-only` для обычного запуска и `-m integration`.

## Временные файлы в Windows

При запуске pytest и `native\build.py` рабочим каталогом для `TEMP`, `TMP` и `TMPDIR` служит `.work\.tmp`
в корне проекта. Настройки действуют в процессе и его потомках, включая Chromium и компоновщик.
Pytest создаёт отдельные каталоги прогонов и процессов xdist. Не задавай общий `--basetemp` для
параллельных запусков, поскольку pytest очищает его перед использованием.

Чтобы отдельные команды Cargo, pip и Zig использовали тот же диск, выполни в PowerShell из корня проекта

```powershell
$tmp = [System.IO.Directory]::CreateDirectory((Join-Path $PWD '.work\.tmp')).FullName
$env:TMPDIR = $env:TEMP = $env:TMP = $tmp
```

Артефакты Rust по умолчанию остаются в `native\target`. Каталоги кэшей Cargo и pip можно задать
отдельно через `CARGO_HOME` и `PIP_CACHE_DIR`.

## Rust

Для разработки достаточно актуального стабильного Rust с Cargo, компоновщика и виртуального окружения из README.
На Windows подходит MSVC с Build Tools или GNU. В Linux для `cargo test` нужна также библиотека разработки
Python. Соберите расширение под той ОС и архитектурой, на которой будет работать процесс.

```powershell
cargo fmt --manifest-path native\Cargo.toml --check
cargo clippy --locked --manifest-path native\Cargo.toml --all-targets -- -D warnings
cargo test --locked --manifest-path native\Cargo.toml --no-run
.venv\Scripts\python -c "import subprocess; subprocess.run(['cargo', 'test', '--locked', '--manifest-path', 'native/Cargo.toml'], timeout=30, check=True)"
.venv\Scripts\python native\build.py
$env:APPSHELF_ENGINE = "rust"
.venv\Scripts\python -m pytest -q
.venv\Scripts\python -m pytest -q -m "integration and not live"
$env:APPSHELF_ENGINE = "python"
.venv\Scripts\python -m pytest -q
Remove-Item Env:APPSHELF_ENGINE
```

Для тестов Cargo на Windows выберите нужный интерпретатор через `PYO3_PYTHON` и добавьте каталог его
`python3.dll` в PATH текущего процесса. Для быстрой отладки доступна сборка `native/build.py --debug`.
В рабочей копии после изменения исходников Rust нужна новая сборка. Сборщик сверяет отпечаток исходников
и наличие функций, вызываемых адаптерами. Перед заменой библиотеки на Windows закройте использующие её процессы.
В CI быстрые тесты проходят в каждом режиме. Файлы `tests/test_rust_*.py` дополнительно проверяют совместимость
при переключении между реализациями.

## Локальные наборы

Эти команды работают без внешней сети. Запускай соответствующие строки после изменения интерфейса, обработки файлов или установки. Метка `browser` выбирает локальные сценарии Chrome, `live` — внешние запросы и SSH.
Команда `.venv/Scripts/python -m pytest -q -m "integration and not live"` выполняет локальные наборы.
Отдельный `-m integration` без списка файлов включает также [живые проверки](#внешние-сервисы).

Для диагностики таймаутов Chromium запускай браузерные файлы последовательно без xdist

```powershell
.venv\Scripts\python -m pytest -q -n 0 -m browser --durations=10
```

В Windows каждая проверка Git Bash запускается отдельно. Лимит в 20 с оставляет время завершить
дочерние процессы до таймаута pytest. Проверки сроков перезапуска службы используют свои значения.

| Что менялось | Команда |
| --- | --- |
| Геометрия страниц, диалоги, клавиатура и контраст | `.venv/Scripts/python -m pytest -q tests/test_web_browser.py -m integration` |
| Докачка, пауза и фоновая отправка APK через локальный HTTP-сервер | `.venv/Scripts/python -m pytest -q tests/test_upload_browser.py -m integration` |
| Браузерный ввод 4PDA | `.venv/Scripts/python -m pytest -q tests/test_fourpda.py -m integration` |
| Подпись APK и каталог F-Droid с настоящими apksigner и JDK | `.venv/Scripts/python -m pytest -q tests/test_apk_verification.py tests/test_fdroid_verification.py -m integration` |
| Установка и откат юнитов, переключение выпуска ipatool с локальными подменами в Git Bash | `.venv/Scripts/python -m pytest -q tests/test_deploy.py -m integration` |
| Восстановление при изменении архива, полный цикл шифрования при наличии `age` и `age-keygen` | `.venv/Scripts/python -m pytest -q tests/test_integrity.py -m integration` |
| Копирование и дополнение публичной истории APK | `.venv/Scripts/python -m pytest -q tests/test_web_android_public.py -m integration` |

[Проверка среды](../tests/integration_preflight.py) запускает локальный браузер, проверяет инструменты подписей и доступность указанных в настройках файлов. Она не устанавливает SSH-соединение.

```powershell
.venv\Scripts\python -m pip install -e ".[test,fourpda]"
.venv\Scripts\python tests/integration_preflight.py
```

- Для браузерных наборов нужен установленный Chrome или Chromium. При необходимости задай `APPSHELF_FOURPDA_BROWSER`. Для [снимков интерфейса](screenshots/README.md#повторить-съёмку) используй [capture_screenshots.py](../tools/capture_screenshots.py). Источник иконки — [web/pwa.py](../appshelf/web/pwa.py).
- Для отдельной JDK добавь её `bin` в `PATH` текущего процесса. Для apksigner вне `PATH` задай абсолютный путь к `apksigner.jar` или программе в `APPSHELF_APKSIGNER`. Проверка среды и pytest читают [локальный `.env`](../.env.example). Переменная процесса имеет приоритет, а `--apksigner` переопределяет путь для одного запуска проверки среды. Сверяй результаты с [описанием подписанных фикстур](../tests/data/apk-signatures/README.md).
- При изменении разбора сверяй формат обезличенных ответов с README нужного источника — [Play](../tests/data/play/README.md), [AppGallery](../tests/data/appgallery/README.md), [F-Droid](../tests/data/fdroid/README.md), [APKPure](../tests/data/apkpure/README.md), [Codeberg](../tests/data/codeberg/README.md), [GitLab](../tests/data/gitlab/README.md).

## Внешние сервисы

Проверь, к каким системам обратится выбранный тест. В [живых тестах](../tests/test_live.py) переменные процесса имеют приоритет над локальным `.env` ([образец](../.env.example)). Для заданного `APPSHELF_SSH_KEY` нужен доступный для чтения файл.

| Цель | Команда |
| --- | --- |
| ipatool и Google Play на сервере по SSH | `.venv/Scripts/python -m pytest -q tests/test_live.py tests/test_android_play_live.py -m integration` |
| RuStore, AppGallery, F-Droid и APKPure с машины разработчика | `.venv/Scripts/python -m pytest -q tests/test_apk_live.py tests/test_android_stores_live.py -m integration` |

Для серверных тестов задай `APPSHELF_SSH`. Проверки учётки и покупок ipatool требуют входа Apple ID № 1.
[Тест Play](../tests/test_android_play_live.py) использует `APPSHELF_PLAY_TEST_GID` подключённого Google-аккаунта и проверяет сведения о бесплатном пакете.
[RuStore](../tests/test_apk_live.py) скачивает настоящий APK и требует доверенных корней `APPSHELF_SOURCES_CA`.
Для RuStore и [проверки AppGallery](../tests/test_android_stores_live.py) важен российский адрес выхода.
Пропущенный тест не подтверждает работу интеграции.

## Контракты ipatool

До проверки записи учётки подготовь [исходники с применёнными патчами](../ipatool/README.md#правка-патчей).
Если рабочая копия находится в другом каталоге, замени путь после `-I`.
[Тест](../ipatool/tests/account_contract.cpp) работает без Apple и записывает временную учётку в отдельный каталог.

На Linux и в WSL собери тест с g++ и запусти его с таймаутом 30 с.

```bash
task=$(mktemp -d) &&
g++ -std=c++20 -pthread -I.work/ipatool-src ipatool/tests/account_contract.cpp -o "$task/account-contract" &&
timeout 30 "$task/account-contract" "$task/account-data"
```

На Windows используй Zig и ограничь время выполнения через Python.

```powershell
$task = .venv\Scripts\python -c "import tempfile; print(tempfile.mkdtemp())"
zig c++ -std=c++20 -I .work\ipatool-src ipatool\tests\account_contract.cpp -o "$task\account-contract.exe"
.venv\Scripts\python -c "import subprocess, sys; subprocess.run(sys.argv[1:], check=True, timeout=30)" "$task\account-contract.exe" "$task\account-data"
```

[Шаг сборки в Docker](../deploy/build-ipatool-docker.sh) дополнительно выполняет `bag_contract.cpp`, `commerce_contract.cpp`, проверку импорта учётки и `go test -timeout 30s ./cmd/appshelf-auth` в подготовленном клоне. `gofmt` применяется к копии адаптера. После изменения клиента см. [проверки с новой сессией](../ipatool/README.md#обновление-клиента-входа-authupstream). Штатная сборка с машины разработчика меняет выпуск на сервере.

## Перед публикацией

- `git diff --check` проверяет рабочие изменения, `git diff --cached --check` — подготовленные к коммиту. Проверь также новые файлы и парность переводов. Отдельная команда линтера в проекте не настроена.
- [GitHub Actions](../.github/workflows/tests.yml) на push и pull request выполняет `pytest -q` под Linux, включая POSIX-проверки блокировок, групп процессов и прав. В CI также входят установка, восстановление и публичная история. Задание `verifiers` проверяет подписи и age в Debian trixie, `browser` запускает Chrome. При изменении ipatool или его скрипта сборки отдельный процесс проверяет Go и C++ в Docker.
- При публикации на GitHub действуют [правила репозитория](../AGENTS.md#работа-с-репозиторием). Публикация учитывает локальные `.sanitize-patterns` и `.github-push-deny`.
- Найди локальный хук командой `git rev-parse --git-path hooks/pre-push`. В этой копии `.git/hooks/pre-push` отклоняет отправку в GitHub тегов `pre-public-*` с историей до обезличивания. Хук не входит в Git и не проверяет содержимое остальных ссылок. Не отправляй эти теги в том числе через `--tags` или `--mirror`.
