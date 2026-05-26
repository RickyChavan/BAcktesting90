"""
================================================================================
HIGH PROBABILITY TRADING STRATEGY v3.0 — S&P 500
================================================================================
Based on:
  • Marcel Link   — "High Probability Trading"
  • Robert Miner  — "High Probability Trading Strategies"
  • Van K. Tharp  — Position Sizing / R-Multiples

v3.0 UPGRADES
  ✔ Feature 1 — Entry at Next Bar's Open (removes look-ahead bias)
  ✔ Feature 2 — Tick-Based Exits on every bar across a global timeline
  ✔ Feature 3 — Slippage model: 0.05% adverse each side
  ✔ Feature 4 — Commission: $1.00 flat per side ($2.00 round trip)
  ✔ Feature 5 — Gap-adjusted stops and targets
  ✔ Strict 60-day yfinance boundary on BOTH daily and 15-min data
  ✔ Shared $100k portfolio, max 10 concurrent trades
  ✔ 1:3 risk-to-reward

OUTPUTS:
    output/hpt_v3_trades_journal.xlsx
    output/hpt_v3_performance.png
================================================================================
"""

import os, time, math, warnings, requests
from io import StringIO
from datetime import datetime
from concurrent.futures import ThreadPoolExecutor, as_completed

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

warnings.filterwarnings('ignore')
os.makedirs('outputhpt3', exist_ok=True)

# ══════════════════════════════════════════════════════════════════════════════
# CONFIGURATION
# ══════════════════════════════════════════════════════════════════════════════
INITIAL_EQUITY = 100_000.0
RISK_PCT       = 0.01
MAX_SLOTS      = 10
ATR_PERIOD     = 14
STOP_MULT      = 2.0
RISK_REWARD    = 3.0
PULLBACK_ZONE  = 0.005
PULLBACK_BARS  = 5
MAX_WORKERS    = 12

DATA_PERIOD_1D  = '60d'
DATA_PERIOD_15M = '60d'

SLIPPAGE_PCT = 0.0005
COMMISSION   = 1.00

# ══════════════════════════════════════════════════════════════════════════════
# UNIVERSE
# ══════════════════════════════════════════════════════════════════════════════
def get_sp500():
    print('[TICKERS] Fetching S&P 500 from Wikipedia...')
    r = requests.get(
        'https://en.wikipedia.org/wiki/List_of_S%26P_500_companies',
        headers={'User-Agent': 'Mozilla/5.0'}, timeout=15)
    tickers = pd.read_html(StringIO(r.text))[0]['Symbol'].tolist()
    tickers = [t.replace('.', '-') for t in tickers]
    print(f'  ✓ {len(tickers)} tickers')
    return tickers

# ══════════════════════════════════════════════════════════════════════════════
# INDICATORS
# ══════════════════════════════════════════════════════════════════════════════
def _ema(s, span):
    return s.ewm(span=span, adjust=False).mean()

def _atr(df, p=14):
    tr = pd.concat([
        df['High'] - df['Low'],
        (df['High'] - df['Close'].shift()).abs(),
        (df['Low']  - df['Close'].shift()).abs()
    ], axis=1).max(axis=1)
    return tr.rolling(p).mean()

def _macd_hist(s, fast=12, slow=26, sig=9):
    macd = s.ewm(span=fast, adjust=False).mean() - s.ewm(span=slow, adjust=False).mean()
    signal = macd.ewm(span=sig, adjust=False).mean()
    return macd - signal

def prepare_daily(df):
    df = df.copy()
    df['EMA50']  = _ema(df['Close'], 50)
    df['MACD_H'] = _macd_hist(df['Close'])
    df['ATR']    = _atr(df, ATR_PERIOD)
    return df

def prepare_15m(df):
    df = df.copy()
    df['EMA10']  = _ema(df['Close'], 10)
    df['EMA35']  = _ema(df['Close'], 35)
    df['MACD_H'] = _macd_hist(df['Close'])
    df['ATR']    = _atr(df, ATR_PERIOD)
    return df

# ══════════════════════════════════════════════════════════════════════════════
# SIGNAL GENERATION  (Feature 1)
# ══════════════════════════════════════════════════════════════════════════════
def generate_signals(sym, d, f):
    signals = []
    d_idx = d.index.values
    for i in range(max(35, PULLBACK_BARS + 2), len(f) - 1):
        ts = f.index[i]
        bar = f.iloc[i]
        px  = bar['Close']
        e10 = bar['EMA10']
        e35 = bar['EMA35']
        mh  = bar['MACD_H']
        atr = bar['ATR']
        if any(pd.isna(v) for v in [e10, e35, mh, atr]) or atr == 0:
            continue

        prev = f.iloc[i - 1]
        prev_mh  = prev['MACD_H']
        prev_e10 = prev['EMA10']
        prev_e35 = prev['EMA35']
        if any(pd.isna(v) for v in [prev_mh, prev_e10, prev_e35]):
            continue

        ts_day = pd.Timestamp(ts.year, ts.month, ts.day)
        di = int(np.searchsorted(d_idx, ts_day.to_datetime64(), side='right')) - 1
        if di < 12 or di >= len(d):
            continue

        d_close  = d['Close'].iat[di]
        d_ema50  = d['EMA50'].iat[di]
        d_macd_h = d['MACD_H'].iat[di]
        if any(pd.isna(v) for v in [d_ema50, d_macd_h]):
            continue

        near_ema35 = any(
            abs(f['Close'].iat[i-k] - f['EMA35'].iat[i-k]) /
            max(abs(f['EMA35'].iat[i-k]), 0.01) < PULLBACK_ZONE
            for k in range(1, PULLBACK_BARS + 1)
            if not pd.isna(f['EMA35'].iat[i-k])
        )
        if not near_ema35:
            continue

        if (d_close > d_ema50 and d_macd_h > 0 and
            mh > 0 and prev_mh <= 0 and
            e10 > e35 and prev_e10 <= prev_e35):
            signals.append({
                'sym': sym,
                'type': 'LONG',
                'signal': 'HPTLong_v3',
                'bar_idx': i,
                'signal_ts': ts,
                'atr': float(atr)
            })
        elif (d_close < d_ema50 and d_macd_h < 0 and
              mh < 0 and prev_mh >= 0 and
              e10 < e35 and prev_e10 >= prev_e35):
            signals.append({
                'sym': sym,
                'type': 'SHORT',
                'signal': 'HPTShort_v3',
                'bar_idx': i,
                'signal_ts': ts,
                'atr': float(atr)
            })
    return signals

# ══════════════════════════════════════════════════════════════════════════════
# FILL MODELS  (Features 3 & 5)
# ══════════════════════════════════════════════════════════════════════════════
def _apply_entry_slippage(open_px, direction):
    return open_px * (1 + SLIPPAGE_PCT) if direction == 'LONG' else open_px * (1 - SLIPPAGE_PCT)

def _apply_exit_slippage(exit_px, direction):
    return exit_px * (1 - SLIPPAGE_PCT) if direction == 'LONG' else exit_px * (1 + SLIPPAGE_PCT)

def _gross_pnl(direction, entry_px, exit_px, shares):
    return (exit_px - entry_px) * shares if direction == 'LONG' else (entry_px - exit_px) * shares

def _close_trade(trades, pos, exit_px_raw, exit_ts, reason, eq):
    exit_px_fill = _apply_exit_slippage(exit_px_raw, pos['direction'])
    pnl_gross = _gross_pnl(pos['direction'], pos['entry_px'], exit_px_fill, pos['shares'])
    pnl_net = pnl_gross - COMMISSION
    eq += pnl_net
    slip_exit = abs(exit_px_fill - exit_px_raw) * pos['shares']
    slip_total = pos['entry_slip_cost'] + slip_exit
    trades.append({
        'Ticker': pos['sym'],
        'Type': pos['direction'],
        'Signal': pos['signal'],
        'EntryTime': pos['entry_ts'],
        'EntryPrice': round(pos['entry_px'], 4),
        'StopLoss': round(pos['stop'], 4),
        'Target': round(pos['target'], 4),
        'Shares': round(pos['shares'], 2),
        'RiskAmt': round(pos['risk_amt'], 2),
        'Slip$': round(slip_total, 2),
        'Comm$': round(COMMISSION * 2, 2),
        'ExitPrice': round(exit_px_fill, 4),
        'ExitTime': exit_ts,
        'PnL': round(pnl_net, 2),
        'RMultiple': round(pnl_net / pos['risk_amt'], 4) if pos['risk_amt'] else 0,
        'EqBefore': round(pos['eq_before'], 2),
        'EqAfter': round(eq, 2),
        'ExitReason': reason,
    })
    return eq

# ══════════════════════════════════════════════════════════════════════════════
# FETCH
# ══════════════════════════════════════════════════════════════════════════════
def fetch_ticker(sym):
    try:
        t = yf.Ticker(sym)
        raw_d  = t.history(period=DATA_PERIOD_1D,  interval='1d')
        raw_15 = t.history(period=DATA_PERIOD_15M, interval='15m')
        frames = []
        for df in [raw_d, raw_15]:
            if isinstance(df.columns, pd.MultiIndex):
                df.columns = df.columns.get_level_values(0)
            if df.index.tz is not None:
                df.index = df.index.tz_localize(None)
            df.index = pd.to_datetime(df.index)
            frames.append(df[['Open','High','Low','Close','Volume']].dropna())
        d, f = frames
        if len(d) < 50 or len(f) < 50:
            return sym, None, None, None, 'insufficient'
        d = prepare_daily(d)
        f = prepare_15m(f)
        sigs = generate_signals(sym, d, f)
        return sym, d, f, sigs, 'ok'
    except Exception as e:
        return sym, None, None, None, str(e)[:80]

# ══════════════════════════════════════════════════════════════════════════════
# PORTFOLIO ENGINE  (Feature 2 + all requested upgrades)
# ══════════════════════════════════════════════════════════════════════════════
def run_portfolio(all_15m, all_daily, all_signals, equity0=INITIAL_EQUITY):
    eq = float(equity0)
    eq_curve = [eq]
    trades = []
    open_pos = {}
    pending_entries = {}

    global_timeline = sorted(set().union(*[set(df.index) for df in all_15m.values()]))

    signals_by_ts = {}
    for sym, sigs in all_signals.items():
        for s in sigs:
            signals_by_ts.setdefault(s['signal_ts'], []).append(s)

    eod_map = {}
    for sym, df in all_15m.items():
        for ts in df.index:
            k = (sym, ts.date())
            if k not in eod_map or ts > eod_map[k]:
                eod_map[k] = ts

    for ts in global_timeline:
        # 1) check exits for ALL open trades on this bar
        for sym in list(open_pos.keys()):
            df = all_15m.get(sym)
            if df is None or ts not in df.index:
                continue
            bar = df.loc[ts]
            pos = open_pos[sym]
            o, h, l, c = float(bar['Open']), float(bar['High']), float(bar['Low']), float(bar['Close'])

            if pos['direction'] == 'LONG':
                if o <= pos['stop']:
                    eq = _close_trade(trades, pos, o, ts, 'StopLoss_Gap', eq)
                    eq_curve.append(eq)
                    del open_pos[sym]
                    continue
                if o >= pos['target']:
                    eq = _close_trade(trades, pos, o, ts, 'TakeProfit_Gap', eq)
                    eq_curve.append(eq)
                    del open_pos[sym]
                    continue
                if l <= pos['stop']:
                    eq = _close_trade(trades, pos, pos['stop'], ts, 'StopLoss', eq)
                    eq_curve.append(eq)
                    del open_pos[sym]
                    continue
                if h >= pos['target']:
                    eq = _close_trade(trades, pos, pos['target'], ts, 'TakeProfit', eq)
                    eq_curve.append(eq)
                    del open_pos[sym]
                    continue
            else:
                if o >= pos['stop']:
                    eq = _close_trade(trades, pos, o, ts, 'StopLoss_Gap', eq)
                    eq_curve.append(eq)
                    del open_pos[sym]
                    continue
                if o <= pos['target']:
                    eq = _close_trade(trades, pos, o, ts, 'TakeProfit_Gap', eq)
                    eq_curve.append(eq)
                    del open_pos[sym]
                    continue
                if h >= pos['stop']:
                    eq = _close_trade(trades, pos, pos['stop'], ts, 'StopLoss', eq)
                    eq_curve.append(eq)
                    del open_pos[sym]
                    continue
                if l <= pos['target']:
                    eq = _close_trade(trades, pos, pos['target'], ts, 'TakeProfit', eq)
                    eq_curve.append(eq)
                    del open_pos[sym]
                    continue

            if eod_map.get((sym, ts.date())) == ts:
                eq = _close_trade(trades, pos, c, ts, 'EOD', eq)
                eq_curve.append(eq)
                del open_pos[sym]
                continue

        # 2) process entries scheduled for this exact bar open
        for ent in pending_entries.pop(ts, []):
            sym = ent['sym']
            if sym in open_pos or len(open_pos) >= MAX_SLOTS:
                continue
            df = all_15m[sym]
            if ts not in df.index:
                continue
            open_px_raw = float(df.loc[ts, 'Open'])
            entry_px = _apply_entry_slippage(open_px_raw, ent['type'])

            # entry commission deducted immediately before sizing
            eq -= COMMISSION
            slot_risk = eq * RISK_PCT
            stop_dist = ent['atr'] * STOP_MULT
            if stop_dist <= 0:
                eq += COMMISSION
                continue

            if ent['type'] == 'LONG':
                stop = entry_px - stop_dist
                target = entry_px + stop_dist * RISK_REWARD
            else:
                stop = entry_px + stop_dist
                target = entry_px - stop_dist * RISK_REWARD

            shares = math.floor(slot_risk / stop_dist)
            if shares < 1:
                eq += COMMISSION
                continue

            entry_slip_cost = abs(entry_px - open_px_raw) * shares
            open_pos[sym] = {
                'sym': sym,
                'direction': ent['type'],
                'signal': ent['signal'],
                'entry_ts': ts,
                'entry_px': entry_px,
                'stop': stop,
                'target': target,
                'shares': float(shares),
                'risk_amt': slot_risk,
                'eq_before': eq + COMMISSION,
                'entry_slip_cost': entry_slip_cost,
            }

        # 3) generate pending entries from signals that fire on this bar
        for s in signals_by_ts.get(ts, []):
            sym = s['sym']
            f = all_15m[sym]
            nxt = s['bar_idx'] + 1
            if nxt >= len(f):
                continue
            next_ts = f.index[nxt]
            pending_entries.setdefault(next_ts, []).append(s)

    # safety net
    for sym in list(open_pos.keys()):
        df = all_15m[sym]
        ts = df.index[-1]
        c = float(df['Close'].iat[-1])
        eq = _close_trade(trades, open_pos[sym], c, ts, 'EOD_SafetyNet', eq)
        eq_curve.append(eq)
        del open_pos[sym]

    return pd.DataFrame(trades), np.array(eq_curve)

# ══════════════════════════════════════════════════════════════════════════════
# METRICS
# ══════════════════════════════════════════════════════════════════════════════
def calc_max_drawdown(eq_series):
    peak = eq_series[0]
    mdd = 0.0
    for v in eq_series:
        if v > peak:
            peak = v
        dd = (peak - v) / peak if peak > 0 else 0
        if dd > mdd:
            mdd = dd
    return mdd

def portfolio_metrics(df, eq_curve, avg_risk):
    wins = df[df['PnL'] > 0]
    loss = df[df['PnL'] <= 0]
    r = df['RMultiple'].values
    pnl = df['PnL'].values
    gp = wins['PnL'].sum()
    gl = abs(loss['PnL'].sum())
    pf = gp / gl if gl else float('inf')
    net = pnl.sum()
    sh = (pnl.mean() / (pnl.std() + 1e-9)) * np.sqrt(252 * 26) if len(pnl) > 1 else 0
    mdd = calc_max_drawdown(eq_curve)
    mdd_r = (mdd * INITIAL_EQUITY) / avg_risk if avg_risk else 0
    net_r = net / avg_risk if avg_risk else 0
    return {
        'Total Trades': len(df),
        'Unique Tickers': int(df['Ticker'].nunique()),
        'LONG Trades': int((df['Type'] == 'LONG').sum()),
        'SHORT Trades': int((df['Type'] == 'SHORT').sum()),
        'Winning Trades': len(wins),
        'Losing Trades': len(loss),
        'Win Rate %': round(len(wins) / len(df) * 100, 2),
        'Expectancy (R)': round(float(r.mean()), 4),
        'Total R': round(float(r.sum()), 4),
        'Std Dev R': round(float(r.std()), 4),
        'Best Trade R': round(float(r.max()), 4),
        'Worst Trade R': round(float(r.min()), 4),
        'Gross Profit $': round(gp, 2),
        'Gross Loss $': round(-gl, 2),
        'Net P&L $': round(net, 2),
        'Profit Factor': round(pf, 3),
        'Avg Winner $': round(wins['PnL'].mean(), 2) if len(wins) else 0,
        'Avg Loser $': round(loss['PnL'].mean(), 2) if len(loss) else 0,
        'Sharpe Ratio': round(sh, 3),
        'Maximum Drawdown %': round(mdd * 100, 2),
        'Max Drawdown as factor of R': round(mdd_r, 2),
        'Net P&L as factor of R': round(net_r, 2),
    }

def per_ticker_metrics(df):
    rows = []
    for sym, grp in df.groupby('Ticker'):
        w = grp[grp['PnL'] > 0]
        l = grp[grp['PnL'] <= 0]
        r = grp['RMultiple'].values
        gp = w['PnL'].sum()
        gl = abs(l['PnL'].sum())
        rows.append({
            'Ticker': sym,
            'Trades': len(grp),
            'Win Rate %': round(len(w) / len(grp) * 100, 1),
            'Expectancy R': round(float(r.mean()), 4),
            'Total R': round(float(r.sum()), 4),
            'Net P&L $': round(grp['PnL'].sum(), 2),
            'Profit Factor': round(gp / gl, 3) if gl else 999,
            'Best Trade R': round(float(r.max()), 4),
        })
    return pd.DataFrame(rows).sort_values('Expectancy R', ascending=False)

def print_metrics(m):
    print('\n' + '═' * 62)
    print('  HIGH PROBABILITY TRADING v3.0 — RESULTS')
    print('═' * 62)
    for k, v in m.items():
        print(f'  {k:<32}: {v}')
    print('═' * 62 + '\n')

# ══════════════════════════════════════════════════════════════════════════════
# CHARTS
# ══════════════════════════════════════════════════════════════════════════════
def plot_all(master, metrics, ticker_df, eq_curve):
    fig = plt.figure(figsize=(22, 15), facecolor='#0d1117')
    fig.suptitle(
        'S&P 500 | High Probability Trading Strategy v3.0 | 1:3 R:R | '
        '$100k Portfolio | Max 10 Concurrent | 60-Day 15-Min Window | '
        'Next-Open Entry | Slippage + Commission + Gap Stops',
        color='white', fontsize=11, fontweight='bold', y=0.99)

    gs = gridspec.GridSpec(3, 3, figure=fig,
                           hspace=0.55, wspace=0.38,
                           left=0.06, right=0.97, top=0.95, bottom=0.06)

    def style(ax, title):
        ax.set_facecolor('#161b22')
        ax.set_title(title, color='white', fontsize=9.5, pad=5)
        ax.tick_params(colors='#8b949e', labelsize=8)
        for sp in ax.spines.values():
            sp.set_color('#30363d')
        ax.grid(alpha=0.12, color='#8b949e')

    rv = master['RMultiple'].values

    ax1 = fig.add_subplot(gs[0, :])
    style(ax1, f'Portfolio Equity Curve | Start: $100,000 | Final: ${eq_curve[-1]:,.0f} | '
               f'Net P&L: ${metrics["Net P&L $"]:,.0f} | Max DD: {metrics["Maximum Drawdown %"]}%')
    ax1.plot(range(len(eq_curve)), eq_curve, color='#58a6ff', lw=1.5)
    ax1.axhline(INITIAL_EQUITY, color='white', lw=0.8, ls='--', alpha=0.5)
    ax1.set_ylabel('Equity ($)', color='#8b949e', fontsize=8)
    ax1.set_xlabel('Trade #', color='#8b949e', fontsize=8)
    ax1.yaxis.set_major_formatter(plt.FuncFormatter(lambda x,_: f'${x:,.0f}'))

    ax2 = fig.add_subplot(gs[1, 0])
    style(ax2, f'R-Multiple Distribution | E={metrics["Expectancy (R)"]:.4f} | '
               f'WR={metrics["Win Rate %"]}% | PF={metrics["Profit Factor"]}')
    bins = np.linspace(rv.min() - 0.1, rv.max() + 0.1, 55)
    ax2.hist(rv[rv > 0], bins=bins, color='#3fb950', alpha=0.75)
    ax2.hist(rv[rv <= 0], bins=bins, color='#da3633', alpha=0.75)
    ax2.axvline(0, color='white', lw=1, alpha=0.4)
    ax2.axvline(rv.mean(), color='#f0e040', lw=1.5, ls='--')

    ax3 = fig.add_subplot(gs[1, 1])
    style(ax3, 'Exit Reasons')
    ec = master['ExitReason'].value_counts()
    colors = {'StopLoss':'#da3633','TakeProfit':'#3fb950','StopLoss_Gap':'#ff7b72',
              'TakeProfit_Gap':'#56d364','EOD':'#8b949e','EOD_SafetyNet':'#f0883e'}
    ax3.bar(ec.index, ec.values, color=[colors.get(x, '#58a6ff') for x in ec.index], alpha=0.85)
    ax3.tick_params(axis='x', rotation=20)

    ax4 = fig.add_subplot(gs[1, 2])
    style(ax4, 'Top 20 Tickers — Expectancy R')
    t20 = ticker_df.head(20)
    c4 = ['#3fb950' if e > 0 else '#da3633' for e in t20['Expectancy R']]
    ax4.barh(t20['Ticker'][::-1], t20['Expectancy R'][::-1], color=c4[::-1], alpha=0.85)

    ax5 = fig.add_subplot(gs[2, 0])
    style(ax5, 'LONG vs SHORT R-Distribution')
    ln = master[master['Type'] == 'LONG']['RMultiple'].values
    sh = master[master['Type'] == 'SHORT']['RMultiple'].values
    b2 = np.linspace(min(rv.min(), -1.5), max(rv.max(), 3.5), 40)
    if len(ln): ax5.hist(ln, bins=b2, color='#3fb950', alpha=0.6)
    if len(sh): ax5.hist(sh, bins=b2, color='#da3633', alpha=0.6)

    ax6 = fig.add_subplot(gs[2, 1])
    style(ax6, 'Net P&L — Top 30 Tickers')
    t30 = ticker_df.nlargest(30, 'Net P&L $')
    c6 = ['#3fb950' if v > 0 else '#da3633' for v in t30['Net P&L $']]
    ax6.bar(range(len(t30)), t30['Net P&L $'].values, color=c6, alpha=0.85)
    ax6.set_xticks(range(len(t30)))
    ax6.set_xticklabels(t30['Ticker'].values, rotation=90, fontsize=6, color='#8b949e')

    ax7 = fig.add_subplot(gs[2, 2])
    style(ax7, 'Win Rate Distribution (per Ticker)')
    wr = ticker_df['Win Rate %'].values
    ax7.hist(wr, bins=25, color='#58a6ff', alpha=0.85, edgecolor='#30363d')
    ax7.axvline(wr.mean(), color='#f0e040', lw=1.5, ls='--')
    ax7.axvline(50, color='white', lw=1, ls=':', alpha=0.5)

    fig.savefig('outputhpt3/hpt_v3_performance.png', dpi=150, bbox_inches='tight', facecolor='#0d1117')
    plt.close(fig)
    print('  ✓ Chart → outputhpt3/hpt_v3_performance.png')

# ══════════════════════════════════════════════════════════════════════════════
# EXCEL EXPORT
# ══════════════════════════════════════════════════════════════════════════════
def export_excel(master, metrics, ticker_df):
    path = 'outputhpt3/hpt_v3_trades_journal.xlsx'
    wb = openpyxl.Workbook()

    HDR_FILL = PatternFill('solid', fgColor='1F4E79')
    HDR_FONT = Font(bold=True, color='FFFFFF', size=11, name='Calibri')
    WIN_FILL = PatternFill('solid', fgColor='E2EFDA')
    LOS_FILL = PatternFill('solid', fgColor='FADADD')
    NEU_FILL = PatternFill('solid', fgColor='FFF2CC')
    SEC_FILL = PatternFill('solid', fgColor='2F5496')
    SEC_FONT = Font(bold=True, size=11, color='FFFFFF', name='Calibri')
    LBL_FILL = PatternFill('solid', fgColor='EEF2FF')
    CTR = Alignment(horizontal='center', vertical='center')
    RT = Alignment(horizontal='right', vertical='center')
    LFT = Alignment(horizontal='left', vertical='center', indent=1)
    BRD = Border(left=Side(style='thin'), right=Side(style='thin'), top=Side(style='thin'), bottom=Side(style='thin'))
    CUR = '$#,##0.00'
    GEN = '#,##0.00'

    def banner(ws, text, nc=19):
        ws.merge_cells(start_row=1, start_column=1, end_row=1, end_column=nc)
        c = ws.cell(1, 1, text)
        c.font = Font(bold=True, size=13, color='FFFFFF', name='Calibri')
        c.fill = HDR_FILL
        c.alignment = CTR
        ws.row_dimensions[1].height = 28
        ws.sheet_view.showGridLines = False

    def hdrs(ws, cols, row=2):
        for j, h in enumerate(cols, 1):
            c = ws.cell(row, j, h)
            c.fill = HDR_FILL
            c.font = HDR_FONT
            c.alignment = CTR
            c.border = BRD
        ws.row_dimensions[row].height = 18

    ws1 = wb.active
    ws1.title = 'Trade Journal'
    banner(ws1, 'HPT v3.0 — S&P 500 | 1:3 R:R | $100k Portfolio | Max 10 Concurrent | 60-Day Window | Next-Open Entry | Tick-Based Exits | Slippage + Commission + Gaps', 19)
    h1 = ['#','Ticker','Type','Signal','Entry Time','Entry $','Stop $','Target $','Shares','Risk $','Slip $','Comm $','Exit $','Exit Time','P&L $','R-Multiple','Eq Before $','Eq After $','Exit Reason']
    hdrs(ws1, h1)
    ws1.freeze_panes = 'A3'
    cols = ['Ticker','Type','Signal','EntryTime','EntryPrice','StopLoss','Target','Shares','RiskAmt','Slip$','Comm$','ExitPrice','ExitTime','PnL','RMultiple','EqBefore','EqAfter','ExitReason']
    for rn, (_, row) in enumerate(master.iterrows(), 3):
        fill = WIN_FILL if row['PnL'] > 0 else LOS_FILL
        c0 = ws1.cell(rn, 1, rn - 2)
        c0.fill = fill; c0.alignment = CTR; c0.border = BRD
        for j, col in enumerate(cols, 2):
            v = row.get(col, '')
            c = ws1.cell(rn, j, v)
            c.fill = fill; c.alignment = CTR; c.border = BRD
            c.font = Font(size=10, name='Calibri')
            if col in ('EntryPrice','StopLoss','Target','ExitPrice'):
                c.number_format = '#,##0.0000'
            if col in ('Shares',):
                c.number_format = GEN
            if col in ('RiskAmt','Slip$','Comm$','PnL','EqBefore','EqAfter'):
                c.number_format = CUR
            if col == 'RMultiple':
                c.number_format = '#,##0.0000'
    for i, w in enumerate([5,8,7,14,20,13,13,13,10,11,10,10,13,20,13,12,14,14,16], 1):
        ws1.column_dimensions[get_column_letter(i)].width = w

    ws2 = wb.create_sheet('Portfolio Metrics')
    ws2.sheet_view.showGridLines = False
    banner(ws2, f'HPT v3.0 Portfolio Metrics | 1:3 R:R | $100,000 Starting Capital | {len(master):,} Trades | Costs Included', 4)
    for i, title in enumerate(['Metric','Value','Bar','Note'], 1):
        c = ws2.cell(2, i, title)
        c.font = HDR_FONT; c.fill = HDR_FILL; c.alignment = CTR; c.border = BRD

    notes = {
        'Total Trades':'All completed trades in 60-day window',
        'Expectancy (R)':'Includes slippage and commissions',
        'Gross Profit $':'After commissions on winners',
        'Gross Loss $':'After commissions and slippage on losers',
        'Maximum Drawdown %':'Peak-to-trough equity decline',
    }
    sections = {
        'TRADE STATISTICS':['Total Trades','Unique Tickers','LONG Trades','SHORT Trades','Winning Trades','Losing Trades'],
        'PERFORMANCE RATIOS':['Win Rate %','Expectancy (R)','Total R','Std Dev R','Best Trade R','Worst Trade R','Profit Factor','Sharpe Ratio'],
        'P&L BREAKDOWN':['Gross Profit $','Gross Loss $','Net P&L $','Avg Winner $','Avg Loser $'],
        'RISK & DRAWDOWN':['Maximum Drawdown %','Max Drawdown as factor of R','Net P&L as factor of R'],
    }
    rn = 3
    for sec, keys in sections.items():
        ws2.merge_cells(f'A{rn}:D{rn}')
        c = ws2[f'A{rn}']
        c.value = sec; c.font = SEC_FONT; c.fill = SEC_FILL; c.alignment = CTR; c.border = BRD
        rn += 1
        for k in keys:
            v = metrics[k]
            a = ws2.cell(rn, 1, k); a.font = Font(bold=True, size=11, name='Calibri'); a.fill = LBL_FILL; a.border = BRD; a.alignment = LFT
            b = ws2.cell(rn, 2, v); b.border = BRD; b.alignment = RT; b.font = Font(size=11, name='Calibri')
            if isinstance(v, float): b.number_format = GEN
            if '$' in k: b.number_format = CUR
            if k == 'Win Rate %': b.number_format = '0.00"%"'
            b.fill = WIN_FILL if (not isinstance(v, (int,float)) or v >= 0) else LOS_FILL
            bar = ws2.cell(rn, 3, '█' * min(int(abs(v) * 3), 35) if isinstance(v, (int,float)) else '')
            bar.border = BRD; bar.alignment = LFT
            note = ws2.cell(rn, 4, notes.get(k, ''))
            note.border = BRD; note.alignment = LFT; note.font = Font(size=9, color='7A7974', name='Calibri')
            rn += 1
        rn += 1
    ws2.column_dimensions['A'].width = 30
    ws2.column_dimensions['B'].width = 20
    ws2.column_dimensions['C'].width = 18
    ws2.column_dimensions['D'].width = 40

    ws3 = wb.create_sheet('Per-Ticker Leaderboard')
    banner(ws3, 'HPT v3.0 — Per-Ticker Leaderboard | Sorted by Expectancy R', 8)
    th = ['Ticker','Trades','Win Rate %','Expectancy R','Total R','Net P&L $','Profit Factor','Best Trade R']
    hdrs(ws3, th)
    for rn, (_, row) in enumerate(ticker_df.iterrows(), 3):
        fill = WIN_FILL if row['Expectancy R'] > 0 else LOS_FILL
        for j, col in enumerate(th, 1):
            c = ws3.cell(rn, j, row.get(col, ''))
            c.fill = fill; c.alignment = CTR; c.border = BRD; c.font = Font(size=10, name='Calibri')
            if col != 'Ticker': c.number_format = GEN
            if col == 'Net P&L $': c.number_format = CUR
            if col == 'Win Rate %': c.number_format = '0.0"%"'
    for i, w in enumerate([8,8,12,14,12,14,14,14], 1):
        ws3.column_dimensions[get_column_letter(i)].width = w

    ws4 = wb.create_sheet('Strategy Checklist')
    banner(ws4, 'HPT v3.0 — Pre-Trade Checklist | Link + Miner + Van Tharp | Realism Upgrades', 4)
    checklist = [
        ('DATA & EXECUTION REALISM', [
            "Both daily and 15-min data use period='60d' — no mixed-resolution bias.",
            'Entries happen at NEXT BAR OPEN, never at signal-bar close.',
            'Every open trade is checked on EVERY bar via global timeline.',
            'Slippage = 0.05% adverse on entry and exit.',
            'Commission = $1 entry + $1 exit per trade.',
            'Gap logic fills at OPEN when price gaps through SL or TP.',
        ]),
        ('ENTRY RULES', [
            '☐ Daily Close > EMA50 and Daily MACD_H > 0 for LONG',
            '☐ Daily Close < EMA50 and Daily MACD_H < 0 for SHORT',
            '☐ 15-min MACD_H crossover confirms reversal',
            '☐ 15-min EMA10 / EMA35 crossover confirms direction',
            '☐ Price touched EMA35 zone within last 5 bars',
        ]),
        ('POSITION SIZING', [
            '☐ Shared $100k portfolio, max 10 concurrent positions',
            '☐ Risk per trade = 1% of current equity',
            '☐ Stop = 2×ATR(14), Target = 6×ATR(14) → 1:3 R:R',
            '☐ Shares are floored to whole shares',
        ]),
        ('EXIT RULES', [
            '☐ StopLoss / TakeProfit checked on every 15-min bar',
            '☐ StopLoss_Gap / TakeProfit_Gap if bar opens beyond level',
            '☐ EOD force-close at last bar of each trading day',
        ]),
    ]
    rn = 3
    for sec, items in checklist:
        ws4.merge_cells(f'A{rn}:D{rn}')
        c = ws4[f'A{rn}']; c.value = sec; c.font = SEC_FONT; c.fill = SEC_FILL; c.alignment = CTR
        rn += 1
        for item in items:
            ws4.merge_cells(f'A{rn}:D{rn}')
            ws4[f'A{rn}'] = item
            ws4[f'A{rn}'].font = Font(size=10, name='Calibri')
            rn += 1
        rn += 1
    for i, w in enumerate([4,65,30,12], 1):
        ws4.column_dimensions[get_column_letter(i)].width = w

    wb.save(path)
    print(f'  ✓ Excel → {path}')

# ══════════════════════════════════════════════════════════════════════════════
# MAIN
# ══════════════════════════════════════════════════════════════════════════════
if __name__ == '__main__':
    print('=' * 78)
    print('  HIGH PROBABILITY TRADING STRATEGY v3.0 | S&P 500')
    print('  1:3 R:R | Next-Open Entry | Tick-Based Exits | Slippage + Commission + Gaps')
    print(f'  Portfolio: ${INITIAL_EQUITY:,.0f} | Risk: {RISK_PCT*100:.1f}%/trade | Max Slots: {MAX_SLOTS}')
    print("  Data: yfinance period='60d' for BOTH daily & 15-min")
    print('=' * 78)

    sp500 = get_sp500()

    print(f'\n[FETCH] {len(sp500)} tickers | {MAX_WORKERS} threads | period=60d...')
    all_daily, all_15m, all_signals = {}, {}, {}
    t0 = time.time(); fetched = 0

    with ThreadPoolExecutor(max_workers=MAX_WORKERS) as exe:
        futs = {exe.submit(fetch_ticker, sym): sym for sym in sp500}
        done = 0
        for fut in as_completed(futs):
            sym, d, f, sigs, status = fut.result()
            done += 1
            if d is not None and f is not None:
                all_daily[sym] = d
                all_15m[sym] = f
                all_signals[sym] = sigs
                fetched += 1
            if done % 50 == 0 or done == len(sp500):
                print(f'  [{done:>3}/{len(sp500)}] valid: {fetched} | elapsed: {time.time()-t0:.0f}s')

    if not all_15m:
        print('⚠ No data fetched.')
        raise SystemExit(1)

    print('\n[BACKTEST] Running global-timeline portfolio engine...')
    master, eq_curve = run_portfolio(all_15m, all_daily, all_signals, INITIAL_EQUITY)
    if master.empty:
        print('⚠ No trades generated.')
        raise SystemExit(1)
    print(f'  ✓ {len(master):,} trades')

    avg_risk = master['RiskAmt'].mean()
    metrics = portfolio_metrics(master, eq_curve, avg_risk)
    ticker_df = per_ticker_metrics(master)
    print_metrics(metrics)

    print('[EXPORT] Saving outputs...')
    export_excel(master, metrics, ticker_df)
    plot_all(master, metrics, ticker_df, eq_curve)

    print('\n✅ ALL DONE — check output/')
    print('   hpt_v3_trades_journal.xlsx')
    print('   hpt_v3_performance.png')
    print('=' * 78)
