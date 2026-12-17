"""BTC 15-minute PAPER bot v4.0.
Public market data only. Never submits orders or uses account credentials.

v4.0:
- Preserves paper_state.json and paper_trades_v2.csv formats/history.
- Processes open-position settlement before applying the daily entry pause.
- Handles Streamlit's SIGTERM stop request and saves state cleanly.
- Logs the reason a signal is not eligible, without flooding the log.
- Adds an independent Coinbase BTC spot/volatility probability estimate.
- Requires a fee-adjusted edge against the Kalshi ask before paper entry.
- Keeps the existing $2 contract-cost ceiling and $10 daily loss pause.

Experimental paper strategy; not a claim of profitability.
"""
from __future__ import annotations

import csv
import json
import math
import re
import signal as os_signal
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from zoneinfo import ZoneInfo
from decimal import Decimal, ROUND_HALF_UP
from pathlib import Path
from typing import Any

import requests

BASE = "https://api.elections.kalshi.com/trade-api/v2"
SERIES = "KXBTC15M"

STARTING_BANKROLL = 100.00
RISK_PER_TRADE = 2.00
MAX_DAILY_LOSS = 10.00
POLL_SECONDS = 10
LOCAL_TZ = ZoneInfo("America/Denver")

WINDOWS = (45, 90, 180)
MIN_MOMENTUM_45 = 0.025
MIN_MOMENTUM_90 = 0.035
MIN_MOMENTUM_180 = 0.045
MAX_SPREAD = 0.025
MIN_ENTRY_PRICE = 0.20
MAX_ENTRY_PRICE = 0.70
NO_NEW_ENTRY_LAST_SECONDS = 240
MIN_SECONDS_AFTER_OPEN = 60
MIN_SECONDS_OF_HISTORY = 180
MIN_EDGE_AFTER_FEES = 0.05       # 5 percentage points, after estimated taker fee
MIN_COINBASE_RETURNS = 20
PROXY_BASIS_BUFFER_BPS = 5.0     # conservative cushion for Coinbase vs CF Benchmarks basis
COINBASE_BASE = "https://api.exchange.coinbase.com"

STATE = Path("paper_state.json")
TRADES = Path("paper_trades_v2.csv")
SESSION = requests.Session()
SESSION.headers.update({"User-Agent": "BTC15M-PaperBot/4.0-PAPER", "Accept": "application/json"})

TRADE_FIELDS = [
    "settled_utc", "entry_utc", "entry_seconds_left", "entry_timing_bucket",
    "ticker", "side", "contracts", "entry_price", "entry_cost",
    "entry_fee_estimate", "result", "pnl", "cash_after", "equity_after",
    "momentum_45", "momentum_90", "momentum_180", "entry_spread",
    "alignment_score", "fee_fraction", "model_probability", "expected_edge",
    "btc_spot_proxy", "target_price", "volatility_1m"
]

STOP_REQUESTED = False


def request_stop(signum, frame):
    global STOP_REQUESTED
    STOP_REQUESTED = True


def money(x: Any) -> float:
    return float(Decimal(str(x)).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP))


def get_json(path: str, params: dict | None = None) -> dict:
    response = SESSION.get(f"{BASE}{path}", params=params, timeout=10)
    response.raise_for_status()
    return response.json()


def as_float(value: Any) -> float | None:
    try:
        return float(value) if value is not None else None
    except (TypeError, ValueError):
        return None


def market_time(market: dict, key: str) -> float | None:
    raw = market.get(key)
    if not raw:
        return None
    try:
        return datetime.fromisoformat(raw.replace("Z", "+00:00")).timestamp()
    except (TypeError, ValueError):
        return None


def discover_current_market() -> dict | None:
    data = get_json("/markets", {
        "series_ticker": SERIES, "status": "open", "limit": 100
    })
    now = time.time()
    active = [
        (market_time(m, "close_time"), m)
        for m in data.get("markets", [])
    ]
    active = [(close, market) for close, market in active if close and close > now]
    if not active:
        return None
    selected = min(active, key=lambda item: item[0])[1]
    # The list response can omit some settlement metadata; enrich from the public detail endpoint.
    detail = get_json(f"/markets/{selected['ticker']}").get("market", {})
    return {**selected, **detail}


def orderbook_quotes(ticker: str) -> tuple[float, float] | None:
    data = get_json(f"/markets/{ticker}/orderbook")
    book = data.get("orderbook_fp") or data.get("orderbook") or {}
    yes, no = book.get("yes_dollars"), book.get("no_dollars")

    if yes is not None and no is not None:
        yes_levels = [(as_float(x[0]), as_float(x[1])) for x in yes]
        no_levels = [(as_float(x[0]), as_float(x[1])) for x in no]
        yes_levels = [(p, q) for p, q in yes_levels if p is not None and q is not None and q > 0]
        no_levels = [(p, q) for p, q in no_levels if p is not None and q is not None and q > 0]
        if not yes_levels or not no_levels:
            return None
        bid = max(price for price, _ in yes_levels)
        no_bid = max(price for price, _ in no_levels)
    else:
        yes_levels, no_levels = book.get("yes", []), book.get("no", [])
        if not yes_levels or not no_levels:
            return None
        bid = max(float(level[0]) for level in yes_levels) / 100.0
        no_bid = max(float(level[0]) for level in no_levels) / 100.0

    ask = 1.0 - no_bid
    if not (0 < bid < 1 and 0 < ask < 1 and ask >= bid):
        return None
    return bid, ask


def get_result(ticker: str) -> str | None:
    try:
        market = get_json(f"/markets/{ticker}").get("market", {})
        result = (market.get("result") or "").lower()
        return result if result in ("yes", "no") else None
    except requests.RequestException:
        return None


def fee_dollars(price: float, contracts: int) -> float:
    # Existing estimated taker-fee model; actual fees may differ.
    raw = 0.07 * contracts * price * (1.0 - price)
    return math.ceil(raw * 100 - 1e-9) / 100


@dataclass
class Quote:
    ts: float
    mid: float
    bid: float
    ask: float


def default_state() -> dict:
    return {
        "starting_bankroll": STARTING_BANKROLL,
        "cash": STARTING_BANKROLL,
        "daily_pnl": 0.0,
        "day": datetime.now(LOCAL_TZ).date().isoformat(),
        "history": [],
        "position": None,
        "traded_tickers": [],
        "realized_pnl": 0.0,
        "version": 3,
    }


def load_state() -> dict:
    if not STATE.exists():
        return default_state()
    try:
        state = json.loads(STATE.read_text())
    except (OSError, json.JSONDecodeError) as error:
        raise RuntimeError(
            "paper_state.json could not be read. The bot will not reset your balance."
        ) from error

    if not isinstance(state, dict):
        raise RuntimeError("paper_state.json is not a valid state object; refusing to reset it.")
    if "cash" not in state:
        state["cash"] = float(state.get("bankroll", STARTING_BANKROLL))
    state.setdefault("starting_bankroll", STARTING_BANKROLL)
    state.setdefault("daily_pnl", 0.0)
    state.setdefault("day", datetime.now(LOCAL_TZ).date().isoformat())
    state.setdefault("traded_tickers", [])
    state.setdefault("position", None)
    state.setdefault("history", [])
    state["version"] = 4

    position = state.get("position")
    reserved = (
        float(position.get("cost", 0)) + float(position.get("fee", 0))
        if position else 0.0
    )
    state["realized_pnl"] = round(
        float(state["cash"]) + reserved - float(state["starting_bankroll"]), 2
    )
    return state


def save_state(state: dict) -> None:
    state["bankroll"] = round(float(state["cash"]), 2)
    temp = STATE.with_suffix(".tmp")
    temp.write_text(json.dumps(state, indent=2))
    temp.replace(STATE)


def append_trade(row: dict) -> None:
    rows = []
    if TRADES.exists():
        with TRADES.open(newline="") as handle:
            rows = list(csv.DictReader(handle))
    temp = TRADES.with_suffix(".tmp")
    with temp.open("w", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=TRADE_FIELDS)
        writer.writeheader()
        for old_row in rows:
            writer.writerow({key: old_row.get(key, "") for key in TRADE_FIELDS})
        writer.writerow({key: row.get(key, "") for key in TRADE_FIELDS})
    temp.replace(TRADES)


def timing_bucket(seconds_remaining: float) -> str:
    elapsed = max(0, 900 - seconds_remaining)
    if elapsed < 180:
        return "First 3 min"
    if elapsed < 420:
        return "Minutes 3–7"
    if elapsed < 660:
        return "Minutes 7–11"
    return "Final 4 min"


def seconds_left(market: dict) -> float:
    close = market_time(market, "close_time")
    return max(0.0, close - time.time()) if close else 0.0


def momentum_at(history: list[Quote], now: float, window: int) -> float | None:
    current = history[-1]
    candidates = [q for q in history if q.ts <= now - window]
    if not candidates:
        return None
    old = max(candidates, key=lambda q: q.ts)
    if now - old.ts > window + 10:
        return None
    return current.mid - old.mid


def extract_target_price(market: dict) -> float | None:
    """Read the round's target from explicit numeric fields or target-price text."""
    for key in ("floor_strike", "strike_price", "target_price", "strike"):
        value = as_float(market.get(key))
        if value is not None and 1000 <= value <= 10_000_000:
            return value
    text_fields = [market.get(k, "") for k in (
        "yes_sub_title", "subtitle", "title", "rules_primary", "rules_secondary"
    )]
    for text_value in text_fields:
        if not isinstance(text_value, str):
            continue
        match = re.search(
            r"(?:target\s*price|above|at\s+least|to\s+beat|strike)"
            r"[^0-9]{0,35}\$?([0-9][0-9,]{3,}(?:\.[0-9]+)?)",
            text_value, re.IGNORECASE,
        )
        if match:
            value = as_float(match.group(1).replace(",", ""))
            if value is not None and 1000 <= value <= 10_000_000:
                return value
    return None


def coinbase_market_stats() -> tuple[float, float] | None:
    """Return independent BTC-USD spot proxy and 1-minute log-return volatility."""
    response = SESSION.get(f"{COINBASE_BASE}/products/BTC-USD/ticker", timeout=10)
    response.raise_for_status()
    spot = as_float(response.json().get("price"))
    if spot is None or spot <= 0:
        return None

    now = int(time.time())
    response = SESSION.get(
        f"{COINBASE_BASE}/products/BTC-USD/candles",
        params={"granularity": 60, "start": now - 3600, "end": now},
        timeout=10,
    )
    response.raise_for_status()
    candles = response.json()
    closes = sorted(
        [(int(row[0]), float(row[4])) for row in candles if len(row) >= 5 and float(row[4]) > 0],
        key=lambda item: item[0],
    )
    returns = []
    for (_, previous), (_, current) in zip(closes, closes[1:]):
        if previous > 0 and current > 0:
            returns.append(math.log(current / previous))
    if len(returns) < MIN_COINBASE_RETURNS:
        return None
    mean = sum(returns) / len(returns)
    variance = sum((value - mean) ** 2 for value in returns) / max(1, len(returns) - 1)
    sigma_1m = math.sqrt(max(variance, 1e-12))
    return spot, sigma_1m


def probability_yes(spot: float, target: float, sigma_1m: float, seconds_remaining: float) -> float:
    """Approximate probability final 60-second average finishes above target.

    This is a deliberately simple lognormal proxy, not a calibrated guarantee.
    Coinbase spot is not the CF Benchmarks settlement index, so a basis cushion
    is applied and missing target/volatility data causes the bot to stand aside.
    """
    effective_minutes = max(0.5, seconds_remaining / 60.0 - 0.5)
    sigma = max(1e-6, sigma_1m * math.sqrt(effective_minutes))
    basis = PROXY_BASIS_BUFFER_BPS / 10_000.0
    z = (math.log(spot / target) - basis) / sigma
    return max(0.001, min(0.999, 0.5 * (1.0 + math.erf(z / math.sqrt(2.0)))))


def signal_with_reason(
    history: list[Quote], market: dict, btc_stats: tuple[float, float] | None
) -> tuple[dict | None, str]:
    if len(history) < 2:
        return None, "collecting Kalshi quotes"
    now = time.time()
    if now - history[0].ts < MIN_SECONDS_OF_HISTORY:
        return None, "collecting 180s Kalshi order-book history"

    current = history[-1]
    spread = current.ask - current.bid
    if spread > MAX_SPREAD:
        return None, f"spread too wide ({spread:.3f})"
    remaining = seconds_left(market)
    if remaining <= NO_NEW_ENTRY_LAST_SECONDS:
        return None, "inside final 4 minutes"
    opened = market_time(market, "open_time")
    if opened and now - opened < MIN_SECONDS_AFTER_OPEN:
        return None, "market opening cooldown"

    moves = {window: momentum_at(history, now, window) for window in WINDOWS}
    if any(value is None for value in moves.values()):
        return None, "waiting for valid 45/90/180s Kalshi momentum"
    thresholds = {45: MIN_MOMENTUM_45, 90: MIN_MOMENTUM_90, 180: MIN_MOMENTUM_180}
    positive = all(moves[w] >= thresholds[w] for w in WINDOWS)
    negative = all(moves[w] <= -thresholds[w] for w in WINDOWS)
    if not positive and not negative:
        return None, "Kalshi momentum not aligned"

    target = extract_target_price(market)
    if target is None:
        return None, "target price unavailable; refusing to guess"
    if btc_stats is None:
        return None, "waiting for independent Coinbase BTC price/volatility"
    spot, sigma_1m = btc_stats
    p_yes = probability_yes(spot, target, sigma_1m, remaining)

    # Evaluate both sides at their executable asks, not at the midpoint.
    yes_ask = current.ask
    no_ask = 1.0 - current.bid
    yes_fee_rate = 0.07 * yes_ask * (1.0 - yes_ask)
    no_fee_rate = 0.07 * no_ask * (1.0 - no_ask)
    yes_edge = p_yes - yes_ask - yes_fee_rate
    no_probability = 1.0 - p_yes
    no_edge = no_probability - no_ask - no_fee_rate

    choices = [
        ("yes", yes_ask, p_yes, yes_edge),
        ("no", no_ask, no_probability, no_edge),
    ]
    side, price, model_prob, edge = max(choices, key=lambda item: item[3])
    if not (MIN_ENTRY_PRICE <= price <= MAX_ENTRY_PRICE):
        return None, f"best side price outside ${MIN_ENTRY_PRICE:.2f}-${MAX_ENTRY_PRICE:.2f}"
    if edge < MIN_EDGE_AFTER_FEES:
        return None, f"no value edge after fees (best={edge:+.3f}, need={MIN_EDGE_AFTER_FEES:.3f})"

    # Momentum is confirmation only; it does not manufacture the probability.
    aligned_with_side = (side == "yes" and positive) or (side == "no" and negative)
    if not aligned_with_side:
        return None, "probability edge conflicts with Kalshi momentum"

    magnitudes = [abs(moves[w]) / thresholds[w] for w in WINDOWS]
    alignment = min(1.0, sum(min(x, 2.0) for x in magnitudes) / 6.0)
    return {
        "side": side, "price": price,
        "momentum_45": moves[45], "momentum_90": moves[90],
        "momentum_180": moves[180], "spread": spread,
        "alignment_score": alignment,
        "fee_fraction": fee_dollars(price, 1) / price,
        "model_probability": model_prob,
        "expected_edge": edge,
        "btc_spot_proxy": spot,
        "target_price": target,
        "volatility_1m": sigma_1m,
    }, f"{side.upper()} value edge={edge:+.3f} model_p={model_prob:.3f}"


def equity(state: dict) -> float:
    position = state.get("position")
    reserved = (
        float(position.get("cost", 0)) + float(position.get("fee", 0))
        if position else 0.0
    )
    return round(float(state["cash"]) + reserved, 2)


def settle_open_position(state: dict) -> bool:
    """Return True if there is no longer an open position."""
    position = state.get("position")
    if not position:
        return True
    result = get_result(position["ticker"])
    if not result:
        return False

    payout = float(position["contracts"]) if result == position["side"] else 0.0
    pnl = round(payout - float(position["cost"]) - float(position["fee"]), 2)
    state["cash"] = round(float(state["cash"]) + payout, 2)
    state["daily_pnl"] = round(float(state["daily_pnl"]) + pnl, 2)
    state["realized_pnl"] = round(float(state["cash"]) - float(state["starting_bankroll"]), 2)

    append_trade({
        "settled_utc": datetime.now(timezone.utc).isoformat(),
        "entry_utc": position.get("entry_utc", ""),
        "entry_seconds_left": position.get("entry_seconds_left", ""),
        "entry_timing_bucket": position.get("entry_timing_bucket", ""),
        "ticker": position["ticker"], "side": position["side"],
        "contracts": position["contracts"], "entry_price": position["price"],
        "entry_cost": position["cost"], "entry_fee_estimate": position["fee"],
        "result": result, "pnl": pnl, "cash_after": state["cash"],
        "equity_after": state["cash"],
        "momentum_45": position.get("momentum_45", ""),
        "momentum_90": position.get("momentum_90", ""),
        "momentum_180": position.get("momentum_180", ""),
        "entry_spread": position.get("entry_spread", ""),
        "alignment_score": position.get("alignment_score", ""),
        "fee_fraction": position.get("fee_fraction", ""),
        "model_probability": position.get("model_probability", ""),
        "expected_edge": position.get("expected_edge", ""),
        "btc_spot_proxy": position.get("btc_spot_proxy", ""),
        "target_price": position.get("target_price", ""),
        "volatility_1m": position.get("volatility_1m", ""),
    })
    print(f"SETTLED {result.upper()} P/L ${pnl:+.2f}; cash ${state['cash']:.2f}", flush=True)
    state["position"] = None
    save_state(state)
    return True


def main() -> None:
    global STOP_REQUESTED
    state = load_state()
    quotes_history: list[Quote] = []
    history_ticker: str | None = None
    loss_pause_logged_day: str | None = None
    last_diagnostic: tuple[str, str] | None = None
    save_state(state)

    print("BTC15M PAPER v4.0 — probability/edge engine; public data only; no orders.", flush=True)
    print(f"Cash ${state['cash']:.2f} | book equity ${equity(state):.2f}", flush=True)
    print(
        "Filters: independent BTC probability, 45/90/180s momentum confirmation, "
        f"net edge >= {MIN_EDGE_AFTER_FEES:.3f}, spread <= {MAX_SPREAD:.3f}; paper only.",
        flush=True,
    )

    while not STOP_REQUESTED:
        try:
            today = datetime.now(LOCAL_TZ).date().isoformat()
            if state["day"] != today:
                state["day"] = today
                state["daily_pnl"] = 0.0
                state["traded_tickers"] = []
                loss_pause_logged_day = None
                print(f"Daily reset ({today}, Mountain Time): daily loss pause cleared.", flush=True)
                save_state(state)

            # Always settle an existing position before pausing NEW entries.
            if state.get("position"):
                settled = settle_open_position(state)
                if not settled:
                    time.sleep(POLL_SECONDS)
                    continue

            if float(state["daily_pnl"]) <= -MAX_DAILY_LOSS:
                if loss_pause_logged_day != today:
                    print(
                        f"Daily realized-loss limit reached (${float(state['daily_pnl']):.2f}); "
                        "new entries paused until next Mountain Time day. Settlement checks continue.",
                        flush=True,
                    )
                    loss_pause_logged_day = today
                time.sleep(60)
                continue

            market = discover_current_market()
            if not market:
                print("No open KXBTC15M market; retrying.", flush=True)
                time.sleep(POLL_SECONDS)
                continue

            ticker = market["ticker"]
            if ticker != history_ticker:
                quotes_history.clear()
                history_ticker = ticker
                last_diagnostic = None

            quotes = orderbook_quotes(ticker)
            if not quotes:
                diagnostic = (ticker, "incomplete order book")
                if diagnostic != last_diagnostic:
                    print(f"{ticker}: {diagnostic[1]}.", flush=True)
                    last_diagnostic = diagnostic
                time.sleep(POLL_SECONDS)
                continue

            bid, ask = quotes
            btc_stats = coinbase_market_stats()
            now = time.time()
            quotes_history.append(Quote(now, (bid + ask) / 2.0, bid, ask))
            quotes_history = [q for q in quotes_history if now - q.ts <= MIN_SECONDS_OF_HISTORY + 20]

            if ticker not in state["traded_tickers"]:
                candidate, reason = signal_with_reason(quotes_history, market, btc_stats)
                diagnostic = (ticker, reason)
                if diagnostic != last_diagnostic:
                    print(
                        f"{ticker} mid={(bid + ask) / 2:.3f} spread={ask - bid:.3f} "
                        f"signal={reason}",
                        flush=True,
                    )
                    last_diagnostic = diagnostic

                if candidate:
                    price = candidate["price"]
                    contracts = max(1, int(RISK_PER_TRADE // price))
                    cost = money(contracts * price)
                    fee = fee_dollars(price, contracts)
                    total = money(cost + fee)

                    if total <= float(state["cash"]) and cost <= RISK_PER_TRADE + 0.001:
                        remaining = seconds_left(market)
                        state["position"] = {
                            "ticker": ticker, "side": candidate["side"],
                            "price": round(price, 4), "contracts": contracts,
                            "cost": cost, "fee": fee,
                            "confidence_heuristic": round(candidate["alignment_score"], 3),
                            "momentum_45": round(candidate["momentum_45"], 5),
                            "momentum_90": round(candidate["momentum_90"], 5),
                            "momentum_180": round(candidate["momentum_180"], 5),
                            "entry_spread": round(candidate["spread"], 5),
                            "alignment_score": round(candidate["alignment_score"], 3),
                            "fee_fraction": round(candidate["fee_fraction"], 5),
                            "model_probability": round(candidate["model_probability"], 5),
                            "expected_edge": round(candidate["expected_edge"], 5),
                            "btc_spot_proxy": round(candidate["btc_spot_proxy"], 2),
                            "target_price": round(candidate["target_price"], 2),
                            "volatility_1m": round(candidate["volatility_1m"], 7),
                            "entry_utc": datetime.now(timezone.utc).isoformat(),
                            "entry_seconds_left": round(remaining, 1),
                            "entry_timing_bucket": timing_bucket(remaining),
                        }
                        state["cash"] = money(float(state["cash"]) - total)
                        state["traded_tickers"].append(ticker)
                        print(
                            f"PAPER BUY {candidate['side'].upper()} x{contracts} @ {price:.3f}; "
                            f"cost ${cost:.2f}, estimated fee ${fee:.2f}; "
                            f"45/90/180={candidate['momentum_45']:+.3f}/"
                            f"{candidate['momentum_90']:+.3f}/"
                            f"{candidate['momentum_180']:+.3f}; "
                            f"spread={candidate['spread']:.3f}; model_p={candidate['model_probability']:.3f}; "
                            f"net_edge={candidate['expected_edge']:+.3f}; cash ${state['cash']:.2f}",
                            flush=True,
                        )
                        save_state(state)
                    else:
                        print(
                            f"{ticker}: signal skipped; required ${total:.2f}, "
                            f"available cash ${float(state['cash']):.2f}.",
                            flush=True,
                        )

            time.sleep(POLL_SECONDS)

        except KeyboardInterrupt:
            STOP_REQUESTED = True
        except requests.RequestException as error:
            print(f"API/network error: {error}; retrying in 10s.", flush=True)
            time.sleep(10)
        except (KeyError, ValueError, TypeError, RuntimeError, OSError) as error:
            print(f"Data/state error: {error}; retrying in 10s.", flush=True)
            time.sleep(10)

    save_state(state)
    print("Stop requested; paper state saved. No orders were submitted.", flush=True)


if __name__ == "__main__":
    os_signal.signal(os_signal.SIGTERM, request_stop)
    os_signal.signal(os_signal.SIGINT, request_stop)
    main()
