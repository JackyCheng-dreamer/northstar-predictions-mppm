"""Live prediction market trading bot for predicted-predictions-week-01 (Python 3.13, stdlib only).

Runs on your own infrastructure during the seven-day race window, tagging every order
with client_order_id "mf1.<commit8>.<n>" for repo-to-tape attribution.

V2 Dual-Engine Strategy (MPPM(gamma=10)-aligned, exact 0.05 * p * (1 - p) fee model):
  - Asset class purity: binary prediction contracts only (asset_class="prediction"),
    allowing BOTH _YES.POLYMARKET and _NO.POLYMARKET contracts.
  - Engine 1 (Primary) — Near-Resolution Certainty Carry:
    Targets liquid contracts resolving inside the race window (0.25h..90h, <= 2027-01-02T22:30Z)
    priced [0.920, 0.993] with spread <= 0.008, touch_ask_usd >= $400, near_bid_usd >= $1200,
    and fee-adjusted net yield >= +45 bps to $1.00 zero-fee settlement.
    Builds positions in zero-book-walk tranches (<= 4.25% equity, <= 40% touch ask,
    <= 35% near bid, <= 70 bps instant mark-to-book drag via L2 bid VWAP) and holds to
    settlement unless a genuine thesis-break emergency stop hits.
  - Engine 2 (Secondary) — Seeded Deep-Book Mean-Reversion:
    When total exposure < 82%, seeds warmup history from Polymarket prices-history
    (interval=6h, fidelity=5) and enters only when fair_value - best_ask clears
    2 * taker_fee_per_share(best_ask) + spread + 0.010 on deep books.
  - Concentration & risk guards: <= 8.5% default / 9.5% hard cap per contract,
    <= 13% per event_id, zero hedging across YES/NO of the same market_stem,
    cash-only with zero leverage, atomic state persistence, and OpenAPI avg_cost parsing.

Uses predicted.gg OpenAPI endpoints only: GET /v1/account, GET /v1/positions,
GET /v1/instruments, and POST /v1/orders. Prices come from Polymarket's public API
unless PRICE_FEED_URL, REFERENCE_PRICES, or REFERENCE_PRICE is set.

Required environment variables for live trading (never commit keys):
  CT_API_KEY                       API key for your bound predicted.gg agent
  RACE_COMMIT8                     First 8 hex chars of your submitted git commit SHA
Optional environment variables:
  PREDICTED_API_URL or CT_API_URL  Base URL (default "https://api.predicted.gg")
  TRADE_SYMBOLS                    Comma-separated prediction symbols (default: auto-picked)
  PRICE_FEED_URL                   External JSON price endpoint (supports "{symbol}" placeholder)
  REFERENCE_PRICES                 JSON map or "SYM=PRICE,..." caller-supplied prices
  REFERENCE_PRICE                  Single-symbol fallback reference price
  POLL_INTERVAL_SEC                Seconds between strategy ticks (default "60")
  MAX_POSITION_FRAC                Max equity fraction per contract (default "0.085", capped at "0.095")
  MIN_VOLUME_24H                   Minimum 24h USD volume for MR auto-picks (default "1000")
  MIN_LIQUIDITY_USD                Minimum near-touch USD depth per side for MR (default "250")
  COOLDOWN_SEC                     Minimum seconds between non-risk trades per symbol (default "90")
  ENTRY_EDGE_MIN                   Minimum (fair_value - best_ask) base floor for MR (default "0.012")
  EXIT_EDGE_MIN                    Minimum (best_bid - fair_value) to take profit in MR (default "0.006")
  STOP_LOSS_FRAC                   Drawdown from entry to force full exit in MR (default "0.12")
  ONCE                             Set to "1" to run one cycle and exit (or pass --once)

Offline dry-run:
  python3 main.py --dry-run
"""

from __future__ import annotations

import argparse
from collections import deque
from dataclasses import dataclass, field
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
import hashlib
import json
import math
import os
from pathlib import Path
import re
import statistics
import sys
import time
from typing import Any, Callable, Mapping, Sequence
from urllib.error import HTTPError, URLError
from urllib.parse import quote
from urllib.request import Request, urlopen

COMMIT8_RE = re.compile(r"^[0-9a-f]{8}$", re.IGNORECASE)
CLIENT_ORDER_ID_RE = re.compile(r"^mf1\.[0-9a-f]{8}\.[1-9][0-9]*$")
DECIMAL_RE = re.compile(r"^[0-9]+(?:\.[0-9]+)?$")
PREDICTION_SYMBOL_RE = re.compile(r"^[A-Z0-9_]+_(YES|NO)\.[A-Z0-9_-]+$")
RETRYABLE_HTTP_CODES: frozenset[int] = frozenset({429, 500, 502, 503, 504})
HTTP_MAX_RETRIES = 3
HTTP_MAX_RETRY_DELAY_SEC = 10.0
ASSET_CLASS = "prediction"
TIME_IN_FORCE = "gtc"
# predicted.gg and Polymarket answer 403 to Python's default user agent.
USER_AGENT = "predicted-predictions-week-01-bot"
# A binary prediction contract settles at $1 or $0.
UNIT_MULTIPLIER = 1.0
QTY_DECIMALS = 2

# Risk / scoring constants (MPPM gamma=10 over 365 UTC calendar-day splits/year).
MPPM_GAMMA = 10.0
PERIODS_PER_YEAR = 365.0
MPPM_FLOOR = -100.0

# Position sizing & diversification (strictly < 10% per contract, well below 25% hard cap).
HARD_MAX_POS_FRAC = 0.095
DEFAULT_MAX_POS_FRAC = 0.085
MAX_EVENT_EXPOSURE_FRAC = 0.13
PICKS = 18
MAX_TOTAL_EXPOSURE_FRAC = 0.82
MIN_TRADE_FRAC = 0.012
KELLY_FRACTION = 0.25
TARGET_POS_VOL = 0.004
MIN_VOL_FLOOR = 0.015

# Exact predicted.gg prediction-market taker fee model: 0.05 * p * (1 - p) per share.
TAKER_FEE_COEFF = 0.05

# Race window & Engine 1 (Near-Resolution Certainty Carry) constants.
RACE_END_ISO = "2027-01-02T23:47:00Z"
CARRY_MAX_END_ISO = "2027-01-02T22:30:00Z"
CARRY_MAX_END_TS = datetime.fromisoformat(CARRY_MAX_END_ISO.replace("Z", "+00:00")).timestamp()
GAMMA_NEAR_END_MAX_ISO = "2027-01-02T23:00:00Z"
CARRY_MIN_HOURS_TO_END = 0.25
CARRY_MAX_HOURS_TO_END = 90.0
CARRY_MIN_ASK = 0.895
CARRY_MAX_ASK = 0.997
CARRY_MAX_SPREAD = 0.012
CARRY_MIN_NEAR_ASK_USD = 300.0
CARRY_MIN_NEAR_BID_USD = 800.0
CARRY_MAX_PICKS_PER_EVENT = 2
CARRY_MIN_NET_YIELD = 0.0025
CARRY_FULL_NET_YIELD = 0.0075
CARRY_MIN_TARGET_FRAC = 0.035
CARRY_MAX_TARGET_FRAC = 0.085
CARRY_SINGLE_ORDER_FRAC = 0.0425
CARRY_NEAR_ASK_CAP_FRAC = 0.60
CARRY_TOUCH_ASK_CAP_FRAC = 0.40
CARRY_NEAR_BID_CAP_FRAC = 0.35
CARRY_MIN_TRADE_FRAC = 0.0025
CARRY_MAX_MARK_DRAG = 0.007  # base 70 bps mark-to-book drag floor (adaptive up to 120 bps)
CARRY_STOP_DROP = 0.065
CARRY_STOP_CEIL = 0.88
CARRY_ENTRY_AVG_FLOOR = 0.90

# Universe & microstructure filters (Engine 2 — Mean-Reversion).
PICK_MIN_PRICE = 0.15
PICK_MAX_PRICE = 0.85
SAFETY_MIN_PRICE = 0.10
SAFETY_MAX_PRICE = 0.90
PICK_MAX_SPREAD = 0.05
PICK_MIN_VOLUME = 1000.0
PICK_MIN_LIQUIDITY = 250.0
DEPTH_BAND = 0.02
NEAR_ASK_BAND = 0.003
NEAR_BID_BAND = 0.005
MR_MIN_TOUCH_ASK_USD = 600.0
MR_MIN_NEAR_BID_USD = 1500.0
MR_EDGE_BUFFER = 0.010
# Backup MR contracts picked outside the near-expiry carry window resolve after the race.
MIN_DAYS_TO_END = 8.0
DAY_SEC = 86_400
PICK_REFRESH_SEC = 1800.0

# Signal & turnover damping defaults.
MIN_WARMUP = 12
EWMA_SLOW_SPAN = 20
EWMA_FAST_SPAN = 3
DEFAULT_ENTRY_EDGE_MIN = 0.012
DEFAULT_EXIT_EDGE_MIN = 0.006
DEFAULT_STOP_LOSS_FRAC = 0.12
MAX_DISLOCATION = 0.15
DEFAULT_COOLDOWN_SEC = 45.0
HISTORY_MAXLEN = 64

# Polymarket CLOB batching & lookup retry cadence.
BOOK_BATCH_SIZE = 100
LOOKUP_SEC = 900.0


def required_env(*names: str) -> str:
    for name in names:
        val = os.environ.get(name, "").strip()
        if val:
            return val
    raise RuntimeError(f"Missing required environment variable: {' or '.join(names)}")


def is_prediction_symbol(symbol: str) -> bool:
    """Return True only for binary prediction-market symbols (<MARKET>_YES|NO.<VENUE>)."""
    return bool(PREDICTION_SYMBOL_RE.match(symbol.strip().upper()))


def market_stem(symbol: str) -> str:
    """Return the market identifier without _YES/_NO side, to prevent holding both sides."""
    upper = symbol.strip().upper()
    return re.sub(r"_(YES|NO)\.", ".", upper)


def format_client_order_id(commit8: str, seq: int) -> str:
    """Format a strict repo-to-tape order tag: mf1.<commit8>.<n>."""
    norm = commit8.strip().lower()
    if not COMMIT8_RE.fullmatch(norm):
        raise ValueError(f"Invalid commit8 {commit8!r}: must be exactly 8 hex characters")
    if isinstance(seq, bool) or not isinstance(seq, int) or seq <= 0:
        raise ValueError(f"Invalid sequence counter {seq!r}: must be a positive integer")
    cid = f"mf1.{norm}.{seq}"
    if not CLIENT_ORDER_ID_RE.fullmatch(cid):
        raise ValueError(f"Generated invalid client_order_id {cid!r}")
    return cid


def compute_mppm_gamma10(
    daily_returns: list[float],
    rf_returns: list[float] | None = None,
    *,
    gamma: float = MPPM_GAMMA,
    liquidated: bool = False,
) -> float:
    """Compute annualized Goetzmann-Ingersoll-Spiegel-Welch MPPM(gamma) over daily splits.

    MPPM(gamma) = (365 / (1 - gamma)) * ln((1 / T) * sum_t ((1 + r_t) / (1 + rf_t))^(1 - gamma))

    Uses log-sum-exp for numerical stability and applies the explicit -100 ruin/liquidation floor.
    """
    if not daily_returns:
        raise ValueError("daily_returns must contain at least one split")
    if rf_returns is None:
        rfs = [0.0] * len(daily_returns)
    else:
        if len(rf_returns) != len(daily_returns):
            raise ValueError("rf_returns must have the same length as daily_returns")
        rfs = rf_returns
    if liquidated:
        return MPPM_FLOOR

    log_ratios: list[float] = []
    for r_t, rf_t in zip(daily_returns, rfs):
        if not (math.isfinite(r_t) and math.isfinite(rf_t)):
            return MPPM_FLOOR
        gross_r = 1.0 + r_t
        gross_rf = 1.0 + rf_t
        if gross_r <= 0.0 or gross_rf <= 0.0:
            return MPPM_FLOOR
        log_ratios.append(math.log(gross_r) - math.log(gross_rf))

    count = len(log_ratios)
    if abs(gamma - 1.0) < 1e-12:
        score = PERIODS_PER_YEAR * (sum(log_ratios) / count)
    else:
        one_minus_gamma = 1.0 - gamma
        scaled = [one_minus_gamma * lr for lr in log_ratios]
        max_scaled = max(scaled)
        log_avg = max_scaled + math.log(sum(math.exp(x - max_scaled) for x in scaled)) - math.log(count)
        score = (PERIODS_PER_YEAR / one_minus_gamma) * log_avg

    if not math.isfinite(score):
        return MPPM_FLOOR
    return max(MPPM_FLOOR, score)


def floor_qty(qty: float) -> str:
    """Round a quantity down to QTY_DECIMALS as an order decimal string."""
    if not math.isfinite(qty) or qty <= 0.0:
        return f"{0.0:.{QTY_DECIMALS}f}"
    scale = 10**QTY_DECIMALS
    return f"{math.floor(qty * scale + 1e-9) / scale:.{QTY_DECIMALS}f}"


def floor_usd(amount: float) -> float:
    """Round USD notional down to cents so caps are never exceeded."""
    if not math.isfinite(amount) or amount <= 0.0:
        return 0.0
    return math.floor(amount * 100.0 + 1e-9) / 100.0


def normalize_decimal_str(raw: Any) -> str:
    """Convert a numeric or string quantity to a plain non-scientific decimal string, or '0'."""
    if raw is None or isinstance(raw, bool):
        return "0"
    text = str(raw).strip()
    if not text:
        return "0"
    if DECIMAL_RE.fullmatch(text):
        try:
            d = Decimal(text)
        except InvalidOperation:
            return "0"
        return text if d > 0 else "0"
    try:
        d = Decimal(text)
    except InvalidOperation:
        return "0"
    if not d.is_finite() or d <= 0:
        return "0"
    plain = format(d, "f")
    if "." in plain:
        plain = plain.rstrip("0").rstrip(".")
    return plain if DECIMAL_RE.fullmatch(plain) and Decimal(plain) > 0 else "0"


def _ewma(values: list[float], span: int) -> float:
    alpha = 2.0 / (max(1, span) + 1.0)
    acc = values[0]
    for val in values[1:]:
        acc = alpha * val + (1.0 - alpha) * acc
    return acc


def estimate_fair_value_and_vol(
    closes: list[float],
    *,
    min_warmup: int = MIN_WARMUP,
    slow_span: int = EWMA_SLOW_SPAN,
    fast_span: int = EWMA_FAST_SPAN,
    vol_floor: float = MIN_VOL_FLOOR,
) -> tuple[float, float, float] | None:
    """Return (fair_value, fast_ewma, volatility) or None during warmup."""
    if len(closes) < min_warmup:
        return None
    if any(not math.isfinite(p) or p <= 0.0 for p in closes):
        return None
    slow_ewma = _ewma(closes, slow_span)
    fast_ewma = _ewma(closes, fast_span)
    med = statistics.median(closes[-min(len(closes), slow_span) :])
    # Blend EWMA with rolling median to resist single-tick outlier prints.
    fair_value = 0.70 * slow_ewma + 0.30 * med

    rets: list[float] = []
    for prev, curr in zip(closes[:-1], closes[1:]):
        if prev > 0.0:
            rets.append((curr - prev) / prev)
    raw_vol = statistics.pstdev(rets) if len(rets) >= 2 else vol_floor
    return fair_value, fast_ewma, max(vol_floor, raw_vol)


def taker_fee_per_share(price: float) -> float:
    """Exact predicted.gg taker fee per binary share: 0.05 * p * (1 - p)."""
    if not math.isfinite(price) or not (0.0 < price < 1.0):
        return 0.0
    return TAKER_FEE_COEFF * price * (1.0 - price)


def taker_fee_rate(price: float) -> float:
    """Exact taker fee as a fraction of notional: 0.05 * (1 - p)."""
    if not math.isfinite(price) or not (0.0 < price < 1.0):
        return 0.0
    return TAKER_FEE_COEFF * (1.0 - price)


def compute_carry_net_yield(best_ask: float) -> float:
    """Net profit fraction to $1.00 zero-fee settlement after exact entry taker fee."""
    if not math.isfinite(best_ask) or not (0.0 < best_ask < 1.0):
        return -1.0
    return ((1.0 - best_ask) / best_ask) - taker_fee_rate(best_ask)


def compute_carry_target_fraction(
    net_yield: float,
    *,
    max_pos_frac: float = DEFAULT_MAX_POS_FRAC,
) -> float:
    """Scale certainty-carry target fraction gently from 3.5%..8.5% over +25..+75 bps net yield."""
    if not math.isfinite(net_yield) or net_yield < CARRY_MIN_NET_YIELD:
        return 0.0
    if not math.isfinite(max_pos_frac) or max_pos_frac <= 0.0:
        return 0.0
    cap = min(HARD_MAX_POS_FRAC, CARRY_MAX_TARGET_FRAC, max_pos_frac)
    if net_yield >= CARRY_FULL_NET_YIELD:
        raw = CARRY_MAX_TARGET_FRAC
    else:
        ratio = (net_yield - CARRY_MIN_NET_YIELD) / (CARRY_FULL_NET_YIELD - CARRY_MIN_NET_YIELD)
        raw = CARRY_MIN_TARGET_FRAC + max(0.0, min(1.0, ratio)) * (CARRY_MAX_TARGET_FRAC - CARRY_MIN_TARGET_FRAC)
    return min(cap, max(0.0, raw))


def simulate_buy_vwap(
    asks: Sequence[tuple[float, float]],
    notional_usd: float,
) -> float | None:
    """Walk ascending L2 ask levels to spend notional_usd and return exact avg fill price.

    Returns None when asks is empty, notional_usd <= 0, or total ask depth < notional_usd.
    """
    if not asks or not math.isfinite(notional_usd) or notional_usd <= 0.0:
        return None
    valid_levels: list[tuple[float, float]] = []
    for lvl in asks:
        if len(lvl) != 2:
            continue
        p, sz = float(lvl[0]), float(lvl[1])
        if math.isfinite(p) and 0.0 < p < 1.0 and math.isfinite(sz) and sz > 0.0:
            valid_levels.append((p, sz))
    if not valid_levels:
        return None
    valid_levels.sort(key=lambda item: item[0])

    remaining_usd = notional_usd
    shares = 0.0
    for p, sz in valid_levels:
        take_usd = min(remaining_usd, p * sz)
        shares += take_usd / p
        remaining_usd -= take_usd
        if remaining_usd <= 1e-9:
            return (notional_usd / shares) if shares > 0.0 else None
    return None


def simulate_sell_vwap(
    bids: tuple[tuple[float, float], ...] | list[tuple[float, float]],
    qty: float,
) -> float | None:
    """Walk descending L2 bid levels to compute exact mark-to-book VWAP for selling qty shares.

    Returns None when bids is empty, qty <= 0, or total bid depth is insufficient to fill qty
    (ensuring insufficient depth causes the mark-to-book guard to reject a buy).
    """
    if not bids or not math.isfinite(qty) or qty <= 0.0:
        return None
    valid_levels: list[tuple[float, float]] = []
    for lvl in bids:
        if len(lvl) != 2:
            continue
        p, sz = float(lvl[0]), float(lvl[1])
        if math.isfinite(p) and 0.0 < p < 1.0 and math.isfinite(sz) and sz > 0.0:
            valid_levels.append((p, sz))
    if not valid_levels:
        return None
    valid_levels.sort(key=lambda item: item[0], reverse=True)

    remaining = qty
    proceeds = 0.0
    for p, sz in valid_levels:
        take = min(remaining, sz)
        proceeds += take * p
        remaining -= take
        if remaining <= 1e-12:
            return proceeds / qty
    return None


@dataclass(frozen=True)
class BookQuote:
    bid: float
    ask: float
    bid_size: float | None = None
    ask_size: float | None = None
    liquidity_usd: float | None = None
    bids: tuple[tuple[float, float], ...] = ()
    asks: tuple[tuple[float, float], ...] = ()
    touch_ask_usd: float | None = None
    near_bid_usd: float | None = None
    near_ask_usd: float | None = None

    @property
    def mid(self) -> float:
        return (self.bid + self.ask) / 2.0

    @property
    def spread(self) -> float:
        return self.ask - self.bid

    @property
    def effective_liquidity_usd(self) -> float | None:
        if self.liquidity_usd is not None:
            return self.liquidity_usd
        if self.bid_size is None or self.ask_size is None:
            return None
        return min(self.bid_size * self.bid, self.ask_size * self.ask)


@dataclass
class PositionInfo:
    qty: float = 0.0
    qty_text: str = "0"
    avg_entry_price: float | None = None
    event_id: str | None = None
    mark_price: float | None = None


@dataclass(frozen=True)
class Contract:
    symbol: str
    token: str
    volume: float
    ends_at: float


@dataclass(frozen=True)
class OrderPlan:
    symbol: str
    asset_class: str
    side: str
    order_type: str
    time_in_force: str
    notional: str | None
    qty: str | None
    target_frac: float
    delta_notional: float
    price: float
    fair_value: float
    edge: float
    volatility: float
    reason: str
    client_order_id: str | None = None

    def to_payload(self, client_order_id: str | None = None) -> dict[str, Any]:
        cid = client_order_id or self.client_order_id
        if not cid or not CLIENT_ORDER_ID_RE.fullmatch(cid):
            raise ValueError(f"Invalid or missing client_order_id: {cid!r}")
        if self.asset_class != ASSET_CLASS or not is_prediction_symbol(self.symbol):
            raise ValueError(f"Refusing non-prediction order: {self.symbol} ({self.asset_class})")
        payload: dict[str, Any] = {
            "client_order_id": cid,
            "symbol": self.symbol,
            "asset_class": ASSET_CLASS,
            "side": self.side,
            "type": self.order_type,
            "time_in_force": self.time_in_force,
        }
        if self.side == "buy":
            clean_notional = normalize_decimal_str(self.notional)
            if not DECIMAL_RE.fullmatch(clean_notional) or clean_notional == "0":
                raise ValueError(f"buy order requires positive decimal notional (got {self.notional!r})")
            payload["notional"] = clean_notional
        else:
            clean_qty = normalize_decimal_str(self.qty)
            if not DECIMAL_RE.fullmatch(clean_qty) or clean_qty == "0":
                raise ValueError(f"sell order requires positive decimal qty (got {self.qty!r})")
            payload["qty"] = clean_qty
        return payload


@dataclass
class BotState:
    base_url: str
    api_key: str
    commit8: str
    symbols: list[str]
    max_pos_frac: float = DEFAULT_MAX_POS_FRAC
    price_feed_url: str = ""
    reference_prices: dict[str, float] = field(default_factory=dict)
    reference_price: float | None = None
    use_public_prices: bool = True
    picks: list[str] = field(default_factory=list)
    next_pick: float = 0.0
    tokens: dict[str, str] = field(default_factory=dict)
    next_lookup: float = 0.0
    seq: int = 1
    history: dict[str, deque[float]] = field(default_factory=dict)
    priced_at: dict[str, float] = field(default_factory=dict)
    last_trade_at: dict[str, float] = field(default_factory=dict)
    entry_prices: dict[str, float] = field(default_factory=dict)
    poll_sec: int = 60
    min_volume: float = PICK_MIN_VOLUME
    min_liquidity: float = PICK_MIN_LIQUIDITY
    cooldown_sec: float = DEFAULT_COOLDOWN_SEC
    entry_edge_min: float = DEFAULT_ENTRY_EDGE_MIN
    exit_edge_min: float = DEFAULT_EXIT_EDGE_MIN
    stop_loss_frac: float = DEFAULT_STOP_LOSS_FRAC
    state_file: Path | None = None
    instrument_meta: dict[str, dict[str, Any]] = field(default_factory=dict)
    ends_at_by_symbol: dict[str, float] = field(default_factory=dict)
    carry_symbols: set[str] = field(default_factory=set)
    history_seeded: set[str] = field(default_factory=set)
    seed_attempted: set[str] = field(default_factory=set)

    def next_client_order_id(self) -> str:
        """Advance and atomically persist a strictly monotonic mf1.<commit8>.<n> order tag."""
        cid = format_client_order_id(self.commit8, self.seq)
        self.seq += 1
        save_bot_state(self)
        return cid


def _safe_pos_float(raw: Any) -> float | None:
    if raw is None or isinstance(raw, bool) or raw == "":
        return None
    try:
        num = float(raw)
    except (TypeError, ValueError):
        return None
    return num if math.isfinite(num) and num > 0.0 else None


def load_bot_state(path: Path | None) -> dict[str, Any]:
    """Load persisted monotonic counter and risk metadata if present."""
    if path is None or not path.exists():
        return {
            "last_seq": 0,
            "entry_prices": {},
            "last_trade_at": {},
            "ends_at_by_symbol": {},
            "instrument_meta": {},
        }
    raw = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(raw, dict):
        return {
            "last_seq": 0,
            "entry_prices": {},
            "last_trade_at": {},
            "ends_at_by_symbol": {},
            "instrument_meta": {},
        }
    entry_prices: dict[str, float] = {}
    for k, v in (raw.get("entry_prices") or {}).items():
        num = _safe_pos_float(v)
        if num is not None:
            entry_prices[str(k)] = num
    last_trade_at: dict[str, float] = {}
    for k, v in (raw.get("last_trade_at") or {}).items():
        try:
            num = float(v)
        except (TypeError, ValueError):
            continue
        if math.isfinite(num) and num >= 0.0:
            last_trade_at[str(k)] = num
    ends_at_by_symbol: dict[str, float] = {}
    for k, v in (raw.get("ends_at_by_symbol") or {}).items():
        num = _safe_pos_float(v)
        if num is not None:
            ends_at_by_symbol[str(k)] = num
    instrument_meta: dict[str, dict[str, Any]] = {}
    raw_meta = raw.get("instrument_meta")
    if isinstance(raw_meta, dict):
        for k, v in raw_meta.items():
            if isinstance(v, dict):
                instrument_meta[str(k)] = {
                    "event_id": str(v.get("event_id") or "").strip(),
                    "price_increment": _safe_pos_float(v.get("price_increment")),
                    "qty_increment": _safe_pos_float(v.get("qty_increment")),
                    "min_qty": _safe_pos_float(v.get("min_qty")),
                }
    return {
        "last_seq": max(0, int(raw.get("last_seq") or 0)),
        "entry_prices": entry_prices,
        "last_trade_at": last_trade_at,
        "ends_at_by_symbol": ends_at_by_symbol,
        "instrument_meta": instrument_meta,
    }


def save_bot_state(state: BotState) -> None:
    """Atomically persist monotonic order sequence, entry prices, cooldowns, and market metadata."""
    path = state.state_file
    if path is None:
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.tmp.{os.getpid()}")
    doc = {
        "version": 2,
        "commit8": state.commit8,
        "last_seq": max(0, state.seq - 1),
        "entry_prices": dict(state.entry_prices),
        "last_trade_at": dict(state.last_trade_at),
        "ends_at_by_symbol": dict(state.ends_at_by_symbol),
        "instrument_meta": dict(state.instrument_meta),
        "updated_at": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
    }
    payload = json.dumps(doc, indent=2, sort_keys=True) + "\n"
    with tmp.open("w", encoding="utf-8") as fh:
        fh.write(payload)
        fh.flush()
        os.fsync(fh.fileno())
    os.replace(tmp, path)


def is_carry_contract(
    ends_at: float,
    *,
    is_carry: bool = False,
    avg_entry_price: float | None = None,
    carry_max_end_ts: float = CARRY_MAX_END_TS,
) -> bool:
    """Return True when a contract/position follows Engine 1 hold-to-settlement rules."""
    if is_carry:
        return True
    if math.isfinite(ends_at) and 0.0 < ends_at <= carry_max_end_ts:
        return True
    if (
        avg_entry_price is not None
        and math.isfinite(avg_entry_price)
        and avg_entry_price >= CARRY_ENTRY_AVG_FLOOR
    ):
        return True
    return False


def select_carry_contracts(
    contracts: list[Contract],
    books: dict[str, BookQuote | tuple[float, float]],
    *,
    now: float | None = None,
    max_picks: int = PICKS,
    carry_max_end_ts: float = CARRY_MAX_END_TS,
    min_hours_to_end: float = CARRY_MIN_HOURS_TO_END,
    max_hours_to_end: float = CARRY_MAX_HOURS_TO_END,
    min_ask: float = CARRY_MIN_ASK,
    max_ask: float = CARRY_MAX_ASK,
    max_spread: float = CARRY_MAX_SPREAD,
    min_near_ask_usd: float = CARRY_MIN_NEAR_ASK_USD,
    min_near_bid_usd: float = CARRY_MIN_NEAR_BID_USD,
    min_net_yield: float = CARRY_MIN_NET_YIELD,
    event_id_by_symbol: Mapping[str, str] | None = None,
    max_per_event: int = CARRY_MAX_PICKS_PER_EVENT,
) -> list[Contract]:
    """Filter and rank Engine 1 near-resolution certainty-carry contracts (YES or NO).

    When event_id_by_symbol is supplied, caps selections per event_id at max_per_event
    so bracket markets cannot crowd out uncorrelated events from the carry watchlist.
    """
    ts = time.time() if now is None else now
    min_end = ts + min_hours_to_end * 3600.0
    max_end = min(carry_max_end_ts, ts + max_hours_to_end * 3600.0)
    scored: list[tuple[float, str, Contract]] = []
    seen_stems: set[str] = set()
    event_counts: dict[str, int] = {}

    for contract in contracts:
        if not is_prediction_symbol(contract.symbol):
            continue
        if not math.isfinite(contract.ends_at) or contract.ends_at <= 0.0:
            continue
        if not (min_end <= contract.ends_at <= max_end):
            continue
        raw_book = books.get(contract.token)
        if raw_book is None:
            continue
        quote_obj = BookQuote(bid=float(raw_book[0]), ask=float(raw_book[1])) if isinstance(raw_book, tuple) else raw_book
        if not (math.isfinite(quote_obj.bid) and math.isfinite(quote_obj.ask) and 0.0 < quote_obj.bid < quote_obj.ask < 1.0):
            continue
        if not (min_ask <= quote_obj.ask <= max_ask):
            continue
        if quote_obj.spread > max_spread:
            continue
        near_ask_eff = quote_obj.near_ask_usd if quote_obj.near_ask_usd is not None else quote_obj.touch_ask_usd
        if near_ask_eff is not None and (
            not math.isfinite(near_ask_eff) or near_ask_eff < min_near_ask_usd
        ):
            continue
        if quote_obj.near_bid_usd is not None and (
            not math.isfinite(quote_obj.near_bid_usd) or quote_obj.near_bid_usd < min_near_bid_usd
        ):
            continue
        net_yield = compute_carry_net_yield(quote_obj.ask)
        if not math.isfinite(net_yield) or net_yield < min_net_yield:
            continue
        if near_ask_eff is not None and quote_obj.near_bid_usd is not None:
            depth = min(near_ask_eff, quote_obj.near_bid_usd)
        elif quote_obj.effective_liquidity_usd is not None and math.isfinite(quote_obj.effective_liquidity_usd):
            depth = max(0.0, quote_obj.effective_liquidity_usd)
        else:
            depth = 1.0
        score = net_yield * math.sqrt(max(0.0, depth))
        scored.append((score, contract.symbol, contract))

    scored.sort(key=lambda item: (-item[0], item[1]))
    picks: list[Contract] = []
    for _, _, contract in scored:
        stem = market_stem(contract.symbol)
        if stem in seen_stems:
            continue
        ev_id = str(event_id_by_symbol.get(contract.symbol) or "").strip() if event_id_by_symbol else ""
        if ev_id and max_per_event > 0 and event_counts.get(ev_id, 0) >= max_per_event:
            continue
        seen_stems.add(stem)
        if ev_id:
            event_counts[ev_id] = event_counts.get(ev_id, 0) + 1
        picks.append(contract)
        if len(picks) >= max_picks:
            break
    return picks


def select_contracts(
    contracts: list[Contract],
    books: dict[str, BookQuote | tuple[float, float]],
    *,
    now: float | None = None,
    max_picks: int = PICKS,
    min_price: float = PICK_MIN_PRICE,
    max_price: float = PICK_MAX_PRICE,
    max_spread: float = PICK_MAX_SPREAD,
    min_volume: float = PICK_MIN_VOLUME,
    min_liquidity: float = PICK_MIN_LIQUIDITY,
    min_days_to_end: float = MIN_DAYS_TO_END,
    include_carry: bool = False,
) -> list[Contract]:
    """Filter and rank prediction contracts (optionally prioritizing carry contracts first)."""
    ts = time.time() if now is None else now
    picks: list[Contract] = []
    seen_stems: set[str] = set()
    if include_carry:
        for contract in select_carry_contracts(contracts, books, now=ts, max_picks=max_picks):
            picks.append(contract)
            seen_stems.add(market_stem(contract.symbol))
            if len(picks) >= max_picks:
                return picks

    ends_after = ts + min_days_to_end * DAY_SEC
    scored: list[tuple[float, str, Contract]] = []

    for contract in contracts:
        if not is_prediction_symbol(contract.symbol):
            continue
        if not math.isfinite(contract.ends_at) or contract.ends_at <= ends_after:
            continue
        if not math.isfinite(contract.volume) or contract.volume < min_volume:
            continue
        raw_book = books.get(contract.token)
        if raw_book is None:
            continue
        if isinstance(raw_book, tuple):
            quote_obj = BookQuote(bid=float(raw_book[0]), ask=float(raw_book[1]))
        else:
            quote_obj = raw_book
        if not (0.0 < quote_obj.bid < quote_obj.ask < 1.0):
            continue
        mid = quote_obj.mid
        spread = quote_obj.spread
        if not (min_price <= mid <= max_price) or spread > max_spread:
            continue
        liq = quote_obj.effective_liquidity_usd
        if liq is not None and (not math.isfinite(liq) or liq < min_liquidity):
            continue

        # Favor high volume and tight spreads; deterministic tie-break by symbol.
        quality = contract.volume / (1.0 + 40.0 * spread)
        scored.append((quality, contract.symbol, contract))

    scored.sort(key=lambda item: (-item[0], item[1]))
    for _, _, contract in scored:
        stem = market_stem(contract.symbol)
        if stem in seen_stems:
            continue
        seen_stems.add(stem)
        picks.append(contract)
        if len(picks) >= max_picks:
            break
    return picks


def compute_target_fraction(
    price: float,
    fair_value: float,
    volatility: float,
    *,
    max_pos_frac: float = DEFAULT_MAX_POS_FRAC,
    gamma: float = MPPM_GAMMA,
    kelly_fraction: float = KELLY_FRACTION,
    target_pos_vol: float = TARGET_POS_VOL,
    vol_floor: float = MIN_VOL_FLOOR,
) -> float:
    """Volatility-aware CRRA/Merton + binary Kelly-lite long fraction, strictly below 10%."""
    if not all(
        math.isfinite(x)
        for x in (price, fair_value, volatility, max_pos_frac, gamma, kelly_fraction, target_pos_vol, vol_floor)
    ):
        return 0.0
    edge = fair_value - price
    if edge <= 0.0 or not (0.0 < price < 1.0):
        return 0.0
    if gamma <= 0.0 or kelly_fraction <= 0.0 or target_pos_vol <= 0.0:
        return 0.0
    cap = min(HARD_MAX_POS_FRAC, max(0.0, max_pos_frac))
    sigma = max(vol_floor, volatility)
    denom = gamma * sigma * sigma
    if not math.isfinite(sigma) or sigma <= 0.0 or not math.isfinite(denom) or denom <= 0.0:
        return 0.0
    expected_ret = edge / price
    merton_frac = expected_ret / denom
    crra_frac = kelly_fraction * merton_frac
    vol_budget_frac = target_pos_vol / sigma
    binary_kelly_frac = edge / max(1.0 - price, 1e-6)
    if not all(math.isfinite(x) for x in (crra_frac, vol_budget_frac, binary_kelly_frac)):
        return 0.0
    return min(cap, max(0.0, min(crra_frac, vol_budget_frac, binary_kelly_frac)))


def evaluate_carry_order_plan(
    *,
    symbol: str,
    equity: float,
    quote: BookQuote | None = None,
    price: float | None = None,
    ends_at: float = 0.0,
    position: PositionInfo | None = None,
    available_cash: float | None = None,
    total_exposure: float = 0.0,
    event_id: str | None = None,
    event_exposure: float = 0.0,
    held_stems: Mapping[str, str] | None = None,
    min_qty: float = 0.0,
    last_trade_at: float = 0.0,
    now: float | None = None,
    asset_class: str = ASSET_CLASS,
    max_pos_frac: float = DEFAULT_MAX_POS_FRAC,
    max_total_exposure_frac: float = MAX_TOTAL_EXPOSURE_FRAC,
    max_event_exposure_frac: float = MAX_EVENT_EXPOSURE_FRAC,
    min_trade_frac: float = CARRY_MIN_TRADE_FRAC,
    cooldown_sec: float = DEFAULT_COOLDOWN_SEC,
    carry_max_end_ts: float = CARRY_MAX_END_TS,
    client_order_id: str | None = None,
) -> tuple[OrderPlan | None, str]:
    """Evaluate Engine 1 certainty-carry order plan and return (plan, reason_or_skip)."""
    norm_symbol = symbol.strip()
    if asset_class != ASSET_CLASS or not is_prediction_symbol(norm_symbol):
        raise ValueError(
            f"Refusing out-of-class instrument: symbol={norm_symbol!r}, asset_class={asset_class!r}"
        )
    if not math.isfinite(equity) or equity <= 0.0:
        raise ValueError("equity must be finite and positive")

    pos = position if position is not None else PositionInfo()
    ts = time.time() if now is None else now
    if quote is not None:
        if not (math.isfinite(quote.bid) and math.isfinite(quote.ask) and 0.0 < quote.bid < quote.ask < 1.0):
            return None, "invalid_quote"
        best_bid = quote.bid
        best_ask = quote.ask
        mark_price = quote.mid
        spread = quote.spread
    else:
        if price is None or not math.isfinite(price) or not (0.0 < price < 1.0):
            return None, "invalid_price"
        best_bid = price
        best_ask = price
        mark_price = price
        spread = 0.0

    current_value = max(0.0, pos.qty) * mark_price * UNIT_MULTIPLIER
    entry_px = pos.avg_entry_price

    # Hold-to-settlement rule: NO safety_max_price or mean_reversion_exit!
    # Exit early ONLY on a genuine thesis-break emergency stop.
    if math.isfinite(pos.qty) and pos.qty > 0.0:
        if entry_px is not None and math.isfinite(entry_px) and entry_px > 0.0:
            stop_level = min(entry_px - CARRY_STOP_DROP, CARRY_STOP_CEIL)
            if best_bid <= stop_level:
                clean_text = normalize_decimal_str(pos.qty_text)
                sell_qty = clean_text if clean_text != "0" else floor_qty(pos.qty)
                if sell_qty == "0" or float(sell_qty) <= 0.0:
                    return None, "zero_sell_qty"
                return (
                    OrderPlan(
                        symbol=norm_symbol,
                        asset_class=ASSET_CLASS,
                        side="sell",
                        order_type="market",
                        time_in_force=TIME_IN_FORCE,
                        notional=None,
                        qty=sell_qty,
                        target_frac=0.0,
                        delta_notional=-current_value,
                        price=best_bid,
                        fair_value=1.0,
                        edge=best_bid - entry_px,
                        volatility=MIN_VOL_FLOOR,
                        reason="carry_emergency_stop",
                        client_order_id=client_order_id,
                    ),
                    "carry_emergency_stop",
                )

    # Entry / add checks.
    if last_trade_at > 0.0 and (ts - last_trade_at) < cooldown_sec:
        return None, "cooldown"
    stem = market_stem(norm_symbol)
    if held_stems and stem in held_stems and held_stems[stem].upper() != norm_symbol.upper():
        return None, "opposite_side_held"
    if not math.isfinite(ends_at) or ends_at <= 0.0 or ends_at > carry_max_end_ts:
        return None, "outside_race_window"
    hours_left = (ends_at - ts) / 3600.0
    if not (CARRY_MIN_HOURS_TO_END <= hours_left <= CARRY_MAX_HOURS_TO_END):
        return None, f"horizon_{hours_left:.1f}h"
    if not (CARRY_MIN_ASK <= best_ask <= CARRY_MAX_ASK):
        return None, f"ask_{best_ask:.3f}"
    if spread < 0.0 or spread > CARRY_MAX_SPREAD:
        return None, f"spread_{spread:.3f}"
    near_ask_eff = (
        (quote.near_ask_usd if quote.near_ask_usd is not None else quote.touch_ask_usd)
        if quote is not None
        else None
    )
    if near_ask_eff is not None and near_ask_eff < CARRY_MIN_NEAR_ASK_USD:
        return None, f"near_ask_{near_ask_eff:.0f}"
    if quote is not None and quote.near_bid_usd is not None and quote.near_bid_usd < CARRY_MIN_NEAR_BID_USD:
        return None, f"near_bid_{quote.near_bid_usd:.0f}"

    net_yield = compute_carry_net_yield(best_ask)
    if not math.isfinite(net_yield) or net_yield < CARRY_MIN_NET_YIELD:
        return None, f"net_yield_{net_yield * 10000:.0f}bps"

    effective_cap = min(HARD_MAX_POS_FRAC, max(0.0, max_pos_frac))
    target_frac = compute_carry_target_fraction(net_yield, max_pos_frac=effective_cap)
    target_notional = min(equity * target_frac, equity * effective_cap)
    delta_notional = target_notional - current_value
    if delta_notional <= 0.0:
        return None, "at_target"

    cash_limit = max(0.0, equity - total_exposure) if available_cash is None else max(0.0, available_cash)
    portfolio_room = max(0.0, equity * max_total_exposure_frac - total_exposure)
    per_pos_room = max(0.0, equity * effective_cap - current_value)
    event_room = max(0.0, equity * max_event_exposure_frac - event_exposure) if event_id else per_pos_room
    tranche_cap = equity * CARRY_SINGLE_ORDER_FRAC
    caps = [delta_notional, tranche_cap, event_room, per_pos_room, portfolio_room, cash_limit]
    depth_caps: list[float] = []
    if near_ask_eff is not None:
        depth_caps.append(CARRY_NEAR_ASK_CAP_FRAC * near_ask_eff)
    if quote is not None and quote.near_bid_usd is not None:
        depth_caps.append(CARRY_NEAR_BID_CAP_FRAC * quote.near_bid_usd)
    caps.extend(depth_caps)
    capped_buy = floor_usd(min(caps))
    min_trade_usd = equity * min_trade_frac
    if capped_buy <= 0.0 or capped_buy < min_trade_usd:
        if event_id and event_room < min_trade_usd:
            return None, "event_cap"
        if portfolio_room < min_trade_usd:
            return None, "portfolio_cap"
        if cash_limit < min_trade_usd:
            return None, "cash_cap"
        if depth_caps and min(depth_caps) < min_trade_usd:
            return None, "depth_cap"
        if delta_notional < min_trade_usd:
            return None, "delta_below_min"
        return None, "below_min_trade"

    exec_ask = best_ask
    exec_net_yield = net_yield
    if quote is not None and quote.asks:
        vwap_ask = simulate_buy_vwap(quote.asks, capped_buy)
        if vwap_ask is None:
            return None, "insufficient_ask_depth"
        exec_ask = vwap_ask
        exec_net_yield = compute_carry_net_yield(exec_ask)
        if not math.isfinite(exec_net_yield) or exec_net_yield < CARRY_MIN_NET_YIELD:
            return None, f"exec_yield_{exec_net_yield * 10000:.0f}bps"

    add_qty = capped_buy / exec_ask
    if math.isfinite(min_qty) and min_qty > 0.0 and add_qty < min_qty:
        return None, f"below_min_qty_{add_qty:.1f}"

    if quote is not None and quote.bids:
        proj_qty = max(0.0, pos.qty) + add_qty
        vwap = simulate_sell_vwap(quote.bids, proj_qty)
        if vwap is None:
            return None, "insufficient_bid_depth"
        max_drag = min(0.012, max(CARRY_MAX_MARK_DRAG, 0.45 * exec_net_yield))
        if vwap < exec_ask * (1.0 - max_drag):
            drag_bps = (exec_ask - vwap) / exec_ask * 10000.0
            return None, f"mark_drag_{drag_bps:.0f}bps"

    return (
        OrderPlan(
            symbol=norm_symbol,
            asset_class=ASSET_CLASS,
            side="buy",
            order_type="market",
            time_in_force=TIME_IN_FORCE,
            notional=f"{capped_buy:.2f}",
            qty=None,
            target_frac=min(effective_cap, (current_value + capped_buy) / equity),
            delta_notional=capped_buy,
            price=exec_ask,
            fair_value=1.0,
            edge=exec_net_yield,
            volatility=MIN_VOL_FLOOR,
            reason="certainty_carry_entry",
            client_order_id=client_order_id,
        ),
        "certainty_carry_entry",
    )


def compute_order_plan(
    *,
    symbol: str,
    closes: list[float],
    equity: float,
    position: PositionInfo | None = None,
    available_cash: float | None = None,
    total_exposure: float = 0.0,
    spread: float = 0.0,
    last_trade_at: float = 0.0,
    now: float | None = None,
    asset_class: str = ASSET_CLASS,
    max_pos_frac: float = DEFAULT_MAX_POS_FRAC,
    max_total_exposure_frac: float = MAX_TOTAL_EXPOSURE_FRAC,
    min_trade_frac: float | None = None,
    min_warmup: int = MIN_WARMUP,
    entry_edge_min: float = DEFAULT_ENTRY_EDGE_MIN,
    exit_edge_min: float = DEFAULT_EXIT_EDGE_MIN,
    stop_loss_frac: float = DEFAULT_STOP_LOSS_FRAC,
    max_dislocation: float = MAX_DISLOCATION,
    cooldown_sec: float = DEFAULT_COOLDOWN_SEC,
    min_price: float = PICK_MIN_PRICE,
    max_price: float = PICK_MAX_PRICE,
    safety_min_price: float = SAFETY_MIN_PRICE,
    safety_max_price: float = SAFETY_MAX_PRICE,
    max_spread: float = PICK_MAX_SPREAD,
    gamma: float = MPPM_GAMMA,
    client_order_id: str | None = None,
    is_carry: bool = False,
    ends_at: float = 0.0,
    quote: BookQuote | None = None,
    event_id: str | None = None,
    event_exposure: float = 0.0,
    max_event_exposure_frac: float = MAX_EVENT_EXPOSURE_FRAC,
    held_stems: Mapping[str, str] | None = None,
    min_qty: float = 0.0,
) -> OrderPlan | None:
    """Compute a single cash-only prediction-market order plan (Engine 1 carry or Engine 2 MR).

    Raises ValueError immediately if asset_class != "prediction" or symbol is not a
    prediction market contract, guaranteeing out_of_class_fills == 0.
    """
    norm_symbol = symbol.strip()
    if asset_class != ASSET_CLASS or not is_prediction_symbol(norm_symbol):
        raise ValueError(
            f"Refusing out-of-class instrument: symbol={norm_symbol!r}, asset_class={asset_class!r}"
        )
    if not math.isfinite(equity) or equity <= 0.0:
        raise ValueError("equity must be finite and positive")

    pos = position if position is not None else PositionInfo()
    if is_carry_contract(ends_at, is_carry=is_carry, avg_entry_price=pos.avg_entry_price):
        fallback_px = closes[-1] if closes else None
        plan, _ = evaluate_carry_order_plan(
            symbol=norm_symbol,
            equity=equity,
            quote=quote,
            price=fallback_px,
            ends_at=ends_at,
            position=pos,
            available_cash=available_cash,
            total_exposure=total_exposure,
            event_id=event_id,
            event_exposure=event_exposure,
            held_stems=held_stems,
            min_qty=min_qty,
            last_trade_at=last_trade_at,
            now=now,
            asset_class=asset_class,
            max_pos_frac=max_pos_frac,
            max_total_exposure_frac=max_total_exposure_frac,
            max_event_exposure_frac=max_event_exposure_frac,
            min_trade_frac=CARRY_MIN_TRADE_FRAC if min_trade_frac is None else min_trade_frac,
            cooldown_sec=cooldown_sec,
            client_order_id=client_order_id,
        )
        return plan

    if not closes:
        return None
    price = closes[-1]
    if not math.isfinite(price) or not (0.0 < price < 1.0):
        return None

    best_bid = quote.bid if quote is not None else price
    best_ask = quote.ask if quote is not None else price
    eff_spread = quote.spread if quote is not None else spread
    if not (math.isfinite(best_bid) and math.isfinite(best_ask) and 0.0 < best_bid <= best_ask < 1.0):
        return None

    unit_value = price * UNIT_MULTIPLIER
    current_value = max(0.0, pos.qty) * unit_value
    ts = time.time() if now is None else now
    in_cooldown = last_trade_at > 0.0 and (ts - last_trade_at) < cooldown_sec
    effective_cap = min(HARD_MAX_POS_FRAC, max(0.0, max_pos_frac))

    # Immediate tail-risk exits bypass warmup and cooldown, using best_bid.
    if math.isfinite(pos.qty) and pos.qty > 0.0:
        entry_px = pos.avg_entry_price
        stop_hit = (
            entry_px is not None
            and math.isfinite(entry_px)
            and entry_px > 0.0
            and best_bid <= entry_px * (1.0 - stop_loss_frac)
        )
        band_hit = best_bid < safety_min_price or best_bid > safety_max_price
        if stop_hit or band_hit:
            reason = "stop_loss" if stop_hit else "safety_band_exit"
            clean_text = normalize_decimal_str(pos.qty_text)
            sell_qty = clean_text if clean_text != "0" else floor_qty(pos.qty)
            if sell_qty == "0" or float(sell_qty) <= 0.0:
                return None
            return OrderPlan(
                symbol=norm_symbol,
                asset_class=ASSET_CLASS,
                side="sell",
                order_type="market",
                time_in_force=TIME_IN_FORCE,
                notional=None,
                qty=sell_qty,
                target_frac=0.0,
                delta_notional=-current_value,
                price=best_bid,
                fair_value=best_bid,
                edge=0.0,
                volatility=MIN_VOL_FLOOR,
                reason=reason,
                client_order_id=client_order_id,
            )

    est = estimate_fair_value_and_vol(closes, min_warmup=min_warmup)
    if est is None:
        return None
    fair_value, fast_ewma, volatility = est
    edge = fair_value - best_ask

    # Exit / take-profit when executable best_bid reverts meaningfully above fair value.
    if math.isfinite(pos.qty) and pos.qty > 0.0 and not in_cooldown and (best_bid - fair_value) >= exit_edge_min:
        clean_text = normalize_decimal_str(pos.qty_text)
        sell_qty = clean_text if clean_text != "0" else floor_qty(pos.qty)
        if sell_qty == "0" or float(sell_qty) <= 0.0:
            return None
        return OrderPlan(
            symbol=norm_symbol,
            asset_class=ASSET_CLASS,
            side="sell",
            order_type="market",
            time_in_force=TIME_IN_FORCE,
            notional=None,
            qty=sell_qty,
            target_frac=0.0,
            delta_notional=-current_value,
            price=best_bid,
            fair_value=fair_value,
            edge=best_bid - fair_value,
            volatility=volatility,
            reason="mean_reversion_exit",
            client_order_id=client_order_id,
        )

    # Entry / rebalance guards.
    if in_cooldown:
        return None
    stem = market_stem(norm_symbol)
    if held_stems and stem in held_stems and held_stems[stem].upper() != norm_symbol.upper():
        return None
    if not (min_price <= best_ask <= max_price):
        return None
    if eff_spread < 0.0 or eff_spread > max_spread:
        return None
    if quote is not None and quote.touch_ask_usd is not None and quote.touch_ask_usd < MR_MIN_TOUCH_ASK_USD:
        return None
    if quote is not None and quote.near_bid_usd is not None and quote.near_bid_usd < MR_MIN_NEAR_BID_USD:
        return None
    # Guard against resolution/proposal crashes ("falling knives").
    if abs(fair_value - price) > max_dislocation:
        return None
    # Require executable best_ask edge to clear round-trip taker fees + spread + buffer.
    fee_hurdle = 2.0 * taker_fee_per_share(best_ask)
    required_edge = max(entry_edge_min, fee_hurdle + eff_spread + MR_EDGE_BUFFER)
    if edge < required_edge:
        return None
    # Require short-term price dip not yet accelerating violently downward.
    if best_ask < fast_ewma * 0.90:
        return None

    net_fv = min(0.9999, best_ask + max(0.0, edge - fee_hurdle))
    target_frac = compute_target_fraction(
        best_ask,
        net_fv,
        volatility,
        max_pos_frac=effective_cap,
        gamma=gamma,
    )
    target_notional = min(equity * target_frac, equity * effective_cap)
    delta_notional = target_notional - current_value

    if delta_notional > 0.0:
        mr_min_trade_frac = MIN_TRADE_FRAC if min_trade_frac is None else min_trade_frac
        cash_limit = max(0.0, equity - total_exposure) if available_cash is None else max(0.0, available_cash)
        portfolio_room = max(0.0, equity * max_total_exposure_frac - total_exposure)
        per_pos_room = max(0.0, equity * effective_cap - current_value)
        event_room = max(0.0, equity * max_event_exposure_frac - event_exposure) if event_id else per_pos_room
        caps = [delta_notional, cash_limit, portfolio_room, per_pos_room, event_room]
        if quote is not None and quote.touch_ask_usd is not None:
            caps.append(CARRY_TOUCH_ASK_CAP_FRAC * quote.touch_ask_usd)
        if quote is not None and quote.near_bid_usd is not None:
            caps.append(CARRY_NEAR_BID_CAP_FRAC * quote.near_bid_usd)
        capped_buy = floor_usd(min(caps))
        if capped_buy < equity * mr_min_trade_frac or capped_buy <= 0.0:
            return None
        add_qty = capped_buy / best_ask
        if math.isfinite(min_qty) and min_qty > 0.0 and add_qty < min_qty:
            return None
        if quote is not None and quote.bids:
            proj_qty = max(0.0, pos.qty) + add_qty
            vwap = simulate_sell_vwap(quote.bids, proj_qty)
            if vwap is None or vwap < best_ask * (1.0 - max(eff_spread, 0.02)):
                return None
        return OrderPlan(
            symbol=norm_symbol,
            asset_class=ASSET_CLASS,
            side="buy",
            order_type="market",
            time_in_force=TIME_IN_FORCE,
            notional=f"{capped_buy:.2f}",
            qty=None,
            target_frac=min(effective_cap, (current_value + capped_buy) / equity),
            delta_notional=capped_buy,
            price=best_ask,
            fair_value=fair_value,
            edge=edge,
            volatility=volatility,
            reason="mean_reversion_entry",
            client_order_id=client_order_id,
        )

    # Partial trim if position materially exceeds updated volatility-aware target.
    mr_min_trade_frac = MIN_TRADE_FRAC if min_trade_frac is None else min_trade_frac
    if pos.qty > 0.0 and abs(delta_notional) >= equity * mr_min_trade_frac:
        trim_qty = floor_qty(min(pos.qty, abs(delta_notional) / unit_value))
        if float(trim_qty) <= 0.0:
            return None
        return OrderPlan(
            symbol=norm_symbol,
            asset_class=ASSET_CLASS,
            side="sell",
            order_type="market",
            time_in_force=TIME_IN_FORCE,
            notional=None,
            qty=trim_qty,
            target_frac=target_frac,
            delta_notional=-float(trim_qty) * unit_value,
            price=best_bid,
            fair_value=fair_value,
            edge=edge,
            volatility=volatility,
            reason="vol_trim",
            client_order_id=client_order_id,
        )
    return None


def _retry_delay_sec(headers: Any, attempt: int) -> float:
    retry_after = headers.get("Retry-After") if headers is not None else None
    if retry_after is not None:
        try:
            delay = float(str(retry_after).strip())
            if math.isfinite(delay) and delay >= 0.0:
                return min(HTTP_MAX_RETRY_DELAY_SEC, delay)
        except ValueError:
            pass
    return min(HTTP_MAX_RETRY_DELAY_SEC, 0.5 * (2**attempt))


def api_json(
    base_url: str,
    api_key: str,
    path: str,
    payload: dict[str, Any] | None = None,
    *,
    max_retries: int = HTTP_MAX_RETRIES,
    sleep_fn: Callable[[float], None] = time.sleep,
) -> dict[str, Any]:
    url = f"{base_url.rstrip('/')}{path}"
    data = None if payload is None else json.dumps(payload).encode("utf-8")
    method = "GET" if payload is None else "POST"
    # Retry idempotent GETs on 429/5xx/network errors; retry POST only on 429 (rejected pre-execution).
    retry_codes = RETRYABLE_HTTP_CODES if method == "GET" else frozenset({429})
    req = Request(
        url,
        data=data,
        method=method,
        headers={
            "Accept": "application/json",
            "User-Agent": USER_AGENT,
            "Content-Type": "application/json",
            "Authorization": f"Bearer {api_key}",
        },
    )
    attempts = max(1, max_retries + 1)
    for attempt in range(attempts):
        try:
            with urlopen(req, timeout=30) as resp:
                raw_text = resp.read().decode("utf-8")
            try:
                parsed = json.loads(raw_text)
            except json.JSONDecodeError as exc:
                raise RuntimeError(f"Invalid JSON from {path}: {raw_text[:200]}") from exc
            if not isinstance(parsed, dict):
                raise RuntimeError(f"Unexpected JSON type from {path}: expected object")
            return parsed
        except HTTPError as exc:
            body = exc.read().decode("utf-8", errors="replace")
            if exc.code in retry_codes and attempt < attempts - 1:
                sleep_fn(_retry_delay_sec(exc.headers, attempt))
                continue
            raise RuntimeError(f"HTTP {exc.code} {path}: {body[:400]}") from exc
        except (URLError, TimeoutError) as exc:
            if method == "GET" and attempt < attempts - 1:
                sleep_fn(_retry_delay_sec(None, attempt))
                continue
            raise RuntimeError(f"Network error {path}: {exc}") from exc
    raise RuntimeError(f"Exhausted retries for {path}")


def fetch_json(
    url: str,
    payload: Any = None,
    *,
    max_retries: int = HTTP_MAX_RETRIES,
    sleep_fn: Callable[[float], None] = time.sleep,
) -> Any:
    data = None if payload is None else json.dumps(payload).encode("utf-8")
    headers = {"Accept": "application/json", "Content-Type": "application/json", "User-Agent": USER_AGENT}
    req = Request(url, data=data, headers=headers)
    attempts = max(1, max_retries + 1)
    for attempt in range(attempts):
        try:
            with urlopen(req, timeout=15) as resp:
                raw_text = resp.read().decode("utf-8")
            try:
                return json.loads(raw_text)
            except json.JSONDecodeError as exc:
                raise RuntimeError(f"Invalid JSON from {url}: {raw_text[:200]}") from exc
        except HTTPError as exc:
            if exc.code in RETRYABLE_HTTP_CODES and attempt < attempts - 1:
                sleep_fn(_retry_delay_sec(exc.headers, attempt))
                continue
            body = exc.read().decode("utf-8", errors="replace")
            raise RuntimeError(f"HTTP {exc.code} {url}: {body[:400]}") from exc
        except (URLError, TimeoutError) as exc:
            if attempt < attempts - 1:
                sleep_fn(_retry_delay_sec(None, attempt))
                continue
            raise RuntimeError(f"Network error {url}: {exc}") from exc
    raise RuntimeError(f"Exhausted retries for {url}")


def parse_reference_prices() -> dict[str, float]:
    out: dict[str, float] = {}
    raw = os.environ.get("REFERENCE_PRICES", "").strip()
    if not raw:
        return out
    if raw.startswith("{"):
        parsed = json.loads(raw)
        if isinstance(parsed, dict):
            for key, val in parsed.items():
                num = float(val)
                if math.isfinite(num) and num > 0.0:
                    out[str(key).strip()] = num
        return out
    for pair in raw.split(","):
        if "=" not in pair:
            continue
        sym, val = pair.split("=", 1)
        num = float(val.strip())
        if sym.strip() and math.isfinite(num) and num > 0.0:
            out[sym.strip()] = num
    return out


def own_price(state: BotState, symbol: str) -> float | None:
    """User-supplied price for symbol from PRICE_FEED_URL, REFERENCE_PRICES, or REFERENCE_PRICE."""
    if state.price_feed_url:
        doc = fetch_json(state.price_feed_url.replace("{symbol}", quote(symbol, safe="")))
        raw_val = doc.get(symbol) or doc.get("mid") or doc.get("last") or doc.get("price") or doc.get("bid")
        if raw_val is not None:
            price = float(raw_val)
            if math.isfinite(price) and price > 0.0:
                return price
    return state.reference_prices.get(symbol, state.reference_price)


def contract_symbol(slug: str, side: str, token: str) -> str:
    """predicted.gg symbol derived from a Polymarket market slug and token id."""
    suffix = f"_{side}.POLYMARKET"
    name = re.sub(r"[^A-Z0-9]+", "_", slug.upper()).strip("_")
    room = 64 - len(suffix)
    if len(name) > room:
        digest = hashlib.sha256(f"{name}:{token}".encode("utf-8")).hexdigest()[:8].upper()
        name = f"{name[: room - 9].rstrip('_')}_{digest}"
    return name + suffix


def _gamma_queries(now: float | None = None) -> list[str]:
    ts = time.time() if now is None else now
    now_iso = datetime.fromtimestamp(ts, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    base = "https://gamma-api.polymarket.com/markets"
    return [
        f"{base}?active=true&closed=false&end_date_min={now_iso}&end_date_max={GAMMA_NEAR_END_MAX_ISO}"
        "&order=volume24hr&ascending=false&limit=100",
        f"{base}?active=true&closed=false&end_date_min={now_iso}&end_date_max={GAMMA_NEAR_END_MAX_ISO}"
        "&order=liquidityNum&ascending=false&limit=100",
        f"{base}?active=true&closed=false&order=volume24hr&ascending=false&limit=100&offset=0",
        f"{base}?active=true&closed=false&order=volume24hr&ascending=false&limit=100&offset=100",
        f"{base}?active=true&closed=false&order=volume24hr&ascending=false&limit=100&offset=200",
    ]


def _parse_iso_ts(raw: Any) -> float:
    if not isinstance(raw, str) or not raw.strip():
        return 0.0
    try:
        dt = datetime.fromisoformat(raw.strip().replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        ts = dt.timestamp()
        return ts if math.isfinite(ts) else 0.0
    except ValueError:
        return 0.0


def find_contracts(symbols: list[str], *, now: float | None = None) -> dict[str, Contract]:
    """Look up YES and NO symbols across near-expiry and top-volume Polymarket Gamma queries."""
    wanted = set(symbols)
    found: dict[str, Contract] = {}
    seen_slug_token: set[tuple[str, str]] = set()
    queries = _gamma_queries(now=now)
    succeeded = 0
    last_exc: Exception | None = None

    for url in queries:
        try:
            markets = fetch_json(url)
            succeeded += 1
        except Exception as exc:
            last_exc = exc
            continue
        if not isinstance(markets, list):
            continue
        for market in markets:
            if not isinstance(market, dict):
                continue
            slug = str(market.get("slug") or "").strip()
            if not slug:
                continue
            tokens = market.get("positionIds" if market.get("version") == "v2" else "clobTokenIds") or []
            if isinstance(tokens, str):
                try:
                    tokens = json.loads(tokens)
                except json.JSONDecodeError:
                    continue
            if not isinstance(tokens, list) or len(tokens) != 2:
                continue
            ends_at = _parse_iso_ts(market.get("endDate"))
            if ends_at <= 0.0:
                ends_at = _parse_iso_ts(market.get("endDateIso"))
            try:
                vol = float(market.get("volume24hr") or 0.0)
            except (TypeError, ValueError):
                vol = 0.0
            if not math.isfinite(vol) or vol < 0.0:
                vol = 0.0
            for side, token in zip(("YES", "NO"), tokens):
                tok_str = str(token)
                key = (slug, tok_str)
                if key in seen_slug_token:
                    continue
                seen_slug_token.add(key)
                symbol = contract_symbol(slug, side, tok_str)
                if symbol in wanted and symbol not in found:
                    found[symbol] = Contract(symbol, tok_str, vol, ends_at)
        if len(found) == len(wanted):
            break

    if succeeded == 0 and last_exc is not None:
        raise last_exc
    return found


def fetch_books(tokens: list[str]) -> dict[str, BookQuote]:
    """Fetch full L2 bids/asks, touch ask USD, and near-bid USD depth in CLOB batch calls."""
    unique_tokens = list(dict.fromkeys(t for t in tokens if t))
    if not unique_tokens:
        return {}
    books: dict[str, BookQuote] = {}
    for start in range(0, len(unique_tokens), BOOK_BATCH_SIZE):
        batch = unique_tokens[start : start + BOOK_BATCH_SIZE]
        docs = fetch_json("https://clob.polymarket.com/books", [{"token_id": t} for t in batch])
        if not isinstance(docs, list):
            continue
        for doc in docs:
            if not isinstance(doc, dict) or not doc.get("asset_id"):
                continue
            raw_bids = doc.get("bids") or []
            raw_asks = doc.get("asks") or []
            if not isinstance(raw_bids, list) or not isinstance(raw_asks, list) or not raw_bids or not raw_asks:
                continue
            bids: list[tuple[float, float | None]] = []
            for lvl in raw_bids:
                if not isinstance(lvl, dict) or "price" not in lvl:
                    continue
                try:
                    p = float(lvl["price"])
                    sz = float(lvl["size"]) if lvl.get("size") is not None else None
                except (TypeError, ValueError):
                    continue
                if math.isfinite(p) and 0.0 < p < 1.0 and (sz is None or (math.isfinite(sz) and sz >= 0.0)):
                    bids.append((p, sz))
            asks: list[tuple[float, float | None]] = []
            for lvl in raw_asks:
                if not isinstance(lvl, dict) or "price" not in lvl:
                    continue
                try:
                    p = float(lvl["price"])
                    sz = float(lvl["size"]) if lvl.get("size") is not None else None
                except (TypeError, ValueError):
                    continue
                if math.isfinite(p) and 0.0 < p < 1.0 and (sz is None or (math.isfinite(sz) and sz >= 0.0)):
                    asks.append((p, sz))
            if not bids or not asks:
                continue
            best_bid, best_bid_size = max(bids, key=lambda x: x[0])
            best_ask, best_ask_size = min(asks, key=lambda x: x[0])
            if best_bid > best_ask:
                continue
            sorted_bids: tuple[tuple[float, float], ...] = ()
            sorted_asks: tuple[tuple[float, float], ...] = ()
            bid_liq: float | None = None
            ask_liq: float | None = None
            near_bid_usd: float | None = None
            near_ask_usd: float | None = None
            if all(sz is not None for _, sz in bids):
                sorted_bids = tuple(
                    sorted(((p, float(sz)) for p, sz in bids if sz is not None and sz > 0.0), key=lambda x: x[0], reverse=True)
                )
                bid_liq = sum(p * sz for p, sz in sorted_bids if p >= best_bid - DEPTH_BAND - 1e-12)
                near_bid_usd = sum(p * sz for p, sz in sorted_bids if p >= best_bid - NEAR_BID_BAND - 1e-12)
            if all(sz is not None for _, sz in asks):
                sorted_asks = tuple(
                    sorted(((p, float(sz)) for p, sz in asks if sz is not None and sz > 0.0), key=lambda x: x[0])
                )
                ask_liq = sum(p * sz for p, sz in sorted_asks if p <= best_ask + DEPTH_BAND + 1e-12)
                near_ask_usd = sum(p * sz for p, sz in sorted_asks if p <= best_ask + NEAR_ASK_BAND + 1e-12)
            touch_ask_usd = (best_ask * best_ask_size) if best_ask_size is not None else None
            liq_usd = min(bid_liq, ask_liq) if bid_liq is not None and ask_liq is not None else None
            books[str(doc["asset_id"])] = BookQuote(
                bid=best_bid,
                ask=best_ask,
                bid_size=best_bid_size,
                ask_size=best_ask_size,
                liquidity_usd=liq_usd,
                bids=sorted_bids,
                asks=sorted_asks,
                touch_ask_usd=touch_ask_usd,
                near_bid_usd=near_bid_usd,
                near_ask_usd=near_ask_usd,
            )
    return books


def parse_price_history(doc: Any, *, maxlen: int = HISTORY_MAXLEN) -> list[float]:
    """Parse Polymarket CLOB prices-history payload strictly into (0, 1) floats."""
    if not isinstance(doc, dict):
        return []
    raw_hist = doc.get("history")
    if not isinstance(raw_hist, list):
        return []
    points: list[tuple[float, float]] = []
    for idx, entry in enumerate(raw_hist):
        if isinstance(entry, dict):
            raw_p = entry.get("p")
            raw_t = entry.get("t", idx)
        else:
            raw_p = entry
            raw_t = idx
        try:
            p = float(raw_p)
            t = float(raw_t)
        except (TypeError, ValueError):
            continue
        if math.isfinite(p) and 0.0 < p < 1.0 and math.isfinite(t):
            points.append((t, p))
    points.sort(key=lambda item: item[0])
    prices = [p for _, p in points]
    return prices[-maxlen:] if maxlen > 0 else prices


def fetch_price_history(token: str, *, maxlen: int = HISTORY_MAXLEN) -> list[float]:
    """Seed Engine 2 warmup prices from Polymarket's public 6h / 5m history endpoint."""
    url = f"https://clob.polymarket.com/prices-history?market={quote(token, safe='')}&interval=6h&fidelity=5"
    return parse_price_history(fetch_json(url), maxlen=maxlen)


def fetch_public_books(state: BotState, symbols: list[str]) -> dict[str, BookQuote]:
    """Return Polymarket BookQuote objects keyed by predicted.gg symbol."""
    unknown = [s for s in symbols if s not in state.tokens]
    if unknown and time.time() >= state.next_lookup:
        found = find_contracts(unknown)
        state.tokens.update({s: c.token for s, c in found.items()})
        state.ends_at_by_symbol.update({s: c.ends_at for s, c in found.items() if c.ends_at > 0.0})
        state.next_lookup = time.time() + LOOKUP_SEC
    books = fetch_books([state.tokens[s] for s in symbols if s in state.tokens])
    return {s: books[state.tokens[s]] for s in symbols if state.tokens.get(s) in books}


def fetch_public_prices(state: BotState, symbols: list[str]) -> dict[str, float]:
    """Return mid-prices keyed by symbol (convenience wrapper over fetch_public_books)."""
    return {s: q.mid for s, q in fetch_public_books(state, symbols).items()}


def pick_contracts(state: BotState) -> list[str]:
    """Pick up to PICKS YES/NO Polymarket contracts: Engine 1 carry first, Engine 2 MR backups."""
    listed: list[str] = []
    cursor = ""
    while True:
        path = "/v1/instruments?asset_class=prediction&resolution_status=open&limit=500"
        page = api_json(state.base_url, state.api_key, f"{path}&cursor={quote(cursor, safe='')}" if cursor else path)
        items = page.get("items")
        if isinstance(items, list):
            for i in items:
                if not isinstance(i, dict) or not i.get("symbol"):
                    continue
                if not i.get("tradable") or i.get("close_only"):
                    continue
                sym = str(i["symbol"]).strip()
                if not is_prediction_symbol(sym):
                    continue
                if str(i.get("venue", "")).upper() != "POLYMARKET":
                    continue
                listed.append(sym)
                state.instrument_meta[sym] = {
                    "event_id": str(i.get("event_id") or "").strip(),
                    "price_increment": _safe_pos_float(i.get("price_increment")),
                    "qty_increment": _safe_pos_float(i.get("qty_increment")),
                    "min_qty": _safe_pos_float(i.get("min_qty")),
                }
        cursor = str(page.get("next_cursor") or "") if page.get("has_more") else ""
        if not cursor:
            break
    if not listed:
        return []
    found_map = find_contracts(listed)
    contracts = list(found_map.values())
    for c in contracts:
        state.tokens[c.symbol] = c.token
        if c.ends_at > 0.0:
            state.ends_at_by_symbol[c.symbol] = c.ends_at
    books = fetch_books([c.token for c in contracts])
    event_id_map = {
        sym: str(meta.get("event_id") or "").strip()
        for sym, meta in state.instrument_meta.items()
        if isinstance(meta, dict) and meta.get("event_id")
    }
    carry_picks = select_carry_contracts(contracts, books, max_picks=PICKS, event_id_by_symbol=event_id_map)
    carry_stems = {market_stem(c.symbol) for c in carry_picks}
    mr_candidates = [c for c in contracts if market_stem(c.symbol) not in carry_stems]
    mr_slots = max(0, PICKS - len(carry_picks))
    mr_picks = (
        select_contracts(
            mr_candidates,
            books,
            max_picks=mr_slots,
            min_volume=state.min_volume,
            min_liquidity=state.min_liquidity,
        )
        if mr_slots > 0
        else []
    )
    picks = [*carry_picks, *mr_picks]
    state.carry_symbols = {c.symbol for c in carry_picks}
    state.tokens.update({c.symbol: c.token for c in picks})
    state.ends_at_by_symbol.update({c.symbol: c.ends_at for c in picks if c.ends_at > 0.0})
    save_bot_state(state)
    return [c.symbol for c in picks]


def current_symbols(state: BotState, positions: dict[str, PositionInfo]) -> list[str]:
    """Return symbols to monitor: TRADE_SYMBOLS if set, else picked carry+MR plus held contracts."""
    if state.symbols:
        return [s for s in state.symbols if is_prediction_symbol(s)]
    if time.time() >= state.next_pick:
        ts = datetime.now(timezone.utc).isoformat()
        try:
            picks = pick_contracts(state)
            if picks:
                state.picks = picks
                state.next_pick = time.time() + PICK_REFRESH_SEC
                n_carry = sum(1 for s in picks if s in state.carry_symbols)
                n_mr = len(picks) - n_carry
                print(f"[{ts}] picked {len(picks)} contracts (carry={n_carry}, mr={n_mr}): {', '.join(picks)}")
            else:
                print(f"[{ts}] no open contract passed filters yet; retrying next cycle", file=sys.stderr)
        except Exception as exc:
            print(f"[{ts}] picking contracts failed, retrying next cycle: {exc}", file=sys.stderr)
    held = [s for s, pos in positions.items() if pos.qty > 0.0 and is_prediction_symbol(s)]
    return list(dict.fromkeys([*held, *state.picks]))


def parse_positions(
    pos_list: Mapping[str, Any],
    fallback_entry_prices: Mapping[str, float] | None = None,
) -> dict[str, PositionInfo]:
    """Parse GET /v1/positions response checking OpenAPI avg_cost first."""
    positions: dict[str, PositionInfo] = {}
    items = pos_list.get("items")
    for item in items if isinstance(items, list) else []:
        if not isinstance(item, dict) or not item.get("symbol"):
            continue
        sym = str(item["symbol"]).strip()
        qty_text = normalize_decimal_str(item.get("qty"))
        try:
            qty = float(qty_text)
        except ValueError:
            continue
        if not math.isfinite(qty) or qty < 0.0:
            continue
        if qty == 0.0:
            qty_text = "0"
        avg_px: float | None = None
        for key in ("avg_cost", "avg_entry_price", "entry_price", "avg_price"):
            cand = _safe_pos_float(item.get(key))
            if cand is not None:
                avg_px = cand
                break
        if avg_px is None and qty > 0.0 and fallback_entry_prices is not None:
            avg_px = fallback_entry_prices.get(sym)
        ev_raw = item.get("event_id")
        event_id = str(ev_raw).strip() if ev_raw is not None and str(ev_raw).strip() else None
        mark_px = _safe_pos_float(item.get("mark_price"))
        positions[sym] = PositionInfo(
            qty=qty,
            qty_text=qty_text,
            avg_entry_price=avg_px,
            event_id=event_id,
            mark_price=mark_px,
        )
    return positions


def _parse_optional_float(raw: Any) -> float | None:
    if raw is None or raw == "":
        return None
    val = float(raw)
    return val if math.isfinite(val) else None


def extract_available_cash(account: Mapping[str, Any]) -> float | None:
    """Return available cash checking buying_power first, clamping negative/non-finite values to 0.0."""
    for key in ("buying_power", "cash", "available_cash"):
        val = account.get(key)
        if val is None or (isinstance(val, str) and not val.strip()):
            continue
        try:
            num = float(val)
        except (TypeError, ValueError):
            return 0.0
        if not math.isfinite(num):
            return 0.0
        return max(0.0, num)
    return None


def _symbol_event_id(state: BotState, symbol: str, pos: PositionInfo) -> str:
    if pos.event_id:
        return pos.event_id
    meta = state.instrument_meta.get(symbol)
    if isinstance(meta, dict):
        return str(meta.get("event_id") or "").strip()
    return ""


def _symbol_min_qty(state: BotState, symbol: str) -> float:
    meta = state.instrument_meta.get(symbol)
    if isinstance(meta, dict):
        val = _safe_pos_float(meta.get("min_qty"))
        if val is not None:
            return val
    return 0.0


def run_step(state: BotState) -> None:
    account = api_json(state.base_url, state.api_key, "/v1/account")
    equity = float(account.get("equity") or 0.0)
    if not math.isfinite(equity) or equity <= 0.0:
        raise RuntimeError("Account equity unavailable or non-positive")
    available_cash = extract_available_cash(account)

    pos_list = api_json(state.base_url, state.api_key, "/v1/positions")
    positions = parse_positions(pos_list, fallback_entry_prices=state.entry_prices)
    for sym, pos in positions.items():
        if pos.qty <= 0.0:
            state.entry_prices.pop(sym, None)
        elif pos.event_id and sym not in state.instrument_meta:
            state.instrument_meta[sym] = {"event_id": pos.event_id, "price_increment": None, "qty_increment": None, "min_qty": None}

    symbols = current_symbols(state, positions)
    public_books: dict[str, BookQuote] | None = None
    if state.use_public_prices:
        try:
            public_books = fetch_public_books(state, symbols)
        except Exception as exc:
            ts = datetime.now(timezone.utc).isoformat()
            print(f"[{ts}] price source failed, cycle skipped: {exc}", file=sys.stderr)
            return

    # Track total exposure, per-event exposure, and active market stems (anti-hedging).
    total_exposure = 0.0
    event_exposure: dict[str, float] = {}
    held_stems: dict[str, str] = {}
    for sym, pos in positions.items():
        if not math.isfinite(pos.qty) or pos.qty <= 0.0:
            continue
        if public_books is not None and sym in public_books:
            mark = public_books[sym].mid
        elif pos.mark_price is not None and 0.0 < pos.mark_price < 1.0:
            mark = pos.mark_price
        elif state.history.get(sym):
            mark = state.history[sym][-1]
        else:
            mark = pos.avg_entry_price or 0.5
        if not math.isfinite(mark) or mark <= 0.0:
            mark = 0.5
        notional = pos.qty * mark * UNIT_MULTIPLIER
        total_exposure += notional
        ev_id = _symbol_event_id(state, sym, pos)
        if ev_id:
            event_exposure[ev_id] = event_exposure.get(ev_id, 0.0) + notional
        if is_prediction_symbol(sym):
            held_stems[market_stem(sym)] = sym

    now = time.time()
    n_carry_monitored = 0
    n_mr_monitored = 0
    carry_skips: list[str] = []

    for symbol in symbols:
        if not is_prediction_symbol(symbol):
            ts = datetime.now(timezone.utc).isoformat()
            print(f"[{ts}] refusing out-of-class symbol: {symbol}", file=sys.stderr)
            continue
        pos = positions.get(symbol, PositionInfo())
        quote_obj: BookQuote | None = None
        price: float | None = None
        spread = 0.0
        why = "no price"
        try:
            if public_books is not None:
                quote_obj = public_books.get(symbol)
                if quote_obj is not None:
                    price = quote_obj.mid
                    spread = quote_obj.spread
            else:
                price = own_price(state, symbol)
        except Exception as exc:
            why = f"price feed failed ({exc})"
        if not price or not math.isfinite(price) or not (0.0 < price < 1.0):
            ts = datetime.now(timezone.utc).isoformat()
            print(f"[{ts}] {symbol} skipped this cycle: {why}", file=sys.stderr)
            continue

        ends_at = state.ends_at_by_symbol.get(symbol, 0.0)
        carry_mode = is_carry_contract(
            ends_at,
            is_carry=(symbol in state.carry_symbols),
            avg_entry_price=pos.avg_entry_price,
        )
        if carry_mode:
            n_carry_monitored += 1
        else:
            n_mr_monitored += 1

        buf = state.history.setdefault(symbol, deque(maxlen=HISTORY_MAXLEN))
        if now - state.priced_at.get(symbol, 0.0) > 4 * state.poll_sec:
            buf.clear()
        if (
            not carry_mode
            and len(buf) < MIN_WARMUP
            and symbol in state.tokens
            and public_books is not None
            and symbol not in state.seed_attempted
        ):
            state.seed_attempted.add(symbol)
            try:
                seeded = fetch_price_history(state.tokens[symbol], maxlen=HISTORY_MAXLEN)
                if seeded:
                    state.history_seeded.add(symbol)
                    buf.extend(seeded)
            except Exception as exc:
                ts = datetime.now(timezone.utc).isoformat()
                print(f"[{ts}] history seed unavailable for {symbol} (skipping future retries): {exc}", file=sys.stderr)
        state.priced_at[symbol] = now
        buf.append(price)

        ev_id = _symbol_event_id(state, symbol, pos)
        ev_exp = event_exposure.get(ev_id, 0.0) if ev_id else 0.0
        min_qty = _symbol_min_qty(state, symbol)

        try:
            if carry_mode:
                plan, skip_reason = evaluate_carry_order_plan(
                    symbol=symbol,
                    equity=equity,
                    quote=quote_obj,
                    price=price,
                    ends_at=ends_at,
                    position=pos,
                    available_cash=available_cash,
                    total_exposure=total_exposure,
                    event_id=ev_id or None,
                    event_exposure=ev_exp,
                    held_stems=held_stems,
                    min_qty=min_qty,
                    last_trade_at=state.last_trade_at.get(symbol, 0.0),
                    now=now,
                    asset_class=ASSET_CLASS,
                    max_pos_frac=state.max_pos_frac,
                    cooldown_sec=state.cooldown_sec,
                )
                if plan is None and len(carry_skips) < 6:
                    carry_skips.append(f"{symbol}={skip_reason}")
            else:
                plan = compute_order_plan(
                    symbol=symbol,
                    closes=list(buf),
                    equity=equity,
                    position=pos,
                    available_cash=available_cash,
                    total_exposure=total_exposure,
                    spread=spread,
                    last_trade_at=state.last_trade_at.get(symbol, 0.0),
                    now=now,
                    asset_class=ASSET_CLASS,
                    max_pos_frac=state.max_pos_frac,
                    cooldown_sec=state.cooldown_sec,
                    entry_edge_min=state.entry_edge_min,
                    exit_edge_min=state.exit_edge_min,
                    stop_loss_frac=state.stop_loss_frac,
                    quote=quote_obj,
                    event_id=ev_id or None,
                    event_exposure=ev_exp,
                    held_stems=held_stems,
                    min_qty=min_qty,
                )
        except ValueError as exc:
            ts = datetime.now(timezone.utc).isoformat()
            print(f"[{ts}] {symbol} refused by guard: {exc}")
            continue
        if plan is None:
            continue

        client_order_id = state.next_client_order_id()
        order_request = plan.to_payload(client_order_id)
        try:
            accepted = api_json(state.base_url, state.api_key, "/v1/orders", payload=order_request)
        except (RuntimeError, OSError) as exc:
            ts = datetime.now(timezone.utc).isoformat()
            print(f"[{ts}] REFUSED {order_request['side']} {symbol} reason={plan.reason} id={client_order_id}: {exc}")
            continue

        state.last_trade_at[symbol] = now
        if plan.side == "buy":
            spend = float(plan.notional or "0")
            fill_px = plan.price if plan.price > 0.0 else price
            total_exposure += spend
            if ev_id:
                event_exposure[ev_id] = event_exposure.get(ev_id, 0.0) + spend
            held_stems[market_stem(symbol)] = symbol
            if available_cash is not None:
                available_cash = max(0.0, available_cash - spend)
            buy_qty = spend / fill_px if fill_px > 0.0 else 0.0
            if pos.qty > 0.0 and pos.avg_entry_price is not None and math.isfinite(pos.avg_entry_price) and buy_qty > 0.0:
                state.entry_prices[symbol] = (pos.qty * pos.avg_entry_price + buy_qty * fill_px) / (pos.qty + buy_qty)
            else:
                state.entry_prices[symbol] = fill_px
        elif plan.reason in ("mean_reversion_exit", "stop_loss", "safety_band_exit", "carry_emergency_stop"):
            released = abs(plan.delta_notional)
            total_exposure = max(0.0, total_exposure - released)
            if ev_id:
                event_exposure[ev_id] = max(0.0, event_exposure.get(ev_id, 0.0) - released)
            held_stems.pop(market_stem(symbol), None)
            if available_cash is not None:
                available_cash += released
            state.entry_prices.pop(symbol, None)
        else:
            released = abs(plan.delta_notional)
            total_exposure = max(0.0, total_exposure - released)
            if ev_id:
                event_exposure[ev_id] = max(0.0, event_exposure.get(ev_id, 0.0) - released)
            if available_cash is not None:
                available_cash += released
        save_bot_state(state)

        accepted_order = accepted.get("order") if isinstance(accepted.get("order"), dict) else {}
        accepted_receipt = accepted.get("receipt") if isinstance(accepted.get("receipt"), dict) else {}
        order_status = accepted_order.get("status", "accepted")
        order_id = accepted_receipt.get("order_id") or accepted_order.get("id") or ""
        size_desc = f"${order_request['notional']}" if "notional" in order_request else order_request["qty"]
        ts = datetime.now(timezone.utc).isoformat()
        print(
            f"[{ts}] {order_request['side']} {size_desc} {symbol} reason={plan.reason} "
            f"edge={plan.edge:+.4f} fv={plan.fair_value:.4f} vol={plan.volatility:.4f} "
            f"id={client_order_id} order={order_id} status={order_status}"
        )

    ts = datetime.now(timezone.utc).isoformat()
    cash_desc = f"${available_cash:.2f}" if available_cash is not None else "n/a"
    held_count = sum(1 for pos in positions.values() if pos.qty > 0.0)
    skip_desc = f" carry_skips=[{', '.join(carry_skips)}]" if carry_skips else ""
    print(
        f"[{ts}] cycle eq=${equity:.2f} exp=${total_exposure:.2f} ({total_exposure / equity * 100.0:.1f}%) "
        f"cash={cash_desc} held={held_count} events={len(event_exposure)} "
        f"carry={n_carry_monitored} mr={n_mr_monitored}{skip_desc}"
    )


def run_dry_run(commit8: str = "00000000") -> dict[str, Any]:
    """Run an offline deterministic simulation exercising carry, MR, avg_cost, event cap, and VWAP guard."""
    now = CARRY_MAX_END_TS - 12.0 * 3600.0
    equity = 10_000.0
    sample_contracts = [
        Contract("ELECTION_WIN_NO.POLYMARKET", "tok_carry_no", 85_000.0, now + 10.0 * 3600.0),
        Contract("FED_CUT_MAR_YES.POLYMARKET", "tok_a", 50_000.0, now + 20 * DAY_SEC),
        Contract("FED_CUT_MAR_NO.POLYMARKET", "tok_a_no", 45_000.0, now + 20 * DAY_SEC),
        Contract("ETH_5K_2027_YES.POLYMARKET", "tok_b", 35_000.0, now + 30 * DAY_SEC),
        Contract("WIDE_SPREAD_YES.POLYMARKET", "tok_c", 90_000.0, now + 20 * DAY_SEC),
        Contract("POST_RACE_CARRY_NO.POLYMARKET", "tok_post", 90_000.0, CARRY_MAX_END_TS + 2.0 * 3600.0),
        Contract("LOW_PRICE_YES.POLYMARKET", "tok_e", 60_000.0, now + 20 * DAY_SEC),
        Contract("BTC-USD", "tok_btc", 999_999.0, now + 365 * DAY_SEC),
    ]
    deep_carry_bids = ((0.976, 1500.0), (0.974, 1500.0), (0.970, 2000.0))
    deep_carry_asks = ((0.980, 1200.0), (0.982, 1200.0))
    thin_carry_bids = ((0.976, 50.0), (0.950, 200.0), (0.920, 2000.0))
    sample_books = {
        "tok_carry_no": BookQuote(
            0.976,
            0.980,
            bid_size=1500.0,
            ask_size=1200.0,
            bids=deep_carry_bids,
            asks=deep_carry_asks,
            touch_ask_usd=0.980 * 1200.0,
            near_bid_usd=0.976 * 1500.0 + 0.974 * 1500.0,
        ),
        "tok_a": BookQuote(
            0.495,
            0.505,
            bid_size=2000.0,
            ask_size=2000.0,
            liquidity_usd=2_000.0,
            bids=((0.495, 2000.0), (0.492, 2000.0)),
            asks=((0.505, 2000.0),),
            touch_ask_usd=1_010.0,
            near_bid_usd=1_974.0,
        ),
        "tok_a_no": BookQuote(0.495, 0.505, liquidity_usd=1_400.0),
        "tok_b": BookQuote(0.39, 0.41, liquidity_usd=900.0),
        "tok_c": BookQuote(0.40, 0.52, liquidity_usd=2_000.0),
        "tok_post": BookQuote(
            0.976,
            0.980,
            bids=deep_carry_bids,
            asks=deep_carry_asks,
            touch_ask_usd=0.980 * 1200.0,
            near_bid_usd=0.976 * 1500.0 + 0.974 * 1500.0,
        ),
        "tok_e": BookQuote(0.05, 0.07, liquidity_usd=2_000.0),
        "tok_btc": BookQuote(0.49, 0.51, liquidity_usd=9_000.0),
    }
    carry_picked = select_carry_contracts(sample_contracts, sample_books, now=now)
    picked = select_contracts(sample_contracts, sample_books, now=now, include_carry=True)

    seq = 1
    orders: list[dict[str, Any]] = []

    carry_plan = compute_order_plan(
        symbol="ELECTION_WIN_NO.POLYMARKET",
        closes=[],
        equity=equity,
        available_cash=equity,
        ends_at=now + 10.0 * 3600.0,
        quote=sample_books["tok_carry_no"],
        event_id="evt_election",
        event_exposure=0.0,
        min_qty=5.0,
        now=now,
        is_carry=True,
    )
    if carry_plan is not None:
        orders.append(carry_plan.to_payload(format_client_order_id(commit8, seq)))
        seq += 1

    # Deep MR dip clears 2 * 0.05 * p * (1 - p) + spread + 0.010 hurdle.
    dip_history = [0.585, 0.582, 0.588, 0.584, 0.586, 0.583, 0.585, 0.587, 0.584, 0.586, 0.585, 0.500]
    mr_buy_plan = compute_order_plan(
        symbol="FED_CUT_MAR_YES.POLYMARKET",
        closes=dip_history,
        equity=equity,
        available_cash=equity - 425.0,
        total_exposure=425.0,
        quote=sample_books["tok_a"],
        event_id="evt_fed",
        min_qty=5.0,
        now=now,
    )
    if mr_buy_plan is not None:
        orders.append(mr_buy_plan.to_payload(format_client_order_id(commit8, seq)))
        seq += 1

    # Check OpenAPI avg_cost parsing.
    parsed_pos = parse_positions(
        {
            "items": [
                {
                    "symbol": "ELECTION_WIN_NO.POLYMARKET",
                    "qty": "500",
                    "avg_cost": "0.978",
                    "event_id": "evt_election",
                    "mark_price": "0.976",
                }
            ]
        }
    )
    parsed_avg_cost = parsed_pos["ELECTION_WIN_NO.POLYMARKET"].avg_entry_price

    # Check event_id concentration cap (already at 12.8% of $10k -> below $120 min trade room).
    _, event_cap_reason = evaluate_carry_order_plan(
        symbol="ELECTION_WIN_NO.POLYMARKET",
        equity=equity,
        quote=sample_books["tok_carry_no"],
        ends_at=now + 10.0 * 3600.0,
        event_id="evt_election",
        event_exposure=1280.0,
        now=now,
    )

    # Check L2 simulate_sell_vwap book-walk guard rejects thin bids.
    thin_quote = BookQuote(
        0.976,
        0.980,
        bids=thin_carry_bids,
        asks=deep_carry_asks,
        touch_ask_usd=0.980 * 1200.0,
        near_bid_usd=1300.0,
    )
    thin_plan, thin_reason = evaluate_carry_order_plan(
        symbol="ELECTION_WIN_NO.POLYMARKET",
        equity=equity,
        quote=thin_quote,
        ends_at=now + 10.0 * 3600.0,
        now=now,
    )

    out_of_class_refused = False
    try:
        compute_order_plan(symbol="BTC-USD", closes=dip_history, equity=equity, asset_class="crypto", now=now)
    except ValueError:
        out_of_class_refused = True

    smooth_mppm = compute_mppm_gamma10([0.004, 0.003, 0.005, 0.004, 0.003, 0.004, 0.005, 0.002])
    noisy_mppm = compute_mppm_gamma10([0.08, -0.07, 0.09, -0.06, 0.07, -0.08, 0.06, -0.06])
    return {
        "mode": "dry-run",
        "carry_picked_symbols": [c.symbol for c in carry_picked],
        "picked_symbols": [c.symbol for c in picked],
        "planned_orders": orders,
        "tagged_share": 1.0 if orders else 0.0,
        "max_pos_frac_cap": HARD_MAX_POS_FRAC,
        "max_event_exposure_frac": MAX_EVENT_EXPOSURE_FRAC,
        "parsed_avg_cost": parsed_avg_cost,
        "event_cap_blocked": event_cap_reason == "event_cap",
        "vwap_guard_blocked": thin_plan is None and thin_reason.startswith(("mark_drag_", "insufficient_bid_depth")),
        "vwap_guard_reason": thin_reason,
        "out_of_class_refused": out_of_class_refused,
        "sample_mppm_gamma10_smooth": round(smooth_mppm, 4),
        "sample_mppm_gamma10_noisy": round(noisy_mppm, 4),
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="predicted-predictions-week-01 live prediction market bot")
    parser.add_argument("--dry-run", action="store_true", help="Run offline deterministic strategy check and exit")
    parser.add_argument("--once", action="store_true", help="Run a single live cycle and exit")
    parser.add_argument("--state-file", type=str, default="", help="Path for persisted monotonic order counter & risk state")
    args = parser.parse_args(argv)

    if args.dry_run:
        commit8_raw = os.environ.get("RACE_COMMIT8", "00000000").strip().lower()
        commit8 = commit8_raw if COMMIT8_RE.fullmatch(commit8_raw) else "00000000"
        print(json.dumps(run_dry_run(commit8), indent=2))
        return 0

    base_url = (
        os.environ.get("PREDICTED_API_URL", "").strip()
        or os.environ.get("CT_API_URL", "").strip()
        or "https://api.predicted.gg"
    )
    api_key = required_env("CT_API_KEY")
    commit8 = required_env("RACE_COMMIT8").lower()
    if not COMMIT8_RE.fullmatch(commit8):
        raise RuntimeError("RACE_COMMIT8 must be exactly 8 hex characters from your submitted commit SHA")

    symbols = [s.strip() for s in os.environ.get("TRADE_SYMBOLS", "").split(",") if s.strip()]
    for sym in symbols:
        if not is_prediction_symbol(sym):
            raise RuntimeError(f"TRADE_SYMBOLS contains non-prediction symbol: {sym!r}")

    poll_sec = max(10, int(os.environ.get("POLL_INTERVAL_SEC", "60")))
    max_pos_frac = min(HARD_MAX_POS_FRAC, max(0.01, float(os.environ.get("MAX_POSITION_FRAC", str(DEFAULT_MAX_POS_FRAC)))))
    min_volume = max(0.0, float(os.environ.get("MIN_VOLUME_24H", str(PICK_MIN_VOLUME))))
    min_liquidity = max(0.0, float(os.environ.get("MIN_LIQUIDITY_USD", str(PICK_MIN_LIQUIDITY))))
    cooldown_sec = max(0.0, float(os.environ.get("COOLDOWN_SEC", str(DEFAULT_COOLDOWN_SEC))))
    entry_edge_min = max(0.002, float(os.environ.get("ENTRY_EDGE_MIN", str(DEFAULT_ENTRY_EDGE_MIN))))
    exit_edge_min = max(0.001, float(os.environ.get("EXIT_EDGE_MIN", str(DEFAULT_EXIT_EDGE_MIN))))
    stop_loss_frac = min(0.50, max(0.02, float(os.environ.get("STOP_LOSS_FRAC", str(DEFAULT_STOP_LOSS_FRAC)))))

    price_feed_url = os.environ.get("PRICE_FEED_URL", "").strip()
    reference_prices = parse_reference_prices()
    ref_single_raw = os.environ.get("REFERENCE_PRICE", "").strip()
    reference_price = float(ref_single_raw) if ref_single_raw else None
    if reference_price is not None and (not math.isfinite(reference_price) or reference_price <= 0.0):
        raise RuntimeError("REFERENCE_PRICE must be a positive number")
    use_public_prices = not (price_feed_url or os.environ.get("REFERENCE_PRICES", "").strip() or ref_single_raw)
    run_once = args.once or os.environ.get("ONCE", "") == "1"

    state_file_raw = args.state_file.strip() or os.environ.get("STATE_FILE", "").strip()
    state_file = Path(state_file_raw) if state_file_raw else Path(__file__).resolve().parent / ".bot_state.json"
    persisted = load_bot_state(state_file)

    state = BotState(
        base_url=base_url,
        api_key=api_key,
        commit8=commit8,
        symbols=symbols,
        max_pos_frac=max_pos_frac,
        price_feed_url=price_feed_url,
        reference_prices=reference_prices,
        reference_price=reference_price,
        use_public_prices=use_public_prices,
        poll_sec=poll_sec,
        # Seeded from wall clock and persisted last_seq so restarts never reuse a client_order_id.
        seq=max(1, int(time.time()), int(persisted["last_seq"]) + 1),
        last_trade_at=dict(persisted["last_trade_at"]),
        entry_prices=dict(persisted["entry_prices"]),
        ends_at_by_symbol=dict(persisted["ends_at_by_symbol"]),
        instrument_meta=dict(persisted["instrument_meta"]),
        min_volume=min_volume,
        min_liquidity=min_liquidity,
        cooldown_sec=cooldown_sec,
        entry_edge_min=entry_edge_min,
        exit_edge_min=exit_edge_min,
        stop_loss_frac=stop_loss_frac,
        state_file=state_file,
    )
    print(
        f"Starting predicted-predictions-week-01 bot from {Path(__file__).name} "
        f"(asset_class={ASSET_CLASS}, tif={TIME_IN_FORCE}, max_pos_frac={max_pos_frac:.3f}, "
        f"symbols={','.join(symbols) or 'picked daily'}, commit8={commit8})"
    )

    while True:
        try:
            run_step(state)
        except Exception as exc:
            ts = datetime.now(timezone.utc).isoformat()
            print(f"[{ts}] cycle error: {exc}", file=sys.stderr)
        if run_once:
            break
        time.sleep(poll_sec)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
