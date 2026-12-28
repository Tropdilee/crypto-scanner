"""
Shared core of the Binance USDC scanner.

Every platform (Raspberry Pi, Ubuntu desktop, Windows) uses this file. The
launchers only add what genuinely differs per platform, such as desktop popups,
so no version can ever fall behind another.

Launchers:
  scanner_headless.py   - headless, for systemd on the Raspberry Pi
  scanner_desktop.py   - with popup and sound, for Ubuntu and Windows
"""
import os
import re
import json
import time
import signal
import sqlite3
import queue
import socket
import threading
import logging
from logging.handlers import RotatingFileHandler
from datetime import datetime, timezone, timedelta
from collections import defaultdict, deque

import requests
from websocket import WebSocketApp

from platform_support import IS_MAC, IS_WINDOWS, PY_HINT, uptime_seconds
import results
from telegram_commands import CommandListener, hide_token
from trend import TrendReader, base_coin, clean_coins, overview_line, trend_lines, MAX_LIST

try:
    from dotenv import load_dotenv
    load_dotenv()
except Exception:
    pass

CONFIG_FILE = "config.json"


def ws_ssl_options():
    """
    Certificates for the WebSocket. Python from python.org on macOS comes without
    any, and Windows only has those it needed before, so use the set that requests
    brings along. Linux keeps using the system's.
    """
    if IS_MAC or IS_WINDOWS:
        import certifi
        return {"ca_certs": certifi.where()}
    return None


# Resolution of the in-memory price history; see process_ticker.
PRICE_BUCKET_SECONDS = 10

# Credentials come from .env, encrypted or plain (see secrets_store.py). If the
# encrypted copy cannot be read, the scanner still runs and says why in the log.
CREDENTIALS_PLAIN = False
try:
    from secrets_store import load_credentials, describe as _describe_credentials
    TELEGRAM_BOT_TOKEN, TELEGRAM_CHAT_ID = load_credentials()
    CREDENTIALS_ERROR = ""
    CREDENTIALS_PLAIN = _describe_credentials()["plain"]
except Exception as _e:
    TELEGRAM_BOT_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN", "")
    TELEGRAM_CHAT_ID = os.getenv("TELEGRAM_CHAT_ID", "")
    CREDENTIALS_ERROR = str(_e) or type(_e).__name__

DEFAULT_CONFIG = {
    # Which exchange to read prices from: "bitvavo" or "binance".
    "exchange": "bitvavo",
    # Leave empty to use the exchange's own default quote asset (EUR on Bitvavo,
    # USDC on Binance). Bitvavo is a euro exchange: it lists 428 EUR markets but
    # only 11 USDC ones, so EUR is the sensible choice there.
    "quote_asset": "",
    # Shown in front of every alert, so you can tell which machine sent it when
    # the Pi and a desktop both report to the same Telegram chat.
    # Empty means "use this launcher's own name" (PI or DESKTOP).
    "alert_label": "",
    # 60 min / 15% comes from calibrate_threshold.py on Bitvavo, the default exchange.
    # Its euro markets are thin and move 7% in 15 minutes constantly: that setting
    # produced about 120 alerts a day. Binance USDC pairs are calmer, so if you
    # switch exchange, re-run the calibration rather than keeping these numbers.
    "alert_threshold_percent": 15.0,
    # "rises", "falls" or "both". A fall is the same rule upside down: against the
    # highest price in the window, and at a new low.
    "alert_on": "rises",
    "fall_threshold_percent": 15.0,
    "window_minutes": 60,
    # "lowest" = rise against the lowest price in the window, which is what
    # "5% in 5 minutes" normally means.
    # "oldest" = v2 behaviour: rise against the oldest reading in the window.
    "baseline_mode": "lowest",
    # Only alert once the window is genuinely full, otherwise just after startup
    # you are comparing against a price from a few seconds ago.
    "require_full_window": True,
    # Only alert when the price is also at a new high for the window.
    # Without this, "7% above the window low" is satisfied by a crash followed by
    # a small bounce, which is how you end up being paged about coins that are
    # falling. A real breakout makes new highs; a dead-cat bounce does not.
    "require_new_high": True,
    # Ignore markets trading less than this in 24 hours, in the quote asset (EUR).
    "min_quote_volume_24h": 100000.0,
    # Price snapshots are a record for your own analysis; the scanner never reads
    # them back. Every minute for 426 markets came to ~90 MB a day, so they are
    # off by default and, when on, saved every 5 minutes.
    "store_snapshots": False,
    "store_every_seconds": 300,
    "snapshot_retention_days": 14,
    # One alert per coin per hour. At 5 minutes a single volatile coin could
    # alert almost 80 times in four days.
    "min_alert_interval_seconds": 3600,
    "max_alerts_per_minute": 20,
    "rest_timeout": 15,
    "symbol_refresh_minutes": 360,
    "reconnect_delay_seconds": 5,
    "reconnect_delay_max_seconds": 60,
    # Send a Telegram/desktop message when the scanner starts. Besides confirming
    # it came up, an unexpected one tells you the machine rebooted or the service
    # crashed and systemd restarted it.
    "notify_on_start": True,
    "enable_telegram_alert": True,
    # Listen for /status, /on, /off and /set in the same chat. Only one program
    # per bot can listen, see telegram_commands.py.
    "telegram_commands": True,
    # Add the coin's trend to each alert (one extra request per alert, see trend.py).
    "alert_trend": True,
    # A day after each alert, look up what the price did (see results.py).
    "measure_results": True,
    # Coins, not markets: "BTC". Ignored coins never alert. Followed coins alert at
    # their own, lower threshold and appear in a daily Telegram overview.
    "follow": [],
    "ignore": [],
    "follow_threshold_percent": 8.0,
    # Local time of the machine, or "off".
    "follow_summary_time": "09:00",
    "telegram_timeout_seconds": 10,
    "telegram_max_retries": 3,
    "telegram_batch_seconds": 3.0,
    "telegram_min_interval_seconds": 1.0,
    # Desktop only; the Pi launcher ignores these because it builds no desktop sink.
    "enable_popup": True,
    "enable_sound": True,
    "popup_test_on_start": True,
    "max_popups_per_batch": 3,
    "log_to_console": True,
    "log_max_mb": 5,
    "log_backup_count": 3,
    "preemptive_reconnect_hours": 23,
}

RISE_SIGN, FALL_SIGN = "\U0001F4C8", "\U0001F4C9"      # a chart going up, and down

# Picked up by a running scanner; everything else needs a restart.
LIVE_KEYS = ("follow", "ignore", "follow_threshold_percent", "follow_summary_time",
             "alert_on", "fall_threshold_percent")
ALERT_ON = ("rises", "falls", "both")

# In a crash hundreds of coins fall within minutes. After this many separate alerts
# in ten minutes, the rest is combined into one message every two minutes.
FALLS_SHOWN = 5
FALLS_PERIOD_S = 600
FALLS_EVERY_S = 120

CONFIG_BOUNDS = {
    "follow_threshold_percent": (0.1, 100.0),
    "alert_threshold_percent": (0.1, 100.0),
    "fall_threshold_percent": (0.1, 99.0),
    "window_minutes": (1, 1440),
    "store_every_seconds": (5, 3600),
    "snapshot_retention_days": (0, 3650),
    "min_alert_interval_seconds": (0, 86400),
    "max_alerts_per_minute": (1, 1000),
    "rest_timeout": (1, 120),
    "symbol_refresh_minutes": (0, 10080),
    "reconnect_delay_seconds": (1, 3600),
    "reconnect_delay_max_seconds": (1, 3600),
    "telegram_timeout_seconds": (1, 60),
    "telegram_max_retries": (1, 10),
    "telegram_batch_seconds": (0.0, 60.0),
    "telegram_min_interval_seconds": (0.0, 60.0),
    "max_popups_per_batch": (1, 20),
    "log_max_mb": (1, 1024),
    "log_backup_count": (0, 50),
    "preemptive_reconnect_hours": (1, 24),
    "min_quote_volume_24h": (0.0, 1e12),
}


# --------------------------------------------------------------------------
# exchanges
# --------------------------------------------------------------------------

class ExchangeAdapter:
    """
    Everything that differs between exchanges lives here.

    The scanner itself only ever sees normalised ticks, so the alert logic,
    database and notifications are identical whichever exchange you pick.
    """

    name = "?"
    default_quote = ""
    ws_url = ""
    #: statuses that count as "you can trade this right now"
    ws_needs_subscribe = False

    def markets_request(self):
        """(url, params) for the call that lists tradable markets."""
        raise NotImplementedError

    def parse_pairs(self, payload):
        """-> [(market identifier, coin, quote asset)] for everything that trades now."""
        raise NotImplementedError

    def parse_markets(self, payload, quote_asset):
        """-> set of market identifiers to track."""
        return {market for market, _coin, quote in self.parse_pairs(payload) if quote == quote_asset}

    def prices_request(self):
        """(url, params) for the last price of every market."""
        raise NotImplementedError

    def parse_prices(self, payload):
        """-> {market identifier: price}"""
        return {p.get("market") or p.get("symbol"): float(p["price"]) for p in payload if p.get("price")}

    def daily_candles_request(self, symbol, days):
        """(url, params) for one candle per day, today's included."""
        raise NotImplementedError

    def candles_request(self, symbol, interval, start_ms, end_ms):
        """(url, params) for past candles. A day of 5m candles (288) fits in one answer."""
        raise NotImplementedError

    def parse_candles(self, payload):
        """-> [(start_ms, high, low, close)]"""
        return [(int(r[0]), float(r[2]), float(r[3]), float(r[4])) for r in payload]

    def parse_daily_candles(self, payload):
        """-> [(start_ms, high, close)]. Both exchanges use the same column order."""
        return [(int(r[0]), float(r[2]), float(r[4])) for r in payload]

    def subscribe_payload(self, symbols):
        """Message to send once the socket opens, or None if not needed."""
        return None

    def parse_ticks(self, data):
        """-> list of dicts with symbol, price, event_time_ms, quote_volume."""
        raise NotImplementedError


class BinanceAdapter(ExchangeAdapter):
    name = "binance"
    default_quote = "USDC"
    rest_url = "https://api.binance.com"
    # One combined stream carries every symbol that changed in the last second,
    # so no subscription message is needed.
    ws_url = "wss://stream.binance.com:9443/ws/!miniTicker@arr"

    def markets_request(self):
        # Without the permission sets the answer is less than half as large, which matters on a Pi.
        return f"{self.rest_url}/api/v3/exchangeInfo", {
            "permissions": "SPOT", "symbolStatus": "TRADING", "showPermissionSets": "false"}

    def prices_request(self):
        return f"{self.rest_url}/api/v3/ticker/price", None

    def daily_candles_request(self, symbol, days):
        return f"{self.rest_url}/api/v3/klines", {"symbol": symbol, "interval": "1d", "limit": days}

    def candles_request(self, symbol, interval, start_ms, end_ms):
        return f"{self.rest_url}/api/v3/klines", {"symbol": symbol, "interval": interval, "limit": 1000,
                                                  "startTime": start_ms, "endTime": end_ms}

    def parse_pairs(self, payload):
        return [(item["symbol"], item.get("baseAsset"), item.get("quoteAsset"))
                for item in payload.get("symbols", [])
                if item.get("status") == "TRADING" and item.get("isSpotTradingAllowed")]

    def parse_ticks(self, data):
        if isinstance(data, dict):
            data = data.get("data", data)
        items = data if isinstance(data, list) else [data]
        ticks = []
        for it in items:
            if not isinstance(it, dict) or "s" not in it:
                continue
            ticks.append({
                "symbol": it.get("s"),
                "price": it.get("c"),
                "event_time_ms": it.get("E"),
                "quote_volume": it.get("q"),
            })
        return ticks


class BitvavoAdapter(ExchangeAdapter):
    name = "bitvavo"
    default_quote = "EUR"
    rest_url = "https://api.bitvavo.com/v2"
    ws_url = "wss://ws.bitvavo.com/v2/"
    # Bitvavo has no "everything" stream: you subscribe to an explicit market
    # list, and must do so again after every reconnect.
    ws_needs_subscribe = True

    def markets_request(self):
        return f"{self.rest_url}/markets", None

    def prices_request(self):
        return f"{self.rest_url}/ticker/price", None

    def daily_candles_request(self, symbol, days):
        return f"{self.rest_url}/{symbol}/candles", {"interval": "1d", "limit": days}

    def candles_request(self, symbol, interval, start_ms, end_ms):
        return f"{self.rest_url}/{symbol}/candles", {"interval": interval, "limit": 1000,
                                                     "start": start_ms, "end": end_ms}

    def parse_pairs(self, payload):
        return [(item["market"], item.get("base"), item.get("quote")) for item in payload
                if isinstance(item, dict) and item.get("status") == "trading"]

    def subscribe_payload(self, symbols):
        return {"action": "subscribe",
                "channels": [{"name": "ticker24h", "markets": sorted(symbols)}]}

    def parse_ticks(self, data):
        if not isinstance(data, dict) or data.get("event") != "ticker24h":
            return []
        ticks = []
        for it in data.get("data", []):
            if not isinstance(it, dict):
                continue
            ticks.append({
                "symbol": it.get("market"),
                "price": it.get("last"),
                "event_time_ms": it.get("timestamp"),
                "quote_volume": it.get("volumeQuote"),
            })
        return ticks


EXCHANGES = {a.name: a for a in (BitvavoAdapter, BinanceAdapter)}


# --------------------------------------------------------------------------
# configuration
# --------------------------------------------------------------------------

def ensure_config(config_file=CONFIG_FILE):
    if not os.path.exists(config_file):
        with open(config_file, "w", encoding="utf-8") as f:
            json.dump(DEFAULT_CONFIG, f, indent=2)


def sanitize_config(config, logger=None):
    """Makes sure a hand-edited config.json can never crash the scanner."""
    clean = DEFAULT_CONFIG.copy()
    for key, default in DEFAULT_CONFIG.items():
        if key not in config:
            continue
        value = config[key]
        try:
            if isinstance(default, bool):
                value = bool(value)
            elif isinstance(default, float):
                value = float(value)
            elif isinstance(default, int):
                value = int(value)
            elif isinstance(default, str):
                value = str(value).strip()
        except (TypeError, ValueError):
            if logger:
                logger.warning(f"config.json: '{key}' is invalid, falling back to {default!r}")
            continue

        if key in CONFIG_BOUNDS:
            low, high = CONFIG_BOUNDS[key]
            if not (low <= value <= high):
                if logger:
                    logger.warning(
                        f"config.json: '{key}'={value} is outside {low}-{high}, "
                        f"falling back to {default!r}"
                    )
                continue
        clean[key] = value

    clean["exchange"] = clean["exchange"].strip().lower()
    if clean["exchange"] not in EXCHANGES:
        if logger:
            logger.warning(
                f"config.json: unknown exchange {clean['exchange']!r}; "
                f"choose one of {', '.join(sorted(EXCHANGES))}. "
                f"Falling back to {DEFAULT_CONFIG['exchange']}."
            )
        clean["exchange"] = DEFAULT_CONFIG["exchange"]
    # An empty quote asset means "whatever this exchange normally trades in".
    if not clean["quote_asset"]:
        clean["quote_asset"] = EXCHANGES[clean["exchange"]].default_quote

    if clean["baseline_mode"] not in ("lowest", "oldest"):
        if logger:
            logger.warning("config.json: 'baseline_mode' must be 'lowest' or 'oldest'")
        clean["baseline_mode"] = DEFAULT_CONFIG["baseline_mode"]
    clean["alert_on"] = clean["alert_on"].lower()
    if clean["alert_on"] not in ALERT_ON:
        if logger:
            logger.warning(f"config.json: 'alert_on' must be one of {', '.join(ALERT_ON)}")
        clean["alert_on"] = DEFAULT_CONFIG["alert_on"]
    # The editor offers '-' to clear the label; honour it here too, so writing it
    # straight into config.json does not produce a literal "[-]" prefix.
    if clean["alert_label"].strip().lower() in ("-", "none"):
        clean["alert_label"] = ""
    clean["alert_label"] = clean["alert_label"].strip().upper()[:12]

    clean["quote_asset"] = clean["quote_asset"].upper()

    for key in ("follow", "ignore"):
        coins, bad = clean_coins(clean[key], clean["quote_asset"])
        if (bad or not isinstance(clean[key], (list, str))) and logger:
            logger.warning(f"config.json: '{key}' has entries that are not coins: {', '.join(bad) or clean[key]!r}")
        clean[key] = coins
    clean["follow"] = [c for c in clean["follow"] if c not in clean["ignore"]]
    at = clean["follow_summary_time"].strip().lower()
    if at in ("", "-", "none", "off"):
        clean["follow_summary_time"] = "off"
    else:
        match = re.fullmatch(r"([01]?\d|2[0-3])[:.]([0-5]\d)", at)
        if not match and logger:
            logger.warning("config.json: 'follow_summary_time' must look like 09:00, or be off")
        clean["follow_summary_time"] = (f"{int(match[1]):02d}:{match[2]}" if match
                                        else DEFAULT_CONFIG["follow_summary_time"])
    clean["reconnect_delay_max_seconds"] = max(
        clean["reconnect_delay_max_seconds"], clean["reconnect_delay_seconds"]
    )
    return clean


def load_config(logger=None, config_file=CONFIG_FILE):
    ensure_config(config_file)
    try:
        with open(config_file, "r", encoding="utf-8") as f:
            raw = json.load(f)
        if not isinstance(raw, dict):
            raise ValueError("config.json does not contain a JSON object")
    except (OSError, ValueError, json.JSONDecodeError) as e:
        if logger:
            logger.error(f"{config_file} unusable ({e}); using default settings")
        return DEFAULT_CONFIG.copy()
    return sanitize_config(raw, logger)


def save_config(config, config_file=CONFIG_FILE):
    """Atomic, so a crash halfway never leaves a broken config.json."""
    tmp = config_file + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(config, f, indent=2)
        f.flush()
        os.fsync(f.fileno())
    for attempt in range(10):
        try:
            return os.replace(tmp, config_file)
        except PermissionError:
            # Windows refuses while another process is just reading the file.
            if attempt == 9:
                raise
            time.sleep(0.05)


def read_config_strict(config_file=CONFIG_FILE, logger=None):
    """
    Like load_config, but raises instead of returning the defaults. For changing a
    single setting: saving on top of the defaults would wipe all the others.
    """
    with open(config_file, "r", encoding="utf-8") as f:
        raw = json.load(f)
    if not isinstance(raw, dict):
        raise ValueError("config.json does not contain a JSON object")
    return sanitize_config(raw, logger)


def change_list(name, add=(), remove=(), config_file=CONFIG_FILE):
    """Adds coins to 'follow' or 'ignore' or takes them off, and saves. -> the new config"""
    if name not in ("follow", "ignore"):
        raise ValueError("the list must be follow or ignore")
    config = read_config_strict(config_file)
    quote = config["quote_asset"]
    add, bad = clean_coins(list(add), quote)
    remove, _ = clean_coins(list(remove), quote)
    if bad:
        raise ValueError(f"not a coin name: {', '.join(bad)}")
    new = (set(config[name]) - set(remove)) | set(add)
    if len(new) > MAX_LIST:
        raise ValueError(f"at most {MAX_LIST} coins fit on this list")
    other = "ignore" if name == "follow" else "follow"
    config[name] = sorted(new)
    config[other] = [c for c in config[other] if c not in add]       # never on both
    save_config(config, config_file)
    return config


def _signed(config, rise, fall):
    texts = {"rises": f"+{rise:g}%", "falls": f"-{fall:g}%"}
    return texts.get(config["alert_on"]) or " or ".join(texts.values())


def rule_text(config):
    """'+15%', '-15%' or '+15% or -15%'"""
    return _signed(config, config["alert_threshold_percent"], config["fall_threshold_percent"])


def follow_text(config):
    """The same for coins you follow, which never need more than the others."""
    follow = config["follow_threshold_percent"]
    return _signed(config, min(follow, config["alert_threshold_percent"]),
                   min(follow, config["fall_threshold_percent"]))


def warmup_note(config):
    """How long a fresh start stays silent, from the real window, or '' if it doesn't."""
    if not config["require_full_window"]:
        return ""
    minutes = config["window_minutes"] * 0.9          # the window counts as full at 90%
    if minutes < 50:
        span = f"about {max(1, round(minutes))} minute{'s' if round(minutes) > 1 else ''}"
    elif minutes < 80:
        span = "about an hour"
    else:
        span = f"about {round(minutes / 60)} hours"
    return f"No alerts for {span} while the window fills."


def pause_file(log_file):
    """Remembers /off across a restart; sits next to the log it belongs to."""
    return os.path.splitext(log_file)[0] + ".paused"


def setup_logger(config, log_file, name="Scanner"):
    logger = logging.getLogger(name)
    if logger.handlers:
        return logger

    logger.setLevel(logging.INFO)
    formatter = logging.Formatter("[%(asctime)s] %(levelname)s %(message)s", "%Y-%m-%d %H:%M:%S")

    file_handler = RotatingFileHandler(
        log_file,
        maxBytes=int(config["log_max_mb"] * 1024 * 1024),
        backupCount=int(config["log_backup_count"]),
        encoding="utf-8",
    )
    file_handler.setFormatter(formatter)
    logger.addHandler(file_handler)

    # Under systemd this handler is what journald captures. Turning it off keeps
    # the log file as the only destination, which halves writes on an SD card but
    # also leaves journalctl empty.
    if config["log_to_console"]:
        console_handler = logging.StreamHandler()
        console_handler.setFormatter(formatter)
        logger.addHandler(console_handler)
    return logger


# --------------------------------------------------------------------------
# database
# --------------------------------------------------------------------------

class DBWorker:
    """Writes in batches on its own thread, so the WebSocket thread never waits on disk I/O."""

    BATCH_SIZE = 200
    BATCH_SECONDS = 2.0

    def __init__(self, db_file, logger, retention_days):
        self.db_file = db_file
        self.logger = logger
        self.retention_days = retention_days
        self.q = queue.Queue(maxsize=20000)
        self.stop_event = threading.Event()
        self.dropped = 0
        self.thread = threading.Thread(target=self.run, name="db-worker", daemon=True)
        self.thread.start()

    def put(self, item):
        try:
            self.q.put_nowait(item)
        except queue.Full:
            self.dropped += 1
            if self.dropped % 100 == 1:
                self.logger.warning(f"DB queue full; {self.dropped} items skipped")

    def _connect(self):
        conn = sqlite3.connect(self.db_file)
        # WAL + synchronous=NORMAL saves an enormous number of fsyncs on an SD card.
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA synchronous=NORMAL")
        return conn

    def _write(self, cur, item):
        if item["action"] == "snapshot":
            cur.execute(
                "INSERT INTO price_snapshots (symbol, event_time, price) VALUES (?, ?, ?)",
                (item["symbol"], item["event_time"], item["price"]),
            )
        elif item["action"] == "alert":
            cur.execute(
                "INSERT INTO alerts (symbol, event_time, baseline_price, current_price, "
                "change_percent, message) VALUES (?, ?, ?, ?, ?, ?)",
                (
                    item["symbol"], item["event_time"], item["baseline_price"],
                    item["current_price"], item["change_percent"], item["message"],
                ),
            )

        elif item["action"] == "outcome":
            results.save(cur, item)

    def _prune(self, conn):
        if self.retention_days <= 0:
            return
        cutoff = (datetime.now(timezone.utc) - timedelta(days=self.retention_days)).isoformat()
        cur = conn.cursor()
        cur.execute("DELETE FROM price_snapshots WHERE event_time < ?", (cutoff,))
        removed = cur.rowcount
        conn.commit()
        if removed > 0:
            self.logger.info(f"Pruned {removed} snapshots older than {self.retention_days} days")

    def run(self):
        conn = self._connect()
        cur = conn.cursor()
        try:
            self._prune(conn)
        except Exception as e:
            self.logger.error(f"Pruning failed: {e}")
        next_prune = time.monotonic() + 6 * 3600

        pending = 0
        last_commit = time.monotonic()
        while True:
            try:
                item = self.q.get(timeout=0.5)
            except queue.Empty:
                item = None

            if item is not None:
                try:
                    self._write(cur, item)
                    pending += 1
                except Exception as e:
                    self.logger.error(f"Database error: {e}")
                finally:
                    self.q.task_done()

            now = time.monotonic()
            if pending and (pending >= self.BATCH_SIZE or now - last_commit >= self.BATCH_SECONDS):
                try:
                    conn.commit()
                except Exception as e:
                    self.logger.error(f"Commit failed: {e}")
                pending = 0
                last_commit = now

            if now >= next_prune:
                try:
                    self._prune(conn)
                except Exception as e:
                    self.logger.error(f"Pruning failed: {e}")
                next_prune = now + 6 * 3600

            if self.stop_event.is_set() and item is None and self.q.empty():
                break

        try:
            conn.commit()
        except Exception:
            pass
        conn.close()

    def stop(self, timeout=10):
        self.stop_event.set()
        self.thread.join(timeout=timeout)


# --------------------------------------------------------------------------
# alert channels
# --------------------------------------------------------------------------

class Notifier:
    """
    Base class for every alert channel. Each channel runs on its own thread.

    This is the heart of the fix over v2, where requests.post() and the popup were
    called straight from on_message. A slow or hanging call would block the
    WebSocket read loop, and Binance would drop the connection with
    "Connection reset by peer".
    """

    name = "notifier"
    batch_seconds = 3.0
    queue_size = 2000

    def __init__(self, config, logger):
        self.config = config
        self.logger = logger
        self.q = queue.Queue(maxsize=self.queue_size)
        self.stop_event = threading.Event()
        self.enabled = True
        self.thread = None

    def start(self):
        if self.enabled and self.thread is None:
            self.thread = threading.Thread(target=self.run, name=self.name, daemon=True)
            self.thread.start()

    def send(self, alert):
        if not self.enabled:
            return
        try:
            self.q.put_nowait(alert)
        except queue.Full:
            self.logger.warning(f"{self.name} queue full; alert skipped")

    def _collect_batch(self):
        """Waits briefly for more alerts, so a wave of pumps becomes one message instead of thirty."""
        try:
            first = self.q.get(timeout=0.5)
        except queue.Empty:
            return None
        batch = [first]
        self.q.task_done()
        deadline = time.monotonic() + self.batch_seconds
        while time.monotonic() < deadline:
            remaining = deadline - time.monotonic()
            try:
                batch.append(self.q.get(timeout=max(remaining, 0.01)))
                self.q.task_done()
            except queue.Empty:
                break
        return batch

    def run(self):
        while not self.stop_event.is_set() or not self.q.empty():
            batch = self._collect_batch()
            if not batch:
                continue
            try:
                self.deliver(batch)
            except Exception as e:
                self.logger.error(f"{self.name} error: {e}")

    def deliver(self, batch):
        raise NotImplementedError

    def stop(self, timeout=15):
        self.stop_event.set()
        if self.thread:
            self.thread.join(timeout=timeout)


class TrendRelay(Notifier):
    """
    Adds the trend to an alert and then passes it on to the real channels. On its
    own thread, like every channel: waiting for the exchange must never hold up the
    price feed.
    """

    name = "trend"
    batch_seconds = 0.0

    def __init__(self, scanner):
        super().__init__(scanner.config, scanner.logger)
        self.scanner = scanner
        self.reader = TrendReader(scanner.exchange, scanner.logger)

    def deliver(self, batch):
        for alert in batch:
            try:
                info = self.reader.read(alert["symbol"], alert["current_price"])
                extra = trend_lines(info) if info else []
                if info and info["label"]:
                    alert["body"] += f"\n7 days before today: {info['label']} {info['change']:+.0f}%"
                earlier = self.scanner.count_alerts(30, alert["symbol"], before=alert["event_time"])
                if earlier:
                    extra.append(f"Earlier alerts in 30 days: {earlier}")
                if extra:
                    self.logger.info(f"{alert['symbol']}: " + " | ".join(extra))
                    alert["text"] += "\n" + "\n".join(extra)
            except Exception as e:
                self.logger.error(f"Adding the trend failed: {e}")
            for sink in self.scanner.sinks:
                sink.send(alert)


class TelegramNotifier(Notifier):
    name = "telegram"

    def __init__(self, config, logger):
        super().__init__(config, logger)
        self.batch_seconds = config["telegram_batch_seconds"]
        self.enabled = bool(config["enable_telegram_alert"]) and bool(TELEGRAM_BOT_TOKEN) and bool(TELEGRAM_CHAT_ID)
        self.session = requests.Session()
        self.last_send = 0.0
        self.url = f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/sendMessage"
        if self.enabled and CREDENTIALS_PLAIN:
            logger.warning("Telegram credentials are stored unencrypted in .env; convert them with: "
                           f"{PY_HINT} secrets_store.py encrypt")
        if config["enable_telegram_alert"] and not self.enabled:
            if CREDENTIALS_ERROR:
                logger.error(f"Telegram credentials could not be read: {CREDENTIALS_ERROR}")
            else:
                logger.warning("Telegram is enabled but TELEGRAM_BOT_TOKEN/TELEGRAM_CHAT_ID are missing from .env")

    def _format(self, batch):
        if len(batch) == 1:
            return batch[0]["text"]
        text = f"{len(batch)} alerts"
        for i, alert in enumerate(batch):
            # Telegram refuses a message over 4096 characters altogether.
            if i >= 20 or len(text) + len(alert["text"]) > 3900:
                return text + f"\n\n... and {len(batch) - i} more."
            text += "\n\n" + alert["text"]
        return text

    def _buttons(self, batch):
        """Follow and Ignore under each alert. Only useful if something listens to them."""
        if not self.config["telegram_commands"]:
            return None
        rows, seen = [], set()
        for alert in batch[:20]:
            coin = alert.get("coin")
            if not coin or coin in seen:
                continue
            seen.add(coin)
            follow = (("Unfollow", "unfollow") if coin in self.config["follow"] else ("Follow", "follow"))
            rows.append([{"text": f"{follow[0]} {coin}", "callback_data": f"{follow[1]} {coin}"},
                         {"text": f"Ignore {coin}", "callback_data": f"ignore {coin}"}])
        return {"inline_keyboard": rows} if rows else None

    def deliver(self, batch):
        message = {"chat_id": TELEGRAM_CHAT_ID, "text": self._format(batch)[:4096]}
        buttons = self._buttons(batch)
        if buttons:
            message["reply_markup"] = buttons
        timeout = self.config["telegram_timeout_seconds"]
        for attempt in range(1, self.config["telegram_max_retries"] + 1):
            wait = self.config["telegram_min_interval_seconds"] - (time.monotonic() - self.last_send)
            if wait > 0:
                time.sleep(wait)
            try:
                response = self.session.post(
                    self.url,
                    json=message,
                    timeout=timeout,
                )
                self.last_send = time.monotonic()
                if response.status_code == 429:
                    retry_after = 5
                    try:
                        retry_after = int(response.json().get("parameters", {}).get("retry_after", 5))
                    except Exception:
                        pass
                    self.logger.warning(f"Telegram rate limit; retrying in {retry_after}s")
                    if self.stop_event.wait(min(retry_after, 60)):
                        return
                    continue
                response.raise_for_status()
                return
            except requests.RequestException as e:
                self.last_send = time.monotonic()
                if attempt < self.config["telegram_max_retries"]:
                    self.logger.warning(f"Telegram attempt {attempt} failed ({hide_token(e)}); retrying")
                    if self.stop_event.wait(2 * attempt):
                        return
                else:
                    self.logger.error(f"Telegram finally failed after {attempt} attempts: {hide_token(e)}")


# --------------------------------------------------------------------------
# scanner
# --------------------------------------------------------------------------

class RateLimiter:
    """Global cap on alerts per minute, across all symbols together."""

    def __init__(self, max_per_minute):
        self.max_per_minute = max_per_minute
        self.events = deque()

    def allow(self):
        now = time.monotonic()
        while self.events and now - self.events[0] > 60:
            self.events.popleft()
        if len(self.events) >= self.max_per_minute:
            return False
        self.events.append(now)
        return True


class Scanner:
    def __init__(self, db_file, log_file, config_file=CONFIG_FILE,
                 logger_name="Scanner", sink_factories=None, label="Scanner",
                 default_alert_label=""):
        self.db_file = db_file
        self.config_file = config_file
        self.label = label

        bootstrap = load_config(config_file=config_file)
        self.logger = setup_logger(bootstrap, log_file, logger_name)
        self.config = load_config(self.logger, config_file)

        self.exchange = EXCHANGES[self.config["exchange"]]()
        self.tracked_symbols = set()
        self.symbols_lock = threading.Lock()
        self.price_history = defaultdict(deque)
        self.last_store_ts = {}
        self.last_alert_ts = {}         # rises and falls each have their own pause per coin
        self.last_fall_ts = {}
        self.fall_times = deque()
        self.held_falls = []            # waiting to go out as one message
        self.held_since = 0.0
        self.falls_lock = threading.Lock()
        self.session = requests.Session()
        self.rate_limiter = RateLimiter(self.config["max_alerts_per_minute"])
        self.throttled_alerts = 0
        self.stop_event = threading.Event()
        self.ws = None
        self.ws_deadline = None
        self.connected = False          # this connection attempt got through
        self.failed_attempts = 0        # in a row; an outage is logged once, not every try
        self.outage_started = None
        self.started = self.last_tick = time.monotonic()
        self.pause_file = pause_file(log_file)
        # None = alerts on, infinity = off until /on, else the time they resume.
        self.paused_until = self._read_pause()

        # config.json wins, so one machine can be renamed without touching code.
        self.alert_label = (self.config["alert_label"] or default_alert_label).strip().upper()

        self.init_db()
        self.db = DBWorker(db_file, self.logger, self.config["snapshot_retention_days"])

        self.sinks = [TelegramNotifier(self.config, self.logger)]
        for factory in (sink_factories or []):
            self.sinks.append(factory(self.config, self.logger))
        for sink in self.sinks:
            sink.start()
        self.relay = TrendRelay(self) if self.config["alert_trend"] else None
        if self.relay:
            self.relay.start()
        self.overview_file = os.path.splitext(log_file)[0] + ".overview"
        self.overview_retry = 0.0
        self.config_seen = self._config_mtime()

        self.logger.info(
            f"{label} started | label={self.alert_label or '(none)'} "
            f"exchange={self.exchange.name} quote={self.config['quote_asset']} "
            f"alert={rule_text(self.config)} "
            f"window={self.config['window_minutes']}min "
            f"baseline={self.config['baseline_mode']}"
        )

    # ---------- database ----------

    def init_db(self):
        conn = sqlite3.connect(self.db_file)
        conn.execute("PRAGMA journal_mode=WAL")
        cur = conn.cursor()
        cur.execute("""
            CREATE TABLE IF NOT EXISTS price_snapshots (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                symbol TEXT,
                event_time TEXT,
                price REAL
            )
        """)
        cur.execute("""
            CREATE TABLE IF NOT EXISTS alerts (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                symbol TEXT,
                event_time TEXT,
                baseline_price REAL,
                current_price REAL,
                change_percent REAL,
                message TEXT
            )
        """)
        cur.execute("CREATE INDEX IF NOT EXISTS idx_snapshots_symbol_time ON price_snapshots (symbol, event_time)")
        cur.execute("CREATE INDEX IF NOT EXISTS idx_snapshots_time ON price_snapshots (event_time)")
        cur.execute(results.TABLE)
        cur.execute("CREATE INDEX IF NOT EXISTS idx_alerts_time ON alerts (event_time)")
        conn.commit()
        conn.close()

    # ---------- binance rest ----------

    def rest_get(self, url, params=None):
        """
        GET with rate-limit handling that suits both exchanges.

        Binance answers 429 when you are too fast and 418 once it has temporarily
        banned your IP. Bitvavo answers 429 and tells you when the window resets
        via its own header rather than Retry-After.
        """
        timeout = self.config["rest_timeout"]
        for _ in range(3):
            response = self.session.get(url, params=params, timeout=timeout)
            if response.status_code in (418, 429):
                retry_after = self._retry_delay(response)
                self.logger.warning(
                    f"{self.exchange.name} returned {response.status_code}; "
                    f"waiting {retry_after}s"
                    + (" (418 means a temporary IP ban, do not ignore it)"
                       if response.status_code == 418 else "")
                )
                if self.stop_event.wait(retry_after):
                    raise RuntimeError("aborted while waiting out a rate limit")
                continue
            response.raise_for_status()
            return response.json()
        raise RuntimeError(f"{url} stayed rate-limited after 3 attempts")

    @staticmethod
    def _retry_delay(response, default=10, cap=120):
        header = response.headers.get("Retry-After")
        if header:
            try:
                return max(1, min(int(float(header)), cap))
            except ValueError:
                pass
        reset_at = response.headers.get("bitvavo-ratelimit-resetat")
        if reset_at:
            try:
                wait = (int(reset_at) / 1000) - time.time()
                return max(1, min(int(wait) + 1, cap))
            except ValueError:
                pass
        return default

    def fetch_symbols(self):
        url, params = self.exchange.markets_request()
        data = self.rest_get(url, params)
        quote_asset = self.config["quote_asset"]
        symbols = self.exchange.parse_markets(data, quote_asset)
        if not symbols:
            self.logger.warning(
                f"No {quote_asset} markets found on {self.exchange.name}; "
                f"keeping the previous list. Is '{quote_asset}' traded there?"
            )
            return
        if len(symbols) < 25:
            # Easy to do by accident: Bitvavo lists hundreds of EUR markets but
            # only a handful against USDC.
            self.logger.warning(
                f"Only {len(symbols)} {quote_asset} markets on {self.exchange.name}. "
                f"Its usual quote asset is {self.exchange.default_quote}."
            )

        with self.symbols_lock:
            first_load = not self.tracked_symbols
            added = symbols - self.tracked_symbols
            removed = self.tracked_symbols - symbols
            self.tracked_symbols = symbols
            for symbol in removed:
                self.price_history.pop(symbol, None)
                self.last_store_ts.pop(symbol, None)
                self.last_alert_ts.pop(symbol, None)
                self.last_fall_ts.pop(symbol, None)

        if first_load:
            self.logger.info(f"Loaded {len(symbols)} {quote_asset} pairs")
        elif added or removed:
            # Log only the difference; the full list every six hours is noise.
            parts = [f"{len(symbols)} {quote_asset} pairs"]
            if added:
                parts.append(f"added: {', '.join(sorted(added))}")
            if removed:
                parts.append(f"removed: {', '.join(sorted(removed))}")
            self.logger.info(" | ".join(parts))

    def symbol_refresh_loop(self):
        """New listings are exactly the coins that move hard; pick them up without a restart."""
        interval = self.config["symbol_refresh_minutes"] * 60
        if interval <= 0:
            return
        while not self.stop_event.wait(interval):
            try:
                before = set(self.tracked_symbols)
                self.fetch_symbols()
                if self.ws is not None and set(self.tracked_symbols) != before:
                    self.subscribe(self.ws)
            except Exception as e:
                self.logger.error(f"Refreshing symbols failed: {e}")

    # ---------- processing ----------

    def process_ticker(self, tick):
        """`tick` is already normalised by the exchange adapter."""
        self.last_tick = time.monotonic()
        symbol = tick.get("symbol")
        with self.symbols_lock:
            if symbol not in self.tracked_symbols:
                return

        close_price = tick.get("price")
        event_time_ms = tick.get("event_time_ms")
        if close_price is None or event_time_ms is None:
            return
        try:
            current_price = float(close_price)
            event_time = datetime.fromtimestamp(event_time_ms / 1000, tz=timezone.utc)
        except (TypeError, ValueError, OSError, OverflowError):
            return
        if current_price <= 0:
            return

        # Price history is kept as one bucket per PRICE_BUCKET_SECONDS holding that
        # span's low, high and first price, instead of every tick. The exchange
        # sends about one tick per market per second, so storing them all for a
        # 60-minute window cost ~270 MB on the Pi; buckets cost a tenth of that.
        # The alert rule only needs the window's low and high, which buckets keep
        # exactly; only the window's edge moves, by at most one bucket.
        ts = event_time_ms / 1000
        window_s = self.config["window_minutes"] * 60
        dq = self.price_history[symbol]
        cutoff = ts - window_s
        while dq and dq[0][0] + PRICE_BUCKET_SECONDS <= cutoff:
            dq.popleft()

        # Look at the window before adding the current price.
        window = None
        if dq:
            window_full = (ts - dq[0][0]) >= window_s * 0.9
            window = (min(b[1] for b in dq), max(b[2] for b in dq), dq[0][3])

        bucket_start = ts - (ts % PRICE_BUCKET_SECONDS)
        last = dq[-1] if dq else None
        # A tick that arrives late (older than the newest bucket) is folded into
        # that bucket, which keeps the deque in time order.
        if last is not None and bucket_start <= last[0]:
            if current_price < last[1]:
                last[1] = current_price
            if current_price > last[2]:
                last[2] = current_price
        else:
            # [start, low, high, first price]
            dq.append([bucket_start, current_price, current_price, current_price])

        last_store = self.last_store_ts.get(symbol)
        if self.config["store_snapshots"] and (
                not last_store or (event_time - last_store).total_seconds() >= self.config["store_every_seconds"]):
            self.db.put({
                "action": "snapshot",
                "symbol": symbol,
                "event_time": event_time.isoformat(),
                "price": current_price,
            })
            self.last_store_ts[symbol] = event_time

        if window is None or (self.config["require_full_window"] and not window_full):
            return
        for fall, unwanted in ((False, "falls"), (True, "rises")):
            if self.config["alert_on"] != unwanted:
                self.check_move(fall, symbol, event_time, current_price, window, tick)

    def check_move(self, fall, symbol, event_time, current_price, window, tick):
        """One direction. `window` is its (lowest, highest, oldest) price, without the current one."""
        low, high, oldest = window
        if self.config["baseline_mode"] == "oldest":
            baseline_price = oldest
        else:
            baseline_price = high if fall else low
        change_percent = ((current_price - baseline_price) / baseline_price) * 100
        size = -change_percent if fall else change_percent
        normal = self.config["fall_threshold_percent" if fall else "alert_threshold_percent"]
        # Followed coins never need more than the others.
        if size < min(normal, self.config["follow_threshold_percent"]):
            return
        coin = base_coin(symbol, self.config["quote_asset"])
        followed = coin in self.config["follow"]
        if coin in self.config["ignore"] or (size < normal and not followed):
            return
        if self.is_paused():
            return

        # A bounce off a crash low can clear the threshold while the coin is still
        # far below where it started. Requiring a new high rules that out. For a fall
        # it is the other way round: a price that only comes back from a spike.
        if self.config["require_new_high"] and (current_price > low if fall else current_price < high):
            return

        last_alerts = self.last_fall_ts if fall else self.last_alert_ts
        last_alert = last_alerts.get(symbol)
        if last_alert and (event_time - last_alert).total_seconds() < self.config["min_alert_interval_seconds"]:
            return

        min_volume = self.config["min_quote_volume_24h"]
        quote_volume = 0.0
        try:
            quote_volume = float(tick.get("quote_volume") or 0)
        except (TypeError, ValueError):
            pass
        # You chose a followed coin yourself, so a quiet market is no reason for silence.
        if min_volume > 0 and quote_volume < min_volume and not followed:
            return

        # Combined falls are one message, so the cap below is not for them.
        hold = fall and not followed and self.many_falls()
        if not hold and not self.rate_limiter.allow():
            self.throttled_alerts += 1
            if self.throttled_alerts % 25 == 1:
                self.logger.warning(
                    f"Hit the cap of {self.config['max_alerts_per_minute']} alerts/min; "
                    f"{self.throttled_alerts} alerts suppressed"
                )
            last_alerts[symbol] = event_time
            return

        self.emit_alert(symbol, event_time, baseline_price, current_price, change_percent, quote_volume, hold)

    def many_falls(self):
        """Counts this fall. -> True when it should go into the combined message"""
        now = time.monotonic()
        while self.fall_times and now - self.fall_times[0] > FALLS_PERIOD_S:
            self.fall_times.popleft()
        self.fall_times.append(now)
        return len(self.fall_times) > FALLS_SHOWN

    def flush_falls(self, force=False):
        """Sends the falls that were held back as one message. -> True if it did"""
        with self.falls_lock:
            if not self.held_falls or (not force and time.monotonic() - self.held_since < FALLS_EVERY_S):
                return False
            held, self.held_falls = self.held_falls, []
        if self.is_paused():
            return False
        # Smallest fall first, so the biggest one per coin is what stays.
        biggest = {a["coin"]: a for a in sorted(held, key=lambda a: -a["change_percent"])}
        falls = sorted(biggest.values(), key=lambda a: a["change_percent"])
        tag = f"[{self.alert_label}] " if self.alert_label else ""
        title = f"{tag}{len(falls)} more coin{'s' if len(falls) > 1 else ''} fell fast"
        lines = [f"{a['coin']} {a['change_percent']:.1f}% to {a['current_price']:.6g}" for a in falls]
        text = (f"{FALL_SIGN} {title}\nWithin {self.config['window_minutes']} min, "
                f"prices in {self.config['quote_asset']}:\n" + "\n".join(lines[:60]))
        if len(lines) > 60:
            text += f"\n... and {len(lines) - 60} more."
        text += "\n(One message, because many coins are falling at once.)"
        self.logger.info(f"Combined {len(falls)} falls into one message")
        for sink in self.sinks:
            sink.send({"symbol": "SCANNER", "text": text, "title": title, "body": ", ".join(lines[:3]),
                       "change_percent": falls[0]["change_percent"]})
        return True

    def emit_alert(self, symbol, event_time, baseline_price, current_price, change_percent, quote_volume,
                   hold=False):
        fall = change_percent < 0
        tag = f"[{self.alert_label}] " if self.alert_label else ""
        mode = self.config["baseline_mode"]
        text = (
            f"{tag}{self.exchange.name.capitalize()} alert\n"
            f"Quote: {self.config['quote_asset']}\n"
            f"Symbol: {symbol}\n"
            f"{'Fall' if fall else 'Rise'}: {abs(change_percent):.2f}%\n"
            f"Window: {self.config['window_minutes']} min ({'highest' if fall and mode == 'lowest' else mode})\n"
            f"From: {baseline_price:.8f}\n"
            f"To: {current_price:.8f}"
        )
        coin = base_coin(symbol, self.config["quote_asset"])
        if coin in self.config["follow"]:
            text += f"\nYou follow {coin} (alerts from {follow_text(self.config)})"
        alert = {
            "symbol": symbol,
            "coin": coin,
            "event_time": event_time,
            "baseline_price": baseline_price,
            "current_price": current_price,
            "change_percent": change_percent,
            "quote_volume": quote_volume,
            "title": f"{tag}{symbol}  {change_percent:+.2f}%",
            "body": f"{baseline_price:.8f} -> {current_price:.8f} in {self.config['window_minutes']} min",
            # Only in the message: not every console and log viewer can show it.
            "text": f"{FALL_SIGN if fall else RISE_SIGN} {text}",
        }
        self.logger.info(text.replace("\n", " | "))
        if hold:
            with self.falls_lock:
                if not self.held_falls:
                    self.held_since = time.monotonic()
                self.held_falls.append(alert)
        else:
            for sink in ([self.relay] if self.relay else self.sinks):
                sink.send(alert)
        self.db.put({
            "action": "alert",
            "symbol": symbol,
            "event_time": event_time.isoformat(),
            "baseline_price": baseline_price,
            "current_price": current_price,
            "change_percent": change_percent,
            "message": text,
        })
        (self.last_fall_ts if fall else self.last_alert_ts)[symbol] = event_time

    # ---------- Telegram commands ----------

    def _read_pause(self):
        try:
            with open(self.pause_file) as f:
                until = float(f.read())
        except (OSError, ValueError):
            return None
        return until if until > time.time() else None

    def pause(self, minutes=None):
        self.paused_until = float("inf") if minutes is None else time.time() + minutes * 60
        try:
            with open(self.pause_file, "w") as f:
                f.write(str(self.paused_until))
        except OSError as e:
            self.logger.warning(f"The pause will not survive a restart: {e}")

    def resume(self):
        self.paused_until = None
        try:
            os.remove(self.pause_file)
        except OSError:
            pass

    def pause_left(self):
        """Seconds until alerts resume by themselves; None when they are on or off for good."""
        until = self.paused_until
        return None if until in (None, float("inf")) else max(0.0, until - time.time())

    def is_paused(self):
        until = self.paused_until
        return until is not None and time.time() < until

    def pause_expired(self):
        """True once, when a timed pause has just ended."""
        if self.paused_until is None or self.is_paused():
            return False
        self.resume()
        return True

    def pause_text(self):
        left = self.pause_left()
        if not self.is_paused():
            return "Alerts are on."
        if left is None:
            return "Alerts are off."
        until = datetime.now() + timedelta(seconds=left)
        return f"Alerts are off until {until:%H:%M}" + (f" on {until:%d %b}." if left > 43200 else ".")

    def set_threshold(self, percent):
        """
        15 is a rise, -10 a fall; asking for one also turns those alerts on.
        -> what is wrong, or ''
        """
        fall = percent < 0
        key, unwanted = (("fall_threshold_percent", "rises") if fall else ("alert_threshold_percent", "falls"))
        low, high = CONFIG_BOUNDS[key]
        if not low <= abs(percent) <= high:
            return f"it must be between {low:g} and {high:g}" + (" for a fall" if fall else "")
        changes = {key: abs(percent)}
        if self.config["alert_on"] == unwanted:
            changes["alert_on"] = "both"
        return self.change_settings(changes)

    def rule_text(self):
        return rule_text(self.config)

    def follow_text(self):
        return follow_text(self.config)

    def change_settings(self, changes):
        """Used at once and saved for the next start. -> what is wrong, or ''"""
        try:
            # From the file, so settings saved in the manager window are kept.
            save_config({**read_config_strict(self.config_file, self.logger), **changes}, self.config_file)
        except (OSError, ValueError) as e:
            return f"config.json could not be saved ({e})"
        self.config.update(changes)
        return ""

    # ---------- follow and ignore ----------

    def coins(self):
        """Every coin on this exchange right now; empty until the market list is loaded."""
        with self.symbols_lock:
            return {base_coin(s, self.config["quote_asset"]) for s in self.tracked_symbols}

    def edit_list(self, name, add=(), remove=()):
        """From Telegram: saved, and used at once."""
        self._use_live_settings(change_list(name, add, remove, self.config_file))

    def _use_live_settings(self, config):
        for key in LIVE_KEYS:
            self.config[key] = config[key]

    def _config_mtime(self):
        try:
            return os.stat(self.config_file).st_mtime_ns
        except OSError:
            return None

    def reload_lists(self):
        """Lists changed in the manager window work without a restart and its warm-up."""
        seen = self._config_mtime()
        if seen is None or seen == self.config_seen:
            return
        try:
            self._use_live_settings(read_config_strict(self.config_file))
            self.config_seen = seen
        except (OSError, ValueError):
            pass                        # being written or edited; try again next time

    def lists_loop(self):
        reader = TrendReader(self.exchange, self.logger)
        while not self.stop_event.wait(5):
            try:
                self.flush_falls()
                self.reload_lists()
                self.send_overview_if_due(reader)
            except Exception as e:
                self.logger.error(f"Follow list: {e}")

    def send_overview_if_due(self, reader, now=None):
        """Once a day. If the machine was off at that time, as soon as it is on."""
        now = now or datetime.now()
        at = self.config["follow_summary_time"]
        if (at == "off" or not self.config["follow"] or not self.sinks[0].enabled or self.is_paused()
                or f"{now:%H:%M}" < at or time.monotonic() < self.overview_retry):
            return False
        today = f"{now:%Y-%m-%d}"
        try:
            with open(self.overview_file) as f:
                if f.read().strip() == today:
                    return False
        except OSError:
            pass
        with self.symbols_lock:
            markets = {base_coin(s, self.config["quote_asset"]): s for s in self.tracked_symbols}
        if not markets:
            return False
        found = {c: reader.read(markets[c]) for c in self.config["follow"] if c in markets}
        if found and not any(found.values()):
            self.overview_retry = time.monotonic() + 300
            return False
        lines = [overview_line(c, found[c], self.config["quote_asset"]) if c in found
                 else f"{c}: not traded on {self.exchange.name.capitalize()} now" for c in self.config["follow"]]
        # Coins that moved most today come first; those without prices last.
        order = {c: -abs((found.get(c) or {}).get("today") or -1e-9) for c in self.config["follow"]}
        lines = [l for _, l in sorted(zip(self.config["follow"], lines), key=lambda x: order[x[0]])]
        tag = f"[{self.alert_label}] " if self.alert_label else ""
        text, shown = f"{tag}Coins you follow", 0
        for line in lines:
            if len(text) + len(line) > 3800:
                break
            text += "\n" + line
            shown += 1
        if shown < len(lines):
            text += f"\n... and {len(lines) - shown} more."
        text += "\n(7 days: the full days before today. No prediction, no advice.)"
        self.sinks[0].send({"symbol": "SCANNER", "text": text, "title": "", "body": "", "change_percent": 0.0})
        with open(self.overview_file, "w") as f:
            f.write(today)
        return True

    def count_alerts(self, days, symbol=None, before=None):
        before = before or datetime.now(timezone.utc)
        query = "SELECT COUNT(*) FROM alerts WHERE event_time > ? AND event_time < ?"
        values = [(before - timedelta(days=days)).isoformat(), before.isoformat()]
        if symbol:
            query += " AND symbol = ?"
            values.append(symbol)
        conn = sqlite3.connect(self.db_file, timeout=5)
        try:
            return conn.execute(query, values).fetchone()[0]
        finally:
            conn.close()

    def results_text(self):
        return results.summary(self.db_file, self.config["window_minutes"], self.config["alert_threshold_percent"],
                               self.config["fall_threshold_percent"])

    def status_text(self):
        config, running = self.config, time.monotonic() - self.started
        with self.symbols_lock:
            markets = len(self.tracked_symbols)
        silent = time.monotonic() - self.last_tick
        lines = [f"Scanner running for {self._format_duration(running)} on {socket.gethostname()}",
                 self.pause_text(),
                 f"Alert: {rule_text(config)} within {config['window_minutes']} min",
                 f"Markets: {markets} {config['quote_asset']} on {self.exchange.name.capitalize()}"]
        lines.append("Prices: coming in" if silent < 60 else
                     f"Prices: NONE for {self._format_duration(silent)}, check the connection")
        fill = config["window_minutes"] * 60 * 0.9 - running
        if config["require_full_window"] and fill > 0:
            lines.append(f"Warming up: no alerts for another {self._format_duration(fill)}")
        lines.append(f"Following {len(config['follow'])} coins (from {follow_text(config)}), "
                     f"ignoring {len(config['ignore'])}")
        try:
            lines.append(f"Alerts in the last 24 hours: {self.count_alerts(1)}")
        except sqlite3.Error as e:
            self.logger.warning(f"Counting alerts failed: {e}")
        return "\n".join(lines)

    # ---------- startup notice ----------

    @staticmethod
    def _system_uptime_seconds():
        """Seconds since the machine booted, or None if unknown."""
        return uptime_seconds()

    @staticmethod
    def _format_duration(seconds):
        seconds = int(seconds)
        if seconds < 60:
            return f"{seconds}s"
        days, rem = divmod(seconds, 86400)
        hours, rem = divmod(rem, 3600)
        minutes = rem // 60
        if days:
            return f"{days}d {hours}h"
        if hours:
            return f"{hours}h {minutes}m"
        return f"{minutes}m"

    def send_startup_notice(self):
        """
        Tells you the scanner came up, and why.

        A notice you did not expect is the useful part: it means the machine
        rebooted or the service crashed and systemd restarted it.
        """
        uptime = self._system_uptime_seconds()
        if uptime is None:
            cause = "started"
        elif uptime < 300:
            # The scanner starts seconds after boot, so a low system uptime means
            # the whole machine restarted, not just this service.
            cause = f"system rebooted ({self._format_duration(uptime)} ago)"
        else:
            cause = f"service restarted (system up {self._format_duration(uptime)})"

        with self.symbols_lock:
            pairs = len(self.tracked_symbols)

        tag = f"[{self.alert_label}] " if self.alert_label else ""
        text = (
            f"{tag}Scanner started\n"
            f"Host: {socket.gethostname()}\n"
            f"Cause: {cause}\n"
            f"Exchange: {self.exchange.name}\n"
            f"Tracking: {pairs} {self.config['quote_asset']} markets\n"
            f"Alert: {rule_text(self.config)} within "
            f"{self.config['window_minutes']} min\n"
            + (f"{self.pause_text()} Send /on to turn them on.\n" if self.is_paused() else "") +
            f"Time: {datetime.now(timezone.utc).strftime('%Y-%m-%d %H:%M:%S')} UTC"
        )
        self.logger.info(text.replace("\n", " | "))
        notice = {
            "symbol": "SCANNER",
            "event_time": datetime.now(timezone.utc),
            "baseline_price": 0.0,
            "current_price": 0.0,
            "change_percent": 0.0,
            "quote_volume": 0.0,
            "title": f"{tag}Scanner started",
            "body": f"{cause} - {pairs} {self.config['quote_asset']} markets on {self.exchange.name}",
            "text": text,
        }
        for sink in self.sinks:
            sink.send(notice)

    # ---------- websocket ----------

    def on_message(self, ws, message):
        try:
            if self.ws_deadline and time.monotonic() >= self.ws_deadline:
                self.logger.warning("Pre-emptive WebSocket reconnect")
                self.ws_deadline = None
                ws.close()
                return

            data = json.loads(message)
            if isinstance(data, dict) and data.get("event") == "error":
                self.logger.error(f"{self.exchange.name} sent an error: {data}")
                return
            for tick in self.exchange.parse_ticks(data):
                self.process_ticker(tick)
        except Exception as e:
            self.logger.error(f"Processing error: {e}")

    def on_open(self, ws):
        self.connected = True
        if self.failed_attempts:
            self.logger.info(f"Connection back after {self.failed_attempts} failed attempts "
                             f"({self._format_duration(time.monotonic() - self.outage_started)})")
            self.failed_attempts = 0
        self.ws_deadline = time.monotonic() + self.config["preemptive_reconnect_hours"] * 3600
        self.logger.info(f"Connected to the {self.exchange.name} WebSocket")
        self.subscribe(ws)

    def subscribe(self, ws):
        """
        Bitvavo needs an explicit market list, and forgets it on every reconnect,
        so this runs on each open and again whenever the market list changes.
        """
        if not self.exchange.ws_needs_subscribe:
            return
        with self.symbols_lock:
            symbols = set(self.tracked_symbols)
        if not symbols:
            return
        payload = self.exchange.subscribe_payload(symbols)
        if payload is None:
            return
        try:
            ws.send(json.dumps(payload))
            self.logger.info(f"Subscribed to {len(symbols)} {self.exchange.name} markets")
        except Exception as e:
            self.logger.error(f"Subscribing failed: {e}")

    def on_error(self, ws, error):
        if self.connected or not self.failed_attempts:
            self.logger.error(f"WebSocket error: {error}")

    def on_close(self, ws, code=None, msg=None):
        if self.connected or not self.failed_attempts:
            self.logger.warning(f"WebSocket closed: {code} {msg}")

    def next_delay(self, delay):
        """After a connection that worked, wait briefly; after each failed one, twice as long."""
        if self.connected:
            return self.config["reconnect_delay_seconds"]
        self.failed_attempts += 1
        if self.failed_attempts == 1:
            self.outage_started = time.monotonic()
            self.logger.warning(f"Cannot connect to {self.exchange.name}; retrying with growing waits "
                                f"(up to {self.config['reconnect_delay_max_seconds']}s). "
                                "Further failures are not logged until it is back.")
            return delay
        return min(delay * 2, self.config["reconnect_delay_max_seconds"])

    # ---------- lifecycle ----------

    def on_signal(self, signum=None, frame=None):
        """
        A signal interrupts the main thread wherever it is, often halfway through
        reading a message and holding the WebSocket's lock. Closing the connection
        from here would wait for that same lock forever, so another thread does it.
        """
        threading.Thread(target=self.shutdown, name="shutdown", daemon=True).start()

    def shutdown(self):
        if self.stop_event.is_set():
            return
        self.logger.info("Shutting down; flushing pending writes")
        self.stop_event.set()
        if self.ws:
            try:
                self.ws.close()
            except Exception:
                pass

    def _watch_stop_file(self, path):
        """Windows has no SIGTERM to ask for a clean stop; scanner_admin.py creates this file."""
        while not self.stop_event.wait(1):
            if os.path.exists(path):
                self.shutdown()

    def run(self):
        stop_file = os.environ.get("CRYPTO_SCANNER_STOP_FILE")
        if stop_file:
            threading.Thread(target=self._watch_stop_file, args=(stop_file,),
                             name="stop-file", daemon=True).start()
        try:
            signal.signal(signal.SIGINT, self.on_signal)
            signal.signal(signal.SIGTERM, self.on_signal)
        except ValueError:
            # run() was not called from the main thread; the caller handles stopping.
            pass

        if self.config["telegram_commands"] and self.sinks[0].enabled:
            CommandListener(self, TELEGRAM_BOT_TOKEN, TELEGRAM_CHAT_ID).start()

        while not self.stop_event.is_set():
            try:
                self.fetch_symbols()
                break
            except Exception as e:
                self.logger.error(f"Fetching symbols failed: {e}; retrying in 30s")
                if self.stop_event.wait(30):
                    break

        if self.config["notify_on_start"] and not self.stop_event.is_set():
            try:
                self.send_startup_notice()
            except Exception as e:
                self.logger.error(f"Startup notice failed: {e}")

        threading.Thread(target=self.symbol_refresh_loop, name="symbol-refresh", daemon=True).start()
        threading.Thread(target=self.lists_loop, name="lists", daemon=True).start()
        if self.config["measure_results"]:
            measurer = results.Measurer(self.exchange, self.db_file, self.logger, self.db.put, self.stop_event)
            threading.Thread(target=measurer.run, name="results", daemon=True).start()

        delay = self.config["reconnect_delay_seconds"]
        while not self.stop_event.is_set():
            self.connected = False
            try:
                self.ws = WebSocketApp(
                    self.exchange.ws_url,
                    on_open=self.on_open,
                    on_message=self.on_message,
                    on_error=self.on_error,
                    on_close=self.on_close,
                )
                # A failed connection does not raise: run_forever reports it to
                # on_error and returns. self.connected tells the two apart.
                self.ws.run_forever(ping_interval=20, ping_timeout=10, sslopt=ws_ssl_options())
            except Exception as e:
                self.logger.error(f"Reconnecting after error: {e}")
            delay = self.next_delay(delay)
            if self.stop_event.wait(delay):
                break

        self.flush_falls(force=True)
        if self.relay:
            self.relay.stop()           # first, so its last alerts still reach the channels
        for sink in self.sinks:
            sink.stop()
        self.db.stop()
        self.logger.info("Scanner stopped")

