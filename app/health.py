"""
Event health: is everything that the event depends on working right now?

build_health() is what GET /api/health returns and what /admin/health polls
every few seconds, so it must stay cheap: a fixed handful of queries however
many tournaments, matches or screens there are (no per-tournament queries).
Live connections come from app.presence (in memory, single worker).
"""
from datetime import timedelta
import hashlib
import ipaddress
import logging
import os
import socket
import time
from urllib.parse import urlsplit

from flask import current_app, has_request_context, request
from sqlalchemy import text
from sqlalchemy.orm import joinedload

from app import db, presence, socketio

logger = logging.getLogger(__name__)

# A TV that followed a tournament, was seen this recently and has no live
# socket is reported as disconnected
TV_RECENT_MINUTES = 15
RECENT_AUDIT_ROWS = 10
# The TVs leave the 3-2-1 about 4.3 s after the clock's start time (it is
# set 4 s ahead); a display still in 'countdown' this long after is stuck
COUNTDOWN_STUCK_S = 8
# At most this many TV codes are spelled out in one warning line
MAX_CODES_LISTED = 5

# A gap in play where the next step is an admin's: phase -> pill label
WAITING_PHASES = {'between_rounds': 'Next round?', 'between_phases': 'Seed playoffs'}
# Display modes in which a finished tournament's TVs show its champion
# (live.js: with no match left to play they look the outcome up and crown it)
CHAMPION_MODES = ('waiting', 'winner', 'scoreboard', 'countdown', 'champion')

# The Procfile's web command
GUNICORN_COMMAND = ('gunicorn -k geventwebsocket.gunicorn.workers.GeventWebSocketWorker -w 1 '
                    '--graceful-timeout 5 run:app')
# The same on a laptop: without -b gunicorn only listens on 127.0.0.1:8000
GUNICORN_LAPTOP_COMMAND = ('gunicorn -k geventwebsocket.gunicorn.workers.GeventWebSocketWorker '
                           '-w 1 -b 0.0.0.0:5001 run:app')

_version_cache = []


def db_check():
    """Run SELECT 1. Returns (ok, latency_ms). Never raises."""
    started = time.perf_counter()
    try:
        db.session.execute(text('SELECT 1'))
        return True, round((time.perf_counter() - started) * 1000, 1)
    except Exception:  # noqa: BLE001 - reported, not raised
        logger.exception('Database health check failed')
        try:
            db.session.rollback()
        except Exception:  # noqa: BLE001
            pass
        return False, None


def _git_sha():
    """The checked-out commit, read from .git without running git (cheap)."""
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    git_dir = os.path.join(root, '.git')
    try:
        with open(os.path.join(git_dir, 'HEAD')) as f:
            head = f.read().strip()
        if not head.startswith('ref: '):
            return head[:12] or None
        ref = head[5:].strip()
        ref_path = os.path.join(git_dir, *ref.split('/'))
        if os.path.isfile(ref_path):
            with open(ref_path) as f:
                return f.read().strip()[:12] or None
        with open(os.path.join(git_dir, 'packed-refs')) as f:
            for line in f:
                parts = line.split()
                if len(parts) == 2 and parts[1] == ref:
                    return parts[0][:12]
    except (OSError, ValueError):
        return None
    return None


_CODE_SUFFIXES = ('.py', '.js', '.css', '.html', '.json')


def _code_hash():
    """Digest of the app's code (app/**, run.py, config.py), for a slug
    without .git (Heroku strips it): it changes whenever the deployed code does."""
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    digest = hashlib.sha1()
    try:
        files = [os.path.join(root, name) for name in ('run.py', 'config.py')]
        for folder, dirs, names in os.walk(os.path.join(root, 'app')):
            dirs[:] = sorted(d for d in dirs if d != '__pycache__')
            files += [os.path.join(folder, n) for n in sorted(names) if n.endswith(_CODE_SUFFIXES)]
        for path in files:
            if os.path.isfile(path):
                digest.update(os.path.relpath(path, root).encode())
                with open(path, 'rb') as f:
                    digest.update(f.read())
    except OSError:
        return None
    return digest.hexdigest()[:12]


def app_version():
    """Which code this server runs: SOURCE_VERSION, HEROKU_SLUG_COMMIT or
    HEROKU_RELEASE_VERSION when set, else the git commit, else
    'build-<hash of the code>'. Only None if the code can't be read. It is
    different after every deploy of different code, so a page can tell that
    the server it reconnected to runs new code (the server_info event)."""
    env = (os.environ.get('SOURCE_VERSION') or os.environ.get('HEROKU_SLUG_COMMIT')
           or os.environ.get('HEROKU_RELEASE_VERSION'))
    if env:
        return env
    if not _version_cache:
        version = _git_sha()
        if not version:
            code = _code_hash()
            version = f'build-{code}' if code else None
        _version_cache.append(version)
    return _version_cache[0]


def _iso(dt):
    from app.models import as_utc
    return as_utc(dt).isoformat(timespec='seconds') if dt else None


def _clock(state, now):
    """The match clock from the tournament's DisplayState, or None."""
    from app.models import as_utc
    if not state or not state.timer_started_at or not state.timer_duration:
        return None
    elapsed = (now - as_utc(state.timer_started_at)).total_seconds()
    duration = int(state.timer_duration)
    if elapsed < 0:  # the 3-2-1 countdown before the clock starts
        return {'duration_s': duration, 'remaining_s': duration, 'state': 'starting'}
    remaining = duration - elapsed
    if remaining > 0:
        return {'duration_s': duration, 'remaining_s': int(remaining + 0.999), 'state': 'running'}
    return {'duration_s': duration, 'remaining_s': 0, 'state': 'ended'}


def _team(team):
    return {'id': team.id, 'name': team.name} if team is not None else None


def _tv_entry(entry):
    return {'tv_code': entry.get('tv_code'),
            'device': entry.get('device'),
            'connected_since': _iso(entry['connected_at']),
            'last_seen': _iso(entry['last_seen'])}


def _codes(codes):
    """'A, B, C' (at most MAX_CODES_LISTED, then '+N more')."""
    codes = sorted(codes)
    text = ', '.join(codes[:MAX_CODES_LISTED])
    if len(codes) > MAX_CODES_LISTED:
        text += f' +{len(codes) - MAX_CODES_LISTED} more'
    return text


def _disconnected_text(name, codes):
    """One line per tournament for its screens that dropped off recently."""
    if len(codes) == 1:
        return (f'{name}: TV {codes[0]} disconnected in the last {TV_RECENT_MINUTES} min. '
                f'Check its power and Wi-Fi, or ignore this if it was closed on purpose')
    return (f'{name}: {len(codes)} TVs disconnected in the last {TV_RECENT_MINUTES} min '
            f'({_codes(codes)}). Check them, or ignore this if they were closed on purpose')


def database_info():
    """(backend, ephemeral): the SQL dialect, and whether the data lives on a
    Heroku dyno's own disk (SQLite there is wiped at every restart/deploy)."""
    try:
        backend = db.engine.dialect.name
    except Exception:  # noqa: BLE001 - reported as unknown
        backend = None
    return backend, bool(os.environ.get('DYNO')) and backend == 'sqlite'


def _request_hostname():
    """(hostname, port) the browser used for this request, or (None, None)."""
    if not has_request_context():
        return None, None
    try:
        parts = urlsplit('//' + request.host)
        return parts.hostname, parts.port
    except ValueError:
        return None, None


def is_local_only_host(hostname):
    """True for an address that only reaches this computer (localhost,
    127.x, ::1, and 0.0.0.0, which gunicorn prints as "Listening at"):
    links and QR codes built from it don't work on phones or TVs."""
    if not hostname:
        return False
    hostname = hostname.strip('[]').lower()
    if hostname == 'localhost' or hostname.endswith('.localhost'):
        return True
    try:
        address = ipaddress.ip_address(hostname)
    except ValueError:
        return False
    return address.is_loopback or address.is_unspecified


def lan_address():
    """This computer's address on the local network (the one other devices
    use), or None. Connecting a UDP socket sends nothing; it only picks the route."""
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            s.connect(('10.255.255.255', 1))
            address = s.getsockname()[0]
    except OSError:
        return None
    return None if not address or address.startswith(('127.', '0.')) else address


def local_address_note():
    """A note when this page was opened at localhost / 127.0.0.1, else None."""
    hostname, port = _request_hostname()
    if not is_local_only_host(hostname):
        return None
    if _dev_server() and _listens_on_loopback():
        # A LAN address would not work: nothing listens there
        return ('This server only listens on this computer: phones, iPads and TVs cannot reach '
                'it. Stop it and start it again with --host 0.0.0.0 (flask run) or the gunicorn '
                f'command from the README ({GUNICORN_LAPTOP_COMMAND}), then open the admin pages '
                "at this laptop's network address")
    lan = lan_address()
    there = f'http://{lan}:{port}' if lan and port else (f'http://{lan}' if lan
                                                          else "this laptop's network address")
    return (f'This page is open at {request.host}, an address that only works on this computer. '
            'The registration link, its QR code and the TV addresses the app shows are built '
            f'from the address you use: open the admin pages at {there} instead, so phones, '
            'iPads and TVs on the same Wi-Fi can reach them (the server must be started with '
            '--host 0.0.0.0 or -b 0.0.0.0:PORT, see the README)')


def _listens_on_loopback():
    """True when the development server is bound to a loopback address
    (`flask run` without --host): Werkzeug puts its bound address in
    SERVER_NAME. Only meaningful for the development server."""
    if not has_request_context():
        return False
    bound = str(request.environ.get('SERVER_NAME', '')).strip('[]').lower()
    if bound == 'localhost':
        return True
    try:
        return ipaddress.ip_address(bound).is_loopback
    except ValueError:
        return False


def _dev_server():
    """True when this request is served by the Flask/Werkzeug development
    server (`flask run`, `python run.py`): real-time works there (threading
    mode with WebSockets), it just isn't meant for a long event."""
    if not has_request_context():
        return False
    return str(request.environ.get('SERVER_SOFTWARE', '')).startswith('Werkzeug')


def end_stale_controllers():
    """Turn controller sockets whose login has ended into viewers and tell
    their pages (presence.end_live_sockets). Mirrors auth.session_admin(),
    which refuses such a socket's next event: the user was deleted or
    deactivated, the session was logged out, or the password changed since
    the socket connected. A safety net for Health's counts when nothing
    pushed the logout to the socket. Returns the sids ended. Never raises."""
    try:
        from app.blueprints.auth import _is_revoked, password_fingerprint
        from app.models import Admin
        entries = [e for e in presence.connections()
                   if e.get('base_kind') == 'controller' and e.get('admin_id') is not None]
        if not entries:
            return []
        ids = {e['admin_id'] for e in entries if isinstance(e['admin_id'], int)}
        # Fresh rows, never possibly stale copies from the identity map
        admins = ({a.id: a for a in Admin.query.populate_existing().filter(Admin.id.in_(ids))}
                  if ids else {})
        stale = []
        for entry in entries:
            admin_user = admins.get(entry['admin_id'])
            if (admin_user is None or not admin_user.is_active
                    or _is_revoked(entry.get('login_id'))
                    or (entry.get('admin_fp')
                        and entry['admin_fp'] != password_fingerprint(admin_user))):
                stale.append(entry['sid'])
        if not stale:
            return []
        logger.info('Ending %d socket(s) whose login has ended', len(stale))
        return presence.end_live_sockets(sids=stale)
    except Exception:  # noqa: BLE001 - the counts just stay as they are
        logger.exception("Could not check the controllers' logins")
        try:
            db.session.rollback()
        except Exception:  # noqa: BLE001
            pass
        return []


def _stuck_on_countdown(state, now):
    """The display still says 'countdown' well after the clock started:
    no TV reported the end of the 3-2-1 (none was online, or it reloaded)."""
    from app.models import as_utc
    if not state or state.mode != 'countdown' or not state.timer_started_at:
        return False
    return (now - as_utc(state.timer_started_at)).total_seconds() > COUNTDOWN_STUCK_S


def build_health():
    """The /api/health payload (see the module docstring)."""
    from app.brackets import round_title
    from app.models import AuditLog, DisplayState, Match, Tournament, TVSession, as_utc, utc_now

    now = utc_now()
    now_ts = time.time()
    warnings = []
    page_notes = []  # shown on the page; they never change the status
    async_mode = getattr(socketio, 'async_mode', None)
    dev_server = _dev_server()
    realtime_ok = not (async_mode == 'threading' and not current_app.debug and not dev_server)
    db_ok, db_latency_ms = db_check()
    db_backend, db_ephemeral = database_info()
    on_heroku = bool(os.environ.get('DYNO'))
    if db_ok:
        # Before counting: an iPad whose login has ended is not a controller
        end_stale_controllers()
    local_note = local_address_note()
    if local_note:
        page_notes.append(local_note)

    server = {
        'async_mode': async_mode,
        'realtime_ok': realtime_ok,
        'uptime_s': presence.uptime_s(),
        'pid': os.getpid(),
        'db_ok': db_ok,
        'db_latency_ms': db_latency_ms,
        'db_backend': db_backend,
        'db_ephemeral': db_ephemeral,
        'version': app_version(),
        'dev_server': dev_server,
        'local_address': bool(local_note),
        'connections': presence.counts(),
    }
    if not db_ok:
        warnings.append('Database check failed')
        page_notes.insert(0,  # first: it matters more than any other note
            "The server can't reach its database. Wait: the iPads keep their taps and send them "
            'again, and TVs and iPads come back by themselves when it is back. '
            + ('Check heroku pg:info and status.heroku.com. ' if on_heroku else
               'Check that the database is running (DATABASE_URL). ')
            + 'Do NOT restore a backup. Afterwards, check the scores here.')
    if db_ephemeral:
        warnings.append('The database is a temporary SQLite file on the Heroku dyno: ALL DATA IS LOST '
                        'at the next restart or deploy. Add Heroku Postgres now '
                        '(heroku addons:create heroku-postgresql:essential-0), before entering anything else')
    if on_heroku and not os.environ.get('SECRET_KEY'):
        warnings.append('SECRET_KEY is not set: every restart or deploy logs out all admins and iPads. '
                        'Set it with heroku config:set SECRET_KEY=...')
    if not realtime_ok:
        # Monitors then fall back to slow HTTP long-polling (see _detect_async_mode)
        warnings.append('Real-time is running in fallback (threading) mode: TVs and iPads update '
                        'slowly or not at all. Restart the server with '
                        f'{GUNICORN_COMMAND} (as in the Procfile, see the README)')
    elif dev_server and not current_app.debug:
        warnings.append('Running on the Flask development server (flask run): fine for a '
                        'rehearsal, but for the event start the server with '
                        f'{GUNICORN_LAPTOP_COMMAND} (see the README)')

    live_tvs = presence.live_tvs()
    live_codes = {tv['tv_code'] for tv in live_tvs if tv.get('tv_code')}
    controllers = {}
    for entry in presence.connections():
        if entry['kind'] == 'controller' and entry.get('tournament_id') is not None:
            controllers[entry['tournament_id']] = controllers.get(entry['tournament_id'], 0) + 1
    activity = presence.last_activity()

    tournaments_out = []
    recent_audit = []
    shown_ids = set()
    names = {}
    load_failed = False

    if db_ok:
        try:
            from app.brackets import PLAYOFF_ROUND
            current_ids = db.select(Match.tournament_id).where(Match.is_current.is_(True))
            with_matches = db.select(Match.tournament_id)
            listed = [
                Tournament.status == 'in_progress',
                Tournament.id.in_(current_ids),
                # Closed registration: the bracket is generated at creation
                # and the status stays 'ready' while it is played
                db.and_(Tournament.status == 'ready', Tournament.id.in_(with_matches)),
            ]
            # A finished tournament stays on the page while this server has
            # seen it in use, a TV still shows it, or its last result is
            # from the last 12 hours (survives a server restart)
            recent_ids = set(activity) | {tv['tournament_id'] for tv in live_tvs
                                          if tv.get('tournament_id') is not None}
            finished_lately = (db.select(Match.tournament_id)
                               .where(Match.completed_at >= now - timedelta(hours=12)))
            listed.append(db.and_(Tournament.status == 'completed',
                                  db.or_(Tournament.id.in_(recent_ids) if recent_ids else db.false(),
                                         Tournament.id.in_(finished_lately))))
            tournaments = (Tournament.query.filter(db.or_(*listed))
                           .order_by(Tournament.id).all())
            ids = [t.id for t in tournaments]
            shown_ids = set(ids)
            names = {t.id: t.name for t in tournaments}

            current = {}
            rounds = {}
            states = {}
            # tournament_id -> (unfinished matches, real results,
            #                   unfinished group-stage matches, playoff matches with a team)
            progress = {}
            last_result = {}  # tournament_id -> unix time its last match was decided
            if ids:
                unfinished = db.func.sum(db.case((Match.is_completed.is_(False), 1), else_=0))
                played = db.func.sum(db.case((db.and_(Match.is_completed.is_(True),
                                                      Match.team1_id.isnot(None),
                                                      Match.team2_id.isnot(None)), 1), else_=0))
                open_group = db.func.sum(db.case((db.and_(Match.is_completed.is_(False),
                                                          Match.round_number < PLAYOFF_ROUND), 1), else_=0))
                seeded = db.func.sum(db.case((db.and_(Match.round_number >= PLAYOFF_ROUND,
                                                      db.or_(Match.team1_id.isnot(None),
                                                             Match.team2_id.isnot(None))), 1), else_=0))
                for tid, open_count, played_count, open_group_count, seeded_count, decided in (
                        db.session.query(Match.tournament_id, unfinished, played, open_group, seeded,
                                         db.func.max(Match.completed_at))
                        .filter(Match.tournament_id.in_(ids)).group_by(Match.tournament_id)):
                    progress[tid] = (int(open_count or 0), int(played_count or 0),
                                     int(open_group_count or 0), int(seeded_count or 0))
                    if decided is not None:
                        last_result[tid] = as_utc(decided).timestamp()
                for m in (Match.query.options(joinedload(Match.team1), joinedload(Match.team2))
                          .filter(Match.tournament_id.in_(ids), Match.is_current.is_(True))
                          .order_by(Match.id)):
                    current.setdefault(m.tournament_id, m)
                for tid, rnd in (db.session.query(Match.tournament_id, Match.round_number)
                                 .filter(Match.tournament_id.in_(ids)).distinct()):
                    rounds.setdefault(tid, []).append(rnd)
                for s in (DisplayState.query.filter(DisplayState.tournament_id.in_(ids))
                          .order_by(DisplayState.id)):
                    states.setdefault(s.tournament_id, s)

            recent_tvs = (TVSession.query
                          .filter(TVSession.is_active.is_(True),
                                  TVSession.last_seen >= now - timedelta(minutes=TV_RECENT_MINUTES))
                          .order_by(TVSession.code).all())
            monitors = {}
            for tv in live_tvs:
                monitors.setdefault(tv.get('tournament_id'), []).append(tv)

            disconnected = {}  # tournament_id -> [TV codes]
            for tv in recent_tvs:
                # Screens that never followed a tournament (a pairing page
                # left open, a code replaced by a new one), or that follow one
                # not on this page, are not worth an alarm
                if tv.code in live_codes or tv.tournament_id not in names:
                    continue
                disconnected.setdefault(tv.tournament_id, []).append(tv.code)

            for t in tournaments:
                match = current.get(t.id)
                state = states.get(t.id)
                tvs = sorted(monitors.get(t.id, []), key=lambda e: e.get('tv_code') or '')
                n_controllers = controllers.get(t.id, 0)
                last = activity.get(t.id)
                open_count, played_count, open_group_count, seeded_count = \
                    progress.get(t.id, (None, 0, None, 0))
                # A finished match still flagged current is not being played
                live_match = match if match is not None and not match.is_completed else None
                over = t.status == 'completed' or t.current_phase == 'completed'
                phase = None
                if live_match is None and not over and played_count:
                    # Stages built on demand: all played so far is decided,
                    # and the next stage waits for an admin
                    if t.format == 'swiss' and open_count == 0:
                        phase = 'between_rounds'
                    elif (t.format == 'round_robin_playoffs' and t.current_phase != 'playoffs'
                          and open_count and open_group_count == 0 and not seeded_count):
                        phase = 'between_phases'
                red, amber, notes = [], [], []
                if phase is None and live_match is None and (over or open_count == 0):
                    phase = 'finished'
                elif (phase is None and t.status != 'in_progress' and not played_count and last is None
                      and not tvs and not n_controllers):
                    # Created ahead of time (bracket ready), nobody on it yet
                    phase = 'not_started'
                elif phase is None:
                    phase = 'running'
                if phase == 'between_rounds':
                    amber.append(f"{t.name}: Swiss round {max(rounds.get(t.id) or [0])} is complete. "
                                 f"Press 'Next Swiss Round' on its Manage page, "
                                 f"or 'Finish tournament' if that was the last round")
                elif phase == 'between_phases':
                    amber.append(f"{t.name}: the group stage is complete. "
                                 f"Press 'Advance Top 4 to Playoffs' on its Manage page")
                if phase == 'running' or phase in WAITING_PHASES:
                    # During a break between stages a dark TV is worth a look,
                    # not an alarm
                    alarm = red if phase == 'running' else amber
                    real_tvs = [tv for tv in tvs if tv.get('device') != 'phone']
                    if not real_tvs:
                        message = f'{t.name} is running but no TV is connected'
                        if tvs:
                            # A spectator opened the TV page on a phone
                            message += (' (only a phone has its TV page open: '
                                        f"{_codes([tv.get('tv_code') or '?' for tv in tvs])})")
                        alarm.append(message)
                    if not n_controllers:
                        amber.append(f'{t.name} has no iPad or admin page connected')
                    if phase == 'running' and match is None:
                        amber.append(f'{t.name} has no current match')
                    if phase == 'running' and _stuck_on_countdown(state, now):
                        amber.append(f'{t.name}: the TVs are stuck on the 3-2-1 countdown. '
                                     f'Press Scoreboard on the iPad')
                    if t.id in disconnected:
                        message = _disconnected_text(t.name, disconnected[t.id])
                        # Another screen of it is up: worth knowing, not an alarm
                        (notes if real_tvs else amber).append(message)
                # This server's own record of activity is lost at a restart:
                # the last result in the database still says when it was busy
                seen = max((ts for ts in (last, last_result.get(t.id)) if ts), default=None)
                mode = state.mode if state else 'waiting'
                # A finished tournament's TVs crown its champion by themselves
                shows = 'champion' if phase == 'finished' and mode in CHAMPION_MODES else mode
                if phase == 'finished':
                    status = 'done'
                elif phase == 'not_started':
                    status = 'idle'
                else:
                    status = 'red' if red else ('amber' if amber else 'green')
                tournaments_out.append({
                    'id': t.id,
                    'name': t.name,
                    'format': t.format,
                    'status_label': t.status,
                    'current_match': {
                        'id': match.id,
                        'team1': _team(match.team1),
                        'team2': _team(match.team2),
                        'team1_score': match.team1_score or 0,
                        'team2_score': match.team2_score or 0,
                        'round_label': round_title(t, match.round_number, rounds.get(t.id, [])),
                    } if match else None,
                    'display': {
                        'mode': mode,
                        'shows': shows,
                        'theme': (state.theme if state else None) or 'dark-orange',
                    },
                    'clock': _clock(state, now),
                    'monitors': [_tv_entry(tv) for tv in tvs],
                    'controllers': n_controllers,
                    'last_activity_age_s': int(max(0, now_ts - seen)) if seen else None,
                    'warnings': red + amber,
                    'notes': notes,
                    'phase': phase,
                    'status': status,
                })
                warnings += red + amber

            # Without the score taps (as the Audit log hides them by default):
            # a match's taps would push every result and display change out
            rows = (AuditLog.query.filter(AuditLog.action != 'match.score')
                    .order_by(AuditLog.id.desc()).limit(RECENT_AUDIT_ROWS).all())
            # Names for the log rows and for screens following a tournament
            # not on the page, in one query
            missing = {r.tournament_id for r in rows
                       if r.tournament_id is not None and r.tournament_id not in names}
            missing |= {tv['tournament_id'] for tv in live_tvs
                        if tv.get('tournament_id') is not None and tv['tournament_id'] not in names}
            if missing:
                names.update(db.session.query(Tournament.id, Tournament.name)
                             .filter(Tournament.id.in_(missing)).all())
            for r in rows:
                recent_audit.append({
                    'id': r.id,
                    'created_at': _iso(r.created_at),
                    'age_s': int(max(0, (now - as_utc(r.created_at)).total_seconds()))
                    if r.created_at else None,
                    'actor': r.actor,
                    'source': r.source,
                    'action': r.action,
                    'tournament_id': r.tournament_id,
                    'tournament_name': names.get(r.tournament_id),
                    'match_id': r.match_id,
                    'summary': r.summary,
                })
        except Exception:  # noqa: BLE001 - the page must still show what it can
            logger.exception('Could not build the health report')
            load_failed = True
            try:
                db.session.rollback()
            except Exception:  # noqa: BLE001
                pass
            warnings.append('Could not load tournament status from the database')

    # Running tournaments (and those waiting for an admin's next step) first;
    # finished / not started ones (grey) after
    tournaments_out.sort(key=lambda t: (t['phase'] != 'running' and t['phase'] not in WAITING_PHASES,
                                        t['id']))
    unassigned = [_tv_entry(tv) for tv in live_tvs if tv.get('tournament_id') is None]
    # Without the database nothing is known about the tournaments: not "none
    # running", and a TV's tournament is not "deleted" (the page says so)
    unavailable = not db_ok or load_failed
    other = [{**_tv_entry(tv), 'tournament_id': tv['tournament_id'],
              'tournament_name': names.get(tv['tournament_id'])}
             for tv in live_tvs
             if tv.get('tournament_id') is not None and tv['tournament_id'] not in shown_ids
             ] if not unavailable else []

    if not db_ok or db_ephemeral or load_failed or not realtime_ok or any(t['status'] == 'red' for t in tournaments_out):
        status = 'red'
    elif warnings:
        status = 'amber'
    else:
        status = 'green'

    return {
        'status': status,
        'generated_at': now.isoformat(timespec='seconds'),
        'server': server,
        'tournaments': tournaments_out,
        'tournaments_unavailable': unavailable,
        'unassigned_tvs': sorted(unassigned, key=lambda e: e.get('tv_code') or ''),
        'other_tvs': sorted(other, key=lambda e: e.get('tv_code') or ''),
        'recent_audit': recent_audit,
        'warnings': warnings,
        'notes': page_notes,
    }
