#!/usr/bin/env python
"""
Strategy lab: test many rule-based strategies quickly and honestly, with the
same order book the live demo accounts use.

WHY IT EXISTS
The signal engine takes ~0.4 s per step, so one 180-day test takes an hour
and only one idea can be tried at a time. The strategies here are plain rules
on OHLCV bars, so eight years of hourly data run in a fraction of a second
and a whole family of ideas can be compared in minutes.

THE RULES EVERY TEST FOLLOWS
  * Decisions use closed bars only. A strategy sees bar i after it closes and
    its order fills at the OPEN of bar i+1. live_check() proves this per
    strategy by replaying EVERY bar the way production runs it: a fresh
    instance, given copies of only the latest 700 bars, must decide what the
    backtest decided.
  * No hindsight in the code either: invariance() moves the calendar and
    rescales prices and volume, and no decision may change.
  * Every entry carries a stop. Inside a bar the stop is checked before the
    target, and a bar that opens beyond the stop fills at the open (worse).
    A position still open when the data ends is closed there and counted.
  * Costs come off every trade. PRIMARY_COST is 0.20% round turn: the
    published taker fee for spot on Binance, Bybit and OKX (0.1% a side),
    checked on 2026-12-04. It is fees only. Kraken Pro and Coinbase charge
    several times that at small size, and futures add funding.
  * A stop tighter than 3x the cost is refused, so no trade starts more
    than a third of an R behind; so is one further than 30% away.
  * Parameters are chosen walk-forward: each calendar year is traded with
    the grid entry that did best on EARLIER years only, and sat out if
    nothing had made money before it. Only those out-of-sample trades count.
  * Many strategies are tested, so the winners are corrected for it
    (Benjamini-Hochberg), on the stricter of Student's t and a bootstrap.
    Each is also compared with its own exposure shifted in time, so being
    long in a rising market earns no credit.

LAYOUT
  stratlab.py          this file: data, indicators (ta), Book, simulate,
                       walk-forward, statistics, tournament
  strategies/*.py      one family per file, registered with @register

    python stratlab.py fetch                 # download history once
    python stratlab.py selftest              # prove the harness itself
    python stratlab.py check ema_cross       # honesty checks + activity, no P&L
    python stratlab.py tournament            # the full walk-forward run
"""

import argparse
import importlib
import json
import math
import os
import pkgutil
import sys
import time

import numpy as np
import pandas as pd

HERE = os.path.dirname(os.path.abspath(__file__))
CACHE = os.path.join(HERE, "lab_cache")
RESULTS = os.path.join(HERE, "lab_results")

BINANCE = "https://api.binance.com/api/v3/klines"
SYMBOL = {"BTCUSD": "BTCUSDT", "ETHUSD": "ETHUSDT", "XAUUSD": "PAXGUSDT"}
ASSETS = tuple(SYMBOL)
BASE = {"1H": ("1h", 3600, "2019-01-01"), "15M": ("15m", 900, "2021-01-01")}
TF_SECONDS = {"15M": 900, "1H": 3600, "4H": 14400, "1D": 86400}

# Round-turn cost as a fraction of notional.
COSTS = {"spot": 0.0020, "futures_taker": 0.0010, "futures_maker": 0.0004}
PRIMARY_COST = COSTS["spot"]
MIN_STOP_COST_MULT = 3.0
MAX_STOP_FRAC = 0.30       # a "stop" further than this from the fill is not a stop
LIVE_WINDOW = 700          # bars the live feed holds per timeframe (Kraken ~720)

# Walk-forward: each of these years is traded out-of-sample with parameters
# chosen on the years before it.
OOS_YEARS = (2022, 2023, 2024, 2025, 2026)
MIN_TRAIN_TRADES = 20
MIN_OOS_TRADES = 20


# =================================================================== DATA ===

def _fetch_klines(symbol, interval, start_ms, end_ms):
    import requests
    out, cursor = [], start_ms
    while cursor < end_ms:
        r = requests.get(BINANCE, params={"symbol": symbol, "interval": interval,
                                          "startTime": cursor, "endTime": end_ms,
                                          "limit": 1000}, timeout=30)
        r.raise_for_status()
        rows = r.json()
        if not rows:
            break
        out.extend(rows)
        cursor = rows[-1][0] + 1
        if len(rows) < 1000:
            break
        time.sleep(0.12)
    return out


def fetch(asset, base, verbose=True):
    """Download one asset's base timeframe from Binance into lab_cache/."""
    interval, secs, start = BASE[base]
    os.makedirs(CACHE, exist_ok=True)
    start_ms = int(pd.Timestamp(start, tz="UTC").timestamp() * 1000)
    end_ms = int(time.time() * 1000)
    rows = _fetch_klines(SYMBOL[asset], interval, start_ms, end_ms)
    df = pd.DataFrame(rows).iloc[:, :6]
    df.columns = ["time", "open", "high", "low", "close", "volume"]
    df["time"] = (df["time"] // 1000).astype("int64")
    for c in ("open", "high", "low", "close", "volume"):
        df[c] = df[c].astype(float)
    df = df.drop_duplicates("time").sort_values("time").reset_index(drop=True)
    # The last row is the candle still forming; it never trades.
    df = df[df["time"] + secs <= int(time.time())].reset_index(drop=True)
    df.to_pickle(os.path.join(CACHE, f"{SYMBOL[asset]}_{base}.pkl"))
    if verbose:
        t0, t1 = (pd.Timestamp(df["time"].iloc[k], unit="s") for k in (0, -1))
        print(f"  {asset} {base}: {len(df):,} bars  {t0:%Y-%m-%d} -> {t1:%Y-%m-%d}")
    return df


def _resample(df, secs):
    """Aggregate base bars into `secs` buckets on epoch boundaries (00:00 UTC
    for 4H and 1D, which is how Binance and Kraken both cut them). The final
    bucket is dropped unless it is complete."""
    base = int(df["time"].iloc[1] - df["time"].iloc[0])
    g = df.groupby(df["time"] // secs * secs, sort=True)
    out = pd.DataFrame({"time": g["time"].first() // secs * secs,
                        "open": g["open"].first(), "high": g["high"].max(),
                        "low": g["low"].min(), "close": g["close"].last(),
                        "volume": g["volume"].sum(), "n": g["close"].size()})
    if out["n"].iloc[-1] < secs // base:
        out = out.iloc[:-1]
    return out.drop(columns="n").reset_index(drop=True)


_FRAMES = {}


def load(asset, tf):
    """Bars for one asset and timeframe as a DataFrame (time = bar open, unix
    seconds, UTC). 4H and 1D are built from the 1H download."""
    key = (asset, tf)
    if key not in _FRAMES:
        base = "15M" if tf == "15M" else "1H"
        path = os.path.join(CACHE, f"{SYMBOL[asset]}_{base}.pkl")
        if not os.path.exists(path):
            raise SystemExit(f"no data for {asset} {base}: run `python stratlab.py fetch`")
        df = pd.read_pickle(path)
        _FRAMES[key] = df if tf == base else _resample(df, TF_SECONDS[tf])
    return _FRAMES[key]


def to_bars(df):
    """DataFrame -> dict of numpy arrays, the shape strategies read."""
    return {"time": df["time"].to_numpy(dtype=np.int64),
            "open": df["open"].to_numpy(dtype=float),
            "high": df["high"].to_numpy(dtype=float),
            "low": df["low"].to_numpy(dtype=float),
            "close": df["close"].to_numpy(dtype=float),
            "volume": df["volume"].to_numpy(dtype=float)}


def bars(asset, tf):
    return to_bars(load(asset, tf))


def cut(b, n):
    """The first n bars, for truncation tests."""
    return {k: v[:n] for k, v in b.items()}


# ============================================================= INDICATORS ===

class ta:
    """Causal indicators: element i depends on bars 0..i only. Warm-up
    elements are NaN, and comparisons with NaN are False, so a strategy that
    forgets its warm-up simply does not trade there."""

    @staticmethod
    def sma(x, n):
        return pd.Series(x).rolling(n).mean().to_numpy(dtype=float, copy=True)

    @staticmethod
    def ema(x, n):
        out = pd.Series(x).ewm(span=n, adjust=False).mean().to_numpy(dtype=float, copy=True)
        out[:n - 1] = np.nan
        return out

    @staticmethod
    def rma(x, n):
        """Wilder's smoothing, as used by ATR, RSI and ADX."""
        out = pd.Series(x).ewm(alpha=1.0 / n, adjust=False).mean().to_numpy(dtype=float, copy=True)
        out[:n - 1] = np.nan
        return out

    @staticmethod
    def stdev(x, n):
        return pd.Series(x).rolling(n).std(ddof=0).to_numpy(dtype=float, copy=True)

    @staticmethod
    def highest(x, n):
        """Highest of the last n values INCLUDING the current bar."""
        return pd.Series(x).rolling(n).max().to_numpy(dtype=float, copy=True)

    @staticmethod
    def lowest(x, n):
        return pd.Series(x).rolling(n).min().to_numpy(dtype=float, copy=True)

    @staticmethod
    def prev_highest(x, n):
        """Highest of the n values BEFORE the current bar: the level a
        breakout has to clear. Using highest() here would compare a bar with
        itself and never fire."""
        return pd.Series(x).rolling(n).max().shift(1).to_numpy(dtype=float, copy=True)

    @staticmethod
    def prev_lowest(x, n):
        return pd.Series(x).rolling(n).min().shift(1).to_numpy(dtype=float, copy=True)

    @staticmethod
    def true_range(h, l, c):
        pc = np.roll(c, 1)
        pc[0] = c[0]
        return np.maximum(h - l, np.maximum(np.abs(h - pc), np.abs(l - pc)))

    @staticmethod
    def atr(h, l, c, n=14):
        return ta.rma(ta.true_range(h, l, c), n)

    @staticmethod
    def rsi(c, n=14):
        d = np.diff(c, prepend=c[0])
        up = ta.rma(np.where(d > 0, d, 0.0), n)
        dn = ta.rma(np.where(d < 0, -d, 0.0), n)
        with np.errstate(divide="ignore", invalid="ignore"):
            rs = up / dn
        out = 100.0 - 100.0 / (1.0 + rs)
        out[dn == 0] = 100.0
        out[np.isnan(up)] = np.nan
        return out

    @staticmethod
    def bbands(c, n=20, k=2.0):
        mid = ta.sma(c, n)
        sd = ta.stdev(c, n)
        return mid, mid + k * sd, mid - k * sd

    @staticmethod
    def zscore(x, n):
        m, sd = ta.sma(x, n), ta.stdev(x, n)
        with np.errstate(divide="ignore", invalid="ignore"):
            z = (x - m) / sd
        z[sd == 0] = np.nan
        return z

    @staticmethod
    def macd(c, fast=12, slow=26, signal=9):
        line = ta.ema(c, fast) - ta.ema(c, slow)
        sig = pd.Series(line).ewm(span=signal, adjust=False, ignore_na=True).mean().to_numpy(dtype=float, copy=True)
        sig[:slow + signal - 2] = np.nan
        return line, sig, line - sig

    @staticmethod
    def adx(h, l, c, n=14):
        up = np.diff(h, prepend=h[0])
        dn = -np.diff(l, prepend=l[0])
        plus = np.where((up > dn) & (up > 0), up, 0.0)
        minus = np.where((dn > up) & (dn > 0), dn, 0.0)
        atr = ta.atr(h, l, c, n)
        with np.errstate(divide="ignore", invalid="ignore"):
            pdi = 100.0 * ta.rma(plus, n) / atr
            mdi = 100.0 * ta.rma(minus, n) / atr
            dx = 100.0 * np.abs(pdi - mdi) / (pdi + mdi)
        dx = np.where(np.isfinite(dx), dx, 0.0)
        adx = ta.rma(dx, n)
        adx[:2 * n] = np.nan
        return adx, pdi, mdi

    @staticmethod
    def supertrend(h, l, c, n=10, mult=3.0):
        """(line, direction): direction +1 when price is above the line."""
        atr = ta.atr(h, l, c, n)
        mid = (h + l) / 2.0
        up, dn = mid + mult * atr, mid - mult * atr
        line = np.full(len(c), np.nan)
        direction = np.zeros(len(c))
        fu = fl = np.nan
        d = 1.0
        for i in range(len(c)):
            if np.isnan(atr[i]):
                continue
            if np.isnan(fu):
                fu, fl = up[i], dn[i]
            else:
                fu = up[i] if (up[i] < fu or c[i - 1] > fu) else fu
                fl = dn[i] if (dn[i] > fl or c[i - 1] < fl) else fl
                if d > 0 and c[i] < fl:
                    d = -1.0
                elif d < 0 and c[i] > fu:
                    d = 1.0
            direction[i] = d
            line[i] = fl if d > 0 else fu
        return line, direction

    @staticmethod
    def rolling_vwap(c, v, n):
        pv = pd.Series(c * v).rolling(n).sum().to_numpy(dtype=float, copy=True)
        vv = pd.Series(v).rolling(n).sum().to_numpy(dtype=float, copy=True)
        with np.errstate(divide="ignore", invalid="ignore"):
            out = pv / vv
        out[vv == 0] = np.nan
        return out

    @staticmethod
    def keltner(h, l, c, n=20, mult=1.5):
        mid = ta.ema(c, n)
        a = ta.atr(h, l, c, n)
        return mid, mid + mult * a, mid - mult * a

    @staticmethod
    def crossed_up(a, b):
        """True at i when a was <= b at i-1 and is > b at i."""
        out = np.zeros(len(a), dtype=bool)
        out[1:] = (a[:-1] <= b[:-1]) & (a[1:] > b[1:])
        return out

    @staticmethod
    def crossed_down(a, b):
        out = np.zeros(len(a), dtype=bool)
        out[1:] = (a[:-1] >= b[:-1]) & (a[1:] < b[1:])
        return out


# =============================================================== STRATEGY ===

class Strategy:
    """One family of rules. Subclass, set the class attributes, implement
    indicators() and on_bar(), and decorate with @register.

    on_bar(i, b, ind, pos) is called once for every CLOSED bar i >= warmup,
    in order. It may read b[...] and ind[...] at indices <= i only. `pos` is
    None when flat, otherwise a copy of the position: side, entry, stop,
    target, bars, entry_time. Return None to do nothing, or a dict:

      flat:          {"enter": +1 | -1, "stop": price,
                      "target": price or None, "max_hold": bars or None}
      in a position: {"exit": True}            close at the next open
                     {"stop": price}           trail; only ever tightens
                     {"exit": True, "enter": -1, "stop": ...}   reverse

    Every order fills at the OPEN of bar i+1.
    """
    name = ""
    description = ""
    tfs = ("4H",)                 # timeframes this family is tested on
    modes = ("LO", "LS")          # long-only, long-short
    grid = [{}]                   # <= 8 parameter sets, the first is the default
    warmup = 50

    def __init__(self, **params):
        self.p = dict(self.grid[0])
        self.p.update(params)

    def indicators(self, b):
        return {}

    def on_bar(self, i, b, ind, pos):
        return None


REGISTRY = {}


def register(cls):
    if not cls.name:
        raise ValueError("strategy needs a name")
    if len(cls.grid) > 8:
        raise ValueError(f"{cls.name}: grid has {len(cls.grid)} entries, the limit is 8")
    REGISTRY[cls.name] = cls
    return cls


BROKEN = {}          # module name -> error, for files that failed to import


def load_strategies(only=None):
    """Import the modules in strategies/ so their @register calls run. A file
    is named after its strategy (strategies/<name>.py). One file that fails
    to import is recorded in BROKEN and skipped, so a single broken family
    cannot take the whole lab down; `only` imports just that one, strictly."""
    pkg_dir = os.path.join(HERE, "strategies")
    if HERE not in sys.path:
        sys.path.insert(0, HERE)
    if only:
        importlib.import_module(f"strategies.{only}")
        return REGISTRY
    for m in pkgutil.iter_modules([pkg_dir]):
        try:
            importlib.import_module(f"strategies.{m.name}")
        except Exception as e:
            BROKEN[m.name] = f"{type(e).__name__}: {e}"
    return REGISTRY


# =================================================================== BOOK ===

class Book:
    """One strategy's position on one asset.

    The same object runs backtests and the live demo accounts. In a backtest
    exec_bar() and decide() are both called with the strategy's own bars. Live,
    exec_bar() is called with 5-minute bars, so stops and targets are checked
    on finer data than the backtest had, and decide() when a strategy bar
    closes. An order decided at a close therefore fills at the next open in
    both.
    """

    def __init__(self, cost=PRIMARY_COST, mode="LS", min_stop_mult=MIN_STOP_COST_MULT):
        self.cost, self.mode, self.min_stop_mult = cost, mode, min_stop_mult
        self.pos = None
        self.pending = None
        self.trades = []
        self.rejected = 0
        self.held = 0          # side held DURING the bar just executed

    # -- execution -----------------------------------------------------------
    def exec_bar(self, t, o, h, l, c):
        p, self.pending = self.pending, None
        if p:
            if p.get("exit") and self.pos:
                self._close(t, o, p.get("reason", "SIGNAL"))
            elif "stop" in p and "enter" not in p and self.pos:
                self._tighten(p["stop"])
            if "enter" in p:
                if self.pos is None:
                    self._open(t, o, p)
                else:
                    self.rejected += 1        # an entry while already in a position
        pos = self.pos
        # What was held through this bar is fixed HERE, after the fills at the
        # open and before the stop is looked at. Recording it after the stop
        # check would leave every stopped-out bar looking flat, and the loss
        # on it would vanish from anything that reads the exposure.
        self.held = 0 if pos is None else pos["side"]
        if pos is None:
            return
        if pos["side"] > 0:
            if o <= pos["stop"]:
                self._close(t, o, "GAP")
            elif l <= pos["stop"]:
                self._close(t, pos["stop"], "SL")
            else:
                pos["worst"] = min(pos["worst"], l)
                if pos["target"] is not None and h >= pos["target"]:
                    self._close(t, pos["target"], "TP")
        else:
            if o >= pos["stop"]:
                self._close(t, o, "GAP")
            elif h >= pos["stop"]:
                self._close(t, pos["stop"], "SL")
            else:
                pos["worst"] = max(pos["worst"], h)
                if pos["target"] is not None and l <= pos["target"]:
                    self._close(t, pos["target"], "TP")

    def _open(self, t, o, p):
        e = p["enter"]
        # Only +1 and -1 are orders. 0, NaN and False used to fall through to
        # "sell", so a signal built from a NaN indicator went short.
        if isinstance(e, (bool, np.bool_)) or not (e == 1 or e == -1):
            self.rejected += 1
            return
        side = int(e)
        if (self.mode == "LO" and side < 0) or (self.mode == "SO" and side > 0):
            return
        stop = p.get("stop")
        if stop is None or not math.isfinite(stop) or not math.isfinite(o) or o <= 0:
            self.rejected += 1
            return
        risk = side * (o - stop)
        # A stop on the wrong side of the fill, closer than a few times the
        # cost, or so far away that it is not a stop at all: refuse it.
        if risk <= 0 or risk < self.min_stop_mult * self.cost * o or risk > MAX_STOP_FRAC * o:
            self.rejected += 1
            return
        target = p.get("target")
        if target is not None and (not math.isfinite(target) or side * (target - o) <= 0):
            self.rejected += 1
            return
        self.pos = {"side": side, "entry": o, "stop": stop, "stop0": stop,
                    "risk0": risk, "target": target, "entry_time": int(t),
                    "bars": 0, "max_hold": p.get("max_hold"), "tag": p.get("tag"),
                    "worst": o}

    def _tighten(self, stop):
        pos = self.pos
        if stop is None or not math.isfinite(stop):
            return
        if (pos["side"] > 0 and stop > pos["stop"]) or (pos["side"] < 0 and stop < pos["stop"]):
            pos["stop"] = stop

    def _close(self, t, px, reason):
        pos, self.pos = self.pos, None
        move = pos["side"] * (px - pos["entry"])
        fee = pos["entry"] * self.cost
        worst = pos.get("worst", pos["entry"])
        worst = min(worst, px) if pos["side"] > 0 else max(worst, px)
        self.trades.append({
            "entry_time": pos["entry_time"], "exit_time": int(t), "side": pos["side"],
            "entry": pos["entry"], "exit": px, "stop0": pos["stop0"],
            "risk0": pos["risk0"], "target": pos["target"], "bars": pos["bars"],
            "reason": reason, "tag": pos["tag"],
            # the deepest the trade was under water, in R, before costs
            "mae_r": pos["side"] * (worst - pos["entry"]) / pos["risk0"],
            "r": (move - fee) / pos["risk0"], "ret": move / pos["entry"] - self.cost})

    # -- decisions -----------------------------------------------------------
    def decide(self, i, strat, b, ind, log=None, at=None):
        pos = self.pos
        if pos is not None:
            pos["bars"] += 1
            if pos["max_hold"] and pos["bars"] >= pos["max_hold"]:
                self.pending = {"exit": True, "reason": "TIME"}
                return
        # The strategy gets a COPY of the position: it can read it, and
        # nothing it writes there reaches the book.
        snap = None if pos is None else dict(pos)
        if log is not None:
            log.append([i if at is None else at, snap, None])
        act = strat.on_bar(i, b, ind, None if snap is None else dict(snap))
        if log is not None:
            log[-1][2] = act
        if act:
            self.pending = act


# Exits that happen inside a bar (or, for a gap, are charged the whole bar):
# the position counts as held on that bar. SIGNAL and TIME exits fill at the
# open, so the bar they fill on is not held.
INTRABAR = ("SL", "TP", "GAP", "END")


def simulate(strat, b, cost=PRIMARY_COST, mode="LS", record=False, live=False, start=0):
    """Run one strategy over one bar set. Returns the trades, the side held
    during each bar (-1, 0, +1) and, with record=True, a log of every call to
    on_bar as [bar, position it was shown, what it returned].

    A position still open on the last bar is closed at the last close with
    reason END and counted. Leaving it out would let a rule that never takes
    a loss report only its winners.

    live=True decides the way the production runner has to: on every bar a
    FRESH instance is handed COPIES of only the LIVE_WINDOW bars ending at
    that bar and recomputes its indicators on them. Nothing from a later bar
    exists in what it is given, and nothing it remembered survives. It is
    slow, and only live_check() uses it.
    """
    n = len(b["close"])
    book = Book(cost, mode)
    expo = np.zeros(n, dtype=np.int8)
    log = [] if record else None
    T, O, H, L, C = b["time"], b["open"], b["high"], b["low"], b["close"]
    warm = strat.warmup
    ind = None if live else strat.indicators(b)
    for i in range(start, n):
        book.exec_bar(T[i], O[i], H[i], L[i], C[i])
        expo[i] = book.held
        if i < warm:
            continue
        if not live:
            book.decide(i, strat, b, ind, log)
            continue
        a = max(0, i + 1 - LIVE_WINDOW)
        w = {k: v[a:i + 1].copy() for k, v in b.items()}
        s = type(strat)(**strat.p)
        try:
            book.decide(i - a, s, w, s.indicators(w), log, at=i)
        except IndexError as e:
            book.pending = None
            if log and log[-1][0] == i:
                log[-1][2] = f"IndexError: {e}"
    if book.pos is not None and n:
        book._close(T[n - 1], C[n - 1], "END")
    return {"trades": book.trades, "expo": expo, "rejected": book.rejected, "log": log}


# ======================================================= HONESTY CHECKS ===
#
# Three questions about a strategy, none of which looks at profit:
#   live_check   would the production runner make the backtest's decisions?
#   invariance   is hindsight written into the code as dates or price levels?
#   lint         does the source reach for anything a rule has no use for?

def _same(a, f, scale=1.0, tol=2e-3):
    """Compare two on_bar results. 'same', 'price' (the same order, with a
    stop or target that differs by more than tol) or 'kind'."""
    if isinstance(a, str) or isinstance(f, str):
        return "kind"
    if not a and not f:
        return "same"
    if not a or not f:
        return "kind"
    if bool(a.get("exit")) != bool(f.get("exit")) or a.get("max_hold") != f.get("max_hold"):
        return "kind"
    ea, ef = a.get("enter"), f.get("enter")
    if (ea is None) != (ef is None) or (ea is not None and not ea == ef):
        return "kind"
    out = "same"
    for k in ("stop", "target"):
        x, y = a.get(k), f.get(k)
        if (x is None) != (y is None):
            return "kind"
        if x is not None and not abs(x * scale - y) <= tol * abs(y):
            out = "price"
    return out


def live_check(cls, b, params=None, mode="LS", cost=PRIMARY_COST, start=0):
    """Would the production runner make the backtest's decisions?

    First the strategy is run the way production runs it (simulate live=True:
    a fresh instance on every bar, given copies of only the latest
    LIVE_WINDOW bars). Then, bar by bar and from the same position, the
    ordinary full-history instance is asked the same question. They must
    agree.

    This one comparison catches a rule that reads a later bar (in on_bar or
    inside an indicator, even when it only matters on a handful of bars,
    because EVERY bar from `start` on is replayed), a rule that keeps state
    between calls, and an indicator that remembers more history than the
    live feed holds. The order matters: the windowed run comes first, so when
    this is the first thing a fresh process does, nothing the strategy could
    have stashed away has seen a later bar yet.

    Up to 1% of the decisions may differ (an average warmed up on 700 bars is
    not bit-identical to one warmed up on 20,000). More than that and the
    backtest is not a description of what would run.
    """
    params = params or {}
    if cls(**params).warmup >= LIVE_WINDOW:
        return {"ok": False, "bars": 0, "active": 0, "kind_diff": 0, "price_diff": 0,
                "problem": f"warmup does not fit in a {LIVE_WINDOW}-bar live window"}
    log = simulate(cls(**params), b, cost, mode, record=True, live=True, start=start)["log"]
    full = cls(**params)
    ind = full.indicators(b)
    kind = price = active = 0
    first = None
    for i, snap, act in log:
        try:
            f = full.on_bar(i, b, ind, None if snap is None else dict(snap))
        except Exception as e:                       # noqa: BLE001
            f = f"{type(e).__name__}: {e}"
        if act or f:
            active += 1
        s = _same(act, f)
        if s == "kind":
            kind += 1
            first = first or (i, act, f)
        elif s == "price":
            price += 1
    allowed = active // 100
    ok = kind <= allowed and price <= max(allowed, active // 20)
    out = {"ok": ok, "bars": len(log), "active": active, "kind_diff": kind, "price_diff": price}
    if not ok:
        where = ""
        if first:
            where = (f"; first at bar {first[0]}: the live window decides "
                     f"{json.dumps(first[1], default=float)}, the full history "
                     f"{json.dumps(first[2], default=float)}")
        out["problem"] = (f"{kind} of {active} decisions are different (and {price} have a "
                          f"different stop or target) when only the latest {LIVE_WINDOW} "
                          f"bars are known{where}")
    return out


def invariance(cls, b, params=None, mode="LS", cost=PRIMARY_COST):
    """Is hindsight written into the code? A rule that says "buy between
    these dates" or "buy under 17,500" reads no future bar, so no replay can
    catch it. But an honest rule about price ACTION makes the same decisions
    when the calendar is moved by whole weeks (same weekday, same hour), when
    every price is multiplied by a constant (stops and targets scaling with
    it), and when volume is. Multiplying by a power of two is exact in
    floating point, so not one decision may change."""
    params = params or {}

    def acts(bb):
        return simulate(cls(**params), bb, cost, mode, record=True)["log"]

    base = acts(b)
    px = {k: b[k] * 4.0 for k in ("open", "high", "low", "close")}
    probes = (("the calendar is moved 156 weeks", {**b, "time": b["time"] + 156 * 7 * 86400}, 1.0),
              ("every price is multiplied by 4", {**b, **px}, 4.0),
              ("volume is multiplied by 8", {**b, "volume": b["volume"] * 8.0}, 1.0))
    problems = []
    for what, bb, scale in probes:
        other = acts(bb)
        diff = abs(len(base) - len(other)) + sum(
            1 for (_, _, x), (_, _, y) in zip(base, other) if _same(x, y, scale, 1e-9) != "same")
        if diff:
            problems.append(f"{diff} decisions change when {what}")
    return problems


ALLOWED_IMPORTS = {"numpy", "pandas", "math", "stratlab"}
ALLOWED_FROM_LAB = {"Strategy", "register", "ta"}
BANNED_TOKENS = ("as_strided", "stride_tricks", ".base", "__array_interface__", "ctypes",
                 "shift(-", "center=True", "bfill", "backfill", "__import__", "importlib",
                 "eval(", "exec(", "globals(", "open(", "_FRAMES", "getattr(", "setattr(",
                 "__class__", "__dict__", "global ")


def lint_source(src):
    """A tripwire, not a wall: Python cannot sandbox a strategy. A rule needs
    numpy, pandas and the lab's own indicators, nothing else, so anything
    that reaches further is stopped and read by a person."""
    import ast
    problems = [f"source uses {tok.strip()!r}" for tok in BANNED_TOKENS if tok in src]
    try:
        tree = ast.parse(src)
    except SyntaxError as e:
        return problems + [f"does not parse: {e}"]
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for a in node.names:
                if a.name.split(".")[0] not in ALLOWED_IMPORTS or a.name == "stratlab":
                    problems.append(f"imports {a.name}")
        elif isinstance(node, ast.ImportFrom):
            mod = (node.module or "").split(".")[0]
            if mod == "stratlab":
                extra = [a.name for a in node.names if a.name not in ALLOWED_FROM_LAB]
                if extra:
                    problems.append(f"imports {', '.join(extra)} from stratlab")
            elif mod not in ALLOWED_IMPORTS:
                problems.append(f"imports from {node.module}")
        elif isinstance(node, (ast.FunctionDef, ast.Lambda)):
            for d in list(node.args.defaults) + [d for d in node.args.kw_defaults if d]:
                if isinstance(d, (ast.List, ast.Dict, ast.Set, ast.Call)):
                    problems.append("a function has a mutable default argument")
        elif isinstance(node, ast.Nonlocal):
            problems.append("uses nonlocal")
    return problems


def lint(cls):
    import inspect
    mod = sys.modules.get(cls.__module__)
    if mod is None or not getattr(mod, "__name__", "").startswith("strategies."):
        return []
    return lint_source(inspect.getsource(mod))


# ============================================================= STATISTICS ===

def _betacf(a, b, x):
    tiny, qab, qap, qam = 1e-300, a + b, a + 1.0, a - 1.0
    c, d = 1.0, 1.0 - qab * x / qap
    d = 1.0 / (d if abs(d) > tiny else tiny)
    h = d
    for m in range(1, 300):
        m2 = 2 * m
        aa = m * (b - m) * x / ((qam + m2) * (a + m2))
        d = 1.0 + aa * d
        d = 1.0 / (d if abs(d) > tiny else tiny)
        c = 1.0 + aa / c
        c = c if abs(c) > tiny else tiny
        h *= d * c
        aa = -(a + m) * (qab + m) * x / ((a + m2) * (qap + m2))
        d = 1.0 + aa * d
        d = 1.0 / (d if abs(d) > tiny else tiny)
        c = 1.0 + aa / c
        c = c if abs(c) > tiny else tiny
        delta = d * c
        h *= delta
        if abs(delta - 1.0) < 1e-12:
            break
    return h


def _betai(a, b, x):
    if x <= 0.0:
        return 0.0
    if x >= 1.0:
        return 1.0
    ln = (math.lgamma(a + b) - math.lgamma(a) - math.lgamma(b)
          + a * math.log(x) + b * math.log(1.0 - x))
    if x < (a + 1.0) / (a + b + 2.0):
        return math.exp(ln) * _betacf(a, b, x) / a
    return 1.0 - math.exp(ln) * _betacf(b, a, 1.0 - x) / b


def t_sf(t, df):
    """P(T > t) for Student's t. Exact, because with 20-60 trades the normal
    approximation makes results look more significant than they are."""
    if df <= 0 or not math.isfinite(t):
        return 0.5
    p = 0.5 * _betai(df / 2.0, 0.5, df / (df + t * t))
    return p if t > 0 else 1.0 - p


def boot_p(r, n_boot=20000, seed=20261204):
    """One-sided p-value that the mean of r is above zero, by studentised
    bootstrap: resample the trades (centred on zero) and ask how often the
    resampled t is at least the real one.

    Student's t assumes the trades are roughly bell-shaped. A strategy that
    wins small and often and loses big and rarely is not: its t looks far
    more convincing than it is, and this test says so. For the opposite
    shape (trend following: many small losses, a few large wins) Student's t
    is the stricter of the two. The tournament uses whichever p is LARGER.
    """
    r = np.asarray(r, dtype=float)
    n = len(r)
    if n < 2:
        return 1.0
    sd = float(r.std(ddof=1))
    if sd <= 0:
        return 0.5
    t_obs = float(r.mean() / (sd / math.sqrt(n)))
    c = r - r.mean()
    rng = np.random.default_rng(seed)
    hits, done, root = 0, 0, math.sqrt(n)
    chunk = max(1, min(n_boot, 4_000_000 // n))
    while done < n_boot:
        k = min(chunk, n_boot - done)
        s = c[rng.integers(0, n, size=(k, n))]
        d = s.std(axis=1, ddof=1)
        with np.errstate(divide="ignore", invalid="ignore"):
            tb = s.mean(axis=1) / (d / root)
        tb[~np.isfinite(tb)] = np.inf           # a degenerate resample counts against
        hits += int(np.sum(tb >= t_obs))
        done += k
    return (hits + 1) / (n_boot + 1)


def summarize(trades):
    """Per-trade statistics on net R."""
    n = len(trades)
    if n == 0:
        return {"n": 0}
    r = np.array([t["r"] for t in trades], dtype=float)
    ret = np.array([t["ret"] for t in trades], dtype=float)
    sd = float(r.std(ddof=1)) if n > 1 else 0.0
    tstat = float(r.mean() / (sd / math.sqrt(n))) if sd > 0 else 0.0
    wins, losses = r[r > 0], r[r <= 0]
    cum = np.cumsum(r)
    dd = float(np.max(np.maximum.accumulate(np.concatenate([[0.0], cum]))
                      - np.concatenate([[0.0], cum])))
    sd0 = float(r.std())
    return {"n": n, "exp_r": float(r.mean()), "t": tstat,
            "p": float(t_sf(tstat, n - 1)) if n > 1 else 0.5,
            "win": float(100.0 * len(wins) / n),
            "skew": float(np.mean((r - r.mean()) ** 3) / sd0 ** 3) if sd0 > 0 else 0.0,
            "pf": float(wins.sum() / -losses.sum()) if losses.sum() < 0 else float("inf"),
            "total_r": float(r.sum()), "max_dd_r": dd,
            "worst_open_r": float(min(t.get("mae_r", 0.0) for t in trades)),
            "avg_ret_pct": float(100.0 * ret.mean()),
            "avg_stop_pct": float(100.0 * np.mean([t["risk0"] / t["entry"] for t in trades])),
            "avg_bars": float(np.mean([t["bars"] for t in trades]))}


def equity(trades, start=1000.0, risk_pct=1.0, leverage=1.0):
    """Dollar account: risk risk_pct of the balance per trade, notional
    capped at leverage x balance, as the live demo accounts size orders.

    The drawdown is marked to market: it includes how far each trade was
    under water while it was open, not only where it closed."""
    bal, peak, dd = start, start, 0.0
    for t in sorted(trades, key=lambda x: x["entry_time"]):
        units = bal * risk_pct / 100.0 / t["risk0"]
        units = min(units, bal * leverage / t["entry"])
        trough = bal + t.get("mae_r", 0.0) * units * t["risk0"]
        dd = max(dd, (peak - trough) / peak)
        bal += t["r"] * units * t["risk0"]
        peak = max(peak, bal)
        dd = max(dd, (peak - bal) / peak)
    return {"end": bal, "return_pct": 100.0 * (bal - start) / start, "max_dd_pct": 100.0 * dd}


def shift_test(expo, close):
    """Is the timing better than the same exposure at other times?

    Slides the whole exposure series around the bar returns, every possible
    circular shift (done exactly with one FFT), and asks how often a shifted
    copy earns at least as much. A strategy that is simply long while the
    market rises scores about 0.5 here, because its shifted copies are long
    just as often. Returns the one-sided p-value.

    Its limits: it is before costs, it treats a whole bar as held when a
    stop is hit inside it, and it gives some credit for sitting in the right
    YEAR as well as the right bar. It separates "made money" from "made
    money by timing"; it is not a second proof of profit.
    """
    e = np.asarray(expo, dtype=float)
    r = np.diff(np.log(close), prepend=np.log(close[0]))
    n = len(e)
    if n < 100 or not e.any():
        return 1.0
    actual = float(np.dot(e, r))
    corr = np.fft.irfft(np.fft.rfft(r) * np.conj(np.fft.rfft(e)), n)
    return float((np.sum(corr >= actual - 1e-12)) / n)


def benjamini_hochberg(pvals, q=0.10):
    p = np.asarray(pvals, dtype=float)
    n = len(p)
    keep = np.zeros(n, dtype=bool)
    if n == 0:
        return keep
    order = np.argsort(p)
    ok = p[order] <= q * (np.arange(1, n + 1) / n)
    if ok.any():
        keep[order[:np.max(np.flatnonzero(ok)) + 1]] = True
    return keep


# =========================================================== WALK-FORWARD ===

def _year_start(y):
    return int(pd.Timestamp(year=y, month=1, day=1, tz="UTC").timestamp())


def min_train(tf):
    """Daily bars make few trades; asking for 20 there turns the choice of
    parameters into "whichever trades most"."""
    return 10 if tf == "1D" else MIN_TRAIN_TRADES


def _no_overlap(trades, T):
    """One account holds one position. When the parameters change on
    1 January, a trade opened under last year's may still be running; the new
    year's entries wait until it has closed."""
    out, free = [], -1
    for t in sorted(trades, key=lambda x: x["entry_time"]):
        i = int(np.searchsorted(T, t["entry_time"]))
        if i < free:
            continue
        out.append(t)
        j = int(np.searchsorted(T, t["exit_time"]))
        free = j + 1 if t["reason"] in INTRABAR else j
    return out


def trade_expo(trades, T):
    """The side held on each bar, rebuilt from the trades themselves, so the
    exposure that is judged is exactly the exposure of the trades that are."""
    e = np.zeros(len(T), dtype=np.int8)
    for t in trades:
        i = int(np.searchsorted(T, t["entry_time"]))
        j = int(np.searchsorted(T, t["exit_time"]))
        e[i:(j + 1 if t["reason"] in INTRABAR else j)] = t["side"]
    return e


def walk_forward(cls, b, cost=PRIMARY_COST, mode="LS", years=OOS_YEARS, tf=None):
    """Trade each year with the grid entry that did best BEFORE that year.

    Every grid entry is simulated once over the whole history, which is safe
    because each simulation is causal. For a given year the entry is chosen
    by the t-statistic of the trades that had already CLOSED before 1 January,
    and only its trades OPENED during that year are kept. Nothing from a year
    is ever used to choose that year's parameters.

    What happens in a year, recorded in `chosen`:
      chosen    the best entry had a positive record: it is traded.
      sat out   every entry with enough history had LOST money before this
                year. Nobody would start trading that, so the year is flat.
      default   no entry had enough trades yet to judge. The family's first
                (default) parameters are traded: still out-of-sample, but a
                fixed choice, not a walk-forward one.
    """
    runs = [simulate(cls(**p), b, cost, mode) for p in cls.grid]
    T = b["time"]
    need = min_train(tf)
    kept, chosen = [], []
    for y in years:
        a, z = _year_start(y), _year_start(y + 1)
        if not ((T >= a) & (T < z)).any():
            continue
        best, best_t = None, -math.inf
        for k, run in enumerate(runs):
            train = [t for t in run["trades"] if t["exit_time"] < a]
            if len(train) < need:
                continue
            s = summarize(train)
            if s["t"] > best_t:
                best, best_t = k, s["t"]
        if best is None:
            k, how = 0, "default"
        elif best_t <= 0:
            k, how = None, "sat out"
        else:
            k, how = best, "chosen"
        chosen.append({"year": y, "how": how, "params": None if k is None else cls.grid[k],
                       "train_t": None if best is None else round(best_t, 2)})
        if k is not None:
            kept.extend(t for t in runs[k]["trades"] if a <= t["entry_time"] < z)
    kept = _no_overlap(kept, T)
    span = (T >= _year_start(years[0]))
    return {"trades": kept, "expo": trade_expo(kept, T)[span], "close": b["close"][span],
            "time": T[span], "chosen": chosen}


def evaluate(name, asset, tf, mode, cost=PRIMARY_COST):
    """One row of the tournament."""
    cls = REGISTRY[name]
    b = bars(asset, tf)
    wf = walk_forward(cls, b, cost, mode, tf=tf)
    tr = wf["trades"]
    s = summarize(tr)
    row = {"strategy": name, "asset": asset, "tf": tf, "mode": mode, "cost": cost,
           "chosen": wf["chosen"], **s}
    row["years_default"] = [c["year"] for c in wf["chosen"] if c["how"] == "default"]
    row["years_sat_out"] = [c["year"] for c in wf["chosen"] if c["how"] == "sat out"]
    if s["n"]:
        row["p_t"] = s["p"]
        row["p_boot"] = boot_p([t["r"] for t in tr])
        row["p"] = max(row["p_t"], row["p_boot"])
        by_year = {}
        for t in tr:
            y = pd.Timestamp(t["entry_time"], unit="s").year
            by_year[y] = by_year.get(y, 0.0) + t["r"]
        row["by_year_r"] = {int(k): round(v, 2) for k, v in sorted(by_year.items())}
        row["years_up"] = sum(1 for v in by_year.values() if v > 0)
        row["years"] = len(by_year)
        row["open_at_end"] = sum(1 for t in tr if t["reason"] == "END")
        row["shift_p"] = shift_test(wf["expo"], wf["close"])
        row["exposure_pct"] = float(100.0 * np.mean(wf["expo"] != 0))
        row.update({f"usd_{k}": v for k, v in equity(tr).items()})
    c = wf["close"]
    if len(c):
        row["buy_hold_pct"] = float(100.0 * (c[-1] / c[0] - 1.0))
    return row


def _eval_task(task):
    load_strategies()
    try:
        return evaluate(*task)
    except Exception as e:                      # one broken family must not end the run
        return {"strategy": task[0], "asset": task[1], "tf": task[2], "mode": task[3],
                "cost": task[4], "error": f"{type(e).__name__}: {e}", "n": 0}


def verify(name, asset, tf, mode, cost, params):
    """The three honesty checks on exactly what a tournament row scored: its
    asset, timeframe, mode and parameters, over every out-of-sample bar."""
    cls = REGISTRY[name]
    b = bars(asset, tf)
    start = int(np.searchsorted(b["time"], _year_start(OOS_YEARS[0])))
    lc = live_check(cls, b, params, mode, cost, start=start)      # first: see live_check
    problems = ([] if lc["ok"] else [lc["problem"]]) + lint(cls) + invariance(cls, b, params, mode, cost)
    return {"problems": problems, "bars": lc["bars"], "decisions": lc["active"],
            "kind_diff": lc["kind_diff"], "price_diff": lc["price_diff"]}


def _verify_task(task):
    name, asset, tf, mode, cost, pj = task
    try:
        load_strategies(only=name)              # this process imports this one family only
        return verify(name, asset, tf, mode, cost, json.loads(pj))
    except Exception as e:                      # noqa: BLE001
        return {"problems": [f"check crashed: {type(e).__name__}: {e}"], "bars": 0,
                "decisions": 0, "kind_diff": 0, "price_diff": 0}


VERIFY_MIN_T = 1.0            # rows at least this good are checked bar by bar
HIGH_WIN_PCT, HIGH_WIN_TRADES = 65.0, 100


def trades_needed(row):
    """A strategy that wins most of its trades can look perfect for a long
    time before the rare large loss arrives, so it has to show more trades."""
    return HIGH_WIN_TRADES if row.get("win", 0.0) > HIGH_WIN_PCT else MIN_OOS_TRADES


def tournament(cost=PRIMARY_COST, names=None, workers=6, q=0.10, check=True, verbose=True):
    """Every family on every asset, timeframe and mode it declares.

    The verdicts:
      PASS     made money out-of-sample after costs, by a margin that survives
               correction for the number of things tried, AND timed the market
               better than the same exposure at other times (also corrected).
      BETA     the first half only: the profit is real on this evidence, but
               no more than being in the market at all would explain.
      FAIL     not shown to make money.
      UNSAFE   failed a honesty check: the backtest does not describe what
               would actually run. Its numbers mean nothing.
      TOO FEW  not enough out-of-sample trades to judge.
    """
    load_strategies()
    tasks = [(n, a, tf, m, cost)
             for n, cls in sorted(REGISTRY.items()) if not names or n in names
             for tf in cls.tfs for a in getattr(cls, "assets", ASSETS) for m in cls.modes]
    if verbose:
        print(f"{len(tasks)} walk-forward runs at {100 * cost:.2f}% round-turn cost", flush=True)
    import multiprocessing as mp
    ctx = mp.get_context("spawn")
    if workers > 1:
        with ctx.Pool(workers) as pool:
            rows = pool.map(_eval_task, tasks, chunksize=1)
    else:
        rows = [_eval_task(t) for t in tasks]

    cands = [r for r in rows if r.get("n", 0) >= trades_needed(r)
             and r.get("exp_r", 0.0) > 0 and r.get("t", 0.0) >= VERIFY_MIN_T]
    if check and cands:
        key = lambda r: (r["strategy"], r["asset"], r["tf"], r["mode"])
        vt = sorted({key(r) + (cost, json.dumps(c["params"], sort_keys=True))
                     for r in cands for c in r["chosen"] if c["params"] is not None})
        if verbose:
            print(f"checking {len(cands)} candidate rows bar by bar ({len(vt)} replays)", flush=True)
        # One fresh process per replay: nothing a strategy module might have
        # kept from an earlier run exists in it.
        with ctx.Pool(max(1, workers), maxtasksperchild=1) as pool:
            res = pool.map(_verify_task, vt, chunksize=1)
        found = {}
        for task, out in zip(vt, res):
            found.setdefault(task[:4], []).append(out)
        for r in cands:
            outs = found.get(key(r), [])
            probs = [p for o in outs for p in o["problems"]]
            r["checked"] = {"replays": len(outs), "bars": sum(o["bars"] for o in outs),
                            "decisions": sum(o["decisions"] for o in outs),
                            "kind_diff": sum(o["kind_diff"] for o in outs),
                            "price_diff": sum(o["price_diff"] for o in outs)}
            if probs or not outs:
                r["unsafe"] = probs[:3] or ["not checked"]

    judged = [r for r in rows if r.get("n", 0) >= trades_needed(r)]
    for r in judged:
        r["verdict"] = "FAIL"
    # An unsafe row keeps its place in the count with p = 1: dropping it
    # would make the correction for multiple testing a little easier.
    keep = benjamini_hochberg([1.0 if r.get("unsafe") else r["p"] for r in judged], q)
    net = [r for r, k in zip(judged, keep) if k and r["exp_r"] > 0 and not r.get("unsafe")]
    for r, k in zip(net, benjamini_hochberg([r.get("shift_p", 1.0) for r in net], q)):
        r["verdict"] = "PASS" if k else "BETA"
    for r in rows:
        if r.get("unsafe"):
            r["verdict"] = "UNSAFE"
        r.setdefault("verdict", "ERROR" if r.get("error") else "TOO FEW")
    return rows


def print_table(rows, top=45):
    ok = sorted([r for r in rows if r["verdict"] in ("PASS", "BETA", "FAIL", "UNSAFE")],
                key=lambda r: -r["t"])
    print(f"\n{'strategy':<17}{'asset':<7}{'tf':<4}{'md':<3}{'n':>5}{'win':>5}{'expR':>8}{'t':>6}"
          f"{'p':>8}{'shift':>7}{'yrs+':>6}{'$1k->':>8}{'maxDD':>7}  verdict")
    for r in ok[:top]:
        print(f"{r['strategy']:<17}{r['asset']:<7}{r['tf']:<4}{r['mode']:<3}{r['n']:>5}"
              f"{r['win']:>4.0f}%{r['exp_r']:>+8.3f}{r['t']:>+6.2f}{r['p']:>8.4f}"
              f"{r.get('shift_p', 1):>7.3f}{r.get('years_up', 0):>3}/{r.get('years', 0):<2}"
              f"{r.get('usd_end', 0):>8,.0f}{r.get('usd_max_dd_pct', 0):>6.1f}%  {r['verdict']}"
              + (f"  ({r['unsafe'][0][:70]})" if r.get("unsafe") else ""))
    counts = {}
    for r in rows:
        counts[r["verdict"]] = counts.get(r["verdict"], 0) + 1
    print(f"\n{len(rows)} runs: " + ", ".join(f"{k} {v}" for k, v in sorted(counts.items())))
    for r in rows:
        if r.get("error"):
            print(f"  ERROR {r['strategy']} {r['asset']} {r['tf']} {r['mode']}: {r['error']}")
    for name, err in sorted(BROKEN.items()):
        print(f"  NOT LOADED strategies/{name}.py: {err}")


# =============================================================== SELFTEST ===

def _synthetic(n=6000, seed=3, drift=0.0):
    rng = np.random.default_rng(seed)
    c = 100.0 * np.exp(np.cumsum(rng.normal(drift, 0.01, n)))
    o = np.concatenate([[c[0]], c[:-1]])
    h = np.maximum(o, c) * (1 + np.abs(rng.normal(0, 0.003, n)))
    l = np.minimum(o, c) * (1 - np.abs(rng.normal(0, 0.003, n)))
    return {"time": 1_600_000_000 + 3600 * np.arange(n, dtype=np.int64),
            "open": o, "high": h, "low": l, "close": c,
            "volume": np.abs(rng.normal(1000, 300, n))}


def selftest():
    ok = []

    def check(name, cond):
        ok.append(bool(cond))
        print(f"  {'PASS' if cond else 'FAIL'}  {name}")

    # 1. fills: next open, stop before target, gaps fill at the open
    bk = Book(cost=0.001, mode="LS")
    bk.pending = {"enter": 1, "stop": 95.0, "target": 110.0}
    bk.exec_bar(0, 100.0, 101.0, 99.0, 100.5)
    check("an order fills at the next bar's open", bk.pos and bk.pos["entry"] == 100.0)
    bk.exec_bar(1, 100.0, 111.0, 94.0, 100.0)
    t = bk.trades[-1]
    check("a bar touching stop and target counts as the stop", t["reason"] == "SL" and t["exit"] == 95.0)
    check("R is net of the round-turn cost", abs(t["r"] - ((95 - 100) - 100 * 0.001) / 5.0) < 1e-12)
    check("the bar a stop is hit on still counts as held", bk.held == 1 and bk.pos is None)
    check("a trade records how far under water it went", abs(t["mae_r"] + 1.0) < 1e-12)
    bk.pending = {"enter": 1, "stop": 95.0, "target": None}
    bk.exec_bar(2, 100.0, 100.5, 99.5, 100.0)
    bk.exec_bar(3, 90.0, 91.0, 89.0, 90.0)
    check("a gap through the stop fills at the open, not the stop",
          bk.trades[-1]["reason"] == "GAP" and bk.trades[-1]["exit"] == 90.0)
    bk.pending = {"enter": -1, "stop": 105.0, "target": 90.0}
    bk.exec_bar(4, 100.0, 100.2, 89.0, 90.0)
    check("a short's target fills at the target", bk.trades[-1]["reason"] == "TP" and bk.trades[-1]["exit"] == 90.0)
    n0 = len(bk.trades)
    bk.pending = {"enter": 1, "stop": 99.95, "target": None}
    bk.exec_bar(5, 100.0, 100.1, 99.9, 100.0)
    check("a stop tighter than 3x the cost is refused", bk.pos is None and len(bk.trades) == n0 and bk.rejected == 1)
    bk.pending = {"enter": 1, "stop": 60.0}
    bk.exec_bar(6, 100.0, 100.1, 99.9, 100.0)
    check("a stop further than 30% away is refused", bk.pos is None and bk.rejected == 2)
    bad = 0
    for e in (0, float("nan"), False, True, -0.0, 2, np.float64("nan")):
        x = Book(cost=0.001)
        x.pending = {"enter": e, "stop": 105.0}
        x.exec_bar(0, 100.0, 101.0, 99.0, 100.0)
        bad += x.pos is not None or x.rejected != 1
    check("only +1 and -1 are orders: 0, NaN and False open nothing", bad == 0)
    lo = Book(cost=0.001, mode="LO")
    lo.pending = {"enter": -1, "stop": 105.0}
    lo.exec_bar(0, 100.0, 101.0, 99.0, 100.0)
    check("long-only mode ignores a sell", lo.pos is None)
    bk2 = Book(cost=0.001)
    bk2.pending = {"enter": 1, "stop": 90.0}
    bk2.exec_bar(0, 100.0, 101, 99, 100)
    bk2.pending = {"stop": 85.0}
    bk2.exec_bar(1, 100.0, 101, 99, 100)
    check("a trailing stop can only tighten", bk2.pos["stop"] == 90.0)

    # 2. the honesty checks catch each kind of cheat and pass an honest rule
    class Cheat(Strategy):
        name, warmup = "_cheat", 5

        def on_bar(self, i, b, ind, pos):
            c = b["close"]
            if pos is None and i + 1 < len(c) and c[i + 1] > c[i]:
                return {"enter": 1, "stop": c[i] * 0.95, "max_hold": 1}

    class Honest(Strategy):
        name, warmup = "_honest", 30

        def indicators(self, b):
            return {"ma": ta.sma(b["close"], 20)}

        def on_bar(self, i, b, ind, pos):
            if pos is None and b["close"][i] > ind["ma"][i]:
                return {"enter": 1, "stop": b["close"][i] * 0.95, "max_hold": 10}

    class Centered(Strategy):
        name, warmup = "_centered", 30

        def indicators(self, b):
            return {"ma": pd.Series(b["close"]).rolling(21, center=True).mean().to_numpy(dtype=float, copy=True)}

        def on_bar(self, i, b, ind, pos):
            if pos is None and b["close"][i] < ind["ma"][i]:
                return {"enter": 1, "stop": b["close"][i] * 0.95, "max_hold": 5}

    class Stateful(Strategy):
        name, warmup = "_stateful", 30

        def on_bar(self, i, b, ind, pos):
            self.count = getattr(self, "count", 0) + 1
            if pos is None and self.count % 7 == 0:
                return {"enter": 1, "stop": b["close"][i] * 0.95, "max_hold": 3}

    class WholeSeries(Strategy):
        name, warmup = "_whole", 30

        def indicators(self, b):
            return {"z": (b["close"] - b["close"].mean()) / b["close"].std()}

        def on_bar(self, i, b, ind, pos):
            if pos is None and ind["z"][i] < -1:
                return {"enter": 1, "stop": b["close"][i] * 0.95, "max_hold": 5}

    class AllTimeHigh(Strategy):
        name, warmup = "_ath", 30

        def indicators(self, b):
            return {"ath": np.maximum.accumulate(b["close"])}

        def on_bar(self, i, b, ind, pos):
            if pos is None and b["close"][i] >= ind["ath"][i]:
                return {"enter": 1, "stop": b["close"][i] * 0.95, "max_hold": 5}

    class SparsePeek(Strategy):
        """Plain pandas, and it only matters on a handful of bars: the kind
        of look-ahead a spot check misses."""
        name, warmup = "_sparse", 30

        def indicators(self, b):
            c = pd.Series(b["close"])
            return {"up": (c.shift(-1) > c * 1.03).to_numpy()}

        def on_bar(self, i, b, ind, pos):
            if pos is None and ind["up"][i]:
                return {"enter": 1, "stop": b["close"][i] * 0.95, "max_hold": 1}

    class ExitPeek(Strategy):
        """An honest entry; the EXIT knows the next bar."""
        name, warmup = "_exitpeek", 30

        def indicators(self, b):
            c = pd.Series(b["close"])
            return {"ma": ta.sma(b["close"], 20), "drop": (c.shift(-1) < c * 0.99).to_numpy()}

        def on_bar(self, i, b, ind, pos):
            if pos is None:
                if b["close"][i] > ind["ma"][i]:
                    return {"enter": 1, "stop": b["close"][i] * 0.9}
            elif ind["drop"][i]:
                return {"exit": True}

    class Tamper(Strategy):
        """Tries to delete its own stop by writing to the position."""
        name, warmup = "_tamper", 30

        def on_bar(self, i, b, ind, pos):
            if pos is None:
                return {"enter": 1, "stop": b["close"][i] * 0.99}
            pos["stop"] = 0.0

    class Calendar(Strategy):
        name, warmup = "_calendar", 30

        def on_bar(self, i, b, ind, pos):
            if pos is None and 1_603_600_000 < b["time"][i] < 1_610_800_000:
                return {"enter": 1, "stop": b["close"][i] * 0.95, "max_hold": 5}

    class PriceLevel(Strategy):
        name, warmup = "_level", 30

        def on_bar(self, i, b, ind, pos):
            if pos is None and 95.0 < b["close"][i] < 105.0:
                return {"enter": 1, "stop": b["close"][i] * 0.95, "max_hold": 5}

    syn = _synthetic()
    fails = lambda cls, b=syn: not live_check(cls, b)["ok"]
    check("live_check flags a rule that reads the next bar", fails(Cheat))
    check("live_check flags a look-ahead that only matters on a few bars", fails(SparsePeek))
    check("live_check flags an exit that knows the next bar", fails(ExitPeek))
    check("live_check flags a rule that keeps state between bars", fails(Stateful))
    check("live_check flags an indicator scaled by the whole series", fails(WholeSeries))
    check("live_check flags an indicator centred on the future", fails(Centered))
    # An old spike the live window no longer contains: on the full history
    # price never regains the all-time high, in the window it keeps making one.
    old_high = _synthetic(3000, seed=11, drift=0.0004)
    for k in ("open", "high", "low", "close"):
        old_high[k][:300] *= 10.0
    check("live_check flags an indicator that remembers all history", fails(AllTimeHigh, old_high))
    honest = live_check(Honest, syn)
    check("live_check passes an honest rule, with not one decision different",
          honest["ok"] and honest["kind_diff"] == 0 and honest["active"] > 100)
    cheat = summarize(simulate(Cheat(), syn, cost=0.0)["trades"])
    check("(the cheat would have looked brilliant: so the check matters)", cheat["exp_r"] > 0 and cheat["t"] > 5)
    check("a strategy cannot change its own position",
          any(t["reason"] == "SL" for t in simulate(Tamper(), syn)["trades"]))
    check("invariance flags a rule written around dates", bool(invariance(Calendar, syn)))
    check("invariance flags a rule written around a price level", bool(invariance(PriceLevel, syn)))
    check("invariance passes an honest rule", not invariance(Honest, syn))
    clean = "import numpy as np\nfrom stratlab import Strategy, register, ta\nx = np.zeros(3)\n"
    check("lint passes a plain strategy file", not lint_source(clean))
    check("lint stops a file that reaches outside the lab",
          all(lint_source(clean + extra) for extra in (
              "import os\n", "from numpy.lib.stride_tricks import as_strided\n", "y = x.base\n",
              "from stratlab import bars\n", "def f(a, m={}):\n    return a\n",
              "z = pd.Series(x).shift(-1)\n")))

    # 2b. indicators against plain definitions
    x = syn["close"]
    e, k = [x[0]], 2.0 / 11
    for v in x[1:]:
        e.append(e[-1] + k * (v - e[-1]))
    check("ema matches its recursive definition", np.allclose(ta.ema(x, 10)[9:], np.array(e)[9:]))
    check("sma and stdev match numpy", abs(ta.sma(x, 20)[500] - x[481:501].mean()) < 1e-9
          and abs(ta.stdev(x, 20)[500] - x[481:501].std()) < 1e-9)
    check("prev_highest excludes the current bar, highest includes it",
          ta.prev_highest(x, 5)[100] == x[95:100].max() and ta.highest(x, 5)[100] == x[96:101].max())
    tr = ta.true_range(syn["high"], syn["low"], x)
    check("true range uses the previous close",
          abs(tr[50] - max(syn["high"][50] - syn["low"][50], abs(syn["high"][50] - x[49]),
                           abs(syn["low"][50] - x[49]))) < 1e-12)
    rs = ta.rsi(x, 14)
    check("rsi stays within 0..100", np.nanmin(rs) >= 0 and np.nanmax(rs) <= 100 and np.isnan(rs[5]))
    adx, pdi, mdi = ta.adx(syn["high"], syn["low"], x, 14)
    check("adx stays within 0..100", np.nanmin(adx) >= 0 and np.nanmax(adx) <= 100)
    line, d = ta.supertrend(syn["high"], syn["low"], x, 10, 3.0)
    ok_side = all((x[i] >= line[i]) == (d[i] > 0) for i in range(200, 2000) if not np.isnan(line[i]))
    check("supertrend's line is below price in an uptrend and above in a downtrend", ok_side)
    cu = ta.crossed_up(ta.ema(x, 5), ta.ema(x, 20))
    j = int(np.flatnonzero(cu)[3])
    check("crossed_up marks the bar where the cross completes",
          ta.ema(x, 5)[j] > ta.ema(x, 20)[j] and ta.ema(x, 5)[j - 1] <= ta.ema(x, 20)[j - 1])
    for fn, args in (("ema", (x, 10)), ("rma", (x, 10)), ("rsi", (x, 14)), ("zscore", (x, 20)),
                     ("rolling_vwap", (x, syn["volume"], 20)), ("sma", (x, 10))):
        out = getattr(ta, fn)(*args)
        out[0] = out[0]                           # raises if pandas handed back a read-only view
    check("indicator outputs are writable arrays", True)

    # 3. shift test: no credit for drift, credit for real timing, and none
    #    for merely having a stop
    up = _synthetic(8000, seed=5, drift=0.0006)
    always = np.ones(len(up["close"]))
    check("always-long in a rising market gets no timing credit", shift_test(always, up["close"]) > 0.4)
    r = np.diff(np.log(up["close"]), prepend=np.log(up["close"][0]))
    oracle = (r > 0).astype(float)
    check("perfect timing is recognised", shift_test(oracle, up["close"]) < 0.01)
    rng = np.random.default_rng(1)
    ps = [shift_test((rng.random(4000) > 0.5).astype(float), _synthetic(4000, seed=s)["close"])
          for s in range(40)]
    check("random exposure gives unremarkable p-values", 0.3 < float(np.mean(ps)) < 0.7)

    class Dice(Strategy):
        """Random entries with a tight stop and a far target, on a market with
        no drift: no timing whatsoever. Before the exposure fix this scored
        shift_p <= 0.10 in every single run."""
        name, warmup = "_dice", 30

        def on_bar(self, i, b, ind, pos):
            if pos is None and (int(b["time"][i]) // 3600 * 2654435761 >> 5) % 23 == 0:
                c = b["close"][i]
                return {"enter": 1, "stop": c * 0.993, "target": c * 1.03}

    hits, runs = 0, 40
    for s in range(runs):
        w = _synthetic(4000, seed=100 + s)
        run = simulate(Dice(), w, PRIMARY_COST, "LS")
        hits += shift_test(run["expo"], w["close"]) <= 0.10
    check(f"random entries with a stop get timing credit by chance only ({hits}/{runs} at 10%)",
          hits <= 0.25 * runs)
    one = simulate(Dice(), syn, PRIMARY_COST, "LS")
    check("exposure rebuilt from the trades equals the exposure recorded bar by bar",
          np.array_equal(trade_expo(one["trades"], syn["time"]), one["expo"]))

    # 4. statistics
    check("t_sf matches known values", abs(t_sf(2.086, 20) - 0.025) < 5e-4 and abs(t_sf(0, 9) - 0.5) < 1e-9)
    bh = benjamini_hochberg([0.001, 0.2, 0.03, 0.9], q=0.10)
    check("Benjamini-Hochberg keeps only what survives", list(bh) == [True, False, True, False])
    bell = np.random.default_rng(4).normal(0.25, 1.0, 80)
    sb = float(bell.mean() / (bell.std(ddof=1) / math.sqrt(80)))
    check("bootstrap p agrees with Student's t on bell-shaped trades",
          abs(boot_p(bell) - t_sf(sb, 79)) < 0.02)
    # 59 small wins and one large loss: Student's t calls that p = 0.0005.
    # The one loss is all the sample knows about the bad tail.
    often = np.array([0.12] * 59 + [-1.5])
    so = float(often.mean() / (often.std(ddof=1) / math.sqrt(60)))
    check("bootstrap p refuses to trust many small wins and one large loss",
          t_sf(so, 59) < 0.001 and boot_p(often) > 0.2)

    # 5. walk-forward never chooses with data from the year it trades
    class Two(Strategy):
        name, warmup = "_two", 30
        grid = [{"n": 10}, {"n": 40}]

        def indicators(self, b):
            return {"ma": ta.sma(b["close"], self.p["n"])}

        def on_bar(self, i, b, ind, pos):
            c = b["close"][i]
            if pos is None and c > ind["ma"][i]:
                return {"enter": 1, "stop": c * 0.9, "max_hold": 24}

    def seven_years(drift):
        s = _synthetic(24 * 365 * 7, seed=9, drift=drift)
        s["time"] = _year_start(2019) + 3600 * np.arange(len(s["close"]), dtype=np.int64)
        return s

    long_syn = seven_years(0.0003)
    wf = walk_forward(Two, long_syn, cost=0.001)
    in_year = bool(wf["trades"]) and all(_year_start(2022) <= t["entry_time"] for t in wf["trades"])
    a = walk_forward(Two, long_syn, cost=0.001, years=(2022,))
    cutb = cut(long_syn, int(np.searchsorted(long_syn["time"], _year_start(2023))))
    c2 = walk_forward(Two, cutb, cost=0.001, years=(2022,))
    check("out-of-sample trades all start inside the out-of-sample years", in_year)
    check("a year's parameters do not change when later years are removed", a["chosen"] == c2["chosen"])
    starts = sorted((t["entry_time"], t["exit_time"]) for t in wf["trades"])
    check("out-of-sample trades never overlap",
          all(starts[k][1] <= starts[k + 1][0] for k in range(len(starts) - 1)))
    falling = walk_forward(Two, seven_years(-0.0003), cost=0.001)
    check("a year is sat out when everything had lost money before it",
          not falling["trades"] and all(c["how"] == "sat out" for c in falling["chosen"]))

    class HoldLosers(Strategy):
        """Never takes a loss: sells only at +1%, with the stop far away."""
        name, warmup = "_hold", 30

        def on_bar(self, i, b, ind, pos):
            if pos is None:
                c = b["close"][i]
                return {"enter": 1, "stop": c * 0.72, "target": c * 1.01}

    hl = simulate(HoldLosers(), _synthetic(3000, seed=21, drift=-0.0002), 0.001, "LO")["trades"]
    check("a position still open at the end is closed there and counted",
          hl[-1]["reason"] == "END" and hl[-1]["r"] < 0 and summarize(hl)["worst_open_r"] < -0.3)

    print("\nall harness checks passed" if all(ok) else "\nHARNESS CHECKS FAILED")
    return all(ok)


# ==================================================================== CLI ===

def cmd_check(name, tail=3000):
    """The honesty checks and the activity of one strategy, on the training
    years of BTC only. Deliberately shows no profit figures: a strategy is
    written from its definition, not tuned by peeking at results."""
    load_strategies(only=name)
    if name not in REGISTRY:
        raise SystemExit(f"strategies/{name}.py did not register a strategy named {name!r}")
    cls = REGISTRY[name]
    print(f"{name}: tfs {cls.tfs}  modes {cls.modes}  grid {len(cls.grid)}  warmup {cls.warmup}")
    bad = False
    for pr in lint(cls):
        bad = True
        print(f"  LINT  {pr}")
    for tf in cls.tfs:
        b = bars("BTCUSD", tf)
        b = cut(b, int(np.searchsorted(b["time"], _year_start(OOS_YEARS[0]))))   # training years only
        n = len(b["close"])
        for k, p in enumerate(cls.grid):
            lc = live_check(cls, b, p, start=max(0, n - tail))
            inv = invariance(cls, {key: v[-6000:] for key, v in b.items()}, p)
            run = simulate(cls(**p), b, PRIMARY_COST, "LS")
            m = len(run["trades"])
            yrs = max(1e-9, (b["time"][-1] - b["time"][0]) / (365.25 * 86400))
            stop = np.mean([t["risk0"] / t["entry"] for t in run["trades"]]) * 100 if m else float("nan")
            status = "OK" if lc["ok"] and not inv else "UNSAFE"
            bad |= status != "OK"
            print(f"  {tf} grid[{k}] {status:<7} {m / yrs:6.1f} trades/yr  avg stop {stop:5.2f}%  "
                  f"refused {run['rejected']}  live-window differences {lc['kind_diff']}/{lc['active']}")
            for pr in ([] if lc["ok"] else [lc["problem"]]) + inv:
                print(f"      {pr[:300]}")
    if bad:
        raise SystemExit(1)


def main():
    ap = argparse.ArgumentParser()
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("fetch")
    sub.add_parser("selftest")
    c = sub.add_parser("check")
    c.add_argument("name")
    t = sub.add_parser("tournament")
    t.add_argument("--cost", type=float, default=PRIMARY_COST)
    t.add_argument("--only", default=None, help="comma list of strategy names")
    t.add_argument("--workers", type=int, default=6)
    t.add_argument("--no-check", action="store_true", help="skip the bar-by-bar honesty checks")
    t.add_argument("--out", default=None)
    a = ap.parse_args()

    if a.cmd == "fetch":
        for base in BASE:
            for asset in ASSETS:
                fetch(asset, base)
    elif a.cmd == "selftest":
        sys.exit(0 if selftest() else 1)
    elif a.cmd == "check":
        cmd_check(a.name)
    elif a.cmd == "tournament":
        rows = tournament(a.cost, a.only.split(",") if a.only else None, a.workers,
                          check=not a.no_check)
        print_table(rows)
        os.makedirs(RESULTS, exist_ok=True)
        out = a.out or os.path.join(RESULTS, f"tournament_{int(round(a.cost * 1e5))}.json")
        with open(out, "w") as f:
            json.dump(rows, f, indent=1, default=float)
        print(f"saved {out}")


if __name__ == "__main__":
    # Run as the importable module, not as __main__: strategies/ do
    # `from stratlab import register`, and a second copy of this file would
    # give them a REGISTRY the tournament never sees.
    import stratlab as _lab
    _lab.main()
