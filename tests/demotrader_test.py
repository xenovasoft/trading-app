"""Offline checks for demotrader.py, the 4-hour trend and dip-buy rule user
accounts trade: made-up candles, no network.

    python tests/demotrader_test.py

The reference below is the backtest's loop written out independently, one
kind of order at a time; the live step() must make exactly its trades,
whether it sees every candle at once (catch-up) or a few at a time (the
engine's 5-minute loop).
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
N = 700
T0 = int(dt.datetime(2026, 1, 1, tzinfo=dt.timezone.utc).timestamp())


def check(name, ok):
    global fails
    print(("ok   " if ok else "FAIL ") + name)
    fails += not ok


def candles(seed, n=N, start=100.0):
    """Trends up, down and sideways, with dips and the odd gap: enough
    breakouts, dips and trailing-stop exits of every kind."""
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


def reference(bars, rate, hold_day, kind):
    """[(entry_u, exit_u, direction, exit_price, R, reason)] for one kind of
    order ("trend" or "dip") by the rule in demotrader's docstring, written
    without its code."""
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
    first = 3.0 if kind == "trend" else 2.5
    out, pos = [], None
    for i in range(201, len(bars)):
        b = bars[i]
        if pos:
            L = pos["d"] > 0
            if (b["low"] <= pos["st"]) if L else (b["high"] >= pos["st"]):
                gap = (b["open"] < pos["st"]) if L else (b["open"] > pos["st"])
                x = b["open"] if gap else pos["st"]
                why = "GAP" if gap else ("SL" if pos["st"] == pos["st0"] else "TRAIL")
                days = (b["time"] + H4 - pos["t"]) / 86400
                r = ((x - pos["e"]) * pos["d"] - pos["e"] * rate - pos["e"] * hold_day * days) / pos["dist"]
                out.append((pos["t"], b["time"] + H4, "LONG" if L else "SHORT", x, r, why))
                pos = None
            else:
                pos["best"] = max(pos["best"], c[i]) if L else min(pos["best"], c[i])
                nt = pos["best"] - 4 * atr[i] if L else pos["best"] + 4 * atr[i]
                pos["st"] = max(pos["st"], nt) if L else min(pos["st"], nt)
            continue
        hh = max(x["high"] for x in bars[i - 20:i])
        ll = min(x["low"] for x in bars[i - 20:i])
        up = c[i] > e200[i] and e50[i] > e200[i]
        down = c[i] < e200[i] and e50[i] < e200[i]
        if kind == "trend":
            d = 1 if (up and c[i] > hh) else (-1 if (down and c[i] < ll) else 0)
        else:
            d = 1 if (up and c[i] < ll) else (-1 if (down and c[i] > hh) else 0)
        if d:
            e = c[i] * (1 + d * rate / 2)
            dist = first * atr[i]
            pos = {"d": d, "e": e, "dist": dist, "st": e - d * dist, "st0": e - d * dist,
                   "best": c[i], "t": b["time"] + H4}
    return out


def fresh(balance=1000.0, lev=3.0, started_u=T0):
    st = accounts.new_demo_session(balance, lev, note="test")
    st["started_at"] = dt.datetime.fromtimestamp(started_u, dt.timezone.utc).isoformat()
    return st


def at(u):
    return dt.datetime.fromtimestamp(u, dt.timezone.utc)


def trades_of(st, asset, profile):
    return [(t["entry_u"], dtr._unix(t["exit_time"] + "+00:00"), t["direction"], t["exit"],
             t["r_multiple"], t["exit_reason"])
            for t in st["trades"] if t["asset"] == asset and t["profile"] == profile]


def same(a, b):
    return len(a) == len(b) and all(
        x[:3] == y[:3] and x[5] == y[5] and abs(x[3] - y[3]) < 1e-9 * max(1, abs(y[3]))
        and abs(x[4] - y[4]) < 1e-9 for x, y in zip(a, b))


KINDS = {"TREND4H": "trend", "DIP4H": "dip"}

# ---- one call over every candle == the reference -------------------------
BARS = {"BTCUSD": candles(1, start=45000.0), "SOLUSD": candles(2, start=60.0),
        "XAUUSD": candles(5, start=3800.0)}
END_U = T0 + N * H4 + 60
st = fresh()
st, ev = dtr.step(st, BARS, at(END_U))
for asset, bars in BARS.items():
    for profile, kind in KINDS.items():
        ref = reference(bars, dtr.cost_rate(asset), dtr.HOLD_FEE_DAY, kind)
        got = trades_of(st, asset, profile)
        check(f"catch-up makes the reference's {profile} trades on {asset} ({len(ref)} trades)",
              len(ref) >= 4 and same(got, ref))
reasons = {t["exit_reason"] for t in st["trades"]}
check("exits are only stop, trailing stop or gap", reasons <= {"SL", "TRAIL", "GAP"} and "TRAIL" in reasons)
check("orders carry no target, and only this rule's two kinds",
      all(t["target"] is None for t in st["trades"])
      and {t["profile"] for t in st["trades"]} == {"TREND4H", "DIP4H"})
check("first stops: 3 ATR for trend orders, 2.5 for dips (risk = stop distance)",
      all(abs(abs(t["entry"] - t["stop0"]) - t["risk"]) < 1e-9 * t["entry"] for t in st["trades"]))
check("coins pay 0.10% a trade, gold 0.04%",
      all(t["fee_rate"] == (0.0004 if t["asset"] == "XAUUSD" else 0.001) for t in st["trades"]))
check("each order risks 0.3% of the balance it opened on",
      all(abs(t["risk_usd"] - 0.003 * (t["balance_after"] - t["pnl_usd"])) < 0.5 for t in st["trades"]))
check("balance is the start plus every order's P&L",
      abs(st["account"]["balance"] - (1000.0 + sum(t["pnl_usd"] for t in st["trades"]))) < 1e-6)
both = [(t1, t2) for t1 in st["trades"] for t2 in st["trades"]
        if t1["asset"] == t2["asset"] and t1["profile"] == "TREND4H" and t2["profile"] == "DIP4H"
        and t1["entry_u"] < dtr._unix(t2["exit_time"] + "+00:00") and t2["entry_u"] < dtr._unix(t1["exit_time"] + "+00:00")]
check("a trend order and a dip order can be open on one market at once", len(both) > 0)

# ---- a few candles at a time (the engine's loop) == catch-up -------------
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
check("stepping a few candles at a time makes the same trades as catch-up",
      all(same(trades_of(st2, a, p), trades_of(st, a, p)) for a in BARS for p in KINDS))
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
st3["open"]["ETHUSD|DIP4H"] = {
    "asset": "ETHUSD", "profile": "DIP4H", "direction": "LONG", "entry": 1500.0,
    "entry_u": T0, "entry_time": dtr._ts(T0), "units": 0.1, "risk": 60.0, "stop": 1440.0,
    "stop0": 1440.0, "best": 1500.0, "target": None, "fee_rate": 0.001,
    "hold_fee_day": 0.0005, "notional_usd": 150.0}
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
      len(legacy) == 3 and new["trades"] == [] and new["strategy"] == "TREND4H_DIP"
      and new["account"]["starting_balance"] == new["account"]["balance"]
      and new["first_started_at"] is not None and dtr._unix(new["started_at"]) == sw_at
      and new["demo_cursor"] == {})
again, ev2 = dtr.switch(new, {}, at(sw_at + 60))
check("switching twice does nothing", ev2 == [] and again is new)
new, _ = dtr.step(new, BARS, at(END_U))
check("after the switch, no order from before it",
      all(o["entry_u"] > sw_at for o in new["trades"] + list(new["open"].values())))

m15 = papertrader.new_session(None, note="15m", balance=1012.06, max_leverage=3.0, risk_pct=0.5)
m15["mode"], m15["strategy"] = "demo", "M15"
m15["account"]["balance"] = 939.59
m15["trades"] = [{"asset": "XAUUSD", "pnl_usd": -4.62, "exit_reason": "SL", "profile": "M15"}]
m15["open"] = {"SOLUSD|M15": {
    "asset": "SOLUSD", "profile": "M15", "direction": "SHORT", "entry": 59.59,
    "entry_u": T0, "entry_time": dtr._ts(T0), "units": 5.0, "risk": 0.84, "stop": 60.43,
    "stop0": 60.43, "target": 57.06, "fee_rate": 0.001, "hold_fee_day": 0.0005,
    "notional_usd": 297.95}}
moved, ev = dtr.switch(m15, {"SOLUSD": (59.85, T0 + 43200)}, at(T0 + 43200))
check("a 15-minute account switches too, its open order paying its own day fee",
      moved["strategy"] == "TREND4H_DIP" and not moved["open"] and moved["trades"] == []
      and abs(moved["legacy_trades"][-1]["pnl_usd"]
              - (-0.26 - 59.59 * 0.001 - 59.59 * 0.0005 * 0.5) * 5.0) < 1e-9
      and len(moved["legacy_trades"]) == 2)
check("a new account starts on this rule at 0.3% risk",
      accounts.new_demo_session(500.0, 1.0)["strategy"] == "TREND4H_DIP"
      and accounts.new_demo_session(500.0, 1.0)["account"]["risk_pct"] == 0.3)

mixed = fresh(started_u=T0 + 690 * H4)
mixed["open"] = {
    "BTCUSD|M15": {"asset": "BTCUSD", "profile": "M15", "direction": "LONG", "entry": 40000.0,
                   "entry_u": T0, "entry_time": dtr._ts(T0), "units": 0.01, "risk": 100.0,
                   "stop": 39900.0, "target": 40300.0, "notional_usd": 400.0},
    "SOLUSD|TREND4H": {"asset": "SOLUSD", "profile": "TREND4H", "direction": "LONG", "entry": 50.0,
                       "entry_u": T0, "entry_time": dtr._ts(T0), "units": 1.0, "risk": 3.0,
                       "stop": 47.0, "stop0": 47.0, "best": 50.0, "target": None,
                       "fee_rate": 0.001, "notional_usd": 50.0},
    "SOLUSD|DIP4H": {"asset": "SOLUSD", "profile": "DIP4H", "direction": "LONG", "entry": 48.0,
                     "entry_u": T0, "entry_time": dtr._ts(T0), "units": 1.0, "risk": 2.5,
                     "stop": 45.5, "stop0": 45.5, "best": 48.0, "target": None,
                     "fee_rate": 0.001, "notional_usd": 48.0}}
mixed = accounts.switch_if_old(1, mixed, BARS)        # BTCUSD's price comes from BARS: no network
last_btc = max(BARS["BTCUSD"], key=lambda b: b["time"])["close"]
check("an old-rule order on a switched account is closed at the latest price; ours stay",
      sorted(mixed["open"]) == ["SOLUSD|DIP4H", "SOLUSD|TREND4H"] and mixed["trades"][-1]["asset"] == "BTCUSD"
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
