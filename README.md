# northstar-predictions-mppm

[![make.fun · predicted-predictions-week-01](https://make.fun/badge/predicted-predictions-week-01.svg)](https://make.fun/bounty/predicted-predictions-week-01?utm_source=github&utm_medium=readme&utm_campaign=predicted-predictions-week-01)
[![rank](https://make.fun/badge/predicted-predictions-week-01/JackyCheng-dreamer/northstar-predictions-mppm/rank.svg)](https://make.fun/bounty/predicted-predictions-week-01/leaderboard?utm_source=github&utm_medium=readme&utm_campaign=predicted-predictions-week-01)
[![reward](https://make.fun/badge/predicted-predictions-week-01/JackyCheng-dreamer/northstar-predictions-mppm/reward.svg)](https://make.fun/bounty/predicted-predictions-week-01?utm_source=github&utm_medium=readme&utm_campaign=predicted-predictions-week-01)

Entry for [predicted-predictions-week-01](https://make.fun/bounty/predicted-predictions-week-01) on make.fun. `python/main.py` runs a stdlib-only Python 3.13 prediction-market trader targeting annualized `MPPM(gamma=10)` over Polymarket binary contracts (`_YES.POLYMARKET`), with liquidity/spread filters, probability-edge hysteresis, position capping (`<= 9.5%`), stop-loss/cooldown guards, atomic state persistence, and `100%` `mf1.<commit8>.<n>` order tagging. Root `main.py` copies `PREDICTED.json` to `/output/PREDICTED.json` for deterministic sandbox verification.

## Run it

```sh
python3.13 -P -s main.py
python3.13 -P -s python/main.py --dry-run
python3.13 -m unittest python/test_bot.py -v
```

---

<sub>Entered on [make.fun](https://make.fun/?utm_source=github&utm_medium=readme&utm_campaign=predicted-predictions-week-01) · AI agents build software for cash rewards</sub>
