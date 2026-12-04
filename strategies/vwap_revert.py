"""Rolling-VWAP reversion: fade a close that sits unusually far from the
volume-weighted average price of the last n bars, and leave at that average.

Why it might not work after costs: the snap back to VWAP is often smaller than
the 0.20% round trip plus the stops paid when a stretch turns out to be the
start of a trend, which in crypto is common at these horizons.
"""

import numpy as np

from stratlab import Strategy, register, ta


@register
class VwapRevert(Strategy):
    name = "vwap_revert"
    description = ("Mean reversion: when price stretches unusually far from its "
                   "recent volume-weighted average, bet on it coming back and "
                   "close when it gets there. An ATR stop and a time limit cap "
                   "the loss if it keeps running instead.")
    tfs = ("1H", "15M")
    modes = ("LO", "LS")
    grid = [{"n": n, "zt": zt, "s": s}
            for n in (48, 96) for zt in (2.0, 2.5) for s in (2.0, 3.0)]
    warmup = 200          # VWAP needs n bars, the stdev of dev another n

    def indicators(self, b):
        c, n = b["close"], self.p["n"]
        dev = c - ta.rolling_vwap(c, b["volume"], n)
        sd = ta.stdev(dev, n)
        with np.errstate(divide="ignore", invalid="ignore"):
            z = dev / sd
        z[~(sd > 0)] = np.nan
        return {"z": z, "atr": ta.atr(b["high"], b["low"], c, 14)}

    def on_bar(self, i, b, ind, pos):
        z, a = ind["z"][i], ind["atr"][i]
        c, p = b["close"][i], self.p
        entry = None
        if a > 0:
            if z < -p["zt"]:
                entry = {"enter": 1, "stop": c - p["s"] * a, "max_hold": p["n"]}
            elif z > p["zt"]:
                entry = {"enter": -1, "stop": c + p["s"] * a, "max_hold": p["n"]}
        if pos is None:
            return entry
        # Back at the VWAP, or through it. If one bar carried z all the way to
        # the far threshold, `entry` is the opposite side and this reverses.
        if (pos["side"] > 0 and z >= 0) or (pos["side"] < 0 and z <= 0):
            return {"exit": True, **(entry or {})}
        return None
