"""
Regression tests for the scanner. No network, no Telegram.

    ./venv/bin/python tests/test_scanner.py

Runs in a throwaway temp folder, so your real config.json, database and logs
are never touched.
"""
import json
import os
import shutil
import sqlite3
import sys
import tempfile
import time
from datetime import datetime, timezone, timedelta

PROJECT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, PROJECT)
WORKDIR = tempfile.mkdtemp(prefix="scanner-tests-")
os.chdir(WORKDIR)
# Never touch the real key in ~/.config while testing.
os.environ["CRYPTO_SCANNER_KEY_FILE"] = os.path.join(WORKDIR, "keys", "secret.key")

import scanner_core as C  # noqa: E402

D = C.DEFAULT_CONFIG
T0 = datetime(2026, 1, 1, tzinfo=timezone.utc)


def ok(msg):
    print(f"PASS {msg}")


def make_scanner(cfg, name, sinks=None, label="PI"):
    base = {"log_to_console": False, "enable_telegram_alert": False,
            "notify_on_start": False, "store_every_seconds": 86400}
    base.update(cfg)
    with open("config.json", "w") as f:
        json.dump(base, f)
    C.Scanner.fetch_symbols = lambda self: None
    return C.Scanner(db_file=f"{name}.db", log_file=f"{name}.log", logger_name=name,
                     label="Test", sink_factories=sinks or [], default_alert_label=label)


class Collect(C.Notifier):
    name = "collect"
    got = []

    def __init__(self, config, logger):
        super().__init__(config, logger)
        self.batch_seconds = 0.05

    def deliver(self, batch):
        Collect.got.extend(batch)


def tick(sc, symbol, price, seconds):
    t = T0 + timedelta(seconds=seconds)
    sc.process_ticker({"symbol": symbol, "price": str(price),
                       "event_time_ms": int(t.timestamp() * 1000), "quote_volume": "1e9"})


def stop(sc):
    sc.db.stop()
    for s in sc.sinks:
        s.stop(timeout=2)


def test_defaults():
    assert (D["window_minutes"], D["alert_threshold_percent"]) == (60, 15.0)
    assert D["min_alert_interval_seconds"] == 3600 and D["min_quote_volume_24h"] == 100000.0
    assert D["require_new_high"] and D["notify_on_start"]
    assert D["exchange"] == "bitvavo" and D["quote_asset"] == ""
    assert D["store_snapshots"] is False and D["store_every_seconds"] == 300
    ok("defaults: bitvavo, 60 min / 15%, 1h cooldown, EUR 100k volume, new-high, start notice")


def test_config_validation():
    bad = {"alert_threshold_percent": "x", "window_minutes": 99999, "baseline_mode": "nope",
           "max_alerts_per_minute": 0, "max_popups_per_batch": 999}
    c = C.sanitize_config(bad)
    for k in bad:
        assert c[k] == D[k], (k, c[k])
    assert C.sanitize_config({"exchange": "bitvavo"})["quote_asset"] == "EUR"
    assert C.sanitize_config({"exchange": "binance"})["quote_asset"] == "USDC"
    assert C.sanitize_config({"exchange": "kraken"})["exchange"] == "bitvavo"
    assert C.sanitize_config({"alert_label": "-"})["alert_label"] == ""
    assert C.sanitize_config({"alert_label": " pi "})["alert_label"] == "PI"
    ok("config validation rejects junk; exchange and label normalised")


def test_adapters():
    bv, bn = C.BitvavoAdapter(), C.BinanceAdapter()
    want = [{"symbol": "BTC-EUR", "price": "1.5", "event_time_ms": 123, "quote_volume": "9"}]
    assert bv.parse_ticks({"event": "ticker24h", "data": [
        {"market": "BTC-EUR", "last": "1.5", "timestamp": 123, "volumeQuote": "9"}]}) == want
    assert bv.parse_ticks({"event": "subscribed"}) == []
    assert bn.parse_ticks([{"s": "BTCUSDC", "c": "1.5", "E": 123, "q": "9"}]) == [
        {"symbol": "BTCUSDC", "price": "1.5", "event_time_ms": 123, "quote_volume": "9"}]
    assert bv.subscribe_payload({"B-EUR", "A-EUR"})["channels"][0]["markets"] == ["A-EUR", "B-EUR"]
    assert bn.subscribe_payload({"X"}) is None
    ok("both exchange adapters normalise ticks and markets to one shape")


def test_alert_rule():
    Collect.got = []
    sc = make_scanner({"exchange": "bitvavo", "window_minutes": 5, "alert_threshold_percent": 5.0,
                       "min_alert_interval_seconds": 0, "min_quote_volume_24h": 0},
                      "rule", sinks=[Collect])
    sc.tracked_symbols = {"AAA-EUR"}

    for i in range(0, 400, 10):
        tick(sc, "AAA-EUR", 1.5, i)
    tick(sc, "AAA-EUR", 1.40, 410)
    tick(sc, "AAA-EUR", 1.484, 420)
    time.sleep(0.3)
    assert Collect.got == [], Collect.got
    ok("require_new_high blocks a bounce off a crash low")

    sc.price_history.pop("AAA-EUR")
    sc.last_alert_ts.clear()
    for i in range(0, 400, 10):
        tick(sc, "AAA-EUR", 1.5, i)
    tick(sc, "AAA-EUR", 1.50, 410)
    tick(sc, "AAA-EUR", 1.59, 420)
    time.sleep(0.3)
    assert len(Collect.got) == 1, Collect.got
    assert Collect.got[0]["title"] == "[PI] AAA-EUR  +6.00%"
    assert Collect.got[0]["text"].startswith("[PI] Bitvavo alert")
    ok("a real breakout alerts, tagged [PI] and named Bitvavo")
    stop(sc)


def test_startup_notice():
    Collect.got = []
    sc = make_scanner({"exchange": "bitvavo"}, "notice", sinks=[Collect])
    sc.tracked_symbols = {"A-EUR", "B-EUR"}
    sc._system_uptime_seconds = lambda: 47
    sc.send_startup_notice()
    time.sleep(0.3)
    assert "system rebooted (47s ago)" in Collect.got[0]["text"], Collect.got
    assert "Exchange: bitvavo" in Collect.got[0]["text"]
    Collect.got = []
    sc._system_uptime_seconds = lambda: 3 * 86400
    sc.send_startup_notice()
    time.sleep(0.3)
    assert "service restarted (system up 3d 0h)" in Collect.got[0]["text"]
    ok("startup notice tells a reboot apart from a crash/restart")
    stop(sc)


def test_bucketed_history():
    sc = make_scanner({"exchange": "bitvavo", "window_minutes": 1, "alert_threshold_percent": 5.0,
                       "min_alert_interval_seconds": 0}, "buckets")
    sc.tracked_symbols = {"X-EUR"}
    sc.emit_alert = lambda *a, **k: None
    for sec in range(600):
        tick(sc, "X-EUR", 1.0, sec)
    n = len(sc.price_history["X-EUR"])
    assert n <= 7, n
    ok(f"price history is bounded: {n} buckets for a 1-minute window after 600 ticks")

    sc.price_history.clear()
    for sec in range(70):
        tick(sc, "X-EUR", 0.90 if sec == 35 else 1.00, sec)
    assert min(b[1] for b in sc.price_history["X-EUR"]) == 0.90
    ok("a one-tick wick inside a bucket is kept as the window low")

    sc.price_history.clear()
    tick(sc, "X-EUR", 1.0, 100)
    tick(sc, "X-EUR", 2.0, 95)          # arrives late
    assert [b[0] for b in sc.price_history["X-EUR"]] == sorted(b[0] for b in sc.price_history["X-EUR"])
    ok("a late tick keeps the history in time order")
    stop(sc)


def test_shutdown_flush():
    sc = make_scanner({}, "flush")
    for i in range(300):
        sc.db.put({"action": "snapshot", "symbol": "ZZZ",
                   "event_time": (T0 + timedelta(seconds=i)).isoformat(), "price": float(i)})
    sc.db.stop()
    conn = sqlite3.connect("flush.db")
    assert conn.execute("select count(*) from price_snapshots where symbol='ZZZ'").fetchone()[0] == 300
    assert conn.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
    conn.close()
    for s in sc.sinks:
        s.stop(timeout=2)
    ok("shutdown flushes the write queue; WAL active")


def test_stop_while_reading():
    """A stop signal must not deadlock when it lands while a message is being read."""
    import signal
    import threading
    read_lock, closed = threading.Lock(), []

    class BusyApp:                      # stands in for WebSocketApp
        def __init__(self, *a, **k):
            pass

        def run_forever(self, **k):
            with read_lock:             # the main thread is reading a message
                signal.raise_signal(signal.SIGINT)
                time.sleep(0.2)
            time.sleep(0.5)

        def close(self):
            closed.append(read_lock.acquire(timeout=5))

    sc = make_scanner({}, "stopping")
    real, handlers = C.WebSocketApp, [signal.getsignal(s) for s in (signal.SIGINT, signal.SIGTERM)]
    C.WebSocketApp = BusyApp
    try:
        sc.run()
    finally:
        C.WebSocketApp = real
        signal.signal(signal.SIGINT, handlers[0])
        signal.signal(signal.SIGTERM, handlers[1])
    assert closed == [True], "closing waited for a lock the interrupted thread holds"
    ok("a stop signal in the middle of a message stops cleanly instead of hanging")


class FakeTelegram:
    """Stands in for the network: hands out prepared answers and records replies."""

    def __init__(self):
        self.answers, self.sent, self.asked = [], [], []

    def get(self, url, params=None, timeout=None):
        self.asked.append(params)
        return self.answers.pop(0)

    def post(self, url, json=None, timeout=None):
        self.sent.append(json)
        return Answer(200)


class Answer:
    def __init__(self, status, updates=()):
        self.status_code, self.updates = status, list(updates)

    def json(self):
        return {"ok": True, "result": self.updates}


def test_telegram_commands():
    from telegram_commands import CommandListener, hide_token
    Collect.got = []
    sc = make_scanner({"window_minutes": 5, "min_alert_interval_seconds": 0, "min_quote_volume_24h": 0,
                       "max_alerts_per_minute": 7}, "commands", sinks=[Collect])
    sc.tracked_symbols = {"AAA-EUR"}
    net = FakeTelegram()
    bot = CommandListener(sc, "1:x", "555")
    bot.session = net

    def say(text, chat=555, age=0):
        net.sent.clear()
        net.answers.append(Answer(200, [{"update_id": 9, "message": {
            "chat": {"id": chat}, "text": text, "date": time.time() - age}}]))
        assert bot.poll() == 0
        return net.sent[0]["text"] if net.sent else None

    def breakout():
        Collect.got = []
        sc.price_history.clear()
        sc.last_alert_ts.clear()
        for i in range(0, 400, 10):
            tick(sc, "AAA-EUR", 1.0, i)
        tick(sc, "AAA-EUR", 1.2, 410)
        time.sleep(0.2)
        return len(Collect.got)

    assert say("/off", chat=666) is None and not sc.is_paused()
    assert say("/off", age=4000) is None and not sc.is_paused()
    assert say("hello") is None
    assert bot.offset == 10, "a handled message must not come back"
    ok("commands: strangers, old messages and ordinary text are ignored")

    assert breakout() == 1
    assert "off" in say("/off") and breakout() == 0
    again = C.Scanner(db_file="commands.db", log_file="commands.log", logger_name="commands", label="Test")
    assert again.is_paused(), "a restart must not undo /off"
    stop(again)
    assert "Alerts are off" in say("/status")
    assert say("/on@MyBot") == "[PI] Alerts are on." and breakout() == 1
    assert say("/on") == "[PI] Alerts were already on."
    ok("commands: /off stops alerts, survives a restart, /on brings them back at once")

    assert "until" in say("/OFF 10") and 590 < sc.pause_left() <= 600 and not sc.pause_expired()
    sc.paused_until = time.time() - 1
    assert breakout() == 1, "alerts must resume by themselves"
    assert sc.pause_expired() and not sc.pause_expired() and not os.path.exists(sc.pause_file)
    for bad in ("/off 0", "/off -5", "/off nan", "/off soon", "/off 99999999"):
        assert "Not changed" in say(bad) and not sc.is_paused(), bad
    ok("commands: /off 10 ends by itself; nonsense times are refused")

    assert "+25%" in say("/set 25") and breakout() == 0
    saved = C.load_config()
    assert saved["alert_threshold_percent"] == 25.0 and saved["max_alerts_per_minute"] == 7
    assert "+7.5%" in say("/set 7,5%") and breakout() == 1
    for bad in ("/set 0", "/set 500", "/set nan", "/set", "/set abc", "/set 1 2"):
        say(bad)
        assert sc.config["alert_threshold_percent"] == 7.5, bad
    ok("commands: /set works at once, is saved, and refuses nonsense")

    status = say("/status")
    assert "+7.5% within 5 min" in status and "Markets: 1 EUR on Bitvavo" in status and "24 hours:" in status
    assert "/set 15" in say("/help")
    net.answers += [Answer(409), Answer(409), Answer(500), Answer(401)]
    assert [bot.poll() for _ in range(4)] == [300, 300, 30, None]
    assert open("commands.log", encoding="utf-8").read().count("another program is listening") == 1
    ok("commands: /status and /help; a shared bot or bad token is handled calmly")

    secret = "123456789" + ":" + "FAKE" * 8
    assert "FAKE" not in hide_token(f"Max retries exceeded with url: /bot{secret}/getUpdates")
    ok("the bot token is kept out of error messages")
    stop(sc)


def test_reconnect_backoff():
    import threading
    sc = make_scanner({"reconnect_delay_seconds": 5, "reconnect_delay_max_seconds": 60}, "backoff")
    plan = ["fail"] * 7 + ["ok", "fail", "fail"]
    waits, main = [], threading.current_thread()
    real_wait = sc.stop_event.wait

    def wait(seconds=None):
        if threading.current_thread() is not main:
            return real_wait(seconds)
        waits.append(seconds)
        return False

    class FlakyApp:                     # behaves like WebSocketApp without a network
        def __init__(self, url, on_open, on_message, on_error, on_close):
            self.on_open, self.on_error, self.on_close = on_open, on_error, on_close

        def run_forever(self, **k):
            if plan.pop(0) == "ok":
                self.on_open(self)
            else:
                self.on_error(self, OSError("getaddrinfo failed"))
            self.on_close(self)
            if not plan:
                sc.stop_event.set()
            return True                 # what run_forever returns after an error

    sc.stop_event.wait, real = wait, C.WebSocketApp
    C.WebSocketApp = FlakyApp
    try:
        sc.run()
    finally:
        C.WebSocketApp = real
    assert waits == [5, 10, 20, 40, 60, 60, 60, 5, 5, 10], waits
    log = open("backoff.log", encoding="utf-8").read()
    assert log.count("getaddrinfo failed") == 2 and log.count("Cannot connect") == 2, log
    assert "Connection back after 7 failed attempts" in log
    ok("an outage waits longer after each failed attempt (up to 60s) and is logged once")


def test_warmup_note():
    note = lambda **c: C.warmup_note({**D, **c})
    assert note() == "No alerts for about an hour while the window fills."
    assert note(window_minutes=30) == "No alerts for about 27 minutes while the window fills."
    assert note(window_minutes=1) == "No alerts for about 1 minute while the window fills."
    assert note(window_minutes=240) == "No alerts for about 4 hours while the window fills."
    assert note(require_full_window=False) == ""
    ok("the warm-up message follows the real time window")


def test_restart_when_off():
    folder = _admin_copy("admin-restart")
    for f in ("scanner_headless.py", "scanner_desktop.py", "desktop_notify.py"):
        shutil.copy(os.path.join(PROJECT, f), folder)
    os.environ["CRYPTO_SCANNER_UNIT"] = "crypto-scanner-test-restart.service"
    os.environ["CRYPTO_SCANNER_LOGIN_NAME"] = "crypto-scanner-test-restart"
    r = _admin(["--role", "headless", "restart"], folder=folder)
    assert not r["ok"] and "Turn on" in r["message"] and not r["service"]["running"], r
    assert not os.path.exists(os.path.join(folder, "scanner-headless.pid"))
    history = open(os.path.join(folder, "scanner-admin.log"), encoding="utf-8").read()
    assert " headless restart FAILED running=False" in history, history
    ok("restart refuses a scanner that is off, instead of starting it half")


def _import_admin():
    """scanner_admin moves into its own folder when imported; come back to the temp folder."""
    import scanner_admin
    os.chdir(WORKDIR)
    return scanner_admin


def test_login_entry_missing():
    A = _import_admin()
    folder = _admin_copy("admin-history")
    A.HERE, A.ROLE = folder, "desktop"
    try:
        assert A._last_change() is None
        for action in ("on", "off", "on"):
            A._record(action, True, {"running": True, "enabled": True})
        A._record("off", False, {"running": True, "enabled": True})
        A._record("start", True, {"running": True, "enabled": True})
        A.ROLE = "headless"
        A._record("off", True, {"running": False, "enabled": False})
        A.ROLE = "desktop"
        assert A._last_change() == "on", "failed attempts, starts and other roles don't count"
    finally:
        A.HERE, A.ROLE = PROJECT, "headless"
    ok("on/off history: the window can tell a removed login entry from one never added")


def test_editor():
    import config_editor as E
    assert E.CHOICES["exchange"] == ("binance", "bitvavo")
    keys = [f[0] for f in E.FIELDS]
    assert "store_snapshots" in keys and "exchange" in keys and len(keys) == len(set(keys))
    assert all(k in D for k in keys), [k for k in keys if k not in D]
    ok("editor offers both exchanges and only real settings")


def test_secrets_store():
    import secrets_store as S
    # Assembled at runtime so no token-shaped literal sits in the repository,
    # where secret scanners would flag it.
    tok, chat = "123456789" + ":" + "FAKE" * 8 + "4321", "5550001234"
    S.write_env({"TELEGRAM_BOT_TOKEN": tok, "TELEGRAM_CHAT_ID": chat}, "s.env")
    assert S.describe("s.env")["plain"] and not S.describe("s.env")["encrypted"]
    assert S.encrypt_existing("s.env") is True
    raw = open("s.env").read()
    assert tok not in raw and chat not in raw and "_ENC=" in raw
    assert S.load_credentials("s.env") == (tok, chat)
    if os.name != "nt":          # Windows has no such modes; the key sits in the user's profile
        assert oct(os.stat("s.env").st_mode & 0o777) == "0o600"
        assert oct(os.stat(S.key_file()).st_mode & 0o777) == "0o600"
    d = S.describe("s.env")
    assert d["encrypted"] and d["token_last4"] == "4321" and d["chat_last4"] == "1234"
    assert tok not in json.dumps(d) and S.mask(tok).endswith("4321") and tok[:-4] not in S.mask(tok)
    ok("credentials: encrypted at rest, decrypt back, files private, only last 4 exposed")

    try:
        S.save_credentials("nope", "abc", "s.env")
        raise AssertionError("invalid input was accepted")
    except ValueError:
        pass
    assert S.load_credentials("s.env") == (tok, chat)
    ok("credentials: invalid input rejected and leaves the saved copy intact")

    from cryptography.fernet import Fernet
    good = open(S.key_file(), "rb").read()
    open(S.key_file(), "wb").write(Fernet.generate_key())
    try:
        S.load_credentials("s.env")
        raise AssertionError("wrong key accepted")
    except RuntimeError as e:
        assert "does not match" in str(e)
    open(S.key_file(), "wb").write(good)
    ok("credentials: a wrong key gives a clear error, not a blank one")


def _admin(args, payload=None, folder=None):
    import subprocess
    folder = folder or WORKDIR
    r = subprocess.run([sys.executable, os.path.join(folder, "scanner_admin.py")] + args,
                       input=json.dumps(payload) if payload is not None else None,
                       capture_output=True, text=True, cwd=folder)
    return json.loads(r.stdout.strip().splitlines()[-1])


def _admin_copy(name):
    folder = os.path.join(WORKDIR, name)
    os.makedirs(folder, exist_ok=True)
    for f in ("scanner_core.py", "platform_support.py", "telegram_commands.py", "secrets_store.py", "scanner_admin.py", "config_editor.py"):
        shutil.copy(os.path.join(PROJECT, f), folder)
    return folder


def test_admin_settings():
    folder = _admin_copy("admin-settings")
    with open(os.path.join(folder, "config.json"), "w") as f:
        json.dump({"window_minutes": 30}, f)
    r = _admin(["--role", "desktop", "set-config"],
               {"changes": {"window_minutes": 99999, "exchange": "kraken", "alert_threshold_percent": 12}},
               folder)
    assert r["config"]["window_minutes"] == 30, r            # current value kept, not the default
    assert r["config"]["exchange"] == "bitvavo" and r["config"]["alert_threshold_percent"] == 12.0
    assert set(r["rejected"]) == {"window_minutes", "exchange"} and "kept 30" in r["rejected"]["window_minutes"]
    g = _admin(["get-config"], folder=folder)
    assert g["ok"] and len(g["fields"]) >= 25 and "exchange" in g["choices"]
    assert r["warmup"] == "No alerts for about 27 minutes while the window fills.", r["warmup"]
    ok("settings: refused values keep their current value; the window gets the full form")


def test_admin_unit_ownership():
    scanner_admin = _import_admin()
    folder = _admin_copy("admin-unit")
    unit = os.path.join(WORKDIR, "u.service")
    with open(unit, "w") as f:
        f.write(f"[Service]\nWorkingDirectory={folder}\n")
    scanner_admin.HERE = folder
    assert scanner_admin._unit_is_ours(unit)
    scanner_admin.HERE = os.path.join(WORKDIR, "somewhere-else")
    assert not scanner_admin._unit_is_ours(unit)
    ok("a service only counts if it runs this folder, never another install's")


def test_process_identity():
    import subprocess
    import platform_support as P
    p = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
    try:
        time.sleep(0.5)
        first = P.process_identity(p.pid)
        assert first and P.process_identity(p.pid) == first
        assert p.poll() is None, "checking a process must not disturb it"
    finally:
        p.kill()
        p.wait()
    assert P.process_identity(p.pid) is None
    assert P.uptime_seconds() > 0
    ok("a running process is recognised, left alone, and seen to be gone afterwards")


def test_login_entry():
    import platform_support as P
    if not P.login_supported():
        return ok("login entry: skipped, Linux uses systemd")
    P.LOGIN_NAME = "crypto-scanner-test"
    script = os.path.join(WORKDIR, "with space", "scanner_admin.py")
    other = os.path.join(WORKDIR, "other", "scanner_admin.py")
    try:
        assert not P.login_enabled(script)
        assert P.login_enable(script, "--role", "desktop", "start") == (True, "")
        assert P.login_enabled(script) and P.login_command()[1:] == [script, "--role", "desktop", "start"]
        assert not P.login_enabled(other) and not P.login_enable(other, "start")[0]
        P.login_disable(other)
        assert P.login_enabled(script), "another install removed our entry"
    finally:
        P.login_disable(script)
    assert P.login_command() is None
    ok("login entry: added, recognised as ours, protected from other installs, removed")


def test_mac_popup_script():
    if sys.platform != "darwin":
        return ok("macOS popup script: skipped, not macOS")
    import subprocess
    from desktop_notify import MAC_POPUP
    r = subprocess.run(["osacompile", "-o", "popup.scpt", "-e", MAC_POPUP], capture_output=True, text=True)
    assert r.returncode == 0, r.stderr
    ok("macOS popup script compiles")


if __name__ == "__main__":
    try:
        for name, fn in list(globals().items()):
            if name.startswith("test_") and callable(fn):
                fn()
                # Every test must leave the project folder alone.
                # realpath: on macOS the temp folder sits behind a symlink (/var -> /private/var).
                assert os.path.realpath(os.getcwd()) == os.path.realpath(WORKDIR), \
                    f"{name} left the temporary folder"
        print("\nALL TESTS PASSED")
    finally:
        os.chdir(PROJECT)
        shutil.rmtree(WORKDIR, ignore_errors=True)
