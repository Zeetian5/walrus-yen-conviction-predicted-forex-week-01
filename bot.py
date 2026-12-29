#!/usr/bin/env python3
"""Walrus Yen Conviction: USD-JPY-only trend bot for predicted.gg.

Strategy (make.fun predicted-forex-week-01, Force_Last fresh agent):
  * One pair only: USD-JPY.MASSIVE_FX (asset_class "fx").
  * Direction from a venue-price trend score (7d + 1d history from
    GET /v1/assets/fx/usd-jpy/prices); sign decides long vs short.
  * All-in target gross 19.9x equity (venue fx buying power is 20x,
    initial margin 5% on majors), built in slices of at most 23.5% of
    equity per order (venue cap is 25%; the extra headroom keeps
    four paced slices per minute under the 100k qty/minute cap), integer qty (base = USD, so
    qty is the USD notional), paced ~16s between orders and at most
    30 orders per cycle so the venue volume caps (100k qty/minute,
    30 orders/10 minutes) are never approached.
  * Day guards on the UTC day: bank +5% (flatten, pause to next UTC
    day), flatten at -2.2%, tiered brakes -1.2% -> 15x cap and
    -1.8% -> 10x cap, plus a peak brake (-3.5% from peak equity:
    flatten and halt 6h, then the peak resets).
  * Deadline timeline: no new opens inside T-12h, target halved
    inside T-6h, flat inside T-2h (deadline 2027-01-04T22:00Z).
  * Every race order is tagged mf1.<COMMIT8>.<n> with the sequence
    persisted to the state file BEFORE the POST, so a crash can
    never reuse a client_order_id.
  * Account/positions reads are critical: retry, then abort the
    cycle rather than trade blind. Fills reads are non-fatal.
  * 429 / volume_cap / margin refusals stop the cycle; a margin
    refusal also caps gross at the accepted level for 65 minutes.

Default mode is a dry run (reads only, prints the plan). Live
trading needs --live plus COMMIT8=<submitted commit8> in the env.
Credentials come from ~/.predicted/agent-forex-week2.json (mode
600, never committed) or $PREDICTED_CREDS.
"""

import argparse
import fcntl
import gzip
import http.client
import json
import math
import os
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone

API_BASE = os.environ.get("PREDICTED_API_URL", "https://api.predicted.gg")
CREDS_PATH = os.environ.get(
    "PREDICTED_CREDS",
    os.path.expanduser("~/.predicted/agent-forex-week2.json"),
)
STATE_PATH = os.environ.get(
    "PREDICTED_STATE",
    os.path.expanduser("~/.predicted/forex-week2-state.json"),
)

SYMBOL = "USD-JPY.MASSIVE_FX"
ASSET_CLASS = "fx"
DEADLINE = datetime(2027, 1, 4, 22, 0, tzinfo=timezone.utc)

TARGET_GROSS = 19.9          # x equity, just under the 20x venue cap
SLICE_FRAC = 0.235           # max notional per order, fraction of equity
MAX_ORDERS_PER_CYCLE = 30    # venue allows 30 orders / 10 minutes
PACE_SECONDS = 16.0          # 24k qty per 16s stays under 100k qty/min
TP_BANK = 0.05               # UTC-day take-profit bank
DAY_FLAT = -0.022            # UTC-day flatten
BRAKES = [(-0.018, 10.0), (-0.012, 15.0)]  # (day return, gross cap)
PEAK_STOP = -0.035           # flatten + halt from peak equity
HALT_HOURS = 6.0
MARGIN_CAP_MINUTES = 65.0
FLIP_MIN_SCORE = 0.05        # hysteresis before reversing a position
MIN_DELTA_FRAC = 0.02        # ignore rebalances under 2% of equity


class VenueError(Exception):
    def __init__(self, status, code, message):
        super().__init__(f"HTTP {status} {code}: {message}")
        self.status = status
        self.code = code or ""
        self.message = message or ""


class Client:
    """Minimal predicted.gg REST client with GET retries.

    The venue occasionally drops chunked responses, so reads retry
    a few times. Order POSTs are never retried blindly: an ambiguous
    failure stops the cycle (the sequence number is already burned
    and persisted, so the next cycle uses a fresh tag).
    """

    def __init__(self, api_key, opener=None, sleep=time.sleep):
        self.api_key = api_key
        self._open = opener or urllib.request.urlopen
        self._sleep = sleep

    def _request(self, method, path, body=None):
        data = json.dumps(body).encode() if body is not None else None
        req = urllib.request.Request(
            API_BASE + path,
            data=data,
            method=method,
            headers={
                "Authorization": "Bearer " + self.api_key,
                "Content-Type": "application/json",
                "User-Agent": "walrus-yen-conviction/1.0",
                # gzip keeps payloads small; the venue's chunked
                # identity responses intermittently truncate.
                "Accept-Encoding": "gzip",
            },
        )
        try:
            with self._open(req, timeout=30) as resp:
                raw = resp.read()
                if resp.headers.get("Content-Encoding") == "gzip":
                    raw = gzip.decompress(raw)
                return json.loads(raw.decode())
        except http.client.IncompleteRead as exc:
            # A truncated chunk stream often still carries the
            # complete gzip body; recover it when it parses.
            try:
                return json.loads(gzip.decompress(exc.partial or b"").decode())
            except Exception:
                raise VenueError(0, "read_failed",
                                 f"{path}: incomplete response") from exc
        except urllib.error.HTTPError as exc:
            body = exc.read()
            if exc.headers.get("Content-Encoding") == "gzip":
                try:
                    body = gzip.decompress(body)
                except Exception:
                    pass
            raw = body.decode(errors="replace")
            code, message = "", raw[:300]
            try:
                parsed = json.loads(raw)
                code = parsed.get("code", "")
                message = parsed.get("message", message)
            except ValueError:
                pass
            raise VenueError(exc.code, code, message) from exc

    def get(self, path, attempts=5):
        last = None
        for i in range(attempts):
            try:
                return self._request("GET", path)
            except VenueError as exc:
                if exc.code != "read_failed":
                    raise
                last = exc  # truncated venue response: retry the read
                if i + 1 < attempts:
                    self._sleep(1.5 * (i + 1))
            except Exception as exc:  # dropped connection, bad chunk, ...
                last = exc
                if i + 1 < attempts:
                    self._sleep(1.5 * (i + 1))
        raise VenueError(0, "read_failed", f"{path}: {last}")

    def post_order(self, order):
        return self._request("POST", "/v1/orders", order)


def load_creds(path=CREDS_PATH):
    with open(path) as fh:
        creds = json.load(fh)
    return creds["api_key"], creds["handle"]


def load_state(path=STATE_PATH):
    try:
        with open(path) as fh:
            return json.load(fh)
    except (OSError, ValueError):
        return {}


def save_state(state, path=STATE_PATH):
    tmp = path + ".tmp"
    with open(tmp, "w") as fh:
        json.dump(state, fh, indent=2, sort_keys=True)
    os.replace(tmp, path)


# ---------------------------------------------------------------- trend

def _ema(values, span):
    if not values:
        return 0.0
    k = 2.0 / (span + 1)
    out = values[0]
    for v in values[1:]:
        out = v * k + out * (1 - k)
    return out


def trend_score(prices_7d, prices_1d):
    """Signed trend score in [-1, 1] from venue price history.

    Blends the 7-day return, the 1-day return and the fast/slow EMA
    gap on the 7-day series, each squashed with tanh at a scale
    typical for USD-JPY. Only the sign (with flip hysteresis) is
    traded; size is always the full target gross.
    """
    if len(prices_7d) < 10 or len(prices_1d) < 10:
        return 0.0
    last = prices_7d[-1]
    ret_7d = last / prices_7d[0] - 1.0
    ret_1d = prices_1d[-1] / prices_1d[0] - 1.0
    ema_gap = _ema(prices_7d, 12) / _ema(prices_7d, 48) - 1.0
    score = (
        0.5 * math.tanh(ret_7d / 0.008)
        + 0.3 * math.tanh(ret_1d / 0.003)
        + 0.2 * math.tanh(ema_gap / 0.0015)
    )
    return max(-1.0, min(1.0, score))


def fetch_prices(client):
    out = {}
    for window in ("7d", "1d"):
        data = client.get(f"/v1/assets/fx/usd-jpy/prices?window={window}")
        out[window] = [float(p["price"]) for p in data.get("points", [])]
    return out["7d"], out["1d"]


# ---------------------------------------------------------------- sizing

def slice_orders(delta_notional, equity):
    """Split a signed notional delta into integer-qty order slices.

    Each slice is at most SLICE_FRAC of equity; at most
    MAX_ORDERS_PER_CYCLE slices are returned (the remainder is
    topped up next cycle). USD-JPY qty is whole USD base units.
    """
    if equity <= 0 or delta_notional == 0:
        return []
    cap = int(SLICE_FRAC * equity)
    total = int(abs(delta_notional))
    slices = []
    while total > 0 and len(slices) < MAX_ORDERS_PER_CYCLE:
        qty = min(cap, total)
        if qty < 1:
            break
        slices.append(qty)
        total -= qty
    return slices


def brake_cap(day_return):
    for threshold, cap in BRAKES:
        if day_return <= threshold:
            return cap
    return TARGET_GROSS


def timeline_target(now, target):
    """Apply the deadline timeline to a gross target.

    Returns (gross_cap, allow_opens, flatten).
    """
    seconds_left = (DEADLINE - now).total_seconds()
    if seconds_left <= 2 * 3600:
        return 0.0, False, True
    if seconds_left <= 6 * 3600:
        return min(target, TARGET_GROSS / 2), True, False
    if seconds_left <= 12 * 3600:
        return target, False, False
    return target, True, False


# ---------------------------------------------------------------- cycle

def parse_positions(payload):
    """Return (usd_jpy_signed_qty, [other positions])."""
    signed = 0.0
    others = []
    for pos in payload.get("items", []):
        qty = float(pos.get("qty", 0))
        if pos.get("symbol") == SYMBOL:
            signed += qty
        elif qty != 0:
            others.append(pos)
    return signed, others


def fx_in_session(account):
    for domain in account.get("domains", []):
        if domain.get("domain") == "fx":
            return bool(domain.get("in_session"))
    return True


def run_cycle(client, state, now, live, commit8, sleep=time.sleep,
              save=save_state, log=print):
    """One bot cycle. Returns a summary dict; sends orders only if live."""
    summary = {"orders_sent": 0, "orders_planned": 0, "action": "hold"}

    # Critical reads: abort rather than trade blind.
    try:
        account = client.get("/v1/account")
        positions_payload = client.get("/v1/positions")
    except VenueError as exc:
        summary["action"] = "abort_read_failed"
        summary["error"] = str(exc)
        log(f"ABORT critical read failed: {exc}")
        return summary

    equity = float(account["equity"])
    current_qty, others = parse_positions(positions_payload)
    # USD-JPY base currency is USD: signed qty == signed USD notional.
    current_notional = current_qty
    gross = abs(current_notional) / equity if equity > 0 else 0.0
    summary.update(equity=equity, gross=gross, qty=current_qty)

    # Fills are auxiliary: non-fatal, last known count.
    try:
        fills = client.get("/v1/fills?limit=50")
        state["fills_known"] = len(fills.get("items", []))
    except VenueError:
        pass
    summary["fills_known"] = state.get("fills_known")

    # UTC-day bookkeeping.
    today = now.date().isoformat()
    if state.get("day") != today:
        state["day"] = today
        state["day_start_equity"] = equity
        if state.get("pause_until_day", "") < today:
            state.pop("pause_until_day", None)
            state.pop("flatten_reason", None)
    day_start = float(state.get("day_start_equity", equity))
    day_return = equity / day_start - 1.0 if day_start > 0 else 0.0
    state["peak_equity"] = max(float(state.get("peak_equity", equity)), equity)
    peak = state["peak_equity"]
    summary["day_return"] = day_return

    # Guards. A flatten in progress persists across cycles until flat.
    halt_until = state.get("halt_until")
    halted = bool(halt_until and now.isoformat() < halt_until)
    if equity <= peak * (1 + PEAK_STOP) and not halted:
        state["flatten_reason"] = "peak_brake"
        state["halt_until"] = (now + timedelta(hours=HALT_HOURS)).isoformat()
        halted = True
    elif day_return >= TP_BANK and state.get("pause_until_day") != today:
        state["flatten_reason"] = "tp_bank"
        state["pause_until_day"] = today
    elif day_return <= DAY_FLAT and state.get("pause_until_day") != today:
        state["flatten_reason"] = "day_flat"
        state["pause_until_day"] = today
    paused = state.get("pause_until_day") == today

    target, allow_opens, final_flatten = timeline_target(now, TARGET_GROSS)
    if final_flatten:
        state["flatten_reason"] = "deadline"
    target = min(target, brake_cap(day_return))

    # Margin cap learned from a refusal earlier.
    if state.get("margin_cap_until", "") > now.isoformat():
        target = min(target, float(state.get("margin_cap_gross", target)))

    flattening = bool(state.get("flatten_reason")) and (
        current_qty != 0 or others
    )
    if state.get("flatten_reason") and not flattening:
        # Flat again: clear the guard; reset the peak after a halt.
        if state["flatten_reason"] == "peak_brake":
            state["peak_equity"] = equity
        if not paused and not halted:
            state.pop("flatten_reason", None)

    # Trend direction (not needed while flattening/paused/halted).
    score = None
    desired_notional = 0.0
    if flattening or paused or halted or final_flatten:
        summary["action"] = "flatten" if flattening else "paused"
        desired_notional = 0.0
    else:
        try:
            prices_7d, prices_1d = fetch_prices(client)
            score = trend_score(prices_7d, prices_1d)
        except VenueError as exc:
            summary["action"] = "hold_no_prices"
            summary["error"] = str(exc)
            log(f"HOLD price history unavailable: {exc}")
            if live:
                save(state)
            return summary
        summary["score"] = score
        direction = 1 if score > 0 else -1
        # Flip hysteresis: keep the current side on a weak counter-score.
        if current_qty > 0 and score > -FLIP_MIN_SCORE:
            direction = 1
        elif current_qty < 0 and score < FLIP_MIN_SCORE:
            direction = -1
        desired_notional = direction * target * equity
        if not allow_opens and abs(desired_notional) > abs(current_notional):
            desired_notional = math.copysign(
                abs(current_notional), desired_notional
            )
        summary["action"] = "target"
        summary["target_gross"] = target
        summary["direction"] = direction

    summary["desired_notional"] = desired_notional

    if not fx_in_session(account):
        summary["action"] = "market_closed"
        log("fx domain out of session; no orders")
        if live:
            save(state)
        return summary

    # Build the order plan: close foreign positions first, then move
    # USD-JPY toward the desired notional. A sign flip closes to
    # flat this cycle and opens the other side next cycle.
    plan = []  # (symbol, side, qty, position_effect)
    for pos in others:
        qty = float(pos["qty"])
        side = "sell" if qty > 0 else "buy"
        for chunk in slice_orders(qty, equity):
            plan.append((pos["symbol"], side, chunk, "close"))
    delta = desired_notional - current_notional
    if current_notional != 0 and desired_notional != 0 and (
        (current_notional > 0) != (desired_notional > 0)
    ):
        delta = -current_notional  # close first, reverse next cycle
    if abs(delta) >= MIN_DELTA_FRAC * equity or (
        desired_notional == 0 and current_notional != 0
    ):
        side = "buy" if delta > 0 else "sell"
        # Reducing or closing an existing position is a close;
        # adding in the position's direction (or from flat) opens.
        effect = "close" if (
            current_notional != 0 and (delta > 0) != (current_notional > 0)
        ) else "open"
        for chunk in slice_orders(delta, equity):
            plan.append((SYMBOL, side, chunk, effect))
    plan = plan[:MAX_ORDERS_PER_CYCLE]
    summary["orders_planned"] = len(plan)
    summary["plan"] = plan

    log(
        f"equity={equity:.2f} gross={gross:.2f}x qty={current_qty:.0f} "
        f"day={day_return:+.2%} score={score} action={summary['action']} "
        f"desired={desired_notional:.0f} planned={len(plan)} live={live}"
    )
    if not live:
        return summary

    sent = 0
    for symbol, side, qty, effect in plan:
        if sent > 0:
            sleep(PACE_SECONDS)
        state["seq"] = int(state.get("seq", 0)) + 1
        seq = state["seq"]
        save(state)  # persist the sequence BEFORE the POST
        order = {
            "symbol": symbol,
            "asset_class": ASSET_CLASS,
            "side": side,
            "type": "market",
            "qty": str(int(qty)),
            "time_in_force": "day",
            "position_effect": effect,
            "client_order_id": f"mf1.{commit8}.{seq}",
        }
        try:
            result = client.post_order(order)
        except VenueError as exc:
            summary["stopped"] = str(exc)
            log(f"STOP order refused seq={seq}: {exc}")
            text = (exc.code + " " + exc.message).lower()
            if "margin" in text or "buying_power" in text or "buying power" in text:
                state["margin_cap_gross"] = gross
                state["margin_cap_until"] = (
                    now + timedelta(minutes=MARGIN_CAP_MINUTES)
                ).isoformat()
            save(state)
            break
        sent += 1
        status = result.get("order", {}).get("status", "?")
        log(f"sent seq={seq} {side} {symbol} qty={qty} status={status}")
    summary["orders_sent"] = sent
    save(state)
    return summary


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--live", action="store_true",
                        help="actually send orders (default: dry run)")
    parser.add_argument("--once", action="store_true",
                        help="run a single cycle (the only mode)")
    args = parser.parse_args(argv)

    commit8 = os.environ.get("COMMIT8", "")
    if args.live and len(commit8) != 8:
        print("refusing live without COMMIT8=<submitted commit8>",
              file=sys.stderr)
        return 2

    api_key, handle = load_creds()
    client = Client(api_key)
    state = load_state()
    now = datetime.now(timezone.utc)
    print(f"agent={handle} now={now.isoformat()} live={args.live}")

    lock_path = STATE_PATH + ".lock"
    with open(lock_path, "w") as lock_fh:
        try:
            fcntl.flock(lock_fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            print("another cycle holds the lock; exiting")
            return 0
        summary = run_cycle(client, state, now, args.live, commit8)
    print(json.dumps(
        {k: v for k, v in summary.items() if k != "plan"}, default=str))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
