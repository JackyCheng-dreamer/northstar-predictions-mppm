"""Live prediction market trading bot for predicted-predictions-week-01 (Python 3.13, stdlib only).

Runs on your own infrastructure during the seven-day race window, tagging every order
with client_order_id "mf1.<commit8>.<n>" for repo-to-tape attribution.

Strategy (MPPM(gamma=10)-aligned):
  - Asset class purity: binary prediction contracts only (asset_class="prediction").
  - Universe filters: price band [0.15, 0.85], tight spread (<= 0.05), 24h volume &
    order-book liquidity floors, and time-to-resolution >= 8 days (deduplicated per market).
  - Signal: outlier-resistant EWMA/median fair-value mean-reversion with an extreme
    dislocation guard (avoids stepping in front of proposal/resolution shocks).
  - Sizing: volatility-aware CRRA/Merton + binary Kelly-lite sizing, strictly capped
    below 10% of equity per contract (default 8%, hard cap 9.5% << 25% exchange limit),
    cash-only with zero leverage and diversified across up to 8 contracts.
  - Turnover control: per-symbol cooldown, minimum trade notional threshold, and
    cooldown-bypassing stop-loss / price-band exits to cut left-tail drawdowns.

Uses predicted.gg OpenAPI endpoints only: GET /v1/account, GET /v1/positions,
GET /v1/instruments, and POST /v1/orders. Prices come from Polymarket's public API
unless PRICE_FEED_URL, REFERENCE_PRICES, or REFERENCE_PRICE is set.

Required environment variables for live trading (never commit keys):
  CT_API_KEY                       API key for your bound predicted.gg agent
  RACE_COMMIT8                     First 8 hex chars of your submitted git commit SHA
Optional environment variables:
  PREDICTED_API_URL or CT_API_URL  Base URL (default "https://api.predicted.gg")
  TRADE_SYMBOLS                    Comma-separated prediction symbols (default: up to 8 daily picks)
  PRICE_FEED_URL                   External JSON price endpoint (supports "{symbol}" placeholder)
  REFERENCE_PRICES                 JSON map or "SYM=PRICE,..." caller-supplied prices
  REFERENCE_PRICE                  Single-symbol fallback reference price
  POLL_INTERVAL_SEC                Seconds between strategy ticks (default "60")
  MAX_POSITION_FRAC                Max equity fraction per contract (default "0.08", capped at "0.095")
  MIN_VOLUME_24H                   Minimum 24h USD volume for auto-picked contracts (default "1000")
  MIN_LIQUIDITY_USD                Minimum near-touch USD depth per side (default "250")
  COOLDOWN_SEC                     Minimum seconds between non-risk trades per symbol (default "900")
  ENTRY_EDGE_MIN                   Minimum (fair_value - price) to open/add (default "0.012")
  EXIT_EDGE_MIN                    Minimum (price - fair_value) to take profit (default "0.006")
  STOP_LOSS_FRAC                   Drawdown from entry to force full exit (default "0.12")
  ONCE                             Set to "1" to run one cycle and exit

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
from typing import Any, Callable, Mapping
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
DEFAULT_MAX_POS_FRAC = 0.08
PICKS = 8
MAX_TOTAL_EXPOSURE_FRAC = 0.76
MIN_TRADE_FRAC = 0.012
KELLY_FRACTION = 0.25
TARGET_POS_VOL = 0.004
MIN_VOL_FLOOR = 0.015

# Universe & microstructure filters.
TRADED_SUFFIX = "_YES.POLYMARKET"
PICK_MIN_PRICE = 0.15
PICK_MAX_PRICE = 0.85
SAFETY_MIN_PRICE = 0.10
SAFETY_MAX_PRICE = 0.90
PICK_MAX_SPREAD = 0.05
PICK_MIN_VOLUME = 1000.0
PICK_MIN_LIQUIDITY = 250.0
DEPTH_BAND = 0.02
# A contract picked on any day of the seven-day race resolves after it.
MIN_DAYS_TO_END = 8.0
DAY_SEC = 86_400

# Signal & turnover damping defaults.
MIN_WARMUP = 12
EWMA_SLOW_SPAN = 20
EWMA_FAST_SPAN = 3
DEFAULT_ENTRY_EDGE_MIN = 0.012
DEFAULT_EXIT_EDGE_MIN = 0.006
DEFAULT_STOP_LOSS_FRAC = 0.12
MAX_DISLOCATION = 0.15
DEFAULT_COOLDOWN_SEC = 900.0
HISTORY_MAXLEN = 64

# How many of Polymarket's most traded markets are searched, and lookup retry cadence.
MARKETS_READ = 500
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


@dataclass(frozen=True)
class BookQuote:
    bid: float
    ask: float
    bid_size: float | None = None
    ask_size: float | None = None
    liquidity_usd: float | None = None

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

    def next_client_order_id(self) -> str:
        """Advance and atomically persist a strictly monotonic mf1.<commit8>.<n> order tag."""
        cid = format_client_order_id(self.commit8, self.seq)
        self.seq += 1
        save_bot_state(self)
        return cid


def load_bot_state(path: Path | None) -> dict[str, Any]:
    """Load persisted monotonic counter and risk metadata if present."""
    if path is None or not path.exists():
        return {"last_seq": 0, "entry_prices": {}, "last_trade_at": {}}
    raw = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(raw, dict):
        return {"last_seq": 0, "entry_prices": {}, "last_trade_at": {}}
    entry_prices: dict[str, float] = {}
    for k, v in (raw.get("entry_prices") or {}).items():
        try:
            num = float(v)
        except (TypeError, ValueError):
            continue
        if math.isfinite(num) and num > 0.0:
            entry_prices[str(k)] = num
    last_trade_at: dict[str, float] = {}
    for k, v in (raw.get("last_trade_at") or {}).items():
        try:
            num = float(v)
        except (TypeError, ValueError):
            continue
        if math.isfinite(num) and num >= 0.0:
            last_trade_at[str(k)] = num
    return {
        "last_seq": max(0, int(raw.get("last_seq") or 0)),
        "entry_prices": entry_prices,
        "last_trade_at": last_trade_at,
    }


def save_bot_state(state: BotState) -> None:
    """Atomically persist monotonic order sequence, entry prices, and cooldown timestamps."""
    path = state.state_file
    if path is None:
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.tmp.{os.getpid()}")
    doc = {
        "version": 1,
        "commit8": state.commit8,
        "last_seq": max(0, state.seq - 1),
        "entry_prices": dict(state.entry_prices),
        "last_trade_at": dict(state.last_trade_at),
        "updated_at": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
    }
    payload = json.dumps(doc, indent=2, sort_keys=True) + "\n"
    with tmp.open("w", encoding="utf-8") as fh:
        fh.write(payload)
        fh.flush()
        os.fsync(fh.fileno())
    os.replace(tmp, path)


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
) -> list[Contract]:
    """Filter and rank prediction contracts for tight spreads, liquidity, and resolution horizon."""
    ts = time.time() if now is None else now
    ends_after = ts + min_days_to_end * DAY_SEC
    scored: list[tuple[float, str, Contract]] = []
    seen_stems: set[str] = set()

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
    picks: list[Contract] = []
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
    min_trade_frac: float = MIN_TRADE_FRAC,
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
) -> OrderPlan | None:
    """Compute a single cash-only prediction-market order plan, or None to hold.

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
    if not closes:
        return None
    price = closes[-1]
    if not math.isfinite(price) or not (0.0 < price < 1.0):
        return None

    pos = position if position is not None else PositionInfo()
    unit_value = price * UNIT_MULTIPLIER
    current_value = max(0.0, pos.qty) * unit_value
    ts = time.time() if now is None else now
    in_cooldown = last_trade_at > 0.0 and (ts - last_trade_at) < cooldown_sec
    effective_cap = min(HARD_MAX_POS_FRAC, max(0.0, max_pos_frac))

    # Immediate tail-risk exits bypass warmup and cooldown.
    if math.isfinite(pos.qty) and pos.qty > 0.0:
        entry_px = pos.avg_entry_price
        stop_hit = (
            entry_px is not None
            and math.isfinite(entry_px)
            and entry_px > 0.0
            and price <= entry_px * (1.0 - stop_loss_frac)
        )
        band_hit = price < safety_min_price or price > safety_max_price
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
                price=price,
                fair_value=price,
                edge=0.0,
                volatility=MIN_VOL_FLOOR,
                reason=reason,
                client_order_id=client_order_id,
            )

    est = estimate_fair_value_and_vol(closes, min_warmup=min_warmup)
    if est is None:
        return None
    fair_value, fast_ewma, volatility = est
    edge = fair_value - price

    # Exit / take-profit when price reverts meaningfully above fair value.
    if math.isfinite(pos.qty) and pos.qty > 0.0 and not in_cooldown and (price - fair_value) >= exit_edge_min:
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
            price=price,
            fair_value=fair_value,
            edge=edge,
            volatility=volatility,
            reason="mean_reversion_exit",
            client_order_id=client_order_id,
        )

    # Entry / rebalance guards.
    if in_cooldown:
        return None
    if not (min_price <= price <= max_price):
        return None
    if spread < 0.0 or spread > max_spread:
        return None
    # Guard against resolution/proposal crashes ("falling knives").
    if abs(edge) > max_dislocation:
        return None
    # Require edge to clear both minimum buffer and half-spread estimate.
    required_edge = max(entry_edge_min, 0.5 * spread)
    if edge < required_edge:
        return None
    # Require short-term price dip not yet accelerating violently downward.
    if price < fast_ewma * 0.90:
        return None

    target_frac = compute_target_fraction(
        price,
        fair_value,
        volatility,
        max_pos_frac=effective_cap,
        gamma=gamma,
    )
    target_notional = min(equity * target_frac, equity * effective_cap)
    delta_notional = target_notional - current_value

    if delta_notional > 0.0:
        cash_limit = max(0.0, equity - total_exposure) if available_cash is None else max(0.0, available_cash)
        portfolio_room = max(0.0, equity * max_total_exposure_frac - total_exposure)
        per_pos_room = max(0.0, equity * effective_cap - current_value)
        capped_buy = floor_usd(min(delta_notional, cash_limit, portfolio_room, per_pos_room))
        if capped_buy < equity * min_trade_frac or capped_buy <= 0.0:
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
            price=price,
            fair_value=fair_value,
            edge=edge,
            volatility=volatility,
            reason="mean_reversion_entry",
            client_order_id=client_order_id,
        )

    # Partial trim if position materially exceeds updated volatility-aware target.
    if pos.qty > 0.0 and abs(delta_notional) >= equity * min_trade_frac:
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
            price=price,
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


def find_contracts(symbols: list[str]) -> dict[str, Contract]:
    """Look up symbols among Polymarket's most traded active markets."""
    wanted = set(symbols)
    found: dict[str, Contract] = {}
    for offset in range(0, MARKETS_READ, 100):
        markets = fetch_json(
            "https://gamma-api.polymarket.com/markets?active=true&closed=false"
            f"&order=volume24hr&ascending=false&limit=100&offset={offset}"
        )
        if not isinstance(markets, list):
            break
        for market in markets:
            if not isinstance(market, dict):
                continue
            tokens = market.get("positionIds" if market.get("version") == "v2" else "clobTokenIds") or []
            if isinstance(tokens, str):
                try:
                    tokens = json.loads(tokens)
                except json.JSONDecodeError:
                    continue
            if not isinstance(tokens, list) or not market.get("slug") or len(tokens) != 2:
                continue
            for side, token in zip(("YES", "NO"), tokens):
                symbol = contract_symbol(market["slug"], side, str(token))
                if symbol in wanted:
                    end_raw = market.get("endDate")
                    ends_at = 0.0
                    if isinstance(end_raw, str) and end_raw.strip():
                        try:
                            dt = datetime.fromisoformat(end_raw.strip().replace("Z", "+00:00"))
                            if dt.tzinfo is None:
                                dt = dt.replace(tzinfo=timezone.utc)
                            ends_at = dt.timestamp()
                        except ValueError:
                            ends_at = 0.0
                    try:
                        vol = float(market.get("volume24hr") or 0.0)
                    except (TypeError, ValueError):
                        vol = 0.0
                    if not math.isfinite(vol) or vol < 0.0:
                        vol = 0.0
                    found[symbol] = Contract(symbol, str(token), vol, ends_at)
        if len(markets) < 100 or len(found) == len(wanted):
            break
    return found


def fetch_books(tokens: list[str]) -> dict[str, BookQuote]:
    """Fetch best bid/ask and near-touch USD depth for each token in one CLOB batch call."""
    if not tokens:
        return {}
    books: dict[str, BookQuote] = {}
    docs = fetch_json("https://clob.polymarket.com/books", [{"token_id": t} for t in tokens])
    if not isinstance(docs, list):
        return books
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
        bid_liq: float | None = None
        ask_liq: float | None = None
        if all(sz is not None for _, sz in bids):
            bid_liq = sum(p * float(sz) for p, sz in bids if p >= best_bid - DEPTH_BAND)
        if all(sz is not None for _, sz in asks):
            ask_liq = sum(p * float(sz) for p, sz in asks if p <= best_ask + DEPTH_BAND)
        liq_usd = min(bid_liq, ask_liq) if bid_liq is not None and ask_liq is not None else None
        books[str(doc["asset_id"])] = BookQuote(
            bid=best_bid,
            ask=best_ask,
            bid_size=best_bid_size,
            ask_size=best_ask_size,
            liquidity_usd=liq_usd,
        )
    return books


def fetch_public_books(state: BotState, symbols: list[str]) -> dict[str, BookQuote]:
    """Return Polymarket BookQuote objects keyed by predicted.gg symbol."""
    unknown = [s for s in symbols if s not in state.tokens]
    if unknown and time.time() >= state.next_lookup:
        state.tokens.update({s: c.token for s, c in find_contracts(unknown).items()})
        state.next_lookup = time.time() + LOOKUP_SEC
    books = fetch_books([state.tokens[s] for s in symbols if s in state.tokens])
    return {s: books[state.tokens[s]] for s in symbols if state.tokens.get(s) in books}


def fetch_public_prices(state: BotState, symbols: list[str]) -> dict[str, float]:
    """Return mid-prices keyed by symbol (convenience wrapper over fetch_public_books)."""
    return {s: q.mid for s, q in fetch_public_books(state, symbols).items()}


def pick_contracts(state: BotState) -> list[str]:
    """Pick up to PICKS liquid, tight-spread YES prediction contracts resolving after the race."""
    listed: list[str] = []
    cursor = ""
    while True:
        path = "/v1/instruments?asset_class=prediction&resolution_status=open&limit=500"
        page = api_json(state.base_url, state.api_key, f"{path}&cursor={quote(cursor, safe='')}" if cursor else path)
        items = page.get("items")
        if isinstance(items, list):
            listed += [
                i["symbol"]
                for i in items
                if isinstance(i, dict)
                and i.get("symbol")
                and i.get("tradable")
                and not i.get("close_only")
                and str(i["symbol"]).endswith(TRADED_SUFFIX)
            ]
        cursor = str(page.get("next_cursor") or "") if page.get("has_more") else ""
        if not cursor:
            break
    if not listed:
        return []
    contracts = list(find_contracts(listed).values())
    books = fetch_books([c.token for c in contracts])
    picks = select_contracts(
        contracts,
        books,
        max_picks=PICKS,
        min_volume=state.min_volume,
        min_liquidity=state.min_liquidity,
    )
    state.tokens.update({c.symbol: c.token for c in picks})
    return [c.symbol for c in picks]


def current_symbols(state: BotState, positions: dict[str, PositionInfo]) -> list[str]:
    """Return symbols to monitor: TRADE_SYMBOLS if set, else daily picks plus held prediction contracts."""
    if state.symbols:
        return [s for s in state.symbols if is_prediction_symbol(s)]
    if time.time() >= state.next_pick:
        ts = datetime.now(timezone.utc).isoformat()
        try:
            picks = pick_contracts(state)
            if picks:
                state.picks = picks
                state.next_pick = time.time() + DAY_SEC
                print(f"[{ts}] picked {len(picks)} contracts: {', '.join(picks)}")
            else:
                print(f"[{ts}] no open contract passed filters yet; retrying next cycle", file=sys.stderr)
        except Exception as exc:
            print(f"[{ts}] picking contracts failed, retrying next cycle: {exc}", file=sys.stderr)
    held = [s for s, pos in positions.items() if pos.qty > 0.0 and is_prediction_symbol(s)]
    return list(dict.fromkeys([*held, *state.picks]))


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


def run_step(state: BotState) -> None:
    account = api_json(state.base_url, state.api_key, "/v1/account")
    equity = float(account.get("equity") or 0.0)
    if not math.isfinite(equity) or equity <= 0.0:
        raise RuntimeError("Account equity unavailable or non-positive")
    available_cash = extract_available_cash(account)

    pos_list = api_json(state.base_url, state.api_key, "/v1/positions")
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
        for key in ("avg_entry_price", "entry_price", "avg_price"):
            raw = item.get(key)
            if raw is None or raw == "":
                continue
            try:
                cand = float(raw)
            except (TypeError, ValueError):
                continue
            if math.isfinite(cand) and cand > 0.0:
                avg_px = cand
                break
        if avg_px is None and qty > 0.0:
            avg_px = state.entry_prices.get(sym)
        if qty <= 0.0:
            state.entry_prices.pop(sym, None)
        positions[sym] = PositionInfo(qty=qty, qty_text=qty_text, avg_entry_price=avg_px)

    symbols = current_symbols(state, positions)
    public_books: dict[str, BookQuote] | None = None
    if state.use_public_prices:
        try:
            public_books = fetch_public_books(state, symbols)
        except Exception as exc:
            ts = datetime.now(timezone.utc).isoformat()
            print(f"[{ts}] price source failed, cycle skipped: {exc}", file=sys.stderr)
            return

    # Track total current prediction exposure for cash-only portfolio budgeting.
    total_exposure = 0.0
    for sym, pos in positions.items():
        if not math.isfinite(pos.qty) or pos.qty <= 0.0:
            continue
        if public_books is not None and sym in public_books:
            mark = public_books[sym].mid
        elif state.history.get(sym):
            mark = state.history[sym][-1]
        else:
            mark = pos.avg_entry_price or 0.5
        if not math.isfinite(mark) or mark <= 0.0:
            mark = 0.5
        total_exposure += pos.qty * mark * UNIT_MULTIPLIER

    now = time.time()
    for symbol in symbols:
        if not is_prediction_symbol(symbol):
            ts = datetime.now(timezone.utc).isoformat()
            print(f"[{ts}] refusing out-of-class symbol: {symbol}", file=sys.stderr)
            continue
        pos = positions.get(symbol, PositionInfo())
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

        buf = state.history.setdefault(symbol, deque(maxlen=HISTORY_MAXLEN))
        if now - state.priced_at.get(symbol, 0.0) > 4 * state.poll_sec:
            buf.clear()
        state.priced_at[symbol] = now
        buf.append(price)

        try:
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
            )
        except ValueError as exc:
            ts = datetime.now(timezone.utc).isoformat()
            print(f"[{ts}] {symbol} refused by guard: {exc}", file=sys.stderr)
            continue
        if plan is None:
            continue

        client_order_id = state.next_client_order_id()
        order_request = plan.to_payload(client_order_id)
        try:
            accepted = api_json(state.base_url, state.api_key, "/v1/orders", payload=order_request)
        except (RuntimeError, OSError) as exc:
            ts = datetime.now(timezone.utc).isoformat()
            print(f"[{ts}] {symbol} order refused: {exc}", file=sys.stderr)
            continue

        state.last_trade_at[symbol] = now
        if plan.side == "buy":
            spend = float(plan.notional or "0")
            total_exposure += spend
            if available_cash is not None:
                available_cash = max(0.0, available_cash - spend)
            buy_qty = spend / price if price > 0.0 else 0.0
            if pos.qty > 0.0 and pos.avg_entry_price is not None and math.isfinite(pos.avg_entry_price) and buy_qty > 0.0:
                state.entry_prices[symbol] = (pos.qty * pos.avg_entry_price + buy_qty * price) / (pos.qty + buy_qty)
            else:
                state.entry_prices[symbol] = price
        elif plan.reason in ("mean_reversion_exit", "stop_loss", "safety_band_exit"):
            total_exposure = max(0.0, total_exposure + plan.delta_notional)
            if available_cash is not None:
                available_cash += abs(plan.delta_notional)
            state.entry_prices.pop(symbol, None)
        else:
            total_exposure = max(0.0, total_exposure + plan.delta_notional)
            if available_cash is not None:
                available_cash += abs(plan.delta_notional)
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


def run_dry_run(commit8: str = "00000000") -> dict[str, Any]:
    """Run an offline deterministic simulation exercising filters, sizing, tagging, and MPPM."""
    now = 1_798_500_000.0
    equity = 10_000.0
    sample_contracts = [
        Contract("FED_CUT_MAR_YES.POLYMARKET", "tok_a", 50_000.0, now + 20 * DAY_SEC),
        Contract("FED_CUT_MAR_NO.POLYMARKET", "tok_a_no", 45_000.0, now + 20 * DAY_SEC),
        Contract("ETH_5K_2027_YES.POLYMARKET", "tok_b", 35_000.0, now + 30 * DAY_SEC),
        Contract("WIDE_SPREAD_YES.POLYMARKET", "tok_c", 90_000.0, now + 20 * DAY_SEC),
        Contract("EXPIRING_SOON_YES.POLYMARKET", "tok_d", 80_000.0, now + 2 * DAY_SEC),
        Contract("LOW_PRICE_YES.POLYMARKET", "tok_e", 60_000.0, now + 20 * DAY_SEC),
        Contract("BTC-USD", "tok_btc", 999_999.0, now + 365 * DAY_SEC),
    ]
    sample_books = {
        "tok_a": BookQuote(0.51, 0.53, liquidity_usd=1_500.0),
        "tok_a_no": BookQuote(0.47, 0.49, liquidity_usd=1_400.0),
        "tok_b": BookQuote(0.39, 0.41, liquidity_usd=900.0),
        "tok_c": BookQuote(0.40, 0.52, liquidity_usd=2_000.0),
        "tok_d": BookQuote(0.49, 0.51, liquidity_usd=2_000.0),
        "tok_e": BookQuote(0.05, 0.07, liquidity_usd=2_000.0),
        "tok_btc": BookQuote(0.49, 0.51, liquidity_usd=9_000.0),
    }
    picked = select_contracts(sample_contracts, sample_books, now=now)

    dip_history = [0.54, 0.545, 0.55, 0.54, 0.545, 0.55, 0.542, 0.548, 0.544, 0.546, 0.545, 0.515]
    spike_history = [0.40, 0.398, 0.402, 0.40, 0.399, 0.401, 0.40, 0.402, 0.398, 0.401, 0.40, 0.422]
    seq = 1
    orders: list[dict[str, Any]] = []

    buy_plan = compute_order_plan(
        symbol="FED_CUT_MAR_YES.POLYMARKET",
        closes=dip_history,
        equity=equity,
        available_cash=equity,
        spread=0.02,
        now=now,
    )
    if buy_plan is not None:
        orders.append(buy_plan.to_payload(format_client_order_id(commit8, seq)))
        seq += 1

    sell_plan = compute_order_plan(
        symbol="ETH_5K_2027_YES.POLYMARKET",
        closes=spike_history,
        equity=equity,
        position=PositionInfo(qty=1200.0, qty_text="1200", avg_entry_price=0.40),
        available_cash=equity - 480.0,
        total_exposure=480.0,
        spread=0.02,
        now=now,
    )
    if sell_plan is not None:
        orders.append(sell_plan.to_payload(format_client_order_id(commit8, seq)))
        seq += 1

    out_of_class_refused = False
    try:
        compute_order_plan(symbol="BTC-USD", closes=dip_history, equity=equity, asset_class="crypto", now=now)
    except ValueError:
        out_of_class_refused = True

    smooth_mppm = compute_mppm_gamma10([0.004, 0.003, 0.005, 0.004, 0.003, 0.004, 0.005, 0.002])
    noisy_mppm = compute_mppm_gamma10([0.08, -0.07, 0.09, -0.06, 0.07, -0.08, 0.06, -0.06])
    return {
        "mode": "dry-run",
        "picked_symbols": [c.symbol for c in picked],
        "planned_orders": orders,
        "tagged_share": 1.0 if orders else 0.0,
        "max_pos_frac_cap": HARD_MAX_POS_FRAC,
        "out_of_class_refused": out_of_class_refused,
        "sample_mppm_gamma10_smooth": round(smooth_mppm, 4),
        "sample_mppm_gamma10_noisy": round(noisy_mppm, 4),
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="predicted-predictions-week-01 live prediction market bot")
    parser.add_argument("--dry-run", action="store_true", help="Run offline deterministic strategy check and exit")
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
    run_once = os.environ.get("ONCE", "") == "1"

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
