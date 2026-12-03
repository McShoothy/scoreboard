"""
Register blueprint - public team registration routes.
"""
from flask import Blueprint, render_template, request, redirect, url_for, flash

from app import db, socketio
from app.models import Tournament, Team
from app.registration import register_team as register_team_for

register = Blueprint('register', __name__)


@register.route('/')
def register_index():
    """Registration landing page - enter tournament code."""
    return render_template('register/index.html')


@register.route('/tournament/<code>', methods=['GET'])
def register_tournament(code):
    """Registration page for a specific tournament."""
    tournament = Tournament.query.filter_by(registration_code=code.upper()).first()
    if not tournament:
        flash('Invalid tournament code', 'error')
        return redirect(url_for('register.register_index'))
    
    can_register, message = tournament.can_register()
    teams = Team.query.filter_by(tournament_id=tournament.id, is_confirmed=True).order_by(Team.registered_at).all()
    
    return render_template('register/tournament.html', 
                           tournament=tournament, 
                           teams=teams,
                           can_register=can_register,
                           register_message=message)


@register.route('/join', methods=['POST'])
def register_join():
    """Handle tournament code submission."""
    code = request.form.get('code', '').strip().upper()
    if not code:
        flash('Please enter a tournament code', 'error')
        return redirect(url_for('register.register_index'))
    
    tournament = Tournament.query.filter_by(registration_code=code).first()
    if not tournament:
        flash('Invalid tournament code', 'error')
        return redirect(url_for('register.register_index'))
    
    return redirect(url_for('register.register_tournament', code=code))


@register.route('/team', methods=['POST'])
def register_team():
    """Register a team for a tournament."""
    code = request.form.get('tournament_code', '').strip().upper()
    tournament = Tournament.query.filter_by(registration_code=code).first() if code else None
    if not tournament:
        flash('Invalid tournament code', 'error')
        return redirect(url_for('register.register_index'))
    
    team, error = register_team_for(tournament, request.form, ip=request.remote_addr, commit=False)
    if error:
        flash(error, 'error')
        return redirect(url_for('register.register_tournament', code=code))
    
    from app import audit
    audit.record_team_registered(team, tournament)
    db.session.commit()  # the team and its audit entry together
    socketio.emit('team_registered', {'tournament_id': tournament.id, 'team': team.to_dict()})
    
    if tournament.require_confirmation:
        flash(f'Team "{team.name}" registered! Awaiting admin confirmation.', 'success')
    else:
        flash(f'Team "{team.name}" successfully registered!', 'success')
    
    return redirect(url_for('register.register_success', code=code, team_id=team.id))


@register.route('/success/<code>/<int:team_id>')
def register_success(code, team_id):
    """Registration success page."""
    tournament = Tournament.query.filter_by(registration_code=code.upper()).first()
    team = db.session.get(Team, team_id)
    
    if not tournament or not team:
        return redirect(url_for('register.register_index'))
    
    teams = Team.query.filter_by(tournament_id=tournament.id, is_confirmed=True).order_by(Team.registered_at).all()
    
    return render_template('register/success.html', 
                           tournament=tournament, 
                           team=team,
                           teams=teams)
