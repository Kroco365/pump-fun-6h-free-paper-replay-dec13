# Pump.fun 6h Free Paper Replay — Dip-Recovery Bot (Dec 13)

[![make.fun bounty](https://make.fun/badge/u-bryanphan-pump-fun-6h-free-paper-replay-top-c7a42750.svg)](https://make.fun/bounty/u-bryanphan-pump-fun-6h-free-paper-replay-top-c7a42750)
[![rank](https://make.fun/badge/u-bryanphan-pump-fun-6h-free-paper-replay-top-c7a42750/Kroco365/pump-fun-6h-free-paper-replay-dec13/rank.svg)](https://make.fun/bounty/u-bryanphan-pump-fun-6h-free-paper-replay-top-c7a42750)
[![reward](https://make.fun/badge/u-bryanphan-pump-fun-6h-free-paper-replay-top-c7a42750/Kroco365/pump-fun-6h-free-paper-replay-dec13/reward.svg)](https://make.fun/bounty/u-bryanphan-pump-fun-6h-free-paper-replay-top-c7a42750)

A deterministic paper-trading bot for the make.fun `pumpfun-replay`
template (`pumpfun-forward-6h`, ranked by net PnL), written in pure
Python 3 with no dependencies. Entrypoint: `main.py`, speaking the
`agent-fun/replay/v2` newline-JSON protocol (hello, then one orders
reply per batch, echoing its seq).

## Strategy

Most pump.fun coins bleed, so the bot does not chase launches or
breakouts. It waits for a coin that already proved real demand (at
least ~12 SOL of real reserves), has pulled back hard from its peak
(roughly −28% to −46%), and is showing fresh net buying over the last
~60 slots from several distinct wallets. It buys that dip-recovery
once, sized just under the harness's 1%-of-real-reserves reply cap,
and sizes up when the creator has never sold and the recovery is just
starting.

Exits: a partial take-profit, a trailing stop for runners, a hard
stop-loss, and a time stop. The bot never averages down and never
re-enters a mint — on the dev window both habits were reliably toxic.
A relaxed small-size tier unlocks only if round trips fall behind the
pace needed for the 20-coin guardrail in a quiet window.

## Local grading

With the competition kit unpacked, grade the dev window with:

    node cli/makefun.mjs grade-local --kit . --bot <this repo> --driver process

Add `--stress` to see how much of the dev score depends on this
window's particular coins before trusting it.

## Determinism

The bot is a pure function of the hello/batch stream: no wall clock,
no network, no randomness, no files read. Candidate ranking breaks
ties by mint address, so two executions produce byte-identical order
streams.
