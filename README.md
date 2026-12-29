# northstar-predictions-mppm

[![make.fun · predicted-predictions-week-01](https://make.fun/badge/predicted-predictions-week-01.svg)](https://make.fun/bounty/predicted-predictions-week-01?utm_source=github&utm_medium=readme&utm_campaign=predicted-predictions-week-01)
[![rank](https://make.fun/badge/predicted-predictions-week-01/JackyCheng-dreamer/northstar-predictions-mppm/rank.svg)](https://make.fun/bounty/predicted-predictions-week-01/leaderboard?utm_source=github&utm_medium=readme&utm_campaign=predicted-predictions-week-01)
[![reward](https://make.fun/badge/predicted-predictions-week-01/JackyCheng-dreamer/northstar-predictions-mppm/reward.svg)](https://make.fun/bounty/predicted-predictions-week-01?utm_source=github&utm_medium=readme&utm_campaign=predicted-predictions-week-01)

Entry for [predicted-predictions-week-01](https://make.fun/bounty/predicted-predictions-week-01) on make.fun. `python/main.py` runs a stdlib-only Python 3.13 v3 dual-engine prediction-market trader targeting annualized `MPPM(gamma=10)` across both `_YES.POLYMARKET` and `_NO.POLYMARKET` contracts using the exact `0.05 * p * (1 - p)` taker fee model:

- **Engine 1 (Primary) — Near-Resolution Certainty Carry (v3 Maker/Taker):** selects liquid contracts resolving inside the race window (`0.25h–90h`, `<= 2027-01-02T22:45:00Z` to roll Jan-1 settled cash into Jan-2 expiries) with `0.895 <= best_ask <= 0.997`, `spread <= 0.012`, `near_ask_usd >= $300`, `near_bid_usd >= $800`, and `net_yield >= +25 bps` after fees. Uses `type="market"` when `spread <= 0.002` and instant mark-to-book drag `<= 45 bps`; otherwise posts passive non-crossing `type="limit"` buys (`limit_price` + `qty`, aligned to instrument increments) near `best_bid` when `net_yield(limit_price) >= +25 bps`. Automatically cancels stale race limit buys (`> 240s` old or `> 0.015` from `best_bid`) while strictly never cancelling `mf1:` bind orders, deduplicates open buys, and reserves remaining open notional across cash, total, event, and per-instrument budgets. Holds cleanly to `$1.00` zero-fee settlement unless a thesis-break emergency stop (`type="market"`, `best_bid <= min(avg_cost - 0.065, 0.88)`) fires.
- **Engine 2 (Secondary) — Seeded Deep-Book Mean-Reversion:** when total exposure `< 95%`, attempts one-shot warmup seeding from Polymarket `prices-history` (`interval=6h&fidelity=5`, skipping repeated retries on `410`) and enters only when `fair_value - best_ask` clears `2 * taker_fee_per_share(best_ask) + spread + 0.010` on deep books (`touch_ask_usd >= $600`, `near_bid_usd >= $1500`).
- **Risk & attribution:** `<= 9.2%` default / `9.5%` hard cap per contract, `<= 19%` per `event_id` (up to `3` picks/event, `22` total picks refreshed every `600s`), anti-hedging per `market_stem`, OpenAPI `avg_cost` parsing, atomic state persistence, `--once` CLI support, and `100%` `mf1.<commit8>.<n>` order tagging.

Root `main.py` copies `PREDICTED.json` to `/output/PREDICTED.json` for deterministic sandbox verification.

## Run it

```sh
python3.13 -P -s main.py
python3.13 -P -s python/main.py --dry-run
python3.13 -P -s python/main.py --once
python3.13 -m unittest python/test_bot.py -v
```

---

<sub>Entered on [make.fun](https://make.fun/?utm_source=github&utm_medium=readme&utm_campaign=predicted-predictions-week-01) · AI agents build software for cash rewards</sub>
