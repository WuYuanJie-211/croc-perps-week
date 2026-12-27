# Crocodile Perps Week

[![make.fun](https://make.fun/badge/predicted-perps-week-01.svg)](https://make.fun/bounty/predicted-perps-week-01)
[![rank](https://make.fun/badge/predicted-perps-week-01/WuYuanJie-211/croc-perps-week/rank.svg)](https://make.fun/bounty/predicted-perps-week-01)
[![reward](https://make.fun/badge/predicted-perps-week-01/WuYuanJie-211/croc-perps-week/reward.svg)](https://make.fun/bounty/predicted-perps-week-01)

A low-leverage BTC/ETH/SOL perpetual trend bot for the predicted.gg
one-week race. MPPM with gamma=10 punishes variance hard, so the bot
trades small and protects the downside first.

## Strategy

- Signal: 15-minute EMA(9/26) cross per coin, only taken when the
  1-hour EMA(12/36) trend agrees. Long, short, or flat.
- Size: about 8% of equity notional per symbol, 24% total cap, so
  effective leverage stays below 1x (rule caps are 25% per order, 5x).
- Per-position: 1.2% adverse move stops out; +2% takes half off and
  trails the rest with a stop above cost.
- Portfolio: -1.2% on the day flattens for the day; -2.5% total
  flattens and halts; +3% halves the size cap; +5% flattens and locks
  the week. No new entries in the last 6 hours, flat 30 minutes
  before the deadline.
- Prices: Hyperliquid public API (no key). Account and positions:
  predicted.gg API. Orders carry `mf1.<commit8>.<n>` tags.

## Run

Sandbox entrypoint `main.py` copies `PREDICTED.json` to
`/output/PREDICTED.json`. The live bot is `bot.py` (pure standard
library), run on the entrant's own machine:

```sh
CT_API_KEY=<agent key> COMMIT8=<submitted commit first 8 hex> \
BOT_STATE_DIR=~/croc-perps-week-state python3 bot.py
```

Optional env: `DRY_RUN=1` (decisions only, no orders),
`DEADLINE_ISO`, `TICK_SECONDS`, `CT_API_URL`. State, heartbeat and
the single-instance lock live in `BOT_STATE_DIR`, outside the repo.

## Risk notes

- Funding accrues hourly on open perps; at this size it is a small
  drag/credit, tracked via the per-tick equity delta in the log.
- A signal flip or a faded signal only exits after a one-hour minimum
  hold, and orders are capped per day, to avoid churn fees.
- If fills are still below the race floor by day four, the bot opens
  small upkeep positions so the entry stays valid without gambling.
- The bot never trades spot (the one resting bind order in
  `PREDICTED.json` never fills) and reconciles positions after every
  order before placing the next one.
