import yfinance as yf
import pandas as pd
import backtrader as bt
from datetime import datetime

# --- STRATEGY CLASS (Same as before) ---
class TrendEngulfingStrategy(bt.Strategy):
    params = (
        ('fast_period', 50),
        ('slow_period', 200),
        ('stop_loss_pct', 1.0),
        ('take_profit_pct', 5.0),
        ('risk_per_trade', 2.0),
    )

    def log(self, txt, dt=None):
        dt = dt or self.datas[0].datetime.datetime(0)
        # Uncomment the line below if you want to see every trade log
        # print(f'{dt} {txt}')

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
                self.log(f'SELL EXECUTED, Price: {order.executed.price:.2f}')
        elif order.status in [order.Canceled, order.Margin, order.Rejected]:
            self.log('Order Canceled/Margin/Rejected')
        self.order = None

    def next(self):
        if self.order: return
        if not self.position:
            # 1. Daily Trend Filter
            if self.ema50[0] <= self.ema200[0]:
                return

            # 2. Hourly Bullish Engulfing
            prev_open = self.hourly_open[-1]
            prev_close = self.hourly_close[-1]
            curr_open = self.hourly_open[0]
            curr_close = self.hourly_close[0]

            if (prev_close < prev_open) and (curr_close > curr_open) and \
               (curr_open <= prev_close) and (curr_close >= prev_open):
                
                # 3. Sizing
                price = self.hourly_close[0]
                stop_price = price * (1.0 - self.params.stop_loss_pct / 100.0)
                limit_price = price * (1.0 + self.params.take_profit_pct / 100.0)
                
                cash = self.broker.get_cash()
                risk_amt = cash * (self.params.risk_per_trade / 100.0)
                risk_share = price - stop_price
                
                if risk_share > 0:
                    size = int(risk_amt / risk_share)
                    # Cash Guard
                    size = min(size, int(cash / price))
                    
                    if size > 0:
                        self.log(f'BUY SIGNAL @ {price:.2f}')
                        self.buy_bracket(size=size, price=price, stopprice=stop_price, limitprice=limit_price)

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
            if isinstance(col, tuple): col_str = str(col[0])
            else: col_str = str(col)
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
    
    # Safe extraction of trade stats
    total_trades = trade_analysis.total.total if 'total' in trade_analysis and 'total' in trade_analysis.total else 0
    won_trades = trade_analysis.won.total if 'won' in trade_analysis and 'total' in trade_analysis.won else 0
    lost_trades = trade_analysis.lost.total if 'lost' in trade_analysis and 'total' in trade_analysis.lost else 0
    win_rate = (won_trades / total_trades * 100) if total_trades > 0 else 0
    
    avg_win = trade_analysis.won.pnl.average if 'won' in trade_analysis and 'pnl' in trade_analysis.won else 0
    avg_loss = trade_analysis.lost.pnl.average if 'lost' in trade_analysis and 'pnl' in trade_analysis.lost else 0
    
    profit_factor = 0
    if lost_trades > 0 and avg_loss != 0:
         profit_factor = (won_trades * avg_win) / (lost_trades * abs(avg_loss))

    # Approx annual return based on hourly bars (assuming ~252 * 7 hours)
    # Using simple len(hourly_data) / (252*7) for years approximation
    years = len(hourly_data) / (252 * 7) 
    annual_return = total_return / years if years > 0 else 0

    # --- PRINT REPORT ---
    print(f"\n--- Backtest Results: Trend + Engulfing ---")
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
