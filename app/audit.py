"""
Audit log: who changed what, and when.

Every state-changing route, socket event and admin form calls ``record()``
next to its change. ``record()`` only adds the row to ``db.session``, so the
caller's own commit saves it together with the change (and a rolled-back
change leaves no audit row). It never raises into the caller: a broken audit
must not break scoring at a live event.

Never pass passwords, password hashes, raw API tokens or secret keys; as a
second line of defence, detail keys that look like secrets are redacted.
"""
import json
import logging
import threading
import time

from app import db

logger = logging.getLogger(__name__)

SUMMARY_MAX = 300
_SECRET_MARKERS = ('password', 'secret', 'token_hash', 'raw_token', 'csrf', 'hash')
_SECRET_KEYS = {'token', 'api_key', 'key'}

# blueprint name -> source label
_BLUEPRINT_SOURCES = {
    'admin': 'admin',
    'auth': 'admin',
    'api': 'api',
    'external_api': 'external_api',
    'input': 'ipad',
    'register': 'registration',
    'display': 'display',
}
_REGISTRATION_ENDPOINTS = {'api.api_register_team', 'api.api_validate_code'}


def _is_secret_key(key):
    k = str(key).lower()
    return k in _SECRET_KEYS or any(marker in k for marker in _SECRET_MARKERS)


def _scrub(value, depth=0):
    """Copy of details with secret-looking keys redacted."""
    if depth > 6:
        return '...'
    if isinstance(value, dict):
        return {str(k): ('[redacted]' if _is_secret_key(k) else _scrub(v, depth + 1))
                for k, v in value.items()}
    if isinstance(value, (list, tuple, set)):
        return [_scrub(v, depth + 1) for v in value]
    return value


def _in_socket_event():
    from flask import request
    return getattr(request, 'sid', None) is not None and getattr(request, 'namespace', None) is not None


def current_actor():
    """Who is doing this: admin username, api:<token name>, tv:<code>,
    public (anonymous web visitor) or system (no request)."""
    from flask import has_request_context, request, session
    if not has_request_context():
        return 'system'
    token = getattr(request, 'api_token', None)
    if token is not None:
        return f'api:{token.name}'
    if session.get('admin_username'):
        return str(session['admin_username'])
    if session.get('admin_id'):
        return f'admin#{session["admin_id"]}'
    tv_id = session.get('tv_session_id')
    if tv_id:
        from app.models import TVSession
        tv = db.session.get(TVSession, tv_id)
        if tv:
            return f'tv:{tv.code}'
    return 'public'


def current_source():
    """Where the change came from: ipad, admin, api, external_api, socket,
    registration, display or system.

    'ipad' means the iPad control page, whichever transport it used: its
    socket events (score buttons, countdown) and its REST calls. 'socket' is
    any other page's socket event (e.g. the /input/.../remote page)."""
    from flask import has_request_context, request
    if not has_request_context():
        return 'system'
    if _in_socket_event():
        from app import presence
        return 'ipad' if presence.page_of(request.sid) == 'ipad' else 'socket'
    if request.endpoint in _REGISTRATION_ENDPOINTS:
        return 'registration'
    source = _BLUEPRINT_SOURCES.get(request.blueprint or '', 'system')
    if source == 'api':
        # The iPad page drives the internal API; say so when that's where it came from
        from urllib.parse import urlsplit
        path = urlsplit(request.referrer or '').path.rstrip('/')
        if path.startswith('/input/') and path.endswith('/ipad'):
            return 'ipad'
    return source


def record(action, summary, tournament_id=None, match_id=None, details=None, source=None,
           actor=None):
    """Add an audit row to the session (the caller's commit saves it).

    actor/source are derived from the request unless given (a failed login's
    actor is the attempted username; a brand-new screen's is its code).
    Returns the AuditLog row, or None if it could not be built. Never raises.
    """
    try:
        from app.models import AuditLog
        summary = '' if summary is None else str(summary)
        if len(summary) > SUMMARY_MAX:
            summary = summary[:SUMMARY_MAX - 1] + '…'
        entry = AuditLog(
            actor=str(actor or current_actor())[:100],
            source=(source or current_source())[:20],
            action=str(action)[:50],
            tournament_id=tournament_id,
            match_id=match_id,
            summary=summary,
            details=(json.dumps(_scrub(details), default=str, ensure_ascii=False)
                     if details is not None else None),
        )
        db.session.add(entry)
        return entry
    except Exception:  # noqa: BLE001 - auditing must never break the action
        logger.exception('Could not record audit entry %r', action)
        return None


_throttle_lock = threading.Lock()
_throttle = {}  # key -> [window_start, rows_written, suppressed]


def allow(key, limit=10, window_s=60):
    """Rate limit for rows anonymous visitors can cause (failed logins,
    screens opening /display/live): at most `limit` rows per `window_s` per
    key (e.g. per IP), so nobody on the venue network can flood the log.
    Returns None to skip the row, else how many were skipped since the last
    one written (put it in the details). In memory (single worker)."""
    now = time.monotonic()
    with _throttle_lock:
        if len(_throttle) > 10000:  # don't grow forever under a flood of keys
            _throttle.clear()
        entry = _throttle.get(key)
        if entry is None or now - entry[0] >= window_s:
            suppressed = entry[2] if entry else 0
            _throttle[key] = [now, 1, 0]
            return suppressed
        if entry[1] >= limit:
            entry[2] += 1
            return None
        entry[1] += 1
        suppressed, entry[2] = entry[2], 0
        return suppressed


def reset_throttle():
    with _throttle_lock:
        _throttle.clear()


def commit():
    """Commit when the audit row is the only pending change (e.g. a failed
    login). Never raises."""
    try:
        db.session.commit()
    except Exception:  # noqa: BLE001
        logger.exception('Could not save audit entry')
        try:
            db.session.rollback()
        except Exception:  # noqa: BLE001
            pass


# ---------------------------------------------------------------- summaries

def team_name(team, default='TBD'):
    return team.name if team is not None else default


def _team(team_id):
    from app.models import Team
    try:
        return db.session.get(Team, team_id) if team_id else None
    except Exception:  # noqa: BLE001 - summaries must never break the action
        logger.exception('Could not load team %r for the audit log', team_id)
        return None


def match_teams(match):
    """'Servo Squad vs Gear Grinders' (by id, so it is right even right after
    the team ids were changed in this request)."""
    return f'{team_name(_team(match.team1_id))} vs {team_name(_team(match.team2_id))}'


def score_text(a, b):
    return f'{a or 0}–{b or 0}'


def result_text(match):
    """'Servo Squad beat Gear Grinders 3–1': the winner's score first,
    whichever side they played on."""
    winner_is_team1 = match.winner_id == match.team1_id
    loser_id = match.team2_id if winner_is_team1 else match.team1_id
    scores = (match.team1_score, match.team2_score)
    if not winner_is_team1:
        scores = scores[::-1]
    return (f'{team_name(_team(match.winner_id), "?")} beat {team_name(_team(loser_id))} '
            f'{score_text(*scores)}')


def match_state(match):
    """Snapshot of a match for before -> after details."""
    return {
        'team1_id': match.team1_id, 'team1': team_name(_team(match.team1_id), None),
        'team2_id': match.team2_id, 'team2': team_name(_team(match.team2_id), None),
        'team1_score': match.team1_score, 'team2_score': match.team2_score,
        'winner_id': match.winner_id, 'is_completed': bool(match.is_completed),
        'is_current': bool(match.is_current),
    }


def _winner_name(state):
    winner_id = state.get('winner_id')
    if winner_id is None:
        return 'none'
    for side in ('team1', 'team2'):
        if winner_id == state.get(f'{side}_id') and state.get(side):
            return state[side]
    return f'team #{winner_id}'


def describe_match_changes(before, after):
    """What changed between two match_state() snapshots, readable:
    'team 2 Circuit Breakers → Bolt Brigade; score 1–0 → 2–0'. '' when
    either is missing or not a snapshot. Never raises."""
    try:
        if not isinstance(before, dict) or not isinstance(after, dict) \
                or 'team1_id' not in before or 'team1_id' not in after:
            return ''
        parts = []
        for side in (1, 2):
            key = f'team{side}'
            if before.get(f'{key}_id') != after.get(f'{key}_id'):
                parts.append(f"team {side} {before.get(key) or 'TBD'} → {after.get(key) or 'TBD'}")
        old_score = (before.get('team1_score'), before.get('team2_score'))
        new_score = (after.get('team1_score'), after.get('team2_score'))
        if old_score != new_score:
            parts.append(f'score {score_text(*old_score)} → {score_text(*new_score)}')
        if before.get('winner_id') != after.get('winner_id'):
            parts.append(f'winner {_winner_name(before)} → {_winner_name(after)}')
        if bool(before.get('is_completed')) != bool(after.get('is_completed')):
            parts.append('marked finished' if after.get('is_completed') else 'reopened')
        if bool(before.get('is_current')) != bool(after.get('is_current')):
            parts.append('made current' if after.get('is_current') else 'no longer current')
        return '; '.join(parts)
    except Exception:  # noqa: BLE001 - a display helper must never break the page
        logger.exception('Could not describe match changes')
        return ''


def safe(fn):
    """Helpers below build summaries from the database; never raise."""
    import functools

    @functools.wraps(fn)
    def wrapper(*args, **kwargs):
        try:
            return fn(*args, **kwargs)
        except Exception:  # noqa: BLE001
            logger.exception('Could not record audit entry (%s)', fn.__name__)
            return None
    return wrapper


@safe
def record_score(match, before, source=None, tap_id=None):
    """Score change on a match; `before` is (team1_score, team2_score).
    `tap_id`: the iPad's id for the tap, kept so that a tap resent after a
    server restart is recognised (app/scoring.py)."""
    after = (match.team1_score or 0, match.team2_score or 0)
    before = (before[0] or 0, before[1] or 0)
    if before == after:
        return None
    details = {'before': list(before), 'after': list(after)}
    if tap_id is not None:
        details['tap_id'] = tap_id
    return record('match.score',
                  f'Score {score_text(*after)}: {match_teams(match)} (was {score_text(*before)})',
                  tournament_id=match.tournament_id, match_id=match.id,
                  details=details, source=source)


@safe
def record_match_completed(match, source=None):
    winner = _team(match.winner_id)
    return record('match.complete', result_text(match),
                  tournament_id=match.tournament_id, match_id=match.id,
                  details={'winner_id': match.winner_id, 'winner': team_name(winner, None),
                           'team1_score': match.team1_score, 'team2_score': match.team2_score},
                  source=source)


def display_snapshot(state):
    return {'mode': state.mode, 'custom_message': state.custom_message,
            'winner_team_id': state.winner_team_id, 'show_players': state.show_players,
            'theme': state.theme}


@safe
def record_display_change(state, before, source=None):
    """Audit what changed on a tournament's display (mode, message, winner,
    theme); `before` is display_snapshot() taken before the change."""
    after = display_snapshot(state)
    changed = {k: {'before': before.get(k), 'after': after[k]}
               for k in after if before.get(k) != after[k]}
    if not changed:
        return None
    parts = []
    if 'mode' in changed:
        parts.append(f"mode {before.get('mode') or '-'} → {after['mode']}")
    if 'custom_message' in changed:
        parts.append(f"message \"{after['custom_message'] or ''}\"")
    if 'winner_team_id' in changed:
        winner = _team(after['winner_team_id'])
        parts.append(f"winner {winner.name if winner else 'cleared'}")
    if 'theme' in changed:
        parts.append(f"theme {after['theme']}")
    if 'show_players' in changed:
        parts.append(f"player names {'shown' if after['show_players'] else 'hidden'}")
    keys = set(changed)
    if keys == {'theme'}:
        action = 'display.theme'
    elif 'winner_team_id' in keys:
        action = 'display.winner'
    elif 'custom_message' in keys:
        action = 'display.message'
    else:
        action = 'display.mode'
    return record(action, 'Display: ' + ', '.join(parts), tournament_id=state.tournament_id,
                  details=changed, source=source)


@safe
def record_team_registered(team, tournament, source='registration'):
    return record('team.register',
                  f'Team "{team.name}" registered'
                  + ('' if team.is_confirmed else ' (awaiting confirmation)'),
                  tournament_id=tournament.id,
                  details={'team_id': team.id, 'name': team.name, 'player1': team.player1,
                           'player2': team.player2, 'confirmed': bool(team.is_confirmed)},
                  source=source)
