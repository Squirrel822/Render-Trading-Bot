"""AI pattern score.

Asks Google Gemini (free tier) how closely a signal's chart matches the consolidation rules,
on a 0.1 to 10 scale, and turns that into a position-size multiplier (score 7 -> 70% of normal size).
Only price shape is judged. No news, no account data is sent.

Every decision is also recorded in `decisions` so the dashboard can show what the AI decided.
"""
import os, json, time, logging
from collections import deque
from datetime import datetime, timedelta, timezone
import requests
from alpaca.data.historical import StockHistoricalDataClient
from alpaca.data.requests import StockBarsRequest
from alpaca.data.timeframe import TimeFrame, TimeFrameUnit
from alpaca.data.enums import DataFeed

log = logging.getLogger("bot")

def _clean(v):
    """Strip spaces, newlines and stray quotes that sneak in when pasting values into Render."""
    return v.strip().strip("\"'").strip()


GEMINI_KEY = _clean(os.environ.get("GEMINI_API_KEY", ""))
MODEL      = _clean(os.environ.get("AI_MODEL", "gemini-3.8-flash"))
if MODEL.startswith("models/"):
    MODEL = MODEL[len("models/"):]
MODE       = os.environ.get("AI_MODE", "live").lower()        # live = apply it, shadow = log only, off = disabled
MIN_SCORE  = float(os.environ.get("AI_MIN_SCORE", "0"))        # scores below this skip the trade (0 = never skip)
FALLBACK   = float(os.environ.get("AI_FALLBACK_MULT", "0.5"))  # size used if the AI call fails
BARS       = 90                                                # bars of history sent to the AI
TIMEOUT    = float(os.environ.get("AI_TIMEOUT", "30"))        # seconds to wait for Gemini
THINKING   = os.environ.get("AI_THINKING", "low").lower()     # Gemini thinking level: low = fast. Empty = model default

# ---- live tuning from the dashboard (in memory; the env values are the starting point) ----
tune = {"note": os.environ.get("AI_NOTE", "").strip()[:300],
        "min_score": MIN_SCORE,
        "size": float(os.environ.get("AI_SIZE_SCALE", "1"))}
_defaults = dict(tune)
PRESETS = {
    "normal":   _defaults,
    "cautious": dict(note="Volatility is high today. Be stricter with loose, wide or choppy consolidations.",
                     min_score=5.0, size=0.5),
    "elite":    dict(note="Only the very best setups deserve a high score. Be harsh.",
                     min_score=8.0, size=1.0),
}

def set_tune(preset=None, note=None, min_score=None, size=None):
    if preset in PRESETS:
        tune.update(PRESETS[preset])
        return
    if note is not None:
        tune["note"] = note.strip()[:300]
    if min_score is not None:
        tune["min_score"] = min(max(min_score, 0.0), 10.0)
    if size is not None:
        tune["size"] = min(max(size, 0.1), 1.0)    # capped at 1 so it can never exceed the position-size limit

_data = StockHistoricalDataClient(os.environ.get("ALPACA_API_KEY"), os.environ.get("ALPACA_SECRET_KEY"))

# ---- decision history (shown on the dashboard; lives in memory, resets on restart) ----
decisions = deque(maxlen=50)
_recs = {}


def _key(d):
    return f'{d.get("ticker")}|{d.get("action")}|{d.get("bar_time")}'


def record(d, **kw):
    """Add one AI decision to the history."""
    rec = dict(t=datetime.now(timezone.utc).strftime("%b %d %H:%M:%S"),
               sym=d.get("ticker", ""),
               side="LONG" if d.get("action") == "buy" else "SHORT",
               signal=d.get("signal", ""), mode=MODE,
               score=None, mult=None, applied=False, reason="", error="",
               qty=None, result="pending",
               cfg=f"min {tune['min_score']:g} · size x{tune['size']:g}" + (f" · note: {tune['note']}" if tune["note"] else ""))
    rec.update(kw)
    decisions.appendleft(rec)
    _recs[_key(d)] = rec
    if len(_recs) > 100:
        _recs.pop(next(iter(_recs)))
    return rec


def note(d, **kw):
    """Update an existing decision (share count, final result)."""
    rec = _recs.get(_key(d))
    if rec:
        rec.update(kw)
def get(d):
    """The decision record for this signal (empty dict if none)."""
    return _recs.get(_key(d)) or {}


def label():
    """Short name of the settings in force right now. The journal groups trades by this."""
    if MODE != "live" or not GEMINI_KEY:
        return "no AI sizing"
    return f"min {tune['min_score']:g} · size x{tune['size']:g}"

def info():
    """One-line description of the AI settings, for the dashboard."""
    return (f"Mode: {MODE} · Model: {MODEL} · Gemini key: {'set' if GEMINI_KEY else 'MISSING'}"
            f" · Min score: {MIN_SCORE:g} · Fallback size: x{FALLBACK:g}"
            f" · Thinking: {THINKING or 'default'} · Timeout: {TIMEOUT:g}s")


SYSTEM = """You grade chart setups for a rules-based trading system. Judge ONLY the price shape. Ignore news, fundamentals and your opinion of the company.
LONG pattern: a clear prior DOWNTREND (ideally steeper just before the box), then a tight sideways CONSOLIDATION (roughly flat top and bottom, several touches, price stays inside the range), then a bar breaking up out of it.
SHORT pattern: the mirror image. A clear prior UPTREND (ideally accelerating), a tight top consolidation, then a break down.
Score 0.1 to 10 for how closely the chart matches the pattern for the requested direction:
9-10 textbook. 6-8 recognizable with one weak element. 3-5 marginal (choppy, drifting, too wide, or weak trend). 0.1-2 does not resemble it (no prior trend, price trending straight through the box, or random chop).
Use the full range. Reply with JSON only: {"score": <number>, "reason": "<max 25 words>"}"""


def _tf(tf):
    """TradingView timeframe string -> (Alpaca TimeFrame, minutes per bar)."""
    t = str(tf).upper()
    if t.isdigit():
        m = int(t)
        if m < 60:
            return TimeFrame(m, TimeFrameUnit.Minute), m
        return TimeFrame(max(m // 60, 1), TimeFrameUnit.Hour), m
    if t in ("W", "1W"):
        return TimeFrame.Week, 1950
    return TimeFrame.Day, 390


def _bars(symbol, tf):
    """Daily/intraday bars for the AI. Tries the free IEX feed first; if that returns too few bars
    (thinly traded tickers), retries with the SIP feed using data at least 16 minutes old."""
    frame, mins = _tf(tf)
    days = int(BARS * mins / 390 * 1.5) + 4
    now = datetime.now(timezone.utc)
    start = now - timedelta(days=days)
    bars = []
    for feed, end in ((DataFeed.IEX, None), (DataFeed.SIP, now - timedelta(minutes=16))):
        try:
            kw = dict(symbol_or_symbols=symbol, timeframe=frame, feed=feed, start=start)
            if end is not None:
                kw["end"] = end
            bars = _data.get_stock_bars(StockBarsRequest(**kw)).data.get(symbol, [])
        except Exception as e:
            log.info("AI %s: %s bars request failed (%s)", symbol, feed.value, e)
            bars = []
        if len(bars) >= 20:
            break
    return bars[-BARS:]


def _prompt(d, bars):
    n = len(bars)
    rows = "\n".join(f"{i - n + 1} {b.open:.2f} {b.high:.2f} {b.low:.2f} {b.close:.2f}" for i, b in enumerate(bars))
    if d.get("cons_hi") is not None and d.get("cons_lo") is not None:
        box = (f"The indicator drew a consolidation box over the last {int(float(d.get('cons_len') or 0))} bars "
               f"before the signal: top {d['cons_hi']}, bottom {d['cons_lo']}.")
    else:
        box = "The indicator did NOT find a consolidation box."
    side = "LONG" if d["action"] == "buy" else "SHORT"
    note = (f"\nOperator note for this session (apply it where relevant, but still judge the price shape): "
            f"{tune['note']}") if tune["note"] else ""
    return (f"Direction: {side}. {box}{note}\nBars (index 0 = most recent; columns: index open high low close):\n{rows}")

def _ask(prompt):
    url = f"https://generativelanguage.googleapis.com/v1beta/models/{MODEL}:generateContent"
    body = {"systemInstruction": {"parts": [{"text": SYSTEM}]},
            "contents": [{"role": "user", "parts": [{"text": prompt}]}],
            "generationConfig": {"temperature": 0, "responseMimeType": "application/json"}}
    if THINKING:
        body["generationConfig"]["thinkingConfig"] = {"thinkingLevel": THINKING}
    for attempt in (1, 2):
        r = requests.post(url, headers={"x-goog-api-key": GEMINI_KEY}, json=body, timeout=TIMEOUT)
        if r.status_code == 429 and attempt == 1:  # free-tier rate limit: wait once and retry
            time.sleep(8)
            continue
        if r.status_code >= 400:   # show Gemini's own explanation instead of a bare status line
            raise RuntimeError(f"Gemini {r.status_code}: {r.text[:300]}")
        break
    parts = r.json()["candidates"][0]["content"]["parts"]
    text = "".join(p.get("text", "") for p in parts if not p.get("thought"))
    out = json.loads(text.replace("```json", "").replace("```", "").strip())
    return float(out["score"]), str(out.get("reason", ""))[:200]


def review(d):
    """Returns the size multiplier (0 to 1) to apply to the rule-based share count."""
    if MODE == "off" or not GEMINI_KEY:
        record(d, mult=1.0, applied=False,
               reason="AI is switched off (AI_MODE=off)" if MODE == "off" else "No GEMINI_API_KEY set on the server")
        return 1.0
    sym = d["ticker"]
    try:
        bars = _bars(sym, d.get("tf", "D"))
        if len(bars) < 20:
            raise ValueError(f"only {len(bars)} bars found for {sym} on timeframe {d.get('tf', 'D')}, need 20")
        score, why = _ask(_prompt(d, bars))
        score = min(max(score, 0.1), 10.0)
    except Exception as e:
        fb = FALLBACK if MODE == "live" else 1.0
        log.warning("AI %s: failed (%s), using x%.2f", sym, e, fb)
        record(d, mult=fb, applied=(MODE == "live"), error=str(e)[:160],
               reason="AI call failed, so the fallback size was used")
        return fb
    mult = 0.0 if score < tune["min_score"] else score / 10.0 * tune["size"]
    tag = "" if MODE == "live" else " (shadow, not applied)"
    log.info("AI %s %s: score %.1f/10 -> x%.2f%s | %s", sym, d["action"], score, mult, tag, why)
    record(d, score=score, mult=mult, applied=(MODE == "live"), reason=why)
    return mult if MODE == "live" else 1.0
