"""
Live connection registry for the event health page.

Which browsers are connected right now over Socket.IO, and what they are:
  tv         - a monitor page: a socket that joined its TV room (join_tv
               with an active TV code). Having a TV session cookie is not
               enough: a phone that once opened /display/live may later
               open a public bracket page, which is not a monitor.
  controller - a logged-in admin's browser (iPad, admin pages)
  viewer     - anything else (public bracket/scoreboard pages)

plus, per tournament, when something last happened on it (score, result,
display change, countdown).

SINGLE-WORKER ASSUMPTION: this lives in process memory. Production runs ONE
gunicorn GeventWebSocketWorker (see Procfile), so every socket connects to
this process and the registry is complete. With several workers (or several
dynos) each process would only see its own sockets and the health page would
under-count; this would then have to move to a shared store (e.g. Redis).

Everything here is cheap, takes a lock, and never raises into the socket
handlers or broadcast helpers that call it.
"""
from datetime import datetime, timezone
import logging
import threading
import time

logger = logging.getLogger(__name__)

KINDS = ('tv', 'controller', 'viewer')

_lock = threading.Lock()
_connections = {}   # sid -> entry dict (see connected())
_activity = {}      # tournament_id -> time.time() of the last activity
STARTED_AT = time.time()


def _now():
    return datetime.now(timezone.utc)


def reset():
    """Forget every connection and activity (a fresh server; also tests)."""
    global STARTED_AT
    with _lock:
        _connections.clear()
        _activity.clear()
        STARTED_AT = time.time()


def uptime_s():
    return max(0, int(time.time() - STARTED_AT))


def connected(sid, kind, tv_code=None, admin=None):
    """A socket connected. A reconnect with the same sid replaces its entry."""
    if not sid:
        return
    kind = kind if kind in KINDS else 'viewer'
    now = _now()
    with _lock:
        _connections[sid] = {
            'sid': sid,
            'kind': kind,
            'base_kind': kind,
            'tournament_id': None,
            'page': None,
            'tv_code': tv_code,
            'admin': admin,
            'connected_at': now,
            'last_seen': now,
        }


def _update(sid, **changes):
    with _lock:
        entry = _connections.get(sid)
        if entry is None:
            return False
        entry.update(changes)
        entry['last_seen'] = _now()
        return True


def joined_tournament(sid, tournament_id, page=None):
    """The socket follows this tournament (the page it shows/controls;
    `page` is what the page says it is, e.g. 'ipad')."""
    changes = {'tournament_id': tournament_id}
    if page:
        changes['page'] = str(page)[:20]
    _update(sid, **changes)


def page_of(sid):
    """The page kind a socket said it is (join_tournament), or None."""
    with _lock:
        entry = _connections.get(sid)
        return entry.get('page') if entry else None


def joined_tv(sid, code):
    """The socket is a monitor page for this TV code."""
    _update(sid, kind='tv', tv_code=code)


def left_tv(sid, code):
    with _lock:
        entry = _connections.get(sid)
        if entry is not None and entry.get('tv_code') == code:
            entry['kind'] = entry['base_kind']
            if entry['kind'] != 'tv':
                entry['tv_code'] = None
            entry['last_seen'] = _now()


def disconnected(sid):
    with _lock:
        _connections.pop(sid, None)


def touch_tv(code):
    """A TV's heartbeat arrived: its sockets are alive."""
    if not code:
        return
    now = _now()
    with _lock:
        for entry in _connections.values():
            if entry.get('tv_code') == code:
                entry['last_seen'] = now


def note_activity(tournament_id):
    """Something happened on this tournament (called by the realtime helpers)."""
    if tournament_id is None:
        return
    try:
        with _lock:
            _activity[int(tournament_id)] = time.time()
    except (TypeError, ValueError):
        pass


def connections():
    """Copies of all live connection entries."""
    with _lock:
        return [dict(entry) for entry in _connections.values()]


def last_activity():
    """{tournament_id: unix time of the last activity} (a copy)."""
    with _lock:
        return dict(_activity)


def counts():
    """{'tv': n, 'controller': n, 'viewer': n} of live connections. TVs
    are counted once per TV code (a reloading monitor briefly has two
    sockets); controllers and viewers per socket."""
    result = dict.fromkeys(KINDS, 0)
    tv_codes = set()
    with _lock:
        for entry in _connections.values():
            if entry['kind'] == 'tv':
                tv_codes.add(entry.get('tv_code') or f"sid:{entry['sid']}")
            else:
                result[entry['kind']] = result.get(entry['kind'], 0) + 1
    result['tv'] = len(tv_codes)
    return result


def live_tvs():
    """One entry per TV code (a reloading monitor briefly has two sockets: the
    newest connection wins), as {'tv_code', 'tournament_id', 'connected_at', 'last_seen'}."""
    tvs = {}
    for entry in connections():
        if entry['kind'] != 'tv':
            continue
        key = entry.get('tv_code') or f"sid:{entry['sid']}"
        current = tvs.get(key)
        if current is None or entry['connected_at'] > current['connected_at']:
            tvs[key] = entry
    return list(tvs.values())
