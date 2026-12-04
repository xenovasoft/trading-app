#!/usr/bin/env python
"""
The league: lab strategies trading live, with pretend dollars, on production.

Each entry in league.json is one strategy from stratlab (a family, its
parameters, an asset, a timeframe, long-only or long-short) with the result
of its walk-forward test. Each gets its own $1,000 demo account that the
engine advances on every cycle. The website lists them, so a backtest result
can be watched turning into a live record, or failing to.

SAME BOOK AS THE BACKTEST
Orders, stops, targets and costs are handled by stratlab.Book, the object the
backtest used, and the strategy's on_bar() is the same function. Two things
differ live, both in the direction of realism:

  * Decisions are made when a strategy bar closes (say every 4 hours), but
    stops and targets are checked on 5-minute bars. The backtest only had
    the strategy's own bars and assumed the stop came first whenever one bar
    touched both; live, the 5-minute bars usually show which came first.
  * An order decided at a close fills at the open of the next 5-minute bar,
    which is the same price the backtest used (the next strategy bar opens
    at that moment).

CATCH-UP
Each cycle replays every 5-minute bar since the last one it processed, and
makes every decision whose bar closed in between, in time order. So it does
not matter whether the engine runs every five minutes or was down for a
day: orders land on the bars they belong to, as long as the feed still has
them (about 60 hours of 5-minute bars on Kraken).

NOTHING HERE CAN PLACE A REAL ORDER. Like papertrader, this module has no
broker client and no key handling.
"""

import datetime as dt
import json
import os
import sys

import numpy as np

import papertrader
import stratlab as lab

HERE = os.path.dirname(os.path.abspath(__file__))
LEAGUE_PATH = os.path.join(HERE, "league.json")

ROW_BASE = 100            # paper_state row id = ROW_BASE + league number
ROW_MAX = 199
EXEC_SECS = 300           # stops and targets are checked on 5-minute bars
START_BALANCE = 1000.0
RISK_PCT = 0.5            # percent of the balance risked per order (was 1.0 until 2026-12-04)
LEVERAGE = 1.0            # 1 = no borrowing
MAX_TRADES_KEPT = 500
KEY = "POS"               # one position per league account

# stratlab timeframe -> the engine's frame name, and Kraken's minutes
TF_FRAME = {"15M": "15M", "1H": "1H", "4H": "4H", "1D": "Daily"}
TF_MINUTES = {"15M": 15, "1H": 60, "4H": 240, "1D": 1440}
KRAKEN = {"BTCUSD": "XBTUSD", "XAUUSD": "PAXGUSD", "ETHUSD": "ETHUSD"}


def load_league(path=LEAGUE_PATH):
    if not os.path.exists(path):
        return []
    with open(path) as f:
        return json.load(f)


def _row(spec):
    """The store row of a league entry, or None when its id is not a league
    number. Any other id would write on a row that does not belong to the
    league (row 1 is the shared paper account) or that prune() never cleans."""
    n = spec.get("id") if isinstance(spec, dict) else None
    return ROW_BASE + n if type(n) is int and 1 <= n <= ROW_MAX - ROW_BASE else None


def _iso(u):
    return dt.datetime.fromtimestamp(u, dt.timezone.utc).isoformat()


def _ts(u):
    """Naive-UTC string, the format the terminal already parses."""
    return dt.datetime.fromtimestamp(u, dt.timezone.utc).strftime("%Y-%m-%d %H:%M:%S")


def _native(x):
    """Plain Python all the way down. Prices come out of numpy arrays, and a
    numpy bool or int cannot be written as JSON: the state would fail to
    save, and the account would start again from nothing on every cycle."""
    if isinstance(x, dict):
        return {str(k): _native(v) for k, v in x.items()}
    if isinstance(x, (list, tuple)):
        return [_native(v) for v in x]
    if isinstance(x, np.generic):
        return x.item()
    return x


def frame_to_bars(df):
    """An engine DataFrame of closed bars (time = bar open, naive UTC) ->
    stratlab's dict of arrays."""
    t = df["time"].astype("datetime64[s]").astype("int64").to_numpy()
    return {"time": t,
            "open": df["open"].to_numpy(dtype=float), "high": df["high"].to_numpy(dtype=float),
            "low": df["low"].to_numpy(dtype=float), "close": df["close"].to_numpy(dtype=float),
            "volume": df["volume"].to_numpy(dtype=float)}


# ================================================================== STATE ===

def fingerprint(spec):
    """What an account is trading. If league.json is rebuilt and a row now
    means a different strategy, its old orders must not be carried over."""
    return json.dumps([spec["strategy"], spec["asset"], spec["tf"], spec["mode"],
                       spec["params"], spec["cost"]], sort_keys=True)


def same_account(stored, spec):
    """True when a stored fingerprint differs from `spec` only in the
    parameters. The walk-forward rule picks parameters again every time the
    league is rebuilt, and in the backtest one account lives through those
    changes; so does the live one. A different strategy, asset, timeframe,
    mode or cost is a different account."""
    try:
        old = json.loads(stored)
    except (TypeError, ValueError):
        return False
    new = json.loads(fingerprint(spec))
    return isinstance(old, list) and len(old) == 6 and old[:4] == new[:4] and old[5] == new[5]


def _misfit(spec, cls):
    """Why a league entry cannot be traded as it is written, or None. Asked
    before the stored account is read. A mode or cost that is mistyped is not
    "a different account": the row would be wiped and started again under a
    mode the Book does not restrict or a cost it cannot multiply. And names
    the family does not have are not settings: the constructor accepts any
    keyword, so the account would trade the family's defaults under a card
    that shows something else. (Not `params in cls.grid`: a tuple in a grid
    comes back from JSON as a list.)"""
    cost, params = spec["cost"], spec["params"]
    if spec["tf"] not in cls.tfs or spec["mode"] not in cls.modes:
        return f"timeframe {spec['tf']!r} with mode {spec['mode']!r} is not one this strategy has"
    # A bool is an int in Python, and NaN fails every comparison. From
    # MAX_STOP_FRAC / MIN_STOP_COST_MULT up the Book refuses every order.
    if type(cost) not in (int, float) or not 0 <= cost < lab.MAX_STOP_FRAC / lab.MIN_STOP_COST_MULT:
        return f"cost {cost!r} is not a round-turn cost"
    if not isinstance(params, dict) or not any(set(params) == set(g) for g in cls.grid):
        return f"params {params!r} are not this strategy's settings {sorted(cls.grid[0])}"
    return None


def _runs_out(state, spec):
    """True when the account holds a position that its OLD parameters can
    still manage. If they can no longer be loaded (the family's settings
    were renamed), the new ones take the position over at once: the
    constructor accepts any keyword, so the old names would silently run the
    family's defaults, which are neither the old settings nor the new."""
    if (state.get("book") or {}).get("pos") is None:
        return False
    try:
        cls = lab.REGISTRY[spec["strategy"]]
        old = json.loads(state["spec"])[4]
        if not isinstance(old, dict) or not set(old) <= set().union(*cls.grid):
            return False
        cls(**old)
    except Exception:
        return False
    return True


def _no_entry(book):
    """Parameters that are only running a position out may close it or trail
    its stop, never open another. A stop-and-reverse becomes a plain exit, so
    the next cycle finds the account flat and the new parameters take over.
    In the backtest, too, the reversal is not kept: it would have been opened
    after the parameters changed."""
    p = book.pending
    if p and "enter" in p:
        book.pending = {"exit": True} if p.get("exit") and book.pos is not None else None


def new_state(spec, tf_b, ex_b, now_u):
    """A fresh account. Both cursors start at the newest bars, so only what
    happens AFTER deployment is traded: a live record must not begin with
    trades that were really a backtest."""
    return {
        "status": "ARMED", "league_id": spec["id"], "spec": fingerprint(spec),
        "started_at": _iso(now_u), "stopped_at": None, "stop_reason": None,
        "last_step": _iso(now_u),
        "account": {"currency": "USD", "starting_balance": START_BALANCE,
                    "balance": START_BALANCE, "max_leverage": LEVERAGE,
                    "risk_pct": RISK_PCT},
        "book": {"pos": None, "pending": None},
        "cursor": {"exec": int(ex_b["time"][-1]), "decide": int(tf_b["time"][-1])},
        "open": {}, "trades": [], "limits": None,
        "assets": [spec["asset"]],
        "directions": ["LONG"] if spec["mode"] == "LO" else None,
        "profiles": None,
    }


def _make_order(state, spec, side, entry, stop, target, entry_u, max_hold):
    acct = state["account"]
    bal = max(acct["balance"], 0.0)
    risk = abs(entry - stop)
    units = bal * acct["risk_pct"] / 100.0 / risk if risk > 0 else 0.0
    cap = bal * acct["max_leverage"] / entry
    capped = units > cap
    units = min(units, cap)
    notional = units * entry
    return {"asset": spec["asset"], "profile": spec["strategy"],
            "direction": "LONG" if side > 0 else "SHORT",
            "entry_time": _ts(entry_u), "entry_u": int(entry_u), "entry": entry,
            "stop": stop, "target": target, "risk": risk, "units": units,
            "notional_usd": notional, "risk_usd": units * risk,
            "fee_usd": notional * spec["cost"],
            "leverage": notional / bal if bal > 0 else 0.0,
            "size_capped": capped, "max_bars": max_hold}


def _close_order(state, order, tr, exit_u, keep=MAX_TRADES_KEPT):
    """Close an order into the account. Only the last `keep` closed orders
    stay in the stored state (None keeps them all); what is dropped is
    folded into acct["dropped"], so the count of orders, the wins and the
    drawdown still describe the whole life of the account."""
    acct = state["account"]
    # r is net of the round-turn cost and measured in units of the initial
    # risk, so dollars are r x the dollars that were at risk.
    pnl = tr["r"] * order["risk"] * order["units"]
    acct["balance"] += pnl
    order.update({"exit": tr["exit"], "exit_reason": tr["reason"], "exit_time": _ts(exit_u),
                  "bars_held": tr["bars"], "r_multiple": tr["r"], "pnl_usd": pnl,
                  "balance_after": acct["balance"]})
    state["trades"].append(order)
    if keep and len(state["trades"]) > keep:
        start = acct["starting_balance"]
        d = acct.setdefault("dropped", {"orders": 0, "wins": 0, "fees_usd": 0.0, "balance": start,
                                        "peak": start, "dd_usd": 0.0, "dd_pct": 0.0})
        for t in state["trades"][:-keep]:
            d["orders"] += 1
            d["wins"] += int(t["pnl_usd"] > 0)
            d["fees_usd"] += t.get("fee_usd", 0.0) or 0.0
            d["balance"] = t["balance_after"]
            d["peak"] = max(d["peak"], d["balance"])
            d["dd_usd"] = max(d["dd_usd"], d["peak"] - d["balance"])
            d["dd_pct"] = max(d["dd_pct"], (d["peak"] - d["balance"]) / d["peak"] if d["peak"] else 0.0)
        del state["trades"][:-keep]
    return pnl


def _sync(state, spec, book, n_before, t, exec_secs, events):
    """Mirror what the Book just did on one execution bar into the dollar
    account the terminal shows."""
    for tr in book.trades[n_before:]:
        order = state["open"].pop(KEY, None)
        if order is None or order["entry_u"] != tr["entry_time"]:
            # Opened and closed inside this same bar: it never appeared as an
            # open order, so build it now from the trade itself.
            order = _make_order(state, spec, tr["side"], tr["entry"], tr["stop0"],
                                tr["target"], tr["entry_time"], None)
            events.append(f"OPEN  {spec['asset']} {order['direction']} @ {order['entry']:.2f}")
        # A stop or target was hit some time inside the bar, so it is stamped
        # at the bar's close; everything else happened at its open.
        exit_u = t + exec_secs if tr["reason"] in ("SL", "TP") else t
        pnl = _close_order(state, order, tr, exit_u)
        events.append(f"CLOSE {spec['asset']} {order['direction']} {tr['reason']} @ {tr['exit']:.2f}  "
                      f"{tr['r']:+.2f}R  ${pnl:+,.2f}  balance ${state['account']['balance']:,.2f}")
    pos = book.pos
    if pos is not None:
        order = state["open"].get(KEY)
        if order is None:
            order = _make_order(state, spec, pos["side"], pos["entry"], pos["stop"],
                                pos["target"], pos["entry_time"], pos["max_hold"])
            state["open"][KEY] = order
            events.append(f"OPEN  {spec['asset']} {order['direction']} @ {order['entry']:.2f}  "
                          f"stop {order['stop']:.2f}  {order['units']:.5f} units  "
                          f"risking ${order['risk_usd']:,.2f}")
        else:
            order["stop"] = pos["stop"]          # a trailed stop shows where it is now


def advance(state, spec, tf_b, ex_b, now_u, exec_secs=EXEC_SECS, run_out=False):
    """Bring one league account up to `now_u`. Mutates state; returns events.
    With run_out the parameters may only finish the position that is open
    (see _no_entry).

    tf_b are the strategy's closed bars, ex_b the closed execution bars
    (5-minute live). Time order is what makes this equal to the backtest:
    every strategy bar that had closed by an execution bar's open is decided
    first, then that execution bar fills the order and works the stop.
    """
    events = []
    if state.get("status") != "ARMED":
        return events
    cls = lab.REGISTRY[spec["strategy"]]
    strat = cls(**spec["params"])
    # The strategy reads its own read-only copy of the bars. Several accounts
    # share one download, and nothing one of them does may reach another.
    tf_b = lab._readonly(lab._own(tf_b))
    ind = strat.indicators(tf_b)
    tf_secs = lab.TF_SECONDS[spec["tf"]]
    book = lab.Book(spec["cost"], spec["mode"])
    book.pos, book.pending = state["book"]["pos"], state["book"]["pending"]
    if run_out:
        _no_entry(book)             # an order decided just before the parameters changed
    cur = state["cursor"]
    T = tf_b["time"]
    j = int(np.searchsorted(T, cur["decide"], side="right"))

    def decide_until(limit):
        nonlocal j
        first = True
        while j < len(T) and T[j] + tf_secs <= limit:
            if not first:
                # Two strategy bars closed with no execution bar between them
                # (a hole in the feed): the older order was never fillable.
                book.pending = None
            if j >= strat.warmup:
                book.decide(j, strat, tf_b, ind)
                if run_out:
                    _no_entry(book)
            cur["decide"] = int(T[j])
            j += 1
            first = False

    E, O, H, L, C = ex_b["time"], ex_b["open"], ex_b["high"], ex_b["low"], ex_b["close"]
    for k in range(int(np.searchsorted(E, cur["exec"], side="right")), len(E)):
        t = int(E[k])
        decide_until(t)
        n_before = len(book.trades)
        book.exec_bar(t, float(O[k]), float(H[k]), float(L[k]), float(C[k]))
        _sync(state, spec, book, n_before, t, exec_secs, events)
        cur["exec"] = t
    decide_until(now_u)
    state["book"] = {"pos": book.pos, "pending": book.pending}
    state["last_step"] = _iso(now_u)
    clean = _native(state)
    state.clear()
    state.update(clean)
    return events


# =============================================================== SNAPSHOT ===

def public_spec(spec):
    keep = ("id", "title", "strategy", "description", "asset", "tf", "mode", "params",
            "cost", "verdict", "evidence")
    return {k: spec.get(k) for k in keep}


def payload(state, spec):
    """What is stored for one account: the terminal's view, the strategy's
    card, and the full state the next cycle resumes from."""
    acct = papertrader.account_snapshot(state, max_closed=100)
    # Floating P&L on the page must use the cost this account is charged.
    acct["fee_rate"] = spec["cost"]
    d = state["account"].get("dropped")
    if d:
        # Orders too old to be stored still count: carry on from their tally.
        peak, dd_usd, dd_pct = d["peak"], d["dd_usd"], d["dd_pct"]
        curve = [d["balance"]] + [t["balance_after"] for t in state["trades"] if t.get("pnl_usd") is not None]
        for bal in curve:
            peak = max(peak, bal)
            dd_usd = max(dd_usd, peak - bal)
            dd_pct = max(dd_pct, (peak - bal) / peak if peak else 0.0)
        acct.update({"orders_closed": acct["orders_closed"] + d["orders"], "wins": acct["wins"] + d["wins"],
                     # From the unrounded fees: adding to the snapshot's figure would round twice.
                     "fees_usd": round(d["fees_usd"] + sum((t.get("fee_usd", 0.0) or 0.0) for t in state["trades"]
                                                           if t.get("pnl_usd") is not None), 2),
                     "max_drawdown_usd": round(dd_usd, 2), "max_drawdown_pct": round(100 * dd_pct, 2),
                     "equity_curve": [round(x, 2) for x in curve], "orders_not_listed": d["orders"]})
    return {"status": state["status"], "started_at": state["started_at"],
            "stopped_at": state.get("stopped_at"), "stop_reason": state.get("stop_reason"),
            "last_step": state["last_step"], "limits": None,
            "account": acct, "league": public_spec(spec), "_state": state}


# ============================================================ REMOTE STORE ===

def pull_state(row_id):
    url, key, headers = papertrader._supa()
    if not url:
        return None
    import requests
    r = requests.get(f"{url}/rest/v1/{papertrader.PAPER_TABLE}",
                     params={"id": f"eq.{row_id}", "select": "payload"},
                     headers=headers, timeout=15)
    r.raise_for_status()
    rows = r.json()
    return ((rows[0].get("payload") or {}).get("_state") or None) if rows else None


def push(row_id, body):
    url, key, headers = papertrader._supa()
    if not url:
        return False
    import requests
    h = dict(headers)
    h["Prefer"] = "resolution=merge-duplicates"
    r = requests.post(f"{url}/rest/v1/{papertrader.PAPER_TABLE}",
                      json=[{"id": row_id, "payload": body, "requested": None,
                             "updated_at": _iso(int(dt.datetime.now(dt.timezone.utc).timestamp()))}],
                      headers=h, timeout=15)
    if not r.ok:
        print(f"league push failed for row {row_id}: {r.status_code} {r.text[:160]}", file=sys.stderr)
    return r.ok


def prune(keep):
    """Delete league rows that are no longer in league.json, so a strategy
    that was dropped does not sit on the page looking as if it still runs.
    Only ever touches ids ROW_BASE+1..ROW_MAX, which belong to the league."""
    url, key, headers = papertrader._supa()
    if not url:
        return []
    import requests
    r = requests.get(f"{url}/rest/v1/{papertrader.PAPER_TABLE}",
                     params=[("id", f"gte.{ROW_BASE + 1}"), ("id", f"lte.{ROW_MAX}"), ("select", "id")],
                     headers=headers, timeout=15)
    r.raise_for_status()
    stale = sorted(int(row["id"]) for row in r.json() if int(row["id"]) not in keep)
    stale = [i for i in stale if ROW_BASE < i <= ROW_MAX]
    if stale:
        d = requests.delete(f"{url}/rest/v1/{papertrader.PAPER_TABLE}",
                            params={"id": f"in.({','.join(map(str, stale))})"},
                            headers=headers, timeout=15)
        d.raise_for_status()
    return stale


# ================================================================== CYCLE ===

def _frames_for(asset, tf, all_frames, cache):
    """(strategy bars, 5-minute bars) for one asset: from the frames the
    engine already fetched this cycle, or straight from Kraken for an asset
    the signal engine does not follow. `cache` lasts one cycle, so several
    strategies on the same asset share one download."""
    frames = (all_frames or {}).get(asset) or {}
    need = {TF_FRAME[tf]: TF_MINUTES[tf], "5M": 5}
    out = {}
    for name, mins in need.items():
        if (asset, name) not in cache:
            df = frames.get(name)
            if df is None or not len(df):
                import dataio
                raw, _ = dataio.fetch_kraken(KRAKEN[asset], mins)
                df, _ = dataio.validate_frame(raw, name, mins)
            cache[(asset, name)] = frame_to_bars(df)
        out[name] = cache[(asset, name)]
    return out[TF_FRAME[tf]], out["5M"]


def cycle(all_frames=None, now=None, league=None, verbose=True):
    """Advance every league account once. One account failing is printed and
    skipped: the league observes the engine and must never stop it."""
    from_file = league is None
    if from_file:
        if not os.path.exists(LEAGUE_PATH):
            return []                       # no league on this checkout: touch nothing
        try:
            league = load_league(LEAGUE_PATH)
        except (OSError, ValueError) as e:
            # A damaged file is not "no league": the accounts stay as they are.
            print(f"league.json cannot be read ({type(e).__name__}: {e}): no league account "
                  "was touched", file=sys.stderr)
            return []
    if not league:
        return []                           # an empty league.json removes nothing
    if not isinstance(league, list):
        print("league.json is not a list of strategies: no league account was touched", file=sys.stderr)
        return []
    rows = [_row(spec) for spec in league]
    bad = [k + 1 for k, r in enumerate(rows) if r is None or rows.count(r) > 1]
    if bad:
        # Two entries on one row would wipe each other's account every cycle,
        # and an id outside 1..99 is some other table row. Such entries are
        # skipped, and a file that holds one removes nothing.
        print(f"league.json: entries {bad} have no usable id (a distinct whole number 1.."
              f"{ROW_MAX - ROW_BASE}); they are skipped and no account is removed", file=sys.stderr)
        league = [spec for k, spec in enumerate(league) if k + 1 not in bad]
    elif from_file:
        # Only the real, well-formed league.json may remove accounts; a list
        # handed in by a test never does.
        try:
            gone = prune(set(rows))
            if gone and verbose:
                print(f"  league: removed {len(gone)} account(s) no longer in league.json: {gone}")
        except Exception as e:
            print(f"league prune failed: {type(e).__name__}: {e}", file=sys.stderr)
    lab.load_strategies()
    now_u = int((now or dt.datetime.now(dt.timezone.utc)).timestamp())
    done, cache = [], {}
    for spec in league:
        row = _row(spec)
        try:
            if spec["strategy"] not in lab.REGISTRY:
                raise RuntimeError(f"strategy {spec['strategy']!r} is not loaded "
                                   f"({lab.BROKEN.get(spec['strategy'], 'no such file')})")
            why = _misfit(spec, lab.REGISTRY[spec["strategy"]])
            if why:
                raise RuntimeError(f"{why}; its account is left as it is")
            tf_b, ex_b = _frames_for(spec["asset"], spec["tf"], all_frames, cache)
            state = pull_state(row)
            run, retuned = spec, False      # `run` is what the account trades this cycle
            retuned_risk = None
            if state is not None and state.get("spec") != fingerprint(spec):
                if not same_account(state.get("spec"), spec):
                    state = None            # this row now means a different strategy
                elif _runs_out(state, spec):
                    # Same strategy, new parameters, and a position is open:
                    # the parameters that opened it run it to its close, as in
                    # the backtest, where a trade belongs to the year that
                    # opened it. They may not open another (see _no_entry),
                    # and the switch happens on the first cycle that finds
                    # the account flat.
                    run = {**spec, "params": json.loads(state["spec"])[4]}
                else:
                    # Flat: the account and its history carry on under the new
                    # parameters; an order the old ones decided and that has
                    # not filled is dropped.
                    state["book"]["pending"] = None
                    state["spec"] = fingerprint(spec)
                    retuned = True
            fresh = state is None
            if fresh:
                state = new_state(spec, tf_b, ex_b, now_u)
            elif state["account"].get("risk_pct") != RISK_PCT and not state.get("open") \
                    and (state.get("book") or {}).get("pos") is None:
                # The order size changed. It applies from the next order on;
                # an order already open keeps the size it was opened with.
                was = state["account"].get("risk_pct")
                state["account"]["risk_pct"] = RISK_PCT
                retuned_risk = f"risk per order changed from {was}% to {RISK_PCT}% of the balance"
            events = advance(state, run, tf_b, ex_b, now_u, run_out=run is not spec)
            if retuned:
                events.insert(0, f"parameters changed to {json.dumps(spec['params'], sort_keys=True)}")
            if retuned_risk:
                events.insert(0, retuned_risk)
            push(row, payload(state, run))
            if verbose:
                if fresh:
                    print(f"  league {spec['id']} {spec['title']}: account opened with "
                          f"${START_BALANCE:,.0f}")
                for e in events:
                    print(f"  league {spec['id']} {spec['title']}: {e}")
            done.append((spec["id"], events))
        except Exception as e:
            print(f"league {spec.get('id')} failed: {type(e).__name__}: {e}", file=sys.stderr)
    return done


if __name__ == "__main__":
    for sid, ev in cycle():
        print(sid, len(ev), "events")
