"""Calendar seasonality: eight fixed hour-of-the-week hypotheses from the
literature on crypto and gold intraday and weekly effects. Each grid entry is
ONE of them: enter at a given UTC weekday and hour, on a given side, and leave
after a fixed number of hours. Nothing about price decides the entry.

Why it might not work after costs: the average drift over one session is a few
hundredths of a percent, well under the 0.20% round trip, and a published
calendar effect tends to fade once enough people trade it.
"""

import numpy as np

from stratlab import Strategy, register, ta

WEEKDAYS = (0, 1, 2, 3, 4)          # Monday = 0, as in datetime.weekday()
FRI, SAT, SUN = (4,), (5,), (6,)
ATR_STOP = 3.0                      # stop distance in ATR(24) of the 1H bars


@register
class Seasonality(Strategy):
    name = "seasonality"
    description = ("Calendar effects: buy or sell at a fixed day of the week and "
                   "hour (for example buy on Friday evening and hold over the "
                   "weekend), then close after a fixed number of hours. A wide "
                   "stop limits the loss if price moves hard the other way first.")
    tfs = ("1H",)
    modes = ("LS",)                 # the side is part of each hypothesis
    # days/hour are the UTC time the order FILLS; hold is in hours (= 1H bars).
    grid = [
        {"days": FRI, "hour": 21, "side": 1, "hold": 51},        # weekend drift
        {"days": SUN, "hour": 21, "side": 1, "hold": 24},        # Monday reversal
        {"days": WEEKDAYS, "hour": 13, "side": 1, "hold": 8},    # US session
        {"days": WEEKDAYS, "hour": 0, "side": 1, "hold": 8},     # Asia session
        {"days": WEEKDAYS, "hour": 7, "side": 1, "hold": 8},     # London session
        {"days": WEEKDAYS, "hour": 21, "side": 1, "hold": 15},   # overnight (non-US)
        {"days": FRI, "hour": 13, "side": -1, "hold": 8},        # Friday risk-off
        {"days": SAT, "hour": 0, "side": -1, "hold": 48},        # weekend fade
    ]
    warmup = 100                    # lets the ATR(24) smoothing settle

    def indicators(self, b):
        # b["time"] is the bar's OPEN. The signal bar is the one that CLOSES at
        # the stated time, so the order fills at that hour's open.
        t = b["time"] + 3600
        day = (t // 86400 + 3) % 7              # 1970-01-01 was a Thursday
        hour = t % 86400 // 3600
        go = np.isin(day, self.p["days"]) & (hour == self.p["hour"])
        return {"go": go, "atr": ta.atr(b["high"], b["low"], b["close"], 24)}

    def on_bar(self, i, b, ind, pos):
        a = ind["atr"][i]
        # Once in, the Book does all the exiting: the stop, or max_hold.
        if pos is not None or not ind["go"][i] or not a > 0:
            return None
        side = self.p["side"]
        return {"enter": side, "stop": b["close"][i] - side * ATR_STOP * a,
                "max_hold": self.p["hold"]}
