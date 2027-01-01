#!/bin/bash
# Установка выкладки на сервере — её запускает deploy/deploy.sh: sudo bash /var/_sh/appshelf/.incoming/deploy/install.sh <группа>.
# Код, .venv и bin/ — root, группе кода — только чтение: appshelf их читает и исполняет, но не правит. Иначе любое
# выполнение кода от appshelf (Pillow на иконке из IPA, ipatool) стало бы root при ближайшей выкладке или сборке.
set -euo pipefail
export LC_NUMERIC=C
export LC_COLLATE=C  # глобы — побайтно, как sorted() в integrity.builds: отпечаток сборки не зависит от локали
shopt -s nullglob  # без патчей отпечаток содержит только UPSTREAM
R=/var/_sh/appshelf
NEW="$R/.incoming"
OLD="$R/.previous"
GROUP="${1:-root}"
ENV_FILE=/etc/appshelf/appshelf.env
PARTS=(pyproject.toml setup.py appshelf deploy ipatool)

# spec 2026-10-08 §6: без Apple ID владельца новый код не стартует (MigrationError) — не ставим его вовсе
env_value() {
  local line value=''
  while IFS= read -r line || [ -n "$line" ]; do
    line="${line%$'\r'}"
    if [[ "$line" =~ ^[[:space:]]*$1=(.*)$ ]]; then
      value="${BASH_REMATCH[1]}"
      value="${value#"${value%%[![:space:]]*}"}"
      value="${value%"${value##*[![:space:]]}"}"
      case "$value" in
        \"*\") value="${value:1:${#value}-2}";;
        \'*\') value="${value:1:${#value}-2}";;
      esac
    fi
  done < "$2"
  printf '%s' "$value"
}
if [[ ! "$(env_value APPSHELF_OWNER "$ENV_FILE")" =~ [^[:space:]] ]]; then
  echo "ОШИБКА: в $ENV_FILE нет APPSHELF_OWNER=<Apple ID владельца>" >&2
  exit 1
fi
# пустая точка монтирования — тоже каталог: при несмонтированной шаре IPA и снимки базы легли бы на локальный диск.
# Сверка и с fstab: пока шара не смонтирована, mountpoint неверную настройку не видит.
check_archive_mounts() {
  local env_file="$1" fstab="$2" var dir plain encrypted recipients keep
  plain="$(env_value APPSHELF_BACKUP_DIR "$env_file")"
  encrypted="$(env_value APPSHELF_BACKUP_AGE_DIR "$env_file")"
  recipients="$(env_value APPSHELF_BACKUP_AGE_RECIPIENTS "$env_file")"
  keep="$(env_value APPSHELF_BACKUP_KEEP "$env_file")"
  if [[ "$plain" =~ [^[:space:]] && "$encrypted" =~ [^[:space:]] ]]; then
    echo "ОШИБКА: APPSHELF_BACKUP_DIR и APPSHELF_BACKUP_AGE_DIR несовместимы" >&2
    return 1
  fi
  if [[ ( "$encrypted" =~ [^[:space:]] && ! "$recipients" =~ [^[:space:]] ) ||
        ( "$recipients" =~ [^[:space:]] && ! "$encrypted" =~ [^[:space:]] ) ]]; then
    echo "ОШИБКА: APPSHELF_BACKUP_AGE_DIR и APPSHELF_BACKUP_AGE_RECIPIENTS задаются вместе" >&2
    return 1
  fi
  if [[ "$keep" =~ [^[:space:]] && ( ! "$keep" =~ ^[[:space:]]*[0-9]{1,9}[[:space:]]*$ || ! "$keep" =~ [1-9] ) ]]; then
    echo "ОШИБКА: APPSHELF_BACKUP_KEEP — положительное целое число до 9 цифр" >&2
    return 1
  fi
  for var in APPSHELF_PUB APPSHELF_BACKUP_DIR APPSHELF_BACKUP_AGE_DIR; do
    dir="$(env_value "$var" "$env_file")"
    if [[ "$dir" =~ [^[:space:]] ]] && { mountpoint -q "$dir" || [[ $'\n'$fstab$'\n' == *$'\n'"${dir%/}"$'\n'* ]]; }; then
      echo "ОШИБКА: $var=$dir — сама точка монтирования; нужен подкаталог внутри шары (docs/guide.ru.md, «Что и где»)" >&2
      return 1
    fi
  done
}
check_archive_mounts "$ENV_FILE" "$(findmnt -rn --fstab -o TARGET || true)"
if id -nG appshelf | tr ' ' '\n' | grep -qx "$GROUP"; then
  echo "ОШИБКА: appshelf входит в группу кода $GROUP — APPSHELF_CODE_GROUP в .env должна быть другой" >&2
  exit 1
fi
if sudo -u www-data test -r "$ENV_FILE"; then
  echo "ОШИБКА: www-data читает $ENV_FILE (PUB_TOKEN): убрать www-data из группы appshelf, /etc/appshelf — 0711" >&2
  exit 1
fi
# Собираем до остановки таймера и замены пакета. Каталог Cargo останется в .incoming.
build_engine() {
  local engine="${1:-auto}"
  case "${engine,,}" in
    python) return 0 ;;
    auto) if ! command -v cargo >/dev/null; then echo "AppShelf: Python (Cargo не установлен)"; return 0; fi ;;
    rust) ;;
    *) echo "APPSHELF_ENGINE: auto, rust или python" >&2; return 1 ;;
  esac
  "$R/.venv/bin/python" -I "$NEW/native/build.py"
}
build_engine "$(env_value APPSHELF_ENGINE "$ENV_FILE")"
# ночная проверка (до 4 ч) держит прежний код в памяти и догружает модули лениво: после pip и подмены — смесь версий.
# Таймер стоит до конца установки, чтобы 04:30 не наступило между проверкой и подменой; пропуск догонит Persistent=true.
nightly_timer=0
if systemctl is-active --quiet appshelf-nightly.timer; then
  nightly_timer=1
  systemctl stop appshelf-nightly.timer
fi
# CLI appshelf (login-link, check, backup) работает пакетом из site-packages, службы — кодом из $R. Пакет ставится до
# подмены кода; не удалась выкладка — при выходе он снова ставится из $R (после отката там прежний код).
package_pending=0
release_pending=0
units_pending=0
backup_timer_pending=0
reinstall_package() {  # из копии: в исходном каталоге pip оставляет build/ и appshelf.egg-info
  local src rc
  src="$(mktemp -d)" || return 1
  { [ ! -f "$R/setup.py" ] || cp "$R/setup.py" "$src/"; } &&
    cp -r "$R/pyproject.toml" "$R/appshelf" "$src/" &&
    "$R/.venv/bin/pip" install --quiet --root-user-action=ignore --no-deps --force-reinstall "$src"
  rc=$?
  rm -rf "$src"
  return "$rc"
}
on_exit() {
  local rc=$?
  if [ "${release_pending:-0}" = 1 ]; then
    restore_release || echo "ОШИБКА: откат завершился не полностью — прежние файлы в $OLD" >&2
  fi
  if [ "$package_pending" = 1 ] && [ -e "$R/pyproject.toml" ]; then
    reinstall_package || echo "ВНИМАНИЕ: пакет appshelf в .venv (CLI) не совпадает с кодом $R — поставить его заново" >&2
  fi
  if [ "$nightly_timer" = 1 ]; then
    if ! systemctl start appshelf-nightly.timer; then
      echo "ОШИБКА: не запустился appshelf-nightly.timer" >&2
      if [ "$rc" = 0 ]; then exit 2; fi
    fi
  fi
}
trap on_exit EXIT
# Type=oneshot: всё время работы служба в «activating», а is-active видит только active
nightly_rc=0
nightly_state="$(systemctl show -p LoadState -p ActiveState appshelf-nightly.service)" || nightly_rc=$?
nightly_load=''
nightly_active=''
while IFS='=' read -r property value; do
  case "$property" in
    LoadState) nightly_load="$value";;
    ActiveState) nightly_active="$value";;
  esac
done <<< "$nightly_state"
if [ "$nightly_load" = not-found ] && [ "$nightly_active" = inactive ]; then
  : # Первая установка. Состояние запрошено, юнита ещё нет.
elif [ "$nightly_rc" != 0 ] || [ "$nightly_load" != loaded ]; then
  echo "ОШИБКА: systemd не сообщил состояние appshelf-nightly.service" >&2
  exit 1
fi
case "$nightly_active" in
  active|activating|deactivating|reloading)
    echo "ОШИБКА: идёт ночная проверка — выложить после неё или прервать (прерванное доделает следующая ночь):" >&2
    echo "  sudo systemctl stop appshelf-nightly.service" >&2
    exit 1
    ;;
  inactive|failed) ;;
  *)
    echo "ОШИБКА: неизвестное состояние appshelf-nightly.service" >&2
    exit 1
    ;;
esac

chown -R root:"$GROUP" "$NEW"
chmod -R u=rwX,go=rX "$NEW"
# до 2026-10-09 каталогом кода владел appshelf: код, .venv, bin/, следы pip — всё теперь root
find "$R" -xdev -user appshelf -exec chown -h root:root {} +
for d in "$R/.venv" "$R/bin"; do
  if [ -e "$d" ]; then chmod -R go-w "$d"; fi
done
# Прежние выпуски остались с правами временного каталога (0711). Для подсчёта размера нужен обход.
if [ -d "$R/bin/releases" ] && [ ! -L "$R/bin/releases" ]; then
  find "$R/bin/releases" -mindepth 1 -maxdepth 1 -type d -name 'release.*' -user root -perm 0711 -exec chmod 0755 {} +
fi
# зависимости и пакет — до подмены кода: упади pip, работать останется прежний код
# AOSP APK verification and JDK JAR verification must be available before switching code.
if ! command -v apksigner >/dev/null || ! command -v javac >/dev/null; then
  apt-get update -qq
  DEBIAN_FRONTEND=noninteractive apt-get install -y --no-install-recommends apksigner default-jdk-headless
fi
package_pending=1
# Зависимости — свежие при каждой выкладке, как в CI (в pyproject только нижние границы): иначе исправления Pillow и
# python-multipart, разбирающих недоверенный ввод, до сервера не доходили бы. Откат кода их не откатывает.
"$R/.venv/bin/pip" install --quiet --root-user-action=ignore --upgrade --upgrade-strategy eager "${NEW}[fourpda]"
"$R/.venv/bin/pip" install --quiet --root-user-action=ignore --no-deps --force-reinstall "$NEW"
"$R/.venv/bin/python" -m compileall -q "$NEW/appshelf"   # __pycache__ appshelf сам не запишет
rm -rf "$OLD"
install -d -o root -g root -m 0700 "$OLD"
restore_previous() {
  for p in "${PARTS[@]}"; do
    if [ -e "$OLD/$p" ]; then
      rm -rf -- "${R:?}/${p:?}" && mv "$OLD/$p" "$R/$p" || return 1
    elif [ -n "${NEW:-}" ] && [ ! -e "$NEW/$p" ]; then
      rm -rf -- "${R:?}/${p:?}" || return 1  # этой части до выкладки не было
    fi
  done
}
UNIT_DIR=/etc/systemd/system
UNITS=(appshelf-web.service appshelf-nightly.service appshelf-nightly.timer appshelf-backup.service appshelf-backup.timer)
restore_release() {
  local u rc=0
  release_pending=0
  restore_previous || rc=1
  if [ "$backup_timer_pending" = 1 ] && [ "$backup_enabled" = 0 ]; then
    systemctl disable --quiet appshelf-backup.timer || rc=1
  fi
  if [ "$units_pending" = 1 ]; then
    for u in "${UNITS[@]}"; do
      if [ -e "$OLD/units/$u" ] || [ -L "$OLD/units/$u" ]; then
        cp -a --remove-destination "$OLD/units/$u" "$UNIT_DIR/$u" || rc=1
      else
        rm -f -- "$UNIT_DIR/$u" || rc=1
      fi
    done
    systemctl daemon-reload || rc=1
  fi
  if [ "$backup_timer_pending" = 1 ]; then
    if [ "$backup_enabled" = 1 ]; then systemctl enable --quiet appshelf-backup.timer || rc=1; fi
    systemctl "$backup_action" appshelf-backup.timer || rc=1
  fi
  return "$rc"
}
install_units() {
  local u
  for u in "${UNITS[@]}"; do
    install -m 0644 "$R/deploy/$u" "$UNIT_DIR/$u" || return 1
  done
  systemctl daemon-reload
}
mkdir "$OLD/units"
for u in "${UNITS[@]}"; do
  if [ -e "$UNIT_DIR/$u" ] || [ -L "$UNIT_DIR/$u" ]; then cp -a "$UNIT_DIR/$u" "$OLD/units/"; fi
done
# Сбой подмены или установки юнитов возвращает прежние файлы до переустановки CLI в on_exit.
release_pending=1
for p in "${PARTS[@]}"; do
  if [ -e "$R/$p" ]; then mv "$R/$p" "$OLD/"; fi
  mv "$NEW/$p" "$R/$p"
done
units_pending=1
install_units

configure_backup() {
  backup_enabled=0
  backup_action=stop
  if systemctl is-enabled --quiet appshelf-backup.timer; then backup_enabled=1; fi
  if systemctl is-active --quiet appshelf-backup.timer; then backup_action=start; fi
  backup_timer_pending=1
  if [[ "$(env_value APPSHELF_BACKUP_DIR "$ENV_FILE")" =~ [^[:space:]] ||
        "$(env_value APPSHELF_BACKUP_AGE_DIR "$ENV_FILE")" =~ [^[:space:]] ]]; then
    systemctl enable --quiet --now appshelf-backup.timer
  elif [ "$backup_enabled" = 1 ] || [ "$backup_action" = start ]; then
    systemctl disable --quiet --now appshelf-backup.timer
  fi
}
# spec 2026-10-08 §6: HOME ipatool на каждый Apple ID; 2026-10-28 §6.4: мастер-токены Google Play
install -d -o appshelf -g appshelf -m 0700 /etc/appshelf/accounts /etc/appshelf/google /etc/appshelf/fourpda /var/lib/appshelf/locks
install -d -o appshelf -g appshelf -m 0700 /var/lib/appshelf/tmp    # TMPDIR appshelf-web: загрузки APK
if [ -d /etc/appshelf/.ipatool ] && [ ! -e /etc/appshelf/accounts/1 ]; then
  systemctl stop appshelf-web       # учётка ipatool переезжает — служба её в это время не трогает
  install -d -o appshelf -g appshelf -m 0700 /etc/appshelf/accounts/1
  mv /etc/appshelf/.ipatool /etc/appshelf/accounts/1/.ipatool
fi
# остатки версии 1 (spec 2026-10-08 §6): хэш пароля страниц и общая блокировка ipatool
rm -f /var/lib/appshelf/web-auth /var/lib/appshelf/ipatool.lock

# bin/ipatool собран из выложенных UPSTREAM и патчей? Сборка — отдельно: Docker, минуты
IPATOOL_BIN="$R/bin"
if [ -L "$IPATOOL_BIN/current" ]; then IPATOOL_BIN="$(readlink -f "$IPATOOL_BIN/current")"; fi
want="$(cat "$R/ipatool/UPSTREAM" "$R"/ipatool/patches/*.patch | sha256sum | cut -d' ' -f1)"
if [ ! -f "$IPATOOL_BIN/ipatool" ] || [ ! -x "$IPATOOL_BIN/ipatool" ] ||
   [ "$want" != "$(cat "$IPATOOL_BIN/ipatool.src-sha256" 2>/dev/null || true)" ]; then
  echo "ВНИМАНИЕ: bin/ipatool собран не из выложенных ipatool/UPSTREAM и патчей — нужна пересборка:" >&2
  echo "  на своей машине: bash deploy/build-ipatool.sh" >&2
fi
want_auth="$(cat "$R/ipatool/auth/UPSTREAM" "$R"/ipatool/auth/*.go | sha256sum | cut -d' ' -f1)"
if [ ! -f "$IPATOOL_BIN/ipatool-auth" ] || [ ! -x "$IPATOOL_BIN/ipatool-auth" ] ||
   [ "$want_auth" != "$(cat "$IPATOOL_BIN/ipatool-auth.src-sha256" 2>/dev/null || true)" ]; then
  echo "ВНИМАНИЕ: native-клиент входа требует сборки: bash deploy/build-ipatool.sh" >&2
fi

restart_and_check() {
  local budget=10000000 deadline remaining limit
  deadline=$(( ${EPOCHREALTIME/[.,]/} + budget ))
  printf -v limit '%d.%06d' "$(( budget / 1000000 ))" "$(( budget % 1000000 ))"
  code=000
  # Синхронный restart ждёт ExecStartPost. До его завершения сокет может ещё принадлежать старому процессу.
  timeout --signal=KILL "$limit" systemctl restart appshelf-web || return 1
  while :; do
    remaining=$(( deadline - ${EPOCHREALTIME/[.,]/} ))
    (( remaining >= 1000 )) || return 1
    printf -v limit '%d.%06d' "$(( remaining / 1000000 ))" "$(( remaining % 1000000 ))"
    code=$(sudo -u www-data curl -s -o /dev/null -w "%{http_code}" --max-time "$limit" \
      --unix-socket /run/appshelf/web.sock http://localhost/healthz 2>/dev/null) || code=000
    if [ "$code" = 200 ] && (( ${EPOCHREALTIME/[.,]/} <= deadline )); then return 0; fi
    (( deadline - ${EPOCHREALTIME/[.,]/} > 500000 )) || return 1
    sleep 0.5
  done
}
if restart_and_check; then
  if configure_backup; then
    release_pending=0
    package_pending=0
    rm -rf "$OLD" "$NEW"
    if [ "$nightly_timer" = 1 ]; then
      nightly_timer=0
      if ! systemctl start appshelf-nightly.timer; then
        echo "ОШИБКА: веб-служба работает, appshelf-nightly.timer не запустился" >&2
        exit 2
      fi
    fi
    echo "OK: appshelf-web отвечает на /run/appshelf/web.sock"
    exit 0
  fi
  echo "ОШИБКА: не удалось настроить таймер снимка базы" >&2
else
  echo "ОШИБКА: appshelf-web не ответил 200 на /healthz за 10 с (от www-data, последний код $code)" >&2
fi
systemctl status appshelf-web --no-pager 2>&1 | tail -n 15 >&2 || true
journalctl -u appshelf-web -n 20 --no-pager >&2 || true
# При тайм-ауте клиент systemctl уже завершился, но его задание могло остаться в systemd.
# Остановить новый процесс до проверки схемы, чтобы он больше не мог изменить базу.
release_pending=0
if ! systemctl stop appshelf-web; then
  echo "ОШИБКА: остановить appshelf-web не удалось, прежний код в $OLD" >&2
  exit 1
fi
# Автооткат — только если база годится прежнему коду, по правилу store.connect: схема не новее его SCHEMA_VERSION
# или её переход записал в state schema_readable_by не новее (иначе прежний код не стартует: MigrationError).
DATA="$(env_value APPSHELF_DATA "$ENV_FILE")"
old_schema="$(sed -n 's/^SCHEMA_VERSION = \([0-9][0-9]*\)$/\1/p' "$OLD/appshelf/store.py" 2>/dev/null || true)"
for p in "${PARTS[@]}"; do
  # До появления расширения Rust у пакета не было setup.py.
  if [ "$p" != setup.py ] && [ ! -e "$OLD/$p" ]; then old_schema=''; break; fi
done
if [ -n "$old_schema" ] && sudo -u appshelf "$R/.venv/bin/python" -I - "${DATA:-/var/lib/appshelf}/appshelf.db" "$old_schema" <<'PY'
import sqlite3, sys
db = sqlite3.connect(f"file:{sys.argv[1]}?mode=ro", uri=True)
version = db.execute("PRAGMA user_version").fetchone()[0]
row = db.execute("SELECT value FROM state WHERE key='schema_readable_by'").fetchone()
sys.exit(0 if min(version, int(row[0]) if row else version) <= int(sys.argv[2]) else 1)
PY
then
  if ! restore_release; then
    echo "ОШИБКА: откат завершился не полностью — прежние файлы в $OLD" >&2
    exit 1
  fi
  systemctl reset-failed appshelf-web || true
  if restart_and_check; then
    echo "Возвращён прежний код: appshelf-web отвечает. Новая версия НЕ выложена — причина выше." >&2
  else
    echo "ОШИБКА: прежний код тоже не ответил на /healthz (последний код $code) — смотреть journalctl -u appshelf-web" >&2
  fi
  exit 1
fi
if [ -z "$old_schema" ]; then
  echo "Автооткат невозможен: предыдущего выпуска нет. Исправьте причину выше и повторите установку." >&2
else
  echo "Автооткат невозможен: предыдущий выпуск не прошёл проверку совместимости с базой." >&2
  echo "Сохраните $OLD и базу. Установите выпуск, совместимый с текущей схемой, или восстановите проверенный комплект." >&2
fi
exit 1
