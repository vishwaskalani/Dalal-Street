#!/usr/bin/env python3
"""
backtest.py — How did past breakouts, and each fake-breakout check, play out?

    python backtest.py                  # universes/nifty200.csv
    python backtest.py --list my200.csv

Reruns breakouts.evaluate() on every completed month since 2009 for every
stock, then follows each breakout forward:

  FAKE      a monthly close back below the level within the next 2 months
  EXCESS    return over the next 6 months (monthly) or 12 months (yearly),
            minus the Nifty 50 over the same months
  HIT       share of breakouts with positive EXCESS

Each check is then split into pass vs fail. A useful check has a clearly
lower FAKE rate and higher EXCESS when it passes.

It also writes data/calibration.json, the measured rates chance.py turns into
each stock's breakout chance:

  hold          1 − FAKE rate, per timeframe and score band
  near          share of NEAR setups followed by a breakout that held within
                3 months, split by whether the stock was beating the Nifty
  close_above   share of months where price sat X% above a held level with
                N trading days left and the month still closed above it

Caveat: the universe is today's list. Stocks that broke out and then
collapsed out of the index aren't in it, so absolute returns read too rosy.
The pass-vs-fail comparisons inside the same universe are the part to trust.
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path

import numpy as np
import pandas as pd

import breakouts as bo
import chance
from breakspotter import DEFAULT_LIST, NIFTY, fetch_prices, load_universe

START = "2009-01-01"       # Nifty history (for RS) starts late 2007
FAKE_MONTHS = 2
HORIZON = {"MONTHLY": 6, "YEARLY": 12}


def events(prices: dict[str, pd.DataFrame], symbols: list[str]) -> pd.DataFrame:
    nifty = prices[NIFTY]
    n_close = bo.candles(nifty)["close"]
    rows = []
    for sym in symbols:
        daily = prices.get(sym)
        if daily is None or len(daily) < 400:
            continue
        c = bo.candles(daily)
        feats = bo.daily_features(daily, nifty["Close"])
        close = c["close"].to_numpy()
        nc = n_close.reindex(c.index).to_numpy()
        last = len(c) - 2                    # the final candle is still forming
        for t in range(13, last + 1):
            if c.index[t] < pd.Timestamp(START):
                continue
            for tf in bo.TIMEFRAMES:
                ev = bo.evaluate(c, feats, t, tf)
                if not ev:
                    continue
                h = HORIZON[tf.name]
                nxt = close[t + 1:t + 1 + FAKE_MONTHS]
                row = {
                    "TF": tf.name, "SYMBOL": sym, "MONTH": c.index[t],
                    "SCORE": ev["score"], "BASE": ev["base_candles"],
                    "MARGIN_PCT": ev["margin"] * 100, "VOL_X": ev["vol_ratio"],
                    "CLOSE_LOC": ev["close_loc"],
                    # 1.0/0.0/NaN, not bool: pandas averages object columns of
                    # mixed bool and NaN unreliably under groupby.
                    "FAKE": float((nxt < ev["level"]).any()) if len(nxt) == FAKE_MONTHS else np.nan,
                    "EXCESS": (close[t + h] / close[t] - nc[t + h] / nc[t]) * 100
                    if t + h <= last else np.nan,
                }
                row.update({f"chk_{k}": v for k, v in ev["checks"].items()})
                rows.append(row)
    return pd.DataFrame(rows)


def summarize(g: pd.DataFrame) -> dict:
    ex = g["EXCESS"].dropna()
    return {
        "n": len(g),
        "fake%": 100 * g["FAKE"].mean(),
        "median_excess%": ex.median(),
        "hit%": 100 * (ex > 0).mean(),
    }


def report(ev: pd.DataFrame) -> str:
    out = []
    for tf in bo.TIMEFRAMES:
        e = ev[ev["TF"] == tf.name]
        if e.empty:
            continue
        h = HORIZON[tf.name]
        out.append(f"━━ {tf.name} breakouts, {e['MONTH'].min():%Y}–{e['MONTH'].max():%Y}, "
                   f"excess over {h} months ━━")
        out.append(pd.DataFrame([summarize(e)], index=["all"]).round(1).to_string())

        rows = {}
        for k in bo.WEIGHTS:
            col = f"chk_{k}"
            for label, val in (("pass", True), ("fail", False)):
                g = e[e[col] == val]
                if len(g) >= 20:
                    rows[(k, label)] = summarize(g)
        out.append("\nBy check")
        out.append(pd.DataFrame(rows).T.round(1).to_string())

        buckets = pd.cut(e["SCORE"], [-1, 49, 69, 84, 100],
                         labels=["<50", "50-69", "70-84", "85+"])
        by_score = {str(b): summarize(g) for b, g in e.groupby(buckets, observed=True)}
        out.append("\nBy score")
        out.append(pd.DataFrame(by_score).T.round(1).to_string())
        out.append("")
    return "\n".join(out)


def near_events(prices: dict[str, pd.DataFrame], symbols: list[str]) -> pd.DataFrame:
    """Every past NEAR setup and whether a breakout that held followed it."""
    nifty = prices[NIFTY]["Close"]
    rows = []
    for sym in symbols:
        daily = prices.get(sym)
        if daily is None or len(daily) < 400:
            continue
        c = bo.candles(daily)
        feats = bo.daily_features(daily, nifty)
        close = c["close"].to_numpy()
        last = len(c) - 2
        for t in range(13, last - chance.NEAR_MONTHS - FAKE_MONTHS + 1):
            if c.index[t] < pd.Timestamp(START):
                continue
            for tf in bo.TIMEFRAMES:
                near = bo.overhead(c, t, tf)
                if not near:
                    continue
                rs = feats.loc[c["last_day"].iat[t], tf.rs_col]
                held = False
                for tp in range(t + 1, t + 1 + chance.NEAR_MONTHS):
                    # Breaking the level can make it either timeframe: a
                    # 10-month level is 12 months old two months later.
                    ev = next((e for e in (bo.evaluate(c, feats, tp, x) for x in bo.TIMEFRAMES)
                               if e and e["level"] >= near["level"] * 0.98), None)
                    if ev:
                        nxt = close[tp + 1:tp + 1 + FAKE_MONTHS]
                        held = not (nxt < ev["level"]).any()
                        break
                rows.append({"TF": tf.name, "RS_OK": bool(rs > 0) if pd.notna(rs) else False,
                             "HELD": float(held)})
    return pd.DataFrame(rows)


def forming_events(prices: dict[str, pd.DataFrame], symbols: list[str]) -> pd.DataFrame:
    """
    Months where, N trading days before month end, price was above a level
    that had held 3+ months, and whether the month closed above it.
    """
    rows = []
    for sym in symbols:
        daily = prices.get(sym)
        if daily is None or len(daily) < 400:
            continue
        c = bo.candles(daily)
        high, close = c["high"].to_numpy(), c["close"].to_numpy()
        by_month = {k: g["Close"].to_numpy() for k, g in daily.groupby(daily.index.to_period("M"))}
        periods = c.index.to_period("M")
        for t in range(13, len(c) - 1):
            if c.index[t] < pd.Timestamp(START):
                continue
            closes = by_month[periods[t]]
            for left in chance.DAYS_LEFT:
                if len(closes) <= left:
                    continue
                px = closes[-1 - left]
                start = bo._walk_back(high, t, px) + 1
                if t - start < bo.MONTHLY.min_base:
                    continue
                r_pos = start + int(np.argmax(high[start:t]))
                if t - r_pos < bo.MONTHLY.min_base:
                    continue
                level = high[r_pos]
                rows.append({"LEFT": left, "MARGIN_PCT": (px / level - 1) * 100,
                             "CLOSED_ABOVE": float(close[t] > level)})
    return pd.DataFrame(rows)


def calibrate(ev: pd.DataFrame, near: pd.DataFrame, forming: pd.DataFrame) -> dict:
    band = ev["SCORE"].map(chance.score_band)
    hold = {tf.name: [round(1 - ev.loc[(ev["TF"] == tf.name) & (band == b), "FAKE"].mean(), 3)
                      for b in range(len(chance.SCORE_EDGES))]
            for tf in bo.TIMEFRAMES}
    near_rates = {tf.name: {key: round(near.loc[(near["TF"] == tf.name) & (near["RS_OK"] == ok),
                                                "HELD"].mean(), 3)
                            for key, ok in (("rs", True), ("no_rs", False))}
                  for tf in bo.TIMEFRAMES}
    m_band = np.searchsorted(chance.MARGIN_EDGES, forming["MARGIN_PCT"], side="right") - 1
    close_above = [[round(forming.loc[(forming["LEFT"] == left) & (m_band == m),
                                      "CLOSED_ABOVE"].mean(), 3)
                    for m in range(len(chance.MARGIN_EDGES))]
                   for left in chance.DAYS_LEFT]
    return {
        "measured_on": f"{ev['MONTH'].min():%Y}–{ev['MONTH'].max():%Y}",
        "score_edges": chance.SCORE_EDGES, "hold": hold,
        "near": near_rates,
        "days_left": chance.DAYS_LEFT, "margin_edges": chance.MARGIN_EDGES,
        "close_above": close_above,
    }


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--list", type=Path, default=DEFAULT_LIST)
    args = ap.parse_args()

    universe = load_universe(args.list)
    prices = fetch_prices(list(universe["SYMBOL"]))
    symbols = list(universe["SYMBOL"])
    ev = events(prices, symbols)
    text = report(ev)
    print(text)
    out = Path(__file__).parent / "data"
    out.mkdir(exist_ok=True)
    (out / "backtest.txt").write_text(text + "\n")

    cal = calibrate(ev, near_events(prices, symbols), forming_events(prices, symbols))
    chance.CALIBRATION.write_text(json.dumps(cal, indent=2, ensure_ascii=False) + "\n")
    print(f"Wrote {chance.CALIBRATION.relative_to(Path(__file__).parent)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
