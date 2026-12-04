"""
API blueprint - REST API routes for matches, display, TV, and registration.
"""
from flask import Blueprint, request, jsonify, session, url_for, current_app
from datetime import datetime, timezone, timedelta
import logging

from app import db, socketio
from app.models import Match, Tournament, Team, DisplayState, TVSession, as_utc, utc_now
from app.utils import sanitize_text, sanitize_message, generate_theme_css, THEMES, json_body, parse_id
from app.registration import register_team
from app.brackets import (complete_match_with_winner, MatchAlreadyCompleted, MatchNotCurrent,
                          find_last_result, undo_blocker, undo_match_result, ResultAlreadyUndone,
                          fed_matches,
                          BracketChanged, left_out_reason)
from app.realtime import (emit_score_update, emit_match_complete, emit_current_match_changed,
                          emit_display_update, emit_bracket_update, display_payload, match_summary)
from app import audit, presence, scoring
from app.blueprints.auth import login_required, api_login_required, admin_or_tv_required

logger = logging.getLogger(__name__)

api = Blueprint('api', __name__)


# ==================== Match API ====================

@api.route('/match/<int:match_id>', methods=['GET'])
@admin_or_tv_required
def get_match(match_id):
    """Get match details."""
    match = db.get_or_404(Match, match_id)
    return jsonify(match.to_dict())


@api.route('/match/<int:match_id>/score', methods=['POST'])
@api_login_required
def update_score(match_id):
    """Change the current match's score: {"team1_delta": 1} or
    {"team_id": 7, "delta": 1} (deltas, applied atomically; optional
    "tap_id" makes a resend count once) or the legacy {"team1_score": 5}.
    A finished match (409 'completed'), a match that is not current (409
    'not_current'), a missing match (404) or bad input (400 'invalid') is
    refused as {ok: false, code, error}; the admin match editor corrects
    results."""
    match, changed, answer = scoring.change_score(match_id, json_body())
    if answer:
        if answer.get('ok'):
            return jsonify(answer)  # a tap already applied (same tap_id)
        return jsonify(answer), scoring.HTTP_STATUS.get(answer['code'], 400)
    if changed:
        emit_score_update(match)
    return jsonify({**match.to_dict(), **scoring.ack(match)})


@api.route('/match/<int:match_id>/swap-teams', methods=['POST'])
@api_login_required
def swap_teams(match_id):
    """Swap team 1 and team 2 (ids and scores)."""
    match = db.get_or_404(Match, match_id)
    if match.is_completed:
        return jsonify({'error': 'Cannot swap teams in a completed match'}), 400
    
    # Swap IDs
    temp_id = match.team1_id
    match.team1_id = match.team2_id
    match.team2_id = temp_id
    
    # Swap scores
    temp_score = match.team1_score
    match.team1_score = match.team2_score
    match.team2_score = temp_score
    
    audit.record('match.swap', f'Swapped sides: now {audit.match_teams(match)}',
                 tournament_id=match.tournament_id, match_id=match.id,
                 details={'team1_id': match.team1_id, 'team2_id': match.team2_id,
                          'team1_score': match.team1_score, 'team2_score': match.team2_score})
    db.session.commit()
    
    # Team names moved too, so displays must reload the match, not just scores
    emit_score_update(match, swap=True)
    emit_current_match_changed(match)
    
    return jsonify(match.to_dict())


@api.route('/match/<int:match_id>/complete', methods=['POST'])
@api_login_required
def complete_match(match_id):
    """Complete a match with a winner: {"winner_id": N}.

    With "require_current": true (the iPad's winner confirm) the match must
    still be the tournament's current match: otherwise 409
    {code: 'not_current'} and nothing is saved, so a stale iPad can't finish
    a match another device has moved away from. The match list and other
    callers leave it out and may record a result for any unfinished match.
    A withdrawn team can't be the winner, and a group match left out at
    playoff seeding can't get a result (400; nor in the admin editor)."""
    match = db.get_or_404(Match, match_id)
    data = json_body()
    require_current = data.get('require_current') is True

    if match.is_completed:
        return jsonify({'error': 'Match is already completed'}), 400

    try:
        winner_id = int(data.get('winner_id'))
    except (TypeError, ValueError):
        return jsonify({'error': 'winner_id is required'}), 400
    if winner_id not in (match.team1_id, match.team2_id):
        return jsonify({'error': 'winner_id must be one of the teams in this match'}), 400
    not_current = (jsonify({'ok': False, 'code': 'not_current',
                            'error': 'Winner NOT saved: this match is no longer the current match '
                                     '(another device picked another match). Reload.'}), 409)
    if require_current and not match.is_current:
        return not_current
    left_out = left_out_reason(match)
    if left_out:
        return jsonify({'error': left_out, 'code': 'left_out'}), 400
    withdrawn_error = _withdrawn_winner_error(match, winner_id)
    if withdrawn_error:
        return jsonify({'error': withdrawn_error, 'code': 'withdrawn'}), 400

    # Fetch (or create) the display first: for_tournament() commits a new
    # row, which must not split the result from its audit entries
    state = DisplayState.for_tournament(match.tournament_id)
    display_before = audit.display_snapshot(state)
    # A result for some other match (e.g. from the match list) while another
    # match is live must not stop that match's clock or its scoreboard
    is_live = match.is_current or not Match.query.filter_by(
        tournament_id=match.tournament_id, is_current=True).first()
    try:
        next_current = complete_match_with_winner(match, winner_id, stop_clock=is_live,
                                                  require_current=require_current)
    except MatchNotCurrent:
        return not_current
    except MatchAlreadyCompleted:
        return jsonify({'error': 'Match is already completed'}), 409
    audit.record_match_completed(match)
    finished = match.tournament.status == 'completed'  # the screens now show the champion
    if is_live and not finished:
        # Monitors go back to the "next match" screen (same commit as the result)
        state.mode = 'waiting'
    if audit.display_snapshot(state) != display_before:
        audit.record_display_change(state, display_before)
    db.session.commit()

    emit_match_complete(match, next_current)
    if finished:
        emit_display_update(state)

    return jsonify(match.to_dict())


def _withdrawn_winner_error(match, winner_id):
    """Why `winner_id` can't win `match` because that team withdrew, or None."""
    from app.brackets import withdrawn_team_ids
    if winner_id in withdrawn_team_ids(match.tournament_id):
        name = audit.team_name(db.session.get(Team, winner_id), 'That team')
        return (f'{name} has withdrawn from this tournament, so it can\'t win a match. '
                f'Reinstate it in Admin (Teams & check-in) first if that was a mistake.')
    return None


@api.route('/match/<int:match_id>/set-current', methods=['POST'])
@api_login_required
def set_current_match(match_id):
    """Set a match as the current match."""
    match = db.get_or_404(Match, match_id)
    if match.is_completed:
        return jsonify({'error': 'Match is already completed'}), 400
    if not (match.team1_id and match.team2_id):
        return jsonify({'error': 'Match does not have two teams yet'}), 400
    left_out = left_out_reason(match)
    if left_out:
        return jsonify({'error': left_out, 'code': 'left_out'}), 400

    # Fetched (or created and committed) before anything changes
    state = DisplayState.for_tournament(match.tournament_id)
    previous = Match.query.filter_by(tournament_id=match.tournament_id, is_current=True).first()
    Match.query.filter_by(tournament_id=match.tournament_id, is_current=True).update({'is_current': False})
    match.is_current = True
    switched = previous is None or previous.id != match.id
    if switched:
        # The clock belonged to the previous match: stop it on every screen
        state.clear_timer()
        state.match_id = match.id
    audit.record('match.set_current', f'Current match: {audit.match_teams(match)}',
                 tournament_id=match.tournament_id, match_id=match.id,
                 details={'previous_match_id': previous.id if previous else None})
    db.session.commit()

    emit_current_match_changed(match)
    if switched:
        emit_display_update(state)

    return jsonify(match.to_dict())


# ==================== Undo last result (iPad) ====================

def _last_result_summary(match):
    winner_is_team1 = match.winner_id == match.team1_id
    winner, loser = (match.team1, match.team2) if winner_is_team1 else (match.team2, match.team1)
    winner_score, loser_score = ((match.team1_score, match.team2_score) if winner_is_team1
                                 else (match.team2_score, match.team1_score))
    summary = match_summary(match)
    return {
        'id': match.id,
        'round': match.round_number,
        'match_number': match.match_number,
        'round_label': summary['round_label'],
        'group_name': match.group_name,
        'team1': match.team1.to_dict() if match.team1 else None,
        'team2': match.team2.to_dict() if match.team2 else None,
        'team1_score': match.team1_score or 0,
        'team2_score': match.team2_score or 0,
        'winner': winner.to_dict() if winner else None,
        'loser': loser.to_dict() if loser else None,
        'winner_score': winner_score or 0,
        'loser_score': loser_score or 0,
        'winner_id': match.winner_id,
        'completed_at': _completed_at(match),
    }


def _completed_at(match):
    return as_utc(match.completed_at).isoformat() if match.completed_at else None


def _match_being_played(tournament_id, undone, state):
    """The tournament's current match when it is NOT `undone` and is being
    played (its clock was started, or it has points), else None."""
    from app.brackets import _untouched_since_undo
    live = Match.query.filter_by(tournament_id=tournament_id, is_current=True).first()
    if live is None or live.id == undone.id or live.is_completed:
        return None
    clock_running = bool(state and state.timer_started_at and state.match_id in (None, live.id))
    if clock_running:
        return live
    # Points count, except the score of a result just undone (kept for
    # correcting, nobody is playing it)
    if (live.team1_score or live.team2_score) and not _untouched_since_undo(live):
        return live
    return None


def _clears_live_score(live, undone):
    """Undoing `undone` pulls a team out of the live match, which has points:
    its score is cleared (undo-last with force)."""
    return bool((live.team1_score or live.team2_score) and live.id in fed_matches(undone))


def _being_played_text(live, undone=None):
    text = (f'{audit.team_name(live.team1)} vs {audit.team_name(live.team2)} is already being '
            f'played (clock running or points scored). Undo anyway? That match goes back to waiting')
    if undone is not None and _clears_live_score(live, undone):
        text += (f' and its score ({live.team1_score or 0}–{live.team2_score or 0}) is cleared, '
                 'because a team in it goes back to the reopened match')
    return text + '.'



def _clock_left(state):
    """Seconds left on the match clock (None if it isn't running)."""
    if not (state and state.timer_started_at and state.timer_duration):
        return None
    ends = as_utc(state.timer_started_at) + timedelta(seconds=state.timer_duration)
    return max(0, int((ends - utc_now()).total_seconds()))


@api.route('/tournament/<int:tournament_id>/last-result', methods=['GET'])
@api_login_required
def get_last_result(tournament_id):
    """The tournament's most recent real result and whether it can be undone.
    'warning' (with 'live_match') says when undoing it would take another
    match that is being played off the screens (undo-last then answers 409
    next_match_started unless forced)."""
    db.get_or_404(Tournament, tournament_id)
    match = find_last_result(tournament_id)
    if not match:
        return jsonify({'match': None, 'can_undo': False, 'reason': 'Nothing to undo'})
    state = DisplayState.query.filter_by(tournament_id=tournament_id).first()
    live = _match_being_played(tournament_id, match, state)
    # The live match's own score never blocks: undo-last asks first and
    # (forced) sends it back to waiting
    reason = undo_blocker(match, clearable=live.id if live is not None else None)
    result = {'match': _last_result_summary(match), 'can_undo': reason is None, 'reason': reason}
    if reason is None:
        if live is not None:
            result['warning'] = _being_played_text(live, match)
            result['live_match'] = {'id': live.id,
                                    'team1': live.team1.to_dict() if live.team1 else None,
                                    'team2': live.team2.to_dict() if live.team2 else None,
                                    'team1_score': live.team1_score or 0,
                                    'team2_score': live.team2_score or 0,
                                    'clock_left': _clock_left(state)}
    return jsonify(result)


@api.route('/tournament/<int:tournament_id>/undo-last', methods=['POST'])
@api_login_required
def undo_last_result(tournament_id):
    """Undo the last result the operator confirmed ({"match_id": N}).

    N must still be the tournament's last result, so the operator never undoes
    something they didn't see. The match reopens with its scores as the only
    current match, its clock cleared, and the tournament's screens show it.

    If another match is being played (it is current and its clock was
    started or it has points), the answer is 409 {code: 'next_match_started'}
    unless the body has "force": true; that match then goes back to waiting
    (its clock is stopped; what it had is kept in the audit entry).
    Forfeits of withdrawn teams are never the last result (see
    find_last_result): a withdrawal is undone with Reinstate."""
    tournament = db.get_or_404(Tournament, tournament_id)
    data = json_body()
    match_id = parse_id(data.get('match_id'))
    if match_id is None:
        return jsonify({'error': 'match_id is required'}), 400
    changed = (jsonify({'error': 'The last result changed; check it again before undoing',
                        'code': 'last_result_changed'}), 409)
    # Created (and committed) before anything changes, so the undo and its
    # audit entry are saved in one commit below
    state = DisplayState.for_tournament(tournament_id)
    last = find_last_result(tournament_id)
    if last is None or last.id != match_id:
        return changed
    # The iPad also sends back the winner and time it showed: the same match
    # may have been undone and re-decided since (by another iPad)
    if 'winner_id' in data and parse_id(data.get('winner_id')) != last.winner_id:
        return changed
    if 'completed_at' in data and (data.get('completed_at') or None) != _completed_at(last):
        return changed
    match = last
    live = _match_being_played(tournament_id, match, state)
    if live is not None and data.get('force') is not True:
        # a hard refusal says more than "undo anyway?"
        reason = undo_blocker(match, clearable=live.id)
        if reason:
            return jsonify({'error': reason, 'reason': reason}), 400
        return jsonify({'error': _being_played_text(live, match), 'code': 'next_match_started',
                        'live_match_id': live.id}), 409
    stopped = None
    if live is not None:
        stopped = {'match_id': live.id, 'teams': audit.match_teams(live),
                   'team1_score': live.team1_score or 0, 'team2_score': live.team2_score or 0,
                   'clock_left': _clock_left(state),
                   'score_cleared': _clears_live_score(live, match)}
    before = audit.match_state(match)
    winner_id = match.winner_id
    winner_name = audit.team_name(match.winner, None)
    loser_name = audit.team_name(match.team2 if winner_id == match.team1_id else match.team1, None)
    try:
        ok, reason = undo_match_result(match, keep_scores=True, claim=True,
                                       clearable=live.id if live is not None else None)
    except BracketChanged:
        return jsonify({'error': 'The bracket changed while undoing (the next match was just '
                                 'scored or completed); check it again',
                        'code': 'bracket_changed'}), 409
    except ResultAlreadyUndone:
        return changed
    if not ok:
        db.session.rollback()
        return jsonify({'error': reason, 'reason': reason}), 400

    # The reopened match is the tournament's only current match
    Match.query.filter(Match.tournament_id == tournament_id, Match.id != match.id,
                       Match.is_current == True).update(  # noqa: E712
        {'is_current': False}, synchronize_session='fetch')
    match.is_current = True

    display_before = audit.display_snapshot(state)
    state.mode = 'scoreboard'
    state.match_id = match.id
    state.clear_timer()
    if state.winner_team_id and state.winner_team_id == winner_id:
        state.winner_team_id = None
    audit.record_display_change(state, display_before, source='ipad')

    round_label = match_summary(match)['round_label']
    scores = (match.team1_score, match.team2_score)
    if winner_id != match.team1_id:
        scores = scores[::-1]
    details = {'before': before, 'after': audit.match_state(match)}
    if stopped:
        details['stopped_live_match'] = stopped
    audit.record('match.undo',
                 f'Undid result: {winner_name or "?"} beat {loser_name or "?"} '
                 f'{audit.score_text(*scores)} ({round_label}); match reopened'
                 + (f'; {stopped["teams"]} ({audit.score_text(stopped["team1_score"], stopped["team2_score"])}'
                    f') was being played and went back to waiting'
                    + (' with its score cleared' if stopped['score_cleared'] else '')
                    if stopped else ''),
                 tournament_id=tournament_id, match_id=match.id, source='ipad',
                 details=details)
    db.session.commit()

    emit_current_match_changed(match)
    emit_bracket_update(tournament_id)
    emit_score_update(match, undo=True)
    emit_display_update(state)
    logger.info('Undo last result: tournament=%s match=%s', tournament.id, match.id)
    team1, team2 = audit.team_name(match.team1), audit.team_name(match.team2)
    t1, t2 = match.team1_score or 0, match.team2_score or 0
    message = (f'Result undone – {team1} vs {team2} is live again with scores {t1}–{t2}. '
               'Pick the right winner when it is decided.')
    if stopped:
        message += (f' {stopped["teams"]} went back to waiting'
                    + (' and its score was cleared.' if stopped['score_cleared'] else '.'))
    return jsonify({'success': True, 'match': match.to_dict(), 'message': message,
                    'team1_score': t1, 'team2_score': t2,
                    'stopped_match_id': stopped['match_id'] if stopped else None})


@api.route('/tournament/<int:tournament_id>/bracket')
@admin_or_tv_required
def get_bracket(tournament_id):
    """Get tournament bracket."""
    matches = Match.query.filter_by(tournament_id=tournament_id).order_by(Match.round_number, Match.match_number).all()
    return jsonify([m.to_dict() for m in matches])


@api.route('/tournament/<int:tournament_id>/next-match', methods=['GET'])
@admin_or_tv_required
def get_next_match(tournament_id):
    """What the monitors' 'Next match' (waiting) screen shows: the current
    match if there is one, else the match that will be played next, in the
    order the bracket really plays them. 'upcoming' is the match after the
    current one (the monitors' 'Playing next'), or null when that still
    depends on the current match's result."""
    db.get_or_404(Tournament, tournament_id)
    from app.brackets import upcoming_match

    def summary(m, **extra):
        if m is None:
            return None
        return {'id': m.id, 'round_number': m.round_number, 'match_number': m.match_number,
                'round_label': match_summary(m)['round_label'],
                'team1': m.team1.to_dict() if m.team1 else None,
                'team2': m.team2.to_dict() if m.team2 else None,
                'is_continuity': False, **extra}

    current = Match.query.filter_by(tournament_id=tournament_id, is_current=True).first()
    if current is not None and current.is_completed:
        current = None
    upcoming = upcoming_match(tournament_id, current)
    shown = current or upcoming
    return jsonify({
        'next_match': summary(shown, is_current=current is not None),
        'upcoming': summary(upcoming) if current is not None else None,
    })


@api.route('/tournament/<int:tournament_id>/stats', methods=['GET'])
@admin_or_tv_required
def get_tournament_stats(tournament_id):
    """Get tournament statistics."""
    db.get_or_404(Tournament, tournament_id)
    
    total_matches = Match.query.filter_by(tournament_id=tournament_id).count()
    completed_matches = Match.query.filter_by(tournament_id=tournament_id, is_completed=True).count()
    current_match = Match.query.filter_by(tournament_id=tournament_id, is_current=True).first()
    
    return jsonify({
        'total': total_matches,
        'completed': completed_matches,
        'remaining': total_matches - completed_matches,
        'has_current_match': current_match is not None,
        'current_round': current_match.round_number if current_match else None
    })


@api.route('/tournament/<int:tournament_id>/timer', methods=['POST'])
@api_login_required
def update_tournament_timer(tournament_id):
    """Update tournament timer duration."""
    tournament = db.get_or_404(Tournament, tournament_id)
    data = json_body()
    
    if 'timer_duration' in data:
        try:
            duration = int(data['timer_duration'])
        except (TypeError, ValueError):
            return jsonify({'error': 'timer_duration must be an integer (seconds)'}), 400
        if not 1 <= duration <= 24 * 3600:
            return jsonify({'error': 'timer_duration out of range'}), 400
        before = tournament.timer_duration
        tournament.timer_duration = duration
        if before != duration:
            audit.record('tournament.timer', f'Match timer set to {duration // 60}:{duration % 60:02d}',
                         tournament_id=tournament.id, details={'before': before, 'after': duration})
        db.session.commit()
    
    return jsonify({'success': True, 'timer_duration': tournament.timer_duration})


@api.route('/tournament/<int:tournament_id>/teams', methods=['GET'])
@admin_or_tv_required
def api_get_tournament_teams(tournament_id):
    """Get all teams in a tournament."""
    tournament = db.get_or_404(Tournament, tournament_id)
    teams = Team.query.filter_by(tournament_id=tournament_id).order_by(Team.registered_at).all()
    
    return jsonify({
        'tournament': tournament.to_public_dict(),
        'teams': [t.to_dict() for t in teams]
    })


# ==================== Display API ====================

def _tournament_arg(value):
    """Parse an optional tournament id from query/JSON input."""
    return parse_id(value)


def _required_tournament(value):
    """Resolve the tournament a display request is about.

    Returns (tournament_id, None) or (None, error response). tournament_id is
    required so a request never silently targets some other tournament's
    screens."""
    tournament_id = _tournament_arg(value)
    if tournament_id is None:
        return None, (jsonify({'error': 'tournament_id is required'}), 400)
    if not db.session.get(Tournament, tournament_id):
        return None, (jsonify({'error': 'Tournament not found'}), 404)
    return tournament_id, None


@api.route('/display/state', methods=['GET'])
def get_display_state():
    """Current display state of a tournament (?tournament_id= is required)."""
    tournament_id, error = _required_tournament(request.args.get('tournament_id'))
    if error:
        return error
    state = DisplayState.for_tournament(tournament_id)
    return jsonify(display_payload(state))


@api.route('/display/mode', methods=['POST'])
@admin_or_tv_required
def set_display_mode():
    """Set display mode for a tournament's monitors."""
    data = json_body()
    tournament_id, error = _required_tournament(data.get('tournament_id'))
    if error:
        return error
    
    if 'admin_id' not in session:
        # A monitor (TV session, not logged in) only reports that its 3-2-1
        # countdown finished. Anything else would let any visitor who opens
        # /display take over every screen.
        tv = db.session.get(TVSession, session.get('tv_session_id'))
        if tv is None or set(data) - {'mode', 'tournament_id'} or data.get('mode') != 'scoreboard' \
                or tv.tournament_id != tournament_id:
            return jsonify({'error': 'Monitors may only switch to the scoreboard'}), 403
        state = DisplayState.for_tournament(tournament_id)
        if state.mode != 'countdown':
            return jsonify(state.to_dict())  # already moved on; nothing to do
        state.mode = 'scoreboard'
        audit.record('display.mode', 'Display: countdown finished, showing scoreboard',
                     tournament_id=tournament_id, details={'before': 'countdown', 'after': 'scoreboard'})
        db.session.commit()
        emit_display_update(state)
        return jsonify(state.to_dict())
    
    state = DisplayState.for_tournament(tournament_id)
    before = audit.display_snapshot(state)
    
    if 'mode' in data:
        state.mode = sanitize_text(data['mode'], max_length=50)
    if 'custom_message' in data:
        state.custom_message = sanitize_message(data['custom_message'])
    if 'winner_team_id' in data:
        state.winner_team_id = _tournament_arg(data['winner_team_id'])
    if 'show_players' in data:
        state.show_players = bool(data['show_players'])
    if 'theme' in data and data['theme'] in THEMES:
        state.theme = data['theme']
    
    audit.record_display_change(state, before)
    db.session.commit()
    emit_display_update(state)
    
    return jsonify(state.to_dict())


@api.route('/display/theme', methods=['POST'])
@login_required
def set_display_theme():
    """Set the display theme of one tournament (tournament_id is required)."""
    data = json_body()
    if not data:
        return jsonify({'error': 'No JSON data received'}), 400
    
    theme_id = data.get('theme')
    
    if not theme_id:
        return jsonify({'error': 'No theme specified'}), 400
    
    if theme_id not in THEMES:
        return jsonify({'error': f'Invalid theme: {theme_id}', 'valid_themes': list(THEMES.keys())}), 400
    
    tournament_id, error = _required_tournament(data.get('tournament_id'))
    if error:
        return error
    state = DisplayState.for_tournament(tournament_id)
    before = audit.display_snapshot(state)
    state.theme = theme_id
    audit.record_display_change(state, before)
    db.session.commit()
    
    presence.note_activity(tournament_id)
    socketio.emit('theme_change', {
        'theme': theme_id,
        'tournament_id': tournament_id,
        'theme_css': generate_theme_css(theme_id)
    })
    
    return jsonify({'success': True, 'theme': theme_id})


@api.route('/themes', methods=['GET'])
def get_themes():
    """Get all available themes."""
    themes_list = []
    for theme_id, theme_data in THEMES.items():
        themes_list.append({
            'id': theme_id,
            'name': theme_data['name'],
            'type': theme_data['type'],
            'primary': theme_data['primary']
        })
    return jsonify(themes_list)


# ==================== TV Session API ====================

@api.route('/tv/pair', methods=['POST'])
@login_required
def pair_tv_api():
    """Pair with a TV using its code."""
    data = json_body()
    code = str(data.get('code', '')).upper()
    
    tv_session = TVSession.query.filter_by(code=code, is_active=True).first()
    if tv_session:
        tv_codes = session.get('tv_codes', [])
        if code not in tv_codes:
            tv_codes.append(code)
        session['tv_codes'] = tv_codes
        session['tv_code'] = code
        
        socketio.emit('controller_connected', {
            'code': tv_session.code,
            'admin': session.get('admin_username', 'Unknown')
        }, room=f'tv_{tv_session.code}')
        
        return jsonify({'success': True, 'tv_session': tv_session.to_dict()})
    return jsonify({'success': False, 'error': 'Invalid code'}), 404


@api.route('/tv/pair-all', methods=['POST'])
@login_required
def pair_all_tvs_api():
    """Pair with all TVs that are on right now (connected, or heartbeat
    within 2 minutes); long-gone screens are left out."""
    online = _online_tv_codes()
    tv_sessions = [tv for tv in TVSession.query.filter_by(is_active=True).all()
                   if _seen_recently(tv, online)]
    
    if not tv_sessions:
        return jsonify({'success': False, 'error': 'No TVs are on right now. Open /display on each TV first.'}), 404
    
    paired_codes = []
    for tv_session in tv_sessions:
        paired_codes.append(tv_session.code)
        
        socketio.emit('controller_connected', {
            'code': tv_session.code,
            'admin': session.get('admin_username', 'Unknown'),
            'control_all': True
        }, room=f'tv_{tv_session.code}')
    
    session['tv_codes'] = paired_codes
    session['tv_code'] = paired_codes[0] if paired_codes else None
    session['control_all_tvs'] = True
    
    return jsonify({
        'success': True, 
        'count': len(paired_codes),
        'codes': paired_codes
    })


@api.route('/tv/unpair', methods=['POST'])
@login_required
def unpair_tv_api():
    """Unpair from all TVs."""
    old_codes = session.pop('tv_codes', [])
    old_code = session.pop('tv_code', None)
    session.pop('control_all_tvs', None)
    
    if old_code and old_code not in old_codes:
        old_codes.append(old_code)
    
    for code in old_codes:
        socketio.emit('controller_disconnected', {
            'code': code
        }, room=f'tv_{code}')
    
    return jsonify({'success': True})


def _online_tv_codes():
    """Codes of the TV pages connected right now (app.presence)."""
    try:
        return {tv.get('tv_code') for tv in presence.live_tvs() if tv.get('tv_code')}
    except Exception:  # noqa: BLE001 - presence never breaks an API call
        logger.exception('Could not read live TVs')
        return set()


def _seen_recently(tv, online_codes):
    """Connected now, or heartbeat within the last 2 minutes."""
    if tv.code in online_codes:
        return True
    return bool(tv.last_seen and as_utc(tv.last_seen) > utc_now() - timedelta(minutes=2))


@api.route('/tv/validate', methods=['POST'])
@login_required
def validate_tv_codes():
    """Which of an iPad's TV codes are still alive ('active'/'inactive').
    With tournament_id, codes whose TV now follows ANOTHER tournament are
    listed in 'moved' ({code: tournament name} in 'moved_to'), so that
    iPad drops them instead of showing them as connected."""
    data = json_body()
    codes = data.get('codes', [])
    if not isinstance(codes, list):
        codes = []
    tournament_id = _tournament_arg(data.get('tournament_id'))
    
    if not codes:
        return jsonify({'active': [], 'inactive': [], 'moved': [], 'moved_to': {}})
    
    online = _online_tv_codes()
    active, inactive, moved, moved_to = [], [], [], {}
    for code in codes:
        tv = TVSession.query.filter_by(code=str(code).upper()[:6], is_active=True).first()
        if tournament_id is not None and tv and tv.tournament_id is not None \
                and tv.tournament_id != tournament_id:
            moved.append(code)
            moved_to[str(code)] = tv.tournament.name if tv.tournament else None
        elif tv and _seen_recently(tv, online):
            active.append(code)
        else:
            inactive.append(code)
    
    return jsonify({'active': active, 'inactive': inactive, 'moved': moved, 'moved_to': moved_to})


@api.route('/tv/sessions')
@login_required
def get_tv_sessions():
    """TV sessions seen in the last 30 minutes (with ?tournament_id=, only
    those following that tournament or no tournament). 'online' is true only
    while a TV page with that code is connected right now."""
    cutoff_time = datetime.now(timezone.utc) - timedelta(minutes=30)
    query = TVSession.query.filter(
        TVSession.is_active == True,  # noqa: E712
        TVSession.last_seen >= cutoff_time
    )
    tournament_id = _tournament_arg(request.args.get('tournament_id'))
    if tournament_id is not None:
        # Don't grab monitors that are showing another tournament
        query = query.filter((TVSession.tournament_id == tournament_id) | TVSession.tournament_id.is_(None))
    online = _online_tv_codes()
    return jsonify([{**s.to_dict(), 'online': s.code in online} for s in query.all()])


@api.route('/tv/<code>/state', methods=['GET'])
def get_tv_state(code):
    """Get TV state."""
    tv_session = TVSession.query.filter_by(code=code.upper(), is_active=True).first()
    if tv_session:
        tv_session.last_seen = datetime.now(timezone.utc)
        db.session.commit()
        return jsonify(tv_session.to_dict())
    return jsonify({'error': 'Not found'}), 404


@api.route('/tv/<code>/heartbeat', methods=['POST'])
def tv_heartbeat(code):
    """TV heartbeat to stay active."""
    tv_session = TVSession.query.filter_by(code=code.upper(), is_active=True).first()
    if tv_session:
        tv_session.last_seen = utc_now()
        db.session.commit()
        presence.touch_tv(tv_session.code)
        return jsonify({'success': True, 'last_seen': tv_session.last_seen.isoformat()})
    return jsonify({'error': 'TV not found'}), 404


@api.route('/tv/<code>/control', methods=['POST'])
@login_required
def control_tv(code):
    """Device commands for one screen: assign it to a tournament
    ({"tournament_id": N}) and/or send it to that tournament's live page
    ({"redirect_to_live": true}).

    What a screen shows is not set here: every screen following a tournament
    shows that tournament's DisplayState (/api/display/mode). Display fields
    in the body (mode, custom_message, ...) are ignored."""
    tv_session = TVSession.query.filter_by(code=code.upper(), is_active=True).first()
    if not tv_session:
        return jsonify({'error': 'TV not found'}), 404
    
    data = json_body()
    
    if 'tournament_id' in data:
        tournament_id, error = _required_tournament(data['tournament_id'])
        if error:
            return error
        before = tv_session.tournament_id
        if before is not None and before != tournament_id and data.get('force') is not True:
            # Showing another tournament: never take a screen away silently
            showing = db.session.get(Tournament, before)
            showing_name = showing.name if showing else f'tournament {before}'
            return jsonify({
                'error': f'TV {tv_session.code} is showing {showing_name}. '
                         f'Move it to this tournament?',
                'code': 'tv_in_use',
                'current_tournament_id': before,
                'current_tournament_name': showing.name if showing else None,
            }), 409
        tv_session.tournament_id = tournament_id
        if before != tournament_id:
            tournament = db.session.get(Tournament, tournament_id)
            audit.record('tv.assign', f'TV {tv_session.code} assigned to {tournament.name}',
                         tournament_id=tournament_id,
                         details={'code': tv_session.code, 'before_tournament_id': before,
                                  'after_tournament_id': tournament_id})
        db.session.commit()
    
    if data.get('redirect_to_live') and tv_session.tournament_id:
        live_url = url_for('display.display_live', tournament_id=tv_session.tournament_id)
        socketio.emit('redirect_to_live', {
            'code': tv_session.code,
            'url': live_url,
            'tournament_id': tv_session.tournament_id
        }, room=f'tv_{tv_session.code}')
    
    # Pairing feedback for the screen (and, on the landing page, its assignment)
    socketio.emit('tv_control', {
        'code': tv_session.code,
        'tournament_id': tv_session.tournament_id
    }, room=f'tv_{tv_session.code}')
    
    return jsonify({'success': True, 'tv_session': tv_session.to_dict()})


# ==================== Event health ====================

@api.route('/health', methods=['GET'])
@api_login_required
def event_health():
    """Live event health for /admin/health (polled every few seconds): server,
    database, running tournaments with their screens and controllers, recent
    audit entries and warnings. Admins only; a JSON 401 otherwise so the
    polling page can say it was logged out."""
    from app.health import build_health
    response = jsonify(build_health())
    response.headers['Cache-Control'] = 'no-store'
    return response


# ==================== Registration API ====================

@api.route('/register/validate-code', methods=['POST'])
def api_validate_code():
    """Validate a tournament registration code."""
    from app.registration import normalize_code
    data = json_body()
    code = normalize_code(data.get('code'))
    
    tournament = Tournament.query.filter_by(registration_code=code).first() if code else None
    if not tournament:
        return jsonify({'valid': False, 'error': 'Invalid tournament code'})
    
    can_register, message = tournament.can_register()
    
    return jsonify({
        'valid': True,
        'can_register': can_register,
        'message': message,
        'tournament': tournament.to_public_dict()
    })


@api.route('/register/team', methods=['POST'])
def api_register_team():
    """API endpoint to register a team."""
    from app.registration import (normalize_code, non_text_error, registration_throttled,
                                  THROTTLED_MESSAGE, status_token, client_address,
                                  note_registration, resubmitted_team)
    data = json_body()

    code = normalize_code(data.get('code'))
    tournament = Tournament.query.filter_by(registration_code=code).first() if code else None
    if not tournament:
        return jsonify({'success': False, 'error': 'Invalid tournament code'}), 400
    error = non_text_error(data)
    if error:
        return jsonify({'success': False, 'error': error}), 400

    ip = client_address()
    earlier = resubmitted_team(tournament, data, ip)
    if earlier is not None:
        # A retry of a request that already registered this team
        return jsonify({
            'success': True,
            'duplicate': True,
            'team': earlier.to_dict(),
            'confirmed': earlier.is_confirmed,
            'status_url': url_for('register.team_status', token=status_token(earlier), _external=True),
            'message': 'Already registered',
        })
    if registration_throttled():
        return jsonify({'success': False, 'error': THROTTLED_MESSAGE}), 429

    team, error = register_team(tournament, data, ip=ip, commit=False)
    if error:
        note_registration(False)
        return jsonify({'success': False, 'error': error}), 400
    audit.record_team_registered(team, tournament)
    db.session.commit()  # the team and its audit entry together
    note_registration(True)

    socketio.emit('team_registered', {
        'tournament_id': tournament.id,
        'team': team.to_dict()
    })
    
    return jsonify({
        'success': True,
        'team': team.to_dict(),
        'confirmed': team.is_confirmed,
        'status_url': url_for('register.team_status', token=status_token(team), _external=True),
        'message': 'Awaiting admin confirmation' if not team.is_confirmed else 'Successfully registered'
    })


# ==================== Test API ====================

@api.route('/test/generate-brackets', methods=['POST'])
@api_login_required
def test_generate_brackets():
    """Test bracket generation for all formats and team counts.

    Development/testing only: it writes (and deletes) tournaments in the
    database, so it is disabled on a production server.
    """
    if not (current_app.config.get('TESTING') or current_app.debug):
        return jsonify({'error': 'Not found'}), 404
    from app.brackets import (
        create_single_elimination_bracket,
        create_double_elimination_bracket,
        create_round_robin,
        create_round_robin_playoffs,
        create_swiss_round
    )
    
    formats = {
        'single_elimination': create_single_elimination_bracket,
        'double_elimination': create_double_elimination_bracket,
        'round_robin': create_round_robin,
        'round_robin_playoffs': create_round_robin_playoffs,
        'swiss': create_swiss_round
    }
    
    team_counts = [2, 3, 4, 64]
    results = {}
    
    for fmt_name, fmt_func in formats.items():
        results[fmt_name] = {}
        
        for count in team_counts:
            # Create temp tournament
            t = Tournament(
                name=f'Test {fmt_name} {count}',
                format=fmt_name,
                owner_id=session.get('admin_id', 1)
            )
            db.session.add(t)
            db.session.commit()
            
            try:
                # Create teams
                team_ids = []
                for i in range(count):
                    team = Team(
                        name=f'T{i+1}', 
                        player1=f'P{i+1}a', 
                        player2=f'P{i+1}b', 
                        tournament_id=t.id
                    )
                    db.session.add(team)
                    db.session.commit()
                    team_ids.append(team.id)
                
                # Generate bracket
                fmt_func(t.id, team_ids)
                
                # Collect results
                matches = Match.query.filter_by(tournament_id=t.id).order_by(Match.round_number, Match.match_number).all()
                
                match_data = []
                for m in matches:
                    match_data.append({
                        'round': m.round_number,
                        'match_num': m.match_number,
                        'type': m.match_type,
                        'team1': m.team1.name if m.team1 else 'BYE/TBD',
                        'team2': m.team2.name if m.team2 else 'BYE/TBD',
                        'next_match_id': m.next_match_id
                    })
                
                results[fmt_name][count] = {
                    'match_count': len(matches),
                    'matches': match_data
                }
                
            except Exception as e:
                results[fmt_name][count] = {
                    'error': str(e)
                }
            finally:
                # Cleanup
                Match.query.filter_by(tournament_id=t.id).delete()
                Team.query.filter_by(tournament_id=t.id).delete()
                db.session.delete(t)
                db.session.commit()
                
    return jsonify(results)
