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
        self.assertEqual(doc["tagged_share"], 1.0)
        self.assertLess(doc["max_pos_frac_cap"], 0.10)
        self.assertGreater(doc["sample_mppm_gamma10_smooth"], doc["sample_mppm_gamma10_noisy"])
        for order in doc["planned_orders"]:
            self.assertEqual(order["asset_class"], "prediction")
            self.assertRegex(order["client_order_id"], re.compile(r"^mf1\.[0-9a-f]{8}\.[1-9][0-9]*$"))


class TestSandboxEntrypoint(unittest.TestCase):
    def test_root_main_copies_predicted_json_deterministically(self) -> None:
        # Note: bot/main.py reads MAKEFUN_BOT_DIR (default /bot) and MAKEFUN_OUTPUT_DIR (default /output),
        # not MAKEFUN_INPUT_DIR.
        entrypoint = BOT_ROOT / "main.py"
        payload = b'{"handle":"demo-bot","order":{"id":"ord_1"},"receipt":{"signature":"sig"}}\n'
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
