"""xlsx_report.py:
The Excel report: a Main Dashboard (graphs, key numbers, one-sentence takeaways) and one data sheet
for each of the four risk levels. Built on the fly from the simulation data in sim.py, so the file is
always a fresh snapshot. Nothing is stored on the server.
"""
import io
from datetime import datetime, timezone
from openpyxl import Workbook
from openpyxl.styles import PatternFill, Font, Alignment, Border, Side
from openpyxl.chart import LineChart, BarChart, Reference
from openpyxl.chart.series import DataPoint
from openpyxl.chart.label import DataLabelList
from openpyxl.formatting.rule import CellIsRule, ColorScaleRule, DataBarRule
from openpyxl.utils import get_column_letter
import ai_score
import sim
import journal

FONT = "Arial"
COLORS = {"aggressive": "E4572E", "balanced": "F2A93B", "defensive": "17A398", "perfect": "5B7CFA"}
NAVY, INK, MUTED = "1F2A44", "1B2433", "6B7788"
GREEN_BG, GREEN_FG, RED_BG, RED_FG = "C6EFCE", "006100", "FFC7CE", "9C0006"
AMBER_BG, AMBER_FG, GREY_BG, GREY_FG = "FFEB9C", "7F6000", "EDEDED", "6B7788"
MONEY = '+$#,##0.00;-$#,##0.00;$0.00'
THIN = Side(style="thin", color="D9DEE7")
BOX = Border(left=THIN, right=THIN, top=THIN, bottom=THIN)

HEAD = ["#", "Signal time (UTC)", "Symbol", "Side", "AI score", "Decision", "Shares", "Entry", "Stop", "Target",
        "Outcome", "Exit", "P/L ($)", "R", "If taken ($)", "Verdict", "Why skipped"]
WIDTHS = [5, 18, 11, 8, 9, 11, 10, 11, 11, 11, 11, 11, 12, 8, 13, 13, 46]


def _f(bold=False, size=10, color=INK):
    return Font(name=FONT, bold=bold, size=size, color=color)


def _fill(hex_):
    return PatternFill("solid", start_color=hex_, end_color=hex_)


def _money(v):
    return ("+" if v >= 0 else "-") + f"${abs(v):,.0f}"


# ---------------- numbers ----------------
def _level_rows(sigs, L):
    """One row per signal for one level, in signal order."""
    k = L["key"]
    rows = []
    for i, s in enumerate(sigs, 1):
        taken = bool(s.get(f"t_{k}"))
        qty = s.get(f"q_{k}") or 0
        done = s["status"] == "resolved" and s.get("exit") is not None
        pnl_if = None
        if done:
            pnl_if = round((s["exit"] - s["price"]) * (1 if s["side"] == "long" else -1) * qty, 2)
        r = s.get("r") if done else None
        if taken:
            verdict = "Open" if not done else ("Win" if pnl_if > 0 else "Loss" if pnl_if < 0 else "Flat")
            why = ""
        else:
            verdict = "Pending" if not done else ("Missed win" if (r or 0) > 0 else "Good skip")
            why = (f"AI score {s['score']:.1f} is below this level's minimum of {L['min_score']:g}"
                   if s["score"] < L["min_score"] else "Position size rounds down to 0 shares")
        rows.append(dict(n=i, time=s["opened_utc"], sym=s["symbol"], side=s["side"].upper(), score=s["score"],
                         decision="Taken" if taken else "Skipped", qty=qty if taken else None,
                         entry=s["price"], sl=s["sl"], tp=s["tp"],
                         outcome=(s["outcome"] or "pending").capitalize(), exit=s.get("exit") if done else None,
                         pnl=pnl_if if (taken and done) else None, r=r,
                         if_taken=pnl_if if (not taken and done) else None, verdict=verdict, why=why,
                         closed=s.get("closed_utc") or "", done=done, taken=taken))
    return rows


def _stats(rows):
    taken = [r for r in rows if r["taken"]]
    done = [r for r in taken if r["pnl"] is not None]
    skipped = [r for r in rows if not r["taken"]]
    sk_done = [r for r in skipped if r["done"]]
    cum = peak = dd = 0.0
    for r in sorted(done, key=lambda r: r["closed"]):
        cum += r["pnl"]
        peak = max(peak, cum)
        dd = max(dd, peak - cum)
    rs = [r["r"] for r in done if r["r"] is not None]
    return dict(signals=len(rows), taken=len(taken), open=len(taken) - len(done), done=len(done),
                wins=sum(1 for r in done if r["pnl"] > 0),
                win=(sum(1 for r in done if r["pnl"] > 0) / len(done)) if done else 0.0,
                pnl=round(sum(r["pnl"] for r in done), 2), avg_r=(sum(rs) / len(rs)) if rs else 0.0,
                dd=round(dd, 2), skipped=len(skipped), good=sum(1 for r in sk_done if (r["r"] or 0) <= 0),
                missed=sum(1 for r in sk_done if (r["r"] or 0) > 0))


def _takeaway(L, st, all_st):
    if st["done"] < 3:
        extra = f" It has skipped {st['skipped']} so far." if st["skipped"] else ""
        return f"Only {st['done']} finished trade{'s' if st['done'] != 1 else ''} so far, too few to judge.{extra}"
    pnls = [x["pnl"] for x in all_st]
    dds = [x["dd"] for x in all_st]
    out = (f"Took {st['taken']} of {st['signals']} signals and won {st['win'] * 100:.0f}% "
           f"for {_money(st['pnl'])} (average {st['avg_r']:+.2f}R)")
    facts = []
    if max(pnls) != min(pnls):
        if st["pnl"] == max(pnls):
            facts.append("the best total profit")
        elif st["pnl"] == min(pnls):
            facts.append("the weakest total profit")
    if max(dds) != min(dds):
        if st["dd"] == max(dds):
            facts.append(f"the deepest drawdown ({_money(-st['dd'])})")
        elif st["dd"] == min(dds):
            facts.append("the smoothest ride")
    out += (", with " + " and ".join(facts[:2])) if facts else ""
    if st["skipped"] and st["good"] + st["missed"]:
        out += (f"; it skipped {st['skipped']} signals, and {st['good']} of the {st['good'] + st['missed']} "
                f"that finished would have lost")
    return out + "."


# ---------------- level sheets ----------------
def _write_level(wb, L, rows, st, live):
    ws = wb.create_sheet(f"{L['name']} {L['aversion']}")
    ws.sheet_properties.tabColor = COLORS[L["key"]]
    ws.sheet_view.showGridLines = False
    ws.page_setup.orientation = "landscape"
    ws.sheet_properties.pageSetUpPr.fitToPage = True
    ws.page_setup.fitToWidth, ws.page_setup.fitToHeight = 1, 0
    ws["A1"] = f"{L['name']}  ·  risk averseness {L['aversion']}" + ("   ★ LIVE: the bot trades this level" if live else "")
    ws["A1"].font = _f(True, 16, COLORS[L["key"]] if L["key"] != "balanced" else "B7791F")
    ws["A2"] = (f"Takes a signal only if the AI score is at least {L['min_score']:g}. Position size = normal size "
                f"x (score / 10) x {L['size']:g}.")
    ws["A2"].font = _f(False, 10, MUTED)
    ws["A3"] = (f"Signals {st['signals']}  ·  Taken {st['taken']} ({st['open']} still open)  ·  Win rate "
                f"{st['win'] * 100:.0f}%  ·  Total P/L {_money(st['pnl'])}  ·  Avg R {st['avg_r']:+.2f}  ·  "
                f"Max drawdown {_money(-st['dd'])}  ·  Skipped {st['skipped']} (good skips {st['good']}, "
                f"missed winners {st['missed']})")
    ws["A3"].font = _f(True, 10)
    hr = 5
    for c, h in enumerate(HEAD, 1):
        cell = ws.cell(row=hr, column=c, value=h)
        cell.font, cell.fill = _f(True, 10, "FFFFFF"), _fill(NAVY)
        cell.alignment = Alignment(horizontal="center", vertical="center", wrap_text=True)
        ws.column_dimensions[get_column_letter(c)].width = WIDTHS[c - 1]
    ws.row_dimensions[hr].height = 28
    keys = ["n", "time", "sym", "side", "score", "decision", "qty", "entry", "sl", "tp", "outcome", "exit",
            "pnl", "r", "if_taken", "verdict", "why"]
    fmts = {"score": "0.0", "entry": "#,##0.00", "sl": "#,##0.00", "tp": "#,##0.00", "exit": "#,##0.00",
            "pnl": MONEY, "r": "+0.00;-0.00;0.00", "if_taken": MONEY}
    for i, r in enumerate(rows):
        for c, k in enumerate(keys, 1):
            cell = ws.cell(row=hr + 1 + i, column=c, value=r[k])
            cell.font, cell.border = _f(), BOX
            if k in fmts:
                cell.number_format = fmts[k]
            cell.alignment = Alignment(horizontal="left" if k in ("time", "why") else "center", vertical="center")
    ws.freeze_panes = ws.cell(row=hr + 1, column=1)
    if not rows:
        ws["A7"] = "No signals yet. Each entry signal that gets an AI score appears here."
        ws["A7"].font = _f(False, 10, MUTED)
        return
    last = hr + len(rows)
    ws.auto_filter.ref = f"A{hr}:{get_column_letter(len(HEAD))}{last}"

    def rng(col):
        return f"{col}{hr + 1}:{col}{last}"

    def txt(word, bg, fg):
        return CellIsRule(operator="equal", formula=[f'"{word}"'], fill=_fill(bg), font=Font(name=FONT, color=fg, bold=True))
    ws.conditional_formatting.add(rng("E"), ColorScaleRule(start_type="num", start_value=0, start_color="F8696B",
                                                           mid_type="num", mid_value=5, mid_color="FFEB84",
                                                           end_type="num", end_value=10, end_color="63BE7B"))
    for word, bg, fg in (("Taken", GREEN_BG, GREEN_FG), ("Skipped", GREY_BG, GREY_FG)):
        ws.conditional_formatting.add(rng("F"), txt(word, bg, fg))
    for word, bg, fg in (("Target", GREEN_BG, GREEN_FG), ("Stop", RED_BG, RED_FG),
                         ("Pending", AMBER_BG, AMBER_FG), ("Timeout", GREY_BG, GREY_FG)):
        ws.conditional_formatting.add(rng("K"), txt(word, bg, fg))
    for col in ("M", "O"):
        ws.conditional_formatting.add(rng(col), CellIsRule(operator="greaterThan", formula=["0"], fill=_fill(GREEN_BG),
                                                           font=Font(name=FONT, color=GREEN_FG, bold=True)))
        ws.conditional_formatting.add(rng(col), CellIsRule(operator="lessThan", formula=["0"], fill=_fill(RED_BG),
                                                           font=Font(name=FONT, color=RED_FG, bold=True)))
    ws.conditional_formatting.add(rng("N"), ColorScaleRule(start_type="num", start_value=-1, start_color="F8696B",
                                                           mid_type="num", mid_value=0, mid_color="FFFFFF",
                                                           end_type="num", end_value=2, end_color="63BE7B"))
    ws.conditional_formatting.add(rng("G"), DataBarRule(start_type="num", start_value=0, end_type="max",
                                                        color="8AB4FF", showValue=True))
    for word, bg, fg in (("Win", GREEN_BG, GREEN_FG), ("Good skip", GREEN_BG, GREEN_FG), ("Loss", RED_BG, RED_FG),
                         ("Missed win", "FCE4D6", "974706"), ("Open", AMBER_BG, AMBER_FG), ("Pending", AMBER_BG, AMBER_FG)):
        ws.conditional_formatting.add(rng("P"), txt(word, bg, fg))


# ---------------- main dashboard ----------------
def _style_chart(ch, title, w=13.0, h=7.6):
    ch.title = title
    ch.width, ch.height = w, h
    ch.roundedCorners = False
    ch.title.overlay = False
    if ch.legend is not None:
        ch.legend.overlay = False
        ch.legend.position = "b"
    ch.x_axis.delete = False
    ch.y_axis.delete = False
    ch.visible_cells_only = False


def _color_points(series, keys):
    for i, k in enumerate(keys):
        pt = DataPoint(idx=i)
        pt.graphicalProperties.solidFill = COLORS[k]
        series.dPt.append(pt)


def _bar(ws, title, col, hdr, first, last, keys, number_format, cats_col, ymax=None, labels=True):
    bc = BarChart()
    bc.type = "col"
    bc.add_data(Reference(ws, min_col=col, min_row=hdr, max_row=last), titles_from_data=True)
    bc.set_categories(Reference(ws, min_col=cats_col, min_row=first, max_row=last))
    _style_chart(bc, title)
    bc.legend = None
    bc.y_axis.number_format = number_format
    if ymax is not None:
        bc.y_axis.scaling.max, bc.y_axis.scaling.min = ymax, 0
    _color_points(bc.series[0], keys)
    if labels:
        bc.dataLabels = DataLabelList()
        bc.dataLabels.showVal = True
        bc.dataLabels.showSerName = bc.dataLabels.showCatName = bc.dataLabels.showLegendKey = False
        bc.dataLabels.showPercent = False
        bc.dataLabels.numFmt = number_format
    bc.gapWidth = 60
    return bc


def _write_dashboard(ws, sigs, per_level, stats, live_key):
    ws.sheet_view.showGridLines = False
    ws.sheet_properties.tabColor = NAVY
    ws.print_area = "A1:K49"
    ws.page_setup.orientation = "landscape"
    ws.sheet_properties.pageSetUpPr.fitToPage = True
    ws.page_setup.fitToWidth, ws.page_setup.fitToHeight = 1, 1
    ws.column_dimensions["A"].width = 17
    for c in range(2, 10):
        ws.column_dimensions[get_column_letter(c)].width = 13
    resolved = sum(1 for s in sigs if s["status"] == "resolved")
    ws["A1"] = "BAO Bot  ·  Risk level comparison"
    ws["A1"].font = _f(True, 18, NAVY)
    ws["A2"] = (f"Updated {datetime.now(timezone.utc).strftime('%Y-%m-%d %H:%M')} UTC  ·  {len(sigs)} signals "
                f"({resolved} finished, {len(sigs) - resolved} still open)  ·  Live level: "
                f"{ai_score.BY_KEY[live_key]['name']}")
    ws["A2"].font = _f(False, 10, MUTED)

    # key numbers
    heads = ["Level", "Risk averseness", "Trades taken", "Win rate", "Total P/L", "Avg R", "Max drawdown",
             "Skipped", "Good skips"]
    for c, h in enumerate(heads, 1):
        cell = ws.cell(row=4, column=c, value=h)
        cell.font, cell.fill = _f(True, 10, "FFFFFF"), _fill(NAVY)
        cell.alignment = Alignment(horizontal="center", vertical="center", wrap_text=True)
    ws.row_dimensions[4].height = 28
    for i, L in enumerate(ai_score.LEVELS):
        st, r = stats[i], 5 + i
        vals = [L["name"] + (" ★" if L["key"] == live_key else ""), L["aversion"], st["taken"], st["win"], st["pnl"],
                st["avg_r"], -st["dd"], st["skipped"], st["good"]]
        for c, v in enumerate(vals, 1):
            cell = ws.cell(row=r, column=c, value=v)
            cell.font, cell.border = _f(c == 1), BOX
            cell.alignment = Alignment(horizontal="left" if c == 1 else "center", vertical="center")
        ws.cell(row=r, column=1).fill = _fill(COLORS[L["key"]])
        ws.cell(row=r, column=1).font = _f(True, 10, "FFFFFF")
        ws.cell(row=r, column=4).number_format = "0%"
        ws.cell(row=r, column=5).number_format = MONEY
        ws.cell(row=r, column=6).number_format = "+0.00;-0.00;0.00"
        ws.cell(row=r, column=7).number_format = MONEY
    ws.conditional_formatting.add("E5:E8", CellIsRule(operator="greaterThan", formula=["0"], fill=_fill(GREEN_BG),
                                                      font=Font(name=FONT, color=GREEN_FG, bold=True)))
    ws.conditional_formatting.add("E5:E8", CellIsRule(operator="lessThan", formula=["0"], fill=_fill(RED_BG),
                                                      font=Font(name=FONT, color=RED_FG, bold=True)))
    ws.conditional_formatting.add("D5:D8", ColorScaleRule(start_type="num", start_value=0, start_color="F8696B",
                                                          mid_type="num", mid_value=0.5, mid_color="FFEB84",
                                                          end_type="num", end_value=1, end_color="63BE7B"))
    ws.conditional_formatting.add("F5:F8", ColorScaleRule(start_type="num", start_value=-1, start_color="F8696B",
                                                          mid_type="num", mid_value=0, mid_color="FFFFFF",
                                                          end_type="num", end_value=1, end_color="63BE7B"))

    # one-sentence takeaways
    ws["A10"] = "Takeaway for each level"
    ws["A10"].font = _f(True, 12, NAVY)
    for i, L in enumerate(ai_score.LEVELS):
        r = 11 + i
        ws.cell(row=r, column=1, value=L["name"]).font = _f(True, 10, "FFFFFF")
        ws.cell(row=r, column=1).fill = _fill(COLORS[L["key"]])
        ws.cell(row=r, column=1).alignment = Alignment(vertical="center")
        ws.cell(row=r, column=2, value=_takeaway(L, stats[i], stats)).font = _f()
        ws.merge_cells(start_row=r, start_column=2, end_row=r, end_column=9)
        ws.cell(row=r, column=2).alignment = Alignment(wrap_text=True, vertical="center")
        ws.row_dimensions[r].height = 32
    ws["A15"] = ("Fewer than about 30 finished trades per level is mostly noise. Results are simulated from price "
                 "history (fills at the alert price), so treat them as a guide.")
    ws["A15"].font = _f(False, 9, MUTED)

    # chart data (far to the right, feeds the graphs)
    c0 = 26
    ws.cell(row=1, column=c0, value="Chart data (feeds the graphs, safe to ignore)").font = _f(True, 9, MUTED)
    order = sorted((i for i, s in enumerate(sigs) if s["status"] == "resolved"), key=lambda i: sigs[i]["closed_utc"])
    hdr = 3
    for j, h in enumerate(["Finished signal #", "Closed (UTC)"] + [L["name"] for L in ai_score.LEVELS]):
        ws.cell(row=hdr, column=c0 + j, value=h).font = _f(True, 9, MUTED)
    cum = [0.0] * len(ai_score.LEVELS)
    ws.cell(row=hdr + 1, column=c0, value=0)
    for j in range(len(cum)):
        ws.cell(row=hdr + 1, column=c0 + 2 + j, value=0)
    for n, idx in enumerate(order, 1):
        ws.cell(row=hdr + 1 + n, column=c0, value=n)
        ws.cell(row=hdr + 1 + n, column=c0 + 1, value=sigs[idx]["closed_utc"])
        for j in range(len(cum)):
            rr = per_level[j][idx]
            cum[j] += rr["pnl"] if rr["pnl"] is not None else 0.0
            ws.cell(row=hdr + 1 + n, column=c0 + 2 + j, value=round(cum[j], 2))
    last_line = hdr + 1 + len(order)
    b0 = c0 + 8
    for j, h in enumerate(["Level", "Total P/L", "Win rate", "Good skips", "Missed winners"]):
        ws.cell(row=hdr, column=b0 + j, value=h).font = _f(True, 9, MUTED)
    for i, L in enumerate(ai_score.LEVELS):
        st = stats[i]
        for j, v in enumerate([L["name"], st["pnl"], round(st["win"], 2), st["good"], st["missed"]]):
            cell = ws.cell(row=hdr + 1 + i, column=b0 + j, value=v)
            if j == 1:
                cell.number_format = "$#,##0"
            elif j == 2:
                cell.number_format = "0%"
    keys = [L["key"] for L in ai_score.LEVELS]
    b_first, b_last = hdr + 1, hdr + len(keys)

    if not order:
        ws["A17"] = ("No finished signals yet. Graphs appear once a signal's stop or target has been hit "
                     "(the Signals tab of your Google Sheet fills in as signals arrive).")
        ws["A17"].font = _f(False, 11, MUTED)
        return

    lc = LineChart()
    lc.add_data(Reference(ws, min_col=c0 + 2, max_col=c0 + 5, min_row=hdr, max_row=last_line), titles_from_data=True)
    lc.set_categories(Reference(ws, min_col=c0, min_row=hdr + 1, max_row=last_line))
    _style_chart(lc, "Cumulative profit by risk level")
    lc.y_axis.number_format = '$#,##0'
    lc.x_axis.title, lc.y_axis.title = "Finished signals", "Profit ($)"
    lc.x_axis.title.overlay = lc.y_axis.title.overlay = False
    for s, k in zip(lc.series, keys):
        s.graphicalProperties.line.solidFill = COLORS[k]
        s.graphicalProperties.line.width = 28575
        s.marker.symbol = "none"
        s.smooth = False
    ws.add_chart(lc, "A17")
    ws.add_chart(_bar(ws, "Total profit by level", b0 + 1, hdr, b_first, b_last, keys, '$#,##0', b0), "F17")
    ws.add_chart(_bar(ws, "Win rate by level", b0 + 2, hdr, b_first, b_last, keys, '0%', b0, ymax=1), "A33")
    sb = BarChart()
    sb.type, sb.grouping, sb.overlap = "col", "stacked", 100
    sb.add_data(Reference(ws, min_col=b0 + 3, max_col=b0 + 4, min_row=hdr, max_row=b_last), titles_from_data=True)
    sb.set_categories(Reference(ws, min_col=b0, min_row=b_first, max_row=b_last))
    _style_chart(sb, "Skipped trades: good skips vs missed winners")
    sb.series[0].graphicalProperties.solidFill = "2DBE8A"
    sb.series[1].graphicalProperties.solidFill = "F28C28"
    sb.y_axis.number_format = "0"
    sb.gapWidth = 60
    ws.add_chart(sb, "F33")

def _write_trades(ws):
    """Real trades (from journal.py) with the sector each one was sized by, plus a by-sector summary."""
    ws.title = "Real trades"
    ws.sheet_properties.tabColor = "17A398"
    ws.sheet_view.showGridLines = False
    ws["A1"] = "Real trades  ·  by sector"
    ws["A1"].font = _f(True, 16, NAVY)
    ws["A2"] = ("Sector = the sector ETF the stock was matched to when the trade was sized. The note shows that "
                "ETF's recent move and whether the trade went with or against it.")
    ws["A2"].font = _f(False, 10, MUTED)



def build():
    """The finished workbook as bytes."""
    wb = Workbook()
    if sim.MODE == "off":
        _write_trades(wb.active)                  # simulation switched off: real trades only
    else:
        sim.reload()
        sigs = [s for s in sim.snapshot()
                if s.get("score") is not None and s.get("price") is not None and s.get("sl") is not None]
        live_key = ai_score.tune["level"]
        per_level = [_level_rows(sigs, L) for L in ai_score.LEVELS]
        stats = [_stats(rows) for rows in per_level]
        ws = wb.active
        ws.title = "Main Dashboard"
        _write_dashboard(ws, sigs, per_level, stats, live_key)
        for L, rows, st in zip(ai_score.LEVELS, per_level, stats):
            _write_level(wb, L, rows, st, L["key"] == live_key)
        _write_trades(wb.create_sheet("Real trades"))
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()
