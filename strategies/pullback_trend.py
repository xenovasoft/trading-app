"""Trend pullback continuation: in an established trend, wait for price to dip
back to its 20-bar average and close back through it, then trade with the trend.

Why it might NOT work after costs: the stop sits just beyond a single bar, so
it is tight and often hit by ordinary noise (on 1H it is frequently under the
0.60% minimum and the trade is refused), and SMA50 > SMA200 stays true long
after a trend has turned into a range, where every failed bounce pays the
0.20% round trip.
"""

from stratlab import Strategy, register, ta


@register
class PullbackTrend(Strategy):
    name = "pullback_trend"
    description = ("Trades with an established trend, but only after price has dipped "
                   "back to its 20-bar average and closed back through it. The stop sits "
                   "just beyond the dip, and the trade is closed when price closes back "
                   "across the 50-bar average (or at a fixed profit target in some variants).")
    tfs = ("4H", "1H")
    # k: target as a multiple of the stop distance (None = no target).
    # rsi_max: longs need RSI(14) below it, shorts above 100 - it (None = no filter).
    grid = [
        {"k": None, "rsi_max": None},
        {"k": 2.0, "rsi_max": None},
        {"k": 3.0, "rsi_max": None},
        {"k": None, "rsi_max": 60},
        {"k": 2.0, "rsi_max": 60},
        {"k": 3.0, "rsi_max": 60},
    ]
    warmup = 210

    def indicators(self, b):
        h, l, c = b["high"], b["low"], b["close"]
        return {"ema": ta.ema(c, 20), "mid": ta.sma(c, 50), "slow": ta.sma(c, 200),
                "rsi": ta.rsi(c, 14), "atr": ta.atr(h, l, c, 14)}

    def on_bar(self, i, b, ind, pos):
        o, h, l, c = b["open"][i], b["high"][i], b["low"][i], b["close"][i]
        e, mid, slow = ind["ema"][i], ind["mid"][i], ind["slow"][i]
        a, r = ind["atr"][i], ind["rsi"][i]
        k, rmax = self.p["k"], self.p["rsi_max"]
        entry = None
        if a > 0:
            # "c > mid" / "c < mid": never open a trade whose exit rule (a close
            # across SMA50) is already true on the signal bar.
            if (mid > slow and c > slow and c > mid and l <= e < c and c > o
                    and (rmax is None or r < rmax)):
                stop = l - 0.5 * a
                # The fill (next open) is unknown here, so the target is
                # measured from the signal bar's close.
                entry = {"enter": 1, "stop": stop,
                         "target": None if k is None else c + k * (c - stop)}
            elif (mid < slow and c < slow and c < mid and h >= e > c and c < o
                    and (rmax is None or r > 100 - rmax)):
                stop = h + 0.5 * a
                entry = {"enter": -1, "stop": stop,
                         "target": None if k is None else c - k * (stop - c)}
        if pos is None:
            return entry
        # Close back across SMA50: leave. If the opposite setup fires on this
        # same bar, take it; signals while a trade is open are otherwise ignored.
        if pos["side"] * (c - mid) < 0:
            if entry and entry["enter"] != pos["side"]:
                return {"exit": True, **entry}
            return {"exit": True}
        return None
