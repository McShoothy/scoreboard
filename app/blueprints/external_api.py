"""
External API blueprint - Token-authenticated API for external systems.
"""
from flask import Blueprint, request, jsonify
from functools import wraps
import logging

from app import db, socketio
from app.models import APIToken, Match, Tournament, Team, DisplayState
from app.utils import sanitize_message, sanitize_text, json_body, parse_id
from app.brackets import complete_match_with_winner, MatchAlreadyCompleted
from app.realtime import emit_score_update, emit_match_complete, emit_display_update
from app import audit, scoring

logger = logging.getLogger(__name__)

external_api = Blueprint('external_api', __name__)


# ==================== Authentication ====================

def require_token(scope=None):
    """Decorator to require a valid API token with optional scope check."""
    def decorator(f):
        @wraps(f)
        def decorated_function(*args, **kwargs):
            # Get token from Authorization header
            auth_header = request.headers.get('Authorization', '')
            
            if not auth_header.startswith('Bearer '):
                return jsonify({
                    'error': 'Missing or invalid Authorization header',
                    'hint': 'Use: Authorization: Bearer <token>'
                }), 401
            
            raw_token = auth_header[7:]  # Remove 'Bearer ' prefix
            
            # Validate token
            token = APIToken.validate_token(raw_token)
            if not token:
                return jsonify({'error': 'Invalid or expired token'}), 401
            
            # Check permission scope
            if scope and not token.has_permission(scope):
                return jsonify({
                    'error': f'Token lacks required permission: {scope}',
                    'your_permissions': token.get_permissions()
                }), 403
            
            # Add token to request context
            request.api_token = token
            
            return f(*args, **kwargs)
        return decorated_function
    return decorator


def _scope_error(tournament_id):
    """Return a 403 response if the current token may not access this tournament."""
    try:
        tournament_id = int(tournament_id) if tournament_id is not None else None
    except (TypeError, ValueError):
        return jsonify({'error': 'Invalid tournament_id'}), 400
    if not request.api_token.can_access_tournament(tournament_id):
        return jsonify({'error': 'Token is not authorized for this tournament'}), 403
    return None


def _get_match_in_scope(match_id):
    """Fetch a match and check the token's tournament scope.

    Returns (match, None) or (None, error_response).
    """
    match = db.session.get(Match, match_id)
    if not match:
        return None, (jsonify({'error': 'Match not found'}), 404)
    err = _scope_error(match.tournament_id)
    if err:
        return None, err
    return match, None


# ==================== Tournament Endpoints ====================

@external_api.route('/tournament/<int:tournament_id>', methods=['GET'])
@require_token('tournament:read')
def get_tournament(tournament_id):
    """Get tournament information."""
    if (err := _scope_error(tournament_id)):
        return err
    tournament = db.session.get(Tournament, tournament_id)
    if not tournament:
        return jsonify({'error': 'Tournament not found'}), 404
    
    return jsonify({
        'tournament': tournament.to_dict(),
        'team_count': tournament.get_registered_team_count() if hasattr(tournament, 'get_registered_team_count') else 0
    })


@external_api.route('/tournament/<int:tournament_id>/current', methods=['GET'])
@require_token('match:read')
def get_current_match(tournament_id):
    """Get the current active match for a tournament."""
    if (err := _scope_error(tournament_id)):
        return err
    tournament = db.session.get(Tournament, tournament_id)
    if not tournament:
        return jsonify({'error': 'Tournament not found'}), 404
    
    current_match = Match.query.filter_by(tournament_id=tournament_id, is_current=True).first()
    
    if not current_match:
        return jsonify({
            'current_match': None,
            'message': 'No active match'
        })
    
    return jsonify({
        'current_match': current_match.to_dict(),
        'team1': current_match.team1.to_dict() if current_match.team1 else None,
        'team2': current_match.team2.to_dict() if current_match.team2 else None
    })


@external_api.route('/tournament/<int:tournament_id>/teams', methods=['GET'])
@require_token('team:read')
def get_tournament_teams(tournament_id):
    """Get all teams in a tournament."""
    if (err := _scope_error(tournament_id)):
        return err
    tournament = db.session.get(Tournament, tournament_id)
    if not tournament:
        return jsonify({'error': 'Tournament not found'}), 404
    
    teams = Team.query.filter_by(tournament_id=tournament_id).all()
    
    return jsonify({
        'tournament_id': tournament_id,
        'teams': [t.to_dict() for t in teams]
    })


# ==================== Match Endpoints ====================

@external_api.route('/match/<int:match_id>', methods=['GET'])
@require_token('match:read')
def get_match(match_id):
    """Get match details."""
    match, err = _get_match_in_scope(match_id)
    if err:
        return err
    
    return jsonify({
        'match': match.to_dict(),
        'team1': match.team1.to_dict() if match.team1 else None,
        'team2': match.team2.to_dict() if match.team2 else None
    })


@external_api.route('/match/<int:match_id>/score', methods=['POST'])
@require_token('score:write')
def update_match_score(match_id):
    """
    Update match score.
    
    Body: {"team1_score": 5, "team2_score": 3} (absolute) or
    {"team1_delta": 1} (a change, applied atomically like the iPad's taps).
    Only the tournament's current, unfinished match can be scored: a finished
    match answers 400, a match that is not the current one 409.
    """
    match, err = _get_match_in_scope(match_id)
    if err:
        return err
    match, changed, refused = scoring.change_score(match_id, json_body())
    if refused and refused.get('ok'):
        # The same tap_id was already applied: nothing changed
        match = db.session.get(Match, match_id)
    elif refused:
        return _score_refused(refused)
    if changed:
        emit_score_update(match, source='external_api')
    
    logger.info(f"External API score update: match={match_id}, score={match.team1_score}-{match.team2_score}")
    
    return jsonify({
        'success': True,
        'match': match.to_dict()
    })


@external_api.route('/match/<int:match_id>/add-point', methods=['POST'])
@require_token('score:write')
def add_point(match_id):
    """
    Add a point to a team's score (atomic: points from several sources at
    the same moment all count). Only the current, unfinished match.
    
    Body: {"team": 1} or {"team": 2} (a side), or {"team_id": 7} (a team:
    the point goes to that team even if the sides were just switched).
    Optional "tap_id": a resend with the same tap_id is counted once.
    """
    match, err = _get_match_in_scope(match_id)
    if err:
        return err

    data = json_body()
    team = data.get('team')

    if 'team_id' in data:
        change = {'team_id': data.get('team_id'), 'delta': 1}
    elif isinstance(team, bool) or team not in [1, 2]:
        return jsonify({'error': 'Invalid team, must be 1 or 2'}), 400
    else:
        change = {f'team{team}_delta': 1}
    if 'tap_id' in data:
        change['tap_id'] = data.get('tap_id')

    if not match.is_completed and not (match.team1_id and match.team2_id):
        return jsonify({'error': 'Match does not have two teams yet'}), 400

    match, changed, refused = scoring.change_score(match_id, change)
    if refused and refused.get('ok'):
        match = db.session.get(Match, match_id)  # same tap_id: already counted
    elif refused:
        return _score_refused(refused)
    if changed:
        emit_score_update(match, source='external_api')
    
    logger.info(f"External API add-point: match={match_id}, team={team}, score={match.team1_score}-{match.team2_score}")
    
    return jsonify({
        'success': True,
        'team1_score': match.team1_score,
        'team2_score': match.team2_score
    })


# Refusals of the scoring module as HTTP answers. A finished match stays 400
# (what this API always answered); a match that is not current is 409.
_SCORE_STATUS = {'not_found': 404, 'completed': 400, 'not_current': 409, 'invalid': 400}


def _score_refused(refused):
    return jsonify({'error': refused['error'], 'code': refused['code']}), \
        _SCORE_STATUS.get(refused['code'], 400)


def _complete(match, winner_id):
    """Record the result like every other path (advance, byes, next current
    match; the live match's clock keeps running when this is some other
    match) and tell the screens. A withdrawn team can't win, and a group
    match left out at playoff seeding can't get a result. When this
    finishes the tournament the screens switch to the champion.
    Returns (next_current, None) or (None, error response)."""
    from app.blueprints.api import _withdrawn_winner_error
    from app.brackets import left_out_reason
    left_out = left_out_reason(match)
    if left_out:
        return None, (jsonify({'error': left_out, 'code': 'left_out'}), 400)
    withdrawn_error = _withdrawn_winner_error(match, winner_id)
    if withdrawn_error:
        return None, (jsonify({'error': withdrawn_error, 'code': 'withdrawn'}), 400)
    state = DisplayState.for_tournament(match.tournament_id)  # (created and committed) first
    display_before = audit.display_snapshot(state)
    is_live = match.is_current or not Match.query.filter_by(
        tournament_id=match.tournament_id, is_current=True).first()
    try:
        next_current = complete_match_with_winner(match, winner_id, stop_clock=is_live)
    except MatchAlreadyCompleted:
        return None, (jsonify({'error': 'Match is already completed'}), 409)
    audit.record_match_completed(match)
    display_changed = audit.display_snapshot(state) != display_before
    if display_changed:
        audit.record_display_change(state, display_before)
    db.session.commit()
    emit_match_complete(match, next_current, source='external_api')
    if display_changed:
        emit_display_update(state)
    return next_current, None


@external_api.route('/match/<int:match_id>/set-winner', methods=['POST'])
@require_token('match:write')
def set_winner_auto(match_id):
    """
    Automatically determine and set the winner based on current scores.
    
    Body: {} (empty) or {"force_team": 1} to force a specific winner
    """
    match, err = _get_match_in_scope(match_id)
    if err:
        return err
    
    if match.is_completed:
        return jsonify({'error': 'Match is already completed'}), 400
    
    data = json_body()
    force_team = data.get('force_team')
    
    # Determine winner
    if force_team == 1:
        winner_id = match.team1_id
    elif force_team == 2:
        winner_id = match.team2_id
    elif match.team1_score > match.team2_score:
        winner_id = match.team1_id
    elif match.team2_score > match.team1_score:
        winner_id = match.team2_id
    else:
        return jsonify({
            'error': 'Scores are tied, cannot auto-determine winner',
            'hint': 'Use force_team to pick a winner'
        }), 400
    
    if not winner_id:
        return jsonify({'error': 'That slot has no team assigned yet'}), 400
    
    # Complete the match, advance the winner, pick the next current match
    # (the live match's clock keeps running when this is some other match)
    next_current, error = _complete(match, winner_id)
    if error:
        return error
    
    winner_team = db.session.get(Team, winner_id)
    
    logger.info(f"External API set-winner: match={match_id}, winner={winner_id}")
    
    return jsonify({
        'success': True,
        'winner_id': winner_id,
        'winner_name': winner_team.name if winner_team else None,
        'match': match.to_dict()
    })


@external_api.route('/match/<int:match_id>/complete', methods=['POST'])
@require_token('match:write')
def complete_match(match_id):
    """
    Complete a match with a specific winner.
    
    Body: {"winner_id": 5}
    """
    match, err = _get_match_in_scope(match_id)
    if err:
        return err
    
    if match.is_completed:
        return jsonify({'error': 'Match is already completed'}), 400
    
    data = json_body()
    winner_id = data.get('winner_id')
    try:
        winner_id = int(winner_id) if winner_id is not None else None
    except (TypeError, ValueError):
        winner_id = None
    
    if not winner_id:
        return jsonify({'error': 'winner_id is required'}), 400
    
    if winner_id not in [match.team1_id, match.team2_id]:
        return jsonify({'error': 'winner_id must be one of the teams in this match'}), 400
    
    # Complete the match, advance the winner, pick the next current match
    # (the live match's clock keeps running when this is some other match)
    next_current, error = _complete(match, winner_id)
    if error:
        return error
    
    winner_team = db.session.get(Team, winner_id)
    
    logger.info(f"External API complete: match={match_id}, winner={winner_id}")
    
    return jsonify({
        'success': True,
        'match': match.to_dict()
    })


# ==================== Display Control ====================

@external_api.route('/display/mode', methods=['POST'])
@require_token('display:write')
def set_display_mode():
    """
    Set TV display mode.
    
    Body: {"mode": "scoreboard", "tournament_id": 1}
    Modes: waiting, scoreboard, bracket, winner, message
    """
    data = json_body()
    if data.get('tournament_id') is None and request.api_token.tournament_id is not None:
        data['tournament_id'] = request.api_token.tournament_id  # scoped token: its tournament
    if data.get('tournament_id') is None:
        return jsonify({'error': 'tournament_id is required'}), 400
    tournament_id = parse_id(data.get('tournament_id'))
    if tournament_id is None:
        return jsonify({'error': 'Invalid tournament_id'}), 400
    # A tournament-scoped token may only point the display at its own tournament
    if (err := _scope_error(tournament_id)):
        return err
    if not db.session.get(Tournament, tournament_id):
        return jsonify({'error': 'Tournament not found'}), 404
    state = DisplayState.for_tournament(tournament_id)
    before = audit.display_snapshot(state)
    
    if 'mode' in data:
        state.mode = sanitize_text(data['mode'], max_length=50)
    if 'custom_message' in data:
        state.custom_message = sanitize_message(data['custom_message'])
    if 'winner_team_id' in data:
        state.winner_team_id = data['winner_team_id']
    
    audit.record_display_change(state, before)
    db.session.commit()
    
    # Emit to all displays
    emit_display_update(state)
    
    return jsonify({
        'success': True,
        'display_state': state.to_dict()
    })


# ==================== Timer Control ====================

@external_api.route('/countdown/start', methods=['POST'])
@require_token('timer:write')
def start_countdown():
    """
    Start the match countdown timer.
    
    Body: {"tournament_id": 1, "duration": 150} (duration in seconds)
    """
    data = json_body()
    duration = data.get('duration')
    if data.get('tournament_id') in (None, ''):
        return jsonify({'error': 'tournament_id is required'}), 400
    tournament_id = parse_id(data.get('tournament_id'))
    if tournament_id is None:
        return jsonify({'error': 'Invalid tournament_id'}), 400
    if (err := _scope_error(tournament_id)):
        return err
    
    # Get tournament for default duration
    tournament = db.session.get(Tournament, tournament_id)
    if not tournament:
        return jsonify({'error': 'Tournament not found'}), 404
    
    current = Match.query.filter_by(tournament_id=tournament.id, is_current=True).first()
    if current is None or current.is_completed or not (current.team1_id and current.team2_id):
        return jsonify({'error': 'There is no match to start. Pick the next match first.'}), 409
    
    from app.blueprints.socket_events import start_countdown as _start
    duration = _start(tournament.id, duration)
    
    logger.info(f"External API countdown start: tournament={tournament_id}, duration={duration}")
    
    return jsonify({
        'success': True,
        'duration': duration
    })


# ==================== Health & Info ====================

@external_api.route('/health', methods=['GET'])
def health_check():
    """Health check endpoint (no auth required). Also checks the database:
    503 with status "error" when it does not answer."""
    from app.health import db_check
    db_ok, _ = db_check()
    if not db_ok:
        return jsonify({
            'status': 'error',
            'version': '1.0',
            'api': 'RobotUprising Scoreboard External API',
            'db': 'error',
            'error': 'Database check failed',
        }), 503
    return jsonify({
        'status': 'ok',
        'version': '1.0',
        'api': 'RobotUprising Scoreboard External API',
        'db': 'ok',
    })


@external_api.route('/scopes', methods=['GET'])
def list_scopes():
    """List available permission scopes (no auth required)."""
    return jsonify({
        'scopes': APIToken.SCOPES,
        'description': {
            'tournament:read': 'Read tournament information',
            'match:read': 'Read match information and scores',
            'match:write': 'Complete matches and set winners',
            'score:read': 'Read scores',
            'score:write': 'Update scores and add points',
            'display:write': 'Control TV display modes',
            'timer:write': 'Start and stop match timers',
            'team:read': 'Read team information'
        }
    })
