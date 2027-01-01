import hashlib
import os
import re
import shutil
import subprocess
from pathlib import Path

import pytest

DEPLOY = Path(__file__).resolve().parent.parent / "deploy"
SRC_HASH = 'cat "$R/ipatool/UPSTREAM" "$R"/ipatool/patches/*.patch | sha256sum | cut -d\' \' -f1'
BASH = "C:/Program Files/Git/usr/bin/bash.exe" if os.name == "nt" else shutil.which("bash")


@pytest.fixture(autouse=True)
def git_bash_path(monkeypatch):
    if os.name == "nt":
        # Run Bash directly, without Git's extra launcher, with its matching coreutils.
        monkeypatch.setenv("PATH", str(Path(BASH).parent), prepend=os.pathsep)


def run_bash(script, *args, env=None, strict=True, timeout=5):
    bash = [BASH, "-euo", "pipefail", "-c"] if strict else [BASH, "-c"]
    if os.name != "nt":
        return subprocess.run([*bash, script, *args], env=env, capture_output=True, text=True,
                              encoding="utf-8", timeout=timeout)

    # MSYS forks can take several seconds under load. A descendant can outlive its
    # parent and hold the capture pipes open even after Python kills the shell.
    import ctypes
    from ctypes.wintypes import HANDLE

    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.CreateJobObjectW.restype = HANDLE
    job = HANDLE(kernel.CreateJobObjectW(None, None))
    if not job:
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        # Keep bash in a builtin until it belongs to the job, before the first fork.
        command = [*bash, "read -r || exit 1\n" + script, *args]
        with subprocess.Popen(command, env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                              stderr=subprocess.PIPE, text=True, encoding="utf-8") as process:
            if not kernel.AssignProcessToJobObject(job, HANDLE(process._handle)):
                error = ctypes.WinError(ctypes.get_last_error())
                process.kill()
                raise error
            try:
                stdout, stderr = process.communicate("\n", timeout=20)
            except subprocess.TimeoutExpired:
                kernel.TerminateJobObject(job, 1)
                raise
            return subprocess.CompletedProcess(command, process.returncode, stdout, stderr)
    finally:
        kernel.CloseHandle(job)


def test_live_checks_refuse_missing_explicit_key_before_ssh(tmp_path, monkeypatch):
    import test_live

    key = tmp_path / "test-key"
    monkeypatch.setattr(test_live, "ENV", {"APPSHELF_SSH": "deploy@example.test", "APPSHELF_SSH_KEY": str(key)})
    calls = []
    monkeypatch.setattr(subprocess, "run", lambda args, **kw: calls.append(args))
    with pytest.raises(pytest.fail.Exception, match="APPSHELF_SSH_KEY"):
        test_live.remote("true")
    assert not calls
    key.touch()
    test_live.remote("true")
    assert calls[0][-6:] == ["-i", str(key), "-o", "IdentitiesOnly=yes", "deploy@example.test", "true"]


def test_only_committed_head_is_deployed():
    # рабочее дерево уезжало с неотслеживаемыми файлами, а tar поверх не удалял убранные из репозитория
    text = (DEPLOY / "deploy.sh").read_text(encoding="utf-8")
    assert text.index("status --porcelain") < text.index('git -C "$D" archive --format=tar.gz HEAD')


def test_code_group_reaches_server_as_one_shell_word():
    # значение из .env вставлялось в удалённую команду между кавычками как есть: $(…) или " в нём исполнил бы сервер;
    # printf %q давал $'…', а его разбирает только bash — не любая оболочка входа на сервере
    text = (DEPLOY / "deploy.sh").read_text(encoding="utf-8")
    check = text.index('[[ ! "$GROUP" =~ ^[A-Za-z_][A-Za-z0-9._-]*$ ]]')
    assert check < text.index('git -C "$D" archive --format=tar.gz HEAD') and "%q" not in text
    assert 'install.sh" "$1"' in text and """bash '"$GROUP" || {""" in text


@pytest.mark.integration
@pytest.mark.skipif(not BASH, reason="deployment scripts require Bash")
def test_failed_health_rolls_back_even_when_diagnostics_fail(tmp_path):
    text = (DEPLOY / "install.sh").read_text(encoding="utf-8")
    previous = tmp_path / "previous"
    (previous / "appshelf").mkdir(parents=True)
    (previous / "appshelf" / "store.py").write_text("SCHEMA_VERSION = 11\n", encoding="utf-8")
    (previous / "pyproject.toml").touch()
    (previous / "deploy").mkdir()
    (previous / "ipatool").mkdir()
    env_file = tmp_path / "appshelf.env"
    env_file.touch()
    env = {**os.environ, "OLD": previous.as_posix(), "ENV_FILE": env_file.as_posix(), "R": tmp_path.as_posix()}
    stub = """
rolled_back=0
PARTS=(pyproject.toml appshelf deploy ipatool)
env_value() { :; }
timeout() { shift 2; "$@"; }
systemctl() {
  case "$1" in
    restart) [ "$rolled_back" = 1 ];;
    stop) return 0;;
    status) return 3;;
    reset-failed) return 0;;
  esac
}
journalctl() { return 1; }
restore_release() { rolled_back=1; echo restored; echo units; }
sudo() {
  if [ "$2" = www-data ]; then printf 200; else cat >/dev/null; fi
}
"""
    result = run_bash(stub + text[text.index("restart_and_check()"):], env=env, timeout=10)
    assert result.returncode == 1
    assert result.stdout.splitlines() == ["restored", "units"]
    assert "Возвращён прежний код" in result.stderr


@pytest.mark.skipif(not BASH, reason="deployment scripts require Bash")
def test_curl_receives_deadline_and_partial_response_is_not_success():
    text = (DEPLOY / "install.sh").read_text(encoding="utf-8")
    restart = re.search(r"(?ms)^restart_and_check\(\) \{.*?^\}", text).group()
    stub = """
exec 3>&1
unset EPOCHREALTIME
EPOCHREALTIME=100.000000
timeout() { shift 2; "$@"; }
systemctl() { return 0; }
sudo() {
  echo "$*" >&3
  printf 200  # headers arrived, curl timed out before the body completed
  return 28
}
"""
    result = run_bash(stub + restart.replace("10000000", "200000") + "\nrestart_and_check")
    assert result.returncode == 1
    assert "--max-time 0.200000" in result.stdout


def test_new_code_goes_live_only_after_checks_and_pip():
    # проверка после установки оставляла новый код без APPSHELF_OWNER: ближайший перезапуск — MigrationError;
    # упавший pip — новый код со старыми зависимостями; www-data, читающий секреты, ловился уже после перезапуска
    text = (DEPLOY / "install.sh").read_text(encoding="utf-8")
    swap = text.index('mv "$NEW/$p" "$R/$p"')
    assert text.index('env_value APPSHELF_OWNER "$ENV_FILE"') < swap and text.index("mountpoint -q") < swap
    assert text.index('sudo -u www-data test -r "$ENV_FILE"') < swap
    assert text.index("pip\" install") < swap and "--no-deps --force-reinstall" in text


@pytest.mark.integration
@pytest.mark.skipif(not BASH, reason="deployment scripts require Bash")
def test_native_build_is_staged_and_an_error_blocks_the_swap(tmp_path):
    text = (DEPLOY / "install.sh").read_text(encoding="utf-8")
    assert text.index('build_engine "$(env_value') < text.index("systemctl stop appshelf-nightly.timer")
    assert text.index('build_engine "$(env_value') < text.index("package_pending=1")
    function = re.search(r"(?ms)^build_engine\(\) \{.*?^\}", text).group()
    script = function + """
R="$1"
NEW="$R/.incoming"
PATH="$R"
build_engine auto
build_engine python
if build_engine wrong; then exit 10; fi
if build_engine rust; then exit 11; fi
"""
    fake = tmp_path / ".venv" / "bin" / "python"
    fake.parent.mkdir(parents=True)
    fake.write_text('#!/bin/bash\nprintf "%s\\n" "$@" >> "$BUILD_LOG"\nexit 1\n', encoding="utf-8", newline="\n")
    fake.chmod(0o755)
    log = tmp_path / "build.log"
    result = run_bash(script, "test", tmp_path.as_posix(),
                      env={**os.environ, "BUILD_LOG": log.as_posix()}, timeout=30)
    assert result.returncode == 0, result.stderr
    assert log.read_text().splitlines() == ["-I", (tmp_path / ".incoming" / "native" / "build.py").as_posix()]


def test_failed_swap_puts_previous_code_back():
    # mv, упавший посреди подмены, оставлял на диске смесь нового и прежнего кода
    text = (DEPLOY / "install.sh").read_text(encoding="utf-8")
    swap = text.index('mv "$NEW/$p" "$R/$p"')
    assert text.index("trap on_exit EXIT") < text.index("\nrelease_pending=1\n") < swap
    assert text.index("restore_release ||", text.index("on_exit()")) < text.index("reinstall_package ||")


@pytest.mark.integration
@pytest.mark.skipif(not BASH, reason="deployment scripts require Bash")
def test_install_refuses_mount_point_as_archive_or_backup_dir(tmp_path):
    # Один интерпретатор Git Bash проверяет все варианты, включая ещё не смонтированные шары из fstab.
    cases = [
        (["APPSHELF_PUB=/mnt/mounted"], "/mnt/mounted", "APPSHELF_PUB"),
        (["APPSHELF_PUB=/mnt/share"], "", "APPSHELF_PUB"),
        (["APPSHELF_PUB='/mnt/share/'"], "", "APPSHELF_PUB"),
        (["APPSHELF_PUB=/mnt/share/appshelf"], "", ""),
        (["APPSHELF_BACKUP_DIR=/mnt/mounted"], "/mnt/mounted", "APPSHELF_BACKUP_DIR"),
        (['APPSHELF_BACKUP_DIR="/mnt/backup"'], "", "APPSHELF_BACKUP_DIR"),
        (["APPSHELF_BACKUP_DIR=/a", "APPSHELF_BACKUP_AGE_DIR=/b"], "", "APPSHELF_BACKUP_DIR"),
        (["APPSHELF_BACKUP_AGE_RECIPIENTS=/keys"], "", "APPSHELF_BACKUP_AGE_RECIPIENTS"),
        (["APPSHELF_BACKUP_KEEP=0"], "", "APPSHELF_BACKUP_KEEP"),
        (["APPSHELF_BACKUP_AGE_DIR=/b", "APPSHELF_BACKUP_AGE_RECIPIENTS=/keys"], "", ""),
        (["APPSHELF_BACKUP_AGE_DIR=/mnt/backup"], "", "APPSHELF_BACKUP_AGE_DIR"),
        (["APPSHELF_PUB=/mnt/share/appshelf", "APPSHELF_BACKUP_DIR=/mnt/backup/appshelf"], "", ""),
        ([], "", ""),
    ]
    text = (DEPLOY / "install.sh").read_text(encoding="utf-8")
    check = "\n".join(re.search(rf"(?ms)^{name}\(\) \{{.*?^\}}", text).group()
                      for name in ("env_value", "check_archive_mounts"))
    wrapper = check + r'''
mountpoint() { [ "$1" = -q ] && [ -n "$mounted" ] && [ "${2%/}" = "$mounted" ]; }
fstab=$'/\n/boot\n/mnt/share\n/mnt/backup'
while [ "$#" -gt 0 ]; do
  mounted=$2
  if check_archive_mounts "$1" "$fstab" 2>"$3"; then echo ok; else echo refused; fi
  shift 3
done
'''
    args, diagnostics = [], []
    for i, (lines, mounted, refused) in enumerate(cases):
        env_file, err_file = tmp_path / f"case-{i}.env", tmp_path / f"case-{i}.err"
        env_file.write_text("\n".join(["APPSHELF_OWNER=owner@example.test", *lines, ""]), encoding="utf-8")
        args.extend((env_file.as_posix(), mounted, err_file.as_posix()))
        diagnostics.append((err_file, refused))
    result = run_bash(wrapper, "check", *args, timeout=20)
    assert result.returncode == 0, result.stderr
    assert result.stdout.splitlines() == ["refused" if refused else "ok" for _, refused in diagnostics]
    for err_file, refused in diagnostics:
        log = err_file.read_text(encoding="utf-8")
        if refused:
            assert "ОШИБКА" in log and refused in log
        else:
            assert not log


@pytest.mark.skipif(not BASH, reason="deployment scripts require Bash")
@pytest.mark.parametrize("empty", [None, "root", "part"])
def test_restore_refuses_empty_delete_path_before_running_commands(tmp_path, empty):
    text = (DEPLOY / "install.sh").read_text(encoding="utf-8")
    restore = re.search(r"(?ms)^restore_previous\(\) \{\n.*?^\}", text).group()
    previous = tmp_path / "previous"
    (previous / "appshelf").mkdir(parents=True)
    root, part = (tmp_path / "current").as_posix(), "appshelf"
    log = tmp_path / "commands.log"
    env = {**os.environ, "R": "" if empty == "root" else root, "OLD": previous.as_posix(),
           "RESTORE_PART": "" if empty == "part" else part, "RESTORE_LOG": log.as_posix()}
    # Mock destructive commands: even a broken guard cannot remove anything outside the fixture.
    wrapper = restore + '''
rm() { printf 'rm:%s\\n' "$@" >> "$RESTORE_LOG"; }
mv() { printf 'mv:%s\\n' "$@" >> "$RESTORE_LOG"; }
PARTS=("$RESTORE_PART")
restore_previous
'''
    result = run_bash(wrapper, env=env)
    if empty:
        assert result.returncode != 0
        assert not log.exists()
    else:
        assert result.returncode == 0, result.stderr
        assert log.read_text(encoding="utf-8").splitlines() == [
            "rm:-rf", "rm:--", f"rm:{root}/{part}",
            f"mv:{previous.as_posix()}/{part}", f"mv:{root}/{part}",
        ]


def test_install_refuses_while_nightly_check_runs():
    # ночная проверка (до 4 ч) со старым кодом в памяти догружала модули и пакеты уже после pip и подмены
    text = (DEPLOY / "install.sh").read_text(encoding="utf-8")
    check = text.index("systemctl show -p LoadState -p ActiveState appshelf-nightly.service")
    assert check < text.index('pip" install --quiet --root-user-action=ignore --upgrade --upgrade-strategy eager '
                              '"${NEW}[fourpda]"')
    assert check < text.index('mv "$NEW/$p" "$R/$p"')
    assert "exit 1" in text[check:text.index('chown -R root:"$GROUP" "$NEW"', check)]


def run_nightly_guard(tmp_path, state, timer):
    text = (DEPLOY / "install.sh").read_text(encoding="utf-8")
    guard = text[text.index("# ночная проверка (до 4 ч)"):text.index('chown -R root:"$GROUP" "$NEW"')]
    log = tmp_path / "systemctl.log"
    wrapper = '''
systemctl() {
  printf '%s\\n' "$*" >> "$MOCK_LOG"
  case "$1" in
    is-active)  # как настоящий: «да» только для active и reloading
      if [ "${!#}" = appshelf-nightly.timer ]; then [ "$MOCK_TIMER" != inactive ]
      else [ "$MOCK_STATE" = active ] || [ "$MOCK_STATE" = reloading ]; fi ;;
    show)
      if [ "$MOCK_STATE" = unavailable ]; then return 1; fi
      if [ "$MOCK_STATE" = missing ]; then printf 'LoadState=not-found\\nActiveState=inactive\\n'; return 4; fi
      printf 'LoadState=loaded\\nActiveState=%s\\n' "$MOCK_STATE";;
    start) [ "$MOCK_TIMER" != cannot-restart ];;
  esac
}
''' + guard + "echo REACHED\n"
    env = {**os.environ, "MOCK_LOG": log.as_posix(), "MOCK_STATE": state, "MOCK_TIMER": timer}
    result = run_bash(wrapper, env=env)
    return result, log.read_text(encoding="utf-8").splitlines()


@pytest.mark.skipif(not BASH, reason="deployment scripts require Bash")
@pytest.mark.parametrize("state", ["activating", "active", "deactivating", "reloading"])
def test_install_sees_oneshot_nightly_check_and_restarts_its_timer(tmp_path, state):
    # Type=oneshot всё время работы — «activating», а is-active отвечает «да» только на active: отказ не срабатывал
    result, calls = run_nightly_guard(tmp_path, state, "active")
    assert result.returncode == 1 and "идёт ночная проверка" in result.stderr
    assert "REACHED" not in result.stdout
    assert calls == ["is-active --quiet appshelf-nightly.timer", "stop appshelf-nightly.timer",
                     "show -p LoadState -p ActiveState appshelf-nightly.service", "start appshelf-nightly.timer"]


@pytest.mark.skipif(not BASH, reason="deployment scripts require Bash")
@pytest.mark.parametrize("timer", ["active", "inactive"])
def test_install_holds_nightly_timer_until_exit(tmp_path, timer):
    # таймер 04:30 мог запустить проверку между проверкой состояния и подменой кода
    result, calls = run_nightly_guard(tmp_path, "inactive", timer)
    assert result.returncode == 0, result.stderr
    assert "REACHED" in result.stdout
    if timer == "active":
        assert calls[1:] == ["stop appshelf-nightly.timer", "show -p LoadState -p ActiveState appshelf-nightly.service",
                             "start appshelf-nightly.timer"]
    else:  # выключенный владельцем таймер выкладка не включает
        assert calls[1:] == ["show -p LoadState -p ActiveState appshelf-nightly.service"]


@pytest.mark.skipif(not BASH, reason="deployment scripts require Bash")
@pytest.mark.parametrize(("state", "code"), [("unavailable", 1), ("missing", 0)])
def test_install_distinguishes_absent_unit_from_unavailable_systemd(tmp_path, state, code):
    result, _ = run_nightly_guard(tmp_path, state, "inactive")
    assert result.returncode == code
    assert ("REACHED" in result.stdout) == (code == 0)


@pytest.mark.skipif(not BASH, reason="deployment scripts require Bash")
def test_install_exit_fails_if_nightly_timer_cannot_be_restored(tmp_path):
    result, calls = run_nightly_guard(tmp_path, "inactive", "cannot-restart")
    assert result.returncode == 2 and "не запустился appshelf-nightly.timer" in result.stderr
    assert calls[-1] == "start appshelf-nightly.timer"


@pytest.mark.integration
@pytest.mark.skipif(not BASH, reason="deployment scripts require Bash")
@pytest.mark.parametrize("pending", [True, False])
def test_failed_deploy_reinstalls_package_from_live_code(tmp_path, pending):
    # пакет в site-packages ставился до подмены, а откат возвращал только $R: CLI (login-link, check) работал
    # отвергнутой версией и мог перевести базу на её схему
    text = (DEPLOY / "install.sh").read_text(encoding="utf-8")
    functions = "\n".join(re.search(rf"(?ms)^{name}\(\) \{{.*?^\}}", text).group()
                          for name in ("reinstall_package", "on_exit"))
    live = tmp_path / "code"
    (live / "appshelf").mkdir(parents=True)
    (live / "appshelf" / "store.py").write_text("SCHEMA_VERSION = 11\n", encoding="utf-8")
    (live / "pyproject.toml").write_text("[project]\n", encoding="utf-8")
    pip = live / ".venv" / "bin" / "pip"
    pip.parent.mkdir(parents=True)
    log = tmp_path / "pip.log"
    # подставной pip, как настоящий, мусорит в исходном каталоге
    pip.write_text('#!/bin/bash\nsrc="${!#}"\nprintf "%s\\n" "$*" >> "$PIP_LOG"\n'
                   'cat "$src/appshelf/store.py" >> "$PIP_LOG"\nmkdir "$src/build" "$src/appshelf.egg-info"\n',
                   encoding="utf-8", newline="\n")
    pip.chmod(0o755)
    env = {**os.environ, "R": live.as_posix(), "PIP_LOG": log.as_posix(), "TMPDIR": tmp_path.as_posix()}
    script = f"{functions}\nnightly_timer=0\npackage_pending={int(pending)}\ntrap on_exit EXIT\nexit 1\n"
    result = run_bash(script, env=env, timeout=10)
    assert result.returncode == 1, result.stderr
    assert sorted(p.name for p in live.iterdir()) == [".venv", "appshelf", "pyproject.toml"]
    assert sorted(p.name for p in tmp_path.iterdir()) == ["code"] + (["pip.log"] if pending else [])
    if pending:
        args, store = log.read_text(encoding="utf-8").splitlines()
        assert args.split()[:-1] == ["install", "--quiet", "--root-user-action=ignore", "--no-deps", "--force-reinstall"]
        assert store == "SCHEMA_VERSION = 11"


def test_package_flag_covers_every_failed_exit():
    text = (DEPLOY / "install.sh").read_text(encoding="utf-8")
    armed = text.index("\npackage_pending=1\n")
    assert text.index("trap on_exit EXIT") < armed < text.index('"${NEW}[fourpda]"')
    success = text.index("if restart_and_check; then\n")
    assert text.index("    package_pending=0\n", success) < text.index("    exit 0\n", success)
    hint = text[text.index("Автооткат невозможен"):]
    assert "предыдущего выпуска нет" in hint and "совместимый с текущей схемой" in hint
    assert "rm -rf" not in hint


def install_rollback_check():
    text = (DEPLOY / "install.sh").read_text(encoding="utf-8")
    start = text.index("<<'PY'\n") + len("<<'PY'\n")
    return text, text[start:text.index("\nPY\n", start)]


@pytest.mark.parametrize("version, readable_by, ok", [
    (11, None, True),      # схема не новее прежнего кода
    (12, "11", True),      # аддитивный переход объявил её годной прежнему коду
    (12, "12", False),     # переход несовместим — прежний код не стартует (MigrationError)
    (12, None, False),     # ключа нет — годна только своей версии
])
def test_rollback_only_when_database_is_readable_by_previous_code(tmp_path, monkeypatch, version, readable_by, ok):
    import sqlite3
    import sys
    _, check = install_rollback_check()
    db = tmp_path / "appshelf.db"
    c = sqlite3.connect(db)
    c.execute("CREATE TABLE state (key TEXT PRIMARY KEY, value TEXT NOT NULL)")
    if readable_by:
        c.execute("INSERT INTO state VALUES ('schema_readable_by', ?)", (readable_by,))
    c.execute(f"PRAGMA user_version = {version}")
    c.commit()
    c.close()
    monkeypatch.setattr(sys, "argv", ["-", db.as_posix(), "11"])
    with pytest.raises(SystemExit) as e:
        exec(check, {})
    assert (e.value.code == 0) is ok


def test_rollback_reads_schema_version_of_previous_code():
    # install.sh берёт SCHEMA_VERSION прежнего кода sed'ом из его store.py — строка должна остаться такой
    from appshelf import store
    text, _ = install_rollback_check()
    assert "sed -n 's/^SCHEMA_VERSION = \\([0-9][0-9]*\\)$/\\1/p' \"$OLD/appshelf/store.py\"" in text
    lines = Path(store.__file__).read_text(encoding="utf-8").splitlines()
    assert [s for s in lines if re.fullmatch(r"SCHEMA_VERSION = [0-9]+", s)] == [f"SCHEMA_VERSION = {store.SCHEMA_VERSION}"]


def test_failed_healthcheck_rolls_back_to_previous_code():
    # неудачная выкладка откатывалась только вручную, по подсказке в выводе
    text, _ = install_rollback_check()
    failed = text.index("не ответил 200 на /healthz")
    check = text.index("<<'PY'", failed)
    back = text.index("  if ! restore_release;", check)
    assert check < back < text.index("restart_and_check", back)


def test_build_refuses_host_without_machine_id():
    # на месте отсутствующего файла Docker создал бы каталог — и в /etc хоста сборки
    docker = (DEPLOY / "build-ipatool-docker.sh").read_text(encoding="utf-8")
    assert docker.index("[ ! -s /etc/machine-id ]") < docker.index("-v /etc/machine-id:/etc/machine-id:ro")


@pytest.mark.integration
@pytest.mark.skipif(not BASH, reason="deployment scripts require Bash")
@pytest.mark.parametrize("enabled,active", [(0, 0), (1, 1), (1, 0), (0, 1)])
def test_backup_timer_rollback_restores_enablement_and_activity(enabled, active):
    text = (DEPLOY / "install.sh").read_text(encoding="utf-8")
    functions = [re.search(rf"(?ms)^{name}\(\) \{{.*?^\}}", text).group()
                 for name in ("configure_backup", "restore_release")]
    script = r"""
enabled=$1 active=$2 units_pending=0 backup_timer_pending=0 ENV_FILE=mock
restore_previous() { :; }
env_value() { if [ "$1" = APPSHELF_BACKUP_DIR ] && [ "$enabled" = 0 ]; then echo /backup; fi; }
systemctl() {
  case "$1" in
    is-enabled) [ "$enabled" = 1 ]; return;;
    is-active) [ "$active" = 1 ]; return;;
    enable) enabled=1;;
    disable) enabled=0;;
    start) active=1;;
    stop) active=0;;
  esac
  # --now частично применился и вернул ошибку.
  if [[ "$*" == *--now* ]]; then active=$enabled; return 1; fi
}
""" + "\n".join(functions) + """
if configure_backup; then exit 2; fi
restore_release
echo "$enabled $active"
"""
    result = run_bash(script, "test", str(enabled), str(active))
    result.check_returncode()
    assert result.stdout.strip() == f"{enabled} {active}"


def test_backup_timer_installed_and_enabled_only_with_backup_dir():
    install = (DEPLOY / "install.sh").read_text(encoding="utf-8")
    service = (DEPLOY / "appshelf-backup.service").read_text(encoding="utf-8")
    timer = (DEPLOY / "appshelf-backup.timer").read_text(encoding="utf-8")
    assert "appshelf-backup.service appshelf-backup.timer" in install
    assert install.index('env_value APPSHELF_BACKUP_DIR "$ENV_FILE"') < install.index("enable --quiet --now appshelf-backup")
    assert "User=appshelf" in service and "-m appshelf backup --daily" in service
    assert "OnCalendar=*-*-* 05:30:00" in timer and "Persistent=true" in timer


def test_code_and_binary_belong_to_root():
    install = (DEPLOY / "install.sh").read_text(encoding="utf-8")
    build = (DEPLOY / "build-ipatool.sh").read_text(encoding="utf-8")
    assert 'chown -R root:"$GROUP" "$NEW"' in install and "-user appshelf -exec chown -h root:root" in install
    file_installs = [line for line in build.splitlines() if "sudo install " in line and " -d " not in line]
    assert file_installs and all("-o root -g root" in line for line in file_installs)
    assert "install -o root -g root -m 0755" in build


def test_ipatool_source_hash_matches_between_build_and_deploy():
    install = (DEPLOY / "install.sh").read_text(encoding="utf-8")
    docker = (DEPLOY / "build-ipatool-docker.sh").read_text(encoding="utf-8")
    build = (DEPLOY / "build-ipatool.sh").read_text(encoding="utf-8")
    assert SRC_HASH in install and SRC_HASH.replace("$R", "$D") in docker
    assert '"$OUT.src-sha256"' in docker
    assert '"$IPATOOL_BIN/ipatool.src-sha256"' in install and '"$T/ipatool.src-sha256"' in build
    # порядок файлов в глобе — побайтно, как sorted() в integrity.builds, при любой локали сервера и хоста сборки
    assert "\nexport LC_COLLATE=C" in install and "\nexport LC_COLLATE=C" in docker


@pytest.mark.integration
@pytest.mark.skipif(not BASH, reason="deployment scripts require Bash")
@pytest.mark.parametrize("patched", [False, True])
@pytest.mark.parametrize("script", ["install.sh", "build-ipatool-docker.sh"])
def test_ipatool_source_hash_accepts_empty_patch_directory(tmp_path, script, patched):
    source = tmp_path / "ipatool"
    patches = source / "patches"
    patches.mkdir(parents=True)
    upstream = b"URL=https://example.test/ipatool.git\nCOMMIT=123\n"
    (source / "UPSTREAM").write_bytes(upstream)
    content = upstream
    if patched:
        for name, data in (("02-b.patch", b"second\n"), ("01-a.patch", b"first\n")):
            (patches / name).write_bytes(data)
        content += b"first\nsecond\n"
    text = (DEPLOY / script).read_text(encoding="utf-8")
    options = "\n".join(line for line in text.splitlines() if line.startswith("shopt "))
    command = next(line for line in text.splitlines() if SRC_HASH.replace("$R", "$D") in line
                   or SRC_HASH in line)
    if script == "install.sh":
        command += '\nprintf "%s" "$want"'
    else:
        command += '\ncat "$OUT.src-sha256"'
    env = {**os.environ, "R": tmp_path.as_posix(), "D": tmp_path.as_posix(),
           "OUT": (tmp_path / "ipatool-bin").as_posix()}
    result = run_bash(options + "\n" + command, env=env, timeout=10)
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == hashlib.sha256(content).hexdigest()


def run_mock_build(tmp_path, workdir, mktemp_status=0, other_status=0):
    deploy = tmp_path / "deploy"
    deploy.mkdir()
    script = deploy / "build-ipatool.sh"
    script.write_bytes((DEPLOY / script.name).read_bytes())
    (deploy / "build-ipatool-docker.sh").write_text("# mocked build\n", encoding="utf-8")
    log = tmp_path / "ssh.log"
    env = {**os.environ, "APPSHELF_SSH": "deploy@example.test", "APPSHELF_BUILD_SSH": "",
           "MOCK_WORKDIR": workdir, "MOCK_MKTEMP_STATUS": str(mktemp_status),
           "MOCK_OTHER_STATUS": str(other_status), "MOCK_SSH_LOG": log.as_posix()}
    wrapper = '''
ssh() {
  local command="${!#}"
  printf '%s\\0' "$command" >> "$MOCK_SSH_LOG"
  if [ "$command" = 'mktemp -d /tmp/appshelf-ipatool.XXXXXX' ]; then
    printf '%s' "$MOCK_WORKDIR"
    return "$MOCK_MKTEMP_STATUS"
  fi
  return "$MOCK_OTHER_STATUS"
}
source "$0"
'''
    result = run_bash(wrapper, script.as_posix(), env=env, strict=False)
    return result, log.read_bytes().decode("utf-8").rstrip("\0").split("\0")


@pytest.mark.skipif(not BASH, reason="deployment scripts require Bash")
@pytest.mark.parametrize("workdir, status", [
    ("", 0), ("/", 0), ("/tmp/appshelf-ipatool.ABC", 0),
    ("/tmp/appshelf-ipatool.ABCDEF;touch /tmp/unexpected", 0),
    ("/tmp/appshelf-ipatool.ABCDEF\n/tmp/another", 0),
    ("/tmp/appshelf-ipatool.ABCDEF", 1),
])
def test_build_refuses_invalid_or_failed_remote_temp_path(tmp_path, workdir, status):
    result, commands = run_mock_build(tmp_path, workdir, mktemp_status=status)
    assert result.returncode != 0
    assert commands == ["mktemp -d /tmp/appshelf-ipatool.XXXXXX"]


@pytest.mark.skipif(not BASH, reason="deployment scripts require Bash")
@pytest.mark.parametrize("other_status", [0, 17])
def test_build_cleans_only_valid_remote_temp_path_on_success_and_failure(tmp_path, other_status):
    result, commands = run_mock_build(tmp_path, "/tmp/appshelf-ipatool.aB3dE9\n",
                                      other_status=other_status)
    assert result.returncode == other_status, result.stderr
    assert commands[-1] == "sudo -n rm -rf -- /tmp/appshelf-ipatool.aB3dE9"


def test_ipatool_built_from_deployed_sources_and_checked_on_server_before_swap():
    # сумма сверяется с выложенным: из рабочего дерева бинарник разошёлся бы с ipatool/ на сервере;
    # библиотеки проверяются на сервере (на хосте сборки они свои), и до замены рабочего бинарника
    build = (DEPLOY / "build-ipatool.sh").read_text(encoding="utf-8")
    assert '"tar -C $R -cf - ipatool"' in build
    swap = build.index('mv -Tf -- "$B/.current.new" "$B/current"')
    assert build.index('ldd "$T/ipatool"') < swap and build.index('"$T/ipatool" > /dev/null') < swap


def server_script():
    build = (DEPLOY / "build-ipatool.sh").read_text(encoding="utf-8")
    return build[build.index('"${BUILD[@]}" "tar -C $W -cf - bin"'):]


def test_new_binaries_run_on_server_only_as_appshelf():
    # ldd, help и --help исполняли ELF с хоста сборки от root, хотя в работе им нужен только appshelf
    script = server_script()
    runs = [s.strip() for s in script.splitlines()
            if not s.strip().startswith("#") and re.search(r'ldd |"\$T/ipatool(-auth)?" (>|--)', s)]
    assert len(runs) == 5 and all("sudo -u appshelf " in s for s in runs), runs
    assert not re.search(r'sudo "\$T|sudo ldd', script)
    # проверяемые копии ставит root со своим режимом; распакованный архив appshelf не видит
    assert 'install -d -o root -g root -m 0711 "$T"' in script
    assert '0700 "$T/bin"' in script and 'not item.isreg()' in script
    assert script.index('rm -rf -- "$T/bin"') < script.index('ldd "$T/ipatool"') < script.index('chmod 0755 "$T"')
    assert script.index('install -o root -g root -m 0755 "$T/bin/ipatool" "$T/ipatool"') < script.index('ldd "$T/ipatool"')


def test_auth_cache_is_beside_binary_and_root_owned():
    # кэш ложился в <bin>/../data/cache: без ссылки data → данные install.sh отдавал его root, вход ломался;
    # а у appshelf на запись helper сверял SHA-256 Unicorn и загружал .so раздельно — файл можно было подменить
    main = (DEPLOY.parent / "ipatool" / "auth" / "main.go").read_text(encoding="utf-8")
    assert 'filepath.Join(filepath.Dir(exe),"ipatool-auth-cache")' in main and '"data"' not in main
    script = server_script()
    assert 'S="$T/ipatool-auth-cache"' in script and "data/cache" not in script
    prepare = script.index('sudo -u appshelf env XDG_CACHE_HOME="$S" "$T/ipatool-auth" --prepare')
    owned = script.index('sudo chown -R root:root "$S"', prepare)
    links = script.index("-links +1", owned)
    readable = script.index('sudo chmod -R u=rwX,go=rX "$S"', links)
    assert readable < script.index('sudo mv -T -- "$T" "$G"') < script.index('mv -Tf -- "$B/.current.new" "$B/current"')


def test_build_leaves_no_preparing_helper_copy():
    script = server_script()
    assert script.count(".ipatool-auth-preparing") == 1
    assert 'trap "sudo rm -rf -- $T $B/.current.new" EXIT' in script


def test_web_unit_sets_tmpdir():
    # загрузка APK до 1 ГБ: multipart-разбор кладёт файл во временный каталог — не в /tmp (tmpfs, PrivateTmp)
    assert "Environment=TMPDIR=/var/lib/appshelf/tmp" in (DEPLOY / "appshelf-web.service").read_text(encoding="utf-8")


def test_vhost_serves_apk_as_attachment_and_limits_upload():
    text = (DEPLOY / "apache-appshelf.conf").read_text(encoding="utf-8")
    assert "AddType application/vnd.android.package-archive .apk" in text
    assert 'Header set Content-Disposition "attachment"' in text
    assert "LimitRequestBody 1100000000" in text


def test_vhost_upload_limit_covers_own_and_public_shelf():
    text = (DEPLOY / "apache-appshelf.conf").read_text(encoding="utf-8")
    pattern = re.search(r'<LocationMatch "([^"]+)">\s*LimitRequestBody', text).group(1)
    for path in ("/android/add/upload", "/android/apps/ru.x/upload", "/android/public/add/upload",
                 "/android/public/apps/ru.x/upload"):
        assert re.match(pattern, path), path
    assert not re.match(pattern, "/android/add/link")


def test_vhost_sets_headers_the_code_relies_on():
    # заголовки жили только в глобальной настройке боевого сервера: по образцу их не восстановить
    text = (DEPLOY / "apache-appshelf.conf").read_text(encoding="utf-8")
    vhost = text[text.index("<VirtualHost"):text.index("<Location />")]
    assert 'Header setifempty Referrer-Policy "same-origin"' in vhost and "no-referrer\"" not in vhost
    assert 'Header always set X-Content-Type-Options "nosniff"' in vhost
    assert 'Header always set Strict-Transport-Security "max-age=' in vhost


def test_units_cap_memory():
    # испорченный APK в пределах 1 ГиБ раздувал процесс до ~9 ГиБ: без предела — нехватка памяти всего сервера
    for unit, limit in (("appshelf-web.service", "4G"), ("appshelf-nightly.service", "3G")):
        lines = (DEPLOY / unit).read_text(encoding="utf-8").splitlines()
        service = lines[lines.index("[Service]"):]
        assert f"MemoryMax={limit}" in service, unit
        # web: ядро, убившее при пределе Chromium окна 4PDA, не должно останавливать всю службу с входами в памяти
        assert ("OOMPolicy=continue" in service) == (unit == "appshelf-web.service"), unit


def test_units_allow_google_dir():
    # мастер-токены Google Play — /etc/appshelf/google/<id>/ (spec 2026-10-28 §6.4); ProtectSystem=full закрыл бы /etc
    for unit in ("appshelf-web.service", "appshelf-nightly.service"):
        line = next(s for s in (DEPLOY / unit).read_text(encoding="utf-8").splitlines() if s.startswith("ReadWritePaths="))
        assert "/etc/appshelf/google" in line.split("=", 1)[1].split(), unit
    install = (DEPLOY / "install.sh").read_text(encoding="utf-8")
    made = install.index("install -d -o appshelf -g appshelf -m 0700 /etc/appshelf/accounts /etc/appshelf/google")
    assert made < install.index("systemctl restart appshelf-web")


def test_install_upgrades_dependencies_like_ci():
    # без --upgrade pip оставлял версии первой установки: исправления Pillow и python-multipart до сервера не доходили,
    # а CI проверял свежие
    text = (DEPLOY / "install.sh").read_text(encoding="utf-8")
    deps = next(line for line in text.splitlines() if '"${NEW}[fourpda]"' in line)
    assert "--upgrade --upgrade-strategy eager" in deps


@pytest.mark.integration
@pytest.mark.skipif(not BASH, reason="deployment scripts require Bash")
def test_unit_install_failure_restores_old_code_cli_and_unit_files(tmp_path):
    text = (DEPLOY / "install.sh").read_text(encoding="utf-8")
    lifecycle = re.search(r"(?ms)^on_exit\(\) \{.*?^\}", text).group()
    swap = text[text.index("restore_previous()"):text.index("configure_backup()")]
    swap = swap.replace("UNIT_DIR=/etc/systemd/system", 'UNIT_DIR="$MOCK_UNITS"')
    root = tmp_path / "live"
    new, old, units = root / ".incoming", root / ".previous", tmp_path / "units"
    for folder in (root, new, old, units, new / "deploy"):
        folder.mkdir()
    for folder, version in ((root, "old"), (new, "new")):
        (folder / "pyproject.toml").write_text(version)
    for name in ("web.service", "nightly.service"):
        (units / f"appshelf-{name}").write_text("installed old " + name)
        (new / "deploy" / f"appshelf-{name}").write_text("new " + name)
    script = r"""
PARTS=(pyproject.toml deploy)
nightly_timer=0 package_pending=1 units_pending=0 backup_timer_pending=0 release_pending=0
reinstall_package() { printf 'CLI: %s\n' "$(< "$R/pyproject.toml")"; }
systemctl() { printf '%s\n' "$*"; }
install() {
  if [[ "$3" == *nightly.service ]]; then return 2; fi
  command install "$@"
}
""" + lifecycle + "\ntrap on_exit EXIT\n" + swap
    env = {**os.environ, "R": root.as_posix(), "NEW": new.as_posix(), "OLD": old.as_posix(),
           "MOCK_UNITS": units.as_posix()}
    result = run_bash(script, env=env, timeout=10)
    assert result.returncode != 0 and "CLI: old" in result.stdout and "daemon-reload" in result.stdout
    assert (root / "pyproject.toml").read_text() == "old"
    assert not (root / "deploy").exists()
    assert (units / "appshelf-web.service").read_text() == "installed old web.service"
    assert (units / "appshelf-nightly.service").read_text() == "installed old nightly.service"


@pytest.mark.skipif(not BASH, reason="deployment scripts require Bash")
def test_restart_socket_wait_consumes_health_budget():
    text = (DEPLOY / "install.sh").read_text(encoding="utf-8")
    restart = re.search(r"(?ms)^restart_and_check\(\) \{.*?^\}", text).group()
    stub = """
exec 3>&1
unset EPOCHREALTIME
EPOCHREALTIME=100.000000
timeout() {
  echo "$*"
  EPOCHREALTIME=110,000000
}
sudo() { echo 'unexpected health probe' >&3; printf 200; }
"""
    result = run_bash(stub + restart + "\nrestart_and_check", strict=False, timeout=4)
    assert result.returncode == 1
    assert result.stdout.splitlines() == ["--signal=KILL 10.000000 systemctl restart appshelf-web"]


@pytest.mark.integration
@pytest.mark.skipif(not BASH, reason="deployment scripts require Bash")
@pytest.mark.parametrize("interrupt", [False, True])
def test_ipatool_publishes_all_release_files_at_once(tmp_path, interrupt):
    text = server_script()
    publish = text[text.index('  sudo install -d -o root -g root -m 0755 "$B/releases"'):
                   text.index('  echo "OK: $B/current/ipatool"')]
    stage, previous = tmp_path / ".incoming", tmp_path / "releases" / "release.old"
    contents = ("ipatool", "ipatool-auth", "ipatool.src-sha256", "ipatool-auth.src-sha256",
                "ipatool-auth-cache/assets")
    for folder, version in ((stage, "new"), (previous, "old")):
        (folder / "ipatool-auth-cache").mkdir(parents=True)
        for file in contents:
            (folder / file).write_text(version)
    current = tmp_path / "current"
    if os.name == "nt":
        # MSYS ln creates a copy by default. Model the link itself with a file on Windows.
        current.write_text("releases/release.old")
    else:
        current.symlink_to("releases/release.old", target_is_directory=True)
    wrapper = r'''
sudo() {
  case "$1" in
    install) mkdir -p "${!#}";;
    sync) return 0;;
    ln)
      if [ "$MOCK_WINDOWS" = 1 ]; then printf '%s' "$4" > "$5"; else command "$@"; fi ;;
    mv)
      if [ "$2" = "-Tf" ] && [ "$MOCK_INTERRUPT" = 1 ]; then return 75; fi
      command "$@" ;;
    *) command "$@" ;;
  esac
}
'''.lstrip() + publish
    env = {**os.environ, "B": tmp_path.as_posix(), "T": stage.as_posix(),
           "MOCK_WINDOWS": str(int(os.name == "nt")), "MOCK_INTERRUPT": str(int(interrupt))}
    result = run_bash(wrapper, env=env, timeout=10)
    assert result.returncode == (75 if interrupt else 0), result.stderr
    target = tmp_path / (current.read_text() if os.name == "nt" else os.readlink(current))
    assert [(target / file).read_text() for file in contents] == ["old" if interrupt else "new"] * len(contents)
    assert [(previous / file).read_text() for file in contents] == ["old"] * len(contents)


def test_build_receives_only_regular_artifacts(tmp_path):
    import io
    import sys
    import tarfile

    script = server_script()
    reader = script[script.index("import os, shutil, sys, tarfile"):script.index("\nPY\n")]
    reader = reader.replace('os.fdopen(3, "rb")', 'sys.stdin.buffer')
    for kind in (tarfile.REGTYPE, tarfile.SYMTYPE, tarfile.LNKTYPE, tarfile.FIFOTYPE):
        buf = io.BytesIO()
        folder = tmp_path / str(kind[0])
        folder.mkdir()
        with tarfile.open(fileobj=buf, mode="w") as archive:
            for binary in ("ipatool", "ipatool-auth"):
                for suffix in ("", ".src-sha256"):
                    entry = tarfile.TarInfo("bin/" + binary + suffix)
                    entry.mode = 0o6755
                    entry.type = kind
                    entry.size = 4 if entry.isreg() else 0
                    archive.addfile(entry, io.BytesIO(b"data"))
        result = subprocess.run([sys.executable, "-c", reader, str(folder)], input=buf.getvalue(),
                                capture_output=True, timeout=5)
        if kind == tarfile.REGTYPE:
            assert result.returncode == 0 and len(list(folder.iterdir())) == 4
            assert not (folder / "ipatool").stat().st_mode & 0o6000
        else:
            assert result.returncode != 0 and not list(folder.iterdir())
