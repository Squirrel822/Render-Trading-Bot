import netrc 
import notify
from datetime import datetime, timedelta, timezone
import os, sys, time, hmac, threading, logging, traceback
from flask import Flask, request, jsonify
from alpaca.common.exceptions import APIError
from alpaca.trading.client import TradingClient
from alpaca.trading.requests import (MarketOrderRequest, TakeProfitRequest, StopLossRequest, GetOrdersRequest)
from alpaca.trading.enums import OrderSide, TimeInForce, OrderClass, QueryOrderStatus
import dashboard
import ai_score
import journal
import sim


logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("bot")
import requests
_orig_request = requests.Session.request
def _request_with_timeout(self, *a, **kw):
    kw.setdefault("timeout", 20)
    return _orig_request(self, *a, **kw)
requests.Session.request = _request_with_timeout
app = Flask(__name__)

API_KEY          = os.environ.get("ALPACA_API_KEY")
SECRET_KEY       = os.environ.get("ALPACA_SECRET_KEY")
PASSPHRASE       = os.environ.get("WEBHOOK_PASSPHRASE", "")
RISK_PCT         = float(os.environ.get("RISK_PCT", "0.5")) / 100            # % of equity risked per trade
MAX_POS_PCT      = float(os.environ.get("MAX_POSITION_PCT", "10")) / 100     # max % of equity in one position
MAX_EXPOSURE_PCT = float(os.environ.get("MAX_EXPOSURE_PCT", "50")) / 100     # max % of equity in ALL positions combined
SIZE_MULT = {"weak_long": 0.5, "weak_short": 0.5}  # everything else = 1.0

client = TradingClient(API_KEY, SECRET_KEY, paper=True)
dashboard.init(app, client)
journal.init(client)
sim.init()
job_lock = threading.Lock()   # one job at a time
seen = {}  # dedup: key -> timestamp

CRYPTO = {"BTCUSD", "ETHUSD", "SOLUSD", "LTCUSD"}   # add what you trade


def norm(raw):
    """TradingView ticker -> (order symbol, position symbol, is_crypto). BTCUSD -> BTC/USD, BTCUSD, True."""
    is_crypto = raw in CRYPTO or "/" in raw
    symbol = raw if "/" in raw or not is_crypto else raw[:-3] + "/" + raw[-3:]
    return symbol, symbol.replace("/", ""), is_crypto


def get_position(symbol):
    try:
        return client.get_open_position(symbol)
    except APIError:
        return None


def open_orders(symbol):
    return client.get_orders(GetOrdersRequest(status=QueryOrderStatus.OPEN, symbols=[symbol]))


def gross_exposure():
    """Total market value of ALL open positions (longs and shorts both count as exposure)."""
    return sum(abs(float(p.market_value)) for p in client.get_all_positions())


def flatten(pos_sym, order_sym=None, wait=25):
    """Exit a position cleanly: cancel its open orders (bracket legs hold the shares), close it,
    and WAIT until it is really gone. Returns True only when the position is flat."""
    order_sym = order_sym or pos_sym
    # 1. cancel open orders and wait until none are left
    try:
        for o in open_orders(order_sym):
            try:
                client.cancel_order_by_id(o.id)
            except APIError as e:
                log.warning("%s: could not cancel order %s (%s)", order_sym, o.id, e)
    except APIError as e:
        log.warning("%s: could not list open orders (%s)", order_sym, e)
    t0 = time.time()
    while time.time() - t0 < 10:
        if not open_orders(order_sym):
            break
        time.sleep(0.5)
    # 2. close the position (one retry), 3. wait until it is gone
    for attempt in (1, 2):
        if not get_position(pos_sym):
            break
        try:
            client.close_position(pos_sym)
        except APIError as e:
            log.warning("%s: close attempt %s failed (%s)", pos_sym, attempt, e)
            time.sleep(1)
            continue
        t0 = time.time()
        while time.time() - t0 < wait and get_position(pos_sym):
            time.sleep(0.5)
        if not get_position(pos_sym):
            break
    flat = not get_position(pos_sym)
    if flat:
        log.info("Flattened %s", pos_sym)
    else:
        log.error("%s: STILL OPEN after trying to close it. Check Alpaca manually.", pos_sym)
    return flat


def handle_close(d):
    symbol, pos_sym, _ = norm(d["ticker"])
    pos = get_position(pos_sym)
    if not pos:
        log.info("close %s: no position", symbol)
        return
    held_long = float(pos.qty) > 0
    if held_long != (d["action"] == "close_long"):
        log.info("close %s: position is on the other side, ignoring", symbol)
        return
    flatten(pos_sym, symbol)

# ---------------- end-of-day exit ----------------
EOD_MIN    = float(os.environ.get("EOD_MINUTES_BEFORE_CLOSE", "1"))   # 1 = 3:59 PM ET / 2:59 PM Central on a normal day
EOD_CRYPTO = os.environ.get("EOD_CLOSE_CRYPTO", "false").lower() == "true"


def eod_time(clock):
    """When today's end-of-day exit happens. Uses Alpaca's real close, so half days are handled."""
    return clock.next_close - timedelta(minutes=EOD_MIN)


def eod_loop():
    done_day, tries = None, 0
    while True:
        time.sleep(15)
        try:
            clock = client.get_clock()
            if not clock.is_open:
                continue
            day = clock.next_close.date()
            if day != done_day and tries and clock.timestamp < eod_time(clock):
                tries = 0                                   # new day, reset the retry count
            if day == done_day or clock.timestamp < eod_time(clock):
                continue
            with job_lock:                                  # waits for any running entry to finish first
                todo = [p for p in client.get_all_positions()
                        if EOD_CRYPTO or str(getattr(p.asset_class, "value", p.asset_class)) != "crypto"]
                if todo:
                    log.warning("End of day: closing %d position(s): %s",
                                len(todo), ", ".join(p.symbol for p in todo))
                left = [p.symbol for p in todo if not flatten(p.symbol, norm(p.symbol)[0])]
            tries += 1
            if left and tries < 3:
                continue                                    # try the stuck ones again in 15 s
            done_day = day
            if todo:
                notify.notify(f"End of day: closed {len(todo) - len(left)} of {len(todo)} position(s)",
                              problem=bool(left))
        except Exception as e:
            log.warning("End-of-day check failed (%s), retrying", e)


threading.Thread(target=eod_loop, daemon=True, name="eod").start()


def handle_entry(d):
    log.info("handle_entry v3 running for %s", d.get("ticker"))
    symbol, pos_sym, is_crypto = norm(d["ticker"])
    d["_sym"], d["_crypto"] = symbol, is_crypto
    is_long = d["action"] == "buy"
    side = "long" if is_long else "short"

    # crypto cannot be shorted: a short signal only closes an open long
    if is_crypto and not is_long:
        pos = get_position(pos_sym)
        if pos and float(pos.qty) > 0:
            log.info("%s: short signal on crypto, closing the long (crypto shorts not supported)", symbol)
            flatten(pos_sym, symbol)
        else:
            log.info("%s: crypto shorts not supported and no long to close, skipped", symbol)
        return

    # ---- price / stop / target checks ----
    try:
        price = float(d["price"])
        sl = float(d["sl"])
        tp = float(d["tp"]) if d.get("tp") is not None else None
    except (KeyError, TypeError, ValueError):
        log.warning("%s: missing or invalid price/sl, skipped", symbol); return
    if is_long and not (sl < price and (tp is None or tp > price)):
        log.warning("%s: bad levels for a long (price %s sl %s tp %s), skipped", symbol, price, sl, tp); return
    if not is_long and not (sl > price and (tp is None or tp < price)):
        log.warning("%s: bad levels for a short (price %s sl %s tp %s), skipped", symbol, price, sl, tp); return

    if not is_crypto and not client.get_clock().is_open:
        log.info("%s: market closed, skipped", symbol); return

    asset = client.get_asset(symbol)
    if not asset.tradable or (not is_long and not (asset.shortable and asset.easy_to_borrow)):
        log.info("%s: not tradable/shortable, skipped", symbol); return

    # ---- existing position: repeat = ignore, opposite = clean flip ----
    pos = get_position(pos_sym)
    if pos:
        if (float(pos.qty) > 0) == is_long:
            log.info("%s: already %s, repeat %s signal ignored (no adds)", symbol, side, d.get("signal"))
            return
        log.info("%s: opposite signal, exiting the %s first", symbol, "short" if is_long else "long")
        if not flatten(pos_sym, symbol):
            log.error("%s: old position could not be closed, the new %s was NOT placed", symbol, side)
            return
    else:
        want = OrderSide.BUY if is_long else OrderSide.SELL
        if any(o.side == want for o in open_orders(symbol)):
            log.info("%s: a %s entry order is already pending, repeat signal ignored", symbol, side)
            return

    # ---- sizing ----
    acct = client.get_account()
    equity = float(acct.equity)
    mult = SIZE_MULT.get(str(d.get("signal", "")).lower(), 1.0)

    if d.get("qty"):   # manual override for testing, e.g. "qty":1
        qty = float(d["qty"]) if is_crypto else int(float(d["qty"]))
        ai_score.record(d, mode="skipped", mult=1.0, applied=False,
                        reason="Manual qty in the alert message, so the AI step was not used")
    else:
        raw_qty = min(equity * RISK_PCT * mult / abs(price - sl), equity * MAX_POS_PCT / price)
        ai_mult = ai_score.review(d)
        sim.add(d, symbol, is_crypto, price, sl, tp, raw_qty, equity)
        if ai_mult <= 0:
            ai_score.note(d, qty=0, result="skipped: AI score below minimum")
            log.info("%s: AI score below minimum, skipped", symbol); return
        qty = round(raw_qty * ai_mult, 6) if is_crypto else int(raw_qty * ai_mult)
      
    # ---- total exposure cap (all positions combined) ----
    used = gross_exposure()
    room = equity * MAX_EXPOSURE_PCT - used
    max_qty = room / price
    max_qty = round(max_qty, 6) if is_crypto else int(max_qty)
    if max_qty <= 0:
        ai_score.note(d, qty=0, result="skipped: exposure limit")
        log.info("%s: exposure %.0f%% of equity, limit %.0f%% reached, skipped",
                 symbol, used / equity * 100, MAX_EXPOSURE_PCT * 100); return
    if qty > max_qty:
        log.info("%s: size cut from %s to %s to stay under the %.0f%% exposure limit",
                 symbol, qty, max_qty, MAX_EXPOSURE_PCT * 100)
        qty = max_qty

    ai_score.note(d, qty=qty)
    if qty <= 0 or qty * price > float(acct.buying_power):
        ai_score.note(d, result="skipped: size not feasible")
        log.info("%s: size %s not feasible, skipped", symbol, qty); return

    # ---- order ----
    kwargs = dict(symbol=symbol, qty=qty,
                  side=OrderSide.BUY if is_long else OrderSide.SELL,
                  time_in_force=TimeInForce.GTC)
    if not is_crypto:
        kwargs["stop_loss"] = StopLossRequest(stop_price=sl)
        if tp is not None:
            kwargs.update(order_class=OrderClass.BRACKET, take_profit=TakeProfitRequest(limit_price=tp))
        else:
            kwargs.update(order_class=OrderClass.OTO)
    order = client.submit_order(MarketOrderRequest(**kwargs))
    journal.opened(d, order, symbol, qty, price, sl)
    ai_score.note(d, result="order submitted")
    log.info("ORDER SUBMITTED %s %s qty=%s id=%s status=%s",
             symbol, d["action"], qty, order.id, order.status)

    # wait briefly for the fill so the next job sees the real exposure
    t0 = time.time()
    while time.time() - t0 < 10 and not get_position(pos_sym):
        time.sleep(0.5)
    log.info("%s: %s", symbol, "filled" if get_position(pos_sym) else "not filled yet, still pending")


def process(d):
    log.info("processing %s", d)
    if d["action"] in ("buy", "sell"):
        handle_entry(d)
    elif d["action"] in ("close_long", "close_short"):
        handle_close(d)
    else:
        log.warning("unknown action %s", d["action"])


def run_job(d):
    if job_lock.locked():
        log.warning("another job is still running, %s is waiting for it", d.get("ticker"))
    with job_lock:
        me = threading.get_ident()

        def watchdog():
            fr = sys._current_frames().get(me)
            if fr:
                log.error("job still running after 45s, stuck here:\n%s", "".join(traceback.format_stack(fr)[-6:]))
        w = threading.Timer(45, watchdog)
        w.daemon = True
        w.start()
        try:
            process(d)
        except Exception as e:
            ai_score.note(d, result="failed: " + type(e).__name__)
            log.error("job failed: %s | %s: %s", d, type(e).__name__, e, exc_info=True)
        finally:
            w.cancel()
          
def submit_job(d):
    """Run the job in its own thread (no shared queue, nothing created at import time)."""
    threading.Thread(target=run_job, args=(d,), daemon=True, name="bot-job").start()


@app.route("/webhook", methods=["POST"])
def webhook():
    d = request.get_json(force=True, silent=True) or {}
    if not PASSPHRASE or not hmac.compare_digest(str(d.get("passphrase", "")).encode(), PASSPHRASE.encode()):
        return jsonify(status="error", message="forbidden"), 403
    if not dashboard.state["enabled"]:
        return jsonify(status="disabled"), 200
    try:
        d["ticker"] = str(d["ticker"]).upper().strip()
        d["action"] = str(d["action"]).lower().strip()
    except KeyError:
        return jsonify(status="error", message="missing ticker/action"), 400
    d.pop("passphrase", None)  # never log the secret

    key = f'{d["ticker"]}|{d["action"]}|{d.get("bar_time")}'
    now = time.time()
    for k in [k for k, t in seen.items() if now - t > 600]:
        del seen[k]
    if key in seen:
        return jsonify(status="duplicate"), 200
    seen[key] = now

    log.info("queued %s", d)
    submit_job(d)
    return jsonify(status="queued"), 200
