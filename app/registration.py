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

# Bidirectional-text controls (LRE/RLE/PDF/LRO/RLO, isolates, LRM/RLM/ALM)
# flip the text around a name on every page and in the audit log.
_BIDI_RE = re.compile('[\u202a-\u202e\u2066-\u2069\u200e\u200f\u061c]')

# Registration codes go into URLs (/register/tournament/<code>): a '/' or a
# dot-only code would make the page unreachable.
CODE_RE = re.compile(r'^[A-Z0-9-]{3,20}$')
CODE_RULE = 'Registration code: 3-20 letters, numbers or dashes'

# Public sign-up attempts per client address per minute. Generous, because a
# venue's Wi-Fi often puts every phone behind one address; a refused team
# keeps what it typed and only has to wait a minute.
REGISTRATIONS_PER_MINUTE = 20

TEXT_FIELDS = ('team_name', 'name', 'player1', 'player2', 'email', 'phone')


def clean_name(value):
    """Trim, drop control and bidi-override characters, collapse inner
    whitespace.

    No length cut here: callers reject over-long input instead of silently
    truncating it.
    """
    value = sanitize_text(value, max_length=None)
    value = _BIDI_RE.sub('', value)
    return re.sub(r'\s+', ' ', value).strip()


def normalize_code(value):
    """Registration code as stored: trimmed and upper case ('' for none)."""
    return value.strip().upper() if isinstance(value, str) else ''


def valid_code(code):
    return bool(CODE_RE.match(code or ''))


def non_text_error(data):
    """JSON clients may send numbers or lists for name fields; refuse them
    instead of storing "['x']"."""
    for key in TEXT_FIELDS:
        value = data.get(key)
        if value is not None and not isinstance(value, str):
            return 'Team and player names must be text'
    return None


def _client_address():
    """The phone's address. Behind Heroku's router every request comes from
    the router, which appends the real client to X-Forwarded-For, so take the
    last entry (a client can only add entries in front of it)."""
    from flask import request
    forwarded = [a.strip() for a in request.headers.get('X-Forwarded-For', '').split(',') if a.strip()]
    return forwarded[-1] if forwarded else (request.remote_addr or '?')


def registration_throttled():
    """True when this client address has tried to register too many teams in
    the last minute (stops a script filling the tournament in a second)."""
    from app import audit
    return audit.allow(('team.register', _client_address()), limit=REGISTRATIONS_PER_MINUTE,
                       window_s=60) is None


THROTTLED_MESSAGE = 'Too many registrations from this network. Please wait a minute and try again.'


def _status_serializer():
    from flask import current_app
    from itsdangerous import URLSafeSerializer
    return URLSafeSerializer(current_app.secret_key, salt='team-status')


def status_token(team):
    """Stable link for a team's status page. It does not contain the
    registration code, so it keeps working after the code is regenerated."""
    return _status_serializer().dumps([team.id, team.tournament_id])


def read_status_token(token):
    """(team_id, tournament_id) from a status token, or (None, None)."""
    from itsdangerous import BadSignature
    try:
        team_id, tournament_id = _status_serializer().loads(token)
        return int(team_id), (int(tournament_id) if tournament_id is not None else None)
    except (BadSignature, TypeError, ValueError):
        return None, None


def players_text(team):
    """'A & B', 'A', or '' - never a lone '&'."""
    return ' & '.join(p for p in (team.player1, team.player2) if p)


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


def name_taken(name, tournament_id, exclude_id=None):
    """Team names are unique per tournament, ignoring case. `exclude_id`:
    the team being renamed (it may change the case of its own name)."""
    q = Team.query.filter(db.func.lower(Team.name) == name.lower())
    if exclude_id is not None:
        q = q.filter(Team.id != exclude_id)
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
