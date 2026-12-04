"""Supertrend flip-following: hold the side of the Supertrend line price is on.

The line trails price at a multiple of ATR and only moves in the trend's
favour; a close through it flips the direction. Enter on the flip, use the
line as the stop, reverse on the next flip.

Why it might not work after costs: in a sideways market price closes through
the line again and again, and every whipsaw loses the distance to the line
plus the 0.20% round trip, which can eat what the few long trends earn.
"""

from stratlab import Strategy, register, ta


@register
class Supertrend(Strategy):
    name = "supertrend"
    description = ("Trend following: buy when price closes above the Supertrend "
                   "line, sell when it closes below. The line trails behind price "
                   "and is also the stop, so it only moves in the trade's favour.")
    tfs = ("4H", "1D")
    modes = ("LO", "LS")
    grid = [
        {"period": 10, "mult": 3.0},
        {"period": 10, "mult": 2.0},
        {"period": 10, "mult": 4.0},
        {"period": 14, "mult": 3.0},
        {"period": 14, "mult": 2.0},
        {"period": 14, "mult": 4.0},
    ]
    # ta.supertrend starts in an arbitrary direction: let the ATR and the
    # bands settle before the first trade.
    warmup = 100

    def indicators(self, b):
        line, direction = ta.supertrend(b["high"], b["low"], b["close"],
                                        self.p["period"], self.p["mult"])
        return {"line": line, "dir": direction}

    def on_bar(self, i, b, ind, pos):
        line, d = ind["line"][i], int(ind["dir"][i])
        if not line > 0:
            return None
        if pos is not None and pos["side"] == d:
            return {"stop": line}       # trail with the line; the Book only tightens
        # The line is the stop, so it must sit on the losing side of the close.
        entry = {"enter": d, "stop": line} if d * (b["close"][i] - line) > 0 else {}
        if pos is not None:
            return {"exit": True, **entry}      # direction turned: close and reverse
        # Flat (wicked out at the line, or long-only in a downtrend): wait for
        # the next flip instead of re-entering mid-trend.
        if d * ind["dir"][i - 1] >= 0:
            return None
        return entry or None
