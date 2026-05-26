# BAcktesting90 — Bachelor's Thesis Backtesting Framework

> **Signal or Size? Trading Framework Evaluation**  
> Bachelor's Thesis in Digital Economics — empirical backtesting of two trading frameworks on S&P 500 constituents across market regimes.

---

## Overview

This repository contains the full Python backtesting codebase developed for a Bachelor's thesis that empirically evaluates two trading frameworks:

- **High Probability Trading (HPT)** — based on Marcel Link's *High Probability Trading* (2003), a signal-driven approach centred on technical setups and trade quality.
- **Pivot Portfolio Strategy (PP)** — inspired by Van K. Tharp's *Super Trader*, a position-sizing-driven framework using pivot points and portfolio-level risk management.

The central research question is whether **signal quality** (HPT) or **position sizing discipline** (PP) is the dominant driver of systematic trading performance on S&P 500 stocks over a 90-day backtesting window (hence the repository name).

---

## Repository Structure

```
BAcktesting90/
│
├── highprobability.py              # Core HPT strategy engine
│
├── hpt_strategy_v2.1.py            # HPT strategy — version 2.1
├── hpt_strategy_v3.py              # HPT strategy — version 3 (latest)
│
├── pivot_portfolio_strategy_v7.py  # Pivot Portfolio strategy — version 7
├── pivot_portfolio_strategy_v8.py  # Pivot Portfolio strategy — version 8 (latest)
│
├── sensitivity_matrix.py           # Parameter sensitivity analysis runner
├── pivotpoint.txt                  # Pivot point calculation reference
│
├── outputhpt2-1/                   # Backtest outputs — HPT v2.1
├── outputhpt3/                     # Backtest outputs — HPT v3
├── outputppportfolio7/             # Backtest outputs — Pivot Portfolio v7
├── outputppportfolio8/             # Backtest outputs — Pivot Portfolio v8
│
├── hpt_strategy_v2-1.txt           # Strategy spec — HPT v2.1
├── hpt_strategy_v3.txt             # Strategy spec — HPT v3
├── pivot_portfolio_strategy_v7.txt # Strategy spec — PP v7
├── pivot_portfolio_strategy_v8.txt # Strategy spec — PP v8
└── sensitivitymatrics.txt          # Sensitivity matrix raw results
```

---

## Strategies

### High Probability Trading (HPT)

The HPT strategy implements Marcel Link's framework, targeting trades with a high probability of success based on technical signal confluence. Key components include:

- Multi-indicator signal filters (moving averages, RSI, volume confirmation)
- Trade entry and exit rules derived from price action setups
- Fixed fractional risk per trade with defined R-multiple targets
- Iterative refinements across versions v2.1 → v3

### Pivot Portfolio Strategy (PP)

The Pivot Portfolio strategy applies Van Tharp's position sizing philosophy using pivot point levels as structural support/resistance. Key components include:

- Daily and weekly pivot point calculation (Classic / Camarilla)
- Dynamic position sizing based on distance to pivot levels
- Portfolio-level risk allocation across multiple S&P 500 positions
- Sensitivity analysis over parameter grids (stop-loss %, take-profit multiplier, position size)

---

## Sensitivity Analysis

The `sensitivity_matrix.py` script performs a grid search over key strategy parameters, producing a matrix of performance metrics (net P&L, win rate, Sharpe-like ratio) to identify robust parameter regions. Output files are stored in the `output*/` folders and summarised in `sensitivitymatrics.txt`.

---

## Requirements

```
Python >= 3.12
pandas
numpy
yfinance   # S&P 500 OHLCV data
matplotlib
openpyxl   # Excel output for trade journals
```

Install dependencies:

```bash
pip install pandas numpy yfinance matplotlib openpyxl
```

---

## Usage

### Run HPT Backtest (latest version)

```bash
python hpt_strategy_v3.py
```

### Run Pivot Portfolio Backtest (latest version)

```bash
python pivot_portfolio_strategy_v8.py
```

### Run Sensitivity Analysis

```bash
python sensitivity_matrix.py
```

Results (trade journals and sensitivity matrices) are saved as `.xlsx` files in the respective `output*/` directories.

---

## Data

All price data is downloaded programmatically via `yfinance` using S&P 500 ticker symbols over the backtesting period. No external data files need to be provided manually.

---

## Academic Context

| Detail | Info |
|--------|------|
| Degree | Bachelor's in Digital Economics |
| Research question | Signal quality vs. position sizing as performance driver |
| Universe | S&P 500 constituents |
| Backtesting window | 90 trading days |
| Benchmarks | Marcel Link (HPT) · Van K. Tharp (PP) |
| Language | Python 3.12 |

---

## References

- Link, M. (2003). *High Probability Trading: Take the Steps to Become a Successful Trader*. McGraw-Hill.
- Tharp, V. K. (2008). *Super Trader: Make Consistent Profits in Good and Bad Markets*. McGraw-Hill.

---

## Author

**Riccardo Chavan** — Bachelor's Thesis, 2025/2026  
[GitHub: RickyChavan](https://github.com/RickyChavan)
