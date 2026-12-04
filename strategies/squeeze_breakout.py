"""Squeeze breakout (TTM-style): trade the first move out of a quiet spell.

The squeeze is ON while the Bollinger bands (20, 2) sit entirely inside the
Keltner channel (20, 1.5), which means volatility is unusually low. When a
squeeze that lasted at least `min_squeeze` bars turns OFF, enter in the
direction of momentum (close above or below its 20-bar average). Leave when
momentum changes sign or after `max_hold` bars; the stop is an ATR multiple.

Why it might NOT work after costs: the end of a squeeze says a move is coming,
not which way, and close-versus-average is a weak direction call that often
flips within a few bars, so many trades end as small losses with the 0.20%
cost on top, and the ATR stop is at its tightest exactly when the trade opens.
"""

import numpy as np

from stratlab import Strategy, register, ta


@register
class SqueezeBreakout(Strategy):
    name = "squeeze_breakout"
    description = ("Waits for the price to go unusually quiet, then trades in the "
                   "direction it is leaning when the quiet spell ends. It leaves "
                   "when the lean reverses, after a fixed number of bars, or at "
                   "its stop loss.")
    tfs = ("4H", "1H")
    grid = [
        {"min_squeeze": 4, "atr_stop": 2.0, "max_hold": 20},
        {"min_squeeze": 4, "atr_stop": 2.0, "max_hold": 40},
        {"min_squeeze": 4, "atr_stop": 3.0, "max_hold": 20},
        {"min_squeeze": 4, "atr_stop": 3.0, "max_hold": 40},
        {"min_squeeze": 8, "atr_stop": 2.0, "max_hold": 20},
        {"min_squeeze": 8, "atr_stop": 2.0, "max_hold": 40},
        {"min_squeeze": 8, "atr_stop": 3.0, "max_hold": 20},
        {"min_squeeze": 8, "atr_stop": 3.0, "max_hold": 40},
    ]
    warmup = 100

    def indicators(self, b):
        h, l, c = b["high"], b["low"], b["close"]
        mid, bb_up, bb_lo = ta.bbands(c, 20, 2.0)
        _, kc_up, kc_lo = ta.keltner(h, l, c, 20, 1.5)
        on = (bb_up < kc_up) & (bb_lo > kc_lo)        # NaN warm-up compares False
        # run[i]: how many bars in a row, ending at i, the squeeze has been on.
        run = np.zeros(len(c), dtype=np.int64)
        for i in range(1, len(c)):
            if on[i]:
                run[i] = run[i - 1] + 1
        # Fires on the first bar the squeeze is off after a long enough one.
        fire = np.zeros(len(c), dtype=bool)
        fire[1:] = ~on[1:] & (run[:-1] >= self.p["min_squeeze"])
        return {"fire": fire, "mom": c - mid, "atr": ta.atr(h, l, c, 14)}

    def on_bar(self, i, b, ind, pos):
        mom, a = ind["mom"][i], ind["atr"][i]
        side = 1 if mom > 0 else -1 if mom < 0 else 0     # 0 also covers NaN
        entry = None
        if side and ind["fire"][i] and a > 0:
            entry = {"enter": side, "stop": b["close"][i] - side * self.p["atr_stop"] * a,
                     "max_hold": self.p["max_hold"]}
        if pos is None:
            return entry
        # Momentum has turned against the position: close. If a squeeze fired
        # on this same bar it points the other way, so take it.
        if pos["side"] * side < 0:
            return {"exit": True, **entry} if entry else {"exit": True}
        return None
