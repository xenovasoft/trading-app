#!/usr/bin/env python
"""
Decide which lab strategies trade live, from the tournament's results.

Reads lab_results/tournament_<cost>.json and writes:
  league.json                      what livestrats.py runs on production
  website/data/tests/lab-*.json    each chosen strategy's out-of-sample
                                   backtest, as an account the terminal can
                                   show beside its live record

THE SELECTION RULE, fixed before any results were seen:
  1. Every row the tournament marked PASS, best t-statistic first.
  2. If that is fewer than MIN_SLOTS, the remaining slots go to the next
     best rows that at least made money out-of-sample after costs with
     t >= MIN_T. They are labelled with their real verdict ("no better than
     holding" or "not proven"): they are there to be watched, and the page
     says so.
  3. At most MAX_SLOTS accounts, at most MAX_PER_FAMILY rows of one family
     and MAX_PER_ASSET of one asset, so the league is not eight copies of
     the same bet.
A strategy that lost money out-of-sample is never deployed, whatever its
rank. Neither is one that failed a honesty check (verdict UNSAFE), or one
the walk-forward rule itself would sit out today.

The parameters each account runs are chosen exactly as the walk-forward
chose them for earlier years: the grid entry with the best t-statistic on
every trade closed so far.

    python league_build.py            # write league.json and the histories
    python league_build.py --dry      # only print the selection
"""

import argparse
import json
import math
import os

import numpy as np
import pandas as pd

import livestrats
import papertrader
import stratlab as lab

HERE = os.path.dirname(os.path.abspath(__file__))
MIN_SLOTS, MAX_SLOTS = 6, 8
MAX_PER_FAMILY, MAX_PER_ASSET = 2, 3
MIN_T = 1.0

ASSET_NAME = {"BTCUSD": "BTC", "ETHUSD": "ETH", "XAUUSD": "Gold"}
FAMILY_TITLE = {
    "ema_cross": "EMA cross", "donchian": "Channel breakout", "tsmom": "Momentum",
    "supertrend": "Supertrend", "macd_trend": "MACD trend", "bb_meanrev": "Bollinger reversion",
    "rsi2_pullback": "RSI(2) pullback", "vwap_revert": "VWAP reversion",
    "squeeze_breakout": "Squeeze breakout", "session_breakout": "Asian-range breakout",
    "sweep_reversal": "Liquidity sweep", "fvg_retest": "Fair value gap",
    "volume_breakout": "Volume breakout", "ichimoku": "Ichimoku", "adx_di": "ADX / DI",
    "vol_breakout": "Volatility breakout", "seasonality": "Calendar effect",
    "order_block": "Order block", "range_fade": "Range fade", "pullback_trend": "Trend pullback",
}


SENSITIVITY_COSTS = (0.0030, 0.0010)      # spot plus slippage; futures taker (before funding)


def select(rows):
    # PASS, BETA and FAIL are the verdicts of rows that had enough trades and
    # are safe; of those, only rows that were checked bar by bar can deploy.
    ok = [r for r in rows if r["verdict"] in ("PASS", "BETA", "FAIL")
          and r.get("exp_r", 0) > 0 and r.get("checked") and not r.get("unsafe")]
    ok.sort(key=lambda r: (r["verdict"] != "PASS", -r["t"]))
    chosen, fam, asset = [], {}, {}
    for r in ok:
        if len(chosen) >= MAX_SLOTS:
            break
        if r["verdict"] != "PASS":
            if len(chosen) >= MIN_SLOTS or r["t"] < MIN_T:
                continue
        if fam.get(r["strategy"], 0) >= MAX_PER_FAMILY or asset.get(r["asset"], 0) >= MAX_PER_ASSET:
            continue
        # The same family on the same asset and timeframe in both modes is
        # one idea twice: keep whichever ranked higher.
        if any(c["strategy"] == r["strategy"] and c["asset"] == r["asset"] and c["tf"] == r["tf"]
               for c in chosen):
            continue
        chosen.append(r)
        fam[r["strategy"]] = fam.get(r["strategy"], 0) + 1
        asset[r["asset"]] = asset.get(r["asset"], 0) + 1
    return chosen


def choose_params(cls, b, cost, mode, tf):
    """The grid entry the walk-forward rule picks using everything so far, or
    None when that rule would sit this strategy out (nothing has a positive
    record)."""
    best, best_t = None, -math.inf
    for k, p in enumerate(cls.grid):
        tr = [t for t in lab.simulate(cls(**p), b, cost, mode)["trades"] if t["reason"] != "END"]
        if len(tr) < lab.min_train(tf):
            continue
        t = lab.summarize(tr)["t"]
        if t > best_t:
            best, best_t = k, t
    if best is None:
        return dict(cls.grid[0])
    return dict(cls.grid[best]) if best_t > 0 else None


def history_state(spec, trades):
    """The out-of-sample trades as a $1,000 account, sized exactly as the
    live league sizes orders, so the two can be compared directly."""
    state = {"status": "TEST", "account": {"currency": "USD",
             "starting_balance": livestrats.START_BALANCE, "balance": livestrats.START_BALANCE,
             "max_leverage": livestrats.LEVERAGE, "risk_pct": livestrats.RISK_PCT},
             "open": {}, "trades": [], "limits": dict(papertrader.DEFAULTS),
             "assets": [spec["asset"]],
             "directions": ["LONG"] if spec["mode"] == "LO" else None, "profiles": None}
    for tr in sorted(trades, key=lambda t: t["entry_time"]):
        order = livestrats._make_order(state, spec, tr["side"], tr["entry"], tr["stop0"],
                                       tr["target"], tr["entry_time"], None)
        livestrats._close_order(state, order, tr, tr["exit_time"])
    if trades:
        state["started_at"] = livestrats._ts(min(t["entry_time"] for t in trades))
        state["last_step"] = livestrats._ts(max(t["exit_time"] for t in trades))
    return livestrats._native(state)


def drop_old_histories():
    """Remove the lab-* backtests of the previous league, so the terminal's
    list only offers the ones behind strategies that are running now."""
    idx_path = os.path.join(papertrader.TESTS_DIR, "index.json")
    try:
        idx = json.load(open(idx_path))
    except (OSError, ValueError):
        return
    for m in idx:
        if str(m.get("id", "")).startswith("lab-"):
            try:
                os.remove(os.path.join(papertrader.TESTS_DIR, f"{m['id']}.json"))
            except OSError:
                pass
    with open(idx_path, "w") as f:
        json.dump([m for m in idx if not str(m.get("id", "")).startswith("lab-")], f,
                  indent=1, default=str)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--cost", type=float, default=lab.PRIMARY_COST)
    ap.add_argument("--dry", action="store_true")
    a = ap.parse_args()

    lab.load_strategies()
    path = os.path.join(lab.RESULTS, f"tournament_{int(round(a.cost * 1e5))}.json")
    rows = json.load(open(path))
    chosen = select(rows)
    print(f"{len(chosen)} strategies selected from {len(rows)} runs at {100 * a.cost:.2f}% cost\n")

    if not a.dry:
        drop_old_histories()
    league = []
    for r in chosen:
        cls = lab.REGISTRY[r["strategy"]]
        b = lab.bars(r["asset"], r["tf"])
        params = choose_params(cls, b, a.cost, r["mode"], r["tf"])
        if params is None:
            print(f"  skipped {r['strategy']} {r['asset']} {r['tf']} {r['mode']}: "
                  "nothing in its grid has a positive record on all history")
            continue
        k = len(league) + 1
        other = {}
        for c in SENSITIVITY_COSTS:
            e = lab.evaluate(r["strategy"], r["asset"], r["tf"], r["mode"], c)
            other[f"{100 * c:.2f}"] = {"n": e.get("n", 0), "exp_r": round(e.get("exp_r", 0.0), 3),
                                       "t": round(e.get("t", 0.0), 2)}
        title = (f"{ASSET_NAME[r['asset']]} · {FAMILY_TITLE.get(r['strategy'], r['strategy'])} · "
                 f"{r['tf']} · {'buy only' if r['mode'] == 'LO' else 'buy & sell'}")
        spec = {
            "id": k, "title": title, "strategy": r["strategy"], "description": cls.description,
            "asset": r["asset"], "tf": r["tf"], "mode": r["mode"], "params": params,
            "cost": a.cost, "verdict": r["verdict"],
            "evidence": {
                "years": f"{lab.OOS_YEARS[0]}–{lab.OOS_YEARS[-1]}",
                "n": r["n"], "exp_r": round(r["exp_r"], 3), "t": round(r["t"], 2),
                "p": round(r["p"], 4), "shift_p": round(r.get("shift_p", 1.0), 4),
                "win": round(r["win"], 1), "skew": round(r.get("skew", 0.0), 1),
                "years_up": r.get("years_up"), "of_years": r.get("years"),
                "years_sat_out": r.get("years_sat_out"), "years_default": r.get("years_default"),
                "open_at_end": r.get("open_at_end", 0), "checked": r.get("checked"),
                "at_other_costs": other,
                "by_year_r": r.get("by_year_r"), "usd_end": round(r.get("usd_end", 0), 2),
                "usd_max_dd_pct": round(r.get("usd_max_dd_pct", 0), 1),
                "buy_hold_pct": round(r.get("buy_hold_pct", 0), 1),
                "avg_stop_pct": round(r.get("avg_stop_pct", 0), 2),
            },
        }
        league.append(spec)
        print(f"  {k}. {title:<52} {r['verdict']:<5} n={r['n']:<4} exp {r['exp_r']:+.3f}R  "
              f"t={r['t']:+.2f}  $1k->{r.get('usd_end', 0):,.0f}  params {params}")

        if not a.dry:
            wf = lab.walk_forward(cls, b, a.cost, r["mode"], tf=r["tf"])
            st = history_state(spec, wf["trades"])
            verdict = {"PASS": "It passed the lab test.",
                       "BETA": "It made money, but no more than simply holding would explain.",
                       }.get(r["verdict"], "It did not pass the lab test.")
            papertrader.export_test(
                st, f"lab-{r['strategy']}-{r['asset']}-{r['tf']}-{r['mode']}".lower(),
                f"Lab test · {title}", r["asset"],
                f"The out-of-sample backtest behind the live strategy of the same name: each "
                f"year from {lab.OOS_YEARS[0]} traded with settings chosen on earlier years only, "
                f"with {100 * a.cost:.2f}% fees per trade. {verdict}")

    if not a.dry:
        with open(livestrats.LEAGUE_PATH, "w") as f:
            json.dump(league, f, indent=1)
        print(f"\nwrote {livestrats.LEAGUE_PATH} and {len(league)} backtest histories")


if __name__ == "__main__":
    main()
