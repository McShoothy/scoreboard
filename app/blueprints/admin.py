"""
Admin blueprint - handles tournament, team, user, and API token management.
"""
from flask import Blueprint, render_template, request, redirect, url_for, session, flash, jsonify
from datetime import datetime, timezone
import logging
import json

from app import db, socketio
from app.models import Team, Tournament, Match, Admin, APIToken, TVSession, DisplayState
from app.utils import sanitize_text, parse_score
from app.registration import validate_team, name_taken
from app.blueprints.auth import login_required
from app.brackets import (
    FORMATS, generate_bracket, calculate_standings, seed_playoffs, create_next_swiss_round,
    complete_match_with_winner, MatchAlreadyCompleted, undo_match_result, set_next_current_match,
)
from app.realtime import (
    emit_score_update, emit_match_complete, emit_current_match_changed, emit_bracket_update,
)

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


def _clear_display_refs(team_id):
    """Displays showing this team as winner must let go before it is deleted."""
    DisplayState.query.filter_by(winner_team_id=team_id).update({'winner_team_id': None})
    TVSession.query.filter_by(winner_team_id=team_id).update({'winner_team_id': None})


def _min_teams_for(format_type):
    return 4 if format_type == 'round_robin_playoffs' else 2


# ==================== Dashboard ====================

@admin.route('/')
@login_required
def admin_index():
    """Admin dashboard."""
    teams = Team.query.all()
    tournaments = Tournament.query.all()
    return render_template('admin/index.html', teams=teams, tournaments=tournaments)


# ==================== Team Management ====================

@admin.route('/teams', methods=['GET', 'POST'])
@login_required
def manage_teams():
    """Manage global teams."""
    if request.method == 'POST':
        fields, error = validate_team(request.form.get('name'), request.form.get('player1'),
                                      request.form.get('player2'))
        if error:
            flash(error, 'error')
            return redirect(url_for('admin.manage_teams'))
        
        if name_taken(fields['name'], None):
            flash(f'Team name "{fields["name"]}" already exists. Please choose a unique name.', 'error')
            return redirect(url_for('admin.manage_teams'))
        
        team = Team(name=fields['name'], player1=fields['player1'], player2=fields['player2'])
        db.session.add(team)
        db.session.commit()
        return redirect(url_for('admin.manage_teams'))
    
    teams = Team.query.all()
    return render_template('admin/teams.html', teams=teams)


@admin.route('/teams/<int:team_id>/delete', methods=['POST'])
@login_required
def delete_team(team_id):
    """Delete a team."""
    team = db.get_or_404(Team, team_id)
    if _team_in_matches(team_id):
        flash(f'Team "{team.name}" is part of a tournament bracket and cannot be deleted', 'error')
        return redirect(url_for('admin.manage_teams'))
    _clear_display_refs(team_id)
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
            custom_code = request.form.get('registration_code', '').strip()
            if custom_code:
                custom_code = custom_code.upper()[:20]
                if Tournament.query.filter_by(registration_code=custom_code).first():
                    flash('That registration code is already in use', 'error')
                    return redirect(url_for('admin.manage_tournaments'))
                tournament.registration_code = custom_code
            else:
                tournament.registration_code = Tournament.generate_registration_code()
            
            tournament.registration_open = True
            tournament.status = 'registration'
            
            tournament.max_teams = max(2, _int_or(request.form.get('max_teams'), 16))
            tournament.min_teams = max(2, _int_or(request.form.get('min_teams'), 4))
            
            tournament.require_confirmation = 'require_confirmation' in request.form
            tournament.require_email = 'require_email' in request.form
            tournament.require_player_names = 'require_player_names' in request.form
            
            db.session.add(tournament)
            db.session.commit()
            
            return redirect(url_for('admin.admin_tournament_registrations', tournament_id=tournament.id))
        else:
            tournament.registration_open = False
            tournament.status = 'ready'
            
            db.session.add(tournament)
            db.session.commit()
            
            team_ids = list(dict.fromkeys(  # de-duplicate, keep order
                tid for tid in (_int_or(t, None) for t in request.form.getlist('teams'))
                if tid is not None and db.session.get(Team, tid)))
            if len(team_ids) < _min_teams_for(format_type):
                db.session.delete(tournament)
                db.session.commit()
                flash(f'Select at least {_min_teams_for(format_type)} teams for this format', 'error')
                return redirect(url_for('admin.manage_tournaments'))
            generate_bracket(tournament.id, format_type, team_ids)
            
            return redirect(url_for('admin.view_tournament', tournament_id=tournament.id))
    
    current_admin_id = session.get('admin_id')
    tournaments = Tournament.query.filter(
        (Tournament.owner_id == current_admin_id) | (Tournament.owner_id == None)
    ).all()
    
    teams = Team.query.filter_by(tournament_id=None).all()
    return render_template('admin/tournaments.html', teams=teams, tournaments=tournaments)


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
    
    return render_template('admin/tournament_view.html', tournament=tournament, matches=matches, standings=standings, all_teams=all_teams)


@admin.route('/tournaments/<int:tournament_id>/delete', methods=['POST'])
@login_required
def delete_tournament(tournament_id):
    """Delete a tournament."""
    tournament = db.get_or_404(Tournament, tournament_id)
    team_ids = [t.id for t in Team.query.filter_by(tournament_id=tournament_id)]
    DisplayState.query.filter_by(tournament_id=tournament_id).delete()
    if team_ids:
        DisplayState.query.filter(DisplayState.winner_team_id.in_(team_ids)).update(
            {'winner_team_id': None}, synchronize_session=False)
        TVSession.query.filter(TVSession.winner_team_id.in_(team_ids)).update(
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
    db.session.delete(tournament)
    db.session.commit()
    return redirect(url_for('admin.manage_tournaments'))


@admin.route('/tournaments/<int:tournament_id>/advance-to-playoffs', methods=['POST'])
@login_required
def advance_to_playoffs(tournament_id):
    """Advance top 4 teams from group stage to playoffs."""
    tournament = db.get_or_404(Tournament, tournament_id)
    
    if tournament.format != 'round_robin_playoffs':
        return redirect(url_for('admin.view_tournament', tournament_id=tournament_id))
    
    if Match.query.filter_by(tournament_id=tournament_id, match_type='group', is_completed=False).first():
        flash('Some group-stage matches are not finished yet; standings may change', 'warning')
    
    ok, error = seed_playoffs(tournament_id)
    if not ok:
        flash(error, 'error')
        return redirect(url_for('admin.view_tournament', tournament_id=tournament_id))
    
    tournament.current_phase = 'playoffs'
    db.session.commit()
    emit_bracket_update(tournament_id)
    current = Match.query.filter_by(tournament_id=tournament_id, is_current=True).first()
    if current:
        emit_current_match_changed(current)
    return redirect(url_for('admin.view_tournament', tournament_id=tournament_id))


@admin.route('/tournaments/<int:tournament_id>/swiss/next-round', methods=['POST'])
@login_required
def swiss_next_round(tournament_id):
    """Pair the next Swiss round from the current standings."""
    tournament = db.get_or_404(Tournament, tournament_id)
    if tournament.format != 'swiss':
        flash('Only Swiss tournaments have additional rounds', 'error')
        return redirect(url_for('admin.view_tournament', tournament_id=tournament_id))
    
    ok, message = create_next_swiss_round(tournament_id)
    flash(message, 'success' if ok else 'error')
    if ok:
        emit_bracket_update(tournament_id)
        current = Match.query.filter_by(tournament_id=tournament_id, is_current=True).first()
        if current:
            emit_current_match_changed(current)
    return redirect(url_for('admin.view_tournament', tournament_id=tournament_id))


@admin.route('/match/<int:match_id>/edit', methods=['POST'])
@login_required
def edit_match(match_id):
    """Manually edit match details (teams, scores, state)."""
    match = db.get_or_404(Match, match_id)
    back = redirect(url_for('admin.view_tournament', tournament_id=match.tournament_id))
    action = request.form.get('action')
    
    # Reopening must happen before anything else changes, so the winner and
    # loser can be pulled back out of the matches they advanced into.
    if action == 'reset' or (action == 'mark_complete' and match.is_completed):
        ok, error = undo_match_result(match)
        if not ok:
            db.session.rollback()
            flash(f'Cannot change match {match.match_number}: {error}', 'error')
            return back
    
    # 1. Update Teams (empty string clears the slot)
    team1_id = request.form.get('team1_id')
    team2_id = request.form.get('team2_id')
    if team1_id is not None:
        match.team1_id = _int_or(team1_id, None) if team1_id.strip() else None
    if team2_id is not None:
        match.team2_id = _int_or(team2_id, None) if team2_id.strip() else None
    
    # 2. Update Scores (invalid numbers keep the current value)
    if action != 'reset':
        for key in ('team1_score', 'team2_score'):
            try:
                setattr(match, key, parse_score(request.form.get(key)))
            except ValueError:
                pass  # keep the current score on invalid input
    
    # 3. Update State
    next_current = None
    if action == 'mark_complete':
        winner_id = _int_or(request.form.get('winner_id'), None)
        if winner_id is None or winner_id not in (match.team1_id, match.team2_id):
            db.session.rollback()
            flash('Pick a winner from the two teams in this match', 'error')
            return back
        # Same path as a normal result: advances winner/loser, resolves byes,
        # picks the next current match.
        try:
            next_current = complete_match_with_winner(match, winner_id)
        except MatchAlreadyCompleted:
            flash('That match was just completed by someone else; reload and check', 'error')
            return back
    elif action == 'set_current':
        Match.query.filter_by(tournament_id=match.tournament_id, is_current=True).update({'is_current': False})
        match.is_current = True
    
    if action != 'mark_complete':
        set_next_current_match(match.tournament_id)
    db.session.commit()
    
    # Tell the monitors
    if action == 'mark_complete':
        emit_match_complete(match, next_current, source='admin')
    else:
        emit_score_update(match, source='admin')
        emit_bracket_update(match.tournament_id)
        current = Match.query.filter_by(tournament_id=match.tournament_id, is_current=True).first()
        if current:
            emit_current_match_changed(current)
    
    flash(f"Match {match.match_number} updated successfully", "success")
    return back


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
    db.session.delete(admin_user)
    db.session.commit()
    flash(f'Admin {admin_user.username} deleted', 'success')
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
    db.session.commit()
    flash(f'Password changed for {admin_user.username}', 'success')
    return redirect(url_for('admin.manage_users'))


# ==================== Registration Management ====================

@admin.route('/tournament/<int:tournament_id>/registrations')
@login_required
def admin_tournament_registrations(tournament_id):
    """View and manage tournament registrations."""
    tournament = db.get_or_404(Tournament, tournament_id)
    teams = Team.query.filter_by(tournament_id=tournament_id).order_by(Team.registered_at).all()
    
    return render_template('admin/registrations.html', tournament=tournament, teams=teams)


@admin.route('/tournament/<int:tournament_id>/team/<int:team_id>/confirm', methods=['POST'])
@login_required
def admin_confirm_team(tournament_id, team_id):
    """Confirm a team registration."""
    team = db.get_or_404(Team, team_id)
    if team.tournament_id != tournament_id:
        return jsonify({'success': False, 'error': 'Team not in this tournament'}), 400
    
    team.is_confirmed = True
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
    data = request.get_json(silent=True) or {}
    
    if Match.query.filter_by(tournament_id=tournament_id).first():
        return jsonify({'success': False, 'error': 'The bracket has already been generated'}), 400
    
    fields, error = validate_team(data.get('name'), data.get('player1'), data.get('player2'),
                                  require_players=bool(tournament.require_player_names))
    if error:
        return jsonify({'success': False, 'error': error}), 400
    if name_taken(fields['name'], tournament_id):
        return jsonify({'success': False, 'error': f'Team name "{fields["name"]}" already exists in this tournament'}), 400
    if tournament.max_teams and tournament.get_registered_team_count() >= tournament.max_teams:
        return jsonify({'success': False, 'error': 'Tournament is full'}), 400
    
    team = Team(tournament_id=tournament_id, is_confirmed=True, **fields)
    db.session.add(team)
    db.session.commit()
    
    socketio.emit('team_registered', {
        'tournament_id': tournament_id,
        'team': team.to_dict()
    })
    
    return jsonify({'success': True, 'team': team.to_dict()})


@admin.route('/tournament/<int:tournament_id>/team/<int:team_id>/reject', methods=['POST'])
@login_required
def admin_reject_team(tournament_id, team_id):
    """Reject/remove a team registration."""
    team = db.get_or_404(Team, team_id)
    if team.tournament_id != tournament_id:
        return jsonify({'success': False, 'error': 'Team not in this tournament'}), 400
    if _team_in_matches(team_id):
        return jsonify({'success': False,
                        'error': 'This team is already in the bracket; edit the match instead'}), 400
    
    team_name = team.name
    _clear_display_refs(team_id)
    db.session.delete(team)
    db.session.commit()
    
    socketio.emit('team_removed', {
        'tournament_id': tournament_id,
        'team_id': team_id,
        'team_name': team_name
    })
    
    return jsonify({'success': True})


@admin.route('/tournament/<int:tournament_id>/team/<int:team_id>/checkin', methods=['POST'])
@login_required
def admin_checkin_team(tournament_id, team_id):
    """Check in a team on event day."""
    team = db.get_or_404(Team, team_id)
    if team.tournament_id != tournament_id:
        return jsonify({'success': False, 'error': 'Team not in this tournament'}), 400
    
    team.is_checked_in = not team.is_checked_in
    db.session.commit()
    
    return jsonify({'success': True, 'checked_in': team.is_checked_in})


@admin.route('/tournament/<int:tournament_id>/registration/toggle', methods=['POST'])
@login_required
def admin_toggle_registration(tournament_id):
    """Toggle registration open/closed."""
    tournament = db.get_or_404(Tournament, tournament_id)
    tournament.registration_open = not tournament.registration_open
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
    """Start the tournament (close registration, generate bracket)."""
    tournament = db.get_or_404(Tournament, tournament_id)
    
    if tournament.status not in ('registration', 'ready') or \
            Match.query.filter_by(tournament_id=tournament_id).first():
        return jsonify({'success': False, 'error': 'Tournament has already been started'}), 400
    
    teams = Team.query.filter_by(tournament_id=tournament_id, is_confirmed=True).all()
    team_ids = [t.id for t in teams]
    
    needed = max(tournament.min_teams or 2, _min_teams_for(tournament.format))
    if len(teams) < needed:
        return jsonify({
            'success': False, 
            'error': f'Need at least {needed} confirmed teams to start'
        }), 400
    
    tournament.registration_open = False
    tournament.status = 'in_progress'
    tournament.current_phase = 'group' if tournament.format in ('round_robin', 'round_robin_playoffs', 'swiss') else 'bracket'
    db.session.commit()
    
    generate_bracket(tournament_id, tournament.format or 'single_elimination', team_ids)
    
    socketio.emit('tournament_started', {
        'tournament_id': tournament_id,
        'team_count': len(teams)
    })
    
    return jsonify({
        'success': True,
        'team_count': len(teams),
        'message': f'Tournament started with {len(teams)} teams! Bracket generated.'
    })


@admin.route('/tournament/<int:tournament_id>/regenerate-code', methods=['POST'])
@login_required
def admin_regenerate_code(tournament_id):
    """Generate a new registration code."""
    tournament = db.get_or_404(Tournament, tournament_id)
    tournament.registration_code = Tournament.generate_registration_code()
    db.session.commit()
    
    return jsonify({
        'success': True,
        'code': tournament.registration_code
    })


# ==================== API Token Management ====================

@admin.route('/api-tokens')
@login_required
def manage_api_tokens():
    """Manage API tokens for external integrations."""
    admin_id = session.get('admin_id')
    tokens = APIToken.query.filter_by(admin_id=admin_id).order_by(APIToken.created_at.desc()).all()
    tournaments = Tournament.query.all()
    scopes = APIToken.SCOPES
    
    return render_template('admin/api_tokens.html', 
                          tokens=tokens, 
                          tournaments=tournaments,
                          scopes=scopes)


@admin.route('/api-tokens/create', methods=['POST'])
@login_required
def create_api_token():
    """Create a new API token."""
    admin_id = session.get('admin_id')
    data = request.get_json(silent=True) or request.form.to_dict()
    
    name = str(data.get('name') or 'Unnamed Token').strip()[:80]
    if not name:
        name = 'Unnamed Token'
    
    # Get tournament scope (optional)
    tournament_id = _int_or(data.get('tournament_id'), None)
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
    admin_id = session.get('admin_id')
    token = APIToken.query.filter_by(id=token_id, admin_id=admin_id).first()
    
    if not token:
        return jsonify({'success': False, 'error': 'Token not found'}), 404
    
    token.is_active = False
    db.session.commit()
    
    return jsonify({'success': True, 'message': 'Token revoked'})


@admin.route('/api-tokens/<int:token_id>/delete', methods=['POST'])
@login_required
def delete_api_token(token_id):
    """Delete an API token."""
    admin_id = session.get('admin_id')
    token = APIToken.query.filter_by(id=token_id, admin_id=admin_id).first()
    
    if not token:
        return jsonify({'success': False, 'error': 'Token not found'}), 404
    
    db.session.delete(token)
    db.session.commit()
    
    return jsonify({'success': True, 'message': 'Token deleted'})


@admin.route('/api-tokens/list', methods=['GET'])
@login_required
def list_api_tokens():
    """List all API tokens for current admin (JSON)."""
    admin_id = session.get('admin_id')
    tokens = APIToken.query.filter_by(admin_id=admin_id).all()
    
    return jsonify({
        'tokens': [t.to_dict() for t in tokens]
    })

