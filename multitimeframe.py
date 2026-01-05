import backtrader as bt
import yfinance as yf
import pandas as pd


# --- CUSTOM DATA FEED ---
class PandasData(bt.feeds.PandasData):
    params = (
        ('datetime', None),
        ('open', 'Open'),
        ('high', 'High'),
        ('low', 'Low'),
        ('close', 'Close'),
        ('volume', 'Volume'),
        ('openinterest', None),
    )


class MultiTimeframeStrategy(bt.Strategy):
    params = (
        ('stop_atr_mult', 1.0),
        ('hold_period_hours', 5),
    )

    def log(self, txt, dt=None):
        # Use the datetime from the primary data feed (15m)
        dt = dt or self.data0.datetime.datetime(0)
        print(f'{dt} {txt}')

    def __init__(self):
        # Data0: 15 Minute Data (Primary, for execution)
        # Data1: Hourly Data (Resampled from Data0)
        # Data2: Daily Data (Separate feed, for trend)

        self.data15m = self.data0
        self.data1h = self.data1
        self.data1d = self.data2

        # DAILY INDICATORS (Calculated on Data2)
        self.ema50_d = bt.indicators.EMA(self.data1d.close, period=50)
        self.ema200_d = bt.indicators.EMA(self.data1d.close, period=200)
        self.rsi_d = bt.indicators.RSI(self.data1d.close, period=14)

        # HOURLY INDICATORS (Calculated on Data1 - Resampled)
        self.atr1h = bt.indicators.ATR(self.data1h, period=14)
        self.pivot_high = bt.indicators.Highest(self.data1h.high, period=20)

        self.order = None
        self.bars_held = 0
        self.entry_price = 0
        self.stop_price = 0
        self.target_price = 0

    def next(self):
        # Only trade if we have enough data for all indicators
        if len(self.data1d) < 200:
            return

        if self.order:
            return

        # 1. MANAGE POSITION
        if self.position:
            self.bars_held += 1

            # Exit 1: Time (5 hours = 20 bars of 15m)
            if self.bars_held >= (self.p.hold_period_hours * 4):
                self.log(f'EXIT: Time Limit ({self.bars_held} bars)')
                self.close()
                return

            # Exit 2: Stop Loss
            if self.data15m.close[0] < self.stop_price:
                self.log(f'EXIT: Stop Loss @ {self.data15m.close[0]:.2f}')
                self.close()
                return

            # Exit 3: Take Profit
            if self.data15m.close[0] > self.target_price:
                self.log(f'EXIT: Target Reached @ {self.data15m.close[0]:.2f}')
                self.close()
                return
            return

        # 2. ENTRY LOGIC

        # Check Daily Trend (Data2)
        daily_bullish = self.ema50_d[0] > self.ema200_d[0]
        daily_rsi_bull = self.rsi_d[0] > 50

        if not (daily_bullish and daily_rsi_bull):
            return

        # Check 15m Pattern (Bullish Engulfing)
        prev_open = self.data15m.open[-1]
        prev_close = self.data15m.close[-1]
        curr_open = self.data15m.open[0]
        curr_close = self.data15m.close[0]

        is_bullish_engulfing = (
            (prev_close < prev_open) and
            (curr_close > curr_open) and
            (curr_open <= prev_close) and
            (curr_close >= prev_open)
        )

        if is_bullish_engulfing:
            # Calculate Exits using Hourly Data
            current_atr = self.atr1h[0]

            self.entry_price = curr_close
            self.stop_price = self.entry_price - (current_atr * self.p.stop_atr_mult)

            # Resistance Target
            res_level = self.pivot_high[0]
            if res_level > self.entry_price + current_atr:
                self.target_price = res_level
            else:
                self.target_price = self.entry_price + (current_atr * 2.0)

            self.log(
                f'BUY SIGNAL @ {curr_close:.2f} | '
                f'Stop: {self.stop_price:.2f} | Tgt: {self.target_price:.2f}'
            )
            self.order = self.buy()
            self.bars_held = 0

    def notify_order(self, order):
        if order.status in [order.Completed]:
            if order.isbuy():
                self.log(f'BUY EXECUTED @ {order.executed.price:.2f}')
            elif order.issell():
                self.log(f'SELL EXECUTED @ {order.executed.price:.2f}')
            self.order = None
        elif order.status in [order.Canceled, order.Margin, order.Rejected]:
            self.order = None


def get_clean_data(ticker, period, interval):
    # Helper to download and clean data
    df = yf.download(ticker, period=period, interval=interval,
                     auto_adjust=True, progress=False)

    if isinstance(df.columns, pd.MultiIndex):
        df.columns = df.columns.get_level_values(0)

    # Standardize columns
    df = df[['Open', 'High', 'Low', 'Close', 'Volume']]

    # Remove timezone
    df.index = df.index.tz_localize(None)

    return df.dropna()


def run_strategy(ticker_symbol):
    cerebro = bt.Cerebro()

    print(f"Fetching data for {ticker_symbol}...")

    # 1. Download 15m Data (Short term, for execution)
    df_15m = get_clean_data(ticker_symbol, period="59d", interval="15m")

    # 2. Download Daily Data (Long term, for Trend Filter)
    df_daily = get_clean_data(ticker_symbol, period="2y", interval="1d")

    # CREATE FEEDS
    data0 = PandasData(dataname=df_15m)
    data2 = PandasData(dataname=df_daily)

    # ADD FEEDS TO CEREBRO
    cerebro.adddata(data0)  # Data0: 15m

    # Resample Data0 to get Data1 (Hourly)
    cerebro.resampledata(
        data0,
        timeframe=bt.TimeFrame.Minutes,
        compression=60
    )  # Data1

    # Add Data2 (Daily) as a separate external feed
    cerebro.adddata(data2)  # Data2: Daily

    # Add strategy
    cerebro.addstrategy(MultiTimeframeStrategy)
    cerebro.broker.setcash(100000.0)

    # Add analyzers BEFORE run
    cerebro.addanalyzer(bt.analyzers.SharpeRatio, _name='sharpe')
    cerebro.addanalyzer(bt.analyzers.DrawDown, _name='drawdown')
    cerebro.addanalyzer(bt.analyzers.TradeAnalyzer, _name='trades')
    cerebro.addanalyzer(bt.analyzers.Returns, _name='returns')

    print("Running Backtest...")
    results = cerebro.run()
    strat = results[0]

    # --- ANALYTICS / METRICS ---
    sharpe = strat.analyzers.sharpe.get_analysis()
    drawdown = strat.analyzers.drawdown.get_analysis()
    trades = strat.analyzers.trades.get_analysis()
    rets = strat.analyzers.returns.get_analysis()

    sr = sharpe.get('sharperatio', None)
    if sr is None:
        print("Sharpe Ratio: N/A")
    else:
        print(f"Sharpe Ratio: {sr:.2f}")

    max_dd = drawdown.get('max', {}).get('drawdown', None)
    if max_dd is not None:
        print(f"Max Drawdown: {max_dd:.2f}%")

    total_trades = trades.get('total', {}).get('total', 0)
    won_trades = trades.get('won', {}).get('total', 0)
    lost_trades = trades.get('lost', {}).get('total', 0)

    print(f"Total Trades: {total_trades}")
    print(f"Won Trades: {won_trades}")
    print(f"Lost Trades: {lost_trades}")

    if total_trades > 0:
        win_rate = (won_trades / total_trades) * 100
    else:
        win_rate = 0.0
    print(f"Win Rate: {win_rate:.2f}%")

    # Average win / loss and profit factor
    gross_win = trades.get('won', {}).get('pnl', {}).get('gross', 0.0)
    gross_loss = trades.get('lost', {}).get('pnl', {}).get('gross', 0.0)

    if won_trades > 0:
        avg_win = gross_win / won_trades
    else:
        avg_win = 0.0

    if lost_trades > 0:
        avg_loss = gross_loss / lost_trades
    else:
        avg_loss = 0.0

    print(f"Average Win: {avg_win:.2f}")
    print(f"Average Loss: {avg_loss:.2f}")

    if gross_loss != 0:
        profit_factor = abs(gross_win / gross_loss)
    else:
        profit_factor = float('inf')
    print(f"Profit Factor: {profit_factor:.2f}")

    # Returns (from Returns analyzer)
    total_return = rets.get('rtot', 0.0) * 100
    annual_return = rets.get('ravg', 0.0) * 100
    print(f"Total Return: {total_return:.2f}%")
    print(f"Annual Return: {annual_return:.2f}%")
    print("-" * 30)

    # Final equity
    print(f"Final Value: {cerebro.broker.getvalue():.2f}")

    # Plot
    cerebro.plot(style='candlestick', volume=False)


if __name__ == '__main__':
    ticker = input("Enter the stock ticker: ").upper()
    run_strategy(ticker)
