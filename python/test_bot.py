"""Unit tests for predicted-predictions-week-01 Python bot and sandbox entrypoint."""

from __future__ import annotations

import io
import json
import math
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import time
import unittest
from email.message import Message
from unittest.mock import patch
from urllib.error import HTTPError

PYTHON_DIR = Path(__file__).resolve().parent
BOT_ROOT = PYTHON_DIR.parent
if str(PYTHON_DIR) not in sys.path:
    sys.path.insert(0, str(PYTHON_DIR))

import bind as bind_mod  # noqa: E402
import main as bot  # noqa: E402


class TestMPPMGamma10(unittest.TestCase):
    def test_cash_par_is_zero(self) -> None:
        self.assertAlmostEqual(bot.compute_mppm_gamma10([0.0] * 8), 0.0, places=10)

    def test_constant_return_identity(self) -> None:
        r = 0.004
        expected = 365.0 * math.log(1.0 + r)
        self.assertAlmostEqual(bot.compute_mppm_gamma10([r] * 8), expected, places=9)

    def test_risk_free_matching_is_zero(self) -> None:
        self.assertAlmostEqual(
            bot.compute_mppm_gamma10([0.001, 0.002, 0.0005], rf_returns=[0.001, 0.002, 0.0005]),
            0.0,
            places=10,
        )

    def test_volatility_penalty_favors_smooth_returns(self) -> None:
        smooth = [0.005] * 8
        volatile = [0.08, -0.07, 0.08, -0.07, 0.08, -0.07, 0.08, -0.07]
        self.assertAlmostEqual(sum(smooth), sum(volatile), places=12)
        self.assertGreater(bot.compute_mppm_gamma10(smooth), bot.compute_mppm_gamma10(volatile))
        self.assertLess(bot.compute_mppm_gamma10(volatile), 0.0)

    def test_ruin_and_liquidation_floor(self) -> None:
        self.assertEqual(bot.compute_mppm_gamma10([0.01, -1.0, 0.02]), -100.0)
        self.assertEqual(bot.compute_mppm_gamma10([0.01, 0.02], liquidated=True), -100.0)
        # Extreme drawdown stays numerically stable and floors at -100.
        self.assertEqual(bot.compute_mppm_gamma10([-0.95, 0.01, 0.01]), -100.0)

    def test_invalid_inputs_raise(self) -> None:
        with self.assertRaises(ValueError):
            bot.compute_mppm_gamma10([])
        with self.assertRaises(ValueError):
            bot.compute_mppm_gamma10([0.01, 0.02], rf_returns=[0.0])


class TestOrderTaggingAndBind(unittest.TestCase):
    def test_format_client_order_id(self) -> None:
        self.assertEqual(bot.format_client_order_id("A1B2C3D4", 42), "mf1.a1b2c3d4.42")
        for bad_commit in ("1234", "zzzzzzzz", "a1b2c3d4e", ""):
            with self.assertRaises(ValueError):
                bot.format_client_order_id(bad_commit, 1)
        for bad_seq in (0, -5, True):
            with self.assertRaises(ValueError):
                bot.format_client_order_id("a1b2c3d4", bad_seq)  # type: ignore[arg-type]

    def test_monotonic_state_counter(self) -> None:
        state = bot.BotState(base_url="https://api.predicted.gg", api_key="k", commit8="deadbeef", symbols=[], seq=100)
        self.assertEqual(state.next_client_order_id(), "mf1.deadbeef.100")
        self.assertEqual(state.next_client_order_id(), "mf1.deadbeef.101")

    def test_bind_nonce_format(self) -> None:
        nonce = bind_mod.compute_bind_nonce("predicted-predictions-week-01", "acct_123", "agt_456")
        self.assertRegex(nonce, r"^mf1:[a-z2-7]{40}$")


class TestSelectionAndSizing(unittest.TestCase):
    def test_select_contracts_filters_and_deduplicates(self) -> None:
        now = 1_798_500_000.0
        contracts = [
            bot.Contract("MKT_A_YES.POLYMARKET", "t1", 50_000.0, now + 20 * bot.DAY_SEC),
            bot.Contract("MKT_A_NO.POLYMARKET", "t1n", 49_000.0, now + 20 * bot.DAY_SEC),
            bot.Contract("MKT_B_YES.POLYMARKET", "t2", 30_000.0, now + 10 * bot.DAY_SEC),
            bot.Contract("WIDE_YES.POLYMARKET", "t3", 99_000.0, now + 20 * bot.DAY_SEC),
            bot.Contract("SOON_YES.POLYMARKET", "t4", 99_000.0, now + 7 * bot.DAY_SEC),
            bot.Contract("LOWPX_YES.POLYMARKET", "t5", 99_000.0, now + 20 * bot.DAY_SEC),
            bot.Contract("LOWLIQ_YES.POLYMARKET", "t6", 99_000.0, now + 20 * bot.DAY_SEC),
            bot.Contract("BTC-USD", "t7", 999_000.0, now + 90 * bot.DAY_SEC),
        ]
        books = {
            "t1": bot.BookQuote(0.49, 0.51, liquidity_usd=1_000.0),
            "t1n": bot.BookQuote(0.49, 0.51, liquidity_usd=1_000.0),
            "t2": bot.BookQuote(0.30, 0.32, liquidity_usd=500.0),
            "t3": bot.BookQuote(0.40, 0.48, liquidity_usd=5_000.0),
            "t4": bot.BookQuote(0.49, 0.51, liquidity_usd=5_000.0),
            "t5": bot.BookQuote(0.10, 0.12, liquidity_usd=5_000.0),
            "t6": bot.BookQuote(0.49, 0.51, liquidity_usd=50.0),
            "t7": bot.BookQuote(0.49, 0.51, liquidity_usd=5_000.0),
        }
        picked = bot.select_contracts(contracts, books, now=now)
        self.assertEqual([c.symbol for c in picked], ["MKT_A_YES.POLYMARKET", "MKT_B_YES.POLYMARKET"])

    def test_position_sizing_strictly_below_10pct_and_cash_only(self) -> None:
        equity = 10_000.0
        # Strong dip with low volatility still caps strictly below 10% (<= 9.5%).
        dip = [0.60, 0.602, 0.598, 0.601, 0.599, 0.60, 0.601, 0.599, 0.60, 0.601, 0.60, 0.51]
        plan = bot.compute_order_plan(
            symbol="EVENT_YES.POLYMARKET",
            closes=dip,
            equity=equity,
            available_cash=equity,
            spread=0.01,
            max_pos_frac=0.25,  # caller tries 25%; bot still enforces HARD_MAX_POS_FRAC < 0.10
            now=1_000_000.0,
            allow_mr_entries=True,
        )
        self.assertIsNotNone(plan)
        assert plan is not None
        self.assertEqual(plan.side, "buy")
        self.assertEqual(plan.asset_class, "prediction")
        notional = float(plan.notional or "0")
        self.assertGreater(notional, 0.0)
        self.assertLess(notional, equity * 0.10)
        self.assertLessEqual(notional, equity * bot.HARD_MAX_POS_FRAC)

        # High volatility shrinks position size relative to calm series.
        low_vol_frac = bot.compute_target_fraction(0.48, 0.53, 0.02, max_pos_frac=0.095)
        high_vol_frac = bot.compute_target_fraction(0.48, 0.53, 0.15, max_pos_frac=0.095)
        self.assertLess(high_vol_frac, low_vol_frac)

        # Cash-only cap prevents spending beyond available cash (zero leverage).
        cash_capped = bot.compute_order_plan(
            symbol="EVENT_YES.POLYMARKET",
            closes=dip,
            equity=equity,
            available_cash=250.0,
            total_exposure=6_000.0,
            spread=0.01,
            now=1_000_000.0,
            allow_mr_entries=True,
        )
        self.assertIsNotNone(cash_capped)
        assert cash_capped is not None
        self.assertLessEqual(float(cash_capped.notional or "0"), 250.0)

        # Fully deployed cash refuses further buys.
        no_cash = bot.compute_order_plan(
            symbol="EVENT_YES.POLYMARKET",
            closes=dip,
            equity=equity,
            available_cash=0.0,
            total_exposure=7_600.0,
            spread=0.01,
            now=1_000_000.0,
        )
        self.assertIsNone(no_cash)

    def test_cooldown_dislocation_and_stop_loss(self) -> None:
        dip = [0.55] * 11 + [0.52]
        # Inside cooldown: no new entry.
        self.assertIsNone(
            bot.compute_order_plan(
                symbol="EVENT_YES.POLYMARKET",
                closes=dip,
                equity=10_000.0,
                last_trade_at=9_900.0,
                now=10_000.0,
                cooldown_sec=900.0,
            )
        )
        # Extreme dislocation ("falling knife"): blocked.
        crash = [0.65] * 11 + [0.35]
        self.assertIsNone(
            bot.compute_order_plan(
                symbol="EVENT_YES.POLYMARKET",
                closes=crash,
                equity=10_000.0,
                now=10_000.0,
            )
        )
        # Stop-loss bypasses cooldown to cut left-tail drawdown.
        stop_plan = bot.compute_order_plan(
            symbol="EVENT_YES.POLYMARKET",
            closes=[0.50, 0.43],
            equity=10_000.0,
            position=bot.PositionInfo(qty=500.0, qty_text="500", avg_entry_price=0.50),
            last_trade_at=9_990.0,
            now=10_000.0,
            cooldown_sec=900.0,
        )
        self.assertIsNotNone(stop_plan)
        assert stop_plan is not None
        self.assertEqual(stop_plan.side, "sell")
        self.assertEqual(stop_plan.qty, "500")
        self.assertEqual(stop_plan.reason, "stop_loss")

    def test_out_of_class_refusal(self) -> None:
        closes = [0.55] * 11 + [0.52]
        for bad_sym, bad_class in (
            ("BTC-USD", "crypto"),
            ("BTC-USD", "prediction"),
            ("ETH-USD", "prediction"),
            ("AAPL", "equity"),
            ("EVENT_YES.POLYMARKET", "crypto"),
        ):
            with self.assertRaises(ValueError):
                bot.compute_order_plan(
                    symbol=bad_sym,
                    closes=closes,
                    equity=10_000.0,
                    asset_class=bad_class,
                )

    def test_dry_run_cli_outputs_valid_tagged_plan(self) -> None:
        proc = subprocess.run(
            [sys.executable, str(PYTHON_DIR / "main.py"), "--dry-run"],
            capture_output=True,
            text=True,
            check=True,
        )
        doc = json.loads(proc.stdout)
        self.assertEqual(doc["mode"], "dry-run")
        self.assertTrue(doc["out_of_class_refused"])
        self.assertTrue(doc["event_cap_blocked"])
        self.assertTrue(doc["vwap_guard_blocked"])
        self.assertTrue(doc["bind_order_protected"])
        self.assertTrue(doc["stale_limit_detected"])
        self.assertEqual(doc["version"], "v3.2")
        self.assertEqual(doc["stale_limit_max_age_sec"], 2700.0)
        self.assertEqual(doc["max_total_exposure_frac"], 0.985)
        self.assertEqual(doc["passive_only_exposure_frac"], 0.94)
        self.assertFalse(doc["mr_new_entries_enabled"])
        self.assertTrue(doc["mr_blocked_by_default"])
        self.assertEqual(doc["passive_only_high_exp_type"], "limit")
        self.assertEqual(doc["passive_only_high_exp_price"], "0.978")
        self.assertEqual(doc["passive_only_high_exp_reason"], "certainty_carry_passive_only")
        self.assertEqual(doc["default_max_pos_frac"], 0.092)
        self.assertEqual(doc["max_event_exposure_frac"], 0.19)
        self.assertEqual(doc["carry_max_end_iso"], "2027-01-02T22:45:00Z")
        self.assertAlmostEqual(doc["parsed_avg_cost"], 0.978, places=6)
        self.assertIn("ELECTION_WIN_NO.POLYMARKET", doc["carry_picked_symbols"])
        self.assertEqual(doc["tagged_share"], 1.0)
        self.assertLess(doc["max_pos_frac_cap"], 0.10)
        self.assertGreater(doc["sample_mppm_gamma10_smooth"], doc["sample_mppm_gamma10_noisy"])
        self.assertGreaterEqual(len(doc["planned_orders"]), 2)
        self.assertTrue(any(o["type"] == "market" and o["symbol"] == "TIGHT_CARRY_NO.POLYMARKET" for o in doc["planned_orders"]))
        self.assertTrue(
            any(
                o["type"] == "limit"
                and o["symbol"] == "ELECTION_WIN_NO.POLYMARKET"
                and "limit_price" in o
                and "qty" in o
                and "notional" not in o
                for o in doc["planned_orders"]
            )
        )
        self.assertFalse(any(o["symbol"] == "FED_CUT_MAR_YES.POLYMARKET" for o in doc["planned_orders"]))
        allowed_keys = {
            "client_order_id",
            "symbol",
            "asset_class",
            "side",
            "type",
            "time_in_force",
            "limit_price",
            "qty",
            "notional",
        }
        for order in doc["planned_orders"]:
            self.assertEqual(order["asset_class"], "prediction")
            self.assertTrue(set(order.keys()).issubset(allowed_keys))
            self.assertEqual(("qty" in order) ^ ("notional" in order), True)
            self.assertRegex(order["client_order_id"], re.compile(r"^mf1\.[0-9a-f]{8}\.[1-9][0-9]*$"))


class TestV2DualEngine(unittest.TestCase):
    def test_exact_fee_model_and_net_yield(self) -> None:
        self.assertAlmostEqual(bot.taker_fee_per_share(0.50), 0.0125, places=10)
        self.assertAlmostEqual(bot.taker_fee_rate(0.50), 0.025, places=10)
        self.assertAlmostEqual(bot.taker_fee_per_share(0.98), 0.05 * 0.98 * 0.02, places=10)
        self.assertAlmostEqual(bot.taker_fee_rate(0.98), 0.05 * 0.02, places=10)
        # Net yield at 0.980: (0.02/0.98) - 0.001 = 0.019408...
        expected_ny = (0.02 / 0.98) - (0.05 * 0.02)
        self.assertAlmostEqual(bot.compute_carry_net_yield(0.98), expected_ny, places=9)
        self.assertAlmostEqual(bot.compute_carry_net_yield(0.993), (0.007 / 0.993) - (0.05 * 0.007), places=9)
        # Target fraction interpolates smoothly from 3.5%..9.2% over +25..+75 bps.
        self.assertEqual(bot.compute_carry_target_fraction(0.0024), 0.0)
        self.assertAlmostEqual(bot.compute_carry_target_fraction(0.0025), 0.035, places=9)
        self.assertAlmostEqual(bot.compute_carry_target_fraction(0.0075), 0.092, places=9)
        self.assertAlmostEqual(bot.compute_carry_target_fraction(0.0200, max_pos_frac=0.07), 0.07, places=9)

    def test_select_carry_allows_no_and_excludes_post_race_close(self) -> None:
        now = bot.CARRY_MAX_END_TS - 24.0 * 3600.0
        contracts = [
            bot.Contract("SOON_NO.POLYMARKET", "t_no", 50_000.0, now + 12.0 * 3600.0),
            bot.Contract("POST_RACE_NO.POLYMARKET", "t_post", 90_000.0, bot.CARRY_MAX_END_TS + 60.0),
            bot.Contract("TOO_SOON_YES.POLYMARKET", "t_tiny", 90_000.0, now + 0.1 * 3600.0),
            bot.Contract("WIDE_CARRY_NO.POLYMARKET", "t_wide", 90_000.0, now + 12.0 * 3600.0),
            bot.Contract("THIN_CARRY_NO.POLYMARKET", "t_thin", 90_000.0, now + 12.0 * 3600.0),
            bot.Contract("LOW_YIELD_NO.POLYMARKET", "t_lowy", 90_000.0, now + 12.0 * 3600.0),
        ]
        books = {
            "t_no": bot.BookQuote(0.976, 0.980, near_ask_usd=900.0, near_bid_usd=2_500.0),
            "t_post": bot.BookQuote(0.976, 0.980, near_ask_usd=2_000.0, near_bid_usd=5_000.0),
            "t_tiny": bot.BookQuote(0.976, 0.980, near_ask_usd=2_000.0, near_bid_usd=5_000.0),
            "t_wide": bot.BookQuote(0.960, 0.980, near_ask_usd=2_000.0, near_bid_usd=5_000.0),
            "t_thin": bot.BookQuote(0.976, 0.980, near_ask_usd=200.0, near_bid_usd=5_000.0),
            "t_lowy": bot.BookQuote(0.995, 0.998, near_ask_usd=2_000.0, near_bid_usd=5_000.0),
        }
        picked = bot.select_carry_contracts(contracts, books, now=now)
        self.assertEqual([c.symbol for c in picked], ["SOON_NO.POLYMARKET"])

    def test_event_cap_and_anti_hedging(self) -> None:
        now = bot.CARRY_MAX_END_TS - 10.0 * 3600.0
        quote = bot.BookQuote(
            0.976,
            0.980,
            bids=((0.976, 2000.0), (0.974, 2000.0)),
            asks=((0.980, 2000.0),),
            touch_ask_usd=1_960.0,
            near_bid_usd=3_900.0,
            near_ask_usd=1_960.0,
        )
        # Event exposure already at 18.9% of $10,000 leaves only $10 (< $25 carry min trade).
        plan, reason = bot.evaluate_carry_order_plan(
            symbol="STRIKE_B_NO.POLYMARKET",
            equity=10_000.0,
            quote=quote,
            ends_at=now + 6.0 * 3600.0,
            event_id="evt_rates",
            event_exposure=1_890.0,
            now=now,
        )
        self.assertIsNone(plan)
        self.assertEqual(reason, "event_cap")

        # Opposite side of same market_stem is blocked.
        hedge_plan, hedge_reason = bot.evaluate_carry_order_plan(
            symbol="STRIKE_B_NO.POLYMARKET",
            equity=10_000.0,
            quote=quote,
            ends_at=now + 6.0 * 3600.0,
            held_stems={"STRIKE_B.POLYMARKET": "STRIKE_B_YES.POLYMARKET"},
            now=now,
        )
        self.assertIsNone(hedge_plan)
        self.assertEqual(hedge_reason, "opposite_side_held")

    def test_simulate_sell_vwap_and_mark_to_book_guard(self) -> None:
        bids = ((0.980, 100.0), (0.970, 100.0))
        self.assertAlmostEqual(bot.simulate_sell_vwap(bids, 50.0) or 0.0, 0.980, places=9)
        self.assertAlmostEqual(bot.simulate_sell_vwap(bids, 200.0) or 0.0, 0.975, places=9)
        self.assertIsNone(bot.simulate_sell_vwap(bids, 201.0))
        self.assertIsNone(bot.simulate_sell_vwap((), 10.0))
        self.assertIsNone(bot.simulate_sell_vwap(bids, 0.0))

        now = bot.CARRY_MAX_END_TS - 10.0 * 3600.0
        thin_quote = bot.BookQuote(
            0.976,
            0.980,
            bids=((0.976, 50.0), (0.950, 200.0), (0.900, 1000.0)),
            asks=((0.980, 1500.0),),
            touch_ask_usd=1_470.0,
            near_bid_usd=1_300.0,
        )
        plan, reason = bot.evaluate_carry_order_plan(
            symbol="THIN_BID_NO.POLYMARKET",
            equity=10_000.0,
            quote=thin_quote,
            ends_at=now + 6.0 * 3600.0,
            now=now,
        )
        self.assertIsNone(plan)
        self.assertTrue(reason.startswith("mark_drag_"))

    def test_positions_avg_cost_priority(self) -> None:
        doc = {
            "items": [
                {
                    "symbol": "TEST_NO.POLYMARKET",
                    "qty": "250.5",
                    "avg_cost": "0.962",
                    "avg_entry_price": "0.910",
                    "event_id": "evt_123",
                    "mark_price": "0.970",
                }
            ]
        }
        parsed = bot.parse_positions(doc)
        pos = parsed["TEST_NO.POLYMARKET"]
        self.assertAlmostEqual(pos.avg_entry_price or 0.0, 0.962, places=9)
        self.assertEqual(pos.event_id, "evt_123")
        self.assertAlmostEqual(pos.mark_price or 0.0, 0.970, places=9)

    def test_carry_hold_to_settlement_vs_emergency_stop(self) -> None:
        now = bot.CARRY_MAX_END_TS - 8.0 * 3600.0
        # High price (0.995) MUST NOT trigger safety_max_price or mean_reversion_exit.
        hold_quote = bot.BookQuote(0.994, 0.996, bids=((0.994, 2000.0),), touch_ask_usd=1_500.0, near_bid_usd=2_000.0)
        hold_plan = bot.compute_order_plan(
            symbol="CARRY_HOLD_NO.POLYMARKET",
            closes=[0.960] * 12 + [0.995],
            equity=10_000.0,
            position=bot.PositionInfo(qty=500.0, qty_text="500", avg_entry_price=0.960),
            quote=hold_quote,
            ends_at=now + 4.0 * 3600.0,
            now=now,
            is_carry=True,
        )
        self.assertIsNone(hold_plan)

        # Thesis-break emergency stop: best_bid <= min(0.960 - 0.065, 0.88) = 0.88.
        crash_quote = bot.BookQuote(0.875, 0.885, bids=((0.875, 2000.0),))
        stop_plan = bot.compute_order_plan(
            symbol="CARRY_HOLD_NO.POLYMARKET",
            closes=[0.960, 0.880],
            equity=10_000.0,
            position=bot.PositionInfo(qty=500.0, qty_text="500", avg_entry_price=0.960),
            quote=crash_quote,
            ends_at=now + 4.0 * 3600.0,
            now=now,
            is_carry=True,
        )
        self.assertIsNotNone(stop_plan)
        assert stop_plan is not None
        self.assertEqual(stop_plan.side, "sell")
        self.assertEqual(stop_plan.reason, "carry_emergency_stop")
        self.assertEqual(stop_plan.qty, "500")

    def test_price_history_parsing_and_mr_fee_hurdle(self) -> None:
        raw = {
            "history": [
                {"t": 200, "p": 0.55},
                {"t": 100, "p": 0.54},
                {"t": 300, "p": 1.0},  # invalid boundary
                {"t": 400, "p": "0.56"},
                {"t": 500, "p": "bad"},
            ]
        }
        self.assertEqual(bot.parse_price_history(raw, maxlen=2), [0.55, 0.56])

        # Small edge (0.020) does NOT clear 2 * 0.05 * 0.50 * 0.50 + spread + 0.010 (~0.045).
        small_dip = [0.52] * 11 + [0.50]
        small_q = bot.BookQuote(0.495, 0.505, touch_ask_usd=1_000.0, near_bid_usd=2_000.0)
        self.assertIsNone(
            bot.compute_order_plan(
                symbol="MR_YES.POLYMARKET",
                closes=small_dip,
                equity=10_000.0,
                quote=small_q,
                now=10_000.0,
            )
        )

    def test_pick_contracts_allows_both_sides_with_venue_metadata(self) -> None:
        now = bot.CARRY_MAX_END_TS - 12.0 * 3600.0
        state = bot.BotState(base_url="https://api.predicted.gg", api_key="k", commit8="abcdef12", symbols=[])
        inst_page = {
            "items": [
                {
                    "symbol": "RACE_WIN_NO.POLYMARKET",
                    "venue": "POLYMARKET",
                    "tradable": True,
                    "close_only": False,
                    "event_id": "evt_rw",
                    "price_increment": "0.01",
                    "qty_increment": "0.01",
                    "min_qty": "5",
                },
                {
                    "symbol": "OTHER_VENUE_YES.KALSHI",
                    "venue": "KALSHI",
                    "tradable": True,
                    "close_only": False,
                },
            ],
            "has_more": False,
        }
        fake_contract = bot.Contract("RACE_WIN_NO.POLYMARKET", "tok_rw", 20_000.0, now + 6.0 * 3600.0)
        fake_books = {
            "tok_rw": bot.BookQuote(
                0.976,
                0.980,
                bids=((0.976, 1500.0),),
                asks=((0.980, 1200.0),),
                touch_ask_usd=1_176.0,
                near_bid_usd=1_464.0,
            )
        }
        with patch.object(bot, "api_json", return_value=inst_page), patch.object(
            bot, "find_contracts", return_value={"RACE_WIN_NO.POLYMARKET": fake_contract}
        ), patch.object(bot, "fetch_books", return_value=fake_books), patch.object(
            bot, "select_carry_contracts", return_value=[fake_contract]
        ):
            picks = bot.pick_contracts(state)
        self.assertEqual(picks, ["RACE_WIN_NO.POLYMARKET"])
        self.assertEqual(state.instrument_meta["RACE_WIN_NO.POLYMARKET"]["event_id"], "evt_rw")
        self.assertEqual(state.instrument_meta["RACE_WIN_NO.POLYMARKET"]["min_qty"], 5.0)
        self.assertIn("RACE_WIN_NO.POLYMARKET", state.carry_symbols)

    def test_once_cli_flag_runs_single_cycle(self) -> None:
        env = {**os.environ, "CT_API_KEY": "k", "RACE_COMMIT8": "abcdef12"}
        with tempfile.TemporaryDirectory() as tmp:
            state_path = Path(tmp) / "state.json"
            with patch.dict(os.environ, env, clear=False), patch.object(bot, "run_step") as mock_step:
                rc = bot.main(["--once", "--state-file", str(state_path)])
        self.assertEqual(rc, 0)
        self.assertEqual(mock_step.call_count, 1)

    def test_carry_event_diversification_and_depth_cap_reason(self) -> None:
        now = bot.CARRY_MAX_END_TS - 12.0 * 3600.0
        contracts = [
            bot.Contract("BRACKET_1_NO.POLYMARKET", "t1", 50_000.0, now + 6.0 * 3600.0),
            bot.Contract("BRACKET_2_NO.POLYMARKET", "t2", 49_000.0, now + 6.0 * 3600.0),
            bot.Contract("BRACKET_3_NO.POLYMARKET", "t3", 48_000.0, now + 6.0 * 3600.0),
            bot.Contract("UNCORR_NO.POLYMARKET", "t4", 30_000.0, now + 6.0 * 3600.0),
        ]
        q_high = bot.BookQuote(0.976, 0.980, touch_ask_usd=2_000.0, near_bid_usd=4_000.0)
        q_low = bot.BookQuote(0.980, 0.984, touch_ask_usd=1_000.0, near_bid_usd=2_000.0)
        books = {"t1": q_high, "t2": q_high, "t3": q_high, "t4": q_low}
        ev_map = {
            "BRACKET_1_NO.POLYMARKET": "evt_fed",
            "BRACKET_2_NO.POLYMARKET": "evt_fed",
            "BRACKET_3_NO.POLYMARKET": "evt_fed",
            "UNCORR_NO.POLYMARKET": "evt_cpi",
        }
        picked = bot.select_carry_contracts(contracts, books, now=now, event_id_by_symbol=ev_map, max_per_event=2)
        self.assertEqual(
            [c.symbol for c in picked],
            ["BRACKET_1_NO.POLYMARKET", "BRACKET_2_NO.POLYMARKET", "UNCORR_NO.POLYMARKET"],
        )

        # On a $100k account, carry min_trade_usd = $250. A $350 near_ask_usd gives 0.60 * $350 = $210 < $250 -> depth_cap.
        shallow = bot.BookQuote(
            0.976,
            0.980,
            bids=((0.976, 2000.0),),
            asks=((0.980, 357.0),),
            touch_ask_usd=350.0,
            near_ask_usd=350.0,
            near_bid_usd=1_952.0,
        )
        plan, reason = bot.evaluate_carry_order_plan(
            symbol="SHALLOW_NO.POLYMARKET",
            equity=100_000.0,
            quote=shallow,
            ends_at=now + 6.0 * 3600.0,
            now=now,
        )
        self.assertIsNone(plan)
        self.assertEqual(reason, "depth_cap")

    def test_find_contracts_queries_all_gamma_slices_and_maps_both_sides(self) -> None:
        seen_urls: list[str] = []
        now = bot.CARRY_MAX_END_TS - 24.0 * 3600.0
        target_sym = bot.contract_symbol("my-market", "NO", "tok_no_99")

        def fake_fetch(url: str) -> list[dict[str, object]]:
            seen_urls.append(url)
            # First query returns < 100 items, yet lookup must keep scanning remaining queries.
            if "offset=200" in url:
                return [
                    {
                        "slug": "my-market",
                        "clobTokenIds": '["tok_yes_99", "tok_no_99"]',
                        "endDate": bot.CARRY_MAX_END_ISO,
                        "volume24hr": "12345",
                    }
                ]
            return []

        with patch.object(bot, "fetch_json", side_effect=fake_fetch):
            found = bot.find_contracts([target_sym], now=now)
        self.assertEqual(len(seen_urls), 5)
        self.assertTrue(any("order=liquidityNum" in u and "end_date_max=2027-01-02T23:00:00Z" in u for u in seen_urls))
        self.assertIn(target_sym, found)
        self.assertEqual(found[target_sym].token, "tok_no_99")
        self.assertAlmostEqual(found[target_sym].volume, 12_345.0, places=6)

    def test_fetch_books_populates_sorted_l2_touch_and_near_bid_usd(self) -> None:
        docs = [
            {
                "asset_id": "tok_l2",
                "bids": [
                    {"price": "0.970", "size": "500"},
                    {"price": "0.976", "size": "1000"},
                    {"price": "0.972", "size": "500"},
                ],
                "asks": [
                    {"price": "0.985", "size": "300"},
                    {"price": "0.982", "size": "1000"},
                    {"price": "0.980", "size": "600"},
                ],
            }
        ]
        with patch.object(bot, "fetch_json", return_value=docs):
            books = bot.fetch_books(["tok_l2"])
        q = books["tok_l2"]
        self.assertEqual([p for p, _ in q.bids], [0.976, 0.972, 0.970])
        self.assertEqual([p for p, _ in q.asks], [0.980, 0.982, 0.985])
        self.assertAlmostEqual(q.touch_ask_usd or 0.0, 0.980 * 600.0, places=6)
        # Near-ask band is 0.003 above 0.980 -> includes 0.980 and 0.982, excludes 0.985.
        self.assertAlmostEqual(q.near_ask_usd or 0.0, 0.980 * 600.0 + 0.982 * 1000.0, places=6)
        # Near-bid band is 0.005 below 0.976 -> includes 0.976 and 0.972, excludes 0.970.
        self.assertAlmostEqual(q.near_bid_usd or 0.0, 0.976 * 1000.0 + 0.972 * 500.0, places=6)

    def test_simulate_buy_vwap_crumb_unlock_and_adaptive_drag(self) -> None:
        asks = ((0.960, 100.0), (0.962, 200.0))
        self.assertAlmostEqual(bot.simulate_buy_vwap(asks, 96.0) or 0.0, 0.960, places=9)
        self.assertAlmostEqual(bot.simulate_buy_vwap(asks, 192.20) or 0.0, 0.961, places=9)
        self.assertIsNone(bot.simulate_buy_vwap(asks, 500.0))
        self.assertIsNone(bot.simulate_buy_vwap((), 100.0))
        self.assertIsNone(bot.simulate_buy_vwap(asks, 0.0))

        now = bot.CARRY_MAX_END_TS - 12.0 * 3600.0
        # 0.001-tick crumb ($50 at 0.978) sitting in front of $5,000+ at 0.980 on a $100k account.
        crumb_q = bot.BookQuote(
            0.977,
            0.978,
            bid_size=6000.0,
            ask_size=50.0,
            bids=((0.977, 6000.0), (0.975, 6000.0)),
            asks=((0.978, 50.0), (0.980, 6000.0)),
            touch_ask_usd=0.978 * 50.0,
            near_ask_usd=0.978 * 50.0 + 0.980 * 6000.0,
            near_bid_usd=0.977 * 6000.0 + 0.975 * 6000.0,
        )
        plan, reason = bot.evaluate_carry_order_plan(
            symbol="CRUMB_UNLOCK_NO.POLYMARKET",
            equity=100_000.0,
            quote=crumb_q,
            ends_at=now + 6.0 * 3600.0,
            now=now,
        )
        self.assertIsNotNone(plan, msg=f"unexpected skip: {reason}")
        assert plan is not None
        self.assertEqual(plan.side, "buy")
        # Avg exec ask sweeps $48.90 at 0.978 and rest at 0.980 -> strictly between 0.978 and 0.980.
        self.assertGreater(plan.price, 0.978)
        self.assertLess(plan.price, 0.980)
        self.assertAlmostEqual(plan.edge, bot.compute_carry_net_yield(plan.price), places=9)

        # 0.01-tick carry market (0.95/0.96, ~397 bps net) unlocks with adaptive max_drag (up to 120 bps).
        tick01_q = bot.BookQuote(
            0.950,
            0.960,
            bid_size=5000.0,
            ask_size=5000.0,
            bids=((0.950, 5000.0),),
            asks=((0.960, 5000.0),),
            touch_ask_usd=4_800.0,
            near_ask_usd=4_800.0,
            near_bid_usd=4_750.0,
        )
        tick01_plan, tick01_reason = bot.evaluate_carry_order_plan(
            symbol="TICK01_NO.POLYMARKET",
            equity=100_000.0,
            quote=tick01_q,
            ends_at=now + 6.0 * 3600.0,
            now=now,
        )
        self.assertIsNotNone(tick01_plan, msg=f"unexpected skip: {tick01_reason}")
        self.assertEqual(bot.CARRY_MIN_TRADE_FRAC, 0.0025)
        self.assertEqual(bot.MIN_TRADE_FRAC, 0.012)

        # Low-yield sweep: touch ask passes min yield, but sweeping deeper asks falls below +25 bps.
        sweep_fail_q = bot.BookQuote(
            0.994,
            0.996,
            bids=((0.994, 5000.0),),
            asks=((0.996, 50.0), (0.9985, 5000.0)),
            touch_ask_usd=49.8,
            near_ask_usd=49.8 + 4_992.5,
            near_bid_usd=4_970.0,
        )
        fail_plan, fail_reason = bot.evaluate_carry_order_plan(
            symbol="SWEEP_LOWY_NO.POLYMARKET",
            equity=10_000.0,
            quote=sweep_fail_q,
            ends_at=now + 6.0 * 3600.0,
            now=now,
        )
        self.assertIsNone(fail_plan)
        self.assertTrue(fail_reason.startswith("exec_yield_"))

        # Small carry tranche ($250 on $100k via 0.60 * $420 = $252) passes CARRY_MIN_TRADE_FRAC=0.0025.
        mini_q = bot.BookQuote(
            0.976,
            0.980,
            bids=((0.976, 2000.0),),
            asks=((0.980, 429.0),),
            touch_ask_usd=420.0,
            near_ask_usd=420.0,
            near_bid_usd=1_952.0,
        )
        mini_plan, mini_reason = bot.evaluate_carry_order_plan(
            symbol="MINI_TRANCHE_NO.POLYMARKET",
            equity=100_000.0,
            quote=mini_q,
            ends_at=now + 6.0 * 3600.0,
            price_increment=0.001,
            now=now,
        )
        self.assertIsNotNone(mini_plan, msg=f"unexpected skip: {mini_reason}")
        assert mini_plan is not None
        self.assertEqual(mini_plan.order_type, "limit")
        self.assertEqual(mini_plan.limit_price, "0.977")
        self.assertAlmostEqual(mini_plan.delta_notional, 252.0, delta=0.05)

    def test_seed_attempted_stops_repeated_http_410_spam(self) -> None:
        state = bot.BotState(
            base_url="https://api.predicted.gg",
            api_key="k",
            commit8="abcdef12",
            symbols=["MR_A_YES.POLYMARKET"],
            picks=["MR_A_YES.POLYMARKET"],
            tokens={"MR_A_YES.POLYMARKET": "tok_mr"},
            enable_mr_new_entries=True,
        )
        mr_book = {"MR_A_YES.POLYMARKET": bot.BookQuote(0.495, 0.505, touch_ask_usd=1_000.0, near_bid_usd=2_000.0)}

        def fake_api(base: str, key: str, path: str, payload: object = None) -> dict[str, object]:
            if path == "/v1/account":
                return {"equity": "100000", "buying_power": "100000"}
            return {"items": []}

        with patch.object(bot, "api_json", side_effect=fake_api), patch.object(
            bot, "fetch_public_books", return_value=mr_book
        ), patch.object(bot, "fetch_price_history", side_effect=RuntimeError("HTTP 410 Gone")) as mock_seed:
            bot.run_step(state)
            bot.run_step(state)
        self.assertEqual(mock_seed.call_count, 1)
        self.assertIn("MR_A_YES.POLYMARKET", state.seed_attempted)
        self.assertNotIn("MR_A_YES.POLYMARKET", state.history_seeded)


class TestSandboxEntrypoint(unittest.TestCase):
    def test_root_main_copies_predicted_json_deterministically(self) -> None:
        # Note: bot/main.py reads MAKEFUN_BOT_DIR (default /bot) and MAKEFUN_OUTPUT_DIR (default /output),
        # not MAKEFUN_INPUT_DIR.
        entrypoint = BOT_ROOT / "main.py"
        payload = (
            b'{"handle":"demo-bot","order":{"id":"ord_1","client_order_id":"mf1:'
            b'aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"},"receipt":{"signature":"sig"}}\n'
        )
        with tempfile.TemporaryDirectory() as tmp:
            bot_dir = Path(tmp) / "bot_in"
            out_dir = Path(tmp) / "out"
            bot_dir.mkdir()
            (bot_dir / "PREDICTED.json").write_bytes(payload)

            env = {
                **os.environ,
                "MAKEFUN_BOT_DIR": str(bot_dir),
                "MAKEFUN_OUTPUT_DIR": str(out_dir),
            }
            env.pop("MAKEFUN_INPUT_DIR", None)

            first = subprocess.run([sys.executable, str(entrypoint)], env=env, capture_output=True, text=True)
            self.assertEqual(first.returncode, 0, msg=first.stderr)
            run1_bytes = (out_dir / "PREDICTED.json").read_bytes()

            second = subprocess.run([sys.executable, str(entrypoint)], env=env, capture_output=True, text=True)
            self.assertEqual(second.returncode, 0, msg=second.stderr)
            run2_bytes = (out_dir / "PREDICTED.json").read_bytes()

            self.assertEqual(run1_bytes, payload)
            self.assertEqual(run1_bytes, run2_bytes)

    def test_root_main_fails_when_predicted_json_missing(self) -> None:
        entrypoint = BOT_ROOT / "main.py"
        with tempfile.TemporaryDirectory() as tmp:
            bot_dir = Path(tmp) / "empty_bot"
            out_dir = Path(tmp) / "out"
            bot_dir.mkdir()
            env = {
                **os.environ,
                "MAKEFUN_BOT_DIR": str(bot_dir),
                "MAKEFUN_OUTPUT_DIR": str(out_dir),
            }
            res = subprocess.run([sys.executable, str(entrypoint)], env=env, capture_output=True, text=True)
            self.assertEqual(res.returncode, 1)
            self.assertIn("PREDICTED.json could not be copied", res.stderr)


class _FakeHTTPResponse:
    def __init__(self, body: bytes) -> None:
        self._body = body

    def read(self) -> bytes:
        return self._body

    def __enter__(self) -> _FakeHTTPResponse:
        return self

    def __exit__(self, *args: object) -> None:
        return None


def _http_error(url: str, code: int, body: bytes = b'{"error":"err"}', retry_after: str | None = None) -> HTTPError:
    headers = Message()
    if retry_after is not None:
        headers["Retry-After"] = retry_after
    return HTTPError(url, code, f"HTTP {code}", headers, io.BytesIO(body))


class TestLiveRaceRegressionGuards(unittest.TestCase):
    def test_decimal_formatting_and_nonfinite_guards(self) -> None:
        self.assertEqual(bot.normalize_decimal_str("1e-5"), "0.00001")
        self.assertEqual(bot.normalize_decimal_str(1e-6), "0.000001")
        self.assertEqual(bot.normalize_decimal_str("12.50"), "12.50")
        for bad in ("NaN", "Inf", "-1", "abc", "", None, True):
            self.assertEqual(bot.normalize_decimal_str(bad), "0")

        self.assertEqual(bot.floor_qty(float("inf")), "0.00")
        self.assertEqual(bot.floor_qty(float("nan")), "0.00")
        self.assertEqual(bot.floor_usd(float("inf")), 0.0)
        self.assertEqual(bot.floor_usd(float("nan")), 0.0)

        plan = bot.compute_order_plan(
            symbol="EVENT_YES.POLYMARKET",
            closes=[0.50, 0.40],
            equity=10_000.0,
            position=bot.PositionInfo(qty=1e-5, qty_text="1e-05", avg_entry_price=0.50),
            now=10_000.0,
        )
        self.assertIsNotNone(plan)
        assert plan is not None
        payload = plan.to_payload("mf1.deadbeef.1")
        self.assertEqual(payload["qty"], "0.00001")
        self.assertNotIn("e", payload["qty"].lower())

        bad_plan = bot.OrderPlan(
            symbol="EVENT_YES.POLYMARKET",
            asset_class="prediction",
            side="sell",
            order_type="market",
            time_in_force="gtc",
            notional=None,
            qty="1e-5",
            target_frac=0.0,
            delta_notional=-1.0,
            price=0.4,
            fair_value=0.4,
            edge=0.0,
            volatility=0.02,
            reason="stop_loss",
        )
        # Normalizes scientific notation cleanly and rejects bad client_order_id.
        self.assertEqual(bad_plan.to_payload("mf1.deadbeef.2")["qty"], "0.00001")
        with self.assertRaises(ValueError):
            bad_plan.to_payload("mf1.deadbeef.0")

        # Trailing newline in raw commit8 rejected by fullmatch (unlike .match with $).
        self.assertIsNone(bot.COMMIT8_RE.fullmatch("abcdef12\n"))

    def test_mppm_sizing_and_select_contracts_nan_guards(self) -> None:
        self.assertEqual(bot.compute_target_fraction(0.5, float("nan"), 0.02), 0.0)
        self.assertEqual(bot.compute_target_fraction(0.5, 0.55, float("nan")), 0.0)
        self.assertEqual(bot.compute_target_fraction(0.5, 0.55, 0.0, vol_floor=0.0), 0.0)
        self.assertEqual(bot.compute_target_fraction(0.5, 0.55, 0.02, gamma=0.0), 0.0)
        self.assertEqual(bot.compute_target_fraction(0.5, 0.55, 0.02, gamma=float("inf")), 0.0)

        now = 1_798_500_000.0
        contracts = [
            bot.Contract("NAN_END_YES.POLYMARKET", "t1", 50_000.0, float("nan")),
            bot.Contract("NAN_LIQ_YES.POLYMARKET", "t2", 50_000.0, now + 20 * bot.DAY_SEC),
            bot.Contract("GOOD_YES.POLYMARKET", "t3", 50_000.0, now + 20 * bot.DAY_SEC),
        ]
        books = {
            "t1": bot.BookQuote(0.49, 0.51, liquidity_usd=1_000.0),
            "t2": bot.BookQuote(0.49, 0.51, liquidity_usd=float("nan")),
            "t3": bot.BookQuote(0.49, 0.51, liquidity_usd=1_000.0),
        }
        picked = bot.select_contracts(contracts, books, now=now)
        self.assertEqual([c.symbol for c in picked], ["GOOD_YES.POLYMARKET"])

    def test_extract_available_cash_prefers_cash_with_fee_cushion(self) -> None:
        self.assertAlmostEqual(
            bot.extract_available_cash({"buying_power": "48175.81", "cash": "18294.59"}) or 0.0,
            18294.59 * 0.99,
            places=6,
        )
        self.assertEqual(bot.extract_available_cash({"cash": "0", "buying_power": "500"}), 0.0)
        self.assertEqual(bot.extract_available_cash({"cash": "-5.00", "buying_power": "500"}), 0.0)
        self.assertEqual(bot.extract_available_cash({"cash": "NaN", "buying_power": "500"}), 0.0)
        self.assertAlmostEqual(bot.extract_available_cash({"buying_power": "320.25"}) or 0.0, 320.25 * 0.99, places=6)
        self.assertIsNone(bot.extract_available_cash({}))

    def test_atomic_state_persistence_across_restart(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            state_path = Path(tmp) / "bot_state.json"
            s1 = bot.BotState(
                base_url="https://api.predicted.gg",
                api_key="k",
                commit8="abcdef12",
                symbols=[],
                seq=1_767_000_000,
                state_file=state_path,
            )
            s1.entry_prices["EVENT_YES.POLYMARKET"] = 0.45
            s1.last_trade_at["EVENT_YES.POLYMARKET"] = 1_767_000_000.0
            cid1 = s1.next_client_order_id()
            cid2 = s1.next_client_order_id()
            self.assertTrue(state_path.exists())

            loaded = bot.load_bot_state(state_path)
            self.assertEqual(loaded["last_seq"], 1_767_000_001)
            self.assertEqual(loaded["entry_prices"]["EVENT_YES.POLYMARKET"], 0.45)
            self.assertEqual(loaded["last_trade_at"]["EVENT_YES.POLYMARKET"], 1_767_000_000.0)
            s2 = bot.BotState(
                base_url="https://api.predicted.gg",
                api_key="k",
                commit8="abcdef12",
                symbols=[],
                seq=max(1_767_000_000, loaded["last_seq"] + 1),
                state_file=state_path,
            )
            cid3 = s2.next_client_order_id()
            seqs = [int(c.rsplit(".", 1)[1]) for c in (cid1, cid2, cid3)]
            self.assertEqual(seqs, [1_767_000_000, 1_767_000_001, 1_767_000_002])

    def test_fetch_books_skips_crossed_null_and_nan_books(self) -> None:
        fake_docs = [
            {"asset_id": "crossed", "bids": [{"price": "0.60", "size": "10"}], "asks": [{"price": "0.50", "size": "10"}]},
            {"asset_id": "nullsz", "bids": [{"price": "0.45", "size": None}], "asks": [{"price": "0.55", "size": "10"}]},
            {"asset_id": "badnan", "bids": [{"price": "NaN", "size": "10"}], "asks": [{"price": "0.55", "size": "10"}]},
            {"asset_id": "good", "bids": [{"price": "0.48", "size": "1000"}], "asks": [{"price": "0.52", "size": "1000"}]},
        ]
        with patch.object(bot, "fetch_json", return_value=fake_docs):
            books = bot.fetch_books(["crossed", "nullsz", "badnan", "good"])
        self.assertEqual(set(books.keys()), {"nullsz", "good"})
        self.assertIsNone(books["nullsz"].liquidity_usd)
        self.assertAlmostEqual(books["good"].mid, 0.50, places=9)

    def test_api_json_user_agent_and_429_5xx_retry_policy(self) -> None:
        seen_ua: list[str] = []
        sleeps: list[float] = []
        calls = 0

        def fake_get_urlopen(req: object, timeout: int = 30) -> _FakeHTTPResponse:
            nonlocal calls
            calls += 1
            seen_ua.append(req.get_header("User-agent"))  # type: ignore[attr-defined]
            if calls == 1:
                raise _http_error("https://api.predicted.gg/v1/account", 429, retry_after="0.2")
            if calls == 2:
                raise _http_error("https://api.predicted.gg/v1/account", 502)
            return _FakeHTTPResponse(b'{"equity":"10000"}')

        with patch.object(bot, "urlopen", side_effect=fake_get_urlopen):
            res = bot.api_json("https://api.predicted.gg", "k", "/v1/account", sleep_fn=sleeps.append)
        self.assertEqual(res["equity"], "10000")
        self.assertEqual(calls, 3)
        self.assertEqual(sleeps, [0.2, 1.0])
        self.assertTrue(all(ua == bot.USER_AGENT for ua in seen_ua))

        post_503_calls = 0

        def fake_post_503(req: object, timeout: int = 30) -> _FakeHTTPResponse:
            nonlocal post_503_calls
            post_503_calls += 1
            raise _http_error("https://api.predicted.gg/v1/orders", 503)

        with patch.object(bot, "urlopen", side_effect=fake_post_503):
            with self.assertRaises(RuntimeError):
                bot.api_json("https://api.predicted.gg", "k", "/v1/orders", {"symbol": "EVENT_YES.POLYMARKET"}, sleep_fn=lambda _: None)
        self.assertEqual(post_503_calls, 1)

        with patch.object(bot, "urlopen", return_value=_FakeHTTPResponse(b"not-json")):
            with self.assertRaises(RuntimeError):
                bot.api_json("https://api.predicted.gg", "k", "/v1/account", sleep_fn=lambda _: None)


class _FakeStatusHTTPResponse(_FakeHTTPResponse):
    def __init__(self, body: bytes, status: int) -> None:
        super().__init__(body)
        self.status = status


class TestV3ExecutionAndOrderHygiene(unittest.TestCase):
    def test_v3_capacity_and_rollover_constants(self) -> None:
        self.assertEqual(bot.MAX_TOTAL_EXPOSURE_FRAC, 0.985)
        self.assertEqual(bot.CARRY_PASSIVE_ONLY_EXPOSURE_FRAC, 0.94)
        self.assertFalse(bot.ENABLE_MR_NEW_ENTRIES)
        self.assertEqual(bot.DEFAULT_MAX_POS_FRAC, 0.092)
        self.assertEqual(bot.MAX_EVENT_EXPOSURE_FRAC, 0.19)
        self.assertEqual(bot.CARRY_MAX_PICKS_PER_EVENT, 3)
        self.assertEqual(bot.PICKS, 22)
        self.assertEqual(bot.PICK_REFRESH_SEC, 600.0)
        self.assertEqual(bot.CARRY_MAX_END_ISO, "2027-01-02T22:45:00Z")

    def test_api_json_delete_200_and_204(self) -> None:
        seen_methods: list[str] = []

        def fake_200(req: object, timeout: int = 30) -> _FakeStatusHTTPResponse:
            seen_methods.append(req.get_method())  # type: ignore[attr-defined]
            return _FakeStatusHTTPResponse(b'{"cancelled":true}', 200)

        def fake_204(req: object, timeout: int = 30) -> _FakeStatusHTTPResponse:
            seen_methods.append(req.get_method())  # type: ignore[attr-defined]
            return _FakeStatusHTTPResponse(b"", 204)

        with patch.object(bot, "urlopen", side_effect=fake_200):
            res200 = bot.api_json("https://api.predicted.gg", "k", "/v1/orders/ord_1", method="DELETE")
        self.assertTrue(res200["cancelled"])

        with patch.object(bot, "urlopen", side_effect=fake_204):
            res204 = bot.api_json("https://api.predicted.gg", "k", "/v1/orders/ord_2", method="DELETE")
        self.assertTrue(res204["ok"])
        self.assertEqual(res204["status"], 204)
        self.assertEqual(seen_methods, ["DELETE", "DELETE"])

    def test_stale_limit_cancel_and_absolute_mf1_bind_guard(self) -> None:
        now = 1_798_600_000.0
        raw_orders = {
            "items": [
                {
                    "id": "ord_bind_1",
                    "client_order_id": "mf1:aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
                    "symbol": "BTC-USD",
                    "side": "buy",
                    "type": "limit",
                    "status": "open",
                    "qty": "0.0001",
                    "limit_price": "1",
                    "created_at": now - 99_999.0,
                },
                {
                    "id": "ord_bind_tag",
                    "tag": "mf1:bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb",
                    "symbol": "CARRY_A_NO.POLYMARKET",
                    "side": "buy",
                    "type": "limit",
                    "status": "open",
                    "qty": "500",
                    "limit_price": "0.800",
                    "created_at": now - 99_999.0,
                },
                {
                    "id": "ord_old",
                    "client_order_id": "mf1.deadbeef.10",
                    "symbol": "CARRY_A_NO.POLYMARKET",
                    "side": "buy",
                    "type": "limit",
                    "status": "open",
                    "qty": "500",
                    "limit_price": "0.975",
                    "created_at": now - 2701.0,
                },
                {
                    "id": "ord_drift",
                    "client_order_id": "mf1.deadbeef.11",
                    "symbol": "CARRY_B_NO.POLYMARKET",
                    "side": "buy",
                    "type": "limit",
                    "status": "partially_filled",
                    "qty": "500",
                    "filled_qty": "100",
                    "limit_price": "0.950",
                    "created_at": now - 20.0,
                },
                {
                    "id": "ord_fresh",
                    "client_order_id": "mf1.deadbeef.12",
                    "symbol": "CARRY_C_NO.POLYMARKET",
                    "side": "buy",
                    "type": "limit",
                    "status": "open",
                    "qty": "500",
                    "limit_price": "0.975",
                    "created_at": now - 260.0,
                },
                {
                    "id": "ord_sell",
                    "client_order_id": "mf1.deadbeef.13",
                    "symbol": "CARRY_C_NO.POLYMARKET",
                    "side": "sell",
                    "type": "limit",
                    "status": "open",
                    "qty": "500",
                    "limit_price": "0.990",
                    "created_at": now - 900.0,
                },
                {
                    "id": "ord_final",
                    "client_order_id": "mf1.deadbeef.14",
                    "symbol": "CARRY_A_NO.POLYMARKET",
                    "side": "buy",
                    "type": "limit",
                    "status": "filled",
                    "qty": "500",
                    "limit_price": "0.975",
                    "created_at": now - 900.0,
                },
            ]
        }
        parsed = bot.parse_open_orders(raw_orders)
        self.assertEqual([o.order_id for o in parsed], ["ord_bind_1", "ord_bind_tag", "ord_old", "ord_drift", "ord_fresh", "ord_sell"])

        books = {
            "CARRY_A_NO.POLYMARKET": bot.BookQuote(0.975, 0.979),
            "CARRY_B_NO.POLYMARKET": bot.BookQuote(0.970, 0.974),
            "CARRY_C_NO.POLYMARKET": bot.BookQuote(0.976, 0.980),
        }
        state = bot.BotState(base_url="https://api.predicted.gg", api_key="k", commit8="deadbeef", symbols=[])
        deleted_paths: list[str] = []

        def fake_api(base: str, key: str, path: str, payload: object = None, *, method: str | None = None) -> dict[str, object]:
            if method == "DELETE":
                deleted_paths.append(path)
                return {"ok": True}
            raise AssertionError(f"unexpected call {method} {path}")

        with patch.object(bot, "api_json", side_effect=fake_api):
            active, cancelled, cancelled_syms = bot.cancel_stale_open_orders(state, parsed, books, now=now)

        self.assertEqual(cancelled, 2)
        self.assertEqual(cancelled_syms, {"CARRY_A_NO.POLYMARKET", "CARRY_B_NO.POLYMARKET"})
        self.assertEqual(deleted_paths, ["/v1/orders/ord_old", "/v1/orders/ord_drift"])
        self.assertEqual([o.order_id for o in active], ["ord_bind_1", "ord_bind_tag", "ord_fresh", "ord_sell"])

    def test_smart_maker_vs_taker_tick_alignment_and_emergency_market(self) -> None:
        now = bot.CARRY_MAX_END_TS - 12.0 * 3600.0
        # 1) Tight spread (0.002) and low drag (<= 45 bps) -> market taker buy.
        tight_q = bot.BookQuote(
            0.978,
            0.980,
            bids=((0.978, 8000.0),),
            asks=((0.980, 8000.0),),
            near_bid_usd=7_824.0,
            near_ask_usd=7_840.0,
        )
        t_plan, _ = bot.evaluate_carry_order_plan(
            symbol="TIGHT_NO.POLYMARKET",
            equity=100_000.0,
            quote=tight_q,
            ends_at=now + 6.0 * 3600.0,
            price_increment=0.001,
            qty_increment=0.01,
            now=now,
        )
        self.assertIsNotNone(t_plan)
        assert t_plan is not None
        self.assertEqual(t_plan.order_type, "market")
        t_payload = t_plan.to_payload("mf1.deadbeef.1")
        self.assertIn("notional", t_payload)
        self.assertNotIn("limit_price", t_payload)

        # 2) Wider spread (0.004 > 0.002) -> passive limit at min(ask - inc, bid + inc) = 0.977.
        wide_q = bot.BookQuote(
            0.976,
            0.980,
            bids=((0.976, 8000.0),),
            asks=((0.980, 8000.0),),
            near_bid_usd=7_808.0,
            near_ask_usd=7_840.0,
        )
        m_plan, _ = bot.evaluate_carry_order_plan(
            symbol="WIDE_NO.POLYMARKET",
            equity=100_000.0,
            quote=wide_q,
            ends_at=now + 6.0 * 3600.0,
            price_increment=0.001,
            qty_increment=0.01,
            now=now,
        )
        self.assertIsNotNone(m_plan)
        assert m_plan is not None
        self.assertEqual(m_plan.order_type, "limit")
        self.assertEqual(m_plan.limit_price, "0.977")
        m_payload = m_plan.to_payload("mf1.deadbeef.2")
        self.assertEqual(
            set(m_payload.keys()),
            {"client_order_id", "symbol", "asset_class", "side", "type", "time_in_force", "limit_price", "qty"},
        )
        self.assertNotIn("notional", m_payload)

        # 3) 1-tick spread (0.95/0.96, inc=0.01) -> stays passive at best_bid=0.95.
        self.assertAlmostEqual(bot.compute_passive_limit_price(0.95, 0.96, 0.01) or 0.0, 0.95, places=9)
        self.assertAlmostEqual(bot.compute_passive_limit_price(0.95, 0.98, 0.01) or 0.0, 0.96, places=9)
        self.assertIsNone(bot.compute_passive_limit_price(0.005, 0.010, 0.01))

        # 4) Steep book right below touch (> 45 bps taker drag on 0.002 spread) -> falls back to passive limit at best_bid.
        # near_bid_usd = 200*0.978 + 1800*0.973 = 1947.0 -> capped_buy = 681.45 (~696 shares).
        # Taker drag vs 0.980 is ~57 bps (> 45 bps); maker drag vs 0.978 is ~37 bps (<= max_drag).
        steep_q = bot.BookQuote(
            0.978,
            0.980,
            bids=((0.978, 200.0), (0.973, 1800.0)),
            asks=((0.980, 8000.0),),
            near_bid_usd=200.0 * 0.978 + 1800.0 * 0.973,
            near_ask_usd=7_840.0,
        )
        fb_plan, fb_reason = bot.evaluate_carry_order_plan(
            symbol="STEEP_NO.POLYMARKET",
            equity=50_000.0,
            quote=steep_q,
            ends_at=now + 6.0 * 3600.0,
            price_increment=0.001,
            qty_increment=0.01,
            now=now,
        )
        self.assertIsNotNone(fb_plan, msg=f"unexpected skip: {fb_reason}")
        assert fb_plan is not None
        self.assertEqual(fb_plan.order_type, "limit")
        # 2-tick spread (0.978/0.980, inc=0.001) posts passively inside at 0.979 (strictly < ask 0.980).
        self.assertEqual(fb_plan.limit_price, "0.979")
        # 1-tick spread (0.978/0.979, inc=0.001) stays passive at best_bid=0.978.
        self.assertAlmostEqual(bot.compute_passive_limit_price(0.978, 0.979, 0.001) or 0.0, 0.978, places=9)

        # 5) net_yield(limit_price) < 25 bps gate blocks passive limit buy.
        lowy_q = bot.BookQuote(
            0.996,
            0.999,
            bids=((0.996, 8000.0),),
            asks=((0.999, 8000.0),),
            near_bid_usd=7_968.0,
            near_ask_usd=7_992.0,
        )
        self.assertIsNone(bot.evaluate_carry_order_plan(
            symbol="LOWY_NO.POLYMARKET",
            equity=10_000.0,
            quote=lowy_q,
            ends_at=now + 6.0 * 3600.0,
            price_increment=0.001,
            now=now,
        )[0])
        # Specifically test limit_yield_ when best_ask passes (+35 bps at 0.996) -> wait: 0.997 is ~28.6 bps,
        # 0.9975 is below 25 bps, and 0.998 fails; build a spread where limit_px fails via inc alignment.
        limit_fail_q = bot.BookQuote(
            0.996,
            0.997,
            bids=((0.996, 8000.0),),
            asks=((0.997, 8000.0),),
            near_bid_usd=7_968.0,
            near_ask_usd=7_976.0,
        )
        self.assertAlmostEqual(bot.compute_carry_net_yield(0.997), (0.003 / 0.997) - 0.05 * 0.003, places=6)
        lf_plan, _ = bot.evaluate_carry_order_plan(
            symbol="HIGH_ASK_NO.POLYMARKET",
            equity=10_000.0,
            quote=limit_fail_q,
            ends_at=now + 6.0 * 3600.0,
            price_increment=0.001,
            now=now,
        )
        self.assertIsNotNone(lf_plan)

        # 6) Emergency stop is ALWAYS type="market".
        stop_plan, stop_reason = bot.evaluate_carry_order_plan(
            symbol="STOP_NO.POLYMARKET",
            equity=10_000.0,
            quote=bot.BookQuote(0.85, 0.87, bids=((0.85, 5000.0),)),
            position=bot.PositionInfo(qty=500.0, qty_text="500", avg_entry_price=0.97),
            ends_at=now + 6.0 * 3600.0,
            now=now,
        )
        self.assertIsNotNone(stop_plan)
        assert stop_plan is not None
        self.assertEqual(stop_reason, "carry_emergency_stop")
        self.assertEqual(stop_plan.order_type, "market")
        self.assertEqual(stop_plan.side, "sell")

    def test_open_order_dedup_and_notional_reservation(self) -> None:
        now = bot.CARRY_MAX_END_TS - 24.0 * 3600.0
        ends_at = now + 12.0 * 3600.0
        state = bot.BotState(
            base_url="https://api.predicted.gg",
            api_key="k",
            commit8="deadbeef",
            symbols=["DUP_NO.POLYMARKET", "NEW_NO.POLYMARKET"],
            picks=["DUP_NO.POLYMARKET", "NEW_NO.POLYMARKET"],
            carry_symbols={"DUP_NO.POLYMARKET", "NEW_NO.POLYMARKET"},
            ends_at_by_symbol={"DUP_NO.POLYMARKET": ends_at, "NEW_NO.POLYMARKET": ends_at},
            instrument_meta={
                "DUP_NO.POLYMARKET": {"event_id": "evt_shared", "price_increment": 0.001, "qty_increment": 0.01, "min_qty": 5.0},
                "NEW_NO.POLYMARKET": {"event_id": "evt_shared", "price_increment": 0.001, "qty_increment": 0.01, "min_qty": 5.0},
            },
        )
        # Open partially-filled buy reserves (2000 - 100) * 0.977 = $1,856.30 of evt_shared's $1,900 cap on $10k.
        open_orders_doc = {
            "items": [
                {
                    "id": "ord_dup",
                    "client_order_id": "mf1.deadbeef.50",
                    "symbol": "DUP_NO.POLYMARKET",
                    "side": "buy",
                    "type": "limit",
                    "status": "partially_filled",
                    "qty": "2000",
                    "filled_qty": "100",
                    "limit_price": "0.977",
                    "event_id": "evt_shared",
                    "created_at": now - 30.0,
                }
            ]
        }
        q = bot.BookQuote(
            0.976,
            0.980,
            bids=((0.976, 8000.0),),
            asks=((0.980, 8000.0),),
            near_bid_usd=7_808.0,
            near_ask_usd=7_840.0,
        )
        books = {"DUP_NO.POLYMARKET": q, "NEW_NO.POLYMARKET": q}
        posted: list[dict[str, object]] = []

        def fake_api(base: str, key: str, path: str, payload: object = None, *, method: str | None = None) -> dict[str, object]:
            if path == "/v1/account":
                return {"equity": "10000", "cash": "10000", "buying_power": "25000"}
            if path == "/v1/positions":
                return {"items": []}
            if path.startswith("/v1/orders?status=open&limit=500") and payload is None:
                return open_orders_doc
            if path == "/v1/orders" and isinstance(payload, dict):
                posted.append(payload)
                return {"order": {"id": "new_1", "status": "accepted"}, "receipt": {"order_id": "new_1"}}
            raise AssertionError(f"unexpected {method} {path}")

        with patch.object(bot, "api_json", side_effect=fake_api), patch.object(
            bot, "fetch_public_books", return_value=books
        ), patch.object(bot.time, "time", return_value=now):
            bot.run_step(state)
        # DUP_NO skipped due to open buy, NEW_NO receives only ~$43.70 remaining event cap (not $460!).
        self.assertEqual(len(posted), 1)
        self.assertEqual(posted[0]["symbol"], "NEW_NO.POLYMARKET")
        self.assertEqual(posted[0]["type"], "limit")
        notional = float(posted[0]["qty"]) * float(posted[0]["limit_price"])
        self.assertLessEqual(notional, 44.0)
        self.assertGreaterEqual(notional, 25.0)

        # Verify notional-fallback reservation helper too.
        notional_ord = bot.OpenOrder(
            order_id="n1",
            client_order_id="mf1.deadbeef.7",
            symbol="NEW_NO.POLYMARKET",
            side="buy",
            order_type="limit",
            status="open",
            qty=None,
            filled_qty=0.0,
            limit_price=None,
            notional=321.5,
        )
        self.assertAlmostEqual(bot.open_order_remaining_notional(notional_ord), 321.5, places=6)

    def test_fetch_open_orders_status_filter_and_bounded_pagination(self) -> None:
        state = bot.BotState(base_url="https://api.predicted.gg", api_key="k", commit8="deadbeef", symbols=[])
        seen_paths: list[str] = []

        def fake_api(base: str, key: str, path: str, payload: object = None, *, method: str | None = None) -> dict[str, object]:
            seen_paths.append(path)
            if "cursor=" not in path:
                return {
                    "items": [{"id": "o1", "symbol": "A_NO.POLYMARKET", "side": "buy", "type": "limit", "status": "open", "qty": "10", "limit_price": "0.95"}],
                    "has_more": True,
                    "next_cursor": "cur_2",
                }
            return {
                "items": [{"id": "o2", "symbol": "B_NO.POLYMARKET", "side": "buy", "type": "limit", "status": "open", "qty": "20", "limit_price": "0.96"}],
                "has_more": True,
                "next_cursor": "cur_2",  # duplicate cursor must stop pagination cleanly
            }

        with patch.object(bot, "api_json", side_effect=fake_api):
            orders = bot.fetch_open_orders(state, max_pages=5)
        self.assertEqual(seen_paths, ["/v1/orders?status=open&limit=500", "/v1/orders?status=open&limit=500&cursor=cur_2"])
        self.assertEqual([o.order_id for o in orders], ["o1", "o2"])

    def test_order_fields_epochs_qty_zero_and_pending_cancel(self) -> None:
        now = 1_798_600_000.0
        doc = {
            "items": [
                {
                    "id": "ord_acc",
                    "symbol": "A_NO.POLYMARKET",
                    "side": "buy",
                    "type": "limit",
                    "status": "pending_cancel",
                    "cancel_requested": True,
                    "qty": "0",
                    "notional": "450.0",
                    "limit_price": "0.97",
                    "accepted_at": int((now - 500) * 1e9),  # ns epoch
                    "updated_at": int(now * 1e9),
                },
                {
                    "id": "ord_us",
                    "symbol": "B_NO.POLYMARKET",
                    "side": "buy",
                    "type": "limit",
                    "status": "cancelling",
                    "qty": "100",
                    "limit_price": "0.97",
                    "accepted_at": int((now - 400) * 1e6),  # us epoch
                },
                {
                    "id": "ord_ms",
                    "symbol": "C_NO.POLYMARKET",
                    "side": "buy",
                    "type": "limit",
                    "status": "open",
                    "qty": "100",
                    "limit_price": "0.97",
                    "accepted_at": int((now - 2800) * 1e3),  # ms epoch (> 2700s stale limit TTL)
                },
            ]
        }
        parsed = bot.parse_open_orders(doc)
        self.assertEqual([o.order_id for o in parsed], ["ord_acc", "ord_us", "ord_ms"])
        self.assertTrue(parsed[0].cancel_requested)
        self.assertAlmostEqual(parsed[0].created_at, now - 500, delta=0.01)
        self.assertAlmostEqual(parsed[1].created_at, now - 400, delta=0.01)
        self.assertAlmostEqual(parsed[2].created_at, now - 2800, delta=0.01)
        # qty="0" becomes None so notional fallback ($450) is reserved instead of $0.
        self.assertIsNone(parsed[0].qty)
        self.assertAlmostEqual(bot.open_order_remaining_notional(parsed[0]), 450.0, places=6)

        state = bot.BotState(base_url="https://api.predicted.gg", api_key="k", commit8="deadbeef", symbols=[])
        deleted: list[str] = []

        def fake_del(base: str, key: str, path: str, payload: object = None, *, method: str | None = None) -> dict[str, object]:
            deleted.append(f"{method} {path}")
            return {"ok": True}

        with patch.object(bot, "api_json", side_effect=fake_del):
            active, cancelled, c_syms = bot.cancel_stale_open_orders(state, parsed, {}, now=now)
        # Only ord_ms triggers DELETE; pending_cancel / cancelling stay active without duplicate DELETE.
        self.assertEqual(deleted, ["DELETE /v1/orders/ord_ms"])
        self.assertEqual(cancelled, 1)
        self.assertEqual(c_syms, {"C_NO.POLYMARKET"})
        self.assertEqual([o.order_id for o in active], ["ord_acc", "ord_us"])

    def test_cancelled_symbol_no_same_cycle_replace_and_pre_sell_cancel(self) -> None:
        now = bot.CARRY_MAX_END_TS - 24.0 * 3600.0
        ends_at = now + 12.0 * 3600.0
        state = bot.BotState(
            base_url="https://api.predicted.gg",
            api_key="k",
            commit8="deadbeef",
            symbols=["STALE_NO.POLYMARKET", "STOP_NO.POLYMARKET"],
            picks=["STALE_NO.POLYMARKET", "STOP_NO.POLYMARKET"],
            carry_symbols={"STALE_NO.POLYMARKET", "STOP_NO.POLYMARKET"},
            ends_at_by_symbol={"STALE_NO.POLYMARKET": ends_at, "STOP_NO.POLYMARKET": ends_at},
            instrument_meta={
                "STALE_NO.POLYMARKET": {"event_id": "e1", "price_increment": 0.001, "qty_increment": 0.01, "min_qty": 5.0},
                "STOP_NO.POLYMARKET": {"event_id": "e2", "price_increment": 0.001, "qty_increment": 0.01, "min_qty": 5.0},
            },
        )
        events: list[str] = []

        def fake_api(base: str, key: str, path: str, payload: object = None, *, method: str | None = None) -> dict[str, object]:
            if path == "/v1/account":
                return {"equity": "10000", "cash": "10000"}
            if path == "/v1/positions":
                return {"items": [{"symbol": "STOP_NO.POLYMARKET", "qty": "100", "avg_cost": "0.97"}]}
            if path.startswith("/v1/orders?status=open"):
                return {
                    "items": [
                        {
                            "id": "ord_stale",
                            "client_order_id": "mf1.deadbeef.1",
                            "symbol": "STALE_NO.POLYMARKET",
                            "side": "buy",
                            "type": "limit",
                            "status": "open",
                            "qty": "50",
                            "limit_price": "0.977",
                            "accepted_at": now - 2750.0,
                        },
                        {
                            "id": "ord_rest_stop",
                            "client_order_id": "mf1.deadbeef.2",
                            "symbol": "STOP_NO.POLYMARKET",
                            "side": "buy",
                            "type": "limit",
                            "status": "open",
                            "qty": "50",
                            "limit_price": "0.850",
                            "accepted_at": now - 20.0,
                        },
                        {
                            "id": "ord_bind_stop",
                            "client_order_id": "mf1:cccccccccccccccccccccccccccccccccccccccc",
                            "symbol": "STOP_NO.POLYMARKET",
                            "side": "buy",
                            "type": "limit",
                            "status": "open",
                            "qty": "0.01",
                            "limit_price": "0.01",
                            "accepted_at": now - 99_999.0,
                        },
                    ]
                }
            if method == "DELETE":
                events.append(f"DELETE {path}")
                return {"ok": True}
            if path == "/v1/orders" and isinstance(payload, dict):
                events.append(f"POST {payload['side']} {payload['type']} {payload['symbol']}")
                return {"order": {"id": "o_new", "status": "accepted"}, "receipt": {"order_id": "o_new"}}
            raise AssertionError(f"unexpected {method} {path}")

        books = {
            "STALE_NO.POLYMARKET": bot.BookQuote(0.976, 0.980, bids=((0.976, 8000.0),), asks=((0.980, 8000.0),), near_bid_usd=7808.0, near_ask_usd=7840.0),
            "STOP_NO.POLYMARKET": bot.BookQuote(0.850, 0.860, bids=((0.850, 8000.0),), asks=((0.860, 8000.0),), near_bid_usd=6800.0, near_ask_usd=6880.0),
        }
        with patch.object(bot, "api_json", side_effect=fake_api), patch.object(
            bot, "fetch_public_books", return_value=books
        ), patch.object(bot.time, "time", return_value=now):
            bot.run_step(state)

        # STALE_NO cancelled and NOT replaced in same cycle; STOP_NO cancels ord_rest_stop (never ord_bind_stop) before selling market.
        self.assertEqual(
            events,
            [
                "DELETE /v1/orders/ord_stale",
                "DELETE /v1/orders/ord_rest_stop",
                "POST sell market STOP_NO.POLYMARKET",
            ],
        )

    def test_volume_cap_422_one_shot_downsize_and_cooldown(self) -> None:
        now = bot.CARRY_MAX_END_TS - 24.0 * 3600.0
        ends_at = now + 12.0 * 3600.0
        err_msg = 'HTTP 422 /v1/orders: {"error":"rejected","details":{"reason":"volume_cap","max_qty":"200.00"}}'
        self.assertAlmostEqual(bot.parse_volume_cap_max_qty(err_msg) or 0.0, 200.0, places=6)

        state = bot.BotState(
            base_url="https://api.predicted.gg",
            api_key="k",
            commit8="deadbeef",
            symbols=["CAP_NO.POLYMARKET"],
            picks=["CAP_NO.POLYMARKET"],
            carry_symbols={"CAP_NO.POLYMARKET"},
            ends_at_by_symbol={"CAP_NO.POLYMARKET": ends_at},
            instrument_meta={"CAP_NO.POLYMARKET": {"event_id": "e1", "price_increment": 0.001, "qty_increment": 0.01, "min_qty": 5.0}},
            seq=10,
        )
        posted: list[dict[str, object]] = []

        def fake_api_retry_ok(base: str, key: str, path: str, payload: object = None, *, method: str | None = None) -> dict[str, object]:
            if path == "/v1/account":
                return {"equity": "10000", "cash": "10000"}
            if path == "/v1/positions":
                return {"items": []}
            if path.startswith("/v1/orders?status=open"):
                return {"items": []}
            if path == "/v1/orders" and isinstance(payload, dict):
                posted.append(payload)
                if len(posted) == 1:
                    raise RuntimeError(err_msg)
                return {"order": {"id": "o_ok", "status": "accepted"}, "receipt": {"order_id": "o_ok"}}
            raise AssertionError(f"unexpected {method} {path}")

        books = {
            "CAP_NO.POLYMARKET": bot.BookQuote(0.976, 0.980, bids=((0.976, 8000.0),), asks=((0.980, 8000.0),), near_bid_usd=7808.0, near_ask_usd=7840.0),
        }
        with patch.object(bot, "api_json", side_effect=fake_api_retry_ok), patch.object(
            bot, "fetch_public_books", return_value=books
        ), patch.object(bot.time, "time", return_value=now):
            bot.run_step(state)
        self.assertEqual(len(posted), 2)
        self.assertNotEqual(posted[0]["client_order_id"], posted[1]["client_order_id"])
        self.assertEqual(posted[1]["qty"], "190")  # 0.95 * 200.00

        # Non-volume_cap 422 sets last_trade_at so cooldown blocks hammering every 30s.
        state2 = bot.BotState(
            base_url="https://api.predicted.gg",
            api_key="k",
            commit8="deadbeef",
            symbols=["REF_NO.POLYMARKET"],
            picks=["REF_NO.POLYMARKET"],
            carry_symbols={"REF_NO.POLYMARKET"},
            ends_at_by_symbol={"REF_NO.POLYMARKET": ends_at},
            instrument_meta={"REF_NO.POLYMARKET": {"event_id": "e1", "price_increment": 0.001, "qty_increment": 0.01, "min_qty": 5.0}},
            seq=20,
        )

        def fake_api_422(base: str, key: str, path: str, payload: object = None, *, method: str | None = None) -> dict[str, object]:
            if path == "/v1/account":
                return {"equity": "10000", "cash": "10000"}
            if path == "/v1/positions":
                return {"items": []}
            if path.startswith("/v1/orders?status=open"):
                return {"items": []}
            raise RuntimeError('HTTP 422 /v1/orders: {"error":"rejected","details":{"reason":"other"}}')

        books2 = {"REF_NO.POLYMARKET": books["CAP_NO.POLYMARKET"]}
        with patch.object(bot, "api_json", side_effect=fake_api_422), patch.object(
            bot, "fetch_public_books", return_value=books2
        ), patch.object(bot.time, "time", return_value=now):
            bot.run_step(state2)
        self.assertEqual(state2.last_trade_at.get("REF_NO.POLYMARKET"), now)

    def test_compute_passive_limit_price_exact_decimal(self) -> None:
        self.assertEqual(bot.compute_passive_limit_price(0.92, 0.94, 0.01), 0.93)
        self.assertEqual(bot.compute_passive_limit_price(0.936, 0.938, 0.001), 0.937)
        self.assertEqual(bot.compute_passive_limit_price(0.95, 0.96, 0.01), 0.95)
        self.assertEqual(bot.compute_passive_limit_price(0.92, 0.94, 0.01, passive_at_bid=True), 0.92)
        self.assertEqual(bot.compute_passive_limit_price(0.976, 0.980, 0.001, passive_at_bid=True), 0.976)
        self.assertEqual(bot.compute_passive_limit_price(0.976, 0.980, 0.01, passive_at_bid=True), 0.97)
        self.assertIsNone(bot.compute_passive_limit_price(0.005, 0.020, 0.01, passive_at_bid=True))

    def test_mr_new_entries_disabled_by_default_blocks_all_mr_buys(self) -> None:
        # Even with $101,235 cash and 0 carry contracts, Engine 2 places ZERO new buys.
        equity = 101_235.0
        deep_dip = [0.60, 0.602, 0.598, 0.601, 0.599, 0.60, 0.601, 0.599, 0.60, 0.601, 0.60, 0.51]
        mr_q = bot.BookQuote(
            0.505,
            0.515,
            bids=((0.505, 10_000.0),),
            asks=((0.515, 10_000.0),),
            touch_ask_usd=5_150.0,
            near_bid_usd=5_050.0,
        )
        self.assertFalse(bot.ENABLE_MR_NEW_ENTRIES)
        self.assertIsNone(
            bot.compute_order_plan(
                symbol="MR_LONG_YES.POLYMARKET",
                closes=deep_dip,
                equity=equity,
                available_cash=equity,
                total_exposure=0.0,
                quote=mr_q,
                now=1_000_000.0,
            )
        )
        # Existing MR position stop-loss / exit safety remains active.
        stop_plan = bot.compute_order_plan(
            symbol="MR_LONG_YES.POLYMARKET",
            closes=[0.55, 0.40],
            equity=equity,
            position=bot.PositionInfo(qty=500.0, qty_text="500", avg_entry_price=0.55),
            quote=bot.BookQuote(0.40, 0.41),
            now=1_000_000.0,
        )
        self.assertIsNotNone(stop_plan)
        assert stop_plan is not None
        self.assertEqual(stop_plan.side, "sell")

        # Full run_step with $101,235 cash and 0 carry contracts submits ZERO orders.
        state = bot.BotState(
            base_url="https://api.predicted.gg",
            api_key="k",
            commit8="deadbeef",
            symbols=["MR_LONG_YES.POLYMARKET"],
            picks=["MR_LONG_YES.POLYMARKET"],
            tokens={"MR_LONG_YES.POLYMARKET": "tok_mr"},
        )
        state.history["MR_LONG_YES.POLYMARKET"] = bot.deque(deep_dip[:-1], maxlen=bot.HISTORY_MAXLEN)
        state.priced_at["MR_LONG_YES.POLYMARKET"] = 1_000_000.0
        posted: list[dict[str, object]] = []

        def fake_api(base: str, key: str, path: str, payload: object = None, *, method: str | None = None) -> dict[str, object]:
            if path == "/v1/account":
                return {"equity": str(equity), "cash": str(equity)}
            if path == "/v1/positions":
                return {"items": []}
            if path.startswith("/v1/orders?status=open"):
                return {"items": []}
            if path == "/v1/orders" and isinstance(payload, dict):
                posted.append(payload)
                return {"order": {"id": "unexpected", "status": "accepted"}, "receipt": {"order_id": "unexpected"}}
            raise AssertionError(f"unexpected {method} {path}")

        with patch.object(bot, "api_json", side_effect=fake_api), patch.object(
            bot, "fetch_public_books", return_value={"MR_LONG_YES.POLYMARKET": mr_q}
        ), patch.object(bot.time, "time", return_value=1_000_010.0):
            bot.run_step(state)
        self.assertEqual(posted, [])

    def test_high_exposure_passive_only_at_best_bid_intra_cycle(self) -> None:
        now = bot.CARRY_MAX_END_TS - 24.0 * 3600.0
        ends_at = now + 12.0 * 3600.0
        equity = 100_000.0
        tight_q = bot.BookQuote(
            0.978,
            0.980,
            bids=((0.978, 10_000.0), (0.977, 10_000.0)),
            asks=((0.980, 10_000.0),),
            near_bid_usd=19_550.0,
            near_ask_usd=9_800.0,
        )
        # Missing quote above 0.94 skips safely (never emits market order).
        no_q_plan, no_q_reason = bot.evaluate_carry_order_plan(
            symbol="NOQ_NO.POLYMARKET",
            equity=equity,
            quote=None,
            price=0.979,
            ends_at=ends_at,
            available_cash=5_000.0,
            total_exposure=94_500.0,
            now=now,
        )
        self.assertIsNone(no_q_plan)
        self.assertEqual(no_q_reason, "passive_only_no_bid")

        # Crossed/invalid book above 0.94 skips safely.
        crossed_plan, crossed_reason = bot.evaluate_carry_order_plan(
            symbol="X_NO.POLYMARKET",
            equity=equity,
            quote=bot.BookQuote(0.981, 0.980),
            ends_at=ends_at,
            available_cash=5_000.0,
            total_exposure=94_500.0,
            now=now,
        )
        self.assertIsNone(crossed_plan)
        self.assertEqual(crossed_reason, "invalid_quote")

        # Intra-cycle cumulative exposure: starts at 91.0% (market allowed for order 1: +4.6% -> 95.6%),
        # so order 2 in the SAME cycle crosses >= 94% and MUST post passive limit strictly at best_bid=0.978.
        state = bot.BotState(
            base_url="https://api.predicted.gg",
            api_key="k",
            commit8="deadbeef",
            symbols=["FIRST_NO.POLYMARKET", "SECOND_NO.POLYMARKET"],
            picks=["FIRST_NO.POLYMARKET", "SECOND_NO.POLYMARKET"],
            carry_symbols={"FIRST_NO.POLYMARKET", "SECOND_NO.POLYMARKET"},
            ends_at_by_symbol={"FIRST_NO.POLYMARKET": ends_at, "SECOND_NO.POLYMARKET": ends_at},
            instrument_meta={
                "FIRST_NO.POLYMARKET": {"event_id": "e1", "price_increment": 0.001, "qty_increment": 0.01, "min_qty": 5.0},
                "SECOND_NO.POLYMARKET": {"event_id": "e2", "price_increment": 0.001, "qty_increment": 0.01, "min_qty": 5.0},
            },
        )
        posted: list[dict[str, object]] = []

        def fake_api(base: str, key: str, path: str, payload: object = None, *, method: str | None = None) -> dict[str, object]:
            if path == "/v1/account":
                return {"equity": str(equity), "cash": "9000"}
            if path == "/v1/positions":
                return {"items": [{"symbol": "HELD_NO.POLYMARKET", "qty": "92857", "avg_cost": "0.97", "mark_price": "0.98"}]}
            if path.startswith("/v1/orders?status=open"):
                return {"items": []}
            if path == "/v1/orders" and isinstance(payload, dict):
                posted.append(payload)
                return {"order": {"id": f"o_{len(posted)}", "status": "accepted"}, "receipt": {"order_id": f"o_{len(posted)}"}}
            raise AssertionError(f"unexpected {method} {path}")

        books = {"FIRST_NO.POLYMARKET": tight_q, "SECOND_NO.POLYMARKET": tight_q}
        with patch.object(bot, "api_json", side_effect=fake_api), patch.object(
            bot, "fetch_public_books", return_value=books
        ), patch.object(bot.time, "time", return_value=now):
            bot.run_step(state)

        self.assertEqual(len(posted), 2)
        # First order at 91.0% exposure (< 94%) can cross tight 0.002 spread via market.
        self.assertEqual(posted[0]["symbol"], "FIRST_NO.POLYMARKET")
        self.assertEqual(posted[0]["type"], "market")
        # Second order sees cumulative exposure 95.6% (>= 94%) -> strictly passive limit at best_bid=0.978 (< ask 0.980).
        self.assertEqual(posted[1]["symbol"], "SECOND_NO.POLYMARKET")
        self.assertEqual(posted[1]["type"], "limit")
        self.assertEqual(posted[1]["limit_price"], "0.978")
        self.assertLess(float(posted[1]["limit_price"]), 0.980)
        self.assertNotIn("notional", posted[1])

    def test_sighup_handler_installs_cleanly(self) -> None:
        if hasattr(bot.signal, "SIGHUP"):
            with patch.object(bot.signal, "signal") as mock_sig:
                bot.install_signal_handlers()
            mock_sig.assert_called_once_with(bot.signal.SIGHUP, bot.signal.SIG_IGN)

    def test_close_only_422_persists_and_skips_next_cycle_while_keeping_exits(self) -> None:
        sym = "WILL_BITCOIN_REACH_55K_IN_DECEMBER_2026_NO.POLYMARKET"
        err_msg = (
            'HTTP 422 /v1/orders: {"code":"order_refused",'
            '"details":{"pending":"0","position":"905.33","reason":"close_only"},'
            '"message":"off the venue\'s list"}'
        )
        self.assertTrue(bot.is_close_only_error(err_msg))
        self.assertTrue(bot.is_close_only_error('HTTP 422 /v1/orders: {"reason":"close-only"}'))
        self.assertFalse(bot.is_close_only_error('HTTP 422 /v1/orders: {"details":{"reason":"volume_cap"}}'))
        self.assertFalse(bot.is_close_only_error("HTTP 500 /v1/orders: close_only"))

        now = bot.CARRY_MAX_END_TS - 24.0 * 3600.0
        ends_at = now + 12.0 * 3600.0
        q_ok = bot.BookQuote(
            0.976,
            0.980,
            bids=((0.976, 8000.0),),
            asks=((0.980, 8000.0),),
            near_bid_usd=7_808.0,
            near_ask_usd=7_840.0,
        )
        with tempfile.TemporaryDirectory() as tmp:
            state_path = Path(tmp) / "bot_state.json"
            state = bot.BotState(
                base_url="https://api.predicted.gg",
                api_key="k",
                commit8="deadbeef",
                symbols=[sym],
                picks=[sym],
                carry_symbols={sym},
                ends_at_by_symbol={sym: ends_at},
                instrument_meta={sym: {"event_id": "evt_btc", "price_increment": 0.001, "qty_increment": 0.01, "min_qty": 5.0}},
                state_file=state_path,
                seq=100,
            )
            calls: list[str] = []

            def fake_api_refuse(base: str, key: str, path: str, payload: object = None, *, method: str | None = None) -> dict[str, object]:
                if path == "/v1/account":
                    return {"equity": "100000", "cash": "10000"}
                if path == "/v1/positions":
                    return {"items": [{"symbol": sym, "qty": "905.33", "avg_cost": "0.97", "mark_price": "0.978"}]}
                if path.startswith("/v1/orders?status=open"):
                    return {"items": []}
                if path == "/v1/orders" and isinstance(payload, dict):
                    calls.append(f"{payload['side']} {payload['type']}")
                    raise RuntimeError(err_msg)
                raise AssertionError(f"unexpected {method} {path}")

            with patch.object(bot, "api_json", side_effect=fake_api_refuse), patch.object(
                bot, "fetch_public_books", return_value={sym: q_ok}
            ), patch.object(bot.time, "time", return_value=now):
                bot.run_step(state)

            self.assertEqual(calls, ["buy limit"])
            self.assertIn(sym, state.close_only_symbols)
            # Persists cleanly across restart.
            loaded = bot.load_bot_state(state_path)
            self.assertIn(sym, loaded["close_only_symbols"])

            restarted = bot.BotState(
                base_url="https://api.predicted.gg",
                api_key="k",
                commit8="deadbeef",
                symbols=[sym],
                picks=[sym],
                carry_symbols={sym},
                ends_at_by_symbol={sym: ends_at},
                instrument_meta={sym: {"event_id": "evt_btc", "price_increment": 0.001, "qty_increment": 0.01, "min_qty": 5.0}},
                state_file=state_path,
                close_only_symbols=set(loaded["close_only_symbols"]),
                seq=200,
            )
            calls_next: list[str] = []

            def fake_api_next(base: str, key: str, path: str, payload: object = None, *, method: str | None = None) -> dict[str, object]:
                if path == "/v1/account":
                    return {"equity": "100000", "cash": "10000"}
                if path == "/v1/positions":
                    return {"items": [{"symbol": sym, "qty": "905.33", "avg_cost": "0.97", "mark_price": "0.978"}]}
                if path.startswith("/v1/orders?status=open"):
                    return {"items": []}
                if path == "/v1/orders" and isinstance(payload, dict):
                    calls_next.append(f"{payload['side']} {payload['type']}")
                    return {"order": {"id": "o_stop", "status": "accepted"}, "receipt": {"order_id": "o_stop"}}
                raise AssertionError(f"unexpected {method} {path}")

            # Past cooldown: buy is STILL skipped permanently for this symbol.
            with patch.object(bot, "api_json", side_effect=fake_api_next), patch.object(
                bot, "fetch_public_books", return_value={sym: q_ok}
            ), patch.object(bot.time, "time", return_value=now + 3600.0):
                bot.run_step(restarted)
            self.assertEqual(calls_next, [])

            # Emergency stop sell MUST still execute on a close_only symbol!
            crash_q = bot.BookQuote(0.85, 0.86, bids=((0.85, 8000.0),))
            with patch.object(bot, "api_json", side_effect=fake_api_next), patch.object(
                bot, "fetch_public_books", return_value={sym: crash_q}
            ), patch.object(bot.time, "time", return_value=now + 3700.0):
                bot.run_step(restarted)
            self.assertEqual(calls_next, ["sell market"])

    def test_passive_best_bid_ttl_2700s_and_no_duplicate_at_best_bid(self) -> None:
        self.assertEqual(bot.STALE_LIMIT_MAX_AGE_SEC, 2700.0)
        now = bot.CARRY_MAX_END_TS - 24.0 * 3600.0
        ends_at = now + 12.0 * 3600.0
        sym = "QUEUE_NO.POLYMARKET"
        q = bot.BookQuote(
            0.976,
            0.980,
            bids=((0.976, 8000.0),),
            asks=((0.980, 8000.0),),
            near_bid_usd=7_808.0,
            near_ask_usd=7_840.0,
        )
        # Resting at best_bid=0.976 for 260s -> MUST stay resting (preserve FIFO queue) and NOT duplicate.
        state = bot.BotState(
            base_url="https://api.predicted.gg",
            api_key="k",
            commit8="deadbeef",
            symbols=[sym],
            picks=[sym],
            carry_symbols={sym},
            ends_at_by_symbol={sym: ends_at},
            instrument_meta={sym: {"event_id": "evt_q", "price_increment": 0.001, "qty_increment": 0.01, "min_qty": 5.0}},
        )
        events: list[str] = []

        def fake_api_260(base: str, key: str, path: str, payload: object = None, *, method: str | None = None) -> dict[str, object]:
            if path == "/v1/account":
                return {"equity": "100000", "cash": "10000"}
            if path == "/v1/positions":
                return {"items": []}
            if path.startswith("/v1/orders?status=open"):
                return {
                    "items": [
                        {
                            "id": "ord_queue",
                            "client_order_id": "mf1.deadbeef.77",
                            "symbol": sym,
                            "side": "buy",
                            "type": "limit",
                            "status": "open",
                            "qty": "500",
                            "limit_price": "0.976",
                            "accepted_at": now - 260.0,
                        }
                    ]
                }
            events.append(f"{method or 'POST'} {path}")
            return {"ok": True}

        with patch.object(bot, "api_json", side_effect=fake_api_260), patch.object(
            bot, "fetch_public_books", return_value={sym: q}
        ), patch.object(bot.time, "time", return_value=now):
            bot.run_step(state)
        self.assertEqual(events, [])

        # Past 2700s -> cancelled cleanly.
        ord_2701 = bot.OpenOrder(
            order_id="ord_queue",
            client_order_id="mf1.deadbeef.77",
            symbol=sym,
            side="buy",
            order_type="limit",
            status="open",
            qty=500.0,
            limit_price=0.976,
            created_at=now - 2701.0,
        )
        self.assertIsNone(bot.stale_limit_reason(bot.OpenOrder(**{**ord_2701.__dict__, "created_at": now - 260.0}), q, now=now))
        self.assertEqual(bot.stale_limit_reason(ord_2701, q, now=now), "age_2701s")
        # Drift > 0.015 still cancels immediately regardless of age.
        drift_q = bot.BookQuote(0.992, 0.995)
        self.assertEqual(
            bot.stale_limit_reason(bot.OpenOrder(**{**ord_2701.__dict__, "created_at": now - 30.0}), drift_q, now=now),
            "drift_0.0160",
        )


if __name__ == "__main__":
    unittest.main()
