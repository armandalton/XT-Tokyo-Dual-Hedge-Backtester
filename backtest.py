import os
import sys
import csv
import json
import time
import argparse
import requests

from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo
from bisect import bisect_left

# ==================================================
# CONFIGURATION
# ==================================================

BASE_URL = "https://fapi.xt.com"
KLINE_URL = BASE_URL + "/future/market/v1/public/q/kline"

UTC = timezone.utc

SYMBOLS = [
    "btc_usdt",
    "eth_usdt",
    "sol_usdt",
    "bnb_usdt",
    "xrp_usdt",
    "ada_usdt"
]

SESSIONS = {
    "tokyo": {
        "timezone": "Asia/Tokyo",
        "hour": 9,
        "minute": 0
    },
    "london": {
        "timezone": "Europe/London",
        "hour": 8,
        "minute": 0
    },
    "new_york": {
        "timezone": "America/New_York",
        "hour": 8,
        "minute": 0
    }
}

INTERVALS = {
    "1m": 60_000,
    "30m": 1_800_000
}

RR = 2.2

DEFAULT_FEE = 0.0006
DEFAULT_NOTIONAL = 1000.0

MAX_RETRIES = 6


# ==================================================
# TIME UTILITIES
# ==================================================

def to_ms(dt):
    return int(dt.timestamp() * 1000)


def from_ms(ms):
    return datetime.fromtimestamp(ms / 1000, UTC)


def align_time(ms, interval):
    return (ms // interval) * interval


# ==================================================
# API
# ==================================================

def api_request(symbol, interval, start_ms, end_ms):

    params = {
        "symbol": symbol,
        "interval": interval,
        "startTime": start_ms,
        "endTime": end_ms,
        "limit": 1500
    }

    last_error = None

    for attempt in range(MAX_RETRIES):

        try:

            response = requests.get(
                KLINE_URL,
                params=params,
                timeout=(10, 40)
            )

            if response.status_code == 429:
                time.sleep(min(2 ** attempt, 30))
                continue

            response.raise_for_status()

            data = response.json()

            error = data.get("error")

            if error:
                if isinstance(error, dict):
                    code = error.get("code")
                    message = error.get("msg")
                else:
                    code = error
                    message = ""

                if code:
                    raise RuntimeError(
                        f"XT API error: {code} {message}"
                    )

            if data.get("returnCode") not in (0, "0", None):
                raise RuntimeError(
                    f"XT returnCode error: {data}"
                )

            result = data.get("result")

            if not isinstance(result, list):
                raise RuntimeError(
                    "XT returned invalid candle result."
                )

            return result

        except Exception as exc:

            last_error = exc

            if attempt < MAX_RETRIES - 1:
                time.sleep(min(2 ** attempt, 30))

    raise RuntimeError(
        f"XT API failed: {last_error}"
    )


# ==================================================
# CANDLE PARSER
# ==================================================

def parse_candle(item):

    if not isinstance(item, dict):
        raise ValueError("Unexpected XT candle format.")

    candle = {
        "t": int(float(item["t"])),
        "o": float(item["o"]),
        "h": float(item["h"]),
        "l": float(item["l"]),
        "c": float(item["c"]),
        "v": float(item.get("a", 0) or 0)
    }

    if candle["t"] < 100_000_000_000:
        raise ValueError("Expected millisecond timestamps.")

    prices = [
        candle["o"],
        candle["h"],
        candle["l"],
        candle["c"]
    ]

    if any(p <= 0 for p in prices):
        raise ValueError("Invalid candle price.")

    if candle["h"] < max(candle["o"], candle["c"]):
        raise ValueError("Invalid candle high.")

    if candle["l"] > min(candle["o"], candle["c"]):
        raise ValueError("Invalid candle low.")

    if candle["h"] < candle["l"]:
        raise ValueError("Invalid candle range.")

    return candle


# ==================================================
# HISTORICAL DATA
# ==================================================

def fetch_history(symbol, interval, start_ms, end_ms):

    step = INTERVALS[interval]

    cursor = align_time(start_ms, step)

    candles = {}

    print(
        f"\nDownloading {symbol} | {interval}"
    )

    while cursor < end_ms:

        batch_raw = api_request(
            symbol,
            interval,
            cursor,
            end_ms
        )

        batch = [
            parse_candle(x)
            for x in batch_raw
        ]

        if not batch:
            break

        batch.sort(key=lambda x: x["t"])

        new_count = 0

        for candle in batch:

            timestamp = candle["t"]

            if start_ms <= timestamp < end_ms:

                if timestamp not in candles:
                    new_count += 1

                candles[timestamp] = candle

        last_timestamp = batch[-1]["t"]

        if last_timestamp < cursor:
            raise RuntimeError(
                "XT pagination moved backwards."
            )

        next_cursor = align_time(
            last_timestamp,
            step
        ) + step

        if next_cursor <= cursor:
            raise RuntimeError(
                "XT pagination did not advance."
            )

        print(
            f"\rCandles downloaded: {len(candles)}",
            end="",
            flush=True
        )

        if len(batch) < 1500:
            break

        if new_count == 0:
            raise RuntimeError(
                "No new candles received. "
                "Stopping to prevent pagination loop."
            )

        cursor = next_cursor

        time.sleep(0.15)

    print()

    result = sorted(
        candles.values(),
        key=lambda x: x["t"]
    )

    if not result:
        raise RuntimeError(
            f"No {interval} data received."
        )

    return result


# ==================================================
# SESSION CALENDAR
# ==================================================

def get_session_config(session):

    if session not in SESSIONS:
        raise ValueError("Invalid session.")

    config = SESSIONS[session]

    return {
        "timezone": ZoneInfo(config["timezone"]),
        "hour": config["hour"],
        "minute": config["minute"]
    }


def generate_session_starts(session, days):

    config = get_session_config(session)

    tz = config["timezone"]

    today = datetime.now(tz).date()

    first_date = today - timedelta(days=days + 8)

    starts = []

    for offset in range(days + 9):

        day = first_date + timedelta(days=offset)

        local_start = datetime(
            day.year,
            day.month,
            day.day,
            config["hour"],
            config["minute"],
            tzinfo=tz
        )

        starts.append({
            "date": day.isoformat(),
            "start_ms": to_ms(
                local_start.astimezone(UTC)
            )
        })

    return starts


# ==================================================
# ENTRY GENERATION
# ==================================================

def make_entries(
    candles_30m,
    session_starts,
    days,
    now_ms
):

    index = {
        candle["t"]: candle
        for candle in candles_30m
    }

    available = []

    missing = []

    for item in session_starts:

        start_ms = item["start_ms"]

        close_ms = start_ms + INTERVALS["30m"]

        if close_ms > now_ms:
            continue

        candle = index.get(start_ms)

        if candle is None:
            missing.append(item["date"])
            continue

        available.append({
            "date": item["date"],
            "session_start": start_ms,
            "entry_time": close_ms,
            "entry_price": candle["c"],
            "session_open": candle["o"],
            "first_candle_high": candle["h"],
            "first_candle_low": candle["l"]
        })

    if len(available) < days:
        raise RuntimeError(
            f"Only {len(available)} completed sessions found; "
            f"{days} requested. Missing dates: {missing}"
        )

    selected = available[-days:]

    for previous, current in zip(selected, selected[1:]):

        previous_date = datetime.strptime(
            previous["date"], "%Y-%m-%d"
        ).date()

        current_date = datetime.strptime(
            current["date"], "%Y-%m-%d"
        ).date()

        if current_date - previous_date != timedelta(days=1):

            raise RuntimeError(
                f"Missing session between "
                f"{previous['date']} and {current['date']}."
            )

    return selected


# ==================================================
# PNL
# ==================================================

def calculate_pnl(
    side,
    entry,
    exit_price,
    fee_rate,
    notional
):

    if side == "LONG":

        gross_pct = (
            (exit_price / entry) - 1
        ) * 100

    else:

        gross_pct = (
            (entry - exit_price) / entry
        ) * 100

    entry_notional = notional

    exit_notional = (
        notional * exit_price / entry
    )

    entry_fee = entry_notional * fee_rate

    exit_fee = exit_notional * fee_rate

    fees = entry_fee + exit_fee

    gross_usdt = (
        notional * gross_pct / 100
    )

    net_usdt = gross_usdt - fees

    return {
        "gross_pct": gross_pct,
        "gross_usdt": gross_usdt,
        "entry_fee": entry_fee,
        "exit_fee": exit_fee,
        "fee_usdt": fees,
        "net_usdt": net_usdt,
        "net_pct": net_usdt / notional * 100
    }


# ==================================================
# POSITION SIMULATION
# ==================================================

def simulate_leg(
    side,
    entry,
    minute_candles,
    expiry,
    stop_pct,
    fee_rate,
    notional
):

    entry_price = entry["entry_price"]

    if side == "LONG":

        stop_price = entry_price * (
            1 - stop_pct
        )

        target_price = entry_price * (
            1 + stop_pct * RR
        )

    else:

        stop_price = entry_price * (
            1 + stop_pct
        )

        target_price = entry_price * (
            1 - stop_pct * RR
        )

    exit_price = None
    exit_time = None
    exit_reason = None

    for candle in minute_candles:

        o = candle["o"]
        h = candle["h"]
        l = candle["l"]

        if side == "LONG":

            stop_hit = l <= stop_price
            target_hit = h >= target_price

            if stop_hit:

                exit_price = (
                    min(o, stop_price)
                    if o <= stop_price
                    else stop_price
                )

                exit_reason = (
                    "SL_BOTH_TOUCHED"
                    if target_hit
                    else "SL"
                )

            elif target_hit:

                exit_price = (
                    max(o, target_price)
                    if o >= target_price
                    else target_price
                )

                exit_reason = "TP"

        else:

            stop_hit = h >= stop_price
            target_hit = l <= target_price

            if stop_hit:

                exit_price = (
                    max(o, stop_price)
                    if o >= stop_price
                    else stop_price
                )

                exit_reason = (
                    "SL_BOTH_TOUCHED"
                    if target_hit
                    else "SL"
                )

            elif target_hit:

                exit_price = (
                    min(o, target_price)
                    if o <= target_price
                    else target_price
                )

                exit_reason = "TP"

        if exit_reason:

            exit_time = candle["t"]

            break

    if exit_price is None:

        exit_price = expiry["price"]

        exit_time = expiry["time"]

        exit_reason = expiry["reason"]

    pnl = calculate_pnl(
        side,
        entry_price,
        exit_price,
        fee_rate,
        notional
    )

    return {
        "date": entry["date"],
        "side": side,
        "entry_time": entry["entry_time"],
        "entry_price": entry_price,
        "stop_price": stop_price,
        "target_price": target_price,
        "exit_time": exit_time,
        "exit_price": exit_price,
        "exit_reason": exit_reason,
        **pnl
    }


# ==================================================
# BACKTEST ENGINE
# ==================================================

def run_backtest(
    symbol,
    days,
    session,
    stop_pct,
    fee_rate,
    notional
):

    now_ms = int(time.time() * 1000)

    starts = generate_session_starts(
        session,
        days
    )

    earliest_start = starts[0]["start_ms"]

    latest_start = starts[-1]["start_ms"]

    print("\n" + "=" * 55)
    print("XT DUAL HEDGE BACKTEST")
    print("=" * 55)

    print("Symbol:", symbol)
    print("Session:", session)
    print("Period:", days)
    print("Stop:", stop_pct * 100, "%")
    print("Target:", stop_pct * RR * 100, "%")
    print("RR:", RR)
    print("Fee per side:", fee_rate * 100, "%")
    print("Notional per position:", notional)

    # Download the complete required historical range.
    candles_30m = fetch_history(
        symbol,
        "30m",
        earliest_start,
        now_ms
    )

    candles_1m = fetch_history(
        symbol,
        "1m",
        earliest_start + INTERVALS["30m"],
        now_ms
    )

    entries = make_entries(
        candles_30m,
        starts,
        days,
        now_ms
    )

    # Exclude incomplete one-minute candles.
    completed_minute_end = align_time(
        now_ms,
        INTERVALS["1m"]
    )

    candles_1m = [
        c for c in candles_1m
        if c["t"] + INTERVALS["1m"]
        <= completed_minute_end
    ]

    minute_times = [
        c["t"] for c in candles_1m
    ]

    trades = []
    daily = []

    for index, entry in enumerate(entries):

        if index + 1 < len(entries):

            next_entry = entries[index + 1]

            expiry = {
                "time": next_entry["entry_time"],
                "price": next_entry["entry_price"],
                "reason": "NEXT_SESSION_ENTRY"
            }

            end_time = next_entry["entry_time"]

        else:

            if not candles_1m:
                raise RuntimeError("No completed 1m candles.")

            last_candle = candles_1m[-1]

            expiry = {
                "time": last_candle["t"] + INTERVALS["1m"],
                "price": last_candle["c"],
                "reason": "BACKTEST_END"
            }

            end_time = expiry["time"]

        start_time = entry["entry_time"]

        start_index = bisect_left(
            minute_times,
            start_time
        )

        end_index = bisect_left(
            minute_times,
            end_time
        )

        session_minutes = candles_1m[
            start_index:end_index
        ]

        if not session_minutes:

            raise RuntimeError(
                f"No 1m execution candles for {entry['date']}"
            )

        # Every minute must be present.
        if session_minutes[0]["t"] != start_time:

            raise RuntimeError(
                f"Missing first execution candle: {entry['date']}"
            )

        expected_count = (
            end_time - start_time
        ) // INTERVALS["1m"]

        if len(session_minutes) != expected_count:

            raise RuntimeError(
                f"Missing 1m candles on {entry['date']}. "
                f"Expected {expected_count}, "
                f"received {len(session_minutes)}."
            )

        for previous, current in zip(
            session_minutes,
            session_minutes[1:]
        ):

            if (
                current["t"] - previous["t"]
                != INTERVALS["1m"]
            ):

                raise RuntimeError(
                    f"Missing 1m interval on {entry['date']}"
                )

        long_trade = simulate_leg(
            "LONG",
            entry,
            session_minutes,
            expiry,
            stop_pct,
            fee_rate,
            notional
        )

        short_trade = simulate_leg(
            "SHORT",
            entry,
            session_minutes,
            expiry,
            stop_pct,
            fee_rate,
            notional
        )

        trades.extend([
            long_trade,
            short_trade
        ])

        combined = (
            long_trade["net_usdt"]
            + short_trade["net_usdt"]
        )

        daily.append({
            "date": entry["date"],
            "entry_price": entry["entry_price"],
            "long_exit": long_trade["exit_reason"],
            "short_exit": short_trade["exit_reason"],
            "long_pnl": long_trade["net_usdt"],
            "short_pnl": short_trade["net_usdt"],
            "combined_pnl": combined,
            "profitable_day": combined > 0
        })

        print(
            f"{entry['date']} | "
            f"L:{long_trade['exit_reason']} | "
            f"S:{short_trade['exit_reason']} | "
            f"NET: ${combined:.4f}"
        )

    return trades, daily


# ==================================================
# STATISTICS
# ==================================================

def side_statistics(trades, side):

    selected = [
        t for t in trades
        if t["side"] == side
    ]

    wins = [
        t for t in selected
        if t["net_usdt"] > 0
    ]

    losses = [
        t for t in selected
        if t["net_usdt"] < 0
    ]

    total_profit = sum(
        t["net_usdt"] for t in selected
    )

    gross_wins = sum(
        t["net_usdt"] for t in wins
    )

    gross_losses = abs(sum(
        t["net_usdt"] for t in losses
    ))

    return {
        "total_trades": len(selected),
        "wins": len(wins),
        "losses": len(losses),
        "win_rate_percent": (
            len(wins) / len(selected) * 100
            if selected else 0
        ),
        "net_profit_usdt": total_profit,
        "gross_winning_usdt": gross_wins,
        "gross_losing_usdt": gross_losses,
        "profit_factor": (
            gross_wins / gross_losses
            if gross_losses else None
        )
    }


def summarize(trades, daily):

    total = sum(
        x["combined_pnl"]
        for x in daily
    )

    positive_days = sum(
        x["combined_pnl"] > 0
        for x in daily
    )

    negative_days = sum(
        x["combined_pnl"] < 0
        for x in daily
    )

    flat_days = len(daily) - positive_days - negative_days

    total_fees = sum(
        x["fee_usdt"]
        for x in trades
    )

    cumulative = 0
    peak = 0
    max_drawdown = 0

    for item in daily:

        cumulative += item["combined_pnl"]

        peak = max(peak, cumulative)

        drawdown = peak - cumulative

        max_drawdown = max(
            max_drawdown,
            drawdown
        )

    winning_pnl = sum(
        x["combined_pnl"]
        for x in daily
        if x["combined_pnl"] > 0
    )

    losing_pnl = abs(sum(
        x["combined_pnl"]
        for x in daily
        if x["combined_pnl"] < 0
    ))

    return {
        "total_days": len(daily),
        "total_positions": len(trades),
        "long": side_statistics(trades, "LONG"),
        "short": side_statistics(trades, "SHORT"),
        "profitable_days": positive_days,
        "losing_days": negative_days,
        "flat_days": flat_days,
        "combined_win_rate_percent": (
            positive_days / len(daily) * 100
            if daily else 0
        ),
        "net_profit_usdt": total,
        "total_fees_usdt": total_fees,
        "average_daily_profit_usdt": (
            total / len(daily)
            if daily else 0
        ),
        "daily_profit_factor": (
            winning_pnl / losing_pnl
            if losing_pnl else None
        ),
        "max_drawdown_usdt": max_drawdown
    }


# ==================================================
# EXPORT
# ==================================================

def save_results(trades, daily, report):

    os.makedirs("results", exist_ok=True)

    if trades:

        with open(
            "results/trades.csv",
            "w",
            newline="",
            encoding="utf-8-sig"
        ) as file:

            writer = csv.DictWriter(
                file,
                fieldnames=list(trades[0].keys())
            )

            writer.writeheader()
            writer.writerows(trades)

    if daily:

        with open(
            "results/daily.csv",
            "w",
            newline="",
            encoding="utf-8-sig"
        ) as file:

            writer = csv.DictWriter(
                file,
                fieldnames=list(daily[0].keys())
            )

            writer.writeheader()
            writer.writerows(daily)

    with open(
        "results/report.json",
        "w",
        encoding="utf-8"
    ) as file:

        json.dump(
            report,
            file,
            indent=4,
            ensure_ascii=False
        )


# ==================================================
# MAIN
# ==================================================

def main():

    parser = argparse.ArgumentParser()

    parser.add_argument(
        "--symbol",
        required=True,
        choices=SYMBOLS
    )

    parser.add_argument(
        "--days",
        required=True,
        type=int,
        choices=[30, 60, 100]
    )

    parser.add_argument(
        "--stop-percent",
        required=True,
        type=float,
        choices=[0.5, 0.8, 0.9, 1.0, 1.5]
    )

    parser.add_argument(
        "--session",
        required=True,
        choices=list(SESSIONS.keys())
    )

    parser.add_argument(
        "--fee",
        type=float,
        default=DEFAULT_FEE
    )

    parser.add_argument(
        "--notional",
        type=float,
        default=DEFAULT_NOTIONAL
    )

    args = parser.parse_args()

    if not 0 <= args.fee <= 0.01:
        raise ValueError("Invalid fee.")

    if args.notional <= 0:
        raise ValueError("Invalid notional.")

    stop_pct = args.stop_percent / 100

    target_pct = stop_pct * RR

    trades, daily = run_backtest(
        symbol=args.symbol,
        days=args.days,
        session=args.session,
        stop_pct=stop_pct,
        fee_rate=args.fee,
        notional=args.notional
    )

    statistics = summarize(
        trades,
        daily
    )

    report = {
        "exchange": "XT Futures",
        "symbol": args.symbol,
        "session": args.session,
        "session_timezone": SESSIONS[args.session]["timezone"],
        "session_start_local": (
            f"{SESSIONS[args.session]['hour']:02d}:"
            f"{SESSIONS[args.session]['minute']:02d}"
        ),
        "entry_rule": "After first 30m candle closes",
        "period_days": args.days,
        "stop_loss_percent": args.stop_percent,
        "risk_reward": RR,
        "take_profit_percent": target_pct * 100,
        "fee_per_side_percent": args.fee * 100,
        "notional_per_position_usdt": args.notional,
        "funding_included": False,
        "slippage_included": False,
        "results": statistics
    }

    save_results(
        trades,
        daily,
        report
    )

    print("\n")
    print("=" * 60)
    print("FINAL BACKTEST REPORT")
    print("=" * 60)

    print(json.dumps(
        report,
        indent=4,
        ensure_ascii=False
    ))

    print("\nFiles saved:")
    print("results/trades.csv")
    print("results/daily.csv")
    print("results/report.json")


if __name__ == "__main__":

    try:
        main()

    except Exception as exc:

        print("\nBACKTEST ERROR:")
        print(str(exc))

        sys.exit(1)