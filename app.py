import os
import time
from flask import Flask, request, jsonify
from alpaca.trading.client import TradingClient
from alpaca.trading.requests import MarketOrderRequest, TakeProfitRequest, StopLossRequest
from alpaca.trading.enums import OrderSide, TimeInForce, OrderClass

app = Flask(__name__)

API_KEY = os.environ.get("ALPACA_API_KEY")
SECRET_KEY = os.environ.get("ALPACA_SECRET_KEY")
WEBHOOK_PASSPHRASE = os.environ.get("WEBHOOK_PASSPHRASE")

client = TradingClient(API_KEY, SECRET_KEY, paper=True)

@app.route("/", methods=["GET"])
def home():
    return "Alpaca Webhook Bot is awake!", 200

def flatten_symbol(symbol):
    """Cancels open TP/SL orders and closes any existing position for the symbol."""
    try:
        # Cancel any open bracket legs attached to this symbol
        open_orders = client.get_orders()
        for o in open_orders:
            if o.symbol == symbol:
                client.cancel_order_by_id(o.id)
        
        # Close existing long or short position if one exists
        client.close_position(symbol)
        print(f"Flattened existing position for {symbol}", flush=True)
        time.sleep(1)  # Brief pause so Alpaca settles the close before opening opposite side
    except Exception:
        # No open position existed—safe to continue
        pass

@app.route("/webhook", methods=["POST"])
def webhook():
    data = request.get_json()
    print("Alert received:", data, flush=True)
    
    if not data or data.get("passphrase") != WEBHOOK_PASSPHRASE:
        return jsonify({"status": "error", "message": "Invalid passphrase"}), 403

    symbol = data["ticker"].upper().strip()
    action = data["action"].lower().strip()  # "buy", "sell", or "close"
    qty = float(data.get("qty", 1))
    tp_price = data.get("tp")
    sl_price = data.get("sl")

    # 1. If action is "close", just exit the trade and cancel TP/SL
    if action == "close":
        flatten_symbol(symbol)
        return jsonify({"status": "closed", "symbol": symbol}), 200

    # 2. Check current position so we can cleanly flip Long <-> Short if needed
    current_qty = 0.0
    try:
        pos = client.get_open_position(symbol)
        current_qty = float(pos.qty)  # Positive = Long, Negative = Short
    except Exception:
        current_qty = 0.0

    # If we are Short and get a BUY (or Long and get a SELL), flatten first
    if (action == "buy" and current_qty < 0) or (action == "sell" and current_qty > 0):
        flatten_symbol(symbol)

    side = OrderSide.BUY if action == "buy" else OrderSide.SELL
    tif = TimeInForce.GTC if "/" in symbol else TimeInForce.DAY

    # 3. Build Bracket Order if TP & SL are provided (Stocks/ETFs)
    if tp_price and sl_price and "/" not in symbol:
        order = MarketOrderRequest(
            symbol=symbol,
            qty=qty,
            side=side,
            time_in_force=tif,
            order_class=OrderClass.BRACKET,
            take_profit=TakeProfitRequest(limit_price=round(float(tp_price), 2)),
            stop_loss=StopLossRequest(stop_price=round(float(sl_price), 2))
        )
    else:
        # Standard market order if no TP/SL is sent
        order = MarketOrderRequest(
            symbol=symbol,
            qty=qty,
            side=side,
            time_in_force=tif
        )

    try:
        submitted_order = client.submit_order(order_data=order)
        print(f"Order submitted: {action.upper()} {qty} {symbol} | TP: {tp_price} | SL: {sl_price}", flush=True)
        return jsonify({"status": "success", "order_id": str(submitted_order.id)}), 200
    except Exception as e:
        print("Order error:", str(e), flush=True)
        return jsonify({"status": "error", "message": str(e)}), 400

if __name__ == "__main__":
    app.run(host="0.0.0.0", port=int(os.environ.get("PORT", 5000)))
