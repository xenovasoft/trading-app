"""
The strategy user accounts trade: 15-minute orders with a stop loss and a
take profit on twelve markets.

THIS IS NOT THE SIGNAL ENGINE
The shared account still trades only the engine's real setups (papertrader).
Each logged-in user's account runs this rule instead, on live 15-minute
candles:

  markets  BTC, ETH, SOL, XRP, BNB, DOGE, ADA, LINK, LTC, AVAX, gold, silver
  trend    the 30-minute chart, built from the 15-minute candles: UP while
           its last finished candle closes above the 200-candle EMA and the
           50-candle EMA is above the 200; DOWN is the mirror image; neither
           means no new order
  entry    BUY when a closed 15-minute candle closes above the highest high
           of the 20 candles before it (5 hours) while the trend is UP;
           SELL is the mirror image. One open order per market.
  stop     3 x ATR(14) of the 15-minute chart from the entry; it never moves
  target   3 x the stop distance from the entry (1:3)
  time     an order still open after 24 hours (96 candles) closes at that
           candle's close
  costs    0.10% a round trip on the coins, 0.04% on gold and silver, plus
           0.05% of the position for every day it is open (broker swap or
           funding), so the demo shows what a broker would really pay out

WHY THIS RULE
On 2026-12-09 Haris asked for orders decided on 15- and 20-minute charts,
each with a stop loss and a take profit, instead of the 4-hour trend rule
(2026-12-08 to 12-09, no orders in that time) and without multi-year tests.
Exchanges have no 20-minute candles, so the trend comes from 30-minute ones.
A quick check, this code over Binance 15-minute candles at 0.5% risk on
$1,000, with the costs above: 11 Aug-10 Oct 2026, 749 orders, -$344.01
(worst dip -$776.58); 10 Oct-9 Dec 2026, 739 orders, +$3.60 (worst dip
-$470.32). About 20 variants were tried (pullback and RSI entries, stops of
1.5-3 ATR, targets of 2R and 3R, a break-even stop); none made money in both
periods and this one lost least. Before costs it is about even; the costs,
about 12 orders a day, decide the result. Haris chose to run it on the demo
knowing this. An EMA 9/21 rule on 5-minute charts lost the same way until
2026-12-08.

Orders are real fills on real bars: entries at the close of the breakout
candle; exits where a bar's high or low first touched the stop or target,
at that level, or at the bar's open if it opened past either (GAP for the
stop), timed at that candle's close. A candle that touched both counts as
the stop. Costs and P&L are worked out in _close(); the terminal recomputes
floating P&L with the order's own fee_rate.

NEVER STOPS BY ITSELF
No drawdown, trade-count or stale-feed stop. The account runs until the
user presses Stop, which closes every open order at the latest price.

CATCH-UP
Each step replays every closed candle since the last one it saw (per
market), so it doesn't matter whether it runs every minute (local dev
server) or whenever the engine's loop fires (production): orders open and
close at the candle they would have, while the feed still holds those
candles (Kraken returns the last 720 15-minute candles, 7.5 days).

Bars are plain dicts {time (unix, candle open), open, high, low, close}.
"""

import bisect
import datetime as dt

import config
import papertrader

STRATEGY = "M15"
PROFILE = "M15"

ASSETS = ("BTCUSD", "ETHUSD", "SOLUSD", "XRPUSD", "BNBUSD", "DOGEUSD", "ADAUSD",
          "LINKUSD", "LTCUSD", "AVAXUSD", "XAUUSD", "XAGUSD")
METALS = ("XAUUSD", "XAGUSD")
# Where accounts.demo_bars() gets each market's 15-minute candles: (source,
# symbol). Gold is Kraken PAXGUSD, the engine's own gold (tokenised spot
# gold); silver has no spot feed, so it is Yahoo's silver futures.
SOURCE = {
    "BTCUSD": ("kraken", "XBTUSD"), "ETHUSD": ("kraken", "ETHUSD"),
    "SOLUSD": ("kraken", "SOLUSD"), "XRPUSD": ("kraken", "XRPUSD"),
    "BNBUSD": ("kraken", "BNBUSD"), "DOGEUSD": ("kraken", "XDGUSD"),
    "ADAUSD": ("kraken", "ADAUSD"), "LINKUSD": ("kraken", "LINKUSD"),
    "LTCUSD": ("kraken", "LTCUSD"), "AVAXUSD": ("kraken", "AVAXUSD"),
    "XAUUSD": ("kraken", "PAXGUSD"), "XAGUSD": ("yahoo", "SI=F"),
}
# A candle counts as closed this many seconds after its end. Yahoo's futures
# feed runs some minutes behind, so a silver candle waits until it has surely
# arrived.
GRACE = {"XAGUSD": 1200}

BAR = 900                  # seconds in a 15-minute candle: entries, stops, targets
TREND_BAR = 1800           # the trend chart: 30-minute candles (two 15-minute ones)
EMA_FAST, EMA_SLOW = 50, 200   # trend filter, on the 30-minute chart
ATR_N = 14                 # on the 15-minute chart
BREAKOUT = 20              # 15-minute candles whose high (low) a close must clear
STOP_ATR = 3.0             # stop distance, in 15-minute ATRs
TP_R = 3.0                 # target: this many stop distances from the entry (1:3)
MAX_BARS = 96              # an order still open after 24 hours closes
COST_COIN = 0.0010         # round trip, fraction of the price
COST_METAL = 0.0004
HOLD_FEE_DAY = 0.0005      # per day open, fraction of the entry price
# Margin: one order may use at most 1/SLOTS of balance x leverage, and all
# open orders together at most balance x leverage.
SLOTS = 4
MAX_TRADES_KEPT = 2000     # bounds the stored state; stats cover these
# Fewest 15-minute candles a market needs before it trades: the 30-minute
# EMA200 needs 200 closed 30-minute candles.
MIN_BARS = 2 * EMA_SLOW + 2

RULE = ("15-minute demo on BTC, ETH, SOL, XRP, BNB, DOGE, ADA, LINK, LTC, AVAX, "
        "gold and silver. The 30-minute chart gives the direction: above its 200-candle "
        "average with the 50 above the 200 means only BUY, the mirror image only SELL. "
        "The 15-minute chart gives the entry: a close above the last 20 candles' high "
        "(below their low to sell). Every order gets a stop loss 3x the recent range "
        "(ATR) away and a take profit 3x as far as the stop (1:3); an order still open "
        "after 24 hours is closed. About 12 orders a day across all 12. Fees: 0.10% a "
        "trade on coins, 0.04% on gold and silver, plus 0.05% a day while an order is open.")


def _now():
    return dt.datetime.now(dt.timezone.utc)


def _ts(u):
    return dt.datetime.fromtimestamp(int(u), dt.timezone.utc).strftime("%Y-%m-%d %H:%M:%S")


def _unix(s):
    if not s:
        return None
    t = dt.datetime.fromisoformat(str(s).replace("Z", "+00:00"))
    if t.tzinfo is None:
        t = t.replace(tzinfo=dt.timezone.utc)
    return int(t.timestamp())


def _ema(xs, n):
    k, out, e = 2.0 / (n + 1), [], None
    for x in xs:
        e = x if e is None else e + k * (x - e)
        out.append(e)
    return out


def _atr(bars, n):
    out, a, prev = [], None, None
    for b in bars:
        tr = b["high"] - b["low"] if prev is None else max(
            b["high"] - b["low"], abs(b["high"] - prev), abs(b["low"] - prev))
        a = tr if a is None else a + (tr - a) / n      # Wilder smoothing
        out.append(a)
        prev = b["close"]
    return out


def trend_of(bars):
    """+1 (only BUY), -1 (only SELL) or 0 for each 15-minute candle, from the
    30-minute chart as it stood when that candle closed: the last 30-minute
    candle that had finished by then, never the one still forming."""
    big = merge_bars(bars, TREND_BAR)
    closes = [b["close"] for b in big]
    fast, slow = _ema(closes, EMA_FAST), _ema(closes, EMA_SLOW)
    ends = [int(b["time"]) + TREND_BAR for b in big]
    out = []
    for b in bars:
        k = bisect.bisect_right(ends, int(b["time"]) + BAR) - 1
        if k < EMA_SLOW:
            out.append(0)
        elif closes[k] > slow[k] and fast[k] > slow[k]:
            out.append(1)
        elif closes[k] < slow[k] and fast[k] < slow[k]:
            out.append(-1)
        else:
            out.append(0)
    return out


def cost_rate(asset):
    """Round-trip cost of one order on this market, as a fraction of price."""
    return COST_METAL if asset in METALS else COST_COIN


def merge_bars(bars, sec=TREND_BAR):
    """Shorter candles -> candles of `sec` seconds on UTC boundaries (30-minute
    candles start at :00 and :30, as Kraken's and Binance's do)."""
    out, cur = [], None
    for b in sorted((b for b in bars or [] if b and b.get("close") is not None),
                    key=lambda b: b["time"]):
        k = int(b["time"]) // sec * sec
        if cur and cur["time"] == k:
            cur["high"] = max(cur["high"], b["high"])
            cur["low"] = min(cur["low"], b["low"])
            cur["close"] = b["close"]
        else:
            cur = {"time": k, "open": b["open"], "high": b["high"],
                   "low": b["low"], "close": b["close"]}
            out.append(cur)
    return out


def closed_bars(bars, now_u, grace=0):
    """Sorted candles that have finished: the forming one never trades."""
    ok = [b for b in (bars or []) if b and b.get("close") is not None
          and int(b["time"]) + BAR + grace <= now_u]
    return sorted(ok, key=lambda b: b["time"])


def size(acct, entry, stop, used_notional, rate=None):
    """(sizing, None) or (None, why). Risk is risk_pct of the balance, as in
    papertrader.size_order(), but one order may use at most 1/SLOTS of the
    buying power, and all open orders together never more than all of it."""
    rate = config.COST["round_turn_pct"] if rate is None else rate
    bal, lev = acct["balance"], acct["max_leverage"]
    if bal <= 0:
        return None, "account balance is zero"
    dist = abs(entry - stop)
    if dist <= 0:
        return None, "stop is at the entry"
    room = min(bal * lev / SLOTS, bal * lev - used_notional)
    if room < bal * 0.01:
        return None, f"insufficient free margin: ${max(room, 0):,.2f} left"
    units = bal * acct["risk_pct"] / 100.0 / dist
    capped = units * entry > room
    if capped:
        units = room / entry
    notional = units * entry
    return {"units": units, "notional_usd": notional, "risk_usd": units * dist,
            "fee_usd": notional * rate, "fee_rate": rate,
            "leverage": notional / bal, "size_capped": capped}, None


def _close(state, key, exit_px, reason, exit_u, events):
    pos = state["open"].pop(key)
    move = (exit_px - pos["entry"]) if pos["direction"] == "LONG" else (pos["entry"] - exit_px)
    rate = pos.get("fee_rate") or config.COST["round_turn_pct"]
    # The day fee is the order's own: orders of the old 5-minute rule never
    # carried one.
    days = max(0, int(exit_u) - int(pos["entry_u"])) / 86400.0
    hold = pos["entry"] * (pos.get("hold_fee_day") or 0.0) * days
    cost = pos["entry"] * rate + hold
    pnl = (move - cost) * pos["units"]
    acct = state["account"]
    acct["balance"] += pnl
    pos.update({"exit": exit_px, "exit_reason": reason, "exit_time": _ts(exit_u),
                "r_multiple": (move - cost) / pos["risk"] if pos["risk"] else 0.0,
                "net_move": move - cost, "pnl_usd": pnl, "fee_usd": cost * pos["units"],
                "days_held": round(days, 2), "balance_after": acct["balance"]})
    state.setdefault("trades", []).append(pos)
    del state["trades"][:-MAX_TRADES_KEPT]
    events.append(f"CLOSE {pos['asset']} {pos['direction']} {reason} @ {exit_px:.6g}  "
                  f"${pnl:+,.2f}  balance ${acct['balance']:,.2f}")


def step(state, bars_by_asset, now=None):
    """Advance one user's account to `now`. Mutates and returns
    (state, events), like papertrader.step(). An account still on an older
    rule waits for switch()."""
    events = []
    if state.get("status") != papertrader.ARMED or not state.get("account"):
        return state, events
    if state.get("strategy") != STRATEGY:
        return state, ["WAIT  account is on an older rule: switch() it first"]
    now_u = int((now or _now()).timestamp())
    start_u = _unix(state.get("started_at")) or now_u
    cursor = state.setdefault("demo_cursor", {})
    entered = state.setdefault("demo_entered", [])     # markets that have had an order
    state.setdefault("open", {})
    # Markets this account already followed before this step: one that is
    # new to it joins from the latest candle (see below).
    had_markets = bool(cursor)

    # Every market's unseen candles, worked through in time order across
    # markets, so a catch-up over several candles sizes each order on the
    # balance and margin it really had at that moment.
    ready, todo = {}, {}
    for n, asset in enumerate(ASSETS):
        bars = closed_bars(bars_by_asset.get(asset), now_u, GRACE.get(asset, 0))
        if len(bars) < MIN_BARS:
            continue
        closes = [b["close"] for b in bars]
        ready[asset] = (bars, closes, _atr(bars, ATR_N), trend_of(bars))
        seen = cursor.get(asset)
        if seen is None and had_markets:
            # A market added to an account that is already running joins
            # from the latest closed candle on, never with orders replayed
            # from before it was added.
            seen = cursor[asset] = bars[-2]["time"]
        for i in range(1, len(bars)):
            t = bars[i]["time"]
            # Only candles that closed after the account started, and only
            # once each: the cursor is what makes catch-up safe to repeat.
            if t + BAR <= start_u or (seen is not None and t <= seen):
                continue
            todo.setdefault(t, []).append((n, asset, i))

    for t in sorted(todo):
        group = sorted(todo[t])
        # First every order that was open as this candle began: it may hit
        # its stop or target, or run out of time, freeing its margin.
        # Nothing new opens on a market's candle that began with an order open.
        free = []
        for _, asset, i in group:
            cursor[asset] = t
            bars = ready[asset][0]
            b, key = bars[i], f"{asset}|{PROFILE}"
            pos = state["open"].get(key)
            if not (pos and b["time"] >= pos["entry_u"]):
                if not pos:
                    free.append((asset, i))
                continue
            pos["bars_held"] = pos.get("bars_held", 0) + 1
            long_ = pos["direction"] == "LONG"
            stop, target, end_u = pos["stop"], pos["target"], b["time"] + BAR
            if (b["open"] < stop) if long_ else (b["open"] > stop):
                # Opened past the stop (a weekend gap for silver, a crash
                # for a coin): filled at the open.
                _close(state, key, b["open"], "GAP", end_u, events)
            elif (b["open"] > target) if long_ else (b["open"] < target):
                _close(state, key, b["open"], "TP", end_u, events)
            elif (b["low"] <= stop) if long_ else (b["high"] >= stop):
                # A candle that reached both the stop and the target counts
                # as the stop: the candle doesn't say which came first.
                _close(state, key, stop, "SL", end_u, events)
            elif (b["high"] >= target) if long_ else (b["low"] <= target):
                _close(state, key, target, "TP", end_u, events)
            elif pos["bars_held"] >= MAX_BARS:
                _close(state, key, b["close"], "TIME", end_u, events)

        # Then the entries, at this candle's close.
        for asset, i in free:
            bars, closes, atr, trend = ready[asset]
            d = trend[i]
            if not d or not atr[i] > 0 or i < BREAKOUT:
                continue
            c = closes[i]
            if not (c > max(x["high"] for x in bars[i - BREAKOUT:i]) if d > 0
                    else c < min(x["low"] for x in bars[i - BREAKOUT:i])):
                continue
            direction = "LONG" if d > 0 else "SHORT"
            rate = cost_rate(asset)
            entry = c * (1 + d * rate / 2)            # half the round trip as slippage
            dist = STOP_ATR * atr[i]
            stop, target = entry - d * dist, entry + d * TP_R * dist
            used = sum(o.get("notional_usd") or 0.0 for o in state["open"].values())
            sized, why = size(state["account"], entry, stop, used, rate)
            if sized is None:
                events.append(f"SKIP  {asset} {direction} -- {why}")
                continue
            fill_u = bars[i]["time"] + BAR            # filled at this candle's close
            state["open"][f"{asset}|{PROFILE}"] = dict(
                sized, asset=asset, profile=PROFILE, direction=direction,
                entry_time=_ts(fill_u), entry_u=fill_u, entry=entry,
                stop=stop, stop0=stop, target=target, risk=dist,
                planned_rr=TP_R, max_bars=MAX_BARS, bars_held=0, hold_fee_day=HOLD_FEE_DAY)
            if asset not in entered:
                entered.append(asset)
            events.append(f"OPEN  {asset} {direction} @ {entry:.6g}  stop {stop:.6g}  "
                          f"target {target:.6g}  {sized['units']:.6g} units  "
                          f"risking ${sized['risk_usd']:,.2f}")

    state["last_step"] = papertrader._iso(_now() if now is None else now)
    return state, events


def switch(state, prices, now=None):
    """Move a running account from the old 5-minute rule to this one, once:
    close its old orders at `prices` ({asset: (price, unix)}), keep their
    history under legacy_trades, and start this rule's record from the
    balance it has now. Returns (state, events)."""
    now = now or _now()
    events = []
    if state.get("strategy") == STRATEGY or not state.get("account"):
        return state, events
    state, closed = close_all(state, prices, reason="SWITCH", now=now)
    events += closed
    acct = state["account"]
    state["legacy_trades"] = (state.get("legacy_trades") or []) + (state.get("trades") or [])
    state["trades"] = []
    state["open"] = {}
    state["first_started_at"] = state.get("first_started_at") or state.get("started_at")
    state["started_at"] = papertrader._iso(now)
    acct["starting_balance"] = acct["balance"]
    state["demo_cursor"], state["demo_entered"] = {}, []
    state["strategy"] = STRATEGY
    events.append(f"SWITCH to the 15-minute rule on {len(ASSETS)} markets, "
                  f"from ${acct['balance']:,.2f}")
    return state, events


def close_stray(state, prices, now=None):
    """Close, at `prices`, any open order of another rule on an account
    already on this one -- an engine run still on an old commit could open
    old-rule orders, which step() would otherwise never manage. Returns
    (state, events)."""
    events = []
    now_u = int((now or _now()).timestamp())
    for key in [k for k, o in (state.get("open") or {}).items() if o.get("profile") != PROFILE]:
        pos = state["open"][key]
        px, _ = prices.get(pos["asset"], (pos["entry"], now_u))
        _close(state, key, px, "SWITCH", now_u, events)
    return state, events


def last_prices(bars_by_asset):
    """Latest price per asset, forming candle included: what Stop closes at."""
    out = {}
    for asset, bars in (bars_by_asset or {}).items():
        good = [b for b in (bars or []) if b and b.get("close") is not None]
        if good:
            b = max(good, key=lambda x: x["time"])
            out[asset] = (b["close"], int(b["time"]))
    return out


def close_all(state, prices, reason="STOP", now=None):
    """Close every open order at the latest price. An asset with no price
    (feed down) closes at its entry, for zero gain before costs, rather than
    being left open on an account that is stopping."""
    events = []
    now_u = int((now or _now()).timestamp())
    for key in list((state.get("open") or {})):
        pos = state["open"][key]
        px, _ = prices.get(pos["asset"], (pos["entry"], now_u))
        _close(state, key, px, reason, now_u, events)
    return state, events


def frames_to_bars(frames_by_asset):
    """DataFrames (time, open, high, low, close) -> bar dicts."""
    import pandas as pd
    out = {}
    for asset, df in (frames_by_asset or {}).items():
        if df is None or not len(df):
            continue
        rows = []
        for t, o, h, l, c in zip(df["time"], df["open"], df["high"], df["low"], df["close"]):
            ts = pd.Timestamp(t)
            ts = ts.tz_localize("UTC") if ts.tzinfo is None else ts
            rows.append({"time": int(ts.timestamp()), "open": float(o), "high": float(h),
                         "low": float(l), "close": float(c)})
        out[asset] = rows
    return out
