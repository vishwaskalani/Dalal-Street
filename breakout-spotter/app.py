"""
app.py — Streamlit UI for the breakout scan.

Run locally:
    streamlit run app.py

Deploy free:
    Push to GitHub, then connect the repo at https://share.streamlit.io
    (main file path: breakout-spotter/app.py)

The app reads the snapshots in data/<universe>/ and never calls Yahoo at page
load. The "Run check" button starts the breakout-scan GitHub workflow, which
rescans and commits fresh snapshots. Streamlit Cloud picks the commit up by
itself. Secrets (all optional):

    github_token   fine-grained token with Actions: read & write on this repo,
                   which enables the Run check button
    app_password   puts a shared password in front of the app
"""

from __future__ import annotations

import html
import json
from datetime import datetime
from pathlib import Path

import pandas as pd
import plotly.graph_objects as go
import requests
import streamlit as st
from plotly.subplots import make_subplots

import chance
from universes import UNIVERSES

st.set_page_config(
    page_title="Breakout Spotter — NSE",
    page_icon="📈",
    layout="wide",
    initial_sidebar_state="collapsed",
)

HERE = Path(__file__).parent
REPO = "vishwaskalani/Dalal-Street"
WORKFLOW = "breakout-scan.yml"
GH_API = f"https://api.github.com/repos/{REPO}/actions/workflows/{WORKFLOW}"

# One green, light → dark: the darker the tile, the likelier the breakout is
# real. Validated as an ordinal ramp against both Streamlit surfaces (white and
# #0e1117). The two light steps carry dark labels, the two dark steps white.
TIERS = {
    "Very high": ("#17642c", "#ffffff"),
    "High": ("#23803b", "#ffffff"),
    "Moderate": ("#3c9d50", "#0b0b0b"),
    "Low": ("#6cbf79", "#0b0b0b"),
}
TIER_RANGE = {"Very high": "70%+", "High": "55–70%", "Moderate": "35–55%", "Low": "under 35%"}
MUTED = "#8a8985"
GRID = "rgba(128,128,128,0.18)"
CANDLE_UP, CANDLE_DOWN = "#9a9994", "#6f6e69"
GOOD, BAD = "#0ca30c", "#d03b3b"
CFG = {"displayModeBar": False}

STATUS_LABEL = {
    "FORMING": "Breaking out this month",
    "CONFIRMED": "Broke out, holding",
    "NEAR": "Approaching a level",
    "FAILED": "Failed breakout",
}
CHECKS = {
    "MARGIN": "Close ≥ 3% above the level",
    "VOLUME": "Volume ≥ 1.3× the prior 6 months",
    "CLOSE": "Closed in the top 40% of the month's range",
    "BLUESKY": "At an all-time high (no older peak overhead)",
    "TREND": "Above a rising 200-DMA",
    "RS": "Beating the Nifty 50",
}

st.markdown(
    """
    <style>
      .block-container { padding-top: 2rem; padding-bottom: 3rem; max-width: 1200px; }
      div[data-testid="stDataFrame"] { font-variant-numeric: tabular-nums; }
      div[data-testid="stMetricValue"] { font-variant-numeric: tabular-nums; }
      .legend { display: flex; flex-wrap: wrap; gap: .4rem 1.1rem; align-items: center;
                font-size: .85rem; margin: .2rem 0 .4rem; }
      .legend span.sw { display: inline-block; width: .95rem; height: .95rem;
                        border-radius: 3px; vertical-align: -2px; margin-right: .35rem; }
      .sec { font-size: .9rem; font-weight: 600; margin: .9rem 0 .35rem; opacity: .75; }
      .grid { display: grid; grid-template-columns: repeat(auto-fill, minmax(132px, 1fr));
              gap: 6px; }
      .tile { border-radius: 6px; padding: .55rem .6rem .5rem; cursor: default;
              font-variant-numeric: tabular-nums; }
      .tile .sym { font-weight: 700; font-size: .9rem; letter-spacing: .01em;
                   white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }
      .tile .pct { font-size: 1.45rem; font-weight: 700; line-height: 1.15; }
      .tile .sub { font-size: .72rem; opacity: .85; white-space: nowrap; }
      .chk { display: inline-block; margin: 0 .5rem .4rem 0; padding: .2rem .55rem;
             border-radius: 999px; font-size: .82rem;
             border: 1px solid rgba(128,128,128,.35); }
    </style>
    """,
    unsafe_allow_html=True,
)


# ── Optional password gate (same as delivery-momentum) ────────────────────────
def _secret(key: str):
    """Read a secret without Streamlit's red "No secrets found" box when none exist."""
    paths = [Path.home() / ".streamlit" / "secrets.toml",
             HERE / ".streamlit" / "secrets.toml"]
    if not any(p.exists() for p in paths):
        return None
    try:
        return st.secrets[key]
    except Exception:
        return None


def _gate() -> bool:
    pw = _secret("app_password")
    if not pw or st.session_state.get("bs_auth"):
        return True
    st.title("📈 Breakout Spotter")
    entered = st.text_input("Password", type="password")
    if entered:
        if entered == pw:
            st.session_state["bs_auth"] = True
            st.rerun()
        else:
            st.error("Wrong password.")
    return False


if not _gate():
    st.stop()


# ── Data ──────────────────────────────────────────────────────────────────────
@st.cache_data(show_spinner=False)
def load(key: str, stamp: float) -> tuple[pd.DataFrame, pd.DataFrame, dict, pd.DataFrame]:
    """Snapshot for one universe. `stamp` (meta.json mtime) busts the cache on new data."""
    d = HERE / "data" / key
    res = pd.read_csv(d / "breakouts.csv")
    monthly = pd.read_csv(d / "monthly.csv.gz", parse_dates=["MONTH"])
    meta = json.loads((d / "meta.json").read_text())
    names = pd.read_csv(UNIVERSES[key].path, dtype=str)
    return res, monthly, meta, names


def stamp(key: str) -> float | None:
    p = HERE / "data" / key / "meta.json"
    return p.stat().st_mtime if p.exists() else None


# ── GitHub workflow (the Run check button) ────────────────────────────────────
def _gh_headers() -> dict:
    h = {"Accept": "application/vnd.github+json", "X-GitHub-Api-Version": "2022-11-28"}
    token = _secret("github_token")
    if token:
        h["Authorization"] = f"Bearer {token}"
    return h


@st.cache_data(ttl=15, show_spinner=False)
def latest_run() -> dict | None:
    try:
        r = requests.get(f"{GH_API}/runs", params={"per_page": 1},
                         headers=_gh_headers(), timeout=10)
        runs = r.json().get("workflow_runs", []) if r.ok else []
    except (requests.RequestException, ValueError):
        return None
    return runs[0] if runs else None


def dispatch(key: str) -> str | None:
    """Start the scan for one universe. Returns an error message, or None on success."""
    try:
        r = requests.post(f"{GH_API}/dispatches", headers=_gh_headers(), timeout=15,
                          json={"ref": "main", "inputs": {"universe": key}})
    except requests.RequestException as exc:
        return str(exc)
    if r.status_code == 204:
        return None
    return f"GitHub said {r.status_code}: {r.text[:200]}"


def _ist(ts: str) -> str:
    t = pd.Timestamp(ts).tz_convert("Asia/Kolkata")
    return f"{t:%d %b, %H:%M} IST"


# ── Charts ────────────────────────────────────────────────────────────────────
def breakout_map(df: pd.DataFrame) -> str:
    """Tiles grouped by status, darkest (likeliest) first, as one HTML block."""
    sections = []
    for status in ("FORMING", "CONFIRMED", "NEAR"):
        g = df[df["STATUS"] == status].sort_values(["CHANCE", "GAP_PCT"], ascending=False)
        if g.empty:
            continue
        tiles = []
        for r in g.itertuples():
            fill, ink = TIERS[r.TIER]
            name = r.NAME if isinstance(getattr(r, "NAME", None), str) else r.SYMBOL
            tip = (f"{name} — {STATUS_LABEL[status]}, {r.TIER.lower()} chance ({r.CHANCE:.0%}). "
                   f"₹{r.CLOSE:,.1f} vs level ₹{r.LEVEL:,.1f}, held {r.BASE} months.")
            tiles.append(
                f'<div class="tile" style="background:{fill};color:{ink}" title="{html.escape(tip)}">'
                f'<div class="sym">{html.escape(r.SYMBOL)}</div>'
                f'<div class="pct">{r.CHANCE:.0%}</div>'
                f'<div class="sub">{r.GAP_PCT:+.1f}% vs level · {r.BASE} mo</div></div>'
            )
        sections.append(f'<div class="sec">{STATUS_LABEL[status]} · {len(g)}</div>'
                        f'<div class="grid">{"".join(tiles)}</div>')
    return "".join(sections)


def stock_chart(m: pd.DataFrame, row: pd.Series) -> go.Figure:
    fill = TIERS[row["TIER"]][0] if isinstance(row.get("TIER"), str) else MUTED
    # Candles sit at the start of their month. Show 3 years, or back to the
    # month the level was set if that's older.
    m = m.assign(MONTH=m["MONTH"].dt.to_period("M").dt.to_timestamp())
    level_month = pd.Timestamp(row["LEVEL_DATE"]).to_period("M").to_timestamp()
    start = min(level_month - pd.DateOffset(months=4), m["MONTH"].iat[-1] - pd.DateOffset(months=36))
    m = m[m["MONTH"] >= start]
    fig = make_subplots(rows=2, cols=1, shared_xaxes=True, row_heights=[0.76, 0.24],
                        vertical_spacing=0.04)
    fig.add_candlestick(
        x=m["MONTH"], open=m["open"], high=m["high"], low=m["low"], close=m["close"],
        increasing=dict(line=dict(color=CANDLE_UP, width=1), fillcolor="rgba(154,153,148,.25)"),
        decreasing=dict(line=dict(color=CANDLE_DOWN, width=1), fillcolor=CANDLE_DOWN),
        name="Month", row=1, col=1,
    )
    fig.add_scatter(
        x=[level_month, m["MONTH"].iat[-1]], y=[row["LEVEL"], row["LEVEL"]],
        mode="lines+markers", line=dict(color=fill, width=2, dash="dash"),
        marker=dict(size=[9, 0], color=fill), name="Level",
        hovertemplate=f"Level ₹{row['LEVEL']:,.1f}, set {pd.Timestamp(row['LEVEL_DATE']):%d %b %Y}"
                      "<extra></extra>",
        row=1, col=1,
    )
    fig.add_annotation(
        x=m["MONTH"].iat[-1], y=row["LEVEL"], yshift=12, xanchor="right", showarrow=False,
        text=f"Level ₹{row['LEVEL']:,.0f} · held {int(row['BASE'])} mo",
        font=dict(size=12, color=fill), row=1, col=1,
    )
    if isinstance(row.get("BROKE_ON"), str):
        broke = pd.Timestamp(row["BROKE_ON"]).to_period("M").to_timestamp()
        fig.add_vrect(x0=broke - pd.Timedelta(days=15), x1=broke + pd.Timedelta(days=15),
                      fillcolor=fill, opacity=0.14, line_width=0, row=1, col=1)
    fig.add_bar(x=m["MONTH"], y=m["adv"], marker=dict(color=MUTED, cornerradius=2),
                name="Avg daily volume",
                hovertemplate="%{x|%b %Y}<br>%{y:,.0f} shares/day<extra></extra>",
                row=2, col=1)
    fig.update_layout(height=440, margin=dict(l=8, r=8, t=8, b=8), showlegend=False,
                      hovermode="x", bargap=0.35, hoverlabel=dict(font_size=13))
    fig.update_xaxes(showgrid=False, rangeslider_visible=False,
                     range=[m["MONTH"].iat[0] - pd.Timedelta(days=20),
                            m["MONTH"].iat[-1] + pd.Timedelta(days=20)])
    fig.update_yaxes(gridcolor=GRID, zeroline=False)
    fig.update_yaxes(tickprefix="₹", row=1, col=1)
    return fig


def legend_html() -> str:
    items = "".join(
        f'<span><span class="sw" style="background:{fill}"></span>'
        f"<b>{name}</b> {TIER_RANGE[name]}</span>"
        for name, (fill, _) in TIERS.items()
    )
    return f'<div class="legend">Chance the breakout is real: {items}</div>'


def checks_html(row: pd.Series) -> str:
    passed = set(str(row.get("PASSED") or "").split())
    failed = set(str(row.get("MISSING") or "").split())
    chips = []
    for k, text in CHECKS.items():
        if k in passed:
            chips.append(f'<span class="chk"><b style="color:{GOOD}">✓</b> {text}</span>')
        elif k in failed:
            chips.append(f'<span class="chk"><b style="color:{BAD}">✗</b> {text}</span>')
        else:
            chips.append(f'<span class="chk">– {text} (no data)</span>')
    return "".join(chips)


# ── Header & controls ─────────────────────────────────────────────────────────
st.title("📈 Breakout Spotter")
st.caption("Stocks closing above a price ceiling that held for months (**monthly**) or a "
           "year or more (**yearly**), graded on how likely the breakout is real.")

key = st.radio("Stock set", list(UNIVERSES), horizontal=True,
               format_func=lambda k: UNIVERSES[k].title, key="universe")
u = UNIVERSES[key]
st.caption(f"{u.blurb} [Source]({u.source})")

s = stamp(key)
if s is None:
    st.warning(f"No scan for **{u.title}** yet. Press **Run check** below, or run "
               f"`python breakspotter.py --universe {key}` and commit `data/{key}/`.")
    res = monthly = names = None
    meta = {}
else:
    res, monthly, meta, names = load(key, s)


# ── Run check: start the GitHub workflow and watch it ─────────────────────────
@st.fragment(run_every=10 if st.session_state.get("watching") else None)
def run_panel() -> None:
    run = latest_run()
    since = st.session_state.get("dispatched_at")
    # Just after a dispatch, GitHub can still list the previous run for a few
    # seconds. Only a run created after the click counts as ours.
    ours = bool(run and since and pd.Timestamp(run["created_at"]) >= since)
    watching = st.session_state.get("watching", False)
    left, right = st.columns([4, 1.3], vertical_alignment="center")
    with left:
        if meta:
            st.markdown(
                f"**{meta['stocks']} stocks** scanned · prices to "
                f"**{pd.Timestamp(meta['prices_to']):%d %b %Y}** · ran "
                f"{pd.Timestamp(meta['ran_at']):%d %b, %H:%M} IST")
        if watching and not ours:
            st.info("⏳ Scan requested. Waiting for GitHub to queue it…")
        elif run and run["status"] != "completed":
            st.info(f"⏳ Scan {run['status'].replace('_', ' ')} on GitHub "
                    f"({run.get('display_title', '')}), started {_ist(run['created_at'])}. "
                    f"Takes about 2 minutes. [Watch it]({run['html_url']})")
        elif run:
            ok = run["conclusion"] == "success"
            st.caption(f"{'✅' if ok else '❌'} Last scan run {_ist(run['updated_at'])}: "
                       f"{run.get('display_title', '')} ({run['conclusion']}). "
                       f"[Log]({run['html_url']})")
            if watching:
                st.session_state["watching"] = False
                if ok:
                    st.success("Fresh results are committed. Streamlit Cloud pulls them in "
                               "about a minute. Then press **Reload results**.")
    with right:
        can_run = bool(_secret("github_token"))
        busy = watching or bool(run and run["status"] != "completed")
        if st.button("▶ Run check", type="primary", use_container_width=True,
                     disabled=not can_run or busy,
                     help=(f"Rescans {u.title} on GitHub Actions (~2 min) and commits the results."
                           if can_run else
                           "Add a `github_token` secret to run scans from here. Until then "
                           "scans run every Friday and on the 1st of each month.")):
            err = dispatch(key)
            if err:
                st.error(err)
            else:
                st.session_state["watching"] = True
                st.session_state["dispatched_at"] = pd.Timestamp.now(tz="UTC") - pd.Timedelta(seconds=5)
                latest_run.clear()
                st.toast(f"Scan of {u.title} started.")
                st.rerun()
        if not can_run:
            st.caption("Run check needs a `github_token` secret (see README).")
        if st.button("↻ Reload results", use_container_width=True):
            load.clear()
            st.rerun()


run_panel()

if res is None:
    st.stop()
if res.empty:
    st.info("No breakouts or setups in this set right now.")
    st.stop()

tf_counts = {tf: int(res[(res["TF"] == tf) & res["STATUS"].isin(["FORMING", "CONFIRMED"])]
                     .shape[0]) for tf in ("MONTHLY", "YEARLY")}
tf = st.radio(
    "Timeframe", ["MONTHLY", "YEARLY"], horizontal=True, key="tf",
    format_func=lambda t: (f"Monthly — level held 3–11 months · {tf_counts[t]} live" if t == "MONTHLY"
                           else f"Yearly — level held 12+ months · {tf_counts[t]} live"),
)
df = res[res["TF"] == tf].copy()
live = df[df["STATUS"].isin(["FORMING", "CONFIRMED"])]
setups = df[df["STATUS"].isin(["FORMING", "CONFIRMED", "NEAR"])]

# ── KPI tiles ─────────────────────────────────────────────────────────────────
k1, k2, k3, k4, k5 = st.columns(5)
k1.metric("Breaking out", len(live), help="Broke out recently, or breaking out this month.")
k2.metric("High-chance", int(live["TIER"].isin(["Very high", "High"]).sum()),
          help="Breakouts where 55%+ of similar past ones held.")
k3.metric("Approaching", int((df["STATUS"] == "NEAR").sum()),
          help="Just under a level that has held. Watchlist.")
k4.metric("Failed recently", int((df["STATUS"] == "FAILED").sum()),
          help="Closed above, then fell back below: fake breakouts.")
if meta:
    gap = meta["nifty"] / meta["nifty_dma200"] - 1
    k5.metric("Nifty vs 200-DMA", f"{gap:+.1%}",
              help="Breakouts fail more often when the index is below its 200-DMA.")

# ── The map ───────────────────────────────────────────────────────────────────
st.subheader("Breakout map")
if setups.empty:
    st.info("Nothing breaking out or approaching a level on this timeframe.")
else:
    st.markdown(legend_html() + breakout_map(setups), unsafe_allow_html=True)
    st.caption("Each tile is a stock. The darker the green, the likelier the breakout is "
               "real. The big % is how often similar past setups became breakouts that "
               "held. Hover a tile for details, and pick a stock below for its chart.")

# ── Table ─────────────────────────────────────────────────────────────────────
if not setups.empty:
    view = setups.assign(
        STATUS_TXT=setups["STATUS"].map(STATUS_LABEL),
        CHANCE_TXT=setups["CHANCE"].map(lambda p: f"{p:.0%}"),
        NAME=setups["NAME"] if "NAME" in setups else setups["SYMBOL"],
        MISSING=setups["MISSING"].fillna("—") if "MISSING" in setups else "—",
    )
    cols = ["SYMBOL", "NAME", "CHANCE_TXT", "STATUS_TXT", "SCORE", "CLOSE", "LEVEL",
            "GAP_PCT", "BASE", "VOL_X", "RS_PCT", "MISSING"]
    view = view[cols + ["TIER"]].reset_index(drop=True)
    shade = view["TIER"].map(lambda t: "background-color:{};color:{};font-weight:600".format(*TIERS[t]))
    styled = (view.drop(columns="TIER").style
              .apply(lambda _: shade, subset=["CHANCE_TXT"])
              .format({"SCORE": "{:.0f}", "CLOSE": "{:,.1f}", "LEVEL": "{:,.1f}",
                       "GAP_PCT": "{:+.1f}%", "VOL_X": "{:.1f}×", "RS_PCT": "{:+.1f}%"},
                      na_rep="—"))
    st.dataframe(
        styled, use_container_width=True, hide_index=True,
        height=min(520, 40 + 35 * len(view)),
        column_config={
            "SYMBOL": st.column_config.TextColumn("Stock"),
            "NAME": st.column_config.TextColumn("Company"),
            "CHANCE_TXT": st.column_config.TextColumn(
                "Chance", help="Share of similar past setups that became a breakout that held."),
            "STATUS_TXT": st.column_config.TextColumn("Status"),
            "SCORE": st.column_config.TextColumn(
                "Score", help="0–100: weighted fake-breakout checks passed."),
            "CLOSE": st.column_config.TextColumn("Close ₹"),
            "LEVEL": st.column_config.TextColumn("Level ₹", help="The ceiling being broken."),
            "GAP_PCT": st.column_config.TextColumn("vs level", help="Price vs the level now."),
            "BASE": st.column_config.NumberColumn("Held (mo)",
                                                  help="How long the level capped price."),
            "VOL_X": st.column_config.TextColumn("Volume", help="Breakout month vs prior 6."),
            "RS_PCT": st.column_config.TextColumn("vs Nifty", help="6m (monthly) / 12m (yearly)."),
            "MISSING": st.column_config.TextColumn("Checks failed"),
        },
    )

# ── One stock ─────────────────────────────────────────────────────────────────
st.subheader("Check a stock")
pool = pd.concat([setups, df[df["STATUS"] == "FAILED"]])
pick = st.selectbox(
    "Stock", pool["SYMBOL"].tolist(), label_visibility="collapsed",
    format_func=lambda sym: (f"{sym} · {STATUS_LABEL[pool.set_index('SYMBOL').at[sym, 'STATUS']]}"),
)
row = pool[pool["SYMBOL"] == pick].iloc[0]
cal = chance.load()

# Context goes in a caption, not the metric delta: a delta draws an up/down
# arrow, which would read as a price move.
a, b, c, d = st.columns(4)
a.metric("Chance", "—" if pd.isna(row["CHANCE"]) else f"{row['CHANCE']:.0%}")
a.caption(f"{row['TIER']} chance" if isinstance(row["TIER"], str) else STATUS_LABEL[row["STATUS"]])
b.metric("Close ₹", f"{row['CLOSE']:,.1f}")
b.caption(f"{row['GAP_PCT']:+.1f}% vs the level")
c.metric("Level ₹", f"{row['LEVEL']:,.1f}")
c.caption(f"held {int(row['BASE'])} months, set {pd.Timestamp(row['LEVEL_DATE']):%b %Y}")
d.metric("Score", "—" if pd.isna(row.get("SCORE")) else f"{row['SCORE']:.0f} / 100")
d.caption("fake-breakout checks passed" if pd.notna(row.get("SCORE")) else "not scored until it breaks out")
if cal:
    st.caption(chance.explain(cal, row.to_dict()))
if row["STATUS"] != "NEAR":
    st.markdown(checks_html(row), unsafe_allow_html=True)

m = monthly[monthly["SYMBOL"] == pick]
if not m.empty:
    st.plotly_chart(stock_chart(m, row), use_container_width=True, config=CFG)
    st.caption("Monthly candles. Dashed line = the level, from the month it was set. "
               "Shaded month = when the breakout happened. Bars = average daily volume per month.")

# ── Extras ────────────────────────────────────────────────────────────────────
failed = df[df["STATUS"] == "FAILED"]
with st.expander(f"Failed breakouts ({len(failed)})"):
    st.caption("Closed a month above the level, then fell back below it. Treat the level as "
               "resistance again until it's reclaimed on a monthly close.")
    if not failed.empty:
        st.dataframe(
            failed[["SYMBOL", "CLOSE", "LEVEL", "GAP_PCT", "BROKE_ON", "SCORE"]],
            hide_index=True, use_container_width=True,
            column_config={
                "SYMBOL": "Stock",
                "CLOSE": st.column_config.NumberColumn("Close ₹", format="%.1f"),
                "LEVEL": st.column_config.NumberColumn("Level ₹", format="%.1f"),
                "GAP_PCT": st.column_config.NumberColumn("vs level", format="%+.1f%%"),
                "BROKE_ON": "Broke on",
                "SCORE": st.column_config.NumberColumn("Score then", format="%.0f"),
            },
        )

if meta.get("missing"):
    nm = names.set_index(names.columns[0]).get("Name", pd.Series(dtype=str))
    listed = ", ".join(f"{s} ({nm.get(s, s)})" for s in meta["missing"])
    with st.expander(f"Not covered ({len(meta['missing'])})"):
        st.caption("Yahoo Finance has no prices for these. They're usually BSE-only or NSE SME "
                   f"listings: {listed}")

with st.expander("How this works"):
    st.markdown(
        """
**What a breakout is.** A stock spends months under a price where sellers keep showing
up. That's **resistance**. A breakout is a month that **closes** above it: buyers have
absorbed the supply, and the old ceiling often becomes the new floor.

- **Monthly:** the level held 3–11 months. **Yearly:** it held 12 months or more.
- Judged on **monthly closes**, never intraday pokes. Only 37% of past mid-month pokes
  above a level went on to close the month above it.

**Statuses.** *Breaking out this month*: above the level, month not closed yet.
*Broke out, holding*: a recent month closed above and price is still above.
*Approaching*: within 5% (monthly) / 7% (yearly) under a level. *Failed*: closed
above, then fell back below.

**The chance %.** Measured on Nifty 200 stocks, 2009–2026, where about 40% of all
breakouts closed back below the level within 2 months:

- *Broke out*: share of past breakouts with a similar score that held for 2 months.
- *Breaking out this month*: also multiplied by how often the month closes above,
  given how far above the level price is and how many trading days are left.
- *Approaching*: share of similar setups that broke out and held within 3 months.
  This is only ~20–28%, since most approaches don't break through.

**The fake-breakout checks behind the score**, with the 2009–26 fake rate (pass → fail):
close ≥ 3% above the level (28% → 50%) · at an all-time high (29% → 43%) · volume
≥ 1.3× normal (35% → 43%) · strong close, not a long upper wick · above a rising
200-DMA · beating the Nifty (yearly: 38% → 53%).

*The backtest universe is today's index list, so stocks that collapsed out of it are
missing (survivorship bias). The thresholds were also chosen on the same data. Use this
as a shortlist to study on the chart, not a buy list. Prices: Yahoo Finance,
split-adjusted. Not investment advice.*
        """
    )
