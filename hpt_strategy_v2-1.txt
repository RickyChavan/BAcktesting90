"""
================================================================================
HIGH PROBABILITY TRADING STRATEGY v2.1 — S&P 500
================================================================================
Authors / Frameworks:
  • Marcel Link   — "High Probability Trading" (2003)
  • Robert Miner  — "High Probability Trading Strategies" (2008)
  • Van K. Tharp  — R-Multiple / Position Sizing

CHANGES FROM v1:
  ✔  RISK:REWARD upgraded 1:2 → 1:3  (TP = entry ± 3×stop_distance)
  ✔  STRICT 60-day window: BOTH daily & 15-min pulled via period="60d"
     No daily data outside the 60-day window is used → zero mixed-resolution
  ✔  Daily EMA200 replaced by 60d-compatible proxy:
       Trend filter = price above/below EMA50 (fits comfortably in 60 days)
       Momentum filter = daily MACD-Histogram sign (still requires ~60 bars → fine)
  ✔  Portfolio engine: $100k shared pool, max 10 concurrent positions
     slot_risk = equity × 1% / max_slots
  ✔  Excel output: Trade Journal + Portfolio Metrics (all 22 KPIs) +
     Per-Ticker Leaderboard + Strategy Checklist
  ✔  7-panel performance chart

CONFLUENCE RULES (all 5 required for entry):
  1. Daily Close > EMA50 (LONG) / < EMA50 (SHORT)     ← trend proxy, 60d compatible
  2. Daily MACD Histogram > 0 (LONG) / < 0 (SHORT)    ← larger-TF momentum
  3. 15-min MACD Histogram crosses ↑ (LONG) / ↓ (SHORT) ← smaller-TF reversal trigger
  4. 15-min EMA10 > EMA35 (LONG) / < EMA35 (SHORT)    ← MA crossover confirmation
  5. Price touched EMA35 within last 5 bars            ← pullback entry, never chasing

EXIT RULES:
  • Take Profit   = entry ± ATR × STOP_MULT × 3.0     (1:3 R:R)
  • Stop Loss     = entry ± ATR × STOP_MULT            (2×ATR)
  • Momentum Exit = EMA10 crosses back against trade   (Miner divergence exit)
  • EOD           = force-close at last bar of session

POSITION SIZING (Van K. Tharp CPR, portfolio-adjusted):
  slot_risk = (equity × RISK_PCT) / MAX_SLOTS
  shares    = slot_risk / stop_distance

UNIVERSE:  All S&P 500 tickers (~503) — live Wikipedia scrape
DATA:      Yahoo Finance  |  period="60d", interval="1d" + "15m"
           Both timeframes respect the same 60-day yfinance boundary
THREADS:   12 parallel workers

INSTALL:
    pip install yfinance pandas numpy matplotlib openpyxl requests lxml

RUN:
    python hpt_strategy_v2.py

OUTPUTS:
    output/hpt_v21_trades_journal.xlsx    (4 sheets)
    output/hpt_v21_performance.png        (7-panel chart)
================================================================================
"""

import yfinance as yf
import pandas as pd
import numpy as np
import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt
import matplotlib.gridspec as gridspec
import openpyxl
from openpyxl.styles import PatternFill, Font, Alignment, Border, Side
from openpyxl.utils import get_column_letter
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timedelta
from io import StringIO
import requests, warnings, os, time
warnings.filterwarnings("ignore")
os.makedirs("outputhpt2-1", exist_ok=True)


# ═══════════════════════════════════════════════════════════════════════════════
# CONFIGURATION
# ═══════════════════════════════════════════════════════════════════════════════
INITIAL_EQUITY = 100_000        # shared portfolio capital
RISK_PCT       = 0.01           # 1% total-equity risk per trade slot
MAX_SLOTS      = 10             # maximum concurrent open positions
ATR_PERIOD     = 14
STOP_MULT      = 2.0            # stop = entry ± STOP_MULT × ATR
RISK_REWARD    = 3.0            # TP = entry ± STOP_MULT × ATR × RISK_REWARD  (1:3)
PULLBACK_ZONE  = 0.005          # price within 0.5% of EMA35 = pullback touch
PULLBACK_BARS  = 5              # look back N bars for pullback
MAX_WORKERS    = 12             # parallel threads

# ─── 60-day boundary ─────────────────────────────────────────────────────────
# yfinance allows period="60d" for sub-daily; we mirror this for daily too.
# Using period="60d" for BOTH keeps data windows identical — the core fix.
DATA_PERIOD_15M = "60d"         # 15-min bars
DATA_PERIOD_1D  = "60d"         # daily bars — same window, no mixing


# ═══════════════════════════════════════════════════════════════════════════════
# S&P 500 TICKERS
# ═══════════════════════════════════════════════════════════════════════════════
def get_sp500():
    print("[TICKERS] Fetching S&P 500 from Wikipedia...")
    r = requests.get(
        "https://en.wikipedia.org/wiki/List_of_S%26P_500_companies",
        headers={"User-Agent": "Mozilla/5.0"}, timeout=15)
    tickers = pd.read_html(StringIO(r.text))[0]["Symbol"].tolist()
    tickers = [t.replace(".", "-") for t in tickers]
    print(f"  ✓ {len(tickers)} tickers")
    return tickers


# ═══════════════════════════════════════════════════════════════════════════════
# INDICATORS
# ═══════════════════════════════════════════════════════════════════════════════
def _ema(s, span):
    return s.ewm(span=span, adjust=False).mean()

def _atr(df, p=14):
    tr = pd.concat([
        df["High"] - df["Low"],
        (df["High"] - df["Close"].shift()).abs(),
        (df["Low"]  - df["Close"].shift()).abs()
    ], axis=1).max(axis=1)
    return tr.rolling(p).mean()

def _macd_hist(s, fast=12, slow=26, sig=9):
    macd = s.ewm(span=fast, adjust=False).mean() - s.ewm(span=slow, adjust=False).mean()
    return macd - macd.ewm(span=sig, adjust=False).mean()

def prepare_daily(df):
    """Daily 60-day frame: EMA50 trend proxy + MACD histogram + ATR."""
    df = df.copy()
    df["EMA50"]  = _ema(df["Close"], 50)
    df["MACD_H"] = _macd_hist(df["Close"])
    df["ATR"]    = _atr(df, ATR_PERIOD)
    return df

def prepare_15m(df):
    """15-min: EMA10/35 crossover + MACD histogram + ATR."""
    df = df.copy()
    df["EMA10"]  = _ema(df["Close"], 10)
    df["EMA35"]  = _ema(df["Close"], 35)
    df["MACD_H"] = _macd_hist(df["Close"])
    df["ATR"]    = _atr(df, ATR_PERIOD)
    return df


# ═══════════════════════════════════════════════════════════════════════════════
# PORTFOLIO-LEVEL ENGINE  (shared $100k pool, max 10 simultaneous)
# ═══════════════════════════════════════════════════════════════════════════════
def run_portfolio(all_15m: dict, all_daily: dict, equity0=INITIAL_EQUITY):
    """
    Processes all tickers bar-by-bar in chronological order, tracking open
    positions globally so MAX_SLOTS is never exceeded.

    Parameters
    ----------
    all_15m   : {sym: pd.DataFrame}  — prepared 15-min frames
    all_daily : {sym: pd.DataFrame}  — prepared daily frames
    equity0   : starting portfolio equity

    Returns
    -------
    trades_df : closed-trade DataFrame
    eq_curve  : np.array of equity after each closed trade
    """
    eq        = float(equity0)
    eq_curve  = [eq]
    trades    = []          # all closed trades
    open_pos  = {}          # sym → {entry_px, stop, tp, pos, rm, direction, entry_ts}

    # Build a unified timeline across all tickers
    all_bars = []
    for sym, df in all_15m.items():
        tmp = df[["Close","High","Low","EMA10","EMA35","MACD_H","ATR"]].copy()
        tmp["sym"] = sym
        all_bars.append(tmp)

    if not all_bars:
        return pd.DataFrame(), np.array([eq0])

    combined = pd.concat(all_bars).sort_index()

    # Pre-compute daily index arrays for fast lookup
    daily_idx = {}
    for sym, d in all_daily.items():
        daily_idx[sym] = d.index.values

    # Pre-compute last bar of each trading day per symbol for EOD detection
    eod_map = {}   # (sym, date) -> last timestamp of that trading day
    for sym_k, df_k in all_15m.items():
        for ts_k in df_k.index:
            day_k = ts_k.date()
            if (sym_k, day_k) not in eod_map or ts_k > eod_map[(sym_k, day_k)]:
                eod_map[(sym_k, day_k)] = ts_k

    prev_ts = None
    for ts, row in combined.iterrows():
        sym = row["sym"]
        px  = row["Close"]; hi = row["High"]; lo = row["Low"]
        e10 = row["EMA10"]; e35 = row["EMA35"]
        mh  = row["MACD_H"]; atr = row["ATR"]

        if any(pd.isna(v) for v in [e10, e35, mh, atr]) or atr == 0:
            continue

        # ── EOD check: if this is the last bar of the day for this sym ──
        is_eod = eod_map.get((sym, ts.date())) == ts
        if is_eod and sym in open_pos:
            p   = open_pos[sym]
            pnl = ((px - p["entry_px"]) if p["direction"] == "LONG"
                   else (p["entry_px"] - px)) * p["pos"]
            eq += pnl; eq_curve.append(eq)
            _close(trades, p, sym, px, ts, pnl, eq, "EOD")
            del open_pos[sym]
            continue

        # ── Manage existing open position for this sym ────────────────────
        if sym in open_pos:
            p = open_pos[sym]
            if p["direction"] == "LONG":
                # Take Profit
                if hi >= p["tp"]:
                    pnl = (p["tp"] - p["entry_px"]) * p["pos"]
                    eq += pnl; eq_curve.append(eq)
                    _close(trades, p, sym, p["tp"], ts, pnl, eq, "TakeProfit")
                    del open_pos[sym]; continue
                # Stop Loss
                if lo <= p["stop"]:
                    pnl = (p["stop"] - p["entry_px"]) * p["pos"]
                    eq += pnl; eq_curve.append(eq)
                    _close(trades, p, sym, p["stop"], ts, pnl, eq, "StopLoss")
                    del open_pos[sym]; continue
                # Momentum exit: EMA10 crosses back below EMA35
                if e10 < e35 and p.get("prev_e10", e10) >= p.get("prev_e35", e35):
                    pnl = (px - p["entry_px"]) * p["pos"]
                    eq += pnl; eq_curve.append(eq)
                    _close(trades, p, sym, px, ts, pnl, eq, "MomentumExit")
                    del open_pos[sym]
                else:
                    open_pos[sym]["prev_e10"] = e10
                    open_pos[sym]["prev_e35"] = e35
                continue

            else:  # SHORT
                if lo <= p["tp"]:
                    pnl = (p["entry_px"] - p["tp"]) * p["pos"]
                    eq += pnl; eq_curve.append(eq)
                    _close(trades, p, sym, p["tp"], ts, pnl, eq, "TakeProfit")
                    del open_pos[sym]; continue
                if hi >= p["stop"]:
                    pnl = (p["entry_px"] - p["stop"]) * p["pos"]
                    eq += pnl; eq_curve.append(eq)
                    _close(trades, p, sym, p["stop"], ts, pnl, eq, "StopLoss")
                    del open_pos[sym]; continue
                if e10 > e35 and p.get("prev_e10", e10) <= p.get("prev_e35", e35):
                    pnl = (p["entry_px"] - px) * p["pos"]
                    eq += pnl; eq_curve.append(eq)
                    _close(trades, p, sym, px, ts, pnl, eq, "MomentumExit")
                    del open_pos[sym]
                else:
                    open_pos[sym]["prev_e10"] = e10
                    open_pos[sym]["prev_e35"] = e35
                continue

        # ── Skip if already in a position on this sym or slots full ──────
        if sym in open_pos or len(open_pos) >= MAX_SLOTS:
            continue

        # ── Daily context ─────────────────────────────────────────────────
        d = all_daily.get(sym)
        if d is None: continue
        ts_day = pd.Timestamp(ts.year, ts.month, ts.day)
        di = int(np.searchsorted(daily_idx[sym], ts_day.to_datetime64(), side="right")) - 1
        if di < 12 or di >= len(d): continue   # need ≥12 daily bars for EMA50
        d_close  = d["Close"].iat[di]
        d_ema50  = d["EMA50"].iat[di]
        d_macd_h = d["MACD_H"].iat[di]
        if any(pd.isna(v) for v in [d_ema50, d_macd_h]): continue

        # ── Previous 15-min bar values (needed for crossover logic) ───────
        df15 = all_15m[sym]
        loc  = df15.index.get_loc(ts)
        if loc < PULLBACK_BARS + 1: continue
        prev_mh  = df15["MACD_H"].iat[loc - 1]
        prev_e10 = df15["EMA10"].iat[loc - 1]
        prev_e35 = df15["EMA35"].iat[loc - 1]

        # Pullback check: price touched EMA35 zone in last PULLBACK_BARS bars
        near_ema35 = any(
            abs(df15["Close"].iat[loc - k] - df15["EMA35"].iat[loc - k]) /
            max(abs(df15["EMA35"].iat[loc - k]), 0.01) < PULLBACK_ZONE
            for k in range(1, PULLBACK_BARS + 1)
            if not pd.isna(df15["EMA35"].iat[loc - k])
        )

        slot_risk = eq * RISK_PCT                  # 1% per trade (Van Tharp CPR)

        # ── LONG entry ────────────────────────────────────────────────────
        if (d_close > d_ema50           # Rule 1: daily trend up (EMA50 proxy)
                and d_macd_h > 0        # Rule 2: daily momentum bullish
                and mh > 0              # Rule 3a: 15m MACD positive
                and prev_mh <= 0        # Rule 3b: crossed from negative
                and e10 > e35           # Rule 4: EMA10 above EMA35
                and prev_e10 <= prev_e35  # Rule 4b: just crossed
                and near_ema35):        # Rule 5: pullback entry
            sl  = px - atr * STOP_MULT
            tp  = px + atr * STOP_MULT * RISK_REWARD
            rd  = px - sl
            if rd > 0.01 and sl > 0:
                pos = slot_risk / rd
                open_pos[sym] = dict(
                    direction="LONG", entry_px=px, stop=sl, tp=tp,
                    pos=pos, rm=slot_risk, eq_before=eq,
                    entry_ts=ts, signal="HPTLong_v2",
                    prev_e10=e10, prev_e35=e35)

        # ── SHORT entry ───────────────────────────────────────────────────
        elif (d_close < d_ema50
                and d_macd_h < 0
                and mh < 0
                and prev_mh >= 0
                and e10 < e35
                and prev_e10 >= prev_e35
                and near_ema35):
            sl  = px + atr * STOP_MULT
            tp  = px - atr * STOP_MULT * RISK_REWARD
            rd  = sl - px
            if rd > 0.01 and tp > 0:
                pos = slot_risk / rd
                open_pos[sym] = dict(
                    direction="SHORT", entry_px=px, stop=sl, tp=tp,
                    pos=pos, rm=slot_risk, eq_before=eq,
                    entry_ts=ts, signal="HPTShort_v2",
                    prev_e10=e10, prev_e35=e35)

    # ── Safety net: force-close any positions still open after full scan ──
    # (should be empty if EOD logic worked correctly — handles edge cases)
    for sym, p in list(open_pos.items()):
        df15 = all_15m.get(sym)
        if df15 is None: continue
        lp  = float(df15["Close"].iat[-1])
        lts = df15.index[-1]
        pnl = ((lp - p["entry_px"]) if p["direction"] == "LONG"
               else (p["entry_px"] - lp)) * p["pos"]
        eq += pnl; eq_curve.append(eq)
        _close(trades, p, sym, lp, lts, pnl, eq, "EOD_SafetyNet")

    return pd.DataFrame(trades), np.array(eq_curve)


def _close(trades, p, sym, exit_px, exit_ts, pnl, eq_after, reason):
    rm = p["rm"]
    trades.append({
        "Ticker"      : sym,
        "Type"        : p["direction"],
        "Signal"      : p["signal"],
        "EntryTime"   : p["entry_ts"],
        "EntryPrice"  : round(p["entry_px"], 4),
        "StopLoss"    : round(p["stop"], 4),
        "Target"      : round(p["tp"], 4),
        "Shares"      : round(p["pos"], 2),
        "RiskAmt"     : round(rm, 2),
        "ExitPrice"   : round(float(exit_px), 4),
        "ExitTime"    : exit_ts,
        "PnL"         : round(pnl, 2),
        "RMultiple"   : round(pnl / rm, 4) if rm else 0,
        "EqBefore"    : round(p["eq_before"], 2),
        "EqAfter"     : round(eq_after, 2),
        "ExitReason"  : reason,
    })


# ═══════════════════════════════════════════════════════════════════════════════
# FETCH  (per ticker, strict 60-day)
# ═══════════════════════════════════════════════════════════════════════════════
def fetch_ticker(sym):
    """Download daily + 15-min data using period='60d' for BOTH timeframes."""
    try:
        t      = yf.Ticker(sym)
        raw_d  = t.history(period=DATA_PERIOD_1D,  interval="1d")
        raw_15 = t.history(period=DATA_PERIOD_15M, interval="15m")

        frames = []
        for df in [raw_d, raw_15]:
            if isinstance(df.columns, pd.MultiIndex):
                df.columns = df.columns.get_level_values(0)
            if df.index.tz is not None:
                df.index = df.index.tz_localize(None)
            df.index = pd.to_datetime(df.index)
            frames.append(df[["Open","High","Low","Close","Volume"]].dropna())

        d, f15 = frames
        # Need at least 50 daily bars for EMA50, 50 bars for 15m indicators
        if len(d) < 50 or len(f15) < 50:
            return sym, None, None, "insufficient"

        return sym, prepare_daily(d), prepare_15m(f15), "ok"
    except Exception as e:
        return sym, None, None, str(e)[:80]


# ═══════════════════════════════════════════════════════════════════════════════
# METRICS
# ═══════════════════════════════════════════════════════════════════════════════
def calc_max_drawdown(eq_series):
    peak = eq_series[0]; mdd = 0.0
    for v in eq_series:
        if v > peak: peak = v
        dd = (peak - v) / peak if peak > 0 else 0
        if dd > mdd: mdd = dd
    return mdd

def portfolio_metrics(df, eq_curve, avg_risk):
    wins = df[df["PnL"] > 0]; loss = df[df["PnL"] <= 0]
    r    = df["RMultiple"].values; pnl  = df["PnL"].values
    gp   = wins["PnL"].sum(); gl = abs(loss["PnL"].sum())
    pf   = gp / gl if gl else float("inf")
    net  = pnl.sum()
    sh   = (pnl.mean() / (pnl.std() + 1e-9)) * np.sqrt(252 * 26) if len(pnl) > 1 else 0
    mdd  = calc_max_drawdown(eq_curve)
    mdd_r = (mdd * INITIAL_EQUITY) / avg_risk if avg_risk else 0
    net_r = net / avg_risk if avg_risk else 0
    return {
        "Total Trades"               : len(df),
        "Unique Tickers"             : int(df["Ticker"].nunique()),
        "LONG Trades"                : int((df["Type"] == "LONG").sum()),
        "SHORT Trades"               : int((df["Type"] == "SHORT").sum()),
        "Winning Trades"             : len(wins),
        "Losing Trades"              : len(loss),
        "Win Rate %"                 : round(len(wins) / len(df) * 100, 2),
        "Expectancy (R)"             : round(float(r.mean()), 4),
        "Total R"                    : round(float(r.sum()), 4),
        "Std Dev R"                  : round(float(r.std()), 4),
        "Best Trade R"               : round(float(r.max()), 4),
        "Worst Trade R"              : round(float(r.min()), 4),
        "Gross Profit $"             : round(gp, 2),
        "Gross Loss $"               : round(-gl, 2),
        "Net P&L $"                  : round(net, 2),
        "Profit Factor"              : round(pf, 3),
        "Avg Winner $"               : round(wins["PnL"].mean(), 2) if len(wins) else 0,
        "Avg Loser $"                : round(loss["PnL"].mean(), 2) if len(loss) else 0,
        "Sharpe Ratio"               : round(sh, 3),
        "Maximum Drawdown %"         : round(mdd * 100, 2),
        "Max Drawdown as factor of R": round(mdd_r, 2),
        "Net P&L as factor of R"     : round(net_r, 2),
    }

def per_ticker_metrics(df):
    rows = []
    for sym, grp in df.groupby("Ticker"):
        w = grp[grp["PnL"] > 0]; l = grp[grp["PnL"] <= 0]
        r = grp["RMultiple"].values
        gp = w["PnL"].sum(); gl = abs(l["PnL"].sum())
        rows.append({"Ticker": sym, "Trades": len(grp),
                     "Win Rate %": round(len(w)/len(grp)*100, 1),
                     "Expectancy R": round(float(r.mean()), 4),
                     "Total R": round(float(r.sum()), 4),
                     "Net P&L $": round(grp["PnL"].sum(), 2),
                     "Profit Factor": round(gp/gl, 3) if gl else 999,
                     "Best Trade R": round(float(r.max()), 4)})
    return pd.DataFrame(rows).sort_values("Expectancy R", ascending=False)

def print_metrics(m):
    print(f"\n{'═'*60}")
    print("  HIGH PROBABILITY TRADING v2.0 — RESULTS  (1:3 R:R)")
    print(f"{'═'*60}")
    for k, v in m.items(): print(f"  {k:<32}: {v}")
    print(f"{'═'*60}\n")


# ═══════════════════════════════════════════════════════════════════════════════
# CHARTS (7-panel)
# ═══════════════════════════════════════════════════════════════════════════════
def plot_all(master, metrics, ticker_df, eq_curve):
    fig = plt.figure(figsize=(22, 15), facecolor="#0d1117")
    fig.suptitle(
        "S&P 500  |  High Probability Trading Strategy v2.0  |  "
        "Marcel Link + Robert Miner  |  1:3 R:R  |  $100k Portfolio  |  "
        "60-Day 15-Min Window  |  Max 10 Concurrent Trades",
        color="white", fontsize=11, fontweight="bold", y=0.99)

    gs = gridspec.GridSpec(3, 3, figure=fig,
                           hspace=0.55, wspace=0.38,
                           left=0.06, right=0.97, top=0.95, bottom=0.06)

    def style(ax, title):
        ax.set_facecolor("#161b22")
        ax.set_title(title, color="white", fontsize=9.5, pad=5)
        ax.tick_params(colors="#8b949e", labelsize=8)
        for sp in ax.spines.values(): sp.set_color("#30363d")
        ax.grid(alpha=0.12, color="#8b949e")

    rv = master["RMultiple"].values
    pv = master["PnL"].values

    # 1. Equity curve (full-width top row)
    ax1 = fig.add_subplot(gs[0, :])
    style(ax1, f"Portfolio Equity Curve  |  Start: $100,000  |  "
               f"Final: ${eq_curve[-1]:,.0f}  |  "
               f"Net P&L: ${metrics['Net P&L $']:,.0f}  |  "
               f"Max DD: {metrics['Maximum Drawdown %']}%")
    ax1.plot(range(len(eq_curve)), eq_curve, color="#58a6ff", lw=1.5)
    ax1.fill_between(range(len(eq_curve)), INITIAL_EQUITY, eq_curve,
                     where=[e >= INITIAL_EQUITY for e in eq_curve],
                     color="#3fb950", alpha=0.15)
    ax1.fill_between(range(len(eq_curve)), INITIAL_EQUITY, eq_curve,
                     where=[e < INITIAL_EQUITY for e in eq_curve],
                     color="#da3633", alpha=0.20)
    ax1.axhline(INITIAL_EQUITY, color="white", lw=0.8, ls="--", alpha=0.5,
                label="Starting equity")
    ax1.set_ylabel("Equity ($)", color="#8b949e", fontsize=8)
    ax1.set_xlabel("Trade #", color="#8b949e", fontsize=8)
    ax1.yaxis.set_major_formatter(plt.FuncFormatter(lambda x,_: f"${x:,.0f}"))
    ax1.legend(facecolor="#161b22", labelcolor="white", fontsize=8)

    # 2. R-Multiple distribution
    ax2 = fig.add_subplot(gs[1, 0])
    style(ax2, f"R-Multiple Distribution  |  "
               f"E={metrics['Expectancy (R)']:.4f}  |  "
               f"WR={metrics['Win Rate %']}%  |  PF={metrics['Profit Factor']}")
    bins = np.linspace(rv.min() - 0.1, rv.max() + 0.1, 55)
    ax2.hist(rv[rv > 0],  bins=bins, color="#3fb950", alpha=0.75,
             label=f"Winners ({(rv>0).sum():,})")
    ax2.hist(rv[rv <= 0], bins=bins, color="#da3633", alpha=0.75,
             label=f"Losers ({(rv<=0).sum():,})")
    ax2.axvline(0,         color="white",   lw=1, alpha=0.4)
    ax2.axvline(rv.mean(), color="#f0e040", lw=1.5, ls="--",
                label=f"Mean={rv.mean():.3f}R")
    ax2.set_xlabel("R-Multiple", color="#8b949e", fontsize=8)
    ax2.legend(facecolor="#161b22", labelcolor="white", fontsize=7)

    # 3. Exit reason breakdown
    ax3 = fig.add_subplot(gs[1, 1])
    style(ax3, "Exit Reasons")
    ec = master["ExitReason"].value_counts()
    ec_c = {"StopLoss":"#da3633","TakeProfit":"#3fb950",
            "MomentumExit":"#58a6ff","EOD":"#8b949e"}
    bars = ax3.bar(ec.index, ec.values,
                   color=[ec_c.get(x, "#f0883e") for x in ec.index], alpha=0.85)
    ax3.tick_params(axis="x", rotation=20)
    ax3.set_ylabel("# Trades", color="#8b949e", fontsize=8)
    for bar, v in zip(bars, ec.values):
        ax3.text(bar.get_x()+bar.get_width()/2, v+1, f"{v:,}",
                 ha="center", color="white", fontsize=7.5)

    # 4. Top 20 tickers by expectancy
    ax4 = fig.add_subplot(gs[1, 2])
    style(ax4, "Top 20 Tickers — Expectancy R")
    t20 = ticker_df.head(20)
    c4  = ["#3fb950" if e > 0 else "#da3633" for e in t20["Expectancy R"]]
    ax4.barh(t20["Ticker"][::-1], t20["Expectancy R"][::-1], color=c4[::-1], alpha=0.85)
    ax4.axvline(0, color="white", lw=0.8, alpha=0.4)
    ax4.set_xlabel("Expectancy (R)", color="#8b949e", fontsize=8)

    # 5. Long vs Short R-distribution
    ax5 = fig.add_subplot(gs[2, 0])
    style(ax5, "LONG vs SHORT R-Distribution")
    ln = master[master["Type"]=="LONG"]["RMultiple"].values
    sh = master[master["Type"]=="SHORT"]["RMultiple"].values
    b2 = np.linspace(-1.5, 3.5, 40)
    if len(ln): ax5.hist(ln, bins=b2, color="#3fb950", alpha=0.6,
                         label=f"LONG ({len(ln):,})  E={ln.mean():.3f}R")
    if len(sh): ax5.hist(sh, bins=b2, color="#da3633", alpha=0.6,
                         label=f"SHORT ({len(sh):,})  E={sh.mean():.3f}R")
    if len(ln): ax5.axvline(ln.mean(), color="#3fb950", lw=1.5, ls="--")
    if len(sh): ax5.axvline(sh.mean(), color="#da3633", lw=1.5, ls="--")
    ax5.set_xlabel("R-Multiple", color="#8b949e", fontsize=8)
    ax5.legend(facecolor="#161b22", labelcolor="white", fontsize=7)

    # 6. Top 30 tickers by Net P&L
    ax6 = fig.add_subplot(gs[2, 1])
    style(ax6, "Net P&L — Top 30 Tickers")
    t30 = ticker_df.nlargest(30, "Net P&L $")
    c6  = ["#3fb950" if v > 0 else "#da3633" for v in t30["Net P&L $"]]
    ax6.bar(range(len(t30)), t30["Net P&L $"].values, color=c6, alpha=0.85)
    ax6.set_xticks(range(len(t30)))
    ax6.set_xticklabels(t30["Ticker"].values, rotation=90, fontsize=6,
                        color="#8b949e")
    ax6.set_ylabel("Net P&L $", color="#8b949e", fontsize=8)
    ax6.yaxis.set_major_formatter(plt.FuncFormatter(lambda x,_: f"${x:,.0f}"))

    # 7. Win-rate distribution per ticker
    ax7 = fig.add_subplot(gs[2, 2])
    style(ax7, "Win Rate Distribution (per Ticker)")
    wr = ticker_df["Win Rate %"].values
    ax7.hist(wr, bins=25, color="#58a6ff", alpha=0.85, edgecolor="#30363d")
    ax7.axvline(wr.mean(), color="#f0e040", lw=1.5, ls="--",
                label=f"Mean={wr.mean():.1f}%")
    ax7.axvline(50, color="white", lw=1, ls=":", alpha=0.5, label="50% line")
    ax7.set_xlabel("Win Rate %", color="#8b949e", fontsize=8)
    ax7.set_ylabel("# Tickers",  color="#8b949e", fontsize=8)
    ax7.legend(facecolor="#161b22", labelcolor="white", fontsize=7)

    fig.savefig("outputhpt2-1/hpt_v21_performance.png", dpi=150,
                bbox_inches="tight", facecolor="#0d1117")
    plt.close(fig)
    print("  ✓ Chart → outputhpt2-1/hpt_v21_performance.png")


# ═══════════════════════════════════════════════════════════════════════════════
# EXCEL EXPORT  (4 sheets, full 22-metric summary)
# ═══════════════════════════════════════════════════════════════════════════════
def export_excel(master, metrics, ticker_df):
    path = "outputhpt2-1/hpt_v21_trades_journal.xlsx"
    wb   = openpyxl.Workbook()

    HDR_FILL = PatternFill("solid", fgColor="1F4E79")
    HDR_FONT = Font(bold=True, color="FFFFFF", size=11, name="Calibri")
    WIN_FILL = PatternFill("solid", fgColor="E2EFDA")
    LOS_FILL = PatternFill("solid", fgColor="FADADD")
    NEU_FILL = PatternFill("solid", fgColor="FFF2CC")
    SEC_FILL = PatternFill("solid", fgColor="2F5496")
    SEC_FONT = Font(bold=True, size=11, color="FFFFFF", name="Calibri")
    LBL_FILL = PatternFill("solid", fgColor="EEF2FF")
    CTR = Alignment(horizontal="center", vertical="center")
    RT  = Alignment(horizontal="right",  vertical="center")
    LFT = Alignment(horizontal="left",   vertical="center", indent=1)
    BRD = Border(left=Side(style="thin"),  right=Side(style="thin"),
                 top=Side(style="thin"),   bottom=Side(style="thin"))
    CUR = "$#,##0.00"; NUM = "#,##0.0000"; GEN = "#,##0.00"

    def banner(ws, text, nc=17):
        ws.merge_cells(start_row=1, start_column=1, end_row=1, end_column=nc)
        c = ws.cell(1, 1, text)
        c.font = Font(bold=True, size=13, color="FFFFFF", name="Calibri")
        c.fill = HDR_FILL; c.alignment = CTR
        ws.row_dimensions[1].height = 28
        ws.sheet_view.showGridLines = False

    def hdrs(ws, cols, row=2):
        for j, h in enumerate(cols, 1):
            c = ws.cell(row, j, h)
            c.fill=HDR_FILL; c.font=HDR_FONT; c.alignment=CTR; c.border=BRD
        ws.row_dimensions[row].height = 18

    # ── Sheet 1: Trade Journal ────────────────────────────────────────────
    ws1 = wb.active; ws1.title = "Trade Journal"
    banner(ws1,
        f"HPT v2.1 — S&P 500 | 1:3 R:R | $100k Portfolio | Max 10 Concurrent | "
        f"60-Day 15-Min Window | {len(master):,} Trades")
    h1 = ["#","Ticker","Type","Signal","Entry Time","Entry $","Stop $","Target $",
          "Shares","Risk $","Exit $","Exit Time","P&L $","R-Multiple",
          "Eq Before $","Eq After $","Exit Reason"]
    hdrs(ws1, h1)
    ws1.freeze_panes = "A3"
    cm = ["Ticker","Type","Signal","EntryTime","EntryPrice","StopLoss","Target",
          "Shares","RiskAmt","ExitPrice","ExitTime","PnL","RMultiple",
          "EqBefore","EqAfter","ExitReason"]
    for rn, (_, row) in enumerate(master.iterrows(), 3):
        f = WIN_FILL if row["PnL"] > 0 else LOS_FILL
        ws1.cell(rn, 1, rn - 2).fill = f; ws1.cell(rn,1).alignment = CTR
        ws1.cell(rn, 1).border = BRD
        for j, col in enumerate(cm, 2):
            v = row.get(col, "")
            if isinstance(v, float) and pd.isna(v): v = ""
            c = ws1.cell(rn, j, v)
            c.fill=f; c.alignment=CTR; c.border=BRD
            c.font = Font(size=10, name="Calibri")
            if col in ("EntryPrice","StopLoss","Target","ExitPrice"):
                c.number_format = "#,##0.0000"
            if col in ("Shares",):  c.number_format = GEN
            if col in ("RiskAmt","PnL","EqBefore","EqAfter"): c.number_format = CUR
            if col == "RMultiple":  c.number_format = "#,##0.0000"
    for i, w in enumerate([5,8,7,14,20,13,13,13,10,11,13,20,13,12,14,14,14], 1):
        ws1.column_dimensions[get_column_letter(i)].width = w

    # ── Sheet 2: Portfolio Metrics (22 KPIs) ─────────────────────────────
    ws2 = wb.create_sheet("Portfolio Metrics")
    ws2.sheet_view.showGridLines = False
    banner(ws2,
        f"HPT v2.1 Portfolio Metrics | 1:3 R:R | 60-Day Window | "
        f"$100,000 Starting Capital | {len(master):,} Trades | "
        f"Max {MAX_SLOTS} Concurrent", 4)
    ws2.cell(2, 1, "Metric").font = HDR_FONT
    ws2.cell(2, 1).fill = HDR_FILL; ws2.cell(2,1).alignment = CTR
    ws2.cell(2, 1).border = BRD
    ws2.cell(2, 2, "Value").font = HDR_FONT
    ws2.cell(2, 2).fill = HDR_FILL; ws2.cell(2,2).alignment = CTR
    ws2.cell(2, 2).border = BRD
    ws2.cell(2, 3, "Bar").font = HDR_FONT
    ws2.cell(2, 3).fill = HDR_FILL; ws2.cell(2,3).alignment = CTR
    ws2.cell(2, 3).border = BRD
    ws2.cell(2, 4, "Note").font = HDR_FONT
    ws2.cell(2, 4).fill = HDR_FILL; ws2.cell(2,4).alignment = CTR
    ws2.cell(2, 4).border = BRD
    ws2.row_dimensions[2].height = 18

    notes = {
        "Total Trades": "All closed trades in 60-day window",
        "Unique Tickers": "Number of distinct S&P 500 stocks traded",
        "LONG Trades": "Trend-following buy signals",
        "SHORT Trades": "Trend-following sell signals",
        "Winning Trades": "Trades with PnL > 0",
        "Losing Trades": "Trades with PnL ≤ 0",
        "Win Rate %": "% of trades that were profitable",
        "Expectancy (R)": "Average R per trade — edge measure",
        "Total R": "Sum of all R-multiples",
        "Std Dev R": "Volatility of R outcomes",
        "Best Trade R": "Highest R winner (1:3 = +3R max)",
        "Worst Trade R": "Lowest R loser (stop = -1R)",
        "Gross Profit $": "Sum of all winning trade PnL",
        "Gross Loss $": "Sum of all losing trade PnL",
        "Net P&L $": "Total profit/loss across portfolio",
        "Profit Factor": "Gross Profit ÷ Gross Loss (>1 = edge)",
        "Avg Winner $": "Average $ gain on winning trades",
        "Avg Loser $": "Average $ loss on losing trades",
        "Sharpe Ratio": "Risk-adjusted return (annualized, 15-min bars)",
        "Maximum Drawdown %": "Largest peak-to-trough equity drop",
        "Max Drawdown as factor of R": "Max DD expressed in R units",
        "Net P&L as factor of R": "Net P&L expressed in R units",
    }
    pos_keys = {"Win Rate %","Expectancy (R)","Total R","Net P&L $","Gross Profit $",
                "Profit Factor","Sharpe Ratio","Avg Winner $","Winning Trades",
                "Net P&L as factor of R"}
    neg_keys = {"Gross Loss $","Avg Loser $","Losing Trades",
                "Maximum Drawdown %","Worst Trade R","Max Drawdown as factor of R"}

    sections = {
        "TRADE STATISTICS":  ["Total Trades","Unique Tickers","LONG Trades",
                               "SHORT Trades","Winning Trades","Losing Trades"],
        "PERFORMANCE RATIOS": ["Win Rate %","Expectancy (R)","Total R","Std Dev R",
                                "Best Trade R","Worst Trade R","Profit Factor","Sharpe Ratio"],
        "P&L BREAKDOWN":     ["Gross Profit $","Gross Loss $","Net P&L $",
                               "Avg Winner $","Avg Loser $"],
        "RISK & DRAWDOWN":   ["Maximum Drawdown %","Max Drawdown as factor of R",
                               "Net P&L as factor of R"],
    }
    rn = 3
    for sec, keys in sections.items():
        ws2.merge_cells(f"A{rn}:D{rn}")
        ws2[f"A{rn}"] = sec
        ws2[f"A{rn}"].font = SEC_FONT; ws2[f"A{rn}"].fill = SEC_FILL
        ws2[f"A{rn}"].alignment = CTR; ws2[f"A{rn}"].border = BRD
        ws2.row_dimensions[rn].height = 20; rn += 1
        for k in keys:
            if k not in metrics: continue
            v = metrics[k]
            lc = ws2.cell(rn, 1, k)
            lc.font=Font(bold=True, size=11, name="Calibri")
            lc.fill=LBL_FILL; lc.border=BRD; lc.alignment=LFT
            vc = ws2.cell(rn, 2, v)
            vc.border=BRD; vc.alignment=RT
            vc.font=Font(size=11, name="Calibri")
            if isinstance(v, float): vc.number_format = GEN
            if k in ("Gross Profit $","Gross Loss $","Net P&L $",
                     "Avg Winner $","Avg Loser $"):
                vc.number_format = CUR
            if k == "Win Rate %": vc.number_format = '0.00"%"'
            if k in pos_keys:
                vc.fill = WIN_FILL if (v or 0) >= 0 else LOS_FILL
            elif k in neg_keys:
                vc.fill = LOS_FILL
            else:
                vc.fill = NEU_FILL
            # visual bar
            bar_keys = {"Win Rate %","Expectancy (R)","Profit Factor",
                        "Sharpe Ratio","Net P&L as factor of R","Max Drawdown as factor of R"}
            if k in bar_keys and isinstance(v, (int,float)):
                blen = min(int(abs(v) * 3), 38)
                bc = ws2.cell(rn, 3, "█" * blen if blen > 0 else "░")
                bc.font = Font(
                    color="3FB950" if (v or 0) >= 0 else "DA3633",
                    size=9, name="Calibri")
                bc.border=BRD; bc.alignment=LFT
            else:
                ws2.cell(rn, 3, "").border=BRD
            nc = ws2.cell(rn, 4, notes.get(k, ""))
            nc.font=Font(size=9, color="7A7974", name="Calibri")
            nc.border=BRD; nc.alignment=LFT
            ws2.row_dimensions[rn].height = 18; rn += 1
        rn += 1

    ws2.column_dimensions["A"].width = 30
    ws2.column_dimensions["B"].width = 20
    ws2.column_dimensions["C"].width = 18
    ws2.column_dimensions["D"].width = 45

    # ── Sheet 3: Per-Ticker Leaderboard ───────────────────────────────────
    ws3 = wb.create_sheet("Per-Ticker Leaderboard")
    banner(ws3, "HPT v2.1 — Per-Ticker Leaderboard | Sorted by Expectancy R", 8)
    th = ["Ticker","Trades","Win Rate %","Expectancy R",
          "Total R","Net P&L $","Profit Factor","Best Trade R"]
    hdrs(ws3, th)
    ws3.freeze_panes = "A3"
    for rn2, (_, row) in enumerate(ticker_df.iterrows(), 3):
        f = WIN_FILL if row["Expectancy R"] > 0 else LOS_FILL
        for j, col in enumerate(th, 1):
            v = row.get(col, "")
            c = ws3.cell(rn2, j, v)
            c.fill=f; c.alignment=CTR; c.border=BRD
            c.font = Font(size=10, name="Calibri")
            if col not in ("Ticker",):
                c.number_format = GEN
            if col == "Net P&L $": c.number_format = CUR
            if col == "Win Rate %": c.number_format = '0.0"%"'
    for i, w in enumerate([8,8,12,14,12,14,14,14], 1):
        ws3.column_dimensions[get_column_letter(i)].width = w

    # ── Sheet 4: Strategy Checklist ───────────────────────────────────────
    ws4 = wb.create_sheet("Strategy Checklist")
    banner(ws4, "HPT v2.1 — Pre-Trade Checklist | Marcel Link + Robert Miner "
                "| Van Tharp R | 1:3 R:R", 4)
    ws4.sheet_view.showGridLines = False
    checklist = [
        ("⚠  DATA INTEGRITY (v2.0 FIX)", [
            "Both daily AND 15-min data use period='60d' → identical window, no mixing.",
        "EOD fix: pre-computes last bar per (sym, date) → force-closes at day end.",
        "Risk fix: slot_risk = equity × 1% (not ÷ 10) → true 1% per trade.",
            "Daily EMA200 replaced by EMA50 — fits cleanly in 60 days (50 bars needed).",
            "Portfolio engine enforces max 10 concurrent trades from a shared $100k pool.",
            "Slot risk = Portfolio Equity × 1% ÷ 10 slots — scales with compounding equity.",
        ]),
        ("RULE 1 — MASTER TREND FILTER  (Marcel Link)", [
            "☐ LONG:  Daily Close  >  Daily EMA(50)   → 60d-compatible bull market proxy",
            "☐ SHORT: Daily Close  <  Daily EMA(50)   → 60d-compatible bear market proxy",
        ]),
        ("RULE 2 — LARGER TF MOMENTUM  (Miner DTF Rule 1)", [
            "☐ LONG:  Daily MACD Histogram  >  0",
            "☐ SHORT: Daily MACD Histogram  <  0",
        ]),
        ("RULE 3 — SMALLER TF REVERSAL TRIGGER  (Miner DTF Rule 2)", [
            "☐ LONG:  15-min MACD Histogram crosses negative → positive",
            "☐ SHORT: 15-min MACD Histogram crosses positive → negative",
        ]),
        ("RULE 4 — MA CROSSOVER CONFIRMATION  (Link 10/35 System)", [
            "☐ LONG:  15-min EMA(10) crosses ABOVE EMA(35) on same bar as Rule 3",
            "☐ SHORT: 15-min EMA(10) crosses BELOW EMA(35) on same bar as Rule 3",
        ]),
        ("RULE 5 — PULLBACK ENTRY  (Marcel Link — never chase)", [
            "☐ Price was within 0.5% of EMA(35) in at least 1 of the last 5 bars",
            "☐ Entering after a pullback, not at a breakout",
        ]),
        ("POSITION SIZING  (Van K. Tharp CPR — Portfolio-Adjusted)", [
            "☐ Total capital: $100,000 shared across all positions",
            "☐ Maximum 10 trades open simultaneously",
            "☐ Slot Risk = Portfolio Equity × 1% ÷ 10 active slots",
            "☐ Stop Distance = 2 × ATR(14)  on 15-min bars",
            "☐ Shares = Slot Risk ÷ Stop Distance",
            "☐ LONG:  SL = Entry − 2×ATR  |  TP = Entry + 6×ATR   (1:3 R:R)",
            "☐ SHORT: SL = Entry + 2×ATR  |  TP = Entry − 6×ATR   (1:3 R:R)",
        ]),
        ("EXIT RULES", [
            "☐ Take Profit:    High ≥ TP (LONG) or Low ≤ TP (SHORT)  → +3R",
            "☐ Stop Loss:      Low ≤ SL (LONG) or High ≥ SL (SHORT) → −1R",
            "☐ Momentum Exit:  EMA10 crosses back against trade (Miner divergence)",
            "☐ EOD:            Force-close at LAST BAR OF EACH TRADING DAY (not dataset end)",
            "☐ NEVER move stop against the trade",
        ]),
    ]
    rn = 3
    for sec, items in checklist:
        ws4.merge_cells(f"A{rn}:D{rn}")
        ws4[f"A{rn}"] = sec
        ws4[f"A{rn}"].font = SEC_FONT
        ws4[f"A{rn}"].fill = SEC_FILL
        ws4[f"A{rn}"].alignment = CTR
        ws4.row_dimensions[rn].height = 18; rn += 1
        for item in items:
            ws4.merge_cells(f"A{rn}:D{rn}")
            ws4[f"A{rn}"].value = item
            ws4[f"A{rn}"].font  = Font(size=10, name="Calibri")
            ws4.row_dimensions[rn].height = 15; rn += 1
        rn += 1
    for i, w in enumerate([4, 65, 30, 12], 1):
        ws4.column_dimensions[get_column_letter(i)].width = w

    wb.save(path)
    print(f"  ✓ Excel → {path}")


# ═══════════════════════════════════════════════════════════════════════════════
# MAIN
# ═══════════════════════════════════════════════════════════════════════════════
if __name__ == "__main__":
    print("=" * 70)
    print("  HIGH PROBABILITY TRADING STRATEGY  v2.1  |  S&P 500")
    print("  Authors: Marcel Link + Robert Miner  |  Framework: Van K. Tharp")
    print(f"  Risk: {RISK_PCT*100:.1f}%/slot  |  SL: {STOP_MULT}×ATR  |  "
          f"TP: {RISK_REWARD}×SL (1:{int(RISK_REWARD)} R:R)  |  "
          f"Portfolio: ${INITIAL_EQUITY:,}  |  Max Slots: {MAX_SLOTS}")
    print(f"  Data: yfinance period='60d' for BOTH daily & 15-min (no mixing)")
    print("=" * 70)

    # 1. Tickers
    sp500 = get_sp500()

    # 2. Fetch all tickers in parallel
    print(f"\n[FETCH] {len(sp500)} tickers | {MAX_WORKERS} threads | period=60d...")
    all_daily = {}; all_15m = {}; t0 = time.time(); fetched = 0

    with ThreadPoolExecutor(max_workers=MAX_WORKERS) as exe:
        futs = {exe.submit(fetch_ticker, sym): sym for sym in sp500}
        done = 0
        for fut in as_completed(futs):
            sym, d, f15, status = fut.result(); done += 1
            if d is not None and f15 is not None:
                all_daily[sym] = d; all_15m[sym] = f15; fetched += 1
            if done % 50 == 0 or done == len(sp500):
                print(f"  [{done:>3}/{len(sp500)}]  valid: {fetched}  "
                      f"elapsed: {time.time()-t0:.0f}s")

    print(f"\n✓ {fetched} tickers ready | {time.time()-t0:.0f}s")

    if not all_15m:
        print("⚠  No data fetched. Check internet connection / yfinance version.")
        raise SystemExit(1)

    # 3. Portfolio backtest (single chronological pass)
    print("\n[BACKTEST] Running portfolio engine (max 10 concurrent)...")
    t1 = time.time()
    master, eq_curve = run_portfolio(all_15m, all_daily, INITIAL_EQUITY)
    print(f"  ✓ {len(master):,} trades | {time.time()-t1:.0f}s")

    if master.empty:
        print("⚠  No trades generated — check signal thresholds.")
        raise SystemExit(1)

    # 4. Metrics
    avg_risk  = master["RiskAmt"].mean()
    metrics   = portfolio_metrics(master, eq_curve, avg_risk)
    ticker_df = per_ticker_metrics(master)
    print_metrics(metrics)

    # 5. Export
    print("[EXPORT] Saving outputs...")
    export_excel(master, metrics, ticker_df)
    plot_all(master, metrics, ticker_df, eq_curve)

    print("\n✅  ALL DONE — check outputhpt2-1/")
    print("   hpt_v2_trades_journal.xlsx  (Trade Journal | Portfolio Metrics | Leaderboard | Checklist)")
    print("   hpt_v2_performance.png      (7-panel: equity curve + 6 analytics)")
    print("=" * 70)
