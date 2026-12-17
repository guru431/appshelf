@AGENTS.md

## Команды

В Bash Claude Code на Windows запускай тесты из корня проекта через `.venv/Scripts/python` с прямыми слешами.

- Один модуль быстрого набора, например CLI — `.venv/Scripts/python -m pytest -q tests/test_cli.py`.
- Только интеграционные проверки — `.venv/Scripts/python -m pytest -q -m integration`.
- Полный автоматический прогон без ручных тестов — `.venv/Scripts/python -m pytest -q -m "not manual"`.

Две последние команды обращаются к внешним магазинам и используют SSH. Для работы без внешней сети выбери [локальный набор](docs/testing.md#локальные-наборы).
Если команда Claude Code `/github-push` недоступна, сообщи об этом и останови публикацию на GitHub.
