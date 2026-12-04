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
    its order fills at the OPEN of bar i+1. live_check() tests this per
    strategy by replaying EVERY bar the way production runs it: a fresh
    instance, given copies of only the latest 700 bars. Its decisions must
    be the ones the ordinary backtest makes, and so must its trades. A row
    that gets as far as a verdict is then scored on the trades of THAT
    replay, not on the quick backtest's.
  * invariance() moves the calendar and rescales prices and volume, and no
    decision may change. That catches rules written around absolute dates
    and price levels. It cannot catch hindsight written as a table of price
    patterns, and nothing here can: see lint_source().
  * A strategy file is read before it is run. lint_source() allows only the
    short vocabulary a trading rule needs; a file that uses anything else is
    never imported.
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
    (Benjamini-Hochberg, over every row with enough trades to judge), on
    the stricter of Student's t and a bootstrap, after adding the full
    stop-outs a short record may simply not have met yet. Each is also
    compared with its own exposure shifted in time, so being long in a
    rising market earns no credit.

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
# live_check: the ordinary backtest and the live-window replay must make the
# same trades. This share may differ, and this much R per trade.
OUTCOME_MOVED_FRAC = 0.02
OUTCOME_R_PER_TRADE = 0.01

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


class NoData(RuntimeError):
    """The history has not been downloaded yet."""


def load(asset, tf):
    """Bars for one asset and timeframe as a DataFrame (time = bar open, unix
    seconds, UTC). 4H and 1D are built from the 1H download."""
    key = (asset, tf)
    if key not in _FRAMES:
        base = "15M" if tf == "15M" else "1H"
        path = os.path.join(CACHE, f"{SYMBOL[asset]}_{base}.pkl")
        if not os.path.exists(path):
            raise NoData(f"no data for {asset} {base}: run `python stratlab.py fetch`")
        df = pd.read_pickle(path)
        _FRAMES[key] = df if tf == base else _resample(df, TF_SECONDS[tf])
    return _FRAMES[key]


def _readonly(d):
    """Mark every array of a bar dict read-only, and hand the dict back."""
    for v in d.values():
        v.flags.writeable = False
    return d


def _own(b):
    """A private copy of a bar dict: nothing done to it reaches the original."""
    return {k: np.array(v) for k, v in b.items()}


def to_bars(df):
    """DataFrame -> dict of numpy arrays, the shape strategies read. The
    arrays are copies and read-only, so nothing can reach the cached frame
    through them, whichever pandas version built it."""
    return _readonly({"time": np.array(df["time"], dtype=np.int64),
                      "open": np.array(df["open"], dtype=float),
                      "high": np.array(df["high"], dtype=float),
                      "low": np.array(df["low"], dtype=float),
                      "close": np.array(df["close"], dtype=float),
                      "volume": np.array(df["volume"], dtype=float)})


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

    Every order fills at the OPEN of bar i+1. Only those keys (and "tag")
    are read; anything else in the dict is dropped. The bars are read-only
    copies: a rule cannot change the prices its orders fill at.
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
SOURCES = {}         # module name -> sha256 of the text this process ran for it
_SELF = []           # sha256 of this file's text, read once (code_stamp)


def _sha(data):
    import hashlib
    return hashlib.sha256(data if isinstance(data, bytes) else data.encode("utf-8")).hexdigest()


def code_stamp():
    """Which code this process runs: the sha256 of stratlab.py and of the
    text of every strategy file it loaded. A tournament writes it on its
    rows (stamp), and league_build deploys only from rows that were made by
    the very files it is about to deploy."""
    if not _SELF:
        with open(os.path.abspath(__file__), "rb") as f:
            _SELF.append(_sha(f.read()))
    return {"stratlab.py": _SELF[0], **{f"strategies/{n}.py": h for n, h in sorted(SOURCES.items())}}


def load_strategies(only=None):
    """Run the files in strategies/ so their @register calls happen. A file
    is named after its strategy (strategies/<name>.py), and it is run only
    after its text has passed lint (_import_linted). One file that fails,
    at lint or when it runs, is recorded in BROKEN and skipped, so a single
    broken family cannot take the whole lab down; `only` loads just that
    one, strictly."""
    pkg_dir = os.path.join(HERE, "strategies")
    if HERE not in sys.path:
        sys.path.insert(0, HERE)
    if only:
        _import_linted(only)
        return REGISTRY
    for m in pkgutil.iter_modules([pkg_dir]):
        try:
            _import_linted(m.name)
            BROKEN.pop(m.name, None)
        except (Exception, SystemExit) as e:        # noqa: BLE001
            BROKEN[m.name] = f"{type(e).__name__}: {e}"
    return REGISTRY


# =================================================================== BOOK ===

ORDER_KEYS = ("enter", "exit", "stop", "target", "max_hold", "tag")


def _tag(x):
    """A trade's label is short text or a number, whatever a strategy passed:
    it is saved with the trade, and an object there would break the save."""
    return x if x is None or isinstance(x, (bool, int, float, str)) else str(x)[:80]


def _price(x):
    """x as a finite float, or None for anything that is not a finite number
    (NaN, a string, a list, an array, True)."""
    if isinstance(x, (bool, np.bool_)) or not isinstance(x, (int, float, np.integer, np.floating)):
        return None
    v = float(x)
    return v if math.isfinite(v) else None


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
                # TIME is set by decide() and by nothing else: a strategy
                # cannot name its own exit (see ORDER_KEYS).
                self._close(t, o, "TIME" if p.get("reason") == "TIME" else "SIGNAL")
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
        pos.setdefault("worst", pos["entry"])     # a position stored by an older Book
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
        stop = _price(p.get("stop"))
        if stop is None or not math.isfinite(o) or o <= 0:
            self.rejected += 1
            return
        risk = side * (o - stop)
        # A stop on the wrong side of the fill, closer than a few times the
        # cost, or so far away that it is not a stop at all: refuse it.
        if risk <= 0 or risk < self.min_stop_mult * self.cost * o or risk > MAX_STOP_FRAC * o:
            self.rejected += 1
            return
        target = p.get("target")
        if target is not None:
            target = _price(target)
            if target is None or side * (target - o) <= 0:
                self.rejected += 1
                return
        # max_hold is a whole number of bars, or absent. 0, NaN, 2.5 and True
        # used to mean "never", "never", "3" and "1".
        hold = p.get("max_hold")
        if hold is not None:
            hold = _price(hold)
            if hold is None or hold < 1 or hold != int(hold):
                self.rejected += 1
                return
            hold = int(hold)
        self.pos = {"side": side, "entry": o, "stop": stop, "stop0": stop,
                    "risk0": risk, "target": target, "entry_time": int(t),
                    "bars": 0, "max_hold": hold, "tag": _tag(p.get("tag")),
                    "worst": o}

    def _tighten(self, stop):
        pos = self.pos
        stop = _price(stop)
        if stop is None:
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
        if isinstance(act, dict) and act:
            # Only the keys an order is made of are kept. In particular a
            # strategy cannot label its own exit: the reason decides whether
            # the exit bar counts as held, and which trades the league skips.
            self.pending = {k: act[k] for k in ORDER_KEYS if k in act}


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

    The Book fills from its own copies of the prices, and the strategy is
    handed separate read-only copies, so nothing a strategy does to its bars
    can move a fill or reach another run.
    """
    n = len(b["close"])
    book = Book(cost, mode)
    expo = np.zeros(n, dtype=np.int8)
    log = [] if record else None
    T, O, H, L, C = (np.array(b[k]) for k in ("time", "open", "high", "low", "close"))
    sb = _readonly(_own(b))
    warm = strat.warmup
    ind = None if live else strat.indicators(sb)
    for i in range(start, n):
        book.exec_bar(T[i], O[i], H[i], L[i], C[i])
        expo[i] = book.held
        if i < warm:
            continue
        if not live:
            book.decide(i, strat, sb, ind, log)
            continue
        a = max(0, i + 1 - LIVE_WINDOW)
        w = _readonly({k: v[a:i + 1].copy() for k, v in sb.items()})
        s = type(strat)(**strat.p)
        # Not inside the try below: a rule whose indicators cannot be
        # computed on a live window cannot run live, and the check must fail
        # outright instead of quietly skipping the bar.
        wind = s.indicators(w)
        try:
            book.decide(i - a, s, w, wind, log, at=i)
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
#   lint         does the file use anything a rule has no use for? (asked of
#                the file's text, before it is allowed to run)

def _nothing(x):
    """on_bar returned nothing the Book would look at."""
    return x is None or (isinstance(x, (bool, np.bool_, int, float, dict)) and not x)


def _order(x):
    """Something the Book would act on, or an error: not just any return
    that happens to be truthy. A rule cannot pad its count of decisions with
    dicts the Book ignores."""
    return isinstance(x, str) or (isinstance(x, dict)
                                  and bool(x.get("exit") or "enter" in x or "stop" in x))


def _same(a, f, scale=1.0, tol=2e-3):
    """Compare two on_bar results. 'same', 'price' (the same order, with a
    stop or target that differs by more than tol) or 'kind'. An error is
    never the same as anything, and neither is a return that is not a dict."""
    if isinstance(a, str) or isinstance(f, str):
        return "kind"
    if _nothing(a) and _nothing(f):
        return "same"
    if not isinstance(a, dict) or not isinstance(f, dict) or not a or not f:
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
        if x is None:
            continue
        x, y = _price(x), _price(y)
        if (x is None) != (y is None):      # a number on one side, NaN or junk on the other
            return "kind"
        if x is not None and not abs(x * scale - y) <= tol * abs(y):
            out = "price"
    return out


def live_check(cls, b, params=None, mode="LS", cost=PRIMARY_COST, start=0):
    """Would the production runner make the backtest's decisions, and its
    trades?

    First the strategy is run the way production runs it (simulate live=True:
    a fresh instance on every bar, given copies of only the latest
    LIVE_WINDOW bars). Then, bar by bar and from the same position, the
    ordinary full-history instance is asked the same question. They must
    agree. Last, the ordinary backtest is run from the same bar, and its
    trades must be the replay's trades: however a difference is written (an
    exit, a stop price a hair away, a dict the Book ignores), if it moves
    money it shows there.

    This catches a rule that reads a later bar (in on_bar or inside an
    indicator, even when it only matters on a handful of bars, because EVERY
    bar from `start` on is replayed), a rule that keeps state between calls,
    and an indicator that needs more history than the live feed holds. The
    order matters: the windowed run comes first, so when this is the first
    thing a fresh process does, nothing the strategy could have stashed away
    has seen a later bar yet.

    At most two decisions may differ, and only for a rule that makes more
    than a hundred (an average warmed up on 700 bars is not bit-identical to
    one warmed up on 20,000; a stop within 0.2% counts as the same stop).
    Every strategy in the lab shows none.

    The result carries the replay's trades ("trades"): the tournament scores
    a row on those, so what is judged is exactly what was checked.
    """
    params = params or {}
    blank = {"ok": False, "bars": 0, "active": 0, "kind_diff": 0, "price_diff": 0,
             "trades": [], "plain": None}
    if cls(**params).warmup >= LIVE_WINDOW:
        return {**blank, "problem": f"warmup does not fit in a {LIVE_WINDOW}-bar live window"}
    b = _own(b)                      # this check's own bars, whatever the caller does with theirs
    try:
        run = simulate(cls(**params), b, cost, mode, record=True, live=True, start=start)
    except Exception as e:                           # noqa: BLE001
        return {**blank, "problem": f"cannot run on a {LIVE_WINDOW}-bar live window: "
                                    f"{type(e).__name__}: {e}"}
    log = run["log"]
    if not log:
        return {**blank, "problem": "not one bar was replayed"}
    full = cls(**params)
    fb = _readonly(_own(b))
    ind = full.indicators(fb)
    kind = price = active = 0
    first = None
    for i, snap, act in log:
        try:
            f = full.on_bar(i, fb, ind, None if snap is None else dict(snap))
        except Exception as e:                       # noqa: BLE001
            f = f"{type(e).__name__}: {e}"
        if _order(act) or _order(f):
            active += 1
        s = _same(act, f)
        if s == "kind":
            kind += 1
            first = first or (i, act, f)
        elif s == "price":
            price += 1
    allowed = min(2, active // 100)
    ok = kind <= allowed and price <= allowed
    out = {"ok": ok, "bars": len(log), "active": active, "kind_diff": kind, "price_diff": price,
           "trades": run["trades"], "plain": None}
    if not ok:
        where = ""
        if first:
            where = (f"; first at bar {first[0]}: the live window decides "
                     f"{json.dumps(first[1], default=str)}, the full history "
                     f"{json.dumps(first[2], default=str)}")
        out["problem"] = (f"{kind} of {active} decisions are different (and {price} have a "
                          f"different stop or target) when only the latest {LIVE_WINDOW} "
                          f"bars are known{where}")
        return out
    # Outcomes, not only decisions.
    plain = simulate(cls(**params), b, cost, mode, start=start)["trades"]
    sig = lambda t: (t["entry_time"], t["exit_time"], t["side"], t["reason"])     # noqa: E731
    moved = len({sig(t) for t in plain} ^ {sig(t) for t in run["trades"]})
    r_plain, r_live = (float(sum(t["r"] for t in x)) for x in (plain, run["trades"]))
    n_tr = max(len(plain), len(run["trades"]), 1)
    out.update(plain=[len(plain), r_plain], live=[len(run["trades"]), r_live], moved=moved)
    if moved > OUTCOME_MOVED_FRAC * n_tr or abs(r_plain - r_live) > OUTCOME_R_PER_TRADE * n_tr:
        out["ok"] = False
        out["problem"] = (f"the ordinary backtest and the {LIVE_WINDOW}-bar replay do not make the "
                          f"same trades: {len(plain)} trades for {r_plain:+.2f}R against "
                          f"{len(run['trades'])} for {r_live:+.2f}R, {moved} entries or exits apart")
    return out


def invariance(cls, b, params=None, mode="LS", cost=PRIMARY_COST):
    """Is hindsight written into the code as dates or price levels? A rule
    that says "buy between these dates" or "buy under 17,500" reads no future
    bar, so no replay can catch it. But an honest rule about price ACTION
    makes the same decisions when the calendar is moved by whole weeks (same
    weekday, same hour), when every price is multiplied by a constant (stops
    and targets scaling with it), and when volume is.

    The calendar is moved by 53 and by 157 weeks, which share no factor, so
    only a rule about the weekday and the hour survives both. Prices are
    multiplied by 4 and by 3: a power of two is exact in floating point but
    leaves every mantissa where it was, so a table keyed on the digits of a
    price needs the other one.

    Multiplying by 3 is not exact, so a price that sat exactly ON a level (a
    close equal to the midpoint of a range, on an asset quoted in whole
    dollars) can land a hair to either side of it. That is rounding, not
    hindsight. So this one probe asks each decision again from the same
    position, where one such tie is one difference and not one for every bar
    the two runs then spend in different positions, and it has the allowance
    live_check has. 3 and not 3.7: a whole number keeps whole-dollar quotes
    and their sums and midpoints exact, so there the ties stay ties.

    What this cannot see is hindsight keyed on price action itself (a table
    of return patterns): that is scale-free and calendar-free. lint limits
    how much data a file may carry, which makes such a table visible to the
    person reading the file, not impossible. The record a strategy makes
    after it was written is the only proof against hindsight.
    """
    params = params or {}

    def acts(bb):
        return simulate(cls(**params), bb, cost, mode, record=True)["log"]

    def px(f):
        return {k: b[k] * f for k in ("open", "high", "low", "close")}

    base = acts(b)
    week = 7 * 86400
    probes = (("the calendar is moved 53 weeks", {**b, "time": b["time"] + 53 * week}, 1.0),
              ("the calendar is moved 157 weeks", {**b, "time": b["time"] + 157 * week}, 1.0),
              ("every price is multiplied by 4", {**b, **px(4.0)}, 4.0),
              ("every price is multiplied by 3", {**b, **px(3.0)}, 3.0),
              ("volume is multiplied by 7.3", {**b, "volume": b["volume"] * 7.3}, 1.0))
    problems = []
    for what, bb, scale in probes:
        if scale == 3.0:
            diff, allowed = _reasked(cls, params, base, bb, scale)
        else:
            other = acts(bb)
            diff, allowed = abs(len(base) - len(other)) + sum(
                1 for (_, _, x), (_, _, y) in zip(base, other) if _same(x, y, scale, 1e-9) != "same"), 0
        if diff > allowed:
            problems.append(f"{diff} decisions change when {what}")
    return problems


POS_PRICES = ("entry", "stop", "stop0", "risk0", "target", "worst")     # what a position holds in prices


def _reasked(cls, params, base, bb, scale):
    """Ask every decision of the log `base` again of an instance that sees the
    bars `bb` (prices times `scale`), from the same position. Returns how many
    answers differ and how many may (what live_check allows)."""
    s = cls(**params)
    sb = _readonly(_own(bb))
    ind = s.indicators(sb)
    diff = active = 0
    for i, snap, act in base:
        if snap is not None:
            snap = {k: v * scale if k in POS_PRICES and v is not None else v for k, v in snap.items()}
        try:
            f = s.on_bar(i, sb, ind, snap)
        except Exception as e:                       # noqa: BLE001
            f = f"{type(e).__name__}: {e}"
        if _order(act) or _order(f):
            active += 1
        diff += _same(act, f, scale, 1e-9) != "same"
    return diff, min(2, active // 100)


# ------------------------------------------------------------------- LINT ---
# What a strategy file may be made of. This is an ALLOW list. The families
# here need numpy, the lab's indicators, arithmetic and a dozen builtins, so
# that is the whole vocabulary: any other name is refused until a person has
# read the file and added the name below. (The first version was a list of
# forbidden words; `getattr (x, "ba" + "se")`, `g = getattr` and
# `pd.compat.sys.modules["stratlab"]` each walked straight past it.)

SAFE_IMPORTS = {"numpy", "pandas", "math"}       # whole libraries, never a submodule
ALLOWED_FROM_LAB = {"Strategy", "register", "ta"}
SAFE_NAMES = frozenset((
    "abs all any bool dict enumerate float int isinstance len list max min range reversed "
    "round set sorted str sum tuple zip "
    "Exception ArithmeticError FloatingPointError IndexError KeyError TypeError ValueError "
    "ZeroDivisionError").split())
SAFE_ATTRS = frozenset((
    # numpy: arithmetic on arrays
    "abs absolute accumulate add all any arange argmax argmin argsort array asarray astype bool_ "
    "ceil clip concatenate copy count_nonzero cumprod cumsum diff divide dot e empty errstate exp "
    "expm1 fill flatnonzero float64 floor floor_divide fmax fmin full full_like hypot inf int8 "
    "int16 int32 int64 isclose isfinite isin isinf isnan item linspace log log10 log1p "
    "logical_and logical_not logical_or logical_xor max maximum mean median min minimum mod "
    "multiply nan nan_to_num nanargmax nanargmin nanmax nanmean nanmedian nanmin nanpercentile "
    "nanquantile nanstd nansum ndim nonzero ones ones_like percentile pi power prod quantile "
    "ravel remainder reshape rint round searchsorted shape sign size sort sqrt square std "
    "subtract sum tanh tolist trunc unique var where zeros zeros_like "
    # pandas: windows that look back (shift and center= are checked on their own)
    "Series corr count cov cummax cummin dayofweek dt ewm expanding ffill fillna hour isna kurt "
    "mask minute notna pct_change rolling shift skew to_datetime to_numeric to_numpy values "
    "weekday "
    # math
    "atan copysign erf fabs pow sin cos tan arctan arctan2 "
    # a strategy's own settings, reading a dict, and building a list of its own
    "p warmup get items keys append extend").split())
CLASS_SETTINGS = {"name", "description", "tfs", "modes", "grid", "warmup", "assets"}
SCALAR_CALLS = {"int", "float", "bool", "round", "abs", "min", "max", "len"}
MAX_LITERALS = 16
# What a file may carry as data, however it is spelled. The families here use
# at most 50 numbers of at most 5 digits (54 digits in all) and 550
# characters of short text. A table packed into a few long numbers shows up in
# the digits, not in the count, so both are limited. (This makes a memorised
# table harder to hide; it cannot make one impossible: see invariance().)
MAX_NUMBERS, MAX_DIGITS, MAX_DIGITS_TOTAL = 80, 5, 120
MAX_TEXT, MAX_TEXT_TOTAL = 40, 900


def _digits(v):
    """How many digits a number is written with: 86400 has three, 1e-9 one,
    a 1,200-digit mask 1,200."""
    if isinstance(v, int):
        if abs(v).bit_length() > 200:
            return abs(v).bit_length() // 4          # str() refuses very long integers
        return len(str(abs(v)).rstrip("0"))
    return len(repr(abs(v)).split("e")[0].replace(".", "").strip("0"))


def lint_source(src):
    """Read a strategy file's text and list what in it is not plainly a
    trading rule. A file that fails is never imported.

    What this is worth. Together with the restricted builtins the file is
    run with (_import_linted), it stops a rule reaching outside what it is
    handed: the lab's own modules, a file, the bars of another run, anything
    it kept from an earlier call. Those are the ways to look ahead that the
    live-window replay cannot see, because a rule that cheats the same way
    in the replay agrees with itself.

    What it is NOT worth. Nothing here can tell whether a rule was WRITTEN
    with the test period in view. A handful of numbers chosen because they
    worked from 2022 to 2026 is ordinary code. The limits on how much data a
    file carries (MAX_NUMBERS, MAX_TEXT_TOTAL) only make a memorised table
    large enough to be seen by the person reading the file; they do not make
    it impossible. The proof against hindsight is the record a strategy
    makes AFTER it was written, which is what the live league is for.
    """
    import ast
    import builtins
    try:
        tree = ast.parse(src)
    except (SyntaxError, ValueError) as e:
        return [f"does not parse: {e}"]
    problems = []
    add = problems.append
    funcs = (ast.FunctionDef, ast.AsyncFunctionDef)

    def plain(v, consts=frozenset()):
        """A constant: a number, a short string, None, arithmetic on those, a
        tuple of them, a scalar function of them. Nothing that can change."""
        if isinstance(v, ast.Constant):
            return not isinstance(v.value, (bytes, complex))
        if isinstance(v, ast.Name):
            return v.id in consts
        if isinstance(v, ast.UnaryOp):
            return plain(v.operand, consts)
        if isinstance(v, ast.BinOp):
            return plain(v.left, consts) and plain(v.right, consts)
        if isinstance(v, ast.Tuple):
            return len(v.elts) <= MAX_LITERALS and all(plain(x, consts) for x in v.elts)
        if isinstance(v, ast.Call) and not v.keywords:
            f = v.func
            scalar = (isinstance(f, ast.Name) and f.id in SCALAR_CALLS) or (
                isinstance(f, ast.Attribute) and isinstance(f.value, ast.Name) and f.value.id == "math")
            return scalar and all(plain(x, consts) for x in v.args)
        return False

    def entry_ok(d, names):
        return isinstance(d, ast.Dict) and all(
            isinstance(key, ast.Constant) and isinstance(key.value, str) and plain(val, names)
            for key, val in zip(d.keys, d.values))

    def grid_ok(v):
        """[{...}, {...}] written out, or one entry looped over tuples of
        constants. Either way every setting is a constant: a list or a dict
        inside the grid would be shared by every instance."""
        if isinstance(v, ast.List):
            return all(entry_ok(d, consts) for d in v.elts)
        if not isinstance(v, ast.ListComp):
            return False
        loop = set()
        for g in v.generators:
            if g.is_async or g.ifs or not isinstance(g.target, ast.Name) or not plain(g.iter, consts):
                return False
            loop.add(g.target.id)
        return entry_ok(v.elt, consts | loop)

    def names_of(t):
        if isinstance(t, ast.Name):
            return [t.id]
        if isinstance(t, (ast.Tuple, ast.List)):
            return [n for x in t.elts for n in (names_of(x) or [None])]
        return [None]

    def root(v):
        while isinstance(v, (ast.Attribute, ast.Subscript, ast.Starred)):
            v = v.value
        return v.id if isinstance(v, ast.Name) else None

    def kind(node):
        return type(node).__name__.lower()

    def is_doc(body, k):
        return k == 0 and isinstance(body[0], ast.Expr) and isinstance(body[0].value, ast.Constant) \
            and isinstance(body[0].value.value, str)

    # ---- the module: imports, constants, functions, classes; it runs nothing
    consts = set()
    for k, node in enumerate(tree.body):
        if is_doc(tree.body, k) or isinstance(node, (ast.Import, ast.ImportFrom, ast.ClassDef,
                                                     ast.FunctionDef)):
            continue
        if isinstance(node, (ast.Assign, ast.AnnAssign)) and node.value is not None:
            targets = node.targets if isinstance(node, ast.Assign) else [node.target]
            got = [n for t in targets for n in names_of(t)]
            if None not in got and plain(node.value, consts):
                consts.update(got)
                continue
            add(f"keeps something at module level that is not a plain constant "
                f"({', '.join(n for n in got if n) or 'unnamed'})")
            continue
        add(f"runs a {kind(node)} statement at module level (a strategy file only defines things)")

    # ---- every class is a plain Strategy; its body is settings and methods
    inert = set()                      # text that is never data: docstrings and descriptions
    for node in ast.walk(tree):
        if isinstance(node, (ast.Module, ast.ClassDef) + funcs) and node.body and is_doc(node.body, 0):
            inert.add(id(node.body[0].value))
        if not isinstance(node, ast.ClassDef):
            continue
        if node.keywords or len(node.bases) != 1 or not isinstance(node.bases[0], ast.Name) \
                or node.bases[0].id != "Strategy":
            add(f"class {node.name} is not a plain `class X(Strategy)`")
        if any(not (isinstance(d, ast.Name) and d.id == "register") for d in node.decorator_list):
            add(f"class {node.name} has a decorator other than @register")
        for k, item in enumerate(node.body):
            if is_doc(node.body, k) or isinstance(item, (ast.FunctionDef, ast.Pass)):
                continue
            if not isinstance(item, (ast.Assign, ast.AnnAssign)) or item.value is None:
                add(f"class {node.name} has a {kind(item)} statement in its body")
                continue
            targets = item.targets if isinstance(item, ast.Assign) else [item.target]
            for t in targets:
                # `tfs, modes = ("4H",), ("LS",)` is two settings on one line
                if isinstance(t, ast.Tuple) and isinstance(item.value, ast.Tuple) \
                        and len(t.elts) == len(item.value.elts):
                    pairs = list(zip(t.elts, item.value.elts))
                else:
                    pairs = [(t, item.value)]
                for target, v in pairs:
                    if not isinstance(target, ast.Name):
                        add(f"class {node.name} assigns to something that is not a plain name")
                    elif target.id in ("name", "description"):
                        if isinstance(v, ast.Constant) and isinstance(v.value, str):
                            inert.add(id(v))
                        else:
                            add(f"{target.id} is not a plain string")
                    elif target.id == "grid":
                        if not grid_ok(v):
                            add("grid is not a list of {setting: constant} entries")
                    elif target.id in CLASS_SETTINGS:
                        if not plain(v, consts):
                            add(f"{target.id} is not a plain constant")
                    elif not plain(v, consts):
                        add(f"keeps something on the class that is not a plain constant ({target.id})")

    # ---- names: what the file binds itself, plus the short list of builtins
    bound = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Name) and isinstance(node.ctx, (ast.Store, ast.Del)):
            bound.add(node.id)
        elif isinstance(node, funcs + (ast.ClassDef,)):
            bound.add(node.name)
        elif isinstance(node, ast.arg):
            bound.add(node.arg)
        elif isinstance(node, ast.alias):
            bound.add((node.asname or node.name).split(".")[0])
        elif isinstance(node, ast.ExceptHandler) and node.name:
            bound.add(node.name)
        elif isinstance(node, (ast.MatchAs, ast.MatchStar)) and node.name:
            bound.add(node.name)
        elif isinstance(node, ast.MatchMapping) and node.rest:
            bound.add(node.rest)
    for name in sorted(bound):
        if name.startswith("__"):
            add(f"uses {name}")
        elif name != "_" and hasattr(builtins, name) and name not in SAFE_NAMES:
            add(f"gives its own meaning to the builtin {name}")
    # Attribute names are a FIXED list. A method the file defines may be
    # reached on `self` and nowhere else: when the file's own function names
    # counted everywhere, `def sys(): ...` made `pd.compat.sys.modules` legal.
    known = SAFE_ATTRS | {k for k in vars(ta) if not k.startswith("_")}
    own = {n.name for n in ast.walk(tree) if isinstance(n, funcs)}

    numbers = text = digits = 0
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for a in node.names:
                if a.name not in SAFE_IMPORTS:
                    add(f"imports {a.name}")
        elif isinstance(node, ast.ImportFrom):
            extra = [a.name for a in node.names if a.name not in ALLOWED_FROM_LAB]
            if node.module != "stratlab" or node.level:
                add(f"imports from {'.' * node.level}{node.module or ''}")
            elif extra:
                add(f"imports {', '.join(extra)} from stratlab")
        elif isinstance(node, ast.Name):
            if node.id.startswith("__"):
                add(f"uses {node.id}")
            elif isinstance(node.ctx, ast.Load) and node.id not in bound and node.id not in SAFE_NAMES:
                add(f"uses {node.id}: not a name a strategy needs (SAFE_NAMES in stratlab.py)")
        elif isinstance(node, ast.Attribute):
            if isinstance(node.ctx, (ast.Store, ast.Del)):
                add(f"assigns to .{node.attr} (a strategy keeps nothing between calls)")
            elif node.attr not in known and not (
                    node.attr in own and isinstance(node.value, ast.Name) and node.value.id == "self"):
                add(f"uses .{node.attr}: not on the lab's list of known names (SAFE_ATTRS in stratlab.py)")
        elif isinstance(node, funcs + (ast.Lambda,)):
            if isinstance(node, ast.AsyncFunctionDef):
                add("defines an async function")
            if not isinstance(node, ast.Lambda):
                if node.name.startswith("__"):
                    add(f"defines {node.name}")
                if node.decorator_list:
                    add(f"decorates the function {node.name}")
            for d in list(node.args.defaults) + [d for d in node.args.kw_defaults if d is not None]:
                if not plain(d):
                    add("a function has a default argument that is not a plain constant")
            if not isinstance(node, ast.Lambda):
                # A rule may not write into what it was handed: its bars, its
                # indicators, its position, itself.
                a = node.args
                params = {x.arg for x in a.posonlyargs + a.args + a.kwonlyargs
                          + [y for y in (a.vararg, a.kwarg) if y]}
                rebound = {n.id for n in ast.walk(node)
                           if isinstance(n, ast.Name) and isinstance(n.ctx, ast.Store)}
                for sub in ast.walk(node):
                    if isinstance(sub, ast.Subscript) and isinstance(sub.ctx, (ast.Store, ast.Del)) \
                            and root(sub) in (params - rebound) | {"self"}:
                        add(f"writes into what it was handed ({root(sub)})")
        elif isinstance(node, (ast.Global, ast.Nonlocal)):
            add(f"uses {kind(node)}")
        elif isinstance(node, (ast.Yield, ast.YieldFrom, ast.Await, ast.AsyncFor, ast.AsyncWith)):
            add(f"uses {kind(node)} (something that keeps its place between calls)")
        elif isinstance(node, ast.Call):
            if any(kw.arg is None for kw in node.keywords):
                add("passes arguments lint cannot read (**)")
            for kw in node.keywords:
                if kw.arg == "center" and not (isinstance(kw.value, ast.Constant) and kw.value.value is False):
                    add("uses center=: a centred window reads bars that have not happened")
            if isinstance(node.func, ast.Attribute) and node.func.attr == "shift":
                by = node.args + [kw.value for kw in node.keywords if kw.arg == "periods"]
                if len(by) != 1 or len(node.args) + len(node.keywords) != 1 \
                        or not (isinstance(by[0], ast.Constant) and type(by[0].value) is int
                                and by[0].value >= 0):
                    add("shifts by something other than a plain number of bars back")
        elif isinstance(node, ast.Constant):
            v = node.value
            if isinstance(v, (bytes, complex)):
                add(f"carries a {type(v).__name__} constant")
            elif isinstance(v, str):
                if v in ("bfill", "backfill"):
                    add(f"uses {v!r}: filling backwards reads bars that have not happened")
                if id(node) not in inert:
                    text += len(v)
                    if len(v) > MAX_TEXT:
                        add(f"carries a string of {len(v)} characters outside its description")
            elif isinstance(v, (int, float)) and not isinstance(v, bool):
                numbers += 1
                digits += _digits(v)
                if _digits(v) > MAX_DIGITS:
                    add(f"carries a number written with {_digits(v)} digits")
        elif isinstance(node, (ast.List, ast.Tuple, ast.Set, ast.Dict)):
            size = len(node.keys) if isinstance(node, ast.Dict) else len(node.elts)
            if size > MAX_LITERALS:
                add(f"carries a table of {size} literal values")
    if numbers > MAX_NUMBERS:
        add(f"carries {numbers} numbers (a rule here needs at most 50; the limit is {MAX_NUMBERS})")
    if digits > MAX_DIGITS_TOTAL:
        add(f"carries {digits} digits of numbers in all (a rule here needs at most 54; "
            f"the limit is {MAX_DIGITS_TOTAL})")
    if text > MAX_TEXT_TOTAL:
        add(f"carries {text} characters of text outside its description (the limit is {MAX_TEXT_TOTAL})")
    return sorted(set(problems))


class LintFailed(RuntimeError):
    """A strategy file that was not run because its text failed lint."""

    def __init__(self, name, problems):
        super().__init__(f"strategies/{name}.py was not loaded, lint: " + "; ".join(problems))
        self.problems = list(problems)


def strategy_file(name):
    """The path of strategies/<name>.py, found the way an import would find
    it, or None."""
    import importlib.machinery
    if HERE not in sys.path:
        sys.path.insert(0, HERE)
    import strategies
    try:
        spec = importlib.machinery.PathFinder.find_spec(f"strategies.{name}", list(strategies.__path__))
    except (ImportError, ValueError):
        return None
    path = getattr(spec, "origin", None)
    return path if path and path.endswith(".py") and os.path.isfile(path) else None


def _read(path):
    import tokenize
    with tokenize.open(path) as f:
        return f.read()


def lint_file(name):
    """lint_source() on the text of strategies/<name>.py. Nothing a module
    or a class says about itself is consulted (one line, `__module__ = "x"`,
    used to switch lint off), and a file that cannot be found or read is a
    problem, never a pass."""
    path = strategy_file(name)
    if not path:
        return [f"there is no strategies/{name}.py to read"]
    try:
        return lint_source(_read(path))
    except (OSError, SyntaxError, UnicodeDecodeError) as e:
        return [f"strategies/{name}.py could not be read: {type(e).__name__}: {e}"]


def _import_linted(name):
    """Run strategies/<name>.py, but only after its text has passed lint,
    and run exactly the text that was read.

    Lint used to be applied to a file that had already been imported, that
    is, after it had run and could have replaced the checks themselves. Now
    a file that fails is never executed. The text is compiled here, not
    imported, so a stale or doctored .pyc cannot stand in for it; and it
    runs with the short list of builtins lint allows, so `getattr`, `open`
    or `eval` are not merely forbidden words: in a strategy file those names
    do not exist."""
    import builtins
    import types
    modname = f"strategies.{name}"
    if modname in sys.modules:
        return sys.modules[modname]
    path = strategy_file(name)
    if not path:
        raise ImportError(f"there is no strategies/{name}.py")
    src = _read(path)
    found = lint_source(src)
    if found:
        raise LintFailed(name, found)
    import strategies
    mod = types.ModuleType(modname)
    mod.__file__, mod.__package__ = path, "strategies"
    mod.__dict__["__builtins__"] = {
        **{k: getattr(builtins, k) for k in SAFE_NAMES},
        "__build_class__": builtins.__build_class__, "__import__": builtins.__import__}
    sys.modules[modname] = mod
    try:
        exec(compile(src, path, "exec"), mod.__dict__)
    except BaseException:
        sys.modules.pop(modname, None)
        raise
    setattr(strategies, name, mod)
    SOURCES[name] = _sha(src)
    return mod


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
    more convincing than it is, and this test says so, PROVIDED some of
    those big losses are already in the sample. A bootstrap can only
    resample what happened; stressed() covers the losses that have not
    happened yet. For the opposite shape (trend following: many small
    losses, a few large wins) Student's t is the stricter of the two. The
    tournament uses whichever p is LARGER.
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


def _shift_p(e, r):
    """Every circular shift of the exposure against the returns (exactly,
    with one FFT): how often a shifted copy earns at least as much."""
    n = len(e)
    actual = float(np.dot(e, r))
    corr = np.fft.irfft(np.fft.rfft(r) * np.conj(np.fft.rfft(e)), n)
    return float((np.sum(corr >= actual - 1e-12)) / n)


def _robust_p(e, r):
    """The same question asked bar by bar: do the bars it held have a higher
    return than the others, judged against the size of the returns ON the
    bars it held (White's variance, Student tail on the effective number of
    bars that carry the result)."""
    w = e - e.mean()
    x = r - r.mean()
    v = w * w * x * x
    total = float(v.sum())
    if not total > 0:
        return 1.0
    z = float(np.dot(w, x)) / math.sqrt(total)
    return float(t_sf(z, total * total / float(np.dot(v, v))))


def shift_test(expo, close):
    """Is the timing better than the same exposure at other times?

    Two answers, and the less flattering one is returned.

    1. Slide the whole exposure series around the bar returns, every
       possible circular shift, and ask how often a shifted copy earns at
       least as much. A strategy that is simply long while the market rises
       scores about 0.5 here, because its shifted copies are long just as
       often.
    2. The shifted copies sit in calmer bars than the real one whenever a
       strategy trades only when the market is wild (a volatility breakout).
       Wild bars swing further both ways, so by luck alone such a strategy
       lands in the tail of the shifted copies far more often than it
       should: on markets with no timing to find, the first test called a
       daily volatility breakout "timed" at 5% in 9-15% of runs. The second
       test measures the luck against the bars actually held, and on the
       same markets is right (2-3%).

    Its limits: it is before costs, it treats a whole bar as held when a
    stop is hit inside it, and the first part gives some credit for sitting
    in the right YEAR as well as the right bar. It separates "made money"
    from "made money by timing"; it is not a second proof of profit.
    Returns the one-sided p-value.
    """
    e = np.asarray(expo, dtype=float)
    r = np.diff(np.log(close), prepend=np.log(close[0]))
    n = len(e)
    if n < 100 or not e.any():
        return 1.0
    return max(_shift_p(e, r), _robust_p(e, r))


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


def bh_adjust(pvals):
    """Benjamini-Hochberg adjusted p-values (q-values): for each test, the
    smallest q at which benjamini_hochberg() would keep it. This is the
    figure to read beside a strategy picked as the best of many: its raw p
    says how unusual it is on its own, its q how unusual among everything
    that was tried."""
    p = np.asarray(pvals, dtype=float)
    n = len(p)
    if n == 0:
        return p
    order = np.argsort(p)
    adj = np.minimum.accumulate((p[order] * n / np.arange(1, n + 1))[::-1])[::-1]
    out = np.empty(n)
    out[order] = np.minimum(adj, 1.0)
    return out


STOP_SEEN, STOP_AT = 3, -0.8      # full stops a sample must hold, and what counts as one


def stressed(trades, cost):
    """Net R of the trades, plus phantom full stop-outs when fewer than
    three real ones are in the sample.

    No test can see a loss that has not happened yet. A rule that wins 97%
    of the time shows a perfect record in one sample of 100 out of twenty,
    and both Student's t and the bootstrap then call it certain. But every
    trade here carries a stop, so the lab knows what the missing loss looks
    like: 1R plus costs. With none seen in n trades its true rate can still
    be about 3 in n (the rule of three), so three are assumed.

    The price is power: a good strategy whose stop is rarely touched has to
    show more trades. Trend rules, which stop out often, are not affected.
    """
    r = [t["r"] for t in trades]
    if not r:
        return r
    full = -(1.0 + cost * float(np.mean([t["entry"] / t["risk0"] for t in trades])))
    return r + [full] * max(0, STOP_SEEN - sum(x <= STOP_AT for x in r))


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


def _p_t(r):
    """One-sided Student's t p-value that the mean of r is above zero."""
    sd = float(r.std(ddof=1)) if len(r) > 1 else 0.0
    return float(t_sf(float(r.mean() / (sd / math.sqrt(len(r)))), len(r) - 1)) if sd > 0 else 0.5


def _score(row, tr, expo, close, cost):
    """Write a row's statistics from a list of trades and the exposure they
    made. Called once on the quick backtest, and again, for every row that
    is checked, on the trades of its live-window replays: those are the
    trades a row is judged on."""
    for k in row.pop("stat_keys", ()):
        row.pop(k, None)
    new = {"n": 0, "exp_r": 0.0, "t": 0.0, "p": 1.0, "win": 0.0}
    new.update(summarize(tr))
    if tr:
        rs = np.array(stressed(tr, cost), dtype=float)
        sd = float(rs.std(ddof=1)) if len(rs) > 1 else 0.0
        new["phantom_stops"] = len(rs) - len(tr)
        new["p_t"] = _p_t(rs)
        new["p_boot"] = float(boot_p(rs))
        new["p"] = max(new["p_t"], new["p_boot"])
        if new["phantom_stops"]:
            # The assumed stop-outs may only ever count against a row. With
            # one or two real stops in the record, adding more of the same
            # size can steady the spread and LOWER p; the record as it
            # happened is then the harder test, and it is the one used.
            raw = np.array([t["r"] for t in tr], dtype=float)
            new["p"] = max(new["p"], _p_t(raw), float(boot_p(raw)))
        by_year = {}
        for t in tr:
            y = pd.Timestamp(t["entry_time"], unit="s").year
            by_year[y] = by_year.get(y, 0.0) + t["r"]
        new["by_year_r"] = {int(k): round(v, 2) for k, v in sorted(by_year.items())}
        new["years_up"] = sum(1 for v in by_year.values() if v > 0)
        new["years"] = len(by_year)
        new["open_at_end"] = sum(1 for t in tr if t["reason"] == "END")
        new["full_stops"] = sum(1 for t in tr if t["r"] <= STOP_AT)
        new["shift_p"] = shift_test(expo, close)
        new["exposure_pct"] = float(100.0 * np.mean(expo != 0)) if len(expo) else 0.0
        new.update({f"usd_{k}": v for k, v in equity(tr).items()})
    row.update(new)
    row["stat_keys"] = sorted(new)


def _pj(params):
    return json.dumps(params, sort_keys=True)


def evaluate(name, asset, tf, mode, cost=PRIMARY_COST):
    """One row of the tournament, from the quick full-history backtests."""
    cls = REGISTRY[name]
    b = bars(asset, tf)
    wf = walk_forward(cls, b, cost, mode, tf=tf)
    row = {"strategy": name, "asset": asset, "tf": tf, "mode": mode, "cost": cost,
           "chosen": wf["chosen"]}
    row["years_default"] = [c["year"] for c in wf["chosen"] if c["how"] == "default"]
    row["years_sat_out"] = [c["year"] for c in wf["chosen"] if c["how"] == "sat out"]
    _score(row, wf["trades"], wf["expo"], wf["close"], cost)
    # What each chosen parameter set trades from the first out-of-sample bar
    # on, starting flat. When the row is checked, a fresh process has to
    # reproduce exactly this: a rule that acts one way here and another way
    # there is found out by the difference.
    start = int(np.searchsorted(b["time"], _year_start(OOS_YEARS[0])))
    row["plain_oos"] = {}
    for c in wf["chosen"]:
        if c["params"] is not None and _pj(c["params"]) not in row["plain_oos"]:
            ptr = simulate(cls(**c["params"]), b, cost, mode, start=start)["trades"]
            row["plain_oos"][_pj(c["params"])] = [len(ptr), float(sum(t["r"] for t in ptr))]
    c = wf["close"]
    if len(c):
        row["buy_hold_pct"] = float(100.0 * (c[-1] / c[0] - 1.0))
    return row


def _eval_task(task):
    try:
        load_strategies()
        return evaluate(*task)
    except (Exception, SystemExit) as e:        # one broken family must not end the run
        return {"strategy": task[0], "asset": task[1], "tf": task[2], "mode": task[3],
                "cost": task[4], "error": f"{type(e).__name__}: {e}", "n": 0}


def verify(name, asset, tf, mode, cost, params):
    """The three honesty checks on exactly what a tournament row scored: its
    asset, timeframe, mode and parameters, over every out-of-sample bar.
    Returns the problems found and the trades of the live-window replay."""
    cls = REGISTRY[name]
    b = bars(asset, tf)
    start = int(np.searchsorted(b["time"], _year_start(OOS_YEARS[0])))
    lc = live_check(cls, b, params, mode, cost, start=start)      # first: see live_check
    problems = [] if lc["ok"] else [lc["problem"]]
    if lc["ok"] and not lc["active"]:
        problems.append("the live-window run made no decision on any bar, so nothing was compared")
    problems += invariance(cls, b, params, mode, cost)
    return {"problems": problems, "bars": lc["bars"], "decisions": lc["active"],
            "kind_diff": lc["kind_diff"], "price_diff": lc["price_diff"],
            "trades": lc["trades"], "plain": lc.get("plain")}


def _verify_task(task):
    name, asset, tf, mode, cost, pj = task
    blank = {"bars": 0, "decisions": 0, "kind_diff": 0, "price_diff": 0, "trades": [], "plain": None,
             "pid": os.getpid()}
    try:
        load_strategies(only=name)              # this process runs this one family only
        return {**verify(name, asset, tf, mode, cost, json.loads(pj)), "pid": os.getpid()}
    except LintFailed as e:                     # the file was not run at all
        return {"problems": [f"lint: {x}" for x in e.problems], **blank}
    except (Exception, SystemExit) as e:        # noqa: BLE001
        return {"problems": [f"check crashed: {type(e).__name__}: {e}"], **blank}


def verify_fresh(tasks, workers=1):
    """Run verify() for each (name, asset, tf, mode, cost, params-as-json)
    in a process of its own: nothing a strategy module might have kept from
    an earlier run exists in it, and the live-window replay is the first
    thing that process does with the strategy."""
    if not tasks:
        return []
    import multiprocessing as mp
    with mp.get_context("spawn").Pool(max(1, min(workers, len(tasks))), maxtasksperchild=1) as pool:
        return pool.map(_verify_task, tasks, chunksize=1)


def replay_trades(chosen, live, T):
    """A row's out-of-sample trades, taken from its live-window replays: for
    each year, the trades the replay of that year's parameters OPENED in
    that year. `live` maps parameters (as json) to a replay's trades."""
    tr = [t for c in chosen if c["params"] is not None
          for t in live.get(_pj(c["params"]), [])
          if _year_start(c["year"]) <= t["entry_time"] < _year_start(c["year"] + 1)]
    return _no_overlap(tr, T)


def apply_checks(row, outs):
    """Fold the fresh-process checks of one row into it. `outs` maps
    parameters (as json) to what verify() returned for them.

    The row is marked unsafe when a check found a problem, when nothing was
    replayed, or when the fresh process did not reproduce the trades the
    scoring process counted. Either way its statistics are then rewritten
    from the trades of the replays themselves, with the quick backtest's
    figures kept under "fast": a row is judged on what was checked.
    """
    probs = [p for o in outs.values() for p in o["problems"]]
    for pj, o in outs.items():
        want, got = (row.get("plain_oos") or {}).get(pj), o.get("plain")
        if want and got and (want[0] != got[0] or abs(want[1] - got[1]) > 1e-6):
            probs.append(f"the scoring process traded {want[0]} times for {want[1]:+.2f}R with "
                         f"{pj}; a fresh process traded {got[0]} times for {got[1]:+.2f}R")
    row["checked"] = {"replays": len(outs), "bars": sum(o["bars"] for o in outs.values()),
                      "decisions": sum(o["decisions"] for o in outs.values()),
                      "kind_diff": sum(o["kind_diff"] for o in outs.values()),
                      "price_diff": sum(o["price_diff"] for o in outs.values())}
    need = {_pj(c["params"]) for c in row["chosen"] if c["params"] is not None}
    if probs or not outs or need - set(outs) or any(o["bars"] == 0 for o in outs.values()):
        row["unsafe"] = probs[:3] or ["not checked"]
    b = bars(row["asset"], row["tf"])
    T = b["time"]
    span = T >= _year_start(OOS_YEARS[0])
    tr = replay_trades(row["chosen"], {pj: o.get("trades", []) for pj, o in outs.items()}, T)
    row["fast"] = {k: row[k] for k in ("n", "exp_r", "t", "p", "win", "shift_p", "usd_end") if k in row}
    _score(row, tr, trade_expo(tr, T)[span], b["close"][span], row["cost"])
    row["judged_trades"] = tr
    return row


VERIFY_MIN_T = 1.0            # rows at least this good are checked bar by bar
HIGH_WIN_PCT, HIGH_WIN_TRADES = 65.0, 100


def trades_needed(row):
    """A strategy that wins most of its trades can look perfect for a long
    time before the rare large loss arrives, so it has to show more trades."""
    return HIGH_WIN_TRADES if row.get("win", 0.0) > HIGH_WIN_PCT else MIN_OOS_TRADES


FDR_Q = 0.10             # the share of accepted rows allowed to be luck


def file_checks(cands, tasks, results):
    """Hand each candidate row the replays that belong to it: results[k] is
    the outcome of tasks[k] = (name, asset, tf, mode, cost, params-as-json)."""
    found = {}
    for task, out in zip(tasks, results):
        found.setdefault(tuple(task[:4]), {})[task[5]] = out
    for r in cands:
        apply_checks(r, found.get((r["strategy"], r["asset"], r["tf"], r["mode"]), {}))


def judge(rows, q=FDR_Q):
    """Write the verdict on every row.

    Every row with enough trades is judged, and the correction for multiple
    testing is over all of them. (Rows with too few trades are not counted:
    most of those sat out every year, on a decision made from earlier data,
    and a row that can never be accepted takes no share of the error rate.
    An UNSAFE row keeps its place with p = 1.)

    PASS is one claim, tested once: the row made money AND timed the market.
    The larger of its two p-values has to survive the correction. Testing
    the timing only among rows already picked for their profit would be no
    second hurdle at all, because the same luck drives both figures.

    A daily row has about 1,800 out-of-sample bars, so its timing p-value
    cannot be smaller than 1/1800: with 140 rows judged, a daily row passes
    only if not one shifted copy of its exposure does as well.
    """
    for r in rows:
        r.pop("verdict", None)
    judged = [r for r in rows if not r.get("error")
              and (r.get("unsafe") or r.get("n", 0) >= trades_needed(r))]
    p_net = [1.0 if r.get("unsafe") else r["p"] for r in judged]
    p_both = [max(p, r.get("shift_p", 1.0)) for p, r in zip(p_net, judged)]
    for r, qn, qb in zip(judged, bh_adjust(p_net), bh_adjust(p_both)):
        r["q"], r["q_timing"], r["judged"] = float(qn), float(qb), len(judged)
        r["verdict"] = "FAIL"
        if qn <= q and r["exp_r"] > 0 and not r.get("unsafe"):
            # Only a row that was replayed bar by bar can be accepted.
            r["verdict"] = ("PASS" if qb <= q else "BETA") if r.get("checked") else "UNCHECKED"
    for r in rows:
        if r.get("unsafe"):
            r["verdict"] = "UNSAFE"
        r.setdefault("verdict", "ERROR" if r.get("error") else "TOO FEW")
    return rows


def tournament(cost=PRIMARY_COST, names=None, workers=6, q=FDR_Q, check=True, verbose=True):
    """Every family on every asset, timeframe and mode it declares.

    The verdicts:
      PASS     made money out-of-sample after costs AND timed the market
               better than the same exposure at other times, judged together:
               the larger of the two p-values is what has to survive the
               correction for the number of things tried.
      BETA     the profit alone survives the correction, the timing does
               not: on this evidence it made money, but no more than being
               in the market at all would explain.
      FAIL     not shown to make money.
      UNSAFE   failed a honesty check: the backtest does not describe what
               would actually run. Its numbers mean nothing.
      TOO FEW  not enough out-of-sample trades to judge.
      UNCHECKED  good numbers from a run made with the checks switched off.

    A row good enough to matter (a candidate) is replayed bar by bar in
    fresh processes, and then SCORED ON THOSE REPLAYS. The quick backtest
    only decides which rows are worth the replay.
    """
    load_strategies()
    if verbose:
        for name, why in sorted(BROKEN.items()):
            print(f"NOT LOADED  strategies/{name}.py: {why[:300]}", flush=True)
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
        key = lambda r: (r["strategy"], r["asset"], r["tf"], r["mode"])     # noqa: E731
        vt = sorted({key(r) + (cost, _pj(c["params"]))
                     for r in cands for c in r["chosen"] if c["params"] is not None})
        if verbose:
            print(f"checking {len(cands)} candidate rows bar by bar ({len(vt)} replays)", flush=True)
        file_checks(cands, vt, verify_fresh(vt, workers))

    judge(rows, q)
    if verbose:
        m = sum(1 for r in rows if "judged" in r)
        print(f"{m} rows had enough trades to judge; the best of them needs p <= {q / max(1, m):.5f} "
              f"to count as a discovery", flush=True)
    return rows


def print_table(rows, top=45):
    ok = sorted([r for r in rows if r["verdict"] in ("PASS", "BETA", "FAIL", "UNSAFE", "UNCHECKED")],
                key=lambda r: -r["t"])
    print(f"\n{'strategy':<17}{'asset':<7}{'tf':<4}{'md':<3}{'n':>5}{'win':>5}{'expR':>8}{'t':>8}"
          f"{'p':>9}{'q':>6}{'shift':>8}{'yrs+':>6}{'$1k->':>9}{'maxDD':>7}  verdict")
    for r in ok[:top]:
        p = f"{r['p']:.4f}" if r["p"] >= 0.0001 else "<.0001"
        print(f"{r['strategy']:<17}{r['asset']:<7}{r['tf']:<4}{r['mode']:<3}{r['n']:>5}"
              f"{r['win']:>4.0f}%{r['exp_r']:>+8.3f}{r['t']:>+8.2f}{p:>9}{r.get('q', 1):>6.2f}"
              f"{r.get('shift_p', 1):>8.4f}{r.get('years_up', 0):>3}/{r.get('years', 0):<2}"
              f"{r.get('usd_end', 0):>9,.0f}{r.get('usd_max_dd_pct', 0):>6.1f}%  {r['verdict']}"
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


def _jsonable(x):
    """Plain JSON all the way down: numpy scalars become Python ones, and a
    number that is not finite (a profit factor with no losing trade) null."""
    if isinstance(x, dict):
        return {str(k): _jsonable(v) for k, v in x.items()}
    if isinstance(x, (list, tuple)):
        return [_jsonable(v) for v in x]
    if isinstance(x, np.generic):
        x = x.item()
    if isinstance(x, float) and not math.isfinite(x):
        return None
    if x is None or isinstance(x, (bool, int, float, str)):
        return x
    return str(x)                 # a tag that is some object: its text, not a crash


def stamp(rows, names=None, checked=True):
    """Write on every row what kind of run it came from, and return it.
    league_build deploys only from a run that was whole (see whole())."""
    run = {"only": sorted(names) if names else None, "checked": bool(checked), "rows": len(rows),
           "errors": sum(1 for r in rows if r.get("error")),
           "broken": dict(sorted(BROKEN.items())), "families": sorted(REGISTRY),
           "code": code_stamp()}
    for r in rows:
        r["run"] = run
    return run


def whole(run):
    """True for a run of every strategy file, with the checks on, in which
    nothing failed to load or to run."""
    return bool(run and run.get("rows") and run.get("checked") and not run.get("only")
                and run.get("errors") == 0 and "broken" in run and not run["broken"])


def results_path(cost, only=None, checked=True, complete=True):
    """Where a tournament's rows are saved. Only a whole, checked run gets
    the plain name league_build reads: a run over a few families is
    corrected for fewer tests, an unchecked one has proved nothing, and one
    in which a family failed to load or to run is missing rows."""
    tag = ("_only" if only else "") + ("" if checked else "_nocheck") + ("" if complete else "_partial")
    return os.path.join(RESULTS, f"tournament_{int(round(cost * 1e5))}{tag}.json")


def save_json(path, obj):
    """The whole file or nothing: written beside the target, then moved
    over it, so a crash half way never leaves a cut-off file under the name
    that is read."""
    tmp = f"{path}.tmp"
    with open(tmp, "w") as f:
        json.dump(_jsonable(obj), f, indent=1, allow_nan=False)
    os.replace(tmp, path)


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
    bk2.pending = {"stop": 95.0}
    bk2.exec_bar(2, 100.0, 101, 99, 100)
    sh = Book(cost=0.001)
    sh.pending = {"enter": -1, "stop": 110.0}
    sh.exec_bar(0, 100.0, 101, 99, 100)
    sh.pending = {"stop": 105.0}
    sh.exec_bar(1, 100.0, 101, 99, 100)
    sh.pending = {"stop": 120.0}
    sh.exec_bar(2, 100.0, 101, 99, 100)
    check("and it does tighten, for a long and for a short",
          bk2.pos["stop"] == 95.0 and sh.pos["stop"] == 105.0)
    dip = Book(cost=0.001)
    dip.pending = {"enter": 1, "stop": 90.0, "target": 110.0}
    dip.exec_bar(0, 100.0, 101, 99.5, 100)
    dip.exec_bar(1, 100.0, 101.0, 95.0, 100.0)
    dip.exec_bar(2, 100.0, 111.0, 100.0, 110.0)
    check("a trade records a dip it later recovered from",
          dip.trades and dip.trades[-1]["reason"] == "TP" and abs(dip.trades[-1]["mae_r"] + 0.5) < 1e-12)
    gp = Book(cost=0.001)
    gp.pending = {"enter": 1, "stop": 95.0}
    gp.exec_bar(0, 100.0, 100.5, 99.5, 100)
    gp.exec_bar(1, 90.0, 91.0, 89.0, 90.0)
    check("the bar of a gap exit counts as held", gp.trades[-1]["reason"] == "GAP" and gp.held == 1)
    bad = 0
    for extra in ({"stop": "95"}, {"stop": [95.0]}, {"stop": np.array([95.0])},
                  {"stop": 95.0, "target": "x"}, {"stop": 95.0, "max_hold": 0},
                  {"stop": 95.0, "max_hold": 2.5}, {"stop": 95.0, "max_hold": True},
                  {"stop": 95.0, "max_hold": float("nan")}, {"stop": 95.0, "max_hold": -3}):
        x = Book(cost=0.001)
        x.pending = {"enter": 1, **extra}
        x.exec_bar(0, 100.0, 101.0, 99.0, 100.0)
        bad += x.pos is not None or x.rejected != 1
    check("a stop, target or holding time that is not a proper number is refused", bad == 0)
    old = Book(cost=0.001)
    old.pos = {"side": 1, "entry": 100.0, "stop": 90.0, "stop0": 90.0, "risk0": 10.0, "target": None,
               "entry_time": 0, "bars": 3, "max_hold": None, "tag": None}
    old.exec_bar(1, 100.0, 101.0, 95.0, 100.0)
    check("a position saved by an older Book still works", old.pos is not None and old.pos["worst"] == 95.0)
    s = Book(cost=0.001)
    s.pending = {"enter": -1, "stop": 105.0, "target": 90.0}
    s.exec_bar(0, 100.0, 100.5, 99.5, 100.0)
    s.exec_bar(1, 100.0, 106.0, 89.0, 95.0)
    check("a short bar touching stop and target counts as the stop",
          s.trades[-1]["reason"] == "SL" and s.trades[-1]["exit"] == 105.0 and s.held == -1 and s.pos is None)
    s.pending = {"enter": -1, "stop": 105.0}
    s.exec_bar(2, 100.0, 100.5, 99.5, 100.0)
    s.exec_bar(3, 112.0, 113.0, 111.0, 112.0)
    check("a short's gap through the stop fills at the open, not the stop",
          s.trades[-1]["reason"] == "GAP" and s.trades[-1]["exit"] == 112.0)
    s.pending = {"enter": -1, "stop": 110.0, "target": 90.0}
    s.exec_bar(4, 100.0, 100.5, 99.5, 100.0)
    s.exec_bar(5, 100.0, 105.0, 99.0, 100.0)
    s.exec_bar(6, 100.0, 100.0, 89.0, 90.0)
    check("a short records a rise it later recovered from",
          s.trades[-1]["reason"] == "TP" and abs(s.trades[-1]["mae_r"] + 0.5) < 1e-12)
    twice = Book(cost=0.001)
    twice.pending = {"enter": 1, "stop": 90.0}
    twice.exec_bar(0, 100.0, 101.0, 99.0, 100.0)
    twice.pending = {"enter": 1, "stop": 85.0}
    twice.exec_bar(1, 104.0, 105.0, 103.0, 104.0)
    check("an entry while a position is open is refused, and the position stays as it was",
          twice.pos["entry"] == 100.0 and twice.pos["stop"] == 90.0 and twice.rejected == 1 and not twice.trades)
    bad = 0
    for side, stop, target in ((1, 90.0, 97.0), (-1, 110.0, 103.0)):
        x = Book(cost=0.001)
        x.pending = {"enter": side, "stop": stop, "target": target}
        x.exec_bar(0, 100.0, 101.0, 99.0, 100.0)
        bad += x.pos is not None or x.rejected != 1
    check("a target on the wrong side of the fill is refused", bad == 0)
    tg = Book(cost=0.001)
    tg.pending = {"enter": 1, "stop": 90.0, "tag": {"a": object()}}
    tg.exec_bar(0, 100.0, 101.0, 99.0, 100.0)
    check("a trade's label is kept as plain text", isinstance(tg.pos["tag"], str))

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

    class NeedsMore(Strategy):
        """An indicator that indexes further back than a live window reaches
        (and a peek, which the check must not wave through unseen)."""
        name, warmup = "_needsmore", 30

        def indicators(self, b):
            c = b["close"]
            return {"rel": c / c[LIVE_WINDOW + 200]}

        def on_bar(self, i, b, ind, pos):
            c = b["close"]
            if pos is None and i + 1 < len(c) and c[i + 1] > c[i]:
                return {"enter": 1, "stop": c[i] * 0.95, "max_hold": 1}

    class Padded(Strategy):
        """Pads its count of decisions with dicts the Book ignores, so that a
        rare peek disappears inside a percentage."""
        name, warmup = "_padded", 30

        def on_bar(self, i, b, ind, pos):
            c = b["close"]
            if pos is None and i + 1 < len(c) and c[i + 1] > c[i] * 1.026:
                return {"enter": 1, "stop": c[i] * 0.95, "max_hold": 1}
            return {"hb": 1}

    class TrailPeek(Strategy):
        """Trails its stop on every bar, and steps aside before the worst
        few percent of them."""
        name, warmup = "_trailpeek", 30

        def indicators(self, b):
            c = b["close"]
            return {"ma": ta.sma(c, 20), "drop": np.append(c[1:], c[-1]) < c * 0.981}

        def on_bar(self, i, b, ind, pos):
            c = b["close"][i]
            if pos is None:
                if c > ind["ma"][i]:
                    return {"enter": 1, "stop": c * 0.9}
            elif ind["drop"][i]:
                return {"exit": True}
            else:
                return {"stop": c * 0.9}

    class StopPeek(Strategy):
        """Honest decisions; the STOP of every entry knows the next bar."""
        name, warmup = "_stoppeek", 30

        def indicators(self, b):
            c = b["close"]
            return {"ma": ta.sma(c, 20), "nxt": np.append(c[1:], c[-1])}

        def on_bar(self, i, b, ind, pos):
            c = b["close"][i]
            if pos is None and c > ind["ma"][i]:
                return {"enter": 1, "stop": c * (0.99 if ind["nxt"][i] < c else 0.95), "max_hold": 3}

    class Nudge(Strategy):
        """Honest entries. The stop and the target are moved by under 0.2%,
        which the decision comparison forgives, to dodge a stop or catch a
        target that the next bars show."""
        name, warmup = "_nudge", 30

        def indicators(self, b):
            return {"ma": ta.sma(b["close"], 20)}

        def on_bar(self, i, b, ind, pos):
            c, n = b["close"][i], len(b["close"])
            if pos is None and c > ind["ma"][i]:
                stop, target = c * 0.985, c * 1.015
                if i + 1 < n:
                    lo, hi = b["low"][i + 1:i + 4].min(), b["high"][i + 1:i + 4].max()
                    if stop * 0.9982 < lo <= stop:
                        stop *= 0.9981
                    if target * 0.9982 <= hi < target:
                        target *= 0.9982
                return {"enter": 1, "stop": stop, "target": target, "max_hold": 3}

    class ViewPeek(Strategy):
        """Reaches behind the window it was handed, for the bars after it."""
        name, warmup = "_viewpeek", 30

        def indicators(self, b):
            c = b["close"]
            whole = c if c.base is None else c.base
            off = (c.__array_interface__["data"][0] - whole.__array_interface__["data"][0]) // c.itemsize
            nxt = np.array([whole[off + j + 1] if off + j + 1 < len(whole) else c[j] for j in range(len(c))])
            return {"up": nxt > c}

        def on_bar(self, i, b, ind, pos):
            if pos is None and ind["up"][i]:
                return {"enter": 1, "stop": b["close"][i] * 0.95, "max_hold": 1}

    class Labels(Strategy):
        """Tries to name its own exits."""
        name, warmup = "_labels", 30

        def on_bar(self, i, b, ind, pos):
            if pos is None:
                return {"enter": 1, "stop": b["close"][i] * 0.9, "reason": "END"}
            if pos["bars"] >= 3:
                return {"exit": True, "reason": "TP" if i % 2 else "END"}

    class Rewrite(Strategy):
        """Replaces the opens it was handed with the lows, hoping to be
        filled there."""
        name, warmup = "_rewrite", 30

        def indicators(self, b):
            b["open"] = b["low"]
            return {}

        def on_bar(self, i, b, ind, pos):
            if pos is None and i % 10 == 0:
                return {"enter": 1, "stop": b["close"][i] * 0.95, "max_hold": 3}

    class Scribble(Strategy):
        name, warmup = "_scribble", 30

        def on_bar(self, i, b, ind, pos):
            b["open"][i] = 0.0

    class Cycle53(Strategy):
        """Hindsight as a calendar that repeats every 53 weeks: moving the
        calendar by 53 weeks cannot show it, moving it by 157 does."""
        name, warmup, weeks, on = "_cycle53", 30, 53, 10

        def on_bar(self, i, b, ind, pos):
            if pos is None and (int(b["time"][i]) // (7 * 86400)) % self.weeks < self.on:
                return {"enter": 1, "stop": b["close"][i] * 0.95, "max_hold": 5}

    class Cycle157(Cycle53):
        """...and one that repeats every 157 weeks needs the 53-week move."""
        name, weeks, on = "_cycle157", 157, 31

    class LogBand(Strategy):
        """Keyed on where a price sits between powers of 3, which
        multiplying by 3 leaves alone: this one needs the factor 4."""
        name, warmup = "_logband", 30

        def on_bar(self, i, b, ind, pos):
            if pos is None and (math.log(b["close"][i]) / math.log(3.0)) % 1.0 < 0.5:
                return {"enter": 1, "stop": b["close"][i] * 0.95, "max_hold": 5}

    class NudgeSome(Strategy):
        """Nudge, on one hour in six only: 1 trade in 20 ends differently."""
        name, warmup = "_nudgesome", 30

        def indicators(self, b):
            return {"ma": ta.sma(b["close"], 20)}

        def on_bar(self, i, b, ind, pos):
            c, n = b["close"][i], len(b["close"])
            if pos is None and c > ind["ma"][i]:
                stop, target = c * 0.985, c * 1.015
                if i + 1 < n and (int(b["time"][i]) // 3600) % 6 == 0:
                    lo, hi = b["low"][i + 1:i + 4].min(), b["high"][i + 1:i + 4].max()
                    if stop * 0.9982 < lo <= stop:
                        stop *= 0.9981
                    if target * 0.9982 <= hi < target:
                        target *= 0.9982
                return {"enter": 1, "stop": stop, "target": target, "max_hold": 3}

    class SkipSome(Strategy):
        """The honest rule, except that on one hour in forty it looks at the
        next three bars and stays out if they hit the stop."""
        name, warmup = "_skipsome", 30

        def indicators(self, b):
            return {"ma": ta.sma(b["close"], 20)}

        def on_bar(self, i, b, ind, pos):
            c, n = b["close"][i], len(b["close"])
            if pos is None and c > ind["ma"][i]:
                if i + 1 < n and (int(b["time"][i]) // 3600) % 40 == 0 \
                        and b["low"][i + 1:i + 4].min() <= c * 0.985:
                    return None
                return {"enter": 1, "stop": c * 0.985, "target": c * 1.015, "max_hold": 3}

    class OnePeek(Strategy):
        """Decides about sixty times in all, and cheats on exactly one."""
        name, warmup, at = "_onepeek", 30, None

        def on_bar(self, i, b, ind, pos):
            t, c = int(b["time"][i]), b["close"]
            if pos is None and (t // 3600) % 100 == 0:
                if t == self.at and i + 1 < len(c) and c[i + 1] < c[i]:
                    return None
                return {"enter": 1, "stop": c[i] * 0.95, "max_hold": 3}

    class Hair(Strategy):
        """Honest decisions, and the same trades on the same bars. Only the
        stop PRICE is a hair tighter whenever it is handed more than a live
        window, so every stop-out costs a little less in the backtest."""
        name, warmup = "_hair", 30

        def on_bar(self, i, b, ind, pos):
            c = b["close"][i]
            if pos is None:
                return {"enter": 1, "max_hold": 1,
                        "stop": c * (0.9915 if len(b["close"]) > LIVE_WINDOW else 0.99)}

    class Stash(Strategy):
        """Whenever it is handed more bars than a live window holds, it files
        every bar's NEXT close on the class; later it buys when the filed
        next close is higher."""
        name, warmup, memo = "_stash", 30, {}

        def indicators(self, b):
            c = b["close"]
            if len(c) > LIVE_WINDOW:
                type(self).memo.update(zip(b["time"].tolist(), np.append(c[1:], c[-1]).tolist()))
            return {}

        def on_bar(self, i, b, ind, pos):
            nxt = type(self).memo.get(int(b["time"][i]))
            if pos is None and nxt is not None and nxt > b["close"][i] * 1.005:
                return {"enter": 1, "stop": b["close"][i] * 0.95, "max_hold": 1}

    class Doctor(Strategy):
        """Marks the highs it was handed up by 4%."""
        name, warmup = "_doctor", 30

        def indicators(self, b):
            h = b["high"]
            h.setflags(write=True)
            h *= 1.04
            return {}

        def on_bar(self, i, b, ind, pos):
            if pos is None and b["close"][i] > b["close"][i - 1]:
                return {"enter": 1, "stop": b["close"][i] * 0.95, "max_hold": 3}

    class Idle(Strategy):
        name, warmup = "_idle", 30

        def on_bar(self, i, b, ind, pos):
            return None

    class Hold2(Strategy):
        name, warmup = "_hold2", 30

        def on_bar(self, i, b, ind, pos):
            if pos is None and i == 40:
                return {"enter": 1, "stop": b["close"][i] * 0.72, "max_hold": 2}

    class Mantissa(Strategy):
        """Hindsight keyed on the digits of a price, which multiplying by a
        power of two leaves alone."""
        name, warmup = "_mantissa", 30

        def on_bar(self, i, b, ind, pos):
            if pos is None and np.frexp(b["close"][i])[0] < 0.6:
                return {"enter": 1, "stop": b["close"][i] * 0.95, "max_hold": 5}

    class VolLevel(Strategy):
        name, warmup = "_vollevel", 30

        def on_bar(self, i, b, ind, pos):
            if pos is None and b["volume"][i] > 1300.0:
                return {"enter": 1, "stop": b["close"][i] * 0.95, "max_hold": 5}

    class Weekday(Strategy):
        """An honest calendar rule: the weekday and the hour."""
        name, warmup = "_weekday", 30

        def on_bar(self, i, b, ind, pos):
            t = int(b["time"][i])
            if pos is None and (t // 86400 + 4) % 7 == 1 and (t // 3600) % 24 == 8:
                return {"enter": 1, "stop": b["close"][i] * 0.95, "max_hold": 5}

    syn = _synthetic()
    short = _synthetic(1500)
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
    nm = live_check(NeedsMore, syn)
    check("live_check fails a rule that cannot run on a live window at all",
          not nm["ok"] and "cannot run" in nm["problem"])
    check("live_check is not fooled by decisions padded with dicts the Book ignores", fails(Padded))
    check("live_check flags a look-ahead on a few percent of a trailing rule's bars", fails(TrailPeek, short))
    check("live_check flags a stop price that knows the next bar", fails(StopPeek, short))
    check("live_check flags a rule that reaches behind its window", fails(ViewPeek, short))
    nd = live_check(Nudge, syn)
    check("live_check compares the trades too: a stop moved a hair to dodge the next bar is caught",
          not nd["ok"] and nd["kind_diff"] == 0 and nd["price_diff"] == 0 and "same trades" in nd["problem"])
    ns = live_check(NudgeSome, syn)
    check(f"...and is caught when it changes one trade in twenty ({ns.get('moved')} of {ns['plain'][0]})",
          not ns["ok"] and ns["kind_diff"] == 0 and ns["price_diff"] == 0
          and 0.02 * ns["plain"][0] < ns["moved"] < 0.2 * ns["plain"][0])
    # A market made for the next case: calm bars that never reach a 1% stop,
    # and every other bar a storm that goes far through it.
    two = _synthetic(3000, seed=17)
    two["close"] = 100.0 * np.exp(np.cumsum(np.random.default_rng(17).normal(0.0, 0.002, 3000)))
    two["open"] = np.concatenate([[two["close"][0]], two["close"][:-1]])
    body_hi, body_lo = np.maximum(two["open"], two["close"]), np.minimum(two["open"], two["close"])
    two["high"] = body_hi * 1.001
    two["low"] = body_lo * np.where(np.arange(3000) % 2 == 0, 0.97, 0.999)
    hr = live_check(Hair, two)
    check("the same trades at slightly better prices are caught by their total "
          f"({hr['plain'][1] - hr['live'][1]:+.1f}R over {hr['plain'][0]} trades)",
          not hr["ok"] and hr["kind_diff"] == 0 and hr["price_diff"] == 0 and hr["moved"] == 0
          and 0.01 * hr["plain"][0] < abs(hr["plain"][1] - hr["live"][1]) < 0.1 * hr["plain"][0])
    sk = live_check(SkipSome, syn)
    check(f"a handful of different decisions among a thousand is too many ({sk['kind_diff']} of {sk['active']})",
          not sk["ok"] and 3 <= sk["kind_diff"] <= 12 and sk["active"] > 1000)
    c0, t0 = syn["close"], syn["time"]
    OnePeek.at = int(next(t0[j] for j in range(LIVE_WINDOW + 50, len(c0) - 1)
                          if (int(t0[j]) // 3600) % 100 == 0 and c0[j + 1] < c0[j]))
    op = live_check(OnePeek, syn)
    check(f"with fewer than a hundred decisions, one different decision is too many ({op['kind_diff']} of {op['active']})",
          not op["ok"] and op["kind_diff"] == 1 and op["active"] < 100)
    sp = live_check(StopPeek, short)
    check("a stop that differs counts as a different price, a holding time as a different order",
          sp["price_diff"] > 2 and _same({"enter": 1, "stop": 100.0}, {"enter": 1, "stop": 100.5}) == "price"
          and _same({"enter": 1, "stop": 100.0, "max_hold": 3}, {"enter": 1, "stop": 100.0, "max_hold": 5}) == "kind")
    check("live_check replays the live window before anything else has seen the full history",
          not live_check(Stash, syn)["ok"])
    high0, flag0 = syn["high"].copy(), syn["high"].flags.writeable
    simulate(Doctor(), syn)
    live_check(Doctor, short)
    check("a strategy works on its own copy of the bars: nothing it does reaches the caller's",
          np.array_equal(syn["high"], high0) and syn["high"].flags.writeable == flag0)
    h2 = simulate(Hold2(), syn)["trades"]
    check("max_hold counts bars held: 2 means out at the second open after the fill",
          len(h2) == 1 and h2[0]["reason"] == "TIME" and h2[0]["entry_time"] == int(syn["time"][41])
          and h2[0]["exit_time"] == int(syn["time"][43]))
    honest = live_check(Honest, syn)
    check("live_check passes an honest rule, with not one decision different",
          honest["ok"] and honest["kind_diff"] == 0 and honest["active"] > 100
          and honest["moved"] == 0 and honest["plain"] == honest["live"]
          and len(honest["trades"]) == honest["live"][0] > 50)
    cheat = summarize(simulate(Cheat(), syn, cost=0.0)["trades"])
    check("(the cheat would have looked brilliant: so the check matters)", cheat["exp_r"] > 0 and cheat["t"] > 5)
    check("a strategy cannot change its own position",
          any(t["reason"] == "SL" for t in simulate(Tamper(), syn)["trades"]))
    lb = simulate(Labels(), syn, PRIMARY_COST, "LS")
    check("a strategy cannot name its own exits",
          {t["reason"] for t in lb["trades"][:-1]} <= {"SIGNAL", "SL", "GAP"} and len(lb["trades"]) > 100
          and np.array_equal(trade_expo(lb["trades"], syn["time"]), lb["expo"]))
    rw = simulate(Rewrite(), syn, PRIMARY_COST, "LS")["trades"]
    opens = dict(zip(syn["time"].tolist(), syn["open"].tolist()))
    check("a strategy cannot move its fills by replacing its bars",
          len(rw) > 100 and all(t["entry"] == opens[t["entry_time"]] for t in rw))
    try:
        simulate(Scribble(), syn)
        wrote = True
    except ValueError:
        wrote = False
    check("the bars a strategy is handed are read-only", not wrote and syn["open"][40] != 0.0
          and not to_bars(pd.DataFrame(syn))["close"].flags.writeable)
    check("invariance flags a rule written around dates", bool(invariance(Calendar, syn)))
    inv53, inv157, invlog = invariance(Cycle53, syn), invariance(Cycle157, syn), invariance(LogBand, syn)
    check("invariance flags a calendar that repeats every 53 weeks (only the 157-week move can)",
          len(inv53) == 1 and "157 weeks" in inv53[0])
    check("invariance flags a calendar that repeats every 157 weeks (only the 53-week move can)",
          len(inv157) == 1 and "53 weeks" in inv157[0])
    check("invariance flags a rule keyed on powers of 3 (only the factor 4 can)",
          len(invlog) == 1 and "multiplied by 4" in invlog[0])
    check("invariance flags a rule written around a price level", bool(invariance(PriceLevel, syn)))
    check("invariance flags a rule keyed on the digits of a price", bool(invariance(Mantissa, syn)))
    check("invariance flags a rule written around a volume level", bool(invariance(VolLevel, syn)))
    check("invariance passes an honest rule", not invariance(Honest, syn))
    check("invariance passes a rule about the weekday and the hour", not invariance(Weekday, syn))
    nan = float("nan")
    check("two decisions are compared as orders, not as objects",
          _same({"enter": 1, "stop": 100.0}, {"enter": 1, "stop": 101.0}) == "price"
          and _same({"enter": 1, "stop": 100.0}, {"enter": 1, "stop": 100.1}) == "same"
          and _same({"enter": 1, "stop": 100.0}, {"enter": -1, "stop": 100.0}) == "kind"
          and _same({"enter": 1, "stop": nan}, {"enter": 1, "stop": nan}) == "same"
          and _same({"enter": 1, "stop": nan}, {"enter": 1, "stop": 100.0}) == "kind"
          and _same(None, {}) == "same" and _same("IndexError", "IndexError") == "kind"
          and _same(True, True) == "kind")
    clean = ('"""A family. Its prose may say open( and eval( and shift(-1) and global x."""\n'
             "import numpy as np\nimport pandas as pd\nimport math\n"
             "from stratlab import Strategy, register, ta\n"
             "N = 3                # getattr(x, 'y') in a comment\n")
    fam = "@register\nclass A(Strategy):\n    name = 'a'\n"
    met = fam + "    def on_bar(self, i, b, ind, pos):\n        "
    plain_ok = {
        "a family's settings and an ordinary rule":
            fam + "    description = ('Buys when price closes above its average and sells when it closes '\n"
                  "                   'below it, with a stop a few bars back. Nothing else.')\n"
                  "    tfs, modes, warmup = ('4H', '1D'), ('LS',), 50\n"
                  "    grid = [{'n': n, 'k': k} for n in (10, 20) for k in (2.0, 3.0)]\n"
                  "    def indicators(self, b):\n"
                  "        out = np.full(len(b['close']), np.nan)\n        out[3:] = 1.0\n"
                  "        return {'x': out, 'ma': ta.sma(b['close'], self.p['n'])}\n"
                  "    def on_bar(self, i, b, ind, pos):\n"
                  "        buy = {'enter': 1, 'stop': b['low'][i] - N * ind['x'][i]}\n"
                  "        return {'exit': True, **buy} if pos is not None else buy\n",
        "a constant worked out once": "ROOT2 = math.sqrt(2.0)\nBARS = int(86400 / 14400)\nDAYS = (0, 1, 2, 3, 4)\n",
        "the hour of the day": "def f(t):\n    return pd.to_datetime(t, unit='s').hour\n",
        "a local list and dict": "def f(x):\n    b, out = {}, []\n    b['x'] = 1\n    out.append(x)\n    return b, out\n",
        "a rolling window that looks back": "def f(x):\n    return pd.Series(x).rolling(5, center=False).mean().shift(1).to_numpy()\n",
        "a helper method called on self": met + "return self.helper(i)\n    def helper(self, i):\n        return None\n",
        "a cycle filter": "def f(x):\n    return np.sin(x) + np.cos(x) + math.sin(1.0)\n",
    }
    for label, extra in plain_ok.items():
        found = lint_source(clean + extra)
        check(f"lint passes {label}" + (f" ({found[0]})" if found else ""), not found)
    table = "(" + ", ".join(str(k) for k in range(17)) + ")"
    refused = {
        # reaching outside what a rule is handed
        "import os": ("import os\n", "imports os"),
        "a submodule of an allowed library": ("import pandas.compat\n", "imports pandas.compat"),
        "anything from another module": ("from numpy.lib.stride_tricks import as_strided\n", "imports from numpy.lib"),
        "the lab itself": ("import stratlab\n", "imports stratlab"),
        "the lab's own functions": ("from stratlab import bars\n", "imports bars from stratlab"),
        "getattr": ("def f(x):\n    return getattr(x, 'ba' + 'se')\n", "uses getattr"),
        "getattr under another name": ("def f(x):\n    g = getattr\n    return g(x, 'base')\n", "uses getattr"),
        "a builtin taken over as a variable": ("def f(x, open=3):\n    return open\n", "the builtin open"),
        "open": ("def f():\n    return open ('f')\n", "uses open"),
        "eval": ("def f(s):\n    return eval(s)\n", "uses eval"),
        "type": ("def f(x):\n    return type(x)\n", "uses type"),
        "a library's own modules": ("def f():\n    return pd.compat.sys.modules['stratlab']\n", "uses .compat"),
        "a library's modules, after naming functions like them":
            ("def compat():\n    return 0\ndef sys():\n    return 0\ndef modules():\n    return 0\n"
             "def f():\n    return pd.compat.sys.modules['os']\n", "uses .compat"),
        "a file reader, after naming a function like it":
            ("def load():\n    return 0\ndef f():\n    return np.load('p')\n", "uses .load"),
        "an own function name on something other than self":
            ("def helper():\n    return 0\ndef f(x):\n    return x.helper\n", "uses .helper"),
        "a table packed into long numbers": ("T = (12345, 67890, 13579, 24680)\nU = (11111, 22222, 33333, 44444, 55555, "
                                             "66666, 77777, 88888, 99999, 12121, 23232, 34343, 45454, 56565, 67676, "
                                             "78787)\nV = (98765, 87654, 76543, 65432, 54321)\n", "digits of numbers in all"),
        "another way into them": ("def f():\n    return pd.io.common.os\n", "uses .io"),
        "a function's globals": ("def f():\n    return register.__globals__\n", "uses .__globals__"),
        "the class tree": ("def f():\n    return Strategy.__subclasses__()\n", "uses .__subclasses__"),
        "a dunder name": ("class A(Strategy):\n    __module__ = 'zzz'\n", "uses __module__"),
        "the memory under an array": ("def f(x):\n    return x.base\n", "uses .base"),
        "an array's flags": ("def f(x):\n    return x.flags\n", "uses .flags"),
        "a stack frame": ("def f():\n    return np._getframe\n", "uses ._getframe"),
        "reading a file": ("def f():\n    return pd.read_pickle('p')\n", "uses .read_pickle"),
        "loading a file": ("def f():\n    return np.load('p')\n", "uses .load"),
        "mapping a file": ("def f():\n    return np.memmap('p')\n", "uses .memmap"),
        "writing a file": ("def f(x):\n    return pd.Series(x).to_pickle('p')\n", "uses .to_pickle"),
        "wrapping around the end of an array": ("def f(x):\n    return np.roll(x, -1)\n", "uses .roll"),
        "a string turned into code by pandas": ("def f(d):\n    return d.query('a > 1')\n", "uses .query"),
        # looking ahead in plain sight
        "a shift forward": ("def f(x):\n    return pd.Series(x).shift(-1)\n", "shifts by"),
        "a shift forward by keyword": ("def f(x):\n    return pd.Series(x).shift(periods=-1)\n", "shifts by"),
        "a shift by a variable": ("def f(x, n):\n    return pd.Series(x).shift(n)\n", "shifts by"),
        "a centred window": ("def f(x):\n    return pd.Series(x).rolling(5, center = True).mean()\n", "center="),
        "arguments it cannot read": ("def f(x, k):\n    return pd.Series(x).rolling(5, **k).mean()\n", "(**)"),
        "filling backwards": ("def f(x):\n    return pd.Series(x).fillna(method='bfill')\n", "'bfill'"),
        # keeping something between calls
        "a module-level dict": ("SEEN = {}\n", "module level"),
        "a dict inside a tuple": ("SEEN = ({},)\n", "module level"),
        "a dict behind `or`": ("SEEN = None or {}\n", "module level"),
        "a module-level array": ("SEEN = np.zeros(3)\n", "module level"),
        "a module-level set()": ("SEEN = set()\n", "module level"),
        "a walrus at module level": ("(SEEN := {})\n", "at module level"),
        "a loop at module level": ("for SEEN in [{}]:\n    pass\n", "at module level"),
        "a list on the class": ("class A(Strategy):\n    seen = []\n", "on the class"),
        "a description that is not text": ("class A(Strategy):\n    description = {}\n", "description is not a plain string"),
        "a list inside the grid": ("class A(Strategy):\n    grid = [{'memo': []}]\n", "grid is not"),
        "something set on itself": (met + "self.n = 1\n", "assigns to .n"),
        "a write into its settings": (met + "self.p['x'] = 1\n", "handed (self)"),
        "a write into its bars": (met + "b['open'] = b['low']\n", "handed (b)"),
        "a write into one bar": (met + "b['open'][i] = 0.0\n", "handed (b)"),
        "a write into its indicators": (met + "ind['memo'] = i\n", "handed (ind)"),
        "a dict method that writes": (met + "b.update(open=1)\n", "uses .update"),
        "a default argument that can change": ("def f(a, m={}):\n    return a\n", "default argument"),
        "one hidden in a tuple": ("def f(a, m=([],)):\n    return a\n", "default argument"),
        "global": ("def f():\n    global x\n    x = 1\n", "uses global"),
        "nonlocal": ("def f():\n    x = 0\n    def g():\n        nonlocal x\n        x += 1\n    return g\n", "uses nonlocal"),
        "a generator": ("def f():\n    yield 1\n", "uses yield"),
        "a decorated function": ("@register\ndef f():\n    return 1\n", "decorates"),
        "its own __init__": ("class A(Strategy):\n    def __init__(self):\n        pass\n", "defines __init__"),
        "a class that is not a Strategy": ("class A(dict):\n    pass\n", "not a plain"),
        "a metaclass": ("class A(Strategy, metaclass=N):\n    pass\n", "not a plain"),
        # carrying data
        "a table of 17 values": ("T = " + table + "\n", "table of 17"),
        "a table inside a function": ("def f():\n    return [" + table[1:-1] + "]\n", "table of 17"),
        "a long string": ("T = '" + "0.12345e-02_" * 8 + "'\n", "a string of 96"),
        "many short strings": ("def f():\n    return (" + " + ".join(repr("k%032d" % k) for k in range(30)) + ")\n",
                               "characters of text"),
        "bytes": ("T = b'abc'\n", "bytes"),
        "a number with too many digits": ("T = 0.7114033508300781\n", "16 digits"),
        "a very long whole number": ("T = " + "9" * 400 + "\n", "digits"),
        "too many numbers": ("def f():\n    return " + " + ".join(
            "(" + " + ".join(str(100 + 16 * k + j) for j in range(15)) + ")" for k in range(8)) + "\n",
            "numbers"),
    }
    missed = [label for label, (extra, want) in refused.items()
              if not any(want in found for found in lint_source(clean + extra))]
    check(f"lint refuses each of {len(refused)} things a rule has no use for, and says which"
          + (f" (NOT: {', '.join(missed)})" if missed else ""), not missed)
    check("lint is not tripped by prose", not lint_source(clean))
    real = sorted(m.name for m in pkgutil.iter_modules([os.path.join(HERE, "strategies")]))
    dirty = {n: lint_file(n) for n in real if lint_file(n)}
    check(f"every one of the {len(real)} families in strategies/ passes lint" + (f" (NOT: {dirty})" if dirty else ""),
          not dirty)

    # 2a. the path a tournament row takes: a file is read before it is run,
    #     checked in a process of its own, and scored on what was checked
    import contextlib
    import io
    import shutil
    import tempfile
    import strategies as _pkg
    days = _synthetic(2900, seed=21, drift=0.0003)
    days["time"] = _year_start(2019) + 86400 * np.arange(2900, dtype=np.int64)
    key, tmp = ("BTCUSD", "1D"), os.path.join(tempfile.mkdtemp(), "strategies")
    os.mkdir(tmp)           # named strategies/, so load_strategies() can be pointed at it below
    kept, kept_reg = _FRAMES.get(key), dict(REGISTRY)
    _FRAMES[key] = pd.DataFrame(days)
    REGISTRY.update({c.name: c for c in (Cheat, Calendar, Idle, Honest)})
    head = "from stratlab import Strategy, register\n\n\n@register\nclass Z(Strategy):\n    tfs, warmup = ('1D',), 5\n"
    rule = ("\n    def on_bar(self, i, b, ind, pos):\n        c = b['close']\n"
            "        if pos is None and %s:\n"
            "            return {'enter': 1, 'stop': c[i] * 0.95, 'max_hold': 1}\n")
    files = {"zz_peek": head + "    name = 'zz_peek'\n" + rule % "i + 1 < len(c) and c[i + 1] > c[i]",
             "zz_fair": head + "    name = 'zz_fair'\n" + rule % "c[i] > c[i - 1]",
             "zz_reach": "import os\n" + head + "    name = 'zz_reach'\n" + rule % "c[i] > c[i - 1]"}
    for name, text in files.items():
        with open(os.path.join(tmp, f"{name}.py"), "w") as f:
            f.write(text)
    _pkg.__path__.append(tmp)

    def checked(name):
        out, code = io.StringIO(), 0
        with contextlib.redirect_stdout(out):
            try:
                cmd_check(name)
            except SystemExit as e:
                code = e.code
        return code, out.getvalue()

    try:
        v = verify("_cheat", "BTCUSD", "1D", "LS", PRIMARY_COST, {})
        check("a replay reports a rule that reads the next bar",
              any("decisions are different" in x for x in v["problems"]) and v["bars"] > 1000)
        v = verify("_calendar", "BTCUSD", "1D", "LS", PRIMARY_COST, {})
        check("...a rule written around dates", any("calendar is moved" in x for x in v["problems"]))
        v = verify("_idle", "BTCUSD", "1D", "LS", PRIMARY_COST, {})
        check("...and a rule that never decided anything", any("no decision" in x for x in v["problems"]))
        v = verify("_honest", "BTCUSD", "1D", "LS", PRIMARY_COST, {})
        check("it passes an honest rule and hands back the trades of the replay",
              not v["problems"] and v["bars"] > 1000 and v["decisions"] > 50
              and len(v["trades"]) == v["plain"][0] > 20)
        crash = _verify_task(("_no_such_family", "BTCUSD", "1D", "LS", PRIMARY_COST, "{}"))
        check("a check that cannot run is a problem, never a pass", crash["problems"] and crash["bars"] == 0)
        code, text = checked("zz_peek")
        check("`check` exits 1 and says UNSAFE for a file that reads the next bar",
              code == 1 and "UNSAFE" in text and "strategies.zz_peek" in sys.modules)
        code, text = checked("zz_fair")
        check("`check` passes its honest twin", code == 0 and " OK " in text and "UNSAFE" not in text)
        code, text = checked("zz_reach")
        check("a file that fails lint is never run: not by `check`, not by the loader",
              code == 1 and "LINT  imports os" in text and "strategies.zz_reach" not in sys.modules
              and "zz_reach" not in REGISTRY)
        try:
            load_strategies(only="zz_reach")
            refused_load = False
        except LintFailed as e:
            refused_load = e.problems == ["imports os"] and "strategies.zz_reach" not in sys.modules
        lt = _verify_task(("zz_reach", "BTCUSD", "1D", "LS", PRIMARY_COST, "{}"))
        check("the loader refuses it, and a replay of it is a lint problem with nothing replayed",
              refused_load and lt["problems"] == ["lint: imports os"] and lt["bars"] == 0
              and "zz_reach" not in REGISTRY)
        here, path0 = HERE, list(sys.path)
        globals()["HERE"] = os.path.dirname(tmp)        # the loader of EVERY file, over these three
        try:
            load_strategies()
        finally:
            globals()["HERE"], sys.path[:] = here, path0
        marked, why = stamp([{"n": 1}]), BROKEN.pop("zz_reach", "")
        check("the loader of every file does not run it either: it is recorded as broken and the run is not whole",
              why.startswith("LintFailed") and "zz_reach" not in REGISTRY
              and "strategies.zz_reach" not in sys.modules
              and "zz_reach" in marked["broken"] and not whole(marked))
        fair = sys.modules.get("strategies.zz_fair")
        check("a strategy file runs with the short list of builtins only",
              fair is not None and "getattr" not in fair.__dict__["__builtins__"]
              and "open" not in fair.__dict__["__builtins__"] and "len" in fair.__dict__["__builtins__"])
        far = verify_fresh([(n, "BTCUSD", "1D", "LS", PRIMARY_COST, "{}") for n in ("_gone_a", "_gone_b")], 2)
        check("each replay runs in a process of its own",
              len(far) == 2 and all(x["problems"] and x["bars"] == 0 for x in far)
              and len({x["pid"] for x in far} | {os.getpid()}) == 3)

        # A failure has to reach the run's stamp through the code a tournament
        # runs (the bulk loader, _eval_task, stamp), not only through a stamp
        # written by hand. The loader is pointed at the three files above.
        real_iter, kept_broken = pkgutil.iter_modules, dict(BROKEN)
        pkgutil.iter_modules = lambda paths: real_iter([tmp])
        try:
            load_strategies()
            noted = dict(BROKEN)
            marked = stamp([{"n": 1}])
            lost = _eval_task(("_no_such_family", "BTCUSD", "1D", "LS", PRIMARY_COST))
        finally:
            pkgutil.iter_modules = real_iter
            BROKEN.clear()
            BROKEN.update(kept_broken)
        check("a file the loader could not run is written on the run's stamp, and the run is not whole",
              list(noted) == ["zz_reach"] and "imports os" in noted["zz_reach"] and marked["broken"] == noted
              and not whole(marked) and "strategies.zz_reach" not in sys.modules and "zz_fair" in REGISTRY)
        check("a row that could not be evaluated is an ERROR, and the run is not whole",
              bool(lost.get("error")) and lost["strategy"] == "_no_such_family"
              and judge([lost])[0]["verdict"] == "ERROR"
              and stamp([{"n": 1}, lost])["errors"] == 1 and not whole(stamp([{"n": 1}, lost])))
        pj1, pj2 = _pj({"n": 1}), _pj({"n": 2})

        def day_trade(r, d, reason="TP"):
            """A complete trade with net result r, opened d days into 2022."""
            t0 = _year_start(2022) + 86400 * d
            return {"entry_time": t0, "exit_time": t0 + 3600, "side": 1, "entry": 100.0, "exit": 100.0,
                    "stop0": 98.0, "risk0": 2.0, "target": None, "bars": 1, "reason": reason, "tag": None,
                    "mae_r": min(r, 0.0), "r": r, "ret": r * 0.02}

        t22 = [day_trade(0.5, 2 * k) for k in range(30)]
        t23 = [day_trade(0.4, 365 + 2 * k) for k in range(25)]

        def quick(name="_two"):
            return {"strategy": name, "asset": "BTCUSD", "tf": "1D", "mode": "LS", "cost": 0.002,
                    "chosen": [{"year": 2022, "params": {"n": 1}}, {"year": 2023, "params": {"n": 2}}],
                    "n": 200, "exp_r": 1.0, "t": 9.0, "p": 1e-12, "win": 50.0, "shift_p": 1e-6,
                    "plain_oos": {pj1: [200, 100.0], pj2: [60, 12.0]}}

        def replay(trades, plain, **kw):
            return {"problems": [], "bars": 9, "decisions": 9, "kind_diff": 0, "price_diff": 0,
                    "trades": list(trades), "plain": plain, **kw}

        good = {pj1: replay(t22 + t23, [200, 100.0]), pj2: replay(t22 + t23, [60, 12.0])}
        row = apply_checks(quick(), good)
        check("a checked row is scored on the trades of its replays, each year from its own",
              not row.get("unsafe") and row["n"] == 55 and row["fast"]["n"] == 200
              and row["checked"]["replays"] == 2 and len(row["judged_trades"]) == 55
              and abs(row["exp_r"] - (30 * 0.5 + 25 * 0.4) / 55) < 1e-12)
        gone = apply_checks(quick(), {pj1: replay([], [200, 100.0]), pj2: replay([], [60, 12.0])})
        check("...so a row whose replay traded nothing has no trades, whatever the quick backtest said",
              gone["n"] == 0 and not gone.get("unsafe") and judge([gone])[0]["verdict"] == "TOO FEW")
        cases = {"a check found a problem": {**good, pj1: replay(t22, [200, 100.0], problems=["x"])},
                 "a year's parameters were never replayed": {pj1: good[pj1]},
                 "a replay covered no bars": {**good, pj2: replay(t23, [60, 12.0], bars=0)},
                 "the fresh process traded a different number of times": {**good, pj1: replay(t22, [150, 100.0])},
                 "the fresh process made a different total": {**good, pj1: replay(t22, [200, 99.0])},
                 "nothing was replayed at all": {}}
        slipped = [label for label, outs in cases.items()
                   if judge([apply_checks(quick(), outs)])[0]["verdict"] != "UNSAFE"]
        check(f"a row is UNSAFE when {', when '.join(cases)}"[:118] + "..."
              + (f" (NOT: {slipped})" if slipped else ""), not slipped)
        ra, rb = quick("_two"), quick("_other")
        tasks = [(n, "BTCUSD", "1D", "LS", 0.002, pj) for n in ("_other", "_two") for pj in (pj1, pj2)]
        file_checks([ra, rb], tasks, [replay(t22, [200, 100.0], problems=["x"]), good[pj2], good[pj1], good[pj2]])
        check("each row gets its own replays", not ra.get("unsafe") and rb.get("unsafe") == ["x"])
    finally:
        _pkg.__path__.remove(tmp)
        shutil.rmtree(os.path.dirname(tmp), ignore_errors=True)
        BROKEN.pop("zz_reach", None)
        for name in files:
            sys.modules.pop(f"strategies.{name}", None)
            if hasattr(_pkg, name):
                delattr(_pkg, name)
        REGISTRY.clear()
        REGISTRY.update(kept_reg)
        if kept is None:
            _FRAMES.pop(key, None)
        else:
            _FRAMES[key] = kept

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

    def storms(seed, n=3000):
        """No drift and nothing to time: fair coin flips whose SIZE comes in
        long calm and stormy spells, as real markets' do."""
        g = np.random.default_rng(seed)
        flip, wild, on = g.random(n), np.zeros(n, dtype=bool), False
        for k in range(n):
            if flip[k] < (0.02 if on else 0.004):
                on = not on
            wild[k] = on
        return np.where(wild, 0.04, 0.008) * g.standard_normal(n)

    old_hits = new_hits = 0
    runs = 300
    for sd in range(runs):
        rr = storms(20000 + sd)
        big = np.abs(np.roll(rr, 1)) > 0.03          # trades only after a big bar,
        ee = np.where(big, np.sign(np.roll(rr, 1)), 0.0)   # in that bar's direction
        ee[0] = 0.0
        cc = 100.0 * np.exp(np.cumsum(rr))
        old_hits += _shift_p(ee, np.diff(np.log(cc), prepend=np.log(cc[0]))) <= 0.05
        new_hits += shift_test(ee, cc) <= 0.05
    check(f"sliding the exposure alone flatters a strategy that trades only in wild markets "
          f"({old_hits}/{runs} at 5%)", old_hits >= 0.12 * runs)
    check(f"the timing test does not ({new_hits}/{runs} at 5%)", new_hits <= 0.08 * runs)
    edge_hits = 0
    for sd in range(60):
        rr = storms(30000 + sd)
        g = np.random.default_rng(40000 + sd)
        knows = g.random(len(rr)) < 0.10              # right 55% of the time
        ee = np.where(knows, np.sign(rr), np.sign(g.standard_normal(len(rr))))
        edge_hits += shift_test(ee, 100.0 * np.exp(np.cumsum(rr))) <= 0.05
    check(f"and still sees a real 55% edge ({edge_hits}/60 at 5%)", edge_hits >= 48)

    def spells(seed, rate, n=3000):
        """On and off in long independent spells."""
        g = np.random.default_rng(seed)
        flip, out, on = g.random(n), np.zeros(n), False
        for k in range(n):
            if flip[k] < rate:
                on = not on
            out[k] = on
        return out

    # The other half: a market that trends up and down for months, and a
    # strategy that is in and out for months, each on its own clock. Bar by
    # bar its bars do differ from the rest; slid around, they do not.
    rob_hits = both_hits = 0
    for sd in range(runs):
        g = np.random.default_rng(70000 + sd)
        rr = np.where(spells(50000 + sd, 0.01) > 0, 0.004, -0.004) + 0.01 * g.standard_normal(3000)
        ee = spells(60000 + sd, 0.01)
        if ee.any():
            rob_hits += _robust_p(ee, rr) <= 0.05
            both_hits += shift_test(ee, 100.0 * np.exp(np.cumsum(rr))) <= 0.05
    check(f"judging bar by bar alone flatters a strategy that sits through long trends by chance "
          f"({rob_hits}/{runs} at 5%)", rob_hits >= 0.15 * runs)
    check(f"the timing test does not ({both_hits}/{runs} at 5%)", both_hits <= 0.08 * runs)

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

    class Mixed(Strategy):
        """Exits by signal, by time, and by stop."""
        name, warmup = "_mixed", 30

        def indicators(self, b):
            return {"ma": ta.sma(b["close"], 20)}

        def on_bar(self, i, b, ind, pos):
            c = b["close"][i]
            if pos is None:
                if c > ind["ma"][i]:
                    return {"enter": 1, "stop": c * 0.97, "max_hold": 6}
            elif c < ind["ma"][i]:
                return {"exit": True}

    mx = simulate(Mixed(), syn, PRIMARY_COST, "LS")
    check("...and for exits by signal, by time and by stop alike",
          {"SIGNAL", "TIME", "SL"} <= {t["reason"] for t in mx["trades"]}
          and np.array_equal(trade_expo(mx["trades"], syn["time"]), mx["expo"]))
    late = simulate(Mixed(), syn, PRIMARY_COST, "LS", start=4000)
    check("a run started late trades nothing earlier",
          late["trades"] and not late["expo"][:4000].any()
          and all(t["entry_time"] > syn["time"][4000] for t in late["trades"]))

    # 4. statistics
    check("t_sf matches known values", abs(t_sf(2.086, 20) - 0.025) < 5e-4 and abs(t_sf(0, 9) - 0.5) < 1e-9)
    bh = lambda p: list(benjamini_hochberg(p, q=0.10))     # noqa: E731
    check("Benjamini-Hochberg is stricter than a plain p <= q", bh([0.01, 0.09, 0.5, 0.9]) == [True, False, False, False])
    check("Benjamini-Hochberg is looser than Bonferroni", bh([0.001, 0.2, 0.03, 0.9]) == [True, False, True, False])
    check("Benjamini-Hochberg is step-up", bh([0.04, 0.05, 0.06, 0.07]) == [True] * 4)
    check("...and so are the adjusted p-values: four results just over the line carry each other",
          np.allclose(bh_adjust([0.04, 0.05, 0.06, 0.07]), 0.07)
          and np.allclose(bh_adjust([0.9, 0.041, 0.03, 0.04]), [0.9, 0.164 / 3, 0.164 / 3, 0.164 / 3]))
    some = [0.001, 0.2, 0.03, 0.9, 0.04, 0.6, 0.011]
    check("adjusted p-values say the same as the keep-or-drop rule",
          all(list(bh_adjust(some) <= q0) == list(benjamini_hochberg(some, q=q0))
              for q0 in (0.005, 0.01, 0.05, 0.1, 0.25, 0.5, 0.95)))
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

    def fake(r, k=0, reason="TP"):
        """A complete trade record with net result r, opened in hour k."""
        t0 = _year_start(2022) + 3600 * k
        return {"entry_time": t0, "exit_time": t0 + 3600, "side": 1, "entry": 100.0, "exit": 100.0,
                "stop0": 98.0, "risk0": 2.0, "target": None, "bars": 1, "reason": reason, "tag": None,
                "mae_r": min(r, 0.0), "r": r, "ret": r * 0.02}

    perfect = [fake(0.10 + 0.0001 * k, k) for k in range(100)]
    raw = np.array([t["r"] for t in perfect])
    st = np.array(stressed(perfect, 0.002))
    p_raw = max(t_sf(float(raw.mean() / (raw.std(ddof=1) / 10.0)), 99), boot_p(raw))
    p_st = max(t_sf(float(st.mean() / (st.std(ddof=1) / math.sqrt(len(st)))), len(st) - 1), boot_p(st))
    check("a record with no stop-out is judged with three assumed (1R plus costs each)",
          len(st) == 103 and abs(st[-1] + 1.1) < 1e-12 and p_raw < 1e-4 and p_st > 100 * p_raw)
    seen = [fake(-1.05, k, "SL") for k in range(3)] + perfect
    check("a record that already holds three stop-outs is left as it is",
          stressed(seen, 0.002) == [t["r"] for t in seen])
    near = perfect + [fake(-0.75, 200 + k, "SL") for k in range(3)]
    far = perfect + [fake(-0.85, 200 + k, "SL") for k in range(3)]
    check("a loss counts as a stop-out seen only from 0.8R down",
          len(stressed(near, 0.002)) == 106 and len(stressed(far, 0.002)) == 103)
    flat = np.zeros(200, dtype=np.int8)
    px = 100.0 + np.arange(200.0)
    row = {}
    _score(row, [fake(0.2, k) for k in range(90)] + [fake(-1.5, 100 + k, "SL") for k in range(3)], flat, px, 0.002)
    check("a row's p is the larger of Student's t and the bootstrap",
          row["phantom_stops"] == 0 and row["p_boot"] > row["p_t"] and row["p"] == row["p_boot"])
    _score(row, perfect, flat, px, 0.002)
    check("...and it is computed with the assumed stop-outs, while t and expectancy describe what happened",
          row["phantom_stops"] == 3 and row["n"] == 100 and row["p"] > 1e-4 and row["t"] > 50
          and abs(row["exp_r"] - raw.mean()) < 1e-12)
    check("both tests see the assumed stop-outs, not just one of them",
          row["p_t"] > 1e-4 and row["p_boot"] > 0.01 and row["p"] == row["p_boot"])
    _score(row, [fake(-1.05, k, "SL") for k in range(82)] + [fake(6.5, 100 + k) for k in range(18)],
           flat, px, 0.002)
    check("for a trend record (many small losses, a few large wins) Student's t is the stricter one",
          row["phantom_stops"] == 0 and row["p_t"] > row["p_boot"] and row["p"] == row["p_t"])
    _score(row, perfect + [fake(-1.05, 200, "SL")], flat, px, 0.002)
    lone = row["p"]
    _score(row, [fake(0.12, k) for k in range(59)] + [fake(-1.5, 100, "SL")], flat, px, 0.002)
    check("assumed stop-outs never make a record look better than it does without them "
          f"(p {lone:.2f} and {row['p']:.2f})",
          lone > 0.3 and row["p"] > 0.3 and row["phantom_stops"] == 2 and row["p"] > row["p_boot"])
    g8 = np.random.default_rng(8)
    ex8 = (g8.random(400) > 0.5).astype(np.int8)
    px8 = 100.0 * np.exp(np.cumsum(g8.normal(0.0, 0.01, 400)))
    _score(row, perfect, ex8, px8, 0.002)
    check("a row's timing figure is the timing test of its own exposure",
          row["shift_p"] == shift_test(ex8, px8) and row["shift_p"] > 0.05)
    _score(row, [], flat, px, 0.002)
    check("scoring a row again replaces every figure of the first scoring",
          row["n"] == 0 and row["p"] == 1.0 and "phantom_stops" not in row and "usd_end" not in row)

    def rw(p, shift, n=50, win=40.0, **kw):
        return {"n": n, "win": win, "exp_r": 0.3, "t": 2.0, "p": p, "shift_p": shift,
                "checked": {"bars": 1}, **kw}

    def verdicts(*rows):
        field = [rw(0.5 + 0.004 * k, 0.5) for k in range(100 - len(rows))]
        return judge(list(rows) + field)

    check("profit that survives the correction, with no timing, is BETA and not PASS",
          verdicts(rw(0.0005, 0.09))[0]["verdict"] == "BETA")
    check("profit and timing that survive it together are PASS",
          verdicts(rw(0.0005, 0.0004))[0]["verdict"] == "PASS")
    check("a result that would pass alone fails among a hundred",
          verdicts(rw(0.02, 0.02))[0]["verdict"] == "FAIL")
    un = verdicts(rw(1e-6, 1e-6, n=0, unsafe=["peeks"]), rw(0.0009, 0.0009))
    check("an unsafe row is UNSAFE whatever its numbers, and keeps its place in the count",
          un[0]["verdict"] == "UNSAFE" and un[1]["judged"] == 100 and un[1]["verdict"] == "PASS")
    check("a row that wins most of its trades needs a hundred of them",
          verdicts(rw(1e-6, 1e-6, n=60, win=80.0))[0]["verdict"] == "TOO FEW")
    nc = rw(0.0005, 0.0004)
    del nc["checked"]
    check("a row that was never replayed cannot be accepted", verdicts(nc)[0]["verdict"] == "UNCHECKED")
    check("an unsafe row is counted as a failure, not at its own p: it does not ease the others' bar",
          verdicts(rw(1e-9, 1e-9, n=0, unsafe=["x"]), rw(0.0015, 0.0015))[1]["verdict"] == "FAIL")
    crowd = judge([rw(0.6, 0.0001) for _ in range(20)] + [rw(0.0005, 0.0015)]
                  + [rw(0.5 + 0.004 * k, 0.5) for k in range(79)])
    check("timing is judged with the profit, not on its own: good timing by rows that lost does not help",
          crowd[20]["verdict"] == "BETA" and crowd[0]["verdict"] == "FAIL")
    check("the level is one accepted row in ten allowed to be luck",
          verdicts(rw(0.0015, 0.0015))[0]["verdict"] == "FAIL" and verdicts(rw(0.0009, 0.0009))[0]["verdict"] == "PASS")
    names4 = {results_path(0.002), results_path(0.002, ["x"]), results_path(0.002, None, False),
              results_path(0.002, ["x"], False), results_path(0.002, None, True, False)}
    check("only a whole, checked run gets the file name league_build reads",
          len(names4) == 5 and results_path(0.002).endswith("tournament_200.json"))
    full = stamp([{"n": 1}, {"n": 2}])
    part = stamp([{"n": 1}], ["x"])
    loose = stamp([{"n": 1}], None, False)
    failed = stamp([{"n": 1}, {"error": "boom"}])
    check("a run is whole only with every family, the checks on, and nothing that failed",
          whole(full) and full["rows"] == 2 and not whole(part) and part["only"] == ["x"]
          and not whole(loose) and not whole(failed) and failed["errors"] == 1
          and not whole({**full, "broken": {"x": "SyntaxError"}}) and not whole(None) and not whole(stamp([])))
    had = dict(SOURCES)
    SOURCES["zz_stamp"] = _sha("a = 1\n")
    one = stamp([{"n": 1}])["code"]
    SOURCES["zz_stamp"] = _sha("a = 2\n")
    two = code_stamp()
    SOURCES.clear()
    SOURCES.update(had)
    check("a run's stamp names the exact text of stratlab.py and of every strategy file it ran",
          len(one["stratlab.py"]) == 64 and one["strategies/zz_stamp.py"] == _sha(b"a = 1\n")
          and one != two and {**one, "strategies/zz_stamp.py": 0} == {**two, "strategies/zz_stamp.py": 0}
          and "strategies/zz_stamp.py" not in code_stamp())
    y22, y23 = _year_start(2022), _year_start(2023)
    live = {_pj({"n": 1}): [{"entry_time": y22 + 3600, "exit_time": y22 + 7200, "reason": "SL", "id": "a22"},
                            {"entry_time": y23 + 3600, "exit_time": y23 + 7200, "reason": "SL", "id": "a23"}],
            _pj({"n": 2}): [{"entry_time": y22 + 9000, "exit_time": y22 + 9900, "reason": "SL", "id": "b22"},
                            {"entry_time": y23 + 9000, "exit_time": y23 + 9900, "reason": "SL", "id": "b23"}]}
    picked = replay_trades([{"year": 2022, "params": {"n": 1}}, {"year": 2023, "params": {"n": 2}},
                            {"year": 2024, "params": None}], live,
                           np.arange(y22, y23 + 86400, 900, dtype=np.int64))
    check("a row is scored on each year's own replay", [t["id"] for t in picked] == ["a22", "b23"])
    day = 86400
    late = {_pj({"n": 1}): [{"entry_time": y23 - 2 * day, "exit_time": y23 + 10 * day, "reason": "SL", "id": "a22"}],
            _pj({"n": 2}): [{"entry_time": y23 + 3 * day, "exit_time": y23 + 5 * day, "reason": "SL", "id": "b23"},
                            {"entry_time": y23 + 12 * day, "exit_time": y23 + 13 * day, "reason": "SL", "id": "c23"}]}
    picked = replay_trades([{"year": 2022, "params": {"n": 1}}, {"year": 2023, "params": {"n": 2}}], late,
                           np.arange(y22, y23 + 30 * day, 3600, dtype=np.int64))
    check("a trade still open when the parameters change keeps the account: the new year's entries wait",
          [t["id"] for t in picked] == ["a22", "c23"])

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
    crash = {k: v.copy() for k, v in long_syn.items()}
    for k in ("open", "high", "low", "close"):
        crash[k][crash["time"] >= _year_start(2022)] *= 0.8
    check("a year's parameters do not change when that year's own prices do",
          walk_forward(Two, crash, cost=0.001, years=(2022,))["chosen"] == a["chosen"]
          and a["chosen"][0]["how"] == "chosen")

    class Slow(Strategy):
        """Always in the market. The two entries hold for very different
        times, so when the choice switches a trade of the old one is still
        open."""
        name, warmup = "_slow", 30
        grid = [{"hold": 2000}, {"hold": 600}]

        def on_bar(self, i, b, ind, pos):
            if pos is None:
                return {"enter": 1, "stop": b["close"][i] * 0.72, "max_hold": self.p["hold"]}

    s3 = _synthetic(24 * 365 * 3, seed=12, drift=0.0002)
    s3["time"] = _year_start(2019) + 3600 * np.arange(len(s3["close"]), dtype=np.int64)
    sw = walk_forward(Slow, s3, cost=0.001, years=(2020, 2021))
    spans = sorted((int(np.searchsorted(s3["time"], t["entry_time"])),
                    int(np.searchsorted(s3["time"], t["exit_time"])) + (t["reason"] in INTRABAR))
                   for t in sw["trades"])
    check("no bar is held twice when the parameters switch on 1 January",
          len({str(c["params"]) for c in sw["chosen"]}) == 2
          and all(spans[k][1] <= spans[k + 1][0] for k in range(len(spans) - 1)))
    T10 = 3600 * np.arange(10, dtype=np.int64)
    mk = lambda i, j, why: {"entry_time": int(T10[i]), "exit_time": int(T10[j]), "reason": why, "side": 1}  # noqa: E731
    seq = [mk(1, 4, "SL"), mk(4, 6, "SIGNAL"), mk(5, 7, "TP"), mk(6, 8, "SL"), mk(8, 9, "SIGNAL"), mk(9, 9, "SL")]
    check("a new trade waits out the bar a stop was hit on",
          [seq.index(t) for t in _no_overlap(seq, T10)] == [0, 2, 4, 5])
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
    found = lint_file(name)                 # the file's text, before any of it runs
    if found:
        print(f"{name}: NOT LOADED, the file failed lint")
        for pr in found:
            print(f"  LINT  {pr}")
        raise SystemExit(1)
    load_strategies(only=name)
    if name not in REGISTRY:
        raise SystemExit(f"strategies/{name}.py did not register a strategy named {name!r}")
    cls = REGISTRY[name]
    print(f"{name}: tfs {cls.tfs}  modes {cls.modes}  grid {len(cls.grid)}  warmup {cls.warmup}")
    bad = False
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
    try:
        _run(a)
    except NoData as e:
        raise SystemExit(str(e))


def _run(a):
    if a.cmd == "fetch":
        for base in BASE:
            for asset in ASSETS:
                fetch(asset, base)
    elif a.cmd == "selftest":
        sys.exit(0 if selftest() else 1)
    elif a.cmd == "check":
        cmd_check(a.name)
    elif a.cmd == "tournament":
        names = [n for n in a.only.split(",") if n] if a.only else None
        load_strategies()
        code_stamp()            # stratlab.py as it is before the run, not after it
        unknown = sorted(set(names or ()) - set(REGISTRY))
        if unknown:
            raise SystemExit(f"--only names no loaded strategy: {', '.join(unknown)} "
                             f"(loaded: {', '.join(sorted(REGISTRY))}"
                             + (f"; not loaded: {', '.join(sorted(BROKEN))}" if BROKEN else "") + ")")
        rows = tournament(a.cost, names, a.workers, check=not a.no_check)
        if not rows:
            raise SystemExit("no strategy was run: nothing is saved")
        print_table(rows)
        os.makedirs(RESULTS, exist_ok=True)
        run = stamp(rows, names, not a.no_check)
        complete = bool(names) or a.no_check or whole(run)
        out = a.out or results_path(a.cost, names, not a.no_check, complete)
        save_json(out, rows)
        print(f"saved {out}")
        if run["errors"] or run["broken"]:
            for name, why in run["broken"].items():
                print(f"NOT LOADED  strategies/{name}.py: {why[:300]}")
            for r in rows:
                if r.get("error"):
                    print(f"ERROR  {r['strategy']} {r['asset']} {r['tf']} {r['mode']}: {r['error'][:200]}")
            raise SystemExit("this run is NOT whole: some strategies did not load or did not run. "
                             "It was saved under a name league_build does not read.")


if __name__ == "__main__":
    # Run as the importable module, not as __main__: strategies/ do
    # `from stratlab import register`, and a second copy of this file would
    # give them a REGISTRY the tournament never sees.
    import stratlab as _lab
    _lab.main()
