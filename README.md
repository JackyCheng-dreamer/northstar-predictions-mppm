# northstar-predictions-mppm

[![make.fun · predicted-predictions-week-01](https://make.fun/badge/predicted-predictions-week-01.svg)](https://make.fun/bounty/predicted-predictions-week-01?utm_source=github&utm_medium=readme&utm_campaign=predicted-predictions-week-01)
[![rank](https://make.fun/badge/predicted-predictions-week-01/JackyCheng-dreamer/northstar-predictions-mppm/rank.svg)](https://make.fun/bounty/predicted-predictions-week-01/leaderboard?utm_source=github&utm_medium=readme&utm_campaign=predicted-predictions-week-01)
[![reward](https://make.fun/badge/predicted-predictions-week-01/JackyCheng-dreamer/northstar-predictions-mppm/reward.svg)](https://make.fun/bounty/predicted-predictions-week-01?utm_source=github&utm_medium=readme&utm_campaign=predicted-predictions-week-01)

Entry for [predicted-predictions-week-01](https://make.fun/bounty/predicted-predictions-week-01) on make.fun. `python/main.py` runs a stdlib-only Python 3.13 v3.2 dual-engine prediction-market trader targeting annualized `MPPM(gamma=10)` across both `_YES.POLYMARKET` and `_NO.POLYMARKET` contracts using the exact `0.05 * p * (1 - p)` taker fee model:

- **Engine 1 (Primary) — Near-Resolution Certainty Carry (v3.2 Maker/Taker):** selects liquid contracts resolving inside the race window (`0.25h–90h`, `<= 2027-01-02T22:45:00Z` to roll Jan-1 settled cash into Jan-2 expiries) with `0.895 <= best_ask <= 0.997`, `spread <= 0.012`, `near_ask_usd >= $300`, `near_bid_usd >= $800`, and `net_yield >= +25 bps` after fees. Uses `type="market"` only when exposure `< 94%`, `spread <= 0.002`, and instant mark-to-book drag `<= 45 bps`; otherwise posts passive non-crossing `type="limit"` buys (`limit_price` + `qty`, aligned to instrument increments via pure `Decimal`). When cumulative total exposure `>= 94%`, strictly forces passive maker-only `type="limit"` buys at `best_bid` (never crossing `best_ask`, never market orders). Queries `/v1/orders?status=open&limit=500`, retains competitive resting bids for up to `2700s` (45 min) to preserve FIFO queue priority (cancelling only past `2700s`, on `> 0.015` drift from `best_bid`, or missing quote, while strictly never cancelling `mf1:` bind orders), persists `422 close_only` rejections per symbol to stop retry storms (while keeping emergency exits active), deduplicates open buys, handles `422 volume_cap` with a one-shot `0.95 * max_qty` downsize + cooldown, and holds cleanly to `$1.00` zero-fee settlement unless a thesis-break emergency stop (`type="market"`, `best_bid <= min(avg_cost - 0.065, 0.88)`) fires.
- **Engine 2 (Secondary, disabled by default) — Seeded Deep-Book Mean-Reversion:** new entries are gated OFF by default (`ENABLE_MR_NEW_ENTRIES=0`) so unlocked Jan-1 cash never chases wide-spread `2027–2028` contracts via market orders; set `ENABLE_MR_NEW_ENTRIES=1` to re-enable (existing position exits/stops remain active).
- **Risk, resilience & attribution:** `<= 98.5%` total exposure (`passive_only >= 94%`), real `cash` priority with `0.99` fee cushion, `<= 9.2%` default / `9.5%` hard cap per contract, `<= 19%` per `event_id` (up to `3` picks/event, `22` total picks refreshed every `600s`), anti-hedging per `market_stem`, OpenAPI `avg_cost` parsing, `SIGHUP` ignore handler for detached daemons, atomic state persistence, `--once` CLI support, and `100%` `mf1.<commit8>.<n>` order tagging.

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
