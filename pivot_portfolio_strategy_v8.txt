"""
================================================================================
S&P 500 — TRADITIONAL PIVOT POINTS STRATEGY — 15-MIN BACKTEST ENGINE  v8.0
================================================================================
KEY CHANGES IN v8.0 (from v7):
  • NEXT-BAR OPEN ENTRY  — entries fill at the open of the bar following the signal
  • TICK-BASED EXITS     — every market bar checked for SL/TP/EOD across all open trades
  • SLIPPAGE MODEL       — 0.05% of fill price on entry and exit (both sides)
  • COMMISSION           — $1.00 flat per side ($2.00 round-trip per trade)
  • GAP-ADJUSTED STOPS   — if open gaps through SL or TP, fill at open price, not level
================================================================================
Universe  : All S&P 500 tickers (~503) via Wikipedia live scrape
Entry TF  : 15-minute bars (Yahoo Finance, 60-day history)
Pivot TF  : Daily (computed from prior day OHLC — no lookahead)
Framework : Van K. Tharp R-Multiple / CPR Position Sizing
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
from datetime import datetime, timedelta, time as dtime
from io import StringIO
import requests, warnings, os, time, heapq, random
warnings.filterwarnings('ignore')
os.makedirs("outputppportfolio8", exist_ok=True)


# ══════════════════════════════════════════════════════════════════════════════
# CONFIGURATION
# ══════════════════════════════════════════════════════════════════════════════
INITIAL_EQUITY  = 100_000      # SINGLE shared portfolio
BASE_RISK_PCT   = 0.01         # 1% of PORTFOLIO equity per trade
ATR_PERIOD      = 14
STOP_ATR_MULT   = 1.0
RISK_REWARD     = 3.0
MAX_CONCURRENT  = 10           # max simultaneous open trades across all tickers
MAX_WORKERS     = 4
SLIPPAGE_PCT    = 0.0005       # 0.05% of fill price (each side)
COMMISSION      = 1.00         # $1.00 flat per side ($2 round-trip)

today   = datetime.now()
D_START = (today - timedelta(days=1100)).strftime("%Y-%m-%d")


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
    tickers = [t.replace('.', '-') for t in tickers]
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
# DATA FETCHING (parallel, returns raw bars only)
# ══════════════════════════════════════════════════════════════════════════════

def fetch_ticker(sym, max_retries=3):
    """
    Fetch daily + 15-min bars with retry + exponential back-off.
    Returns (sym, daily_df, fifteen_df) or (sym, None, None) on failure.
    Back-off: 2s -> 4s -> 8s between attempts to survive Yahoo rate limits.
    """
    for attempt in range(max_retries):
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
                return sym, None, None
            f['ATR'] = calc_atr(f, ATR_PERIOD)
            return sym, d, f

        except Exception:
            if attempt < max_retries - 1:
                time.sleep(2 ** (attempt + 1))   # 2s, 4s, 8s
    return sym, None, None


# ══════════════════════════════════════════════════════════════════════════════
# SIGNAL GENERATOR  — no state, just returns candidate signals for each bar
# ══════════════════════════════════════════════════════════════════════════════

def generate_signals(sym, daily_df, fifteen_df):
    """
    Returns a list of dicts sorted by timestamp — one per potential entry.
    Each dict: {ts, sym, type, signal, entry_px, sl, tp, atr}
    No equity / position-size computed here — that happens in the portfolio sim.
    """
    pivots = compute_daily_pivots(daily_df)
    f      = fifteen_df
    d_ts   = daily_df.index.values
    signals = []

    for i in range(2, len(f)):
        bar = f.iloc[i]
        ts  = f.index[i]
        px  = bar['Close']
        hi1 = f['High'].iat[i-1]
        lo1 = f['Low'].iat[i-1]
        px1 = f['Close'].iat[i-1]
        atr = bar['ATR']
        if pd.isna(atr) or atr == 0:
            continue

        ts_day = pd.Timestamp(ts.year, ts.month, ts.day)
        di_ = int(np.searchsorted(d_ts, ts_day.to_datetime64(), side='right')) - 1
        if di_ < 1 or di_ >= len(pivots):
            continue

        pP  = pivots['P'].iat[di_]
        pR1 = pivots['R1'].iat[di_]
        pS1 = pivots['S1'].iat[di_]
        if any(pd.isna(v) for v in [pP, pR1, pS1]):
            continue

        # LONG: S1 Bounce
        if lo1 <= pS1 and px > pS1:
            sl = px - atr * STOP_ATR_MULT
            tp = px + atr * STOP_ATR_MULT * RISK_REWARD
            if px - sl > 0.01:
                signals.append({'ts':ts, 'sym':sym, 'type':'LONG',
                                 'signal':'BounceS1', 'entry_px':px,
                                 'sl':sl, 'tp':tp, 'atr':atr, 'bar_idx':i})

        # LONG: Pivot Breakout
        elif px1 < pP and px > pP:
            sl = px - atr * STOP_ATR_MULT
            tp = px + atr * STOP_ATR_MULT * RISK_REWARD
            if px - sl > 0.01:
                signals.append({'ts':ts, 'sym':sym, 'type':'LONG',
                                 'signal':'BreakP_Long', 'entry_px':px,
                                 'sl':sl, 'tp':tp, 'atr':atr, 'bar_idx':i})

        # SHORT: R1 Rejection
        elif hi1 >= pR1 and px < pR1:
            sl = px + atr * STOP_ATR_MULT
            tp = px - atr * STOP_ATR_MULT * RISK_REWARD
            if sl - px > 0.01:
                signals.append({'ts':ts, 'sym':sym, 'type':'SHORT',
                                 'signal':'RejectR1', 'entry_px':px,
                                 'sl':sl, 'tp':tp, 'atr':atr, 'bar_idx':i})

        # SHORT: Pivot Breakdown
        elif px1 > pP and px < pP:
            sl = px + atr * STOP_ATR_MULT
            tp = px - atr * STOP_ATR_MULT * RISK_REWARD
            if sl - px > 0.01:
                signals.append({'ts':ts, 'sym':sym, 'type':'SHORT',
                                 'signal':'BreakP_Short', 'entry_px':px,
                                 'sl':sl, 'tp':tp, 'atr':atr, 'bar_idx':i})

    return signals


# ══════════════════════════════════════════════════════════════════════════════
# PORTFOLIO SIMULATOR
# ══════════════════════════════════════════════════════════════════════════════

def run_portfolio_simulation(ticker_data):
    """
    ticker_data: dict {sym: (daily_df, fifteen_df)}

    Simulates a SINGLE shared $100k portfolio across all tickers.
    Rules:
      - At most MAX_CONCURRENT trades open at any given timestamp.
      - Position size = (equity * BASE_RISK_PCT) / stop_distance at entry.
      - Equity updates in real-time: every exit updates the shared equity.
      - One trade per ticker at a time (no re-entry while position open).
      - Signals are processed in chronological order; earliest timestamp wins
        when multiple signals compete for the last slot.
    """
    EOD_TIME = dtime(15, 45)   # last 15-min bar of NYSE session

    # ── Step 1: generate signals ──────────────────────────────────────────
    print("[SIM] Generating signals for all tickers...")
    all_signals = []
    for sym, (daily_df, fifteen_df) in ticker_data.items():
        sigs = generate_signals(sym, daily_df, fifteen_df)
        all_signals.extend(sigs)

    random.shuffle(all_signals)
    all_signals.sort(key=lambda x: x['ts'])   # stable sort keeps random order within ts
    print(f"  ✓ {len(all_signals):,} raw candidate signals")

    # ── Step 2: build price maps + global tick timeline ───────────────────
    price_map = {sym: dfs[1] for sym, dfs in ticker_data.items()}

    # Build a sorted global bar-timestamp list (TICK-BASED EXITS: every bar checked)
    all_bar_ts_set = set()
    for f in price_map.values():
        all_bar_ts_set.update(f.index.tolist())
    global_timeline = sorted(all_bar_ts_set)

    # Index signal arrivals by their signal-bar timestamp
    # Entry will happen on the NEXT bar after the signal fires
    from collections import defaultdict
    signals_at = defaultdict(list)  # signal_ts -> [sig, ...]
    for sig in all_signals:
        signals_at[sig['ts']].append(sig)

    # Build per-ticker index maps for fast O(1) next-bar lookup
    ticker_bar_idx = {sym: {ts: i for i, ts in enumerate(f.index)}
                      for sym, f in price_map.items()}

    # Pending entries: bar_ts -> [sig, ...]  (queued to enter at that bar's open)
    pending_at = defaultdict(list)
    for sig in all_signals:
        sym = sig['sym']
        idx = sig.get('bar_idx')
        if idx is None:
            continue
        f = price_map[sym]
        if idx + 1 < len(f):
            next_bar_ts = f.index[idx + 1]
            pending_at[next_bar_ts].append(sig)
        # if no next bar (signal on very last bar) → skip

    # ── Step 3: portfolio state ───────────────────────────────────────────
    equity       = INITIAL_EQUITY
    eq_curve     = [(pd.Timestamp.min, equity)]
    open_trades  = {}    # sym → trade dict
    trade_log    = []
    open_count   = 0
    tickers_open = set()

    # ── Helpers ───────────────────────────────────────────────────────────
    def _apply_exit_slippage(px, trade_type, reason):
        """Add slippage on exit: adverse fill for SL/EOD, favorable capped for TP."""
        if reason in ('StopLoss', 'StopLoss_Gap', 'EOD'):
            # Worse fill on SL/EOD exits
            return px * (1 + SLIPPAGE_PCT) if trade_type == 'LONG' else px * (1 - SLIPPAGE_PCT)
        else:
            # TP: slippage reduces profit slightly
            return px * (1 - SLIPPAGE_PCT) if trade_type == 'LONG' else px * (1 + SLIPPAGE_PCT)

    def _close_trade(tr, exit_px_raw, exit_ts, reason, eq_after):
        """Apply exit slippage + commission, then record trade."""
        exit_px = _apply_exit_slippage(exit_px_raw, tr['type'], reason)
        pnl_gross = ((exit_px - tr['entry_px']) if tr['type'] == 'LONG'
                     else (tr['entry_px'] - exit_px)) * tr['shares']
        commission_exit  = COMMISSION
        pnl_net  = pnl_gross - commission_exit
        eq_final = eq_after + pnl_net
        tr['ExitPrice']   = round(float(exit_px), 4)
        tr['ExitTime']    = exit_ts
        tr['Slippage$']   = round(
            abs(exit_px - exit_px_raw) * tr['shares'] +
            abs(tr['entry_px'] - tr['entry_px_raw']) * tr['shares'], 4)
        tr['Commission$'] = round(2 * COMMISSION, 4)   # round-trip stored on exit
        tr['TotalPnL']    = round(pnl_net, 2)
        tr['RMultiple']   = round(pnl_net / tr['risk_amt'], 4) if tr['risk_amt'] else 0
        tr['EquityAfter'] = round(eq_final, 2)
        tr['ExitReason']  = reason
        return eq_final

    # ── Step 4: main tick-by-tick simulation ─────────────────────────────
    prev_bar_ts = None
    for bar_ts in global_timeline:

        # ── 4a: Check exits for ALL open trades at this bar ───────────────
        to_remove = []
        for sym, tr in list(open_trades.items()):
            f = price_map[sym]
            if bar_ts not in ticker_bar_idx[sym]:
                continue                          # ticker has no bar here
            if bar_ts <= tr['EntryTime']:
                continue                          # entry bar itself, not eligible

            bar  = f.loc[bar_ts]
            op   = float(bar['Open'])
            hi   = float(bar['High'])
            lo   = float(bar['Low'])
            cl   = float(bar['Close'])
            hit  = False
            exit_px_raw = None
            reason      = None

            if tr['type'] == 'LONG':
                if op <= tr['sl']:                # GAP through stop on open
                    exit_px_raw, reason = op, 'StopLoss_Gap'
                elif op >= tr['tp']:              # GAP through target on open
                    exit_px_raw, reason = op, 'TakeProfit_Gap'
                elif lo <= tr['sl']:
                    exit_px_raw, reason = tr['sl'], 'StopLoss'
                elif hi >= tr['tp']:
                    exit_px_raw, reason = tr['tp'], 'TakeProfit'
                elif bar_ts.time() >= EOD_TIME:
                    exit_px_raw, reason = cl, 'EOD'
            else:  # SHORT
                if op >= tr['sl']:
                    exit_px_raw, reason = op, 'StopLoss_Gap'
                elif op <= tr['tp']:
                    exit_px_raw, reason = op, 'TakeProfit_Gap'
                elif hi >= tr['sl']:
                    exit_px_raw, reason = tr['sl'], 'StopLoss'
                elif lo <= tr['tp']:
                    exit_px_raw, reason = tr['tp'], 'TakeProfit'
                elif bar_ts.time() >= EOD_TIME:
                    exit_px_raw, reason = cl, 'EOD'

            if exit_px_raw is not None:
                eq_before_exit = equity
                equity = _close_trade(tr, exit_px_raw, bar_ts, reason, equity)
                eq_curve.append((bar_ts, equity))
                trade_log.append(tr)
                to_remove.append(sym)
                open_count -= 1
                hit = True

        for sym in to_remove:
            del open_trades[sym]; tickers_open.discard(sym)

        # ── 4b: Process pending entries at this bar's open ────────────────
        if bar_ts in pending_at:
            # Randomise order to avoid alphabetical bias for same-bar entries
            pending = pending_at[bar_ts][:]
            random.shuffle(pending)
            for sig in pending:
                sym = sig['sym']
                if sym in tickers_open:
                    continue
                if open_count >= MAX_CONCURRENT:
                    break                         # stop trying once slots full

                f = price_map[sym]
                if bar_ts not in ticker_bar_idx[sym]:
                    continue
                bar = f.loc[bar_ts]
                entry_px_raw = float(bar['Open'])

                # Apply entry slippage (adverse direction)
                entry_px = (entry_px_raw * (1 + SLIPPAGE_PCT) if sig['type'] == 'LONG'
                            else entry_px_raw * (1 - SLIPPAGE_PCT))

                # Keep stop/target at same absolute PRICE LEVELS from signal,
                # recalculate stop_dist from actual slipped fill
                sl        = sig['sl']
                tp        = sig['tp']
                stop_dist = abs(entry_px - sl)
                if stop_dist < 0.01:
                    continue

                risk_amt = equity * BASE_RISK_PCT
                # Deduct entry commission from equity immediately
                equity  -= COMMISSION
                shares   = risk_amt / stop_dist

                if shares <= 0:
                    equity += COMMISSION   # refund if trade skipped
                    continue

                tr = {
                    'Ticker'        : sym,
                    'Type'          : sig['type'],
                    'Signal'        : sig['signal'],
                    'EntryTime'     : bar_ts,
                    'EntryPrice'    : round(entry_px, 4),
                    'StopLoss'      : round(sl, 4),
                    'Target'        : round(tp, 4),
                    'shares'        : shares,
                    'Shares'        : round(shares, 2),
                    'risk_amt'      : risk_amt,
                    'RiskAmt'       : round(risk_amt, 2),
                    'type'          : sig['type'],
                    'entry_px'      : entry_px,
                    'entry_px_raw'  : entry_px_raw,
                    'sl'            : sl,
                    'tp'            : tp,
                    'Slippage$'     : 0,
                    'Commission$'   : 0,
                    'ExitPrice'     : None,
                    'ExitTime'      : None,
                    'TotalPnL'      : None,
                    'RMultiple'     : None,
                    'EquityBefore'  : round(equity + COMMISSION, 2),  # before entry commission
                    'EquityAfter'   : round(equity, 2),
                    'ExitReason'    : 'Open',
                }
                open_trades[sym] = tr
                tickers_open.add(sym)
                open_count += 1

        prev_bar_ts = bar_ts

    # ── Step 5: force-close any trades still open at final bar ────────────
    for sym, tr in list(open_trades.items()):
        f = price_map[sym]
        lp          = float(f['Close'].iat[-1])
        last_bar_ts = f.index[-1]
        equity = _close_trade(tr, lp, last_bar_ts, 'EOD', equity)
        eq_curve.append((last_bar_ts, equity))
        trade_log.append(tr)

    print(f"  ✓ {len(trade_log):,} trades executed | Final equity: ${equity:,.2f}")
    trades_df = pd.DataFrame(trade_log)
    return trades_df, eq_curve, equity


# ══════════════════════════════════════════════════════════════════════════════
# METRICS
# ══════════════════════════════════════════════════════════════════════════════

def compute_max_drawdown(eq_curve):
    """Returns (max_drawdown_$, max_drawdown_pct) from equity curve list of (ts, eq)."""
    equities = np.array([e for _, e in eq_curve])
    peak = equities[0]; max_dd = 0.0
    for eq in equities:
        if eq > peak:
            peak = eq
        dd = peak - eq
        if dd > max_dd:
            max_dd = dd
    return max_dd


def portfolio_metrics(df, eq_curve, initial_equity=INITIAL_EQUITY):
    wins = df[df['TotalPnL'] > 0]
    loss = df[df['TotalPnL'] <= 0]
    r    = df['RMultiple'].values
    gp   = wins['TotalPnL'].sum()
    gl   = abs(loss['TotalPnL'].sum())
    pf   = gp / gl if gl else np.inf
    pnl  = df['TotalPnL'].values
    pnl_mean = pnl.mean(); pnl_std = pnl.std(ddof=1) if len(pnl) > 1 else 1e-9
    sh   = (pnl_mean / (pnl_std + 1e-9)) * np.sqrt(252) if len(pnl) > 1 else 0
    net_pnl = df['TotalPnL'].sum()
    max_dd  = compute_max_drawdown(eq_curve)
    avg_r   = r.mean() if len(r) else 0
    avg_risk = df['RiskAmt'].mean()  # average risk $ per trade
    max_dd_r = max_dd / avg_risk if avg_risk else 0
    net_pnl_r = net_pnl / avg_risk if avg_risk else 0

    return {
        'Total Trades'          : len(df),
        'Unique Tickers'        : int(df['Ticker'].nunique()),
        'LONG Trades'           : int((df['Type'] == 'LONG').sum()),
        'SHORT Trades'          : int((df['Type'] == 'SHORT').sum()),
        'Winning Trades'        : len(wins),
        'Losing Trades'         : len(loss),
        'Win Rate %'            : round(len(wins) / len(df) * 100, 2),
        'Expectancy (R)'        : round(float(avg_r), 4),
        'Total R'               : round(float(r.sum()), 4),
        'Std Dev R'             : round(float(r.std(ddof=1)), 4) if len(r) > 1 else 0,
        'Best Trade R'          : round(float(r.max()), 4),
        'Worst Trade R'         : round(float(r.min()), 4),
        'Gross Profit $'        : round(gp, 2),
        'Gross Loss $'          : round(-gl, 2),
        'Net P&L $'             : round(net_pnl, 2),
        'Profit Factor'         : round(pf, 4),
        'Avg Winner $'          : round(wins['TotalPnL'].mean(), 2) if len(wins) else 0,
        'Avg Loser $'           : round(loss['TotalPnL'].mean(), 2) if len(loss) else 0,
        'Sharpe Ratio'          : round(float(sh), 4),
        'Max Drawdown $'        : round(max_dd, 2),
        'Max Drawdown (R)'      : round(max_dd_r, 4),
        'Net P&L (R)'           : round(net_pnl_r, 4),
    }


def per_ticker_metrics(df):
    rows = []
    for sym, grp in df.groupby('Ticker'):
        w = grp[grp['TotalPnL'] > 0]; l = grp[grp['TotalPnL'] <= 0]
        r = grp['RMultiple'].values
        gp = w['TotalPnL'].sum(); gl = abs(l['TotalPnL'].sum())
        rows.append({'Ticker':sym, 'Trades':len(grp),
                     'Win Rate %':round(len(w)/len(grp)*100, 1),
                     'Expectancy R':round(r.mean(), 4), 'Total R':round(r.sum(), 4),
                     'Net P&L $':round(grp['TotalPnL'].sum(), 2),
                     'Profit Factor':round(gp/gl, 3) if gl else 999,
                     'Best Trade R':round(r.max(), 4)})
    return pd.DataFrame(rows).sort_values('Expectancy R', ascending=False)


def print_metrics(m):
    print(f"\n{'═'*58}")
    print(f"  S&P 500 — TRADITIONAL PIVOT POINTS — PORTFOLIO SIM")
    print(f"  Shared $100k | Max {MAX_CONCURRENT} concurrent trades")
    print(f"{'═'*58}")
    for k, v in m.items():
        print(f"  {k:<26}: {v}")
    print(f"{'═'*58}\n")


# ══════════════════════════════════════════════════════════════════════════════
# CHARTS (7 panels)
# ══════════════════════════════════════════════════════════════════════════════

def plot_all(master_df, metrics, ticker_df, eq_curve):
    fig = plt.figure(figsize=(20, 16), facecolor='#0d1117')
    fig.suptitle(
        f'S&P 500  |  Traditional Pivot Points  |  15-Min  |  '
        f'Shared $100k Portfolio  |  Max {MAX_CONCURRENT} Concurrent Trades',
        color='white', fontsize=12, fontweight='bold', y=0.99)

    gs = gridspec.GridSpec(4, 3, figure=fig,
                           hspace=0.58, wspace=0.38,
                           left=0.06, right=0.97, top=0.95, bottom=0.05)

    def style(ax, title):
        ax.set_facecolor('#161b22')
        ax.set_title(title, color='white', fontsize=10, pad=6)
        ax.tick_params(colors='#8b949e')
        for sp in ax.spines.values(): sp.set_color('#30363d')
        ax.grid(alpha=0.12, color='#8b949e')

    # 1. Portfolio equity curve (full width)
    ax0 = fig.add_subplot(gs[0, :])
    style(ax0, 'Portfolio Equity Curve — Shared $100k | Max 10 Concurrent Trades')
    eq_ts  = [ts for ts, _ in eq_curve if ts != pd.Timestamp.min]
    eq_val = [eq for ts, eq in eq_curve if ts != pd.Timestamp.min]
    if eq_ts:
        ax0.plot(eq_ts, eq_val, color='#58a6ff', lw=1.2, alpha=0.9)
        ax0.fill_between(eq_ts, 100_000, eq_val,
                         where=[v >= 100_000 for v in eq_val],
                         color='#3fb950', alpha=0.15)
        ax0.fill_between(eq_ts, 100_000, eq_val,
                         where=[v < 100_000 for v in eq_val],
                         color='#da3633', alpha=0.15)
        ax0.axhline(100_000, color='white', lw=0.8, ls='--', alpha=0.4, label='Start')
        final = eq_val[-1] if eq_val else 100_000
        ax0.axhline(final, color='#f0e040', lw=0.8, ls=':', alpha=0.6,
                    label=f'Final ${final:,.0f}')
    ax0.set_ylabel('Equity $', color='#8b949e')
    ax0.yaxis.set_major_formatter(plt.FuncFormatter(lambda x, _: f'${x:,.0f}'))
    ax0.legend(facecolor='#161b22', labelcolor='white', fontsize=8)

    # 2. R-Multiple distribution
    ax1 = fig.add_subplot(gs[1, :])
    style(ax1, f'R-Multiple Distribution  |  {len(master_df):,} Trades  |  '
               f'Expectancy: {metrics["Expectancy (R)"]:.4f}R  |  '
               f'Win Rate: {metrics["Win Rate %"]}%  |  '
               f'Profit Factor: {metrics["Profit Factor"]}')
    rv   = master_df['RMultiple'].values
    bins = np.linspace(-1.2, 2.2, 50)
    ax1.hist(rv[rv > 0],  bins=bins, color='#3fb950', alpha=0.75,
             label=f'Winners ({(rv>0).sum():,})')
    ax1.hist(rv[rv <= 0], bins=bins, color='#da3633', alpha=0.75,
             label=f'Losers ({(rv<=0).sum():,})')
    ax1.axvline(0,          color='white',   lw=1,   alpha=0.5)
    ax1.axvline(rv.mean(),  color='#f0e040', lw=2,   ls='--',
                label=f'Mean={rv.mean():.4f}R')
    ax1.set_xlabel('R-Multiple', color='#8b949e')
    ax1.set_ylabel('Frequency',  color='#8b949e')
    ax1.legend(facecolor='#161b22', labelcolor='white', fontsize=9)

    # 3. Signal breakdown
    ax2 = fig.add_subplot(gs[2, 0])
    style(ax2, 'Signal Breakdown')
    sc = master_df['Signal'].value_counts()
    ax2.barh(sc.index, sc.values,
             color=['#58a6ff','#3fb950','#f0883e','#da3633'][:len(sc)], alpha=0.85)
    ax2.set_xlabel('# Trades', color='#8b949e')
    for i, v in enumerate(sc.values):
        ax2.text(v + 5, i, f'{v:,}', va='center', color='white', fontsize=8)

    # 4. Exit reasons
    ax3 = fig.add_subplot(gs[2, 1])
    style(ax3, 'Exit Reasons')
    ec   = master_df['ExitReason'].value_counts()
    ec_c = {'StopLoss':'#da3633', 'TakeProfit':'#3fb950', 'EOD':'#8b949e'}
    ax3.bar(ec.index, ec.values,
            color=[ec_c.get(x, '#58a6ff') for x in ec.index], alpha=0.85)
    ax3.set_ylabel('# Trades', color='#8b949e')
    for i, (x, v) in enumerate(zip(ec.index, ec.values)):
        ax3.text(i, v + 5, f'{v:,}', ha='center', color='white', fontsize=9)

    # 5. Top 20 tickers by expectancy
    ax4 = fig.add_subplot(gs[2, 2])
    style(ax4, 'Top 20 Tickers (Expectancy R)')
    top20 = ticker_df.head(20)
    c4 = ['#3fb950' if e > 0 else '#da3633' for e in top20['Expectancy R']]
    ax4.barh(top20['Ticker'][::-1], top20['Expectancy R'][::-1],
             color=c4[::-1], alpha=0.85)
    ax4.axvline(0, color='white', lw=0.8, alpha=0.5)
    ax4.set_xlabel('Expectancy (R)', color='#8b949e')

    # 6. Long vs Short R-distribution
    ax5 = fig.add_subplot(gs[3, 0])
    style(ax5, 'Long vs Short R-Distribution')
    ln = master_df[master_df['Type'] == 'LONG']['RMultiple'].values
    sh = master_df[master_df['Type'] == 'SHORT']['RMultiple'].values
    b2 = np.linspace(-1.2, 2.2, 40)
    if len(ln): ax5.hist(ln, bins=b2, color='#3fb950', alpha=0.6,
                         label=f'LONG ({len(ln):,})  E={ln.mean():.3f}R')
    if len(sh): ax5.hist(sh, bins=b2, color='#da3633', alpha=0.6,
                         label=f'SHORT ({len(sh):,})  E={sh.mean():.3f}R')
    ax5.set_xlabel('R-Multiple', color='#8b949e')
    ax5.legend(facecolor='#161b22', labelcolor='white', fontsize=8)

    # 7. Top 30 tickers net P&L
    ax6 = fig.add_subplot(gs[3, 1])
    style(ax6, 'Net P&L — Top 30 Tickers')
    t30 = ticker_df.nlargest(30, 'Net P&L $')
    c6  = ['#3fb950' if v > 0 else '#da3633' for v in t30['Net P&L $']]
    ax6.bar(range(len(t30)), t30['Net P&L $'].values, color=c6, alpha=0.85)
    ax6.set_xticks(range(len(t30)))
    ax6.set_xticklabels(t30['Ticker'].values, rotation=90, fontsize=6, color='#8b949e')
    ax6.set_ylabel('Net P&L $', color='#8b949e')
    ax6.yaxis.set_major_formatter(plt.FuncFormatter(lambda x, _: f'${x:,.0f}'))

    # 8. Win rate distribution
    ax7 = fig.add_subplot(gs[3, 2])
    style(ax7, 'Win Rate Distribution (per Ticker)')
    wr = ticker_df['Win Rate %'].values
    ax7.hist(wr, bins=30, color='#58a6ff', alpha=0.85, edgecolor='#30363d')
    ax7.axvline(wr.mean(), color='#f0e040', lw=1.5, ls='--',
                label=f'Mean={wr.mean():.1f}%')
    ax7.axvline(50, color='white', lw=1, ls=':', alpha=0.5, label='50% line')
    ax7.set_xlabel('Win Rate %', color='#8b949e')
    ax7.set_ylabel('# Tickers',  color='#8b949e')
    ax7.legend(facecolor='#161b22', labelcolor='white', fontsize=8)

    fig.savefig('outputppportfolio8/strategy_performance.png', dpi=150,
                bbox_inches='tight', facecolor='#0d1117')
    plt.close(fig)
    print("  ✓ Chart → outputppportfolio8/strategy_performance.png")

# ══════════════════════════════════════════════════════════════════════════════
# EXCEL EXPORT
# ══════════════════════════════════════════════════════════════════════════════

def export_excel(master_df, metrics, ticker_df):
    path = "outputppportfolio8/pivot_portfolio_journal.xlsx"
    wb   = openpyxl.Workbook()

    # Style constants
    HDR_FILL  = PatternFill("solid", fgColor="1F4E79")
    HDR_FONT  = Font(bold=True, color="FFFFFF", size=11, name="Calibri")
    WIN_FILL  = PatternFill("solid", fgColor="E2EFDA")
    LOSS_FILL = PatternFill("solid", fgColor="FADADD")
    SEC_FILL  = PatternFill("solid", fgColor="2F5496")
    SEC_FONT  = Font(bold=True, size=11, color="FFFFFF", name="Calibri")
    LBL_FONT  = Font(bold=True, name="Calibri", size=11)
    VAL_FONT  = Font(name="Calibri", size=11)
    CENTER    = Alignment(horizontal='center', vertical='center')
    LEFT      = Alignment(horizontal='left',   vertical='center', indent=1)
    BORDER    = Border(left=Side(style='thin'),  right=Side(style='thin'),
                       top=Side(style='thin'),   bottom=Side(style='thin'))

    def banner(ws, text, end_col="O"):
        ws.merge_cells(f"A1:{end_col}1")
        c = ws["A1"]
        c.value = text
        c.font  = Font(bold=True, size=13, color="FFFFFF", name="Calibri")
        c.fill  = HDR_FILL
        c.alignment = CENTER
        ws.row_dimensions[1].height = 28
        ws.sheet_view.showGridLines = False

    def add_headers(ws, hdrs, row=2):
        for j, h in enumerate(hdrs, 1):
            c = ws.cell(row, j, h)
            c.fill = HDR_FILL; c.font = HDR_FONT
            c.alignment = CENTER; c.border = BORDER
        ws.row_dimensions[row].height = 20

    # ── Sheet 1: Trade Journal ─────────────────────────────────────────────
    ws1 = wb.active; ws1.title = "Trade Journal"
    banner(ws1, f"S&P 500 — Pivot Points Portfolio v8  |  Shared $100k  |  "
                f"Max {MAX_CONCURRENT} Concurrent  |  Slip={SLIPPAGE_PCT*100:.2f}%  |  Comm=${COMMISSION:.0f}/side  |  {len(master_df):,} Trades")
    hdrs = ['#','Ticker','Type','Signal','Entry Time','Entry $','Stop $',
            'Target $','Shares','Risk $','Slip $','Comm $','Exit $','Exit Time',
            'P&L $','R-Multiple','Equity Before','Equity After','Exit Reason']
    add_headers(ws1, hdrs)
    col_map = ['Ticker','Type','Signal','EntryTime','EntryPrice','StopLoss',
               'Target','Shares','RiskAmt','Slippage$','Commission$',
               'ExitPrice','ExitTime',
               'TotalPnL','RMultiple','EquityBefore','EquityAfter','ExitReason']
    num_fmts = {'EntryPrice':'$#,##0.00', 'StopLoss':'$#,##0.00',
                'Target':'$#,##0.00', 'ExitPrice':'$#,##0.00',
                'Shares':'#,##0.00', 'RiskAmt':'$#,##0.00',
                'Slippage$':'$#,##0.00', 'Commission$':'$#,##0.00',
                'TotalPnL':'$#,##0.00', 'RMultiple':'0.0000',
                'EquityBefore':'$#,##0.00', 'EquityAfter':'$#,##0.00'}

    for rn, (_, row) in enumerate(master_df.iterrows(), 3):
        pnl_val = row.get('TotalPnL', 0) or 0
        fill = WIN_FILL if pnl_val > 0 else LOSS_FILL
        ws1.cell(rn, 1, rn - 2).fill = fill
        ws1.cell(rn, 1).alignment = CENTER
        ws1.cell(rn, 1).border = BORDER
        for j, col in enumerate(col_map, 2):
            val = row.get(col, '')
            if isinstance(val, float) and pd.isna(val): val = ''
            c = ws1.cell(rn, j, value=val)
            c.fill = fill; c.alignment = CENTER; c.border = BORDER
            c.font = VAL_FONT
            if col in num_fmts:
                c.number_format = num_fmts[col]

    for i, w in enumerate([5,8,7,14,20,20,12,12,10,10,11,11,12,20,12,12,14,14,14], 1):
        ws1.column_dimensions[get_column_letter(i)].width = w
    ws1.freeze_panes = 'A3'

    # ── Sheet 2: Portfolio Metrics ─────────────────────────────────────────
    ws2 = wb.create_sheet("Portfolio Metrics")
    banner(ws2, "Portfolio Metrics — Shared $100k | Van K. Tharp Framework", "D")
    ws2.sheet_view.showGridLines = False

    # Section groupings for metrics
    sections = {
        "TRADE COUNT": ["Total Trades","Unique Tickers","LONG Trades","SHORT Trades",
                        "Winning Trades","Losing Trades"],
        "R-MULTIPLE ANALYSIS": ["Win Rate %","Expectancy (R)","Total R","Std Dev R",
                                 "Best Trade R","Worst Trade R","Net P&L (R)","Max Drawdown (R)"],
        "P&L ANALYSIS": ["Gross Profit $","Gross Loss $","Net P&L $",
                          "Avg Winner $","Avg Loser $","Profit Factor"],
        "RISK METRICS": ["Sharpe Ratio","Max Drawdown $"],
    }

    row = 2
    for sec_name, keys in sections.items():
        # Section header
        ws2.merge_cells(f"B{row}:D{row}")
        c = ws2.cell(row, 2, sec_name)
        c.fill = SEC_FILL; c.font = SEC_FONT; c.alignment = CENTER
        ws2.row_dimensions[row].height = 20
        row += 1
        for k in keys:
            v = metrics.get(k, 'N/A')
            ck = ws2.cell(row, 2, k)
            ck.font = LBL_FONT; ck.border = BORDER; ck.alignment = LEFT
            cv = ws2.cell(row, 3, v)
            cv.font = VAL_FONT; cv.border = BORDER; cv.alignment = CENTER
            if isinstance(v, (int, float)) and not isinstance(v, bool):
                if '$' in k:
                    cv.number_format = '$#,##0.00'
                elif '%' in k:
                    cv.number_format = '0.00"%"' if isinstance(v, float) else '0'
                elif 'R)' in k or '(R' in k or k in ('Total R','Std Dev R','Best Trade R',
                                                         'Worst Trade R','Expectancy (R)'):
                    cv.number_format = '0.0000'
                else:
                    cv.number_format = '#,##0.00'
            if k in ('Win Rate %','Expectancy (R)','Profit Factor','Net P&L $',
                     'Sharpe Ratio','Net P&L (R)'):
                cv.fill = WIN_FILL if (isinstance(v, (int,float)) and v >= 0) else LOSS_FILL
            if k in ('Max Drawdown $','Max Drawdown (R)','Gross Loss $','Worst Trade R'):
                cv.fill = LOSS_FILL
            row += 1
        row += 1  # spacing between sections

    ws2.column_dimensions['A'].width = 3
    ws2.column_dimensions['B'].width = 28
    ws2.column_dimensions['C'].width = 20
    ws2.column_dimensions['D'].width = 5

    # ── Sheet 3: Per-Ticker Leaderboard ───────────────────────────────────
    ws3 = wb.create_sheet("Per-Ticker Leaderboard")
    banner(ws3, "Per-Ticker Leaderboard — Sorted by Expectancy R", "I")
    t_hdrs = ['Ticker','Trades','Win Rate %','Expectancy R',
              'Total R','Net P&L $','Profit Factor','Best Trade R']
    add_headers(ws3, t_hdrs)
    for rn, (_, row) in enumerate(ticker_df.iterrows(), 3):
        fill = WIN_FILL if row['Expectancy R'] > 0 else LOSS_FILL
        for j, col in enumerate(t_hdrs, 1):
            val = row.get(col, '')
            c = ws3.cell(rn, j, val)
            c.fill = fill; c.alignment = CENTER; c.border = BORDER; c.font = VAL_FONT
            if col == 'Net P&L $': c.number_format = '$#,##0.00'
            elif col != 'Ticker': c.number_format = '#,##0.00'
    for i, w in enumerate([10,9,13,15,13,15,15,15], 1):
        ws3.column_dimensions[get_column_letter(i)].width = w
    ws3.freeze_panes = 'A3'

    # ── Sheet 4: Strategy Checklist ───────────────────────────────────────
    ws4 = wb.create_sheet("Strategy Checklist")
    banner(ws4, "TRADITIONAL PIVOT POINTS — Strategy Checklist v8.0", "E")
    ws4.sheet_view.showGridLines = False

    checklist = [
        ("PORTFOLIO ARCHITECTURE", [
            f"  Portfolio Capital     : $100,000 (shared across all trades)",
            f"  Max Concurrent Trades : {MAX_CONCURRENT} (enforced globally)",
            f"  Risk per Trade        : {BASE_RISK_PCT*100:.1f}% of current portfolio equity",
            "  Position Size         : Risk $ ÷ Stop Distance (shares)",
            "  One trade per ticker at any given time",
            f"  Slippage              : {SLIPPAGE_PCT*100:.2f}% of fill price (each side)",
            f"  Commission            : ${COMMISSION:.2f} flat per side (${2*COMMISSION:.2f} round-trip)",
        ]),
        ("PIVOT LEVEL FORMULAS (Traditional, Daily resolution)", [
            "  P  = (prev_High + prev_Low + prev_Close) / 3",
            "  R1 = P×2 − prev_Low              S1 = P×2 − prev_High",
            "  R2 = P + (prev_High − prev_Low)  S2 = P − (prev_High − prev_Low)",
            "  R3 = P×2 + (prev_High − 2×prev_Low)",
        ]),
        ("LONG ENTRY SIGNALS (15-min bar)", [
            "  ☐ BounceS1    : prior 15-min bar Low ≤ S1  AND  current Close > S1",
            "  ☐ BreakP_Long : prior 15-min Close < P     AND  current Close > P",
        ]),
        ("SHORT ENTRY SIGNALS (15-min bar)", [
            "  ☐ RejectR1     : prior 15-min bar High ≥ R1  AND  current Close < R1",
            "  ☐ BreakP_Short : prior 15-min Close > P      AND  current Close < P",
        ]),
        ("EXIT RULES", [
            f"  ☐ Entry         : Next bar OPEN after signal fires (+ slippage)",
            f"  ☐ Stop Loss     : Original signal ATR-level; gap-fills at bar open",
            f"  ☐ Take Profit   : Original signal ATR-level; gap-fills at bar open",
            f"  ☐ Tick Exits    : Every 15-min bar checked for SL/TP/EOD",
            "  ☐ EOD close     : 15:45 force-exit — no overnight holds",
            "  ☐ Exit reasons  : StopLoss | TakeProfit | StopLoss_Gap | TakeProfit_Gap | EOD",
        ]),
    ]

    row = 3
    for sec, items in checklist:
        ws4.merge_cells(f"B{row}:E{row}")
        ws4[f"B{row}"] = sec
        ws4[f"B{row}"].font = SEC_FONT
        ws4[f"B{row}"].fill = SEC_FILL
        ws4[f"B{row}"].alignment = LEFT
        ws4.row_dimensions[row].height = 20
        row += 1
        for item in items:
            ws4.merge_cells(f"B{row}:E{row}")
            ws4[f"B{row}"] = item
            ws4[f"B{row}"].font = Font(size=10, name="Calibri")
            ws4[f"B{row}"].alignment = LEFT
            ws4.row_dimensions[row].height = 16
            row += 1
        row += 1

    ws4.column_dimensions['A'].width = 3
    ws4.column_dimensions['B'].width = 55
    ws4.column_dimensions['C'].width = 5

    # ── Sheet 5: Drawdown Risk Scenarios ─────────────────────────────────
    ws5 = wb.create_sheet("Drawdown Scenarios")
    ws5.sheet_view.showGridLines = False
    banner(ws5, "Drawdown Risk Scenario Analysis — $100,000 Portfolio", "N")

    SCENARIO_RISKS  = [0.005, 0.01, 0.02, 0.03, 0.05, 0.10, 0.25, 0.50, 1.00]
    SCENARIO_LABELS = ["0.5%", "1%", "2%", "3%", "5%", "10%", "25%", "50%", "100%"]
    SCEN_COLORS     = ["2ECC71","27AE60","F1C40F","E67E22","E74C3C",
                       "C0392B","8E44AD","6C3483","9B59B6"]

    r_vals = master_df['RMultiple'].dropna().values

    def _sim_scenario(risk_pct):
        eq, peak = INITIAL_EQUITY, INITIAL_EQUITY
        eq_curve_s, dd_curve_s, pnl_s = [eq], [0.0], []
        for r in r_vals:
            ra   = eq * risk_pct
            pnl  = ra * r
            eq  += pnl
            pnl_s.append(pnl)
            if eq > peak: peak = eq
            dd_curve_s.append((peak - eq) / peak * 100)
            eq_curve_s.append(eq)
        pnl_arr  = np.array(pnl_s)
        avg_risk = np.mean([INITIAL_EQUITY * risk_pct] * len(r_vals))
        max_dd_p = max(dd_curve_s)
        max_dd_d = max_dd_p / 100 * np.array(eq_curve_s).max()
        net_pnl  = eq - INITIAL_EQUITY
        sharpe   = (pnl_arr.mean()/(pnl_arr.std(ddof=1)+1e-9))*np.sqrt(252) if len(pnl_arr)>1 else 0
        return {
            'eq': eq_curve_s, 'dd': dd_curve_s,
            'final': eq, 'net_pnl': net_pnl,
            'net_pct': net_pnl/INITIAL_EQUITY*100,
            'max_dd_pct': max_dd_p, 'max_dd_d': max_dd_d,
            'max_dd_r': max_dd_d / avg_risk if avg_risk else 0,
            'net_r': net_pnl / avg_risk if avg_risk else 0,
            'sharpe': sharpe,
        }

    scen = {lbl: _sim_scenario(rp) for lbl, rp in zip(SCENARIO_LABELS, SCENARIO_RISKS)}

    # ── Summary table ────────────────────────────────────────────────────
    SUM_HDRS = ["Risk %","Final Equity","Net P&L $","Net P&L %",
                "Max DD $","Max DD % (peak)","Max DD (R)","Net P&L (R)","Sharpe","Outcome"]
    row = 3
    ws5.merge_cells(f"B{row}:K{row}")
    c = ws5.cell(row, 2, "Scenario Summary"); c.fill = SEC_FILL; c.font = SEC_FONT
    c.alignment = CENTER; ws5.row_dimensions[row].height = 20; row += 1
    for j, h in enumerate(SUM_HDRS, 2):
        c = ws5.cell(row, j, h); c.fill = HDR_FILL; c.font = HDR_FONT
        c.alignment = CENTER; c.border = BORDER
    ws5.row_dimensions[row].height = 20; row += 1

    for lbl, col_hex in zip(SCENARIO_LABELS, SCEN_COLORS):
        s = scen[lbl]
        fin = s['final']
        outcome = "RUINED" if fin < 1000 else ("⚠️ EXTREME" if s['max_dd_pct']>90 else
                  ("⚠️ HIGH" if s['max_dd_pct']>60 else "✅ VIABLE"))
        rfill = LOSS_FILL if fin < 1000 else (PatternFill("solid", fgColor="FFF2CC")
                if s['max_dd_pct'] > 60 else WIN_FILL)
        vals = [lbl, f"${fin:,.0f}", f"${s['net_pnl']:,.0f}", f"{s['net_pct']:.1f}%",
                f"${s['max_dd_d']:,.0f}", f"{s['max_dd_pct']:.1f}%",
                f"{s['max_dd_r']:.1f}R", f"{s['net_r']:.1f}R",
                f"{s['sharpe']:.3f}", outcome]
        for j, val in enumerate(vals, 2):
            c = ws5.cell(row, j, val); c.fill = rfill
            c.font = Font(name="Calibri", size=10,
                          bold=(outcome in ["RUINED","✅ VIABLE","⚠️ EXTREME","⚠️ HIGH"]),
                          color="FFFFFF" if outcome == "RUINED" else "000000")
            c.alignment = CENTER; c.border = BORDER
        row += 1
    row += 2

    # ── Equity curve data table ───────────────────────────────────────────
    ws5.merge_cells(f"B{row}:K{row}")
    c = ws5.cell(row, 2, "Equity Curve by Risk Level"); c.fill = SEC_FILL
    c.font = SEC_FONT; c.alignment = CENTER; ws5.row_dimensions[row].height = 20; row += 1
    ws5.cell(row, 2, "Trade #").fill = HDR_FILL; ws5.cell(row, 2).font = HDR_FONT
    ws5.cell(row, 2).alignment = CENTER
    for j, (lbl, col_hex) in enumerate(zip(SCENARIO_LABELS, SCEN_COLORS), 3):
        c = ws5.cell(row, j, lbl)
        c.fill = PatternFill("solid", fgColor=col_hex)
        c.font = Font(bold=True, color="FFFFFF" if j>4 else "000000", size=10, name="Calibri")
        c.alignment = CENTER; c.border = BORDER
    ws5.row_dimensions[row].height = 20
    eq_hdr_row = row; row += 1
    n_pts  = len(r_vals)
    step   = max(1, n_pts // 500)
    eq_rows = 0
    for i in range(0, n_pts+1, step):
        ws5.cell(row, 2, i).number_format = "#,##0"; ws5.cell(row,2).alignment = CENTER
        for j, lbl in enumerate(SCENARIO_LABELS, 3):
            eq_list = scen[lbl]['eq']
            val = eq_list[i] if i < len(eq_list) else eq_list[-1]
            c = ws5.cell(row, j, round(val, 2)); c.number_format = '$#,##0'
            c.alignment = CENTER
        row += 1; eq_rows += 1
    row += 2

    # ── Drawdown data table ───────────────────────────────────────────────
    ws5.merge_cells(f"B{row}:K{row}")
    c = ws5.cell(row, 2, "Drawdown from Peak (%) by Risk Level"); c.fill = SEC_FILL
    c.font = SEC_FONT; c.alignment = CENTER; ws5.row_dimensions[row].height = 20; row += 1
    ws5.cell(row, 2, "Trade #").fill = HDR_FILL; ws5.cell(row, 2).font = HDR_FONT
    ws5.cell(row, 2).alignment = CENTER
    for j, (lbl, col_hex) in enumerate(zip(SCENARIO_LABELS, SCEN_COLORS), 3):
        c = ws5.cell(row, j, lbl)
        c.fill = PatternFill("solid", fgColor=col_hex)
        c.font = Font(bold=True, color="FFFFFF" if j>4 else "000000", size=10, name="Calibri")
        c.alignment = CENTER; c.border = BORDER
    ws5.row_dimensions[row].height = 20
    dd_hdr_row = row; row += 1
    dd_rows = 0
    for i in range(0, n_pts+1, step):
        ws5.cell(row, 2, i).number_format = "#,##0"; ws5.cell(row,2).alignment = CENTER
        for j, lbl in enumerate(SCENARIO_LABELS, 3):
            dd_list = scen[lbl]['dd']
            val = dd_list[i] if i < len(dd_list) else dd_list[-1]
            c = ws5.cell(row, j, round(-val, 4)); c.number_format = '0.00"%"'
            c.alignment = CENTER
            if val > 50: c.fill = PatternFill("solid", fgColor="FADADD")
        row += 1; dd_rows += 1

    # ── Embed charts ─────────────────────────────────────────────────────
    from openpyxl.chart import LineChart, Reference as ChartRef
    chart_eq2 = LineChart()
    chart_eq2.title = "Portfolio Equity Curve — Risk Scenarios"
    chart_eq2.style = 10; chart_eq2.height = 14; chart_eq2.width = 28
    chart_eq2.y_axis.title = "Equity ($)"; chart_eq2.x_axis.title = "Trade #"
    chart_eq2.add_data(
        ChartRef(ws5, min_col=3, max_col=11,
                 min_row=eq_hdr_row, max_row=eq_hdr_row+eq_rows),
        titles_from_data=True)
    chart_dd2 = LineChart()
    chart_dd2.title = "Drawdown from Peak (%) — Risk Scenarios"
    chart_dd2.style = 10; chart_dd2.height = 14; chart_dd2.width = 28
    chart_dd2.y_axis.title = "Drawdown (%)"; chart_dd2.x_axis.title = "Trade #"
    chart_dd2.add_data(
        ChartRef(ws5, min_col=3, max_col=11,
                 min_row=dd_hdr_row, max_row=dd_hdr_row+dd_rows),
        titles_from_data=True)
    ws5.add_chart(chart_eq2, "M3")
    ws5.add_chart(chart_dd2, "M45")

    for i, w in enumerate([3,10,13,13,13,13,13,13,13,13,13], 1):
        ws5.column_dimensions[get_column_letter(i)].width = w

    wb.save(path)
    print(f"  ✓ Excel → {path}")


# ══════════════════════════════════════════════════════════════════════════════
# MAIN
# ══════════════════════════════════════════════════════════════════════════════

if __name__ == "__main__":
    print("=" * 68)
    print("  S&P 500  |  TRADITIONAL PIVOT POINTS  |  PORTFOLIO SIM  |  v8.0")
    print(f"  Portfolio: ${INITIAL_EQUITY:,}  |  Risk/Trade: {BASE_RISK_PCT*100:.1f}%  |  "
          f"Max Concurrent: {MAX_CONCURRENT}")
    print("=" * 68)

    # 1. Get tickers
    sp500 = get_sp500_tickers()

    # 2. Fetch all raw data in parallel
    print(f"\n[FETCH] {len(sp500)} tickers | {MAX_WORKERS} threads...")
    ticker_data = {}; failed = []; t0 = time.time()

    # Shuffle so rate-limit failures are random, not confined to letters D-Z
    sp500_shuffled = sp500.copy()
    random.shuffle(sp500_shuffled)

    BATCH_SIZE  = 50     # process 50 tickers per batch
    BATCH_PAUSE = 2.0    # seconds between batches

    done = 0
    for batch_start in range(0, len(sp500_shuffled), BATCH_SIZE):
        batch = sp500_shuffled[batch_start : batch_start + BATCH_SIZE]
        with ThreadPoolExecutor(max_workers=MAX_WORKERS) as exe:
            futs = {exe.submit(fetch_ticker, sym): sym for sym in batch}
            for fut in as_completed(futs):
                sym, daily_df, fifteen_df = fut.result(); done += 1
                if daily_df is not None:
                    ticker_data[sym] = (daily_df, fifteen_df)
                else:
                    failed.append(sym)
        print(f"  [{done:>3}/{len(sp500_shuffled)}] loaded: {len(ticker_data):>3} | "
              f"failed: {len(failed):>3} | elapsed: {time.time()-t0:.0f}s")
        if batch_start + BATCH_SIZE < len(sp500_shuffled):
            time.sleep(BATCH_PAUSE)   # rate-limit pause between batches

    # Second-pass retry for any failed tickers
    if failed:
        print(f"\n[RETRY] {len(failed)} failed tickers — pausing 10s then retrying...")
        time.sleep(10)
        retry_still_failed = []
        with ThreadPoolExecutor(max_workers=2) as exe:
            futs = {exe.submit(fetch_ticker, sym): sym for sym in failed}
            for fut in as_completed(futs):
                sym, daily_df, fifteen_df = fut.result()
                if daily_df is not None:
                    ticker_data[sym] = (daily_df, fifteen_df)
                    print(f"    ✓ Recovered {sym}")
                else:
                    retry_still_failed.append(sym)
        failed = retry_still_failed
        print(f"  Retry complete — loaded: {len(ticker_data)} | "
              f"permanently failed: {len(failed)}")

    print(f"\n✓ Data fetched: {len(ticker_data)} tickers in {time.time()-t0:.0f}s")

    # 3. Run portfolio-level simulation
    master, eq_curve, final_equity = run_portfolio_simulation(ticker_data)
    master = master.sort_values('EntryTime').reset_index(drop=True)
    print(f"  Master journal: {len(master):,} trades | "
          f"{master['Ticker'].nunique()} tickers | Final equity: ${final_equity:,.2f}")

    # 4. Metrics
    metrics   = portfolio_metrics(master, eq_curve)
    ticker_df = per_ticker_metrics(master)
    print_metrics(metrics)

    # 5. Export
    print("[EXPORT] Saving outputs...")
    export_excel(master, metrics, ticker_df)
    plot_all(master, metrics, ticker_df, eq_curve)

    print("\n✅ ALL DONE — outputs in outputppportfolio8/")
    print("   pivot_portfolio_journal.xlsx")
    print("   strategy_performance.png")
    print("=" * 68)
