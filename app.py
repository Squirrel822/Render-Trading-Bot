import os
from flask import Flask, request, jsonify
from alpaca.trading.client import TradingClient
from alpaca.trading.requests import MarketOrderRequest
from alpaca.trading.enums import OrderSide, TimeInForce

app = Flask(__name__)

# Keys are loaded safely from Render's Environment Variables
API_KEY = os.environ.get("ALPACA_API_KEY")
SECRET_KEY = os.environ.get("ALPACA_SECRET_KEY")

client = TradingClient(API_KEY, SECRET_KEY, paper=True)

# Health-check route so we can keep the free server awake 24/7
@app.route("/", methods=["GET"])
def home():
    return "Alpaca Webhook Bot is awake!", 200

@app.route("/webhook", methods=["POST"])
def webhook():
    data = request.get_json()
    print("Alert received:", data, flush=True)
    
    if not data or "ticker" not in data or "action" not in data:
        return jsonify({"status": "error", "message": "Invalid JSON"}), 400

    side = OrderSide.BUY if data["action"].lower() == "buy" else OrderSide.SELL
    qty = float(data.get("qty", 1))
    
    symbol = data["ticker"].upper()
    # Convert TradingView's "BTCUSD" into Alpaca's "BTC/USD" automatically
    if symbol.endswith("USD") and len(symbol) > 4 and "/" not in symbol:
        symbol = symbol[:-3] + "/USD"

    tif = TimeInForce.GTC if "/" in symbol else TimeInForce.DAY

    order = MarketOrderRequest(
        symbol=symbol,
        qty=qty,
        side=side,
        time_in_force=TimeInForce.IOC
    )


    
    try:
        submitted_order = client.submit_order(order_data=order)
        return jsonify({"status": "success", "order_id": str(submitted_order.id)}), 200
    except Exception as e:
        print("Order error:", str(e), flush=True)
        return jsonify({"status": "error", "message": str(e)}), 400

if __name__ == "__main__":
    app.run(host="0.0.0.0", port=int(os.environ.get("PORT", 5000)))
