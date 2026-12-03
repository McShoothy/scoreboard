"""
Socket.IO event handlers.
"""
from datetime import datetime, timezone
import logging

from flask import session
from flask_socketio import emit, join_room, leave_room

from app import db, socketio
from app.models import Match, TVSession
from app.blueprints.auth import socket_login_required
from app.realtime import emit_score_update
from app.utils import parse_score

logger = logging.getLogger(__name__)

# The monitor shows 3-2-1-GO (about 4.3 s) before the match clock starts
COUNTDOWN_LEAD_SECONDS = 4


@socketio.on('connect')
def handle_connect():
    """Handle client connection."""
    logger.debug('Client connected')


@socketio.on('disconnect')
def handle_disconnect():
    """Handle client disconnection."""
    logger.debug('Client disconnected')


@socketio.on('join_tv')
def handle_join_tv(data):
    """TV joins its own room for targeted updates."""
    code = data.get('code', '').upper()
    if code:
        join_room(f'tv_{code}')
        logger.info(f'TV {code} joined room')
        tv_session = TVSession.query.filter_by(code=code, is_active=True).first()
        if tv_session:
            tv_session.last_seen = datetime.now(timezone.utc)
            db.session.commit()


@socketio.on('leave_tv')
def handle_leave_tv(data):
    """TV leaves its room."""
    code = data.get('code', '').upper()
    if code:
        leave_room(f'tv_{code}')
        logger.info(f'TV {code} left room')


@socketio.on('join_tournament')
def handle_join_tournament(data):
    """Join a tournament room."""
    tournament_id = (data or {}).get('tournament_id')
    if tournament_id is None:
        return
    room = f"tournament_{tournament_id}"
    join_room(room)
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
    db.session.commit()
    socketio.emit('start_countdown', {'tournament_id': tournament_id, 'timer_duration': duration})
    return duration


@socketio.on('start_countdown')
@socket_login_required
def handle_start_countdown(data):
    """Start the 3-2-1 countdown and match clock on a tournament's monitors."""
    data = data or {}
    try:
        tournament_id = int(data.get('tournament_id'))
    except (TypeError, ValueError):
        return
    start_countdown(tournament_id, data.get('timer_duration'))


@socketio.on('update_score')
@socket_login_required
def handle_score_update(data):
    """Handle score update from iPad."""
    match_id = (data or {}).get('match_id')
    match = db.session.get(Match, match_id) if match_id else None
    if match:
        try:
            scores = {k: parse_score(data[k]) for k in ('team1_score', 'team2_score') if k in data}
        except ValueError:
            return
        for key, value in scores.items():
            setattr(match, key, value)
        db.session.commit()
        
        emit_score_update(match)


@socketio.on('winner_pending')
def handle_winner_pending(data):
    """A monitor's clock ran out (or overtime was decided): ask the iPad to
    confirm the winner. Sent by monitors, which are not logged in, so accept
    it from an active TV session or an admin, for a real, unfinished match."""
    if 'admin_id' not in session and not _tv_session():
        return
    data = data or {}
    try:
        match = db.session.get(Match, int(data.get('match_id')))
        winner_id = int(data.get('winner_id'))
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


@socketio.on('tv_command')
@socket_login_required
def handle_tv_command(data):
    """Send a command to a specific TV by code."""
    tv_code = data.get('tv_code', '').upper()
    command = data.get('command', {})
    if tv_code:
        emit('display_update', command, to=f'tv_{tv_code}')
        logger.info(f'Sent command to TV {tv_code}: {command}')


@socketio.on('refresh_tv')
@socket_login_required
def handle_refresh_tv(data):
    """Send refresh command to a specific TV."""
    tv_code = data.get('tv_code', '').upper()
    if tv_code:
        emit('refresh_display', {}, to=f'tv_{tv_code}')
        logger.info(f'Refresh sent to TV {tv_code}')


@socketio.on('refresh_display')
@socket_login_required
def handle_refresh_display(data=None):
    """Reload monitors: one tournament's (tournament_id) or all of them."""
    tournament_id = (data or {}).get('tournament_id')
    socketio.emit('refresh_display', {'tournament_id': tournament_id})
