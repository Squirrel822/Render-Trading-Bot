"""Login-protected dashboard for the trading bot.
Public routes : /health (uptime pings), /webhook (still guarded by the webhook passphrase, lives in app.py)
Private routes: /  /login  /logout  /toggle  (everything else)
"""
import os, hmac, time, logging, secrets
from collections import deque
from datetime import datetime, timezone
from functools import wraps
from flask import request, session, redirect, url_for, render_template_string, Response
from alpaca.trading.requests import GetOrdersRequest
from alpaca.trading.enums import QueryOrderStatus
import ai_score
import notify
import webpush
import journal
import xlsx_report


log = logging.getLogger("bot")

DASH_USER = os.environ.get("DASH_USER", "")
DASH_PASSWORD = os.environ.get("DASH_PASSWORD", "")

# Shared with app.py: the pause switch and the activity feed
state = {"enabled": os.environ.get("TRADING_ENABLED", "true").lower() == "true"}
events = deque(maxlen=60)
fails = {}  # ip -> (failed attempts, time of last failure)


class FeedHandler(logging.Handler):
    """Copies every log line from the bot into the dashboard's activity feed."""
    def emit(self, record):
        ts = datetime.now(timezone.utc).strftime("%b %d %H:%M:%S")
        events.appendleft((ts, record.levelname, record.getMessage()))


def _b(s):
    return str(s).encode("utf-8")


def _ip():
    return request.headers.get("X-Forwarded-For", request.remote_addr or "?").split(",")[0].strip()


def _locked(ip):
    n, t = fails.get(ip, (0, 0))
    if n and time.time() - t > 900:
        fails.pop(ip, None)
        return False
    return n >= 5


def login_required(f):
    @wraps(f)
    def wrapper(*a, **kw):
        if not session.get("ok"):
            return redirect(url_for("login"))
        return f(*a, **kw)
    return wrapper


CSS = """
:root{--bg:#101826;--panel:#172131;--line:#25324a;--text:#e8edf5;--mute:#8d9bb0;
--gain:#2dd4bf;--loss:#ff6b6b;--amber:#f5b942}
*{box-sizing:border-box}
body{margin:0;background:var(--bg);color:var(--text);font:15px/1.5 system-ui,-apple-system,"Segoe UI",sans-serif}
.wrap{max-width:1080px;margin:0 auto;padding:24px 18px 48px}
header{display:flex;justify-content:space-between;align-items:center;gap:14px;flex-wrap:wrap;margin-bottom:26px}
h1{font-size:19px;margin:0;font-weight:650;letter-spacing:.01em}
h1 span{color:var(--amber)}
h2{font-size:15px;margin:0 0 10px;font-weight:600}
.row{display:flex;align-items:center;gap:10px;flex-wrap:wrap}
.row form{margin:0}
.status{padding:4px 12px;border-radius:999px;font-size:13px;font-weight:600}
.on{background:#2dd4bf22;color:var(--gain)}.off{background:#ff6b6b22;color:var(--loss)}
.hero{margin-bottom:22px}
.hero .big{font-size:44px;font-weight:700;font-variant-numeric:tabular-nums;line-height:1.1}
.hero .sub{color:var(--mute);margin-top:4px}
.stats{display:grid;grid-template-columns:repeat(auto-fit,minmax(170px,1fr));gap:12px;margin-bottom:22px}
.stat{border-left:3px solid var(--line);padding:2px 0 2px 12px}
.stat b{display:block;font-size:20px;font-variant-numeric:tabular-nums}
.stat span{color:var(--mute);font-size:13px}
.panel{background:var(--panel);border-radius:10px;padding:16px 18px;margin-bottom:18px}
.scroll{overflow-x:auto}
table{width:100%;border-collapse:collapse;font-variant-numeric:tabular-nums}
th,td{text-align:left;padding:8px 10px 8px 0;border-bottom:1px solid var(--line);white-space:nowrap}
th{color:var(--mute);font-weight:500;font-size:13px}
tr:last-child td{border-bottom:0}
.up{color:var(--gain)}.dn{color:var(--loss)}.mute{color:var(--mute)}
.empty{color:var(--mute);padding:6px 0}
.feed{max-height:320px;overflow:auto;font-size:13px}
.feed div{padding:4px 0;border-bottom:1px solid var(--line)}
.feed time{color:var(--mute);margin-right:10px}
.feed .WARNING{color:var(--amber)}.feed .ERROR{color:var(--loss)}
.aiinfo{color:var(--mute);font-size:13px;margin-bottom:10px}
.why{white-space:normal;color:var(--mute);font-size:13px;padding-top:0}
.ai tr.main td{border-bottom:0;padding-bottom:2px}
button,input{font:inherit;border-radius:8px;border:1px solid var(--line);background:var(--bg);color:var(--text);padding:9px 14px}
button{cursor:pointer}button:hover{border-color:var(--amber)}
button:focus-visible,input:focus-visible{outline:2px solid var(--amber);outline-offset:2px}
button.main{background:var(--amber);color:#1b1405;border-color:var(--amber);font-weight:650}
button.danger{border-color:var(--loss);color:var(--loss)}
a.gear{font-size:20px;line-height:1;padding:7px 11px;border:1px solid var(--line);border-radius:8px;color:var(--text);text-decoration:none}a.gear:hover{border-color:var(--amber)}
button.mini{padding:4px 10px;font-size:12px}
.login{min-height:100vh;display:grid;place-items:center;padding:18px}
.login form{width:100%;max-width:340px;background:var(--panel);padding:28px;border-radius:12px;display:grid;gap:12px}
.login h1{font-size:22px}
.login p{margin:0;color:var(--mute)}
"""

LOGIN = """<!doctype html><html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><meta name="robots" content="noindex">
<link rel="manifest" href="/manifest.webmanifest"><link rel="apple-touch-icon" href="/apple-touch-icon.png">
<meta name="theme-color" content="#101826"><meta name="mobile-web-app-capable" content="yes">
<meta name="apple-mobile-web-app-capable" content="yes"><meta name="apple-mobile-web-app-title" content="BAO Bot">
<title>Sign in</title><style>{{ css|safe }}</style></head><body>
<div class="login"><form method="post">
<h1><span>三只松鼠</span> BAO Bot</h1>
<p>Sign in to see your trades.</p>
{% if msg %}<div class="dn">{{ msg }}</div>{% endif %}
<input name="username" placeholder="Username" autocomplete="username" required autofocus>
<input name="password" type="password" placeholder="Password" autocomplete="current-password" required>
<button class="main">Sign in</button>
</form></div></body></html>"""

DASH = """<!doctype html><html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><meta name="robots" content="noindex">
<link rel="manifest" href="/manifest.webmanifest"><link rel="apple-touch-icon" href="/apple-touch-icon.png">
<meta name="theme-color" content="#101826"><meta name="mobile-web-app-capable" content="yes">
<meta name="apple-mobile-web-app-capable" content="yes"><meta name="apple-mobile-web-app-title" content="BAO Bot">
<script>
window.__open=0;
setInterval(function(){ if(!window.__open && !document.hidden){ location.reload(); } },30000);
function toggleChart(id,btn){
  var box=document.getElementById('ch-'+id);
  if(!box.hidden){ box.hidden=true; btn.textContent='Show Image'; window.__open--; return; }
  box.hidden=false; btn.textContent='Hide Image'; window.__open++;
  if(!box.dataset.loaded){
    box.textContent='Loading...';
    fetch('/aichart/'+id,{credentials:'same-origin'})
      .then(function(r){ return r.ok ? r.text() : Promise.reject(); })
      .then(function(t){ box.innerHTML=t; box.dataset.loaded='1'; })
      .catch(function(){ box.textContent='Chart not available (the service may have restarted).'; });
  }
}
</script>
<title>BAO Bot</title><style>{{ css|safe }}</style></head><body>
<div class="wrap">
<header>
  <h1><span>三只松鼠</span> BAO Bot</h1>
  <div class="row">
    <span class="status {{ 'on' if enabled else 'off' }}">{{ 'Trading on' if enabled else 'Trading paused' }}</span>
    <form method="post" action="/toggle"><button>{{ 'Pause trading' if enabled else 'Resume trading' }}</button></form>
    <a class="gear" href="/settings" aria-label="Settings" title="Settings">&#9881;&#xFE0E;</a>
  </div>
</header>

{% if err %}<div class="panel dn">Could not reach Alpaca: {{ err }}</div>{% endif %}

{% if acct %}
<section class="hero">
  <div class="big">${{ '{:,.2f}'.format(acct.equity) }}</div>
  <div class="sub">Account value today
    <span class="{{ 'up' if acct.day >= 0 else 'dn' }}">{{ '{:+,.2f}'.format(acct.day) }} ({{ '{:+.2f}'.format(acct.day_pct) }}%)</span></div>
</section>
<section class="stats">
  <div class="stat"><b>${{ '{:,.2f}'.format(acct.bp) }}</b><span>Buying power</span></div>
  <div class="stat"><b>${{ '{:,.2f}'.format(acct.cash) }}</b><span>Cash</span></div>
  <div class="stat"><b>{{ positions|length }}</b><span>Open positions</span></div>
</section>
{% endif %}

<section class="panel"><h2>Open positions</h2>
{% if positions %}<div class="scroll"><table>
<tr><th>Symbol</th><th>Side</th><th>Shares</th><th>Entry</th><th>Price</th><th>Profit / loss</th></tr>
{% for p in positions %}<tr><td><b>{{ p.sym }}</b></td><td>{{ p.side }}</td><td>{{ p.qty }}</td>
<td>{{ '{:,.2f}'.format(p.entry) }}</td><td>{{ '{:,.2f}'.format(p.px) }}</td>
<td class="{{ 'up' if p.pl >= 0 else 'dn' }}">{{ '{:+,.2f}'.format(p.pl) }} ({{ '{:+.2f}'.format(p.plpc) }}%)</td></tr>{% endfor %}
</table></div>{% else %}<div class="empty">No open positions. The next signal will show up here.</div>{% endif %}
</section>

<section class="panel"><h2>Sector Decisions</h2>
<div class="aiinfo">{{ ai_info }}</div>
{% if ai %}<div class="scroll"><table class="ai">
<tr><th>Time (UTC)</th><th>Symbol</th><th>Side</th><th>Sector Score</th><th>Size</th><th>Shares</th><th>Result</th></tr>
{% for a in ai %}<tr class="main"><td class="mute">{{ a.t }}</td><td><b>{{ a.sym }}</b></td><td>{{ a.side }}</td>
<td class="{{ 'up' if a.score is not none and a.score >= 7 else ('dn' if a.score is not none and a.score < 4 else '') }}">{% if a.score is not none %}{{ '%.1f'|format(a.score) }} / 10{% else %}–{% endif %}</td>
<td>{% if a.mult is not none %}x{{ '%.2f'|format(a.mult) }}{% if not a.applied %} <span class="mute">(not applied)</span>{% endif %}{% else %}–{% endif %}</td>
<td>{{ a.qty if a.qty is not none else '–' }}</td>
<td>{{ a.result }}</td></tr>
<tr><td colspan="7" class="why">{{ a.reason }}{% if a.error %} · error: {{ a.error }}{% endif %}
{% if a.rid %}<div style="margin-top:6px"><button type="button" class="mini" onclick="toggleChart('{{ a.rid }}', this)">Show Image</button><div id="ch-{{ a.rid }}" hidden style="margin-top:8px"></div></div>{% endif %}</td></tr>{% endfor %}
</table></div>{% else %}<div class="empty">No Sector decisions yet. One appears here each time an entry signal arrives.</div>{% endif %}
</section>

<section class="panel"><h2>Recent orders</h2>
{% if orders %}<div class="scroll"><table>
<tr><th>Time (UTC)</th><th>Symbol</th><th>Side</th><th>Shares</th><th>Status</th></tr>
{% for o in orders %}<tr><td class="mute">{{ o.t }}</td><td><b>{{ o.sym }}</b></td><td>{{ o.side }}</td><td>{{ o.qty }}</td><td>{{ o.status }}</td></tr>{% endfor %}
</table></div>{% else %}<div class="empty">No orders yet.</div>{% endif %}
</section>

<section class="panel"><h2>Bot activity</h2>
<div class="feed">{% for t, lvl, msg in events %}<div class="{{ lvl }}"><time>{{ t }}</time>{{ msg }}</div>
{% else %}<div class="empty">Nothing yet. Activity appears here when an alert arrives.</div>{% endfor %}</div>
</section>
<div class="mute">This page refreshes every 30 seconds. Sector decisions are kept in memory and clear when the service restarts.</div>
</div>
<script>
/* Quietly re-registers this phone for push every time the dashboard opens (needed after a Render restart). */
(function(){
  if (!('serviceWorker' in navigator) || !('PushManager' in window) || !('Notification' in window)) { return; }
  if (Notification.permission !== 'granted') { return; }
  navigator.serviceWorker.register('/sw.js')
    .then(function(){ return navigator.serviceWorker.ready; })
    .then(function(reg){ return reg.pushManager.getSubscription(); })
    .then(function(sub){
      if (sub) { return fetch('/push/subscribe', {method:'POST', headers:{'Content-Type':'application/json'}, credentials:'same-origin', body: JSON.stringify(sub.toJSON())}); }
    })
    .catch(function(){});
})();
</script>
</body></html>"""

SETTINGS = """<!doctype html><html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><meta name="robots" content="noindex">
<link rel="manifest" href="/manifest.webmanifest"><link rel="apple-touch-icon" href="/apple-touch-icon.png">
<meta name="theme-color" content="#101826"><meta name="mobile-web-app-capable" content="yes">
<meta name="apple-mobile-web-app-capable" content="yes"><meta name="apple-mobile-web-app-title" content="BAO Bot">
<title>Settings</title><style>{{ css|safe }}</style></head><body>
{% macro stats(rows, label) %}
<div class="scroll"><table>
<tr><th>{{ label }}</th><th>Trades</th><th>Win rate</th><th>Total P/L</th><th>Avg R</th></tr>
{% for g in rows %}<tr><td>{{ g.name }}</td><td>{{ g.n }}</td><td>{{ '%.0f'|format(g.win) }}%</td>
<td class="{{ 'up' if g.pnl >= 0 else 'dn' }}">{{ '{:+,.2f}'.format(g.pnl) }}</td>
<td>{{ '%+.2f'|format(g.avg_r) if g.avg_r is not none else '–' }}</td></tr>{% endfor %}
</table></div>
{% endmacro %}
<div class="wrap">
<header>
  <h1><span>三只松鼠</span> Settings</h1>
  <a href="/"><button type="button">Back to dashboard</button></a>
</header>

<section class="panel"><h2>Account</h2>
<div class="row">
  <form method="post" action="/panic" onsubmit="return confirm('Close ALL positions, cancel all orders and pause trading?')"><button class="danger">Panic: close all</button></form>
  <form method="post" action="/logout"><button>Log out</button></form>
</div>
</section>

<section class="panel"><h2>AI risk level</h2>
<div class="aiinfo">{{ ai_info }}</div>
<div class="row">
{% for L in levels %}<form method="post" action="/ai"><input type="hidden" name="preset" value="{{ L.key }}"><button class="{{ 'main' if tune.level == L.key else '' }}">{{ L.name }}</button></form>{% endfor %}
</div>
<div class="scroll" style="margin-top:12px"><table>
<tr><th>Level</th><th>Risk averseness</th><th>Min Sector Score</th><th>Position size</th></tr>
{% for L in levels %}<tr><td>{{ L.name }}</td><td>{{ L.aversion }}</td><td>{{ '%g'|format(L.min_score) }}</td><td>x{{ '%.2f'|format(L.size) }}</td></tr>{% endfor %}
</table></div>
<form method="post" action="/ai" class="row" style="margin-top:12px">
  <input name="note" value="{{ tune.note }}" placeholder="Note to the AI (optional, applies to all four levels)" maxlength="300" style="flex:1;min-width:220px">
  <button class="main">Save note</button>
</form>
</section>

<section class="panel"><h2>Phone notifications</h2>
<div class="aiinfo">{{ nt.text }}{% if nt.push_text %} · {{ nt.push_text }}{% endif %}</div>
{% if nt.configured %}
<div class="row">
  <form method="post" action="/notify"><input type="hidden" name="mode" value="all"><button class="{{ 'main' if nt.mode == 'all' else '' }}">All events</button></form>
  <form method="post" action="/notify"><input type="hidden" name="mode" value="errors"><button class="{{ 'main' if nt.mode == 'errors' else '' }}">Problems only</button></form>
  <form method="post" action="/notify"><input type="hidden" name="mode" value="off"><button class="{{ 'main' if nt.mode == 'off' else '' }}">Off</button></form>
</div>
<div class="row" style="margin-top:10px">
  <form method="post" action="/notify"><input type="hidden" name="mute" value="1"><button>Mute 1 h</button></form>
  <form method="post" action="/notify"><input type="hidden" name="mute" value="4"><button>Mute 4 h</button></form>
  <form method="post" action="/notify"><input type="hidden" name="mute" value="0"><button>Unmute</button></form>
  <form method="post" action="/notify"><input type="hidden" name="test" value="1"><button>Send test</button></form>
</div>
{% endif %}
{% if nt.push_ready %}
<div class="row" style="margin-top:12px"><button id="pushbtn" type="button">Enable on this phone</button><span id="pushmsg" class="mute"></span></div>
<script>
(function(){
  var KEY = "{{ push_key }}";
  var btn = document.getElementById('pushbtn'), msg = document.getElementById('pushmsg');
  if (!btn) { return; }
  function say(t) { msg.textContent = t || ''; }
  if (!('serviceWorker' in navigator) || !('PushManager' in window) || !('Notification' in window)) {
    btn.style.display = 'none';
    say('This browser cannot receive push. On an iPhone, open the dashboard from its Home Screen icon (iOS 16.4 or newer).');
    return;
  }
  function b64(s) {
    var p = '='.repeat((4 - s.length % 4) % 4), b = (s + p).replace(/-/g, '+').replace(/_/g, '/');
    var r = atob(b), a = new Uint8Array(r.length);
    for (var i = 0; i < r.length; i++) { a[i] = r.charCodeAt(i); }
    return a;
  }
  function post(url, body) {
    return fetch(url, {method: 'POST', headers: {'Content-Type': 'application/json'}, credentials: 'same-origin', body: JSON.stringify(body)});
  }
  async function refresh() {
    var reg = await navigator.serviceWorker.ready;
    var sub = await reg.pushManager.getSubscription();
    if (sub && Notification.permission === 'granted') {
      await post('/push/subscribe', sub.toJSON());
      btn.textContent = 'Turn off on this phone'; btn.dataset.on = '1'; say('On for this phone.');
    } else {
      btn.textContent = 'Enable on this phone'; btn.dataset.on = '0';
      say(Notification.permission === 'denied' ? 'Blocked in your phone settings for this app.' : '');
    }
  }
  btn.addEventListener('click', async function() {
    try {
      if (btn.dataset.on === '1') {
        var reg0 = await navigator.serviceWorker.ready;
        var old = await reg0.pushManager.getSubscription();
        if (old) { await post('/push/unsubscribe', {endpoint: old.endpoint}); await old.unsubscribe(); }
        await refresh();
      } else {
        var perm = await Notification.requestPermission();
        if (perm !== 'granted') { say('Permission was not granted.'); return; }
        var reg = await navigator.serviceWorker.ready;
        var sub = await reg.pushManager.subscribe({userVisibleOnly: true, applicationServerKey: b64(KEY)});
        await post('/push/subscribe', sub.toJSON());
        await refresh();
      }
    } catch (e) { say('Problem: ' + e); }
  });
  navigator.serviceWorker.register('/sw.js').then(refresh).catch(function(e) { say('Setup problem: ' + e); });
})();
</script>
{% else %}
<div class="row" style="margin-top:12px"><a href="/push/setup"><button type="button">Set up app push</button></a></div>
{% endif %}
</section>

<section class="panel"><h2>Trade journal</h2>
<div class="row" style="margin-bottom:8px">
  <a href="/settings?m=pnl"><button type="button" class="{{ 'main' if metric == 'pnl' else '' }}">Profit ($)</button></a>
  <a href="/settings?m=r"><button type="button" class="{{ 'main' if metric == 'r' else '' }}">Risk units (R)</button></a>
  <a href="/journal.csv"><button type="button">Download CSV</button></a>
  <a href="/journal.xlsx"><button type="button">Download Excel</button></a>
</div>
{% if chart %}{{ chart|safe }}
<div class="aiinfo">Each line is one setting. The x-axis is the trade number within that setting.</div>
{% else %}<div class="empty">The chart appears once a setting has at least 2 closed trades.</div>{% endif %}
{% if by_preset %}<h2 style="margin-top:14px">By setting</h2>{{ stats(by_preset, 'Setting') }}{% endif %}
{% if by_score %}<h2 style="margin-top:14px">By Sector Score</h2>{{ stats(by_score, 'Sector Score') }}{% endif %}
{% if recent %}<h2 style="margin-top:14px">Latest closed trades</h2><div class="scroll"><table>
<tr><th>Closed (UTC)</th><th>Symbol</th><th>Side</th><th>Sector Score</th><th>Setting</th><th>Exit</th><th>P/L</th><th>R</th></tr>
{% for t in recent %}<tr><td class="mute">{{ t.closed_utc }}</td><td><b>{{ t.symbol }}</b></td><td>{{ t.side }}</td>
<td>{{ '%.1f'|format(t.score) if t.score is not none else '–' }}</td><td>{{ t.preset }}</td><td>{{ t.exit_reason }}</td>
<td class="{{ 'up' if t.pnl >= 0 else 'dn' }}">{{ '{:+,.2f}'.format(t.pnl) }}</td>
<td>{{ '%+.2f'|format(t.r) if t.r is not none else '–' }}</td></tr>{% endfor %}
</table></div>{% else %}<div class="empty">No closed trades yet. They appear here about a minute after an exit fills.</div>{% endif %}
</section>
</div></body></html>"""

def init(app, client):
    app.secret_key = os.environ.get("SECRET_KEY") or secrets.token_hex(32)
    app.config.update(SESSION_COOKIE_HTTPONLY=True, SESSION_COOKIE_SAMESITE="Lax",
                      SESSION_COOKIE_SECURE=True, PERMANENT_SESSION_LIFETIME=12 * 3600)
    log.addHandler(FeedHandler())
    notify.init()
    webpush.init(app, login_required, CSS)

    @app.after_request
    def headers(r):
        r.headers["X-Robots-Tag"] = "noindex"
        r.headers["X-Frame-Options"] = "DENY"
        if request.path != "/webhook":
            r.headers["Cache-Control"] = "no-store"
        return r

    @app.route("/health")
    def health():  # public: point cron-job.org here
        return "ok", 200

    @app.route("/login", methods=["GET", "POST"])
    def login():
        msg = ""
        if request.method == "POST":
            ip = _ip()
            if not DASH_USER or not DASH_PASSWORD:
                msg = "Login is not set up yet. Add DASH_USER and DASH_PASSWORD in Render."
            elif _locked(ip):
                msg = "Too many failed attempts. Try again in 15 minutes."
            else:
                u_ok = hmac.compare_digest(_b(request.form.get("username", "")), _b(DASH_USER))
                p_ok = hmac.compare_digest(_b(request.form.get("password", "")), _b(DASH_PASSWORD))
                if u_ok and p_ok:
                    fails.pop(ip, None)
                    session.clear()
                    session["ok"] = True
                    session.permanent = True
                    return redirect(url_for("home"))
                n, _ = fails.get(ip, (0, 0))
                fails[ip] = (n + 1, time.time())
                log.warning("Failed dashboard login from %s", ip)
                msg = "Wrong username or password."
        return render_template_string(LOGIN, css=CSS, msg=msg)

    @app.route("/logout", methods=["POST"])
    def logout():
        session.clear()
        return redirect(url_for("login"))

    @app.route("/toggle", methods=["POST"])
    @login_required
    def toggle():
        state["enabled"] = not state["enabled"]
        log.warning("Trading %s from dashboard", "RESUMED" if state["enabled"] else "PAUSED")
        return redirect(url_for("home"))

    @app.route("/ai", methods=["POST"])
    @login_required
    def ai_settings():
        f = request.form
        return redirect(url_for("settings"))
    
    @app.route("/panic", methods=["POST"])
    @login_required
    def panic():
        state["enabled"] = False          # stop new signals first
        try:
            res = client.close_all_positions(cancel_orders=True)
            msg = f"PANIC from dashboard: trading paused, close requested for {len(res)} position(s)"
            log.warning(msg)
            notify.notify(msg, problem=True)
        except Exception as e:
            log.error("PANIC from dashboard: trading paused but closing FAILED (%s). Check Alpaca now.", e)
        return redirect(url_for("home"))

    @app.route("/journal.csv")
    @login_required
    def journal_csv():
        return Response(journal.csv_text(), mimetype="text/csv", headers={"Content-Disposition": "attachment; filename=journal.csv"})
        def num(k):
            try:
                return float(f[k])
            except (KeyError, ValueError):
                return None
        ai_score.set_tune(preset=f.get("preset"), note=f.get("note"), min_score=num("min_score"), size=num("size"))
        log.warning("AI settings changed from dashboard: %s", ai_score.info())
        return redirect(url_for("home"))

    @app.route("/settings")
    @login_required
    def settings():
        metric = "r" if request.args.get("m") == "r" else "pnl"
        by_preset, by_score = journal.summary()
        return render_template_string(SETTINGS, css=CSS, nt=notify.info(), push_key=webpush.PUBLIC,
                                      tune=ai_score.tune, ai_info=ai_score.info(),
                                      chart=journal.chart_svg(metric), metric=metric, levels=ai_score.LEVELS,
                                      by_preset=by_preset, by_score=by_score, recent=journal.recent(10))
    @app.route("/notify", methods=["POST"])
    @login_required
    def notify_settings():
        f = request.form
        if f.get("mode"):
            notify.set_mode(f["mode"])
        if "mute" in f:
            try:
                notify.mute_for(float(f["mute"]))
            except ValueError:
                pass
        if f.get("test"):
            ok = notify.send_test()
            log.info("Test notification %s", "sent" if ok else "FAILED, check the ntfy topic or push setup")
        return redirect(url_for("settings"))

    
    @app.route("/journal.xlsx")
    @login_required
    def journal_xlsx():
        return Response(xlsx_report.build(),
                        mimetype="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                        headers={"Content-Disposition": "attachment; filename=bao-bot-report.xlsx"})

    @app.route("/aichart/<rid>")
    @login_required
    def ai_chart(rid):
        svg = ai_score.chart(rid)
        if not svg:
            return "", 404
        return Response(svg, mimetype="image/svg+xml")
    @app.route("/")
    @login_required
    def home():
        acct, positions, orders, err = None, [], [], None
        try:
            a = client.get_account()
            eq, last = float(a.equity), float(a.last_equity)
            acct = dict(equity=eq, day=eq - last, day_pct=(eq - last) / last * 100 if last else 0.0,
                        bp=float(a.buying_power), cash=float(a.cash))
            positions = [dict(sym=p.symbol, side=str(getattr(p.side, "value", p.side)), qty=p.qty,
                              entry=float(p.avg_entry_price), px=float(p.current_price),
                              pl=float(p.unrealized_pl), plpc=float(p.unrealized_plpc) * 100)
                         for p in client.get_all_positions()]
            orders = [dict(t=o.submitted_at.strftime("%b %d %H:%M") if o.submitted_at else "",
                           sym=o.symbol, side=str(getattr(o.side, "value", o.side)), qty=o.qty or "",
                           status=str(getattr(o.status, "value", o.status)))
                      for o in client.get_orders(GetOrdersRequest(status=QueryOrderStatus.ALL, limit=10))]
        except Exception as e:
            err = str(e)
        metric = "r" if request.args.get("m") == "r" else "pnl"
        by_preset, by_score = journal.summary()
        return render_template_string(DASH, css=CSS, acct=acct, positions=positions, orders=orders,
                                      err=err, enabled=state["enabled"], events=list(events),
                                      ai=list(ai_score.decisions), ai_info=ai_score.info())
