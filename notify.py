"""Phone notifications (web push to the dashboard app, and/or ntfy), with a dashboard switch and a mute timer.

Nothing here can block or break the bot: sends happen on a background timer thread and every
error is swallowed. Events that happen within a few seconds of each other are merged into ONE
notification, so a busy market open is one buzz, not thirty.

What gets sent:
  mode "all"    -> orders placed, positions closed, and problems
  mode "errors" -> problems only (failed jobs, a position that would not close)
  mode "off"    -> nothing
A mute timer silences everything until it runs out.
"""
import os, re, time, logging, threading
from datetime import datetime, timezone
import requests
import webpush

NTFY_LOG = logging.getLogger("notify")      # deliberately NOT under "bot", so it never loops back

TOPIC         = os.environ.get("NTFY_TOPIC", "").strip()
SERVER        = os.environ.get("NTFY_SERVER", "https://ntfy.sh").strip().rstrip("/")
TOKEN         = os.environ.get("NTFY_TOKEN", "").strip()
BATCH_SECONDS = float(os.environ.get("NOTIFY_BATCH_SECONDS", "15"))

MODES = ("all", "errors", "off")
state = {"mode": os.environ.get("NOTIFY_MODE", "all").strip().lower(), "muted_until": 0.0}
if state["mode"] not in MODES:
    state["mode"] = "all"

_lock = threading.Lock()
_pending = []      # list of (is_problem, text)
_timer = None
_installed = False


def configured():
    return bool(TOPIC) or webpush.configured()


def muted():
    return time.time() < state["muted_until"]


def set_mode(mode):
    if mode in MODES:
        state["mode"] = mode


def mute_for(hours):
    """Mute for N hours. 0 (or less) unmutes."""
    state["muted_until"] = time.time() + hours * 3600 if hours > 0 else 0.0


def info():
    """What the dashboard shows."""
    push_ready = webpush.configured()
    if not configured():
        return dict(configured=False, push_ready=False, mode=state["mode"], muted=False, push_text="",
                    text="Not set up yet. Use the setup link below to turn on phone notifications.")
    if state["mode"] == "off":
        text = "Notifications are OFF."
    elif muted():
        until = datetime.fromtimestamp(state["muted_until"], timezone.utc).strftime("%H:%M UTC")
        text = f"Muted until {until}."
    elif state["mode"] == "errors":
        text = "On: problems only."
    else:
        text = "On: orders, exits and problems."
    return dict(configured=True, push_ready=push_ready, mode=state["mode"], muted=muted(), text=text,
                push_text=("App push: " + webpush.status()) if push_ready else "")


def _post(title, body, priority="default", tags="chart_with_upwards_trend"):
    headers = {"Title": title, "Priority": priority, "Tags": tags}   # headers must stay plain ASCII
    if TOKEN:
        headers["Authorization"] = "Bearer " + TOKEN
    r = requests.post(f"{SERVER}/{TOPIC}", data=body.encode("utf-8"), headers=headers, timeout=10)
    r.raise_for_status()


def _deliver(title, body, problem):
    """Send to every channel that is set up. Never raises."""
    if TOPIC:
        try:
            _post(title, body, "high" if problem else "default", "warning" if problem else "chart_with_upwards_trend")
        except Exception as e:
            NTFY_LOG.warning("ntfy send failed: %s", e)
    try:
        webpush.send(title, body)
    except Exception as e:
        NTFY_LOG.warning("web push failed: %s", e)


def _flush():
    global _timer
    with _lock:
        items = list(_pending)
        _pending.clear()
        _timer = None
    if not items:
        return
    problem = any(p for p, _ in items)
    lines = [t for _, t in items]
    if len(lines) == 1:
        title, body = "BAO Bot", lines[0]
    else:
        title = f"BAO Bot: {len(lines)} updates"
        body = "\n".join(lines[:12]) + (f"\n+{len(lines) - 12} more" if len(lines) > 12 else "")
    _deliver(title, body, problem)


def notify(text, problem=False):
    """Queue a message. It goes out BATCH_SECONDS later, merged with anything else queued meanwhile."""
    global _timer
    if not configured() or state["mode"] == "off" or muted():
        return
    if state["mode"] == "errors" and not problem:
        return
    with _lock:
        _pending.append((problem, text))
        if _timer is None:
            _timer = threading.Timer(BATCH_SECONDS, _flush)
            _timer.daemon = True
            _timer.start()


def send_test():
    """Immediate test message to every channel. Ignores the mode and the mute, so you can check the setup."""
    if not configured():
        return False
    ok = False
    if TOPIC:
        try:
            _post("BAO Bot", "Test notification. If you can read this, push notifications work.")
            ok = True
        except Exception as e:
            NTFY_LOG.warning("ntfy test failed: %s", e)
    try:
        if webpush.send("BAO Bot", "Test notification. If you can read this, push notifications work."):
            ok = True
    except Exception as e:
        NTFY_LOG.warning("web push test failed: %s", e)
    return ok


class NotifyHandler(logging.Handler):
    """Watches the bot's log and turns the important lines into notifications."""
    _order = re.compile(r"ORDER SUBMITTED (\S+) (\S+) qty=(\S+)")

    def emit(self, record):
        try:
            msg = record.getMessage()
            if record.levelno >= logging.ERROR:
                notify("PROBLEM: " + msg[:220], problem=True)
                return
            m = self._order.search(msg)
            if m:
                notify(f"Order placed: {m.group(1)} {m.group(2)} x{m.group(3)}")
            elif msg.startswith("Flattened"):
                notify("Closed: " + msg.split(" ", 1)[1])
        except Exception:
            pass


def init():
    """Hook into the bot's log (once)."""
    global _installed
    if not _installed:
        logging.getLogger("bot").addHandler(NotifyHandler())
        _installed = True
