"""Trade journal: records every entry, notices when it closes, works out profit/loss and R,
saves each trade to a Google Sheet (so it survives restarts), and draws the comparison chart.

R = profit divided by the money risked (entry to stop distance x shares). It lets you compare
trades of different sizes fairly: +1R means you won what you risked.
"""
import os, io, csv, html, time, logging, threading
from datetime import datetime, timedelta, timezone
import requests
from alpaca.trading.requests import GetOrdersRequest
from alpaca.trading.enums import QueryOrderStatus
import ai_score
import notify

log = logging.getLogger("bot")

SHEET_URL    = os.environ.get("SHEET_URL", "").strip()
SHEET_SECRET = os.environ.get("SHEET_SECRET", "").strip()
POLL         = float(os.environ.get("JOURNAL_POLL_SECONDS", "45"))

COLS = ["id", "status", "opened_utc", "closed_utc", "symbol", "side", "qty", "entry", "exit", "pnl", "r",
        "score", "preset", "signal", "sl", "exit_reason", "ai_reason", "sector", "sector_note"]
PALETTE = ["#f5b942", "#2dd4bf", "#ff6b6b", "#8ab4ff", "#c792ea", "#9ece6a"]
BUCKETS = ["9+", "7 to 8.9", "5 to 6.9", "under 5", "no score"]

_lock = threading.Lock()
trades = {}          # entry order id -> trade dict (open and closed)
_client = None


def _now():
    return datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")

def _parse(s):
    s = str(s).strip()
    for f in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%dT%H:%M:%S.%fZ", "%Y-%m-%dT%H:%M:%SZ"):
        try:
            return datetime.strptime(s, f).replace(tzinfo=timezone.utc)
        except ValueError:
            pass
    raise ValueError(f"unrecognised time format: {s}")

def _num(v):
    try:
        return None if v in ("", None) else float(v)
    except (TypeError, ValueError):
        return None


# ---------------- Google Sheet ----------------
def _push(t):
    """Save one trade to the Sheet (adds the row, or updates it if the id is already there)."""
    if not SHEET_URL:
        return
    row = {c: t.get(c) for c in COLS}

    def go():
        err = ""
        for _ in (1, 2):
            try:
                r = requests.post(SHEET_URL, json={"secret": SHEET_SECRET, "row": row}, timeout=30)
                if r.ok and r.json().get("ok"):
                    return
                err = r.text[:150]
            except Exception as e:
                err = str(e)
            time.sleep(3)
        log.warning("journal: could not save to the sheet (%s)", err)
    threading.Thread(target=go, daemon=True).start()


def _load():
    """On startup, read the trades back from the Sheet."""
    if not SHEET_URL:
        return
    try:
        rows = requests.get(SHEET_URL, params={"secret": SHEET_SECRET}, timeout=30).json()["rows"]
    except Exception as e:
        log.warning("journal: could not load from the sheet (%s)", e)
        return
    with _lock:
        for x in rows:
            if not x.get("id") or str(x["id"]) in trades:
                continue
            t = {c: x.get(c, "") for c in COLS}
            for k in ("qty", "entry", "exit", "pnl", "r", "score", "sl"):
                t[k] = _num(t[k])
            for k in ("opened_utc", "closed_utc"):
                if t[k]:
                    try:
                        t[k] = _parse(t[k]).strftime("%Y-%m-%d %H:%M:%S")
                    except ValueError:
                        pass
            t["id"] = str(t["id"])
            trades[t["id"]] = t
    log.info("journal: loaded %d trades from the sheet", len(rows))


def _etf(txt):
    """'XLK +3.2% over 20 days, ...' -> 'XLK'. Empty when there was no sector match."""
    w = str(txt).split(" ", 1)[0]
    return w if w.startswith("XL") and w.isalpha() and w.isupper() else ""

# ---------------- recording ----------------
def opened(d, order, symbol, qty, price, sl):
    """Call right after an entry order is submitted. Never raises."""
    try:
        rec = ai_score.get(d)
        manual = rec.get("mode") == "skipped"
        t = dict(id=str(order.id), status="open", opened_utc=_now(), closed_utc="", symbol=symbol,
                 side="long" if d["action"] == "buy" else "short", qty=qty, entry=None, exit=None,
                 pnl=None, r=None, score=rec.get("score"),
                 preset="manual qty" if manual else ai_score.label(),
                 signal=d.get("signal", ""), sl=sl, exit_reason="",
                 ai_reason=str(rec.get("reason", ""))[:150]),
                 sector=_etf(rec.get("sector", "")), sector_note=str(rec.get("sector", ""))[:150])
        with _lock:
            trades[t["id"]] = t
        _push(t)
    except Exception as e:
        log.warning("journal: could not record the entry (%s)", e)


def _exits(t, lower):
    """Filled orders on the opposite side since the entry, oldest first (stop/target legs and bot closes)."""
    want = "sell" if t["side"] == "long" else "buy"
    orders = _client.get_orders(GetOrdersRequest(status=QueryOrderStatus.CLOSED, symbols=[t["symbol"]],
                                                 after=lower - timedelta(minutes=10), limit=100, nested=True))
    flat, ids = [], set()
    for o in orders:
        for x in [o] + list(getattr(o, "legs", None) or []):
            if str(x.id) not in ids:
                ids.add(str(x.id))
                flat.append(x)
    out = []
    for x in flat:
        if str(x.id) in trades or not x.filled_at or float(x.filled_qty or 0) <= 0:
            continue    # skip other trades' entry orders and anything unfilled
        if str(getattr(x.side, "value", x.side)) == want and x.filled_at >= lower:
            out.append(x)
    return sorted(out, key=lambda x: x.filled_at)


def _check(t):
    """Look at one open trade and close it in the journal if its exit has filled."""
    lower = t.get("_fill") or (_parse(t["opened_utc"]) - timedelta(seconds=60))
    if t["entry"] is None:
        o = _client.get_order_by_id(t["id"])
        if float(o.filled_qty or 0) > 0 and o.filled_avg_price:
            t["entry"], t["qty"] = float(o.filled_avg_price), float(o.filled_qty)
            t["_fill"] = lower = o.filled_at or lower
        elif str(getattr(o.status, "value", o.status)) in ("canceled", "expired", "rejected"):
            t["status"] = "unfilled"      # the entry never happened
            return
        else:
            return                        # entry still pending
    need, got, cash, kind = t["qty"], 0.0, 0.0, ""
    for x in _exits(t, lower):
        take = min(float(x.filled_qty), need - got)
        got += take
        cash += take * float(x.filled_avg_price)
        kind = str(getattr(x.order_type, "value", x.order_type))
        if got >= need * 0.999:
            break
    if got < need * 0.999:
        return                            # still open
    exit_px = cash / got
    pnl = (exit_px - t["entry"]) * got * (1 if t["side"] == "long" else -1)
    risk = abs(t["entry"] - t["sl"]) * got if t["sl"] else 0
    t.update(status="closed", closed_utc=_now(), exit=round(exit_px, 4), pnl=round(pnl, 2),
             r=round(pnl / risk, 2) if risk else None,
             exit_reason={"limit": "target", "stop": "stop", "stop_limit": "stop"}.get(kind, "closed by bot"))
    log.info("journal: %s %s closed %+.2f (%s)", t["symbol"], t["side"], pnl, t["exit_reason"])


def _loop():
    while True:
        time.sleep(POLL)
        try:
            with _lock:
                todo = [t for t in trades.values() if t["status"] == "open"]
            for t in todo:
                try:
                    _check(t)
                except Exception as e:
                    log.warning("journal: could not check %s (%s)", t["symbol"], e)
                    continue
                if t["status"] == "closed":
                    _push(t)
                    notify.notify(f"Closed {t['symbol']} {t['side']}: {t['pnl']:+,.2f} ({t['exit_reason']})")
                elif t["status"] != "open":
                    _push(t)
        except Exception:
            pass


def init(client):
    global _client
    if _client is None:
        _client = client
        threading.Thread(target=_load, daemon=True, name="journal-load").start()
        threading.Thread(target=_loop, daemon=True, name="journal-poll").start()


# ---------------- reading (dashboard) ----------------
def closed():
    with _lock:
        rows = [t for t in trades.values() if t["status"] == "closed" and t["pnl"] is not None]
    return sorted(rows, key=lambda t: t["closed_utc"])


def recent(n=10):
    return closed()[::-1][:n]


def _stats(name, ts):
    rs = [t["r"] for t in ts if t["r"] is not None]
    return dict(name=name, n=len(ts), win=sum(1 for t in ts if t["pnl"] > 0) * 100.0 / len(ts),
                pnl=sum(t["pnl"] for t in ts), avg_r=(sum(rs) / len(rs)) if rs else None)


def summary():
    """(stats per setting, stats per AI score bucket)."""
    by_preset, by_score = {}, {}
    for t in closed():
        by_preset.setdefault(t["preset"] or "?", []).append(t)
        s = t["score"]
        b = "no score" if s is None else "9+" if s >= 9 else "7 to 8.9" if s >= 7 else "5 to 6.9" if s >= 5 else "under 5"
        by_score.setdefault(b, []).append(t)
    return ([_stats(k, v) for k, v in sorted(by_preset.items())],
            [_stats(b, by_score[b]) for b in BUCKETS if b in by_score])


def chart_svg(metric="pnl"):
    """Cumulative result per setting. X = trade number within that setting, so settings you ran
    at different times can still be compared side by side."""
    groups = {}
    for t in closed():
        if t.get(metric) is not None:
            groups.setdefault(t["preset"] or "?", []).append(t[metric])
    lines = {}
    for name, vals in sorted(groups.items()):
        tot, pts = 0.0, [0.0]
        for v in vals:
            tot += v
            pts.append(tot)
        lines[name] = pts
    if not lines or max(len(p) for p in lines.values()) < 3:
        return ""
    W, H, L, R, T, B = 640, 260, 60, 14, 12, 26
    n = max(len(p) for p in lines.values()) - 1
    lo = min(0.0, min(min(p) for p in lines.values()))
    hi = max(0.0, max(max(p) for p in lines.values()))
    if hi == lo:
        hi = lo + 1

    def fmt(v):
        if metric == "r":
            return f"{v:+.1f}R"
        return ("-" if v < 0 else "") + f"${abs(v):,.0f}"

    def X(i):
        return L + (W - L - R) * i / n

    def Y(v):
        return T + (H - T - B) * (hi - v) / (hi - lo)
    txt = 'style="fill:var(--mute);font-size:11px"'
    out = [f'<svg viewBox="0 0 {W} {H}" style="width:100%;height:auto" role="img" aria-label="Cumulative result by setting">']
    for v in sorted({lo, 0.0, hi}):
        out.append(f'<line x1="{L}" x2="{W - R}" y1="{Y(v):.1f}" y2="{Y(v):.1f}" style="stroke:var(--line)"/>'
                   f'<text x="{L - 6}" y="{Y(v) + 4:.1f}" text-anchor="end" {txt}>{fmt(v)}</text>')
    out.append(f'<text x="{L}" y="{H - 6}" {txt}>trade 0</text>'
               f'<text x="{W - R}" y="{H - 6}" text-anchor="end" {txt}>trade {n}</text>')
    legend = []
    for i, (name, pts) in enumerate(lines.items()):
        c = PALETTE[i % len(PALETTE)]
        coords = " ".join(f"{X(k):.1f},{Y(v):.1f}" for k, v in enumerate(pts))
        out.append(f'<polyline fill="none" stroke="{c}" stroke-width="2" points="{coords}"/>'
                   f'<circle cx="{X(len(pts) - 1):.1f}" cy="{Y(pts[-1]):.1f}" r="3" fill="{c}"/>')
        legend.append(f'<span style="color:{c};margin-right:14px">● {html.escape(name)} ({len(pts) - 1} trades)</span>')
    out.append("</svg>")
    return "".join(out) + '<div class="aiinfo" style="margin-top:6px">' + "".join(legend) + "</div>"


def csv_text():
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(COLS)
    with _lock:
        rows = sorted(trades.values(), key=lambda t: t["opened_utc"])
    for t in rows:
        w.writerow(["" if t.get(c) is None else t.get(c) for c in COLS])
    return buf.getvalue()

def xlsx_bytes():
    """A formatted Excel workbook: a Trades tab (green wins, red losses, yellow open) and a Summary tab."""
    from openpyxl import Workbook
    from openpyxl.styles import PatternFill, Font, Alignment

    def fill(hex_):
        return PatternFill("solid", fgColor=hex_)
    HEAD, WIN, LOSS, OPEN, GREY = fill("1F2A44"), fill("C6EFCE"), fill("FFC7CE"), fill("FFF2CC"), fill("EDEDED")
    white = Font(bold=True, color="FFFFFF")

    def style_head(ws, row=1):
        for c in ws[row]:
            c.fill, c.font, c.alignment = HEAD, white, Alignment(horizontal="center")

    wb = Workbook()
    ws = wb.active
    ws.title = "Trades"
    ws.append(COLS)
    style_head(ws)
    with _lock:
        rows = sorted(trades.values(), key=lambda t: t["opened_utc"] or "")
    fmt = {"entry": "#,##0.00", "exit": "#,##0.00", "sl": "#,##0.00",
           "pnl": "+#,##0.00;-#,##0.00;0.00", "r": "+0.00;-0.00;0.00", "score": "0.0",
           "opened_utc": "yyyy-mm-dd hh:mm", "closed_utc": "yyyy-mm-dd hh:mm"}
    for t in rows:
        vals = []
        for c in COLS:
            v = t.get(c)
            if c in ("opened_utc", "closed_utc") and v:
                try:
                    v = _parse(v).replace(tzinfo=None)
                except ValueError:
                    pass
            if isinstance(v, str) and v[:1] in ("=", "+", "-", "@"):
                v = " " + v                       # stops Excel reading text as a formula
            vals.append("" if v is None else v)
        ws.append(vals)
        if t["status"] == "closed" and t["pnl"] is not None:
            bg = WIN if t["pnl"] > 0 else LOSS if t["pnl"] < 0 else GREY
        else:
            bg = OPEN if t["status"] == "open" else GREY
        for cell in ws[ws.max_row]:
            cell.fill = bg
        for c, f in fmt.items():
            ws.cell(row=ws.max_row, column=COLS.index(c) + 1).number_format = f
    for i, w in enumerate([18, 9, 17, 17, 11, 7, 10, 11, 11, 10, 8, 7, 22, 12, 11, 12, 60], 1):
        ws.column_dimensions[ws.cell(row=1, column=i).column_letter].width = w
    ws.freeze_panes = "A2"
    ws.auto_filter.ref = ws.dimensions

    sm = wb.create_sheet("Summary")
    by_preset, by_score = summary()
    r = 1
    for title, label, data in (("By setting", "Setting", by_preset), ("By AI score", "AI score", by_score)):
        sm.cell(row=r, column=1, value=title).font = Font(bold=True, size=13)
        sm.append([label, "Trades", "Win rate", "Total P/L", "Avg R"])
        style_head(sm, sm.max_row)
        for g in data:
            sm.append([g["name"], g["n"], g["win"] / 100.0, g["pnl"], g["avg_r"]])
            row = sm.max_row
            sm.cell(row=row, column=3).number_format = "0%"
            sm.cell(row=row, column=4).number_format = "+#,##0.00;-#,##0.00;0.00"
            sm.cell(row=row, column=5).number_format = "+0.00;-0.00;0.00"
            for col in range(1, 6):
                sm.cell(row=row, column=col).fill = WIN if g["pnl"] > 0 else LOSS if g["pnl"] < 0 else GREY
        sm.append([])
        r = sm.max_row + 1
    sm.column_dimensions["A"].width = 26
    for col in "BCDE":
        sm.column_dimensions[col].width = 12

    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()

def all_trades():
    with _lock:
        return sorted((dict(t) for t in trades.values()), key=lambda t: t["opened_utc"] or "", reverse=True)


def by_sector():
    """Closed trades grouped by the sector ETF they were matched to."""
    g = {}
    for t in closed():
        g.setdefault(t.get("sector") or "no sector", []).append(t)
    return [_stats(k, v) for k, v in sorted(g.items())]
