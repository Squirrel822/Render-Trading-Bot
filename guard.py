"""Background safety checks.

  * Circuit breaker: after MAX_LOSS_STREAK losing trades in a row on the same day (default 5), trading is
    paused and you get a problem notification. It resumes by itself at the next market open, unless you had
    paused it yourself. Open positions are not touched: they keep their stops, and the end-of-day exit still runs.
  * Restart notice: a notification shortly after the service starts.
  * Silence warning: a problem notification when no TradingView alert has arrived for ALERT_SILENCE_HOURS
    (default 2) during market hours.
"""
import os, time, logging, threading
from datetime import datetime, timedelta, timezone
import journal
import notify

try:
    from zoneinfo import ZoneInfo
    NY = ZoneInfo("America/New_York")
except Exception:
    NY = timezone(timedelta(hours=-5))

log = logging.getLogger("bot")

MAX_LOSSES = int(os.environ.get("MAX_LOSS_STREAK", "5"))           # 0 turns the breaker off
SILENCE_H  = float(os.environ.get("ALERT_SILENCE_HOURS", "2"))     # 0 turns the silence warning off

_client, _state = None, None
_last_alert = 0.0
_started = False


def heard():
    """Call for every webhook that passed the passphrase check."""
    global _last_alert
    _last_alert = time.time()


def _day(s):
    try:
        return datetime.strptime(str(s), "%Y-%m-%d %H:%M:%S").replace(tzinfo=timezone.utc).astimezone(NY).date()
    except ValueError:
        return None


def loss_streak(day):
    """Losing trades in a row among the trades closed on this (New York) day, counting back from the latest."""
    n = 0
    for t in reversed([t for t in journal.closed() if _day(t.get("closed_utc")) == day]):
        if t["pnl"] >= 0:
            break
        n += 1
    return n


def _loop():
    was_open, session_start = False, 0.0
    tripped_day = None      # day the breaker last fired
    paused_day = None       # day the breaker paused trading (stays None if you had already paused it)
    warned_at = 0.0
    while True:
        time.sleep(30)
        try:
            clock = _client.get_clock()
            today = clock.timestamp.astimezone(NY).date()

            # market just opened (or the service just started during market hours)
            if clock.is_open and not was_open:
                session_start, warned_at = time.time(), 0.0
                if paused_day and today > paused_day:
                    if not _state["enabled"]:
                        _state["enabled"] = True
                        log.warning("Circuit breaker: new trading day, trading RESUMED")
                        notify.notify("New trading day: the losing-streak pause is over, trading is back on.")
                    paused_day = None
            was_open = clock.is_open

            # circuit breaker
            if MAX_LOSSES > 0 and tripped_day != today:
                n = loss_streak(today)
                if n >= MAX_LOSSES:
                    tripped_day = today
                    if _state["enabled"]:
                        _state["enabled"] = False
                        paused_day = today
                        log.warning("Circuit breaker: %d losing trades in a row today, trading PAUSED until the "
                                    "next market open", n)
                        notify.notify(f"Trading paused: {n} losing trades in a row today. It resumes by itself at "
                                      f"the next market open, or press Resume on the dashboard.", problem=True)

            # alerts stopped arriving
            if SILENCE_H > 0 and clock.is_open:
                if warned_at and _last_alert > warned_at:
                    warned_at = 0.0                     # alerts are back: arm the warning again
                quiet = time.time() - max(_last_alert, session_start)
                if not warned_at and quiet > SILENCE_H * 3600:
                    warned_at = time.time()
                    log.warning("No TradingView alert for %.1f h during market hours", quiet / 3600)
                    notify.notify(f"No TradingView alert for {quiet / 3600:.1f} h during market hours. "
                                  f"Check that your alerts are still active.", problem=True)
        except Exception as e:
            log.info("guard: check skipped (%s)", e)


def init(client, state):
    """state is dashboard.state (the pause switch)."""
    global _client, _state, _started
    if _started:
        return
    _started = True
    _client, _state = client, state
    threading.Thread(target=_loop, daemon=True, name="guard").start()
    # wait a little so phones saved in the Sheet are loaded before the notice goes out
    t = threading.Timer(45, notify.notify, args=(
        "Bot restarted. Trades, signals and AI decisions reload from your Sheet. Dashboard settings "
        "(risk level, pause, notification mode) are back to their Render defaults.",))
    t.daemon = True
    t.start()
