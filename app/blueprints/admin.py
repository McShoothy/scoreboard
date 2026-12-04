"""
Admin blueprint - handles tournament, team, user, and API token management.
"""
from flask import Blueprint, render_template, request, redirect, url_for, session, flash, jsonify
from datetime import datetime, timezone
import logging
import json

from app import db, socketio
from app.models import Team, Tournament, Match, Admin, APIToken, TVSession, DisplayState, AuditLog, utc_now, as_utc
from app.utils import sanitize_text, parse_score, json_body, parse_id
from app.registration import (
    validate_team, name_taken, normalize_code, valid_code, CODE_RULE,
)
from app.blueprints.auth import login_required
from app.brackets import (
    FORMATS, generate_bracket, calculate_standings, seed_playoffs, create_next_swiss_round,
    complete_match_with_winner, MatchAlreadyCompleted, undo_match_result, ResultAlreadyUndone, set_next_current_match,
    PLAYOFF_ROUND, playoff_cut_tie, match_label, withdrawn_team_ids, forfeit_withdrawn,
    mark_finished_if_done, history_floor,
)
from app.realtime import (
    emit_score_update, emit_match_complete, emit_current_match_changed, emit_bracket_update,
    emit_display_update,
)
from app import audit, presence

logger = logging.getLogger(__name__)

admin = Blueprint('admin', __name__)

VALID_FORMATS = set(FORMATS)


def _int_or(value, default):
    """Parse an int from form/JSON input, falling back to default on bad input."""
    try:
        return int(str(value).strip())
    except (TypeError, ValueError):
        return default


def _team_in_matches(team_id):
    return Match.query.filter(
        (Match.team1_id == team_id) | (Match.team2_id == team_id) | (Match.winner_id == team_id)
    ).first() is not None


def _team_ids_in_matches(tournament_id=None):
    """Ids of teams that appear in a match (of this tournament, or of any):
    they can't be removed, only renamed or withdrawn."""
    q = Match.query
    if tournament_id is not None:
        q = q.filter(Match.tournament_id == tournament_id)
    ids = set()
    for row in q.with_entities(Match.team1_id, Match.team2_id, Match.winner_id):
        ids.update(t for t in row if t)
    return ids


def _clear_display_refs(team_id):
    """Displays showing this team as winner must let go before it is deleted."""
    DisplayState.query.filter_by(winner_team_id=team_id).update({'winner_team_id': None})


def _min_teams_for(format_type):
    return 4 if format_type == 'round_robin_playoffs' else 2


MAX_TEAMS_LIMIT = 128


def _team_limits(form, format_type, registered=0):
    """((min_teams, max_teams), error, note) from a create/settings form.

    Both are kept within 2..128; min is raised to what the format needs; min
    above max (which could never start) and max below the teams already
    registered are refused.
    """
    fmt_min = _min_teams_for(format_type)
    max_teams = min(MAX_TEAMS_LIMIT, max(2, _int_or(form.get('max_teams'), 16)))
    min_teams = min(MAX_TEAMS_LIMIT, max(2, _int_or(form.get('min_teams'), fmt_min)))
    note = None
    if min_teams < fmt_min:
        min_teams = fmt_min
        note = f'Min teams raised to {fmt_min}: {FORMATS.get(format_type, format_type)} needs at least {fmt_min}.'
    if min_teams > max_teams:
        return None, (f'Min teams ({min_teams}) can\'t be more than max teams ({max_teams}): '
                      'the tournament could never start. Fix the numbers and try again.'), None
    if max_teams < registered:
        return None, (f'{registered} teams are already registered, so max teams can\'t be below '
                      f'{registered}. Remove teams first.'), None
    return (min_teams, max_teams), None, note


def _teams_needed(tournament):
    """Confirmed teams needed to start: the same rule the start route uses."""
    return max(tournament.min_teams or 2, _min_teams_for(tournament.format))


def _bracket_exists(tournament_id):
    return Match.query.filter_by(tournament_id=tournament_id).first() is not None


def _tournament_live(tournament):
    """Started (status in_progress, or 'ready' for a bracket made at creation)
    and not finished: deleting it would stop a running event."""
    if tournament.status not in ('in_progress', 'ready'):
        return False
    return Match.query.filter_by(tournament_id=tournament.id, is_completed=False).first() is not None


def _registration_qr(url):
    """Registration QR as a data URI, made here so it works without internet
    and the URL is not sent to an outside service."""
    import base64
    import io
    import qrcode
    qr = qrcode.QRCode(version=1, box_size=8, border=2)
    qr.add_data(url)
    qr.make(fit=True)
    buffer = io.BytesIO()
    qr.make_image(fill_color='black', back_color='white').save(buffer, format='PNG')
    return 'data:image/png;base64,' + base64.b64encode(buffer.getvalue()).decode()


def _audit_tournament_created(tournament, registration, team_ids=None):
    details = {'name': tournament.name, 'format': tournament.format,
               'timer_duration': tournament.timer_duration, 'registration': registration}
    if team_ids is not None:
        details['team_ids'] = team_ids
    audit.record('tournament.create',
                 f'Tournament "{tournament.name}" created ({FORMATS.get(tournament.format, tournament.format)})',
                 tournament_id=tournament.id, details=details)


def _audit_bracket_generated(tournament, team_ids):
    count = Match.query.filter_by(tournament_id=tournament.id).count()
    audit.record('bracket.generate',
                 f'Bracket generated: {FORMATS.get(tournament.format, tournament.format)}, '
                 f'{len(team_ids)} teams, {count} matches',
                 tournament_id=tournament.id,
                 details={'format': tournament.format, 'team_ids': list(team_ids), 'matches': count})


_EDIT_ACTIONS = {
    'reset': ('match.reset', 'Match reset'),
    'mark_complete': ('match.complete', 'Result set'),
    'set_current': ('match.set_current', 'Made current'),
}


def _audit_match_edit(match, action, before):
    """Admin match editor: what changed, before -> after."""
    after = audit.match_state(match)
    changed = {k: {'before': before[k], 'after': after[k]} for k in after if before[k] != after[k]}
    audit_action, label = _EDIT_ACTIONS.get(action, ('match.edit', 'Match edited'))
    if action == 'mark_complete':
        label = f'Result set by admin: {audit.result_text(match)}'
    elif not changed and action not in _EDIT_ACTIONS:
        return
    parts = [label] if action == 'mark_complete' else [label + ':', audit.match_teams(match)]
    if action != 'mark_complete' and ('team1_score' in changed or 'team2_score' in changed):
        parts.append(f"(score {audit.score_text(before['team1_score'], before['team2_score'])} → "
                     f"{audit.score_text(after['team1_score'], after['team2_score'])})")
    audit.record(audit_action, ' '.join(parts), tournament_id=match.tournament_id, match_id=match.id,
                 details={'action': action, 'before': before, 'after': after, 'changed': sorted(changed)})


# ==================== Dashboard ====================

@admin.route('/')
@login_required
def admin_index():
    """Admin dashboard."""
    teams = Team.query.all()
    tournaments = Tournament.query.order_by(Tournament.id.desc()).all()
    # Event-day links for tournaments that are not finished
    active = [t for t in tournaments if t.status not in ('completed', 'cancelled')]
    return render_template('admin/index.html', teams=teams, tournaments=tournaments,
                           active_tournaments=active[:6])


# ==================== Team Management ====================

@admin.route('/teams', methods=['GET', 'POST'])
@login_required
def manage_teams():
    """Manage global teams."""
    if request.method == 'POST':
        target_id = _int_or(request.form.get('tournament_id'), None)
        if target_id is not None:
            # Straight into a tournament, as on its Registrations page
            tournament = db.get_or_404(Tournament, target_id)
            team, error = _add_team_to_tournament(tournament, request.form)
            if error:
                flash(error, 'error')
            else:
                flash(f'Team "{team.name}" added to {tournament.name}', 'success')
            return redirect(url_for('admin.manage_teams'))

        # The team pool: picked when creating a tournament with registration closed
        fields, error = validate_team(request.form.get('name'), request.form.get('player1'),
                                      request.form.get('player2'), require_players=False)
        if error:
            flash(error, 'error')
            return redirect(url_for('admin.manage_teams'))

        if name_taken(fields['name'], None):
            flash(f'Team name "{fields["name"]}" already exists. Please choose a unique name.', 'error')
            return redirect(url_for('admin.manage_teams'))

        team = Team(name=fields['name'], player1=fields['player1'], player2=fields['player2'])
        db.session.add(team)
        db.session.flush()
        audit.record('team.add', f'Team "{team.name}" added',
                     details={'team_id': team.id, 'name': team.name,
                              'player1': team.player1, 'player2': team.player2})
        db.session.commit()
        flash(f'Team "{team.name}" added to the team pool. Pick it when you create a tournament '
              'with registration closed.', 'success')
        return redirect(url_for('admin.manage_teams'))

    teams = Team.query.all()
    with_bracket = {tid for (tid,) in db.session.query(Match.tournament_id).distinct()}
    open_tournaments = [t for t in Tournament.query.order_by(Tournament.id.desc())
                        if t.id not in with_bracket and t.status in ('registration', 'ready')]
    return render_template('admin/teams.html', teams=teams, open_tournaments=open_tournaments,
                           in_bracket=_team_ids_in_matches())


@admin.route('/teams/<int:team_id>/delete', methods=['POST'])
@login_required
def delete_team(team_id):
    """Delete a team."""
    team = db.get_or_404(Team, team_id)
    if _team_in_matches(team_id):
        flash(f'Team "{team.name}" is part of a tournament bracket and cannot be deleted. Use Edit to rename it.', 'error')
        return redirect(url_for('admin.manage_teams'))
    _clear_display_refs(team_id)
    audit.record('team.delete', f'Team "{team.name}" deleted', tournament_id=team.tournament_id,
                 details={'team_id': team.id, 'name': team.name})
    db.session.delete(team)
    db.session.commit()
    return redirect(url_for('admin.manage_teams'))


# ==================== Tournament Management ====================

@admin.route('/tournaments', methods=['GET', 'POST'])
@login_required
def manage_tournaments():
    """Create and manage tournaments."""
    if request.method == 'POST':
        name = sanitize_text(request.form.get('name'), max_length=100)
        if not name:
            flash('Tournament name is required', 'error')
            return redirect(url_for('admin.manage_tournaments'))
            
        timer_minutes = max(0, _int_or(request.form.get('timer_minutes'), 2))
        timer_seconds = max(0, _int_or(request.form.get('timer_seconds'), 30))
        timer_duration = timer_minutes * 60 + timer_seconds or 150
        format_type = request.form.get('format', 'single_elimination')
        if format_type not in VALID_FORMATS:
            format_type = 'single_elimination'
        registration_mode = request.form.get('registration_mode', 'open')
        
        tournament = Tournament(
            name=name, 
            timer_duration=timer_duration, 
            format=format_type,
            owner_id=session.get('admin_id')
        )
        
        if registration_mode == 'open':
            custom_code = normalize_code(request.form.get('registration_code', ''))
            if custom_code:
                if not valid_code(custom_code):
                    flash(f'{CODE_RULE} (for example SUMO-26). Leave it blank for a random code.', 'error')
                    return redirect(url_for('admin.manage_tournaments'))
                if Tournament.query.filter_by(registration_code=custom_code).first():
                    flash('That registration code is already in use', 'error')
                    return redirect(url_for('admin.manage_tournaments'))
                tournament.registration_code = custom_code
            else:
                tournament.registration_code = Tournament.generate_registration_code()
            
            tournament.registration_open = True
            tournament.status = 'registration'
            
            limits, error, note = _team_limits(request.form, format_type)
            if error:
                flash(error, 'error')
                return redirect(url_for('admin.manage_tournaments'))
            tournament.min_teams, tournament.max_teams = limits
            if note:
                flash(note, 'info')
            
            tournament.require_confirmation = 'require_confirmation' in request.form
            tournament.require_email = 'require_email' in request.form
            tournament.require_player_names = 'require_player_names' in request.form
            
            db.session.add(tournament)
            db.session.flush()
            _audit_tournament_created(tournament, registration='open')
            db.session.commit()
            
            return redirect(url_for('admin.admin_tournament_registrations', tournament_id=tournament.id))
        else:
            tournament.registration_open = False
            tournament.status = 'ready'
            
            team_ids = list(dict.fromkeys(  # de-duplicate, keep order
                tid for tid in (_int_or(t, None) for t in request.form.getlist('teams'))
                if tid is not None and db.session.get(Team, tid)))
            if len(team_ids) < _min_teams_for(format_type):
                flash(f'Select at least {_min_teams_for(format_type)} teams for this format', 'error')
                return redirect(url_for('admin.manage_tournaments'))
            
            # Flush (not commit): generate_bracket's commit saves the
            # tournament, its matches and the tournament.create entry together
            db.session.add(tournament)
            db.session.flush()
            _audit_tournament_created(tournament, registration='closed', team_ids=team_ids)
            generate_bracket(tournament.id, format_type, team_ids)
            _audit_bracket_generated(tournament, team_ids)
            audit.commit()
            
            return redirect(url_for('admin.view_tournament', tournament_id=tournament.id))
    
    # Every admin manages every tournament (the dashboard, Input and Health
    # pages list them all too); the creator is shown, not used as a filter.
    tournaments = Tournament.query.order_by(Tournament.id.desc()).all()
    match_counts = dict(db.session.query(Match.tournament_id, db.func.count(Match.id))
                        .group_by(Match.tournament_id).all())
    unfinished = {tid for (tid,) in db.session.query(Match.tournament_id)
                  .filter(Match.is_completed.is_(False)).distinct()}
    live_ids = {t.id for t in tournaments if t.id in unfinished and t.status in ('in_progress', 'ready')}

    teams = Team.query.filter_by(tournament_id=None).all()
    return render_template('admin/tournaments.html', teams=teams, tournaments=tournaments,
                           match_counts=match_counts, live_ids=live_ids,
                           format_min_teams={f: _min_teams_for(f) for f in FORMATS})


_RESULT_ACTIONS = ('match.forfeit', 'match.complete', 'match.reset', 'match.undo')


def _forfeited_match_ids(tournament_id):
    """Matches whose result is a forfeit (a team withdrew), i.e. the last
    result-changing entry in the audit log for the match is the forfeit."""
    rows = (db.session.query(AuditLog.match_id, AuditLog.action)
            .filter(AuditLog.tournament_id == tournament_id, AuditLog.match_id.isnot(None),
                    AuditLog.id > history_floor(tournament_id),
                    AuditLog.action.in_(_RESULT_ACTIONS))
            .order_by(AuditLog.id))
    last = {}
    for match_id, action in rows:
        last[match_id] = action
    return {match_id for match_id, action in last.items() if action == 'match.forfeit'}


@admin.route('/tournaments/<int:tournament_id>')
@login_required
def view_tournament(tournament_id):
    """View tournament details."""
    tournament = db.get_or_404(Tournament, tournament_id)
    matches = Match.query.filter_by(tournament_id=tournament_id).order_by(Match.round_number, Match.match_number).all()
    
    standings = []
    if tournament.format in ['round_robin', 'round_robin_playoffs', 'swiss']:
        standings = calculate_standings(tournament_id)
    
    # Teams registered to the tournament plus any (global) teams in its matches,
    # otherwise the match editor's dropdowns can't show them and saving clears them
    in_matches = {t for m in matches for t in (m.team1_id, m.team2_id) if t}
    all_teams = Team.query.filter(
        (Team.tournament_id == tournament_id) | Team.id.in_(in_matches or [0])
    ).order_by(Team.name).all()
    
    registered = Team.query.filter_by(tournament_id=tournament_id).count()
    confirmed = Team.query.filter_by(tournament_id=tournament_id, is_confirmed=True).count()
    return render_template('admin/tournament_view.html', tournament=tournament, matches=matches,
                           standings=standings, all_teams=all_teams,
                           withdrawn=withdrawn_team_ids(tournament_id),
                           forfeited=_forfeited_match_ids(tournament_id),
                           registered_count=registered, confirmed_count=confirmed,
                           teams_needed=_teams_needed(tournament),
                           is_live=_tournament_live(tournament))


@admin.route('/tournaments/<int:tournament_id>/delete', methods=['POST'])
@login_required
def delete_tournament(tournament_id):
    """Delete a tournament."""
    tournament = db.get_or_404(Tournament, tournament_id)
    # A running tournament is only deleted when its name was typed
    if _tournament_live(tournament) and \
            (request.form.get('confirm_name') or '').strip() != tournament.name.strip():
        flash(f'"{tournament.name}" is running. To delete it, type its exact name in the '
              'delete prompt.', 'error')
        if request.form.get('from') == 'view':
            return redirect(url_for('admin.view_tournament', tournament_id=tournament_id))
        return redirect(url_for('admin.manage_tournaments'))
    name = tournament.name
    match_count = Match.query.filter_by(tournament_id=tournament_id).count()
    team_ids = [t.id for t in Team.query.filter_by(tournament_id=tournament_id)]
    DisplayState.query.filter_by(tournament_id=tournament_id).delete()
    if team_ids:
        DisplayState.query.filter(DisplayState.winner_team_id.in_(team_ids)).update(
            {'winner_team_id': None}, synchronize_session=False)
    # Self-referencing links first, then the matches
    Match.query.filter_by(tournament_id=tournament_id).update(
        {'next_match_id': None, 'loser_next_match_id': None}, synchronize_session=False)
    Match.query.filter_by(tournament_id=tournament_id).delete()
    # Teams that registered for this tournament belong to it
    Team.query.filter_by(tournament_id=tournament_id).delete()
    # Detach displays; disable tokens scoped to it (setting their scope to
    # NULL would silently widen them to every tournament)
    TVSession.query.filter_by(tournament_id=tournament_id).update({'tournament_id': None})
    APIToken.query.filter_by(tournament_id=tournament_id).update({'is_active': False})
    audit.record('tournament.delete', f'Tournament "{tournament.name}" deleted',
                 tournament_id=tournament_id,
                 details={'name': tournament.name, 'format': tournament.format,
                          'teams_deleted': len(team_ids)})
    db.session.delete(tournament)
    db.session.commit()
    # Open TVs and iPads of this tournament can leave their stale page
    socketio.emit('tournament_deleted', {'tournament_id': tournament_id})
    flash(f'Tournament "{name}" deleted ({len(team_ids)} registered teams, {match_count} matches).',
          'success')
    return redirect(url_for('admin.manage_tournaments'))


@admin.route('/tournaments/<int:tournament_id>/advance-to-playoffs', methods=['POST'])
@login_required
def advance_to_playoffs(tournament_id):
    """Advance the top 4 of the group stage to the semifinals.

    Refused while group matches are unfinished (unless the form sends
    force=1: those matches are then left out and never played) and while
    4th and 5th place are tied (unless confirm_tie=1). Seeding can't be
    undone, so the admin page's confirm names what will happen."""
    tournament = db.get_or_404(Tournament, tournament_id)
    back = redirect(url_for('admin.view_tournament', tournament_id=tournament_id))

    if tournament.format != 'round_robin_playoffs':
        return back
    if tournament.current_phase in ('playoffs', 'completed'):
        flash('The playoffs have already been seeded', 'error')
        return back

    unfinished = Match.query.filter(
        Match.tournament_id == tournament_id, Match.match_type == 'group',
        Match.is_completed == False,  # noqa: E712
        Match.team1_id.isnot(None), Match.team2_id.isnot(None)).count()
    if unfinished and request.form.get('force') != '1':
        flash(f'{unfinished} group match{"es are" if unfinished != 1 else " is"} not finished yet. '
              'Finish them first (or confirm seeding without them on the tournament page).', 'error')
        return back

    from app.brackets import cut_tie_text
    tied = playoff_cut_tie(calculate_standings(tournament_id))
    tied_names = [e['team'].name if e['team'] else '?' for e in tied]
    if tied and request.form.get('confirm_tie') != '1':
        flash(f'{cut_tie_text(tied)} (same wins, +/- and points). '
              'Play a tiebreaker or correct a group result first, or confirm seeding in the '
              'order shown on the tournament page.', 'error')
        return back

    # Fetched (or created and committed) before anything changes
    state = DisplayState.for_tournament(tournament_id)
    current_before = _current_snapshot(tournament_id)
    ok, error = seed_playoffs(tournament_id)
    if not ok:
        flash(error, 'error')
        return back

    tournament.current_phase = 'playoffs'
    db.session.flush()
    # A group match left out mid-game: its clock must not run on the semifinal
    clock_stopped = bool(state.timer_started_at) and _current_snapshot(tournament_id) != current_before
    if clock_stopped:
        state.clear_timer()
        state.match_id = None
    semis = Match.query.filter_by(tournament_id=tournament_id, match_type='bracket') \
        .filter(Match.round_number >= PLAYOFF_ROUND).order_by(Match.match_number).all()
    audit.record('playoffs.seed',
                 'Playoffs seeded: ' + '; '.join(audit.match_teams(m) for m in semis)
                 + (f' ({unfinished} unfinished group matches left out)' if unfinished else '')
                 + (f' (tie at the cut confirmed: {", ".join(tied_names)})' if tied else ''),
                 tournament_id=tournament_id,
                 details={'semifinals': [{'match_id': m.id, 'team1_id': m.team1_id,
                                          'team2_id': m.team2_id} for m in semis],
                          'unfinished_group_matches': unfinished,
                          'tie_at_cut': tied_names})
    db.session.commit()
    emit_bracket_update(tournament_id)
    current = Match.query.filter_by(tournament_id=tournament_id, is_current=True).first()
    if current:
        emit_current_match_changed(current)
    if clock_stopped:
        emit_display_update(state)
    flash('Playoffs seeded: ' + '; '.join(audit.match_teams(m) for m in semis if m.team1_id)
          + (f'. {unfinished} unfinished group matches were left out and will not be played.'
             if unfinished else ''), 'success')
    return back


@admin.route('/tournaments/<int:tournament_id>/swiss/next-round', methods=['POST'])
@login_required
def swiss_next_round(tournament_id):
    """Pair the next Swiss round from the current standings."""
    tournament = db.get_or_404(Tournament, tournament_id)
    if tournament.format != 'swiss':
        flash('Only Swiss tournaments have additional rounds', 'error')
        return redirect(url_for('admin.view_tournament', tournament_id=tournament_id))

    was_finished = tournament.status == 'completed' or tournament.current_phase == 'completed'
    state = DisplayState.for_tournament(tournament_id)  # (created and committed) before any change
    display_before = audit.display_snapshot(state)
    ok, message = create_next_swiss_round(tournament_id, commit=False)
    if ok and was_finished:
        # It had been finished: another round means it goes on, and the
        # screens leave the champion screen for the next match
        tournament.status = 'in_progress'
        tournament.current_phase = 'group'
        if state.mode == 'winner':
            state.mode = 'waiting'
            state.winner_team_id = None
        message += ' (the tournament is running again)'
    flash(message, 'success' if ok else 'error')
    if ok:
        new_round = db.session.query(db.func.max(Match.round_number)) \
            .filter(Match.tournament_id == tournament_id).scalar()
        audit.record('swiss.next_round', message, tournament_id=tournament_id,
                     details={'round': new_round})
        display_changed = audit.display_snapshot(state) != display_before
        if display_changed:
            audit.record_display_change(state, display_before)
        db.session.commit()  # the new round and its audit entry together
        emit_bracket_update(tournament_id)
        current = Match.query.filter_by(tournament_id=tournament_id, is_current=True).first()
        if current:
            emit_current_match_changed(current)
        if display_changed:
            emit_display_update(state)
    return redirect(url_for('admin.view_tournament', tournament_id=tournament_id))


def _record_swiss_finish(tournament, matches, corrected=None):
    """Audit a Swiss tournament's finish with its champion (or shared first
    place) from the final standings. Returns (outcome, champion, shared names).
    `corrected`: the label of the match whose result an admin corrected after
    the finish (the tournament stays finished)."""
    rounds = max(m.round_number for m in matches)
    from app.tournament_state import outcome
    db.session.flush()
    result = outcome(tournament)
    champion = result.get('champion')
    shared = [t['name'] for t in (result.get('tied') or []) if t]
    audit.record('tournament.finish',
                 (f'Tournament "{tournament.name}" still finished after correcting {corrected}'
                  if corrected else f'Tournament "{tournament.name}" finished after round {rounds}')
                 + (f': champion {champion["name"]}' if champion else '')
                 + (f': shared first place ({", ".join(shared)})' if shared and not champion else ''),
                 tournament_id=tournament.id,
                 details={'rounds': rounds, 'champion_id': champion['id'] if champion else None,
                          'tied_for_first': shared,
                          **({'corrected_match': corrected} if corrected else {})})
    return result, champion, shared


@admin.route('/tournaments/<int:tournament_id>/finish', methods=['POST'])
@login_required
def finish_tournament(tournament_id):
    """End a Swiss tournament after its last round (Swiss has no fixed number
    of rounds, so it never ends by itself). Every match must be finished.
    The TVs then show the final standings and the champion, the iPads say
    the tournament is complete, and the health page lists it as finished.
    'Next Swiss Round' still works afterwards and reopens it."""
    tournament = db.get_or_404(Tournament, tournament_id)
    back = redirect(url_for('admin.view_tournament', tournament_id=tournament_id))
    if tournament.format != 'swiss':
        flash('Only Swiss tournaments are finished by hand; the others end with their last match',
              'error')
        return back
    if tournament.status == 'completed':
        flash(f'"{tournament.name}" is already finished', 'info')
        return back
    matches = Match.query.filter_by(tournament_id=tournament_id).all()
    if not matches:
        flash('This tournament has not started yet', 'error')
        return back
    open_count = sum(1 for m in matches if not m.is_completed)
    if open_count:
        flash(f'{open_count} match{"es are" if open_count != 1 else " is"} not finished yet. '
              'Finish this round first, then finish the tournament.', 'error')
        return back

    from app.brackets import show_champion_screen
    state = DisplayState.for_tournament(tournament_id)
    display_before = audit.display_snapshot(state)
    tournament.status = 'completed'
    tournament.current_phase = 'completed'
    Match.query.filter_by(tournament_id=tournament_id, is_current=True).update({'is_current': False})
    # The screens go to the champion screen (champion, or a shared first
    # place, and the final standings)
    show_champion_screen(tournament_id)
    result, champion, shared = _record_swiss_finish(tournament, matches)
    audit.record_display_change(state, display_before)
    db.session.commit()
    emit_bracket_update(tournament_id)
    emit_display_update(state)
    if champion:
        detail = f'Champion: {champion["name"]}. The TVs show the champion and the final standings.'
    elif shared:
        detail = (f'Shared first place: {", ".join(shared)}. The TVs show the final standings '
                  '("Tied for 1st"). To decide it, play the tiebreak as a friendly and announce the '
                  'winner with Message on the iPad.')
    else:
        detail = (result.get('message') or '') + ' The TVs show the final standings.'
    flash(f'"{tournament.name}" is finished. {detail}', 'success')
    return back


# ==================== Match editor ====================

class _EditRefused(Exception):
    """The admin's match edit can't be applied; the message says what to do."""


def _form_team(name, current):
    """A team slot from the edit form: the current team when the field was
    not sent (e.g. a disabled select), None for TBD, else the team id."""
    raw = request.form.get(name)
    if raw is None:
        return current
    raw = raw.strip()
    if not raw:
        return None
    team_id = _int_or(raw, None)
    if team_id is None:
        raise _EditRefused('Pick a team from the list')
    return team_id


def _tournament_team_ids(tournament_id):
    """Teams that may play in this tournament: registered to it, or already
    in one of its matches (global teams of closed-registration tournaments)."""
    ids = {t for (t,) in db.session.query(Team.id).filter(Team.tournament_id == tournament_id)}
    for t1, t2 in db.session.query(Match.team1_id, Match.team2_id) \
            .filter(Match.tournament_id == tournament_id):
        ids.update(t for t in (t1, t2) if t)
    return ids


def _check_teams(match, team1_id, team2_id):
    """Refuse team choices that would corrupt the bracket or standings."""
    if team1_id and team1_id == team2_id:
        raise _EditRefused("A team can't play itself: pick two different teams")
    allowed = _tournament_team_ids(match.tournament_id)
    for team_id in (team1_id, team2_id):
        if team_id and team_id not in allowed:
            raise _EditRefused('That team is not in this tournament')
    for team_id in (team1_id, team2_id):
        if not team_id or team_id in (match.team1_id, match.team2_id):
            continue
        other = Match.query.filter(
            Match.tournament_id == match.tournament_id,
            Match.round_number == match.round_number,
            Match.id != match.id,
            (Match.team1_id == team_id) | (Match.team2_id == team_id)).first()
        if other:
            team = db.session.get(Team, team_id)
            raise _EditRefused(f'{team.name if team else "That team"} already plays in '
                               f'{match_label(other)}. Set that slot to TBD first.')


def _current_snapshot(tournament_id):
    current = Match.query.filter_by(tournament_id=tournament_id, is_current=True).first()
    return (current.id, current.team1_id, current.team2_id) if current else None


@admin.route('/match/<int:match_id>/edit', methods=['POST'])
@login_required
def edit_match(match_id):
    """Admin match editor (teams, scores, state).

    action: 'save' (default; Enter in a field), 'reset', 'mark_complete' or
    'set_current'. A winner picked with plain Save completes the match.
    A finished match keeps its result consistent: its teams change only after
    Reset, and scores that would make the other team the winner are refused."""
    match = db.get_or_404(Match, match_id)
    back = redirect(url_for('admin.view_tournament', tournament_id=match.tournament_id))
    action = request.form.get('action') or 'save'
    if action not in ('save', 'reset', 'mark_complete', 'set_current'):
        action = 'save'
    winner_choice = _int_or(request.form.get('winner_id'), None)
    if action == 'save' and winner_choice is not None:
        action = 'mark_complete'  # the admin picked a winner: record it
    was_completed = bool(match.is_completed)
    completed_before = match.completed_at
    before = audit.match_state(match)
    label = match_label(match)
    # Fetched (or created and committed) before anything changes
    state = DisplayState.for_tournament(match.tournament_id)
    display_before = audit.display_snapshot(state)
    current_before = _current_snapshot(match.tournament_id)

    def refuse(message):
        db.session.rollback()
        flash(f'{label}: {message}', 'error')
        return back

    try:
        team1_id = _form_team('team1_id', match.team1_id)
        team2_id = _form_team('team2_id', match.team2_id)
        _check_teams(match, team1_id, team2_id)
    except _EditRefused as e:
        return refuse(str(e))
    teams_changed = (team1_id, team2_id) != (match.team1_id, match.team2_id)
    scores = {}
    for key in ('team1_score', 'team2_score'):
        try:
            scores[key] = parse_score(request.form.get(key))
        except ValueError:
            scores[key] = getattr(match, key)  # keep the current score on invalid input

    if was_completed and action in ('save', 'set_current'):
        if teams_changed:
            return refuse('this match is finished. To change its teams, press Reset first '
                          '(that pulls its result back out of the bracket).')
        if action == 'set_current':
            return refuse('this match is finished, so it can\'t be the live match. '
                          'Press Reset first if it must be replayed.')
        winner_is_team1 = match.winner_id == match.team1_id
        own, other = ((scores['team1_score'], scores['team2_score']) if winner_is_team1
                      else (scores['team2_score'], scores['team1_score']))
        if match.winner_id and (own or 0) < (other or 0):
            other_team = match.team2 if winner_is_team1 else match.team1
            other_name = other_team.name if other_team else 'the other team'
            return refuse(f'those scores make {other_name} the winner. To change the result, '
                          f'pick {other_name} as the winner and press Complete.')

    tournament = db.session.get(Tournament, match.tournament_id)
    was_finished = bool(tournament and tournament.status == 'completed')

    # Reopening must happen before anything else changes, so the winner and
    # loser can be pulled back out of the matches they advanced into. An admin
    # may correct a Swiss result even after the next round was paired.
    if action == 'reset' or (action == 'mark_complete' and was_completed):
        try:
            ok, error = undo_match_result(match, claim=True, allow_paired_swiss=True)
        except ResultAlreadyUndone:
            flash('That match or the one after it was just changed by someone else; '
                  'reload and check', 'error')
            return back
        if not ok:
            return refuse(f"can't change it: {error}")

    match.team1_id, match.team2_id = team1_id, team2_id
    if action != 'reset':
        match.team1_score, match.team2_score = scores['team1_score'], scores['team2_score']

    next_current = None
    # The live match when the editor was opened (None: nothing was live)
    is_live = current_before is not None and current_before[0] == match.id
    if action == 'mark_complete':
        winner_id = winner_choice
        if winner_id is None or winner_id not in (match.team1_id, match.team2_id) \
                or not (match.team1_id and match.team2_id):
            return refuse('pick a winner from the two teams in this match')
        from app.brackets import left_out_reason
        left_out = left_out_reason(match)
        if left_out:
            # Its result would change the group standings the playoffs
            # were already seeded from
            return refuse(left_out)
        # Same path as a normal result: advances winner/loser, resolves byes,
        # picks the next current match. The live clock only stops when this
        # was the live match.
        try:
            next_current = complete_match_with_winner(match, winner_id,
                                                      stop_clock=is_live or current_before is None)
        except MatchAlreadyCompleted:
            flash('That match was just completed by someone else; reload and check', 'error')
            return back
        if was_completed and completed_before is not None:
            # A correction keeps the time the match was played: the iPad's
            # "Undo last result" must still find the operator's last result,
            # not an old match an admin just corrected
            match.completed_at = completed_before
    elif action == 'set_current':
        if match.is_completed or not (match.team1_id and match.team2_id):
            return refuse('the live match needs two teams and must not be finished.')
        from app.brackets import left_out_reason
        left_out = left_out_reason(match)
        if left_out:
            return refuse(left_out)
        Match.query.filter_by(tournament_id=match.tournament_id, is_current=True).update({'is_current': False})
        match.is_current = True

    if action != 'mark_complete':
        set_next_current_match(match.tournament_id)
    # Correcting a result of a finished Swiss tournament reopened it (the
    # undo above), and Swiss never finishes by itself: it stays finished, with
    # the champion (or shared first place) from the corrected standings.
    # The other formats finish again by themselves when their last match is.
    refinished = None
    if action == 'mark_complete' and was_finished and tournament.format == 'swiss' \
            and tournament.status != 'completed' and not Match.query.filter_by(
                tournament_id=match.tournament_id, is_completed=False).first():
        from app.brackets import show_champion_screen
        tournament.status = 'completed'
        tournament.current_phase = 'completed'
        Match.query.filter_by(tournament_id=match.tournament_id, is_current=True) \
            .update({'is_current': False})
        show_champion_screen(match.tournament_id)
        refinished = _record_swiss_finish(
            tournament, Match.query.filter_by(tournament_id=match.tournament_id).all(),
            corrected=label)
    db.session.flush()
    current_after = _current_snapshot(match.tournament_id)
    # The clock belongs to the live match: stop it when that match changed
    # (another match, other teams) or was reset
    clock_stopped = False
    if state.timer_started_at and (current_after != current_before or (
            action == 'reset' and current_after and current_after[0] == match.id)):
        state.clear_timer()
        state.match_id = current_after[0] if current_after else None
        clock_stopped = True
    _audit_match_edit(match, action, before)
    # The tournament finished (champion screen) or was reopened by this edit
    display_changed = audit.display_snapshot(state) != display_before
    if display_changed:
        audit.record_display_change(state, display_before)
    db.session.commit()

    # Tell the monitors and iPads (the edit may also have changed who plays
    # the live match, e.g. a corrected earlier result). Only a NEW result of
    # the live match (or, with nothing live, of an unfinished match) is
    # announced as a match winner.
    if action == 'mark_complete' and not was_completed and (is_live or current_before is None):
        emit_match_complete(match, next_current, source='admin')
    else:
        # A correction of a finished result, or a result of another match:
        # the monitors must not stop the live match's clock or show a winner
        # screen (they act on any match_complete), so only the bracket and
        # scores are refreshed (C15: correction=true, never announced)
        emit_score_update(match, source='admin', **({'correction': True} if was_completed else {}))
        emit_bracket_update(match.tournament_id)
    current = Match.query.filter_by(tournament_id=match.tournament_id, is_current=True).first()
    if current:
        emit_current_match_changed(current)
    if clock_stopped or display_changed or refinished:
        emit_display_update(state)

    label = match_label(match)
    if action == 'mark_complete':
        message = f'{label}: {audit.result_text(match)}'
    elif action == 'reset':
        message = (f'{label}: reset to 0–0, not finished'
                   + ('; its result was pulled back out of the bracket' if was_completed else ''))
    elif action == 'set_current':
        message = f'{label} is now the live match'
    else:
        message = f'{label}: saved' + ('' if match.is_completed else ' (match still in progress)')
    if clock_stopped:
        message += '. The match clock was stopped'
    if refinished:
        _, champion, shared = refinished
        message += ('. The tournament stays finished; '
                    + (f'champion now {champion["name"]}' if champion else
                       f'shared first place: {", ".join(shared)}' if shared else
                       'the TVs show the corrected final standings'))
    elif was_finished and tournament.status != 'completed':
        message += ('. The tournament is no longer finished: '
                    + ('finish this match, then press Finish tournament again'
                       if tournament.format == 'swiss' else
                       'it finishes again when its last match is played'))
    flash(message, 'success')
    return back


# ==================== Withdrawing a team ====================

def _team_in_tournament(team, tournament_id):
    return team.tournament_id == tournament_id or Match.query.filter(
        Match.tournament_id == tournament_id,
        (Match.team1_id == team.id) | (Match.team2_id == team.id)).first() is not None


def _withdraw_back(tournament_id):
    if request.form.get('back') == 'registrations':
        return redirect(url_for('admin.admin_tournament_registrations', tournament_id=tournament_id))
    return redirect(url_for('admin.view_tournament', tournament_id=tournament_id))


@admin.route('/tournament/<int:tournament_id>/team/<int:team_id>/withdraw', methods=['POST'])
@login_required
def withdraw_team(tournament_id, team_id):
    """A team can't continue (robot broke, team left): every match it still
    has to play is forfeited to its opponent, including later ones it would
    reach, and Swiss never pairs it again. Results already played stay."""
    db.get_or_404(Tournament, tournament_id)
    team = db.get_or_404(Team, team_id)
    back = _withdraw_back(tournament_id)
    if not _team_in_tournament(team, tournament_id):
        flash('That team is not in this tournament', 'error')
        return back
    if team_id in withdrawn_team_ids(tournament_id):
        flash(f'{team.name} is already withdrawn', 'info')
        return back

    state = DisplayState.for_tournament(tournament_id)
    display_before = audit.display_snapshot(state)
    current_before = _current_snapshot(tournament_id)
    audit.record('team.withdraw', f'Team "{team.name}" withdrawn: its remaining matches are forfeited',
                 tournament_id=tournament_id, details={'team_id': team.id, 'name': team.name})
    db.session.flush()
    forfeited = forfeit_withdrawn(tournament_id)
    next_current = set_next_current_match(tournament_id)
    finished = mark_finished_if_done(tournament_id)  # then the screens show the champion
    db.session.flush()
    current_after = _current_snapshot(tournament_id)
    live_forfeited = current_before is not None and any(m.id == current_before[0] for m in forfeited)
    display_changed = finished
    if live_forfeited and not finished:
        # Like a normal result: the screens go back to "next match"
        state.mode = 'waiting'
        state.match_id = current_after[0] if current_after else None
        display_changed = True
    if display_changed:
        audit.record_display_change(state, display_before)
    db.session.commit()

    # Only the live match's forfeit is announced as a result (monitors stop
    # the clock and show the winner on any match_complete); the rest only
    # refresh the bracket
    for m in forfeited:
        if live_forfeited and m.id == current_before[0]:
            emit_match_complete(m, next_current, source='admin', forfeit=True)
    emit_bracket_update(tournament_id)
    if next_current and current_after != current_before:
        emit_current_match_changed(next_current)
    if display_changed:
        emit_display_update(state)

    count = len(forfeited)
    flash(f'{team.name} withdrawn. '
          + (f'{count} match{"es" if count != 1 else ""} forfeited to the opponent. ' if count else '')
          + 'Any later match it would reach is forfeited automatically.', 'success')
    return back


@admin.route('/tournament/<int:tournament_id>/team/<int:team_id>/reinstate', methods=['POST'])
@login_required
def reinstate_team(tournament_id, team_id):
    """Undo a withdrawal for future matches (forfeits already recorded stay;
    reset them in the match editor if they must be played)."""
    db.get_or_404(Tournament, tournament_id)
    team = db.get_or_404(Team, team_id)
    back = _withdraw_back(tournament_id)
    if team_id not in withdrawn_team_ids(tournament_id):
        flash(f'{team.name} is not withdrawn', 'info')
        return back
    audit.record('team.reinstate', f'Team "{team.name}" reinstated',
                 tournament_id=tournament_id, details={'team_id': team.id, 'name': team.name})
    db.session.commit()
    emit_bracket_update(tournament_id)
    flash(f'{team.name} is back in. Matches already forfeited stay forfeited: '
          'reset them in the match editor if they must be played.', 'success')
    return back


# ==================== Audit log ====================

AUDIT_PAGE_SIZE = 100


def _ago(dt):
    """'just now', '5 min ago', '3 h ago', '2 d ago'."""
    if not dt:
        return ''
    seconds = max(0, int((utc_now() - as_utc(dt)).total_seconds()))
    if seconds < 60:
        return 'just now'
    if seconds < 3600:
        return f'{seconds // 60} min ago'
    if seconds < 86400:
        return f'{seconds // 3600} h ago'
    return f'{seconds // 86400} d ago'


@admin.route('/audit')
@login_required
def audit_log():
    """Who changed what: newest first, 100 per page (keyset on id), with
    filters for tournament, action, match and actor.

    Score taps (match.score, one row per +/- tap) are hidden unless asked
    for (scores=show), or the filter is about scores or one match: they
    would bury every other change."""
    filters = {
        'tournament_id': parse_id(request.args.get('tournament_id')),
        'action': (request.args.get('action') or '').strip()[:50],
        'match_id': parse_id(request.args.get('match_id')),
        'actor': (request.args.get('actor') or '').strip()[:100],
    }
    before = parse_id(request.args.get('before'))
    scores_requested = request.args.get('scores') == 'show'
    scores_shown = (scores_requested or filters['action'] == 'match.score'
                    or filters['match_id'] is not None)

    query = AuditLog.query
    if not scores_shown:
        query = query.filter(AuditLog.action != 'match.score')
    if filters['tournament_id'] is not None:
        query = query.filter(AuditLog.tournament_id == filters['tournament_id'])
    if filters['action']:
        query = query.filter(AuditLog.action == filters['action'])
    if filters['match_id'] is not None:
        query = query.filter(AuditLog.match_id == filters['match_id'])
    if filters['actor']:
        query = query.filter(db.func.lower(AuditLog.actor).contains(filters['actor'].lower(),
                                                                     autoescape=True))
    if before is not None:
        query = query.filter(AuditLog.id < before)
    rows = query.order_by(AuditLog.id.desc()).limit(AUDIT_PAGE_SIZE + 1).all()
    has_older = len(rows) > AUDIT_PAGE_SIZE
    rows = rows[:AUDIT_PAGE_SIZE]

    tournament_ids = {r.tournament_id for r in rows if r.tournament_id is not None}
    names = {t.id: t.name for t in Tournament.query.filter(Tournament.id.in_(tournament_ids))} \
        if tournament_ids else {}
    entries = []
    for r in rows:
        details = r.details_dict()
        entries.append({
            'id': r.id,
            'created_at': as_utc(r.created_at).isoformat(timespec='seconds') if r.created_at else '',
            'ago': _ago(r.created_at),
            'actor': r.actor or '',
            'source': r.source or '',
            'action': r.action or '',
            'tournament_id': r.tournament_id,
            'tournament_name': names.get(r.tournament_id),
            'match_id': r.match_id,
            'summary': r.summary or '',
            # Match editor rows: what changed, readable (teams, score, winner)
            'changes': audit.describe_match_changes(details.get('before'), details.get('after'))
            if isinstance(details, dict) and (r.action or '').startswith('match.') else '',
            'details': json.dumps(details, indent=2, ensure_ascii=False, sort_keys=True)
            if details is not None else None,
        })

    active = {k: v for k, v in filters.items() if v not in (None, '')}
    if scores_requested:
        active['scores'] = 'show'
    older_url = url_for('admin.audit_log', before=rows[-1].id, **active) if has_older and rows else None
    newest_url = url_for('admin.audit_log', **active) if before is not None else None
    show_scores_url = None if scores_shown else url_for('admin.audit_log', scores='show', **active)
    actions = [a for (a,) in db.session.query(AuditLog.action).distinct().order_by(AuditLog.action) if a]
    tournaments = Tournament.query.order_by(Tournament.name).all()
    return render_template('admin/audit.html', entries=entries, filters=filters, actions=actions,
                           tournaments=tournaments, older_url=older_url, newest_url=newest_url,
                           scores_requested=scores_requested, scores_shown=scores_shown,
                           show_scores_url=show_scores_url)


@admin.route('/health')
@login_required
def event_health():
    """Event health page: polls /api/health every few seconds."""
    return render_template('admin/health.html')


# ==================== User Management ====================

@admin.route('/users')
@login_required
def manage_users():
    """Manage admin users."""
    admins = Admin.query.all()
    return render_template('admin/users.html', admins=admins)


@admin.route('/users/add', methods=['POST'])
@login_required
def add_user():
    """Add an admin user."""
    username = (request.form.get('username') or '').strip()
    password = request.form.get('password') or ''
    
    if not username or len(username) > 80:
        flash('Username is required (max 80 characters)', 'error')
        return redirect(url_for('admin.manage_users'))
    if len(password) < 8:
        flash('Password must be at least 8 characters', 'error')
        return redirect(url_for('admin.manage_users'))
    
    if Admin.query.filter_by(username=username).first():
        flash('Username already exists', 'error')
        return redirect(url_for('admin.manage_users'))
    
    new_admin = Admin(username=username)
    new_admin.set_password(password)
    db.session.add(new_admin)
    db.session.flush()
    audit.record('user.create', f'Admin user "{username}" created',
                 details={'user_id': new_admin.id, 'username': username})
    db.session.commit()
    flash(f'Admin {username} created', 'success')
    return redirect(url_for('admin.manage_users'))


@admin.route('/users/<int:user_id>/delete', methods=['POST'])
@login_required
def delete_user(user_id):
    """Delete an admin user."""
    if user_id == session.get('admin_id'):
        flash('Cannot delete your own account', 'error')
        return redirect(url_for('admin.manage_users'))
    
    admin_user = db.get_or_404(Admin, user_id)
    username = admin_user.username
    # Their API tokens die with them (api_token.admin_id can't be empty, and a
    # departed volunteer's token must stop working). Their tournaments stay,
    # unowned, so every admin still sees them.
    tokens = APIToken.query.filter_by(admin_id=admin_user.id).all()
    for token in tokens:
        db.session.delete(token)
    owned = Tournament.query.filter_by(owner_id=admin_user.id).all()
    for tournament in owned:
        tournament.owner_id = None
    audit.record('user.delete', f'Admin user "{username}" deleted',
                 details={'user_id': admin_user.id, 'username': username,
                          'api_tokens_deleted': [f'{t.name} ({t.token_prefix}…)' for t in tokens],
                          'tournaments_unowned': [t.id for t in owned]})
    db.session.delete(admin_user)
    db.session.commit()
    # Open iPads of that user show "Logged out" now, not at their next tap
    presence.end_live_sockets(admin_id=user_id)
    note = f' and their {len(tokens)} API token{"s" if len(tokens) != 1 else ""}' if tokens else ''
    flash(f'Admin {username}{note} deleted. Anyone logged in as {username} is logged out.', 'success')
    return redirect(url_for('admin.manage_users'))


@admin.route('/users/<int:user_id>/change-password', methods=['POST'])
@login_required
def change_user_password(user_id):
    """Change an admin user's password."""
    admin_user = db.get_or_404(Admin, user_id)
    new_password = request.form.get('password') or ''
    if len(new_password) < 8:
        flash('Password must be at least 8 characters', 'error')
        return redirect(url_for('admin.manage_users'))
    admin_user.set_password(new_password)
    audit.record('user.password', f'Password changed for admin user "{admin_user.username}"',
                 details={'user_id': admin_user.id, 'username': admin_user.username})
    db.session.commit()
    # Open iPads of that user show "Logged out" now, not at their next tap.
    # Your own password: this browser's login stays valid (also for its open
    # sockets, see auth.refresh_admin_session), so keep its sockets.
    own = admin_user.id == session.get('admin_id')
    presence.end_live_sockets(admin_id=user_id,
                              keep_login_id=session.get('login_id') if own else None)
    if own:
        from app.blueprints.auth import refresh_admin_session
        refresh_admin_session(admin_user)  # this browser stays logged in
        flash(f'Password changed for {admin_user.username}. Your other devices (iPads, other '
              'browsers) logged in as you are logged out: log in there with the new password.',
              'success')
    else:
        flash(f'Password changed for {admin_user.username}. Every device logged in as '
              f'{admin_user.username} is logged out and needs the new password.', 'success')
    return redirect(url_for('admin.manage_users'))


# ==================== Registration Management ====================

@admin.route('/tournament/<int:tournament_id>/registrations')
@login_required
def admin_tournament_registrations(tournament_id):
    """View and manage tournament registrations."""
    tournament = db.get_or_404(Tournament, tournament_id)
    teams = Team.query.filter_by(tournament_id=tournament_id).order_by(Team.registered_at, Team.id).all()
    started = _bracket_exists(tournament_id) or tournament.status not in ('registration', 'ready')
    reg_url = url_for('register.register_tournament', code=tournament.registration_code, _external=True) \
        if tournament.registration_code else None

    return render_template('admin/registrations.html', tournament=tournament, teams=teams,
                           started=started,
                           withdrawn=withdrawn_team_ids(tournament_id),
                           in_bracket=_team_ids_in_matches(),
                           teams_needed=_teams_needed(tournament),
                           confirmed_count=sum(1 for t in teams if t.is_confirmed),
                           pending_names=[t.name for t in teams if not t.is_confirmed],
                           reg_url=reg_url,
                           qr_data_uri=_registration_qr(reg_url) if reg_url else None,
                           format_min_teams=_min_teams_for(tournament.format))


@admin.route('/tournament/<int:tournament_id>/settings', methods=['POST'])
@login_required
def admin_tournament_settings(tournament_id):
    """Edit a tournament's name and registration settings. Team limits and
    sign-up rules can only change before the bracket exists."""
    tournament = db.get_or_404(Tournament, tournament_id)
    back = redirect(url_for('admin.admin_tournament_registrations', tournament_id=tournament_id))
    keys = ('name', 'min_teams', 'max_teams', 'require_confirmation', 'require_email',
            'require_player_names')

    def snapshot():
        return {k: (bool(getattr(tournament, k)) if k.startswith('require_') else getattr(tournament, k))
                for k in keys}

    before = snapshot()
    name = sanitize_text(request.form.get('name'), max_length=100)
    if not name:
        flash('Tournament name is required', 'error')
        return back

    started = _bracket_exists(tournament_id) or tournament.status not in ('registration', 'ready')
    note = None
    if not started:
        limits, error, note = _team_limits(request.form, tournament.format,
                                           registered=tournament.get_registered_team_count())
        if error:
            flash(error, 'error')
            return back
        tournament.min_teams, tournament.max_teams = limits
        tournament.require_confirmation = 'require_confirmation' in request.form
        tournament.require_email = 'require_email' in request.form
        tournament.require_player_names = 'require_player_names' in request.form
    tournament.name = name

    after = snapshot()
    changed = {k: {'before': before[k], 'after': after[k]} for k in keys if before[k] != after[k]}
    if not changed:
        flash('No settings changed', 'info')
        return back
    if note:
        flash(note, 'info')
    audit.record('tournament.settings',
                 f'Settings changed for "{tournament.name}": ' + ', '.join(sorted(changed)),
                 tournament_id=tournament_id, details={'changed': changed})
    db.session.commit()
    socketio.emit('registration_status_changed', {
        'tournament_id': tournament_id,
        'registration_open': tournament.registration_open,
    })
    if 'name' in changed:
        emit_bracket_update(tournament_id)
    flash('Settings saved', 'success')
    return back


@admin.route('/tournament/<int:tournament_id>/team/<int:team_id>/confirm', methods=['POST'])
@login_required
def admin_confirm_team(tournament_id, team_id):
    """Confirm a team registration."""
    team = db.get_or_404(Team, team_id)
    if team.tournament_id != tournament_id:
        return jsonify({'success': False, 'error': 'Team not in this tournament'}), 400
    tournament = db.get_or_404(Tournament, tournament_id)
    if not team.is_confirmed and (tournament.status not in ('registration', 'ready')
                                  or _bracket_exists(tournament_id)):
        return jsonify({'success': False,
                        'error': f'The bracket is already generated, so confirming "{team.name}" '
                                 'would not add it. To let it play, put it into a match with the '
                                 'match editor on the tournament page.'}), 400

    was_confirmed = bool(team.is_confirmed)
    team.is_confirmed = True
    if not was_confirmed:
        audit.record('team.confirm', f'Team "{team.name}" confirmed', tournament_id=tournament_id,
                     details={'team_id': team.id, 'name': team.name})
    db.session.commit()

    socketio.emit('team_confirmed', {
        'tournament_id': tournament_id,
        'team': team.to_dict()
    })

    return jsonify({'success': True, 'team': team.to_dict()})


@admin.route('/tournament/<int:tournament_id>/team/add', methods=['POST'])
@login_required
def admin_add_team_to_tournament(tournament_id):
    """Manually add a team to a tournament (works even with registration closed)."""
    tournament = db.get_or_404(Tournament, tournament_id)
    team, error = _add_team_to_tournament(tournament, json_body())
    if error:
        return jsonify({'success': False, 'error': error}), 400
    return jsonify({'success': True, 'team': team.to_dict()})


def _add_team_to_tournament(tournament, data):
    """An admin adds a confirmed team to a tournament that has not started.
    Returns (team, error)."""
    if Match.query.filter_by(tournament_id=tournament.id).first():
        return None, 'The bracket has already been generated'

    fields, error = validate_team(data.get('name'), data.get('player1'), data.get('player2'),
                                  require_players=bool(tournament.require_player_names))
    if error:
        return None, error
    if name_taken(fields['name'], tournament.id):
        return None, f'Team name "{fields["name"]}" already exists in this tournament'
    if tournament.max_teams and tournament.get_registered_team_count() >= tournament.max_teams:
        return None, (f'Tournament is full ({tournament.max_teams} teams). '
                      'Raise Max teams under Settings to add more.')

    team = Team(tournament_id=tournament.id, is_confirmed=True, **fields)
    db.session.add(team)
    db.session.flush()
    audit.record('team.add', f'Team "{team.name}" added', tournament_id=tournament.id,
                 details={'team_id': team.id, 'name': team.name,
                          'player1': team.player1, 'player2': team.player2})
    db.session.commit()

    socketio.emit('team_registered', {
        'tournament_id': tournament.id,
        'team': team.to_dict()
    })
    return team, None


def _rename_team(team, data, require_players):
    """Change a team's name and player names. Returns (changed_fields, error)."""
    fields, error = validate_team(data.get('name'), data.get('player1'), data.get('player2'),
                                  require_players=require_players)
    if error:
        return None, error
    if name_taken(fields['name'], team.tournament_id, exclude_id=team.id):
        return None, f'Another team is already called "{fields["name"]}"'
    before = {'name': team.name, 'player1': team.player1, 'player2': team.player2}
    after = {k: fields[k] for k in before}
    changed = {k: {'before': before[k], 'after': after[k]} for k in before if before[k] != after[k]}
    if not changed:
        return {}, None
    for k, v in after.items():
        setattr(team, k, v)
    summary = f'Team "{before["name"]}" renamed to "{team.name}"' if 'name' in changed \
        else f'Team "{team.name}" players changed'
    audit.record('team.edit', summary, tournament_id=team.tournament_id,
                 details={'team_id': team.id, 'changed': changed})
    db.session.commit()
    _announce_team_change(team)
    return changed, None


def _announce_team_change(team):
    """Screens read team names live: tell every tournament the team plays in."""
    tournament_ids = {tid for (tid,) in db.session.query(Match.tournament_id).filter(
        (Match.team1_id == team.id) | (Match.team2_id == team.id)).distinct()}
    if team.tournament_id:
        tournament_ids.add(team.tournament_id)
    for tid in tournament_ids:
        # TVs and iPads showing this team update its name
        socketio.emit('team_updated', {'tournament_id': tid, 'team': team.to_dict()})
        emit_bracket_update(tid)
        current = Match.query.filter_by(tournament_id=tid, is_current=True).first()
        if current and team.id in (current.team1_id, current.team2_id):
            emit_current_match_changed(current)


@admin.route('/tournament/<int:tournament_id>/team/<int:team_id>/edit', methods=['POST'])
@login_required
def admin_edit_team(tournament_id, team_id):
    """Rename a registered team (also once the bracket exists)."""
    tournament = db.get_or_404(Tournament, tournament_id)
    team = db.get_or_404(Team, team_id)
    if team.tournament_id != tournament_id:
        return jsonify({'success': False, 'error': 'Team not in this tournament'}), 400
    changed, error = _rename_team(team, json_body(), bool(tournament.require_player_names))
    if error:
        return jsonify({'success': False, 'error': error}), 400
    return jsonify({'success': True, 'changed': sorted(changed), 'team': team.to_dict()})


@admin.route('/teams/<int:team_id>/edit', methods=['POST'])
@login_required
def edit_team(team_id):
    """Rename a team from the Teams page."""
    team = db.get_or_404(Team, team_id)
    require_players = bool(team.tournament and team.tournament.require_player_names)
    changed, error = _rename_team(team, request.form, require_players)
    if error:
        flash(error, 'error')
    elif changed:
        flash(f'Team "{team.name}" saved', 'success')
    return redirect(url_for('admin.manage_teams'))


@admin.route('/tournament/<int:tournament_id>/team/<int:team_id>/reject', methods=['POST'])
@login_required
def admin_reject_team(tournament_id, team_id):
    """Reject/remove a team registration."""
    team = db.get_or_404(Team, team_id)
    if team.tournament_id != tournament_id:
        return jsonify({'success': False, 'error': 'Team not in this tournament'}), 400
    if _team_in_matches(team_id):
        return jsonify({'success': False,
                        'error': 'This team is already in the bracket, so it can\'t be removed. '
                                 'Use Edit to rename it, or the match editor to change a match.'}), 400

    team_name = team.name
    _clear_display_refs(team_id)
    audit.record('team.reject', f'Team "{team_name}" rejected/removed', tournament_id=tournament_id,
                 details={'team_id': team_id, 'name': team_name})
    db.session.delete(team)
    db.session.commit()

    socketio.emit('team_removed', {
        'tournament_id': tournament_id,
        'team_id': team_id,
        'team_name': team_name
    })

    return jsonify({'success': True})


@admin.route('/tournament/<int:tournament_id>/teams/reject-pending', methods=['POST'])
@login_required
def admin_reject_pending(tournament_id):
    """Remove every team still awaiting confirmation (e.g. after a spam burst).
    Teams already in the bracket are kept."""
    db.get_or_404(Tournament, tournament_id)
    pending = [t for t in Team.query.filter_by(tournament_id=tournament_id, is_confirmed=False)
               if not _team_in_matches(t.id)]
    if not pending:
        return jsonify({'success': True, 'removed': 0})
    removed = [{'team_id': t.id, 'name': t.name} for t in pending]
    for t in pending:
        _clear_display_refs(t.id)
        db.session.delete(t)
    audit.record('team.reject', f'{len(removed)} pending teams removed', tournament_id=tournament_id,
                 details={'teams': removed})
    db.session.commit()
    for r in removed:
        socketio.emit('team_removed', {'tournament_id': tournament_id, 'team_id': r['team_id'],
                                       'team_name': r['name']})
    return jsonify({'success': True, 'removed': len(removed)})


@admin.route('/tournament/<int:tournament_id>/team/<int:team_id>/checkin', methods=['POST'])
@login_required
def admin_checkin_team(tournament_id, team_id):
    """Check in a team on event day (a desk list only: it doesn't change who plays)."""
    team = db.get_or_404(Team, team_id)
    if team.tournament_id != tournament_id:
        return jsonify({'success': False, 'error': 'Team not in this tournament'}), 400

    team.is_checked_in = not team.is_checked_in
    audit.record('team.checkin',
                 f'Team "{team.name}" ' + ('checked in' if team.is_checked_in else 'check-in undone'),
                 tournament_id=tournament_id,
                 details={'team_id': team.id, 'checked_in': bool(team.is_checked_in)})
    db.session.commit()

    return jsonify({'success': True, 'checked_in': team.is_checked_in})


@admin.route('/tournament/<int:tournament_id>/registration/toggle', methods=['POST'])
@login_required
def admin_toggle_registration(tournament_id):
    """Toggle registration open/closed."""
    tournament = db.get_or_404(Tournament, tournament_id)
    if not tournament.registration_open and \
            (tournament.status not in ('registration', 'ready') or _bracket_exists(tournament_id)):
        return jsonify({'success': False,
                        'error': 'The tournament has started, so registration stays closed.'}), 400
    tournament.registration_open = not tournament.registration_open
    audit.record('tournament.registration',
                 'Registration ' + ('opened' if tournament.registration_open else 'closed'),
                 tournament_id=tournament_id, details={'registration_open': tournament.registration_open})
    db.session.commit()

    socketio.emit('registration_status_changed', {
        'tournament_id': tournament_id,
        'registration_open': tournament.registration_open
    })

    return jsonify({
        'success': True,
        'registration_open': tournament.registration_open
    })


@admin.route('/tournament/<int:tournament_id>/start', methods=['POST'])
@login_required
def admin_start_tournament(tournament_id):
    """Start the tournament (close registration, generate bracket).

    Only confirmed teams play; check-in does not matter. Teams still pending
    are left out and named in the response and the audit log."""
    tournament = db.get_or_404(Tournament, tournament_id)

    if tournament.status not in ('registration', 'ready') or \
            Match.query.filter_by(tournament_id=tournament_id).first():
        return jsonify({'success': False, 'error': 'Tournament has already been started'}), 400

    teams = Team.query.filter_by(tournament_id=tournament_id, is_confirmed=True).all()
    team_ids = [t.id for t in teams]
    excluded = [t.name for t in Team.query.filter_by(tournament_id=tournament_id, is_confirmed=False)
                .order_by(Team.registered_at, Team.id)]

    needed = _teams_needed(tournament)
    if len(teams) < needed:
        error = f'Need at least {needed} confirmed teams to start (now {len(teams)} confirmed).'
        if excluded:
            error += f' {len(excluded)} still pending: confirm them first.'
        return jsonify({'success': False, 'error': error}), 400

    tournament.registration_open = False
    tournament.status = 'in_progress'
    tournament.current_phase = 'group' if tournament.format in ('round_robin', 'round_robin_playoffs', 'swiss') else 'bracket'
    summary = f'Tournament "{tournament.name}" started with {len(teams)} teams'
    if excluded:
        summary += f'; left out (pending): {", ".join(excluded)}'
    audit.record('tournament.start', summary,
                 tournament_id=tournament_id, details={'team_ids': team_ids, 'excluded': excluded})
    db.session.commit()

    generate_bracket(tournament_id, tournament.format or 'single_elimination', team_ids)
    _audit_bracket_generated(tournament, team_ids)
    audit.commit()

    socketio.emit('tournament_started', {
        'tournament_id': tournament_id,
        'team_count': len(teams)
    })

    message = f'Tournament started with {len(teams)} teams! Bracket generated.'
    if excluded:
        message += f' Not in the bracket (still pending): {", ".join(excluded)}.'
    return jsonify({
        'success': True,
        'team_count': len(teams),
        'excluded': excluded,
        'message': message
    })


@admin.route('/tournament/<int:tournament_id>/regenerate-code', methods=['POST'])
@login_required
def admin_regenerate_code(tournament_id):
    """Generate a new registration code."""
    tournament = db.get_or_404(Tournament, tournament_id)
    tournament.registration_code = Tournament.generate_registration_code()
    audit.record('tournament.registration_code', 'Registration code regenerated',
                 tournament_id=tournament_id)
    db.session.commit()

    return jsonify({
        'success': True,
        'code': tournament.registration_code,
        'url': url_for('register.register_tournament', code=tournament.registration_code, _external=True),
    })


# ==================== API Token Management ====================

@admin.route('/api-tokens')
@login_required
def manage_api_tokens():
    """Manage API tokens for external integrations.

    Admins are peers: every admin sees, revokes and deletes every token (a
    departed volunteer's token must not be out of everyone else's reach)."""
    tokens = APIToken.query.order_by(APIToken.created_at.desc(), APIToken.id.desc()).all()
    tournaments = Tournament.query.all()
    scopes = APIToken.SCOPES
    now = utc_now()
    # The DB hands back naive datetimes: compare in aware UTC (as_utc)
    expired_ids = {t.id for t in tokens if t.expires_at and as_utc(t.expires_at) < now}

    return render_template('admin/api_tokens.html',
                          tokens=tokens,
                          tournaments=tournaments,
                          scopes=scopes,
                          expired_ids=expired_ids)


@admin.route('/api-tokens/create', methods=['POST'])
@login_required
def create_api_token():
    """Create a new API token."""
    admin_id = session.get('admin_id')
    data = json_body() or request.form.to_dict()
    
    name = str(data.get('name') or 'Unnamed Token').strip()[:80]
    if not name:
        name = 'Unnamed Token'
    
    # Get tournament scope (optional)
    tournament_id = parse_id(data.get('tournament_id'))
    if tournament_id is not None and not db.session.get(Tournament, tournament_id):
        return jsonify({'success': False, 'error': 'Tournament not found'}), 400
    
    # Get permissions
    permissions = data.get('permissions')
    if isinstance(permissions, str):
        try:
            permissions = json.loads(permissions)
        except json.JSONDecodeError:
            permissions = APIToken.SCOPES
    elif not permissions:
        permissions = APIToken.SCOPES
    # Only keep known scopes
    if not isinstance(permissions, list):
        permissions = [permissions]
    permissions = [p for p in permissions if p in APIToken.SCOPES]
    if not permissions:
        return jsonify({'success': False, 'error': 'No valid permissions selected'}), 400
    
    # Get expiration
    expires_at = None
    expires_days = _int_or(data.get('expires_days'), None)
    if expires_days and expires_days > 0:
        from datetime import timedelta
        expires_at = datetime.now(timezone.utc) + timedelta(days=expires_days)
    
    # Create token
    token, raw_token = APIToken.create_token(
        name=name,
        admin_id=admin_id,
        permissions=permissions,
        tournament_id=tournament_id,
        expires_at=expires_at
    )
    
    db.session.add(token)
    db.session.flush()
    # Never the raw token or its hash: name, prefix and scope only
    audit.record('api_token.create', f'API token "{token.name}" created ({token.token_prefix}…)',
                 tournament_id=tournament_id,
                 details={'token_id': token.id, 'name': token.name, 'prefix': token.token_prefix,
                          'permissions': permissions, 'tournament_id': tournament_id,
                          'expires_at': expires_at.isoformat() if expires_at else None})
    db.session.commit()
    
    # Return raw token (shown only once!)
    return jsonify({
        'success': True,
        'token': raw_token,
        'token_info': token.to_dict(),
        'message': 'Token created. Copy it now - it will not be shown again!'
    })


@admin.route('/api-tokens/<int:token_id>/revoke', methods=['POST'])
@login_required
def revoke_api_token(token_id):
    """Revoke an API token."""
    token = db.session.get(APIToken, token_id)  # any admin's token: admins are peers
    
    if not token:
        return jsonify({'success': False, 'error': 'Token not found'}), 404
    
    token.is_active = False
    audit.record('api_token.revoke', f'API token "{token.name}" revoked ({token.token_prefix}…)',
                 tournament_id=token.tournament_id,
                 details={'token_id': token.id, 'name': token.name, 'prefix': token.token_prefix})
    db.session.commit()
    
    return jsonify({'success': True, 'message': 'Token revoked'})


@admin.route('/api-tokens/<int:token_id>/delete', methods=['POST'])
@login_required
def delete_api_token(token_id):
    """Delete an API token."""
    token = db.session.get(APIToken, token_id)  # any admin's token: admins are peers
    
    if not token:
        return jsonify({'success': False, 'error': 'Token not found'}), 404
    
    audit.record('api_token.delete', f'API token "{token.name}" deleted ({token.token_prefix}…)',
                 tournament_id=token.tournament_id,
                 details={'token_id': token.id, 'name': token.name, 'prefix': token.token_prefix})
    db.session.delete(token)
    db.session.commit()
    
    return jsonify({'success': True, 'message': 'Token deleted'})


@admin.route('/api-tokens/list', methods=['GET'])
@login_required
def list_api_tokens():
    """List every admin's API tokens (JSON); see manage_api_tokens."""
    tokens = APIToken.query.order_by(APIToken.created_at.desc(), APIToken.id.desc()).all()
    
    return jsonify({
        'tokens': [t.to_dict() for t in tokens]
    })

