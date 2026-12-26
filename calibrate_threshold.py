"""
Measures which threshold/window combination makes sense for your scanner.

Replays the scanner's exact alert rule over real 1-minute candles and reports,
per combination, how often you would be alerted and what the price did next.

It mirrors the live scanner:
  - rise is measured from the window's LOW (intra-minute wicks included), and
  - with require_new_high, the price must also be at the window's HIGH.
With --falls it is the same rule upside down: from the window's high, at a new low.
A close-only replay cannot see wicks, which is exactly what produced the
"alert on a falling coin" problem, so this uses high/low as well.

Usage:
  ./venv/bin/python calibrate_threshold.py                 # exchange from config.json
  ./venv/bin/python calibrate_threshold.py --exchange binance
  ./venv/bin/python calibrate_threshold.py --coins 60 --days 21
  ./venv/bin/python calibrate_threshold.py --falls         # fall alerts instead of rises

Coins are sampled evenly across the whole volume ranking, not just the biggest,
because the scanner watches every market and thin ones behave very differently.

Note: this measures how the ALERT behaves, not whether a trade is profitable.
Fees, spread and slippage are not included. It is for tuning notifications,
not trading advice.
"""
import argparse
import json
import os
import statistics
import sys
import time

import requests

THRESHOLDS = [3.0, 5.0, 7.0, 10.0, 15.0]
WINDOWS = [5, 15, 30, 60]
COOLDOWN_MIN = 60           # the same move counts only once per hour per coin
LIQUID_EUR = 100_000        # split point for the liquid/thin comparison

session = requests.Session()


def get(url, params=None):
    for _ in range(5):
        r = session.get(url, params=params, timeout=20)
        if r.status_code in (418, 429):
            wait = int(r.headers.get("Retry-After", 10))
            print(f"  rate limited, waiting {wait}s", file=sys.stderr)
            time.sleep(wait)
            continue
        r.raise_for_status()
        # Stay well inside Bitvavo's 1000-per-minute budget.
        left = r.headers.get("bitvavo-ratelimit-remaining")
        if left is not None and int(left) < 100:
            time.sleep(10)
        return r.json()
    raise RuntimeError(f"{url} stayed rate-limited")


# ---------------------------------------------------------------- exchanges

class Bitvavo:
    name, quote = "bitvavo", "EUR"
    base = "https://api.bitvavo.com/v2"

    def universe(self):
        """[(market, 24h quote volume)] for every tradable market, biggest first."""
        markets = {m["market"] for m in get(f"{self.base}/markets")
                   if m["quote"] == self.quote and m["status"] == "trading"}
        vols = [(t["market"], float(t.get("volumeQuote") or 0))
                for t in get(f"{self.base}/ticker/24h") if t["market"] in markets]
        return sorted(vols, key=lambda x: x[1], reverse=True)

    def candles(self, market, days):
        """{minute_ms: (high, low, close)}. Bitvavo returns newest first, 1440 per page."""
        end = int(time.time() * 1000)
        start = end - days * 86400 * 1000
        out = {}
        while end > start:
            rows = get(f"{self.base}/{market}/candles",
                       {"interval": "1m", "limit": 1440, "start": start, "end": end})
            if not rows:
                break
            for ts, _o, h, l, c, _v in rows:
                out[int(ts)] = (float(h), float(l), float(c))
            oldest = min(int(r[0]) for r in rows)
            if oldest >= end:
                break
            end = oldest - 1
            time.sleep(0.07)
        return out


class Binance:
    name, quote = "binance", "USDC"
    base = "https://api.binance.com"
    skip = ("USD1", "USDE", "FDUSD", "EUR", "XAUT", "BFUSD", "PAXG")

    def universe(self):
        t = [x for x in get(f"{self.base}/api/v3/ticker/24hr")
             if x["symbol"].endswith(self.quote) and not x["symbol"].startswith(self.skip)]
        return sorted(((x["symbol"], float(x["quoteVolume"])) for x in t),
                      key=lambda x: x[1], reverse=True)

    def candles(self, symbol, days):
        end = int(time.time() * 1000)
        cursor = end - days * 86400 * 1000
        out = {}
        while cursor < end:
            rows = get(f"{self.base}/api/v3/klines",
                       {"symbol": symbol, "interval": "1m", "startTime": cursor, "limit": 1000})
            if not rows:
                break
            for r in rows:
                out[int(r[0])] = (float(r[2]), float(r[3]), float(r[4]))
            cursor = int(rows[-1][0]) + 60_000
            if len(rows) < 1000:
                break
            time.sleep(0.1)
        return out


EXCHANGES = {"bitvavo": Bitvavo, "binance": Binance}


# ---------------------------------------------------------------- replay

def to_series(candles):
    """
    One bar per minute, gaps filled. Thin markets simply have no candle for a
    minute without trades; the price did not move, so carry the last close.
    """
    if not candles:
        return []
    keys = sorted(candles)
    bars, last_close = [], None
    for ts in range(keys[0], keys[-1] + 60_000, 60_000):
        if ts in candles:
            bars.append(candles[ts])
            last_close = candles[ts][2]
        elif last_close is not None:
            bars.append((last_close, last_close, last_close))
    return bars


def simulate(bars, window, threshold, require_new_high, falls=False):
    """The live rule, minute by minute."""
    events, last = [], -10**9
    for i in range(window, len(bars)):
        if i - last < COOLDOWN_MIN:
            continue
        w = bars[i - window:i]
        low = min(b[1] for b in w)
        high = max(b[0] for b in w)
        price = bars[i][2]
        if low <= 0:
            continue
        size = (high - price) / high if falls else (price - low) / low
        if size * 100 < threshold:
            continue
        if require_new_high and (price > low if falls else price < high):
            continue
        events.append(i)
        last = i
    return events


def evaluate(series, window, threshold, require_new_high, falls=False):
    total, falling, h1, best, worst = 0, 0, [], [], []
    for bars in series:
        if len(bars) < window + 120:
            continue
        for i in simulate(bars, window, threshold, require_new_high, falls):
            total += 1
            price = bars[i][2]
            if i >= 60:
                if price < bars[i - 60][2]:
                    falling += 1
            if i + 60 < len(bars):
                h1.append((bars[i + 60][2] - price) / price * 100)
                path = bars[i + 1:i + 61]
                best.append((max(b[0] for b in path) - price) / price * 100)
                worst.append((min(b[1] for b in path) - price) / price * 100)
    return total, falling, h1, best, worst


def report(title, series, days, scale, require_new_high, falls=False):
    print(f"\n{title}")
    print(f"{'window':>7} {'thresh':>7} {'alerts/day':>11} {'down vs 1h':>11} "
          f"{'higher 1h':>10} {'median 1h':>10} {'best 1h':>8} {'worst 1h':>9}")
    print("-" * 80)
    for window in WINDOWS:
        for threshold in THRESHOLDS:
            total, falling, h1, best, worst = evaluate(series, window, threshold, require_new_high, falls)
            if not total:
                print(f"{window:>6}m {threshold:>6.0f}% {0:>11.1f} {'-':>11} {'-':>10} {'-':>10} {'-':>8} {'-':>9}")
                continue
            per_day = total / days * scale
            up = 100 * sum(1 for x in h1 if x > 0) / len(h1) if h1 else 0
            note = "  (few events)" if total < 10 else ""
            print(f"{window:>6}m {threshold:>6.0f}% {per_day:>11.1f} {100*falling/total:>10.0f}% "
                  f"{up:>9.0f}% {statistics.median(h1) if h1 else 0:>9.2f}% "
                  f"{statistics.median(best) if best else 0:>7.2f}% "
                  f"{statistics.median(worst) if worst else 0:>8.2f}%{note}")
        print()


def default_exchange():
    try:
        with open("config.json", encoding="utf-8") as f:
            name = json.load(f).get("exchange", "bitvavo")
        return name if name in EXCHANGES else "bitvavo"
    except (OSError, ValueError):
        return "bitvavo"


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--exchange", choices=sorted(EXCHANGES), default=default_exchange())
    ap.add_argument("--coins", type=int, default=40, help="coins to sample (default 40)")
    ap.add_argument("--days", type=int, default=14, help="days of history (default 14)")
    ap.add_argument("--no-new-high", action="store_true",
                    help="replay without require_new_high, to compare")
    ap.add_argument("--falls", action="store_true", help="replay fall alerts instead of rises")
    args = ap.parse_args()

    ex = EXCHANGES[args.exchange]()
    universe = ex.universe()
    # Evenly spaced through the volume ranking, so thin markets are represented
    # in proportion to how many of them the scanner actually watches.
    step = max(len(universe) / args.coins, 1)
    sample = [universe[int(i * step)] for i in range(min(args.coins, len(universe)))]
    scale = len(universe) / len(sample)

    print(f"{ex.name}: {len(universe)} {ex.quote} markets; sampling {len(sample)} across the "
          f"volume ranking, {args.days} days of 1m candles")
    print(f"alerts on {'falls' if args.falls else 'rises'} | "
          f"require_new_high: {'off' if args.no_new_high else 'on'} | cooldown {COOLDOWN_MIN} min/coin")

    liquid, thin = [], []
    for n, (market, vol) in enumerate(sample, 1):
        try:
            bars = to_series(ex.candles(market, args.days))
            (liquid if vol >= LIQUID_EUR else thin).append(bars)
            print(f"  [{n}/{len(sample)}] {market:<14} {vol:>14,.0f}/day  {len(bars)} min",
                  file=sys.stderr)
        except Exception as e:
            print(f"  [{n}/{len(sample)}] {market} skipped: {e}", file=sys.stderr)

    rnh = not args.no_new_high
    report(f"ALL MARKETS - alerts/day extrapolated to all {len(universe)} markets",
           liquid + thin, args.days, scale, rnh, args.falls)
    report(f"LIQUID ONLY (>= {LIQUID_EUR:,} {ex.quote}/day: {len(liquid)} of {len(sample)} sampled) "
           f"- what min_quote_volume_24h={LIQUID_EUR} would leave you", liquid, args.days, scale, rnh, args.falls)

    print("Columns:")
    print("  alerts/day   - estimated for the whole scanner, not just the sample")
    print("  down vs 1h   - alerts where the coin was lower than an hour earlier")
    print("  higher 1h    - alerts where the price was higher an hour later")
    print("  median 1h    - median price change one hour after the alert")
    print("  best/worst   - median of the highest / lowest point in the hour after")
    print("\nLiquidity is judged on current 24h volume. Fees, spread and slippage are")
    print("not included. This tunes your alerts; it is not trading advice.")


if __name__ == "__main__":
    main()
