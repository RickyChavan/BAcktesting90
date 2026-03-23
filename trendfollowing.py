import backtrader as bt
import yfinance as yf
import pandas as pd
import numpy as np

# =========================
# CLEAN DATA
# =========================
def clean_df(df):
    if isinstance(df.columns, pd.MultiIndex):
        df.columns = df.columns.get_level_values(0)

    df = df.rename(columns={
        'Open': 'open',
        'High': 'high',
        'Low': 'low',
        'Close': 'close',
        'Adj Close': 'close',
        'Volume': 'volume'
    })

    df.index = pd.to_datetime(df.index)
    df = df.dropna()

    return df


def get_data(symbol):
    df_daily = yf.download(symbol, interval='1d', period='1y')
    df_hour = yf.download(symbol, interval='60m', period='60d')
    df_5m = yf.download(symbol, interval='5m', period='30d')

    return clean_df(df_daily), clean_df(df_hour), clean_df(df_5m)


# =========================
# STRATEGY
# =========================
class ThesisStrategy(bt.Strategy):

    params = dict(risk_perc=0.01)

    def __init__(self):
        self.data5 = self.datas[0]
        self.data1h = self.datas[1]
        self.data1d = self.datas[2]

        self.ema21 = bt.ind.EMA(self.data1h.close, period=21)
        self.ema50 = bt.ind.EMA(self.data1h.close, period=50)
        self.atr = bt.ind.ATR(self.data1h, period=14)

        self.trade_data = []
        self.equity_curve = []

    def next(self):

        self.equity_curve.append(self.broker.getvalue())

        if self.position:
            return

        price = self.data5.close[0]

        # Simple entry to ensure enough trades
        if price > self.ema21[0]:

            stop = price - self.atr[0]
            risk = price - stop

            if risk <= 0:
                return

            size = (self.broker.getvalue() * self.p.risk_perc) / risk

            self.buy(size=size)

            self.entry_price = price
            self.stop_price = stop
            self.risk = risk

        elif price < self.ema21[0]:

            stop = price + self.atr[0]
            risk = stop - price

            if risk <= 0:
                return

            size = (self.broker.getvalue() * self.p.risk_perc) / risk

            self.sell(size=size)

            self.entry_price = price
            self.stop_price = stop
            self.risk = risk

    def notify_trade(self, trade):
        if trade.isclosed:
            pnl = trade.pnl
            r = pnl / self.risk if self.risk != 0 else 0

            self.trade_data.append({
                "Entry": self.entry_price,
                "Exit": trade.price,
                "PnL": pnl,
                "R": r
            })


# =========================
# PERFORMANCE METRICS
# =========================
def analyze(strategy):

    trades = pd.DataFrame(strategy.trade_data)

    if trades.empty:
        return {}

    wins = len(trades[trades["PnL"] > 0])
    losses = len(trades[trades["PnL"] <= 0])

    expectancy = trades["R"].mean()

    equity = np.array(strategy.equity_curve)
    max_dd = np.max(np.maximum.accumulate(equity) - equity)

    return {
        "Total Trades": len(trades),
        "Wins": wins,
        "Losses": losses,
        "Win Rate": wins / len(trades),
        "Avg R": expectancy,
        "Max Drawdown": max_dd
    }


# =========================
# SENSITIVITY ANALYSIS
# =========================
def sensitivity(symbol):

    results = []

    for risk in [0.005, 0.01, 0.015, 0.02]:

        cerebro = bt.Cerebro()
        cerebro.broker.set_cash(10000)

        df_d, df_h, df_5 = get_data(symbol)

        cerebro.adddata(bt.feeds.PandasData(dataname=df_5))
        cerebro.adddata(bt.feeds.PandasData(dataname=df_h))
        cerebro.adddata(bt.feeds.PandasData(dataname=df_d))

        cerebro.addstrategy(ThesisStrategy, risk_perc=risk)

        strat = cerebro.run()[0]

        final_value = cerebro.broker.getvalue()

        results.append({
            "Risk %": risk,
            "Final Equity": final_value
        })

    df = pd.DataFrame(results)
    df.to_excel("sensitivity_analysis.xlsx", index=False)

    return df


# =========================
# MAIN
# =========================
if __name__ == "__main__":

    symbol = "AAPL"

    cerebro = bt.Cerebro()
    cerebro.broker.set_cash(10000)

    df_d, df_h, df_5 = get_data(symbol)

    cerebro.adddata(bt.feeds.PandasData(dataname=df_5))
    cerebro.adddata(bt.feeds.PandasData(dataname=df_h))
    cerebro.adddata(bt.feeds.PandasData(dataname=df_d))

    cerebro.addstrategy(ThesisStrategy)

    strategies = cerebro.run()
    strat = strategies[0]

    print("\nFinal Portfolio Value:", cerebro.broker.getvalue())

    results = analyze(strat)
    print("\nPerformance Metrics:")
    print(results)

    # Save trades
    pd.DataFrame(strat.trade_data).to_excel("trades.xlsx", index=False)

    # Save equity curve
    pd.DataFrame(strat.equity_curve, columns=["Equity"]).to_excel("equity_curve.xlsx", index=False)

    # Sensitivity
    print("\nRunning Sensitivity Analysis...")
    print(sensitivity(symbol))