"""Copy one user's demo orders onto a MetaTrader 5 account through MetaApi.

OFF unless every switch below is set, and DEMO-only unless the owner sets
BROKER_ALLOW_REAL=yes himself. Nothing here ever runs on its own initiative:
each engine cycle it compares the user's demo account (accounts.user_cycle)
with the MT5 account and makes MT5 match it --

  * a demo order that opened in the last few minutes and isn't on MT5 yet
    is opened there at market, then given the same stop DISTANCE (and
    target distance, if the order has a target) from MT5's own fill price
    (the broker's price differs a little from Kraken/Yahoo, so copying the
    absolute prices could put a stop on the wrong side). If the stop can't
    be set, the position is closed at once: nothing is left open without a
    stop;
  * when a demo order's trailing stop moves, the MT5 stop moves by the same
    amount, measured from MT5's fill -- only ever tighter, never looser;
  * an MT5 position of ours whose demo order has closed is closed;
  * the size is the demo order's size scaled by MT5 equity / demo balance,
    rounded down to the broker's lot step; under the broker's minimum lot
    the order is skipped, never rounded up.

It needs a hedging MT5 account, where every order is its own position: the
demo can hold a trend order and a dip order on one market at once, which a
netting account would merge into one position, so on one it refuses to act.

Safety locks: at most BROKER_MAX_OPEN positions; if equity falls
BROKER_MAX_DAILY_LOSS_PCT below the day's starting equity every position of
ours is closed and nothing new opens until the next UTC day. Only positions
whose clientId starts with TAG are ever touched -- anything the owner opens
by hand is left alone.

The repository is public, so its logs are too: this module prints counts
and symbols, never balances, logins or tokens.

Environment (GitHub secrets / variables):
  METAAPI_TOKEN, METAAPI_ACCOUNT_ID   secrets, from app.metaapi.cloud
  METAAPI_URL        client API URL for the account's region, from the
                     app's API access page (default: new-york)
  BROKER_MIRROR      "on" to act; anything else = off
  BROKER_USER        the website username whose demo account is copied
  BROKER_ALLOW_REAL  "yes" lets it trade a REAL account (default: no)
  BROKER_MAX_OPEN, BROKER_MAX_DAILY_LOSS_PCT   defaults 4 and 3
"""

import datetime as dt
import hashlib
import os
import sys

TAG = "GSB"                  # clientId prefix: positions this module owns
STATE_ROW = 900              # paper_state row for the mirror's own memory
# Only copy demo orders opened this recently. A 4-hour candle is seen within
# one 5-minute engine loop of its close, a silver one 20 minutes late
# (demotrader.GRACE), so 30 minutes copies every fresh order and no stale one.
FRESH_SECS = 30 * 60
DEFAULT_URL = "https://mt-client-api-v1.new-york.agiliumtrade.ai"
OK_CODES = {"ERR_NO_ERROR", "TRADE_RETCODE_PLACED", "TRADE_RETCODE_DONE",
            "TRADE_RETCODE_DONE_PARTIAL", "TRADE_RETCODE_NO_CHANGES"}
SUFFIXES = ("", "m", "c", "z")   # Exness: XAUUSDm on Standard accounts, etc.


class BrokerError(Exception):
    pass


def settings(env=None):
    e = os.environ if env is None else env
    def num(k, d):
        try:
            return float(e.get(k) or d)
        except ValueError:
            return d
    return {
        "token": e.get("METAAPI_TOKEN") or "",
        "account": e.get("METAAPI_ACCOUNT_ID") or "",
        "url": (e.get("METAAPI_URL") or DEFAULT_URL).rstrip("/"),
        "on": (e.get("BROKER_MIRROR") or "").strip().lower() == "on",
        "user": (e.get("BROKER_USER") or "").strip().lower(),
        "allow_real": (e.get("BROKER_ALLOW_REAL") or "").strip().lower() == "yes",
        "max_open": int(num("BROKER_MAX_OPEN", 4)),
        "max_loss_pct": num("BROKER_MAX_DAILY_LOSS_PCT", 3.0),
    }


def why_off(cfg):
    """None when the mirror may run, else the reason it stays off."""
    if not cfg["on"]:
        return "BROKER_MIRROR is not on"
    if not cfg["token"] or not cfg["account"]:
        return "METAAPI_TOKEN / METAAPI_ACCOUNT_ID not set"
    if not cfg["user"]:
        return "BROKER_USER not set"
    return None


class MetaApi:
    """The few MetaApi client REST calls the mirror needs."""

    def __init__(self, cfg, http=None):
        if http is None:
            import requests as http
        self.http = http
        self.base = f"{cfg['url']}/users/current/accounts/{cfg['account']}"
        self.h = {"auth-token": cfg["token"], "Content-Type": "application/json"}

    def _get(self, path):
        r = self.http.get(self.base + path, headers=self.h, timeout=20)
        if r.status_code != 200:
            raise BrokerError(f"GET {path.split('/')[1]} -> HTTP {r.status_code}")
        return r.json()

    def info(self):
        return self._get("/account-information")

    def positions(self):
        return self._get("/positions")

    def symbols(self):
        return self._get("/symbols")

    def spec(self, symbol):
        return self._get(f"/symbols/{symbol}/specification")

    def trade(self, body):
        r = self.http.post(self.base + "/trade", json=body, headers=self.h, timeout=30)
        try:
            j = r.json()
        except ValueError:
            j = {}
        code = j.get("stringCode")
        if r.status_code != 200 or code not in OK_CODES:
            raise BrokerError(f"{body.get('actionType')} {body.get('symbol', '')} refused: "
                              f"HTTP {r.status_code} {code or ''} {str(j.get('message', ''))[:80]}")
        return j


# ------------------------------------------------------------- pure parts --

def client_id(order):
    """Stable id for one demo order, inside MetaApi's 31-character limit."""
    raw = f"{order['asset']}|{order['entry_time']}|{order['direction']}"
    return f"{TAG}_{hashlib.sha1(raw.encode()).hexdigest()[:12]}"


def broker_symbol(asset, available):
    for s in SUFFIXES:
        if asset + s in available:
            return asset + s
    return None


def lots(units, scale, spec):
    """Demo units -> broker lots, rounded DOWN to the step; None if under the
    broker's minimum (never rounded up: that would bet more than the demo)."""
    contract = float(spec.get("contractSize") or 1.0)
    step = float(spec.get("volumeStep") or 0.01)
    vmin = float(spec.get("minVolume") or step)
    vmax = float(spec.get("maxVolume") or 1e9)
    raw = units * scale / contract
    vol = min(int(raw / step + 1e-9) * step, vmax)
    vol = round(vol, 8)
    return vol if vol >= vmin else None


def plan(demo_open, ours, now_u, max_open, halted):
    """(to_open, to_close): demo orders to copy and MT5 positions to close.
    `ours` = MT5 positions whose clientId starts with TAG."""
    want = {client_id(o): o for o in demo_open}
    have = {p.get("clientId"): p for p in ours}
    to_close = [p for cid, p in have.items() if halted or cid not in want]
    to_open = []
    if not halted:
        room = max_open - (len(have) - len(to_close))
        for cid, o in sorted(want.items(), key=lambda kv: kv[1].get("entry_u", 0)):
            if cid in have or room <= 0:
                continue
            if now_u - int(o.get("entry_u") or 0) > FRESH_SECS:
                continue           # too old: the price has moved on
            to_open.append(o)
            room -= 1
    return to_open, to_close


# ------------------------------------------------------------------ cycle --

def _demo_state(username):
    """The named user's demo state, or None. Looks the id up by exact
    username, so a missing or misspelt name copies nobody, never someone else."""
    import accounts
    url, h = accounts._remote()
    if not url:
        return None
    requests, headers = h
    r = requests.get(f"{url}/rest/v1/{accounts.USERS_TABLE}",
                     params={"username": f"eq.{username}", "select": "id"},
                     headers=headers, timeout=15)
    r.raise_for_status()
    ids = [u["id"] for u in r.json()]
    if len(ids) != 1:
        return None
    r = requests.get(f"{url}/rest/v1/{accounts.USER_TABLE}",
                     params={"user_id": f"eq.{ids[0]}", "select": "payload"},
                     headers=headers, timeout=15)
    r.raise_for_status()
    rows = r.json()
    return ((rows[0].get("payload") or {}).get("_state") or None) if rows else None


def cycle(env=None, api=None, demo_state=None, store=None, now=None):
    """One mirror pass. Returns a short list of what it did (also printed)."""
    cfg = settings(env)
    off = why_off(cfg)
    if off:
        return [f"broker mirror off: {off}"]
    api = api or MetaApi(cfg)
    if store is None:
        import livestrats
        store = (lambda: livestrats.pull_state(STATE_ROW),
                 lambda s: livestrats.push(STATE_ROW, {"_state": s}))
    load, save = store
    now = now or dt.datetime.now(dt.timezone.utc)
    now_u = int(now.timestamp())
    log = []

    info = api.info()
    kind = info.get("type")
    if kind != "ACCOUNT_TRADE_MODE_DEMO" and not cfg["allow_real"]:
        return [f"broker mirror refused: account is {kind or 'unknown'}, "
                "and BROKER_ALLOW_REAL is not yes"]
    mode = str(info.get("marginMode") or "")
    if mode and "HEDGING" not in mode:
        return [f"broker mirror refused: account mode is {mode}; the demo can hold two "
                "orders on one market, which needs a hedging account"]
    equity = float(info.get("equity") or 0.0)

    mem = load() or {}
    day = now.strftime("%Y-%m-%d")
    if mem.get("day") != day:
        mem = {"day": day, "day_start_equity": equity, "halted": False}
    if equity < mem["day_start_equity"] * (1 - cfg["max_loss_pct"] / 100.0):
        if not mem.get("halted"):
            log.append(f"daily loss limit ({cfg['max_loss_pct']:g}%) reached: closing all, "
                       "no new orders until tomorrow (UTC)")
        mem["halted"] = True

    st = demo_state if demo_state is not None else _demo_state(cfg["user"])
    running = bool(st) and st.get("status") == "ARMED"
    demo_open = list((st or {}).get("open", {}).values()) if running else []
    demo_bal = float(((st or {}).get("account") or {}).get("balance") or 0.0)

    ours = [p for p in api.positions() if str(p.get("clientId") or "").startswith(TAG + "_")]
    to_open, to_close = plan(demo_open, ours, now_u, cfg["max_open"],
                             mem.get("halted") or not running)
    want = {client_id(o): o for o in demo_open}

    for p in to_close:
        try:
            api.trade({"actionType": "POSITION_CLOSE_ID", "positionId": p["id"]})
            log.append(f"closed {p.get('symbol')}")
        except BrokerError as e:
            log.append(f"close failed: {e}")

    # Trailing stops: the demo moved its stop, MT5 follows by the same amount.
    closing = {p.get("id") for p in to_close}
    for p in ours:
        o = want.get(p.get("clientId"))
        if not o or p.get("id") in closing or p.get("openPrice") is None:
            continue
        fill = float(p["openPrice"])
        sl = fill + (o["stop"] - o["entry"])
        cur, tol = p.get("stopLoss"), abs(fill) * 1e-4
        if cur is not None and ((sl <= cur + tol) if o["direction"] == "LONG" else (sl >= cur - tol)):
            continue           # only ever tighter, and not for crumbs
        levels = {"stopLoss": sl}
        if p.get("takeProfit") is not None:
            levels["takeProfit"] = p["takeProfit"]
        try:
            api.trade(dict({"actionType": "POSITION_MODIFY", "positionId": p["id"]}, **levels))
            log.append(f"stop moved on {p.get('symbol')}")
        except BrokerError as e:
            log.append(f"stop move failed on {p.get('symbol')}: {e}")

    symbols = set(api.symbols()) if to_open else set()
    scale = equity / demo_bal if demo_bal > 0 else 0.0
    for o in to_open:
        sym = broker_symbol(o["asset"], symbols)
        if not sym:
            log.append(f"skip {o['asset']}: broker has no such symbol")
            continue
        vol = lots(o["units"], scale, api.spec(sym))
        if vol is None:
            log.append(f"skip {sym}: under the broker's minimum lot")
            continue
        cid = client_id(o)
        buy = o["direction"] == "LONG"
        try:
            res = api.trade({"actionType": "ORDER_TYPE_BUY" if buy else "ORDER_TYPE_SELL",
                             "symbol": sym, "volume": vol, "clientId": cid})
        except BrokerError as e:
            log.append(f"open failed: {e}")
            continue
        pid = res.get("positionId")
        pos = next((p for p in api.positions()
                    if p.get("id") == pid or p.get("clientId") == cid), None)
        try:
            if not pos:
                raise BrokerError("new position not found")
            fill = float(pos["openPrice"])
            sgn = 1 if buy else -1
            levels = {"stopLoss": fill - sgn * abs(o["entry"] - o["stop"])}
            if o.get("target") is not None:      # trend orders have none
                levels["takeProfit"] = fill + sgn * abs(o["target"] - o["entry"])
            api.trade(dict({"actionType": "POSITION_MODIFY", "positionId": pos["id"]}, **levels))
            log.append(f"opened {sym} {'BUY' if buy else 'SELL'} {vol:g} lots")
        except BrokerError as e:
            # Never leave a position without its stop.
            log.append(f"stop/target failed ({e}); closing {sym}")
            if pos:
                try:
                    api.trade({"actionType": "POSITION_CLOSE_ID", "positionId": pos["id"]})
                except BrokerError as e2:
                    log.append(f"CLOSE FAILED, check MT5 by hand: {e2}")

    mem["last_run"] = now.isoformat()
    save(mem)
    if not log:
        log.append(f"in step: {len(ours) - len(to_close)} position(s) copied")
    return log


def main():
    try:
        for line in cycle():
            print(f"  broker: {line}")
    except Exception as e:      # an observer must never stop the engine
        print(f"  broker: cycle failed: {type(e).__name__}: {str(e)[:120]}", file=sys.stderr)


if __name__ == "__main__":
    main()
