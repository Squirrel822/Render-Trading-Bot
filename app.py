import os, time, hmac, queue, threading, logging
from flask import Flask, request, jsonify
from alpaca.common.exceptions import APIError
from alpaca.trading.client import TradingClient
from alpaca.trading.requests import (MarketOrderRequest, TakeProfitRequest,
                                     StopLossRequest, GetOrdersRequest)
from alpaca.trading.enums import OrderSide, TimeInForce, OrderClass, QueryOrderStatus
import dashboard
import ai_score


logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("bot")
app = Flask(__name__)

API_KEY         = os.environ.get("ALPACA_API_KEY")
SECRET_KEY      = os.environ.get("ALPACA_SECRET_KEY")
PASSPHRASE      = os.environ.get("WEBHOOK_PASSPHRASE", "")
TRADING_ENABLED = os.environ.get("TRADING_ENABLED", "true").lower() == "true"  # kill switch
RISK_PCT        = float(os.environ.get("RISK_PCT", "0.5")) / 100        # % of equity risked per trade
MAX_POS_PCT     = float(os.environ.get("MAX_POSITION_PCT", "10")) / 100 # max % of equity in one position
MAX_POSITIONS   = int(os.environ.get("MAX_POSITIONS", "10"))
SIZE_MULT = {"weak_long": 0.5, "weak_short": 0.5}  # everything else = 1.0

client = TradingClient(API_KEY, SECRET_KEY, paper=True)
dashboard.init(app, client)
job_lock = threading.Lock()   # one job at a time
seen = {}  # dedup: key -> timestamp

CRYPTO = {"BTCUSD", "ETHUSD", "SOLUSD", "LTCUSD"}   # add what you trade


def get_position(symbol):
    try:
        return client.get_open_position(symbol)
    except APIError:
        return None


def flatten(symbol):
    """Cancel open orders (bracket legs) for the symbol, then close the position."""
    for o in client.get_orders(GetOrdersRequest(status=QueryOrderStatus.OPEN, symbols=[symbol])):
        client.cancel_order_by_id(o.id)
    time.sleep(1)
    if get_position(symbol):
        client.close_position(symbol)
    log.info("Flattened %s", symbol)


def handle_close(d):
    symbol = d["ticker"]
    pos = get_position(symbol)
    if not pos:
        log.info("close %s: no position", symbol)
        return
    held_long = float(pos.qty) > 0
    if held_long != (d["action"] == "close_long"):
        log.info("close %s: position is on the other side, ignoring", symbol)
        return
    flatten(symbol)


def handle_entry(d):
    log.info("handle_entry v2 running for %s", d.get("ticker"))
    raw = d["ticker"]
    is_crypto = raw in CRYPTO or "/" in raw
    symbol = raw if "/" in raw or not is_crypto else raw[:-3] + "/" + raw[-3:]
    pos_sym = symbol.replace("/", "")
    is_long = d["action"] == "buy"
    if is_crypto and not is_long:
        log.info("%s: crypto shorts not supported, skipped", symbol); return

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

    # ---- existing position handling ----
    pos = get_position(pos_sym)
    if pos:
        held_long = float(pos.qty) > 0
        if held_long == is_long:
            log.info("%s: already in a position on this side, skipped", symbol); return
        log.info("%s: opposite position open, flattening first", symbol)
        flatten(pos_sym)
    elif len(client.get_all_positions()) >= MAX_POSITIONS:
        log.info("%s: MAX_POSITIONS (%s) reached, skipped", symbol, MAX_POSITIONS); return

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
        qty = round(raw_qty * ai_mult, 6) if is_crypto else int(raw_qty * ai_mult)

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
    ai_score.note(d, result="order submitted")
    log.info("ORDER SUBMITTED %s %s qty=%s id=%s status=%s",
             symbol, d["action"], qty, order.id, order.status)


def process(d):
    log.info("processing %s", d)
    if d["action"] in ("buy", "sell"):
        handle_entry(d)
    elif d["action"] in ("close_long", "close_short"):
        handle_close(d)
    else:
        log.warning("unknown action %s", d["action"])


def run_job(d):
    with job_lock:
        try:
            process(d)
        except Exception as e:
            ai_score.note(d, result="failed: " + type(e).__name__)
            log.error("job failed: %s | %s: %s", d, type(e).__name__, e, exc_info=True)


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
