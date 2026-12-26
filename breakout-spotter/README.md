# Breakout Spotter

Scans a set of NSE stocks for **monthly** and **yearly** breakouts, grades how
likely each one is to be real, and shows it all in a Streamlit app: dark green
for likely breakouts, light green for unlikely ones.

```bash
pip install -r requirements.txt
streamlit run app.py                               # the app
python breakspotter.py                             # Nifty 200, in the terminal
python breakspotter.py --universe fundamentals     # the screener.in fundamentals screen
python breakspotter.py --list my_stocks.csv        # any list (CSV with Symbol column, or .txt)
python universes.py                                # refresh both stock lists
python backtest.py                                 # re-measure the history behind the chance %
```

A scan takes about 15–20 s for 200 stocks on a cold start (the Yahoo Finance
download) and about 3 s once prices are cached for the day. The GitHub workflow
takes about 2 minutes end to end, including installing packages.

## The two stock sets

| Set | Who's in it | Refreshed from |
|---|---|---|
| **Nifty 200** | NSE's 200 largest, most liquid companies | NSE's index CSV |
| **Strong fundamentals** | [Your screener.in screen](https://www.screener.in/screens/4179786/fundamentals/): 5-yr sales & profit growth > 15%, debt/equity < 0.5, 0 < PEG < 1, market cap > ₹1,000 cr (~150 stocks) | screener.in, via `screener/` (needs `SCREENER_USERNAME` / `SCREENER_PASSWORD`) |

Lists are committed in `universes/`. A failed refresh keeps the last good list.
Yahoo has no prices for BSE-only scrips and most NSE SME listings, so a handful
of screen stocks show under "Not covered" in the app.

## How it runs (same lifecycle as delivery-momentum)

```
GitHub Actions (.github/workflows/breakout-scan.yml)
  ├─ every Friday 19:30 IST + the 1st of each month → both sets, mails the report
  └─ "Run check" button in the app → workflow_dispatch for the chosen set
        universes.py → breakspotter.py → commits data/<set>/
                                             │
Streamlit app (app.py) reads data/<set>/ ◄───┘  (never calls Yahoo itself)
```

`data/<set>/` holds `breakouts.csv`, `report.txt`, `monthly.csv.gz` (chart
candles) and `meta.json`. `data/calibration.json` holds the measured rates
behind the chance % (rebuilt by `backtest.py`, monthly on the schedule).

**Deploying the app:** on [share.streamlit.io](https://share.streamlit.io), add
an app from this repo with main file `breakout-spotter/app.py`. In its
**Secrets**:

```toml
github_token = "github_pat_…"   # enables Run check
app_password = "…"              # optional: shared password in front of the app
```

For `github_token`, create a fine-grained token at
github.com/settings/personal-access-tokens, limited to this repository, with
**Actions: Read and write**. Without it the app still works. The button is just
disabled, and scans happen on the schedule.

## The chance %

Every number is a measured rate from Nifty 200 history, 2009–2026
(`chance.py`, `data/calibration.json`):

| Status | Chance = |
|---|---|
| **Broke out, holding** | share of past breakouts with a similar score that stayed above the level for 2 months |
| **Breaking out this month** | that, × the share of months that closed above the level, given how far above it price is and how many trading days are left |
| **Approaching** | share of past setups this close under a level that broke out and held within 3 months (only ~20–28%) |

Tiers: **Very high** 70%+ · **High** 55–70% · **Moderate** 35–55% · **Low** under 35%.

## What a breakout is

A stock spends months under a price where sellers keep showing up: earlier
buyers getting out at break-even, holders taking profit. That price is
**resistance**. A breakout is the moment buyers absorb all of that supply and
price **closes** above it. With the old sellers gone, the path of least
resistance is up, and the old ceiling often becomes the new floor.

The timeframe says how big the ceiling was:

| | Level held | What it means |
|---|---|---|
| **Monthly breakout** | 3–11 months | A multi-month base resolves upward |
| **Yearly breakout** | 12+ months | A 52-week-plus or multi-year ceiling gives way. Rarer and bigger. |

## How the program spots one

1. Roll daily prices up into **monthly candles**.
2. For the month being checked, walk back over every earlier month whose high
   is below this month's close. That's the base just cleared, and its
   **highest high is the level**.
3. The level's age (months since that high printed) decides monthly vs
   yearly. Under 3 months doesn't count, because beating last month's high is
   a trend, not a breakout.
4. Each stock gets one status:
   - **FORMING**: this month is above the level but hasn't closed. Not a breakout yet.
   - **CONFIRMED**: a recent month closed above the level and price is still above it.
   - **FAILED**: closed above, then fell back below. A fake, so the level is resistance again.
   - **NEAR**: within 5% (monthly) or 7% (yearly) under a held level. Watchlist.

## How to avoid fake breakouts

**About 40% of breakouts fail.** That's from the backtest: Nifty 200 stocks,
2009–2026, counting a breakout as fake when price closes back below the level
within 2 months. Breakouts are a probability edge, not a certainty. These
checks are what separated the fakes in that data:

| Check | Rule | Fake rate pass → fail (monthly) |
|---|---|---|
| **Wait for the close** | Judge the monthly close, never an intraday poke | Only 37% of intra-month pokes above a level closed above it |
| **MARGIN** | Close ≥ 3% above the level | 28% → 50% |
| **BLUESKY** | At an all-time high, so no older peak overhead | 29% → 43% |
| **VOLUME** | Breakout month's volume ≥ 1.3× the prior 6 months | 35% → 43% |
| **CLOSE** | Close in the top 40% of the month's range (no long upper wick) | Fails had *negative* median excess returns |
| **RS** | Beat the Nifty over 6m (monthly) / 12m (yearly) | Yearly: 38% → 53% |
| **TREND** | Above the 200-DMA, with the 50-DMA above the 200-DMA | Fails had ~1/3 the excess return |

The **SCORE** (0–100) weights these checks. Score 85+ breakouts faked 24% of
the time (monthly) and 28% (yearly), against about 50% for scores under 50.
That held in both 2009–17 and 2018–26 separately.

The program doesn't check these for you:

- **Market regime.** The report prints whether the Nifty is above its
  200-DMA. Breakouts fail more in a falling market.
- **A stop below the level.** If a CONFIRMED breakout closes a month back
  below the level, the thesis is broken. That's exactly what FAILED flags.
- **News.** A breakout on results day or a block deal behaves differently.
  Open the chart.

Three popular rules **didn't** help on this data, so they're not scored:
"the level must be tested twice", "the base must be tight" (deep bases did
*better*, probably survivorship bias) and "don't buy extended breakouts"
(breakouts closing 10%+ above the level faked least).

## Caveats

- The backtest runs on today's Nifty 200, so stocks that collapsed out of the
  index are missing. Absolute returns read rosy. Comparisons between
  checks are the reliable part.
- The weights were chosen on the same data they're scored on. The fake-rate
  ordering held up when the data was split in two halves, but the return edge
  was noisier.
- Prices are Yahoo Finance, split-adjusted but not dividend-adjusted (like
  TradingView). Always eyeball the chart before acting.
