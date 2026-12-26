"""
chance.py — Turn a scan row into a "chance this is a real breakout", 0–1.

Every number comes from data/calibration.json, which backtest.py measures on
past Nifty 200 data. Nothing here is a guess:

  CONFIRMED   share of past breakouts in the same score band that did NOT
              close back below the level within 2 months
  FORMING     the same hold rate, times the share of past months that were
              this far above the level with this many trading days left and
              still closed above it
  NEAR        share of past NEAR setups that went on to a breakout that held,
              within 3 months
  FAILED      no chance shown. It already failed.

The tiers are what the app colours, dark green for VERY HIGH down to light
green for LOW.
"""

from __future__ import annotations

import json
from bisect import bisect_right
from pathlib import Path

CALIBRATION = Path(__file__).parent / "data" / "calibration.json"

SCORE_EDGES = [0, 50, 70, 85]          # score bands: <50, 50–69, 70–84, 85+
DAYS_LEFT = [2, 5, 10, 15]             # checkpoints, trading days before month end
MARGIN_EDGES = [0, 1, 3, 5]            # % above the level at the checkpoint
NEAR_MONTHS = 3

TIERS = [                               # (floor, label) — highest first
    (0.70, "Very high"),
    (0.55, "High"),
    (0.35, "Moderate"),
    (0.0, "Low"),
]


def score_band(score: float) -> int:
    return bisect_right(SCORE_EDGES, score) - 1


def tier(p: float | None) -> str | None:
    if p is None or p != p:            # None or NaN
        return None
    return next(label for floor, label in TIERS if p >= floor)


def load(path: Path = CALIBRATION) -> dict | None:
    try:
        return json.loads(path.read_text())
    except (OSError, ValueError):
        return None


def estimate(cal: dict, row: dict) -> float | None:
    """Chance for one scanner row (needs TF, STATUS, SCORE, GAP_PCT, DAYS_LEFT, RS_OK)."""
    tf, status = row["TF"], row["STATUS"]
    if status == "NEAR":
        return cal["near"][tf]["rs" if row.get("RS_OK") else "no_rs"]
    if status not in ("CONFIRMED", "FORMING"):
        return None
    hold = cal["hold"][tf][score_band(row["SCORE"])]
    if status == "CONFIRMED":
        return hold
    # Pick the first checkpoint at or beyond the days actually left: with 7
    # days to go, the 10-day row is the honest (more cautious) one.
    d = next((i for i, k in enumerate(DAYS_LEFT) if k >= row["DAYS_LEFT"]),
             len(DAYS_LEFT) - 1)
    m = max(0, bisect_right(MARGIN_EDGES, row["GAP_PCT"]) - 1)
    return cal["close_above"][d][m] * hold


def _band_label(b: int) -> str:
    lo = SCORE_EDGES[b]
    return f"{lo}+" if b == len(SCORE_EDGES) - 1 else f"{lo}–{SCORE_EDGES[b + 1] - 1}"


def explain(cal: dict, row: dict) -> str:
    """One sentence on where the stock's chance comes from."""
    tf, status = row["TF"].lower(), row["STATUS"]
    if status == "NEAR":
        rs = "beating" if row.get("RS_OK") else "lagging"
        p = cal["near"][row["TF"]]["rs" if row.get("RS_OK") else "no_rs"]
        return (f"Of past {tf} setups this close under a level, with the stock {rs} the "
                f"Nifty, {p:.0%} broke out within {NEAR_MONTHS} months and held.")
    if status not in ("CONFIRMED", "FORMING"):
        return "Closed above the level, then fell back below it: a failed breakout."
    b = score_band(row["SCORE"])
    hold = cal["hold"][row["TF"]][b]
    held = (f"{hold:.0%} of past {tf} breakouts scoring {_band_label(b)} "
            f"stayed above the level for the next 2 months")
    if status == "CONFIRMED":
        return held.capitalize() + "."
    d = next((i for i, k in enumerate(DAYS_LEFT) if k >= row["DAYS_LEFT"]), len(DAYS_LEFT) - 1)
    m = max(0, bisect_right(MARGIN_EDGES, row["GAP_PCT"]) - 1)
    lo = MARGIN_EDGES[m]
    band = f"{lo}%+" if m == len(MARGIN_EDGES) - 1 else f"{lo}–{MARGIN_EDGES[m + 1]}%"
    return (f"The month hasn't closed. When price was {band} above a level with "
            f"≤{DAYS_LEFT[d]} trading days left, {cal['close_above'][d][m]:.0%} of months "
            f"closed above it. And {held}.")
