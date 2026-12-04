"""MACD signal-line cross, taken only in the direction of the 200-bar trend.

Why it might not work: MACD crosses lag the move and come in clusters when the
market goes sideways, so many small losing flips, each paying the 0.20% round
trip, can eat what the occasional real trend earns.
"""

from stratlab import Strategy, register, ta


@register
class MacdTrend(Strategy):
    name = "macd_trend"
    description = ("Momentum with a trend filter: buy when the MACD line crosses above "
                   "its signal line while price is above its 200-bar average, and sell "
                   "on the mirror image. The trade ends on the opposite cross or at an "
                   "ATR stop.")
    tfs = ("4H", "1D")
    modes = ("LO", "LS")
    grid = [
        {"fast": 12, "slow": 26, "signal": 9, "atr_stop": 2.0, "trend": True},
        {"fast": 12, "slow": 26, "signal": 9, "atr_stop": 3.0, "trend": True},
        {"fast": 8, "slow": 21, "signal": 5, "atr_stop": 2.0, "trend": True},
        {"fast": 8, "slow": 21, "signal": 5, "atr_stop": 3.0, "trend": True},
        {"fast": 19, "slow": 39, "signal": 9, "atr_stop": 2.0, "trend": True},
        {"fast": 19, "slow": 39, "signal": 9, "atr_stop": 3.0, "trend": True},
        {"fast": 12, "slow": 26, "signal": 9, "atr_stop": 2.0, "trend": False},
    ]
    warmup = 210

    def indicators(self, b):
        c, p = b["close"], self.p
        line, sig, _ = ta.macd(c, p["fast"], p["slow"], p["signal"])
        return {"up": ta.crossed_up(line, sig), "dn": ta.crossed_down(line, sig),
                "sma": ta.sma(c, 200), "atr": ta.atr(b["high"], b["low"], c, 14)}

    def on_bar(self, i, b, ind, pos):
        a = ind["atr"][i]
        if not a > 0:
            return None
        c, k = b["close"][i], self.p["atr_stop"]
        up, dn = bool(ind["up"][i]), bool(ind["dn"][i])
        # The trend filter gates entries only; a NaN average allows neither side.
        go_long, go_short = up, dn
        if self.p["trend"]:
            m = ind["sma"][i]
            go_long, go_short = up and c > m, dn and c < m
        buy = {"enter": 1, "stop": c - k * a}
        sell = {"enter": -1, "stop": c + k * a}
        if pos is None:
            return buy if go_long else sell if go_short else None
        # Opposite cross: always close; reverse only if the trend agrees.
        if pos["side"] > 0 and dn:
            return {"exit": True, **sell} if go_short else {"exit": True}
        if pos["side"] < 0 and up:
            return {"exit": True, **buy} if go_long else {"exit": True}
        return None
