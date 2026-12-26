"""
What did the price do after each alert, and did the trend before it matter?

A day after an alert, the scanner looks up the trend at that moment and the prices
since, and stores them in the `outcomes` table next to `alerts`. Everything comes
from past candles, so it also works for alerts from before this existed, and when
the machine was off in between.

    ./venv/bin/python results.py          alerts that fit the current settings
    ./venv/bin/python results.py --all    every measured alert

Send /results to the bot for the same summary.
"""
import glob
import re
import sqlite3
import statistics
import sys
from datetime import datetime, timedelta, timezone

import requests

from trend import DAY_MS, HIGH_DAYS, analyse

MINUTE_MS = 60_000
STEP_MS = 5 * MINUTE_MS
HOUR_MS = 60 * MINUTE_MS
# Below this many alerts in a group, a percentage is mostly luck.
ENOUGH = 30
LABELS = ("rising", "sideways", "falling", "too new")

TABLE = """
    CREATE TABLE IF NOT EXISTS outcomes (
        alert_id INTEGER PRIMARY KEY,
        trend TEXT, trend_change REAL, up_days INTEGER, below_high REAL,
        price_1h REAL, price_24h REAL, high_24h REAL, low_24h REAL
    )
"""
COLUMNS = ("alert_id", "trend", "trend_change", "up_days", "below_high",
           "price_1h", "price_24h", "high_24h", "low_24h")


def save(cur, outcome):
    cur.execute(f"INSERT OR REPLACE INTO outcomes ({', '.join(COLUMNS)}) "
                f"VALUES ({', '.join('?' * len(COLUMNS))})", [outcome.get(c) for c in COLUMNS])


def to_ms(event_time):
    t = datetime.fromisoformat(event_time)
    return int((t if t.tzinfo else t.replace(tzinfo=timezone.utc)).timestamp() * 1000)


# --------------------------------------------------------------- measuring

def after_alert(rows, alert_ms, alert_price):
    """
    rows: 5-minute candles [(start_ms, high, low, close)] in any order.
    -> prices after 1 and 24 hours and the extremes, or {} when nothing was traded.
    Only candles that lie completely after the alert count: the one it fell in also
    holds the rise itself.
    """
    rows = sorted(r for r in rows if r[0] >= alert_ms and r[0] + STEP_MS <= alert_ms + DAY_MS)
    if not rows:
        return {}
    # No trade means no candle, and the price stayed where it was.
    first_hour = [r for r in rows if r[0] + STEP_MS <= alert_ms + HOUR_MS]
    return {"price_1h": first_hour[-1][3] if first_hour else alert_price,
            "price_24h": rows[-1][3],
            "high_24h": max(r[1] for r in rows), "low_24h": min(r[2] for r in rows)}


class Measurer:
    PER_ROUND = 20

    def __init__(self, exchange, db_file, logger, put, stop_event):
        self.exchange, self.db_file, self.logger = exchange, db_file, logger
        self.put, self.stop_event = put, stop_event
        self.session = requests.Session()

    def run(self):
        wait = 60                       # not during the start-up rush
        while not self.stop_event.wait(wait):
            wait = 600
            try:
                self.round()
            except Exception as e:
                self.logger.warning(f"Measuring alerts: {e}; trying again in 10 minutes")

    def round(self, now=None):
        """Measures alerts that are a day old. -> how many"""
        ready = ((now or datetime.now(timezone.utc)) - timedelta(hours=24, minutes=10)).isoformat()
        conn = sqlite3.connect(self.db_file, timeout=5)
        try:
            alerts = conn.execute(
                "SELECT a.id, a.symbol, a.event_time, a.current_price FROM alerts a "
                "LEFT JOIN outcomes o ON o.alert_id = a.id "
                "WHERE o.alert_id IS NULL AND a.event_time < ? ORDER BY a.id LIMIT ?",
                (ready, self.PER_ROUND)).fetchall()
        finally:
            conn.close()
        done = 0
        for alert in alerts:
            if self.stop_event.wait(0.5):       # spread the requests
                break
            self.put({"action": "outcome", **self.measure(*alert)})
            done += 1
        if done:
            self.logger.info(f"Measured what happened after {done} alert(s)")
        return done

    def measure(self, alert_id, symbol, event_time, price):
        at = to_ms(event_time)
        outcome = {"alert_id": alert_id}
        prices = self._candles(symbol, "5m", at, at + DAY_MS)
        days = self._candles(symbol, "1d", at - (HIGH_DAYS + 2) * DAY_MS, at)
        outcome.update(after_alert(prices, at, price))
        info = analyse([(ts, high, close) for ts, high, _low, close in days], price, now_ms=at)
        if info:
            outcome.update(trend=info["label"] or "too new", trend_change=info["change"],
                           up_days=info["up"], below_high=info["below_high"])
        return outcome

    def _candles(self, symbol, interval, start, end):
        url, params = self.exchange.candles_request(symbol, interval, start, end)
        r = self.session.get(url, params=params, timeout=15)
        if r.status_code in (400, 404):
            # No longer traded. Stored without prices, or it would be asked for forever.
            return []
        r.raise_for_status()
        return self.exchange.parse_candles(r.json())


# ---------------------------------------------------------------- summary

def load(db_file):
    """-> (measured alerts from old to new, number still waiting)"""
    conn = sqlite3.connect(f"file:{db_file}?mode=ro", uri=True, timeout=5)
    try:
        if not conn.execute("SELECT 1 FROM sqlite_master WHERE name = 'outcomes'").fetchone():
            return [], conn.execute("SELECT COUNT(*) FROM alerts").fetchone()[0]
        rows = conn.execute(
            "SELECT a.symbol, a.event_time, a.current_price, a.change_percent, a.message, "
            "o.trend, o.price_1h, o.price_24h FROM alerts a JOIN outcomes o ON o.alert_id = a.id "
            "ORDER BY a.event_time").fetchall()
        waiting = conn.execute("SELECT COUNT(*) FROM alerts WHERE id NOT IN "
                               "(SELECT alert_id FROM outcomes)").fetchone()[0]
    finally:
        conn.close()
    result = []
    for symbol, when, price, rise, message, trend, price_1h, price_24h in rows:
        window = re.search(r"^Window: (\d+) min", message or "", re.M)
        result.append({"symbol": symbol, "ms": to_ms(when), "rise": rise, "trend": trend,
                       "window": int(window[1]) if window else None,
                       "after_1h": (price_1h / price - 1) * 100 if price_1h and price else None,
                       "after_24h": (price_24h / price - 1) * 100 if price_24h and price else None})
    return result, waiting


def independent(alerts):
    """One alert per coin per 24 hours: two alerts an hour apart share the same next day."""
    last, kept = {}, []
    for a in alerts:
        if a["ms"] - last.get(a["symbol"], -DAY_MS) >= DAY_MS:
            last[a["symbol"]] = a["ms"]
            kept.append(a)
    return kept


def _higher(group, key="after_24h"):
    return sum(a[key] > 0 for a in group)


def _line(name, group):
    n = len(group)
    return (f"{name}: {n} | higher after 1h {_higher(group, 'after_1h') / n:.0%}, "
            f"after 24h {_higher(group) / n:.0%} | "
            f"middle result after 24h {statistics.median(a['after_24h'] for a in group):+.1f}%")


def verdict(alerts):
    """Rising against all the others, and only once there is enough of both."""
    rising = [a for a in alerts if a["trend"] == "rising"]
    rest = [a for a in alerts if a["trend"] in ("sideways", "falling")]
    if len(rising) < ENOUGH or len(rest) < ENOUGH:
        return (f"Too early to say if the trend matters: needs {ENOUGH} rising (now {len(rising)}) "
                f"and {ENOUGH} sideways or falling (now {len(rest)}).")
    a, b = _higher(rising) / len(rising), _higher(rest) / len(rest)
    both = (_higher(rising) + _higher(rest)) / (len(rising) + len(rest))
    # Two-proportion z-test: could chance alone give a difference this large?
    error = (both * (1 - both) * (1 / len(rising) + 1 / len(rest))) ** 0.5
    numbers = f"rising was higher after 24h in {a:.0%}, the others in {b:.0%}"
    if error == 0 or abs(a - b) / error < 1.96:
        return f"No clear difference so far: {numbers}. That can be chance."
    return f"There seems to be a difference: {numbers}. Chance is unlikely, but the past is no promise."


def summary(db_file, window=None, threshold=None, fall_threshold=None):
    """window and thresholds: only alerts that fit these settings; None for all."""
    everything, waiting = load(db_file)
    usable = [a for a in everything if a["after_24h"] is not None and a["trend"]]
    # Never mixed: what follows a rise says nothing about what follows a fall.
    rises, falls = [a for a in usable if a["rise"] >= 0], [a for a in usable if a["rise"] < 0]
    parts = [("a rise" if falls else "an alert", "+", rises, threshold)] if rises or not falls else []
    if falls:
        parts.append(("a fall", "-", falls, fall_threshold))
    lines, other, again = [], 0, 0
    for name, sign, group, limit in parts:
        fitting = [a for a in group if (window is None or a["window"] == window)
                   and (limit is None or abs(a["rise"]) >= limit)]
        alerts = independent(fitting)
        other, again = other + len(group) - len(fitting), again + len(fitting) - len(alerts)
        settings = "all settings" if window is None else f"{sign}{limit:g}% within {window} min"
        if lines:
            lines.append("")
        lines.append(f"After {name} ({settings}): {len(alerts)} measured")
        lines += [_line(label, same) for label in LABELS
                  for same in [[a for a in alerts if a["trend"] == label]] if same]
        lines.append(verdict(alerts))
    if len(parts) > 1:
        lines.append("")
    notes = [(waiting, "waiting: an alert is measured after 24 hours"),
             (other, "left out: made with other settings"),
             (again, "left out: same coin again within 24 hours"),
             (len(everything) - len(usable), "left out: no prices available")]
    lines += [f"{n} {text}" for n, text in notes if n]
    lines.append("Fees not included. No advice.")
    return "\n".join(lines)


def main():
    import scanner_core
    config = scanner_core.load_config()
    files = sorted(glob.glob(f"crypto_alerts_*_{config['exchange']}.db"))
    if not files:
        sys.exit("No database here yet: the scanner has not run on this computer.")
    for name in files:
        print(f"{name}\n" + (summary(name) if "--all" in sys.argv else
              summary(name, config["window_minutes"], config["alert_threshold_percent"],
                      config["fall_threshold_percent"])) + "\n")


if __name__ == "__main__":
    main()
