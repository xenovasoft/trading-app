"""EMA crossover trend following. Also the reference for how a family is written."""

from stratlab import Strategy, register, ta


@register
class EmaCross(Strategy):
    name = "ema_cross"
    description = ("Trend following: buy when the fast average crosses above the "
                   "slow one, sell when it crosses below. An ATR stop limits the "
                   "loss if the trend fails before the opposite cross.")
    tfs = ("4H", "1D")
    grid = [
        {"fast": 20, "slow": 50, "atr_stop": 3.0},
        {"fast": 10, "slow": 30, "atr_stop": 3.0},
        {"fast": 20, "slow": 100, "atr_stop": 3.0},
        {"fast": 50, "slow": 200, "atr_stop": 3.0},
        {"fast": 20, "slow": 50, "atr_stop": 5.0},
        {"fast": 50, "slow": 200, "atr_stop": 5.0},
    ]
    warmup = 210

    def indicators(self, b):
        c = b["close"]
        f, s = ta.ema(c, self.p["fast"]), ta.ema(c, self.p["slow"])
        return {"up": ta.crossed_up(f, s), "dn": ta.crossed_down(f, s),
                "atr": ta.atr(b["high"], b["low"], c, 14)}

    def on_bar(self, i, b, ind, pos):
        a = ind["atr"][i]
        if not a > 0:
            return None
        c, k = b["close"][i], self.p["atr_stop"]
        buy = {"enter": 1, "stop": c - k * a}
        sell = {"enter": -1, "stop": c + k * a}
        if pos is None:
            return buy if ind["up"][i] else sell if ind["dn"][i] else None
        # Opposite cross: close, and take the other side if the mode allows it.
        if pos["side"] > 0 and ind["dn"][i]:
            return {"exit": True, **sell}
        if pos["side"] < 0 and ind["up"][i]:
            return {"exit": True, **buy}
        return None
