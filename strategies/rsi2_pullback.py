"""Connors RSI(2) pullback: buy a sharp dip inside an uptrend, sell a sharp
bounce inside a downtrend, and leave once price is back at its 5-bar average.

Why it might NOT work after costs: the snap-back to the 5-bar average is
usually a fraction of an ATR, so a 0.20% round trip takes a large share of
each win, while the dip that keeps falling loses the whole 2-3 ATR stop.
"""

from stratlab import Strategy, register, ta


@register
class Rsi2Pullback(Strategy):
    name = "rsi2_pullback"
    description = ("Buys a sharp short-term dip while the long-term trend is up, and "
                   "sells a sharp bounce while it is down, then closes as soon as "
                   "price is back at its 5-bar average. A stop and a 10-bar time "
                   "limit cap the trades that do not snap back.")
    tfs = ("4H", "1D")
    grid = [
        {"th": 10, "k": 3.0},
        {"th": 10, "k": 2.0},
        {"th": 5, "k": 3.0},
        {"th": 5, "k": 2.0},
        {"th": 15, "k": 3.0},
        {"th": 15, "k": 2.0},
    ]
    warmup = 210

    def indicators(self, b):
        c = b["close"]
        return {"rsi": ta.rsi(c, 2), "trend": ta.sma(c, 200), "mean": ta.sma(c, 5),
                "atr": ta.atr(b["high"], b["low"], c, 14)}

    def on_bar(self, i, b, ind, pos):
        c, r, a = b["close"][i], ind["rsi"][i], ind["atr"][i]
        th, k = self.p["th"], self.p["k"]
        entry = None
        if a > 0:
            if r < th and c > ind["trend"][i]:
                entry = {"enter": 1, "stop": c - k * a, "max_hold": 10}
            elif r > 100 - th and c < ind["trend"][i]:
                entry = {"enter": -1, "stop": c + k * a, "max_hold": 10}
        if pos is None:
            return entry
        # Back across the 5-bar average: close. If the opposite setup fires on
        # this same bar, take it; the same side is never re-entered here.
        if pos["side"] * (c - ind["mean"][i]) > 0:
            if entry and entry["enter"] != pos["side"]:
                return {"exit": True, **entry}
            return {"exit": True}
        return None
