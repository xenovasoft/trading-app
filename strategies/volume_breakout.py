"""Breakout confirmed by volume.

Buy when a bar closes above the highest high of the previous N bars on volume
well above its 20-bar average; sell short on the mirror break of the N-bar low.
The trade is closed when price closes back through EMA(20).

Why it might not work after costs: the bar that breaks out on heavy volume has
usually already made most of its move, so the fill at the next open is late,
and the many breakouts that fail straight away each cost a stop or an EMA exit
plus 0.20%, which the few that turn into trends have to pay for.
"""

from stratlab import Strategy, register, ta


@register
class VolumeBreakout(Strategy):
    name = "volume_breakout"
    description = ("Breakout with volume: buy when price closes above its recent "
                   "high on unusually heavy trading, and sell on the mirror break "
                   "of its recent low. The trade is closed when price slips back "
                   "through its 20-bar average, with an ATR stop in case it fails fast.")
    tfs = ("4H", "1H")
    modes = ("LO", "LS")
    grid = [{"n": n, "vol_mult": v, "atr_stop": s}
            for n in (20, 50) for v in (1.5, 2.0) for s in (2.0, 3.0)]
    warmup = 100

    def indicators(self, b):
        h, l, c, vol = b["high"], b["low"], b["close"], b["volume"]
        n = self.p["n"]
        ema = ta.ema(c, 20)
        busy = vol > self.p["vol_mult"] * ta.sma(vol, 20)
        # A signal on the wrong side of EMA(20) would be closed by the exit
        # rule on the very next bar, so it is not taken.
        return {"long": busy & (c > ta.prev_highest(h, n)) & (c > ema),
                "short": busy & (c < ta.prev_lowest(l, n)) & (c < ema),
                "ema": ema, "atr": ta.atr(h, l, c, 14)}

    def on_bar(self, i, b, ind, pos):
        a = ind["atr"][i]
        c, k = b["close"][i], self.p["atr_stop"]
        entry = None
        if a > 0:
            if ind["long"][i]:
                entry = {"enter": 1, "stop": c - k * a}
            elif ind["short"][i]:
                entry = {"enter": -1, "stop": c + k * a}
        if pos is None:
            return entry
        e = ind["ema"][i]
        if (pos["side"] > 0 and c < e) or (pos["side"] < 0 and c > e):
            # Past the EMA only the opposite breakout can be signalling:
            # close, and take the other side if the mode allows it.
            return {"exit": True, **(entry or {})}
        return None
