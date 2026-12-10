"""Offline checks for brokerlink.py: a fake MetaApi, no network, no keys.

    python tests/brokerlink_test.py
"""
import datetime as dt
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
import brokerlink as bl

NOW = dt.datetime(2026, 12, 7, 15, 0, tzinfo=dt.timezone.utc)
NOW_U = int(NOW.timestamp())
ENV = {"METAAPI_TOKEN": "fake-token", "METAAPI_ACCOUNT_ID": "fake-acct",
       "BROKER_MIRROR": "on", "BROKER_USER": "tester"}
fails = 0


def check(name, ok):
    global fails
    print(("ok   " if ok else "FAIL ") + name)
    fails += not ok


class FakeApi:
    def __init__(self, kind="ACCOUNT_TRADE_MODE_DEMO", equity=2000.0, positions=None,
                 symbols=("XAUUSDm", "BTCUSDm", "AAPLm"), fail_modify=False, fail_open=False,
                 mode=None):
        self.kind, self.equity, self.mode = kind, equity, mode
        self.pos = list(positions or [])
        self.syms = list(symbols)
        self.fail_modify, self.fail_open = fail_modify, fail_open
        self.calls = []
        self.n = 0

    def info(self):
        out = {"type": self.kind, "equity": self.equity}
        if self.mode:
            out["marginMode"] = self.mode
        return out

    def positions(self):
        return [dict(p) for p in self.pos]

    def symbols(self):
        return self.syms

    def spec(self, s):
        return {"BTCUSDm": {"contractSize": 1, "volumeStep": 0.01, "minVolume": 0.01, "maxVolume": 100},
                "XAUUSDm": {"contractSize": 100, "volumeStep": 0.01, "minVolume": 0.01, "maxVolume": 200},
                "AAPLm": {"contractSize": 1, "volumeStep": 1, "minVolume": 1, "maxVolume": 1000}}[s]

    def trade(self, body):
        self.calls.append(body)
        a = body["actionType"]
        if a in ("ORDER_TYPE_BUY", "ORDER_TYPE_SELL"):
            if self.fail_open:
                raise bl.BrokerError("refused")
            self.n += 1
            pid = f"p{self.n}"
            self.pos.append({"id": pid, "symbol": body["symbol"], "volume": body["volume"],
                             "clientId": body["clientId"], "openPrice": 100.5 if body["symbol"] == "AAPLm" else 47000.0})
            return {"stringCode": "TRADE_RETCODE_DONE", "positionId": pid}
        if a == "POSITION_MODIFY":
            if self.fail_modify:
                raise bl.BrokerError("invalid stops")
            for p in self.pos:
                if p["id"] == body["positionId"]:
                    p["stopLoss"] = body.get("stopLoss")
                    p["takeProfit"] = body.get("takeProfit")
            return {"stringCode": "TRADE_RETCODE_DONE"}
        if a == "POSITION_CLOSE_ID":
            self.pos = [p for p in self.pos if p["id"] != body["positionId"]]
            return {"stringCode": "TRADE_RETCODE_DONE"}
        raise AssertionError(a)


def order(asset="BTCUSD", direction="LONG", age=60, units=0.02, entry=46900.0, stop=46600.0, target=47500.0):
    return {"asset": asset, "direction": direction, "entry_time": f"t{age}{asset}",
            "entry_u": NOW_U - age, "units": units, "entry": entry, "stop": stop, "target": target}


def demo(*orders, status="ARMED", balance=1000.0):
    return {"status": status, "account": {"balance": balance},
            "open": {f"{o['asset']}|DEMO": o for o in orders}}


def store(mem=None):
    box = {"m": mem}
    return (lambda: box["m"], lambda s: box.__setitem__("m", s)), box


def run(api, st, env=ENV, mem=None):
    s, box = store(mem)
    return bl.cycle(env=env, api=api, demo_state=st, store=s, now=NOW), box["m"]


# 1. off by default, and every switch is needed
check("off with no settings", bl.cycle(env={})[0].startswith("broker mirror off"))
for k in ENV:
    e = dict(ENV); e.pop(k)
    check(f"off without {k}", bl.cycle(env=e)[0].startswith("broker mirror off"))
e = dict(ENV, BROKER_MIRROR="yes")
check("only the word 'on' turns it on", bl.cycle(env=e)[0].startswith("broker mirror off"))

# 2. a REAL account is refused unless the owner allows it
api = FakeApi(kind="ACCOUNT_TRADE_MODE_REAL")
log, _ = run(api, demo(order()))
check("real account refused", "refused" in log[0] and not api.calls)
api = FakeApi(kind="ACCOUNT_TRADE_MODE_CONTEST")
log, _ = run(api, demo(order()))
check("contest account refused too", "refused" in log[0] and not api.calls)
api = FakeApi(kind="ACCOUNT_TRADE_MODE_REAL")
log, _ = run(api, demo(order()), env=dict(ENV, BROKER_ALLOW_REAL="yes"))
check("real account only with BROKER_ALLOW_REAL=yes", any(c["actionType"] == "ORDER_TYPE_BUY" for c in api.calls))

# 2b. a netting account would merge a trend and a dip order on one market
api = FakeApi(mode="ACCOUNT_MARGIN_MODE_RETAIL_NETTING")
log, _ = run(api, demo(order()))
check("netting account refused", "refused" in log[0] and "hedging" in log[0] and not api.calls)
api = FakeApi(mode="ACCOUNT_MARGIN_MODE_RETAIL_HEDGING")
log, _ = run(api, demo(order()))
check("hedging account copies orders", any(c["actionType"] == "ORDER_TYPE_BUY" for c in api.calls))

# 3. opening: symbol suffix, size scaled by equity, stop/target from the fill
api = FakeApi(equity=2000.0)
log, mem = run(api, demo(order(units=0.02)))
buy = [c for c in api.calls if c["actionType"] == "ORDER_TYPE_BUY"]
mod = [c for c in api.calls if c["actionType"] == "POSITION_MODIFY"]
check("opens on the suffixed symbol", buy and buy[0]["symbol"] == "BTCUSDm")
check("size = demo units x equity/balance, in lots", buy and abs(buy[0]["volume"] - 0.04) < 1e-9)
check("stop and target keep the demo's distances from the broker fill",
      mod and abs(mod[0]["stopLoss"] - (47000 - 300)) < 1e-6 and abs(mod[0]["takeProfit"] - (47000 + 600)) < 1e-6)
check("clientId within 31 characters and tagged", buy and len(buy[0]["clientId"]) <= 31 and buy[0]["clientId"].startswith("GSB_"))
check("remembers the day's starting equity", mem["day_start_equity"] == 2000.0)

# 4. same cycle again: nothing new
calls = len(api.calls)
log, _ = run(api, demo(order(units=0.02)), mem=mem)
check("already copied: no new trade", len(api.calls) == calls)

# 5. a short order gets the stop above the fill
api = FakeApi()
run(api, demo(order(direction="SHORT", entry=46900, stop=47200, target=46300)))
mod = [c for c in api.calls if c["actionType"] == "POSITION_MODIFY"][0]
check("short: stop above, target below", mod["stopLoss"] > 47000 > mod["takeProfit"])

# 6. a stop that can't be set closes the position at once
api = FakeApi(fail_modify=True)
log, _ = run(api, demo(order()))
check("no stop -> closed straight away", not api.pos and any("closing" in l for l in log))

# 7. old demo orders are not chased
api = FakeApi()
log, _ = run(api, demo(order(age=bl.FRESH_SECS + 60)))
check("an order older than FRESH_SECS is not opened", not api.calls)

# 8. under the broker's minimum lot: skipped, never rounded up
api = FakeApi(equity=1000.0)
log, _ = run(api, demo(order(asset="XAUUSD", units=0.5, entry=4200, stop=4190, target=4220)))
check("under min lot skipped", not api.calls and any("minimum lot" in l for l in log))

# 9. a market the broker doesn't have is skipped
api = FakeApi()
log, _ = run(api, demo(order(asset="HYPEUSD", units=10, entry=30, stop=29, target=32)))
check("unknown symbol skipped", not api.calls and any("no such symbol" in l for l in log))

# 10. closing when the demo order closes; positions opened by hand are never touched
cid = bl.client_id(order())
api = FakeApi(positions=[{"id": "p9", "symbol": "BTCUSDm", "clientId": cid},
                         {"id": "hand", "symbol": "EURUSDm", "clientId": ""},
                         {"id": "hand2", "symbol": "XAUUSDm", "clientId": "MY_OWN"}])
log, _ = run(api, demo())
check("demo order gone -> MT5 position closed", [p["id"] for p in api.pos] == ["hand", "hand2"])

# 11. the demo account stopped: close ours, open nothing
api = FakeApi(positions=[{"id": "p9", "symbol": "BTCUSDm", "clientId": cid}])
log, _ = run(api, demo(order(), status="STOPPED"))
check("stopped demo -> ours closed, none opened", not api.pos and not any(c["actionType"].startswith("ORDER") for c in api.calls))

# 12. max open positions
api = FakeApi(symbols=("BTCUSDm", "XAUUSDm", "AAPLm", "ETHUSDm", "SOLUSDm"))
api.spec = lambda s: {"contractSize": 1, "volumeStep": 0.01, "minVolume": 0.01, "maxVolume": 100}
orders = [order(asset=a, age=60 + i) for i, a in enumerate(("BTCUSD", "AAPL", "ETHUSD", "SOLUSD"))]
log, _ = run(api, demo(*orders), env=dict(ENV, BROKER_MAX_OPEN="2"))
check("never more than BROKER_MAX_OPEN", len(api.pos) == 2)

# 13. daily loss limit: close everything, open nothing, until the next UTC day
api = FakeApi(equity=960.0, positions=[{"id": "p9", "symbol": "BTCUSDm", "clientId": cid}])
mem0 = {"day": NOW.strftime("%Y-%m-%d"), "day_start_equity": 1000.0, "halted": False}
log, mem = run(api, demo(order(), order(asset="AAPL", units=5, entry=100, stop=99, target=102)), mem=mem0)
check("loss limit -> ours closed, nothing opened", not api.pos and not any(c["actionType"].startswith("ORDER") for c in api.calls))
check("halt is remembered", mem["halted"] is True)
api = FakeApi(equity=1000.0)
log, mem = run(api, demo(order()), mem=mem)
check("still halted the same day even after equity recovers", not api.calls)
mem["day"] = "2026-12-06"
api = FakeApi(equity=1000.0)
log, mem = run(api, demo(order()), mem=mem)
check("a new day lifts the halt", any(c["actionType"] == "ORDER_TYPE_BUY" for c in api.calls) and mem["halted"] is False)

# 14. a refused open is reported, nothing else happens
api = FakeApi(fail_open=True)
log, _ = run(api, demo(order()))
check("refused open reported", any("open failed" in l for l in log) and not api.pos)

# 15. lots(): rounding
check("lots round down to the step", bl.lots(0.0399, 1.0, {"contractSize": 1, "volumeStep": 0.01, "minVolume": 0.01}) == 0.03)
check("lots respect max volume", bl.lots(500, 1.0, {"contractSize": 1, "volumeStep": 0.01, "minVolume": 0.01, "maxVolume": 100}) == 100)

# 16b. trend orders: no target, a trailing stop, silver seen 20 minutes late
api = FakeApi()
run(api, demo(order(target=None)))
mod = [c for c in api.calls if c["actionType"] == "POSITION_MODIFY"]
check("an order without a target gets a stop and no target",
      mod and abs(mod[0]["stopLoss"] - 46700) < 1e-6 and "takeProfit" not in mod[0])
api = FakeApi()
run(api, demo(order(target=None, age=20 * 60)))
check("an order seen 20 minutes late (silver) is still copied",
      any(c["actionType"] == "ORDER_TYPE_BUY" for c in api.calls))
o = order(target=None, age=4 * 3600, stop=46800.0)            # demo stop trailed up by 200
cid = bl.client_id(o)
api = FakeApi(positions=[{"id": "p1", "symbol": "BTCUSDm", "clientId": cid,
                          "openPrice": 47000.0, "stopLoss": 46700.0}])
log, _ = run(api, demo(o))
mod = [c for c in api.calls if c["actionType"] == "POSITION_MODIFY"]
check("the MT5 stop follows the demo's trailing stop from MT5's fill",
      len(mod) == 1 and abs(mod[0]["stopLoss"] - 46900.0) < 1e-6 and "takeProfit" not in mod[0]
      and any("stop moved" in l for l in log))
calls = len(api.calls)
run(api, demo(o))
check("an unchanged trailing stop sends nothing", len(api.calls) == calls)
api = FakeApi(positions=[{"id": "p1", "symbol": "BTCUSDm", "clientId": cid,
                          "openPrice": 47000.0, "stopLoss": 46950.0}])
run(api, demo(o))
check("the MT5 stop is never loosened", not api.calls)
s_o = order(direction="SHORT", target=None, age=4 * 3600, entry=46900.0, stop=47050.0)
api = FakeApi(positions=[{"id": "p2", "symbol": "BTCUSDm", "clientId": bl.client_id(s_o),
                          "openPrice": 47000.0, "stopLoss": 47300.0}])
run(api, demo(s_o))
mod = [c for c in api.calls if c["actionType"] == "POSITION_MODIFY"]
check("short: the MT5 stop trails down", len(mod) == 1 and abs(mod[0]["stopLoss"] - 47150.0) < 1e-6)

# 16. logs never carry money or ids
api = FakeApi(equity=123456.78)
log, _ = run(api, demo(order()))
check("logs hold no balance, token or account id",
      not any(x in " ".join(log) for x in ("123456", "fake-token", "fake-acct")))

print("all broker checks passed" if not fails else f"{fails} broker check(s) FAILED")
sys.exit(1 if fails else 0)
