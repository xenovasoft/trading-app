"""Order-block retest (a "smart money" idea).

A bullish order block is the last down candle before a sharp rally: the next
one or two candles rise by at least d x ATR in total and close above its
high. Its range becomes a zone. If, within W bars, a bar dips into the zone
and closes above the zone's midpoint, buy; the stop goes just under the zone
and the target is k times that risk. Each block gives one entry, and a close
below the zone kills it. Falling markets are the mirror image.

Why it might NOT work after costs: the zone is a single candle tall, so on 1H
the stop is often tighter than the 0.60% minimum and the trade is refused,
the ones that remain give a large slice of each R to the 0.20% round trip,
and price comes back to a zone most readily when the rally behind it is failing.
"""

import numpy as np

from stratlab import Strategy, register, ta


def _retests(o, h, l, c, atr, d, w):
    """Bullish side only; the bearish side calls this with the prices mirrored.
    out[i] is the zone low when bar i is the retest signal of the most recent
    live block, otherwise NaN. Element i depends on bars 0..i only, and on no
    bar older than the block's own life, so a short live window agrees."""
    out = np.full(len(c), np.nan)
    o, h, l, c, atr = (x.tolist() for x in (o, h, l, c, atr))

    def displaced(j, k):
        # Has the close of bar k moved far enough away from block candle j?
        # ATR is read at j, before the rally inflates it. NaN gives False.
        return c[k] - c[j] >= d * atr[j] and c[k] > h[j]

    lo = hi = 0.0
    born = -1                       # bar that confirmed the live block; -1 = none
    for i in range(2, len(c)):
        if born >= 0:
            if i - born > w or c[i] < lo:
                born = -1           # too old, or closed below the zone
            elif l[i] <= hi and c[i] > (lo + hi) / 2:
                out[i] = lo
                born = -1           # one entry per block
        if not c[i] > o[i]:
            continue
        # The block is the LAST down candle before the rally: bar i-1, or bar
        # i-2 when i-1 was already rising but had not completed the move by
        # itself (if it had, that block was confirmed one bar ago).
        if c[i - 1] < o[i - 1]:
            j = i - 1
        elif c[i - 1] > o[i - 1] and c[i - 2] < o[i - 2] and not displaced(i - 2, i - 1):
            j = i - 2
        else:
            continue
        if displaced(j, i):
            lo, hi, born = l[j], h[j], i        # replaces any older block
    return out


@register
class OrderBlock(Strategy):
    name = "order_block"
    description = ("Order-block retest: after a sharp rally, the last falling candle "
                   "before it is marked as a zone where large buyers stepped in. If "
                   "price dips back into that zone and holds, buy, with the stop just "
                   "under the zone and a target at a fixed multiple of the risk; the "
                   "mirror after a sharp drop is a sell.")
    tfs = ("1H", "4H")
    grid = [
        {"d": 1.0, "w": 30, "k": 2.0},
        {"d": 1.0, "w": 30, "k": 3.0},
        {"d": 1.0, "w": 60, "k": 2.0},
        {"d": 1.0, "w": 60, "k": 3.0},
        {"d": 1.5, "w": 30, "k": 2.0},
        {"d": 1.5, "w": 30, "k": 3.0},
        {"d": 1.5, "w": 60, "k": 2.0},
        {"d": 1.5, "w": 60, "k": 3.0},
    ]
    warmup = 80

    def indicators(self, b):
        o, h, l, c = b["open"], b["high"], b["low"], b["close"]
        atr = ta.atr(h, l, c, 14)
        d, w = self.p["d"], self.p["w"]
        return {"bull_lo": _retests(o, h, l, c, atr, d, w),
                # Mirrored prices: highs and lows swap and every sign flips.
                "bear_hi": -_retests(-o, -l, -h, -c, atr, d, w),
                "atr": atr}

    def on_bar(self, i, b, ind, pos):
        a = ind["atr"][i]
        if pos is not None or not a > 0:
            return None
        c, k = b["close"][i], self.p["k"]
        lo, hi = ind["bull_lo"][i], ind["bear_hi"][i]
        buy, sell = lo > 0, hi > 0          # NaN: no retest on this bar
        # A bar that retests both a bullish and a bearish zone says nothing.
        if buy and not sell:
            stop = lo - 0.1 * a
            return {"enter": 1, "stop": stop, "target": c + k * (c - stop)}
        if sell and not buy:
            stop = hi + 0.1 * a
            return {"enter": -1, "stop": stop, "target": c - k * (stop - c)}
        return None
