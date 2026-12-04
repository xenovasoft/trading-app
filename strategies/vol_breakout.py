"""Volatility expansion (momentum ignition): follow an unusually large bar.

When a bar closes further from the previous close than k times the ATR(20)
that was known BEFORE that bar, enter in the direction of the move and hold
for a fixed number of bars. The stop goes just beyond the far end of the
signal bar. There is no target and no early exit: time or the stop.

Why it might NOT work after costs: the entry comes after the big move has
already happened and the stop is a whole oversized bar away, so each trade
risks a lot to catch whatever follow-through is left, and a bar that large is
as often the exhausted end of a move (a liquidation spike that snaps back) as
the start of one.
"""

import numpy as np

from stratlab import Strategy, register, ta


@register
class VolBreakout(Strategy):
    name = "vol_breakout"
    description = ("Momentum ignition: when one bar moves much further than bars "
                   "normally have lately, trade in the direction of that move and "
                   "hold for a fixed number of bars. The stop loss sits just "
                   "beyond the other end of that big bar.")
    tfs = ("4H", "1D")
    grid = [
        {"k": 2.0, "hold": 6},
        {"k": 2.0, "hold": 12},
        {"k": 1.5, "hold": 6},
        {"k": 1.5, "hold": 12},
        {"k": 2.5, "hold": 6},
        {"k": 2.5, "hold": 12},
    ]
    warmup = 100

    def indicators(self, b):
        c = b["close"]
        atr = ta.atr(b["high"], b["low"], c, 20)
        # The ATR as of the bar before: a big bar must not raise its own bar.
        prev_atr = np.full(len(c), np.nan)
        prev_atr[1:] = atr[:-1]
        return {"move": np.diff(c, prepend=c[0]), "prev_atr": prev_atr}

    def on_bar(self, i, b, ind, pos):
        a = ind["prev_atr"][i]
        if pos is not None or not a > 0:
            return None
        move, k, hold = ind["move"][i], self.p["k"], self.p["hold"]
        if move > k * a:
            return {"enter": 1, "stop": b["low"][i] - 0.1 * a, "max_hold": hold}
        if move < -k * a:
            return {"enter": -1, "stop": b["high"][i] + 0.1 * a, "max_hold": hold}
        return None
