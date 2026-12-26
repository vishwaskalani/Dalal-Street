#!/usr/bin/env python3
"""
universes.py — The stock lists the breakout scan can run on.

    python universes.py nifty200        # refresh universes/nifty200.csv from NSE
    python universes.py fundamentals    # refresh universes/fundamentals.csv from screener.in

Each list is a committed CSV (Symbol, Name, plus whatever extra columns the
source gives). The scan and the app only read the CSV. Refreshing is a separate
step, so a screener.in or NSE outage never blocks a scan: the last good list
is used instead.

BSE-only companies in a screener.in screen have a numeric code instead of an
NSE symbol (e.g. 526775). They stay in the list, but Yahoo has no prices for
them, so the scan reports them as not covered.
"""

from __future__ import annotations

import io
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

import pandas as pd
import requests

HERE = Path(__file__).parent
LIST_DIR = HERE / "universes"

NIFTY200_CSV = "https://nsearchives.nseindia.com/content/indices/ind_nifty200list.csv"
FUNDAMENTALS_SCREEN = "https://www.screener.in/screens/4179786/fundamentals/"


@dataclass(frozen=True)
class Universe:
    key: str
    title: str
    blurb: str
    source: str
    refresh: Callable[[], pd.DataFrame]

    @property
    def path(self) -> Path:
        return LIST_DIR / f"{self.key}.csv"


def _nifty200() -> pd.DataFrame:
    r = requests.get(NIFTY200_CSV, timeout=30, headers={
        "User-Agent": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
                      "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36",
        "Referer": "https://www.nseindia.com/",
    })
    r.raise_for_status()
    df = pd.read_csv(io.StringIO(r.text))
    return pd.DataFrame({"Symbol": df["Symbol"], "Name": df["Company Name"],
                         "Industry": df["Industry"]})


def _fundamentals() -> pd.DataFrame:
    sys.path.insert(0, str(HERE.parent))
    from screener import ScreenerClient, screens

    result = screens.fetch(ScreenerClient(), FUNDAMENTALS_SCREEN)
    rows = []
    for s in result.stocks:
        # /company/MCX/consolidated/ → MCX;  /company/526775/ → 526775 (BSE code)
        parts = [p for p in s.url.split("/") if p]
        if len(parts) < 2:
            continue
        rows.append({
            "Symbol": parts[1],
            "Name": s.name,
            "MCap Cr": s.metrics.get("Rs.Cr. Mar Cap"),
            "P/E": s.metrics.get("P/E"),
            "ROCE": s.metrics.get("ROCE"),
            "Profit 5Y": s.metrics.get("Profit Var 5Yrs"),
        })
    if not rows:
        raise RuntimeError("screener.in returned an empty screen — not overwriting the list.")
    return pd.DataFrame(rows)


UNIVERSES: dict[str, Universe] = {
    u.key: u for u in (
        Universe(
            key="nifty200",
            title="Nifty 200",
            blurb="NSE's 200 largest and most liquid companies (the Nifty 200 index). "
                  "Deep volumes make breakouts here the cleanest to read.",
            source=NIFTY200_CSV,
            refresh=_nifty200,
        ),
        Universe(
            key="fundamentals",
            title="Strong fundamentals",
            blurb="Your screener.in screen: 5-year sales and profit growth above 15%, "
                  "debt/equity under 0.5, PEG between 0 and 1, market cap above ₹1,000 cr. "
                  "Fast, steady growers with little debt that aren't priced for their "
                  "growth. Many are small and mid caps, so breakouts swing harder.",
            source=FUNDAMENTALS_SCREEN,
            refresh=_fundamentals,
        ),
    )
}


def main() -> int:
    keys = sys.argv[1:] or list(UNIVERSES)
    bad = [k for k in keys if k not in UNIVERSES]
    if bad:
        print(f"Unknown universe(s): {' '.join(bad)}. Choose from {' '.join(UNIVERSES)}.",
              file=sys.stderr)
        return 2
    LIST_DIR.mkdir(exist_ok=True)
    status = 0
    for k in keys:
        u = UNIVERSES[k]
        try:
            df = u.refresh()
        except Exception as exc:          # keep the committed list on any failure
            print(f"{k}: refresh failed ({exc}); keeping {u.path.name}", file=sys.stderr)
            status = 1
            continue
        df.to_csv(u.path, index=False)
        print(f"{k}: {len(df)} stocks → {u.path.relative_to(HERE)}")
    return status


if __name__ == "__main__":
    sys.exit(main())
