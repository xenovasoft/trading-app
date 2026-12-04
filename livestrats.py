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
RISK_PCT = 1.0            # percent of the balance risked per order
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


def _close_order(state, order, tr, exit_u):
    acct = state["account"]
    # r is net of the round-turn cost and measured in units of the initial
    # risk, so dollars are r x the dollars that were at risk.
    pnl = tr["r"] * order["risk"] * order["units"]
    acct["balance"] += pnl
    order.update({"exit": tr["exit"], "exit_reason": tr["reason"], "exit_time": _ts(exit_u),
                  "bars_held": tr["bars"], "r_multiple": tr["r"], "pnl_usd": pnl,
                  "balance_after": acct["balance"]})
    state["trades"].append(order)
    del state["trades"][:-MAX_TRADES_KEPT]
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


def advance(state, spec, tf_b, ex_b, now_u, exec_secs=EXEC_SECS):
    """Bring one league account up to `now_u`. Mutates state; returns events.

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
    ind = strat.indicators(tf_b)
    tf_secs = lab.TF_SECONDS[spec["tf"]]
    book = lab.Book(spec["cost"], spec["mode"])
    book.pos, book.pending = state["book"]["pos"], state["book"]["pending"]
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
    if league is None:
        if not os.path.exists(LEAGUE_PATH):
            return []                       # no league on this checkout: touch nothing
        league = load_league()
        # Only the real league.json may remove accounts; a list handed in by
        # a test never does.
        try:
            gone = prune({ROW_BASE + int(spec["id"]) for spec in league})
            if gone and verbose:
                print(f"  league: removed {len(gone)} account(s) no longer in league.json: {gone}")
        except Exception as e:
            print(f"league prune failed: {type(e).__name__}: {e}", file=sys.stderr)
    if not league:
        return []
    lab.load_strategies()
    now_u = int((now or dt.datetime.now(dt.timezone.utc)).timestamp())
    done, cache = [], {}
    for spec in league:
        row = ROW_BASE + int(spec["id"])
        try:
            if spec["strategy"] not in lab.REGISTRY:
                raise RuntimeError(f"strategy {spec['strategy']!r} is not loaded "
                                   f"({lab.BROKEN.get(spec['strategy'], 'no such file')})")
            tf_b, ex_b = _frames_for(spec["asset"], spec["tf"], all_frames, cache)
            state = pull_state(row)
            if state is not None and state.get("spec") != fingerprint(spec):
                state = None                # this row now means a different strategy
            fresh = state is None
            if fresh:
                state = new_state(spec, tf_b, ex_b, now_u)
            events = advance(state, spec, tf_b, ex_b, now_u)
            push(row, payload(state, spec))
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
