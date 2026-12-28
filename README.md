# XT-Tokyo-Dual-Hedge-Backtester
# XT Tokyo Dual Hedge Backtester

Automated historical backtesting using XT Futures API.

## Strategy

- Exchange: XT Futures
- Session: Tokyo
- Timezone: Asia/Tokyo
- Entry: After first 30m candle closes
- Entry time: 09:30 Tokyo
- Positions: Long + Short
- Stop Loss: 0.805%
- Risk Reward: 1:2.2
- Take Profit: 1.771%
- One new pair per Tokyo session
- Remaining positions close at next session entry.

## Backtest options

- BTC
- ETH
- SOL
- BNB
- XRP
- ADA

Periods:
- 30 days
- 60 days
- 100 days

## Running locally

Install:

pip install -r requirements.txt

Run:

python backtest.py --symbol btc_usdt --days 30

## Outputs

results/trades.csv
results/daily.csv
results/report.json

## Fees

Default taker fee:
0.06% per side.

## Important

The backtest uses historical one-minute candles
to simulate stop loss and take profit.

If both SL and TP are touched in the same candle,
the stop loss is assumed first.

Missing one-minute candles cause the backtest
to stop rather than silently produce unreliable results.

This project does not execute real trades.