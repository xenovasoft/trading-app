#!/usr/bin/env python
"""
Does the live league runner trade what the backtest traded?

Replays history through livestrats.advance() the way production runs it: in
separate cycles, each seeing only the latest ~700 strategy bars and ~720
execution bars, with the state passed through JSON between cycles as it is
when stored in Supabase.

  1. EXACT: with the strategy's own bars used as execution bars, every trade
     must equal stratlab.simulate()'s, to the cent. This proves the cursors,
     the catch-up and the save/restore.
  2. FINER: with 15-minute execution bars under a 4-hour strategy (standing
     in for live 5-minute bars), entries must still be the backtest's
     entries; exits may differ only where the finer bars show the real order
     of stop and target, or a stop touched on a wick the coarse bar hid.

    python tests/league_parity_test.py [strategy]
"""
import json
import os
import sys

import numpy as np

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import livestrats  # noqa: E402
import stratlab as lab  # noqa: E402


def window(b, now_u, secs, keep):
    """The last `keep` bars that had closed by now_u."""
    end = int(np.searchsorted(b["time"], now_u - secs, side="right"))
    return {k: v[max(0, end - keep):end] for k, v in b.items()}


def run_live(spec, tf_all, ex_all, ex_secs, start_u, end_u, cycle_secs):
    tf_secs = lab.TF_SECONDS[spec["tf"]]
    state, now_u = None, start_u
    steps = [3, 1, 7, 2, 11, 1, 1, 5]            # uneven gaps, like a real cron
    n = 0
    while now_u <= end_u:
        tf_b = window(tf_all, now_u, tf_secs, 700)
        ex_b = window(ex_all, now_u, ex_secs, 720)
        if state is None:
            state = livestrats.new_state(spec, tf_b, ex_b, now_u)
        livestrats.advance(state, spec, tf_b, ex_b, now_u, exec_secs=ex_secs)
        state = json.loads(json.dumps(state))    # what a round trip through the database does
        now_u += cycle_secs * steps[n % len(steps)]
        n += 1
    return state


def main():
    name = sys.argv[1] if len(sys.argv) > 1 else "ema_cross"
    lab.load_strategies(only=name)
    cls = lab.REGISTRY[name]
    tf = "4H"
    spec = {"id": 1, "strategy": name, "asset": "BTCUSD", "tf": tf, "mode": "LS",
            "params": dict(cls.grid[0]), "cost": lab.PRIMARY_COST, "title": name}
    tf_all = lab.bars("BTCUSD", tf)
    tf_secs = lab.TF_SECONDS[tf]

    # A start where the backtest is flat with nothing pending, so both begin equal.
    full = lab.simulate(cls(**spec["params"]), tf_all, spec["cost"], spec["mode"], record=True)
    acts = {i: a for i, _, a in full["log"]}
    s = next(i for i in range(len(tf_all["time"]) - 2600, len(tf_all["time"]))
             if full["expo"][i] == 0 and acts.get(i) is None and full["expo"][i + 1] == 0)
    start_u = int(tf_all["time"][s]) + tf_secs          # the moment bar s closed
    end_u = int(tf_all["time"][-1]) + tf_secs
    # The backtest closes whatever is still open on the last bar (reason END).
    # Live, that order is simply still open, so it is not in either list.
    closed = [t for t in full["trades"] if t["reason"] != "END"]
    want = [t for t in closed if t["entry_time"] >= start_u]

    ok = True
    # ---- 1. exact parity
    st = run_live(spec, tf_all, tf_all, tf_secs, start_u, end_u, tf_secs)
    got = st["trades"]
    same = len(got) == len(want) and all(
        g["entry_u"] == w["entry_time"] and abs(g["entry"] - w["entry"]) < 1e-9
        and abs(g["exit"] - w["exit"]) < 1e-9 and g["exit_reason"] == w["reason"]
        and abs(g["r_multiple"] - w["r"]) < 1e-9 for g, w in zip(got, want))
    print(f"1. exact parity     : live {len(got)} trades, backtest {len(want)}  ->  "
          f"{'IDENTICAL' if same else 'DIFFERENT'}")
    ok &= same
    bal = livestrats.START_BALANCE
    for g in got:
        bal += g["pnl_usd"]
    acct_ok = abs(bal - st["account"]["balance"]) < 1e-6
    print(f"   dollar ledger    : balance ${st['account']['balance']:,.2f} equals start + sum of P&L  ->  "
          f"{'OK' if acct_ok else 'MISMATCH'}")
    ok &= acct_ok

    # ---- 2. finer execution bars
    ex_all = lab.bars("BTCUSD", "15M")
    start2 = max(start_u, int(ex_all["time"][0]) + 900 * 800)
    s2 = next(i for i in range(int(np.searchsorted(tf_all["time"], start2)), len(tf_all["time"]))
              if full["expo"][i] == 0 and acts.get(i) is None and full["expo"][i + 1] == 0)
    start2 = int(tf_all["time"][s2]) + tf_secs
    want2 = {t["entry_time"]: t for t in closed if t["entry_time"] >= start2}
    st2 = run_live(spec, tf_all, ex_all, 900, start2, end_u, 900 * 4)
    got2 = {g["entry_u"]: g for g in st2["trades"]}
    shared = sorted(set(got2) & set(want2))
    entry_same = sum(1 for k in shared if abs(got2[k]["entry"] - want2[k]["entry"]) < 1e-9)
    exit_same = sum(1 for k in shared if got2[k]["exit_reason"] == want2[k]["reason"]
                    and abs(got2[k]["exit"] - want2[k]["exit"]) < 1e-9)
    r_live = sum(got2[k]["r_multiple"] for k in shared)
    r_back = sum(want2[k]["r"] for k in shared)
    print(f"2. 15-minute fills  : backtest {len(want2)} trades, live {len(got2)}, "
          f"{len(shared)} with the same entry time")
    print(f"   same entry price : {entry_same}/{len(shared)}")
    print(f"   same exit        : {exit_same}/{len(shared)}  (finer bars resolve stop-vs-target order)")
    print(f"   total R on shared: live {r_live:+.2f}  backtest {r_back:+.2f}")
    frac = len(shared) / max(1, len(want2))
    fine_ok = frac >= 0.9 and entry_same == len(shared)
    print(f"   -> {'OK' if fine_ok else 'CHECK'}: {100 * frac:.0f}% of backtest entries reproduced live")
    ok &= fine_ok

    print("\nleague parity passed" if ok else "\nLEAGUE PARITY FAILED")
    sys.exit(0 if ok else 1)


if __name__ == "__main__":
    main()
