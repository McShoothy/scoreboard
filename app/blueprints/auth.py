"""
Authentication blueprint - handles login, logout, TV pairing, and auth decorators.
"""
from flask import Blueprint, render_template, request, redirect, url_for, session, flash, jsonify
from flask_socketio import emit
from functools import wraps
from urllib.parse import urlparse
import hashlib
import logging
import secrets
import threading
import time

from sqlalchemy.exc import InterfaceError, OperationalError, TimeoutError as PoolTimeoutError

from app import db, socketio
from app.models import Admin, TVSession

logger = logging.getLogger(__name__)

auth = Blueprint('auth', __name__)

AUTH_ERROR = 'You are logged out. Reload the page and log in again.'

# Everything a login puts in the session; logout and a revoked session drop all of it
ADMIN_SESSION_KEYS = ('admin_id', 'admin_username', 'admin_fp', 'login_id',
                      'tv_code', 'tv_codes', 'control_all_tvs', 'socket_since')

# The database can't be reached (down, restarting, locked, pool exhausted).
# Such a session is NOT logged out: whether it is valid is simply unknown.
DB_UNAVAILABLE_ERRORS = (OperationalError, InterfaceError, PoolTimeoutError)

# Admin-only endpoints that still answer, from the signed session cookie
# alone, while the database is unreachable: the Health page must be able to
# say "Database FAILING" instead of losing its connection.
WORKS_WITHOUT_DATABASE = frozenset({'api.event_health'})


# ==================== Session validity ====================
#
# The session is a signed cookie: on its own it stays valid until SECRET_KEY
# changes. So every request (app.before_request) and every socket event
# (app._CheckedSocketIO) re-checks it against the database in session_admin():
# - the admin must still exist and be active;
# - the session carries a fingerprint of the password hash it logged in with,
#   so changing a password logs out every browser and iPad of that user, and
#   a deleted user's id reused by a new account doesn't match either;
# - logout revokes the session's login id, which also ends the open sockets
#   of that browser (Flask-SocketIO gives each socket its own copy of the
#   session, taken when it connected). Kept in memory: after a restart those
#   sockets reconnect with the browser's current, logged-out cookie anyway.
# - changing your OWN password keeps this browser logged in: its cookie gets
#   the new fingerprint, and the sockets this browser had open at that moment
#   (their session copies still hold the old one) are re-bound to it through
#   their login id. A socket opened later, or any other device, is not.

_revoked_lock = threading.Lock()
_revoked_logins = {}  # login_id -> True, oldest first (bounded)
_REVOKED_MAX = 5000
_rebound_logins = {}  # login_id -> (new fingerprint, monotonic time of the change)


def password_fingerprint(admin_user):
    """Short digest of the stored password hash (never the hash itself: the
    session cookie is signed, not encrypted)."""
    return hashlib.sha256(('pw:' + (admin_user.password_hash or '')).encode()).hexdigest()[:16]


def begin_admin_session(admin_user):
    """Log admin_user in on this (freshly cleared) session."""
    session['admin_id'] = admin_user.id
    session['admin_username'] = admin_user.username
    session['admin_fp'] = password_fingerprint(admin_user)
    session['login_id'] = secrets.token_urlsafe(12)


def refresh_admin_session(admin_user):
    """Keep this session logged in after its own user's password changed,
    including the sockets this browser has open right now (an iPad tab next
    to the Users tab): see _rebound_fingerprint."""
    fingerprint = password_fingerprint(admin_user)
    session['admin_fp'] = fingerprint
    login_id = session.get('login_id')
    if login_id:
        with _revoked_lock:
            _rebound_logins.pop(login_id, None)
            _rebound_logins[login_id] = (fingerprint, time.monotonic())
            while len(_rebound_logins) > _REVOKED_MAX:
                _rebound_logins.pop(next(iter(_rebound_logins)))
        # Health's check of the open sockets (end_stale_controllers) reads
        # their fingerprint from presence: re-bind those too
        from app import presence
        presence.rebind(login_id, fingerprint)


def _rebound_fingerprint(login_id, socket_since):
    """The fingerprint this login re-bound itself to by changing its own
    password, if this is one of its sockets that was already open then (its
    session copy holds `socket_since`, see app._check_socket_session).
    A plain HTTP cookie with the old fingerprint is a copy: never re-bound."""
    if not login_id or not isinstance(socket_since, (int, float)):
        return None
    with _revoked_lock:
        entry = _rebound_logins.get(login_id)
    if entry and socket_since <= entry[1]:
        return entry[0]
    return None


def end_admin_session():
    """Log this session out, including the open sockets that copied it."""
    login_id = session.get('login_id')
    if login_id:
        with _revoked_lock:
            _revoked_logins[login_id] = True
            while len(_revoked_logins) > _REVOKED_MAX:
                _revoked_logins.pop(next(iter(_revoked_logins)))
    for key in ADMIN_SESSION_KEYS:
        session.pop(key, None)
    if login_id:
        from app import presence
        presence.end_live_sockets(login_id=login_id)


def _is_revoked(login_id):
    if not login_id:
        return False
    with _revoked_lock:
        return login_id in _revoked_logins


def reset_auth_state():
    """A new app instance starts with no revoked logins and no lockouts."""
    with _revoked_lock:
        _revoked_logins.clear()
        _rebound_logins.clear()
    login_limiter.reset()


def session_admin():
    """The Admin logged in on this request's (or socket's) session, or None.

    A stale session (user deleted or deactivated, password changed, logged
    out) is cleared on the spot, so any later `'admin_id' in session` check
    in the same request or socket sees it as logged out too.

    When the database can't be reached this raises one of
    DB_UNAVAILABLE_ERRORS (once per request; later calls re-raise it at once)
    and leaves the session alone: the device is not logged out by an outage."""
    admin_id = session.get('admin_id')
    if admin_id is None:
        return None
    # Checked once per request / socket event (each has its own request object)
    checked = getattr(request, '_session_admin', None)
    if checked is not None and checked[0] == (admin_id, session.get('admin_fp')):
        return checked[1]
    failed = getattr(request, '_session_admin_db_error', None)
    if failed is not None:
        raise failed
    # Always one fresh query (never a possibly stale copy from the identity map)
    try:
        admin_user = (Admin.query.populate_existing().filter_by(id=admin_id).first()
                      if isinstance(admin_id, int) and not isinstance(admin_id, bool) else None)
    except DB_UNAVAILABLE_ERRORS as exc:
        try:
            db.session.rollback()
        except Exception:  # noqa: BLE001 - the connection is gone anyway
            pass
        from app import _short_error
        logger.warning('Could not check the login of admin #%s: the database is unreachable (%s)',
                       admin_id, _short_error(exc))
        request._session_admin_db_error = exc
        raise
    reason = None
    if admin_user is None:
        reason = 'user no longer exists'
    elif not admin_user.is_active:
        reason = 'user is deactivated'
    elif _is_revoked(session.get('login_id')):
        reason = 'logged out'
    else:
        fingerprint = password_fingerprint(admin_user)
        if 'admin_fp' not in session:
            # Logged in before sessions carried a fingerprint: bind it now
            session['admin_fp'] = fingerprint
        elif session['admin_fp'] != fingerprint:
            if _rebound_fingerprint(session.get('login_id'),
                                    session.get('socket_since')) == fingerprint:
                # This browser changed its own password while this socket was open
                session['admin_fp'] = fingerprint
            else:
                reason = 'password changed'
    if reason:
        logger.info('Session of admin #%s ended: %s', admin_id, reason)
        for key in ADMIN_SESSION_KEYS:
            session.pop(key, None)
        return None
    request._session_admin = ((admin_id, session.get('admin_fp')), admin_user)
    return admin_user


def wants_json():
    """True for fetch/XHR calls: they need a JSON 401, not a redirect to the
    login page (fetch would follow it and then choke on the HTML)."""
    if request.path.startswith('/api/') or request.is_json:
        return True
    if request.headers.get('X-Requested-With') == 'XMLHttpRequest':
        return True
    mode = request.headers.get('Sec-Fetch-Mode')
    if mode and mode != 'navigate':
        return True
    if request.method not in ('GET', 'HEAD') and request.mimetype not in (
            'application/x-www-form-urlencoded', 'multipart/form-data'):
        return True  # a bodyless fetch() POST (an HTML form always sends a form body)
    accept = request.accept_mimetypes
    return accept['application/json'] > accept['text/html']


def auth_error_response():
    return jsonify({'error': AUTH_ERROR, 'code': 'auth'}), 401


# ==================== Auth Decorators ====================

def login_required(f):
    """Decorator to require login for routes (JSON 401 for fetch calls)."""
    @wraps(f)
    def decorated_function(*args, **kwargs):
        if session_admin() is None:
            if wants_json():
                return auth_error_response()
            return redirect(url_for('auth.login', next=request.full_path.rstrip('?')))
        return f(*args, **kwargs)
    return decorated_function


def get_current_admin():
    """Get the currently logged-in admin user."""
    return session_admin()


def _signed_session_is_admin():
    """Without the database: does the signed session cookie say it is a
    logged-in admin that was not logged out here? (A deleted user or a changed
    password can't be checked until the database is back.)"""
    admin_id = session.get('admin_id')
    return (isinstance(admin_id, int) and not isinstance(admin_id, bool)
            and bool(session.get('admin_fp')) and not _is_revoked(session.get('login_id')))


def api_login_required(f):
    """Decorator for API endpoints that return JSON error instead of redirect.

    An endpoint in WORKS_WITHOUT_DATABASE still runs for a signed-in session
    while the database is unreachable; any other one fails (503, see the
    error handlers in app/__init__.py)."""
    @wraps(f)
    def decorated_function(*args, **kwargs):
        try:
            admin_user = session_admin()
        except DB_UNAVAILABLE_ERRORS:
            if request.endpoint in WORKS_WITHOUT_DATABASE and _signed_session_is_admin():
                return f(*args, **kwargs)
            raise
        if admin_user is None:
            return auth_error_response()
        return f(*args, **kwargs)
    return decorated_function


def socket_login_required(f):
    """Decorator for Socket.IO events that require authentication.

    A refused event is never silent: the sender gets an `auth_required`
    event, and the handler's ack is {ok: false, code: 'auth', error}."""
    @wraps(f)
    def wrapped(*args, **kwargs):
        if session_admin() is None:
            logger.warning('Socket.IO event %s refused: not logged in', f.__name__)
            try:
                emit('auth_required', {'error': AUTH_ERROR}, to=request.sid)
            except Exception:  # noqa: BLE001 - the ack still tells the client
                logger.exception('Could not send auth_required')
            return {'ok': False, 'code': 'auth', 'error': AUTH_ERROR}
        return f(*args, **kwargs)
    return wrapped


def admin_or_tv_required(f):
    """Decorator to require either Admin login OR a valid TV session."""
    @wraps(f)
    def decorated_function(*args, **kwargs):
        is_admin = session_admin() is not None

        # Check for valid TV session
        tv_session_id = session.get('tv_session_id')
        is_tv = False
        if tv_session_id:
            tv = db.session.get(TVSession, tv_session_id)
            if tv and tv.is_active:
                is_tv = True

        if not is_admin and not is_tv:
            return jsonify({'error': 'Unauthorized: Admin or TV Session required',
                            'code': 'auth'}), 401

        return f(*args, **kwargs)
    return decorated_function


# ==================== Login rate limit ====================

class LoginLimiter:
    """Failed-login lockout, kept in memory (the app runs one worker).

    Per client address: 5 failures within 5 minutes lock the address for
    1 minute, doubling with each new lock up to 15 minutes. Per username:
    20 failures within 5 minutes lock it for 1 minute (not doubling), so
    guessing from many addresses stays slow while nobody can lock the
    operator out for long. A refused attempt skips the deliberately slow
    password check, so a guessing script can't starve the scoreboard of CPU.
    A successful login clears its address and username; a restart clears all.
    """

    WINDOW = 300
    IP_LIMIT = 5
    USER_LIMIT = 20
    BASE_LOCK = 60
    MAX_LOCK = 900
    MAX_ENTRIES = 10000

    def __init__(self):
        self._lock = threading.Lock()
        self._state = {}  # key -> {'fails': [t, ...], 'until': t, 'locks': n, 'total': n, 'refused': n}

    def reset(self):
        with self._lock:
            self._state.clear()

    @staticmethod
    def _keys(ip, username):
        return (('ip', ip or '?'), ('user', (username or '').strip().lower()[:80]))

    def check(self, ip, username):
        """Seconds until a login may be tried again (0 = go ahead). A refused
        attempt is counted for the audit row of the next lock."""
        now = time.monotonic()
        wait = 0
        with self._lock:
            for key in self._keys(ip, username):
                st = self._state.get(key)
                if st and st['until'] > now:
                    st['refused'] += 1
                    wait = max(wait, st['until'] - now)
        return int(wait + 0.999)

    def failed(self, ip, username):
        """Count a failed login. Returns [(kind, value, failures, refused, lock_seconds)]
        for each key this failure just locked."""
        now = time.monotonic()
        locked = []
        with self._lock:
            if len(self._state) >= self.MAX_ENTRIES:  # forget idle entries
                for key in [k for k, v in self._state.items()
                            if v['until'] <= now and not any(now - t < self.WINDOW for t in v['fails'])]:
                    del self._state[key]
            for key in self._keys(ip, username):
                st = self._state.setdefault(
                    key, {'fails': [], 'until': 0, 'locks': 0, 'total': 0, 'refused': 0})
                st['fails'] = [t for t in st['fails'] if now - t < self.WINDOW] + [now]
                st['total'] += 1
                is_ip = key[0] == 'ip'
                if len(st['fails']) >= (self.IP_LIMIT if is_ip else self.USER_LIMIT):
                    seconds = min(self.BASE_LOCK * 2 ** st['locks'], self.MAX_LOCK) if is_ip \
                        else self.BASE_LOCK
                    st['until'] = now + seconds
                    st['locks'] += 1
                    st['fails'] = []
                    locked.append((key[0], key[1], st['total'], st['refused'], seconds))
        return locked

    def succeeded(self, ip, username):
        with self._lock:
            for key in self._keys(ip, username):
                self._state.pop(key, None)


login_limiter = LoginLimiter()


def _wait_text(seconds):
    if seconds <= 60:
        return '1 minute'
    return f'{(seconds + 59) // 60} minutes'


# ==================== Auth Routes ====================

@auth.route('/login', methods=['GET', 'POST'])
def login():
    """Handle user login."""
    if request.method == 'POST':
        username = request.form.get('username')
        password = request.form.get('password')
        ip = request.remote_addr

        wait = login_limiter.check(ip, username)
        if wait:
            flash(f'Too many failed logins. Wait {_wait_text(wait)}, then try again.', 'error')
            return render_template('auth/login.html'), 429

        admin_user = Admin.query.filter_by(username=username, is_active=True).first()
        if admin_user and admin_user.check_password(password):
            login_limiter.succeeded(ip, username)
            # Start a fresh session on login (prevents session fixation).
            # Keep the TV session id so a browser that is also a display keeps working.
            tv_session_id = session.get('tv_session_id')
            session.clear()
            if tv_session_id:
                session['tv_session_id'] = tv_session_id
            begin_admin_session(admin_user)
            from app import audit
            audit.record('auth.login', f'Admin "{admin_user.username}" logged in', source='admin',
                         details={'user_id': admin_user.id})
            audit.commit()
            next_page = request.args.get('next')
            if next_page:
                # Validate redirect URL to prevent open redirect attacks
                parsed = urlparse(next_page.replace('\\', '/'))
                # Only allow relative paths on this host ("//evil.com" and
                # "/\\evil.com" are protocol-relative URLs to another host)
                if not parsed.scheme and not parsed.netloc and next_page.startswith('/') \
                        and not next_page.startswith(('//', '/\\')):
                    return redirect(next_page)
            return redirect(url_for('admin.admin_index'))
        locked = login_limiter.failed(ip, username)
        _record_login_failure(username, locked)
        if locked:
            wait = max(seconds for *_, seconds in locked)
            flash(f'Too many failed logins. Wait {_wait_text(wait)}, then try again.', 'error')
            return render_template('auth/login.html'), 429
        flash('Invalid username or password', 'error')

    return render_template('auth/login.html')


def _record_login_failure(username, locked=()):
    """Failed login: the actor is the attempted username. Never the password."""
    from app import audit
    attempted = (username or '').strip()[:80] or '(empty)'
    ip = request.remote_addr
    for kind, value, failures, refused, seconds in locked:
        # One row per lock, never throttled: the totals show the whole attack
        what = f'address {value}' if kind == 'ip' else f'username "{value}"'
        audit.record('auth.login_locked',
                     f'Logins from {what} locked for {seconds // 60} min after {failures} failed attempts',
                     source='admin', actor=attempted,
                     details={'locked': kind, 'value': value, 'failed_total': failures,
                              'refused_while_locked': refused, 'lock_seconds': seconds,
                              'username': attempted, 'ip': ip})
    # At most 10 rows a minute per address: a password-guessing script can't
    # push real operator actions off the audit page
    skipped = audit.allow(('auth.login_failed', ip))
    if skipped is not None:
        audit.record('auth.login_failed', f'Failed login for "{attempted}"', source='admin',
                     actor=attempted, details={'username': attempted, 'ip': ip,
                                               'skipped_before': skipped})
    audit.commit()


@auth.route('/logout')
def logout():
    """Handle user logout."""
    if session.get('admin_id'):
        from app import audit
        audit.record('auth.logout', f'Admin "{session.get("admin_username")}" logged out',
                     source='admin')
        audit.commit()
    end_admin_session()
    return redirect(url_for('main.index'))


@auth.route('/pair/<code>')
@login_required
def pair_tv(code):
    """Pair with a TV using its code."""
    tv_session = TVSession.query.filter_by(code=code.upper(), is_active=True).first()
    logger.info(f"Pairing attempt for code: {code.upper()}, found session: {tv_session}")
    if tv_session:
        # Same as pairing by typing the code on /input
        session['tv_code'] = tv_session.code
        tv_codes = session.get('tv_codes', [])
        if tv_session.code not in tv_codes:
            session['tv_codes'] = tv_codes + [tv_session.code]

        # Notify the TV that a controller has connected
        logger.info(f"Emitting controller_connected to room: tv_{tv_session.code}")
        socketio.emit('controller_connected', {
            'code': tv_session.code,
            'admin': session.get('admin_username', 'Unknown')
        }, room=f'tv_{tv_session.code}')

        # The input page asks which tournament this TV shows (or keeps the
        # one it shows and opens its iPad controls)
        return redirect(url_for('input.input_index', pair=tv_session.code))
    flash('Invalid TV code', 'error')
    return redirect(url_for('input.input_index'))
