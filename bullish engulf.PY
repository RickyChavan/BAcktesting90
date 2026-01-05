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
    # 15m data for the requested strategy
    min15_data = yf.download(ticker, period="max", interval="1h")
except Exception as e:
    print(f"Error downloading data: {e}")
    min15_data = pd.DataFrame()

# Clean data
min15_data = min15_data.dropna()

# --- NEW STRATEGY CLASS ---
class BullishEngulfing(bt.Strategy):
    params = (
        ('stop_loss_pct', 1.0),   # 1% Stop Loss
        ('take_profit_pct', 2.0), # 2% Take Profit
        ('risk_per_trade', 2.0),  # Risk 2% of account per trade
    )

    def log(self, txt, dt=None):
        dt = dt or self.datas[0].datetime.datetime(0)
        print(f'{dt} {txt}')

    def __init__(self):
        self.dataclose = self.data.close
        self.dataopen = self.data.open
        self.datahigh = self.data.high
        self.datalow = self.data.low
        self.order = None

    def notify_order(self, order):
        if order.status in [order.Submitted, order.Accepted]:
            return

        if order.status in [order.Completed]:
            if order.isbuy():
                self.log(f'BUY EXECUTED, Price: {order.executed.price:.2f}, Cost: {order.executed.value:.2f}, Comm: {order.executed.comm:.2f}')
            elif order.issell():
                self.log(f'SELL EXECUTED, Price: {order.executed.price:.2f}, Cost: {order.executed.value:.2f}, Comm: {order.executed.comm:.2f}')
            self.bar_executed = len(self)

        elif order.status in [order.Canceled, order.Margin, order.Rejected]:
            self.log('Order Canceled/Margin/Rejected')

        self.order = None

    def next(self):
        # Allow open orders to complete before issuing new ones
        if self.order:
            return

        # Check if we are in the market
        if not self.position:
            # --- BULLISH ENGULFING LOGIC ---
            # 1. Previous candle was Bearish (Close < Open)
            # 2. Current candle is Bullish (Close > Open)
            # 3. Current Open <= Previous Close (Gap down or equal)
            # 4. Current Close >= Previous Open (Engulfs the body)
            
            prev_open = self.dataopen[-1]
            prev_close = self.dataclose[-1]
            curr_open = self.dataopen[0]
            curr_close = self.dataclose[0]

            is_prev_bearish = prev_close < prev_open
            is_curr_bullish = curr_close > curr_open
            
            # Note: In crypto/24h markets, open=close is common. 
            # In stocks, we check if the body engulfs the previous body.
            engulfs_body = (curr_open <= prev_close) and (curr_close >= prev_open)

            if is_prev_bearish and is_curr_bullish and engulfs_body:
                
                # Calculate Position Size based on Risk
                # Risk Amount = Account Value * 2%
                # Stop Loss Price = Current Close * (1 - 1%)
                # Risk Per Share = Current Close - Stop Loss Price
                # Size = Risk Amount / Risk Per Share
                
                price = self.dataclose[0]
                stop_price = price * (1.0 - self.params.stop_loss_pct / 100.0)
                limit_price = price * (1.0 + self.params.take_profit_pct / 100.0)
                
                cash = self.broker.get_cash()
                risk_amount = cash * (self.params.risk_per_trade / 100.0)
                risk_per_share = price - stop_price
                
                if risk_per_share > 0:
                    size = int(risk_amount / risk_per_share)
                else:
                    size = 1 # Fallback
                # --- NEW FIX: CAP SIZE TO AVAILABLE CASH ---
                # Ensure we don't spend more than we have
                max_affordable_shares = int(cash / price)

                 # Take the smaller of the two: Risk-based size OR Cash-based size
                size = min(size, max_affordable_shares)

                if size > 0:
                    self.log(f'BULLISH ENGULFING DETECTED - BUY CREATE, Price: {price:.2f}, Stop: {stop_price:.2f}, Limit: {limit_price:.2f}')
                    
                    # BUY BRACKET ORDER (Entry + Stop Loss + Take Profit)
                    self.buy_bracket(size=size, price=price, stopprice=stop_price, limitprice=limit_price)

# Function to run backtest
def run_backtest(data, name):
    if len(data) == 0:
        print(f"Skipping {name}: No data.")
        return

    cerebro = bt.Cerebro()
    
    # Add the Bullish Engulfing Strategy
    cerebro.addstrategy(BullishEngulfing)
    
    cerebro.broker.setcash(100000.0)
    cerebro.broker.setcommission(commission=0.001)

    # --- FIX: Safe Column Renaming for yfinance compatibility ---
    data = data.copy()
    new_cols = []
    for col in data.columns:
        if isinstance(col, tuple):
            col_str = str(col[0]) # Take the top level (Price Type)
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

    # Print report
    print(f"\n--- {name} Backtest Results (Bullish Engulfing) ---")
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
    print("-" * 30)

    # Plot
    cerebro.plot(style='candlestick', volume=False)

# Run specifically on 15-minute data
run_backtest(min15_data, "15-Minute")
