"""Simulation of all four risk levels, plus tracking of the trades each level skipped.

The real bot only trades the level you selected on the dashboard. But for every entry signal that gets
an AI score, this module also records what EACH of the four levels would have done: take it or skip it,
and with how many shares. It then watches the price history (1-minute bars) to see whether the stop or
the target was hit first. That result is the same for every level, so each level's profit is simply that
result times its own position size, and a skipped signal shows whether skipping was smart.

Shortcuts, so you can judge how far to trust it:
  * It assumes the fill is at the alert price, and ignores the exposure cap and buying power.
  * If the stop and the target are both touched inside one minute, the stop counts (the cautious guess).
  * Stocks only count regular-hours bars. A signal not resolved after SIM_MAX_HOURS is closed at the last price.
  * Alerts that carry a "qty" skip the AI, so they have no score and are not simulated.

Everything is saved to the "Signals" tab of your Google Sheet, so it survives restarts.
"""
import os, time, logging, threading
from datetime import datetime, timedelta, timezone
import requests
from alpaca.data.historical import StockHistoricalDataClient, CryptoHistoricalDataClient
from alpaca.data.requests import StockBarsRequest, CryptoBarsRequest
from alpaca.data.timeframe import TimeFrame
from alpaca.data.enums import DataFeed
import ai_score

log = logging.getLogger("bot")

SHEET_URL    = os.environ.get("SHEET_URL", "").strip()
SHEET_SECRET = os.environ.get("SHEET_SECRET", "").strip()
TAB          = "Signals"
POLL         = float(os.environ.get("SIM_POLL_SECONDS", "300"))
MAX_HOURS    = float(os.environ.get("SIM_MAX_HOURS", "168"))      # how long to wait for a stop or target

KEYS = [L["key"] for L in ai_score.LEVELS]
COLS = (["id", "opened_utc", "symbol", "crypto", "side", "signal", "price", "sl", "tp", "score", "reason",
         "status", "outcome", "exit", "r", "closed_utc"]
        + [f"q_{k}" for k in KEYS] + [f"t_{k}" for k in KEYS])
TEXT = ["opened_utc", "closed_utc", "reason"]        # kept as plain text in the Sheet
FMT = "%Y-%m-%d %H:%M:%S"

_stock  = StockHistoricalDataClient(os.environ.get("ALPACA_API_KEY"), os.environ.get("ALPACA_SECRET_KEY"))
_crypto = CryptoHistoricalDataClient(os.environ.get("ALPACA_API_KEY"), os.environ.get("ALPACA_SECRET_KEY"))

try:
    from zoneinfo import ZoneInfo
    _NY = ZoneInfo("America/New_York")
except Exception:
    _NY = None

_lock = threading.Lock()
signals = {}          # id -> signal dict (keys starting with _ are private and never saved)
_warned = set()
_started = False


def _now():
    return datetime.now(timezone.utc).strftime(FMT)


def _parse(s):
    """Accepts '2026-12-08 00:51:13' and the ISO form Google Sheets sometimes returns."""
    s = str(s).strip().replace("T", " ").replace("Z", "").split(".")[0]
    return datetime.strptime(s, FMT).replace(tzinfo=timezone.utc)


def _num(v):
    try:
        return None if v in ("", None) else float(v)
    except (TypeError, ValueError):
        return None


def _cursor_after(dt):
    return dt.replace(second=0, microsecond=0) + timedelta(minutes=1)


# ---------------- Google Sheet ----------------
def _push(s):
    if not SHEET_URL:
        return
    row = {c: s.get(c) for c in COLS}

    def go():
        err = ""
        for _ in (1, 2):
            try:
                r = requests.post(SHEET_URL, json={"secret": SHEET_SECRET, "tab": TAB, "head": COLS,
                                                   "text": TEXT, "row": row}, timeout=30)
                if r.ok and r.json().get("ok"):
                    return
                err = r.text[:150]
            except Exception as e:
                err = str(e)
            time.sleep(3)
        log.warning("sim: could not save to the sheet (%s)", err)
    threading.Thread(target=go, daemon=True).start()


def _load():
    if not SHEET_URL:
        return
    try:
        rows = requests.get(SHEET_URL, params={"secret": SHEET_SECRET, "tab": TAB}, timeout=30).json()["rows"]
    except Exception as e:
        log.warning("sim: could not load from the sheet (%s)", e)
        return
    n = 0
    with _lock:
        for x in rows:
            try:
                if not x.get("id") or str(x["id"]) in signals:
                    continue
                s = {c: x.get(c, "") for c in COLS}
                s["id"] = str(s["id"])
                for k in ("opened_utc", "closed_utc"):
                    s[k] = _parse(s[k]).strftime(FMT) if s[k] else ""
                for k in ("price", "sl", "tp", "score", "exit", "r"):
                    s[k] = _num(s[k])
                s["crypto"] = int(_num(s["crypto"]) or 0)
                for k in KEYS:
                    s[f"q_{k}"] = _num(s[f"q_{k}"]) or 0
                    s[f"t_{k}"] = int(_num(s[f"t_{k}"]) or 0)
                s["_cursor"] = _cursor_after(_parse(s["opened_utc"]))
                signals[s["id"]] = s
                n += 1
            except Exception as e:
                log.info("sim: skipped one unreadable sheet row (%s)", e)
    log.info("sim: loaded %d signals from the sheet", n)


# ---------------- recording ----------------
def add(d, symbol, is_crypto, price, sl, tp, raw_qty, equity):
    """Call once per entry signal, right after ai_score.review(d). Never raises.
    raw_qty is the rule-based share count BEFORE any AI scaling."""
    try:
        if MODE == "off":
            return
        rec = ai_score.get(d)
        score = rec.get("score")
        if score is None:
            return                              # AI off or failed: nothing fair to compare
        now = datetime.now(timezone.utc)
        s = dict(id=f"{symbol}-{int(time.time() * 1000)}", opened_utc=now.strftime(FMT), symbol=symbol,
                 crypto=int(is_crypto), side="long" if d["action"] == "buy" else "short",
                 signal=d.get("signal", ""), price=price, sl=sl, tp=tp, score=round(float(score), 2),
                 reason=str(rec.get("reason", ""))[:150], status="pending", outcome="", exit=None, r=None,
                 closed_utc="", _cursor=_cursor_after(now))
        for L in ai_score.LEVELS:
            taken, qty = ai_score.level_decision(score, L, raw_qty, is_crypto)
            s[f"q_{L['key']}"], s[f"t_{L['key']}"] = qty, int(taken)
        with _lock:
            signals[s["id"]] = s
        _push(s)
        log.info("sim %s: score %.1f -> %s", symbol, score,
                 ", ".join(f"{L['name']} {'takes' if s['t_' + L['key']] else 'skips'}" for L in ai_score.LEVELS))
    except Exception as e:
        log.warning("sim: could not record the signal (%s)", e)


# ---------------- resolving outcomes ----------------
def _bars_1m(s, start, end):
    sym = s["symbol"]
    if s["crypto"]:
        return _crypto.get_crypto_bars(CryptoBarsRequest(symbol_or_symbols=sym, timeframe=TimeFrame.Minute,
                                                         start=start, end=end)).data.get(sym, [])
    return _stock.get_stock_bars(StockBarsRequest(symbol_or_symbols=sym, timeframe=TimeFrame.Minute,
                                                  start=start, end=end, feed=DataFeed.SIP)).data.get(sym, [])


def _in_session(ts):
    """Stock stops and targets only work in regular hours, so ignore pre/post-market bars."""
    if _NY is None:
        return True
    t = ts.astimezone(_NY)
    return t.weekday() < 5 and (9, 30) <= (t.hour, t.minute) < (16, 0)


def _hit(s, b):
    """('stop' | 'target', exit price) if this bar touched one of them, else None. Stop wins a tie."""
    long_ = s["side"] == "long"
    sl, tp = s["sl"], s["tp"]
    if long_:
        stop, tgt = b.low <= sl, (tp is not None and b.high >= tp)
    else:
        stop, tgt = b.high >= sl, (tp is not None and b.low <= tp)
    if stop:
        return "stop", (min(b.open, sl) if long_ else max(b.open, sl))      # a gap through the stop fills at the open
    if tgt:
        return "target", (max(b.open, tp) if long_ else min(b.open, tp))
    return None


def _finish(s, kind, px, when):
    risk = abs(s["price"] - s["sl"])
    move = (px - s["price"]) if s["side"] == "long" else (s["price"] - px)
    s.update(status="resolved", outcome=kind, exit=round(px, 4), r=round(move / risk, 2) if risk else None,
             closed_utc=when.astimezone(timezone.utc).strftime(FMT))
    log.info("sim %s %s: %s, %+.2fR", s["symbol"], s["side"], kind, s["r"] or 0)


def _step(s):
    """Look at the new bars for one pending signal."""
    now = datetime.now(timezone.utc)
    end = now if s["crypto"] else now - timedelta(minutes=16)       # free SIP data must be 15+ minutes old
    start = s["_cursor"]
    if start < end:
        for b in _bars_1m(s, start, end):
            if b.timestamp < start:
                continue
            if not s["crypto"] and not _in_session(b.timestamp):
                s["_cursor"] = b.timestamp + timedelta(minutes=1)
                continue
            hit = _hit(s, b)
            if hit:
                _finish(s, hit[0], hit[1], b.timestamp)
                return True
            s["_cursor"] = b.timestamp + timedelta(minutes=1)
            s["_last"] = float(b.close)
    if now - _parse(s["opened_utc"]) > timedelta(hours=MAX_HOURS):
        _finish(s, "timeout", s.get("_last", s["price"]), now)
        return True
    return False


def _loop():
    while True:
        time.sleep(POLL)
        try:
            with _lock:
                todo = [s for s in signals.values() if s["status"] == "pending"]
            for s in todo:
                try:
                    if _step(s):
                        _push(s)
                except Exception as e:
                    k = (s["id"], str(e)[:80])
                    if k not in _warned:                  # each distinct problem is logged once
                        _warned.add(k)
                        log.warning("sim: could not check %s (%s)", s["symbol"], e)
        except Exception:
            pass


def init():
    global _started
    if not _started:
        _started = True
        threading.Thread(target=_load, daemon=True, name="sim-load").start()
        threading.Thread(target=_loop, daemon=True, name="sim-poll").start()


# ---------------- reading (Excel report) ----------------
def snapshot():
    """A copy of every signal, oldest first."""
    with _lock:
        return [dict(s) for s in sorted(signals.values(), key=lambda s: s["opened_utc"])]


def reload():
    """Re-read the Signals tab and add anything missing from memory (already-loaded ids are skipped)."""
    _load()
