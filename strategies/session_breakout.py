"""Asian-range breakout: trade the first close outside the 00:00-07:00 UTC
range during London and New York hours, one trade a day, flat by 21:00 UTC.

Why it might not work after costs: it is a day trade with only a few hours to
run, most range breaks are false and fall back inside, and the 0.20% round
trip is a large slice of the move that is left once a break has confirmed.
"""

import numpy as np

from stratlab import Strategy, register

DAY = 86400
# Seconds after 00:00 UTC.
ASIA_END, LAST_ENTRY, FLAT = 7 * 3600, 16 * 3600, 21 * 3600


@register
class SessionBreakout(Strategy):
    name = "session_breakout"
    description = ("Marks the high and low of the quiet overnight hours (00:00 to "
                   "07:00 UTC), then buys the first close above that range or sells "
                   "the first close below it. At most one trade a day, with the stop "
                   "inside the range, and everything is closed by 21:00 UTC.")
    tfs = ("15M", "1H")
    grid = [
        {"stop": "full", "t": None},
        {"stop": "full", "t": 1.0},
        {"stop": "full", "t": 2.0},
        {"stop": "mid", "t": None},
        {"stop": "mid", "t": 1.0},
        {"stop": "mid", "t": 2.0},
    ]
    warmup = 100          # a full day of 15-minute bars

    def indicators(self, b):
        t = b["time"]
        n = len(t)
        step = int(np.diff(t).min()) if n > 1 else 3600      # bar length, seconds
        sod = t % DAY
        day, secs = (t // DAY).tolist(), sod.tolist()
        h, l, c = b["high"].tolist(), b["low"].tolist(), b["close"].tolist()
        hi, lo = np.full(n, np.nan), np.full(n, np.nan)
        sig = np.zeros(n, dtype=np.int8)      # +1 / -1 on the day's first breakout bar
        cur, seen, done = None, 0, True
        a_hi = a_lo = np.nan
        for i in range(n):
            if day[i] != cur:
                cur, seen, done = day[i], 0, False
                a_hi, a_lo = -np.inf, np.inf
            if secs[i] < ASIA_END:
                seen += 1
                a_hi, a_lo = max(a_hi, h[i]), min(a_lo, l[i])
                continue
            # A day whose Asian session is not all there (an exchange outage,
            # or the day a live window happens to start on) is not traded, so
            # the range never depends on how much history is loaded.
            if seen != ASIA_END // step:
                continue
            hi[i], lo[i] = a_hi, a_lo
            if not done and secs[i] < LAST_ENTRY:
                if c[i] > a_hi:
                    sig[i], done = 1, True
                elif c[i] < a_lo:
                    sig[i], done = -1, True
        # True on the bar that CLOSES at 21:00 UTC (and later ones that day):
        # an exit decided there fills at the 21:00 open.
        return {"sig": sig, "hi": hi, "lo": lo, "flat": sod + step >= FLAT}

    def on_bar(self, i, b, ind, pos):
        if pos is not None:
            # A position from an earlier day can only be left over if the feed
            # skipped the 21:00 bars; close it as well.
            stale = b["time"][i] // DAY != pos["entry_time"] // DAY
            return {"exit": True} if ind["flat"][i] or stale else None
        side = int(ind["sig"][i])
        if side == 0:
            return None
        hi, lo = float(ind["hi"][i]), float(ind["lo"][i])
        rng = hi - lo
        if not rng > 0:
            return None
        edge, far = (hi, lo) if side > 0 else (lo, hi)
        stop = far if self.p["stop"] == "full" else (hi + lo) / 2.0
        # The target is measured from the edge that broke, not from the fill.
        k = self.p["t"]
        target = edge + side * k * rng if k else None
        return {"enter": side, "stop": stop, "target": target}
