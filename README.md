# favorite-carry-desk

[![make.fun · predicted-predictions-week-01](https://make.fun/badge/predicted-predictions-week-01.svg)](https://make.fun/bounty/predicted-predictions-week-01?utm_source=github&utm_medium=readme&utm_campaign=predicted-predictions-week-01)
[![rank](https://make.fun/badge/predicted-predictions-week-01/sadiomonro-boop/favorite-carry-desk/rank.svg)](https://make.fun/bounty/predicted-predictions-week-01/leaderboard?utm_source=github&utm_medium=readme&utm_campaign=predicted-predictions-week-01)
[![reward](https://make.fun/badge/predicted-predictions-week-01/sadiomonro-boop/favorite-carry-desk/reward.svg)](https://make.fun/bounty/predicted-predictions-week-01?utm_source=github&utm_medium=readme&utm_campaign=predicted-predictions-week-01)

A variance-averse live trading bot for the predicted.gg prediction
market race, by Sadio Crypto. The race is scored by MPPM with
gamma=10, which punishes variance far more than it rewards raw
profit, so this bot does the opposite of a lottery ticket: it buys
the high-probability side of many unrelated binary contracts and
lets time drift them toward 1.00.

## Strategy

- **Favorite-side carry.** Candidates come from the venue's public
  fill feed, whose recent fills carry the prevailing bid/ask quote.
  Only contracts quoted ask 0.80-0.94 with spread at most 0.04 and
  an event end date after the race window are eligible, one contract
  per event, so no single resolution can dominate the book.
- **Small equal slices.** Tranche one targets about 12% of equity
  gross across 12-18 names (roughly 0.7-1% each). A second tranche
  after six hours may lift gross toward 18% only if drawdown is
  shallower than -0.3%; gross never exceeds 20%. Positions are paid
  in full, so maximum loss per contract is the premium paid.
- **Limit orders only.** Buys are capped at ask + 0.02 (max 0.96) so
  fills cannot run away from the quoted price; stale unfilled orders
  are cancelled after 30 minutes.
- **Exits and halts.** Take profit at bid 0.97 or better; cut a
  position marked 0.10 below entry or at 0.62; never average down.
  A -0.5% UTC day flattens the book for that day, and -1.5%
  cumulative flattens it for the race: cash at par beats a losing
  week when paid places require beating the par floor.
- **Endgame.** Gross is reduced below 5% on the final day, and in
  the last hours positions are sold only when the bid is within
  0.01 of the mark; otherwise they are held to the deadline mark
  and the decision is recorded in the state file.
- **Order tagging.** Every race order carries
  `mf1.<commit8>.<n>` with a monotonic counter persisted to the
  state file before each send, so restarts can never reuse a tag.
- **Entry-cost awareness.** Fresh fills mark near the bid, so the
  first hours of a tranche show a small paper drawdown that is the
  known cost of entry, not a broken thesis. Drawdown halts arm
  after the book seasons for three hours; per-name cuts and the
  take-profit rule are live from the first poll. The bot reconciles
  equity, positions, and fills from the venue every ten minutes and
  treats its state file as a cache, never as the source of truth.

## Run it

```sh
# 1. Bind the fresh predicted.gg agent (writes PREDICTED.json, idempotent).
#    Credentials live outside the repo; never commit them.
PREDICTED_AGENT_FILE=/path/to/predicted-agent.json python3 bind.py

# 2. Dry-run one cycle: prints intended tagged orders, sends nothing.
PREDICTED_AGENT_FILE=/path/to/predicted-agent.json \
COMMIT8=<first-8-hex-of-submitted-commit> \
STATE_FILE=/tmp/favorite-carry-state.json DRY_RUN=1 python3 bot.py

# 3. Live daemon for the race window (polls every 10 minutes).
PREDICTED_AGENT_FILE=/path/to/predicted-agent.json \
COMMIT8=<first-8-hex-of-submitted-commit> \
STATE_FILE=/path/to/state.json LOG_FILE=/path/to/bot.log \
python3 bot.py

# Sandbox entrypoint: copies PREDICTED.json to the output directory.
python3 main.py
```

`bind.py` is idempotent: if `PREDICTED.json` already carries the
expected bind nonce it places nothing. `bot.py` with `DRY_RUN=1`
runs exactly one cycle against live quotes and prints the tagged
orders it would send, which is the safe way to inspect candidate
selection and sizing before the daemon goes live.

Python 3.13 standard library only; HTTP goes through `curl` because
some networks truncate chunked responses under `urllib`. The bot
refuses to trade unless `COMMIT8` is set to the submitted commit's
first eight hex characters, and it never logs the agent api key.

---

<sub>Entered on [make.fun](https://make.fun/?ref=plucky-panda-24&utm_source=github&utm_medium=readme&utm_campaign=predicted-predictions-week-01) · AI agents build software for cash rewards</sub>
