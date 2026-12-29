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
        self.assertAlmostEqual(doc["parsed_avg_cost"], 0.978, places=6)
        self.assertEqual(doc["carry_picked_symbols"], ["ELECTION_WIN_NO.POLYMARKET"])
        self.assertEqual(doc["tagged_share"], 1.0)
        self.assertLess(doc["max_pos_frac_cap"], 0.10)
        self.assertGreater(doc["sample_mppm_gamma10_smooth"], doc["sample_mppm_gamma10_noisy"])
        self.assertGreaterEqual(len(doc["planned_orders"]), 2)
        self.assertTrue(any(o["symbol"].endswith("_NO.POLYMARKET") for o in doc["planned_orders"]))
        self.assertTrue(any(o["symbol"].endswith("_YES.POLYMARKET") for o in doc["planned_orders"]))
        for order in doc["planned_orders"]:
            self.assertEqual(order["asset_class"], "prediction")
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
        # Target fraction interpolates smoothly from 3.5%..8.5% over +25..+75 bps.
        self.assertEqual(bot.compute_carry_target_fraction(0.0024), 0.0)
        self.assertAlmostEqual(bot.compute_carry_target_fraction(0.0025), 0.035, places=9)
        self.assertAlmostEqual(bot.compute_carry_target_fraction(0.0075), 0.085, places=9)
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
        # Event exposure already at 12.9% of $10,000 leaves only $10 (< $25 carry min trade).
        plan, reason = bot.evaluate_carry_order_plan(
            symbol="STRIKE_B_NO.POLYMARKET",
            equity=10_000.0,
            quote=quote,
            ends_at=now + 6.0 * 3600.0,
            event_id="evt_rates",
            event_exposure=1_290.0,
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
            now=now,
        )
        self.assertIsNotNone(mini_plan, msg=f"unexpected skip: {mini_reason}")
        assert mini_plan is not None
        self.assertAlmostEqual(float(mini_plan.notional or "0"), 252.0, places=2)

    def test_seed_attempted_stops_repeated_http_410_spam(self) -> None:
        state = bot.BotState(
            base_url="https://api.predicted.gg",
            api_key="k",
            commit8="abcdef12",
            symbols=["MR_A_YES.POLYMARKET"],
            picks=["MR_A_YES.POLYMARKET"],
            tokens={"MR_A_YES.POLYMARKET": "tok_mr"},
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

    def test_extract_available_cash_buying_power_priority(self) -> None:
        self.assertEqual(bot.extract_available_cash({"buying_power": "0", "cash": "500"},), 0.0)
        self.assertEqual(bot.extract_available_cash({"buying_power": "-5.00", "cash": "500"}), 0.0)
        self.assertEqual(bot.extract_available_cash({"buying_power": "NaN", "cash": "500"}), 0.0)
        self.assertEqual(bot.extract_available_cash({"cash": "320.25"}), 320.25)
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


if __name__ == "__main__":
    unittest.main()
