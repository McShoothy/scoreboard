"""
Team validation and registration, shared by the public form, the JSON API
and the admin panel so every path applies the same rules.
"""
import re
import threading
import time
import unicodedata
from collections import deque
from datetime import timedelta

from app import db
from app.models import Team
from app.utils import sanitize_text

TEAM_NAME_MAX = 20     # Team.name column
PLAYER_NAME_MAX = 30   # Team.player1 / player2 columns
EMAIL_MAX = 100
PHONE_MAX = 20

_EMAIL_RE = re.compile(r'^[^@\s]+@[^@\s]+\.[^@\s]+$')
# The same rule for the browser (the email input's pattern attribute), so a
# typo like 'ann@gmail' is caught on the phone
EMAIL_PATTERN = r'[^@\s]+@[^@\s]+\.[^@\s]+'

# Bidirectional-text controls (LRE/RLE/PDF/LRO/RLO, isolates, LRM/RLM/ALM)
# flip the text around a name on every page and in the audit log.
_BIDI_RE = re.compile('[\u202a-\u202e\u2066-\u2069\u200e\u200f\u061c]')

# Characters that show nothing (zero-width space, word joiner, BOM, soft
# hyphen, Hangul and Braille fillers...): a name made only of them is blank
# on every screen, and 'Robo One' plus one of them looked like a new name.
# ZWJ/ZWNJ (U+200D/U+200C) and the emoji/text selectors U+FE0E/U+FE0F are
# kept: emoji sequences and some scripts need them.
_INVISIBLE_RE = re.compile('[\xad\u034f\u115f\u1160\u17b4\u17b5\u180b-\u180f\u200b'
                           '\u2060-\u206f\u3164\ufeff\uffa0\u2800]')
# Allowed inside a name, but they neither make two names different nor count
# as something visible
_JOINERS = '\u200c\u200d\ufe0e\ufe0f'

# Registration codes go into URLs (/register/tournament/<code>): a '/' or a
# dot-only code would make the page unreachable.
CODE_RE = re.compile(r'^[A-Z0-9-]{3,20}$')
CODE_RULE = 'Registration code: 3-20 letters, numbers or dashes'

# Public sign-ups per client address per minute. A venue's Wi-Fi puts every
# phone behind one address, so only what a script would do is refused:
# successful sign-ups and failed attempts (typos, duplicate names, "full")
# are counted separately, and only once the outcome is known.
REGISTRATIONS_PER_MINUTE = 60
FAILED_REGISTRATIONS_PER_MINUTE = 120
THROTTLE_WINDOW_S = 60

# A second submit of the same form (double tap, retry on slow Wi-Fi) within
# this time gets the first one's status page instead of "name taken".
RESUBMIT_WINDOW = timedelta(minutes=2)

TEXT_FIELDS = ('team_name', 'name', 'player1', 'player2', 'email', 'phone')


def clean_name(value):
    """Trim, drop control, bidi-override and invisible characters, collapse
    inner whitespace.

    No length cut here: callers reject over-long input instead of silently
    truncating it.
    """
    value = sanitize_text(value, max_length=None)
    value = _INVISIBLE_RE.sub('', _BIDI_RE.sub('', value))
    return re.sub(r'\s+', ' ', value).strip()


def has_visible(value):
    """True when the text has at least one letter, number, punctuation mark
    or symbol, i.e. something that shows up on a screen."""
    return any(unicodedata.category(c)[0] in 'LNPS' and c not in _JOINERS
               for c in value or '')


def name_key(value):
    """What makes two team names 'the same': case, width variants (NFKC),
    invisible characters, joiners and extra spaces are ignored."""
    value = unicodedata.normalize('NFKC', value or '')
    value = _INVISIBLE_RE.sub('', _BIDI_RE.sub('', value))
    # Every format character (tags, other zero-width marks) and variation
    # selector, not only the ones clean_name removes
    value = ''.join(c for c in value if c not in _JOINERS and unicodedata.category(c) != 'Cf'
                    and not ('\ufe00' <= c <= '\ufe0f' or '\U000e0100' <= c <= '\U000e01ef'))
    return re.sub(r'\s+', ' ', value).strip().casefold()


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


def client_address():
    """The phone's address, as stored on the team and used by the throttle.

    On Heroku the app installs ProxyFix (app/__init__.py), which puts the
    address the router saw into remote_addr. X-Forwarded-For is not read
    here: without a proxy in front, any client could send a new one with
    every request and get a fresh limit each time."""
    from flask import request
    return request.remote_addr or '?'


def _throttle_store():
    """Counts per app instance (a new app, e.g. in tests, starts empty). In
    memory: the app runs a single worker."""
    from flask import current_app
    store = current_app.extensions.get('registration_throttle')
    if store is None:
        store = current_app.extensions.setdefault(
            'registration_throttle', {'lock': threading.Lock(), 'hits': {}})
    return store


_THROTTLE_LIMITS = {True: REGISTRATIONS_PER_MINUTE, False: FAILED_REGISTRATIONS_PER_MINUTE}


def registration_throttled():
    """True when this client address registered, or failed to register, too
    many teams in the last minute (stops a script filling the tournament).
    Only checks; count each outcome with note_registration()."""
    addr, now = client_address(), time.monotonic()
    store = _throttle_store()
    with store['lock']:
        for success, limit in _THROTTLE_LIMITS.items():
            hits = store['hits'].get((success, addr))
            # hits keeps the last `limit` attempt times: the oldest one still
            # inside the window means `limit` attempts in the window
            if hits and len(hits) >= limit and now - hits[0] < THROTTLE_WINDOW_S:
                return True
    return False


def note_registration(success):
    """Count one registration attempt (successful or not) from this client
    address."""
    success = bool(success)
    addr, now = client_address(), time.monotonic()
    store = _throttle_store()
    with store['lock']:
        if len(store['hits']) > 10000:  # don't grow forever under a flood of addresses
            store['hits'].clear()
        hits = store['hits'].get((success, addr))
        if hits is None:
            hits = store['hits'][(success, addr)] = deque(maxlen=_THROTTLE_LIMITS[success])
        hits.append(now)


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
    from itsdangerous import BadData
    try:
        team_id, tournament_id = _status_serializer().loads(token)
        return int(team_id), (int(tournament_id) if tournament_id is not None else None)
    except (BadData, TypeError, ValueError):
        return None, None


def players_text(team):
    """'A & B', 'A', or '' - never a lone '&'."""
    return ' & '.join(p for p in (team.player1, team.player2) if p)


def validate_team(name, player1, player2, require_players=True, email=None, phone=None,
                  require_email=False):
    """Return (cleaned_fields_dict, error_message)."""
    # A name with nothing visible in it counts as empty
    name, player1, player2 = (value if has_visible(value) else ''
                              for value in (clean_name(name), clean_name(player1), clean_name(player2)))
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


def same_name_team(name, tournament_id, exclude_id=None):
    """The team in this tournament (or in the team pool, for None) whose name
    is the same as `name` (see name_key), or None. `exclude_id`: the team
    being renamed (it may change the case of its own name)."""
    key = name_key(name)
    q = Team.query.filter(Team.tournament_id == tournament_id) if tournament_id is not None \
        else Team.query.filter(Team.tournament_id.is_(None))
    if exclude_id is not None:
        q = q.filter(Team.id != exclude_id)
    return next((t for t in q.order_by(Team.id) if name_key(t.name) == key), None)


def name_taken(name, tournament_id, exclude_id=None):
    """Team names are unique per tournament (see name_key)."""
    return same_name_team(name, tournament_id, exclude_id) is not None


def resubmitted_team(tournament, data, ip):
    """The team this same form registered moments ago from the same address
    (a double tap, or a retry on slow Wi-Fi), or None. Every typed field must
    match, so a different team that picked the same name is still told the
    name is taken."""
    fields, error = validate_team(
        data.get('team_name', data.get('name')), data.get('player1'), data.get('player2'),
        require_players=False, email=data.get('email'), phone=data.get('phone'))
    if error or not ip:
        return None
    team = same_name_team(fields['name'], tournament.id)
    if team is None or team.registration_ip != ip or not team.registered_at:
        return None
    from app.models import as_utc, utc_now
    if utc_now() - as_utc(team.registered_at) > RESUBMIT_WINDOW:
        return None
    if any((getattr(team, k) or '') != (fields[k] or '')
           for k in ('name', 'player1', 'player2', 'email', 'phone')):
        return None
    return team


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
