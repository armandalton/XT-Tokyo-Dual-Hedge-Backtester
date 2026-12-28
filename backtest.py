import os
import sys
import csv
import json
import time
import argparse
import requests

from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo
from collections import defaultdict

BASE_URL = "https://fapi.xt.com"
KLINE_URL = BASE_URL + "/future/market/v1/public/q/kline"

TOKYO = ZoneInfo("Asia/Tokyo")
UTC = timezone.utc

STOP_PCT = 0.00805
RR = 2.2
TP_PCT = STOP_PCT * RR

DEFAULT_FEE = 0.0006
INTERVALS = {"1m": 60_000, "30m": 1_800_000}
SYMBOLS = ["btc_usdt", "eth_usdt", "sol_usdt",
           "bnb_usdt", "xrp_usdt", "ada_usdt"]


def timestamp_ms(value):
    value = int(float(value))
    if value < 100_000_000_000:
        value *= 1000
    return value


def api_request(symbol, interval, start_ms, end_ms):
    params = {
        "symbol": symbol,
        "interval": interval,
        "startTime": start_ms,
        "endTime": end_ms,
        "limit": 1500
    }

    last_error = None

    for attempt in range(6):
        try:
            response = requests.get(
                KLINE_URL,
                params=params,
                timeout=30
            )

            if response.status_code == 429:
                time.sleep(2 ** attempt)
                continue

            response.raise_for_status()
            data = response.json()

            if data.get("error", {}).get("code"):
                raise RuntimeError(
                    str(data["error"])
                    + " "
                    + str(data.get("msgInfo", ""))
                )

            if data.get("returnCode", 0) not in (0, "0", None):
                raise RuntimeError(str(data))

            result = data.get("result")

            if result is None:
                raise RuntimeError(
                    f"Missing result in XT response: {data}"
                )

            return result

        except Exception as exc:
            last_error = exc
            if attempt < 5:
                time.sleep(min(2 ** attempt, 16))

    raise RuntimeError(
        f"XT API failed after retries: {last_error}"
    )


def parse_candle(item):
    if isinstance(item, dict):
        t = item.get("t")
        o = item.get("o")
        h = item.get("h")
        l = item.get("l")
        c = item.get("c")
        v = item.get("a", 0)
    elif isinstance(item, (list, tuple)) and len(item) >= 5:
        t, o, h, l, c = item[:5]
        v = item[5] if len(item) > 5 else 0
    else:
        raise ValueError(f"Unknown candle format: {item}")

    candle = {
        "t": timestamp_ms(t),
        "o": float(o),
        "h": float(h),
        "l": float(l),
        "c": float(c),
        "v": float(v or 0)
    }

    if min(candle["o"], candle["h"],
           candle["l"], candle["c"]) <= 0:
        raise ValueError("Invalid non-positive price")

    if candle["h"] < max(candle["o"], candle["c"]):
        raise ValueError("Invalid candle high")

    if candle["l"] > min(candle["o"], candle["c"]):
        raise ValueError("Invalid candle low")

    if candle["h"] < candle["l"]:
        raise ValueError("Invalid candle range")

    return candle


def fetch_history(symbol, interval, start_ms, end_ms):
    step = INTERVALS[interval]
    cursor = start_ms
    candles = {}

    print(f"\nDownloading {symbol} {interval}...")

    while cursor < end_ms:
        raw = api_request(
            symbol,
            interval,
            cursor,
            end_ms
        )

        batch = [parse_candle(x) for x in raw]

        if not batch:
            break

        batch.sort(key=lambda x: x["t"])

        new_count = 0

        for candle in batch:
            t = candle["t"]

            if start_ms <= t < end_ms:
                if t not in candles:
                    new_count += 1
                candles[t] = candle

        last_t = batch[-1]["t"]

        if last_t < cursor:
            raise RuntimeError(
                "API pagination did not advance."
            )

        next_cursor = last_t + step

        if next_cursor <= cursor:
            raise RuntimeError(
                "Pagination loop detected."
            )

        cursor = next_cursor

        print(
            f"\rReceived {len(candles)} candles",
            end="",
            flush=True
        )

        if len(batch) < 1500:
            break

        if new_count == 0:
            raise RuntimeError(
                "API returned no new candles; "
                "pagination stopped."
            )

        time.sleep(0.15)

    print()

    result = sorted(candles.values(), key=lambda x: x["t"])

    if not result:
        raise RuntimeError(
            f"No {interval} history received for {symbol}"
        )

    # Verify candle continuity.
    gaps = []

    for previous, current in zip(result, result[1:]):
        if current["t"] - previous["t"] != step:
            gaps.append((previous["t"], current["t"]))

    if gaps:
        print(
            f"WARNING: {len(gaps)} missing intervals "
            f"detected in {interval} data."
        )

    return result


def make_entries(candles_30m, days, now_ms):
    entries = {}

    for candle in candles_30m:
        open_time = datetime.fromtimestamp(
            candle["t"] / 1000,
            UTC
        )

        local_time = open_time.astimezone(TOKYO)
        close_ms = candle["t"] + INTERVALS["30m"]

        if (
            local_time.hour == 9
            and local_time.minute == 0
            and close_ms <= now_ms
        ):
            day = local_time.date().isoformat()

            entries[day] = {
                "date": day,
                "entry_time": close_ms,
                "entry_price": candle["c"]
            }

    selected = sorted(
        entries.values(),
        key=lambda x: x["entry_time"]
    )[-days:]

    if len(selected) < days:
        raise RuntimeError(
            f"Only {len(selected)} complete Tokyo sessions "
            f"found; requested {days}. "
            "Check XT historical data."
        )

    return selected


def calculate_pnl(side, entry, exit_price, fee_rate, notional):
    if side == "LONG":
        gross_pct = (exit_price / entry - 1) * 100
    else:
        gross_pct = (entry / exit_price - 1) * 100

    # Entry and exit taker fees.
    fee_usdt = (
        notional * fee_rate
        + notional * exit_price / entry * fee_rate
    )

    gross_usdt = notional * gross_pct / 100
    net_usdt = gross_usdt - fee_usdt

    return {
        "gross_pct": gross_pct,
        "gross_usdt": gross_usdt,
        "fee_usdt": fee_usdt,
        "net_usdt": net_usdt,
        "net_pct": net_usdt / notional * 100
    }


def simulate_leg(side, entry, minute_candles,
                 force_close_price, fee_rate, notional):

    price = entry["entry_price"]

    if side == "LONG":
        stop = price * (1 - STOP_PCT)
        target = price * (1 + TP_PCT)
    else:
        stop = price * (1 + STOP_PCT)
        target = price * (1 - TP_PCT)

    exit_price = None
    exit_reason = None
    exit_time = None

    for candle in minute_candles:
        o = candle["o"]
        h = candle["h"]
        l = candle["l"]

        if side == "LONG":
            stop_hit = l <= stop
            target_hit = h >= target

            # Conservative handling when both levels
            # are touched inside the same 1m candle.
            if stop_hit:
                exit_price = min(o, stop) if o <= stop else stop
                exit_reason = "SL" if not target_hit else "SL_BOTH_TOUCHED"
            elif target_hit:
                exit_price = target
                exit_reason = "TP"

        else:
            stop_hit = h >= stop
            target_hit = l <= target

            if stop_hit:
                exit_price = max(o, stop) if o >= stop else stop
                exit_reason = "SL" if not target_hit else "SL_BOTH_TOUCHED"
            elif target_hit:
                exit_price = target
                exit_reason = "TP"

        if exit_reason:
            exit_time = candle["t"]
            break

    if exit_price is None:
        exit_price = force_close_price["price"]
        exit_time = force_close_price["time"]
        exit_reason = force_close_price["reason"]

    pnl = calculate_pnl(
        side,
        price,
        exit_price,
        fee_rate,
        notional
    )

    return {
        "date": entry["date"],
        "side": side,
        "entry_time": entry["entry_time"],
        "entry_price": price,
        "stop_price": stop,
        "target_price": target,
        "exit_time": exit_time,
        "exit_price": exit_price,
        "exit_reason": exit_reason,
        **pnl
    }


def run_backtest(symbol, days, fee_rate, notional):

    now_ms = int(time.time() * 1000)

    now_utc = datetime.now(UTC)
    first_day = now_utc.astimezone(TOKYO).date() - timedelta(
        days=days + 5
    )

    start_dt = datetime(
        first_day.year,
        first_day.month,
        first_day.day,
        9, 0,
        tzinfo=TOKYO
    ).astimezone(UTC)

    start_ms = int(start_dt.timestamp() * 1000)

    print("=" * 55)
    print("TOKYO DUAL HEDGE BACKTEST")
    print("=" * 55)
    print("Symbol:", symbol)
    print("Period:", days, "days")
    print("SL:", STOP_PCT * 100, "%")
    print("TP:", TP_PCT * 100, "%")
    print("Fee per side:", fee_rate * 100, "%")
    print("Notional per leg:", notional, "USDT")

    candles_30m = fetch_history(
        symbol, "30m", start_ms, now_ms
    )

    candles_1m = fetch_history(
        symbol, "1m", start_ms, now_ms
    )

    entries = make_entries(
        candles_30m,
        days,
        now_ms
    )

    if len(entries) < 2:
        raise RuntimeError("Not enough entry sessions.")

    minute_index = {
        candle["t"]: candle
        for candle in candles_1m
    }

    trades = []
    daily = []

    for index, entry in enumerate(entries):

        if index + 1 < len(entries):
            next_entry = entries[index + 1]

            expiry = {
                "time": next_entry["entry_time"],
                "price": next_entry["entry_price"],
                "reason": "NEXT_TOKYO_OPEN"
            }
        else:
            last_candle = candles_1m[-1]

            if last_candle["t"] < entry["entry_time"]:
                raise RuntimeError(
                    "No minute data after final entry."
                )

            expiry = {
                "time": last_candle["t"] + 60_000,
                "price": last_candle["c"],
                "reason": "BACKTEST_END"
            }

        if index + 1 < len(entries):
            end_time = entries[index + 1]["entry_time"]
        else:
            end_time = expiry["time"]

        session_minutes = [
            c for c in candles_1m
            if entry["entry_time"] <= c["t"] < end_time
        ]

        if not session_minutes:
            raise RuntimeError(
                f"Missing minute data on {entry['date']}"
            )

        # A missing minute can hide an SL or TP.
        # Do not silently simulate through missing data.
        for previous, current in zip(
            session_minutes, session_minutes[1:]
        ):
            if current["t"] - previous["t"] != 60_000:
                raise RuntimeError(
                    f"Missing 1m candle during session "
                    f"{entry['date']}. "
                    "Backtest aborted to avoid false results."
                )

        # Validate first minute is present.
        if session_minutes[0]["t"] != entry["entry_time"]:
            raise RuntimeError(
                f"Missing first entry minute on {entry['date']}"
            )

        # Close old pair and open new pair at the same
        # next-session entry price, with no overlapping days.
        long_trade = simulate_leg(
            "LONG", entry, session_minutes,
            expiry, fee_rate, notional
        )

        short_trade = simulate_leg(
            "SHORT", entry, session_minutes,
            expiry, fee_rate, notional
        )

        trades.extend([long_trade, short_trade])

        day_pnl = (
            long_trade["net_usdt"]
            + short_trade["net_usdt"]
        )

        daily.append({
            "date": entry["date"],
            "entry_price": entry["entry_price"],
            "long_result": long_trade["exit_reason"],
            "short_result": short_trade["exit_reason"],
            "long_pnl": long_trade["net_usdt"],
            "short_pnl": short_trade["net_usdt"],
            "combined_pnl": day_pnl,
            "profitable_day": day_pnl > 0
        })

        print(
            f"{entry['date']} | "
            f"LONG {long_trade['exit_reason']} | "
            f"SHORT {short_trade['exit_reason']} | "
            f"NET ${day_pnl:.4f}"
        )

    return trades, daily


def summarize(trades, daily):

    def side_stats(side):
        data = [x for x in trades if x["side"] == side]

        wins = sum(1 for x in data if x["net_usdt"] > 0)
        losses = sum(1 for x in data if x["net_usdt"] < 0)

        profit = sum(x["net_usdt"] for x in data)
        gross_profit = sum(
            x["net_usdt"] for x in data
            if x["net_usdt"] > 0
        )
        gross_loss = abs(sum(
            x["net_usdt"] for x in data
            if x["net_usdt"] < 0
        ))

        return {
            "trades": len(data),
            "wins": wins,
            "losses": losses,
            "win_rate": wins / len(data) * 100 if data else 0,
            "net_profit": profit,
            "profit_factor": (
                gross_profit / gross_loss
                if gross_loss else None
            )
        }

    long_stats = side_stats("LONG")
    short_stats = side_stats("SHORT")

    positive_days = sum(
        1 for x in daily if x["combined_pnl"] > 0
    )

    total = sum(x["combined_pnl"] for x in daily)

    cumulative = 0
    peak = 0
    max_drawdown = 0

    for item in daily:
        cumulative += item["combined_pnl"]
        peak = max(peak, cumulative)
        max_drawdown = max(
            max_drawdown,
            peak - cumulative
        )

    total_fees = sum(x["fee_usdt"] for x in trades)

    return {
        "total_days": len(daily),
        "total_legs": len(trades),
        "long": long_stats,
        "short": short_stats,
        "profitable_days": positive_days,
        "combined_day_win_rate": (
            positive_days / len(daily) * 100
            if daily else 0
        ),
        "total_net_profit": total,
        "total_fees": total_fees,
        "average_daily_profit": (
            total / len(daily) if daily else 0
        ),
        "max_drawdown_usdt": max_drawdown,
        "max_drawdown_pct_of_one_leg_notional": (
            max_drawdown / NOTIONAL * 100
        )
    }


def save_csv(trades, daily):
    os.makedirs("results", exist_ok=True)

    with open(
        "results/trades.csv",
        "w",
        newline="",
        encoding="utf-8-sig"
    ) as f:
        writer = csv.DictWriter(
            f,
            fieldnames=list(trades[0].keys())
        )
        writer.writeheader()
        writer.writerows(trades)

    with open(
        "results/daily.csv",
        "w",
        newline="",
        encoding="utf-8-sig"
    ) as f:
        writer = csv.DictWriter(
            f,
            fieldnames=list(daily[0].keys())
        )
        writer.writeheader()
        writer.writerows(daily)


def main():

    parser = argparse.ArgumentParser()

    parser.add_argument(
        "--symbol",
        choices=SYMBOLS,
        required=True
    )

    parser.add_argument(
        "--days",
        type=int,
        choices=[30, 60, 100],
        required=True
    )

    parser.add_argument(
        "--fee",
        type=float,
        default=DEFAULT_FEE
    )

    parser.add_argument(
        "--notional",
        type=float,
        default=1000
    )

    args = parser.parse_args()

    global NOTIONAL
    NOTIONAL = args.notional

    if not 0 <= args.fee <= 0.01:
        raise ValueError("Invalid fee rate.")

    if args.notional <= 0:
        raise ValueError("Notional must be positive.")

    trades, daily = run_backtest(
        args.symbol,
        args.days,
        args.fee,
        args.notional
    )

    report = summarize(trades, daily)

    save_csv(trades, daily)

    output = {
        "symbol": args.symbol,
        "period_days": args.days,
        "stop_loss_percent": STOP_PCT * 100,
        "take_profit_percent": TP_PCT * 100,
        "fee_per_side_percent": args.fee * 100,
        "notional_per_leg": args.notional,
        "results": report
    }

    with open(
        "results/report.json",
        "w",
        encoding="utf-8"
    ) as f:
        json.dump(
            output,
            f,
            indent=4,
            ensure_ascii=False
        )

    print("\n" + "=" * 55)
    print("FINAL BACKTEST REPORT")
    print("=" * 55)

    print(json.dumps(
        output,
        indent=4,
        ensure_ascii=False
    ))

    print("\nResults saved in results/")


if __name__ == "__main__":
    try:
        main()
    except Exception as error:
        print("\nBACKTEST FAILED:")
        print(str(error))
        sys.exit(1)