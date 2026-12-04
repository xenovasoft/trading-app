"""Trend-filtered Bollinger mean reversion: fade a stretch beyond the band,
but only in the direction of the 200-bar average, and get out at the middle
band.

Why it might NOT work after costs: the trip back to the middle band is short,
so the 0.20% round trip takes a large share of each win, while the ATR stop
that pays for the times price keeps going is several times wider.
"""

from stratlab import Strategy, register, ta


@register
class BbMeanRev(Strategy):
    name = "bb_meanrev"
    description = ("Buys a sharp dip while the longer trend is still up, and sells "
                   "a sharp spike while it is still down, then closes when price "
                   "returns to its 20-bar average. A stop and a time limit end the "
                   "trade if the snap-back does not come.")
    tfs = ("1H", "4H")
    grid = [
        {"k": 2.0, "s": 2.0, "T": 20},
        {"k": 2.0, "s": 3.0, "T": 20},
        {"k": 2.0, "s": 2.0, "T": 40},
        {"k": 2.0, "s": 3.0, "T": 40},
        {"k": 2.5, "s": 2.0, "T": 20},
        {"k": 2.5, "s": 3.0, "T": 20},
        {"k": 2.5, "s": 2.0, "T": 40},
        {"k": 2.5, "s": 3.0, "T": 40},
    ]
    warmup = 210

    def indicators(self, b):
        c = b["close"]
        mid, upper, lower = ta.bbands(c, 20, self.p["k"])
        trend = ta.sma(c, 200)
        return {"mid": mid,
                "long": (c < lower) & (c > trend),
                "short": (c > upper) & (c < trend),
                "atr": ta.atr(b["high"], b["low"], c, 14)}

    def on_bar(self, i, b, ind, pos):
        c, a = b["close"][i], ind["atr"][i]
        entry = None
        if a > 0:
            s, hold = self.p["s"], self.p["T"]
            if ind["long"][i]:
                entry = {"enter": 1, "stop": c - s * a, "max_hold": hold}
            elif ind["short"][i]:
                entry = {"enter": -1, "stop": c + s * a, "max_hold": hold}
        if pos is None:
            return entry
        mid = ind["mid"][i]
        if (pos["side"] > 0 and c >= mid) or (pos["side"] < 0 and c <= mid):
            # A close beyond the far band against the trend filter is already
            # the opposite signal, so take it with the exit rather than wait.
            return {"exit": True, **(entry or {})}
        return None
