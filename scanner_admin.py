"""
Management helper used by the manager window, locally and over SSH.

Each call starts, answers with one line of JSON and exits, so nothing stays in
memory. Output never contains more than the last 4 characters of a credential.

    ./venv/bin/python scanner_admin.py [--role headless|desktop] <command>

Commands:
    status              is it running, at boot, memory, settings summary, Telegram
    get-config          current settings plus the form description for the window
    set-config          stdin {"changes": {...}}; invalid values are refused one by one
    edit-list           stdin {"list": "follow"|"ignore", "add": [...], "remove": [...]}
    set-telegram        stdin {"token": "...", "chat_id": "..."}; stored encrypted
    encrypt-existing    convert a plain .env
    test-telegram       send a test message
    on | off            start and enable at boot/login | stop and disable
    start | stop | restart

--role picks the launcher: "headless" (Pi / server) or "desktop" (popups). How it runs
is detected: a system service (Pi), a systemd user service (Linux desktop,
installed on first "on"), or a background process where there is no systemd.
On Windows and macOS "on" also makes that process start at login.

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

import platform_support  # noqa: E402
import secrets_store  # noqa: E402
from platform_support import IS_MAC, IS_WINDOWS  # noqa: E402

LAUNCHERS = {"headless": "scanner_headless.py", "desktop": "scanner_desktop.py"}
# Overridable so the tests can use a throwaway unit without touching the real one.
UNIT = os.environ.get("CRYPTO_SCANNER_UNIT", "crypto-scanner.service")
ROLE = "headless"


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


def _stopfile():
    return os.path.join(HERE, f"scanner-{ROLE}.stop")


def _proc_pid():
    """The pid from the pid file, if that process is still our scanner."""
    try:
        with open(_pidfile()) as f:
            pid, _, saved = f.read().strip().partition(" ")
        identity = platform_support.process_identity(int(pid))
    except (OSError, ValueError):
        return None
    if not identity:
        return None
    # The pid may have been reused by another program since.
    ours = identity == saved if IS_WINDOWS else _launcher() in identity
    return int(pid) if ours else None


def _remove(path):
    try:
        os.remove(path)
    except OSError:
        pass


def _proc_start():
    if _proc_pid():
        return True, "already running"
    kwargs = {"cwd": HERE, "stdin": subprocess.DEVNULL, "stdout": subprocess.DEVNULL,
              "stderr": subprocess.DEVNULL}
    if IS_WINDOWS:
        # Hidden console rather than DETACHED_PROCESS: the venv's python.exe starts the
        # real Python as a child, which would open a console window of its own.
        kwargs["creationflags"] = 0x08000000 | 0x00000200   # CREATE_NO_WINDOW | NEW_PROCESS_GROUP
        # Windows cannot ask a process to stop the way SIGTERM does, so the
        # scanner watches for this file instead.
        _remove(_stopfile())
        kwargs["env"] = {**os.environ, "CRYPTO_SCANNER_STOP_FILE": _stopfile()}
    else:
        kwargs["start_new_session"] = True                  # survives the caller and logout
    p = subprocess.Popen([platform_support.python_exe(), os.path.join(HERE, _launcher())], **kwargs)
    with open(_pidfile(), "w") as f:
        f.write(f"{p.pid} {platform_support.process_identity(p.pid) or ''}" if IS_WINDOWS else str(p.pid))
    time.sleep(1.5)
    if p.poll() is not None:
        _remove(_pidfile())
        return False, "the scanner exited straight away; check its log file"
    return True, "started"


def _proc_stop():
    pid = _proc_pid()
    if not pid:
        return True, "was not running"
    # Either way the scanner flushes its queue and closes its database first.
    if IS_WINDOWS:
        with open(_stopfile(), "w"):
            pass
    else:
        os.kill(pid, signal.SIGTERM)
    for _ in range(60):
        if not _proc_pid():
            break
        time.sleep(0.5)
    else:
        # On Windows SIGTERM means "end it now", like SIGKILL elsewhere.
        os.kill(pid, signal.SIGTERM if IS_WINDOWS else signal.SIGKILL)
    _remove(_stopfile())
    _remove(_pidfile())
    return True, "stopped"


def _instances():
    """Every running copy of this launcher, however it was started (not on Windows)."""
    if IS_MAC:
        return [pid for pid, command in platform_support.mac_processes()
                if _launcher() in command and "python" in command.lower()]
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

def _admin_script():
    return os.path.join(HERE, "scanner_admin.py")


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
        info["enabled"] = platform_support.login_enabled(_admin_script())
        # "on" adds the login entry; running without it means something removed it.
        info["login_missing"] = (info["running"] and not info["enabled"]
                                 and platform_support.login_supported() and _last_change() == "on")
    if info["pid"] and IS_MAC:
        info["rss_mb"] = platform_support.mac_rss_mb(info["pid"])
    elif info["pid"]:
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
    uptime = platform_support.uptime_seconds()
    if uptime is not None:
        info["uptime_s"] = int(uptime)
    return info


# ------------------------------------------------------------- commands

def _log_file(cfg):
    return f"crypto_alerts_{ROLE}_{cfg['exchange']}.log"


def _paused(log_file):
    """Were alerts paused with /off in Telegram?"""
    import scanner_core
    try:
        with open(scanner_core.pause_file(log_file)) as f:
            return float(f.read()) > time.time()
    except (OSError, ValueError):
        return False


def cmd_status():
    import scanner_core
    cfg = scanner_core.load_config()
    log = _log_file(cfg)
    return {"ok": True, "service": {**_service(), "paused": _paused(log)}, "host": _host(),
            "config": {"rule": scanner_core.rule_text(cfg), **{k: cfg[k] for k in ("exchange", "quote_asset", "window_minutes",
                                           "alert_threshold_percent", "min_alert_interval_seconds",
                                           "min_quote_volume_24h", "alert_label")}},
            "warmup": scanner_core.warmup_note(cfg),
            "lists": {"follow": cfg["follow"], "ignore": cfg["ignore"]},
            "follow": {"threshold": min(cfg["alert_threshold_percent"], cfg["follow_threshold_percent"]),
                       "text": scanner_core.follow_text(cfg), "at": cfg["follow_summary_time"]},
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
        scanner_core.save_config(new)
    msg = (f"Saved {len(changed)} change(s)." if changed else "Nothing changed.")
    if rejected:
        msg += f" Refused {len(rejected)}: " + "; ".join(f"{k}: {v}" for k, v in rejected.items())
    restart = any(k not in scanner_core.LIVE_KEYS for k in changed)
    if changed:
        msg += (" Restart the scanner to use them." if restart else
                " A running scanner uses them within a few seconds.")
    return {"ok": not rejected, "config": new, "warmup": scanner_core.warmup_note(new), "changed": changed,
            "restart_needed": restart, "rejected": rejected, "message": msg}


def _ask(request):
    import requests
    url, params = request
    r = requests.get(url, params=params, timeout=20)
    r.raise_for_status()
    return r.json()


def _known_coins(cfg):
    """Coins traded on the exchange now, or None if it does not answer."""
    import scanner_core
    exchange = scanner_core.EXCHANGES[cfg["exchange"]]()
    try:
        return {scanner_core.base_coin(m, cfg["quote_asset"])
                for m in exchange.parse_markets(_ask(exchange.markets_request()), cfg["quote_asset"])}
    except Exception:
        return None


def _rates(pairs, prices, old):
    """
    How much of each quote asset one `old` is worth, from the coins that trade against
    both: {"BTC": 0.000012}. An asset without a coin in common is left out.
    """
    import statistics
    by_quote = {}
    for market, coin, quote in pairs:
        if prices.get(market):
            by_quote.setdefault(quote, {})[coin] = prices[market]
    known, rates = by_quote.get(old, {}), {}
    for quote, coins in by_quote.items():
        ratios = [price / known[coin] for coin, price in coins.items() if coin in known]
        # An asset that itself trades against the other one gives the rate directly.
        if quote in known:
            ratios = [1 / known[quote]]
        elif old in coins:
            ratios = [coins[old]]
        if ratios:
            rates[quote] = statistics.median(ratios)
    return rates


def cmd_markets():
    """What you can choose from on an exchange; `quote` is the asset the volume is counted in now."""
    import scanner_core
    from trend import valid_coin
    asked, cfg = _read_stdin_json(), scanner_core.load_config()
    name = asked.get("exchange") or cfg["exchange"]
    if name not in scanner_core.EXCHANGES:
        return {"ok": False, "message": f"unknown exchange {name!r}"}
    exchange = scanner_core.EXCHANGES[name]()
    try:
        pairs = exchange.parse_pairs(_ask(exchange.markets_request()))
    except Exception:
        return {"ok": False, "message": f"{name.capitalize()} did not answer"}
    try:
        rates = _rates(pairs, exchange.parse_prices(_ask(exchange.prices_request())),
                       asked.get("quote") or cfg["quote_asset"])
    except Exception:
        rates = {}                      # the lists are useful without it
    coins = {}
    for _market, coin, quote in pairs:
        if valid_coin(coin):
            coins.setdefault(quote, set()).add(coin)
    return {"ok": True, "exchange": name, "default": exchange.default_quote, "rates": rates,
            "coins": {q: sorted(c) for q, c in coins.items()}}


def cmd_edit_list():
    import scanner_core
    data = _read_stdin_json()
    name, add, remove = data.get("list"), data.get("add") or [], data.get("remove") or []
    note = ""
    if add:
        cfg = scanner_core.load_config()
        add, bad = scanner_core.clean_coins(add, cfg["quote_asset"])
        known = _known_coins(cfg) if add else None
        if known is None and add:
            note = " (Could not check the name: the exchange did not answer.)"
        bad += [c for c in add if known is not None and c not in known]
        if bad or not add:
            return {"ok": False, "message": f"Not added: {', '.join(bad) or 'nothing typed'} is not traded in "
                                            f"{cfg['quote_asset']} on {cfg['exchange'].capitalize()}."}
    new = scanner_core.change_list(name, add, remove)
    done = f"Added {', '.join(add)}." if add else f"Removed {', '.join(remove)}."
    return {"ok": True, "lists": {"follow": new["follow"], "ignore": new["ignore"]},
            "message": f"{done} A running scanner uses it within a few seconds.{note}"}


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


def _history_file():
    return os.path.join(HERE, "scanner-admin.log")


def _record(action, ok, info):
    """
    One line per start, stop, on or off, so a change nobody remembers making can be
    traced: if the login entry is gone without an 'off' here, something else removed it.
    """
    line = (f"{time.strftime('%Y-%m-%d %H:%M:%S')} {ROLE} {action} {'ok' if ok else 'FAILED'} "
            f"running={info['running']} at_login={info['enabled']} pid={os.getpid()} parent={os.getppid()}\n")
    try:
        if os.path.getsize(_history_file()) > 200_000:
            os.replace(_history_file(), _history_file() + ".old")
    except OSError:
        pass
    try:
        with open(_history_file(), "a", encoding="utf-8") as f:
            f.write(line)
    except OSError:
        pass


def _last_change():
    """The last on/off that worked for this role, from the history."""
    try:
        with open(_history_file(), encoding="utf-8") as f:
            lines = f.read().splitlines()[-200:]
    except OSError:
        return None
    for line in reversed(lines):
        parts = line.split()
        if len(parts) > 4 and parts[2] == ROLE and parts[3] in ("on", "off") and parts[4] == "ok":
            return parts[3]
    return None


def _result(ok, message):
    return {"ok": ok, "message": message, "service": _service()}


def _do(action):
    """start / stop / restart / on / off, whatever the scope."""
    if action == "on":
        # Turning the scanner on means you want alerts, so a forgotten /off ends here.
        import scanner_core
        _remove(scanner_core.pause_file(_log_file(scanner_core.load_config())))
    if action == "restart" and not _service()["running"]:
        # Restarting would start it, but without what "on" also does (start at
        # login or boot), and nothing would say so.
        return _result(False, "The scanner is off, so there is nothing to restart. "
                              "Use Turn on: that also makes it start by itself.")
    scope = _scope()
    at_login, login_problem = False, "no systemd here"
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
        if action == "off":
            platform_support.login_disable(_admin_script())
        elif action == "on" and platform_support.login_supported():
            at_login, login_problem = platform_support.login_enable(
                _admin_script(), "--role", ROLE, "start")
    done = {"start": "Started.", "stop": "Stopped.", "restart": "Restarted.",
            "on": "Turned on.", "off": "Turned off."}[action]
    if action in ("start", "on", "restart"):
        import scanner_core
        note = scanner_core.warmup_note(scanner_core.load_config())
        done += f" {note}" if note else ""
    if action == "on" and scope == "process" and not at_login:
        done += f" (It will not start again by itself after a reboot: {login_problem}.)"
    if action == "on" and (scope == "user" or at_login):
        done += " It starts again when you log in."
    return _result(True, done)


def _do_recorded(action):
    result = _do(action)
    _record(action, result["ok"], result["service"])
    return result


COMMANDS = {"status": cmd_status, "get-config": cmd_get_config, "set-config": cmd_set_config,
            "edit-list": cmd_edit_list, "markets": cmd_markets,
            "set-telegram": cmd_set_telegram, "encrypt-existing": cmd_encrypt_existing,
            "test-telegram": cmd_test_telegram,
            "start": lambda: _do_recorded("start"), "stop": lambda: _do_recorded("stop"),
            "restart": lambda: _do_recorded("restart"), "on": lambda: _do_recorded("on"),
            "off": lambda: _do_recorded("off")}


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
        from telegram_commands import hide_token
        result = {"ok": False, "message": hide_token(e) or type(e).__name__}
    print(json.dumps(result))
    return 0 if result.get("ok") else 1


if __name__ == "__main__":
    sys.exit(main())
