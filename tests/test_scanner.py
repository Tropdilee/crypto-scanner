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
            "notify_on_start": False, "alert_trend": False, "store_every_seconds": 86400}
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
    assert Collect.got[0]["text"].startswith(C.RISE_SIGN + " [PI] Bitvavo alert")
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


def test_markets():
    """The choices in the manager window, from the exchange's own answer."""
    A = _import_admin()
    markets = [{"market": f"{c}-{q}", "base": c, "quote": q, "status": s} for c, q, s in (
        ("BTC", "EUR", "trading"), ("ETH", "EUR", "trading"), ("OLD", "EUR", "halted"),
        ("ETH", "BTC", "trading"), ("BTC", "USDC", "trading"), ("X Y", "EUR", "trading"))]
    prices = [{"market": m, "price": p} for m, p in (
        ("BTC-EUR", "50000"), ("ETH-EUR", "2500"), ("ETH-BTC", "0.05"), ("BTC-USDC", "60000"), ("GONE-EUR", None))]
    answers = {"/markets": markets, "/ticker/price": prices}
    real, asked = (A._ask, A._read_stdin_json), {}

    def ask(request):
        answer = answers["/" + request[0].split("/v2/")[1]]
        if answer is None:
            raise OSError("down")
        return answer

    A._ask, A._read_stdin_json = ask, lambda: asked
    try:
        r = A.cmd_markets()
        assert r["ok"] and r["default"] == "EUR", r
        assert r["coins"] == {"EUR": ["BTC", "ETH"], "BTC": ["ETH"], "USDC": ["BTC"]}, r["coins"]
        assert {q: round(v, 6) for q, v in r["rates"].items()} == {"EUR": 1.0, "BTC": 0.00002, "USDC": 1.2}, r["rates"]
        answers["/ticker/price"] = None
        assert A.cmd_markets()["rates"] == {} and A.cmd_markets()["coins"]["EUR"] == ["BTC", "ETH"]
        answers["/markets"] = None
        assert not A.cmd_markets()["ok"] and A._known_coins(C.sanitize_config({})) is None
        asked["exchange"] = "nope"
        assert "unknown exchange" in A.cmd_markets()["message"]
    finally:
        A._ask, A._read_stdin_json = real
    info = {"symbols": [{"symbol": "ETHBTC", "baseAsset": "ETH", "quoteAsset": "BTC", "status": s,
                         "isSpotTradingAllowed": a} for s, a in (("TRADING", True), ("BREAK", True), ("TRADING", False))]}
    assert C.BinanceAdapter().parse_pairs(info) == [("ETHBTC", "ETH", "BTC")]
    assert C.BinanceAdapter().parse_markets(info, "BTC") == {"ETHBTC"} and not C.BinanceAdapter().parse_markets(info, "EUR")
    ok("markets: quote assets and coins to choose from, with the volume converted")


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


def _days(*closes, start=0):
    """Daily candles from old to new; the last one is today (day 100)."""
    import trend as T
    first = 100 - len(closes) + 1
    return [((first + i) * T.DAY_MS, c, c) for i, c in enumerate(closes) if c is not None], 100 * T.DAY_MS + 5


def test_trend():
    import trend as T
    rows, now = _days(10, 10, 11, 12, 11, 12, 13, 14, 20)
    info = T.analyse(rows, 20.0, now)
    assert info["label"] == "rising" and round(info["change"]) == 40 and info["up"] == 5, info
    assert T.trend_lines(info) == ["7 days before today: rising, +40.0%, 5 of 7 days up", "8 days: new high"]
    flat, now = _days(10, 10, 10, 10, 10, 10, 10, 10, 12)
    assert T.analyse(flat, 12.0, now)["label"] == "sideways", "today's jump must not count as a trend"
    down, now = _days(20, 19, 18, 17, 16, 15, 14, 13, 15)
    info = T.analyse(list(reversed(down)), 15.0, now)
    assert info["label"] == "falling" and T.trend_lines(info)[1] == "8 days: 25% below the high", info
    ok("trend: rising, falling and sideways, without counting today's jump")

    gap, now = _days(10, None, None, 11, None, None, None, 12, 13)
    info = T.analyse(gap, 13.0, now)
    assert info["days"] == 8 and round(info["change"]) == 20 and info["up"] == 2, info
    stale, now = _days(10, 10, 10, 10, 10, 10, 10, 9, None)
    assert T.analyse(stale, None, now)["price"] == 9
    new, now = _days(1, 2, 3)
    assert "too new" in T.trend_lines(T.analyse(new, 3.0, now))[0]
    first_day, now = _days(5)
    assert T.trend_lines(T.analyse(first_day, 5.0, now)) == ["Trend: too new, about 0 full days of prices"]
    assert T.analyse([], 1.0) is None
    assert T.overview_line("ABC", None, "EUR") == "ABC: no prices available"
    assert C.BitvavoAdapter().parse_daily_candles([[5, "1", "3", "1", "2", "9"]]) == [(5, 3.0, 2.0)]
    ok("trend: days without trades, new coins and missing prices")


def test_lists():
    import trend as T
    assert [T.base_coin(s, "EUR") for s in ("btc-eur", "BTC", "EUR", "BTCEUR")] == ["BTC", "BTC", "EUR", "BTC"]
    c = C.sanitize_config({"follow": ["xrp", "BTC-EUR", "BTC", "$$"], "ignore": "ADA, btc", "follow_summary_time": "8:05"})
    assert c["follow"] == ["XRP"] and c["ignore"] == ["ADA", "BTC"] and c["follow_summary_time"] == "08:05", c
    assert C.sanitize_config({"follow": 5, "follow_summary_time": "25:00"})["follow"] == []
    assert C.sanitize_config({"follow_summary_time": "25:00"})["follow_summary_time"] == "09:00"
    assert C.sanitize_config({"follow_summary_time": "OFF"})["follow_summary_time"] == "off"
    assert D["follow"] == [] and D["ignore"] == []

    Collect.got = []
    sc = make_scanner({"window_minutes": 5, "min_alert_interval_seconds": 0, "alert_threshold_percent": 15,
                       "follow_threshold_percent": 8, "min_quote_volume_24h": 1000}, "lists", sinks=[Collect])
    sc.tracked_symbols = {"AAA-EUR"}

    def jump(percent, volume="1e9"):
        Collect.got = []
        sc.price_history.clear()
        sc.last_alert_ts.clear()
        sc.rate_limiter.events.clear()
        for i in range(0, 400, 10):
            tick(sc, "AAA-EUR", 1.0, i)
        t = T0 + timedelta(seconds=410)
        sc.process_ticker({"symbol": "AAA-EUR", "price": str(1 + percent / 100), "quote_volume": volume,
                           "event_time_ms": int(t.timestamp() * 1000)})
        time.sleep(0.2)
        return len(Collect.got)

    assert jump(10) == 0 and jump(16) == 1 and jump(16, "5") == 0
    sc.edit_list("follow", add=["AAA"])
    assert jump(10) == 1 and "You follow AAA (alerts from +8%)" in Collect.got[0]["text"]
    assert jump(10, "5") == 1 and jump(7) == 0
    sc.edit_list("ignore", add=["AAA"])
    assert sc.config["follow"] == [] and jump(50) == 0
    sc.edit_list("ignore", remove=["AAA"])
    assert jump(10) == 0 and jump(16) == 1
    ok("follow alerts sooner, ignore never, and a coin is only ever on one list")

    C.change_list("ignore", add=["AAA"])                       # as the manager window does
    os.utime("config.json", (1, 1))                            # surely another time stamp
    sc.reload_lists()
    assert sc.config["ignore"] == ["AAA"] and jump(50) == 0
    with open("config.json", "w") as f:
        f.write("{ half a fi")
    sc.reload_lists()
    assert sc.config["ignore"] == ["AAA"]
    assert "could not be saved" in sc.set_threshold(9), "a broken file must not be replaced by the defaults"
    assert open("config.json").read() == "{ half a fi"
    ok("lists changed elsewhere are used without a restart; a broken config.json is left alone")
    stop(sc)


def test_trend_relay():
    import trend as T
    Collect.got = []
    sc = make_scanner({"alert_trend": True}, "relay", sinks=[Collect])
    rows, now = _days(10, 10, 11, 12, 11, 12, 13, 14, 20)

    class Net:
        calls = 0

        def get(self, url, params=None, timeout=None):
            Net.calls += 1
            assert url.endswith("/AAA-EUR/candles") and params["interval"] == "1d" and timeout <= 5
            raise OSError("exchange is down")

    sc.relay.reader.session = Net()
    began = time.monotonic()
    for _ in range(3):
        sc.emit_alert("AAA-EUR", datetime.now(timezone.utc), 1.0, 1.2, 20.0, 1e6)
    assert time.monotonic() - began < 0.2, "the price feed must not wait for the trend"
    time.sleep(1)
    assert len(Collect.got) == 3 and "days" not in Collect.got[0]["text"] and Net.calls == 1
    ok("trend: when the exchange is down, alerts still arrive, without waiting each time")

    sc.relay.reader.read = lambda symbol, price=None: T.analyse(rows, price, now)
    time.sleep(2.2)                                            # the alerts above reach the database
    Collect.got = []
    sc.emit_alert("AAA-EUR", datetime.now(timezone.utc), 1.0, 20.0, 20.0, 1e6)
    time.sleep(0.7)
    text = Collect.got[0]["text"]
    assert "7 days before today: rising, +40.0%" in text and "Earlier alerts in 30 days: 3" in text, text
    assert "rising +40%" in Collect.got[0]["body"]
    ok("trend: the alert shows the trend, the high and earlier alerts")
    sc.relay.stop()
    stop(sc)


def test_overview():
    import trend as T
    sc = make_scanner({"follow": ["AAA", "BBB", "GONE"], "follow_summary_time": "09:00"}, "overview")
    sc.tracked_symbols = {"AAA-EUR", "BBB-EUR"}
    sent, up = [], _days(10, 10, 11, 12, 11, 12, 13, 14, 20)
    sc.sinks[0].enabled, sc.sinks[0].send = True, sent.append

    class Reader:
        answer = None

        def read(self, symbol, price=None):
            return self.answer

    reader, at = Reader(), lambda h, d=1: datetime(2026, 1, d, h, 30)
    assert not sc.send_overview_if_due(reader, at(8))
    assert not sc.send_overview_if_due(reader, at(10)) and not sent, "no prices at all: try again later"
    sc.overview_retry = 0
    reader.answer = T.analyse(up[0], None, up[1])
    sc.pause()
    assert not sc.send_overview_if_due(reader, at(10))
    sc.resume()
    assert sc.send_overview_if_due(reader, at(10)) and not sc.send_overview_if_due(reader, at(11))
    text = sent[0]["text"]
    assert "AAA: 20 EUR | today +42.9% | 7 days rising +40.0% | new high" in text and "GONE: not traded" in text, text
    assert sc.send_overview_if_due(reader, at(9, 2)) and len(sent) == 2
    ok("daily overview: once a day, late if needed, not while paused")

    big = C.TelegramNotifier(sc.config, sc.logger)
    batch = [{"text": "x" * 500, "coin": f"C{i}"} for i in range(20)]
    assert len(big._format(batch)) < 4096 and "more." in big._format(batch)
    rows = big._buttons([{"text": "", "coin": "AAA"}, {"text": "", "coin": "ZZZ"}, {"text": ""}])["inline_keyboard"]
    assert [b["callback_data"] for r in rows for b in r] == ["unfollow AAA", "ignore AAA", "follow ZZZ", "ignore ZZZ"]
    ok("a wave of alerts stays within Telegram's size limit; alerts carry the right buttons")
    stop(sc)


def test_results_measuring():
    import results as R
    at = 1000 * R.DAY_MS + 7 * R.HOUR_MS + 123                 # in the middle of a candle
    first = at - at % R.STEP_MS
    rows = [(first, 99.0, 0.1, 50.0),                          # holds the rise itself: must not count
            (first + R.STEP_MS, 12.0, 9.0, 11.0),
            (first + R.HOUR_MS, 30.0, 8.0, 20.0),              # ends after the first hour
            (first + R.DAY_MS - R.STEP_MS, 9.0, 7.0, 8.0),
            (first + R.DAY_MS, 99.0, 0.1, 77.0)]               # ends after 24 hours
    assert R.after_alert(list(reversed(rows)), at, 10.0) == {
        "price_1h": 11.0, "price_24h": 8.0, "high_24h": 30.0, "low_24h": 7.0}
    assert R.after_alert(rows[2:3], at, 10.0)["price_1h"] == 10.0 and R.after_alert([], at, 10.0) == {}
    ok("results: prices after 1 and 24 hours, without the rise itself")

    sc = make_scanner({}, "measure")
    now = datetime.now(timezone.utc)
    for symbol, hours in (("AAA-EUR", 30), ("GONE-EUR", 29), ("NEW-EUR", 5)):
        sc.db.put({"action": "alert", "symbol": symbol, "event_time": (now - timedelta(hours=hours)).isoformat(),
                   "baseline_price": 8.0, "current_price": 10.0, "change_percent": 25.0, "message": "Window: 60 min (lowest)"})
    time.sleep(2.8)

    class Reply:
        def __init__(self, status_code, rows):
            self.status_code, self.json = status_code, lambda: rows

        def raise_for_status(self):
            assert self.status_code == 200

    class Net:
        down = True

        def get(self, url, params=None, timeout=None):
            if self.down:
                raise OSError("exchange is down")
            if "GONE" in url:
                return Reply(400, {"errorCode": 205})
            step = R.DAY_MS if params["interval"] == "1d" else R.STEP_MS
            first = params["start"] - params["start"] % step + step
            return Reply(200, [[ts, "10", "12", "9", "11", "1"] for ts in range(first, params["end"], step)])

    m = R.Measurer(sc.exchange, sc.db_file, sc.logger, sc.db.put, sc.stop_event)
    m.session = Net()
    try:
        m.round()
        raise AssertionError("must report that the exchange is down")
    except OSError:
        pass
    m.session.down = False
    assert m.round() == 2, "one day old: two; the third must wait"
    time.sleep(2.8)
    assert m.round() == 0, "nothing is measured twice"
    rows, waiting = R.load(sc.db_file)
    assert waiting == 1 and [r["trend"] for r in rows] == ["sideways", None], rows
    assert round(rows[0]["after_1h"]) == 10 and rows[1]["after_24h"] is None and rows[0]["window"] == 60
    text = sc.results_text()
    assert "1 measured" in text and "1 waiting" in text and "1 left out: no prices" in text, text
    ok("results: measured a day later, retried after an outage, delisted coins do not block it")
    stop(sc)


def test_results_verdict():
    import results as R

    def alerts(trend, higher, lower, start=0):
        return [{"symbol": f"{trend}{i}", "ms": start, "trend": trend, "after_1h": 1.0,
                 "after_24h": 5.0 if i < higher else -5.0} for i in range(higher + lower)]

    assert "Too early" in R.verdict([]) and "Too early" in R.verdict(alerts("rising", 29, 0) + alerts("falling", 0, 50))
    assert "No clear difference" in R.verdict(alerts("rising", 20, 20) + alerts("falling", 18, 22))
    assert "No clear difference" in R.verdict(alerts("rising", 40, 0) + alerts("sideways", 40, 0))
    assert "seems to be a difference" in R.verdict(alerts("rising", 35, 5) + alerts("sideways", 15, 25))
    repeat = [{"symbol": "A", "ms": h * R.HOUR_MS} for h in (0, 2, 23, 24, 30, 49)]
    assert [a["ms"] // R.HOUR_MS for a in R.independent(repeat)] == [0, 24, 49]
    ok("results: no verdict on few alerts or on a difference that can be chance")


def test_falls():
    Collect.got = []
    sc = make_scanner({"window_minutes": 5, "min_alert_interval_seconds": 3600, "min_quote_volume_24h": 1000,
                       "alert_threshold_percent": 15, "fall_threshold_percent": 10, "follow_threshold_percent": 8,
                       "max_alerts_per_minute": 100}, "falls", sinks=[Collect])
    sc.tracked_symbols = {"AAA-EUR"} | {f"C{i}-EUR" for i in range(80)}

    def move(*prices, symbol="AAA-EUR", fresh=True, volume="1e9"):
        """Five minutes at 1.0, then these prices ten seconds apart. -> the alerts"""
        Collect.got = []
        if fresh:
            sc.last_alert_ts.clear()
            sc.last_fall_ts.clear()
            sc.fall_times.clear()
        sc.price_history.clear()
        for i, price in enumerate([1.0] * 40 + list(prices)):
            t = T0 + timedelta(seconds=i * 10)
            sc.process_ticker({"symbol": symbol, "price": str(price), "quote_volume": volume,
                               "event_time_ms": int(t.timestamp() * 1000)})
        time.sleep(0.2)
        return Collect.got

    assert D["alert_on"] == "rises" and sc.rule_text() == "+15%"
    assert move(0.5) == [], "falls are off unless asked for"
    sc.config["alert_on"] = "both"
    assert sc.rule_text() == "+15% or -10%" and sc.follow_text() == "+8% or -8%"
    assert move(0.91) == [] and move(0.88, volume="5") == []
    alert, = move(0.88)
    assert alert["title"] == "[PI] AAA-EUR  -12.00%" and alert["change_percent"] < 0
    assert alert["text"].startswith(C.FALL_SIGN) and "\nFall: 12.00%\nWindow: 5 min (highest)" in alert["text"], alert
    alert, = move(1.2)
    assert alert["text"].startswith(C.RISE_SIGN) and "\nRise: 20.00%\nWindow: 5 min (lowest)" in alert["text"], alert
    ok("falls: off by default, own percentage, recognisable, and rises look the same as before")

    assert move(1.5, 1.2) and [a["change_percent"] > 0 for a in Collect.got] == [True], "coming back from a spike is no fall"
    assert [a["change_percent"] > 0 for a in move(0.8, 0.98)] == [False], "a bounce is no rise"
    assert [a["change_percent"] > 0 for a in move(0.8, 0.7, 1.3)] == [False, True], "one alert per coin per direction"
    assert move(0.7, fresh=False) == []
    sc.config["alert_on"] = "falls"
    assert move(1.5) == [] and len(move(0.8)) == 1 and sc.rule_text() == "-10%"
    sc.config["follow"] = ["AAA"]
    assert "alerts from -8%" in move(0.91, volume="5")[0]["text"]
    sc.config["follow"], sc.config["ignore"] = [], ["AAA"]
    assert move(0.5) == []
    sc.config["ignore"] = []
    ok("falls: spikes and bounces are filtered, follow and ignore work for falls too")

    sc.fall_times.clear()
    crash = []
    for i in range(80):
        crash += list(move(0.85 - i / 1000, symbol=f"C{i}-EUR", fresh=False)) if i < 7 else []
        if i >= 7:
            sc.emit_alert(f"C{i}-EUR", T0, 1.0, 0.85 - i / 1000, -15 - i / 10, 1e9, hold=True)
    assert len(crash) == C.FALLS_SHOWN, len(crash)
    Collect.got = []
    assert not sc.flush_falls(), "first wait for more"
    assert sc.flush_falls(force=True) and not sc.flush_falls(force=True)
    time.sleep(0.2)
    one, = Collect.got
    assert "75 more coins fell fast" in one["title"] and "\nC79 -22.9% to 0.771\nC78 " in one["text"], one
    assert "... and 15 more." in one["text"] and len(one["text"]) < 4096
    time.sleep(2.5)
    assert sc.count_alerts(36500) >= 80, "combined falls are stored and measured too"
    sc.held_falls = [{"coin": "X"}]
    sc.pause()
    assert not sc.flush_falls(force=True) and not sc.held_falls
    ok("falls: in a crash five separate alerts, then one message for all the others")
    stop(sc)


def test_fall_settings():
    from telegram_commands import CommandListener
    assert C.sanitize_config({"alert_on": "BOTH"})["alert_on"] == "both"
    assert C.sanitize_config({"alert_on": 5, "fall_threshold_percent": 100})["alert_on"] == "rises"
    sc = make_scanner({"alert_threshold_percent": 15}, "fallset")
    bot = CommandListener(sc, "1:x", "555")
    assert "start at +15%. " in bot.do_set([]) and "/set -10" in bot.do_set([])
    assert "+15% or -10% within" in bot.do_set(["-10"]) and "was +15% or -10%" in bot.do_set(["-10%"])
    saved = C.load_config()
    assert (saved["alert_on"], saved["fall_threshold_percent"], saved["alert_threshold_percent"]) == ("both", 10.0, 15.0)
    assert "still +15% or -10%" in bot.do_set(["-100"]) and "still" in bot.do_set(["0"])
    assert "at -10% within" in bot.do_alerts(["falls"]) and "/alerts both" in bot.do_alerts([])
    assert "/alerts both" in bot.do_alerts(["sideways"]) and C.load_config()["alert_on"] == "falls"
    assert "+20% or -10%" in bot.do_set(["20"]), "asking for a rise turns rises on"
    assert "Alert: +20% or -10% within" in sc.status_text()
    ok("commands: /set -10 and /alerts work at once, are saved, and refuse nonsense")

    C.save_config({**C.load_config(), "alert_on": "rises"})     # as the manager window does
    os.utime("config.json", (1, 1))
    sc.reload_lists()
    assert sc.config["alert_on"] == "rises"
    ok("rises, falls or both can be changed without a restart")
    stop(sc)


def test_fall_results():
    import results as R
    sc = make_scanner({}, "fallresults")
    now = datetime.now(timezone.utc)
    for i, change in enumerate((20.0, 16.0, -18.0, -12.0)):
        sc.db.put({"action": "alert", "symbol": f"S{i}-EUR", "event_time": (now - timedelta(days=3)).isoformat(),
                   "baseline_price": 1.0, "current_price": 1.0, "change_percent": change, "message": "Window: 60 min (x)"})
        sc.db.put({"action": "outcome", "alert_id": i + 1, "trend": "rising", "price_1h": 1.1, "price_24h": 1.2})
    time.sleep(2.8)
    text = R.summary(sc.db_file, 60, 15.0, 15.0)
    assert "After a rise (+15% within 60 min): 2 measured" in text, text
    assert "After a fall (-15% within 60 min): 1 measured" in text and "1 left out: made with other" in text, text
    assert "After a fall (all settings): 2 measured" in R.summary(sc.db_file)
    ok("results: what follows a fall is kept apart from what follows a rise")
    stop(sc)


def test_list_commands():
    from telegram_commands import CommandListener
    sc = make_scanner({}, "listcmd")
    sc.tracked_symbols = {"AAA-EUR", "BBB-EUR"}
    net = FakeTelegram()
    bot = CommandListener(sc, "1:x", "555")
    bot.session = net

    def update(**u):
        net.sent.clear()
        net.answers.append(Answer(200, [{"update_id": 9, **u}]))
        assert bot.poll() == 0
        return net.sent[-1].get("text") if net.sent else None

    say = lambda text: update(message={"chat": {"id": 555}, "text": text, "date": time.time()})
    press = lambda data, chat=555: update(callback_query={"id": "7", "data": data, "message": {"chat": {"id": chat}, "date": 1}})
    assert "alerts from +8%" in say("/follow aaa") and sc.config["follow"] == ["AAA"]
    assert "NOPE is not traded" in say("/follow nope") and sc.config["follow"] == ["AAA"]
    assert "Following: AAA" in say("/lists") and "For example: /ignore BTC" in say("/ignore")
    assert "off the follow list" in say("/unfollow AAA-EUR") and "Not on the follow list" in say("/unfollow AAA")
    assert "0 measured" in say("/results") and "Too early" in say("/results")
    ok("commands: /follow, /unfollow, /lists and /results; unknown coins are refused")

    assert press("ignore BBB", chat=666) is None and press("explode BBB") is None and sc.config["ignore"] == []
    assert "no more alerts" in press("ignore BBB") and net.sent[0] == {"callback_query_id": "7"}
    assert C.load_config()["ignore"] == ["BBB"] and "off the ignore list" in say("/unignore BBB")
    ok("buttons under an alert work, only from your own chat")
    stop(sc)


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
    for f in ("scanner_core.py", "platform_support.py", "telegram_commands.py", "trend.py", "results.py", "secrets_store.py", "scanner_admin.py", "config_editor.py"):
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
    assert r["restart_needed"]
    r = _admin(["set-config"], {"changes": {"follow_threshold_percent": 5, "follow_summary_time": "07:30"}}, folder)
    assert r["ok"] and not r["restart_needed"] and "within a few seconds" in r["message"], r
    r = _admin(["set-config"], {"changes": {"follow_summary_time": "soon"}}, folder)
    assert not r["ok"] and r["config"]["follow_summary_time"] == "07:30", r
    g = _admin(["get-config"], folder=folder)
    assert g["choices"]["alert_on"] == ["rises", "falls", "both"]
    s = _admin(["set-config"], {"changes": {"alert_on": "sideways"}}, folder)
    assert not s["ok"] and s["config"]["alert_on"] == "rises", s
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
