import yfinance as yf
import pandas as pd
import backtrader as bt
from datetime import datetime


# --- STRATEGY CLASS ---
class TrendEngulfingStrategy(bt.Strategy):
    params = (
        ('fast_period', 9),
        ('slow_period', 21),
        ('stop_loss_pct', 1.0),      # kept for reference, not used directly
        ('take_profit_pct', 3.0),
        ('risk_per_trade', 2.0),
        ('trail_pct', 1.0),          # trailing stop in percent (1%)
        ('can_short', False),        # hard switch: no short selling
    )

    def log(self, txt, dt=None):
        dt = dt or self.datas[0].datetime.datetime(0)
        # print(f'{dt} {txt}')
        pass

    def __init__(self):
        self.hourly_close = self.datas[0].close
        self.hourly_open = self.datas[0].open

        # Daily Trend Indicators
        self.ema50 = bt.indicators.EMA(self.datas[1].close, period=self.params.fast_period)
        self.ema200 = bt.indicators.EMA(self.datas[1].close, period=self.params.slow_period)
        self.order = None

    def notify_order(self, order):
        if order.status in [order.Submitted, order.Accepted]:
            return

        if order.status in [order.Completed]:
            if order.isbuy():
                self.log(f'BUY EXECUTED, Price: {order.executed.price:.2f}')
            elif order.issell():
                # This will only happen when the stop or take‑profit of a long position is hit.
                self.log(f'SELL EXECUTED, Price: {order.executed.price:.2f}')
        elif order.status in [order.Canceled, order.Margin, order.Rejected]:
            self.log('Order Canceled/Margin/Rejected')

        self.order = None

    def next(self):
        if self.order:
            return

        # Only manage/enter LONG positions; never open shorts
        if not self.position:
            # 1. Daily Trend Filter (only trade when uptrend)
            if self.ema50[0] <= self.ema200[0]:
                return

            # 2. Hourly Bullish Engulfing pattern for LONG entry only
            prev_open = self.hourly_open[-1]
            prev_close = self.hourly_close[-1]
            curr_open = self.hourly_open[0]
            curr_close = self.hourly_close[0]

            if (prev_close < prev_open) and (curr_close > curr_open) and \
               (curr_open <= prev_close) and (curr_close >= prev_open):

                price = self.hourly_close[0]

                # Take-profit price (fixed 5% above entry)
                limit_price = price * (1.0 + self.params.take_profit_pct / 100.0)

                # Position sizing using 1% trailing as risk per share
                cash = self.broker.get_cash()
                risk_amt = cash * (self.params.risk_per_trade / 100.0)

                trail_pct = self.params.trail_pct / 100.0   # 0.01 for 1%
                risk_share = price * trail_pct

                if risk_share > 0:
                    size = int(risk_amt / risk_share)
                    size = min(size, int(cash / price))

                    if size > 0:
                        self.log(f'LONG BUY SIGNAL @ {price:.2f} size={size}')

                        # LONG‑ONLY BRACKET with trailing stop
                        self.buy_bracket(
                            size=size,
                            price=price,                 # main entry
                            limitprice=limit_price,      # take profit
                            stopprice=None,              # replaced by StopTrail
                            stopexec=bt.Order.StopTrail,
                            stopargs=dict(
                                trailpercent=trail_pct   # 1% trailing stop
                            )
                        )
        else:
            # Already in a long position: exits are managed automatically by the bracket
            # No manual shorting logic is added.
            pass


# --- EXECUTION FUNCTION ---
def run_strategy():
    ticker = input("Enter the stock ticker: ").upper()
    print("Downloading data...")

    # Download Data
    hourly_data = yf.download(ticker, period="730d", interval="1h")
    daily_data = yf.download(ticker, period="5y", interval="1d")

    if len(hourly_data) == 0 or len(daily_data) == 0:
        print("Error: Could not download data.")
        return

    # Clean & Fix Columns
    hourly_data = hourly_data.dropna()
    daily_data = daily_data.dropna()

    def fix_cols(df):
        df = df.copy()
        new_cols = []
        for col in df.columns:
            if isinstance(col, tuple):
                col_str = str(col[0])
            else:
                col_str = str(col)
            new_cols.append(col_str.lower().replace(' ', ''))
        df.columns = new_cols
        return df

    hourly_data = fix_cols(hourly_data)
    daily_data = fix_cols(daily_data)

    cerebro = bt.Cerebro()
    cerebro.addstrategy(TrendEngulfingStrategy)

    # Data Feeds
    cerebro.adddata(bt.feeds.PandasData(dataname=hourly_data), name='Hourly')
    cerebro.adddata(bt.feeds.PandasData(dataname=daily_data), name='Daily')

    cerebro.broker.setcash(100000.0)
    cerebro.broker.setcommission(commission=0.001)

    # --- ADD ANALYZERS ---
    cerebro.addanalyzer(bt.analyzers.SharpeRatio, _name='sharpe')
    cerebro.addanalyzer(bt.analyzers.DrawDown, _name='drawdown')
    cerebro.addanalyzer(bt.analyzers.TradeAnalyzer, _name='trades')

    print(f"\nRunning backtest...")
    results = cerebro.run()
    strat = results[0]

    # --- CALCULATE METRICS ---
    final_value = cerebro.broker.getvalue()
    sharpe = strat.analyzers.sharpe.get_analysis()
    drawdown = strat.analyzers.drawdown.get_analysis()
    trade_analysis = strat.analyzers.trades.get_analysis()

    total_return = (final_value - 100000) / 100000 * 100

    total_trades = trade_analysis.total.total if 'total' in trade_analysis and 'total' in trade_analysis.total else 0
    won_trades = trade_analysis.won.total if 'won' in trade_analysis and 'total' in trade_analysis.won else 0
    lost_trades = trade_analysis.lost.total if 'lost' in trade_analysis and 'total' in trade_analysis.lost else 0
    win_rate = (won_trades / total_trades * 100) if total_trades > 0 else 0

    avg_win = trade_analysis.won.pnl.average if 'won' in trade_analysis and 'pnl' in trade_analysis.won else 0
    avg_loss = trade_analysis.lost.pnl.average if 'lost' in trade_analysis and 'pnl' in trade_analysis.lost else 0

    profit_factor = 0
    if lost_trades > 0 and avg_loss != 0:
        profit_factor = (won_trades * avg_win) / (lost_trades * abs(avg_loss))

    years = len(hourly_data) / (252 * 7)
    annual_return = total_return / years if years > 0 else 0

    # --- PRINT REPORT ---
    print(f"\n--- Backtest Results: Long‑Only Trend + Engulfing + 1% Trailing Stop ---")
    print(f"Starting Portfolio Value: 100000.00")
    print(f"Final Portfolio Value: {final_value:.2f}")

    sr = sharpe.get('sharperatio', None)
    if sr is None:
        print(f"Sharpe Ratio: N/A")
    else:
        print(f"Sharpe Ratio: {sr:.2f}")

    print(f"Max Drawdown: {drawdown.max.drawdown:.2f}%")
    print(f"Total Trades: {total_trades}")
    print(f"Won Trades: {won_trades}")
    print(f"Lost Trades: {lost_trades}")
    print(f"Win Rate: {win_rate:.2f}%")
    print(f"Average Win: {avg_win:.2f}")
    print(f"Average Loss: {avg_loss:.2f}")
    print(f"Profit Factor: {profit_factor:.2f}")
    print(f"Total Return: {total_return:.2f}%")
    print(f"Annual Return: {annual_return:.2f}%")
    print("-" * 30)

    cerebro.plot(style='candlestick', volume=False)


if __name__ == "__main__":
    run_strategy()
