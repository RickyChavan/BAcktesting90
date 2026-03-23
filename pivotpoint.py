"""
================================================================================
S&P 500 — TRADITIONAL PIVOT POINTS STRATEGY — 15-MIN BACKTEST ENGINE
================================================================================
Universe  : All S&P 500 tickers (~503) via Wikipedia live scrape
Entry TF  : 15-minute bars (Yahoo Finance, 60-day history)
Pivot TF  : Daily (computed from prior day OHLC — no lookahead)
Framework : Van K. Tharp R-Multiple / CPR Position Sizing

PIVOT LEVELS (Traditional):
  P  = (prev_H + prev_L + prev_C) / 3
  R1 = P×2 − prev_L        S1 = P×2 − prev_H
  R2 = P + (H−L)            S2 = P − (H−L)
  R3 = P×2 + (H−2L)         S3 = P×2 − (2H−L)

ENTRY SIGNALS (matches PineScript logic exactly):
  LONG  'BounceS1'    : prior 15-min bar Low  ≤ S1  AND close > S1
  LONG  'BreakP_Long' : prior close < P        AND close > P
  SHORT 'RejectR1'    : prior 15-min bar High ≥ R1  AND close < R1
  SHORT 'BreakP_Short': prior close > P        AND close < P

EXIT RULES (matches PineScript: stopAtrMult=1.0, riskRewardRatio=2.0):
  Stop Loss   = entry ± 1 × ATR(14)   on 15-min
  Take Profit = entry ± 2 × ATR(14)   on 15-min  (R:R = 1:2)
  EOD close   = force-exit at last bar if still open

POSITION SIZING (Van K. Tharp CPR):
  risk_amount = equity × risk_pct (default 1%)
  shares      = risk_amount / stop_distance

INSTALL:
    pip install yfinance pandas numpy matplotlib openpyxl requests lxml

RUN:
    python strategy_backtest.py

OUTPUTS:
    output/trades_journal.xlsx       (4 sheets: Journal | Metrics | Leaderboard | Checklist)
    output/strategy_performance.png  (7-panel analysis chart)
================================================================================
"""

import yfinance as yf
import pandas as pd
import numpy as np
import matplotlib
matplotlib.use('Agg')
import matplotlib.pyplot as plt
import matplotlib.gridspec as gridspec
import openpyxl
from openpyxl.styles import PatternFill, Font, Alignment, Border, Side
from openpyxl.utils import get_column_letter
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timedelta
from io import StringIO
import requests, warnings, os, time
warnings.filterwarnings('ignore')
os.makedirs("output", exist_ok=True)


# ══════════════════════════════════════════════════════════════════════════════
# CONFIGURATION
# ══════════════════════════════════════════════════════════════════════════════
INITIAL_EQUITY = 100_000
BASE_RISK_PCT  = 0.01       # 1% risk per trade (Van K. Tharp CPR)
ATR_PERIOD     = 14         # matches PineScript atrLength = 14
STOP_ATR_MULT  = 1.0        # matches PineScript stopAtrMult = 1.0
RISK_REWARD    = 3.0        # matches PineScript riskRewardRatio = 2.0
MAX_WORKERS    = 12         # parallel threads for data fetching

today   = datetime.now()
D_START = (today - timedelta(days=1100)).strftime("%Y-%m-%d")   # ~3 years daily


# ══════════════════════════════════════════════════════════════════════════════
# S&P 500 TICKER LIST
# ══════════════════════════════════════════════════════════════════════════════

def get_sp500_tickers():
    print("[TICKERS] Fetching S&P 500 list from Wikipedia...")
    r = requests.get(
        "https://en.wikipedia.org/wiki/List_of_S%26P_500_companies",
        headers={'User-Agent': 'Mozilla/5.0'}
    )
    tickers = pd.read_html(StringIO(r.text))[0]['Symbol'].tolist()
    tickers = [t.replace('.', '-') for t in tickers]   # BRK.B → BRK-B
    print(f"  ✓ {len(tickers)} tickers loaded")
    return tickers


# ══════════════════════════════════════════════════════════════════════════════
# INDICATORS
# ══════════════════════════════════════════════════════════════════════════════

def calc_atr(df, p=14):
    tr = pd.concat([
        df['High'] - df['Low'],
        (df['High'] - df['Close'].shift()).abs(),
        (df['Low']  - df['Close'].shift()).abs()
    ], axis=1).max(axis=1)
    return tr.rolling(p).mean()


def compute_daily_pivots(daily_df):
    """
    Traditional Pivot Points — computed from PRIOR day's OHLC.
    Values at index [i] use data from [i-1]. Zero lookahead.
    """
    H = daily_df['High'].shift(1)
    L = daily_df['Low'].shift(1)
    C = daily_df['Close'].shift(1)
    P = (H + L + C) / 3
    return pd.DataFrame({
        'P'  : P,
        'R1' : P * 2 - L,
        'S1' : P * 2 - H,
        'R2' : P + (H - L),
        'S2' : P - (H - L),
        'R3' : P * 2 + (H - 2 * L),
        'S3' : P * 2 - (2 * H - L),
    }, index=daily_df.index)


# ══════════════════════════════════════════════════════════════════════════════
# TRADE HELPERS
# ══════════════════════════════════════════════════════════════════════════════

def open_t(tl, sym, typ, ts, px, sl, tp, pos, rm, eq, sig):
    tl.append({
        'Ticker': sym, 'Type': typ, 'Signal': sig,
        'EntryTime': ts, 'EntryPrice': round(px, 4),
        'StopLoss': round(sl, 4), 'Target': round(tp, 4),
        'Shares': round(pos, 2), 'RiskAmt': round(rm, 2),
        'ExitPrice': None, 'ExitTime': None,
        'FirstPnL': 0.0, 'TotalPnL': 0.0, 'RMultiple': 0.0,
        'EquityBefore': round(eq, 2), 'EquityAfter': round(eq, 2),
        'ExitReason': 'Open'
    })

def close_t(tl, xpx, xts, pnl, rm, eq, reason):
    t = tl[-1]
    t.update({
        'ExitPrice':   round(float(xpx), 4),
        'ExitTime':    xts,
        'TotalPnL':    round(pnl, 2),
        'RMultiple':   round(pnl / rm, 4) if rm else 0,
        'EquityAfter': round(eq, 2),
        'ExitReason':  reason
    })


# ══════════════════════════════════════════════════════════════════════════════
# CORE BACKTEST ENGINE — Traditional Pivot Points on 15-min bars
# ══════════════════════════════════════════════════════════════════════════════

def run_ticker_pivot(sym, daily_df, fifteen_df,
                     equity0=INITIAL_EQUITY, risk_pct=BASE_RISK_PCT):
    """
    Entry signals (from PineScript, translated to Python):
      LONG  BounceS1    : prior bar low  ≤ S1  AND close > S1
      LONG  BreakP_Long : prior close < P      AND close > P
      SHORT RejectR1    : prior bar high ≥ R1  AND close < R1
      SHORT BreakP_Short: prior close > P      AND close < P

    Exit (ATR-based, fixed R:R):
      Stop Loss   = entry ± ATR × STOP_ATR_MULT  (1.0)
      Take Profit = entry ± ATR × STOP_ATR_MULT × RISK_REWARD  (2.0)

    Position sizing (Van K. Tharp CPR):
      shares = (equity × risk_pct) / stop_distance
    """
    pivots = compute_daily_pivots(daily_df)
    eq = equity0
    eq_curve = [eq]
    trades = []

    f = fifteen_df.copy()
    f['ATR'] = calc_atr(f, ATR_PERIOD)
    d_ts = daily_df.index.values

    in_trade = False; direction = None
    entry_px = stop = tp_ = pos = rm = 0.0

    for i in range(2, len(f)):
        bar  = f.iloc[i]
        ts   = f.index[i]
        px   = bar['Close']
        hi   = bar['High'];  lo  = bar['Low']
        px1  = f['Close'].iat[i-1]
        hi1  = f['High'].iat[i-1]
        lo1  = f['Low'].iat[i-1]
        atr  = bar['ATR']
        if pd.isna(atr) or atr == 0: continue

        # Map 15-min bar to its daily pivot row
        ts_day = pd.Timestamp(ts.year, ts.month, ts.day)
        di_    = int(np.searchsorted(d_ts, ts_day.to_datetime64(), side='right')) - 1
        if di_ < 1 or di_ >= len(pivots): continue

        pP  = pivots['P'].iat[di_]
        pR1 = pivots['R1'].iat[di_]
        pS1 = pivots['S1'].iat[di_]
        if any(pd.isna(v) for v in [pP, pR1, pS1]): continue

        # ── Manage open trade ─────────────────────────────────────────────
        if in_trade:
            if direction == 'LONG':
                if hi >= tp_:
                    pnl = (tp_ - entry_px) * pos; eq += pnl; eq_curve.append(eq)
                    close_t(trades, tp_, ts, pnl, rm, eq, 'TakeProfit')
                    in_trade = False; continue
                if lo <= stop:
                    pnl = (stop - entry_px) * pos; eq += pnl; eq_curve.append(eq)
                    close_t(trades, stop, ts, pnl, rm, eq, 'StopLoss')
                    in_trade = False; continue
            else:  # SHORT
                if lo <= tp_:
                    pnl = (entry_px - tp_) * pos; eq += pnl; eq_curve.append(eq)
                    close_t(trades, tp_, ts, pnl, rm, eq, 'TakeProfit')
                    in_trade = False; continue
                if hi >= stop:
                    pnl = (entry_px - stop) * pos; eq += pnl; eq_curve.append(eq)
                    close_t(trades, stop, ts, pnl, rm, eq, 'StopLoss')
                    in_trade = False; continue
            continue

        # ── Entry scanning ────────────────────────────────────────────────
        # LONG: S1 Bounce
        if lo1 <= pS1 and px > pS1:
            sl = px - atr * STOP_ATR_MULT
            tp = px + atr * STOP_ATR_MULT * RISK_REWARD
            rd = px - sl
            if rd > 0.01:
                rm = eq * risk_pct; pos = rm / rd
                open_t(trades, sym, 'LONG', ts, px, sl, tp, pos, rm, eq, 'BounceS1')
                entry_px=px; stop=sl; tp_=tp; direction='LONG'; in_trade=True

        # LONG: Pivot Breakout
        elif px1 < pP and px > pP and not in_trade:
            sl = px - atr * STOP_ATR_MULT
            tp = px + atr * STOP_ATR_MULT * RISK_REWARD
            rd = px - sl
            if rd > 0.01:
                rm = eq * risk_pct; pos = rm / rd
                open_t(trades, sym, 'LONG', ts, px, sl, tp, pos, rm, eq, 'BreakP_Long')
                entry_px=px; stop=sl; tp_=tp; direction='LONG'; in_trade=True

        # SHORT: R1 Rejection
        elif hi1 >= pR1 and px < pR1 and not in_trade:
            sl = px + atr * STOP_ATR_MULT
            tp = px - atr * STOP_ATR_MULT * RISK_REWARD
            rd = sl - px
            if rd > 0.01:
                rm = eq * risk_pct; pos = rm / rd
                open_t(trades, sym, 'SHORT', ts, px, sl, tp, pos, rm, eq, 'RejectR1')
                entry_px=px; stop=sl; tp_=tp; direction='SHORT'; in_trade=True

        # SHORT: Pivot Breakdown
        elif px1 > pP and px < pP and not in_trade:
            sl = px + atr * STOP_ATR_MULT
            tp = px - atr * STOP_ATR_MULT * RISK_REWARD
            rd = sl - px
            if rd > 0.01:
                rm = eq * risk_pct; pos = rm / rd
                open_t(trades, sym, 'SHORT', ts, px, sl, tp, pos, rm, eq, 'BreakP_Short')
                entry_px=px; stop=sl; tp_=tp; direction='SHORT'; in_trade=True

    # Force close at last bar
    if in_trade and trades:
        lp  = float(f['Close'].iat[-1])
        pnl = ((lp - entry_px) if direction == 'LONG' else (entry_px - lp)) * pos
        eq += pnl; eq_curve.append(eq)
        close_t(trades, lp, f.index[-1], pnl, rm, eq, 'EOD')

    return pd.DataFrame(trades), np.array(eq_curve)


# ══════════════════════════════════════════════════════════════════════════════
# FETCH + RUN (parallelised)
# ══════════════════════════════════════════════════════════════════════════════

def fetch_and_run(sym):
    """Fetch daily + 15-min data, run pivot backtest. Thread-safe."""
    try:
        t      = yf.Ticker(sym)
        raw_d  = t.history(start=D_START, end=today.strftime("%Y-%m-%d"), interval="1d")
        raw_15 = t.history(period="60d",  interval="15m")

        dfs = []
        for df in [raw_d, raw_15]:
            if isinstance(df.columns, pd.MultiIndex):
                df.columns = df.columns.get_level_values(0)
            if df.index.tz is not None:
                df.index = df.index.tz_localize(None)
            df.index = pd.to_datetime(df.index)
            dfs.append(df[['Open','High','Low','Close','Volume']].dropna())

        d, f = dfs
        if len(d) < 20 or len(f) < 50:
            return sym, None, None, "insufficient_data"

        trades_df, eq_curve = run_ticker_pivot(sym, d, f)
        closed = trades_df[trades_df['ExitReason'] != 'Open']
        return sym, closed, eq_curve, "ok"

    except Exception as e:
        return sym, None, None, f"error:{str(e)[:80]}"


# ══════════════════════════════════════════════════════════════════════════════
# METRICS
# ══════════════════════════════════════════════════════════════════════════════

def portfolio_metrics(df):
    wins = df[df['TotalPnL'] > 0]; loss = df[df['TotalPnL'] <= 0]
    r    = df['RMultiple'].values
    gp   = wins['TotalPnL'].sum(); gl = abs(loss['TotalPnL'].sum())
    pf   = gp / gl if gl else np.inf
    pnl  = df['TotalPnL'].values
    sh   = (pnl.mean()/(pnl.std()+1e-9))*np.sqrt(252) if len(pnl) > 1 else 0
    return {
        'Total Trades'      : len(df),
        'Unique Tickers'    : int(df['Ticker'].nunique()),
        'LONG Trades'       : int((df['Type']=='LONG').sum()),
        'SHORT Trades'      : int((df['Type']=='SHORT').sum()),
        'Winning Trades'    : len(wins),
        'Losing Trades'     : len(loss),
        'Win Rate %'        : round(len(wins)/len(df)*100, 2),
        'Expectancy (R)'    : round(r.mean(), 4),
        'Total R'           : round(r.sum(), 4),
        'Std Dev R'         : round(r.std(), 4),
        'Best Trade R'      : round(r.max(), 4),
        'Worst Trade R'     : round(r.min(), 4),
        'Gross Profit $'    : round(gp, 2),
        'Gross Loss $'      : round(-gl, 2),
        'Net P&L $'         : round(df['TotalPnL'].sum(), 2),
        'Profit Factor'     : round(pf, 3),
        'Avg Winner $'      : round(wins['TotalPnL'].mean(), 2) if len(wins) else 0,
        'Avg Loser $'       : round(loss['TotalPnL'].mean(), 2) if len(loss) else 0,
        'Sharpe Ratio'      : round(sh, 3),
    }

def per_ticker_metrics(df):
    rows = []
    for sym, grp in df.groupby('Ticker'):
        w = grp[grp['TotalPnL']>0]; l = grp[grp['TotalPnL']<=0]
        r = grp['RMultiple'].values
        gp = w['TotalPnL'].sum(); gl = abs(l['TotalPnL'].sum())
        rows.append({'Ticker':sym,'Trades':len(grp),
                     'Win Rate %':round(len(w)/len(grp)*100,1),
                     'Expectancy R':round(r.mean(),4),'Total R':round(r.sum(),4),
                     'Net P&L $':round(grp['TotalPnL'].sum(),2),
                     'Profit Factor':round(gp/gl,3) if gl else 999,
                     'Best Trade R':round(r.max(),4)})
    return pd.DataFrame(rows).sort_values('Expectancy R', ascending=False)

def print_metrics(m):
    print(f"\n{'═'*55}")
    print(f"  S&P 500 — TRADITIONAL PIVOT POINTS — 15-MIN")
    print(f"{'═'*55}")
    for k, v in m.items(): print(f"  {k:<24}: {v}")
    print(f"{'═'*55}\n")


# ══════════════════════════════════════════════════════════════════════════════
# CHARTS (7 panels)
# ══════════════════════════════════════════════════════════════════════════════

def plot_all(master_df, metrics, ticker_df):
    fig = plt.figure(figsize=(20, 14), facecolor='#0d1117')
    fig.suptitle(
        'S&P 500  |  Traditional Pivot Points  |  15-Min  |  Van K. Tharp R-Framework',
        color='white', fontsize=13, fontweight='bold', y=0.98)

    gs = gridspec.GridSpec(3, 3, figure=fig,
                           hspace=0.52, wspace=0.38,
                           left=0.06, right=0.97, top=0.93, bottom=0.07)

    def style(ax, title):
        ax.set_facecolor('#161b22'); ax.set_title(title, color='white', fontsize=11)
        ax.tick_params(colors='#8b949e')
        for sp in ax.spines.values(): sp.set_color('#30363d')
        ax.grid(alpha=0.12, color='#8b949e')

    # 1. R-Multiple distribution (full-width)
    ax1 = fig.add_subplot(gs[0, :])
    style(ax1, f'R-Multiple Distribution  |  {len(master_df):,} Trades  |  '
               f'Expectancy: {metrics["Expectancy (R)"]:.4f}R  |  '
               f'Win Rate: {metrics["Win Rate %"]}%  |  '
               f'Profit Factor: {metrics["Profit Factor"]}')
    rv   = master_df['RMultiple'].values
    bins = np.linspace(-1.2, 2.2, 50)
    ax1.hist(rv[rv>0],  bins=bins, color='#3fb950', alpha=0.75, label=f'Winners ({(rv>0).sum():,})')
    ax1.hist(rv[rv<=0], bins=bins, color='#da3633', alpha=0.75, label=f'Losers ({(rv<=0).sum():,})')
    ax1.axvline(0,        color='white',   lw=1,   alpha=0.5)
    ax1.axvline(rv.mean(),color='#f0e040', lw=2,   ls='--', label=f'Mean={rv.mean():.4f}R')
    ax1.set_xlabel('R-Multiple', color='#8b949e')
    ax1.set_ylabel('Frequency',  color='#8b949e')
    ax1.legend(facecolor='#161b22', labelcolor='white', fontsize=9)

    # 2. Signal breakdown
    ax2 = fig.add_subplot(gs[1, 0])
    style(ax2, 'Signal Breakdown')
    sc = master_df['Signal'].value_counts()
    ax2.barh(sc.index, sc.values,
             color=['#58a6ff','#3fb950','#f0883e','#da3633'][:len(sc)], alpha=0.85)
    ax2.set_xlabel('# Trades', color='#8b949e')
    for i, v in enumerate(sc.values):
        ax2.text(v+20, i, f'{v:,}', va='center', color='white', fontsize=8)

    # 3. Exit reasons
    ax3 = fig.add_subplot(gs[1, 1])
    style(ax3, 'Exit Reasons')
    ec = master_df['ExitReason'].value_counts()
    ec_c = {'StopLoss':'#da3633','TakeProfit':'#3fb950','EOD':'#8b949e'}
    ax3.bar(ec.index, ec.values,
            color=[ec_c.get(x,'#58a6ff') for x in ec.index], alpha=0.85)
    ax3.set_ylabel('# Trades', color='#8b949e')
    for i,(x,v) in enumerate(zip(ec.index, ec.values)):
        ax3.text(i, v+30, f'{v:,}', ha='center', color='white', fontsize=9)

    # 4. Top 20 tickers by expectancy
    ax4 = fig.add_subplot(gs[1, 2])
    style(ax4, 'Top 20 Tickers (Expectancy R)')
    top20 = ticker_df.head(20)
    c4 = ['#3fb950' if e>0 else '#da3633' for e in top20['Expectancy R']]
    ax4.barh(top20['Ticker'][::-1], top20['Expectancy R'][::-1],
             color=c4[::-1], alpha=0.85)
    ax4.axvline(0, color='white', lw=0.8, alpha=0.5)
    ax4.set_xlabel('Expectancy (R)', color='#8b949e')

    # 5. Long vs Short R-distribution
    ax5 = fig.add_subplot(gs[2, 0])
    style(ax5, 'Long vs Short R-Distribution')
    ln = master_df[master_df['Type']=='LONG']['RMultiple'].values
    sh = master_df[master_df['Type']=='SHORT']['RMultiple'].values
    b2 = np.linspace(-1.2, 2.2, 40)
    ax5.hist(ln, bins=b2, color='#3fb950', alpha=0.6,
             label=f'LONG ({len(ln):,})  E={ln.mean():.3f}R')
    ax5.hist(sh, bins=b2, color='#da3633', alpha=0.6,
             label=f'SHORT ({len(sh):,})  E={sh.mean():.3f}R')
    ax5.axvline(ln.mean(), color='#3fb950', lw=1.5, ls='--')
    ax5.axvline(sh.mean(), color='#da3633', lw=1.5, ls='--')
    ax5.set_xlabel('R-Multiple', color='#8b949e')
    ax5.legend(facecolor='#161b22', labelcolor='white', fontsize=8)

    # 6. Top 30 tickers by net P&L
    ax6 = fig.add_subplot(gs[2, 1])
    style(ax6, 'Net P&L — Top 30 Tickers')
    t30 = ticker_df.nlargest(30, 'Net P&L $')
    c6  = ['#3fb950' if v>0 else '#da3633' for v in t30['Net P&L $']]
    ax6.bar(range(len(t30)), t30['Net P&L $'].values, color=c6, alpha=0.85)
    ax6.set_xticks(range(len(t30)))
    ax6.set_xticklabels(t30['Ticker'].values, rotation=90, fontsize=6, color='#8b949e')
    ax6.set_ylabel('Net P&L $', color='#8b949e')
    ax6.yaxis.set_major_formatter(plt.FuncFormatter(lambda x,_: f'${x:,.0f}'))

    # 7. Win rate distribution
    ax7 = fig.add_subplot(gs[2, 2])
    style(ax7, 'Win Rate Distribution (per Ticker)')
    wr = ticker_df['Win Rate %'].values
    ax7.hist(wr, bins=30, color='#58a6ff', alpha=0.85, edgecolor='#30363d')
    ax7.axvline(wr.mean(), color='#f0e040', lw=1.5, ls='--', label=f'Mean={wr.mean():.1f}%')
    ax7.axvline(50, color='white', lw=1, ls=':', alpha=0.5, label='50% line')
    ax7.set_xlabel('Win Rate %', color='#8b949e')
    ax7.set_ylabel('# Tickers',  color='#8b949e')
    ax7.legend(facecolor='#161b22', labelcolor='white', fontsize=8)

    fig.savefig('output/strategy_performance.png', dpi=150,
                bbox_inches='tight', facecolor='#0d1117')
    plt.close(fig)
    print("  ✓ Chart → output/strategy_performance.png")


# ══════════════════════════════════════════════════════════════════════════════
# EXCEL EXPORT (4 sheets)
# ══════════════════════════════════════════════════════════════════════════════

def export_excel(master_df, metrics, ticker_df):
    path = "output/trades_journal.xlsx"
    wb   = openpyxl.Workbook()

    hdr_fill  = PatternFill("solid", fgColor="1F4E79")
    hdr_font  = Font(bold=True, color="FFFFFF", size=11)
    win_fill  = PatternFill("solid", fgColor="E2EFDA")
    loss_fill = PatternFill("solid", fgColor="FADADD")
    center    = Alignment(horizontal='center', vertical='center')
    border    = Border(left=Side(style='thin'),  right=Side(style='thin'),
                       top=Side(style='thin'),   bottom=Side(style='thin'))

    def banner(ws, text, end_col="O"):
        ws.merge_cells(f"A1:{end_col}1")
        ws["A1"] = text
        ws["A1"].font  = Font(bold=True, size=13, color="FFFFFF")
        ws["A1"].fill  = PatternFill("solid", fgColor="1F4E79")
        ws["A1"].alignment = center
        ws.row_dimensions[1].height = 26
        ws.sheet_view.showGridLines = False

    def add_headers(ws, hdrs, row=2):
        for j, h in enumerate(hdrs, 1):
            c = ws.cell(row, j, h)
            c.fill=hdr_fill; c.font=hdr_font; c.alignment=center; c.border=border
        ws.row_dimensions[row].height = 18

    # ── Sheet 1: Master Trade Journal ──────────────────────────────────────
    ws1 = wb.active; ws1.title = "Trade Journal"
    banner(ws1, f"S&P 500 — Traditional Pivot Points  |  15-Min  |  {len(master_df):,} Trades")
    hdrs = ['#','Ticker','Type','Signal','Entry Time','Entry $','Stop $',
            'Target $','Shares','Risk $','Exit $','Exit Time','P&L $','R-Multiple','Exit Reason']
    add_headers(ws1, hdrs)
    col_map = ['Ticker','Type','Signal','EntryTime','EntryPrice','StopLoss','Target',
               'Shares','RiskAmt','ExitPrice','ExitTime','TotalPnL','RMultiple','ExitReason']
    for rn, (_, row) in enumerate(master_df.iterrows(), 3):
        fill = win_fill if row['TotalPnL'] > 0 else loss_fill
        ws1.cell(rn, 1, rn-2).fill = fill
        for j, col in enumerate(col_map, 2):
            val = row.get(col, '')
            if isinstance(val, float) and pd.isna(val): val = ''
            c = ws1.cell(rn, j, value=val)
            c.fill=fill; c.alignment=center; c.border=border
            if col in ('TotalPnL','RMultiple','EntryPrice','ExitPrice',
                       'StopLoss','Target','RiskAmt','Shares'):
                c.number_format = '#,##0.00'
    for i, w in enumerate([5,7,7,20,20,12,12,12,9,10,12,20,12,12,14], 1):
        ws1.column_dimensions[get_column_letter(i)].width = w

    # ── Sheet 2: Portfolio Metrics ─────────────────────────────────────────
    ws2 = wb.create_sheet("Portfolio Metrics")
    banner(ws2, "Portfolio Metrics — Van K. Tharp Framework", "C")
    ws2.sheet_view.showGridLines = False
    row = 2
    for k, v in metrics.items():
        ck = ws2.cell(row, 1, k); ck.font=Font(bold=True); ck.border=border
        cv = ws2.cell(row, 2, v); cv.border=border; cv.alignment=center
        if isinstance(v, float): cv.number_format = '#,##0.00'
        if k in ('Win Rate %','Expectancy (R)','Profit Factor','Net P&L $','Sharpe Ratio'):
            cv.fill = win_fill if (v or 0) >= 0 else loss_fill
        row += 1
    ws2.column_dimensions['A'].width = 26
    ws2.column_dimensions['B'].width = 18

    # ── Sheet 3: Per-Ticker Leaderboard ───────────────────────────────────
    ws3 = wb.create_sheet("Per-Ticker Leaderboard")
    banner(ws3, "Per-Ticker Leaderboard — Sorted by Expectancy R", "H")
    t_hdrs = ['Ticker','Trades','Win Rate %','Expectancy R',
              'Total R','Net P&L $','Profit Factor','Best Trade R']
    add_headers(ws3, t_hdrs)
    for rn, (_, row) in enumerate(ticker_df.iterrows(), 3):
        fill = win_fill if row['Expectancy R'] > 0 else loss_fill
        for j, col in enumerate(t_hdrs, 1):
            c = ws3.cell(rn, j, row.get(col, ''))
            c.fill=fill; c.alignment=center; c.border=border
            if col != 'Ticker': c.number_format = '#,##0.00'
    for i, w in enumerate([8,8,12,14,12,14,14,14], 1):
        ws3.column_dimensions[get_column_letter(i)].width = w

    # ── Sheet 4: Strategy Checklist ───────────────────────────────────────
    ws4 = wb.create_sheet("Strategy Checklist")
    banner(ws4, "TRADITIONAL PIVOT POINTS — Strategy Checklist", "D")
    ws4.sheet_view.showGridLines = False
    checklist = [
        ("PIVOT LEVEL FORMULAS (Traditional, Daily resolution)", [
            "P  = (prev_High + prev_Low + prev_Close) / 3",
            "R1 = P×2 − prev_Low              S1 = P×2 − prev_High",
            "R2 = P + (prev_High − prev_Low)  S2 = P − (prev_High − prev_Low)",
            "R3 = P×2 + (prev_High − 2×prev_Low)  S3 = P×2 − (2×prev_High − prev_Low)",
        ]),
        ("LONG ENTRY SIGNALS (15-min bar, either condition)", [
            "☐ BounceS1    : prior 15-min bar Low ≤ S1  AND  current Close > S1",
            "☐ BreakP_Long : prior 15-min Close < P     AND  current Close > P",
        ]),
        ("SHORT ENTRY SIGNALS (15-min bar, either condition)", [
            "☐ RejectR1     : prior 15-min bar High ≥ R1  AND  current Close < R1",
            "☐ BreakP_Short : prior 15-min Close > P      AND  current Close < P",
        ]),
        ("POSITION SIZING — Van K. Tharp CPR", [
            "☐ ATR = ATR(14) on 15-min timeframe",
            "☐ Stop Loss Distance = 1 × ATR",
            "☐ Risk Amount = Account Equity × 1%",
            "☐ Shares = Risk Amount ÷ Stop Distance",
            "☐ LONG:  Stop = Entry − 1×ATR   |  Take Profit = Entry + 2×ATR",
            "☐ SHORT: Stop = Entry + 1×ATR   |  Take Profit = Entry − 2×ATR",
            "☐ Risk:Reward ratio = 1:2 (fixed)",
        ]),
        ("EXIT RULES", [
            "☐ Take Profit triggered when High ≥ TP (LONG) or Low ≤ TP (SHORT)",
            "☐ Stop Loss triggered when Low ≤ SL (LONG) or High ≥ SL (SHORT)",
            "☐ EOD force-close: exit at last 15-min bar close if still open",
            "☐ Only one trade open per ticker at a time — no pyramiding",
        ]),
    ]
    row = 3
    for sec, items in checklist:
        ws4.merge_cells(f"A{row}:D{row}")
        ws4[f"A{row}"] = sec
        ws4[f"A{row}"].font = Font(bold=True, size=11, color="FFFFFF")
        ws4[f"A{row}"].fill = PatternFill("solid", fgColor="2F5496")
        ws4.row_dimensions[row].height = 18; row += 1
        for item in items:
            ws4.merge_cells(f"A{row}:D{row}")
            ws4[f"A{row}"] = item
            ws4[f"A{row}"].font = Font(size=10)
            ws4.row_dimensions[row].height = 15; row += 1
        row += 1
    for i, w in enumerate([4, 55, 30, 12], 1):
        ws4.column_dimensions[get_column_letter(i)].width = w

    wb.save(path)
    print(f"  ✓ Excel → {path}")


# ══════════════════════════════════════════════════════════════════════════════
# MAIN
# ══════════════════════════════════════════════════════════════════════════════

if __name__ == "__main__":
    print("=" * 65)
    print("  S&P 500  |  TRADITIONAL PIVOT POINTS  |  15-MIN  |  v4.0")
    print(f"  Risk/Trade: {BASE_RISK_PCT*100:.1f}%  |  "
          f"SL: {STOP_ATR_MULT}×ATR  |  TP: {RISK_REWARD}×ATR  |  "
          f"Equity: ${INITIAL_EQUITY:,}")
    print("=" * 65)

    # 1. Get tickers
    sp500 = get_sp500_tickers()

    # 2. Run all tickers in parallel
    print(f"\n[BACKTEST] {len(sp500)} tickers | {MAX_WORKERS} threads...")
    all_trades = []; eq_map = {}; failed = []; total = 0; t0 = time.time()

    with ThreadPoolExecutor(max_workers=MAX_WORKERS) as exe:
        futs = {exe.submit(fetch_and_run, sym): sym for sym in sp500}
        done = 0
        for fut in as_completed(futs):
            sym, closed, eq, status = fut.result(); done += 1
            if closed is not None and len(closed) > 0:
                all_trades.append(closed); eq_map[sym] = eq; total += len(closed)
            elif status not in ("ok", "insufficient_data"):
                failed.append((sym, status))
            if done % 50 == 0 or done == len(sp500):
                print(f"  [{done:>3}/{len(sp500)}] trades: {total:>6} | "
                      f"tickers: {len(eq_map):>3} | elapsed: {time.time()-t0:.0f}s")

    print(f"\n✓ Completed in {time.time()-t0:.0f}s | {total:,} total trades")
    if failed:
        print(f"  ⚠  {len(failed)} tickers failed")

    # 3. Build master journal
    master    = pd.concat(all_trades, ignore_index=True)
    master    = master.sort_values('EntryTime').reset_index(drop=True)
    print(f"  Master journal: {len(master):,} trades | {master['Ticker'].nunique()} tickers")

    # 4. Compute metrics
    metrics   = portfolio_metrics(master)
    ticker_df = per_ticker_metrics(master)
    print_metrics(metrics)

    # 5. Export
    print("[EXPORT] Saving outputs...")
    export_excel(master, metrics, ticker_df)
    plot_all(master, metrics, ticker_df)

    print("\n✅ ALL DONE — outputs in output/")
    print("   trades_journal.xlsx        (Journal | Metrics | Leaderboard | Checklist)")
    print("   strategy_performance.png   (7-panel analysis)")
    print("=" * 65)
