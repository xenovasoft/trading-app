"""Fair value gap retest, with the trend.

A fair value gap is the hole a fast move leaves between candles: bar j's low
is above bar j-2's high (bullish), so the middle bar ran through prices that
were never traded back over. In an uptrend the first dip back into that hole
which still closes above its bottom is bought, with the stop just under the
hole; the mirror image is sold in a downtrend.

Why it might NOT work after costs: the stop sits just beyond a gap that is
only a fraction of an ATR tall, so many setups have a stop tighter than the
0.60% minimum and are refused, and the rest pay 0.20% out of a small risk.
"""

import numpy as np

from stratlab import Strategy, register, ta


def _retests(h, l, c, trend_ok, min_gap, window):
    """Bullish side only; the bearish side calls this with the prices negated.

    Tracks the single most recent gap (its top, its bottom, the bar it formed
    on, whether it has been used) and returns (hit, bottom): hit[i] is True on
    the first bar that trades into the gap and closes above its bottom, and
    bottom[i] is that gap's bottom. Element i depends on bars <= i only.
    """
    n = len(c)
    hit, bottom = np.zeros(n, dtype=bool), np.full(n, np.nan)
    top = bot = np.nan
    born, used = -1, False
    for i in range(2, n):
        if born >= 0:
            if i - born > window or c[i] < bot:      # too old, or closed through
                born = -1
            elif not used and l[i] <= top and c[i] > bot:
                hit[i], bottom[i], used = True, bot, True
        # Checked after the retest, so the bar that makes a gap never retests
        # it. A new gap replaces the old one. NaN warm-up compares False.
        gap = l[i] - h[i - 2]
        if trend_ok[i] and gap > 0 and gap >= min_gap[i]:
            top, bot, born, used = l[i], h[i - 2], i, False
    return hit, bottom


@register
class FvgRetest(Strategy):
    name = "fvg_retest"
    description = ("Pullback into a price gap, with the trend: after a fast move "
                   "leaves a hole between candles, buy the first dip back into it "
                   "that holds above its bottom (sell the mirror image in a "
                   "downtrend). The stop sits just beyond the hole.")
    tfs = ("1H", "4H")
    grid = [{"gap_atr": g, "window": w, "rr": k}
            for g in (0.25, 0.5) for w in (20, 50) for k in (2.0, 3.0)]
    warmup = 160

    def indicators(self, b):
        h, l, c = b["high"], b["low"], b["close"]
        atr, sma = ta.atr(h, l, c, 14), ta.sma(c, 100)
        min_gap, w = self.p["gap_atr"] * atr, self.p["window"]
        long, bot = _retests(h, l, c, c > sma, min_gap, w)
        short, neg_top = _retests(-l, -h, -c, c < sma, min_gap, w)
        return {"long": long, "short": short, "bot": bot, "top": -neg_top, "atr": atr}

    def on_bar(self, i, b, ind, pos):
        a = ind["atr"][i]
        up, dn = ind["long"][i], ind["short"][i]
        # The stop and target manage an open trade. Both sides firing on the
        # same bar is no signal.
        if pos is not None or up == dn or not a > 0:
            return None
        c = b["close"][i]
        stop = ind["bot"][i] - 0.1 * a if up else ind["top"][i] + 0.1 * a
        return {"enter": 1 if up else -1, "stop": stop,
                "target": c + self.p["rr"] * (c - stop)}
