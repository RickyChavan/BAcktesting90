"""
================================================================================
HIGH PROBABILITY TRADING STRATEGY — S&P 500 FULL BACKTEST
================================================================================
Based on:
  • Marcel Link   — "High Probability Trading" (2003)
  • Robert Miner  — "High Probability Trading Strategies: Entry to Exit" (2008)

CONFLUENCE RULES (all 5 required):
  1. Daily Close > EMA200          → Master trend filter (Link)
  2. Daily MACD Histogram > 0      → Larger TF momentum (Miner DTF Rule 1)
  3. 15-min MACD Histogram crosses → Smaller TF reversal signal (Miner DTF Rule 2)
  4. 15-min EMA10 crosses EMA35    → MA crossover confirmation (Link 10/35 system)
  5. Price near EMA35 recently     → Pullback entry, not chasing (Link)

EXIT RULES:
  • Take Profit = entry ± 2×ATR(14) × 2.0   (1:2 R:R, Miner minimum)
  • Stop Loss   = entry ± 2×ATR(14)          (wider stops, Link)
  • Momentum Exit = EMA10 crosses back       (Miner divergence exit)
  • EOD force-close at last bar

POSITION SIZING: Van K. Tharp CPR
  shares = (equity × risk%) / stop_distance

SENSITIVITY ANALYSIS:
  Risk levels 0.5% to 10% tested against:
  • Max Drawdown %
  • Net Return %
  Charts + Excel sheet saved to highprobabilityfinal/

UNIVERSE:  All S&P 500 tickers (~503) — Wikipedia live scrape
DATA:      Yahoo Finance  |  Daily + 15-min (60-day max)
THREADS:   12 parallel workers

INSTALL:
    pip install yfinance pandas numpy matplotlib openpyxl requests lxml

RUN:
    python hpt_strategy.py

OUTPUTS:
    highprobabilityfinal/hpt_trades_journal.xlsx      (5 sheets)
    highprobabilityfinal/hpt_performance.png          (7-panel chart)
    highprobabilityfinal/hpt_sensitivity.png          (Risk % vs Drawdown & Return)
    highprobabilityfinal/hpt_sensitivity_data.csv     (Sensitivity table)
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
os.makedirs("highprobabilityfinal", exist_ok=True)


# ══════════════════════════════════════════════════════════════════════════════
# CONFIGURATION
# ══════════════════════════════════════════════════════════════════════════════
INITIAL_EQUITY         = 100_000
BASE_RISK_PCT          = 0.01       # 1% risk per trade (Van K. Tharp CPR)
ATR_PERIOD             = 14
STOP_ATR_MULT          = 2.0        # Link: give trades room to breathe
RISK_REWARD            = 2.0        # Miner: minimum 1:2 R:R
PULLBACK_ZONE          = 0.005      # price within 0.5% of EMA35 counts as pullback
PULLBACK_BARS          = 5          # look back 5 bars for pullback
MAX_WORKERS            = 12

# Sensitivity analysis — risk levels 0.5% to 10%
SENSITIVITY_RISK_LEVELS = [
    0.005, 0.01, 0.015, 0.02, 0.03, 0.04,
    0.05,  0.06, 0.07,  0.08, 0.09, 0.10
]

today   = datetime.now()
D_START = (today - timedelta(days=1100)).strftime("%Y-%m-%d")


# ══════════════════════════════════════════════════════════════════════════════
# S&P 500 TICKERS
# ══════════════════════════════════════════════════════════════════════════════

def get_sp500():
    print("[TICKERS] Fetching S&P 500 from Wikipedia...")
    r = requests.get(
        "https://en.wikipedia.org/wiki/List_of_S%26P_500_companies",
        headers={"User-Agent": "Mozilla/5.0"})
    tickers = pd.read_html(StringIO(r.text))[0]["Symbol"].tolist()
    tickers = [t.replace(".", "-") for t in tickers]
    print(f"  ✓ {len(tickers)} tickers")
    return tickers


# ══════════════════════════════════════════════════════════════════════════════
# INDICATORS
# ══════════════════════════════════════════════════════════════════════════════

def calc_atr(df, p=14):
    tr = pd.concat([
        df["High"] - df["Low"],
        (df["High"] - df["Close"].shift()).abs(),
        (df["Low"]  - df["Close"].shift()).abs()
    ], axis=1).max(axis=1)
    return tr.rolling(p).mean()

def calc_ema(s, span):
    return s.ewm(span=span, adjust=False).mean()

def calc_macd_hist(s, fast=12, slow=26, sig=9):
    macd   = s.ewm(span=fast, adjust=False).mean() - s.ewm(span=slow, adjust=False).mean()
    signal = macd.ewm(span=sig, adjust=False).mean()
    return macd - signal

def prepare_daily(df):
    df = df.copy()
    df["EMA200"] = calc_ema(df["Close"], 200)
    df["MACD_H"] = calc_macd_hist(df["Close"])
    df["ATR"]    = calc_atr(df, ATR_PERIOD)
    return df

def prepare_15m(df):
    df = df.copy()
    df["EMA10"]  = calc_ema(df["Close"], 10)
    df["EMA35"]  = calc_ema(df["Close"], 35)
    df["MACD_H"] = calc_macd_hist(df["Close"])
    df["ATR"]    = calc_atr(df, ATR_PERIOD)
    return df


# ══════════════════════════════════════════════════════════════════════════════
# TRADE HELPERS
# ══════════════════════════════════════════════════════════════════════════════

def open_t(tl, sym, typ, ts, px, sl, tp, pos, rm, eq, sig):
    tl.append({
        "Ticker": sym, "Type": typ, "Signal": sig,
        "EntryTime": ts, "EntryPrice": round(px, 4),
        "StopLoss": round(sl, 4), "Target": round(tp, 4),
        "Shares": round(pos, 2), "RiskAmt": round(rm, 2),
        "ExitPrice": None, "ExitTime": None,
        "FirstPnL": 0.0, "TotalPnL": 0.0, "RMultiple": 0.0,
        "EquityBefore": round(eq, 2), "EquityAfter": round(eq, 2),
        "ExitReason": "Open"
    })

def close_t(tl, xpx, xts, pnl, rm, eq, reason):
    t = tl[-1]
    t.update({
        "ExitPrice":   round(float(xpx), 4),
        "ExitTime":    xts,
        "TotalPnL":    round(pnl, 2),
        "RMultiple":   round(pnl / rm, 4) if rm else 0,
        "EquityAfter": round(eq, 2),
        "ExitReason":  reason
    })


# ══════════════════════════════════════════════════════════════════════════════
# CORE BACKTEST ENGINE
# ══════════════════════════════════════════════════════════════════════════════

def run_hpt(sym, daily_df, fifteen_df,
            equity0=INITIAL_EQUITY, risk_pct=BASE_RISK_PCT):
    """
    HIGH PROBABILITY TRADING ENGINE — Marcel Link + Robert Miner

    LONG  (all 5):
      1. daily close > EMA200             (master uptrend — Link)
      2. daily MACD_H > 0                 (larger TF bullish — Miner DTF Rule 1)
      3. 15m MACD_H crosses neg→pos       (smaller TF reversal — Miner DTF Rule 2)
      4. 15m EMA10 > EMA35                (crossover confirmation — Link)
      5. price near EMA35 in last N bars  (pullback entry — Link)

    SHORT (all 5, mirrored)

    Exits:
      TP = entry ± ATR × STOP_ATR_MULT × RISK_REWARD
      SL = entry ± ATR × STOP_ATR_MULT
      MomentumExit = EMA10 crosses back against trade (Miner divergence)
      EOD = force-close at last bar
    """
    d = prepare_daily(daily_df)
    f = prepare_15m(fifteen_df)

    eq = equity0; eq_curve = [eq]; trades = []
    d_ts = d.index.values

    in_trade = False; direction = None
    entry_px = stop = tp_ = pos = rm = 0.0

    for i in range(35, len(f)):
        bar  = f.iloc[i]; ts = f.index[i]
        px   = bar["Close"]; hi = bar["High"]; lo = bar["Low"]
        e10  = bar["EMA10"]; e35 = bar["EMA35"]
        mh   = bar["MACD_H"]; atr = bar["ATR"]
        e10p = f["EMA10"].iat[i-1]
        e35p = f["EMA35"].iat[i-1]
        mhp  = f["MACD_H"].iat[i-1]

        if any(pd.isna(v) for v in [e10, e35, mh, atr]) or atr == 0:
            continue

        ts_day = pd.Timestamp(ts.year, ts.month, ts.day)
        di_ = int(np.searchsorted(d_ts, ts_day.to_datetime64(), side="right")) - 1
        if di_ < 30 or di_ >= len(d):
            continue

        d_close  = d["Close"].iat[di_]
        d_ema200 = d["EMA200"].iat[di_]
        d_macd_h = d["MACD_H"].iat[di_]
        if any(pd.isna(v) for v in [d_ema200, d_macd_h]):
            continue

        wb = min(PULLBACK_BARS, i - 1)
        near_ema35 = any(
            abs(f["Close"].iat[i-k] - f["EMA35"].iat[i-k]) /
            max(abs(f["EMA35"].iat[i-k]), 0.01) < PULLBACK_ZONE
            for k in range(1, wb + 1)
            if not pd.isna(f["EMA35"].iat[i-k])
        )

        # ── Manage open trade ─────────────────────────────────────────────
        if in_trade:
            if direction == "LONG":
                if hi >= tp_:
                    pnl = (tp_ - entry_px) * pos; eq += pnl; eq_curve.append(eq)
                    close_t(trades, tp_, ts, pnl, rm, eq, "TakeProfit")
                    in_trade = False; continue
                if lo <= stop:
                    pnl = (stop - entry_px) * pos; eq += pnl; eq_curve.append(eq)
                    close_t(trades, stop, ts, pnl, rm, eq, "StopLoss")
                    in_trade = False; continue
                if e10 < e35 and e10p >= e35p:
                    pnl = (px - entry_px) * pos; eq += pnl; eq_curve.append(eq)
                    close_t(trades, px, ts, pnl, rm, eq, "MomentumExit")
                    in_trade = False; continue
            else:  # SHORT
                if lo <= tp_:
                    pnl = (entry_px - tp_) * pos; eq += pnl; eq_curve.append(eq)
                    close_t(trades, tp_, ts, pnl, rm, eq, "TakeProfit")
                    in_trade = False; continue
                if hi >= stop:
                    pnl = (entry_px - stop) * pos; eq += pnl; eq_curve.append(eq)
                    close_t(trades, stop, ts, pnl, rm, eq, "StopLoss")
                    in_trade = False; continue
                if e10 > e35 and e10p <= e35p:
                    pnl = (entry_px - px) * pos; eq += pnl; eq_curve.append(eq)
                    close_t(trades, px, ts, pnl, rm, eq, "MomentumExit")
                    in_trade = False; continue
            continue

        # ── Entry: LONG ───────────────────────────────────────────────────
        if (d_close > d_ema200
                and d_macd_h > 0
                and mh > 0 and mhp <= 0
                and e10 > e35
                and near_ema35):
            sl = px - atr * STOP_ATR_MULT
            tp = px + atr * STOP_ATR_MULT * RISK_REWARD
            rd = px - sl
            if rd > 0.01:
                rm  = eq * risk_pct
                pos = rm / rd
                open_t(trades, sym, "LONG", ts, px, sl, tp, pos, rm, eq, "HPT_Long")
                entry_px = px; stop = sl; tp_ = tp
                direction = "LONG"; in_trade = True

        # ── Entry: SHORT ──────────────────────────────────────────────────
        elif (d_close < d_ema200
                and d_macd_h < 0
                and mh < 0 and mhp >= 0
                and e10 < e35
                and near_ema35):
            sl = px + atr * STOP_ATR_MULT
            tp = px - atr * STOP_ATR_MULT * RISK_REWARD
            rd = sl - px
            if rd > 0.01:
                rm  = eq * risk_pct
                pos = rm / rd
                open_t(trades, sym, "SHORT", ts, px, sl, tp, pos, rm, eq, "HPT_Short")
                entry_px = px; stop = sl; tp_ = tp
                direction = "SHORT"; in_trade = True

    # Force-close at last bar
    if in_trade and trades:
        lp  = float(f["Close"].iat[-1])
        pnl = ((lp - entry_px) if direction == "LONG" else (entry_px - lp)) * pos
        eq += pnl; eq_curve.append(eq)
        close_t(trades, lp, f.index[-1], pnl, rm, eq, "EOD")

    return pd.DataFrame(trades), np.array(eq_curve)


# ══════════════════════════════════════════════════════════════════════════════
# FETCH + RUN (per ticker, parallelised)
# ══════════════════════════════════════════════════════════════════════════════

def fetch_and_run(sym):
    try:
        t      = yf.Ticker(sym)
        raw_d  = t.history(start=D_START, end=today.strftime("%Y-%m-%d"), interval="1d")
        raw_15 = t.history(period="60d", interval="15m")

        dfs = []
        for df in [raw_d, raw_15]:
            if isinstance(df.columns, pd.MultiIndex):
                df.columns = df.columns.get_level_values(0)
            if df.index.tz is not None:
                df.index = df.index.tz_localize(None)
            df.index = pd.to_datetime(df.index)
            dfs.append(df[["Open", "High", "Low", "Close", "Volume"]].dropna())

        d, f = dfs
        if len(d) < 210 or len(f) < 100:
            return sym, None, None, "insufficient"

        trades_df, eq_curve = run_hpt(sym, d, f)
        closed = trades_df[trades_df["ExitReason"] != "Open"]
        return sym, closed, eq_curve, "ok"
    except Exception as e:
        return sym, None, None, str(e)[:60]


# ══════════════════════════════════════════════════════════════════════════════
# METRICS
# ══════════════════════════════════════════════════════════════════════════════

def portfolio_metrics(df):
    wins = df[df["TotalPnL"] > 0]
    loss = df[df["TotalPnL"] <= 0]
    r    = df["RMultiple"].values
    gp   = wins["TotalPnL"].sum()
    gl   = abs(loss["TotalPnL"].sum())
    pf   = gp / gl if gl else np.inf
    pnl  = df["TotalPnL"].values
    sh   = (pnl.mean() / (pnl.std() + 1e-9)) * np.sqrt(252) if len(pnl) > 1 else 0
    return {
        "Total Trades"      : len(df),
        "Unique Tickers"    : int(df["Ticker"].nunique()),
        "LONG Trades"       : int((df["Type"] == "LONG").sum()),
        "SHORT Trades"      : int((df["Type"] == "SHORT").sum()),
        "Winning Trades"    : len(wins),
        "Losing Trades"     : len(loss),
        "Win Rate %"        : round(len(wins) / len(df) * 100, 2),
        "Expectancy (R)"    : round(r.mean(), 4),
        "Total R"           : round(r.sum(), 4),
        "Std Dev R"         : round(r.std(), 4),
        "Best Trade R"      : round(r.max(), 4),
        "Worst Trade R"     : round(r.min(), 4),
        "Gross Profit $"    : round(gp, 2),
        "Gross Loss $"      : round(-gl, 2),
        "Net P&L $"         : round(df["TotalPnL"].sum(), 2),
        "Profit Factor"     : round(pf, 3),
        "Avg Winner $"      : round(wins["TotalPnL"].mean(), 2) if len(wins) else 0,
        "Avg Loser $"       : round(loss["TotalPnL"].mean(), 2) if len(loss) else 0,
        "Sharpe Ratio"      : round(sh, 3),
    }

def per_ticker_metrics(df):
    rows = []
    for sym, grp in df.groupby("Ticker"):
        w  = grp[grp["TotalPnL"] > 0]
        l  = grp[grp["TotalPnL"] <= 0]
        r  = grp["RMultiple"].values
        gp = w["TotalPnL"].sum()
        gl = abs(l["TotalPnL"].sum())
        rows.append({
            "Ticker":       sym,
            "Trades":       len(grp),
            "Win Rate %":   round(len(w) / len(grp) * 100, 1),
            "Expectancy R": round(r.mean(), 4),
            "Total R":      round(r.sum(), 4),
            "Net P&L $":    round(grp["TotalPnL"].sum(), 2),
            "Profit Factor":round(gp / gl, 3) if gl else 999,
            "Best Trade R": round(r.max(), 4),
        })
    return pd.DataFrame(rows).sort_values("Expectancy R", ascending=False)

def print_metrics(m):
    print(f"\n{'═'*58}")
    print(f"  HIGH PROBABILITY TRADING — S&P 500 RESULTS")
    print(f"{'═'*58}")
    for k, v in m.items():
        print(f"  {k:<26}: {v}")
    print(f"{'═'*58}\n")


# ══════════════════════════════════════════════════════════════════════════════
# SENSITIVITY ANALYSIS ENGINE
# ══════════════════════════════════════════════════════════════════════════════

def compute_equity_curve_from_rmultiples(r_multiples, equity0=INITIAL_EQUITY,
                                          risk_pct=0.01):
    """
    Re-simulate equity curve at a different risk_pct using the observed
    R-multiple sequence. R-multiples are invariant to risk level (same signal,
    different sizing). Uses per-trade compounding on a single account.
    """
    eq = equity0
    eq_curve = [eq]
    for r in r_multiples:
        risk_amt = eq * risk_pct
        pnl      = risk_amt * r
        eq       = max(eq + pnl, 0.01)
        eq_curve.append(eq)
    return np.array(eq_curve)

def max_drawdown_pct(eq_curve):
    """Maximum peak-to-trough drawdown as a percentage."""
    peak   = eq_curve[0]
    max_dd = 0.0
    for v in eq_curve:
        if v > peak:
            peak = v
        dd = (peak - v) / peak * 100
        if dd > max_dd:
            max_dd = dd
    return round(max_dd, 2)

def net_return_pct(eq_curve, equity0=INITIAL_EQUITY):
    return round((eq_curve[-1] - equity0) / equity0 * 100, 2)

def run_sensitivity_analysis(master_df):
    """
    For each risk level in SENSITIVITY_RISK_LEVELS, re-simulate the equity
    curve using the observed R-multiple sequence (sorted by entry time),
    then compute max drawdown and net return.
    """
    r_seq = master_df.sort_values("EntryTime")["RMultiple"].values
    results = []
    for rp in SENSITIVITY_RISK_LEVELS:
        eq_curve = compute_equity_curve_from_rmultiples(r_seq, INITIAL_EQUITY, rp)
        ret      = net_return_pct(eq_curve)
        dd       = max_drawdown_pct(eq_curve)
        rdr      = round(ret / dd, 3) if dd > 0 else 999.0
        results.append({
            "Risk %":          round(rp * 100, 1),
            "Net Return %":    ret,
            "Max Drawdown %":  dd,
            "Final Equity $":  round(eq_curve[-1], 2),
            "Return/DD Ratio": rdr,
        })
    return pd.DataFrame(results)

def plot_sensitivity(sens_df):
    """
    Dual-axis chart:
      Left  axis (bars)  → Max Drawdown % in red
      Right axis (line)  → Net Return % in green
    """
    fig, ax1 = plt.subplots(figsize=(14, 6), facecolor="#0d1117")
    ax1.set_facecolor("#161b22")
    fig.suptitle(
        "Sensitivity Analysis: Risk % per Trade  ·  Max Drawdown vs Net Return\n"
        "High Probability Trading Strategy  |  S&P 500  |  Van K. Tharp CPR  |  "
        "Risk sweep 0.5% → 10%",
        color="white", fontsize=11, fontweight="bold", y=1.02
    )

    risk_labels = [f"{r:.1f}%" for r in sens_df["Risk %"]]
    x           = np.arange(len(risk_labels))
    bar_width   = 0.55

    # ── Left axis: Max Drawdown bars ──
    bars = ax1.bar(x, sens_df["Max Drawdown %"], width=bar_width,
                   color="#da3633", alpha=0.80, label="Max Drawdown %", zorder=2)
    ax1.set_xlabel("Risk % per Trade (CPR)", color="#8b949e", fontsize=11)
    ax1.set_ylabel("Max Drawdown %",         color="#da3633", fontsize=11)
    ax1.tick_params(axis="y", colors="#da3633")
    ax1.tick_params(axis="x", colors="#8b949e")
    ax1.set_xticks(x)
    ax1.set_xticklabels(risk_labels, color="#8b949e", fontsize=10)
    for sp in ax1.spines.values():
        sp.set_color("#30363d")
    ax1.grid(axis="y", alpha=0.12, color="#8b949e", zorder=0)

    for bar, val in zip(bars, sens_df["Max Drawdown %"]):
        ax1.text(bar.get_x() + bar.get_width() / 2,
                 bar.get_height() + 0.3,
                 f"{val:.1f}%",
                 ha="center", va="bottom",
                 color="#da3633", fontsize=8, fontweight="bold")

    # ── Right axis: Net Return line ──
    ax2 = ax1.twinx()
    ax2.set_facecolor("#161b22")
    ax2.plot(x, sens_df["Net Return %"],
             color="#3fb950", lw=2.5, marker="o", markersize=7,
             label="Net Return %", zorder=3)
    ax2.set_ylabel("Net Return %", color="#3fb950", fontsize=11)
    ax2.tick_params(axis="y", colors="#3fb950")
    for sp in ax2.spines.values():
        sp.set_color("#30363d")

    for xi, val in zip(x, sens_df["Net Return %"]):
        ax2.annotate(
            f"{val:.1f}%",
            xy=(xi, val),
            xytext=(0, 10), textcoords="offset points",
            ha="center", color="#3fb950", fontsize=8, fontweight="bold"
        )

    # ── Base risk marker (1%) ──
    risk_vals = list(sens_df["Risk %"])
    if 1.0 in risk_vals:
        base_idx = risk_vals.index(1.0)
        ax1.axvline(base_idx, color="#f0e040", lw=1.5, ls="--", alpha=0.8, zorder=4)
        ax1.text(base_idx + 0.12, ax1.get_ylim()[1] * 0.93,
                 "Base\n(1%)", color="#f0e040", fontsize=8, va="top")

    # ── Combined legend ──
    h1, l1 = ax1.get_legend_handles_labels()
    h2, l2 = ax2.get_legend_handles_labels()
    ax1.legend(h1 + h2, l1 + l2,
               facecolor="#161b22", labelcolor="white", fontsize=9, loc="upper left")

    plt.tight_layout()
    fig.savefig("highprobabilityfinal/hpt_sensitivity.png", dpi=150,
                bbox_inches="tight", facecolor="#0d1117")
    plt.close(fig)
    print("  ✓ Sensitivity chart → highprobabilityfinal/hpt_sensitivity.png")


# ══════════════════════════════════════════════════════════════════════════════
# PERFORMANCE CHARTS (7 panels)
# ══════════════════════════════════════════════════════════════════════════════

def plot_all(master_df, metrics, ticker_df):
    fig = plt.figure(figsize=(20, 14), facecolor="#0d1117")
    fig.suptitle(
        "S&P 500  |  High Probability Trading Strategy  |  "
        "Marcel Link + Robert Miner  |  15-Min  |  Van K. Tharp R-Framework",
        color="white", fontsize=12, fontweight="bold", y=0.98)

    gs = gridspec.GridSpec(3, 3, figure=fig,
                           hspace=0.52, wspace=0.38,
                           left=0.06, right=0.97, top=0.93, bottom=0.07)

    def style(ax, title):
        ax.set_facecolor("#161b22")
        ax.set_title(title, color="white", fontsize=10)
        ax.tick_params(colors="#8b949e")
        for sp in ax.spines.values():
            sp.set_color("#30363d")
        ax.grid(alpha=0.12, color="#8b949e")

    # Panel 1 — R-Multiple Distribution (full width)
    ax1 = fig.add_subplot(gs[0, :])
    style(ax1, f"R-Multiple Distribution  |  {len(master_df):,} Trades  |  "
               f"Expectancy: {metrics['Expectancy (R)']:.4f}R  |  "
               f"Win Rate: {metrics['Win Rate %']}%  |  "
               f"Profit Factor: {metrics['Profit Factor']}  |  "
               f"Net P&L: ${metrics['Net P&L $']:,.0f}")
    rv   = master_df["RMultiple"].values
    bins = np.linspace(rv.min() - 0.1, rv.max() + 0.1, 60)
    ax1.hist(rv[rv > 0],  bins=bins, color="#3fb950", alpha=0.75,
             label=f"Winners ({(rv > 0).sum():,})")
    ax1.hist(rv[rv <= 0], bins=bins, color="#da3633", alpha=0.75,
             label=f"Losers ({(rv <= 0).sum():,})")
    ax1.axvline(0,         color="white",   lw=1,  alpha=0.5)
    ax1.axvline(rv.mean(), color="#f0e040", lw=2,  ls="--",
                label=f"Mean = {rv.mean():.4f}R")
    ax1.set_xlabel("R-Multiple", color="#8b949e")
    ax1.set_ylabel("Frequency",  color="#8b949e")
    ax1.legend(facecolor="#161b22", labelcolor="white", fontsize=9)

    # Panel 2 — Signal Breakdown
    ax2 = fig.add_subplot(gs[1, 0])
    style(ax2, "Signal Breakdown")
    sc = master_df["Signal"].value_counts()
    ax2.barh(sc.index, sc.values,
             color=["#3fb950", "#da3633", "#58a6ff", "#f0883e"][:len(sc)],
             alpha=0.85)
    ax2.set_xlabel("# Trades", color="#8b949e")
    for i, v in enumerate(sc.values):
        ax2.text(v + 5, i, f"{v:,}", va="center", color="white", fontsize=8)

    # Panel 3 — Exit Reasons
    ax3 = fig.add_subplot(gs[1, 1])
    style(ax3, "Exit Reasons")
    ec   = master_df["ExitReason"].value_counts()
    ec_c = {"StopLoss": "#da3633", "TakeProfit": "#3fb950",
            "MomentumExit": "#58a6ff", "EOD": "#8b949e"}
    ax3.bar(ec.index, ec.values,
            color=[ec_c.get(x, "#f0883e") for x in ec.index], alpha=0.85)
    ax3.tick_params(axis="x", rotation=15)
    ax3.set_ylabel("# Trades", color="#8b949e")
    for i, (x, v) in enumerate(zip(ec.index, ec.values)):
        ax3.text(i, v + 2, f"{v:,}", ha="center", color="white", fontsize=8)

    # Panel 4 — Top 20 Tickers by Expectancy
    ax4 = fig.add_subplot(gs[1, 2])
    style(ax4, "Top 20 Tickers (Expectancy R)")
    top20 = ticker_df.head(20)
    c4    = ["#3fb950" if e > 0 else "#da3633" for e in top20["Expectancy R"]]
    ax4.barh(top20["Ticker"][::-1], top20["Expectancy R"][::-1],
             color=c4[::-1], alpha=0.85)
    ax4.axvline(0, color="white", lw=0.8, alpha=0.5)
    ax4.set_xlabel("Expectancy (R)", color="#8b949e")

    # Panel 5 — Long vs Short R-Distribution
    ax5 = fig.add_subplot(gs[2, 0])
    style(ax5, "Long vs Short R-Distribution")
    ln = master_df[master_df["Type"] == "LONG"]["RMultiple"].values
    sh = master_df[master_df["Type"] == "SHORT"]["RMultiple"].values
    b2 = np.linspace(-2.2, 4.2, 40)
    if len(ln):
        ax5.hist(ln, bins=b2, color="#3fb950", alpha=0.6,
                 label=f"LONG ({len(ln):,})  E={ln.mean():.3f}R")
    if len(sh):
        ax5.hist(sh, bins=b2, color="#da3633", alpha=0.6,
                 label=f"SHORT ({len(sh):,})  E={sh.mean():.3f}R")
    if len(ln): ax5.axvline(ln.mean(), color="#3fb950", lw=1.5, ls="--")
    if len(sh): ax5.axvline(sh.mean(), color="#da3633", lw=1.5, ls="--")
    ax5.set_xlabel("R-Multiple", color="#8b949e")
    ax5.legend(facecolor="#161b22", labelcolor="white", fontsize=8)

    # Panel 6 — Top 30 Tickers by Net P&L
    ax6 = fig.add_subplot(gs[2, 1])
    style(ax6, "Net P&L — Top 30 Tickers")
    t30 = ticker_df.nlargest(30, "Net P&L $")
    c6  = ["#3fb950" if v > 0 else "#da3633" for v in t30["Net P&L $"]]
    ax6.bar(range(len(t30)), t30["Net P&L $"].values, color=c6, alpha=0.85)
    ax6.set_xticks(range(len(t30)))
    ax6.set_xticklabels(t30["Ticker"].values, rotation=90, fontsize=6,
                        color="#8b949e")
    ax6.set_ylabel("Net P&L $", color="#8b949e")
    ax6.yaxis.set_major_formatter(
        plt.FuncFormatter(lambda x, _: f"${x:,.0f}"))

    # Panel 7 — Win Rate Distribution per Ticker
    ax7 = fig.add_subplot(gs[2, 2])
    style(ax7, "Win Rate Distribution (per Ticker)")
    wr = ticker_df["Win Rate %"].values
    ax7.hist(wr, bins=25, color="#58a6ff", alpha=0.85, edgecolor="#30363d")
    ax7.axvline(wr.mean(), color="#f0e040", lw=1.5, ls="--",
                label=f"Mean = {wr.mean():.1f}%")
    ax7.axvline(50, color="white", lw=1, ls=":", alpha=0.5, label="50% line")
    ax7.set_xlabel("Win Rate %", color="#8b949e")
    ax7.set_ylabel("# Tickers",  color="#8b949e")
    ax7.legend(facecolor="#161b22", labelcolor="white", fontsize=8)

    fig.savefig("highprobabilityfinal/hpt_performance.png", dpi=150,
                bbox_inches="tight", facecolor="#0d1117")
    plt.close(fig)
    print("  ✓ Chart → highprobabilityfinal/hpt_performance.png")


# ══════════════════════════════════════════════════════════════════════════════
# EXCEL EXPORT — 5 Sheets
# ══════════════════════════════════════════════════════════════════════════════

def export_excel(master_df, metrics, ticker_df, sens_df):
    path = "highprobabilityfinal/hpt_trades_journal.xlsx"
    wb   = openpyxl.Workbook()

    hdr_fill  = PatternFill("solid", fgColor="1F4E79")
    hdr_font  = Font(bold=True, color="FFFFFF", size=11)
    win_fill  = PatternFill("solid", fgColor="E2EFDA")
    loss_fill = PatternFill("solid", fgColor="FADADD")
    neu_fill  = PatternFill("solid", fgColor="DDEBF7")
    center    = Alignment(horizontal="center", vertical="center")
    border    = Border(
        left=Side(style="thin"), right=Side(style="thin"),
        top=Side(style="thin"),  bottom=Side(style="thin")
    )

    def banner(ws, text, end_col="O"):
        ws.merge_cells(f"A1:{end_col}1")
        ws["A1"]           = text
        ws["A1"].font      = Font(bold=True, size=13, color="FFFFFF")
        ws["A1"].fill      = PatternFill("solid", fgColor="1F4E79")
        ws["A1"].alignment = center
        ws.row_dimensions[1].height = 26
        ws.sheet_view.showGridLines = False

    def add_headers(ws, hdrs, row=2):
        for j, h in enumerate(hdrs, 1):
            c = ws.cell(row, j, h)
            c.fill = hdr_fill; c.font = hdr_font
            c.alignment = center; c.border = border
        ws.row_dimensions[row].height = 18

    # ── Sheet 1: Trade Journal ─────────────────────────────────────────────
    ws1 = wb.active; ws1.title = "Trade Journal"
    banner(ws1, f"S&P 500 — High Probability Trading Strategy  |  "
                f"15-Min  |  {len(master_df):,} Trades")
    hdrs = ["#", "Ticker", "Type", "Signal", "Entry Time", "Entry $", "Stop $",
            "Target $", "Shares", "Risk $", "Exit $", "Exit Time",
            "P&L $", "R-Multiple", "Exit Reason"]
    add_headers(ws1, hdrs)
    col_map = ["Ticker", "Type", "Signal", "EntryTime", "EntryPrice", "StopLoss",
               "Target", "Shares", "RiskAmt", "ExitPrice", "ExitTime",
               "TotalPnL", "RMultiple", "ExitReason"]
    for rn, (_, row) in enumerate(master_df.iterrows(), 3):
        fill = win_fill if row["TotalPnL"] > 0 else loss_fill
        ws1.cell(rn, 1, rn - 2).fill = fill
        for j, col in enumerate(col_map, 2):
            val = row.get(col, "")
            if isinstance(val, float) and pd.isna(val):
                val = ""
            c = ws1.cell(rn, j, value=val)
            c.fill = fill; c.alignment = center; c.border = border
            if col in ("TotalPnL", "RMultiple", "EntryPrice", "ExitPrice",
                       "StopLoss", "Target", "RiskAmt", "Shares"):
                c.number_format = "#,##0.00"
    for i, w in enumerate([5, 7, 7, 20, 20, 12, 12, 12, 9, 10, 12, 20, 12, 12, 14], 1):
        ws1.column_dimensions[get_column_letter(i)].width = w

    # ── Sheet 2: Portfolio Metrics ─────────────────────────────────────────
    ws2 = wb.create_sheet("Portfolio Metrics")
    banner(ws2, "Portfolio Metrics — Van K. Tharp Framework", "C")
    ws2.sheet_view.showGridLines = False
    row = 2
    for k, v in metrics.items():
        ck = ws2.cell(row, 1, k)
        ck.font = Font(bold=True); ck.border = border
        cv = ws2.cell(row, 2, v)
        cv.border = border; cv.alignment = center
        if isinstance(v, float):
            cv.number_format = "#,##0.00"
        if k in ("Win Rate %", "Expectancy (R)", "Profit Factor",
                 "Net P&L $", "Sharpe Ratio"):
            cv.fill = win_fill if (v or 0) >= 0 else loss_fill
        row += 1
    ws2.column_dimensions["A"].width = 26
    ws2.column_dimensions["B"].width = 18

    # ── Sheet 3: Per-Ticker Leaderboard ───────────────────────────────────
    ws3 = wb.create_sheet("Per-Ticker Leaderboard")
    banner(ws3, "Per-Ticker Leaderboard — Sorted by Expectancy R", "H")
    t_hdrs = ["Ticker", "Trades", "Win Rate %", "Expectancy R",
              "Total R", "Net P&L $", "Profit Factor", "Best Trade R"]
    add_headers(ws3, t_hdrs)
    for rn, (_, row) in enumerate(ticker_df.iterrows(), 3):
        fill = win_fill if row["Expectancy R"] > 0 else loss_fill
        for j, col in enumerate(t_hdrs, 1):
            c = ws3.cell(rn, j, row.get(col, ""))
            c.fill = fill; c.alignment = center; c.border = border
            if col != "Ticker":
                c.number_format = "#,##0.00"
    for i, w in enumerate([8, 8, 12, 14, 12, 14, 14, 14], 1):
        ws3.column_dimensions[get_column_letter(i)].width = w

    # ── Sheet 4: Strategy Checklist ───────────────────────────────────────
    ws4 = wb.create_sheet("Strategy Checklist")
    banner(ws4, "HIGH PROBABILITY TRADING — Pre-Trade Checklist (Link + Miner)", "D")
    ws4.sheet_view.showGridLines = False
    checklist = [
        ("RULE 1 — MASTER TREND FILTER  (Marcel Link)", [
            "☐ LONG:  Daily Close  >  Daily EMA(200)   → You are in a bull market",
            "☐ SHORT: Daily Close  <  Daily EMA(200)   → You are in a bear market",
            "☐ NO TRADE if price is within 1% of EMA200 (congestion zone)",
        ]),
        ("RULE 2 — LARGER TF MOMENTUM  (Miner DTF Rule 1)", [
            "☐ LONG:  Daily MACD Histogram  >  0   (momentum bullish at higher TF)",
            "☐ SHORT: Daily MACD Histogram  <  0   (momentum bearish at higher TF)",
            "☐ MACD settings: Fast=12, Slow=26, Signal=9 (standard)",
        ]),
        ("RULE 3 — SMALLER TF REVERSAL  (Miner DTF Rule 2)", [
            "☐ LONG:  15-min MACD Histogram crosses from negative → positive",
            "☐ SHORT: 15-min MACD Histogram crosses from positive → negative",
            "☐ This is your TRIGGER bar — momentum reversal at execution TF",
        ]),
        ("RULE 4 — MA CROSSOVER CONFIRMATION  (Marcel Link 10/35 System)", [
            "☐ LONG:  15-min EMA(10)  crosses ABOVE  EMA(35)",
            "☐ SHORT: 15-min EMA(10)  crosses BELOW  EMA(35)",
            "☐ Both conditions 3 & 4 should fire on the same bar or within 1-2 bars",
        ]),
        ("RULE 5 — PULLBACK ENTRY  (Marcel Link: never chase)", [
            "☐ Price must have touched EMA(35) zone (within 0.5%) in last 5 bars",
            "☐ You are entering AFTER a pullback, not at a breakout",
            "☐ If price is far from EMA35, wait for the next pullback",
        ]),
        ("POSITION SIZING — Van K. Tharp CPR", [
            "☐ ATR = ATR(14) on 15-min timeframe",
            "☐ Stop Loss Distance = 2 × ATR   (Link: give trades room)",
            "☐ Risk Amount = Account Equity × 1%  (adjust via SENSITIVITY_RISK_LEVELS)",
            "☐ Shares = Risk Amount ÷ Stop Distance",
            "☐ LONG:  SL = Entry − 2×ATR  |  TP = Entry + 4×ATR",
            "☐ SHORT: SL = Entry + 2×ATR  |  TP = Entry − 4×ATR",
            "☐ Risk:Reward = 1:2 minimum (Miner requirement)",
        ]),
        ("EXIT RULES", [
            "☐ Take Profit: High ≥ TP (LONG) or Low ≤ TP (SHORT)",
            "☐ Stop Loss:   Low ≤ SL (LONG) or High ≥ SL (SHORT)",
            "☐ Momentum Exit: 15-min EMA10 crosses BACK against trade (Miner divergence)",
            "☐ EOD: force-close at session end if still open",
            "☐ NEVER move stop against you — only trail in favor",
        ]),
    ]
    row = 3
    for sec, items in checklist:
        ws4.merge_cells(f"A{row}:D{row}")
        ws4[f"A{row}"]      = sec
        ws4[f"A{row}"].font = Font(bold=True, size=11, color="FFFFFF")
        ws4[f"A{row}"].fill = PatternFill("solid", fgColor="2F5496")
        ws4.row_dimensions[row].height = 18
        row += 1
        for item in items:
            ws4.merge_cells(f"A{row}:D{row}")
            ws4[f"A{row}"]      = item
            ws4[f"A{row}"].font = Font(size=10)
            ws4.row_dimensions[row].height = 15
            row += 1
        row += 1
    for i, w in enumerate([4, 60, 30, 12], 1):
        ws4.column_dimensions[get_column_letter(i)].width = w

    # ── Sheet 5: Sensitivity Analysis ─────────────────────────────────────
    ws5 = wb.create_sheet("Sensitivity Analysis")
    banner(ws5,
           "Sensitivity Analysis — Risk % per Trade vs Max Drawdown & Net Return",
           "F")
    ws5.sheet_view.showGridLines = False

    ws5.merge_cells("A2:F2")
    ws5["A2"] = ("Van K. Tharp CPR re-simulated across risk levels 0.5% → 10%  |  "
                 "R-multiple sequence held constant  |  "
                 "Same signal quality, different position sizing")
    ws5["A2"].font      = Font(italic=True, size=10, color="555555")
    ws5["A2"].alignment = center

    s_hdrs = ["Risk % per Trade", "Net Return %", "Max Drawdown %",
              "Final Equity $", "Return/DD Ratio", "Risk Assessment"]
    add_headers(ws5, s_hdrs, row=3)

    risk_level_labels = {
        rp: ("🟢 Conservative" if rp <= 1.0
             else "🟡 Moderate"   if rp <= 3.0
             else "🟠 Aggressive" if rp <= 6.0
             else "🔴 Dangerous")
        for rp in sens_df["Risk %"]
    }

    for rn, (_, row) in enumerate(sens_df.iterrows(), 4):
        ret   = row["Net Return %"]
        dd    = row["Max Drawdown %"]
        rdr   = row["Return/DD Ratio"]
        rp    = row["Risk %"]
        label = risk_level_labels.get(rp, "")
        is_base = abs(rp - 1.0) < 0.01

        fill_ret = win_fill  if ret >= 0 else loss_fill
        fill_dd  = (win_fill if dd <= 10
                    else PatternFill("solid", fgColor="FFF2CC") if dd <= 25
                    else PatternFill("solid", fgColor="FCE4D6") if dd <= 50
                    else loss_fill)
        fill_rdr = win_fill if rdr >= 1.0 else loss_fill

        vals  = [f"{rp:.1f}%", ret, dd, row["Final Equity $"], rdr, label]
        fills = [neu_fill, fill_ret, fill_dd,
                 win_fill if ret >= 0 else loss_fill, fill_rdr,
                 PatternFill("solid", fgColor="FFFFFF")]
        fmts  = ["", "#,##0.00", "#,##0.00", "$#,##0.00", "#,##0.00", ""]

        for j, (val, fill, fmt) in enumerate(zip(vals, fills, fmts), 1):
            c = ws5.cell(rn, j, value=val)
            c.fill = fill; c.alignment = center; c.border = border
            if fmt and isinstance(val, (int, float)):
                c.number_format = fmt
            if is_base:
                c.font = Font(bold=True)

        if is_base:
            ws5.cell(rn, 1).value = f"{rp:.1f}%  ← Base"
            ws5.cell(rn, 1).font  = Font(bold=True, color="F0E040")
            ws5.cell(rn, 1).fill  = PatternFill("solid", fgColor="2F5496")

    last = 4 + len(sens_df) + 1
    ws5.merge_cells(f"A{last}:F{last}")
    ws5[f"A{last}"] = (
        "⚠  As risk % increases, both return and drawdown scale. "
        "The Return/DD Ratio identifies the optimal sizing that maximises "
        "return per unit of drawdown risk. "
        "Practitioner sweet spot (Tharp): 1%–3% per trade."
    )
    ws5[f"A{last}"].font      = Font(italic=True, size=10, color="555555")
    ws5[f"A{last}"].alignment = Alignment(horizontal="left", wrap_text=True)
    ws5.row_dimensions[last].height = 32
    for i, w in enumerate([20, 16, 18, 18, 18, 20], 1):
        ws5.column_dimensions[get_column_letter(i)].width = w

    wb.save(path)
    print(f"  ✓ Excel  → {path}")

    sens_df.to_csv("highprobabilityfinal/hpt_sensitivity_data.csv", index=False)
    print("  ✓ CSV    → highprobabilityfinal/hpt_sensitivity_data.csv")


# ══════════════════════════════════════════════════════════════════════════════
# MAIN
# ══════════════════════════════════════════════════════════════════════════════

if __name__ == "__main__":
    print("=" * 68)
    print("  HIGH PROBABILITY TRADING STRATEGY  |  S&P 500  |  v2.0")
    print("  Based on: Marcel Link + Robert C. Miner")
    print(f"  Base Risk : {BASE_RISK_PCT*100:.1f}%/trade  |  "
          f"SL: {STOP_ATR_MULT}×ATR  |  "
          f"TP: {RISK_REWARD}×SL  |  "
          f"Equity: ${INITIAL_EQUITY:,}")
    print(f"  Sensitivity sweep: "
          f"{[f'{r*100:.1f}%' for r in SENSITIVITY_RISK_LEVELS]}")
    print("=" * 68)

    # 1. Tickers
    sp500 = get_sp500()

    # 2. Run all in parallel
    print(f"\n[BACKTEST] {len(sp500)} tickers | {MAX_WORKERS} threads...")
    all_trades = []; eq_map = {}; total = 0; t0 = time.time()

    with ThreadPoolExecutor(max_workers=MAX_WORKERS) as exe:
        futs = {exe.submit(fetch_and_run, sym): sym for sym in sp500}
        done = 0
        for fut in as_completed(futs):
            sym, closed, eq, status = fut.result()
            done += 1
            if closed is not None and len(closed) > 0:
                all_trades.append(closed)
                eq_map[sym] = eq
                total += len(closed)
            if done % 50 == 0 or done == len(sp500):
                print(f"  [{done:>3}/{len(sp500)}]  trades: {total:>6}  |  "
                      f"tickers w/ trades: {len(eq_map):>3}  |  "
                      f"elapsed: {time.time()-t0:.0f}s")

    if not all_trades:
        print("⚠  No trades generated. Check data fetch.")
        raise SystemExit

    # 3. Master journal
    master    = pd.concat(all_trades, ignore_index=True)
    master    = master.sort_values("EntryTime").reset_index(drop=True)
    print(f"\n✓ {len(master):,} trades  |  "
          f"{master['Ticker'].nunique()} tickers  |  "
          f"{time.time()-t0:.0f}s total")

    # 4. Metrics
    metrics   = portfolio_metrics(master)
    ticker_df = per_ticker_metrics(master)
    print_metrics(metrics)

    # 5. Sensitivity Analysis
    print("[SENSITIVITY] Running risk % sweep 0.5% → 10%...")
    sens_df = run_sensitivity_analysis(master)
    print("\n" + sens_df.to_string(index=False))

    # 6. Export all outputs
    print("\n[EXPORT] Saving to highprobabilityfinal/ ...")
    export_excel(master, metrics, ticker_df, sens_df)
    plot_all(master, metrics, ticker_df)
    plot_sensitivity(sens_df)

    print("\n✅  ALL DONE — outputs in highprobabilityfinal/")
    print("   hpt_trades_journal.xlsx    "
          "(Trade Journal | Metrics | Leaderboard | Checklist | Sensitivity)")
    print("   hpt_performance.png        (7-panel performance analysis)")
    print("   hpt_sensitivity.png        (Risk % vs Max Drawdown & Net Return)")
    print("   hpt_sensitivity_data.csv   (Sensitivity table — all risk levels)")
    print("=" * 68)
