"""
Register blueprint - public team registration routes.
"""
from flask import Blueprint, render_template, request, redirect, url_for, flash, session

from app import db, socketio
from app.models import Tournament, Team
from app.registration import (
    register_team as register_team_for, normalize_code, registration_throttled, THROTTLED_MESSAGE,
    status_token, read_status_token, note_registration, resubmitted_team, client_address,
    EMAIL_MAX, EMAIL_PATTERN,
)

register = Blueprint('register', __name__)

# Typed form fields carried over when a team has to enter a new code
_CARRY_FIELDS = ('team_name', 'player1', 'player2')

CODE_CHANGED_MESSAGE = ('The registration code for this tournament has changed. '
                        'Ask the organisers for the new code and enter it here.')
REMOVED_MESSAGE = ('This registration is no longer active - it may have been declined. '
                   'Please talk to the organisers.')


def _carry(source):
    """The team's typed fields (from a form or query string), non-empty only."""
    return {k: source.get(k, '').strip()[:100] for k in _CARRY_FIELDS if source.get(k, '').strip()}


def _keep_email(form):
    """The typed email survives an error too, but in the session (not in the
    redirect URL, which ends up in access logs)."""
    email = form.get('email', '').strip()[:EMAIL_MAX]
    if email:
        session['reg_email'] = email


def _prefill(args):
    prefill = _carry(args)
    email = session.pop('reg_email', None)
    if email:
        prefill['email'] = email
    return prefill


def _confirmed_teams(tournament_id):
    return Team.query.filter_by(tournament_id=tournament_id, is_confirmed=True) \
        .order_by(Team.registered_at, Team.id).all()


@register.route('/')
def register_index():
    """Registration landing page - enter tournament code."""
    return render_template('register/index.html', carry=_carry(request.args))


@register.route('/tournament/<code>', methods=['GET'])
def register_tournament(code):
    """Registration page for a specific tournament."""
    tournament = Tournament.query.filter_by(registration_code=normalize_code(code)).first()
    if not tournament:
        flash('Invalid tournament code', 'error')
        return redirect(url_for('register.register_index'))

    can_register, message = tournament.can_register()
    teams = _confirmed_teams(tournament.id)
    total = tournament.get_registered_team_count()

    return render_template('register/tournament.html',
                           tournament=tournament,
                           teams=teams,
                           pending_count=total - len(teams),
                           total_count=total,
                           can_register=can_register,
                           register_message=message,
                           email_pattern=EMAIL_PATTERN,
                           prefill=_prefill(request.args))


@register.route('/join', methods=['POST'])
def register_join():
    """Handle tournament code submission."""
    code = normalize_code(request.form.get('code', ''))
    carry = _carry(request.form)
    if not code:
        flash('Please enter a tournament code', 'error')
        return redirect(url_for('register.register_index', **carry))

    tournament = Tournament.query.filter_by(registration_code=code).first()
    if not tournament:
        flash('Invalid tournament code', 'error')
        return redirect(url_for('register.register_index', **carry))

    return redirect(url_for('register.register_tournament', code=code, **carry))


@register.route('/team', methods=['POST'])
def register_team():
    """Register a team for a tournament."""
    code = normalize_code(request.form.get('tournament_code', ''))
    tournament = Tournament.query.filter_by(registration_code=code).first() if code else None
    if not tournament:
        # Usually the admin generated a new code while this form was open:
        # say so, and keep what the team typed for the next attempt.
        _keep_email(request.form)
        flash(CODE_CHANGED_MESSAGE if code else 'Invalid tournament code', 'error')
        return redirect(url_for('register.register_index', **_carry(request.form)))

    ip = client_address()
    earlier = resubmitted_team(tournament, request.form, ip)
    if earlier is not None:
        # The same form sent twice (double tap, or a retry on slow Wi-Fi):
        # the first submit registered the team, so show its status page
        flash(f'Team "{earlier.name}" is registered: this is its status page.', 'success')
        return redirect(url_for('register.team_status', token=status_token(earlier)))

    if registration_throttled():
        _keep_email(request.form)
        flash(THROTTLED_MESSAGE, 'error')
        return redirect(url_for('register.register_tournament', code=code, **_carry(request.form)))

    team, error = register_team_for(tournament, request.form, ip=ip, commit=False)
    if error:
        note_registration(False)
        _keep_email(request.form)
        flash(error, 'error')
        return redirect(url_for('register.register_tournament', code=code, **_carry(request.form)))

    from app import audit
    audit.record_team_registered(team, tournament)
    db.session.commit()  # the team and its audit entry together
    note_registration(True)
    socketio.emit('team_registered', {'tournament_id': tournament.id, 'team': team.to_dict()})

    if tournament.require_confirmation:
        flash(f'Team "{team.name}" registered! Awaiting admin confirmation.', 'success')
    else:
        flash(f'Team "{team.name}" successfully registered!', 'success')

    return redirect(url_for('register.team_status', token=status_token(team)))


def _render_status(tournament, team):
    teams = _confirmed_teams(tournament.id)
    position = next((i + 1 for i, t in enumerate(teams) if t.id == team.id), None)
    outcome = None
    if tournament.status in ('in_progress', 'completed'):
        from app import tournament_state
        outcome = tournament_state.outcome(tournament)
    return render_template('register/success.html',
                           tournament=tournament,
                           team=team,
                           teams=teams,
                           position=position,
                           outcome=outcome,
                           status_url=url_for('register.team_status', token=status_token(team),
                                              _external=True))


@register.route('/success/<token>')
def team_status(token):
    """A team's status page. Keyed on a signed team token, not on the
    registration code, so it survives a regenerated code."""
    team_id, tournament_id = read_status_token(token)
    if team_id is None:
        flash('This status link is not valid. Ask the organisers to check your registration.', 'error')
        return redirect(url_for('register.register_index'))
    team = db.session.get(Team, team_id)
    tournament = db.session.get(Tournament, tournament_id) if tournament_id else None
    if not team or not tournament or team.tournament_id != tournament.id:
        flash(REMOVED_MESSAGE, 'error')
        return redirect(url_for('register.register_index'))
    return _render_status(tournament, team)


@register.route('/success/<code>/<int:team_id>')
def register_success(code, team_id):
    """Old status links (code + team id): send them to the stable link."""
    tournament = Tournament.query.filter_by(registration_code=normalize_code(code)).first()
    team = db.session.get(Team, team_id)
    if tournament and team and team.tournament_id == tournament.id:
        return redirect(url_for('register.team_status', token=status_token(team)))
    if tournament and not team:
        flash(REMOVED_MESSAGE, 'error')
        return redirect(url_for('register.register_tournament', code=tournament.registration_code))
    flash('This status link no longer works. Ask the organisers to check your registration.', 'error')
    return redirect(url_for('register.register_index'))
