"""Sector trend sizing: a stock position gets bigger when it trades WITH its sector's recent trend and
smaller when it trades AGAINST it.

Which sector? No lookup table: each stock is matched to the sector ETF whose daily moves it follows most
closely over the last ~60 trading days, after removing the whole market's move (SPY). Matched once per symbol
per day. To force a match, set SECTOR_OVERRIDES in Render, e.g.  TSLA:XLY,COIN:XLF

Trend = the ETF's % change over SECTOR_LOOKBACK_DAYS trading days (default 20, about a month).
A move of SECTOR_FULL_PCT (default 5%) or more gets the full effect:
  fully WITH the trend    -> size x SECTOR_MAX_BOOST (default 1.25)
  fully AGAINST the trend -> size x SECTOR_MIN_CUT   (default 0.25; 0 = skip the trade)
Smaller moves scale in between. Crypto is not affected.
"""
import os, time, logging, statistics, threading
from datetime import datetime, timedelta, timezone
from alpaca.data.historical import StockHistoricalDataClient
from alpaca.data.requests import StockBarsRequest
from alpaca.data.timeframe import TimeFrame
from alpaca.data.enums import DataFeed

log = logging.getLogger("bot")

ETFS      = ["XLC", "XLY", "XLP", "XLE", "XLF", "XLV", "XLI", "XLB", "XLRE", "XLK", "XLU"]
MARKET    = "SPY"
MODE      = os.environ.get("SECTOR_MODE", "live").lower()          # live = apply, shadow = show only, off
LOOKBACK  = int(os.environ.get("SECTOR_LOOKBACK_DAYS", "20"))
FULL_PCT  = float(os.environ.get("SECTOR_FULL_PCT", "5"))
MAX_BOOST = float(os.environ.get("SECTOR_MAX_BOOST", "1.25"))
MIN_CUT   = float(os.environ.get("SECTOR_MIN_CUT", "0.25"))
MIN_CORR  = float(os.environ.get("SECTOR_MIN_CORR", "0.2"))        # weaker match than this = no sector
CORR_DAYS = 60
OVERRIDES = {k.strip().upper(): v.strip().upper()
             for k, v in (p.split(":", 1) for p in os.environ.get("SECTOR_OVERRIDES", "").split(",") if ":" in p)}

_data = StockHistoricalDataClient(os.environ.get("ALPACA_API_KEY"), os.environ.get("ALPACA_SECRET_KEY"))
_lock = threading.Lock()
_etf = {"t": 0.0, "bars": {}}      # ETF + SPY daily closes, refreshed every 15 minutes
_match = {}                        # symbol -> (etf or "", correlation, day)


def _daily(symbols, days):
    """{symbol: {date: close}}. The free IEX feed first, delayed SIP data if IEX comes back short."""
    now = datetime.now(timezone.utc)
    out = {}
    for feed, end in ((DataFeed.IEX, None), (DataFeed.SIP, now - timedelta(minutes=16))):
        try:
            kw = dict(symbol_or_symbols=symbols, timeframe=TimeFrame.Day, feed=feed, start=now - timedelta(days=days))
            if end is not None:
                kw["end"] = end
            data = _data.get_stock_bars(StockBarsRequest(**kw)).data
        except Exception as e:
            log.info("sector: %s daily bars failed (%s)", feed.value, e)
            continue
        out = {s: {b.timestamp.date(): float(b.close) for b in data.get(s, [])} for s in symbols}
        if all(len(v) >= 25 for v in out.values()):
            break
    return out


def _etfs():
    with _lock:
        if time.time() - _etf["t"] > 900 or not _etf["bars"]:
            bars = _daily(ETFS + [MARKET], int((CORR_DAYS + LOOKBACK) * 1.6) + 10)
            if bars and any(bars.values()):
                _etf.update(t=time.time(), bars=bars)
        return _etf["bars"]


def _returns(closes):
    days = sorted(closes)
    return {d: closes[d] / closes[p] - 1 for p, d in zip(days, days[1:]) if closes[p]}


def _sector(symbol, bars):
    """(etf or '', correlation or None). Correlation is measured on moves beyond the market's own move."""
    if symbol in OVERRIDES:
        return OVERRIDES[symbol], None
    if symbol in ETFS:
        return symbol, 1.0
    today = datetime.now(timezone.utc).date()
    hit = _match.get(symbol)
    if hit and hit[2] == today:
        return hit[0], hit[1]
    mkt = _returns(bars.get(MARKET, {}))
    mine = _returns(_daily([symbol], int(CORR_DAYS * 1.6) + 10).get(symbol, {}))
    best, best_c = "", -1.0
    for e in ETFS:
        r = _returns(bars.get(e, {}))
        common = sorted(set(mine) & set(r) & set(mkt))[-CORR_DAYS:]
        if len(common) < 20:
            continue
        try:
            c = statistics.correlation([mine[d] - mkt[d] for d in common], [r[d] - mkt[d] for d in common])
        except statistics.StatisticsError:
            continue
        if c > best_c:
            best, best_c = e, c
    if best_c < MIN_CORR:
        best = ""
    _match[symbol] = (best, best_c, today)
    return best, best_c


def _trend(closes):
    days = sorted(closes)
    if len(days) <= LOOKBACK:
        return None
    return (closes[days[-1]] / closes[days[-1 - LOOKBACK]] - 1) * 100


def scale(symbol, is_long, is_crypto):
    """(size multiplier, short text for the dashboard). Never raises; 1.0 whenever the sector is unclear."""
    if MODE == "off" or is_crypto:
        return 1.0, ""
    try:
        bars = _etfs()
        etf, corr = _sector(symbol.upper(), bars)
        if not etf or not bars.get(etf):
            return 1.0, "no clear sector match, size unchanged"
        move = _trend(bars[etf])
        if move is None:
            return 1.0, f"{etf}: not enough history, size unchanged"
        a = max(-1.0, min(1.0, (move if is_long else -move) / FULL_PCT))
        mult = 1 + a * (MAX_BOOST - 1) if a >= 0 else 1 + a * (1 - MIN_CUT)
        txt = (f"{etf} {move:+.1f}% over {LOOKBACK} days, {'with' if a >= 0 else 'against'} the trend, "
               f"x{mult:.2f}" + (f" (match {corr:.2f})" if corr is not None else " (manual match)"))
        if MODE != "live":
            return 1.0, txt + " [shadow, not applied]"
        return mult, txt
    except Exception as e:
        log.info("sector %s: skipped (%s)", symbol, e)
        return 1.0, ""
