"""Liquidity sweep and reclaim (stop-hunt reversal).

A bar pokes below the lowest low of the previous N bars, where resting stops
sit, but closes back above that level: buy. The mirror at the previous N-bar
high is a sell. The stop goes just beyond the sweep bar's wick and the target
is k times that risk.

Why it might NOT work after costs: the stop is only one wick wide, so many
setups are closer than the 0.60% minimum and are refused, the rest pay a
large share of each R in the 0.20% round trip, and a reclaim is often just
the pause before the real breakout.
"""

from stratlab import Strategy, register, ta


@register
class SweepReversal(Strategy):
    name = "sweep_reversal"
    description = ("Stop-hunt reversal: when price briefly dips below its recent "
                   "low but closes back above it, buy, betting the dip was a trap; "
                   "the mirror at the recent high is a sell. The stop sits just "
                   "beyond the spike and the target is a fixed multiple of that risk.")
    tfs = ("1H", "4H")
    grid = [
        {"n": 20, "k": 2.0},
        {"n": 20, "k": 1.5},
        {"n": 20, "k": 3.0},
        {"n": 50, "k": 2.0},
        {"n": 50, "k": 1.5},
        {"n": 50, "k": 3.0},
    ]
    warmup = 60

    def indicators(self, b):
        h, l, c = b["high"], b["low"], b["close"]
        n = self.p["n"]
        lo, hi = ta.prev_lowest(l, n), ta.prev_highest(h, n)
        bull = (l < lo) & (c > lo)
        bear = (h > hi) & (c < hi)
        # A bar that sweeps both sides and closes in between says nothing.
        return {"bull": bull & ~bear, "bear": bear & ~bull,
                "atr": ta.atr(h, l, c, 14)}

    def on_bar(self, i, b, ind, pos):
        a = ind["atr"][i]
        if pos is not None or not a > 0:
            return None
        c, k, hold = b["close"][i], self.p["k"], 3 * self.p["n"]
        if ind["bull"][i]:
            stop = b["low"][i] - 0.1 * a
            return {"enter": 1, "stop": stop, "target": c + k * (c - stop), "max_hold": hold}
        if ind["bear"][i]:
            stop = b["high"][i] + 0.1 * a
            return {"enter": -1, "stop": stop, "target": c - k * (stop - c), "max_hold": hold}
        return None
