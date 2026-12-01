import os, time, hmac, queue, threading, logging
from flask import Flask, request, jsonify
from alpaca.common.exceptions import APIError
from alpaca.trading.client import TradingClient
from alpaca.trading.requests import (MarketOrderRequest, TakeProfitRequest,
                                     StopLossRequest, GetOrdersRequest)
from alpaca.trading.enums import OrderSide, TimeInForce, OrderClass, QueryOrderStatus
import dashboard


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
jobs = queue.Queue()
seen = {}  # dedup: key -> timestamp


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
    symbol, is_long = d["ticker"], d["action"] == "buy"
    price = float(d["price"])
    if d.get("sl") is None:
        log.warning("%s: no stop in payload, skipped", symbol); return
    sl = round(float(d["sl"]), 2)
    tp = round(float(d["tp"]), 2) if d.get("tp") is not None else None

    # stop/target must be on the correct side of price
    if (is_long and sl >= price) or (not is_long and sl <= price):
        log.warning("%s: stop %.2f on wrong side of price %.2f", symbol, sl, price); return
    if tp is not None and ((is_long and tp <= price) or (not is_long and tp >= price)):
        tp = None

    if not client.get_clock().is_open:
        log.info("%s: market closed, skipped", symbol); return

    asset = client.get_asset(symbol)
    if not asset.tradable or (not is_long and not (asset.shortable and asset.easy_to_borrow)):
        log.info("%s: not tradable/shortable, skipped", symbol); return

    pos = get_position(symbol)
    if pos:
        if (float(pos.qty) > 0) == is_long:
            log.info("%s: already in this direction, skipped", symbol); return
        flatten(symbol)  # opposite signal: reverse

    if len(client.get_all_positions()) >= MAX_POSITIONS:
        log.info("%s: max positions reached, skipped", symbol); return

    acct = client.get_account()
    equity = float(acct.equity)
    mult = SIZE_MULT.get(d.get("signal"), 1.0)
    qty = int(min(equity * RISK_PCT * mult / abs(price - sl),   # risk-based size
                  equity * MAX_POS_PCT / price))                # concentration cap
    if qty < 1 or qty * price > float(acct.buying_power):
        log.info("%s: size %s not feasible, skipped", symbol, qty); return

    kwargs = dict(symbol=symbol, qty=qty,
                  side=OrderSide.BUY if is_long else OrderSide.SELL,
                  time_in_force=TimeInForce.GTC,
                  stop_loss=StopLossRequest(stop_price=sl))
    if tp is not None:
        kwargs.update(order_class=OrderClass.BRACKET, take_profit=TakeProfitRequest(limit_price=tp))
    else:
        kwargs.update(order_class=OrderClass.OTO)
    order = client.submit_order(MarketOrderRequest(**kwargs))
    log.info("ORDER %s %s x%d sl=%s tp=%s id=%s", d["action"], symbol, qty, sl, tp, order.id)


def process(d):
    if d["action"] in ("buy", "sell"):
        handle_entry(d)
    elif d["action"] in ("close_long", "close_short"):
        handle_close(d)
    else:
        log.warning("unknown action %s", d["action"])


def worker():
    while True:
        d = jobs.get()
        try:
            process(d)
        except Exception:
            log.exception("job failed: %s", d)
        finally:
            jobs.task_done()


threading.Thread(target=worker, daemon=True).start()


@app.route("/", methods=["GET"])
def home():
    return "Alpaca Webhook Bot is awake!", 200


@app.route("/webhook", methods=["POST"])
def webhook():
    d = request.get_json(force=True, silent=True) or {}
    if not PASSPHRASE or not hmac.compare_digest(str(d.get("passphrase", "")), PASSPHRASE):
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
    jobs.put(d)
    return jsonify(status="queued"), 200
