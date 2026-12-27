"""Crocodile Perps Week: low-leverage BTC/ETH/SOL perpetual trend bot.

Runs outside the sandbox against predicted.gg. Pure standard library.
Prices come from Hyperliquid's public API (no key); predicted.gg itself
serves account/positions only.

Strategy sketch (MPPM gamma=10 punishes variance, so stay small):
  - 15m EMA fast/slow cross per coin, filtered by the 1h EMA trend.
  - ~8% of equity notional per symbol, 24% total cap (leverage < 1x).
  - 1.2% adverse move stops a position; +2% takes half off and trails
    the rest above cost.
  - Daily -1.2% or total -2.5% flattens and halts; +3% halves the cap,
    +5% flattens and locks the week (keeping only minimal fill upkeep).
  - No new entries in the last 6h; flat 30 minutes before the deadline.

Env: CT_API_KEY, COMMIT8 (8 hex), BOT_STATE_DIR, DRY_RUN=1,
     DEADLINE_ISO (default 2027-01-02T23:48:00Z), TICK_SECONDS.

Every order payload carries time_in_force="gtc": perps trade 24/7, and
the API rejects an omitted/empty value ("time_in_force \\"\\" is not day
or gtc", seen live on the first round-2 order) instead of defaulting.
"""
import fcntl
import http.client
import json
import math
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from decimal import Decimal, ROUND_FLOOR, ROUND_HALF_UP, InvalidOperation

API = os.environ.get("CT_API_URL", "https://api.predicted.gg").rstrip("/")
HL = "https://api.hyperliquid.xyz/info"
UA = ("Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/131.0 Safari/537.36")
COINS = ["BTC", "ETH", "SOL"]
PER_SYMBOL_FRAC = 0.08
TOTAL_FRAC = 0.24
STOP_PCT = 0.012
TAKE_PCT = 0.02
DAILY_STOP = -0.012
TOTAL_STOP = -0.025
LOCK_HALF = 0.03
LOCK_FULL = 0.05
MIN_HOLD_SEC = 3600
MAX_ORDERS_PER_DAY = 24
DEADLINE_DEFAULT = "2027-01-02T23:48:00Z"
# Conservative fallbacks if the instrument lookup fails. SOL-PERP trades
# in 0.01 steps (a fixed 4-decimal qty like 134.3003 is rejected 400),
# BTC/ETH in 0.0001 steps. Live values from /v1/instruments win.
DEFAULT_RULES = {
    "SOL": {"qty_increment": "0.01", "min_qty": "0.01",
            "price_increment": "0.0001"},
    "BTC": {"qty_increment": "0.0001", "min_qty": "0.0001",
            "price_increment": "0.0001"},
    "ETH": {"qty_increment": "0.0001", "min_qty": "0.0001",
            "price_increment": "0.0001"},
}
FALLBACK_RULE = {"qty_increment": "0.01", "min_qty": "0.01",
                 "price_increment": "0.0001"}
# OrderRequest required fields (openapi): client_order_id, symbol,
# asset_class, side, type, time_in_force. qty travels as a string;
# limit_price only on limit orders. Perps are 24/7, so gtc, not day.
TIME_IN_FORCE = "gtc"
ORDER_REQUIRED_FIELDS = ("client_order_id", "symbol", "asset_class",
                         "side", "type", "time_in_force", "qty")


def _dec(v, default=None):
    try:
        d = Decimal(str(v))
        return d if d > 0 else default
    except (InvalidOperation, ValueError, TypeError):
        return default


def floor_to_increment(qty, increment):
    """Largest multiple of increment not exceeding qty (Decimal)."""
    inc = _dec(increment)
    q = _dec(qty)
    if inc is None or q is None:
        return None
    steps = (q / inc).to_integral_value(rounding=ROUND_FLOOR)
    return steps * inc


def fmt_decimal(value, increment):
    """Exact string for value, keeping the increment's decimal places
    (134.30 for a 0.01 step, not a float artefact like 134.30000001)."""
    inc = _dec(increment)
    if inc is None:
        return format(value.normalize(), "f")
    places = max(0, -inc.as_tuple().exponent)
    return f"{value:.{places}f}"


def round_price(price, increment):
    """Round a limit price to price_increment and Hyperliquid's
    five-significant-figure rule for perps."""
    inc = _dec(increment)
    p = _dec(price)
    if p is None:
        return None
    # Five significant figures imply a decimal quantum from the leading
    # digit. Round ONCE to whichever is coarser, that quantum or the
    # price increment: rounding to the increment first and then to five
    # figures double-rounds (59.123456 -> 59.1235 -> 59.124, wrong).
    sig_quantum = Decimal(1).scaleb(p.adjusted() - 4)
    if inc is None or sig_quantum >= inc:
        return p.quantize(sig_quantum, rounding=ROUND_HALF_UP)
    steps = (p / inc).to_integral_value(rounding=ROUND_HALF_UP)
    return steps * inc


def log(msg):
    print(datetime.now(timezone.utc).isoformat(), msg, flush=True)


def order_payload_problem(payload):
    """None if payload matches OrderRequest, else a short reason.

    Checked right before sending (and again on the retry path, which
    mutates the payload): a missing/empty time_in_force or any other
    required field must stop the order locally with a clear log line
    instead of earning a 400 from the API.
    """
    for field in ORDER_REQUIRED_FIELDS:
        value = payload.get(field)
        if value is None or (isinstance(value, str) and not value):
            return f"missing/empty {field}"
    if payload["time_in_force"] not in ("day", "gtc"):
        return f"time_in_force {payload['time_in_force']!r} not day/gtc"
    if payload["side"] not in ("buy", "sell"):
        return f"side {payload['side']!r} not buy/sell"
    if payload["type"] not in ("market", "limit"):
        return f"type {payload['type']!r} not market/limit"
    if not isinstance(payload["qty"], str):
        return "qty must be a string"
    if payload["type"] == "limit" and not payload.get("limit_price"):
        return "limit order without limit_price"
    if payload["type"] == "market" and "limit_price" in payload:
        return "market order carries limit_price"
    return None


def parse_iso(s):
    return datetime.fromisoformat(s.replace("Z", "+00:00")).timestamp()


def atomic_write(path, data):
    tmp = path + ".tmp"
    with open(tmp, "w") as f:
        json.dump(data, f, sort_keys=True)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, path)


class Client:
    def __init__(self, key):
        self.key = key

    def call(self, method, url, payload=None, auth=True, tries=3):
        body = json.dumps(payload).encode() if payload is not None else None
        for attempt in range(tries):
            try:
                headers = {"User-Agent": UA}
                if auth:
                    headers["Authorization"] = "Bearer " + self.key
                if body is not None:
                    headers["Content-Type"] = "application/json"
                req = urllib.request.Request(url, data=body, method=method,
                                             headers=headers)
                with urllib.request.urlopen(req, timeout=25) as resp:
                    raw = resp.read()
                    return resp.status, (json.loads(raw) if raw else {})
            except urllib.error.HTTPError as e:
                try:
                    raw = e.read()
                    return e.code, (json.loads(raw) if raw else {})
                except Exception:
                    return e.code, {}
            except (http.client.IncompleteRead,
                    http.client.RemoteDisconnected, urllib.error.URLError,
                    TimeoutError, ConnectionError, OSError) as e:
                log(f"http retry {method} {url} {type(e).__name__}")
                time.sleep(min(2 ** attempt * 2, 20))
        return None, {}

    def get(self, path):
        return self.call("GET", API + path)

    def hl(self, payload):
        return self.call("POST", HL, payload, auth=False)


def fnum(v, default=0.0):
    try:
        return float(v)
    except (TypeError, ValueError):
        return default


def ema(values, span):
    if not values:
        return None
    k = 2.0 / (span + 1)
    out = values[0]
    for v in values[1:]:
        out = v * k + out * (1 - k)
    return out


class Bot:
    def __init__(self):
        self.key = os.environ.get("CT_API_KEY", "")
        self.commit8 = os.environ.get("COMMIT8", "")
        if not self.key:
            sys.exit("CT_API_KEY missing")
        if not re.fullmatch(r"[0-9a-f]{8}", self.commit8 or ""):
            sys.exit("COMMIT8 must be 8 lowercase hex chars")
        self.dry = os.environ.get("DRY_RUN") == "1"
        self.state_dir = os.path.expanduser(
            os.environ.get("BOT_STATE_DIR", "~/croc-perps-week-state"))
        os.makedirs(self.state_dir, exist_ok=True)
        self.deadline = parse_iso(os.environ.get("DEADLINE_ISO",
                                                 DEADLINE_DEFAULT))
        self.tick_sec = int(os.environ.get("TICK_SECONDS", "240"))
        self.client = Client(self.key)
        self.state_path = os.path.join(self.state_dir, "bot-state.json")
        self.state = self.load_state()
        self.lock_fd = None
        self.instrument_cache = {}

    def load_state(self):
        base = {"order_counter": 0, "positions_meta": {}, "halted": False,
                "halt_reason": "", "peak_equity": 0.0, "start_equity": 0.0,
                "day": "", "day_start_equity": 0.0, "orders_today": 0,
                "fills_estimate": 0, "started_at": time.time()}
        try:
            with open(self.state_path) as f:
                base.update(json.load(f))
        except (OSError, ValueError):
            pass
        return base

    def save_state(self):
        atomic_write(self.state_path, self.state)

    def acquire_lock(self):
        path = os.path.join(self.state_dir, "bot.lock")
        self.lock_fd = open(path, "a+")
        try:
            fcntl.flock(self.lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            sys.exit("another bot instance holds the lock")

    def heartbeat(self, equity, npos, note):
        atomic_write(os.path.join(self.state_dir, "heartbeat.json"), {
            "ts": datetime.now(timezone.utc).isoformat(),
            "equity": equity, "positions": npos,
            "orders_sent": self.state["order_counter"],
            "halted": self.state["halted"], "note": note,
            "dry_run": self.dry})

    # ---- market data -------------------------------------------------
    def candles(self, coin, interval, hours):
        now_ms = int(time.time() * 1000)
        status, data = self.client.hl({
            "type": "candleSnapshot",
            "req": {"coin": coin, "interval": interval,
                    "startTime": now_ms - hours * 3600 * 1000,
                    "endTime": now_ms}})
        if status != 200 or not isinstance(data, list) or len(data) < 30:
            return None
        closes = [fnum(c.get("c")) for c in data if fnum(c.get("c")) > 0]
        # Reject stale feeds: the newest candle must be recent, else the
        # EMA signal would trade on old prices.
        last_t = fnum(data[-1].get("t"))
        interval_ms = {"15m": 900_000, "1h": 3_600_000}.get(interval, 900_000)
        if last_t and time.time() * 1000 - last_t > interval_ms * 3:
            log(f"stale {coin} {interval} candles; skipping signal")
            return None
        return closes or None

    def signal(self, coin):
        """+1 long, -1 short, 0 flat/unknown; also returns last price."""
        c15 = self.candles(coin, "15m", 30)
        c1h = self.candles(coin, "1h", 72)
        if not c15 or not c1h:
            return 0, (c15[-1] if c15 else None)
        fast, slow = ema(c15, 9), ema(c15, 26)
        trend_fast, trend_slow = ema(c1h, 12), ema(c1h, 36)
        price = c15[-1]
        gap = (fast - slow) / price
        if gap > 0.0008 and trend_fast > trend_slow:
            return 1, price
        if gap < -0.0008 and trend_fast < trend_slow:
            return -1, price
        return 0, price

    # ---- account -----------------------------------------------------
    def account(self):
        status, data = self.client.get("/v1/account")
        if status != 200 or not isinstance(data, dict):
            return None
        acct = data.get("account", data)
        equity = None
        for field in ("equity", "account_value", "balance", "cash",
                      "available_cash", "starting_cash"):
            if acct.get(field) is not None:
                equity = fnum(acct[field])
                break
        if equity is None or equity <= 0:
            return None
        return equity

    def positions(self):
        status, data = self.client.get("/v1/positions")
        if status != 200:
            return None
        if isinstance(data, dict):
            rows = data.get("items", data.get("positions", []))
        else:
            rows = data
        if not isinstance(rows, list):
            return None
        out = {}
        for row in rows:
            symbol = str(row.get("symbol", ""))
            qty = fnum(row.get("qty", row.get("quantity", 0)))
            if not symbol.endswith("-PERP.HYPERLIQUID") or qty == 0:
                continue
            out[symbol] = {
                "qty": qty,
                "avg_cost": fnum(row.get("avg_cost")),       # per unit
                "cost_basis": fnum(row.get("cost_basis")),   # total
                "mark_price": fnum(row.get("mark_price")),
                "market_value": fnum(row.get("market_value")),
                "unrealized_pnl": row.get("unrealized_pnl"),
            }
        return out

    # ---- orders ------------------------------------------------------
    def instrument(self, symbol, refresh=False):
        """Trading rules for symbol, cached; conservative defaults if
        the lookup fails so an order is never sent unrounded."""
        if not refresh and symbol in self.instrument_cache:
            return self.instrument_cache[symbol]
        coin = symbol.split("-")[0].upper()
        rules = dict(DEFAULT_RULES.get(coin, FALLBACK_RULE))
        quoted = urllib.parse.quote(symbol, safe="")
        status, data = self.client.get(f"/v1/instruments/{quoted}")
        if status == 200 and isinstance(data, dict):
            row = data
            for nest in ("instrument", "data", "item"):
                if isinstance(data.get(nest), dict):
                    row = data[nest]
                    break
            for field in ("qty_increment", "min_qty", "price_increment"):
                if _dec(row.get(field)) is not None:
                    rules[field] = str(row[field])
            log(f"instrument {symbol} qty_increment={rules['qty_increment']}"
                f" min_qty={rules['min_qty']}"
                f" price_increment={rules['price_increment']}")
        else:
            log(f"instrument {symbol} lookup -> {status}; "
                f"using defaults {rules}")
        self.instrument_cache[symbol] = rules
        return rules

    def rounded_qty(self, symbol, qty, refresh=False):
        """(qty string, Decimal qty, rules) floored to qty_increment,
        or (None, None, rules) when below min_qty."""
        rules = self.instrument(symbol, refresh=refresh)
        floored = floor_to_increment(abs(qty), rules["qty_increment"])
        min_qty = _dec(rules["min_qty"], Decimal(0))
        if floored is None or floored <= 0 or floored < min_qty:
            return None, None, rules
        return fmt_decimal(floored, rules["qty_increment"]), floored, rules

    def fmt_qty(self, qty, symbol=None):
        if symbol is not None:
            text, _, _ = self.rounded_qty(symbol, qty)
            return text
        q = abs(qty)
        if q >= 1:
            return f"{q:.4f}".rstrip("0").rstrip(".")
        return f"{q:.6f}".rstrip("0").rstrip(".")

    def place(self, symbol, side, qty, limit_price=None):
        """qty target delta in units (positive); side buy/sell.

        Qty is floored to the instrument's qty_increment before sending
        (SOL-PERP steps are 0.01; an unrounded 134.3003 earns a 400).
        A limit price, if ever used, is rounded to price_increment and
        Hyperliquid's five-significant-figure rule.
        """
        if qty <= 0:
            return False
        if self.state["orders_today"] >= MAX_ORDERS_PER_DAY and not self.dry:
            log("daily order cap reached")
            return False
        qty_text, qty_dec, rules = self.rounded_qty(symbol, qty)
        if qty_text is None:
            log(f"order skipped {side} {symbol} qty={qty} below "
                f"min_qty={rules['min_qty']} "
                f"(qty_increment={rules['qty_increment']})")
            return False
        self.state["order_counter"] += 1
        n = self.state["order_counter"]
        # time_in_force is required and has no server default: omitting
        # it sends "" and the API 400s. Market orders carry it too.
        payload = {"symbol": symbol, "asset_class": "crypto", "side": side,
                   "type": "market", "qty": qty_text,
                   "time_in_force": TIME_IN_FORCE,
                   "client_order_id": f"mf1.{self.commit8}.{n}"}
        if limit_price is not None:
            price = round_price(limit_price, rules["price_increment"])
            if price is None:
                log(f"order skipped {side} {symbol}: bad limit price")
                return False
            payload["type"] = "limit"
            payload["limit_price"] = fmt_decimal(
                price, rules["price_increment"])
        problem = order_payload_problem(payload)
        if problem:
            log(f"order skipped {side} {symbol}: invalid payload "
                f"({problem}) {payload}")
            return False
        self.save_state()
        if self.dry:
            log(f"DRY order {payload}")
            return True
        status, resp = self.client.call("POST", API + "/v1/orders", payload)
        ok = status is not None and 200 <= status < 300
        log(f"order {payload['client_order_id']} {side} {symbol} "
            f"qty={payload['qty']} tif={payload['time_in_force']} "
            f"-> {status} ok={ok} resp={resp}")
        if not ok and status in (400, 422):
            # Re-fetch the rules (cache may be stale), re-round the
            # original qty to the fresh increment, retry exactly once.
            # Never blind-shrink: halving an unrounded qty stays invalid.
            retry_text, retry_dec, rules = self.rounded_qty(
                symbol, qty, refresh=True)
            if retry_text is not None and retry_dec == qty_dec:
                # Same rounded qty was just rejected; step down a single
                # increment in case the rejection was size-related.
                inc = _dec(rules["qty_increment"])
                stepped = retry_dec - inc if inc else None
                if stepped is not None and \
                        stepped >= _dec(rules["min_qty"], Decimal(0)):
                    retry_text = fmt_decimal(stepped,
                                             rules["qty_increment"])
                    retry_dec = stepped
                else:
                    retry_text = None
            if retry_text is not None:
                payload["qty"] = retry_text
                if limit_price is not None:
                    price = round_price(limit_price,
                                        rules["price_increment"])
                    payload["limit_price"] = fmt_decimal(
                        price, rules["price_increment"])
                self.state["order_counter"] += 1
                payload["client_order_id"] = \
                    f"mf1.{self.commit8}.{self.state['order_counter']}"
                # The retry mutates qty/client_order_id in place; pin
                # time_in_force again and re-validate the whole payload
                # so a mutation can never drop a required field.
                payload["time_in_force"] = TIME_IN_FORCE
                problem = order_payload_problem(payload)
                if problem:
                    log(f"order retry skipped {side} {symbol}: invalid "
                        f"payload ({problem}) {payload}")
                    return False
                self.save_state()
                status, resp = self.client.call("POST", API + "/v1/orders",
                                                payload)
                ok = status is not None and 200 <= status < 300
                log(f"order retry {payload['client_order_id']} {side} "
                    f"{symbol} qty={payload['qty']} -> {status} "
                    f"ok={ok} resp={resp}")
            else:
                log(f"order retry skipped {side} {symbol}: re-rounded "
                    f"qty below min_qty={rules['min_qty']}")
        if ok:
            self.state["orders_today"] += 1
            self.state["fills_estimate"] += 1
            self.save_state()
            time.sleep(3)  # let the fill land before reconciling
        return ok

    def flatten(self, positions, reason):
        for symbol, pos in list(positions.items()):
            side = "sell" if pos["qty"] > 0 else "buy"
            log(f"flatten {symbol} qty={pos['qty']} ({reason})")
            if self.place(symbol, side, abs(pos["qty"])):
                self.state["positions_meta"].pop(symbol, None)
                positions = self.positions() or positions
        self.save_state()

    # ---- main tick ---------------------------------------------------
    def tick(self):
        now = time.time()
        equity = self.account()
        positions = self.positions()
        if equity is None or positions is None:
            self.heartbeat(equity or 0, 0, "account/positions unreadable")
            log("account or positions unreadable; no orders this tick")
            return
        st = self.state
        if st["start_equity"] <= 0:
            st["start_equity"] = equity
        st["peak_equity"] = max(st["peak_equity"], equity)
        today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
        if st["day"] != today:
            st["day"] = today
            st["day_start_equity"] = equity
            st["orders_today"] = 0
        start = st["start_equity"]
        total_ret = equity / start - 1 if start else 0
        day_ret = equity / st["day_start_equity"] - 1 \
            if st["day_start_equity"] else 0
        prev_equity = st.get("last_equity", equity)
        delta = equity - prev_equity
        st["last_equity"] = equity
        # Hourly funding lands in equity; logging the per-tick delta
        # makes funding drag visible next to price PnL.
        log(f"equity={equity:.2f} delta={delta:+.2f} start={start:.2f} "
            f"ret={total_ret:+.3%} day={day_ret:+.3%} "
            f"positions={len(positions)} fills_est={st['fills_estimate']} "
            f"halted={st['halted']}")

        # hard portfolio gates first
        if now >= self.deadline - 1800:
            self.flatten(positions, "deadline")
            st["halted"] = True
            st["halt_reason"] = "deadline"
        elif total_ret <= TOTAL_STOP or day_ret <= DAILY_STOP:
            self.flatten(positions, "portfolio stop")
            if total_ret <= TOTAL_STOP:
                st["halted"] = True
                st["halt_reason"] = "total stop"
        elif total_ret >= LOCK_FULL and st["fills_estimate"] >= 10:
            self.flatten(positions, "profit lock")
            st["halted"] = True
            st["halt_reason"] = "profit lock"
        if st["halted"]:
            self.save_state()
            self.heartbeat(equity, len(positions),
                           "halted: " + st["halt_reason"])
            return

        cap_frac = TOTAL_FRAC / 2 if total_ret >= LOCK_HALF else TOTAL_FRAC
        per_frac = PER_SYMBOL_FRAC / 2 if total_ret >= LOCK_HALF \
            else PER_SYMBOL_FRAC
        no_new = now >= self.deadline - 6 * 3600
        # day-4 fill upkeep: guarantee >=10 fills without churn
        elapsed_days = (now - st["started_at"]) / 86400
        fill_upkeep = elapsed_days >= 3 and st["fills_estimate"] < 8

        gross = sum(abs(p["qty"]) * (p["mark_price"] or p["avg_cost"])
                    for p in positions.values())

        for coin in COINS:
            symbol = f"{coin}-PERP.HYPERLIQUID"
            sig, price = self.signal(coin)
            if not price:
                continue
            pos = positions.get(symbol)
            meta = st["positions_meta"].get(symbol, {})

            if pos:
                qty, avg = pos["qty"], pos["avg_cost"]
                mark = pos["mark_price"] or price
                direction = 1 if qty > 0 else -1
                move = direction * (mark / avg - 1) if avg > 0 else 0
                age = now - meta.get("opened_at", now)
                if abs(move) > 0.30 and age < 3600:
                    log(f"{symbol} implausible fresh PnL {move:+.1%}; hold")
                    continue
                # trailing stop once half was taken
                trail = meta.get("trail_stop")
                if move <= -STOP_PCT or (trail and direction * (mark - trail) <= 0):
                    log(f"{symbol} stop move={move:+.3%}")
                    self.flatten({symbol: pos}, "stop")
                    positions = self.positions() or {}
                    continue
                if move >= TAKE_PCT and not meta.get("took_half"):
                    log(f"{symbol} take half move={move:+.3%}")
                    side = "sell" if qty > 0 else "buy"
                    if self.place(symbol, side, abs(qty) / 2):
                        meta["took_half"] = True
                        meta["trail_stop"] = avg * (1 + direction * 0.004)
                        st["positions_meta"][symbol] = meta
                        positions = self.positions() or positions
                    continue
                if sig != 0 and sig != direction and age >= MIN_HOLD_SEC:
                    log(f"{symbol} signal flip {direction}->{sig}")
                    self.flatten({symbol: pos}, "flip")
                    positions = self.positions() or {}
                    pos = None
                elif sig == 0 and age >= MIN_HOLD_SEC and move < 0:
                    log(f"{symbol} signal faded while red; flatten")
                    self.flatten({symbol: pos}, "faded")
                    positions = self.positions() or {}
                    pos = None
                else:
                    continue

            if pos or no_new:
                continue
            want = sig
            if want == 0 and fill_upkeep:
                want = 1  # small long purely to reach the fill floor
                per_frac_use = 0.03
            else:
                per_frac_use = per_frac
            if want == 0:
                continue
            notional = min(equity * per_frac_use,
                           max(0.0, equity * cap_frac - gross))
            if notional < equity * 0.02:
                continue
            qty = notional / price
            side = "buy" if want > 0 else "sell"
            log(f"{symbol} open {side} notional={notional:.2f} px={price}")
            if self.place(symbol, side, qty):
                st["positions_meta"][symbol] = {
                    "opened_at": now, "direction": want,
                    "entry_ref": price, "took_half": False}
                gross += notional
                positions = self.positions() or positions
        self.save_state()
        self.heartbeat(equity, len(positions), "ok")

    def run(self):
        self.acquire_lock()
        log(f"bot start dry={self.dry} deadline={self.deadline}")
        while True:
            try:
                self.tick()
            except Exception as e:  # never die on one bad tick
                log(f"tick error {type(e).__name__}: {e}")
            if time.time() >= self.deadline:
                log("deadline reached; exiting")
                return
            time.sleep(self.tick_sec)


if __name__ == "__main__":
    if os.environ.get("ONE_TICK") == "1":
        bot = Bot()
        bot.acquire_lock()
        bot.tick()
    else:
        Bot().run()
