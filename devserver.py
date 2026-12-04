#!/usr/bin/env python
"""
Local dev server for website/.

`python -m http.server --directory website` serves the page but not /api/*,
so the paper panel renders its "unavailable" state and you learn nothing about
whether it works. This serves the same static files AND backs the paper
endpoints with the real papertrader state on this machine.

Two differences from production, both deliberate:

  * Arm/stop take effect IMMEDIATELY here. In production the website can only
    write an intent that the 15-minute GitHub Actions cron picks up, because
    the page and the engine share no process. Locally they do, so there is
    nothing to wait for.

  * The Supabase-backed endpoints (/api/signals, /api/history, /api/ticker,
    /api/candles) return empty unless SUPABASE_URL and a key are configured,
    in which case they proxy through. Empty is honest: the page shows
    "Waiting for first v2 sync" rather than inventing prices.

    python devserver.py                 # real local state, whatever it is
    python devserver.py --demo          # seed a realistic session to look at
    python devserver.py --port 8934
"""

import argparse
import http.cookies
import json
import os
import random
import threading
import time
import urllib.parse
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer

import accounts
import demotrader
import papertrader

HERE = os.path.dirname(os.path.abspath(__file__))
WEB = os.path.join(HERE, "website")

def _credentials():
    """Env vars first, then local_config.py -- the same order supa.py uses, so
    a machine already set up to run the engine needs no extra configuration to
    run this server. local_config.py is gitignored; nothing here is committed.
    """
    url = os.environ.get("SUPABASE_URL")
    key = (os.environ.get("SUPABASE_PUBLISHABLE_KEY")
           or os.environ.get("SUPABASE_SECRET_KEY"))
    if url and key:
        return url, key
    try:
        import supa
        return supa._config()
    except Exception:
        return None, None


SUPA_URL, SUPA_KEY = _credentials()
LIVE = False
# User accounts live in accounts.local.json here, Supabase in production.
# Start and Stop act at once locally, for the same reason paper-control does.
STORE = None


def seed_demo():
    """Build a paper session from real backtest trades.

    Uses actual rows from bt_trades.csv rather than invented numbers, so what
    the panel shows is a faithful picture of what this strategy does -- a
    losing drift toward the drawdown limit -- instead of a flattering mock.
    """
    import pandas as pd
    path = os.path.join(HERE, "bt_trades.csv")
    if not os.path.exists(path):
        return papertrader.new_session()
    rows = pd.read_csv(path).head(120).to_dict("records")
    st = papertrader.new_session({"max_trades": 60, "max_drawdown_r": 25.0})
    st["note"] = "demo session seeded from bt_trades.csv"
    for r in rows:
        st["trades"].append({
            "asset": r.get("asset", "XAUUSD"), "profile": r.get("profile", "SCALP"),
            "direction": r.get("direction", "LONG"),
            "entry": r.get("entry"), "exit": r.get("exit"),
            "exit_reason": r.get("exit_reason"), "bars_held": r.get("bars_held"),
            "r_multiple": float(r.get("r_multiple") or 0.0),
        })
        stop = papertrader.check_auto_stop(st)
        if stop:                      # let the real rule decide where it ends
            st["status"] = papertrader.STOPPED
            st["stop_reason"] = stop
            st["stopped_at"] = papertrader._iso(papertrader._now())
            break
    if st["status"] == papertrader.ARMED:
        st["open"]["XAUUSD|SCALP"] = {
            "asset": "XAUUSD", "profile": "SCALP", "direction": "LONG",
            "entry": 4361.20, "stop": 4348.90, "target": 4392.40,
            "risk": 12.30, "planned_rr": 2.5, "confluence": 66.4,
            "entry_time": "2026-09-21 09:15:00", "max_bars": 48,
        }
    return st


KRAKEN_TF = {"5m": 5, "15m": 15, "1h": 60, "4h": 240, "1d": 1440}
KRAKEN_PAIR = {"BTCUSD": "XBTUSD", "XAUUSD": "PAXGUSD", "ETHUSD": "ETHUSD"}


def fetch_candles(asset, tf):
    """Same sources as website/api/candles.js, so local and production charts
    show the same bars. Gold is Kraken PAXGUSD -- the instrument the engine
    fills paper orders on -- which is why the terminal computes floating P&L
    from these closes and not from /api/ticker (that averages PAXG with XAUT
    for display, and PAXG carries a ~$11 premium over XAUT)."""
    import requests
    if tf not in KRAKEN_TF:
        raise ValueError(f"unknown timeframe {tf!r}")
    if asset in KRAKEN_PAIR:
        r = requests.get("https://api.kraken.com/0/public/OHLC",
                         params={"pair": KRAKEN_PAIR[asset],
                                 "interval": KRAKEN_TF[tf]}, timeout=15)
        j = r.json()
        if j.get("error"):
            raise RuntimeError(", ".join(j["error"]))
        key = next(k for k in j["result"] if k != "last")
        return [{"time": int(row[0]), "open": float(row[1]), "high": float(row[2]),
                 "low": float(row[3]), "close": float(row[4])}
                for row in j["result"][key]]
    if asset == "XAGUSD":
        yf = {"5m": ("5m", "5d"), "15m": ("15m", "5d"), "1h": ("60m", "1mo"),
              "4h": ("60m", "3mo"), "1d": ("1d", "1y")}[tf]
        r = requests.get("https://query1.finance.yahoo.com/v8/finance/chart/SI=F",
                         params={"interval": yf[0], "range": yf[1]},
                         headers={"User-Agent": "Mozilla/5.0"}, timeout=15)
        res = r.json()["chart"]["result"][0]
        q = res["indicators"]["quote"][0]
        out = [{"time": int(t), "open": q["open"][i], "high": q["high"][i],
                "low": q["low"][i], "close": q["close"][i]}
               for i, t in enumerate(res.get("timestamp") or [])
               if None not in (q["open"][i], q["high"][i], q["low"][i], q["close"][i])]
        if tf == "4h":
            buckets = {}
            for c in out:
                b = c["time"] // 14400 * 14400
                if b not in buckets:
                    buckets[b] = dict(c, time=b)
                else:
                    x = buckets[b]
                    x["high"] = max(x["high"], c["high"])
                    x["low"] = min(x["low"], c["low"])
                    x["close"] = c["close"]
            out = [buckets[k] for k in sorted(buckets)]
        return out
    raise ValueError(f"unknown asset {asset!r}")


class Handler(SimpleHTTPRequestHandler):
    def __init__(self, *a, **k):
        super().__init__(*a, directory=WEB, **k)

    # -- helpers ------------------------------------------------------------
    def _json(self, obj, code=200, headers=None):
        body = json.dumps(obj, default=str).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(body)))
        for k, v in (headers or {}).items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(body)

    def _body(self):
        length = int(self.headers.get("Content-Length") or 0)
        try:
            return json.loads(self.rfile.read(length) or b"{}")
        except json.JSONDecodeError:
            return None

    def _user(self):
        try:
            c = http.cookies.SimpleCookie(self.headers.get("Cookie") or "")
        except http.cookies.CookieError:
            return None
        tok = c[accounts.COOKIE].value if accounts.COOKIE in c else None
        return accounts.read_session(STORE.secret, tok)

    def _session_cookie(self, token, max_age):
        # No Secure flag: this server is plain http on localhost. The Vercel
        # endpoint sets it, since production is https.
        return {"Set-Cookie": f"{accounts.COOKIE}={token}; Path=/; HttpOnly; "
                              f"SameSite=Lax; Max-Age={max_age}"}

    def _account(self, user):
        state, req = STORE.get(user["id"])
        return {"user": user,
                "wallet": accounts.wallet_view(STORE.txs(user["id"]), state, req),
                "paper": accounts.user_snapshot(state, req)}

    def _auth_post(self, body):
        action = body.get("action")
        if action == "logout":
            return self._json({"ok": True}, headers=self._session_cookie("", 0))
        if action == "register":
            u, err = STORE.add_user(body.get("username"), body.get("password"))
            if err:
                return self._json({"error": err}, 409 if "taken" in err else 400)
        elif action == "login":
            name, _ = accounts.check_username(body.get("username"))
            u = STORE.find_user(name)
            if not u or not accounts.verify_password(body.get("password") or "",
                                                     u["password_hash"]):
                return self._json({"error": "wrong username or password"}, 401)
        else:
            return self._json({"error": "action must be login, register or logout"}, 400)
        user = {"id": u["id"], "username": u["username"]}
        token = accounts.sign_session(STORE.secret, u["id"], u["username"])
        return self._json({"ok": True, "user": user},
                          headers=self._session_cookie(token, accounts.SESSION_DAYS * 86400))

    def _account_post(self, user, body):
        # Stop closes open orders at the latest price, so fetch prices before
        # taking the lock: the demo loop shouldn't wait on the network. The
        # lock makes each action one read-modify-write against that loop.
        bars = demo_bars() if body.get("action") == "stop" else None
        with STORE.lock:
            return self._account_act(user, body, bars)

    def _account_act(self, user, body, bars):
        uid, action = user["id"], body.get("action")
        state, req = STORE.get(uid)
        bal = accounts.wallet_balance(STORE.txs(uid))

        if action == "deposit":
            amt, err = accounts.parse_amount(body.get("amount"), accounts.MAX_DEPOSIT, "deposit")
            if err:
                return self._json({"error": err}, 400)
            method, code, err = accounts.deposit_method(body)
            if err:
                return self._json({"error": err}, code)
            STORE.add_tx(uid, "deposit", amt, method, "demo deposit")
            return self._json({"ok": True, "detail": f"${amt:,.2f} added to your wallet"})

        if action == "payout":
            if bal < 1:
                return self._json({"error": "your wallet is empty"}, 400)
            amt, err = accounts.parse_amount(body.get("amount"), bal, "payout")
            if err:
                return self._json({"error": err}, 400)
            STORE.add_tx(uid, "payout", -amt, "Demo bank account", "demo payout")
            return self._json({"ok": True, "detail": f"${amt:,.2f} paid out to your demo bank account"})

        if action == "start":
            if state.get("status") == papertrader.ARMED:
                return self._json({"error": "your account is already running -- stop it first"}, 409)
            if bal < 1:
                return self._json({"error": "your wallet is empty -- deposit first"}, 400)
            amt, err = accounts.parse_amount(body.get("amount"), bal)
            if err:
                return self._json({"error": err}, 400)
            try:
                lev = float(body.get("leverage", 1))
            except (TypeError, ValueError):
                lev = 0
            if not 1 <= lev <= 10:
                return self._json({"error": "leverage must be between 1 and 10"}, 400)
            STORE.add_tx(uid, "allocate", -amt, "Trading account", f"started at {lev:g}x")
            STORE.put(uid, accounts.new_demo_session(amt, lev, note=f"started by {user['username']}"))
            return self._json({"ok": True, "detail": f"trading started with ${amt:,.2f} at {lev:g}x; "
                                                      "the demo checks the market every minute here "
                                                      "(every engine cycle in production)"})

        if action == "stop":
            if state.get("status") != papertrader.ARMED:
                return self._json({"error": "your account isn't running"}, 409)
            n_open = len(state.get("open") or {})
            st, amt = accounts.settle(accounts.stop_and_close(state, bars or {}, "stopped by you"))
            if amt is not None:
                STORE.add_tx(uid, "return", amt, "Trading account", "stopped by you",
                             accounts.settle_ref(uid, state))
            STORE.put(uid, st)
            closed = f"{n_open} open order(s) closed at the current price; " if n_open else ""
            return self._json({"ok": True, "detail": f"trading stopped; {closed}"
                                                      f"${amt or 0:,.2f} returned to your wallet"})

        return self._json({"error": "action must be deposit, payout, start or stop"}, 400)

    def _supa(self, path, params):
        if not (SUPA_URL and SUPA_KEY):
            return None
        import requests
        try:
            r = requests.get(f"{SUPA_URL}/rest/v1/{path}", params=params,
                             headers={"apikey": SUPA_KEY,
                                      "Authorization": f"Bearer {SUPA_KEY}"},
                             timeout=10)
            return r.json() if r.ok else None
        except Exception:
            return None

    # -- routes -------------------------------------------------------------
    def do_GET(self):
        u = urllib.parse.urlparse(self.path)
        q = urllib.parse.parse_qs(u.query)

        # League accounts (livestrats.py) live only in production, so both
        # routes mirror the production rows, read-only, in every mode.
        if u.path == "/api/league":
            rows = self._supa("paper_state", {"and": "(id.gte.101,id.lte.199)",
                                              "select": "id,payload,updated_at",
                                              "order": "id.asc"}) or []
            out = []
            for row in rows:
                p = row.get("payload") or {}
                a = p.get("account")
                if not a or not p.get("league"):
                    continue
                keep = ("starting_balance", "balance", "pnl_usd", "return_pct", "orders_closed",
                        "wins", "fee_rate", "max_drawdown_pct", "open_orders")
                out.append({"row": row["id"], "status": p.get("status"),
                            "started_at": p.get("started_at"), "last_step": p.get("last_step"),
                            "league": p["league"], "account": {k: a.get(k) for k in keep}})
            return self._json(out)

        if u.path == "/api/paper" and (q.get("id") or ["1"])[0] != "1":
            try:
                rid = int(q["id"][0])
            except ValueError:
                rid = 0
            if not 101 <= rid <= 199:
                return self._json({"error": "id must be 1 or 101-199"}, 400)
            rows = self._supa("paper_state", {"id": f"eq.{rid}",
                                              "select": "payload,updated_at"}) or []
            if not rows:
                return self._json({"status": "DISARMED", "never_run": True})
            p = dict(rows[0].get("payload") or {})
            p.pop("_state", None)
            p["updated_at"] = rows[0].get("updated_at")
            return self._json(p)

        if u.path == "/api/paper":
            # --live mirrors the PRODUCTION account (Supabase); otherwise the
            # local paper_state.json, which is where `simulate --save` writes.
            st = (papertrader.load_state_remote_first() if LIVE
                  else papertrader.load_state())
            if st.get("status") == papertrader.DISARMED and not st.get("trades"):
                snap = papertrader.snapshot(st)
                snap["never_run"] = True
                return self._json(snap)
            return self._json(papertrader.snapshot(st))

        if u.path == "/api/auth":
            return self._json({"user": self._user()})

        if u.path == "/api/account":
            user = self._user()
            if not user:
                return self._json({"error": "log in first"}, 401)
            return self._json(self._account(user))

        if u.path == "/api/signals":
            return self._json(self._supa("signals_v2", {"select": "*"}) or [])

        if u.path == "/api/history":
            return self._json(self._supa("signal_history",
                                         {"select": "*", "limit": "200"}) or [])

        if u.path == "/api/ticker":
            asset = (q.get("asset") or ["XAUUSD"])[0]
            return self._json({"asset": asset, "price": None,
                               "note": "no live feed configured locally"})

        if u.path == "/api/candles":
            asset = (q.get("asset") or ["XAUUSD"])[0].upper()
            tf = (q.get("tf") or ["1h"])[0]
            try:
                return self._json({"asset": asset, "tf": tf,
                                   "candles": fetch_candles(asset, tf)})
            except Exception as e:
                return self._json({"error": str(e)}, 502)

        if u.path.startswith("/api/"):
            return self._json({"error": "not implemented locally"}, 404)

        return super().do_GET()

    def do_POST(self):
        u = urllib.parse.urlparse(self.path)
        if u.path in ("/api/auth", "/api/account"):
            body = self._body()
            if body is None:
                return self._json({"error": "body must be JSON"}, 400)
            if u.path == "/api/auth":
                return self._auth_post(body)
            user = self._user()
            if not user:
                return self._json({"error": "log in first"}, 401)
            return self._account_post(user, body)
        if u.path != "/api/paper-control":
            return self._json({"error": "not implemented locally"}, 404)
        if LIVE:
            # Read-only on purpose. Start REPLACES the account, so a stray
            # click in a local mirror would wipe a running production demo;
            # and acting locally while displaying production would show a
            # change that never happened.
            return self._json({"error": "live view is read-only",
                               "detail": "this screen mirrors the production "
                                         "account; start or stop it from the "
                                         "deployed site"}, 409)

        length = int(self.headers.get("Content-Length") or 0)
        try:
            body = json.loads(self.rfile.read(length) or b"{}")
        except json.JSONDecodeError:
            return self._json({"error": "body must be JSON"}, 400)

        action = body.get("action")
        if action == "arm":
            bal, lev = papertrader.parse_arm(
                f"arm:{body.get('balance', '')}:{body.get('leverage', '')}")
            papertrader.arm({"max_trades": 60, "max_drawdown_r": 25.0},
                            note="armed from local dev server",
                            balance=bal, max_leverage=lev)
            return self._json({"ok": True, "requested": "arm",
                               "detail": f"paper account started with ${bal:,.2f} "
                                         f"at {lev:g}x (immediate locally; in "
                                         "production this waits for the next "
                                         "15-minute engine cycle)"})
        if action == "disarm":
            papertrader.disarm("stopped from local dev server")
            return self._json({"ok": True, "requested": "disarm",
                               "detail": "session stopped (immediate locally)"})
        return self._json({"error": "action must be arm or disarm"}, 400)

    def log_message(self, fmt, *args):
        # log_error passes an HTTPStatus first, not the request line.
        if "/api/" in (str(args[0]) if args else ""):
            super().log_message(fmt, *args)


def demo_bars():
    """Live 5-minute candles for every demo asset, from the same sources as
    /api/candles. An asset whose feed fails is left out for this round."""
    out = {}
    for asset in demotrader.ASSETS:
        try:
            out[asset] = fetch_candles(asset, "5m")
        except Exception as e:
            print(f"demo: no {asset} candles: {e}", flush=True)
    return out


def demo_loop(interval=60):
    """Locally this server is the engine for user accounts: every minute it
    steps each running account on live candles. Production does the same
    from run_check_v2 on the engine's schedule."""
    while True:
        try:
            running = [uid for uid, row in list(STORE.db["paper"].items())
                       if (row.get("state") or {}).get("status") == papertrader.ARMED]
            if running:
                bars = demo_bars()
                with STORE.lock:
                    for uid in running:
                        state, req = STORE.get(uid)
                        if state.get("status") != papertrader.ARMED:
                            continue
                        state, events = demotrader.step(state, bars)
                        STORE.put(uid, state, req)
                        for e in events:
                            print(f"demo user {uid}: {e}", flush=True)
        except Exception as e:
            print(f"demo loop failed: {e}", flush=True)
        time.sleep(interval)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--port", type=int, default=8934)
    ap.add_argument("--live", action="store_true",
                    help="mirror the production paper account, read-only")
    ap.add_argument("--demo", action="store_true",
                    help="seed a paper session from bt_trades.csv to look at")
    a = ap.parse_args()
    global LIVE, STORE
    LIVE = a.live
    STORE = accounts.LocalStore()
    made = accounts.seed_local(STORE, quiet=True)
    if made:
        print(f"created local test user(s) from test_users.local.json: {', '.join(made)}")

    if a.demo:
        papertrader.save_state(seed_demo())
        print("seeded a demo paper session from bt_trades.csv")

    print(f"website  -> http://localhost:{a.port}")
    print(f"paper api-> http://localhost:{a.port}/api/paper")
    if not (SUPA_URL and SUPA_KEY):
        print("note: no SUPABASE_URL/key in env, so signal data is empty -- "
              "the paper panel still works")
    threading.Thread(target=demo_loop, daemon=True).start()
    ThreadingHTTPServer(("127.0.0.1", a.port), Handler).serve_forever()


if __name__ == "__main__":
    main()
