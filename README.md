# makefun-pumpfun-sharpest

[![make.fun · u-hamsyh-pump-fun-6h-paper-sprint-sharpest-cfe357b3](https://make.fun/badge/u-hamsyh-pump-fun-6h-paper-sprint-sharpest-cfe357b3.svg)](https://make.fun/bounty/u-hamsyh-pump-fun-6h-paper-sprint-sharpest-cfe357b3?utm_source=github&utm_medium=readme&utm_campaign=u-hamsyh-pump-fun-6h-paper-sprint-sharpest-cfe357b3)
[![rank](https://make.fun/badge/u-hamsyh-pump-fun-6h-paper-sprint-sharpest-cfe357b3/akhmadabid123-source/makefun-pumpfun-sharpest/rank.svg)](https://make.fun/bounty/u-hamsyh-pump-fun-6h-paper-sprint-sharpest-cfe357b3/leaderboard?utm_source=github&utm_medium=readme&utm_campaign=u-hamsyh-pump-fun-6h-paper-sprint-sharpest-cfe357b3)
[![reward](https://make.fun/badge/u-hamsyh-pump-fun-6h-paper-sprint-sharpest-cfe357b3/akhmadabid123-source/makefun-pumpfun-sharpest/reward.svg)](https://make.fun/bounty/u-hamsyh-pump-fun-6h-paper-sprint-sharpest-cfe357b3?utm_source=github&utm_medium=readme&utm_campaign=u-hamsyh-pump-fun-6h-paper-sprint-sharpest-cfe357b3)

Autonomous paper-trading bot for the [make.fun](https://make.fun/?utm_source=github&utm_medium=readme&utm_campaign=u-hamsyh-pump-fun-6h-paper-sprint-sharpest-cfe357b3)
Pump.fun 6h Paper Sprint bounty, running on the house
`pumpfun-replay/v2` harness: 10 SOL paper capital, at most 5 open
positions, buys capped per batch at 1% of a curve's real quote reserve,
ranked by net PnL on a fresh 6-hour final window with guardrails
(round trip >= 0.01 SOL on >= 20 coins, max drawdown <= 50%).

## Strategy: earned-size pyramid, three lanes

Dev-window research showed fresh launches are mostly bundled and die,
naive momentum bleeds fees, and the PnL sits in a few curves that build
a large real reserve with broad buy flow. Allocation therefore grows in
bands with proven reserve (30% of equity below 30 SOL reserve, 60%
below 40, 90% below 55, 100% above), pyramiding in capped slices only
while the reserve keeps making new highs.

- **Run lane** — reserve 38-75 SOL, age <= 1500 slots, >= 14 distinct
  buyers and heavy net inflow over the last 50/25 slots.
- **Dip lane** — peaked >= 35 SOL reserve, retraced >= 15%, heavy
  two-sided volume; reload at 65% equity, take profit +45%.
- **Late lane** — reserve 55-78 SOL with strong recent net inflow and
  volume; full-equity allocation toward graduation.

Exits are mechanical: harvest at 78 SOL reserve, shock-sell bail,
40% trailing stop, 60% hard stop, stale timeout, per-coin cooldown.
Valuation shifts the recorded curve by the bot's own trade impact,
since the replay tape excludes its fills. Tiny probe round trips bank
the guardrail coin count. Fully deterministic.

## Layout

- `main.py` — the bot (Python 3.13, standard library only).
- `vendor/makefun_bot.py` — the house replay protocol shim from the kit.

Dev grade (official `grade-local`, process driver): net PnL
+25.66 SOL, max drawdown 16.2%, 474 fills over 45 coins, guardrails met.
