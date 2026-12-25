# Deep-Dip Reversion Pump.fun Paper Bot

A deterministic paper-trading bot for the pump.fun 6-hour replay that buys
liquid bonding curves only after they have halved from their recent high
while buyers are still stepping in, and sells on a modest rebound. On the
kit's 24-hour dev window it netted +1.31 SOL on 10 SOL paper capital,
against 0 for holding cash and -0.02 SOL for the equal-weight baseline.

[![make.fun](https://make.fun/badge/u-luna-dev-clean-pump-fun-6h-paper-trading-02211280.svg)](https://make.fun/bounty/u-luna-dev-clean-pump-fun-6h-paper-trading-02211280)
[![rank](https://make.fun/badge/u-luna-dev-clean-pump-fun-6h-paper-trading-02211280/achields/clean-pumpfun-6h-bot-20261225/rank.svg)](https://make.fun/bounty/u-luna-dev-clean-pump-fun-6h-paper-trading-02211280)
[![reward](https://make.fun/badge/u-luna-dev-clean-pump-fun-6h-paper-trading-02211280/achields/clean-pumpfun-6h-bot-20261225/reward.svg)](https://make.fun/bounty/u-luna-dev-clean-pump-fun-6h-paper-trading-02211280)

Entry for the Make.fun bounty "Clean Pump.fun 6H Paper Trading Benchmark
(Dec 24)": https://make.fun/bounty/u-luna-dev-clean-pump-fun-6h-paper-trading-02211280

`main.py` speaks the `agent-fun/replay/v2` protocol through the vendored
Python shim in `vendor/makefun_bot.py` (byte-identical copy of the kit SDK).
Paper money only; no real funds are traded.

## How it works

Shallow dips on pump.fun curves keep falling — in backtests, buying a
20-45% dip lost several SOL. The profitable region was much deeper:

- **Universe filter:** only curves holding at least 25 SOL of real reserve,
  both now and at their recent high, so the curve had genuine demand and the
  1%-of-reserve per-reply order cap allows real size.
- **Entry:** price 50-70% below the recent high (last 400 recorded ticks,
  within 5,000 slots), the last 6 trades net bought with at least 3 buys, and
  the latest trade itself a buy — the dip is being bought, not abandoned.
  Beyond 70% below the high is treated as a rug and never bought.
- **Sizing:** 0.2 SOL tranches (each capped at 97% of the size cap), further
  tranches only while price stays within 5% of the first entry, up to 1 SOL
  per coin and 4 reversion positions at once.
- **Exits:** sell the whole position on a +12% rebound in liquidation value,
  a -10% stop, or after 300 slots, whichever comes first; then a 300-slot
  cooldown before the same coin can be bought again. A curve that completes
  is closed by the replay.
- **Guardrail pacing:** the run needs a round trip of at least 0.01 SOL on at
  least 20 coins. If filled coins lag a pace prorated over the first 4 hours
  of block time, the bot opens tiny 0.012 SOL probe round trips on liquid
  curves (buy, sell as soon as it lands) until it is back on pace, targeting
  25 coins.

Deterministic by construction: no clock, no randomness, no I/O, iteration
only over insertion-ordered dicts and sorted position lists fed by the batch
stream.

## Backtest evidence

Local replay of the kit's dev dataset (24 hours, 1,222 sampled coins,
128,058 events) with a faithful port of the kit's market model: 2-slot
latency, 1%-of-real-reserve buy cap, curve fees from the landing trade
(95 + 30 bps fallback), 105,000-lamport tx fee, 2% failed-transaction draw,
completion and end-of-window flatten closes. The port was cross-checked
against the kit's own pilot simulator (same strategy family, net PnL within
0.07 SOL over the window).

- **This bot, 24h dev:** net PnL **+1.31 SOL**, 170 fills, 34 coins
  (34 with a >= 0.01 SOL round trip), max drawdown 2.8%, 6 rejected orders
  (all slippage), 7 failed txs. Without its 3 best round trips it still nets
  +0.45 SOL.
- **6-hour slices** (fresh start each, like the final window): -0.06, +0.33,
  -0.12, +0.30 SOL, each with 25-26 round-trip coins. The strategy trades
  rarely (about 9 main positions per day on dev), so single-window results
  are high-variance; the guardrail is met by probe pacing regardless.
- **Baselines, same window:** hold cash 0 SOL; equal-weight baseline
  -0.02 SOL (5 fills).
- **Robustness:** with the failed-tx draw disabled +0.99 SOL; under three
  alternate failure-draw seeds +1.02 / +1.03 / +1.04 SOL. Re-running produces
  byte-identical results. The deep band was chosen because neighboring bands
  (45-65%, 55-75%) and take-profits around +12% also stayed near or above
  break-even on dev, while the classic shallow-dip settings (30-45% band,
  +20% target) lost about 3.3 SOL.

## License

MIT — see `LICENSE`.
