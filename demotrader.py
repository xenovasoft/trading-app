"""
The strategy user accounts trade: 4-hour trend following plus dip-buying in
the trend, on twelve markets.

THIS IS NOT THE SIGNAL ENGINE
The shared account still trades only the engine's real setups (papertrader).
Each logged-in user's account runs this rule instead, on live 4-hour candles:

  markets  BTC, ETH, SOL, XRP, BNB, DOGE, ADA, LINK, LTC, AVAX, gold, silver
  trend    UP while a closed 4-hour candle closes above the 200-candle EMA
           and the 50-candle EMA is above the 200; DOWN is the mirror image
  orders   two kinds, each with at most one open order per market:
           TREND4H  BUY when the candle closes above the highest high of the
                    20 candles before it while the trend is UP; SELL is the
                    mirror image. First stop 3 x ATR(20) from the entry.
           DIP4H    BUY when the candle closes below the lowest low of the 20
                    candles before it while the trend is still UP (a dip in
                    an uptrend); SELL when it closes above their highest high
                    while the trend is DOWN. First stop 2.5 x ATR(20).
  trailing after every candle each stop moves to 4 x ATR behind the best
           close since the entry, and never moves back
  target   none: the trailing stop is the only exit, so a strong trend can
           run for days or weeks
  risk     0.3% of the balance per order (accounts.USER_RISK_PCT)
  costs    0.10% a round trip on the coins, 0.04% on gold and silver, plus
           0.05% of the position for every day it is open (broker swap or
           funding), so the demo shows what a broker would really pay out

WHY THIS RULE (chosen by Haris on 2026-12-10)
From 2026-12-09 the demo traded 15-minute breakouts with a fixed stop and
target (30-minute trend filter, 1:3). In its first 25 hours live it lost 14
orders out of 14 (-$72.46); run over the 11 months to 2026-12-10 it would
have taken a $1,012 account to $112 (3,882 orders, $909.72 in fees). The
best of 32 other 15-minute variants tested over that year only made money
when it took its direction from the 4-hour trend, and even then most of it
came from one two-month stretch. Over the same 11 months, in R (1R = the
loss at the first stop) with the costs above:
  TREND4H with a 3-ATR trailing stop (the rule of 2026-12-08)   +48.2R
  TREND4H with a 4-ATR trailing stop                            +56.6R
  DIP4H (2.5-ATR stop, 4-ATR trail)                             +79.3R
  both together                                     +135.9R, worst dip 88.6R
On Binance 4-hour candles 2019-2026 both together were positive in every
year (2019 +126R, 2020 +192, 2021 +315, 2022 +50, 2023 +105, 2024 +85, 2025
+69, 2026 +141), and both kinds were positive on all 12 markets. At 0.3%
risk per order the two together had about the worst dip one kind alone had
at 0.5%. Earlier the demo traded 9/21 EMA crosses on 5-minute charts, which
lost on every market group. A backtest is not a promise.

Orders are real fills on real bars: entries at the close of the signal
candle; exits where a bar's high or low first touched the stop, at the
stop, or at the bar's open if the bar opened past it (GAP), timed at that
candle's close. Costs and P&L are worked out in _close(); the terminal
recomputes floating P&L with the order's own fee_rate.

NEVER STOPS BY ITSELF
No drawdown, trade-count, age or stale-feed stop. The account runs until the
user presses Stop, which closes every open order at the latest price.

CATCH-UP
Each step replays every closed candle since the last one it saw (per
market), so it doesn't matter whether it runs every minute (local dev
server) or whenever the engine's loop fires (production): orders open and
close at the candle they would have, while the feed still holds those
candles (Kraken returns the last 720 4-hour candles, about 120 days).

Bars are plain dicts {time (unix, candle open), open, high, low, close}.
"""

import datetime as dt

import config
import papertrader

STRATEGY = "TREND4H_DIP"
# The kinds of order, in the order they are considered on a candle, with
# their first-stop distance in ATRs.
PROFILES = ("TREND4H", "DIP4H")
STOP_ATR = {"TREND4H": 3.0, "DIP4H": 2.5}

ASSETS = ("BTCUSD", "ETHUSD", "SOLUSD", "XRPUSD", "BNBUSD", "DOGEUSD", "ADAUSD",
          "LINKUSD", "LTCUSD", "AVAXUSD", "XAUUSD", "XAGUSD")
METALS = ("XAUUSD", "XAGUSD")
# Where accounts.demo_bars() gets each market's candles: (source, symbol).
# Gold is Kraken PAXGUSD, the engine's own gold (tokenised spot gold); silver
# has no spot feed, so it is Yahoo's silver futures, 1-hour candles merged
# into 4-hour ones (merge_bars).
SOURCE = {
    "BTCUSD": ("kraken", "XBTUSD"), "ETHUSD": ("kraken", "ETHUSD"),
    "SOLUSD": ("kraken", "SOLUSD"), "XRPUSD": ("kraken", "XRPUSD"),
    "BNBUSD": ("kraken", "BNBUSD"), "DOGEUSD": ("kraken", "XDGUSD"),
    "ADAUSD": ("kraken", "ADAUSD"), "LINKUSD": ("kraken", "LINKUSD"),
    "LTCUSD": ("kraken", "LTCUSD"), "AVAXUSD": ("kraken", "AVAXUSD"),
    "XAUUSD": ("kraken", "PAXGUSD"), "XAGUSD": ("yahoo", "SI=F"),
}
# A candle counts as closed this many seconds after its end. Yahoo's futures
# feed runs some minutes behind, so a merged silver candle waits until its
# last hour has surely arrived.
GRACE = {"XAGUSD": 1200}

BAR = 14400                # seconds in a 4-hour candle
BREAKOUT = 20              # candles whose high and low a close is measured against
EMA_FAST, EMA_SLOW = 50, 200
ATR_N = 20
TRAIL_ATR = 4.0            # trailing distance behind the best close, in ATRs
COST_COIN = 0.0010         # round trip, fraction of the price
COST_METAL = 0.0004
HOLD_FEE_DAY = 0.0005      # per day open, fraction of the entry price
# Margin: one order may use at most 1/SLOTS of balance x leverage, and all
# open orders together at most balance x leverage. At 0.3% risk and a stop
# 2.5-3 ATRs away an order is far smaller than that, so these rarely bind.
SLOTS = 4
MAX_TRADES_KEPT = 2000     # bounds the stored state; stats cover these
MIN_BARS = EMA_SLOW + 2    # fewest closed candles a market needs to trade

RULE = ("4-hour trend demo on BTC, ETH, SOL, XRP, BNB, DOGE, ADA, LINK, LTC, AVAX, "
        "gold and silver, with two kinds of order. TREND4H buys when a candle closes "
        "above the last 20 candles' high in an uptrend (above the 200-candle average, "
        "with the 50 above the 200) and sells on the mirror image. DIP4H buys a dip in "
        "that uptrend, a close below the last 20 candles' low, and in a downtrend sells "
        "a close above their high. Stop 3x (trend) or 2.5x (dip) the recent range "
        "(ATR), then it trails 4x ATR behind the price and never moves back. No fixed "
        "target, so an order can stay open for days. About 2 new orders a day across "
        "all 12, each risking 0.3% of the balance. Fees: 0.10% a trade on coins, 0.04% "
        "on gold and silver, plus 0.05% a day while an order is open.")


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


def cost_rate(asset):
    """Round-trip cost of one order on this market, as a fraction of price."""
    return COST_METAL if asset in METALS else COST_COIN


def merge_bars(bars, sec=BAR):
    """Shorter candles -> candles of `sec` seconds on UTC boundaries (4-hour
    candles start at 00, 04, 08 ... UTC, as Kraken's and Binance's do)."""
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


def signal(profile, bars, closes, fast, slow, i):
    """+1 (BUY), -1 (SELL) or 0: what this kind of order does at the close
    of candle i."""
    c = closes[i]
    hh = max(x["high"] for x in bars[i - BREAKOUT:i])
    ll = min(x["low"] for x in bars[i - BREAKOUT:i])
    up = c > slow[i] and fast[i] > slow[i]
    down = c < slow[i] and fast[i] < slow[i]
    if profile == "TREND4H":
        return 1 if up and c > hh else -1 if down and c < ll else 0
    return 1 if up and c < ll else -1 if down and c > hh else 0      # DIP4H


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
    events.append(f"CLOSE {pos['asset']} {pos.get('profile')} {pos['direction']} {reason} "
                  f"@ {exit_px:.6g}  ${pnl:+,.2f}  balance ${acct['balance']:,.2f}")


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
        ready[asset] = (bars, closes, _ema(closes, EMA_FAST), _ema(closes, EMA_SLOW),
                        _atr(bars, ATR_N))
        seen = cursor.get(asset)
        if seen is None and had_markets:
            # A market added to an account that is already running joins
            # from the latest closed candle on, never with orders replayed
            # from before it was added.
            seen = cursor[asset] = bars[-2]["time"]
        for i in range(EMA_SLOW + 1, len(bars)):
            t = bars[i]["time"]
            # Only candles that closed after the account started, and only
            # once each: the cursor is what makes catch-up safe to repeat.
            if t + BAR <= start_u or (seen is not None and t <= seen):
                continue
            todo.setdefault(t, []).append((n, asset, i))

    for t in sorted(todo):
        group = sorted(todo[t])
        # First every order that was open as this candle began: it may close
        # on it (freeing its margin), or its stop trails. A kind of order
        # that began this candle with an order open on a market opens no new
        # one there on it.
        free = []
        for _, asset, i in group:
            cursor[asset] = t
            bars, _, _, _, atr = ready[asset]
            b = bars[i]
            for profile in PROFILES:
                key = f"{asset}|{profile}"
                pos = state["open"].get(key)
                if not (pos and b["time"] >= pos["entry_u"]):
                    if not pos:
                        free.append((asset, i, profile))
                    continue
                pos["bars_held"] = pos.get("bars_held", 0) + 1
                long_ = pos["direction"] == "LONG"
                hit = b["low"] <= pos["stop"] if long_ else b["high"] >= pos["stop"]
                if hit:
                    # A candle that opens past the stop (a weekend gap for
                    # silver, a crash for a coin) fills at its open.
                    gap = b["open"] < pos["stop"] if long_ else b["open"] > pos["stop"]
                    why = "GAP" if gap else ("SL" if pos["stop"] == pos["stop0"] else "TRAIL")
                    _close(state, key, b["open"] if gap else pos["stop"], why,
                           b["time"] + BAR, events)
                else:
                    best = max(pos["best"], b["close"]) if long_ else min(pos["best"], b["close"])
                    pos["best"] = best
                    trail = best - TRAIL_ATR * atr[i] if long_ else best + TRAIL_ATR * atr[i]
                    if (trail > pos["stop"]) if long_ else (trail < pos["stop"]):
                        pos["stop"] = trail

        # Then the new orders, at this candle's close.
        for asset, i, profile in free:
            bars, closes, fast, slow, atr = ready[asset]
            if not atr[i] > 0:
                continue
            sgn = signal(profile, bars, closes, fast, slow, i)
            if not sgn:
                continue
            direction = "LONG" if sgn > 0 else "SHORT"
            rate = cost_rate(asset)
            entry = closes[i] * (1 + sgn * rate / 2)  # half the round trip as slippage
            dist = STOP_ATR[profile] * atr[i]
            stop = entry - sgn * dist
            used = sum(o.get("notional_usd") or 0.0 for o in state["open"].values())
            sized, why = size(state["account"], entry, stop, used, rate)
            if sized is None:
                events.append(f"SKIP  {asset} {profile} {direction} -- {why}")
                continue
            fill_u = bars[i]["time"] + BAR            # filled at this candle's close
            state["open"][f"{asset}|{profile}"] = dict(
                sized, asset=asset, profile=profile, direction=direction,
                entry_time=_ts(fill_u), entry_u=fill_u, entry=entry,
                stop=stop, stop0=stop, best=closes[i], target=None, risk=dist,
                planned_rr=None, max_bars=None, bars_held=0, hold_fee_day=HOLD_FEE_DAY)
            if asset not in entered:
                entered.append(asset)
            events.append(f"OPEN  {asset} {profile} {direction} @ {entry:.6g}  stop {stop:.6g}  "
                          f"{sized['units']:.6g} units  risking ${sized['risk_usd']:,.2f}")

    state["last_step"] = papertrader._iso(_now() if now is None else now)
    return state, events


def switch(state, prices, now=None):
    """Move a running account from an older rule to this one, once: close
    its old orders at `prices` ({asset: (price, unix)}), keep their history
    under legacy_trades, and start this rule's record from the balance it
    has now. Returns (state, events)."""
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
    events.append(f"SWITCH to the 4-hour trend and dip-buy rule on {len(ASSETS)} markets, "
                  f"from ${acct['balance']:,.2f}")
    return state, events


def close_stray(state, prices, now=None):
    """Close, at `prices`, any open order of another rule on an account
    already on this one -- an engine run still on an old commit could open
    old-rule orders, which step() would otherwise never manage. Returns
    (state, events)."""
    events = []
    now_u = int((now or _now()).timestamp())
    for key in [k for k, o in (state.get("open") or {}).items() if o.get("profile") not in PROFILES]:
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
