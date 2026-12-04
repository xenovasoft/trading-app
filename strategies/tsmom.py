"""Time-series momentum (Moskowitz, Ooi and Pedersen, 2012): hold the side of
the asset's own past return. Long while close > close L bars ago, short while
it is below, reversed when that sign flips. The ATR stop is catastrophe cover,
not the exit: it is set once at entry and never trailed.

Why it might not survive costs: when price hovers around where it stood L bars
ago the sign flips back and forth, and every flip pays the 0.20% round trip on
top of the whipsaw loss; the published edge is for a diversified, volatility-
scaled futures portfolio at monthly horizons, not for one asset on its own.
"""

import numpy as np

from stratlab import Strategy, register, ta


@register
class Tsmom(Strategy):
    name = "tsmom"
    description = ("Momentum: buy when the price is higher than it was a set number "
                   "of bars ago, sell when it is lower, and switch sides when that "
                   "flips. A wide ATR stop only caps the loss if the market lurches "
                   "against the position.")
    tfs = ("1D", "4H")
    # The lookback is in BARS so one grid serves both timeframes. 240 daily
    # bars (about 8 months here: these markets trade 7 days a week) is the
    # closest the grid gets to the paper's 12-month horizon, so it is the default.
    grid = [{"lookback": n, "atr_stop": k}
            for k in (3.0, 5.0) for n in (240, 120, 60, 30)]
    warmup = 300          # longest lookback (240) + its freshness window (60)

    def indicators(self, b):
        c, n = b["close"], self.p["lookback"]
        past = np.full(len(c), np.nan)
        past[n:] = c[:-n]
        sign = np.nan_to_num(np.sign(c - past))     # +1 / -1; 0 = tie or warm-up
        # A flat book may only join a FRESH signal: the opposite sign was seen
        # within the last n // 4 bars. So a book stopped out of an old trend
        # waits for the next flip instead of walking back into the same trade,
        # while one that missed the flip bar itself can still get in.
        q = n // 4
        fresh = (sign != 0) & np.where(sign > 0, ta.prev_lowest(sign, q) < 0,
                                       ta.prev_highest(sign, q) > 0)
        return {"sign": sign, "fresh": fresh,
                "atr": ta.atr(b["high"], b["low"], c, 20)}

    def on_bar(self, i, b, ind, pos):
        a, s = ind["atr"][i], int(ind["sign"][i])
        if not a > 0 or s == 0:
            return None
        order = {"enter": s, "stop": b["close"][i] - s * self.p["atr_stop"] * a}
        if pos is None:
            return order if ind["fresh"][i] else None
        # Holding the side the sign no longer supports: close and reverse.
        return {"exit": True, **order} if pos["side"] != s else None
