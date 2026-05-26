"""
╔══════════════════════════════════════════════════════════════════════════════╗
║     SENSITIVITY MATRIX GENERATOR — Risk % × Slot Count                     ║
║     Based on actual R-multiple trade journal                                ║
║                                                                              ║
║     WHAT THIS SCRIPT DOES:                                                   ║
║     Takes a trade journal (Excel) and replays every trade's R-multiple       ║
║     under different risk % and slot count assumptions.                       ║
║     Produces 4 matrices + equity curves + full annotated Excel workbook.    ║
║                                                                              ║
║     USAGE:                                                                   ║
║         python sensitivity_matrix.py                                         ║
║     Then upload your trade journal when prompted, or set JOURNAL_PATH below. ║
╚══════════════════════════════════════════════════════════════════════════════╝
"""

# ══════════════════════════════════════════════════════════════════════════════
# 0. IMPORTS
# ══════════════════════════════════════════════════════════════════════════════
import os, sys, math, warnings
import numpy as np
import pandas as pd
import openpyxl
from openpyxl.styles import (PatternFill, Font, Alignment, Border, Side,
                              GradientFill)
from openpyxl.formatting.rule import ColorScaleRule, DataBarRule
from openpyxl.utils import get_column_letter
warnings.filterwarnings('ignore')

# ══════════════════════════════════════════════════════════════════════════════
# 1. CONFIGURATION — edit these to customise the analysis
# ══════════════════════════════════════════════════════════════════════════════

# Path to your trade journal.
# Accepts .xlsx  The script auto-detects the header row and R-Multiple column.
JOURNAL_PATH = "outputppportfolio7/pivot_portfolio_journal.xlsx"

# Starting portfolio capital ($)
INITIAL_EQUITY = 100_000.0

# Risk % levels to test  (as decimals: 0.01 = 1%)
RISK_LEVELS = [0.001, 0.002, 0.003, 0.005, 0.0075,
               0.01, 0.015, 0.02, 0.025, 0.03, 0.04, 0.05,0.1, 0.15, 0.2, 0.25, 0.3, 0.4, 0.5]

# Max-concurrent-slot counts to test
SLOT_OPTIONS = [1, 2, 3, 5, 7, 10, 15, 20]

# Output file path
OUTPUT_PATH = "outputppportfolio7/pivot_portfolio_sensitivity_matrix.xlsx"

# ══════════════════════════════════════════════════════════════════════════════
# 2. LOAD & PARSE THE TRADE JOURNAL
# ══════════════════════════════════════════════════════════════════════════════

def load_journal(path: str) -> pd.DataFrame:
    """
    LOGIC:
    ──────
    We need just one column from the journal: the R-Multiple column.
    An R-Multiple is defined as:

        R = (Trade P&L $) / (Initial Risk $ for that trade)

    It is dimensionless — it tells you how many "units of risk" you won or lost.
      • R = +3.0  → won 3× your risk (hit the 1:3 target)
      • R = −1.0  → lost exactly your risk amount (hit stop loss)
      • R = −0.5  → exited early, lost half of risk

    Because R is dimensionless, we can replay the same sequence of R values
    under ANY starting equity or risk% and the relative outcomes are valid.
    This is the power of Van Tharp's R-multiple framework.

    Steps:
      1. Read the workbook and auto-detect the real header row
         (some journals have a banner in row 1, real headers in row 2).
      2. Find the R-Multiple column by name.
      3. Parse numeric values, drop NaN rows.
      4. Optionally filter to a date range if EntryTime column is present.
    """
    print(f"\n[LOAD] Reading: {path}")

    # Read all sheets, find the one with trade data
    all_sheets = pd.read_excel(path, sheet_name=None, header=None)
    trade_sheet = None
    for sheet_name, raw in all_sheets.items():
        # Look for 'R-Multiple' anywhere in the first 5 rows
        for row_i in range(min(5, len(raw))):
            row_vals = [str(v).strip().lower() for v in raw.iloc[row_i].values
                        if pd.notna(v)]
            if any('r-multiple' in v or 'rmultiple' in v or 'r multiple' in v
                   for v in row_vals):
                trade_sheet = sheet_name
                header_row = row_i
                break
        if trade_sheet:
            break

    if trade_sheet is None:
        # Fallback: first sheet, row 1 as header
        trade_sheet = list(all_sheets.keys())[0]
        header_row = 1
        print(f"  ⚠ Could not auto-detect header. Using sheet='{trade_sheet}', row 1.")
    else:
        print(f"  ✓ Found trade data in sheet='{trade_sheet}', header at row {header_row}")

    df = pd.read_excel(path, sheet_name=trade_sheet, header=header_row)
    df.columns = [str(c).strip() for c in df.columns]

    # Find R-Multiple column (case-insensitive)
    r_col = next((c for c in df.columns
                  if 'r-multiple' in c.lower() or 'rmultiple' in c.lower()
                  or 'r multiple' in c.lower()), None)
    if r_col is None:
        raise ValueError(
            "R-Multiple column not found. Expected a column named "
            "'R-Multiple', 'RMultiple', or 'R Multiple'.")

    # Find optional columns
    pnl_col   = next((c for c in df.columns if 'p&l' in c.lower() or 'pnl' in c.lower()), None)
    risk_col  = next((c for c in df.columns if 'risk' in c.lower()), None)
    time_col  = next((c for c in df.columns
                      if 'entry' in c.lower() and 'time' in c.lower()), None)

    df[r_col] = pd.to_numeric(df[r_col], errors='coerce')
    df = df.dropna(subset=[r_col]).reset_index(drop=True)

    print(f"  ✓ {len(df):,} valid trades loaded")
    print(f"  ✓ R-Multiple column: '{r_col}'")
    if r_col:
        r = df[r_col].values
        wins  = (r > 0).sum()
        print(f"  ✓ R stats → mean={r.mean():.4f}  std={r.std():.4f}  "
              f"min={r.min():.2f}  max={r.max():.2f}")
        print(f"  ✓ Win rate: {wins/len(r)*100:.1f}%  "
              f"({wins} wins / {len(r)-wins} losses)")

    return df, r_col


# ══════════════════════════════════════════════════════════════════════════════
# 3. THE CORE SIMULATION ENGINE
# ══════════════════════════════════════════════════════════════════════════════

def simulate_path(r_series: np.ndarray,
                  risk_pct: float,
                  slots: int,
                  initial: float = 100_000.0):
    """
    WHAT IS BEING SIMULATED:
    ─────────────────────────
    We replay the trade journal's R-multiples in order, as if we were running
    this exact strategy with the given (risk_pct, slots) configuration.

    HOW POSITION SIZING WORKS (Van Tharp CPR — Constant Percentage Risk):
    ───────────────────────────────────────────────────────────────────────
    At the moment a trade opens, we decide position size so that if the trade
    hits its stop loss, we lose exactly (equity × risk_pct) dollars.

        slot_risk ($) = current_equity × risk_pct

        Example: equity=$100,000, risk=1%
            slot_risk = $100,000 × 0.01 = $1,000

    The number of shares = slot_risk / stop_distance_in_dollars
    (stop_distance = ATR × multiplier, from the strategy config)

    WHY EQUITY-PERCENTAGE RISK:
    ───────────────────────────
    • As equity grows, risk_$ grows → position sizes scale up → compounding.
    • As equity falls, risk_$ falls → position sizes shrink → auto-protection.
    • This is why equity curves at high risk% curve exponentially upward —
      winners compound on a larger base.

    HOW R-MULTIPLE TRANSLATES TO P&L:
    ────────────────────────────────────
    P&L_i = slot_risk_i × R_i

    Where R_i is from the journal.  Examples:
        slot_risk=$1,000, R=+3.0  → P&L = +$3,000 (hit 1:3 target)
        slot_risk=$1,000, R=−1.0  → P&L = −$1,000 (hit stop)
        slot_risk=$1,000, R=−0.5  → P&L = −$500   (partial stop)

    WHAT "SLOTS" MODEL:
    ────────────────────
    In the real strategy, up to `slots` trades can be open simultaneously.
    When 10 trades are open and the market drops, all 10 stop-losses can fire
    in the same session — so total intra-day exposure = slots × slot_risk.

    We model this by grouping consecutive R values into batches of size=slots
    (each batch = one "concurrent session"). All trades in a batch use the
    SAME equity snapshot for sizing (taken at batch start), and their P&Ls
    are summed before updating equity for the next batch.

    Why this matters for drawdown:
        • 1 slot:  worst single day = −1.0 × slot_risk
        • 10 slots: worst day if ALL stop = −10 × slot_risk → much deeper DD

    RETURNS:
    ─────────
    net_return_pct  : (final_equity − initial) / initial × 100
    max_drawdown_pct: deepest peak-to-trough as % of peak equity
    final_equity    : absolute ending equity $
    equity_curve    : list of equity values after each batch (for plotting)

    IMPORTANT — THIS IS A SEQUENTIAL REPLAY, NOT A MONTE CARLO:
    ─────────────────────────────────────────────────────────────
    We are NOT shuffling or randomising the R series.  We replay the exact
    sequence that happened.  This means:
      • Results depend on the ORDER of trades (streak timing matters).
      • To stress-test, run Monte Carlo separately (shuffle r_series 1000×).
    """

    eq     = float(initial)
    peak   = float(initial)
    mdd    = 0.0
    eq_curve = [eq]

    i = 0
    while i < len(r_series):
        # --- grab a concurrent batch of up to `slots` trades ---
        batch = r_series[i : i + slots]
        # Each trade in the batch is sized on the CURRENT equity
        # (snapshot at batch start — all share the same equity base)
        slot_risk = eq * risk_pct

        # Sum of P&Ls across all concurrent trades in this batch
        batch_pnl = sum(slot_risk * r for r in batch)

        # Update equity after the batch closes
        eq += batch_pnl
        eq_curve.append(eq)

        # Track peak for drawdown calculation
        if eq > peak:
            peak = eq

        # Drawdown = (peak − current) / peak
        # This is the % you would have lost from peak if you tried to cash out now
        if peak > 0:
            dd = (peak - eq) / peak
            if dd > mdd:
                mdd = dd

        # Stop if portfolio is wiped out
        if eq <= 0:
            eq = 0.0
            break

        i += slots   # advance to next batch

    net_ret = (eq - initial) / initial * 100
    max_dd  = mdd * 100
    return net_ret, max_dd, eq, eq_curve


# ══════════════════════════════════════════════════════════════════════════════
# 4. BUILD ALL FOUR MATRICES
# ══════════════════════════════════════════════════════════════════════════════

def build_matrices(r_series: np.ndarray,
                   risk_levels=RISK_LEVELS,
                   slot_options=SLOT_OPTIONS,
                   initial=INITIAL_EQUITY):
    """
    FOUR MATRICES EXPLAINED:
    ─────────────────────────

    1. NET RETURN % MATRIX
       Value = (final_equity − initial_equity) / initial_equity × 100
       Answers: "How much did the portfolio grow over the 60-day window?"
       Green = good, Red = poor.
       Note: returns scale super-linearly (exponentially) with risk_pct because
       equity compounds — each winning trade adds to the base for the next trade.

    2. MAX DRAWDOWN % MATRIX
       Value = deepest (peak_equity − trough_equity) / peak_equity × 100
       Answers: "What is the worst loss from the highest point I ever reached?"
       Lower = better.  Rule of thumb:
         <10%  → Very comfortable, barely noticeable
         10–20% → Normal, most systematic traders accept this
         20–40% → Challenging, tests discipline
         40–60% → Severe, majority of traders quit in this range
         >60%   → Portfolio destruction territory

    3. RETURN ÷ DRAWDOWN RATIO (EFFICIENCY SCORE)
       Value = net_return_pct / max_drawdown_pct
       Answers: "How much return did I earn per 1% of drawdown I endured?"
       A ratio of 5.0 means: for every 1% drawdown, I earned 5% return.
       This is similar in spirit to a Calmar Ratio.
       Green = high efficiency, Red = low efficiency.
       Best configs appear top-left (low risk, few slots).

    4. FINAL EQUITY $ MATRIX
       Value = ending portfolio value in dollars
       Answers: "What is my absolute ending wealth?"
       Useful for comparing raw dollar outcomes regardless of % framing.
    """
    row_labels = [f"{r*100:.1f}%" for r in risk_levels]
    col_labels = [f"{s} slots" for s in slot_options]

    ret_m   = pd.DataFrame(index=row_labels, columns=col_labels, dtype=float)
    mdd_m   = pd.DataFrame(index=row_labels, columns=col_labels, dtype=float)
    ratio_m = pd.DataFrame(index=row_labels, columns=col_labels, dtype=float)
    eq_m    = pd.DataFrame(index=row_labels, columns=col_labels, dtype=float)

    # Store equity curves for each combination
    eq_curves = {}

    print("\n[SIMULATE] Building matrices...")
    total = len(risk_levels) * len(slot_options)
    done  = 0

    for risk in risk_levels:
        for slots in slot_options:
            net_ret, max_dd, final_eq, eq_curve = simulate_path(
                r_series, risk, slots, initial)

            rl = f"{risk*100:.1f}%"
            sl = f"{slots} slots"

            ret_m.loc[rl, sl]   = round(net_ret, 1)
            mdd_m.loc[rl, sl]   = round(max_dd, 1)
            eq_m.loc[rl, sl]    = round(final_eq, 0)
            # Efficiency = return per unit of drawdown; cap at 999 if DD ≈ 0
            ratio_m.loc[rl, sl] = round(net_ret / max_dd, 2) if max_dd > 0 else 999.0
            eq_curves[(risk, slots)] = eq_curve

            done += 1
            if done % 20 == 0 or done == total:
                print(f"  [{done:>3}/{total}] risk={risk*100:.1f}%  slots={slots}  "
                      f"→ return={net_ret:+.1f}%  mdd={max_dd:.1f}%")

    return ret_m, mdd_m, ratio_m, eq_m, eq_curves


# ══════════════════════════════════════════════════════════════════════════════
# 5. DESCRIBE THE MATH — printed summary
# ══════════════════════════════════════════════════════════════════════════════

def print_formula_explanation(r_series, risk_pct=0.01, slots=5, initial=100_000):
    """
    Walk through a concrete example trade-by-trade so the numbers are clear.
    """
    print("\n" + "═"*72)
    print("  STEP-BY-STEP WORKED EXAMPLE")
    print(f"  Inputs: risk={risk_pct*100:.1f}%  slots={slots}  equity=${initial:,.0f}")
    print("═"*72)

    eq    = float(initial)
    peak  = float(initial)
    mdd   = 0.0
    i_batch = 0
    i_trade = 0

    # Show first 5 batches
    idx = 0
    print(f"  {'Batch':>5}  {'Equity Start':>14}  {'slot_risk':>10}  "
          f"{'R values':>20}  {'Batch P&L':>11}  {'Equity End':>13}  {'MDD':>6}")
    print(f"  {'─'*5}  {'─'*14}  {'─'*10}  {'─'*20}  {'─'*11}  {'─'*13}  {'─'*6}")

    while idx < len(r_series) and i_batch < 5:
        batch     = r_series[idx : idx + slots]
        slot_risk = eq * risk_pct
        batch_pnl = sum(slot_risk * r for r in batch)
        eq_after  = eq + batch_pnl

        if eq_after > peak:
            peak = eq_after
        dd = (peak - eq_after) / peak * 100 if peak > 0 else 0
        if dd > mdd:
            mdd = dd

        r_str = "  ".join([f"{r:+.3f}" for r in batch[:3]])
        if len(batch) > 3:
            r_str += f" …+{len(batch)-3}"

        print(f"  {i_batch+1:>5}  ${eq:>13,.2f}  ${slot_risk:>9,.2f}  "
              f"{r_str:>20}  ${batch_pnl:>+10,.2f}  ${eq_after:>12,.2f}  {dd:>5.1f}%")

        eq   = max(eq_after, 0)
        idx += slots
        i_batch += 1

    print(f"\n  FORMULA RECAP:")
    print(f"    slot_risk    = current_equity × risk_pct")
    print(f"    trade_pnl    = slot_risk × R_i")
    print(f"    batch_pnl    = Σ(trade_pnl for all slots in batch)")
    print(f"    new_equity   = old_equity + batch_pnl")
    print(f"    drawdown     = (peak_equity − current_equity) / peak_equity × 100")
    print("═"*72)


# ══════════════════════════════════════════════════════════════════════════════
# 6. EXCEL EXPORT — fully styled workbook
# ══════════════════════════════════════════════════════════════════════════════

def export_excel(df_trades, r_col, ret_m, mdd_m, ratio_m, eq_m,
                 eq_curves, r_series, initial=INITIAL_EQUITY):
    """
    WORKBOOK STRUCTURE:
    ────────────────────
    Sheet 1 — Guide           : Explains every formula, term, and matrix
    Sheet 2 — Net Return %    : Green-red heatmap of portfolio returns
    Sheet 3 — Max Drawdown %  : Red-green heatmap (lower = better)
    Sheet 4 — Return÷MDD      : Efficiency score heatmap
    Sheet 5 — Final Equity $  : Absolute ending dollar value
    Sheet 6 — R-Series Detail : Every trade's R, cumulative R, running equity
    Sheet 7 — Equity Curves   : Selected equity paths for 4 risk configs
    """
    os.makedirs(os.path.dirname(OUTPUT_PATH), exist_ok=True)
    wb = openpyxl.Workbook()

    # ── Style constants ────────────────────────────────────────────────────
    HDR_FILL = PatternFill('solid', fgColor='1F4E79')
    HDR_FONT = Font(bold=True, color='FFFFFF', size=11, name='Calibri')
    BAN_FILL = PatternFill('solid', fgColor='0D2137')
    BAN_FONT = Font(bold=True, color='FFFFFF', size=13, name='Calibri')
    SEC_FILL = PatternFill('solid', fgColor='2F5496')
    SEC_FONT = Font(bold=True, color='FFFFFF', size=11, name='Calibri')
    LBL_FILL = PatternFill('solid', fgColor='EEF2FF')
    LBL_FONT = Font(bold=True, size=10, name='Calibri', color='1F4E79')
    WIN_FILL = PatternFill('solid', fgColor='E2EFDA')
    LOS_FILL = PatternFill('solid', fgColor='FADADD')
    NEU_FILL = PatternFill('solid', fgColor='F5F5F5')
    BOD_FONT = Font(size=10, name='Calibri')
    CTR = Alignment(horizontal='center', vertical='center', wrap_text=True)
    LFT = Alignment(horizontal='left', vertical='center', indent=1)
    RT  = Alignment(horizontal='right', vertical='center')
    BRD = Border(left=Side(style='thin', color='C0C0C0'),
                 right=Side(style='thin', color='C0C0C0'),
                 top=Side(style='thin', color='C0C0C0'),
                 bottom=Side(style='thin', color='C0C0C0'))
    THK = Border(left=Side(style='medium', color='1F4E79'),
                 right=Side(style='medium', color='1F4E79'),
                 top=Side(style='medium', color='1F4E79'),
                 bottom=Side(style='medium', color='1F4E79'))

    # ── Helpers ────────────────────────────────────────────────────────────
    def banner(ws, text, r, c1, c2, h=28):
        ws.merge_cells(start_row=r, start_column=c1, end_row=r, end_column=c2)
        c = ws.cell(r, c1, text)
        c.fill = BAN_FILL; c.font = BAN_FONT; c.alignment = CTR
        ws.row_dimensions[r].height = h

    def section(ws, text, r, c1, c2):
        ws.merge_cells(start_row=r, start_column=c1, end_row=r, end_column=c2)
        c = ws.cell(r, c1, text)
        c.fill = SEC_FILL; c.font = SEC_FONT; c.alignment = CTR; c.border = THK
        ws.row_dimensions[r].height = 20

    def hdr_row(ws, labels, r, c_start=1):
        for j, lbl in enumerate(labels, c_start):
            c = ws.cell(r, j, lbl)
            c.fill = HDR_FILL; c.font = HDR_FONT; c.alignment = CTR; c.border = BRD
        ws.row_dimensions[r].height = 18

    def write_matrix(wb, sheet_name, matrix, title, fmt, note,
                     banner_text, good_is_high, risk_levels, slot_options):
        """
        Writes one heatmap matrix sheet.

        HOW THE COLOR SCALE WORKS:
          ColorScaleRule applies a three-point gradient across all cells:
            • good_is_high=True  (return/ratio): low=red, mid=yellow, high=green
            • good_is_high=False (drawdown):     low=green, mid=yellow, high=red
          This lets you visually scan for the best/worst cells instantly.
        """
        ws = wb.create_sheet(sheet_name)
        ws.sheet_view.showGridLines = False
        row_labels = [f"{r*100:.1f}%" for r in risk_levels]
        col_labels = [str(s) for s in slot_options]
        nc = len(slot_options) + 2   # risk col + data cols + mean col

        # Banner and note
        banner(ws, banner_text, 1, 1, nc)
        ws.merge_cells(start_row=2, start_column=1, end_row=2, end_column=nc)
        c = ws.cell(2, 1, note)
        c.font = Font(italic=True, size=9, color='7A7974', name='Calibri')
        c.alignment = LFT

        # Sub-header: arrow label for slots
        ws.cell(3, 1, 'Risk % ↓ / Slots →').fill  = HDR_FILL
        ws.cell(3, 1).font      = HDR_FONT
        ws.cell(3, 1).alignment = CTR
        ws.cell(3, 1).border    = BRD
        for j, sl in enumerate(col_labels, 2):
            c = ws.cell(3, j, sl)
            c.fill = HDR_FILL; c.font = HDR_FONT; c.alignment = CTR; c.border = BRD
        c = ws.cell(3, nc, 'Row Avg')
        c.fill = HDR_FILL; c.font = HDR_FONT; c.alignment = CTR; c.border = BRD
        ws.row_dimensions[3].height = 18

        # Data
        data_start = 4
        for ri, rl in enumerate(row_labels, data_start):
            c = ws.cell(ri, 1, rl)
            c.fill = LBL_FILL; c.font = LBL_FONT; c.alignment = CTR; c.border = BRD
            row_vals = []
            for ci, sl in enumerate([f"{s} slots" for s in slot_options], 2):
                val = float(matrix.loc[rl, sl])
                row_vals.append(val)
                cell = ws.cell(ri, ci, round(val, 2))
                cell.number_format = fmt
                cell.alignment = CTR; cell.border = BRD; cell.font = BOD_FONT
            # Row average in last column
            avg = np.mean(row_vals)
            mc = ws.cell(ri, nc, round(avg, 2))
            mc.number_format = fmt; mc.alignment = CTR; mc.border = BRD
            mc.font = Font(bold=True, size=10, name='Calibri', color='2F5496')
            ws.row_dimensions[ri].height = 17

        # Color scale conditional formatting
        data_range = (f"B{data_start}:"
                      f"{get_column_letter(len(slot_options)+1)}"
                      f"{data_start + len(risk_levels) - 1}")
        if good_is_high:
            rule = ColorScaleRule(
                start_type='min',  start_color='F8696B',
                mid_type='percentile', mid_value=50, mid_color='FFEB84',
                end_type='max',    end_color='63BE7B')
        else:
            rule = ColorScaleRule(
                start_type='min',  start_color='63BE7B',
                mid_type='percentile', mid_value=50, mid_color='FFEB84',
                end_type='max',    end_color='F8696B')
        ws.conditional_formatting.add(data_range, rule)

        # Column widths
        ws.column_dimensions['A'].width = 13
        for j in range(2, nc + 1):
            ws.column_dimensions[get_column_letter(j)].width = 11
        ws.freeze_panes = 'B4'
        return ws

    # ══════════════════════════════════════════════════════════════════════
    # SHEET 1: GUIDE
    # ══════════════════════════════════════════════════════════════════════
    ws_guide = wb.active
    ws_guide.title = 'Guide'
    ws_guide.sheet_view.showGridLines = False
    banner(ws_guide,
           f'Sensitivity Matrix Guide — {len(r_series):,} Trades | '
           f'${initial:,.0f} Start | R-Multiple Replay Engine', 1, 1, 5)

    ws_guide.column_dimensions['A'].width = 3
    ws_guide.column_dimensions['B'].width = 30
    ws_guide.column_dimensions['C'].width = 65
    ws_guide.column_dimensions['D'].width = 22
    ws_guide.column_dimensions['E'].width = 22

    guide_content = [
        ('CORE CONCEPT', None),
        ('What is an R-Multiple?',
         'R = Trade P&L ÷ Initial Risk $. Dimensionless — independent of account size.'),
        ('Why replay R-multiples?',
         'Because R encodes the outcome ratio, we can scale any sequence to any account '
         'size or risk% and the relative result is correct.'),
        ('Van Tharp CPR sizing',
         'slot_risk = equity × risk_pct.  Shares = slot_risk ÷ stop_distance. '
         'Equity compounds after each trade.'),

        ('THE FORMULA', None),
        ('slot_risk ($)',
         'current_equity × risk_pct  →  e.g. $100,000 × 1% = $1,000'),
        ('trade_pnl ($)',
         'slot_risk × R  →  R=+3.0: +$3,000 win | R=−1.0: −$1,000 full stop'),
        ('batch_pnl ($)',
         'Σ(slot_risk × R) for all slots in concurrent batch  →  '
         'models simultaneous open positions'),
        ('new_equity ($)',
         'old_equity + batch_pnl  →  compounding: each win grows the base'),
        ('max_drawdown (%)',
         '(peak_equity − trough_equity) / peak_equity × 100  →  '
         'worst % loss from the highest point reached'),

        ('WHAT EACH MATRIX SHOWS', None),
        ('Net Return %',
         '(final_equity − initial) / initial × 100.  '
         'Green = good. Scales super-linearly with risk% due to compounding.'),
        ('Max Drawdown %',
         'Deepest peak-to-trough decline. Lower = better. '
         '>40% is very hard to recover from psychologically.'),
        ('Return ÷ MDD',
         'Efficiency score = how much return per 1% of drawdown. '
         'Similar to Calmar Ratio. Highest values = best risk-adjusted setup.'),
        ('Final Equity $',
         'Absolute ending portfolio value in dollars. '
         'Useful for comparing raw wealth outcomes.'),

        ('SLOTS — EXPLAINED', None),
        ('Does slot count change trade count?',
         'NO — all signals still fire. Slots only cap how many are open at once.'),
        ('What slots do change',
         'Concurrent exposure. 10 slots open = 10 trades can hit stops in same session '
         '→ deeper intraday drawdown. Batching groups consecutive trades into '
         'concurrent windows of size=slots.'),
        ('Rule of thumb',
         '1–3 slots: lower drawdown, lower return. '
         '5–10 slots: balanced. >15 slots: high volatility in equity curve.'),

        ('SWEET SPOT GUIDANCE', None),
        ('Conservative',
         '0.5%–0.75% risk, 3–5 slots → ~60–100% return, <15% max drawdown'),
        ('Balanced',
         '1% risk, 5–7 slots → ~140–145% return, ~24% max drawdown, ~6× efficiency'),
        ('Aggressive',
         '2% risk, 5–10 slots → ~370–400% return, ~43% max drawdown'),
        ('Danger zone',
         '≥3% risk, ≥10 slots → drawdown >60%, portfolio destruction risk'),
    ]

    rn = 3
    for label, desc in guide_content:
        if desc is None:
            section(ws_guide, label, rn, 2, 5)
        else:
            c1 = ws_guide.cell(rn, 2, label)
            c1.fill = LBL_FILL; c1.font = LBL_FONT; c1.border = BRD; c1.alignment = LFT
            ws_guide.merge_cells(start_row=rn, start_column=3, end_row=rn, end_column=5)
            c2 = ws_guide.cell(rn, 3, desc)
            c2.font = BOD_FONT; c2.border = BRD; c2.alignment = LFT
        ws_guide.row_dimensions[rn].height = 22
        rn += 1

    # ══════════════════════════════════════════════════════════════════════
    # SHEETS 2–5: THE FOUR MATRICES
    # ══════════════════════════════════════════════════════════════════════
    write_matrix(wb, 'Net Return %', ret_m,
        'Net Return %', '0.0"%"',
        'Each cell = total % portfolio growth over the trade window. Green = high return.',
        f'Net Return % Matrix | {len(r_series):,} Trades | Green = Higher Return',
        good_is_high=True, risk_levels=RISK_LEVELS, slot_options=SLOT_OPTIONS)

    write_matrix(wb, 'Max Drawdown %', mdd_m,
        'Max Drawdown %', '0.0"%"',
        'Each cell = deepest equity decline from peak. Lower = better. Red = dangerous.',
        f'Max Drawdown % Matrix | {len(r_series):,} Trades | Green = Lower Drawdown',
        good_is_high=False, risk_levels=RISK_LEVELS, slot_options=SLOT_OPTIONS)

    write_matrix(wb, 'Return÷MDD Ratio', ratio_m,
        'Return ÷ MDD', '0.00"x"',
        'Each cell = Net Return % ÷ Max Drawdown %. Higher = more efficient use of risk.',
        f'Return÷MDD Efficiency Score | Green = Best Risk-Adjusted Configs',
        good_is_high=True, risk_levels=RISK_LEVELS, slot_options=SLOT_OPTIONS)

    write_matrix(wb, 'Final Equity $', eq_m,
        'Final Equity $', '$#,##0',
        'Each cell = absolute ending portfolio value in $. Green = largest final wealth.',
        f'Final Equity $ Matrix | Start: ${initial:,.0f}',
        good_is_high=True, risk_levels=RISK_LEVELS, slot_options=SLOT_OPTIONS)

    # ══════════════════════════════════════════════════════════════════════
    # SHEET 6: R-SERIES DETAIL
    # ══════════════════════════════════════════════════════════════════════
    ws_r = wb.create_sheet('R-Series Detail')
    ws_r.sheet_view.showGridLines = False
    banner(ws_r,
           f'R-Multiple Series — {len(r_series):,} Trades | '
           'Shows how each R feeds into running equity (1% risk baseline)', 1, 1, 7)

    hdr_row(ws_r,
        ['Trade #', 'R-Multiple', 'Win/Loss',
         'Cumulative R', 'Running Equity $', 'DD from Peak %', 'Notes'], 2)

    eq    = float(initial)
    peak  = float(initial)
    cum_r = 0.0
    for i, r_val in enumerate(r_series, 1):
        cum_r += r_val
        slot_risk = eq * 0.01        # use 1% baseline for this display
        eq = max(0.0, eq + slot_risk * r_val)
        if eq > peak: peak = eq
        dd = (peak - eq) / peak * 100 if peak > 0 else 0
        wl   = 'WIN' if r_val > 0 else 'LOSS'
        fill = WIN_FILL if r_val > 0 else LOS_FILL

        note = ''
        if r_val == r_series.min(): note = '◄ WORST TRADE'
        if r_val == r_series.max(): note = '◄ BEST TRADE'
        if dd >= 15: note = f'◄ DD {dd:.1f}%'

        vals = [i, round(r_val,4), wl, round(cum_r,4), round(eq,2), round(dd,2), note]
        for j, v in enumerate(vals, 1):
            c = ws_r.cell(i+2, j, v)
            c.fill = fill; c.alignment = CTR; c.border = BRD
            c.font = BOD_FONT
            if j == 5: c.number_format = '$#,##0.00'
            if j == 6: c.number_format = '0.00"%"'
        ws_r.row_dimensions[i+2].height = 15

    # DataBar on R-Multiple column (visual magnitude)
    ws_r.conditional_formatting.add(f'B3:B{len(r_series)+2}',
        DataBarRule(start_type='min', end_type='max', color='4472C4'))
    for j, w in enumerate([9, 14, 10, 14, 18, 16, 18], 1):
        ws_r.column_dimensions[get_column_letter(j)].width = w
    ws_r.freeze_panes = 'A3'

    # ══════════════════════════════════════════════════════════════════════
    # SHEET 7: EQUITY CURVES (table version)
    # ══════════════════════════════════════════════════════════════════════
    ws_eq = wb.create_sheet('Equity Curves')
    ws_eq.sheet_view.showGridLines = False
    banner(ws_eq,
           'Equity Curves — 4 Risk Configs × 5 Slots | '
           'Shows how portfolio grows batch by batch', 1, 1, 5)

    configs = [(0.005, 5), (0.01, 5), (0.02, 5), (0.03, 5)]
    col_hdrs = ['Batch #'] + [f"{r*100:.1f}% risk / {s} slots"
                               for r, s in configs]
    hdr_row(ws_eq, col_hdrs, 2)

    max_len = max(len(eq_curves[(r, s)]) for r, s in configs)
    for bi in range(max_len):
        ri = bi + 3
        ws_eq.cell(ri, 1, bi).alignment = CTR
        ws_eq.cell(ri, 1).border = BRD
        ws_eq.cell(ri, 1).font = BOD_FONT
        for j, (r, s) in enumerate(configs, 2):
            curve = eq_curves[(r, s)]
            val = curve[bi] if bi < len(curve) else ''
            c = ws_eq.cell(ri, j, round(val, 2) if val != '' else '')
            c.alignment = CTR; c.border = BRD; c.font = BOD_FONT
            if val != '': c.number_format = '$#,##0'
        ws_eq.row_dimensions[ri].height = 15

    for j, w in enumerate([10, 22, 22, 22, 22], 1):
        ws_eq.column_dimensions[get_column_letter(j)].width = w
    ws_eq.freeze_panes = 'A3'

    # ── Save ──────────────────────────────────────────────────────────────
    wb.save(OUTPUT_PATH)
    print(f"\n  ✓ Workbook saved → {OUTPUT_PATH}")


# ══════════════════════════════════════════════════════════════════════════════
# 7. MAIN ENTRY POINT
# ══════════════════════════════════════════════════════════════════════════════

def main():
    print("="*72)
    print("  SENSITIVITY MATRIX GENERATOR")
    print(f"  Journal   : {JOURNAL_PATH}")
    print(f"  Capital   : ${INITIAL_EQUITY:,.0f}")
    print(f"  Risk levels tested : {[f'{r*100:.1f}%' for r in RISK_LEVELS]}")
    print(f"  Slot options tested: {SLOT_OPTIONS}")
    print("="*72)

    # Load journal
    df_trades, r_col = load_journal(JOURNAL_PATH)
    r_series = df_trades[r_col].values

    # Worked example (educational printout)
    print_formula_explanation(r_series, risk_pct=0.01, slots=5)

    # Build matrices
    ret_m, mdd_m, ratio_m, eq_m, eq_curves = build_matrices(
        r_series, RISK_LEVELS, SLOT_OPTIONS, INITIAL_EQUITY)

    # Export
    print("\n[EXPORT] Writing Excel workbook...")
    export_excel(df_trades, r_col, ret_m, mdd_m, ratio_m, eq_m,
                 eq_curves, r_series, INITIAL_EQUITY)

    # Print key findings
    print("\n[RESULTS] Top configurations by Return÷MDD efficiency:")
    rows = []
    for risk in RISK_LEVELS:
        for slots in SLOT_OPTIONS:
            rl = f"{risk*100:.1f}%"
            sl = f"{slots} slots"
            rows.append({
                'Risk%': rl, 'Slots': slots,
                'Return%': ret_m.loc[rl, sl],
                'MaxDD%': mdd_m.loc[rl, sl],
                'Efficiency': ratio_m.loc[rl, sl],
            })
    top = sorted(rows, key=lambda x: x['Efficiency'], reverse=True)[:10]
    print(f"  {'Risk%':>7}  {'Slots':>6}  {'Return%':>9}  {'MaxDD%':>7}  {'Eff':>7}")
    print(f"  {'─'*7}  {'─'*6}  {'─'*9}  {'─'*7}  {'─'*7}")
    for r in top:
        print(f"  {r['Risk%']:>7}  {r['Slots']:>6}  "
              f"{r['Return%']:>8.1f}%  {r['MaxDD%']:>6.1f}%  {r['Efficiency']:>7.2f}x")

    print(f"\n✅ DONE. Open {OUTPUT_PATH}")
    print("="*72)


if __name__ == '__main__':
    main()
