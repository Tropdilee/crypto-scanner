"""
Management helper used by the manager window, locally and over SSH.

Each call starts, answers with one line of JSON and exits, so nothing stays in
memory. Output never contains more than the last 4 characters of a credential.

    ./venv/bin/python scanner_admin.py [--role headless|desktop] <command>

Commands:
    status              is it running, at boot, memory, settings summary, Telegram
    get-config          current settings plus the form description for the window
    set-config          stdin {"changes": {...}}; invalid values are refused one by one
    set-telegram        stdin {"token": "...", "chat_id": "..."}; stored encrypted
    encrypt-existing    convert a plain .env
    test-telegram       send a test message
    on | off            start and enable at boot/login | stop and disable
    start | stop | restart

--role picks the launcher: "headless" (Pi / server) or "desktop" (popups). How it runs
is detected: a system service (Pi), a systemd user service (Linux desktop,
installed on first "on"), or a plain background process where there is no
systemd (Windows, macOS).

Credentials arrive on stdin, never on the command line, so they do not show up
in `ps` or in shell history.
"""
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
os.chdir(HERE)
sys.path.insert(0, HERE)

import secrets_store  # noqa: E402

LAUNCHERS = {"headless": "scanner_headless.py", "desktop": "scanner_desktop.py"}
# Overridable so the tests can use a throwaway unit without touching the real one.
UNIT = os.environ.get("CRYPTO_SCANNER_UNIT", "crypto-scanner.service")
ROLE = "headless"
IS_WINDOWS = os.name == "nt"


def _run(cmd, timeout=15):
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
        return r.returncode, r.stdout.strip(), r.stderr.strip()
    except Exception as e:
        return 1, "", str(e)


def _launcher():
    return LAUNCHERS[ROLE]


def _user_unit_path():
    return os.path.expanduser(f"~/.config/systemd/user/{UNIT}")


def _unit_is_ours(path):
    """A unit only counts if it runs the scanner in THIS folder, not another install."""
    try:
        with open(path, encoding="utf-8") as f:
            for line in f:
                if line.startswith("WorkingDirectory="):
                    return os.path.realpath(line.split("=", 1)[1].strip()) == os.path.realpath(HERE)
    except OSError:
        pass
    return False


def _scope():
    """How the scanner is (or will be) run on this machine."""
    if not shutil.which("systemctl") or IS_WINDOWS:
        return "process"
    if _unit_is_ours(f"/etc/systemd/system/{UNIT}"):
        return "system"
    if _unit_is_ours(_user_unit_path()):
        return "user"
    if os.path.exists(f"/etc/systemd/system/{UNIT}") or os.path.exists(_user_unit_path()):
        # The service name is taken by an install in another folder: leave it alone.
        return "process"
    if ROLE == "desktop" and _run(["systemctl", "--user", "show-environment"])[0] == 0:
        return "user-installable"
    return "process"


def _systemctl(scope, *args, timeout=60):
    if scope == "system":
        return _run(["sudo", "-n", "systemctl", *args], timeout)
    return _run(["systemctl", "--user", *args], timeout)


def _query(scope, *args):
    # Reading state never needs sudo.
    base = ["systemctl"] if scope == "system" else ["systemctl", "--user"]
    return _run(base + list(args))[1]


# ------------------------------------------------------------- process mode

def _pidfile():
    return os.path.join(HERE, f"scanner-{ROLE}.pid")


def _pid_alive(pid):
    try:
        os.kill(pid, 0)
    except (OSError, ValueError):
        return False
    try:
        with open(f"/proc/{pid}/cmdline", "rb") as f:
            return _launcher().encode() in f.read()
    except OSError:
        return True          # no /proc (Windows/macOS): trust the pid


def _proc_pid():
    try:
        with open(_pidfile()) as f:
            pid = int(f.read().strip())
    except (OSError, ValueError):
        return None
    return pid if _pid_alive(pid) else None


def _proc_start():
    if _proc_pid():
        return True, "already running"
    kwargs = {"cwd": HERE, "stdin": subprocess.DEVNULL, "stdout": subprocess.DEVNULL,
              "stderr": subprocess.DEVNULL}
    if IS_WINDOWS:
        kwargs["creationflags"] = 0x00000008 | 0x00000200   # DETACHED_PROCESS | NEW_PROCESS_GROUP
    else:
        kwargs["start_new_session"] = True                  # survives the caller and logout
    p = subprocess.Popen([sys.executable, _launcher()], **kwargs)
    with open(_pidfile(), "w") as f:
        f.write(str(p.pid))
    time.sleep(1.5)
    if not _pid_alive(p.pid):
        return False, "the scanner exited straight away; check its log file"
    return True, "started"


def _proc_stop():
    pid = _proc_pid()
    if not pid:
        return True, "was not running"
    os.kill(pid, signal.SIGTERM)                 # the scanner flushes its queue on SIGTERM
    for _ in range(60):
        if not _pid_alive(pid):
            break
        time.sleep(0.5)
    else:
        os.kill(pid, signal.SIGKILL if hasattr(signal, "SIGKILL") else signal.SIGTERM)
    try:
        os.remove(_pidfile())
    except OSError:
        pass
    return True, "stopped"


def _instances():
    """Every running copy of this launcher, however it was started (Linux only)."""
    pids = []
    if not os.path.isdir("/proc"):
        return pids
    for d in os.listdir("/proc"):
        if d.isdigit():
            try:
                with open(f"/proc/{d}/cmdline", "rb") as f:
                    args = f.read().split(b"\0")
                if any(a.endswith(_launcher().encode()) for a in args) and b"python" in args[0]:
                    pids.append(int(d))
            except OSError:
                pass
    return pids


# ---------------------------------------------------------------- state

def _service():
    scope = _scope()
    info = {"role": ROLE, "scope": scope, "running": False, "enabled": False,
            "since": "", "pid": None, "rss_mb": None}
    if scope in ("system", "user"):
        info["running"] = _query(scope, "is-active", UNIT) == "active"
        info["enabled"] = _query(scope, "is-enabled", UNIT) == "enabled"
        info["since"] = _query(scope, "show", UNIT, "-p", "ActiveEnterTimestamp", "--value")
        try:
            info["pid"] = int(_query(scope, "show", UNIT, "-p", "MainPID", "--value")) or None
        except ValueError:
            pass
    else:
        info["pid"] = _proc_pid()
        info["running"] = info["pid"] is not None
    if info["pid"]:
        try:
            with open(f"/proc/{info['pid']}/status") as f:
                for line in f:
                    if line.startswith("VmRSS"):
                        info["rss_mb"] = round(int(line.split()[1]) / 1024)
        except OSError:
            pass
    info["instances"] = len(_instances())
    return info


def _host():
    info = {"hostname": os.uname().nodename if hasattr(os, "uname") else os.environ.get("COMPUTERNAME", "?")}
    try:
        with open("/proc/meminfo") as f:
            mem = {l.split(":")[0]: int(l.split()[1]) for l in f}
        info["mem_available_mb"] = round(mem["MemAvailable"] / 1024)
        info["mem_total_mb"] = round(mem["MemTotal"] / 1024)
    except (OSError, KeyError, ValueError):
        pass
    try:
        with open("/sys/class/thermal/thermal_zone0/temp") as f:
            info["temp_c"] = round(int(f.read()) / 1000, 1)
    except (OSError, ValueError):
        pass
    try:
        with open("/proc/uptime") as f:
            info["uptime_s"] = int(float(f.read().split()[0]))
    except (OSError, ValueError):
        pass
    return info


# ------------------------------------------------------------- commands

def cmd_status():
    import scanner_core
    cfg = scanner_core.load_config()
    log = f"crypto_alerts_{ROLE}_{cfg['exchange']}.log"
    return {"ok": True, "service": _service(), "host": _host(),
            "config": {k: cfg[k] for k in ("exchange", "quote_asset", "window_minutes",
                                           "alert_threshold_percent", "min_alert_interval_seconds",
                                           "min_quote_volume_24h", "alert_label")},
            "telegram": secrets_store.describe(), "log_file": log, "log_path": os.path.join(HERE, log)}


def cmd_get_config():
    import scanner_core
    from config_editor import CHOICES, FIELDS
    return {"ok": True, "config": scanner_core.load_config(),
            "fields": [list(f) for f in FIELDS],
            "bounds": {k: list(v) for k, v in scanner_core.CONFIG_BOUNDS.items()},
            "choices": {k: list(v) for k, v in CHOICES.items()}}


class _Collect:
    def __init__(self):
        self.messages = []

    def warning(self, msg):
        self.messages.append(msg)

    error = info = warning


def cmd_set_config():
    import scanner_core
    changes = _read_stdin_json().get("changes", {})
    current = scanner_core.load_config()
    new, rejected = dict(current), {}
    for key, value in changes.items():
        if key not in scanner_core.DEFAULT_CONFIG:
            rejected[key] = "unknown setting"
            continue
        log = _Collect()
        trial = scanner_core.sanitize_config({**new, key: value}, log)
        # sanitize_config falls back to the default for anything invalid; here an
        # invalid value must leave the current setting alone instead.
        complaints = [m for m in log.messages if f"'{key}'" in m
                      or (key == "exchange" and "unknown exchange" in m)]
        if complaints:
            reason = complaints[0].replace("config.json: ", "")
            # The checker's own "falling back to <default>" is wrong here: the
            # current value is what stays.
            reason = re.sub(r",? ?[Ff]alling back to .*$", "", reason).rstrip(" .;")
            rejected[key] = f"{reason} (kept {current.get(key)!r})"
            continue
        new = trial
    changed = sorted(k for k in new if new[k] != current.get(k))
    if changed:
        tmp = scanner_core.CONFIG_FILE + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(new, f, indent=2)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, scanner_core.CONFIG_FILE)
    msg = (f"Saved {len(changed)} change(s)." if changed else "Nothing changed.")
    if rejected:
        msg += f" Refused {len(rejected)}: " + "; ".join(f"{k}: {v}" for k, v in rejected.items())
    if changed:
        msg += " Restart the scanner to use them."
    return {"ok": not rejected, "config": new, "changed": changed, "rejected": rejected, "message": msg}


def _read_stdin_json():
    try:
        return json.loads(sys.stdin.read() or "{}")
    except ValueError:
        raise ValueError("expected JSON on stdin")


def cmd_set_telegram():
    data = _read_stdin_json()
    secrets_store.save_credentials(str(data.get("token", "")), str(data.get("chat_id", "")))
    return {"ok": True, "telegram": secrets_store.describe(),
            "message": "Saved and encrypted. Restart the scanner to start using it."}


def cmd_encrypt_existing():
    changed = secrets_store.encrypt_existing()
    return {"ok": True, "changed": changed, "telegram": secrets_store.describe(),
            "message": "Encrypted the existing credentials." if changed
            else "Nothing to convert: no plain credentials in .env."}


def cmd_test_telegram():
    import requests
    token, chat = secrets_store.load_credentials()
    if not token or not chat:
        return {"ok": False, "message": "No Telegram credentials saved yet."}
    r = requests.post(f"https://api.telegram.org/bot{token}/sendMessage", timeout=15,
                      json={"chat_id": chat, "text": "Test message from the crypto scanner manager."})
    if r.ok:
        return {"ok": True, "message": "Test message sent. Check Telegram."}
    try:
        reason = r.json().get("description", "")
    except ValueError:
        reason = ""
    hints = {401: "Telegram rejects the token.", 404: "The token has the wrong shape.",
             400: "Telegram rejects the chat id, or you never messaged the bot."}
    return {"ok": False, "message": f"{hints.get(r.status_code, 'Telegram error')} "
                                    f"(HTTP {r.status_code}{': ' + reason if reason else ''})"}


def _install_user_unit():
    template = os.path.join(HERE, "crypto-scanner-user.service.template")
    with open(template, encoding="utf-8") as f:
        unit = f.read().replace("__APP_DIR__", HERE)
    os.makedirs(os.path.dirname(_user_unit_path()), exist_ok=True)
    with open(_user_unit_path(), "w", encoding="utf-8") as f:
        f.write(unit)
    return _run(["systemctl", "--user", "daemon-reload"])[0] == 0


def _result(ok, message):
    return {"ok": ok, "message": message, "service": _service()}


def _do(action):
    """start / stop / restart / on / off, whatever the scope."""
    scope = _scope()
    if scope == "user-installable" and action in ("on", "start", "restart"):
        if not _install_user_unit():
            return _result(False, "Could not install the user service.")
        scope = "user"
    if scope in ("system", "user"):
        args = {"start": ["start"], "stop": ["stop"], "restart": ["restart"],
                "on": ["enable", "--now"], "off": ["disable", "--now"]}[action]
        code, _, err = _systemctl(scope, *args, UNIT)
        if code != 0:
            hint = " (this account needs passwordless sudo)" if scope == "system" and "password" in err else ""
            return _result(False, f"{action} failed: {err or 'unknown error'}{hint}")
    else:
        if action in ("stop", "off", "restart"):
            ok, msg = _proc_stop()
            if not ok:
                return _result(False, msg)
        if action in ("start", "on", "restart"):
            ok, msg = _proc_start()
            if not ok:
                return _result(False, msg)
    done = {"start": "Started.", "stop": "Stopped.", "restart": "Restarted.",
            "on": "Turned on.", "off": "Turned off."}[action]
    if action in ("start", "on", "restart"):
        done += " No alerts for about an hour while the window fills."
    if action == "on" and scope == "process":
        done += " (No systemd here, so it will not start again by itself after a reboot.)"
    if action == "on" and scope == "user":
        done += " It starts again when you log in."
    return _result(True, done)


COMMANDS = {"status": cmd_status, "get-config": cmd_get_config, "set-config": cmd_set_config,
            "set-telegram": cmd_set_telegram, "encrypt-existing": cmd_encrypt_existing,
            "test-telegram": cmd_test_telegram,
            "start": lambda: _do("start"), "stop": lambda: _do("stop"),
            "restart": lambda: _do("restart"), "on": lambda: _do("on"), "off": lambda: _do("off")}


def main(argv=None):
    global ROLE
    args = list(sys.argv[1:] if argv is None else argv)
    if len(args) >= 2 and args[0] == "--role":
        ROLE = args[1] if args[1] in LAUNCHERS else ROLE
        args = args[2:]
    if len(args) != 1 or args[0] not in COMMANDS:
        print(json.dumps({"ok": False, "message": f"usage: scanner_admin.py [--role headless|desktop] "
                                                  f"{'|'.join(COMMANDS)}"}))
        return 2
    try:
        result = COMMANDS[args[0]]()
    except Exception as e:
        result = {"ok": False, "message": str(e) or type(e).__name__}
    print(json.dumps(result))
    return 0 if result.get("ok") else 1


if __name__ == "__main__":
    sys.exit(main())
