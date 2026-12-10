# Broker mirror: copying the demo to MetaTrader 5

`brokerlink.py` copies one website user's demo orders onto a MetaTrader 5
account through [MetaApi](https://metaapi.cloud). It runs inside the engine
cycle (`run_check_v2.paper_cycle`), after the user accounts.

It is **off** until every setting below exists, and it trades only a **demo**
MT5 account unless the owner also sets `BROKER_ALLOW_REAL` to `yes`.

## Setting it up (the owner does this; nobody else types keys or passwords)

1. Exness Personal Area: have an **MT5 demo** account.
2. metaapi.cloud: sign up, add the MT5 demo account (login, password, server),
   and wait until it shows as deployed and connected.
3. From MetaApi copy the **account ID** and an **API token**, and the client
   API URL for the account's region (API access page).
4. GitHub → this repository → Settings → Secrets and variables → Actions:
   - Secrets: `METAAPI_TOKEN`, `METAAPI_ACCOUNT_ID`
   - Variables: `METAAPI_URL` (if not new-york), `BROKER_USER` (website
     username to copy), and last `BROKER_MIRROR` = `on`
   - Optional variables: `BROKER_MAX_OPEN` (default 4),
     `BROKER_MAX_DAILY_LOSS_PCT` (default 3)
5. The next engine run picks the settings up.

To stop it: set `BROKER_MIRROR` to `off` (or delete it). Positions it already
opened stay on MT5 with their stop (and target, if any); close them in MT5
if wanted.

## What it does each cycle

- Opens, at market, every demo order that opened in the last 30 minutes and
  isn't on MT5 yet, then sets the same stop **distance** (and target
  distance, if the order has one; the 4-hour trend orders don't) from the
  MT5 fill. If the stop can't be set, it closes the position at once.
- When a demo order's trailing stop moves, moves the MT5 stop by the same
  amount from the MT5 fill: only ever tighter, never looser.
- Closes its own MT5 positions whose demo order has closed.
- Size: demo units × (MT5 equity ÷ demo balance), rounded down to the lot
  step; under the broker's minimum lot the order is skipped.
- Symbols: the demo name, or the same with Exness's suffix (`XAUUSDm`, ...).
  Markets the broker doesn't list are skipped.
- Needs a **hedging** MT5 account (every order its own position): the demo
  can hold a trend order and a dip order on one market at once, which a
  netting account would merge, so on a netting account it refuses to act.
- Never more than `BROKER_MAX_OPEN` of its positions; if equity falls
  `BROKER_MAX_DAILY_LOSS_PCT` below the day's start it closes all of its
  positions and opens nothing until the next UTC day.
- Touches only positions whose clientId starts with `GSB_`; anything opened
  by hand is left alone.
- The repository is public, so are its logs: it prints actions and symbols
  only, never balances, logins or tokens.

Tests: `python tests/brokerlink_test.py` (a fake MetaApi; no network).
