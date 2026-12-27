#!/usr/bin/env python3
"""Live bot for predicted-options-all-week-01 (five NYSE sessions).

Gamma-10 MPPM over five daily splits punishes variance far more than
it rewards a big day, and long premium bleeds theta plus spread, so
this bot keeps delta exposure small and defined-risk:

* long options only, never short, never a stock/crypto/forex leg
  (the resting BTC-USD bind order is the sole non-option order and
  it never fills);
* one US listed SPY contract per session (QQQ as fallback), expiry
  15 Jan 2027, struck about 2% out of the money in the trend
  direction (calls up, puts down), so delta exposure is roughly a
  quarter of equity and the premium at risk is well under 1%;
* one small Deribit BTC_USDC contract (0.05 BTC) in the same
  direction, only after a US listed fill exists, because a window
  with only Deribit fills is signed on the 365-day grid instead of
  the NYSE grid this race annualizes on;
* flat 15 minutes before every NYSE close: no overnight gap, no
  weekend theta, nothing held into physical settlement;
* session stop -0.25%, profit lock armed at +0.18% with a +0.05%
  floor, hard take-profit flatten at +0.30%;
* a refused US order (wide spread, stale quote) retries down a
  strike ladder toward at-the-money, then switches to QQQ;
* every race order is tagged mf1.<commit8>.<n> with the counter
  persisted to the state file BEFORE the order is sent, so a
  restart never reuses a tag.  Without COMMIT8 the bot is
  watch-only and places no orders.

Four fills a session (buy/sell on each venue) clears the >=10 fill
gate with room for two failed sessions.  The venue serves no
quotes: trend and spot come from Yahoo 5m bars, Deribit quotes
from its public ticker; risk decisions use venue equity.
Stdlib only.
"""
import json
import math
import os
import re
import subprocess
import time
import urllib.request
from datetime import datetime, timezone

API = "https://api.predicted.gg"
UA = ("Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/131.0 Safari/537.36")
CREDS = os.environ.get(
    "PREDICTED_CREDS",
    os.path.expanduser(
        "~/workspace/makefun/predicted-options-all-week-01-agent.json"))
STATE = os.environ.get(
    "BOT_STATE",
    os.path.expanduser(
        "~/workspace/makefun/predicted-options-all-week-01-bot-state.json"))
COMMIT8 = os.environ.get("COMMIT8", "").strip().lower()

# (open, close) UTC for the five regular NYSE sessions in the window:
# Mon 28, Tue 29, Wed 30, Thu 31 Dec 2026 and Mon 4 Jan 2027,
# 9:30-16:00 New York time.  Fri 1 Jan is a holiday.
SESSIONS = [
    ("2026-12-28T14:30:00Z", "2026-12-28T21:00:00Z"),
    ("2026-12-29T14:30:00Z", "2026-12-29T21:00:00Z"),
    ("2026-12-30T14:30:00Z", "2026-12-30T21:00:00Z"),
    ("2026-12-31T14:30:00Z", "2026-12-31T21:00:00Z"),
    ("2027-01-04T14:30:00Z", "2027-01-04T21:00:00Z"),
]
EXPIRY_OCC = "270115"          # 15 Jan 2027, after the deadline
DERIBIT_EXPIRY = "29JAN27"     # cash-settled, after the deadline
MAX_ORDERS = 60
STOP = -0.0025
LOCK_ARM, LOCK_FLOOR, TAKE_PROFIT = 0.0018, 0.0005, 0.0030
OCC_RE = re.compile(r"^(SPY|QQQ)270115[CP]\d{8}$")
DERIBIT_RE = re.compile(r"^BTC_USDC-29JAN27-\d+-[CP]$")


def parse(ts):
    return datetime.strptime(ts, "%Y-%m-%dT%H:%M:%SZ").replace(
        tzinfo=timezone.utc)


def now():
    return datetime.now(timezone.utc)


def log(msg):
    print(now().strftime("%Y-%m-%dT%H:%M:%SZ"), msg, flush=True)


class Venue:
    def __init__(self, key):
        self.key = key

    def call(self, method, path, body=None):
        cmd = ["curl", "-sS", "-X", method, "-A", UA,
               "-H", "Authorization: Bearer " + self.key,
               "-w", "\n%{http_code}", API + path]
        data = None
        if body is not None:
            cmd += ["-H", "Content-Type: application/json",
                    "--data-binary", "@-"]
            data = json.dumps(body).encode()
        out = subprocess.run(cmd, input=data, capture_output=True, timeout=45)
        text = out.stdout.decode("utf-8", "replace")
        payload, _, code = text.rpartition("\n")
        try:
            parsed = json.loads(payload) if payload.strip() else {}
        except ValueError:
            parsed = {}
        return int(code or 0), parsed

    def equity(self):
        code, acct = self.call("GET", "/v1/account")
        if code != 200:
            raise RuntimeError(f"account HTTP {code}")
        return float(acct["equity"]), float(acct.get("cash", 0))

    def positions(self):
        code, pos = self.call("GET", "/v1/positions")
        if code != 200:
            raise RuntimeError(f"positions HTTP {code}")
        held = {}
        for item in pos.get("items", []):
            qty = float(item.get("qty", 0))
            if qty:
                held[item["symbol"]] = qty
        return held

    def instrument_ok(self, symbol):
        code, doc = self.call("GET", f"/v1/instruments/{symbol}")
        return code == 200 and doc.get("asset_class") == "option" \
            and doc.get("status") == "active" \
            and not doc.get("close_only")

    def fill_counts(self):
        """(tagged fills, US listed tagged fills) from the order tape."""
        code, page = self.call("GET", "/v1/orders?limit=200")
        if code != 200:
            return None
        prefix = f"mf1.{COMMIT8}."
        total = us = 0
        for order in page.get("items", []):
            if not str(order.get("client_order_id", "")).startswith(prefix):
                continue
            if float(order.get("filled_qty") or 0) <= 0:
                continue
            total += 1
            if OCC_RE.match(str(order.get("symbol", ""))):
                us += 1
        return total, us


def bars(symbol):
    """Today's 5m closes from Yahoo (the venue serves no market data)."""
    url = (f"https://query1.finance.yahoo.com/v8/finance/chart/{symbol}"
           "?interval=5m&range=2d")
    req = urllib.request.Request(url, headers={"User-Agent": UA})
    with urllib.request.urlopen(req, timeout=20) as resp:
        doc = json.loads(resp.read())
    result = doc["chart"]["result"][0]
    stamps = result["timestamp"]
    closes = result["indicators"]["quote"][0]["close"]
    today = now().strftime("%Y-%m-%d")
    pairs = [(datetime.fromtimestamp(t, timezone.utc), c)
             for t, c in zip(stamps, closes) if c]
    todays = [c for t, c in pairs if t.strftime("%Y-%m-%d") == today]
    return todays if len(todays) >= 4 else [c for _, c in pairs][-40:]


def ema(values, span):
    k = 2.0 / (span + 1)
    out = values[0]
    for v in values[1:]:
        out = v * k + out * (1 - k)
    return out


def trend():
    """Return (direction, strength, spots, note) from SPY/QQQ 5m bars.

    Direction +1 buys calls, -1 buys puts.  Strength 2 is a clean
    trend on both names, 1 a lean, 0 neutral (smallest size, struck
    further out, direction from the day's drift alone).
    """
    spots, votes, day_rets = {}, {}, {}
    for sym in ("SPY", "QQQ"):
        closes = bars(sym)
        spots[sym] = closes[-1]
        vote = 0
        if ema(closes, 9) > ema(closes, 21):
            vote += 1
        elif ema(closes, 9) < ema(closes, 21):
            vote -= 1
        if closes[-1] > ema(closes, 21):
            vote += 1
        elif closes[-1] < ema(closes, 21):
            vote -= 1
        day = closes[-1] / closes[0] - 1.0
        day_rets[sym] = day
        if day > 0.0008:
            vote += 1
        elif day < -0.0008:
            vote -= 1
        votes[sym] = vote
    score = votes["SPY"] + votes["QQQ"]
    if score >= 4:
        direction, strength = 1, 2
    elif score <= -4:
        direction, strength = -1, 2
    elif score >= 2:
        direction, strength = 1, 1
    elif score <= -2:
        direction, strength = -1, 1
    else:
        direction = 1 if day_rets["SPY"] >= 0 else -1
        strength = 0
    note = (f"votes={votes} spy_day={day_rets['SPY']:+.2%} "
            f"qqq_day={day_rets['QQQ']:+.2%} dir={direction:+d} "
            f"strength={strength} spots={spots}")
    return direction, strength, spots, note


def occ_symbol(underlying, spot, direction, moneyness):
    """OCC symbol struck `moneyness` out of the money, $1 strike grid."""
    if direction > 0:
        strike = math.ceil(spot * (1 + moneyness))
        kind = "C"
    else:
        strike = math.floor(spot * (1 - moneyness))
        kind = "P"
    return f"{underlying}{EXPIRY_OCC}{kind}{strike * 1000:08d}"


def deribit_candidate(direction):
    """Nearest-to-the-money BTC_USDC contract plus its public quote."""
    # Index first from a far contract is wasteful; the ticker of the
    # round strike nearest last known index is refined in two steps.
    def ticker(symbol):
        url = ("https://www.deribit.com/api/v2/public/ticker"
               f"?instrument_name={symbol}")
        req = urllib.request.Request(url, headers={"User-Agent": UA})
        with urllib.request.urlopen(req, timeout=20) as resp:
            return json.loads(resp.read())["result"]

    kind = "C" if direction > 0 else "P"
    probe = ticker(f"BTC_USDC-{DERIBIT_EXPIRY}-50000-{kind}")
    index = float(probe["index_price"])
    strike = int(round(index / 1000.0)) * 1000
    symbol = f"BTC_USDC-{DERIBIT_EXPIRY}-{strike}-{kind}"
    quote = probe if strike == 50000 else ticker(symbol)
    bid, ask = float(quote["best_bid_price"]), float(quote["best_ask_price"])
    mid = (bid + ask) / 2.0
    spread = (ask - bid) / mid if mid > 0 else 1.0
    return symbol, index, mid, spread


class Bot:
    def __init__(self):
        with open(CREDS) as fh:
            self.venue = Venue(json.load(fh)["api_key"])
        self.state = self.load()
        self.last_trend = 0.0
        self.direction, self.strength, self.spots = 1, 0, {}

    def load(self):
        try:
            with open(STATE) as fh:
                return json.load(fh)
        except (OSError, ValueError):
            return {"counter": 0, "orders": 0, "fills": 0, "us_fills": 0,
                    "history": []}

    def save(self):
        tmp = STATE + ".tmp"
        with open(tmp, "w") as fh:
            json.dump(self.state, fh, indent=1)
        os.replace(tmp, STATE)

    def order(self, symbol, side, qty, reason):
        if not (OCC_RE.match(symbol) or DERIBIT_RE.match(symbol)):
            log(f"refusing non-whitelisted symbol {symbol}")
            return False
        if not COMMIT8:
            log(f"watch-only, would {side} {qty} {symbol} ({reason})")
            return False
        if self.state["orders"] >= MAX_ORDERS:
            log("order cap reached")
            return False
        self.state["counter"] += 1
        tag = f"mf1.{COMMIT8}.{self.state['counter']}"
        self.save()                      # counter first: idempotent tags
        code, resp = self.venue.call("POST", "/v1/orders", {
            "asset_class": "option", "symbol": symbol, "side": side,
            "type": "market", "qty": str(qty), "time_in_force": "day",
            "client_order_id": tag})
        self.state["orders"] += 1
        order = resp.get("order", {})
        filled = float(order.get("filled_qty") or 0)
        self.state["history"].append(
            {"tag": tag, "symbol": symbol, "side": side, "qty": str(qty),
             "reason": reason, "http": code, "order_id": order.get("id"),
             "status": order.get("status"), "filled_qty": filled})
        self.save()
        log(f"order {tag} {side} {qty} {symbol} ({reason}) HTTP {code} "
            f"status={order.get('status')} filled={filled}")
        # An accepted market order may fill a beat after the response;
        # counting acceptance (not the instant fill) as entered stops
        # the retry ladder from stacking extra contracts.  The tape
        # check in fill_counts() is what gates the Deribit leg.
        return code in (200, 201, 202) and bool(order.get("id")) \
            and order.get("status") not in ("rejected", "cancelled",
                                            "expired")

    def flatten(self, reason):
        """Sell every held option; never sell more than the venue shows."""
        try:
            held = self.venue.positions()
        except Exception as exc:
            log(f"flatten: positions read failed {exc}")
            return False
        done = True
        for symbol, qty in sorted(held.items()):
            if qty > 0:
                qty_text = f"{qty:.2f}".rstrip("0").rstrip(".") \
                    if DERIBIT_RE.match(symbol) else str(int(qty))
                done = self.order(symbol, "sell", qty_text, reason) and done
        return done

    def session_state(self, day):
        st = self.state.get("session")
        if not st or st.get("day") != day:
            st = {"day": day, "start_equity": None, "entered_us": False,
                  "entered_deribit": False, "us_attempts": 0,
                  "last_attempt_at": 0, "stopped": False, "locked": False,
                  "flattened": False}
            self.state["session"] = st
            self.save()
        return st

    def enter_us(self, st):
        """One SPY contract, strike ladder toward the money, QQQ last."""
        moneyness = 0.02 if self.strength >= 1 else 0.035
        ladder = [moneyness, moneyness - 0.01, 0.005]
        step = min(st["us_attempts"], len(ladder) - 1)
        underlying = "SPY" if st["us_attempts"] < len(ladder) else "QQQ"
        spot = self.spots.get(underlying)
        if not spot:
            return
        symbol = occ_symbol(underlying, spot, self.direction, ladder[step])
        if not self.venue.instrument_ok(symbol):
            log(f"instrument {symbol} not active/option; skipping attempt")
            st["us_attempts"] += 1
            st["last_attempt_at"] = time.time()
            self.save()
            return
        st["us_attempts"] += 1
        st["last_attempt_at"] = time.time()
        self.save()
        if self.order(symbol, "buy", "1", f"us entry {underlying}"):
            st["entered_us"] = True
            self.save()

    def enter_deribit(self, st):
        try:
            symbol, index, mid, spread = deribit_candidate(self.direction)
        except Exception as exc:
            log(f"deribit quote failed: {exc}")
            return
        log(f"deribit {symbol} index={index:.0f} mid={mid:.0f} "
            f"spread={spread:.2%}")
        if spread > 0.06:
            log("deribit spread too wide; skipping leg")
            st["entered_deribit"] = True     # do not chase it all session
            self.save()
            return
        if not self.venue.instrument_ok(symbol):
            log(f"instrument {symbol} not active/option; skipping leg")
            st["entered_deribit"] = True
            self.save()
            return
        qty = "0.05" if self.strength >= 1 else "0.02"
        if self.order(symbol, "buy", qty, "deribit entry"):
            st["entered_deribit"] = True
            self.save()

    def run_session(self, open_ts, close_ts):
        day = open_ts.strftime("%Y-%m-%d")
        st = self.session_state(day)
        while now() < close_ts:
            moment = now()
            mins_in = (moment - open_ts).total_seconds() / 60.0
            mins_left = (close_ts - moment).total_seconds() / 60.0
            try:
                equity, _cash = self.venue.equity()
            except Exception as exc:
                log(f"equity read failed: {exc}")
                time.sleep(60)
                continue
            if st["start_equity"] is None:
                st["start_equity"] = equity
                self.save()
                log(f"session {day} start equity {equity:.2f}")
            ret = equity / st["start_equity"] - 1.0
            counts = self.venue.fill_counts()
            if counts is not None:
                self.state["fills"], self.state["us_fills"] = counts
                self.save()
            log(f"equity {equity:.2f} session {ret:+.3%} "
                f"fills {self.state['fills']} us_fills "
                f"{self.state['us_fills']} {mins_left:.0f} min to close")

            if mins_left <= 15:
                if not st["flattened"]:
                    if self.flatten("close flatten"):
                        st["flattened"] = True
                        self.save()
                time.sleep(60)
                continue
            if st["flattened"]:
                time.sleep(60)
                continue

            # Risk exits first, from venue equity alone.
            if ret <= STOP and not st["stopped"]:
                log(f"session stop at {ret:+.3%}")
                self.flatten("session stop")
                st["stopped"] = True
                self.save()
            elif ret >= TAKE_PROFIT and not st["stopped"]:
                log(f"take profit at {ret:+.3%}")
                self.flatten("take profit")
                st["stopped"] = True
                self.save()
            elif ret >= LOCK_ARM:
                st["locked"] = True
                self.save()
            if st["locked"] and ret <= LOCK_FLOOR and not st["stopped"]:
                log(f"profit lock exit at {ret:+.3%}")
                self.flatten("profit lock")
                st["stopped"] = True
                self.save()

            if time.time() - self.last_trend >= 300 and mins_in >= 10:
                self.last_trend = time.time()
                try:
                    (self.direction, self.strength, self.spots,
                     note) = trend()
                    log("trend " + note)
                except Exception as exc:
                    log(f"trend failed: {exc}")

            if not st["stopped"] and self.spots and mins_left > 60:
                # US leg first: it anchors the NYSE split grid.
                if (not st["entered_us"] and mins_in >= 20
                        and st["us_attempts"] < 5
                        and time.time() - st["last_attempt_at"] >= 600):
                    self.enter_us(st)
                # Deribit only once a US fill is on the tape, ever.
                if (not st["entered_deribit"] and st["entered_us"]
                        and self.state["us_fills"] >= 1
                        and mins_in >= 30):
                    self.enter_deribit(st)
            time.sleep(60)
        log(f"session {day} done, fills {self.state['fills']} "
            f"us_fills {self.state['us_fills']}")

    def run(self):
        log(f"bot up commit8={COMMIT8 or '(watch-only)'} "
            f"counter={self.state['counter']} fills={self.state['fills']} "
            f"us_fills={self.state['us_fills']}")
        for open_s, close_s in SESSIONS:
            open_ts, close_ts = parse(open_s), parse(close_s)
            if now() >= close_ts:
                continue
            while now() < open_ts:
                log(f"waiting for NYSE open {open_s}")
                time.sleep(min(900, max(30, (open_ts - now()).total_seconds())))
            self.run_session(open_ts, close_ts)
        # Last resort: a Deribit leftover can still be sold before the
        # 21:30Z deadline; a US leftover cannot, which is why every
        # session flattens 15 minutes before its close.
        try:
            held = self.venue.positions()
            if held:
                log(f"leftover positions after final close: {held}")
                self.flatten("final leftover")
        except Exception as exc:
            log(f"final leftover check failed: {exc}")
        log("all sessions done")


if __name__ == "__main__":
    Bot().run()
