# XT Tokyo / London / New York Dual Hedge Backtester

Historical futures backtesting using XT API.

## Strategy

- Exchange: XT Futures
- Positions: LONG + SHORT simultaneously
- Entry: Immediately after first 30-minute session candle closes
- Stop Loss: User selectable
- Risk Reward: 1:2.2
- Take Profit: Automatically calculated
- One pair per day
- Remaining positions close at next selected session entry

## Trading Sessions

| Session | Local Start | Timezone |
|---------|-------------|----------|
| Tokyo | 09:00 | Asia/Tokyo |
| London | 08:00 | Europe/London |
| New York | 08:00 | America/New_York |

All sessions automatically account for daylight saving time.

## Supported Symbols

- BTC_USDT
- ETH_USDT
- SOL_USDT
- BNB_USDT
- XRP_USDT
- ADA_USDT

## Historical Period

- 30 days
- 60 days
- 100 days

## Stop Loss Options

- 0.5%
- 0.8%
- 0.9%
- 1.0%
- 1.5%

Take Profit = Stop Loss * 2.2

## Default Settings

- Fee: 0.06% per side
- Notional per position: 1000 USDT
- Funding: Excluded
- Slippage: Excluded

## Output

results/trades.csv
results/daily.csv
results/report.json

## Run locally

pip install -r requirements.txt

python backtest.py \
  --symbol btc_usdt \
  --days 30 \
  --stop-percent 0.8 \
  --session tokyo

## Data

XT Futures public API:
https://fapi.xt.com/future/market/v1/public/q/kline

Execution simulation uses 1-minute candles.

If SL and TP are both touched in one candle,
SL is assumed first.