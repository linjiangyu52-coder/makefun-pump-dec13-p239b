# Second-Shift Breadth — pump.fun 6h paper replay bot

[![make.fun competition](https://make.fun/badge/u-bryanphan-pump-fun-6h-free-paper-replay-top-c7a42750.svg)](https://make.fun/bounty/u-bryanphan-pump-fun-6h-free-paper-replay-top-c7a42750)
[![rank](https://make.fun/badge/u-bryanphan-pump-fun-6h-free-paper-replay-top-c7a42750/linjiangyu52-coder/makefun-pump-dec13-p239b/rank.svg)](https://make.fun/bounty/u-bryanphan-pump-fun-6h-free-paper-replay-top-c7a42750)
[![reward](https://make.fun/badge/u-bryanphan-pump-fun-6h-free-paper-replay-top-c7a42750/linjiangyu52-coder/makefun-pump-dec13-p239b/reward.svg)](https://make.fun/bounty/u-bryanphan-pump-fun-6h-free-paper-replay-top-c7a42750)

A deterministic paper-trading bot for make.fun's
[Pump.fun 6h Free Paper Replay](https://make.fun/bounty/u-bryanphan-pump-fun-6h-free-paper-replay-top-c7a42750).
Paper money only; no real funds are traded.

## Idea

Ignore the launch frenzy. A coin only becomes interesting once it has
survived its first minutes and its buyer breadth is *still* expanding —
"second shift" buyers arriving after the launch crowd. Entries require
deep-enough real reserves, many distinct buyers with several first-time
buyers in the recent window, buy-dominated recent flow, price holding
near its high, and climbing-but-not-vertical momentum. Winners earn
add-on buys while breadth keeps expanding; exits are a hard stop, a
trailing stop once in profit, a flow flip, and a time stop. A tiny
metronome sleeve keeps the round-trip count on pace for the guardrail
when the main signal is quiet.

## Layout

- `main.py` — the bot (entrypoint, Python 3.13, standard library only)
- `vendor/makefun_bot.py` — the official make.fun replay SDK shim
- `LICENSE` — MIT
