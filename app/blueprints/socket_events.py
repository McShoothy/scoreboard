"""
Socket.IO event handlers.
"""
from datetime import datetime, timezone
import logging

from flask import request, session
from flask_socketio import emit, join_room, leave_room

from app import db, presence, socketio
from app.models import Match, TVSession
from app.blueprints.auth import socket_login_required
from app.realtime import emit_score_update
from app import audit
from app.utils import parse_score, parse_id

logger = logging.getLogger(__name__)

# The monitor shows 3-2-1-GO (about 4.3 s) before the match clock starts
COUNTDOWN_LEAD_SECONDS = 4


@socketio.on('connect')
def handle_connect(auth=None):
    """Handle client connection: record it in the live connection registry
    (admin -> controller, anyone else -> viewer; a viewer becomes a tv only
    when its page joins its TV room, see handle_join_tv)."""
    logger.debug('Client connected')
    try:
        if 'admin_id' in session:
            presence.connected(request.sid, 'controller',
                               admin=session.get('admin_username') or f"admin#{session['admin_id']}")
        else:
            presence.connected(request.sid, 'viewer')
    except Exception:  # noqa: BLE001 - presence must never refuse a connection
        logger.exception('Could not record socket connection')


@socketio.on('disconnect')
def handle_disconnect(*args):
    """Handle client disconnection (newer Flask-SocketIO passes a reason)."""
    logger.debug('Client disconnected')
    presence.disconnected(getattr(request, 'sid', None))


def _code(data, key):
    """A TV code from a socket payload; '' for anything malformed."""
    value = (data if isinstance(data, dict) else {}).get(key)
    return value.strip().upper()[:6] if isinstance(value, str) else ''


@socketio.on('join_tv')
def handle_join_tv(data):
    """TV joins its own room for targeted updates."""
    code = _code(data, 'code')
    if code:
        join_room(f'tv_{code}')
        logger.info(f'TV {code} joined room')
        tv_session = TVSession.query.filter_by(code=code, is_active=True).first()
        if tv_session:
            presence.joined_tv(request.sid, code)
            tv_session.last_seen = datetime.now(timezone.utc)
            db.session.commit()


@socketio.on('leave_tv')
def handle_leave_tv(data):
    """TV leaves its room."""
    code = _code(data, 'code')
    if code:
        leave_room(f'tv_{code}')
        presence.left_tv(request.sid, code)
        logger.info(f'TV {code} left room')


@socketio.on('join_tournament')
def handle_join_tournament(data):
    """Join a tournament room."""
    tournament_id = (data if isinstance(data, dict) else {}).get('tournament_id')
    if tournament_id is None:
        return
    room = f"tournament_{tournament_id}"
    join_room(room)
    page = data.get('page')
    presence.joined_tournament(request.sid, parse_id(tournament_id),
                               page=page if isinstance(page, str) else None)
    emit('joined', {'room': room})


def _tv_session():
    """The TV session of the connecting browser, if it is a monitor."""
    tv_id = session.get('tv_session_id')
    tv = db.session.get(TVSession, tv_id) if tv_id else None
    return tv if tv and tv.is_active else None


def start_countdown(tournament_id, duration):
    """Record the match clock on the server and tell every monitor."""
    from app.models import DisplayState, Tournament
    tournament = db.session.get(Tournament, tournament_id)
    if not tournament:
        return False
    try:
        duration = int(duration) if duration else tournament.timer_duration
    except (TypeError, ValueError):
        duration = tournament.timer_duration
    duration = max(1, min(duration, 24 * 3600))
    state = DisplayState.for_tournament(tournament_id)
    state.start_timer(duration, lead_seconds=COUNTDOWN_LEAD_SECONDS)
    current = Match.query.filter_by(tournament_id=tournament_id, is_current=True).first()
    audit.record('match.countdown',
                 f'Countdown started ({duration // 60}:{duration % 60:02d})'
                 + (f': {audit.match_teams(current)}' if current else ''),
                 tournament_id=tournament_id, match_id=current.id if current else None,
                 details={'duration': duration})
    db.session.commit()
    presence.note_activity(tournament_id)
    socketio.emit('start_countdown', {'tournament_id': tournament_id, 'timer_duration': duration})
    return duration


@socketio.on('start_countdown')
@socket_login_required
def handle_start_countdown(data):
    """Start the 3-2-1 countdown and match clock on a tournament's monitors."""
    data = data if isinstance(data, dict) else {}
    try:
        tournament_id = parse_id(data.get('tournament_id'))
        if tournament_id is None:
            raise ValueError
    except (TypeError, ValueError):
        return
    start_countdown(tournament_id, data.get('timer_duration'))


@socketio.on('update_score')
@socket_login_required
def handle_score_update(data):
    """Handle score update from iPad."""
    match_id = parse_id((data if isinstance(data, dict) else {}).get('match_id'))
    match = db.session.get(Match, match_id) if match_id else None
    if match:
        try:
            scores = {k: parse_score(data[k]) for k in ('team1_score', 'team2_score') if k in data}
        except ValueError:
            return
        before = (match.team1_score, match.team2_score)
        for key, value in scores.items():
            setattr(match, key, value)
        audit.record_score(match, before)
        db.session.commit()
        
        emit_score_update(match)


@socketio.on('winner_pending')
def handle_winner_pending(data):
    """A monitor's clock ran out (or overtime was decided): ask the iPad to
    confirm the winner. Sent by monitors, which are not logged in, so accept
    it from an active TV session or an admin, for a real, unfinished match."""
    if 'admin_id' not in session and not _tv_session():
        return
    data = data if isinstance(data, dict) else {}
    try:
        match_id, winner_id = parse_id(data.get('match_id')), parse_id(data.get('winner_id'))
        if match_id is None or winner_id is None:
            raise ValueError
        match = db.session.get(Match, match_id)
    except (TypeError, ValueError):
        return
    if not match or match.is_completed or winner_id not in (match.team1_id, match.team2_id):
        return
    winner = match.team1 if winner_id == match.team1_id else match.team2
    # Scores come from the database, not the monitor
    socketio.emit('winner_pending', {
        'match_id': match.id,
        'tournament_id': match.tournament_id,
        'team1_score': match.team1_score,
        'team2_score': match.team2_score,
        'winner_id': winner_id,
        'winner_name': winner.name if winner else '',
        'is_overtime': bool(data.get('is_overtime', False)),
    })


@socketio.on('controller_ping')
@socket_login_required
def handle_controller_ping(data):
    """A logged-in controller (iPad) has this screen in its list: tell the
    screen so it hides its pairing badge. Carries no display state."""
    code = str((data if isinstance(data, dict) else {}).get('code', '')).upper()
    if not code or not TVSession.query.filter_by(code=code, is_active=True).first():
        return
    socketio.emit('controller_connected', {
        'code': code,
        'admin': session.get('admin_username', 'Unknown'),
    }, room=f'tv_{code}')


@socketio.on('refresh_tv')
@socket_login_required
def handle_refresh_tv(data):
    """Send refresh command to a specific TV."""
    tv_code = _code(data, 'tv_code')
    if tv_code:
        tv = TVSession.query.filter_by(code=tv_code, is_active=True).first()
        if not tv:
            return  # no such screen: nothing happened, nothing to record
        audit.record('display.refresh', f'TV {tv_code} told to reload',
                     tournament_id=tv.tournament_id, details={'code': tv_code})
        audit.commit()
        emit('refresh_display', {}, to=f'tv_{tv_code}')
        logger.info(f'Refresh sent to TV {tv_code}')


@socketio.on('refresh_display')
@socket_login_required
def handle_refresh_display(data=None):
    """Reload monitors: one tournament's (tournament_id) or all of them."""
    tournament_id = (data if isinstance(data, dict) else {}).get('tournament_id')
    audit.record('display.refresh',
                 'Screens told to reload' + (' (all tournaments)' if tournament_id is None else ''),
                 tournament_id=parse_id(tournament_id))
    audit.commit()
    socketio.emit('refresh_display', {'tournament_id': tournament_id})
