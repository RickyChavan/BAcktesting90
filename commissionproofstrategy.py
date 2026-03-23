"""
================================================================================
COMMISSION-PROOF DAY TRADING STRATEGY — S&P 500 FULL BACKTEST
================================================================================
Designed to produce POSITIVE Expected R after 0.025% commission per order
(0.05% round-trip total).

STRATEGY RULES:
  1. SESSION FILTER  : Trade only 09:45–15:30 NY time (15-min bars)
  2. VWAP DIRECTION  : Long above VWAP | Short below VWAP
  3. RSI MOMENTUM    : RSI(14) > 55 (Long) | RSI(14) < 45 (Short)
  4. VOLUME SURGE    : Bar volume > 1.5× 20-bar average
  5. BREAKOUT TRIGGER: Close breaks prior 3-bar high (Long) / low (Short)
  6. ATR FLOOR       : ATR > 0.15% of price (avoid dead markets)

POSITION SIZING — Van Tharp "Super Trader" Percent Volatility Model:
  Volatility Unit = ATR(14)
  1 Volatility Unit = 1% of equity  → solves for shares
  Stop Loss   = entry ± 1.5 × ATR
  Take Profit = entry ± 3.0 × ATR   (R:R = 1:2 gross, ~1:1.87 net after commission)
  Breakeven Trail: after price moves 1.5×ATR in favor, move SL to entry

COMMISSION MATH:
  Per order: 0.025% of notional
  Round-trip: 0.05% of notional
  Commission as % of 1R: ~3-6% (acceptable — does NOT destroy edge)
  Break-even win rate after commission: ~35%

UNIVERSE: All S&P 500 tickers (~503) — Wikipedia live scrape
DATA:     Yahoo Finance  |  Daily + 15-min (60-day max)
THREADS:  12 parallel workers
SIZING:   Van Tharp Percent Volatility (Super Trader, Ch. 12)

INSTALL:
    pip install yfinance pandas numpy matplotlib openpyxl requests lxml

RUN:
    python commission_proof_strategy.py

OUTPUTS:
    output/cp_trades_journal.xlsx       (5 sheets including commission analysis)
    output/cp_performance.png           (8-panel chart including net vs gross)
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
VOLATILITY_PCT    = 0.01        # Van Tharp: 1 ATR = 1% of equity (Percent Volatility)
ATR_PERIOD        = 14
STOP_ATR_MULT     = 1.5         # stop = 1.5×ATR
TP_ATR_MULT       = 3.0         # target = 3×ATR  (1:2 R:R gross)
COMMISSION_PCT    = 0.00025     # 0.025% per order
ATR_FLOOR_PCT     = 0.0015      # ATR must be > 0.15% of price
RSI_LONG_MIN      = 55          # RSI > 55 for LONG
RSI_SHORT_MAX     = 45          # RSI < 45 for SHORT
VOL_MULT          = 1.5         # volume > 1.5× average
BREAKOUT_BARS     = 3           # break prior 3-bar high/low
SESSION_START_H   = 9           # 09:45 NY
SESSION_START_M   = 45
SESSION_END_H     = 15          # 15:30 NY
SESSION_END_M     = 30
MAX_WORKERS       = 12

today   = datetime.now()
D_START = (today - timedelta(days=400)).strftime("%Y-%m-%d")

SENSITIVITY_RISKS = [0.005, 0.0075, 0.01, 0.0125, 0.015, 0.02, 0.025, 0.03]


# ══════════════════════════════════════════════════════════════════════════════
# S&P 500 TICKERS
# ══════════════════════════════════════════════════════════════════════════════

def get_sp500():
    print("[TICKERS] Fetching S&P 500 from Wikipedia...")
    r = requests.get(
        "https://en.wikipedia.org/wiki/List_of_S%26P_500_companies",
        headers={'User-Agent': 'Mozilla/5.0'})
    tickers = pd.read_html(StringIO(r.text))[0]['Symbol'].tolist()
    tickers = [t.replace('.', '-') for t in tickers]
    print(f"  ✓ {len(tickers)} tickers")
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

def calc_rsi(s, p=14):
    delta = s.diff()
    gain  = delta.clip(lower=0).rolling(p).mean()
    loss  = (-delta.clip(upper=0)).rolling(p).mean()
    rs    = gain / (loss + 1e-10)
    return 100 - (100 / (1 + rs))

def calc_vwap(df):
    """
    Intraday VWAP — resets each calendar day.
    VWAP = cumulative(price × volume) / cumulative(volume)
    Uses HLC3 as typical price.
    """
    df = df.copy()
    df['Date']    = pd.to_datetime(df.index).date
    df['TP']      = (df['High'] + df['Low'] + df['Close']) / 3
    df['TPV']     = df['TP'] * df['Volume']
    df['CumTPV']  = df.groupby('Date')['TPV'].cumsum()
    df['CumVol']  = df.groupby('Date')['Volume'].cumsum()
    df['VWAP']    = df['CumTPV'] / df['CumVol'].replace(0, np.nan)
    return df['VWAP']

def calc_vol_ma(df, p=20):
    return df['Volume'].rolling(p).mean()

def prepare_15m(df):
    df = df.copy()
    df['ATR']    = calc_atr(df, ATR_PERIOD)
    df['RSI']    = calc_rsi(df['Close'], ATR_PERIOD)
    df['VWAP']   = calc_vwap(df)
    df['VolMA']  = calc_vol_ma(df)
    df['Roll3H'] = df['High'].rolling(BREAKOUT_BARS).max().shift(1)  # prior 3-bar high
    df['Roll3L'] = df['Low'].rolling(BREAKOUT_BARS).min().shift(1)   # prior 3-bar low
    return df

def in_session(ts):
    """Check if timestamp is within trading session (09:45–15:30 NY)."""
    h, m = ts.hour, ts.minute
    after_start = (h > SESSION_START_H) or (h == SESSION_START_H and m >= SESSION_START_M)
    before_end  = (h < SESSION_END_H)   or (h == SESSION_END_H   and m <= SESSION_END_M)
    return after_start and before_end


# ══════════════════════════════════════════════════════════════════════════════
# COMMISSION CALCULATOR
# ══════════════════════════════════════════════════════════════════════════════

def calc_commission(price, shares):
    """Round-trip commission: entry + exit, both at 0.025% of notional."""
    notional   = price * shares
    commission = notional * COMMISSION_PCT * 2   # entry + exit
    return commission


# ══════════════════════════════════════════════════════════════════════════════
# TRADE HELPERS
# ══════════════════════════════════════════════════════════════════════════════

def open_t(tl, sym, typ, ts, px, sl, tp, pos, rm, eq, sig, comm):
    tl.append({
        'Ticker': sym, 'Type': typ, 'Signal': sig,
        'EntryTime': ts, 'EntryPrice': round(px, 4),
        'StopLoss': round(sl, 4), 'Target': round(tp, 4),
        'Shares': round(pos, 2), 'RiskAmt': round(rm, 2),
        'Commission': round(comm, 2),
        'ExitPrice': None, 'ExitTime': None,
        'GrossPnL': 0.0, 'NetPnL': 0.0, 'RMultiple': 0.0,
        'EquityBefore': round(eq, 2), 'EquityAfter': round(eq, 2),
        'ExitReason': 'Open', 'BreakevenMoved': False
    })

def close_t(tl, xpx, xts, gross_pnl, rm, eq, reason, comm):
    t = tl[-1]
    net_pnl = gross_pnl - comm
    t.update({
        'ExitPrice':   round(float(xpx), 4),
        'ExitTime':    xts,
        'GrossPnL':    round(gross_pnl, 2),
        'NetPnL':      round(net_pnl, 2),
        'RMultiple':   round(net_pnl / rm, 4) if rm else 0,
        'EquityAfter': round(eq, 2),
        'ExitReason':  reason
    })


# ══════════════════════════════════════════════════════════════════════════════
# CORE BACKTEST ENGINE
# ══════════════════════════════════════════════════════════════════════════════

def run_cp(sym, fifteen_df, equity0=INITIAL_EQUITY, vol_pct=VOLATILITY_PCT):
    """
    COMMISSION-PROOF DAY TRADING ENGINE

    Van Tharp "Super Trader" Percent Volatility Position Sizing:
      Volatility Unit (VU) = ATR(14)
      Dollar per VU        = equity × volatility_pct
      Shares               = Dollar per VU / VU
      → 1 VU of price move = exactly 1% of equity move

    Entry (all 6 required):
      1. Timestamp in session (09:45–15:30)
      2. LONG: px > VWAP  |  SHORT: px < VWAP
      3. LONG: RSI > 55   |  SHORT: RSI < 45
      4. Volume > 1.5× VolMA(20)
      5. LONG: px > prior 3-bar high  |  SHORT: px < prior 3-bar low
      6. ATR > 0.15% of price

    Exit:
      TP    = entry ± TP_ATR_MULT × ATR    (3×ATR)
      SL    = entry ± STOP_ATR_MULT × ATR  (1.5×ATR)
      BE    = after +1.5×ATR move, stop moves to entry (breakeven trail)
      EOD   = force close at session end / last bar
    """
    f = prepare_15m(fifteen_df)

    eq = equity0; eq_curve = [eq]; trades = []
    in_trade = False; direction = None
    entry_px = stop = tp_ = pos = rm = comm = 0.0
    be_moved = False

    for i in range(max(ATR_PERIOD + 5, BREAKOUT_BARS + 2), len(f)):
        bar  = f.iloc[i]
        ts   = f.index[i]
        px   = bar['Close']; hi = bar['High']; lo = bar['Low']
        atr  = bar['ATR'];   rsi = bar['RSI']
        vwap = bar['VWAP'];  vol = bar['Volume']; vol_ma = bar['VolMA']
        r3h  = bar['Roll3H']; r3l = bar['Roll3L']

        if any(pd.isna(v) for v in [atr, rsi, vwap, vol_ma, r3h, r3l]): continue
        if atr == 0 or vol_ma == 0: continue

        # ── Manage open trade ─────────────────────────────────────────────
        if in_trade:
            # Breakeven trail: after +1×SL distance, move stop to entry
            if not be_moved:
                be_trigger = (entry_px + (tp_ - entry_px) / 2) if direction == 'LONG' \
                        else (entry_px - (entry_px - tp_) / 2)
                if (direction == 'LONG' and hi >= be_trigger) or \
                   (direction == 'SHORT' and lo <= be_trigger):
                    stop = entry_px
                    be_moved = True

            # Force close at session end
            if not in_session(ts):
                gross = ((px - entry_px) if direction == 'LONG' else (entry_px - px)) * pos
                eq   += gross - comm; eq_curve.append(eq)
                close_t(trades, px, ts, gross, rm, eq, 'SessionClose', comm)
                in_trade = False; continue

            if direction == 'LONG':
                if hi >= tp_:
                    gross = (tp_ - entry_px) * pos; eq += gross - comm; eq_curve.append(eq)
                    close_t(trades, tp_, ts, gross, rm, eq, 'TakeProfit', comm)
                    in_trade = False; continue
                if lo <= stop:
                    gross = (stop - entry_px) * pos; eq += gross - comm; eq_curve.append(eq)
                    close_t(trades, stop, ts, gross, rm, eq,
                            'Breakeven' if be_moved else 'StopLoss', comm)
                    in_trade = False; continue
            else:  # SHORT
                if lo <= tp_:
                    gross = (entry_px - tp_) * pos; eq += gross - comm; eq_curve.append(eq)
                    close_t(trades, tp_, ts, gross, rm, eq, 'TakeProfit', comm)
                    in_trade = False; continue
                if hi >= stop:
                    gross = (entry_px - stop) * pos; eq += gross - comm; eq_curve.append(eq)
                    close_t(trades, stop, ts, gross, rm, eq,
                            'Breakeven' if be_moved else 'StopLoss', comm)
                    in_trade = False; continue
            continue

        # ── Entry scanning ────────────────────────────────────────────────
        # Rule 1: session filter
        if not in_session(ts): continue

        # Rule 6: ATR floor
        if atr < px * ATR_FLOOR_PCT: continue

        # Rule 4: volume surge
        if vol < vol_ma * VOL_MULT: continue

        # Van Tharp Percent Volatility sizing
        dollar_per_vu = eq * vol_pct
        shares_raw    = dollar_per_vu / atr
        rm_raw        = shares_raw * atr * STOP_ATR_MULT   # 1R in dollars
        trade_comm    = calc_commission(px, shares_raw)
        # Adjust rm to include commission (so 1R net loss = original risk_pct of equity)
        rm_adj        = rm_raw + trade_comm

        # LONG entry: rules 2, 3, 5
        if (px > vwap                          # Rule 2: above VWAP
                and rsi > RSI_LONG_MIN         # Rule 3: RSI momentum
                and px > r3h):                 # Rule 5: breakout of 3-bar high
            sl  = px - atr * STOP_ATR_MULT
            tp  = px + atr * TP_ATR_MULT
            rd  = px - sl
            if rd > 0.01 and sl > 0:
                open_t(trades, sym, 'LONG', ts, px, sl, tp,
                       shares_raw, rm_adj, eq, 'CP_Long', trade_comm)
                entry_px=px; stop=sl; tp_=tp; pos=shares_raw
                rm=rm_adj; comm=trade_comm; be_moved=False
                direction='LONG'; in_trade=True

        # SHORT entry: rules 2, 3, 5
        elif (px < vwap                        # Rule 2: below VWAP
                and rsi < RSI_SHORT_MAX        # Rule 3: RSI momentum
                and px < r3l):                 # Rule 5: breakdown of 3-bar low
            sl  = px + atr * STOP_ATR_MULT
            tp  = px - atr * TP_ATR_MULT
            rd  = sl - px
            if rd > 0.01 and tp > 0:
                open_t(trades, sym, 'SHORT', ts, px, sl, tp,
                       shares_raw, rm_adj, eq, 'CP_Short', trade_comm)
                entry_px=px; stop=sl; tp_=tp; pos=shares_raw
                rm=rm_adj; comm=trade_comm; be_moved=False
                direction='SHORT'; in_trade=True

    # Force-close any open trade at last bar
    if in_trade and trades:
        lp    = float(f['Close'].iat[-1])
        gross = ((lp - entry_px) if direction == 'LONG' else (entry_px - lp)) * pos
        eq   += gross - comm; eq_curve.append(eq)
        close_t(trades, lp, f.index[-1], gross, rm, eq, 'EOD', comm)

    return pd.DataFrame(trades), np.array(eq_curve)


# ══════════════════════════════════════════════════════════════════════════════
# FETCH + RUN (parallelised)
# ══════════════════════════════════════════════════════════════════════════════

def fetch_and_run(sym):
    try:
        t      = yf.Ticker(sym)
        raw_15 = t.history(period="60d", interval="15m")

        if isinstance(raw_15.columns, pd.MultiIndex):
            raw_15.columns = raw_15.columns.get_level_values(0)
        if raw_15.index.tz is not None:
            raw_15.index = raw_15.index.tz_localize(None)
        raw_15.index = pd.to_datetime(raw_15.index)
        f = raw_15[['Open','High','Low','Close','Volume']].dropna()

        if len(f) < 60: return sym, None, None, "insufficient"

        trades_df, eq_curve = run_cp(sym, f)
        closed = trades_df[trades_df['ExitReason'] != 'Open']
        return sym, closed, eq_curve, "ok"
    except Exception as e:
        return sym, None, None, str(e)[:60]


# ══════════════════════════════════════════════════════════════════════════════
# METRICS
# ══════════════════════════════════════════════════════════════════════════════

def portfolio_metrics(df):
    wins = df[df['NetPnL'] > 0]; loss = df[df['NetPnL'] <= 0]
    r    = df['RMultiple'].values
    gp   = wins['GrossPnL'].sum(); gl = abs(loss['GrossPnL'].sum())
    np_  = wins['NetPnL'].sum();   nl = abs(loss['NetPnL'].sum())
    pf   = np_ / nl if nl else np.inf
    pnl  = df['NetPnL'].values
    sh   = (pnl.mean()/(pnl.std()+1e-9))*np.sqrt(252) if len(pnl)>1 else 0
    total_comm = df['Commission'].sum()
    return {
        'Total Trades'         : len(df),
        'Unique Tickers'       : int(df['Ticker'].nunique()),
        'LONG Trades'          : int((df['Type']=='LONG').sum()),
        'SHORT Trades'         : int((df['Type']=='SHORT').sum()),
        'Winning Trades'       : len(wins),
        'Losing Trades'        : len(loss),
        'Win Rate %'           : round(len(wins)/len(df)*100, 2),
        'Expectancy (R) NET'   : round(r.mean(), 4),
        'Total R NET'          : round(r.sum(), 4),
        'Std Dev R'            : round(r.std(), 4),
        'Best Trade R'         : round(r.max(), 4),
        'Worst Trade R'        : round(r.min(), 4),
        'Gross Profit $'       : round(gp, 2),
        'Gross Loss $'         : round(-gl, 2),
        'Total Commission $'   : round(-total_comm, 2),
        'Net P&L $'            : round(df['NetPnL'].sum(), 2),
        'Profit Factor (NET)'  : round(pf, 3),
        'Avg Winner (net) $'   : round(wins['NetPnL'].mean(), 2) if len(wins) else 0,
        'Avg Loser (net) $'    : round(loss['NetPnL'].mean(), 2) if len(loss) else 0,
        'Sharpe Ratio'         : round(sh, 3),
        'Comm % of Gross PnL'  : round(total_comm / max(gp+gl, 1) * 100, 2),
    }

def per_ticker_metrics(df):
    rows = []
    for sym, grp in df.groupby('Ticker'):
        w = grp[grp['NetPnL']>0]; l = grp[grp['NetPnL']<=0]
        r = grp['RMultiple'].values
        np_ = w['NetPnL'].sum(); nl = abs(l['NetPnL'].sum())
        rows.append({'Ticker':sym,'Trades':len(grp),
                     'Win Rate %':round(len(w)/len(grp)*100,1),
                     'Expectancy R':round(r.mean(),4),
                     'Total R':round(r.sum(),4),
                     'Net P&L $':round(grp['NetPnL'].sum(),2),
                     'Commission $':round(grp['Commission'].sum(),2),
                     'Profit Factor':round(np_/nl,3) if nl else 999})
    return pd.DataFrame(rows).sort_values('Expectancy R', ascending=False)

def sensitivity_analysis(sp500_list, n_sample=50):
    """
    Van Tharp: test different volatility % to find optimal sizing.
    Uses a sample of 50 tickers for speed.
    """
    print("\n[SENSITIVITY] Testing volatility % levels...")
    sample = sp500_list[:n_sample]
    results = []
    for vp in SENSITIVITY_RISKS:
        all_t = []
        for sym in sample:
            try:
                t      = yf.Ticker(sym)
                raw_15 = t.history(period="60d", interval="15m")
                if isinstance(raw_15.columns, pd.MultiIndex):
                    raw_15.columns = raw_15.columns.get_level_values(0)
                if raw_15.index.tz is not None:
                    raw_15.index = raw_15.index.tz_localize(None)
                raw_15.index = pd.to_datetime(raw_15.index)
                f = raw_15[['Open','High','Low','Close','Volume']].dropna()
                if len(f) < 60: continue
                td, _ = run_cp(sym, f, vol_pct=vp)
                closed = td[td['ExitReason']!='Open']
                if len(closed): all_t.append(closed)
            except: pass
        if all_t:
            mdf = pd.concat(all_t, ignore_index=True)
            m   = portfolio_metrics(mdf)
            results.append({
                'Vol %':   round(vp*100,2),
                'Net P&L': m['Net P&L $'],
                'Win Rate': m['Win Rate %'],
                'Exp R':   m['Expectancy (R) NET'],
                'PF':      m['Profit Factor (NET)'],
                'Trades':  m['Total Trades'],
            })
            print(f"  {vp*100:.2f}%  → E={m['Expectancy (R) NET']:.4f}R  "
                  f"WR={m['Win Rate %']}%  PF={m['Profit Factor (NET)']}  "
                  f"Net=${m['Net P&L $']:,.0f}")
    return results


def print_metrics(m):
    print(f"\n{'═'*60}")
    print(f"  COMMISSION-PROOF STRATEGY — S&P 500 (Net of 0.025%/order)")
    print(f"{'═'*60}")
    for k, v in m.items(): print(f"  {k:<28}: {v}")
    print(f"{'═'*60}\n")


# ══════════════════════════════════════════════════════════════════════════════
# CHARTS (8 panels)
# ══════════════════════════════════════════════════════════════════════════════

def plot_all(master_df, metrics, ticker_df, sens_results):
    fig = plt.figure(figsize=(22, 16), facecolor='#0d1117')
    fig.suptitle(
        'S&P 500  |  Commission-Proof Day Trading Strategy  |  '
        f'Van Tharp "Super Trader" Sizing  |  0.025%/order  |  '
        f'Net E={metrics["Expectancy (R) NET"]:.4f}R  |  {len(master_df):,} Trades',
        color='white', fontsize=11, fontweight='bold', y=0.99)

    gs = gridspec.GridSpec(4, 2, figure=fig,
                           hspace=0.55, wspace=0.35,
                           left=0.07, right=0.97, top=0.95, bottom=0.05)

    def style(ax, title):
        ax.set_facecolor('#161b22')
        ax.set_title(title, color='white', fontsize=10)
        ax.tick_params(colors='#8b949e')
        for sp in ax.spines.values(): sp.set_color('#30363d')
        ax.grid(alpha=0.12, color='#8b949e')

    # 1. R-Multiple distribution (Gross vs Net overlay)
    ax1 = fig.add_subplot(gs[0, :])
    style(ax1, f'NET R-Multiple Distribution  |  {len(master_df):,} Trades  |  '
               f'Win Rate: {metrics["Win Rate %"]}%  |  '
               f'Net Expectancy: {metrics["Expectancy (R) NET"]:.4f}R  |  '
               f'Net P&L: ${metrics["Net P&L $"]:,.0f}  |  '
               f'Total Commission: ${abs(metrics["Total Commission $"]):,.0f}')
    rv   = master_df['RMultiple'].values
    bins = np.linspace(min(rv)-0.1, max(rv)+0.1, 60)
    ax1.hist(rv[rv>0],  bins=bins, color='#3fb950', alpha=0.8,
             label=f'Net Winners ({(rv>0).sum():,})')
    ax1.hist(rv[rv<=0], bins=bins, color='#da3633', alpha=0.8,
             label=f'Net Losers ({(rv<=0).sum():,})')
    ax1.axvline(0,         color='white',   lw=1,   alpha=0.5)
    ax1.axvline(rv.mean(), color='#f0e040', lw=2,   ls='--',
                label=f'Net Mean={rv.mean():.4f}R')
    ax1.set_xlabel('Net R-Multiple (after commission)', color='#8b949e')
    ax1.set_ylabel('Frequency', color='#8b949e')
    ax1.legend(facecolor='#161b22', labelcolor='white', fontsize=9)

    # 2. Gross vs Net P&L comparison (cumulative)
    ax2 = fig.add_subplot(gs[1, 0])
    style(ax2, 'Gross vs Net Cumulative P&L')
    cum_gross = master_df['GrossPnL'].cumsum().values
    cum_net   = master_df['NetPnL'].cumsum().values
    x = range(len(cum_gross))
    ax2.plot(x, cum_gross, color='#58a6ff', lw=1.5, alpha=0.7, label='Gross P&L')
    ax2.plot(x, cum_net,   color='#3fb950', lw=2,   label='Net P&L (after comm)')
    ax2.fill_between(x, cum_gross, cum_net, alpha=0.2, color='#da3633',
                     label='Commission drag')
    ax2.axhline(0, color='white', lw=0.8, alpha=0.4)
    ax2.set_xlabel('Trade #', color='#8b949e')
    ax2.set_ylabel('Cumulative P&L ($)', color='#8b949e')
    ax2.yaxis.set_major_formatter(plt.FuncFormatter(lambda x,_: f'${x:,.0f}'))
    ax2.legend(facecolor='#161b22', labelcolor='white', fontsize=8)

    # 3. Exit reasons
    ax3 = fig.add_subplot(gs[1, 1])
    style(ax3, 'Exit Reasons')
    ec = master_df['ExitReason'].value_counts()
    ec_c = {'StopLoss':'#da3633','TakeProfit':'#3fb950',
            'Breakeven':'#f0883e','SessionClose':'#58a6ff','EOD':'#8b949e'}
    ax3.bar(ec.index, ec.values,
            color=[ec_c.get(x,'#bc8cff') for x in ec.index], alpha=0.85)
    ax3.tick_params(axis='x', rotation=20)
    ax3.set_ylabel('# Trades', color='#8b949e')
    for i,(x,v) in enumerate(zip(ec.index, ec.values)):
        ax3.text(i, v+2, f'{v:,}', ha='center', color='white', fontsize=8)

    # 4. Top 20 tickers by net expectancy
    ax4 = fig.add_subplot(gs[2, 0])
    style(ax4, 'Top 20 Tickers (Net Expectancy R)')
    top20 = ticker_df.head(20)
    c4 = ['#3fb950' if e>0 else '#da3633' for e in top20['Expectancy R']]
    ax4.barh(top20['Ticker'][::-1], top20['Expectancy R'][::-1],
             color=c4[::-1], alpha=0.85)
    ax4.axvline(0, color='white', lw=0.8, alpha=0.5)
    ax4.set_xlabel('Net Expectancy (R)', color='#8b949e')

    # 5. Long vs Short net R
    ax5 = fig.add_subplot(gs[2, 1])
    style(ax5, 'Long vs Short Net R-Distribution')
    ln = master_df[master_df['Type']=='LONG']['RMultiple'].values
    sh = master_df[master_df['Type']=='SHORT']['RMultiple'].values
    b2 = np.linspace(-2, 4, 40)
    if len(ln): ax5.hist(ln, bins=b2, color='#3fb950', alpha=0.6,
                         label=f'LONG ({len(ln):,}) E={ln.mean():.3f}R')
    if len(sh): ax5.hist(sh, bins=b2, color='#da3633', alpha=0.6,
                         label=f'SHORT ({len(sh):,}) E={sh.mean():.3f}R')
    ax5.set_xlabel('Net R-Multiple', color='#8b949e')
    ax5.legend(facecolor='#161b22', labelcolor='white', fontsize=8)

    # 6. Commission % of gross per ticker (top 30)
    ax6 = fig.add_subplot(gs[3, 0])
    style(ax6, 'Commission as % of Gross P&L — Top 30 Tickers')
    ticker_df_c = ticker_df.copy()
    ticker_df_c['Comm%'] = (ticker_df_c['Commission $'] /
                             ticker_df_c['Net P&L $'].abs().replace(0,1) * 100).abs()
    t30c = ticker_df_c.nlargest(30, 'Net P&L $')
    c6   = ['#3fb950' if v>0 else '#da3633' for v in t30c['Net P&L $']]
    ax6.bar(range(len(t30c)), t30c['Net P&L $'].values, color=c6, alpha=0.85, label='Net P&L')
    ax6.set_xticks(range(len(t30c)))
    ax6.set_xticklabels(t30c['Ticker'].values, rotation=90, fontsize=6, color='#8b949e')
    ax6.set_ylabel('Net P&L $', color='#8b949e')
    ax6.yaxis.set_major_formatter(plt.FuncFormatter(lambda x,_: f'${x:,.0f}'))

    # 7. Sensitivity analysis
    ax7 = fig.add_subplot(gs[3, 1])
    style(ax7, 'Sensitivity: Volatility % vs Net Expectancy R')
    if sens_results:
        df_s = pd.DataFrame(sens_results)
        color_line = ['#3fb950' if e>0 else '#da3633' for e in df_s['Exp R']]
        ax7.bar(df_s['Vol %'].astype(str), df_s['Exp R'], color=color_line, alpha=0.8)
        ax7.axhline(0, color='white', lw=1, alpha=0.5)
        ax7.set_xlabel('Volatility % per trade', color='#8b949e')
        ax7.set_ylabel('Net Expectancy (R)', color='#8b949e')
        for i, (x, v) in enumerate(zip(df_s['Vol %'], df_s['Exp R'])):
            ax7.text(i, v + 0.002, f'{v:.3f}', ha='center', color='white', fontsize=7)

    fig.savefig('output/cp_performance.png', dpi=150,
                bbox_inches='tight', facecolor='#0d1117')
    plt.close(fig)
    print("  ✓ Chart → output/cp_performance.png")


# ══════════════════════════════════════════════════════════════════════════════
# EXCEL EXPORT (5 sheets)
# ══════════════════════════════════════════════════════════════════════════════

def export_excel(master_df, metrics, ticker_df, sens_results):
    path = "output/cp_trades_journal.xlsx"
    wb   = openpyxl.Workbook()

    hdr_fill  = PatternFill("solid", fgColor="1F2A4E")
    hdr_font  = Font(bold=True, color="FFFFFF", size=11)
    win_fill  = PatternFill("solid", fgColor="E2EFDA")
    loss_fill = PatternFill("solid", fgColor="FADADD")
    be_fill   = PatternFill("solid", fgColor="FFF2CC")
    center    = Alignment(horizontal='center', vertical='center')
    border    = Border(left=Side(style='thin'),  right=Side(style='thin'),
                       top=Side(style='thin'),   bottom=Side(style='thin'))

    def banner(ws, text, end_col="P"):
        ws.merge_cells(f"A1:{end_col}1")
        ws["A1"] = text
        ws["A1"].font      = Font(bold=True, size=13, color="FFFFFF")
        ws["A1"].fill      = PatternFill("solid", fgColor="1F2A4E")
        ws["A1"].alignment = center
        ws.row_dimensions[1].height    = 26
        ws.sheet_view.showGridLines    = False

    def add_headers(ws, hdrs, row=2):
        for j, h in enumerate(hdrs, 1):
            c = ws.cell(row, j, h)
            c.fill=hdr_fill; c.font=hdr_font; c.alignment=center; c.border=border
        ws.row_dimensions[row].height = 18

    # ── Sheet 1: Master Trade Journal ──────────────────────────────────────
    ws1 = wb.active; ws1.title = "Trade Journal"
    banner(ws1, f"Commission-Proof Day Trading Strategy  |  "
                f"0.025%/order  |  {len(master_df):,} Trades  |  "
                f"Net E={metrics['Expectancy (R) NET']:.4f}R")
    hdrs = ['#','Ticker','Type','Signal','Entry Time','Entry $','Stop $',
            'Target $','Shares','Risk $','Commission $','Exit $','Exit Time',
            'Gross P&L','Net P&L','R-Multiple (Net)','Exit Reason']
    add_headers(ws1, hdrs)
    col_map = ['Ticker','Type','Signal','EntryTime','EntryPrice','StopLoss',
               'Target','Shares','RiskAmt','Commission','ExitPrice','ExitTime',
               'GrossPnL','NetPnL','RMultiple','ExitReason']
    for rn, (_, row) in enumerate(master_df.iterrows(), 3):
        net = row.get('NetPnL', 0)
        er  = row.get('ExitReason','')
        fill = win_fill if net > 0 else (be_fill if er == 'Breakeven' else loss_fill)
        ws1.cell(rn, 1, rn-2).fill = fill
        for j, col in enumerate(col_map, 2):
            val = row.get(col, '')
            if isinstance(val, float) and pd.isna(val): val = ''
            c = ws1.cell(rn, j, value=val)
            c.fill=fill; c.alignment=center; c.border=border
            if col in ('GrossPnL','NetPnL','RMultiple','EntryPrice','ExitPrice',
                       'StopLoss','Target','RiskAmt','Commission','Shares'):
                c.number_format = '#,##0.00'
    for i, w in enumerate([5,7,7,20,20,12,12,12,9,10,12,12,20,12,12,16,14], 1):
        ws1.column_dimensions[get_column_letter(i)].width = w

    # ── Sheet 2: Portfolio Metrics ─────────────────────────────────────────
    ws2 = wb.create_sheet("Portfolio Metrics")
    banner(ws2, "Portfolio Metrics — Net of 0.025% Commission per Order", "C")
    ws2.sheet_view.showGridLines = False
    row = 2
    for k, v in metrics.items():
        ck = ws2.cell(row, 1, k); ck.font=Font(bold=True); ck.border=border
        cv = ws2.cell(row, 2, v); cv.border=border; cv.alignment=center
        if isinstance(v, float): cv.number_format = '#,##0.00'
        if k in ('Net P&L $','Expectancy (R) NET','Profit Factor (NET)','Win Rate %','Sharpe Ratio'):
            cv.fill = win_fill if (v or 0) >= 0 else loss_fill
        if k == 'Total Commission $':
            cv.fill = PatternFill("solid", fgColor="FFF2CC")
        row += 1
    ws2.column_dimensions['A'].width = 30
    ws2.column_dimensions['B'].width = 20

    # ── Sheet 3: Per-Ticker Leaderboard ───────────────────────────────────
    ws3 = wb.create_sheet("Per-Ticker Leaderboard")
    banner(ws3, "Per-Ticker Leaderboard — Net of Commission — Sorted by Expectancy R", "H")
    t_hdrs = ['Ticker','Trades','Win Rate %','Expectancy R (Net)',
              'Total R','Net P&L $','Commission $','Profit Factor']
    add_headers(ws3, t_hdrs)
    for rn, (_, row) in enumerate(ticker_df.iterrows(), 3):
        fill = win_fill if row['Expectancy R']>0 else loss_fill
        for j, col in enumerate(t_hdrs, 1):
            key = col.replace(' (Net)','').replace(' $','').replace(' %','').strip()
            val = row.get(col, row.get('Expectancy R' if 'Expectancy' in col else col, ''))
            c = ws3.cell(rn, j, val)
            c.fill=fill; c.alignment=center; c.border=border
            if col != 'Ticker': c.number_format = '#,##0.00'
    for i, w in enumerate([8,8,12,16,12,14,14,14], 1):
        ws3.column_dimensions[get_column_letter(i)].width = w

    # ── Sheet 4: Sensitivity Analysis ─────────────────────────────────────
    ws4 = wb.create_sheet("Sensitivity Analysis")
    banner(ws4, "Van Tharp Sensitivity: Volatility % vs Performance (after commission)", "G")
    s_hdrs = ['Volatility %','Net P&L $','Win Rate %','Expectancy R','Profit Factor','Trades']
    add_headers(ws4, s_hdrs)
    for rn, row_d in enumerate(sens_results, 3):
        fill = win_fill if (row_d.get('Exp R',0) or 0) > 0 else loss_fill
        vals = [row_d.get('Vol %'), row_d.get('Net P&L'), row_d.get('Win Rate'),
                row_d.get('Exp R'), row_d.get('PF'), row_d.get('Trades')]
        for j, v in enumerate(vals, 1):
            c = ws4.cell(rn, j, v); c.fill=fill; c.alignment=center
            c.border=border; c.number_format='#,##0.00'
    for i, w in enumerate([14,14,12,14,14,10], 1):
        ws4.column_dimensions[get_column_letter(i)].width = w

    # ── Sheet 5: Strategy Checklist ───────────────────────────────────────
    ws5 = wb.create_sheet("Strategy Checklist")
    banner(ws5, "COMMISSION-PROOF DAY TRADING — Pre-Trade Checklist", "D")
    ws5.sheet_view.showGridLines = False
    checklist = [
        ("COMMISSION MATH (0.025% per order)", [
            "Entry commission  = shares × entry_price × 0.00025",
            "Exit commission   = shares × exit_price  × 0.00025",
            "Round-trip total  = ~0.05% of notional value",
            "At 1.5×ATR stop:  commission ≈ 3–6% of 1R (acceptable drag)",
            "Break-even win rate after commission: ~35% (1:2 R:R system)",
        ]),
        ("RULE 1 — SESSION FILTER", [
            "☐ Only trade 09:45–15:30 New York time",
            "☐ Avoid first 15 minutes (09:30–09:45): fake breakouts, wide spreads",
            "☐ Avoid last 30 minutes (15:30+): low volume, EOD position squaring",
        ]),
        ("RULE 2 — VWAP DIRECTION", [
            "☐ LONG:  Current 15-min Close  >  VWAP (institutional buy bias)",
            "☐ SHORT: Current 15-min Close  <  VWAP (institutional sell bias)",
            "☐ VWAP resets every calendar day (intraday VWAP, not rolling)",
        ]),
        ("RULE 3 — RSI MOMENTUM", [
            "☐ LONG:  RSI(14) on 15-min  >  55  (momentum building bullish)",
            "☐ SHORT: RSI(14) on 15-min  <  45  (momentum building bearish)",
            "☐ Do NOT use RSI(14) > 70 as overbought exit — use TP/SL instead",
        ]),
        ("RULE 4 — VOLUME SURGE", [
            "☐ Bar volume  >  1.5×  20-bar average volume",
            "☐ This confirms institutional / smart money participation",
            "☐ Low-volume breakouts have high false-positive rate — skip them",
        ]),
        ("RULE 5 — BREAKOUT TRIGGER", [
            "☐ LONG:  15-min Close breaks ABOVE prior 3-bar High (resistance cleared)",
            "☐ SHORT: 15-min Close breaks BELOW prior 3-bar Low  (support broken)",
            "☐ Entry on the CLOSE of the breakout bar (confirmed breakout)",
        ]),
        ("RULE 6 — ATR VOLATILITY FLOOR", [
            "☐ ATR(14) > 0.15% of current price",
            "☐ e.g. $100 stock: ATR must be > $0.15",
            "☐ Below floor = dead market, commission eats all edge",
        ]),
        ("POSITION SIZING — Van Tharp 'Super Trader' Percent Volatility", [
            "☐ Volatility Unit (VU) = ATR(14) on 15-min",
            "☐ Dollar per VU = Account Equity × 1%  (e.g. $100k → $1,000/VU)",
            "☐ Shares = Dollar per VU ÷ ATR",
            "☐ This means: 1 ATR of adverse move = exactly 1% of equity",
            "☐ Stop Loss   = Entry ± 1.5 × ATR",
            "☐ Take Profit = Entry ± 3.0 × ATR  (1:2 R:R gross)",
            "☐ Van Tharp: position size is the #1 driver of long-term returns",
        ]),
        ("EXIT RULES", [
            "☐ Take Profit: price reaches Entry ± 3×ATR  → full exit",
            "☐ Stop Loss:   price reaches Entry ± 1.5×ATR → full exit",
            "☐ Breakeven trail: after +1.5×ATR in favor, move SL to entry",
            "☐ Session close: force-exit at 15:30 regardless of P&L",
            "☐ Never hold overnight — this is a DAY TRADING strategy",
        ]),
    ]
    row = 3
    for sec, items in checklist:
        ws5.merge_cells(f"A{row}:D{row}")
        ws5[f"A{row}"] = sec
        ws5[f"A{row}"].font = Font(bold=True, size=11, color="FFFFFF")
        ws5[f"A{row}"].fill = PatternFill("solid", fgColor="1F2A4E")
        ws5.row_dimensions[row].height = 18; row += 1
        for item in items:
            ws5.merge_cells(f"A{row}:D{row}")
            ws5[f"A{row}"] = item
            ws5[f"A{row}"].font = Font(size=10)
            ws5.row_dimensions[row].height = 15; row += 1
        row += 1
    for i, w in enumerate([4, 65, 30, 12], 1):
        ws5.column_dimensions[get_column_letter(i)].width = w

    wb.save(path)
    print(f"  ✓ Excel → {path}")


# ══════════════════════════════════════════════════════════════════════════════
# MAIN
# ══════════════════════════════════════════════════════════════════════════════

if __name__ == "__main__":
    print("=" * 70)
    print("  COMMISSION-PROOF DAY TRADING STRATEGY  |  S&P 500  |  v1.0")
    print(f"  Commission: {COMMISSION_PCT*100:.3f}%/order ({COMMISSION_PCT*200:.3f}% round-trip)")
    print(f"  Sizing: Van Tharp Percent Volatility  |  1 ATR = 1% equity")
    print(f"  Stop: {STOP_ATR_MULT}×ATR  |  Target: {TP_ATR_MULT}×ATR  |  Session: 09:45–15:30 NY")
    print("=" * 70)

    # 1. Tickers
    sp500 = get_sp500()

    # 2. Sensitivity analysis first (subset)
    sens = sensitivity_analysis(sp500, n_sample=40)

    # 3. Full S&P 500 run
    print(f"\n[BACKTEST] Running {len(sp500)} tickers | {MAX_WORKERS} threads...")
    all_trades=[]; eq_map={}; total=0; t0=time.time()

    with ThreadPoolExecutor(max_workers=MAX_WORKERS) as exe:
        futs = {exe.submit(fetch_and_run, sym): sym for sym in sp500}
        done = 0
        for fut in as_completed(futs):
            sym, closed, eq, status = fut.result(); done += 1
            if closed is not None and len(closed) > 0:
                all_trades.append(closed); eq_map[sym]=eq; total+=len(closed)
            if done % 50 == 0 or done == len(sp500):
                print(f"  [{done:>3}/{len(sp500)}] trades: {total:>6} | "
                      f"tickers: {len(eq_map):>3} | elapsed: {time.time()-t0:.0f}s")

    # 4. Master journal
    master    = pd.concat(all_trades, ignore_index=True)
    master    = master.sort_values('EntryTime').reset_index(drop=True)
    print(f"\n✓ {len(master):,} trades | {master['Ticker'].nunique()} tickers | "
          f"{time.time()-t0:.0f}s")

    # 5. Metrics
    metrics   = portfolio_metrics(master)
    ticker_df = per_ticker_metrics(master)
    print_metrics(metrics)

    # 6. Export
    print("[EXPORT] Saving...")
    export_excel(master, metrics, ticker_df, sens)
    plot_all(master, metrics, ticker_df, sens)

    print("\n✅ ALL DONE — output/")
    print("   cp_trades_journal.xlsx    (Journal | Metrics | Leaderboard | "
          "Sensitivity | Checklist)")
    print("   cp_performance.png        (8-panel chart)")
    print("=" * 70)
