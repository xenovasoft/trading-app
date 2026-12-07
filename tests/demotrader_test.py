"""Offline checks for demotrader.py, the 4-hour trend rule user accounts
trade: made-up candles, no network.

    python tests/demotrader_test.py

The reference below is the backtest's loop written out independently; the
live step() must make exactly its trades, whether it sees every candle at
once (catch-up) or one at a time (the engine's 5-minute loop).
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
H4 = 14400
T0 = int(dt.datetime(2026, 1, 1, tzinfo=dt.timezone.utc).timestamp())


def check(name, ok):
    global fails
    print(("ok   " if ok else "FAIL ") + name)
    fails += not ok


def candles(seed, n=700, start=100.0):
    """Trends up, down and sideways, with the odd gap: enough breakouts
    and trailing-stop exits of every kind."""
    rnd = random.Random(seed)
    out, px = [], start
    for i in range(n):
        drift = (0.004, -0.005, 0.0, 0.006, -0.003)[(i // 90) % 5]
        o = px * (1 + (rnd.gauss(0, 0.02) if rnd.random() < 0.02 else 0.0))   # rare gap
        c = o * (1 + drift + rnd.gauss(0, 0.012))
        h = max(o, c) * (1 + abs(rnd.gauss(0, 0.006)))
        l = min(o, c) * (1 - abs(rnd.gauss(0, 0.006)))
        out.append({"time": T0 + i * H4, "open": o, "high": h, "low": l, "close": c})
        px = c
    return out


def reference(bars, rate, hold_day):
    """[(entry_u, exit_u, direction, exit_price, R)] by the rule in the
    docstring of demotrader, written without its code."""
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
        a = tr if a is None else a + (tr - a) / 20
        atr.append(a)
        prev = b["close"]
    c = [b["close"] for b in bars]
    e50, e200 = ema(c, 50), ema(c, 200)
    out, pos = [], None
    for i in range(201, len(bars)):
        b = bars[i]
        if pos:
            L = pos["d"] > 0
            if (b["low"] <= pos["st"]) if L else (b["high"] >= pos["st"]):
                gap = (b["open"] < pos["st"]) if L else (b["open"] > pos["st"])
                x = b["open"] if gap else pos["st"]
                days = (b["time"] + H4 - pos["t"]) / 86400
                r = ((x - pos["e"]) * pos["d"] - pos["e"] * rate - pos["e"] * hold_day * days) / pos["dist"]
                out.append((pos["t"], b["time"] + H4, "LONG" if L else "SHORT", x, r))
                pos = None
            else:
                pos["best"] = max(pos["best"], c[i]) if L else min(pos["best"], c[i])
                nt = pos["best"] - 3 * atr[i] if L else pos["best"] + 3 * atr[i]
                pos["st"] = max(pos["st"], nt) if L else min(pos["st"], nt)
            continue
        hh = max(x["high"] for x in bars[i - 20:i])
        ll = min(x["low"] for x in bars[i - 20:i])
        d = 1 if (c[i] > hh and c[i] > e200[i] and e50[i] > e200[i]) else (
            -1 if (c[i] < ll and c[i] < e200[i] and e50[i] < e200[i]) else 0)
        if d:
            e = c[i] * (1 + d * rate / 2)
            dist = 3 * atr[i]
            pos = {"d": d, "e": e, "dist": dist, "st": e - d * dist, "best": c[i], "t": b["time"] + H4}
    return out


def fresh(balance=1000.0, lev=3.0, started_u=T0):
    st = accounts.new_demo_session(balance, lev, note="test")
    st["started_at"] = dt.datetime.fromtimestamp(started_u, dt.timezone.utc).isoformat()
    return st


def at(u):
    return dt.datetime.fromtimestamp(u, dt.timezone.utc)


def trades_of(st, asset):
    return [(t["entry_u"], dtr._unix(t["exit_time"] + "+00:00"), t["direction"], t["exit"], t["r_multiple"])
            for t in st["trades"] if t["asset"] == asset]


def same(a, b):
    return len(a) == len(b) and all(
        x[:3] == y[:3] and abs(x[3] - y[3]) < 1e-9 * max(1, abs(y[3])) and abs(x[4] - y[4]) < 1e-9
        for x, y in zip(a, b))


# ---- one call over every candle == the reference -------------------------
BARS = {"BTCUSD": candles(1, start=45000.0), "SOLUSD": candles(2, start=60.0),
        "XAUUSD": candles(5, start=3800.0)}
END_U = T0 + 700 * H4 + 60
st = fresh()
st, ev = dtr.step(st, BARS, at(END_U))
for asset, bars in BARS.items():
    ref = reference(bars, dtr.cost_rate(asset), dtr.HOLD_FEE_DAY)
    got = trades_of(st, asset)
    check(f"catch-up makes the reference's trades on {asset} ({len(ref)} trades)",
          len(ref) >= 5 and same(got, ref))
reasons = {t["exit_reason"] for t in st["trades"]}
check("exits are only stop, trailing stop or gap", reasons <= {"SL", "TRAIL", "GAP"} and "TRAIL" in reasons)
check("orders carry no target and this rule's profile",
      all(t["target"] is None and t["profile"] == "TREND4H" for t in st["trades"]))
check("coins pay 0.10% a trade, gold 0.04%",
      all(t["fee_rate"] == (0.0004 if t["asset"] == "XAUUSD" else 0.001) for t in st["trades"]))
check("balance is the start plus every order's P&L",
      abs(st["account"]["balance"] - (1000.0 + sum(t["pnl_usd"] for t in st["trades"]))) < 1e-6)

# ---- one candle at a time (the engine's loop) == catch-up ----------------
st2, stops, loosened = fresh(), {}, False
u = T0 + 200 * H4
while u <= END_U:
    st2, _ = dtr.step(st2, BARS, at(u))
    for k, o in st2["open"].items():
        prev = stops.get((k, o["entry_u"]))
        if prev is not None and ((o["stop"] < prev) if o["direction"] == "LONG" else (o["stop"] > prev)):
            loosened = True
        stops[(k, o["entry_u"])] = o["stop"]
    u += 3600 * 3          # not aligned to candles, like a 5-minute loop that runs late
st2, _ = dtr.step(st2, BARS, at(END_U))
check("stepping candle by candle makes the same trades as catch-up",
      all(same(trades_of(st2, a), trades_of(st, a)) for a in BARS))
check("a trailing stop only ever moves in the order's favour", not loosened and len(stops) > 5)
check("both runs end on the same balance",
      abs(st2["account"]["balance"] - st["account"]["balance"]) < 1e-6)

# ---- nothing before the start, nothing on the forming candle -------------
late = fresh(started_u=T0 + 650 * H4)
late, _ = dtr.step(late, BARS, at(END_U))
check("no order opens on a candle that closed before the account started",
      all(t["entry_u"] > T0 + 650 * H4 for t in late["trades"] + list(late["open"].values())))
cut = T0 + 600 * H4 + 100          # candle 599 closed 100 s ago, candle 600 is forming
early = fresh()
early, _ = dtr.step(early, BARS, at(cut))
check("the forming candle never trades",
      all(early["demo_cursor"][a] == T0 + 599 * H4 for a in BARS))

# ---- silver waits for Yahoo's late last hour -----------------------------
silver = {"XAGUSD": candles(4, start=45.0)}
s1 = fresh()
s1, _ = dtr.step(s1, silver, at(T0 + 600 * H4 + 600))       # 10 min after candle 599 ends
s2 = fresh()
s2, _ = dtr.step(s2, silver, at(T0 + 600 * H4 + 1500))      # 25 min after
check("a silver candle is not used until 20 minutes after it ends",
      s1["demo_cursor"]["XAGUSD"] == T0 + 598 * H4 and s2["demo_cursor"]["XAGUSD"] == T0 + 599 * H4)

# ---- costs: round trip plus a fee for every day open ---------------------
st3 = fresh()
st3["open"]["ETHUSD|TREND4H"] = {
    "asset": "ETHUSD", "profile": "TREND4H", "direction": "LONG", "entry": 1500.0,
    "entry_u": T0, "entry_time": dtr._ts(T0), "units": 0.1, "risk": 60.0, "stop": 1440.0,
    "stop0": 1440.0, "best": 1500.0, "target": None, "fee_rate": 0.001, "notional_usd": 150.0}
st3, _ = dtr.close_all(st3, {"ETHUSD": (1500.0, T0)}, now=at(T0 + 2 * 86400))
t = st3["trades"][-1]
want = -(1500.0 * 0.001 + 1500.0 * 0.0005 * 2) * 0.1
check("closing flat after 2 days costs the round trip plus 2 days' fee",
      abs(t["pnl_usd"] - want) < 1e-9 and abs(t["fee_usd"] + want) < 1e-9 and t["days_held"] == 2.0)

# ---- an account on the old 5-minute rule switches once -------------------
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
sw_at = T0 + 680 * H4 + 120
new, ev = dtr.switch(old, {"AAPL": (346.0, sw_at), "HBARUSD": (0.101, sw_at)}, at(sw_at))
legacy = new["legacy_trades"]
check("switch closes the old orders at the given prices",
      not new["open"] and sorted((t["asset"], t["exit"], t["exit_reason"]) for t in legacy[1:])
      == [("AAPL", 346.0, "SWITCH"), ("HBARUSD", 0.101, "SWITCH")])
check("old orders pay the old 0.04% fee and no day fee",
      abs(legacy[1]["pnl_usd"] - (1.0 - 347.0 * 0.0004) * 0.6) < 1e-9
      or abs(legacy[2]["pnl_usd"] - (1.0 - 347.0 * 0.0004) * 0.6) < 1e-9)
check("switch keeps the old history and starts a clean record from today's balance",
      len(legacy) == 3 and new["trades"] == [] and new["strategy"] == "TREND4H"
      and new["account"]["starting_balance"] == new["account"]["balance"]
      and new["first_started_at"] is not None and dtr._unix(new["started_at"]) == sw_at
      and new["demo_cursor"] == {})
again, ev2 = dtr.switch(new, {}, at(sw_at + 60))
check("switching twice does nothing", ev2 == [] and again is new)
new, _ = dtr.step(new, BARS, at(END_U))
check("after the switch, no order from before it",
      all(o["entry_u"] > sw_at for o in new["trades"] + list(new["open"].values())))
check("a new account starts on this rule", accounts.new_demo_session(500.0, 1.0)["strategy"] == "TREND4H")
mixed = fresh(started_u=T0 + 690 * H4)
mixed["open"] = {
    "BTCUSD|DEMO": {"asset": "BTCUSD", "profile": "DEMO", "direction": "LONG", "entry": 40000.0,
                    "entry_u": T0, "entry_time": dtr._ts(T0), "units": 0.01, "risk": 100.0,
                    "stop": 39900.0, "target": 40200.0, "notional_usd": 400.0},
    "SOLUSD|TREND4H": {"asset": "SOLUSD", "profile": "TREND4H", "direction": "LONG", "entry": 50.0,
                       "entry_u": T0, "entry_time": dtr._ts(T0), "units": 1.0, "risk": 3.0,
                       "stop": 47.0, "stop0": 47.0, "best": 50.0, "target": None,
                       "fee_rate": 0.001, "notional_usd": 50.0}}
mixed = accounts.switch_if_old(1, mixed, BARS)        # BTCUSD's price comes from BARS: no network
last_btc = max(BARS["BTCUSD"], key=lambda b: b["time"])["close"]
check("an old-rule order on a switched account is closed at the latest price; ours stays",
      list(mixed["open"]) == ["SOLUSD|TREND4H"] and mixed["trades"][-1]["asset"] == "BTCUSD"
      and mixed["trades"][-1]["exit_reason"] == "SWITCH" and mixed["trades"][-1]["exit"] == last_btc)
calm = accounts.switch_if_old(1, mixed, BARS)
check("an account with only this rule's orders is left as it is", calm is mixed and len(calm["trades"]) == 1)

# ---- 1-hour candles merge into 4-hour ones on UTC boundaries -------------
hours = [{"time": T0 + 3600 * k + (1800 if k == 6 else 0), "open": 10 + k, "high": 20 + k,
          "low": 5 - k * 0.1, "close": 11 + k} for k in range(9)]
m = dtr.merge_bars(list(reversed(hours)))
check("1-hour candles merge into 4-hour candles",
      [x["time"] for x in m] == [T0, T0 + H4, T0 + 2 * H4]
      and m[0] == {"time": T0, "open": 10, "high": 23, "low": 5 - 0.3, "close": 14}
      and m[1]["open"] == 14 and m[1]["close"] == 18 and m[2]["close"] == 19)

print(f"\n{'all passed' if not fails else str(fails) + ' FAILED'}")
sys.exit(1 if fails else 0)
