#!/usr/bin/env python3
"""
breakspotter.py — Scan a list of stocks for monthly and yearly breakouts.

    python breakspotter.py                          # Nifty 200
    python breakspotter.py --universe fundamentals  # the screener.in fundamentals screen
    python breakspotter.py --list my200.csv         # any list of your own
    python breakspotter.py --mail-to you@x.com      # also mail the report

Named universes live in universes.py. A custom list can be a CSV with a
Symbol column (NSE's index files work as-is) or a text file with one symbol
per line of NSE symbols (RELIANCE, M&M, BAJAJ-AUTO). A trailing .NS is fine.
Yahoo has no data for BSE-only scrips (numeric codes like 526775) or most NSE
SME listings. Those are reported as missing.

For each stock and timeframe, one status:

  FORMING     This month is trading above the level, but the month hasn't
              closed. It only counts once the month closes above it.
  CONFIRMED   One of the last two months closed above the level and price is
              still above it.
  FAILED      One of the last two months closed above the level, but price is
              back below it. That's a fake breakout, so treat the level as
              resistance again.
  NEAR        Within 5% (monthly) / 7% (yearly) below a level that has held,
              so it goes on the watchlist.

MONTHLY = the level held 3–11 months. YEARLY = it held 12+ months.
CHANCE = the share of similar past setups that turned into a breakout that
held (see chance.py).

Writes data/<universe>/:
  breakouts.csv   every hit, with its chance
  report.txt      what's printed
  monthly.csv.gz  monthly candles for the hits (the app's charts)
  meta.json       when it ran, price date, market regime, missing symbols
Prices come from Yahoo Finance and are cached per day in .cache/.
"""

from __future__ import annotations

import argparse
import json
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import numpy as np
import pandas as pd
import yfinance as yf

import breakouts as bo
import chance
from universes import UNIVERSES

HERE = Path(__file__).parent
CACHE_DIR = HERE / ".cache"
DATA_DIR = HERE / "data"
DEFAULT_LIST = UNIVERSES["nifty200"].path
NIFTY = "^NSEI"
IST = timezone(timedelta(hours=5, minutes=30))

STATUS_ORDER = {"FORMING": 0, "CONFIRMED": 1, "FAILED": 2, "NEAR": 3}
# Months searched for a breakout: this month and the two before it. An older
# breakout that's still holding is a trend you're late to, not a fresh signal.
RECENT = 3
DOWNLOAD_TRIES = 3         # Yahoo drops tickers at random; retry the empties
CHART_MONTHS = 72          # monthly candles kept per hit for the app's chart


def load_universe(path: Path) -> pd.DataFrame:
    """SYMBOL, plus NAME / INDUSTRY when the file has them."""
    if path.suffix.lower() == ".csv":
        df = pd.read_csv(path, dtype=str)
        cols = {c.lower().strip(): c for c in df.columns}
        sym = cols.get("symbol") or df.columns[0]
        out = pd.DataFrame({"SYMBOL": df[sym]})
        for want, keys in (("NAME", ("name", "company name")), ("INDUSTRY", ("industry",))):
            col = next((cols[k] for k in keys if k in cols), None)
            if col:
                out[want] = df[col]
    else:
        text = path.read_text().replace(",", "\n")
        out = pd.DataFrame({"SYMBOL": [s for s in text.split() if s]})
    out["SYMBOL"] = (out["SYMBOL"].astype(str).str.strip().str.upper()
                     .str.removesuffix(".NS"))
    return out.drop_duplicates("SYMBOL").reset_index(drop=True)


def _download(symbols: list[str], threads: bool) -> dict[str, pd.DataFrame]:
    tickers = [s if s.startswith("^") else f"{s}.NS" for s in symbols]
    # auto_adjust=False keeps raw OHLC (split-adjusted, not dividend-
    # adjusted), the same prices a TradingView chart shows, so the levels
    # match what you'd draw yourself.
    raw = yf.download(tickers, period="max", interval="1d", group_by="ticker",
                      auto_adjust=False, threads=threads, progress=False)
    out = {}
    for sym, tk in zip(symbols, tickers):
        if tk not in raw.columns.get_level_values(0):
            continue
        d = raw[tk][["Open", "High", "Low", "Close", "Volume"]].dropna(subset=["Close"])
        if not d.empty:
            d.index = pd.DatetimeIndex(d.index).tz_localize(None)
            out[sym] = d
    return out


def fetch_prices(symbols: list[str], use_cache: bool = True) -> dict[str, pd.DataFrame]:
    """Full daily history per symbol (plus the Nifty under NIFTY), split-adjusted."""
    CACHE_DIR.mkdir(exist_ok=True)
    cp = CACHE_DIR / f"prices_{datetime.now(IST):%Y-%m-%d}.pkl"
    cached: dict[str, pd.DataFrame] = {}
    if use_cache and cp.exists():
        cached = pd.read_pickle(cp)

    want = [s for s in [*symbols, NIFTY] if s not in cached]
    if want:
        print(f"Downloading {len(want)} histories from Yahoo Finance…", file=sys.stderr)
        # Yahoo's bulk download now and then returns nothing for a few tickers
        # that are fine a moment later, so empties get two more tries. The
        # retries run single-threaded, which Yahoo throttles less.
        for attempt in range(DOWNLOAD_TRIES):
            if attempt:
                time.sleep(3 * attempt)
            got = _download(want, threads=attempt == 0)
            cached.update(got)
            want = [s for s in want if s not in got]
            if not want:
                break
        for old in CACHE_DIR.glob("prices_*.pkl"):
            old.unlink()
        pd.to_pickle(cached, cp)
    return cached


def _in_month(daily: pd.DataFrame, month_end: pd.Timestamp) -> pd.DataFrame:
    return daily.loc[month_end - pd.offsets.MonthBegin(1):month_end]


def trading_days_left(last_day: pd.Timestamp) -> int:
    """Weekdays after the last price bar up to month end (NSE holidays aren't known here)."""
    month_end = (last_day + pd.offsets.MonthEnd(0)).date()
    return int(np.busday_count((last_day + pd.Timedelta(days=1)).date(),
                               month_end + timedelta(days=1)))


def scan_stock(sym: str, daily: pd.DataFrame, c: pd.DataFrame, feats: pd.DataFrame,
               tf: bo.Timeframe) -> dict | None:
    """The stock's most recent breakout in the last RECENT months, else a NEAR setup."""
    t = len(c) - 1
    if t < tf.min_base + 1:
        return None
    price = float(c["close"].iat[t])
    days_left = trading_days_left(daily.index[-1])

    ev = None
    for at in range(t, max(t - RECENT, 0), -1):
        ev = bo.evaluate(c, feats, at, tf, price=price)
        if ev:
            break
    if ev is None:
        near = bo.overhead(c, t, tf)
        if not near:
            return None
        rs = feats[tf.rs_col].iat[-1]
        lvl_month = _in_month(daily, near["level_date"])
        return {
            "TF": tf.name, "STATUS": "NEAR", "SYMBOL": sym, "CLOSE": price,
            "LEVEL": near["level"], "LEVEL_DATE": lvl_month["High"].idxmax().date(),
            "BASE": near["base_candles"], "GAP_PCT": -near["gap"] * 100,
            "TOUCHES": near["touches"],
            "RS_PCT": rs * 100 if pd.notna(rs) else None,
            "RS_OK": bool(rs > 0) if pd.notna(rs) else False,
            "DAYS_LEFT": days_left,
        }

    if at == t:
        # A candle with trading days still to come hasn't closed. Judging by
        # the data rather than the clock means a run on the 1st sees last
        # month as final.
        status = "FORMING" if days_left > 0 else "CONFIRMED"
    else:
        status = "CONFIRMED" if price >= ev["level"] else "FAILED"
    lvl_month = _in_month(daily, ev["level_date"])
    above = _in_month(daily, c.index[at])["Close"] > ev["level"]
    checks = ev["checks"]
    return {
        "TF": tf.name, "STATUS": status, "SYMBOL": sym, "CLOSE": price,
        "LEVEL": ev["level"], "LEVEL_DATE": lvl_month["High"].idxmax().date(),
        "BASE": ev["base_candles"],
        "GAP_PCT": (price / ev["level"] - 1) * 100,
        "TOUCHES": ev["touches"],
        "BROKE_ON": above.idxmax().date() if above.any() else None,
        "VOL_X": ev["vol_ratio"],
        "CLOSE_LOC": ev["close_loc"],
        "RS_PCT": None if ev["rs"] is None else ev["rs"] * 100,
        "SCORE": ev["score"],
        "PASSED": " ".join(k for k, v in checks.items() if v is True),
        "MISSING": " ".join(k for k, v in checks.items() if v is False),
        "DAYS_LEFT": days_left,
    }


def scan(prices: dict[str, pd.DataFrame], universe: pd.DataFrame,
         cal: dict | None) -> pd.DataFrame:
    nifty = prices[NIFTY]["Close"]
    rows = []
    for sym in universe["SYMBOL"]:
        daily = prices.get(sym)
        if daily is None or len(daily) < 60:
            continue
        c = bo.candles(daily)
        feats = bo.daily_features(daily, nifty)
        for tf in bo.TIMEFRAMES:
            row = scan_stock(sym, daily, c, feats, tf)
            if row:
                rows.append(row)
    out = pd.DataFrame(rows)
    if out.empty:
        return out
    out["CHANCE"] = [chance.estimate(cal, r) if cal else None
                     for r in out.to_dict("records")]
    out["TIER"] = out["CHANCE"].map(chance.tier)
    extra = [c for c in ("NAME", "INDUSTRY") if c in universe]
    if extra:
        out = out.merge(universe[["SYMBOL", *extra]], on="SYMBOL", how="left")
    out["_o"] = out["STATUS"].map(STATUS_ORDER)
    out = out.sort_values(["TF", "_o", "CHANCE", "SCORE", "GAP_PCT"],
                          ascending=[True, True, False, False, False], na_position="last")
    return out.drop(columns="_o").reset_index(drop=True)


def monthly_candles(prices: dict[str, pd.DataFrame], symbols) -> pd.DataFrame:
    """The last CHART_MONTHS monthly candles per symbol, in one long table."""
    frames = []
    for sym in symbols:
        c = bo.candles(prices[sym]).tail(CHART_MONTHS).drop(columns="last_day")
        frames.append(c.rename_axis("MONTH").reset_index().assign(SYMBOL=sym))
    return pd.concat(frames, ignore_index=True) if frames else pd.DataFrame()


def market(nifty: pd.DataFrame) -> dict:
    close = nifty["Close"]
    dma = close.rolling(200).mean().iat[-1]
    return {"nifty": round(float(close.iat[-1]), 1), "nifty_dma200": round(float(dma), 1),
            "nifty_above_dma200": bool(close.iat[-1] > dma)}


def market_line(m: dict, day: pd.Timestamp) -> str:
    side = "above" if m["nifty_above_dma200"] else "BELOW"
    note = "" if side == "above" else " Breakouts fail more often in a weak tape, so size down."
    return (f"Nifty 50 {m['nifty']:,.0f} is {side} its 200-DMA ({m['nifty_dma200']:,.0f}) "
            f"as of {day:%d-%b-%Y}.{note}")


def render(res: pd.DataFrame, header: str) -> str:
    lines = [header, ""]
    for tf in bo.TIMEFRAMES:
        part = res[res["TF"] == tf.name] if not res.empty else res
        lines.append(f"━━ {tf.name} ━━")
        for status in STATUS_ORDER:
            s = part[part["STATUS"] == status] if not part.empty else part
            if s.empty:
                continue
            lines.append(f"\n{status} ({len(s)})")
            if status == "NEAR":
                cols = ["SYMBOL", "CHANCE", "CLOSE", "LEVEL", "LEVEL_DATE", "BASE",
                        "GAP_PCT", "RS_PCT", "TOUCHES"]
            else:
                cols = ["SYMBOL", "CHANCE", "SCORE", "CLOSE", "LEVEL", "LEVEL_DATE", "BASE",
                        "GAP_PCT", "BROKE_ON", "VOL_X", "RS_PCT", "TOUCHES", "MISSING"]
            v = s[cols].copy()
            v["CHANCE"] = v["CHANCE"].map(lambda p: "-" if pd.isna(p) else f"{p:.0%}")
            v = v.rename(columns={"BASE": "BASE_MO", "GAP_PCT": "VS_LEVEL%", "RS_PCT": "RS%"})
            lines.append(v.to_string(index=False, float_format=lambda x: f"{x:,.1f}",
                                     na_rep="-"))
        lines.append("")
    lines.append(
        "CHANCE = share of similar past setups that became a breakout that held.  "
        "VS_LEVEL% = price vs the level.\n"
        "BASE_MO = months the level held.  VOL_X = breakout-month volume vs prior.  "
        "RS% = return minus Nifty (6m monthly / 12m yearly).\n"
        "MISSING = fake-breakout checks the stock failed (see README).  "
        "A shortlist to study on the chart, not a buy list."
    )
    return "\n".join(lines)


def run(universe: pd.DataFrame, label: str, out_dir: Path, use_cache: bool = True) -> tuple[pd.DataFrame, str]:
    """Scan `universe` and write everything to `out_dir`. Returns (results, report)."""
    prices = fetch_prices(list(universe["SYMBOL"]), use_cache=use_cache)
    if NIFTY not in prices:
        raise RuntimeError("Could not download the Nifty 50 index.")
    missing = [s for s in universe["SYMBOL"] if s not in prices]
    res = scan(prices, universe, chance.load())

    last_day = prices[NIFTY].index[-1]
    mkt = market(prices[NIFTY])
    header = (f"Breakout scan of {len(universe) - len(missing)} stocks ({label}), "
              f"prices to {last_day:%d-%b-%Y}\n{market_line(mkt, last_day)}")
    if missing:
        header += f"\nNo Yahoo data for: {' '.join(missing)}"
    report = render(res, header)

    out_dir.mkdir(parents=True, exist_ok=True)
    res.to_csv(out_dir / "breakouts.csv", index=False, float_format="%.4g")
    (out_dir / "report.txt").write_text(report + "\n")
    hits = res["SYMBOL"].unique() if not res.empty else []
    monthly_candles(prices, hits).to_csv(out_dir / "monthly.csv.gz", index=False,
                                         float_format="%.6g")
    meta = {
        "universe": label,
        "ran_at": datetime.now(IST).isoformat(timespec="minutes"),
        "prices_to": f"{last_day:%Y-%m-%d}",
        "stocks": len(universe) - len(missing),
        "missing": missing,
        **mkt,
    }
    (out_dir / "meta.json").write_text(json.dumps(meta, indent=2) + "\n")
    return res, report


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    src = ap.add_mutually_exclusive_group()
    src.add_argument("--universe", choices=list(UNIVERSES), default="nifty200",
                     help="named stock list from universes.py (default nifty200)")
    src.add_argument("--list", type=Path,
                     help="your own CSV with a Symbol column, or a text file of symbols")
    ap.add_argument("--no-cache", action="store_true", help="re-download prices")
    ap.add_argument("--mail-to", nargs="+", metavar="EMAIL",
                    help="mail the report (needs SMTP_USER/SMTP_PASSWORD, see screener/mailer.py)")
    args = ap.parse_args()

    if args.list:
        universe, label, out_dir = load_universe(args.list), args.list.name, DATA_DIR / "custom"
    else:
        u = UNIVERSES[args.universe]
        universe, label, out_dir = load_universe(u.path), u.title, DATA_DIR / u.key

    try:
        res, report = run(universe, label, out_dir, use_cache=not args.no_cache)
    except RuntimeError as exc:
        print(f"{exc} Aborting.", file=sys.stderr)
        return 1
    print(report)

    if args.mail_to:
        sys.path.insert(0, str(HERE.parent))
        from screener import mailer
        live = res[res["STATUS"].isin(["FORMING", "CONFIRMED"])] if not res.empty else res
        mailer.send(args.mail_to,
                    f"Breakouts {datetime.now(IST):%d-%b-%Y} · {label}: {len(live)} live",
                    report, attachment=str(out_dir / "breakouts.csv"))
        print(f"Mailed to {', '.join(args.mail_to)}", file=sys.stderr)
    return 0


if __name__ == "__main__":
    sys.exit(main())
