"""Directional movement (Wilder's +DI / -DI cross, filtered by ADX).

Long when +DI crosses above -DI while ADX is above a threshold, short on the
mirror image; the opposite cross closes the trade whatever ADX says.

Why it might not work after costs: ADX is a smoothed measure of the gap
between the two DI lines, so at the very moment they cross it is usually low
or falling. The filter therefore passes few crosses, and those it passes tend
to be whipsaws inside an old trend, each paying 0.20% to find that out.
"""

from stratlab import Strategy, register, ta


@register
class AdxDi(Strategy):
    name = "adx_di"
    description = ("Trend following: buy when upward price pressure overtakes "
                   "downward pressure while a trend-strength gauge (ADX) is high, "
                   "sell on the reverse. It closes when the pressure flips back, "
                   "and an ATR stop limits the loss before that.")
    tfs = ("4H", "1D")
    grid = [
        {"n": 14, "th": 25, "k": 2.0},
        {"n": 14, "th": 25, "k": 3.0},
        {"n": 14, "th": 20, "k": 2.0},
        {"n": 14, "th": 20, "k": 3.0},
        {"n": 20, "th": 25, "k": 2.0},
        {"n": 20, "th": 25, "k": 3.0},
        {"n": 20, "th": 20, "k": 2.0},
        {"n": 20, "th": 20, "k": 3.0},
    ]
    warmup = 100        # 5x the slowest n: both Wilder smoothings have settled

    def indicators(self, b):
        h, l, c, n = b["high"], b["low"], b["close"], self.p["n"]
        adx, pdi, mdi = ta.adx(h, l, c, n)
        return {"adx": adx, "up": ta.crossed_up(pdi, mdi),
                "dn": ta.crossed_down(pdi, mdi), "atr": ta.atr(h, l, c, n)}

    def on_bar(self, i, b, ind, pos):
        up, dn = ind["up"][i], ind["dn"][i]
        if not (up or dn):
            return None
        # The exit needs only the cross; a new entry also needs ADX and an ATR.
        a = ind["atr"][i]
        act = {}
        if ind["adx"][i] > self.p["th"] and a > 0:
            side = 1 if up else -1
            act = {"enter": side, "stop": b["close"][i] - side * self.p["k"] * a}
        if pos is None:
            return act or None
        if (pos["side"] > 0 and dn) or (pos["side"] < 0 and up):
            return {"exit": True, **act}
        return None
