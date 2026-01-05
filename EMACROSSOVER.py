import yfinance as yf
import pandas as pd
import numpy as np
import backtrader as bt
from datetime import datetime

# Ask for ticker
ticker = input("Enter the stock ticker: ").upper()

# Download data
print("Downloading data...")
try:
    daily_data = yf.download(ticker, period="max", interval="1d")
    hourly_data = yf.download(ticker, period="730d", interval="1h")
    min15_data = yf.download(ticker, period="60d", interval="15m")
except Exception as e:
    print(f"Error downloading data: {e}")
    daily_data = pd.DataFrame()
    hourly_data = pd.DataFrame()
    min15_data = pd.DataFrame()

# Clean data
daily_data = daily_data.dropna()
hourly_data = hourly_data.dropna()
min15_data = min15_data.dropna()

# Backtrader Strategy
class EMACrossover(bt.Strategy):
    params = (('fast', 50), ('slow', 200))

    def log(self, txt, dt=None):
        dt = dt or self.datas[0].datetime.date(0)
        print(f'{dt.isoformat()} {txt}')

    def __init__(self):
        self.dataclose = self.data.close
        self.fast_ema = bt.indicators.EMA(self.dataclose, period=self.p.fast)
        self.slow_ema = bt.indicators.EMA(self.dataclose, period=self.p.slow)
        self.crossover = bt.indicators.CrossOver(self.fast_ema, self.slow_ema)

    def next(self):
        if not self.position:
            if self.crossover > 0:
                self.log(f'BUY CREATE, {self.dataclose[0]:.2f}')
                self.buy()
        elif self.crossover < 0:
            self.log(f'SELL CREATE, {self.dataclose[0]:.2f}')
            self.sell()

# Function to run backtest
def run_backtest(data, name):
    if len(data) == 0:
        print(f"Skipping {name}: No data.")
        return

    cerebro = bt.Cerebro()
    cerebro.addstrategy(EMACrossover)
    cerebro.broker.setcash(100000.0)
    cerebro.broker.setcommission(commission=0.001)

    # --- FIX: Safe Column Renaming ---
    data = data.copy()
    new_cols = []
    for col in data.columns:
        if isinstance(col, tuple):
            col_str = str(col[0])
        else:
            col_str = str(col)
        new_cols.append(col_str.lower().replace(' ', ''))
    data.columns = new_cols
    # ---------------------------------

    data_feed = bt.feeds.PandasData(dataname=data)
    cerebro.adddata(data_feed)

    cerebro.addanalyzer(bt.analyzers.SharpeRatio, _name='sharpe')
    cerebro.addanalyzer(bt.analyzers.DrawDown, _name='drawdown')
    cerebro.addanalyzer(bt.analyzers.TradeAnalyzer, _name='trades')

    print(f"\nRunning backtest for {name}...")
    results = cerebro.run()
    strat = results[0]

    # Calculate Metrics
    final_value = cerebro.broker.getvalue()
    sharpe = strat.analyzers.sharpe.get_analysis()
    drawdown = strat.analyzers.drawdown.get_analysis()
    trade_analysis = strat.analyzers.trades.get_analysis()

    total_return = (final_value - 100000) / 100000 * 100
    
    total_trades = trade_analysis.total.total if 'total' in trade_analysis and 'total' in trade_analysis.total else 0
    won_trades = trade_analysis.won.total if 'won' in trade_analysis and 'total' in trade_analysis.won else 0
    lost_trades = trade_analysis.lost.total if 'lost' in trade_analysis and 'total' in trade_analysis.lost else 0
    win_rate = (won_trades / total_trades * 100) if total_trades > 0 else 0
    
    avg_win = trade_analysis.won.pnl.average if 'won' in trade_analysis and 'pnl' in trade_analysis.won and 'average' in trade_analysis.won.pnl else 0
    avg_loss = trade_analysis.lost.pnl.average if 'lost' in trade_analysis and 'pnl' in trade_analysis.lost and 'average' in trade_analysis.lost.pnl else 0
    
    profit_factor = 0
    if lost_trades > 0 and avg_loss != 0:
         profit_factor = (won_trades * avg_win) / (lost_trades * abs(avg_loss))

    annual_return = total_return / (len(data) / 252) if len(data) > 0 else 0

    # Print report BEFORE plotting so you see it immediately
    print(f"\n--- {name} Backtest Results ---")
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

    # Plot
    # Note: If you want to run all backtests without pausing, 
    # comment out this line or verify your IDE settings for non-blocking plots.
    cerebro.plot(style='candlestick', volume=False)

# Run for each timeframe

run_backtest(min15_data, "15-Minute")
