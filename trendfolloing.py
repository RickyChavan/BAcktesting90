"""
================================================================================
MULTI-TIMEFRAME TREND FOLLOWING — S&P 500 FULL BACKTEST ENGINE
================================================================================
Timeframes:  Daily context | Hourly S/R + EMA | 15-min entry signals
Signals:     BullEngulf, BearEngulf, InsideBarBreakout, EMA21 Bounce/Reject
Universe:    All S&P 500 tickers (~503) via Wikipedia scrape
Framework:   Van K. Tharp R-Multiple Position Sizing
Target:      ≥1,000 trades in trade journal

INSTALL:
    pip install yfinance pandas numpy matplotlib openpyxl requests lxml

RUN:
    python strategy_backtest.py

OUTPUTS:
    output/trades_journal.xlsx          Master journal + metrics + per-ticker + sensitivity
    output/strategy_performance.png     Equity, R-distribution, signals, top tickers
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
INITIAL_EQUITY    = 100_000
BASE_RISK_PCT     = 0.01        # 1% risk per trade per ticker
CONFLUENCE_PCT    = 0.025       # 2.5% S/R zone width
ATR_PERIOD        = 14
EMA_FAST, EMA_SLOW= 21, 50
MAX_WORKERS       = 12          # parallel threads for data fetching
SENSITIVITY_RISKS = [0.005, 0.01, 0.015, 0.02, 0.025, 0.03, 0.04, 0.05]

today   = datetime.now()
H_START = (today - timedelta(days=700)).strftime("%Y-%m-%d")
D_START = (today - timedelta(days=1100)).strftime("%Y-%m-%d")


# ══════════════════════════════════════════════════════════════════════════════
# S&P 500 TICKER LIST
# ══════════════════════════════════════════════════════════════════════════════

def get_sp500_tickers():
    """Scrape S&P 500 constituents from Wikipedia."""
    print("[TICKERS] Fetching S&P 500 list from Wikipedia...")
    r = requests.get(
        "https://en.wikipedia.org/wiki/List_of_S%26P_500_companies",
        headers={'User-Agent': 'Mozilla/5.0'}
    )
    tickers = pd.read_html(StringIO(r.text))[0]['Symbol'].tolist()
    tickers = [t.replace('.', '-') for t in tickers]  # BRK.B -> BRK-B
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

def calc_ema(s, span):
    return s.ewm(span=span, adjust=False).mean()

def prepare_tf(df, sup_lb, res_lb, with_ema=True, with_vol=False):
    """Add ATR, swing S/R, optional EMA and volume MA to a OHLCV dataframe."""
    df = df.copy()
    df['ATR'] = calc_atr(df, ATR_PERIOD)
    df['Sup'] = df['Low'].rolling(sup_lb).min()
    df['Res'] = df['High'].rolling(res_lb).max()
    if with_ema:
        df['E21'] = calc_ema(df['Close'], EMA_FAST)
        df['E50'] = calc_ema(df['Close'], EMA_SLOW)
    if with_vol:
        df['VolMA'] = df['Volume'].rolling(20).mean()
    return df


# ══════════════════════════════════════════════════════════════════════════════
# PATTERN DETECTION
# ══════════════════════════════════════════════════════════════════════════════

def bull_engulf(df, i):
    if i < 1: return False
    po, pc = df['Open'].iat[i-1], df['Close'].iat[i-1]
    co, cc = df['Open'].iat[i],   df['Close'].iat[i]
    return (pc<po) and (cc>co) and (co<=pc) and (cc>=po) and (cc-co) > 1.2*abs(pc-po)

def bear_engulf(df, i):
    if i < 1: return False
    po, pc = df['Open'].iat[i-1], df['Close'].iat[i-1]
    co, cc = df['Open'].iat[i],   df['Close'].iat[i]
    return (pc>po) and (cc<co) and (co>=pc) and (cc<=po) and (co-cc) > 1.2*abs(pc-po)

def inside_bull(df, i):
    if i < 2: return False
    return (df['High'].iat[i-1] <= df['High'].iat[i-2] and
            df['Low'].iat[i-1]  >= df['Low'].iat[i-2]  and
            df['Close'].iat[i]  >  df['High'].iat[i-2])

def inside_bear(df, i):
    if i < 2: return False
    return (df['High'].iat[i-1] <= df['High'].iat[i-2] and
            df['Low'].iat[i-1]  >= df['Low'].iat[i-2]  and
            df['Close'].iat[i]  <  df['Low'].iat[i-2])


# ══════════════════════════════════════════════════════════════════════════════
# TRADE HELPERS
# ══════════════════════════════════════════════════════════════════════════════

def open_t(tlist, sym, typ, ts, px, sl, tgt, pos, risk_amt, eq, sig):
    tlist.append({
        'Ticker': sym, 'Type': typ, 'Signal': sig,
        'EntryTime': ts, 'EntryPrice': round(px, 4),
        'StopLoss': round(sl, 4), 'Target': round(tgt, 4),
        'Shares': round(pos, 2), 'RiskAmt': round(risk_amt, 2),
        'ExitPrice': None, 'ExitTime': None,
        'FirstPnL': 0.0, 'TotalPnL': 0.0, 'RMultiple': 0.0,
        'EquityBefore': round(eq, 2), 'EquityAfter': round(eq, 2),
        'ExitReason': 'Open'
    })

def close_t(tlist, xpx, xts, rpnl, risk_amt, eq, reason):
    t   = tlist[-1]
    pnl = t['FirstPnL'] + rpnl
    t.update({
        'ExitPrice':   round(float(xpx), 4),
        'ExitTime':    xts,
        'TotalPnL':    round(pnl, 2),
        'RMultiple':   round(pnl / risk_amt, 4) if risk_amt else 0,
        'EquityAfter': round(eq, 2),
        'ExitReason':  reason
    })


# ══════════════════════════════════════════════════════════════════════════════
# CORE BACKTEST ENGINE (single ticker)
# ══════════════════════════════════════════════════════════════════════════════

def run_ticker(sym, daily, hourly, fifteen,
               equity0=INITIAL_EQUITY, risk_pct=BASE_RISK_PCT, conf=CONFLUENCE_PCT):
    """
    Run full multi-timeframe backtest for one ticker.

    Entry rules:
      LONG  – BullEngulf | InsideBreakout | EMA21Bounce on 15-min
               + price > daily support
               + within conf% of hourly OR daily support
               + hourly OR daily EMA21 > EMA50

      SHORT – BearEngulf | InsideBreakoutBear | EMA21Reject on 15-min
               + price < daily resistance
               + within conf% of hourly OR daily resistance
               + hourly OR daily EMA21 < EMA50

    Exit rules:
      1. 50% off at Target 1 (hourly resistance / +1.8× risk distance)
      2. Trail remaining 50% with 1× hourly ATR
      3. Hourly EMA21 crosses EMA50 against trade → exit remainder
      4. Hard stop on initial level until Target 1 hit
      5. Force-close at last bar (EOD)

    Position sizing:
      Shares = (equity × risk_pct) / (entry − stop)
    """
    eq = equity0
    eq_curve = [eq]
    trades   = []

    h_ts  = hourly.index.values;  d_ts  = daily.index.values
    h_sup = hourly['Sup'].values; h_res = hourly['Res'].values
    h_atr = hourly['ATR'].values
    h_e21 = hourly['E21'].values; h_e50 = hourly['E50'].values
    d_sup = daily['Sup'].values;  d_res = daily['Res'].values
    d_e21 = daily['E21'].values;  d_e50 = daily['E50'].values

    in_trade  = False; direction = None
    entry_px  = stop = target = pos = risk_amt = trail = 0.0
    half_done = False

    for i in range(50, len(fifteen)):
        bar   = fifteen.iloc[i]
        ts    = fifteen.index[i]
        px    = bar['Close']
        hi    = bar['High'];  lo = bar['Low']
        f_atr = bar['ATR'];   f_e21 = bar['E21']
        vol   = bar['Volume']; vol_ma = bar.get('VolMA', np.nan)

        if pd.isna(f_atr) or f_atr == 0: continue

        # Hourly context
        hi_ = int(np.searchsorted(h_ts, ts.to_datetime64(), side='right')) - 1
        if hi_ < 20 or hi_ >= len(hourly): continue
        hs = h_sup[hi_]; hr = h_res[hi_]; ha = h_atr[hi_]
        he21 = h_e21[hi_]; he50 = h_e50[hi_]
        if np.isnan(ha) or ha == 0: continue

        # Daily context
        ts_day = pd.Timestamp(ts.year, ts.month, ts.day)
        di_ = int(np.searchsorted(d_ts, ts_day.to_datetime64(), side='right')) - 1
        if di_ < 15 or di_ >= len(daily): continue
        ds = d_sup[di_]; dr = d_res[di_]
        de21 = d_e21[di_]; de50 = d_e50[di_]
        if np.isnan(ds): continue

        # ── Manage open trade ─────────────────────────────────────────────
        if in_trade:
            if direction == 'LONG':
                if not half_done and px >= target:
                    fpnl = (target - entry_px) * pos * 0.5
                    eq  += fpnl; eq_curve.append(eq)
                    trades[-1]['FirstPnL'] = fpnl
                    half_done = True; trail = hi - ha
                if half_done:
                    nt = px - ha
                    if nt > trail: trail = nt
                stop_now = trail if half_done else stop
                if lo <= stop_now:
                    rpct = 0.5 if half_done else 1.0
                    rpnl = (stop_now - entry_px) * pos * rpct
                    eq  += rpnl; eq_curve.append(eq)
                    close_t(trades, stop_now, ts, rpnl, risk_amt, eq,
                            'TrailStop' if half_done else 'StopLoss')
                    in_trade = False; continue
                if half_done and he21 < he50 * 0.9995:
                    rpnl = (px - entry_px) * pos * 0.5
                    eq  += rpnl; eq_curve.append(eq)
                    close_t(trades, px, ts, rpnl, risk_amt, eq, 'EMAExit')
                    in_trade = False; continue

            else:  # SHORT
                if not half_done and px <= target:
                    fpnl = (entry_px - target) * pos * 0.5
                    eq  += fpnl; eq_curve.append(eq)
                    trades[-1]['FirstPnL'] = fpnl
                    half_done = True; trail = lo + ha
                if half_done:
                    nt = px + ha
                    if nt < trail: trail = nt
                stop_now = trail if half_done else stop
                if hi >= stop_now:
                    rpct = 0.5 if half_done else 1.0
                    rpnl = (entry_px - stop_now) * pos * rpct
                    eq  += rpnl; eq_curve.append(eq)
                    close_t(trades, stop_now, ts, rpnl, risk_amt, eq,
                            'TrailStop' if half_done else 'StopLoss')
                    in_trade = False; continue
                if half_done and he21 > he50 * 1.0005:
                    rpnl = (entry_px - px) * pos * 0.5
                    eq  += rpnl; eq_curve.append(eq)
                    close_t(trades, px, ts, rpnl, risk_amt, eq, 'EMAExit')
                    in_trade = False; continue
            continue

        # ── Entry scanning ────────────────────────────────────────────────
        vol_ok = pd.isna(vol_ma) or (vol > vol_ma * 1.1)

        bull_sig = bear_sig = None
        if bull_engulf(fifteen, i):       bull_sig = 'BullEngulf'
        elif inside_bull(fifteen, i):     bull_sig = 'InsideBreakout'
        elif (not pd.isna(f_e21) and lo < f_e21 * 1.002 and
              px > f_e21 and px > fifteen['Close'].iat[i-1]):
            bull_sig = 'EMA21Bounce'

        if bear_engulf(fifteen, i):       bear_sig = 'BearEngulf'
        elif inside_bear(fifteen, i):     bear_sig = 'InsideBreakoutBear'
        elif (not pd.isna(f_e21) and hi > f_e21 * 0.998 and
              px < f_e21 and px < fifteen['Close'].iat[i-1]):
            bear_sig = 'EMA21Reject'

        # LONG entry
        if bull_sig and vol_ok:
            near_sup = (abs(px-hs)/max(px,.01) < conf or
                        abs(px-ds)/max(px,.01) < conf*2)
            if (px > ds*0.995 and near_sup and
                    (he21 > he50*0.993 or de21 > de50*0.993)):
                sl = min(hs - ha, px - f_atr*2) * 0.999
                if sl >= px: sl = px - ha
                rd = px - sl
                if 0.05 <= rd <= px*0.03:
                    risk_amt = eq * risk_pct
                    pos      = risk_amt / rd
                    tgt      = hr if hr > px+rd*0.7 else px+1.8*rd
                    open_t(trades, sym, 'LONG', ts, px, sl, tgt, pos, risk_amt, eq, bull_sig)
                    entry_px=px; stop=sl; target=tgt
                    half_done=False; trail=sl; direction='LONG'; in_trade=True

        # SHORT entry
        if bear_sig and not in_trade and vol_ok:
            near_res = (abs(px-hr)/max(px,.01) < conf or
                        abs(px-dr)/max(px,.01) < conf*2)
            if (px < dr*1.005 and near_res and
                    (he21 < he50*1.007 or de21 < de50*1.007)):
                sl = max(hr + ha, px + f_atr*2) * 1.001
                if sl <= px: sl = px + ha
                rd = sl - px
                if 0.05 <= rd <= px*0.03:
                    risk_amt = eq * risk_pct
                    pos      = risk_amt / rd
                    tgt      = hs if hs < px-rd*0.7 else px-1.8*rd
                    open_t(trades, sym, 'SHORT', ts, px, sl, tgt, pos, risk_amt, eq, bear_sig)
                    entry_px=px; stop=sl; target=tgt
                    half_done=False; trail=sl; direction='SHORT'; in_trade=True

    # Force-close at last bar
    if in_trade and trades:
        lp   = float(fifteen['Close'].iat[-1])
        rpct = 0.5 if half_done else 1.0
        rpnl = ((lp-entry_px) if direction=='LONG' else (entry_px-lp)) * pos * rpct
        eq  += rpnl; eq_curve.append(eq)
        close_t(trades, lp, fifteen.index[-1], rpnl, risk_amt, eq, 'EOD')

    return pd.DataFrame(trades), np.array(eq_curve)


# ══════════════════════════════════════════════════════════════════════════════
# FETCH + RUN (one ticker, parallelised)
# ══════════════════════════════════════════════════════════════════════════════

def fetch_and_run(sym):
    """Fetch 3 timeframes, prepare indicators, run backtest. Thread-safe."""
    try:
        t = yf.Ticker(sym)
        raw_d  = t.history(start=D_START,  end=today.strftime("%Y-%m-%d"), interval="1d")
        raw_h  = t.history(start=H_START,  end=today.strftime("%Y-%m-%d"), interval="1h")
        raw_15 = t.history(period="60d",   interval="15m")

        cleaned = []
        for df in [raw_d, raw_h, raw_15]:
            if isinstance(df.columns, pd.MultiIndex):
                df.columns = df.columns.get_level_values(0)
            if df.index.tz is not None:
                df.index = df.index.tz_localize(None)
            df.index = pd.to_datetime(df.index)
            cleaned.append(df[['Open','High','Low','Close','Volume']].dropna())

        d, h, f = cleaned
        if len(d) < 30 or len(h) < 30 or len(f) < 100:
            return sym, None, None, "insufficient_data"

        d = prepare_tf(d, 15, 15, with_ema=True)
        h = prepare_tf(h,  8,  8, with_ema=True)
        f = prepare_tf(f,  8,  8, with_ema=True, with_vol=True)

        trades_df, eq_curve = run_ticker(sym, d, h, f)
        closed = trades_df[trades_df['ExitReason'] != 'Open']
        return sym, closed, eq_curve, "ok"

    except Exception as e:
        return sym, None, None, f"error:{str(e)[:80]}"


# ══════════════════════════════════════════════════════════════════════════════
# PORTFOLIO METRICS
# ══════════════════════════════════════════════════════════════════════════════

def portfolio_metrics(master_df):
    wins = master_df[master_df['TotalPnL'] > 0]
    loss = master_df[master_df['TotalPnL'] <= 0]
    r    = master_df['RMultiple'].values
    gross_profit = wins['TotalPnL'].sum()
    gross_loss   = abs(loss['TotalPnL'].sum())
    pf = gross_profit / gross_loss if gross_loss else np.inf
    pnl_arr = master_df['TotalPnL'].values
    sharpe  = (pnl_arr.mean()/(pnl_arr.std()+1e-9))*np.sqrt(252) if len(pnl_arr)>1 else 0

    return {
        'Total Trades'        : len(master_df),
        'Unique Tickers'      : int(master_df['Ticker'].nunique()),
        'LONG Trades'         : int((master_df['Type']=='LONG').sum()),
        'SHORT Trades'        : int((master_df['Type']=='SHORT').sum()),
        'Winning Trades'      : len(wins),
        'Losing Trades'       : len(loss),
        'Win Rate %'          : round(len(wins)/len(master_df)*100, 2),
        'Expectancy (R)'      : round(r.mean(), 4),
        'Total R'             : round(r.sum(), 4),
        'Std Dev R'           : round(r.std(), 4),
        'Best Trade R'        : round(r.max(), 4),
        'Worst Trade R'       : round(r.min(), 4),
        'Gross Profit $'      : round(gross_profit, 2),
        'Gross Loss $'        : round(-gross_loss, 2),
        'Net P&L $'           : round(master_df['TotalPnL'].sum(), 2),
        'Profit Factor'       : round(pf, 3),
        'Avg Winner $'        : round(wins['TotalPnL'].mean(), 2) if len(wins) else 0,
        'Avg Loser $'         : round(loss['TotalPnL'].mean(), 2) if len(loss) else 0,
        'Sharpe Ratio'        : round(sharpe, 3),
    }

def print_metrics(m):
    print(f"\n{'═'*55}")
    print(f"  PORTFOLIO METRICS — S&P 500 15-MIN STRATEGY")
    print(f"{'═'*55}")
    for k, v in m.items(): print(f"  {k:<26}: {v}")
    print(f"{'═'*55}\n")


# ══════════════════════════════════════════════════════════════════════════════
# PER-TICKER METRICS
# ══════════════════════════════════════════════════════════════════════════════

def per_ticker_metrics(master_df):
    """Compute expectancy and win-rate per ticker for leaderboard."""
    rows = []
    for sym, grp in master_df.groupby('Ticker'):
        wins = grp[grp['TotalPnL'] > 0]
        loss = grp[grp['TotalPnL'] <= 0]
        r    = grp['RMultiple'].values
        gross_p = wins['TotalPnL'].sum()
        gross_l = abs(loss['TotalPnL'].sum())
        rows.append({
            'Ticker'       : sym,
            'Trades'       : len(grp),
            'Win Rate %'   : round(len(wins)/len(grp)*100, 1),
            'Expectancy R' : round(r.mean(), 4),
            'Total R'      : round(r.sum(), 4),
            'Net P&L $'    : round(grp['TotalPnL'].sum(), 2),
            'Profit Factor': round(gross_p/gross_l, 3) if gross_l else 999,
            'Best Trade R' : round(r.max(), 4),
        })
    return pd.DataFrame(rows).sort_values('Expectancy R', ascending=False)


# ══════════════════════════════════════════════════════════════════════════════
# CHARTS
# ══════════════════════════════════════════════════════════════════════════════

def plot_all(master_df, metrics, ticker_df):
    fig = plt.figure(figsize=(20, 14), facecolor='#0d1117')
    fig.suptitle('S&P 500 — 15-Min Multi-Timeframe Strategy  |  Van K. Tharp Framework',
                 color='white', fontsize=14, fontweight='bold', y=0.98)

    gs = gridspec.GridSpec(3, 3, figure=fig,
                           hspace=0.5, wspace=0.38,
                           left=0.06, right=0.97, top=0.93, bottom=0.07)

    def style(ax, title):
        ax.set_facecolor('#161b22')
        ax.set_title(title, color='white', fontsize=11)
        ax.tick_params(colors='#8b949e')
        for sp in ax.spines.values(): sp.set_color('#30363d')
        ax.grid(alpha=0.12, color='#8b949e')

    # 1. R-Multiple distribution histogram (full width)
    ax1 = fig.add_subplot(gs[0, :])
    style(ax1, f'R-Multiple Distribution  |  {len(master_df):,} Trades  |  '
               f'Expectancy: {metrics["Expectancy (R)"]:.4f}R  |  '
               f'Win Rate: {metrics["Win Rate %"]}%')
    r_vals = master_df['RMultiple'].values
    bins = np.linspace(-1.2, max(r_vals)+0.2, 60)
    ax1.hist(r_vals[r_vals > 0],  bins=bins, color='#3fb950', alpha=0.75, label='Winners')
    ax1.hist(r_vals[r_vals <= 0], bins=bins, color='#da3633', alpha=0.75, label='Losers')
    ax1.axvline(0, color='white', lw=1, alpha=0.5)
    ax1.axvline(r_vals.mean(), color='#f0e040', lw=1.5, ls='--',
                label=f'Mean={r_vals.mean():.4f}R')
    ax1.set_xlabel('R-Multiple', color='#8b949e')
    ax1.set_ylabel('Frequency', color='#8b949e')
    ax1.legend(facecolor='#161b22', labelcolor='white', fontsize=9)

    # 2. Signal breakdown
    ax2 = fig.add_subplot(gs[1, 0])
    style(ax2, 'Signals Breakdown')
    sig_counts = master_df['Signal'].value_counts()
    colors = ['#58a6ff','#3fb950','#f0e040','#f0883e','#da3633','#bc8cff']
    ax2.barh(sig_counts.index, sig_counts.values,
             color=colors[:len(sig_counts)], alpha=0.85)
    ax2.set_xlabel('# Trades', color='#8b949e')
    for i, v in enumerate(sig_counts.values):
        ax2.text(v+5, i, str(v), va='center', color='white', fontsize=8)

    # 3. Exit reason breakdown
    ax3 = fig.add_subplot(gs[1, 1])
    style(ax3, 'Exit Reasons')
    ex_counts = master_df['ExitReason'].value_counts()
    ex_colors = {'StopLoss':'#da3633','TrailStop':'#f0883e',
                 'EMAExit':'#58a6ff','EOD':'#8b949e'}
    ax3.bar(ex_counts.index,
            ex_counts.values,
            color=[ex_colors.get(x,'#58a6ff') for x in ex_counts.index],
            alpha=0.85)
    ax3.set_ylabel('# Trades', color='#8b949e')
    ax3.tick_params(axis='x', rotation=15)
    for i, (x, v) in enumerate(zip(ex_counts.index, ex_counts.values)):
        ax3.text(i, v+10, str(v), ha='center', color='white', fontsize=9)

    # 4. Top 20 tickers by expectancy
    ax4 = fig.add_subplot(gs[1, 2])
    style(ax4, 'Top 20 Tickers (Expectancy R)')
    top20 = ticker_df.head(20)
    colors_t = ['#3fb950' if e > 0 else '#da3633' for e in top20['Expectancy R']]
    ax4.barh(top20['Ticker'][::-1], top20['Expectancy R'][::-1],
             color=colors_t[::-1], alpha=0.85)
    ax4.axvline(0, color='white', lw=0.8, alpha=0.5)
    ax4.set_xlabel('Expectancy (R)', color='#8b949e')

    # 5. Long vs Short R-Multiple comparison
    ax5 = fig.add_subplot(gs[2, 0])
    style(ax5, 'Long vs Short R-Distribution')
    longs  = master_df[master_df['Type']=='LONG']['RMultiple'].values
    shorts = master_df[master_df['Type']=='SHORT']['RMultiple'].values
    bins2  = np.linspace(-1.2, 4, 40)
    ax5.hist(longs,  bins=bins2, color='#3fb950', alpha=0.6, label=f'LONG ({len(longs)})')
    ax5.hist(shorts, bins=bins2, color='#da3633', alpha=0.6, label=f'SHORT ({len(shorts)})')
    ax5.axvline(longs.mean(),  color='#3fb950', lw=1.5, ls='--')
    ax5.axvline(shorts.mean(), color='#da3633', lw=1.5, ls='--')
    ax5.set_xlabel('R-Multiple', color='#8b949e')
    ax5.legend(facecolor='#161b22', labelcolor='white', fontsize=8)

    # 6. P&L by ticker (top 30 by net P&L)
    ax6 = fig.add_subplot(gs[2, 1])
    style(ax6, 'Net P&L Top 30 Tickers')
    top30_pnl = ticker_df.nlargest(30, 'Net P&L $')
    c6 = ['#3fb950' if v > 0 else '#da3633' for v in top30_pnl['Net P&L $']]
    ax6.bar(range(len(top30_pnl)), top30_pnl['Net P&L $'].values,
            color=c6, alpha=0.85)
    ax6.set_xticks(range(len(top30_pnl)))
    ax6.set_xticklabels(top30_pnl['Ticker'].values, rotation=90, fontsize=6, color='#8b949e')
    ax6.set_ylabel('Net P&L $', color='#8b949e')
    ax6.yaxis.set_major_formatter(plt.FuncFormatter(lambda x,_: f'${x:,.0f}'))

    # 7. Trade count per ticker (distribution)
    ax7 = fig.add_subplot(gs[2, 2])
    style(ax7, 'Trades per Ticker Distribution')
    trade_counts = master_df.groupby('Ticker').size().values
    ax7.hist(trade_counts, bins=30, color='#58a6ff', alpha=0.8)
    ax7.axvline(trade_counts.mean(), color='#f0e040', lw=1.5, ls='--',
                label=f'Mean={trade_counts.mean():.1f}')
    ax7.set_xlabel('# Trades per Ticker', color='#8b949e')
    ax7.set_ylabel('# Tickers', color='#8b949e')
    ax7.legend(facecolor='#161b22', labelcolor='white', fontsize=8)

    fig.savefig('output/strategy_performance.png', dpi=150, bbox_inches='tight',
                facecolor='#0d1117')
    plt.close(fig)
    print("  ✓ Chart → output/strategy_performance.png")


# ══════════════════════════════════════════════════════════════════════════════
# EXCEL EXPORT  (4 sheets)
# ══════════════════════════════════════════════════════════════════════════════

def export_excel(master_df, metrics, ticker_df):
    path = "output/trades_journal.xlsx"
    wb   = openpyxl.Workbook()

    hdr_fill  = PatternFill("solid", fgColor="1F4E79")
    hdr_font  = Font(bold=True, color="FFFFFF", size=11)
    win_fill  = PatternFill("solid", fgColor="E2EFDA")
    loss_fill = PatternFill("solid", fgColor="FADADD")
    neu_fill  = PatternFill("solid", fgColor="F2F2F2")
    center    = Alignment(horizontal='center', vertical='center')
    border    = Border(left=Side(style='thin'),  right=Side(style='thin'),
                       top=Side(style='thin'),   bottom=Side(style='thin'))

    def add_header_row(ws, row_num, headers):
        for j, h in enumerate(headers, 1):
            c = ws.cell(row_num, j, h)
            c.fill = hdr_fill; c.font = hdr_font
            c.alignment = center; c.border = border

    def banner(ws, text, cols="A:O"):
        ws.merge_cells(f"A1:{cols.split(':')[1]}1")
        ws["A1"] = text
        ws["A1"].font = Font(bold=True, size=13, color="FFFFFF")
        ws["A1"].fill = PatternFill("solid", fgColor="1F4E79")
        ws["A1"].alignment = center
        ws.row_dimensions[1].height = 26
        ws.sheet_view.showGridLines = False

    # ── Sheet 1: Master Trade Journal ──────────────────────────────────────
    ws1 = wb.active; ws1.title = "Trade Journal"
    banner(ws1, f"S&P 500  |  15-Min Multi-TF Strategy  |  "
                f"{len(master_df):,} Trades across {metrics['Unique Tickers']} Tickers", "A:O")

    headers = ['#','Ticker','Type','Signal','Entry Time','Entry $','Stop $',
               'Target $','Shares','Risk $','Exit $','Exit Time',
               'P&L $','R-Multiple','Exit Reason']
    add_header_row(ws1, 2, headers)
    ws1.row_dimensions[2].height = 18

    col_map = ['Ticker','Type','Signal','EntryTime','EntryPrice','StopLoss',
               'Target','Shares','RiskAmt','ExitPrice','ExitTime',
               'TotalPnL','RMultiple','ExitReason']

    for rn, (_, row) in enumerate(master_df.iterrows(), 3):
        fill = win_fill if row['TotalPnL'] > 0 else loss_fill
        ws1.cell(rn, 1, rn-2).fill = fill
        for j, col in enumerate(col_map, 2):
            val = row.get(col, '')
            if isinstance(val, float) and pd.isna(val): val = ''
            c = ws1.cell(rn, j, value=val)
            c.fill = fill; c.alignment = center; c.border = border
            if col in ('TotalPnL','RMultiple','EntryPrice','ExitPrice',
                       'StopLoss','Target','RiskAmt','Shares'):
                c.number_format = '#,##0.00'
        if rn % 500 == 0:
            print(f"  Excel writing... {rn}/{len(master_df)+2}")

    widths = [6,7,7,20,20,12,12,12,9,10,12,20,12,12,14]
    for i, w in enumerate(widths, 1):
        ws1.column_dimensions[get_column_letter(i)].width = w

    # ── Sheet 2: Portfolio Metrics ─────────────────────────────────────────
    ws2 = wb.create_sheet("Portfolio Metrics")
    banner(ws2, "Portfolio Performance Metrics — Van K. Tharp Framework", "A:C")
    ws2.sheet_view.showGridLines = False
    row = 2
    for k, v in metrics.items():
        c_k = ws2.cell(row, 1, k); c_k.font = Font(bold=True); c_k.border = border
        c_v = ws2.cell(row, 2, v); c_v.border = border; c_v.alignment = center
        if isinstance(v, float): c_v.number_format = '#,##0.00'
        if k in ('Net Return %','Expectancy (R)','Profit Factor','Sharpe Ratio','Win Rate %'):
            c_v.fill = win_fill if (v or 0) >= 0 else loss_fill
        row += 1
    ws2.column_dimensions['A'].width = 26
    ws2.column_dimensions['B'].width = 18

    # ── Sheet 3: Per-Ticker Leaderboard ───────────────────────────────────
    ws3 = wb.create_sheet("Per-Ticker Leaderboard")
    banner(ws3, "Per-Ticker Performance Leaderboard (sorted by Expectancy R)", "A:H")
    t_hdrs = ['Ticker','Trades','Win Rate %','Expectancy R',
              'Total R','Net P&L $','Profit Factor','Best Trade R']
    add_header_row(ws3, 2, t_hdrs)
    for rn, (_, row) in enumerate(ticker_df.iterrows(), 3):
        fill = win_fill if row['Expectancy R'] > 0 else loss_fill
        for j, col in enumerate(t_hdrs, 1):
            c = ws3.cell(rn, j, row.get(col, row.get(col.replace(' ','_'),'')))
            c.fill = fill; c.alignment = center; c.border = border
            if col not in ('Ticker',): c.number_format = '#,##0.00'
    for i, w in enumerate([8,8,12,14,12,14,14,14], 1):
        ws3.column_dimensions[get_column_letter(i)].width = w

    # ── Sheet 4: Entry Checklist ───────────────────────────────────────────
    ws4 = wb.create_sheet("Entry Checklist")
    banner(ws4, "PRE-TRADE ENTRY CHECKLIST — Print & Review Before Every Trade", "A:D")
    checklist = [
        ("DAILY TIMEFRAME", [
            "☐ LONG: Price above daily Support (rolling 15-bar low)",
            "☐ SHORT: Price below daily Resistance (rolling 15-bar high)",
            "☐ Daily ATR value noted for reference",
        ]),
        ("HOURLY TIMEFRAME", [
            "☐ Identify hourly S/R (rolling 8-bar high/low)",
            "☐ Entry price within 2.5% of hourly S/R zone",
            "☐ Hourly EMA21 trending with trade direction (or Daily EMA qualifies)",
            "☐ Note hourly ATR for trailing stop sizing",
        ]),
        ("15-MIN ENTRY SIGNAL — choose one", [
            "☐ Bullish Engulfing: current bull candle body > 1.2× prior bear body",
            "☐ Bearish Engulfing: current bear candle body > 1.2× prior bull body",
            "☐ Inside Bar Upside Breakout (LONG) / Downside Breakout (SHORT)",
            "☐ EMA21 Bounce: bar dips to EMA21, closes back above (LONG)",
            "☐ EMA21 Reject: bar pokes above EMA21, closes back below (SHORT)",
            "☐ Volume > 1.1× 20-bar average (confirmation)",
        ]),
        ("POSITION SIZING — Van K. Tharp CPR", [
            "☐ Stop: min(Hourly Sup − HourlyATR, DailySup)×0.999 for LONG",
            "☐ Stop: max(Hourly Res + HourlyATR, DailyRes)×1.001 for SHORT",
            "☐ Risk Amount = Account Equity × 1%",
            "☐ Shares = Risk Amount ÷ (Entry − Stop Loss)",
            "☐ Confirm: Stop Distance is between $0.05 and 3% of price",
        ]),
        ("EXIT PLAN — SET BEFORE ENTRY", [
            "☐ Target 1 = Hourly Resistance (or Entry + 1.8× risk distance)",
            "☐ At Target 1: exit 50% of position",
            "☐ Trail remaining 50% using 1× Hourly ATR (ratchet only)",
            "☐ Emergency exit: hourly EMA21 crosses EMA50 against trade",
            "☐ R:R ≥ 1.8 confirmed before placing order",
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
    for i, w in enumerate([4, 45, 30, 12], 1):
        ws4.column_dimensions[get_column_letter(i)].width = w

    wb.save(path)
    print(f"  ✓ Excel → {path}")


# ══════════════════════════════════════════════════════════════════════════════
# MAIN
# ══════════════════════════════════════════════════════════════════════════════

if __name__ == "__main__":
    print("=" * 65)
    print("  S&P 500  |  15-MIN MULTI-TF TREND FOLLOWING  |  v3.0")
    print(f"  Risk/Trade: {BASE_RISK_PCT*100:.1f}%  |  "
          f"Initial Equity: ${INITIAL_EQUITY:,}  |  "
          f"Confluence: {CONFLUENCE_PCT*100:.1f}%")
    print("=" * 65)

    # 1. Get tickers
    sp500 = get_sp500_tickers()

    # 2. Run all tickers in parallel
    print(f"\n[BACKTEST] Running {len(sp500)} tickers with {MAX_WORKERS} threads...")
    all_trades    = []
    eq_curves_map = {}
    failed        = []
    total_closed  = 0
    t0            = time.time()

    with ThreadPoolExecutor(max_workers=MAX_WORKERS) as executor:
        futures = {executor.submit(fetch_and_run, sym): sym for sym in sp500}
        done = 0
        for future in as_completed(futures):
            sym, closed, eq_curve, status = future.result()
            done += 1
            if closed is not None and len(closed) > 0:
                all_trades.append(closed)
                eq_curves_map[sym] = eq_curve
                total_closed += len(closed)
            elif status not in ("ok", "insufficient_data"):
                failed.append((sym, status))
            if done % 50 == 0 or done == len(sp500):
                print(f"  [{done:>3}/{len(sp500)}] trades: {total_closed:>5} | "
                      f"tickers w/ trades: {len(eq_curves_map):>3} | "
                      f"elapsed: {time.time()-t0:.0f}s")

    print(f"\n✓ Completed in {time.time()-t0:.0f}s — {total_closed} total trades")
    if failed:
        print(f"  ⚠  {len(failed)} tickers failed: {[s for s,_ in failed[:5]]}")

    # 3. Build master journal
    master = pd.concat(all_trades, ignore_index=True)
    master = master.sort_values('EntryTime').reset_index(drop=True)
    print(f"  Master journal: {len(master):,} trades | "
          f"{master['Ticker'].nunique()} tickers")

    # 4. Metrics
    metrics   = portfolio_metrics(master)
    ticker_df = per_ticker_metrics(master)
    print_metrics(metrics)

    # 5. Outputs
    print("[EXPORT] Saving outputs...")
    export_excel(master, metrics, ticker_df)
    plot_all(master, metrics, ticker_df)

    print("\n✅ ALL DONE — check output/ folder:")
    print("   trades_journal.xlsx   (Trade Journal | Metrics | Leaderboard | Checklist)")
    print("   strategy_performance.png")
    print("=" * 65)
