# User accounts

Each user logs in and gets their own demo trading account and a demo wallet.
Nobody else can start, stop or reset it. The account is stored on the
server, so it looks the same on every page, tab and device, and in the iOS app.

- **Wallet:** add demo money instantly with no payment details, or check
  out with the test card `4242 4242 4242 4242`. Payouts go to a demo bank
  account. All of these happen immediately.
- **Start trading:** moves money from the wallet into a trading account.
  The engine opens it on its next cycle, within 5 minutes.
- **What it trades:** the 4-hour trend and dip-buy rule in `demotrader.py`
  (since 2026-12-10), on live 4-hour candles of BTC, ETH, SOL, XRP, BNB,
  DOGE, ADA, LINK, LTC, AVAX (Kraken), gold (Kraken PAXG) and silver (Yahoo
  futures, 1-hour candles merged). The trend is up while a candle closes
  above its 200-candle EMA with the 50 above the 200, down on the mirror
  image. Two kinds of order, at most one of each per market: `TREND4H` buys
  when a candle closes above the highest high of the 20 candles before it in
  an uptrend (sells the mirror image), with a first stop 3x ATR(20) away;
  `DIP4H` buys when a candle closes below their lowest low while the uptrend
  holds (sells a close above their high in a downtrend), with a first stop
  2.5x ATR away. Both stops then trail 4x ATR behind the best close, never
  moving back; there is no target, so an order can stay open for days. A
  candle that opens past the stop (a gap) closes it at that open price.
  Each order risks 0.3% of the balance. Costs: 0.10% a round trip on coins,
  0.04% on gold and silver, plus 0.05% of the position per day open. About
  two new orders a day across all 12; the tests behind the choice are summed
  up at the top of `demotrader.py`. One order may use a quarter of balance x
  leverage and all open orders together at most balance x leverage (at 0.3%
  risk this rarely binds). The shared account still trades only the
  engine's real setups.
- **Switching strategy:** an account running an older rule is moved over
  once when the rule changes (the 5-minute rule until 2026-12-08, the
  4-hour trend rule until 2026-12-09, the 15-minute rule until 2026-12-10):
  its open orders close at the market price (reason `SWITCH`), its old
  history is kept under `legacy_trades`, and the new rule's record starts
  from the balance it has then.
- **Change leverage:** while an account runs, the user can pick another
  leverage (1-10x) and press Change leverage. The engine applies it on its
  next cycle, from the next order on; open orders keep their size. Every
  order still risks at most the account's risk per order (0.3%).
- **Never stops by itself:** no drawdown, trade-count or age limit. It runs
  until the user presses Stop.
- **Stop:** on its next cycle the engine closes every open order at the
  market price and puts the balance back in the wallet. A start that
  hasn't been picked up yet can be cancelled, and the money comes back
  immediately.

The shared demo account is still there as "Shared demo (everyone)".

How it's built is explained at the top of `accounts.py`.

## Turning it on in production

1. **Create the tables.** Supabase → SQL editor → paste
   `user_accounts.sql` → Run.
2. **Deploy the edge function.** From the repo root, on a machine where the
   Supabase CLI is logged in:

   ```bash
   node supabase/sync-edge.mjs --check
   supabase functions deploy api --no-verify-jwt --use-api --project-ref vjjnowmsvngijxvkvqhx
   ```

   No key is typed or copied anywhere. `--use-api` means Docker isn't needed.
3. **Deploy the website:** push to `main`.
4. **Make logins.** Either use "Create account" on `/login.html`, or create
   the test users from `test_users.local.json` (gitignored):

   ```bash
   SUPABASE_URL=… SUPABASE_SECRET_KEY=… python accounts.py seed --remote
   ```

Before step 1 the engine prints `user accounts unavailable` and keeps
running the shared account. Before step 2 the login page shows "accounts
service unavailable".

### Why there is an edge function

Login, the wallet and the Start/Stop buttons (`/api/auth`, `/api/account`,
`/api/paper-control`) need a Supabase key that is allowed to write. Putting
that key into Vercel by hand turned out to be the step that blocked
everything. Supabase gives its own Edge Functions such a key automatically,
so the function `api` (in `supabase/functions/api/`) runs the same three
handlers there. When the Vercel project has no key, each endpoint passes the
request on to that function and hands the answer back. The browser still
only talks to the website, so the login cookie belongs to the website's
address as before.

Things to know:

- **One copy of the code.** The handlers live in `website/api/`. The function
  folder holds generated copies in `_shared/`, because a function is deployed
  from its own folder only. After changing anything in `website/api/` that
  the three endpoints use, run `node supabase/sync-edge.mjs` and deploy the
  function again. `node supabase/sync-edge.mjs --check` says whether the
  copies are up to date, and `node tests/edge_api_test.mjs` tests the whole
  path without touching the network.
- **JWT verification is off** for this function (`--no-verify-jwt`, and
  `supabase/config.toml` says the same). It checks logins itself with the
  session cookie, exactly as the Vercel endpoints do. With verification on,
  the website's calls would be refused and the site would show "accounts
  service unavailable".
- **It only goes one way.** The website can call exactly three addresses on
  the function and nothing else, and the function never calls the website
  back, so the two can't end up calling each other in a loop.
- **`SUPABASE_SECRET_KEY` in Vercel is now optional.** If it is set (Vercel →
  the project that serves `trading-app-8whr.vercel.app` → Settings →
  Environment Variables, then Redeploy), the endpoints do the work themselves
  and the function isn't used. `AUTH_SECRET` is optional in both places:
  without it the login cookie is signed with a key derived from the Supabase
  key.
- **Logins don't carry over between the two.** The function signs login
  cookies with the key Supabase gives it. A place that holds a different key
  (Vercel with its own `SUPABASE_SECRET_KEY`, or another machine) signs them
  differently. Switching from one to the other just means everyone logs in
  once more; accounts, wallets and trades are untouched. Setting the same
  `AUTH_SECRET` in both places (Vercel variable, and Supabase → Edge
  Functions → Secrets) avoids even that.
- **`PAPER_CONTROL_TOKEN`**, if you use it, has to be set where the work is
  done: as a function secret in Supabase when the function is in use.
  The function has a public address of its own, so a token set only in
  Vercel would not protect it.
- **The function is as strict as the website.** Anyone can call its address
  directly, so it applies the same checks itself: the same login cookie, the
  same 64 KB limit on what can be sent, and a login cookie that is always
  marked `Secure`. No header a caller adds can switch any of that off.

## Locally

```bash
python devserver.py
```

The server creates every user listed in `test_users.local.json` in
`accounts.local.json` (gitignored). Then log in at
`http://localhost:8934/login.html`. Locally, Start and Stop take effect
immediately, and the server itself steps every running account on live
candles once a minute.

In production, user accounts move only when the engine runs. It checks
every 5 minutes (see `docs/engine-timer.md` for how). Late runs still put
every order at the right candle, because each run replays the candles it
missed (up to about 60 hours of them).

To add another local user:

```bash
python accounts.py add NAME
```
