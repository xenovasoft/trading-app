"""Offline checks for demotrader.py, the 15-minute rule user accounts trade:
made-up candles, no network.

    python tests/demotrader_test.py

The reference below is the rule in demotrader's docstring written out
independently; the live step() must make exactly its trades, whether it
sees every candle at once (catch-up) or a few at a time (the engine's
5-minute loop).
"""
import datetime as dt
import os
import random
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
import accounts
import demotrader as dtr
import papertrader

fails = 0
M15 = 900
N = 1500                    # candles per market: 402 to warm up, the rest trade
T0 = int(dt.datetime(2026, 1, 1, tzinfo=dt.timezone.utc).timestamp())


def check(name, ok):
    global fails
    print(("ok   " if ok else "FAIL ") + name)
    fails += not ok


def candles(seed, n=N, start=100.0):
    """Trends up, down and sideways, with the odd gap: enough breakouts and
    exits of every kind."""
    rnd = random.Random(seed)
    out, px = [], start
    for i in range(n):
        drift = (0.0012, -0.0015, 0.0, 0.0018, -0.001)[(i // 150) % 5]
        o = px * (1 + (rnd.gauss(0, 0.006) if rnd.random() < 0.02 else 0.0))   # rare gap
        c = o * (1 + drift + rnd.gauss(0, 0.003))
        h = max(o, c) * (1 + abs(rnd.gauss(0, 0.0015)))
        l = min(o, c) * (1 - abs(rnd.gauss(0, 0.0015)))
        out.append({"time": T0 + i * M15, "open": o, "high": h, "low": l, "close": c})
        px = c
    return out


def flat(n=600, px=100.0):
    return [{"time": T0 + i * M15, "open": px, "high": px, "low": px, "close": px} for i in range(n)]


def reference(bars, rate, hold_day):
    """[(entry_u, exit_u, direction, exit_price, R, reason)] by the rule in
    the docstring of demotrader, written without its code."""
    def ema(xs, n):
        k, e, out = 2 / (n + 1), None, []
        for x in xs:
            e = x if e is None else e + k * (x - e)
            out.append(e)
        return out
    atr, a, prev = [], None, None
    for b in bars:
        tr = b["high"] - b["low"] if prev is None else max(
            b["high"] - b["low"], abs(b["high"] - prev), abs(b["low"] - prev))
        a = tr if a is None else a + (tr - a) / 14
        atr.append(a)
        prev = b["close"]
    c = [b["close"] for b in bars]
    # The 30-minute chart: each half hour's last 15-minute close.
    halves = {}
    for b in bars:
        halves[b["time"] - b["time"] % 1800] = b["close"]
    starts = sorted(halves)
    hc = [halves[s] for s in starts]
    e50, e200 = ema(hc, 50), ema(hc, 200)
    trend, j = [], -1
    for b in bars:
        while j + 1 < len(starts) and starts[j + 1] + 1800 <= b["time"] + M15:
            j += 1                       # the last half hour finished by this candle's close
        if j < 200:
            trend.append(0)
        else:
            trend.append(1 if hc[j] > e200[j] and e50[j] > e200[j] else
                         -1 if hc[j] < e200[j] and e50[j] < e200[j] else 0)
    out, pos = [], None
    for i in range(1, len(bars)):
        b = bars[i]
        if pos:
            pos["n"] += 1
            L = pos["d"] > 0
            x = why = None
            if (b["open"] < pos["st"]) if L else (b["open"] > pos["st"]):
                x, why = b["open"], "GAP"
            elif (b["open"] > pos["tg"]) if L else (b["open"] < pos["tg"]):
                x, why = b["open"], "TP"
            elif (b["low"] <= pos["st"]) if L else (b["high"] >= pos["st"]):
                x, why = pos["st"], "SL"
            elif (b["high"] >= pos["tg"]) if L else (b["low"] <= pos["tg"]):
                x, why = pos["tg"], "TP"
            elif pos["n"] >= 96:
                x, why = b["close"], "TIME"
            if x is not None:
                end = b["time"] + M15
                days = (end - pos["t"]) / 86400
                r = ((x - pos["e"]) * pos["d"] - pos["e"] * rate - pos["e"] * hold_day * days) / pos["dist"]
                out.append((pos["t"], end, "LONG" if L else "SHORT", x, r, why))
                pos = None
            continue
        d = trend[i]
        if i < 20 or not d or not atr[i] > 0:
            continue
        if (d > 0 and c[i] > max(x["high"] for x in bars[i - 20:i])) or \
           (d < 0 and c[i] < min(x["low"] for x in bars[i - 20:i])):
            e = c[i] * (1 + d * rate / 2)
            dist = 3 * atr[i]
            pos = {"d": d, "e": e, "dist": dist, "st": e - d * dist, "tg": e + d * 3 * dist,
                   "t": b["time"] + M15, "n": 0}
    return out


def fresh(balance=1000.0, lev=3.0, started_u=T0):
    st = accounts.new_demo_session(balance, lev, note="test")
    st["started_at"] = dt.datetime.fromtimestamp(started_u, dt.timezone.utc).isoformat()
    return st


def at(u):
    return dt.datetime.fromtimestamp(u, dt.timezone.utc)


def trades_of(st, asset):
    return [(t["entry_u"], dtr._unix(t["exit_time"] + "+00:00"), t["direction"], t["exit"],
             t["r_multiple"], t["exit_reason"]) for t in st["trades"] if t["asset"] == asset]


def same(a, b):
    return len(a) == len(b) and all(
        x[:3] == y[:3] and x[5] == y[5] and abs(x[3] - y[3]) < 1e-9 * max(1, abs(y[3]))
        and abs(x[4] - y[4]) < 1e-9 for x, y in zip(a, b))


# ---- one call over every candle == the reference -------------------------
BARS = {"BTCUSD": candles(1, start=90000.0), "SOLUSD": candles(2, start=140.0),
        "XAUUSD": candles(5, start=4200.0)}
END_U = T0 + N * M15 + 60
st = fresh()
st, ev = dtr.step(st, BARS, at(END_U))
for asset, bars in BARS.items():
    ref = reference(bars, dtr.cost_rate(asset), dtr.HOLD_FEE_DAY)
    got = trades_of(st, asset)
    check(f"catch-up makes the reference's trades on {asset} ({len(ref)} trades)",
          len(ref) >= 10 and same(got, ref))
reasons = {t["exit_reason"] for t in st["trades"]}
check("exits are stop loss, take profit, time limit or gap, and the first two both happen",
      reasons <= {"SL", "TP", "TIME", "GAP"} and {"SL", "TP"} <= reasons)
check("every order has this rule's profile, a target 3x the stop distance and a 24-hour limit",
      all(t["profile"] == "M15" and t["planned_rr"] == 3.0 and t["max_bars"] == 96
          and abs(abs(t["target"] - t["entry"]) - 3 * abs(t["entry"] - t["stop0"])) < 1e-9 * t["entry"]
          for t in st["trades"]))
check("the stop never moves", all(t["stop"] == t["stop0"] for t in st["trades"]))
check("coins pay 0.10% a trade, gold 0.04%",
      all(t["fee_rate"] == (0.0004 if t["asset"] == "XAUUSD" else 0.001) for t in st["trades"]))
check("balance is the start plus every order's P&L",
      abs(st["account"]["balance"] - (1000.0 + sum(t["pnl_usd"] for t in st["trades"]))) < 1e-6)

# ---- a few candles at a time (the engine's loop) == catch-up -------------
st2 = fresh()
u = T0 + 400 * M15
while u <= END_U:
    st2, _ = dtr.step(st2, BARS, at(u))
    u += 2777              # not aligned to candles, like a 5-minute loop that runs late
st2, _ = dtr.step(st2, BARS, at(END_U))
check("stepping a few candles at a time makes the same trades as catch-up",
      all(same(trades_of(st2, a), trades_of(st, a)) for a in BARS))
check("both runs end on the same balance",
      abs(st2["account"]["balance"] - st["account"]["balance"]) < 1e-6)

# ---- the 30-minute trend never looks ahead -------------------------------
btc = BARS["BTCUSD"]
tr0 = dtr.trend_of(btc)
i = next(k for k in range(900, N) if btc[k]["time"] % 1800 == 0 and tr0[k] != 0)
moved = [dict(b) for b in btc]
for b in moved[i + 1:]:            # the rest of that half hour, and everything after
    for f in ("open", "high", "low", "close"):
        b[f] *= 0.5 if tr0[i] > 0 else 2.0
check("a candle's trend doesn't change when later candles do",
      dtr.trend_of(moved)[:i + 1] == tr0[:i + 1])
check("the trend is up and down at times, and flat during the warm-up",
      1 in tr0 and -1 in tr0 and set(tr0[:400]) == {0})

# ---- nothing before the start, nothing on the forming candle -------------
late = fresh(started_u=T0 + 1400 * M15)
late, _ = dtr.step(late, BARS, at(END_U))
check("no order opens on a candle that closed before the account started",
      all(t["entry_u"] > T0 + 1400 * M15 for t in late["trades"] + list(late["open"].values())))
cut = T0 + 1000 * M15 + 100          # candle 999 closed 100 s ago, candle 1000 is forming
early = fresh()
early, _ = dtr.step(early, BARS, at(cut))
check("the forming candle never trades",
      all(early["demo_cursor"][a] == T0 + 999 * M15 for a in BARS))

# ---- silver waits for Yahoo's late candles --------------------------------
silver = {"XAGUSD": candles(4, start=55.0)}
s1 = fresh()
s1, _ = dtr.step(s1, silver, at(T0 + 1000 * M15 + 600))       # 10 min after candle 999 ends
s2 = fresh()
s2, _ = dtr.step(s2, silver, at(T0 + 1000 * M15 + 1500))      # 25 min after
check("a silver candle is not used until 20 minutes after it ends",
      s1["demo_cursor"]["XAGUSD"] == T0 + 998 * M15 and s2["demo_cursor"]["XAGUSD"] == T0 + 999 * M15)


# ---- exits on crafted candles ----------------------------------------------
def one_order(change):
    """A LONG at 100 (stop 99, target 103) opened as candle 500 begins, on a
    flat market where nothing else trades; `change` edits the candles."""
    bars = flat()
    change(bars)
    s = fresh(started_u=T0 + 500 * M15)
    s["open"]["BTCUSD|M15"] = {
        "asset": "BTCUSD", "profile": "M15", "direction": "LONG", "entry": 100.0,
        "entry_u": T0 + 500 * M15, "entry_time": dtr._ts(T0 + 500 * M15), "units": 1.0,
        "risk": 1.0, "stop": 99.0, "stop0": 99.0, "target": 103.0, "fee_rate": 0.001,
        "hold_fee_day": 0.0005, "notional_usd": 100.0, "bars_held": 0}
    s, _ = dtr.step(s, {"BTCUSD": bars}, at(T0 + 600 * M15 + 60))
    return s["trades"][-1] if s["trades"] else None


def edit(k, **f):
    return lambda bars: bars[k].update(f)


t = one_order(edit(502, low=98.5, high=103.5))
check("a candle that touches both the stop and the target counts as the stop",
      t and t["exit_reason"] == "SL" and t["exit"] == 99.0 and t["exit_time"] == dtr._ts(T0 + 503 * M15))
t = one_order(edit(502, high=103.2))
check("touching the target closes at the target",
      t and t["exit_reason"] == "TP" and t["exit"] == 103.0)
t = one_order(edit(502, open=104.0, high=104.5, low=104.0, close=104.2))
check("a candle that opens past the target closes at its open",
      t and t["exit_reason"] == "TP" and t["exit"] == 104.0)
t = one_order(edit(502, open=98.0, high=98.2, low=97.5, close=98.1))
check("a candle that opens past the stop closes at its open (GAP)",
      t and t["exit_reason"] == "GAP" and t["exit"] == 98.0)
t = one_order(lambda bars: None)
want = -(100.0 * 0.001 + 100.0 * 0.0005 * 1.0)      # flat after 96 candles = 1 day
check("an order still open after 96 candles closes at that candle's close",
      t and t["exit_reason"] == "TIME" and t["exit"] == 100.0
      and t["exit_time"] == dtr._ts(T0 + 596 * M15) and abs(t["pnl_usd"] - want) < 1e-9)

# ---- costs: round trip plus a fee for every day open ---------------------
st3 = fresh()
st3["open"]["ETHUSD|M15"] = {
    "asset": "ETHUSD", "profile": "M15", "direction": "LONG", "entry": 1500.0,
    "entry_u": T0, "entry_time": dtr._ts(T0), "units": 0.1, "risk": 60.0, "stop": 1440.0,
    "stop0": 1440.0, "target": 1680.0, "fee_rate": 0.001, "hold_fee_day": 0.0005,
    "notional_usd": 150.0}
st3, _ = dtr.close_all(st3, {"ETHUSD": (1500.0, T0)}, now=at(T0 + 2 * 86400))
t = st3["trades"][-1]
want = -(1500.0 * 0.001 + 1500.0 * 0.0005 * 2) * 0.1
check("closing flat after 2 days costs the round trip plus 2 days' fee",
      abs(t["pnl_usd"] - want) < 1e-9 and abs(t["fee_usd"] + want) < 1e-9 and t["days_held"] == 2.0)

# ---- an account on an older rule switches once ----------------------------
old = papertrader.new_session(None, note="old", balance=1013.72, max_leverage=3.0, risk_pct=0.5)
old["mode"] = "demo"
old["account"]["balance"] = 1021.33
old["trades"] = [{"asset": "BTCUSD", "pnl_usd": 7.61, "exit_reason": "TP", "profile": "DEMO"}]
old["demo_cursor"] = {"AAPL": T0}
old["open"] = {
    "AAPL|DEMO": {"asset": "AAPL", "profile": "DEMO", "direction": "SHORT", "entry": 347.0,
                  "entry_u": T0, "entry_time": dtr._ts(T0), "units": 0.6, "risk": 1.0,
                  "stop": 348.0, "target": 345.0, "notional_usd": 208.2},
    "HBARUSD|DEMO": {"asset": "HBARUSD", "profile": "DEMO", "direction": "LONG", "entry": 0.1,
                     "entry_u": T0, "entry_time": dtr._ts(T0), "units": 1000.0, "risk": 0.001,
                     "stop": 0.099, "target": 0.102, "notional_usd": 100.0}}
waited, ev = dtr.step(dict(old), BARS, at(END_U))
check("step() leaves an old-rule account alone until it is switched",
      ev and ev[0].startswith("WAIT") and set(waited["open"]) == {"AAPL|DEMO", "HBARUSD|DEMO"})
sw_at = T0 + 1450 * M15 + 120
new, ev = dtr.switch(old, {"AAPL": (346.0, sw_at), "HBARUSD": (0.101, sw_at)}, at(sw_at))
legacy = new["legacy_trades"]
check("switch closes the old orders at the given prices",
      not new["open"] and sorted((t["asset"], t["exit"], t["exit_reason"]) for t in legacy[1:])
      == [("AAPL", 346.0, "SWITCH"), ("HBARUSD", 0.101, "SWITCH")])
check("old orders pay the old 0.04% fee and no day fee",
      abs(legacy[1]["pnl_usd"] - (1.0 - 347.0 * 0.0004) * 0.6) < 1e-9
      or abs(legacy[2]["pnl_usd"] - (1.0 - 347.0 * 0.0004) * 0.6) < 1e-9)
check("switch keeps the old history and starts a clean record from today's balance",
      len(legacy) == 3 and new["trades"] == [] and new["strategy"] == "M15"
      and new["account"]["starting_balance"] == new["account"]["balance"]
      and new["first_started_at"] is not None and dtr._unix(new["started_at"]) == sw_at
      and new["demo_cursor"] == {})
again, ev2 = dtr.switch(new, {}, at(sw_at + 60))
check("switching twice does nothing", ev2 == [] and again is new)
new, _ = dtr.step(new, BARS, at(END_U))
check("after the switch, no order from before it",
      all(o["entry_u"] > sw_at for o in new["trades"] + list(new["open"].values())))

t4 = papertrader.new_session(None, note="4h", balance=1012.06, max_leverage=3.0, risk_pct=0.5)
t4["mode"], t4["strategy"] = "demo", "TREND4H"
t4["trades"] = [{"asset": "SOLUSD", "pnl_usd": 3.0, "exit_reason": "TRAIL", "profile": "TREND4H"}]
t4["open"] = {"ETHUSD|TREND4H": {
    "asset": "ETHUSD", "profile": "TREND4H", "direction": "LONG", "entry": 3000.0,
    "entry_u": T0, "entry_time": dtr._ts(T0), "units": 0.1, "risk": 90.0, "stop": 2910.0,
    "stop0": 2910.0, "best": 3000.0, "target": None, "fee_rate": 0.001,
    "hold_fee_day": 0.0005, "notional_usd": 300.0}}
moved4, ev = dtr.switch(t4, {"ETHUSD": (3030.0, T0 + 2 * 86400)}, at(T0 + 2 * 86400))
check("a 4-hour trend account switches too, its open order paying its own day fee",
      moved4["strategy"] == "M15" and not moved4["open"] and moved4["trades"] == []
      and abs(moved4["legacy_trades"][-1]["pnl_usd"] - (30.0 - 3.0 - 3.0) * 0.1) < 1e-9
      and moved4["legacy_trades"][-1]["exit_reason"] == "SWITCH")
check("a new account starts on this rule", accounts.new_demo_session(500.0, 1.0)["strategy"] == "M15")

mixed = fresh(started_u=T0 + 1490 * M15)
mixed["open"] = {
    "BTCUSD|DEMO": {"asset": "BTCUSD", "profile": "DEMO", "direction": "LONG", "entry": 40000.0,
                    "entry_u": T0, "entry_time": dtr._ts(T0), "units": 0.01, "risk": 100.0,
                    "stop": 39900.0, "target": 40200.0, "notional_usd": 400.0},
    "SOLUSD|M15": {"asset": "SOLUSD", "profile": "M15", "direction": "LONG", "entry": 50.0,
                   "entry_u": T0, "entry_time": dtr._ts(T0), "units": 1.0, "risk": 3.0,
                   "stop": 47.0, "stop0": 47.0, "target": 59.0, "fee_rate": 0.001,
                   "hold_fee_day": 0.0005, "notional_usd": 50.0}}
mixed = accounts.switch_if_old(1, mixed, BARS)        # BTCUSD's price comes from BARS: no network
last_btc = max(BARS["BTCUSD"], key=lambda b: b["time"])["close"]
check("an old-rule order on a switched account is closed at the latest price; ours stays",
      list(mixed["open"]) == ["SOLUSD|M15"] and mixed["trades"][-1]["asset"] == "BTCUSD"
      and mixed["trades"][-1]["exit_reason"] == "SWITCH" and mixed["trades"][-1]["exit"] == last_btc)
calm = accounts.switch_if_old(1, mixed, BARS)
check("an account with only this rule's orders is left as it is", calm is mixed and len(calm["trades"]) == 1)

# ---- 15-minute candles merge into 30-minute ones on UTC boundaries -------
q = [{"time": T0 + M15 * k + (60 if k == 2 else 0), "open": 10 + k, "high": 20 + k,
      "low": 5 - k * 0.1, "close": 11 + k} for k in range(5)]
m = dtr.merge_bars(list(reversed(q)))
check("15-minute candles merge into 30-minute candles",
      [x["time"] for x in m] == [T0, T0 + 1800, T0 + 3600]
      and m[0] == {"time": T0, "open": 10, "high": 21, "low": 5 - 0.1, "close": 12}
      and m[1]["open"] == 12 and m[1]["close"] == 14 and m[2]["close"] == 15)

print(f"\n{'all passed' if not fails else str(fails) + ' FAILED'}")
sys.exit(1 if fails else 0)
