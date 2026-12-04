"""
Socket.IO event handlers.
"""
from datetime import datetime, timedelta, timezone
import logging

from flask import request, session, url_for
from flask_socketio import emit, join_room, leave_room

from app import db, presence, socketio
from app.models import DisplayState, Match, Tournament, TVSession, as_utc, utc_now
from app.blueprints.auth import socket_login_required
from app.realtime import emit_display_update, emit_score_update, server_version
from app import audit, scoring
from app.utils import parse_id

logger = logging.getLogger(__name__)

# The monitor shows 3-2-1-GO (about 4.3 s) before the match clock starts
COUNTDOWN_LEAD_SECONDS = 4

server_version()  # hashed at startup: the code this process really runs


@socketio.on('connect')
def handle_connect(auth=None):
    """Handle client connection: record it in the live connection registry
    (admin -> controller, anyone else -> viewer; a viewer becomes a tv only
    when its page joins its TV room, see handle_join_tv), and tell the page
    which code version the server runs ('server_info', to it only): a page
    that saw another version before its reconnect reloads itself."""
    logger.debug('Client connected')
    try:
        if 'admin_id' in session:
            presence.connected(request.sid, 'controller',
                               admin=session.get('admin_username') or f"admin#{session['admin_id']}")
        else:
            presence.connected(request.sid, 'viewer')
    except Exception:  # noqa: BLE001 - presence must never refuse a connection
        logger.exception('Could not record socket connection')
    emit('server_info', {'version': server_version()})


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
    if page == 'ipad':
        # A reloaded iPad gets the open "confirm the winner" prompt again
        prompt = _open_winner_prompt(parse_id(tournament_id))
        if prompt:
            emit('winner_pending', prompt)


def _tv_session():
    """The TV session of the connecting browser, if it is a monitor."""
    tv_id = session.get('tv_session_id')
    tv = db.session.get(TVSession, tv_id) if tv_id else None
    return tv if tv and tv.is_active else None


def start_countdown(tournament_id, duration):
    """Record the match clock on the server and tell every monitor.

    The display mode becomes 'countdown' in the same commit as the clock, so
    the screens can never be left on "Get ready" without a clock (the iPad
    used to set the mode with a separate request that could succeed while
    the start itself was refused). Monitors switch the mode to 'scoreboard'
    when their 3-2-1 is over."""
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
    state.mode = 'countdown'
    current = Match.query.filter_by(tournament_id=tournament_id, is_current=True).first()
    if current:
        state.match_id = current.id  # the clock belongs to this match
    audit.record('match.countdown',
                 f'Countdown started ({duration // 60}:{duration % 60:02d})'
                 + (f': {audit.match_teams(current)}' if current else ''),
                 tournament_id=tournament_id, match_id=current.id if current else None,
                 details={'duration': duration})
    db.session.commit()
    presence.note_activity(tournament_id)
    socketio.emit('start_countdown', {'tournament_id': tournament_id, 'timer_duration': duration})
    # The mode and the new clock for every screen and iPad (after
    # start_countdown, so a monitor already playing the 3-2-1 keeps it)
    emit_display_update(state)
    return duration


@socketio.on('start_countdown')
@socket_login_required
def handle_start_countdown(data):
    """Start the 3-2-1 countdown and match clock on a tournament's monitors.
    Returns an ack: {ok: true, tournament_id, timer_duration} or
    {ok: false, code, error}."""
    data = data if isinstance(data, dict) else {}
    tournament_id = parse_id(data.get('tournament_id'))
    if tournament_id is None:
        return scoring.refusal('invalid', 'tournament_id is required')
    if not db.session.get(Tournament, tournament_id):
        return scoring.refusal('not_found', 'This tournament no longer exists. Reload.')
    current = Match.query.filter_by(tournament_id=tournament_id, is_current=True).first()
    if current is None or current.is_completed or not (current.team1_id and current.team2_id):
        return scoring.refusal('invalid', 'There is no match to start. Pick the next match first.')
    duration = start_countdown(tournament_id, data.get('timer_duration'))
    return {'ok': True, 'tournament_id': tournament_id, 'match_id': current.id,
            'timer_duration': duration}


@socketio.on('update_score')
@socket_login_required
def handle_score_update(data):
    """Score change from the iPad: {match_id, team_id, delta, tap_id?} or
    {match_id, team1_delta?, team2_delta?, tap_id?} (or the legacy absolute
    {match_id, team1_score?, team2_score?}).
    Returns an ack: {ok: true, match_id, team1_score, team2_score} (plus
    duplicate: true when that tap_id was already applied) or
    {ok: false, code, error} (see app/scoring.py)."""
    data = data if isinstance(data, dict) else {}
    match, changed, answer = scoring.change_score(data.get('match_id'), data)
    if answer:
        return answer
    if changed:
        emit_score_update(match)
    return scoring.ack(match)


# Winner prompts already sent: match_id -> {'clock', 'sent', 'level'} (one
# process; see app/presence.py for the single-worker assumption)
_winner_prompts = {}
WINNER_CLOCK_SLACK_S = 2


def _clock_ran_out(state):
    """The tournament's match clock was started and has run out (2 s slack
    for clocks drifting between the monitor and the server)."""
    if not (state and state.timer_started_at and state.timer_duration):
        return False
    ends = as_utc(state.timer_started_at) + timedelta(seconds=state.timer_duration)
    return ends <= utc_now() + timedelta(seconds=WINNER_CLOCK_SLACK_S)


@socketio.on('winner_pending')
def handle_winner_pending(data):
    """A monitor's clock ran out (or an overtime point was scored): ask the
    tournament's iPads to confirm the winner.

    Monitors are not logged in, and any visitor of /display gets a TV session,
    so the message is only a hint. It is forwarded only for the tournament's
    current, unfinished match after its clock has really run out; the winner
    is whoever leads in the database (None when the scores are level:
    overtime), never the monitor's winner_id. At most one prompt per match,
    clock and score."""
    if 'admin_id' not in session and not _tv_session():
        return
    data = data if isinstance(data, dict) else {}
    match_id = parse_id(data.get('match_id'))
    match = db.session.get(Match, match_id) if match_id is not None else None
    if not match or match.is_completed or not match.is_current \
            or not (match.team1_id and match.team2_id):
        return
    state = DisplayState.query.filter_by(tournament_id=match.tournament_id).first()
    if not _clock_ran_out(state) or state.match_id not in (None, match.id):
        return
    t1, t2 = match.team1_score or 0, match.team2_score or 0
    clock = as_utc(state.timer_started_at).isoformat()
    entry = _winner_prompts.get(match.id)
    if entry is None or entry['clock'] != clock:
        if len(_winner_prompts) > 500:
            _winner_prompts.clear()
        entry = _winner_prompts[match.id] = {'clock': clock, 'sent': set(), 'level': False}
    if (t1, t2) in entry['sent']:
        return
    entry['sent'].add((t1, t2))
    if t1 == t2:
        entry['level'] = True
    socketio.emit('winner_pending', _prompt_payload(match, entry),
                  room=f'tournament_{match.tournament_id}')


def _prompt_payload(match, entry):
    """The winner prompt for `match` from its scores in the database."""
    t1, t2 = match.team1_score or 0, match.team2_score or 0
    level = t1 == t2
    winner = None if level else (match.team1 if t1 > t2 else match.team2)
    return {
        'match_id': match.id,
        'tournament_id': match.tournament_id,
        'team1_score': t1,
        'team2_score': t2,
        'winner_id': winner.id if winner else None,
        'winner_name': winner.name if winner else None,
        'is_overtime': level or entry['level'],
    }


def _open_winner_prompt(tournament_id):
    """The winner prompt still open for the tournament's current match (one
    was sent for the clock that is running now, and the match is still the
    current, unfinished match), with today's scores; else None."""
    if tournament_id is None:
        return None
    match = Match.query.filter_by(tournament_id=tournament_id, is_current=True).first()
    if not match or match.is_completed or not (match.team1_id and match.team2_id):
        return None
    entry = _winner_prompts.get(match.id)
    if not entry or not entry['sent']:
        return None
    state = DisplayState.query.filter_by(tournament_id=tournament_id).first()
    if not _clock_ran_out(state) or state.match_id not in (None, match.id) \
            or as_utc(state.timer_started_at).isoformat() != entry['clock']:
        return None
    return _prompt_payload(match, entry)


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
        if tv.tournament_id is not None:
            # A screen that went back to the pairing page (back button, kiosk
            # home page) ignores refresh_display: send it back to the live
            # page of its tournament (the live page ignores this for the
            # tournament it already shows)
            emit('redirect_to_live', {
                'code': tv.code, 'tournament_id': tv.tournament_id,
                'url': url_for('display.display_live', tournament_id=tv.tournament_id),
            }, to=f'tv_{tv_code}')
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
