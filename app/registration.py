"""
Team validation and registration, shared by the public form, the JSON API
and the admin panel so every path applies the same rules.
"""
import re

from app import db
from app.models import Team
from app.utils import sanitize_text

TEAM_NAME_MAX = 20     # Team.name column
PLAYER_NAME_MAX = 30   # Team.player1 / player2 columns
EMAIL_MAX = 100
PHONE_MAX = 20

_EMAIL_RE = re.compile(r'^[^@\s]+@[^@\s]+\.[^@\s]+$')


def clean_name(value):
    """Trim, drop control characters and collapse inner whitespace.

    No length cut here: callers reject over-long input instead of silently
    truncating it.
    """
    value = sanitize_text(value, max_length=None)
    return re.sub(r'\s+', ' ', value)


def validate_team(name, player1, player2, require_players=True, email=None, phone=None,
                  require_email=False):
    """Return (cleaned_fields_dict, error_message)."""
    name, player1, player2 = clean_name(name), clean_name(player1), clean_name(player2)
    email = clean_name(email) or None
    phone = clean_name(phone) or None

    if not name:
        return None, 'Team name is required'
    if len(name) > TEAM_NAME_MAX:
        return None, f'Team name must be at most {TEAM_NAME_MAX} characters'
    for label, value in (('Player 1', player1), ('Player 2', player2)):
        if require_players and not value:
            return None, f'{label} name is required'
        if len(value) > PLAYER_NAME_MAX:
            return None, f'{label} name must be at most {PLAYER_NAME_MAX} characters'
    if require_email and not email:
        return None, 'Email is required for this tournament'
    if email and (len(email) > EMAIL_MAX or not _EMAIL_RE.match(email)):
        return None, 'Please enter a valid email address'
    if phone and len(phone) > PHONE_MAX:
        return None, f'Phone number must be at most {PHONE_MAX} characters'
    return {'name': name, 'player1': player1, 'player2': player2,
            'email': email, 'phone': phone}, None


def name_taken(name, tournament_id):
    """Team names are unique per tournament, ignoring case."""
    q = Team.query.filter(db.func.lower(Team.name) == name.lower())
    q = q.filter(Team.tournament_id == tournament_id) if tournament_id is not None \
        else q.filter(Team.tournament_id.is_(None))
    return q.first() is not None


def register_team(tournament, data, ip=None, confirmed=None, commit=True):
    """Register a team for a tournament. Returns (team, error_message).

    `data` holds team_name/name, player1, player2, email, phone. With
    commit=False the team is only flushed (the caller commits it together
    with its audit entry).
    """
    can_register, message = tournament.can_register()
    if not can_register:
        return None, message
    fields, error = validate_team(
        data.get('team_name', data.get('name')), data.get('player1'), data.get('player2'),
        require_players=bool(tournament.require_player_names),
        email=data.get('email'), phone=data.get('phone'),
        require_email=bool(tournament.require_email),
    )
    if error:
        return None, error
    if name_taken(fields['name'], tournament.id):
        return None, 'A team with this name is already registered'
    team = Team(
        tournament_id=tournament.id,
        registration_ip=ip,
        is_confirmed=(not tournament.require_confirmation) if confirmed is None else confirmed,
        **fields,
    )
    db.session.add(team)
    if commit:
        db.session.commit()
    else:
        db.session.flush()
    return team, None
