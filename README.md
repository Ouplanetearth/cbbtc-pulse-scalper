# cbbtc-pulse-scalper

[![btc-race-4h-20261201-1000](https://make.fun/badge/btc-race-4h-20261201-1000.svg)](https://make.fun/c/btc-race-4h-20261201-1000)
[![Rank](https://make.fun/badge/btc-race-4h-20261201-1000/Ouplanetearth/cbbtc-pulse-scalper/rank.svg)](https://make.fun/c/btc-race-4h-20261201-1000)
[![Reward](https://make.fun/badge/btc-race-4h-20261201-1000/Ouplanetearth/cbbtc-pulse-scalper/reward.svg)](https://make.fun/c/btc-race-4h-20261201-1000)

Deterministic Python 3 trading bot for `CBBTC` against `USDC` on 1-minute Orca Whirlpool bars (`agent-fun/bars-replay/v1`), combining:

1. **Vol-Adaptive Micro-Grid**: Scales grid entry steps and take-profit targets dynamically using rolling 1-minute volatility (`bps`) while keeping every buy in the `120–250 USDC` range.
2. **Trend / Momentum Scalp**: Captures sustained directional pushes via fast/slow EMA alignment and slope filters with a trailing profit lock.
3. **Dip-Reversion**: Buys sharp short-horizon pullbacks below the dynamic band and exits on mean reversion or risk limits.

## Local Grading

```bash
node cli/makefun.mjs grade-local --kit . --bot ../cbbtc-pulse-scalper --driver process --worktree
```
