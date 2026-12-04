"""Ichimoku cloud breakout: trade in the direction price leaves the cloud.

Tenkan and Kijun are the midpoints of the high-low range over a short and a
medium window. Senkou A (their average) and Senkou B (the midpoint over a long
window) are drawn one Kijun length ahead, so the cloud at bar i is made of
values from bar i - kijun; that shift is causal. The Chikou span is left out
because it compares a bar with one that has not happened yet.

Why it might not pay after costs: the cloud is built from ranges that are
weeks old, so price has usually travelled a long way before it clears it, and
in a sideways market it crosses the cloud and the Kijun back and forth, paying
0.20% each time.
"""

import numpy as np

from stratlab import Strategy, register, ta


def _mid(h, l, n):
    return (ta.highest(h, n) + ta.lowest(l, n)) / 2.0


def _ahead(x, n):
    """x drawn n bars ahead: element i holds x[i - n]."""
    out = np.full(len(x), np.nan)
    out[n:] = x[:-n]
    return out


def _first(x):
    """True only on the bar where x turns from False to True."""
    out = x.copy()
    out[1:] &= ~x[:-1]
    return out


@register
class Ichimoku(Strategy):
    name = "ichimoku"
    description = ("Ichimoku cloud breakout: buy when price closes above the cloud, "
                   "a band drawn from the highs and lows of recent weeks, while the "
                   "fast midline is above the slow one; sell on the mirror image "
                   "below it. The trade ends when price closes back across the slow "
                   "midline, or at an ATR stop.")
    tfs = ("4H", "1D")
    grid = [
        {"tenkan": 9, "kijun": 26, "senkou": 52, "atr_stop": 3.0},
        {"tenkan": 9, "kijun": 26, "senkou": 52, "atr_stop": 2.0},
        {"tenkan": 9, "kijun": 26, "senkou": 52, "atr_stop": 4.0},
        {"tenkan": 20, "kijun": 60, "senkou": 120, "atr_stop": 3.0},
        {"tenkan": 20, "kijun": 60, "senkou": 120, "atr_stop": 2.0},
        {"tenkan": 20, "kijun": 60, "senkou": 120, "atr_stop": 4.0},
    ]
    warmup = 200          # the slow cloud needs 120 + 60 bars, plus one for the edge

    def indicators(self, b):
        h, l, c = b["high"], b["low"], b["close"]
        p = self.p
        tenkan, kijun = _mid(h, l, p["tenkan"]), _mid(h, l, p["kijun"])
        span_a = _ahead((tenkan + kijun) / 2.0, p["kijun"])
        span_b = _ahead(_mid(h, l, p["senkou"]), p["kijun"])
        top, bottom = np.maximum(span_a, span_b), np.minimum(span_a, span_b)
        # A signal whose own exit rule is already met (close on the wrong side
        # of the Kijun) is skipped: it would be opened and closed for the cost.
        up = _first((c > top) & (tenkan > kijun)) & (c > kijun)
        dn = _first((c < bottom) & (tenkan < kijun)) & (c < kijun)
        return {"up": up, "dn": dn, "kijun": kijun,
                "atr": ta.atr(h, l, c, 14)}

    def on_bar(self, i, b, ind, pos):
        c, a, k = b["close"][i], ind["atr"][i], self.p["atr_stop"]
        entry = None
        if a > 0 and ind["up"][i]:
            entry = {"enter": 1, "stop": c - k * a}
        elif a > 0 and ind["dn"][i]:
            entry = {"enter": -1, "stop": c + k * a}
        if pos is None:
            return entry
        # Exit on a close across the Kijun. A signal on that same bar can only
        # be the opposite one (see indicators), so the position reverses.
        if pos["side"] * (c - ind["kijun"][i]) < 0:
            return {"exit": True, **(entry or {})}
        return None
