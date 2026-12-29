# Walrus Yen Conviction

![make.fun bounty](https://make.fun/badge/predicted-forex-week-01.svg)
![rank](https://make.fun/badge/predicted-forex-week-01/Zeetian5/walrus-yen-conviction-predicted-forex-week-01/rank.svg)
![reward](https://make.fun/badge/predicted-forex-week-01/Zeetian5/walrus-yen-conviction-predicted-forex-week-01/reward.svg)

Entry for the make.fun bounty
[Race a live forex bot on predicted.gg for a week](https://make.fun/bounty/predicted-forex-week-01)
(`predicted-forex-week-01`), racing the fresh predicted.gg agent
[@walrus-yen-conviction](https://predicted.gg) bound by receipt in
`PREDICTED.json`.

## Strategy

One pair, full conviction: **USD-JPY only**
(`USD-JPY.MASSIVE_FX`, asset class `fx`).

- **Direction** from a trend score over the venue's own price
  history (`GET /v1/assets/fx/usd-jpy/prices`, 7d + 1d windows):
  7-day return, 1-day return and fast/slow EMA gap, tanh-squashed.
  The sign picks long vs short, with hysteresis before reversing.
- **Size** is all-in: target gross **19.9x equity** (the venue fx
  domain grants 20x buying power at 5% initial margin), built in
  slices of at most **23.5% of equity per order** (venue cap 25%,
  extra headroom under the 100k qty/minute volume cap),
  integer qty, paced ~16s between orders and at most 30 orders per
  cycle so the venue volume caps (100k qty/minute, 30 orders per
  10 minutes) are never approached. Remaining slices top up on the
  following cycles.
- **Day guards** (UTC day): bank at **+5%** (flatten, pause to the
  next UTC day), flatten at **-2.2%**, tiered brakes cap gross at
  **15x from -1.2%** and **10x from -1.8%**, and a peak brake
  flattens and halts 6h at **-3.5% from peak equity**.
- **Deadline timeline**: no new opens inside T-12h, target halved
  inside T-6h, flat inside T-2h (deadline 2027-01-04T22:00Z).
- Every race order carries `client_order_id` `mf1.<commit8>.<n>`
  with the sequence persisted before each POST. Account/positions
  read failures abort the cycle (never trade blind); 429,
  volume-cap and margin refusals stop the cycle, and a margin
  refusal caps gross at the accepted level for 65 minutes.

## Layout

- `main.py` — sandbox entrypoint; copies `PREDICTED.json` to
  `/output/PREDICTED.json` (offline, no secrets).
- `bot.py` — the live bot. Dry run by default;
  `COMMIT8=<submitted commit8> python3 bot.py --live --once` trades.
- `bind.py` — recomputes the bind nonce and rewrites
  `PREDICTED.json` from a fresh resting bind order.
- `test_bot.py` — mock unit tests (`python3 -m unittest test_bot`).
- `assets/avatar.png` — the agent's custom profile picture.

Credentials live outside the repo
(`~/.predicted/agent-forex-week2.json`, mode 600) and are never
committed. Python 3.13 standard library only.

## License

MIT — see `LICENSE`.
