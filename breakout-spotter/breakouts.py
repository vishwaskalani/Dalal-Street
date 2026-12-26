"""
breakouts.py — Find monthly and yearly breakouts in daily OHLCV data.

A breakout is a month that CLOSES above a resistance level the stock has
failed to get past for a while. Daily bars are rolled up into monthly candles:

  LEVEL     Walk back from month t over every earlier month whose high is
            below t's close. Those months are the base the stock just cleared,
            and the level is the highest high among them.
  HELD      How long ago that high printed decides the kind of breakout:
              MONTHLY   the level held 3–11 months
              YEARLY    the level held 12+ months (a 52-week-plus or
                        multi-year resistance)
            A level under 3 months old doesn't count. A stock that tops last
            month's high is trending, not breaking out of anything.

Both kinds are confirmed on a monthly close, never an intraday poke. Yearly
candles aren't used on purpose: "above last year's high" would count a stock
that topped a high printed on 31 December, which is a trend, not a base.

A breakout gets six checks. Each one targets a common way a breakout turns
out to be fake. They were kept because they held up in backtest.py on the
Nifty 200, 2009–2026, where about 40% of all breakouts were back below the
level within two months:

  MARGIN    Close at least 3% above the level. This is the strongest filter:
            fake rate 53% under 1% above, 38% at 3–5%, 23% at 5–10%. A
            close a hair over the level is often just a poke.
  VOLUME    Breakout month's average daily volume at least 1.3× the prior six
            months'. Fakes drop from ~44% to ~35%. Without buyers behind it,
            a breakout is often a drift that sellers at the level soak up.
  CLOSE     Close in the top 40% of the month's range. Weaker closes, with a
            long upper wick where the level was hit and sold, had negative
            median excess returns.
  BLUESKY   Nothing higher anywhere in the price history, so no overhead
            supply. Fake rate 29% vs 43% for breakouts still under an older
            peak.
  TREND     Price above its 200-DMA and the 50-DMA above the 200-DMA.
  RS        Beat the Nifty 50 over 6 months (monthly) or 12 months (yearly).
            Yearly breakouts that lagged the Nifty faked 53% of the time.

Three textbook rules were tested and dropped because they didn't help on this
data: "level tested twice", "tight base" (deep bases did better here, likely
survivorship, since today's index members are the ones that recovered) and
"not too extended" (breakouts that closed 10%+ above the level faked least).

See backtest.py for how these checks did on past data.
"""

from __future__ import annotations

from dataclasses import dataclass

import numpy as np
import pandas as pd


@dataclass(frozen=True)
class Timeframe:
    name: str
    min_base: int        # months the level must have held …
    max_base: int        # … and at most this many (longer = the next timeframe)
    vol_base: int        # earlier candles averaged for the volume baseline
    touch_tol: float     # a high within this of the level counts as a test
    rs_col: str          # daily-feature column used for relative strength
    near_pct: float      # this close below the level = on the watchlist


MONTHLY = Timeframe("MONTHLY", min_base=3, max_base=11, vol_base=6,
                    touch_tol=0.05, rs_col="rs6m", near_pct=0.05)
YEARLY = Timeframe("YEARLY", min_base=12, max_base=10_000, vol_base=6,
                   touch_tol=0.05, rs_col="rs12m", near_pct=0.07)
TIMEFRAMES = (MONTHLY, YEARLY)

VOL_MULT = 1.3
CLOSE_LOC_MIN = 0.6
MIN_MARGIN = 0.03

# Points per check (total 100), roughly in order of how much each one
# separated fakes from follow-through in backtest.py.
WEIGHTS = {
    "MARGIN": 25, "VOLUME": 20, "BLUESKY": 15, "CLOSE": 15, "RS": 15, "TREND": 10,
}


def daily_features(daily: pd.DataFrame, nifty_close: pd.Series) -> pd.DataFrame:
    """Moving averages and relative strength vs the Nifty, one row per day."""
    close = daily["Close"]
    nifty = nifty_close.reindex(close.index).ffill()
    f = pd.DataFrame(index=close.index)
    f["dma50"] = close.rolling(50, min_periods=50).mean()
    f["dma200"] = close.rolling(200, min_periods=200).mean()
    for col, days in (("rs6m", 126), ("rs12m", 252)):
        f[col] = close.pct_change(days, fill_method=None) - nifty.pct_change(days, fill_method=None)
    return f


def candles(daily: pd.DataFrame) -> pd.DataFrame:
    """Daily bars rolled up into monthly candles. `adv` is average daily volume."""
    g = daily.resample("ME")
    c = pd.DataFrame({
        "open": g["Open"].first(),
        "high": g["High"].max(),
        "low": g["Low"].min(),
        "close": g["Close"].last(),
        "adv": g["Volume"].mean(),
        "last_day": daily.index.to_series().resample("ME").max(),
    })
    return c.dropna(subset=["close"])


def _walk_back(high: np.ndarray, t: int, close: float) -> int:
    """Index of the latest candle before t whose high reaches `close` (-1 if none)."""
    j = t - 1
    while j >= 0 and high[j] < close:
        j -= 1
    return j


def _touches(high: np.ndarray, start: int, end: int, level: float, tol: float) -> int:
    """Separate occasions in high[start:end] that came within `tol` of `level`."""
    near = high[start:end] >= level * (1 - tol)
    # Each run of consecutive near-candles counts as one test.
    return int(np.sum(near[1:] & ~near[:-1]) + (1 if near.size and near[0] else 0))


def evaluate(c: pd.DataFrame, feats: pd.DataFrame, t: int, tf: Timeframe,
             price: float | None = None) -> dict | None:
    """
    The breakout closed by candle t, with its checks, or None if t's close
    didn't clear a level whose age fits the timeframe.

    `price` (default: t's close) is where the stock trades now. MARGIN is
    judged against it, so a breakout that has slipped back toward the level
    loses the check.
    """
    high = c["high"].to_numpy()
    close = float(c["close"].iat[t])
    j = _walk_back(high, t, close)
    start = j + 1                       # first candle of the cleared base
    if t - start < tf.min_base:
        return None
    r_pos = start + int(np.argmax(high[start:t]))
    level = float(high[r_pos])
    age = t - r_pos
    if not tf.min_base <= age <= tf.max_base:
        return None
    price = close if price is None else price

    lo_t, hi_t = float(c["low"].iat[t]), float(c["high"].iat[t])
    prev_adv = c["adv"].iloc[max(0, t - tf.vol_base):t].mean()
    vol_ratio = float(c["adv"].iat[t] / prev_adv) if prev_adv > 0 else np.nan
    close_loc = (close - lo_t) / (hi_t - lo_t) if hi_t > lo_t else 1.0
    margin = price / level - 1
    touches = _touches(high, start, t, level, tf.touch_tol)

    day = c["last_day"].iat[t]
    f = feats.loc[day] if day in feats.index else None
    trend = rs = None
    if f is not None and pd.notna(f["dma200"]):
        trend = bool(close > f["dma200"] and f["dma50"] > f["dma200"])
    if f is not None and pd.notna(f[tf.rs_col]):
        rs = float(f[tf.rs_col])

    checks = {
        "VOLUME": bool(vol_ratio >= VOL_MULT) if pd.notna(vol_ratio) else None,
        "CLOSE": close_loc >= CLOSE_LOC_MIN,
        "MARGIN": margin >= MIN_MARGIN,
        # Nothing higher in the history we have. yfinance starts in 1996 at
        # the earliest, so for very old listings this means "highest since 1996".
        "BLUESKY": j < 0,
        "TREND": trend,
        "RS": None if rs is None else rs > 0,
    }
    return {
        "t": t,
        "level": level,
        "level_date": c.index[r_pos],
        "base_candles": age,
        "close": close,
        "margin": margin,
        "vol_ratio": vol_ratio,
        "close_loc": close_loc,
        "touches": touches,
        "rs": rs,
        "checks": checks,
        "score": score(checks),
    }


def score(checks: dict) -> int:
    """Weighted share of checks passed, 0–100. Checks with no data count as half."""
    pts = sum(WEIGHTS[k] * (0.5 if v is None else float(v)) for k, v in checks.items())
    return round(pts)


def overhead(c: pd.DataFrame, t: int, tf: Timeframe) -> dict | None:
    """
    The level a close above which would be a breakout, if candle t's close is
    within `near_pct` of it. Recent highs (younger than `min_base`) don't
    count: just below last month's high is a pullback, not a setup.
    """
    high = c["high"].to_numpy()
    close = float(c["close"].iat[t])
    j = _walk_back(high, t, close)
    if j < 0 or not tf.min_base <= t - j <= tf.max_base:
        return None
    level = float(high[j])
    gap = level / close - 1
    if gap > tf.near_pct:
        return None
    return {
        "level": level, "level_date": c.index[j], "base_candles": t - j,
        "gap": gap, "touches": _touches(high, j, t, level, tf.touch_tol),
    }
