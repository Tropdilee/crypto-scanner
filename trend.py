"""
Extra information about a coin: its trend, and the names on the follow and ignore lists.

The trend is measured over the 7 full days BEFORE today. An alert means the coin
has just jumped, so a trend that includes today would nearly always say "rising".

It describes what happened. It does not predict anything and is not a signal to buy.
"""
import re
import time

import requests

DAY_MS = 86_400_000
TREND_DAYS = 7
HIGH_DAYS = 30
# A 7-day change smaller than this is called sideways.
FLAT_PERCENT = 5.0
MAX_LIST = 100
_COIN = re.compile(r"^[A-Z0-9]{1,20}$")


# ------------------------------------------------------------------- coins

def base_coin(symbol, quote):
    """'BTC-EUR' or 'BTCUSDC' -> 'BTC'. The lists hold coins, so they survive a change of exchange."""
    symbol = str(symbol).strip().upper()
    if "-" in symbol:
        return symbol.split("-")[0]
    if quote and symbol.endswith(quote) and len(symbol) > len(quote):
        return symbol[:-len(quote)]
    return symbol


def valid_coin(name):
    return bool(_COIN.match(str(name)))


def clean_coins(value, quote=""):
    """-> (sorted unique coins, entries that are not a coin name)"""
    if isinstance(value, str):
        value = re.split(r"[\s,;]+", value)
    good, bad = set(), []
    for item in value if isinstance(value, (list, tuple)) else []:
        coin = base_coin(item, quote)
        if _COIN.match(coin):
            good.add(coin)
        elif str(item).strip():
            bad.append(str(item)[:20])
    return sorted(good)[:MAX_LIST], bad


# ------------------------------------------------------------------- trend

def analyse(rows, price=None, now_ms=None):
    """
    rows: daily candles [(start_ms, high, close)] in any order, today's included.
    -> {"price", "today", "days", "change", "up", "label", "below_high", "high_days"} or None.
    The trend values are None for a coin that is too new.
    """
    if not rows:
        return None
    today = int((time.time() * 1000 if now_ms is None else now_ms) // DAY_MS)
    by_day = {int(ts // DAY_MS): (high, close) for ts, high, close in rows}
    # A day without trades has no candle: the price stayed where it was.
    closes, highs, last = [], [], None
    for day in range(min(by_day), today):
        high, close = by_day.get(day, (last, last))
        closes.append(close)
        highs.append(high)
        last = close
    if price is None:
        price = by_day[today][1] if today in by_day else last
    result = {"price": price, "days": len(closes), "today": None, "change": None, "up": None,
              "label": None, "below_high": None, "high_days": min(len(highs), HIGH_DAYS)}
    if not closes:
        return result
    result["today"] = (price / closes[-1] - 1) * 100
    result["below_high"] = (1 - price / max(highs[-HIGH_DAYS:])) * 100
    if len(closes) > TREND_DAYS:
        window = closes[-TREND_DAYS - 1:]
        change = (window[-1] / window[0] - 1) * 100
        result["change"] = change
        result["up"] = sum(b > a for a, b in zip(window, window[1:]))
        result["label"] = ("rising" if change >= FLAT_PERCENT else
                           "falling" if change <= -FLAT_PERCENT else "sideways")
    return result


def trend_lines(info):
    """The lines added to an alert."""
    if info["label"]:
        lines = [f"{TREND_DAYS} days before today: {info['label']}, {info['change']:+.1f}%, "
                 f"{info['up']} of {TREND_DAYS} days up"]
    else:
        lines = [f"Trend: too new, about {info['days']} full days of prices"]
    if info["below_high"] is not None:
        below = info["below_high"]
        lines.append(f"{info['high_days']} days: " + ("new high" if below <= 0 else f"{below:.0f}% below the high"))
    return lines


def overview_line(coin, info, quote):
    """One followed coin in the daily overview."""
    if not info:
        return f"{coin}: no prices available"
    parts = [f"{coin}: {info['price']:.6g} {quote}"]
    if info["today"] is not None:
        parts.append(f"today {info['today']:+.1f}%")
    parts.append(f"7 days {info['label']} {info['change']:+.1f}%" if info["label"] else "too new for a trend")
    if info["below_high"] is not None:
        parts.append("new high" if info["below_high"] <= 0 else f"{info['below_high']:.0f}% below high")
    return " | ".join(parts)


class TrendReader:
    """Reads daily candles. Gives up quickly, because an alert is waiting for the answer."""

    TIMEOUT = 5
    REST_AFTER_FAILURE = 60

    def __init__(self, exchange, logger):
        self.exchange, self.logger = exchange, logger
        self.session = requests.Session()
        self.skip_until = 0.0

    def read(self, symbol, price=None):
        """-> see analyse(); None when the exchange does not answer."""
        if time.monotonic() < self.skip_until:
            return None
        try:
            url, params = self.exchange.daily_candles_request(symbol, HIGH_DAYS + 2)
            r = self.session.get(url, params=params, timeout=self.TIMEOUT)
            r.raise_for_status()
            return analyse(self.exchange.parse_daily_candles(r.json()), price)
        except Exception as e:
            # Otherwise a wave of alerts would each wait for the same dead connection.
            self.skip_until = time.monotonic() + self.REST_AFTER_FAILURE
            self.logger.warning(f"No trend for {symbol}: {e}; sending alerts without it for a minute")
            return None
