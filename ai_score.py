"""AI pattern score, and the four risk levels.

Asks Google Gemini (free tier) how closely a signal's chart matches the consolidation rules,
on a 0.1 to 10 scale. The score is then turned into a position size by the RISK LEVEL you picked
on the dashboard (Aggressive, Balanced, Defensive, Perfect Setup): each level has a minimum score
and a size scale. Gemini is asked ONCE per signal; sim.py reuses that same score to work out what
the other three levels would have done, so the four levels are compared fairly.

Only price shape (plus relative volume) is judged. No news, no account data is sent.
Every decision is recorded in `decisions` so the dashboard can show what the AI decided, and saved to the
"Decisions" tab of your Google Sheet (with its mini chart) so the list survives restarts.
"""
import os, json, time, logging, itertools, statistics, threading
from collections import deque, OrderedDict
from datetime import datetime, timedelta, timezone
import requests
from alpaca.data.historical import StockHistoricalDataClient, CryptoHistoricalDataClient
from alpaca.data.requests import StockBarsRequest, CryptoBarsRequest
from alpaca.data.timeframe import TimeFrame, TimeFrameUnit
from alpaca.data.enums import DataFeed
import minichart

log = logging.getLogger("bot")


def _clean(v):
    """Strip spaces, newlines and stray quotes that sneak in when pasting values into Render."""
    return v.strip().strip("\"'").strip()


GEMINI_KEY = _clean(os.environ.get("GEMINI_API_KEY", ""))
MODEL      = _clean(os.environ.get("AI_MODEL", "gemini-3.5-flash-lite"))
if MODEL.startswith("models/"):
    MODEL = MODEL[len("models/"):]
MODE       = os.environ.get("AI_MODE", "live").lower()        # live = apply it, shadow = log only, off = disabled
FALLBACK   = float(os.environ.get("AI_FALLBACK_MULT", "0.5"))  # size used if the AI call fails
BARS       = 90                                                # bars of history sent to the AI
TIMEOUT    = float(os.environ.get("AI_TIMEOUT", "30"))        # seconds to wait for Gemini
THINKING   = os.environ.get("AI_THINKING", "minimal").lower() # Gemini thinking level: minimal = fastest. Empty = model default

SHEET_URL    = os.environ.get("SHEET_URL", "").strip()
SHEET_SECRET = os.environ.get("SHEET_SECRET", "").strip()
DEC_TAB  = "Decisions"
DEC_COLS = ["id", "t", "sym", "side", "signal", "mode", "score", "mult", "applied", "reason", "error", "qty",
            "result", "cfg", "sector", "rid", "chart"]
DEC_TEXT = ["id", "t", "signal", "reason", "error", "result", "cfg", "sector", "rid", "chart"]

_data   = StockHistoricalDataClient(os.environ.get("ALPACA_API_KEY"), os.environ.get("ALPACA_SECRET_KEY"))
_crypto = CryptoHistoricalDataClient(os.environ.get("ALPACA_API_KEY"), os.environ.get("ALPACA_SECRET_KEY"))

# ---------------- the four risk levels (edit the numbers here) ----------------
# min_score: the AI score a setup needs to be traded at all.   size: extra scale on the position size.
# Final size = normal size x (score / 10) x size.   Higher risk averseness = pickier and smaller.
LEVELS = [
    dict(key="aggressive", name="Aggressive",    aversion=25,  min_score=3.0, size=1.00),
    dict(key="balanced",   name="Balanced",      aversion=50,  min_score=5.0, size=0.75),
    dict(key="defensive",  name="Defensive",     aversion=75,  min_score=7.0, size=0.50),
    dict(key="perfect",    name="Perfect Setup", aversion=100, min_score=8.5, size=0.25),
]
BY_KEY = {L["key"]: L for L in LEVELS}

# live selection, changed from the dashboard (in memory; AI_LEVEL in Render is the starting point)
tune = {"level": "balanced", "note": os.environ.get("AI_NOTE", "").strip()[:300], "min_score": 0.0, "size": 1.0}


def _apply(key):
    L = BY_KEY.get(key) or BY_KEY["balanced"]
    tune.update(level=L["key"], min_score=L["min_score"], size=L["size"])


_apply(os.environ.get("AI_LEVEL", "balanced").strip().lower())


def level():
    return BY_KEY[tune["level"]]


def set_tune(preset=None, note=None, min_score=None, size=None):
    """preset = a level key. min_score and size are ignored now (each level fixes them) but are
    still accepted so the dashboard's /ai route keeps working unchanged."""
    if preset in BY_KEY:
        _apply(preset)
    if note is not None:
        tune["note"] = note.strip()[:300]


def label():
    """Short name of the level in force right now. The journal groups real trades by this."""
    if MODE != "live" or not GEMINI_KEY:
        return "no AI sizing"
    return level()["name"]


def level_decision(score, L, raw_qty, is_crypto):
    """What one level does with a score. Returns (taken, shares). 'shares' is the size the level
    would use even if it skips, so a skipped trade can still be judged afterwards."""
    q = raw_qty * score / 10.0 * L["size"]
    q = round(q, 6) if is_crypto else int(q)
    return (score >= L["min_score"] and q > 0), q


# ---- decision history (shown on the dashboard, saved to the Sheet) ----
decisions = deque(maxlen=50)
_dlock = threading.Lock()
_recs = {}
_charts = OrderedDict()          # chart id -> SVG text (built when the decision is made, sent only when asked for)
_ids = itertools.count(1)
_timers = {}
_tlock = threading.Lock()


def _key(d):
    return f'{d.get("ticker")}|{d.get("action")}|{d.get("bar_time")}'


def _num(v):
    try:
        if v in ("", None):
            return None
        f = float(v)
        return int(f) if f.is_integer() else f
    except (TypeError, ValueError):
        return None


def _txt(v):
    """Text from a Sheet cell; a number the Sheet turned into 12345.0 comes back as '12345'."""
    if v is None:
        return ""
    if isinstance(v, float) and v.is_integer():
        v = int(v)
    return str(v)


def _order(rec):
    try:
        return int(str(rec.get("id", "")).split("-")[0])
    except ValueError:
        return 0


def _save_now(rec):
    with _tlock:
        _timers.pop(rec["id"], None)
    row = {c: rec.get(c) for c in DEC_COLS if c != "chart"}
    row["applied"] = int(bool(rec.get("applied")))
    row["chart"] = _charts.get(str(rec.get("rid") or ""), "")
    err = ""
    for _ in (1, 2):
        try:
            r = requests.post(SHEET_URL, json={"secret": SHEET_SECRET, "tab": DEC_TAB, "head": DEC_COLS,
                                               "text": DEC_TEXT, "row": row}, timeout=30)
            if r.ok and r.json().get("ok"):
                return
            err = r.text[:150]
        except Exception as e:
            err = str(e)
        time.sleep(3)
    log.warning("AI decisions: could not save to the sheet (%s)", err)


def _save_later(rec):
    """Save a few seconds after the LAST change, so a decision and its updates arrive as one row, in order."""
    if not SHEET_URL:
        return
    with _tlock:
        old = _timers.pop(rec["id"], None)
        if old:
            old.cancel()
        t = threading.Timer(5, _save_now, args=(rec,))
        t.daemon = True
        _timers[rec["id"]] = t
        t.start()


def _load():
    """On startup, read the latest decisions (and their charts) back from the Sheet."""
    if not SHEET_URL:
        return
    try:
        rows = requests.get(SHEET_URL, params={"secret": SHEET_SECRET, "tab": DEC_TAB}, timeout=30).json()["rows"]
    except Exception as e:
        log.warning("AI decisions: could not load from the sheet (%s)", e)
        return
    loaded = []
    for x in sorted((x for x in rows if x.get("id")), key=_order, reverse=True)[:decisions.maxlen]:
        rec = {c: x.get(c, "") for c in DEC_COLS if c != "chart"}
        for k in ("id", "t", "signal", "reason", "error", "result", "cfg", "sector", "rid"):
            rec[k] = _txt(rec[k])
        for k in ("score", "mult", "qty"):
            rec[k] = _num(rec[k])
        rec["applied"] = str(rec["applied"]).strip().lower() in ("1", "1.0", "true")
        if rec["rid"] and x.get("chart"):
            _charts[rec["rid"]] = str(x["chart"])
        loaded.append(rec)
    with _dlock:
        have = {r["id"] for r in decisions}
        merged = list(decisions) + [r for r in loaded if r["id"] not in have]
        merged.sort(key=_order, reverse=True)
        decisions.clear()
        decisions.extend(merged[:decisions.maxlen])
    log.info("AI decisions: loaded %d from the sheet", len(loaded))


def init():
    threading.Thread(target=_load, daemon=True, name="ai-load").start()


def record(d, **kw):
    """Add one AI decision to the history."""
    rec = dict(id=f"{int(time.time() * 1000)}-{next(_ids)}",
               t=datetime.now(timezone.utc).strftime("%b %d %H:%M:%S"),
               sym=d.get("ticker", ""),
               side="LONG" if d.get("action") == "buy" else "SHORT",
               signal=d.get("signal", ""), mode=MODE,
               score=None, mult=None, applied=False, reason="", error="",
               qty=None, result="pending", rid="", sector="",
               cfg=f"{level()['name']} · min {tune['min_score']:g} · size x{tune['size']:g}"
                   + (f" · note: {tune['note']}" if tune["note"] else ""))
    rec.update(kw)
    with _dlock:
        decisions.appendleft(rec)
    _recs[_key(d)] = rec
    if len(_recs) > 100:
        _recs.pop(next(iter(_recs)))
    _save_later(rec)
    return rec


def note(d, **kw):
    """Update an existing decision (share count, final result, sector)."""
    rec = _recs.get(_key(d))
    if rec:
        rec.update(kw)
        _save_later(rec)


def get(d):
    """The decision record for this signal (empty dict if none)."""
    return _recs.get(_key(d)) or {}


def chart(rid):
    """The mini chart for one decision (empty string if it is gone)."""
    return _charts.get(str(rid), "")


def _make_chart(d, bars):
    """Build the mini chart once and keep it in memory. Never raises. Returns its id, or ''."""
    if len(bars) < 2:
        return ""
    try:
        def f(k):
            try:
                return None if d.get(k) in (None, "") else float(d[k])
            except (TypeError, ValueError):
                return None
        svg = minichart.svg([float(b.close) for b in bars], f("cons_hi"), f("cons_lo"),
                            d.get("cons_len") or 0, f("sl"), f("tp"))
    except Exception as e:
        log.info("AI chart skipped (%s)", e)
        return ""
    if not svg:
        return ""
    rid = f"{int(time.time() * 1000)}{next(_ids)}"      # digits only, unique across restarts
    _charts[rid] = svg
    while len(_charts) > 60:
        _charts.popitem(last=False)
    return rid


def info():
    """One-line description of the AI settings, for the dashboard."""
    L = level()
    return ("Sector Signals")

# f"Mode: {MODE} · Level: {L['name']} (min score {tune['min_score']:g}, size x{tune['size']:g})"
            #f" · Model: {MODEL} · Gemini key: {'set' if GEMINI_KEY else 'MISSING'}"
            #f" · Fallback size: x{FALLBACK:g} · Thinking: {THINKING or 'default'} · Timeout: {TIMEOUT:g}s"

SYSTEM = """You grade chart setups for a rules-based trading system. Judge the price shape first. Ignore news, fundamentals and your opinion of the company.
LONG pattern: a clear prior DOWNTREND (ideally steeper just before the box), then a tight sideways CONSOLIDATION (roughly flat top and bottom, several touches, price stays inside the range), then a bar breaking up out of it.
SHORT pattern: the mirror image. A clear prior UPTREND (ideally accelerating), a tight top consolidation, then a break down.
Each bar also has a relative volume (1.00 = this window's median). Treat volume as supporting evidence only: volume that dries up inside the box and expands on the breakout bar makes a setup more convincing, a breakout on weak volume makes it less convincing. Never let volume outweigh the price shape.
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


def _bars(d, tf):
    """Bars for the AI. Stocks: the free IEX feed first, then SIP data at least 16 minutes old if IEX
    returns too few bars. Crypto: Alpaca's crypto data (needs the order symbol, like BTC/USD)."""
    symbol = d.get("_sym") or d["ticker"]
    is_crypto = bool(d.get("_crypto"))
    frame, mins = _tf(tf)
    if is_crypto:
        mins = {390: 1440, 1950: 10080}.get(mins, mins)      # crypto trades 24/7
    days = int(BARS * mins / (1440 if is_crypto else 390) * 1.5) + 4
    now = datetime.now(timezone.utc)
    start = now - timedelta(days=days)
    if is_crypto:
        try:
            bars = _crypto.get_crypto_bars(CryptoBarsRequest(symbol_or_symbols=symbol, timeframe=frame,
                                                             start=start)).data.get(symbol, [])
        except Exception as e:
            log.info("AI %s: crypto bars request failed (%s)", symbol, e)
            bars = []
        return bars[-BARS:]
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
    vols = [float(b.volume or 0) for b in bars]
    med = statistics.median(vols) if vols else 0.0
    rel = [(v / med if med > 0 else 1.0) for v in vols]          # volume relative to the window's median
    rows = "\n".join(f"{i - n + 1} {b.open:.2f} {b.high:.2f} {b.low:.2f} {b.close:.2f} {rel[i]:.2f}"
                     for i, b in enumerate(bars))
    if d.get("cons_hi") is not None and d.get("cons_lo") is not None:
        box = (f"The indicator drew a consolidation box over the last {int(float(d.get('cons_len') or 0))} bars "
               f"before the signal: top {d['cons_hi']}, bottom {d['cons_lo']}.")
    else:
        box = "The indicator did NOT find a consolidation box."
    side = "LONG" if d["action"] == "buy" else "SHORT"
    note_txt = (f"\nOperator note for this session (apply it where relevant, but still judge the price shape): "
                f"{tune['note']}") if tune["note"] else ""
    return (f"Direction: {side}. {box}{note_txt}\nBars (index 0 = most recent; columns: index open high low close "
            f"volume, where volume is relative to this window's median and 1.00 = typical):\n{rows}")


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
    """Returns the size multiplier (0 to 1) for the SELECTED level, to apply to the rule-based share count.
    The AI score itself is kept in the decision record so sim.py can reuse it for the other three levels."""
    if MODE == "off" or not GEMINI_KEY:
        record(d, mult=1.0, applied=False,
               reason="AI is switched off (AI_MODE=off)" if MODE == "off" else "No GEMINI_API_KEY set on the server")
        return 1.0
    sym = d.get("_sym") or d["ticker"]
    bars = []
    try:
        bars = _bars(d, d.get("tf", "D"))
        if len(bars) < 20:
            raise ValueError(f"only {len(bars)} bars found for {sym} on timeframe {d.get('tf', 'D')}, need 20")
        score, why = _ask(_prompt(d, bars))
        score = min(max(score, 0.1), 10.0)
    except Exception as e:
        fb = FALLBACK if MODE == "live" else 1.0
        log.warning("AI %s: failed (%s), using x%.2f", sym, e, fb)
        record(d, mult=fb, applied=(MODE == "live"), error=str(e)[:160],
               reason="AI call failed, so the fallback size was used", rid=_make_chart(d, bars))
        return fb
    mult = 0.0 if score < tune["min_score"] else score / 10.0 * tune["size"]
    tag = "" if MODE == "live" else " (shadow, not applied)"
    log.info("AI %s %s: score %.1f/10 -> x%.2f%s [%s] | %s", sym, d["action"], score, mult, tag, level()["name"], why)
    record(d, score=score, mult=mult, applied=(MODE == "live"), reason=why, rid=_make_chart(d, bars))
    return mult if MODE == "live" else 1.0
