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
every trade closed so far. That can be an entry the tournament never
replayed, so it is replayed here, in a process of its own, before it is
deployed; a strategy whose deployed parameters fail is left out.

THE FILE IT READS must be a complete, checked tournament. A run over a few
families (--only) is corrected for fewer tests, and an unchecked one
(--no-check) has proved nothing: both are refused. If nothing can be
deployed, league.json and the stored histories are left exactly as they are,
because an empty league.json would make the engine delete every live account.

Each (strategy, asset, timeframe, mode) keeps the number it already has in
league.json, so its live account carries on when the ranking moves.

    python league_build.py            # write league.json and the histories
    python league_build.py --dry      # only print the selection
"""

import argparse
import json
import math
import os
import subprocess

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
          and r.get("exp_r", 0) > 0 and not r.get("unsafe")
          and (r.get("checked") or {}).get("bars", 0) > 0
          and (r.get("checked") or {}).get("decisions", 0) > 0]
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


MAX_ID = livestrats.ROW_MAX - livestrats.ROW_BASE      # league numbers are 1..99


def deployed_league(path):
    """The text of league.json as the engine has it: the copy on the branch
    the engine checks out (this branch's upstream) or, failing that, the last
    commit. None when git has no such copy. The file on disk is only the last
    build made here, which may never have been deployed."""
    d, name = os.path.split(os.path.abspath(path))
    for ref in ("@{upstream}", "HEAD"):
        try:
            r = subprocess.run(["git", "-C", d, "show", f"{ref}:./{name}"],
                               capture_output=True, text=True, encoding="utf-8", timeout=30)
        except (OSError, ValueError, subprocess.SubprocessError):
            return None
        if r.returncode == 0:
            return r.stdout
    return None


def stable_ids(keys, path):
    """A number for each (strategy, asset, tf, mode): the one it already has
    in league.json, or the lowest free one for a newcomer. The number is the
    account's row, so keeping it keeps the live record."""
    have = {}
    # The numbers are those of the DEPLOYED league. A league.json built here
    # and never deployed has no accounts: numbering from it would move a
    # strategy that is live before and after onto another strategy's row.
    text = deployed_league(path)
    if text is not None or os.path.exists(path):
        # Only a league.json that is not there means "no league yet". One
        # that cannot be read still stands for live accounts: numbering from
        # scratch would put strategies on each other's rows, and the engine
        # would restart every one of them.
        try:
            if text is None:
                with open(path) as f:
                    text = f.read()
            old = json.loads(text)
            if not isinstance(old, list):
                raise ValueError("it is not a list of strategies")
            have = {(x["strategy"], x["asset"], x["tf"], x["mode"]): x["id"] for x in old}
            ids = list(have.values())
            if len(have) != len(old) or len(set(ids)) != len(ids) \
                    or any(type(n) is not int or not 1 <= n <= MAX_ID for n in ids):
                raise ValueError(f"its ids are not distinct whole numbers 1..{MAX_ID}, one per strategy")
        except (OSError, ValueError, TypeError, KeyError) as e:
            raise SystemExit(f"{path} cannot be used ({type(e).__name__}: {e}). It holds the number of "
                             "every live account, so nothing is rebuilt from a damaged copy: restore it "
                             "(`git checkout -- league.json`) and run this again. Nothing was changed.")
    used = {have[k] for k in keys if k in have}
    ids, free = {}, 1
    for k in keys:
        if k in have:
            ids[k] = have[k]
            continue
        while free in used:
            free += 1
        if free > MAX_ID:
            raise SystemExit(f"a league holds at most {MAX_ID} strategies. Nothing was changed.")
        ids[k] = free
        used.add(free)
    return ids


write_json = papertrader.write_json     # the whole file or nothing


def incomplete(rows):
    """Why `rows` is not a whole, checked tournament of every strategy file
    that exists now, or None when it is one."""
    runs = [r.get("run") or {} for r in rows]
    if not rows:
        return "it is empty"
    if any(not lab.whole(run) for run in runs):
        return ("it was run with --only or --no-check, or a strategy failed to load or to run in it "
                "(run `python stratlab.py tournament` with no options)")
    if any(run.get("rows") != len(rows) for run in runs):
        return f"it holds {len(rows)} rows and its own stamp says {runs[0].get('rows')}"
    failed = sum(1 for r in rows if r.get("error") or r.get("verdict") == "ERROR")
    if failed:
        return f"{failed} of its {len(rows)} runs crashed (ERROR rows) though its stamp says none did"
    if lab.BROKEN:
        return "these strategy files do not load now: " + ", ".join(
            f"{n} ({e[:120]})" for n, e in sorted(lab.BROKEN.items()))
    # The rows must come from the very code that is here now: the same
    # stratlab.py and the same text of every strategy file. Otherwise a file
    # edited after the run would be deployed with the old file's evidence.
    now = lab.code_stamp()
    for then in (run.get("code") for run in runs):
        if not isinstance(then, dict):
            return "it does not say which code made it (run `python stratlab.py tournament` again)"
        diff = sorted(k for k in set(then) | set(now) if then.get(k) != now.get(k))
        if diff:
            return ("it was made by other code than is here now; changed, added or removed since: "
                    + ", ".join(diff) + " (run `python stratlab.py tournament` again)")
    want = {(n, a, tf, m) for n, cls in lab.REGISTRY.items()
            for tf in cls.tfs for a in getattr(cls, "assets", lab.ASSETS) for m in cls.modes}
    missing = want - {(r["strategy"], r["asset"], r["tf"], r["mode"]) for r in rows}
    if missing:
        return (f"{len(missing)} runs of " + ", ".join(sorted({k[0] for k in missing}))
                + " are not in it (strategy files changed since it was run)")
    return None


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
        livestrats._close_order(state, order, tr, tr["exit_time"], keep=None)   # the whole record
    if trades:
        state["started_at"] = livestrats._ts(min(t["entry_time"] for t in trades))
        state["last_step"] = livestrats._ts(max(t["exit_time"] for t in trades))
    return livestrats._native(state)


def drop_old_histories(keep=()):
    """Remove the lab-* backtests that are not in `keep`, so the terminal's
    list only offers the ones behind strategies that are running now."""
    idx_path = os.path.join(papertrader.TESTS_DIR, "index.json")
    try:
        idx = json.load(open(idx_path))
    except (OSError, ValueError):
        return
    old = [m for m in idx if str(m.get("id", "")).startswith("lab-") and m["id"] not in keep]
    if old:
        write_json(idx_path, [m for m in idx if m not in old], indent=1, default=str)
    # Every lab-* file the index no longer names goes, not only the ones just
    # taken out of it: a run that was interrupted here leaves one behind.
    listed = {str(m.get("id")) for m in idx if m not in old} | set(keep)
    for n in os.listdir(papertrader.TESTS_DIR):
        if n.startswith("lab-") and n.endswith(".json") and n[:-5] not in listed:
            try:
                os.remove(os.path.join(papertrader.TESTS_DIR, n))
            except OSError:
                pass


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--cost", type=float, default=lab.PRIMARY_COST)
    ap.add_argument("--dry", action="store_true")
    a = ap.parse_args()

    lab.load_strategies()
    path = lab.results_path(a.cost)
    try:
        with open(path) as f:
            rows = json.load(f)
    except (OSError, ValueError) as e:
        raise SystemExit(f"{path} cannot be read ({type(e).__name__}: {e}): run "
                         "`python stratlab.py tournament` first. league.json is left as it is")
    why = incomplete(rows)
    if why:
        raise SystemExit(f"{path} is not a whole, checked tournament: {why}. "
                         "league.json is left as it is")
    chosen = select(rows)
    print(f"{len(chosen)} strategies selected from {len(rows)} runs at {100 * a.cost:.2f}% cost\n")
    if not chosen:
        raise SystemExit(f"nothing in {path} can be deployed: league.json and the stored "
                         "histories are left as they are")

    key = lambda r: (r["strategy"], r["asset"], r["tf"], r["mode"])     # noqa: E731
    ids = stable_ids([key(r) for r in chosen], livestrats.LEAGUE_PATH)
    league, histories = [], []
    for r in chosen:
        cls = lab.REGISTRY[r["strategy"]]
        b = lab.bars(r["asset"], r["tf"])
        params = choose_params(cls, b, a.cost, r["mode"], r["tf"])
        if params is None:
            print(f"  skipped {r['strategy']} {r['asset']} {r['tf']} {r['mode']}: "
                  "nothing in its grid has a positive record on all history")
            continue
        # The tournament replayed the parameters of 2022-2026. What is
        # deployed is today's choice, which can be another grid entry: replay
        # THAT, in a fresh process, before trusting it with an account.
        v = lab.verify_fresh([key(r) + (a.cost, json.dumps(params, sort_keys=True))])[0]
        if v["problems"] or not v["bars"] or not v["decisions"]:
            why = (v["problems"] or ["nothing was replayed"])[0]
            print(f"  skipped {r['strategy']} {r['asset']} {r['tf']} {r['mode']}: the parameters "
                  f"it would run failed the check: {why[:200]}")
            continue
        other = {}
        for c in SENSITIVITY_COSTS:
            e = lab.evaluate(r["strategy"], r["asset"], r["tf"], r["mode"], c)
            other[f"{100 * c:.2f}"] = {"n": e.get("n", 0), "exp_r": round(e.get("exp_r", 0.0), 3),
                                       "t": round(e.get("t", 0.0), 2)}
        title = (f"{ASSET_NAME[r['asset']]} · {FAMILY_TITLE.get(r['strategy'], r['strategy'])} · "
                 f"{r['tf']} · {'buy only' if r['mode'] == 'LO' else 'buy & sell'}")
        spec = {
            "id": ids[key(r)], "title": title, "strategy": r["strategy"],
            "description": cls.description,
            "asset": r["asset"], "tf": r["tf"], "mode": r["mode"], "params": params,
            "cost": a.cost, "verdict": r["verdict"],
            "evidence": {
                "years": f"{lab.OOS_YEARS[0]}–{lab.OOS_YEARS[-1]}",
                "n": r["n"], "exp_r": round(r["exp_r"], 3), "t": round(r["t"], 2),
                "p": round(r["p"], 4), "shift_p": round(r.get("shift_p", 1.0), 4),
                # p says how unusual this row is on its own; q how unusual
                # among the `judged` rows it was picked from.
                "q": round(r.get("q", 1.0), 3), "judged": r.get("judged"),
                "win": round(r["win"], 1), "skew": round(r.get("skew", 0.0), 1),
                "years_up": r.get("years_up"), "of_years": r.get("years"),
                "years_sat_out": r.get("years_sat_out"), "years_default": r.get("years_default"),
                "open_at_end": r.get("open_at_end", 0),
                "full_stops": r.get("full_stops"), "assumed_stops": r.get("phantom_stops", 0),
                "checked": r.get("checked"),
                "checked_deployed": {k: v[k] for k in ("bars", "decisions", "kind_diff", "price_diff")},
                "quick_backtest": r.get("fast"),
                "at_other_costs": other,
                "by_year_r": r.get("by_year_r"), "usd_end": round(r.get("usd_end", 0), 2),
                "usd_max_dd_pct": round(r.get("usd_max_dd_pct", 0), 1),
                "buy_hold_pct": round(r.get("buy_hold_pct", 0), 1),
                "avg_stop_pct": round(r.get("avg_stop_pct", 0), 2),
            },
        }
        league.append(spec)
        print(f"  {spec['id']}. {title:<52} {r['verdict']:<5} n={r['n']:<4} exp {r['exp_r']:+.3f}R  "
              f"t={r['t']:+.2f}  q={r.get('q', 1):.2f}  $1k->{r.get('usd_end', 0):,.0f}  params {params}")
        verdict = {"PASS": "It passed the lab test.",
                   "BETA": "It made money, but no more than simply holding would explain.",
                   }.get(r["verdict"], "It did not pass the lab test.")
        # The history shown is the one the row was judged on: the trades of
        # its bar-by-bar replays, not the quick backtest's. It is sized as the
        # live account sizes orders, and the card's dollar figures are taken
        # from it, so the card, the history and the live account agree.
        hist = history_state(spec, r["judged_trades"])
        snap = papertrader.account_snapshot(hist, max_closed=0)
        spec["evidence"].update({"usd_end": snap["balance"], "usd_max_dd_pct": snap["max_drawdown_pct"],
                                 "risk_pct": livestrats.RISK_PCT})
        histories.append((hist,
                          f"lab-{r['strategy']}-{r['asset']}-{r['tf']}-{r['mode']}".lower(),
                          f"Lab test · {title}", r["asset"],
                          f"The out-of-sample backtest behind the live strategy of the same name: each "
                          f"year from {lab.OOS_YEARS[0]} traded with settings chosen on earlier years only, "
                          f"with {100 * a.cost:.2f}% fees per trade. {verdict}"))

    if not league:
        raise SystemExit("every selected strategy was skipped: league.json is left as it is")
    league.sort(key=lambda x: x["id"])
    json.dumps(league, allow_nan=False)     # a league that cannot be written stops here
    if not a.dry:
        # The new histories are written first, then league.json in one piece,
        # and only then are the histories of strategies that left removed: a
        # failure at any point leaves a league the engine can read.
        for h in histories:
            papertrader.export_test(*h)
        write_json(livestrats.LEAGUE_PATH, league, indent=1, allow_nan=False)
        drop_old_histories(keep={h[1] for h in histories})
        print(f"\nwrote {livestrats.LEAGUE_PATH} and {len(league)} backtest histories")


if __name__ == "__main__":
    main()
