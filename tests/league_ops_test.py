#!/usr/bin/env python
"""
What the live league does when something around it is wrong.

No network and no real account: the store is a dict, the bars are made up,
and league.json and the history folder are temporary files.

    python tests/league_ops_test.py
"""
import contextlib
import copy
import datetime as dt
import io
import json
import os
import sys
import tempfile

import numpy as np

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import league_build  # noqa: E402
import livestrats  # noqa: E402
import papertrader  # noqa: E402
import stratlab as lab  # noqa: E402

FAILED = []
SECS = lab.TF_SECONDS["4H"]


def check(name, ok, detail=""):
    print(("PASS  " if ok else "FAIL  ") + name + (f"   [{detail}]" if detail and not ok else ""))
    if not ok:
        FAILED.append(name)


def quiet(fn, *a, **kw):
    """Run fn; return (result or the exception, what it printed)."""
    out = io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
        try:
            res = fn(*a, **kw)
        except BaseException as e:            # SystemExit is one of the answers tested
            res = e
    return res, out.getvalue()


class Flip(lab.Strategy):
    """Long for n bars, short for n bars, reversing in one order. With
    hold=True it never reverses: it sits in whatever it holds."""
    name = "zz_flip"
    tfs, modes, warmup = ("4H", "1H"), ("LS", "LO"), 2      # two of each, so a row can change them
    grid = [{"n": 3, "hold": False}, {"n": 5, "hold": False}, {"n": 5, "hold": True}]

    def on_bar(self, i, b, ind, pos):
        c = float(b["close"][i])
        side = 1 if (int(b["time"][i]) // SECS // self.p["n"]) % 2 == 0 else -1
        if pos is None:
            return {"enter": side, "stop": c * (1 - 0.2 * side)}
        if self.p["hold"] or pos["side"] == side:
            return None
        return {"exit": True, "enter": side, "stop": c * (1 - 0.2 * side)}


def make_bars(n=400, seed=5):
    rng = np.random.default_rng(seed)
    c = 100 * np.exp(np.cumsum(rng.normal(0, 0.003, n)))
    o = np.concatenate([[100.0], c[:-1]])
    t = (1_700_000_000 // SECS) * SECS + SECS * np.arange(n)
    return {"time": t.astype(np.int64), "open": o, "high": np.maximum(o, c) * 1.001,
            "low": np.minimum(o, c) * 0.999, "close": c, "volume": np.full(n, 10.0)}


def spec_of(n, hold=False, sid=1):
    return {"id": sid, "strategy": "zz_flip", "asset": "BTCUSD", "tf": "4H", "mode": "LS",
            "params": {"n": n, "hold": hold}, "cost": 0.002, "title": f"flip {n}"}


def upto(b, k):
    return {key: v[:k] for key, v in b.items()}


def step(state, spec, b, k, **kw):
    """One cycle at the moment bar k-1 closed, with the state stored and
    read back as the database does."""
    now_u = int(b["time"][k - 1]) + SECS
    ev = livestrats.advance(state, spec, upto(b, k), upto(b, k), now_u, exec_secs=SECS, **kw)
    return json.loads(json.dumps(state)), ev


class Store:
    """Stands in for the table: rows by id, and a record of every call."""

    def __init__(self):
        self.rows, self.pushed, self.pruned = {}, [], []

    def pull(self, row):
        body = self.rows.get(row)
        return copy.deepcopy(body["_state"]) if body else None

    def push(self, row, body):
        self.rows[row] = json.loads(json.dumps(body))
        self.pushed.append(row)
        return True

    def prune(self, keep):
        self.pruned.append(set(keep))
        gone = sorted(r for r in self.rows if r not in keep)
        for r in gone:
            del self.rows[r]
        return gone


@contextlib.contextmanager
def fake_world(b, league_text=None):
    """livestrats with a dict for a store, made-up bars and its own league.json."""
    store = Store()
    old = (livestrats.pull_state, livestrats.push, livestrats.prune, livestrats._frames_for,
           livestrats.LEAGUE_PATH, livestrats.EXEC_SECS, lab.load_strategies)
    with tempfile.TemporaryDirectory() as d:
        path = os.path.join(d, "league.json")
        if league_text is not None:
            with open(path, "w") as f:
                f.write(league_text)
        livestrats.pull_state, livestrats.push, livestrats.prune = store.pull, store.push, store.prune
        livestrats._frames_for = lambda asset, tf, frames, cache: (b, b)
        livestrats.LEAGUE_PATH = path
        lab.load_strategies = lambda *a, **kw: None        # the registry is already set up
        try:
            yield store, path
        finally:
            (livestrats.pull_state, livestrats.push, livestrats.prune, livestrats._frames_for,
             livestrats.LEAGUE_PATH, livestrats.EXEC_SECS, lab.load_strategies) = old


def main():
    lab.load_strategies()
    lab.REGISTRY["zz_flip"] = Flip
    b = make_bars()
    now = dt.datetime.fromtimestamp(int(b["time"][-1]) + SECS, dt.timezone.utc)

    # ------------------------------------------------------------ row numbers
    good = [livestrats._row({"id": n}) for n in (1, 6, 99)]
    bad = [livestrats._row(x) for x in ({"id": 0}, {"id": 100}, {"id": -3}, {"id": "3"}, {"id": 3.0},
                                        {"id": True}, {"id": None}, {}, "x", None, [1])]
    check("ids 1..99 map to rows 101..199", good == [101, 106, 199], good)
    check("any other id maps to no row at all", bad == [None] * len(bad), bad)

    # ------------------------------------------------- a league.json that is wrong
    one = json.dumps([spec_of(3)])
    cases = [("cut off in the middle", one[:40]), ("not JSON", "<<<<<<< HEAD"),
             ("an object, not a list", json.dumps({"id": 1})), ("a number", "7"),
             ("an empty list", "[]"), ("an empty file", "")]
    for name, text in cases:
        with fake_world(b, text) as (store, _):
            store.rows[103] = {"_state": {"x": 1}}
            res, out = quiet(livestrats.cycle, None, now)
            check(f"league.json {name}: nothing is written or removed",
                  res == [] and not store.pushed and not store.pruned and 103 in store.rows,
                  (res, store.pushed, store.pruned))
    with fake_world(b, None) as (store, _):
        res, out = quiet(livestrats.cycle, None, now)
        check("no league.json: nothing is written or removed",
              res == [] and not store.pushed and not store.pruned)

    dup = [spec_of(3, sid=1), spec_of(5, sid=1), spec_of(3, sid=2)]
    with fake_world(b, json.dumps(dup)) as (store, _):
        store.rows[150] = {"_state": None}
        res, out = quiet(livestrats.cycle, None, now)
        check("two entries with one id: neither runs, the rest does, nothing is removed",
              [r[0] for r in res] == [2] and store.pushed == [102] and not store.pruned
              and 150 in store.rows and "skipped" in out, (res, store.pushed, store.pruned, out[:200]))
    for sid in (0, 100, "2", 2.5, None):
        odd = [spec_of(3, sid=sid), spec_of(3, sid=4)]
        with fake_world(b, json.dumps(odd)) as (store, _):
            store.rows[1] = {"_state": {"shared": "paper account"}}
            store.rows[100] = {"_state": {"x": 1}}
            before = copy.deepcopy({1: store.rows[1], 100: store.rows[100]})
            res, out = quiet(livestrats.cycle, None, now)
            check(f"id {sid!r}: that entry is skipped and no other row is touched",
                  store.pushed == [104] and not store.pruned
                  and {1: store.rows[1], 100: store.rows[100]} == before, (store.pushed, store.pruned))
    with fake_world(b, json.dumps([spec_of(3, sid=1), "junk"])) as (store, _):
        res, out = quiet(livestrats.cycle, None, now)
        check("an entry that is not an object is skipped, not fatal",
              store.pushed == [101] and not store.pruned, (res, store.pushed, out[:200]))
    with fake_world(b, json.dumps([spec_of(3, sid=1), spec_of(5, sid=7)])) as (store, _):
        store.rows[109] = {"_state": None}
        res, out = quiet(livestrats.cycle, None, now)
        check("a well-formed league.json removes exactly the rows it no longer lists",
              store.pruned == [{101, 107}] and sorted(store.rows) == [101, 107], (store.pruned, sorted(store.rows)))
    with fake_world(b, json.dumps([spec_of(3, sid=1)])) as (store, _):
        store.rows[109] = {"_state": None}
        res, out = quiet(livestrats.cycle, None, now, [spec_of(3, sid=1)])
        check("a league handed in by a caller never removes a row",
              not store.pruned and 109 in store.rows, store.pruned)

    # --------------------------------------------- parameters changed, position open
    # The old parameters hold each side for five bars. Stop on the bar a
    # position was opened, so it has four more cycles to live.
    old, new = spec_of(5), spec_of(3)
    k0 = 60
    state = livestrats.new_state(old, upto(b, k0), upto(b, k0), int(b["time"][k0 - 1]) + SECS)
    k = k0
    while not (state["book"]["pos"] and state["book"]["pos"]["entry_time"] == int(b["time"][k - 1])
               and len(state["trades"]) >= 1):
        k += 1
        state, _ = step(state, old, b, k)
    side0, entry0 = state["book"]["pos"]["side"], state["book"]["pos"]["entry_time"]
    check("run-out: the stored parameters can still manage the open position",
          livestrats._runs_out(state, new) is True)
    held = copy.deepcopy(state)
    renamed = copy.deepcopy(state)
    fp = json.loads(state["spec"])
    renamed["spec"] = json.dumps(fp[:4] + [{"period": 5, "hold": False}] + fp[5:])
    check("run-out: a stored setting the family no longer has is not run out",
          livestrats._runs_out(renamed, new) is False)
    flat = copy.deepcopy(state)
    flat["book"]["pos"] = None
    check("run-out: an account with no position has nothing to run out",
          livestrats._runs_out(flat, new) is False)

    # Without run_out the old parameters reverse; with it they only close.
    had = len(state["trades"])
    plain, n_plain = copy.deepcopy(state), k
    while len(plain["trades"]) == had:
        n_plain += 1
        plain, _ = step(plain, old, b, n_plain)
    check("without run-out the old parameters reverse into a new position",
          plain["book"]["pos"] is not None and plain["book"]["pos"]["side"] == -side0, plain["book"])
    ro, n_ro, opened = copy.deepcopy(state), k, []
    for _ in range(40):
        n_ro += 1
        ro, ev = step(ro, old, b, n_ro, run_out=True)
        opened += [e for e in ev if e.startswith("OPEN")]
    check("run-out: the position is closed where the old parameters closed it",
          len(ro["trades"]) == had + 1 and ro["trades"][-1] == plain["trades"][had]
          and ro["trades"][-1]["exit_reason"] == "SIGNAL" and n_plain - k == 5, (n_plain - k, ro["trades"][-1:]))
    check("run-out: the old parameters never open another position",
          ro["book"]["pos"] is None and not ro["open"] and not opened and len(ro["trades"]) == had + 1,
          (ro["book"], opened))
    pend = copy.deepcopy(state)
    # A stop the Book would accept: an entry it refuses anyway proves nothing.
    pend["book"]["pending"] = {"enter": -side0, "exit": True,
                               "stop": state["book"]["pos"]["entry"] * (1 + 0.2 * side0)}
    pend, _ = step(pend, old, b, k + 1, run_out=True)
    check("run-out: a reversal already waiting to fill becomes a plain close",
          pend["book"]["pos"] is None and len(pend["trades"]) == had + 1, pend["book"])
    book = lab.Book()
    book.pos, book.pending = {"side": 1}, {"stop": 5.0}
    livestrats._no_entry(book)
    trail = book.pending
    book.pending = {"exit": True, "reason": "TIME"}
    livestrats._no_entry(book)
    timed = book.pending
    book.pos, book.pending = None, {"enter": 1, "stop": 5.0, "exit": True}
    livestrats._no_entry(book)
    check("run-out: a trailed stop and a time exit pass through, an entry while flat does not",
          trail == {"stop": 5.0} and timed == {"exit": True, "reason": "TIME"} and book.pending is None,
          (trail, timed, book.pending))

    # The same through cycle(): old parameters until flat, then the new ones.
    with fake_world(b) as (store, _):
        livestrats.EXEC_SECS = SECS
        store.rows[101] = {"_state": copy.deepcopy(held)}
        seen, kk = [], k
        while kk < k + 30:
            kk += 1
            world_b = upto(b, kk)
            livestrats._frames_for = lambda asset, tf, frames, cache, w=world_b: (w, w)
            at = dt.datetime.fromtimestamp(int(b["time"][kk - 1]) + SECS, dt.timezone.utc)
            res, out = quiet(livestrats.cycle, None, at, [new])
            st = store.rows[101]["_state"]
            seen.append((json.loads(st["spec"])[4]["n"], store.rows[101]["league"]["params"]["n"],
                         bool(st["book"]["pos"]), len(st["trades"]),
                         any("parameters changed" in e for _, evs in res for e in evs)))
        first_flat = next(i for i, s in enumerate(seen) if not s[2])
        switch = next(i for i, s in enumerate(seen) if s[0] == 3)
        check("cycle: the old parameters stay on the account while its position is open",
              all(s[0] == 5 and s[1] == 5 and s[3] == had for s in seen[:first_flat]) and first_flat == 4,
              seen[:6])
        check("cycle: the old parameters close it and open nothing",
              seen[first_flat][3] == had + 1 and not seen[first_flat][2] and seen[first_flat][0] == 5,
              seen[first_flat])
        check("cycle: the next cycle switches to the new parameters and says so",
              switch == first_flat + 1 and seen[switch][4] and seen[switch][1] == 3
              and sum(s[4] for s in seen) == 1, (first_flat, switch))
        st = store.rows[101]["_state"]
        check("cycle: the history and the balance carry over the switch",
              len(st["trades"]) > had + 1 and st["trades"][:had] == held["trades"]
              and st["trades"][had]["entry_u"] == entry0 and st["started_at"] == held["started_at"],
              (len(st["trades"]), had))
    with fake_world(b) as (store, _):
        livestrats.EXEC_SECS = SECS
        store.rows[101] = {"_state": copy.deepcopy(renamed)}
        world_b = upto(b, k + 1)
        livestrats._frames_for = lambda asset, tf, frames, cache: (world_b, world_b)
        at = dt.datetime.fromtimestamp(int(b["time"][k]) + SECS, dt.timezone.utc)
        res, out = quiet(livestrats.cycle, None, at, [new])
        st = store.rows[101]["_state"]
        check("cycle: settings that cannot be loaded are replaced at once, position kept",
              json.loads(st["spec"])[4] == new["params"] and st["book"]["pos"] is not None
              and st["book"]["pos"]["entry_time"] == entry0, (st["spec"], st["book"]))

    # ------------------------------------------------ what a stored row is trading
    # The live accounts were stored with exactly this text. Written any other
    # way, every one of them would look like another strategy and start again
    # from $1,000 on the next cycle.
    text = '["zz_flip", "BTCUSD", "4H", "LS", {"hold": false, "n": 5}, 0.002]'
    check("fingerprint: the text stored on the live accounts has not changed",
          livestrats.fingerprint(old) == text, livestrats.fingerprint(old))

    def one_cycle(stored, league, kk):
        """One cycle() just after bar kk-1 closed, with `stored` on row 101."""
        with fake_world(b) as (store, _):
            livestrats.EXEC_SECS = SECS
            store.rows[101] = {"_state": copy.deepcopy(stored)}
            world_b = upto(b, kk)
            livestrats._frames_for = lambda asset, tf, frames, cache: (world_b, world_b)
            at = dt.datetime.fromtimestamp(int(b["time"][kk - 1]) + SECS, dt.timezone.utc)
            res, out = quiet(livestrats.cycle, None, at, league)
            return store.rows[101]["_state"], out
    as_stored = copy.deepcopy(held)
    as_stored["spec"] = text
    st, out = one_cycle(as_stored, [old], k + 1)
    check("cycle: an entry that did not change keeps its account and its position",
          "account opened" not in out and st["trades"][:had] == held["trades"]
          and st["started_at"] == held["started_at"] and st["book"]["pos"] is not None
          and st["book"]["pos"]["entry_time"] == entry0, out[:200])
    lab.REGISTRY["zz_flop"] = type("Flop", (Flip,), {"name": "zz_flop"})
    for what, other in (("strategy", "zz_flop"), ("asset", "ETHUSD"), ("tf", "1H"), ("mode", "LO"), ("cost", 0.004)):
        st, out = one_cycle(held, [{**old, what: other}], k + 1)
        check(f"cycle: another {what} on the row is another account, opened fresh",
              "account opened" in out and not st["trades"] and st["book"]["pos"] is None and not st["open"]
              and st["account"]["balance"] == livestrats.START_BALANCE, (out[:200], st["book"]))

    # An entry written wrongly is not "another account": it is skipped and the
    # stored account is left exactly as it was.
    for what, bad in (("cost", "0.002"), ("cost", True), ("cost", float("nan")), ("mode", "SO"), ("tf", "15M"),
                      ("params", {"m": 5, "hold": False}), ("params", {"n": 5}), ("params", [5, False])):
        with fake_world(b) as (store, _):
            livestrats.EXEC_SECS = SECS
            store.rows[101] = {"_state": copy.deepcopy(held)}
            before = copy.deepcopy(store.rows[101])
            res, out = quiet(livestrats.cycle, None, now, [{**old, what: bad}])
            check(f"cycle: a mistyped {what} ({bad!r}) is skipped and the account is left as it was",
                  store.rows[101] == before and not store.pushed and "left as it is" in out, (store.pushed, out[:160]))

    # A flat account on which the old parameters left an entry waiting.
    waiting = livestrats.new_state(old, upto(b, k0), upto(b, k0), int(b["time"][k0 - 1]) + SECS)
    waiting, _ = step(waiting, old, b, k0 + 1)
    st, out = one_cycle(waiting, [new], k0 + 2)
    check("cycle: an entry the old parameters left waiting is not filled after they change",
          waiting["book"]["pos"] is None and "enter" in (waiting["book"]["pending"] or {})
          and st["book"]["pos"] is None and not st["open"] and "OPEN" not in out
          and "account opened" not in out and json.loads(st["spec"])[4] == new["params"],
          (waiting["book"], st["book"], out[:200]))

    # ------------------------------------------------- one account must not hurt another
    class Boom(Flip):
        name = "zz_boom"

        def indicators(self, b):
            raise RuntimeError("boom")

    class Scribble(Flip):
        name = "zz_scribble"

        def indicators(self, b):
            b["close"][:] = 1.0
            return {}
    lab.REGISTRY["zz_boom"], lab.REGISTRY["zz_scribble"] = Boom, Scribble
    with fake_world(b) as (store, _):
        store.rows[102] = {"_state": copy.deepcopy(held)}
        before = copy.deepcopy(store.rows[102])
        res, out = quiet(livestrats.cycle, None, now,
                         [{**spec_of(5, sid=1), "strategy": "zz_boom"},
                          {**spec_of(5, sid=2), "strategy": "zz_gone"}, spec_of(5, sid=3)])
        check("cycle: an account that raises is skipped and the ones after it still run",
              isinstance(res, list) and [r[0] for r in res] == [3] and store.pushed == [103], (res, store.pushed))
        check("cycle: a strategy that no longer loads leaves its account exactly as it was",
              store.rows.get(102) == before, store.pushed)
    shared = {key: np.array(v) for key, v in b.items()}
    with fake_world(shared) as (store, _):
        res, out = quiet(livestrats.cycle, None, now,
                         [{**spec_of(5, sid=1), "strategy": "zz_scribble"}, spec_of(5, sid=2)])
        check("cycle: a strategy cannot write into the bars the accounts share",
              np.array_equal(shared["close"], b["close"]) and store.pushed == [102], (res, store.pushed))

    # ------------------------------------------------------------ order size
    with fake_world(b) as (store, _):
        livestrats.EXEC_SECS = SECS
        flat_old = livestrats.new_state(old, upto(b, 80), upto(b, 80), int(b["time"][79]) + SECS)
        flat_old["account"]["risk_pct"] = 1.0
        open_old = copy.deepcopy(held)
        open_old["account"]["risk_pct"] = 1.0
        open_old["spec"] = livestrats.fingerprint(old)
        store.rows[101], store.rows[102] = {"_state": flat_old}, {"_state": open_old}
        world_b = upto(b, k + 1)
        livestrats._frames_for = lambda asset, tf, frames, cache: (world_b, world_b)
        at = dt.datetime.fromtimestamp(int(b["time"][k]) + SECS, dt.timezone.utc)
        res, out = quiet(livestrats.cycle, None, at, [old, {**old, "id": 2}])
        a1, a2 = store.rows[101]["_state"]["account"], store.rows[102]["_state"]["account"]
        check("order size: a flat account takes the new risk per order and says so",
              a1["risk_pct"] == livestrats.RISK_PCT and any("risk per order" in e for e in dict(res)[1]), (a1, res))
        check("order size: an account with an open order keeps its size until it is flat",
              a2["risk_pct"] == 1.0 and store.rows[102]["_state"]["book"]["pos"] is not None, a2)

    # ------------------------------------------------------- very long accounts
    def account(keep, rs=None):
        """60 random closed orders, or one per entry of rs. keep="live" closes
        them the way the live path does, with no keep argument."""
        st = {"account": {"currency": "USD", "starting_balance": 1000.0, "balance": 1000.0,
                          "max_leverage": 3.0, "risk_pct": 1.0}, "open": {}, "trades": [],
              "status": "ARMED", "started_at": "a", "last_step": "b"}
        rng = np.random.default_rng(11)
        for i in range(60 if rs is None else len(rs)):
            r = float(rng.choice([-1.0, -1.0, 1.7, 2.5])) if rs is None else rs[i]
            order = livestrats._make_order(st, old, 1, 100.0, 98.0, None, 1000 + i, None)
            livestrats._close_order(st, order, {"r": r, "exit": 100 + 2 * r, "reason": "SL", "bars": 1},
                                    2000 + i, **({} if keep == "live" else {"keep": keep}))
            if rs is None:
                st = json.loads(json.dumps(st))
        return json.loads(json.dumps(st))
    full, cut = account(None), account(8)
    a_full, a_cut = livestrats.payload(full, old)["account"], livestrats.payload(cut, old)["account"]
    same = ("balance", "pnl_usd", "return_pct", "orders_closed", "wins", "fees_usd",
            "max_drawdown_usd", "max_drawdown_pct")
    check("trimming: only the newest orders are stored", len(cut["trades"]) == 8 and len(full["trades"]) == 60
          and cut["trades"] == full["trades"][-8:])
    check("trimming: orders, wins, fees and drawdown still describe the whole account",
          all(abs(a_full[key] - a_cut[key]) < 1e-6 for key in same) and a_cut["orders_not_listed"] == 52,
          {key: (a_full[key], a_cut[key]) for key in same})
    check("trimming: the curve carries on from where the dropped orders left it",
          a_cut["equity_curve"] == a_full["equity_curve"][-9:], (a_cut["equity_curve"][:3], a_full["equity_curve"][-9:-6]))
    check("trimming: an account under the limit is described as before",
          "dropped" not in full["account"] and "orders_not_listed" not in a_full)
    # Ten wins, then twenty losses: the peak is among the dropped orders and
    # the low among the kept ones.
    slide = [2.5] * 10 + [-1.0] * 20
    s_full, s_cut = (livestrats.payload(account(kp, slide), old)["account"] for kp in (None, 8))
    check("trimming: a fall is measured from its peak even when the peak is no longer stored",
          s_full["max_drawdown_usd"] > 100 and abs(s_full["max_drawdown_usd"] - s_cut["max_drawdown_usd"]) < 1e-6
          and abs(s_full["max_drawdown_pct"] - s_cut["max_drawdown_pct"]) < 1e-6,
          (s_full["max_drawdown_usd"], s_cut["max_drawdown_usd"]))
    # The limit the live accounts really use.
    many = [2.5, -1.0, -1.0, 1.7] * (livestrats.MAX_TRADES_KEPT // 4 + 5)
    l_full, l_cut = account(None, many), account("live", many)
    p_full, p_cut = livestrats.payload(l_full, old)["account"], livestrats.payload(l_cut, old)["account"]
    counted = ("balance", "orders_closed", "wins", "max_drawdown_usd", "max_drawdown_pct")
    check("trimming: the live limit stores the newest orders and still counts the rest",
          len(l_cut["trades"]) == livestrats.MAX_TRADES_KEPT and l_cut["trades"] == l_full["trades"][-len(l_cut["trades"]):]
          and all(abs(p_full[key] - p_cut[key]) < 1e-6 for key in counted)
          and abs(p_full["fees_usd"] - p_cut["fees_usd"]) < 0.011 and p_cut["orders_closed"] == len(many),
          {key: (p_full[key], p_cut[key]) for key in counted + ("fees_usd",)})

    # ----------------------------------------------------------------- league ids
    keys = [("a", "BTCUSD", "4H", "LS"), ("b", "ETHUSD", "4H", "LS"), ("c", "XAUUSD", "1D", "LO")]

    def entry(key, sid):
        return {"strategy": key[0], "asset": key[1], "tf": key[2], "mode": key[3], "id": sid}
    with tempfile.TemporaryDirectory() as d:
        path = os.path.join(d, "league.json")
        res, _ = quiet(league_build.stable_ids, keys, path)
        check("ids: with no league.json the numbers start at 1", res == dict(zip(keys, (1, 2, 3))), res)
        with open(path, "w") as f:
            json.dump([entry(keys[1], 4), entry(("gone", "BTCUSD", "1D", "LS"), 1), entry(keys[2], 2)], f)
        res, _ = quiet(league_build.stable_ids, keys, path)
        check("ids: a strategy keeps its number, a newcomer takes the lowest free one",
              res == {keys[0]: 1, keys[1]: 4, keys[2]: 2}, res)
        wrong = [("cut off", json.dumps([entry(keys[0], 1)])[:25]), ("not a list", json.dumps(entry(keys[0], 1))),
                 ("two strategies on one id", json.dumps([entry(keys[0], 2), entry(keys[1], 2)])),
                 ("one strategy twice", json.dumps([entry(keys[0], 1), entry(keys[0], 2)])),
                 ("id 0", json.dumps([entry(keys[0], 0)])), ("id 100", json.dumps([entry(keys[0], 100)])),
                 ("a text id", json.dumps([entry(keys[0], "1")])), ("an entry with no id", json.dumps([{"strategy": "a"}])),
                 ("entries that are not objects", json.dumps([1, 2]))]
        for name, text in wrong:
            with open(path, "w") as f:
                f.write(text)
            res, _ = quiet(league_build.stable_ids, keys, path)
            check(f"ids: league.json with {name} stops the build and is left alone",
                  isinstance(res, SystemExit) and open(path).read() == text, res)

        # ---------------------------------------------------------- atomic writes
        with open(path, "w") as f:
            f.write("OLD")
        res, _ = quiet(league_build.write_json, path, [{"x": float("nan")}], allow_nan=False)
        check("write: a league that cannot be written leaves the old file whole",
              isinstance(res, ValueError) and open(path).read() == "OLD" and os.listdir(d) == ["league.json"],
              (res, os.listdir(d)))
        res, _ = quiet(league_build.write_json, path, [{"x": 1}], indent=1)
        check("write: a good league replaces it and leaves no temporary file",
              json.load(open(path)) == [{"x": 1}] and os.listdir(d) == ["league.json"], os.listdir(d))

    # ------------------------------------------------------------- old histories
    with tempfile.TemporaryDirectory() as d:
        real_dir, papertrader.TESTS_DIR = papertrader.TESTS_DIR, d
        try:
            idx = [{"id": "lab-a"}, {"id": "lab-b"}, {"id": "month-test"}, {"id": "lab-c"}]
            for m in idx:
                open(os.path.join(d, f"{m['id']}.json"), "w").write("{}")
            json.dump(idx, open(os.path.join(d, "index.json"), "w"))
            league_build.drop_old_histories(keep={"lab-b", "lab-new"})
            left = sorted(os.listdir(d))
            check("histories: only lab histories that left the league are removed",
                  left == ["index.json", "lab-b.json", "month-test.json"]
                  and [m["id"] for m in json.load(open(os.path.join(d, "index.json")))] == ["lab-b", "month-test"],
                  left)
            open(os.path.join(d, "index.json"), "w").write("{{{")
            league_build.drop_old_histories(keep=())
            check("histories: an index that cannot be read removes nothing",
                  sorted(os.listdir(d)) == left, sorted(os.listdir(d)))
        finally:
            papertrader.TESTS_DIR = real_dir

    # ------------------------------------------------------- is the tournament whole
    for extra in ("zz_flip", "zz_flop", "zz_boom", "zz_scribble"):
        del lab.REGISTRY[extra]
    want = [(n, a, tf, m) for n, cls in lab.REGISTRY.items()
            for tf in cls.tfs for a in getattr(cls, "assets", lab.ASSETS) for m in cls.modes]

    def rows(run=None, drop=0):
        out = [{"strategy": n, "asset": a, "tf": tf, "mode": m} for n, a, tf, m in want[drop:]]
        stamp = {"only": None, "checked": True, "rows": len(out), "errors": 0, "broken": [],
                 "families": sorted(lab.REGISTRY), "code": lab.code_stamp()}
        stamp.update(run or {})
        for r in out:
            r["run"] = dict(stamp)
        return out
    check("whole: a full, checked tournament of today's strategies is accepted",
          league_build.incomplete(rows()) is None, league_build.incomplete(rows()))
    refused = {"an empty file": [], "an --only run": rows({"only": ["donchian"]}),
               "a --no-check run": rows({"checked": False}), "a run with a crashed row": rows({"errors": 1}),
               "a run with a strategy that did not load": rows({"broken": ["x"]}),
               "a file with rows cut out": rows()[:-3], "a run made before a strategy was added": rows(drop=4),
               "rows with no stamp": [{k: v for k, v in r.items() if k != "run"} for r in rows()],
               "a run made before a strategy file was edited":
                   rows({"code": {**lab.code_stamp(), "strategies/donchian.py": "0" * 64}}),
               "a run made before a strategy file was removed":
                   rows({"code": {**lab.code_stamp(), "strategies/zz_gone.py": "0" * 64}}),
               "a run made before stratlab.py was edited":
                   rows({"code": {**lab.code_stamp(), "stratlab.py": "0" * 64}}),
               "a run that does not say which code made it": rows({"code": None})}
    for name, rs in refused.items():
        why = league_build.incomplete(rs)
        check(f"whole: {name} is refused", isinstance(why, str) and len(why) > 5, why)
    lab.BROKEN["zz_bad"] = "lint: example"
    why = league_build.incomplete(rows())
    del lab.BROKEN["zz_bad"]
    check("whole: a strategy file that does not load today is refused", isinstance(why, str) and "zz_bad" in why, why)

    # --------------------------------------------------- the league.json in the repo
    # What the engine will load on its next start: every entry must name a
    # strategy that loads here, with settings from that strategy's own grid.
    real = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "league.json")
    check("repo: every strategy file passes lint and loads", not lab.BROKEN and len(lab.REGISTRY) >= 20,
          (lab.BROKEN, len(lab.REGISTRY)))
    if os.path.exists(real):
        league = json.load(open(real))
        rows_ = [livestrats._row(x) for x in league]
        check("repo: league.json ids are distinct league numbers",
              isinstance(league, list) and None not in rows_ and len(set(rows_)) == len(rows_), rows_)
        wrong = [x.get("id") for x in league
                 if x.get("strategy") not in lab.REGISTRY
                 or x.get("params") not in lab.REGISTRY[x["strategy"]].grid
                 or x.get("tf") not in lab.REGISTRY[x["strategy"]].tfs
                 or x.get("mode") not in lab.REGISTRY[x["strategy"]].modes
                 or x.get("asset") not in getattr(lab.REGISTRY[x["strategy"]], "assets", lab.ASSETS)]
        check("repo: every league entry is a loaded strategy with settings from its grid", not wrong, wrong)
        built = []
        for x in league:
            try:
                lab.REGISTRY[x["strategy"]](**x["params"])
                json.loads(livestrats.fingerprint(x))
            except Exception as e:          # noqa: BLE001
                built.append((x.get("id"), repr(e)))
        check("repo: every league entry can be constructed", not built, built)

    print()
    if FAILED:
        print(f"{len(FAILED)} FAILED: " + "; ".join(FAILED))
        sys.exit(1)
    print("all league checks passed")


if __name__ == "__main__":
    main()
