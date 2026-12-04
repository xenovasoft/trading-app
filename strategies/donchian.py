"""Donchian / Turtle channel breakout.

Buy when a bar closes above the highest high of the previous N bars, sell
short when it closes below the lowest low. Leave when a bar closes back
through a channel half as long, or at an ATR stop if the breakout fails first.

Why it might NOT work after costs: most breakouts fail and come straight back,
so the rule depends on a few long trends to pay for many small losses plus
0.20% on each of them, and in a sideways market those trends do not come.
"""

from stratlab import Strategy, register, ta


@register
class Donchian(Strategy):
    name = "donchian"
    description = ("Breakout trend following (the Turtle rule): buy when price "
                   "closes above its highest high of the last N bars, sell when "
                   "it closes below the lowest low. Leave when price falls back "
                   "through a channel half as long; an ATR stop limits the loss.")
    tfs = ("4H", "1D")
    # n is the entry channel; the exit channel is always n // 2.
    grid = [
        {"n": 20, "atr_stop": 2.0},
        {"n": 55, "atr_stop": 2.0},
        {"n": 100, "atr_stop": 2.0},
        {"n": 20, "atr_stop": 3.0},
        {"n": 55, "atr_stop": 3.0},
        {"n": 100, "atr_stop": 3.0},
    ]
    warmup = 120

    def indicators(self, b):
        h, l, n = b["high"], b["low"], self.p["n"]
        m = n // 2
        return {"hi_n": ta.prev_highest(h, n), "lo_n": ta.prev_lowest(l, n),
                "hi_m": ta.prev_highest(h, m), "lo_m": ta.prev_lowest(l, m),
                "atr": ta.atr(h, l, b["close"], 20)}

    def on_bar(self, i, b, ind, pos):
        c, a, k = b["close"][i], ind["atr"][i], self.p["atr_stop"]
        enter = None
        if a > 0:                     # False while the ATR is still NaN
            if c > ind["hi_n"][i]:
                enter = {"enter": 1, "stop": c - k * a}
            elif c < ind["lo_n"][i]:
                enter = {"enter": -1, "stop": c + k * a}
        if pos is None:
            return enter
        if ((pos["side"] > 0 and c < ind["lo_m"][i])
                or (pos["side"] < 0 and c > ind["hi_m"][i])):
            # The exit channel lies inside the entry channel, so one large bar
            # can break both: then `enter` is the opposite side and we reverse.
            return {"exit": True, **(enter or {})}
        return None
