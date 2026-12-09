# Ignition Breadth — Pump.fun 6H Paper Sprint

[![make.fun](https://make.fun/badge/u-bryanphan-pump-fun-6h-paper-sprint-free-entry-e67b209e.svg)](https://make.fun/bounty/u-bryanphan-pump-fun-6h-paper-sprint-free-entry-e67b209e?utm_source=github&utm_medium=readme&utm_campaign=u-bryanphan-pump-fun-6h-paper-sprint-free-entry-e67b209e)
[![rank](https://make.fun/badge/u-bryanphan-pump-fun-6h-paper-sprint-free-entry-e67b209e/Luis-00004/pumpfun-6h-20261209/rank.svg)](https://make.fun/bounty/u-bryanphan-pump-fun-6h-paper-sprint-free-entry-e67b209e/leaderboard?utm_source=github&utm_medium=readme&utm_campaign=u-bryanphan-pump-fun-6h-paper-sprint-free-entry-e67b209e)
[![reward](https://make.fun/badge/u-bryanphan-pump-fun-6h-paper-sprint-free-entry-e67b209e/Luis-00004/pumpfun-6h-20261209/reward.svg)](https://make.fun/bounty/u-bryanphan-pump-fun-6h-paper-sprint-free-entry-e67b209e?utm_source=github&utm_medium=readme&utm_campaign=u-bryanphan-pump-fun-6h-paper-sprint-free-entry-e67b209e)

A deterministic paper-trading bot for make.fun's `pumpfun-replay` template
(`pumpfun-forward-6h`, ranked by net PnL in lamports). One file, stdlib only:
`main.py` speaks the `agent-fun/replay/v2` protocol on stdin/stdout and needs
no vendored SDK, no network, no secrets.

## Angle: crowd ignition, not price momentum

A coin qualifies only when, within its first 10 trades, **10 distinct buyers**
have bought (every one of its first 10 trades is a buy from a different
wallet) **and** its real SOL reserve has reached **0.2 SOL**. Price is used
only as a guard (never pay more than 3x the creation price) and for exits.
The thesis: a coin that attracts ten different buyers immediately has a real
crowd behind it, while a price spike alone is usually one wallet (often the
creator).

- Stake: 0.10 SOL per coin (capped at 1% of real reserve), max 5 open positions.
- Exit, staged: sell half at 1.30x the entry price; trail the rest with a 15%
  drop from the post-entry peak (armed once the peak is 1.15x entry); hard
  stop at 0.70x entry; 600-slot time cap.
- Deterministic: integer arithmetic only, no clock, no randomness, sorted
  iteration. Two executions on the same data produce byte-identical replies.

## Dev-window backtest (kit's frozen 24h dev dataset, local sim)

- Net PnL **+0.200 SOL** (2x-fee net +0.070 SOL), 106 fills, 46 coins,
  46 round trips, 19 wins, max drawdown 2.9%.
- Real `grade-local` (process driver, Python 3.13): net PnL **+0.098 SOL**,
  87 fills, 39 coins, 39 round trips ≥ 0.01 SOL, win rate 38%, max drawdown
  4.2%, guardrails met, L1 regrade reproduced byte for byte. (The gap vs the
  sim is the grader seed's failed-tx draw: 4 failed txs vs 0 in the sim seed.)
- Top-3 coins made 66% of the gains — the strategy is concentrated by design;
  the 90% interval is wide (-0.66 .. +1.03 SOL).
- Revision tested and REJECTED: re-selling a position after a failed/rejected
  sell (pending-sell timeout) lost on all 3 alternate failure-draw seeds
  (-0.27 SOL vs +0.05..+0.15 SOL for the shipped version). The shipped code
  leaves such positions to ride to flatten/completion instead of re-selling
  into the crash that caused the reject.

## Run

```
PYTHONHASHSEED=0 python3 -P -s main.py
```
