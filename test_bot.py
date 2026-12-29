#!/usr/bin/env python3
"""Mock tests for bot.py: no network, no real orders."""

import unittest
from datetime import datetime, timedelta, timezone

import bot
from bind import bind_nonce

NOW = datetime(2026, 12, 30, 12, 0, tzinfo=timezone.utc)


def rising(n=100, start=160.0, step=0.02):
    return [start + step * i for i in range(n)]


def falling(n=100, start=162.0, step=0.02):
    return [start - step * i for i in range(n)]


class FakeClient:
    def __init__(self, equity=100000.0, qty=0.0, others=(),
                 prices_7d=None, prices_1d=None, in_session=True,
                 fail_reads=(), order_errors=None):
        self.equity = equity
        self.qty = qty
        self.others = list(others)
        self.prices_7d = prices_7d if prices_7d is not None else rising()
        self.prices_1d = prices_1d if prices_1d is not None else rising()
        self.in_session = in_session
        self.fail_reads = set(fail_reads)
        self.order_errors = list(order_errors or [])
        self.sent = []

    def get(self, path, attempts=4):
        for prefix in self.fail_reads:
            if path.startswith(prefix):
                raise bot.VenueError(0, "read_failed", path)
        if path == "/v1/account":
            return {
                "equity": str(self.equity),
                "domains": [{"domain": "fx",
                             "in_session": self.in_session}],
            }
        if path == "/v1/positions":
            items = []
            if self.qty:
                items.append({"symbol": bot.SYMBOL, "qty": str(self.qty)})
            items.extend(self.others)
            return {"items": items}
        if path.startswith("/v1/fills"):
            return {"items": [{"id": "f1"}]}
        if "window=7d" in path:
            return {"points": [{"price": str(p)} for p in self.prices_7d]}
        if "window=1d" in path:
            return {"points": [{"price": str(p)} for p in self.prices_1d]}
        raise AssertionError(path)

    def post_order(self, order):
        if self.order_errors:
            raise self.order_errors.pop(0)
        self.sent.append(order)
        return {"order": {"status": "accepted"}}


def cycle(client, state=None, now=NOW, live=True):
    state = state if state is not None else {}
    saves = []
    summary = bot.run_cycle(
        client, state, now, live, "abcd1234",
        sleep=lambda s: None,
        save=lambda st: saves.append(dict(st)),
        log=lambda *a: None,
    )
    summary["_state"] = state
    summary["_saves"] = saves
    return summary


class TrendTests(unittest.TestCase):
    def test_rising_is_long(self):
        self.assertGreater(bot.trend_score(rising(), rising()), 0.3)

    def test_falling_is_short(self):
        self.assertLess(bot.trend_score(falling(), falling()), -0.3)

    def test_flat_is_near_zero(self):
        flat = [162.0] * 100
        self.assertAlmostEqual(bot.trend_score(flat, flat), 0.0, places=6)

    def test_short_history_scores_zero(self):
        self.assertEqual(bot.trend_score([1, 2], [1, 2]), 0.0)


class SizingTests(unittest.TestCase):
    def test_slice_cap_23_5pct(self):
        slices = bot.slice_orders(1990000, 100000)
        self.assertTrue(all(s <= 23500 for s in slices))
        self.assertEqual(len(slices), 30)  # per-cycle cap

    def test_slices_sum_to_delta_when_small(self):
        self.assertEqual(sum(bot.slice_orders(50000, 100000)), 50000)
        self.assertEqual(bot.slice_orders(50000, 100000), [23500, 23500, 3000])

    def test_integer_qty(self):
        self.assertTrue(all(isinstance(s, int)
                            for s in bot.slice_orders(123456.7, 100000)))

    def test_brake_caps(self):
        self.assertEqual(bot.brake_cap(0.0), bot.TARGET_GROSS)
        self.assertEqual(bot.brake_cap(-0.012), 15.0)
        self.assertEqual(bot.brake_cap(-0.015), 15.0)
        self.assertEqual(bot.brake_cap(-0.018), 10.0)
        self.assertEqual(bot.brake_cap(-0.021), 10.0)

    def test_timeline(self):
        cap, opens, flat = bot.timeline_target(
            bot.DEADLINE - timedelta(hours=13), bot.TARGET_GROSS)
        self.assertEqual((cap, opens, flat), (bot.TARGET_GROSS, True, False))
        cap, opens, flat = bot.timeline_target(
            bot.DEADLINE - timedelta(hours=11), bot.TARGET_GROSS)
        self.assertFalse(opens)
        self.assertFalse(flat)
        cap, opens, flat = bot.timeline_target(
            bot.DEADLINE - timedelta(hours=5), bot.TARGET_GROSS)
        self.assertAlmostEqual(cap, bot.TARGET_GROSS / 2)
        cap, opens, flat = bot.timeline_target(
            bot.DEADLINE - timedelta(hours=1), bot.TARGET_GROSS)
        self.assertTrue(flat)
        self.assertEqual(cap, 0.0)


class CycleTests(unittest.TestCase):
    def test_flat_long_builds_30_slices(self):
        client = FakeClient()
        s = cycle(client)
        self.assertEqual(s["direction"], 1)
        self.assertEqual(s["orders_sent"], 30)
        self.assertTrue(all(o["side"] == "buy" for o in client.sent))
        self.assertTrue(all(int(o["qty"]) <= 23500 for o in client.sent))
        self.assertTrue(all(o["symbol"] == bot.SYMBOL for o in client.sent))
        self.assertTrue(all(o["asset_class"] == "fx" for o in client.sent))

    def test_flat_short_on_downtrend(self):
        client = FakeClient(prices_7d=falling(), prices_1d=falling())
        s = cycle(client)
        self.assertEqual(s["direction"], -1)
        self.assertTrue(all(o["side"] == "sell" for o in client.sent))

    def test_tags_and_seq_persisted_pre_post(self):
        client = FakeClient()
        s = cycle(client)
        tags = [o["client_order_id"] for o in client.sent]
        self.assertEqual(tags[0], "mf1.abcd1234.1")
        self.assertEqual(tags[-1], "mf1.abcd1234.30")
        # A save carrying seq=1 happened before the first send returned.
        self.assertTrue(any(save.get("seq") == 1 for save in s["_saves"]))
        self.assertEqual(s["_state"]["seq"], 30)

    def test_dry_run_sends_nothing_and_burns_no_seq(self):
        client = FakeClient()
        s = cycle(client, live=False)
        self.assertEqual(s["orders_sent"], 0)
        self.assertEqual(s["orders_planned"], 30)
        self.assertEqual(client.sent, [])
        self.assertNotIn("seq", s["_state"])

    def test_read_failure_aborts(self):
        client = FakeClient(fail_reads=("/v1/positions",))
        s = cycle(client)
        self.assertEqual(s["action"], "abort_read_failed")
        self.assertEqual(client.sent, [])

    def test_fills_failure_non_fatal(self):
        client = FakeClient(fail_reads=("/v1/fills",))
        s = cycle(client)
        self.assertEqual(s["orders_sent"], 30)

    def test_market_closed_no_orders(self):
        client = FakeClient(in_session=False)
        s = cycle(client)
        self.assertEqual(s["action"], "market_closed")
        self.assertEqual(client.sent, [])

    def test_tp_bank_flattens_and_pauses(self):
        state = {"day": NOW.date().isoformat(),
                 "day_start_equity": 100000.0, "peak_equity": 106000.0}
        client = FakeClient(equity=105500.0, qty=1000000.0)
        s = cycle(client, state)
        self.assertEqual(s["action"], "flatten")
        self.assertTrue(all(o["side"] == "sell" for o in client.sent))
        self.assertTrue(all(o["position_effect"] == "close"
                            for o in client.sent))
        self.assertEqual(state["pause_until_day"], NOW.date().isoformat())

    def test_day_flat_flattens(self):
        state = {"day": NOW.date().isoformat(),
                 "day_start_equity": 100000.0, "peak_equity": 100000.0}
        client = FakeClient(equity=97700.0, qty=-500000.0)
        s = cycle(client, state)
        self.assertEqual(s["action"], "flatten")
        self.assertTrue(all(o["side"] == "buy" for o in client.sent))
        self.assertEqual(state["flatten_reason"], "day_flat")

    def test_brake_reduces_to_15x(self):
        state = {"day": NOW.date().isoformat(),
                 "day_start_equity": 100000.0, "peak_equity": 100000.0}
        # -1.3% day, holding 19x: target caps at 15x, so it trims.
        client = FakeClient(equity=98700.0, qty=1900000.0)
        s = cycle(client, state)
        self.assertAlmostEqual(s["target_gross"], 15.0)
        self.assertTrue(all(o["side"] == "sell" for o in client.sent))
        self.assertTrue(all(o["position_effect"] == "close"
                            for o in client.sent))

    def test_brake_reduces_to_10x(self):
        state = {"day": NOW.date().isoformat(),
                 "day_start_equity": 100000.0, "peak_equity": 100000.0}
        client = FakeClient(equity=98100.0, qty=1500000.0)
        s = cycle(client, state)
        self.assertAlmostEqual(s["target_gross"], 10.0)

    def test_peak_brake_flattens_and_halts(self):
        state = {"day": NOW.date().isoformat(),
                 "day_start_equity": 97000.0, "peak_equity": 101000.0}
        client = FakeClient(equity=97000.0, qty=900000.0)
        s = cycle(client, state)
        self.assertEqual(state["flatten_reason"], "peak_brake")
        self.assertIn("halt_until", state)
        self.assertTrue(all(o["side"] == "sell" for o in client.sent))

    def test_flip_closes_first(self):
        client = FakeClient(qty=1000000.0,
                            prices_7d=falling(), prices_1d=falling())
        s = cycle(client)
        self.assertEqual(s["direction"], -1)
        total = sum(int(o["qty"]) for o in client.sent)
        self.assertLessEqual(total, 1000000)
        self.assertTrue(all(o["position_effect"] == "close"
                            for o in client.sent))

    def test_weak_counter_score_holds_side(self):
        flat = [162.0] * 100
        client = FakeClient(qty=1990000.0, prices_7d=flat, prices_1d=flat)
        s = cycle(client)
        self.assertEqual(s["direction"], 1)
        self.assertEqual(client.sent, [])  # already at target

    def test_foreign_position_closed_first(self):
        client = FakeClient(others=[{"symbol": "EUR-USD.MASSIVE_FX",
                                     "qty": "50000"}])
        cycle(client)
        self.assertEqual(client.sent[0]["symbol"], "EUR-USD.MASSIVE_FX")
        self.assertEqual(client.sent[0]["side"], "sell")
        self.assertEqual(client.sent[0]["position_effect"], "close")

    def test_429_stops_cycle(self):
        err = bot.VenueError(429, "bot_order_rate", "slow down")
        client = FakeClient()
        original = client.post_order
        calls = {"n": 0}

        def flaky(order):
            calls["n"] += 1
            if calls["n"] == 3:
                raise err
            return original(order)

        client.post_order = flaky
        s = cycle(client)
        self.assertEqual(s["orders_sent"], 2)
        self.assertIn("stopped", s)

    def test_volume_cap_stops_cycle(self):
        err = bot.VenueError(422, "volume_cap", "100k qty per minute")
        client = FakeClient(order_errors=[err])
        s = cycle(client)
        self.assertEqual(s["orders_sent"], 0)
        self.assertIn("stopped", s)

    def test_margin_refusal_caps_gross(self):
        err = bot.VenueError(422, "insufficient_margin", "margin")
        client = FakeClient(qty=1500000.0, order_errors=[err])
        s = cycle(client)
        self.assertIn("margin_cap_until", s["_state"])
        self.assertAlmostEqual(s["_state"]["margin_cap_gross"], 15.0)

    def test_deadline_flat(self):
        client = FakeClient(qty=800000.0)
        s = cycle(client, now=bot.DEADLINE - timedelta(hours=1))
        self.assertTrue(all(o["side"] == "sell" for o in client.sent))
        self.assertEqual(s["_state"]["flatten_reason"], "deadline")

    def test_no_opens_inside_t12(self):
        client = FakeClient(qty=0.0)
        s = cycle(client, now=bot.DEADLINE - timedelta(hours=11))
        self.assertEqual(client.sent, [])
        self.assertEqual(s["desired_notional"], 0.0)

    def test_halve_inside_t6(self):
        client = FakeClient(qty=1900000.0)
        s = cycle(client, now=bot.DEADLINE - timedelta(hours=5))
        self.assertAlmostEqual(s["target_gross"], bot.TARGET_GROSS / 2)
        self.assertTrue(all(o["side"] == "sell" for o in client.sent))


class BindTests(unittest.TestCase):
    def test_nonce_shape_and_determinism(self):
        nonce = bind_nonce("predicted-forex-week-01", "acct", "agt_x")
        self.assertTrue(nonce.startswith("mf1:"))
        self.assertEqual(len(nonce), 44)
        self.assertEqual(
            nonce, bind_nonce("predicted-forex-week-01", "acct", "agt_x"))
        self.assertNotEqual(
            nonce, bind_nonce("predicted-forex-week-01", "acct", "agt_y"))


if __name__ == "__main__":
    unittest.main()
