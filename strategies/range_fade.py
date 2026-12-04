"""Range fade: while ADX says there is no trend, fade a close outside the
Bollinger band back to the middle band, and leave if ADX turns up.

Why it might NOT work after costs: a low ADX only says the market HAS been
quiet, and a close outside the band is also how every breakout begins, so the
small wins (half a band width, less the 0.20% round trip) have to pay for the
2-3 ATR stops taken whenever the range ends.
"""

from stratlab import Strategy, register, ta

MAX_HOLD = 40
ADX_BREAK = 8          # the range counts as broken once ADX is this far above `lo`


@register
class RangeFade(Strategy):
    name = "range_fade"
    description = ("When the market is drifting sideways with no clear trend, buys "
                   "a dip below its usual range and sells a spike above it, then "
                   "closes when price is back in the middle. It also gets out if a "
                   "real trend starts, and a stop and a time limit cap the loss.")
    tfs = ("1H", "4H")
    grid = [
        {"lo": 18, "s": 2.0, "k": 2.0},
        {"lo": 18, "s": 3.0, "k": 2.0},
        {"lo": 22, "s": 2.0, "k": 2.0},
        {"lo": 22, "s": 3.0, "k": 2.0},
        {"lo": 18, "s": 2.0, "k": 2.5},
        {"lo": 18, "s": 3.0, "k": 2.5},
        {"lo": 22, "s": 2.0, "k": 2.5},
        {"lo": 22, "s": 3.0, "k": 2.5},
    ]
    warmup = 150           # ADX is smoothed twice (Wilder); let it settle

    def indicators(self, b):
        h, l, c = b["high"], b["low"], b["close"]
        mid, upper, lower = ta.bbands(c, 20, self.p["k"])
        adx = ta.adx(h, l, c, 14)[0]
        quiet = adx < self.p["lo"]
        return {"mid": mid,
                "long": quiet & (c < lower),
                "short": quiet & (c > upper),
                "broke": adx > self.p["lo"] + ADX_BREAK,
                "atr": ta.atr(h, l, c, 14)}

    def on_bar(self, i, b, ind, pos):
        c, a = b["close"][i], ind["atr"][i]
        entry = None
        if a > 0:
            s = self.p["s"]
            if ind["long"][i]:
                entry = {"enter": 1, "stop": c - s * a, "max_hold": MAX_HOLD}
            elif ind["short"][i]:
                entry = {"enter": -1, "stop": c + s * a, "max_hold": MAX_HOLD}
        if pos is None:
            return entry
        if ind["broke"][i]:
            return {"exit": True}
        mid = ind["mid"][i]
        if (pos["side"] > 0 and c >= mid) or (pos["side"] < 0 and c <= mid):
            # A close through the far band in a still-quiet market is already
            # the opposite signal, so take it with the exit rather than wait.
            return {"exit": True, **(entry or {})}
        return None
