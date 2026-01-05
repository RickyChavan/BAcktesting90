import os
import yfinance as yf
import pandas as pd
import backtrader as bt


# -----------------------------
# Strategy: Trend + Engulfing (Long-only) + 1% trailing stop + take profit
# -----------------------------
class TrendEngulfingStrategy(bt.Strategy):
    params = (
        ('fast_period', 9),
        ('slow_period', 21),
        ('take_profit_pct', 3.0),
        ('risk_per_trade', 2.0),  # percent of cash to risk per trade (approx)
        ('trail_pct', 1.0),       # trailing stop percent (1%)
        ('can_short', False),     # do not short
    )

    def log(self, txt, dt=None):
        dt = dt or self.datas[0].datetime.datetime(0)
        # Uncomment for debugging:
        # print(f'{dt} {txt}')
        pass

    def __init__(self):
        # Data0 = Hourly, Data1 = Daily
        self.hourly_close = self.datas[0].close
        self.hourly_open = self.datas[0].open

        self.ema50 = bt.indicators.EMA(self.datas[1].close, period=self.p.fast_period)
        self.ema200 = bt.indicators.EMA(self.datas[1].close, period=self.p.slow_period)

        self.order = None

    def notify_order(self, order):
        if order.status in [order.Submitted, order.Accepted]:
            return

        if order.status in [order.Completed]:
            if order.isbuy():
                self.log(f'BUY EXECUTED, Price: {order.executed.price:.2f}')
            elif order.issell():
                # Sell here is only an EXIT from long (TP or trailing stop)
                self.log(f'SELL EXECUTED, Price: {order.executed.price:.2f}')
        elif order.status in [order.Canceled, order.Margin, order.Rejected]:
            self.log('Order Canceled/Margin/Rejected')

        self.order = None

    def next(self):
        if self.order:
            return

        # Long-only: only enter if flat
        if not self.position:
            # 1) Daily trend filter
            if self.ema50[0] <= self.ema200[0]:
                return

            # 2) Hourly bullish engulfing
            prev_open = self.hourly_open[-1]
            prev_close = self.hourly_close[-1]
            curr_open = self.hourly_open[0]
            curr_close = self.hourly_close[0]

            bullish_engulfing = (
                (prev_close < prev_open) and
                (curr_close > curr_open) and
                (curr_open <= prev_close) and
                (curr_close >= prev_open)
            )

            if not bullish_engulfing:
                return

            price = float(self.hourly_close[0])

            # Take-profit price
            limit_price = price * (1.0 + self.p.take_profit_pct / 100.0)

            # Trailing stop percent
            trail_pct = self.p.trail_pct / 100.0  # 0.01

            # Position sizing (approx): risk_per_trade% cash, with risk/share ~ price*trail_pct
            cash = float(self.broker.get_cash())
            risk_amt = cash * (self.p.risk_per_trade / 100.0)
            risk_per_share = price * trail_pct

            if risk_per_share <= 0:
                return

            size = int(risk_amt / risk_per_share)
            size = min(size, int(cash / price))  # cash guard

            if size <= 0:
                return

            self.log(f'LONG BUY SIGNAL @ {price:.2f} size={size}')

            # Bracket: entry + take-profit + trailing stop
            self.buy_bracket(
                size=size,
                price=price,
                limitprice=limit_price,
                stopprice=None,
                stopexec=bt.Order.StopTrail,
                stopargs=dict(trailpercent=trail_pct),
            )


# -----------------------------
# Helpers
# -----------------------------
BASE_DIR = os.path.dirname(os.path.abspath(__file__))


def fix_cols(df: pd.DataFrame) -> pd.DataFrame:
    """Convert columns from yfinance format to backtrader-friendly lowercase names."""
    df = df.copy()
    new_cols = []
    for col in df.columns:
        if isinstance(col, tuple):
            col = col[0]
        new_cols.append(str(col).lower().replace(' ', ''))
    df.columns = new_cols
    return df


def download_hourly_daily(ticker: str):
    hourly = yf.download(ticker, period="730d", interval="1h", auto_adjust=True, progress=False)
    daily = yf.download(ticker, period="5y", interval="1d", auto_adjust=True, progress=False)

    if hourly is None or daily is None or len(hourly) == 0 or len(daily) == 0:
        return None, None

    hourly = fix_cols(hourly.dropna())
    daily = fix_cols(daily.dropna())
    return hourly, daily


def get_sp500_tickers_from_csv(csv_path=None):
    """Read tickers from local SNP500.CSV with column 'Symbol'."""
    if csv_path is None:
        csv_path = os.path.join(BASE_DIR, "SNP500.CSV")

    df = pd.read_csv(csv_path)
    if "Symbol" not in df.columns:
        raise ValueError(f"CSV must contain a 'Symbol' column. Found columns: {list(df.columns)}")

    tickers = (
        df["Symbol"]
        .astype(str)
        .str.strip()
        .replace("", pd.NA)
        .dropna()
        .tolist()
    )

    # Yahoo convention: BRK.B -> BRK-B (if present)
    tickers = [t.replace(".", "-") for t in tickers]

    # De-duplicate while preserving order
    seen = set()
    out = []
    for t in tickers:
        if t not in seen:
            out.append(t)
            seen.add(t)
    return out


def extract_metrics(strat, cerebro, hourly_len):
    sharpe_a = strat.analyzers.sharpe.get_analysis()
    drawdown_a = strat.analyzers.drawdown.get_analysis()
    trades_a = strat.analyzers.trades.get_analysis()

    final_value = float(cerebro.broker.getvalue())
    start_value = 100000.0
    total_return = (final_value - start_value) / start_value * 100.0

    # Drawdown
    max_dd = None
    try:
        max_dd = float(drawdown_a.get("max", {}).get("drawdown", 0.0))
    except Exception:
        max_dd = None

    # Trades
    total_trades = int(trades_a.get("total", {}).get("total", 0) or 0)
    won_trades = int(trades_a.get("won", {}).get("total", 0) or 0)
    lost_trades = int(trades_a.get("lost", {}).get("total", 0) or 0)
    win_rate = (won_trades / total_trades * 100.0) if total_trades > 0 else 0.0

    # Avg win/loss
    avg_win = float(trades_a.get("won", {}).get("pnl", {}).get("average", 0.0) or 0.0)
    avg_loss = float(trades_a.get("lost", {}).get("pnl", {}).get("average", 0.0) or 0.0)

    # Profit factor (gross win / abs(gross loss))
    gross_win = float(trades_a.get("won", {}).get("pnl", {}).get("gross", 0.0) or 0.0)
    gross_loss = float(trades_a.get("lost", {}).get("pnl", {}).get("gross", 0.0) or 0.0)
    profit_factor = (gross_win / abs(gross_loss)) if gross_loss != 0 else float("inf")

    # Annual return approximation
    years = hourly_len / (252 * 7)  # your original assumption
    annual_return = (total_return / years) if years and years > 0 else 0.0

    sr = sharpe_a.get("sharperatio", None)

    return {
        "final_value": final_value,
        "sharpe_ratio": sr if sr is not None else float("nan"),
        "max_drawdown_pct": max_dd if max_dd is not None else float("nan"),
        "total_trades": total_trades,
        "won_trades": won_trades,
        "lost_trades": lost_trades,
        "win_rate_pct": win_rate,
        "avg_win": avg_win,
        "avg_loss": avg_loss,
        "profit_factor": profit_factor,
        "total_return_pct": total_return,
        "annual_return_pct": annual_return,
    }


def run_strategy_for_ticker(ticker_symbol: str):
    hourly_data, daily_data = download_hourly_daily(ticker_symbol)
    if hourly_data is None or daily_data is None:
        return {"ticker": ticker_symbol, "error": "download_failed"}

    cerebro = bt.Cerebro()
    cerebro.addstrategy(TrendEngulfingStrategy)

    cerebro.adddata(bt.feeds.PandasData(dataname=hourly_data), name="Hourly")
    cerebro.adddata(bt.feeds.PandasData(dataname=daily_data), name="Daily")

    cerebro.broker.setcash(100000.0)
    cerebro.broker.setcommission(commission=0.001)

    cerebro.addanalyzer(bt.analyzers.SharpeRatio, _name="sharpe")
    cerebro.addanalyzer(bt.analyzers.DrawDown, _name="drawdown")
    cerebro.addanalyzer(bt.analyzers.TradeAnalyzer, _name="trades")

    try:
        results = cerebro.run()
    except Exception as e:
        return {"ticker": ticker_symbol, "error": f"run_failed: {e}"}

    strat = results[0]
    metrics = extract_metrics(strat, cerebro, hourly_len=len(hourly_data))
    return {"ticker": ticker_symbol, "error": "", **metrics}


def run_sp500_batch(
    tickers_csv="SNP500.CSV",
    output_csv="sp500_backtest_results.csv",
    limit=None
):
    tickers = get_sp500_tickers_from_csv(os.path.join(BASE_DIR, tickers_csv))
    if limit is not None:
        tickers = tickers[:limit]

    results = []
    for i, tk in enumerate(tickers, start=1):
        print(f"[{i}/{len(tickers)}] Running {tk}...")
        results.append(run_strategy_for_ticker(tk))

    df_results = pd.DataFrame(results)
    df_results.to_csv(os.path.join(BASE_DIR, output_csv), index=False)
    print(f"\nSaved results to {output_csv}")


# Optional: single-ticker run with console report and plot
def run_single_ticker():
    ticker = input("Enter the stock ticker: ").upper().strip()
    res = run_strategy_for_ticker(ticker)

    if res.get("error"):
        print(f"Error for {ticker}: {res['error']}")
        return

    print(f"\n--- Backtest Results: Long‑Only Trend + Engulfing + 1% Trailing Stop ---")
    print("Starting Portfolio Value: 100000.00")
    print(f"Final Portfolio Value: {res['final_value']:.2f}")

    sr = res.get("sharpe_ratio")
    if sr != sr:  # NaN check
        print("Sharpe Ratio: N/A")
    else:
        print(f"Sharpe Ratio: {sr:.2f}")

    print(f"Max Drawdown: {res['max_drawdown_pct']:.2f}%")
    print(f"Total Trades: {res['total_trades']}")
    print(f"Won Trades: {res['won_trades']}")
    print(f"Lost Trades: {res['lost_trades']}")
    print(f"Win Rate: {res['win_rate_pct']:.2f}%")
    print(f"Average Win: {res['avg_win']:.2f}")
    print(f"Average Loss: {res['avg_loss']:.2f}")
    print(f"Profit Factor: {res['profit_factor']:.2f}")
    print(f"Total Return: {res['total_return_pct']:.2f}%")
    print(f"Annual Return: {res['annual_return_pct']:.2f}%")
    print("-" * 30)


if __name__ == "__main__":
    # Batch run using local SNP500.CSV (Symbol column)
    run_sp500_batch(tickers_csv="SNP500.CSV", output_csv="ema921.csv", limit=None)

    # Or test on a small subset:
    # run_sp500_batch(tickers_csv="SNP500.CSV", output_csv="sp500_backtest_results.csv", limit=10)

    # Or run one ticker:
    # run_single_ticker()
