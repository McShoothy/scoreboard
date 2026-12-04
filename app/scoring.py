"""
Score changes from the iPad (socket 'update_score') and the internal REST
API (POST /api/match/<id>/score).

A tap is a change ({"team1_delta": +1}), applied in one SQL UPDATE on the
stored score and clamped to 0..MAX_SCORE, so two iPads, quick taps on a slow
network or taps replayed after a reconnect add up instead of overwriting each
other. The legacy absolute form ({"team1_score": 5}) still works.

A tap may name the team instead of the side ({"team_id": 7, "delta": 1}): the
side is looked up when the tap is applied (and checked in the UPDATE), so a
Switch Sides on another iPad can't send the point to the other team.

A tap may carry a "tap_id" (a string of up to 64 characters, unique per tap
batch). A tap_id already applied is never applied again: an iPad that got no
answer resends the same tap_id, and the server answers
{ok: true, duplicate: true, match_id, team1_score, team2_score}. Applied tap
ids are remembered in memory and kept in the tap's audit entry (saved in the
same commit as the score), so a tap resent after a server restart is
recognised too.

Only the tournament's current, unfinished match with two teams can be scored
(the conditions are part of the UPDATE, so a match finished a moment ago is
never changed). Finished results are corrected in the admin match editor.
"""
import json
import logging
from collections import OrderedDict

from app import db, audit
from app.models import Match
from app.utils import MAX_SCORE, parse_id, parse_score

logger = logging.getLogger(__name__)

ERRORS = {
    'not_found': 'This match no longer exists. Reload.',
    'completed': 'This match is already finished. Use Undo last result to reopen it.',
    'not_current': 'This match is no longer the current match. Reload.',
    'no_teams': "This match doesn't have two teams yet.",
    'not_in_match': 'That team is not in this match any more (the teams were changed). '
                    'The point was NOT saved. Reload.',
}

# HTTP status for each refusal (REST)
HTTP_STATUS = {'not_found': 404, 'completed': 409, 'not_current': 409, 'invalid': 400}

# Tap ids already applied, oldest first: (tournament_id, match_id, tap_id).
# In memory, one process (see app/presence.py for the single-worker assumption).
MAX_REMEMBERED_TAPS = 5000
MAX_TAP_ID_LENGTH = 64
_applied_taps = OrderedDict()
_taps_in_flight = set()


def _remember_tap(key):
    _applied_taps[key] = True
    _applied_taps.move_to_end(key)
    while len(_applied_taps) > MAX_REMEMBERED_TAPS:
        _applied_taps.popitem(last=False)


def _applied_before(tournament_id, match_id, tap_id):
    """The tap was applied by an earlier run of the server (its audit entry
    carries the tap_id): a resend after a restart must not count again.
    Only this tournament's rows count: on SQLite a match of a deleted
    tournament may have had the same id (and a robot client may reuse simple
    tap ids such as "1" in every match)."""
    from app.models import AuditLog
    from app.brackets import history_floor
    try:
        rows = (AuditLog.query
                .filter(AuditLog.match_id == match_id, AuditLog.action == 'match.score',
                        AuditLog.tournament_id == tournament_id,
                        AuditLog.id > history_floor(tournament_id),
                        AuditLog.details.contains(json.dumps(tap_id, ensure_ascii=False),
                                                  autoescape=True))
                .all())
    except Exception:  # noqa: BLE001 - the in-memory check still holds
        db.session.rollback()
        logger.exception('Could not look up tap %r of match %s', tap_id, match_id)
        return False
    return any(isinstance(row.details_dict(), dict) and row.details_dict().get('tap_id') == tap_id
               for row in rows)


def forget_taps():
    """Forget every remembered tap id (tests)."""
    _applied_taps.clear()
    _taps_in_flight.clear()


def refusal(code, error=None):
    return {'ok': False, 'code': code, 'error': error or ERRORS.get(code, 'Invalid request')}


def _delta(value):
    """A score change: a whole number (bools and fractions are rejected)."""
    if isinstance(value, bool):
        raise ValueError('Score changes must be whole numbers')
    if isinstance(value, str):
        value = value.strip()
    try:
        delta = int(value)
    except (TypeError, ValueError):
        raise ValueError('Score changes must be whole numbers') from None
    if isinstance(value, float) and value != delta:
        raise ValueError('Score changes must be whole numbers')
    if abs(delta) > MAX_SCORE:
        raise ValueError(f'Score changes must be between -{MAX_SCORE} and {MAX_SCORE}')
    return delta


def _clamped(column, delta):
    total = db.func.coalesce(column, 0) + delta
    return db.case((total < 0, 0), (total > MAX_SCORE, MAX_SCORE), else_=total)


def _why_not(match):
    """Why `match` can't be scored right now (a refusal dict), or None."""
    if match is None:
        return refusal('not_found')
    if match.is_completed:
        return refusal('completed')
    if not match.is_current:
        return refusal('not_current')
    if not (match.team1_id and match.team2_id):
        return refusal('invalid', ERRORS['no_teams'])
    return None


def _tap_id(data):
    """The tap's id, or None when it has none (ValueError when malformed)."""
    tap_id = data.get('tap_id')
    if tap_id is None:
        return None
    if not isinstance(tap_id, str) or not tap_id.strip() or len(tap_id) > MAX_TAP_ID_LENGTH:
        raise ValueError(f'tap_id must be a text of 1 to {MAX_TAP_ID_LENGTH} characters')
    return tap_id


def change_score(match_id, data):
    """Apply a score change. Returns (match, changed, None) on success or
    (None, False, answer), where answer is the final reply: a refusal
    {'ok': False, 'code', 'error'}, or for a tap_id that was already applied
    the success reply {'ok': True, 'duplicate': True, ...} (nothing changed).
    Commits on success (with the audit entry); never broadcasts."""
    data = data if isinstance(data, dict) else {}
    match_id = parse_id(match_id)
    if match_id is None:
        return None, False, refusal('invalid', 'match_id is required')

    values = {}
    team_tap = None  # (team_id, delta): a tap that names the team, not the side
    try:
        tap_id = _tap_id(data)
        if 'team_id' in data:
            team_id = parse_id(data.get('team_id'))
            if team_id is None:
                raise ValueError('team_id must be the id of a team in this match')
            team_tap = (team_id, _delta(data.get('delta')))
            mode = 'delta'
        elif 'team1_delta' in data or 'team2_delta' in data:
            for n in (1, 2):
                key = f'team{n}_delta'
                if key in data and data[key] is not None:
                    delta = _delta(data[key])
                    if delta:
                        column = getattr(Match, f'team{n}_score')
                        values[f'team{n}_score'] = _clamped(column, delta)
            mode = 'delta'
        else:
            for key in ('team1_score', 'team2_score'):
                if key in data:
                    values[key] = parse_score(data[key])
            mode = 'absolute'
    except ValueError as e:
        return None, False, refusal('invalid', str(e))

    tap_key = None
    if tap_id is not None:
        match = db.session.get(Match, match_id)
        if match is None:
            return None, False, refusal('not_found')
        # The tournament is part of the key: on SQLite a deleted tournament's
        # match id can be handed out again while the server keeps running
        tap_key = (match.tournament_id, match_id, tap_id)
        # Checked and claimed with no I/O in between (gevent switches only on
        # I/O), so the same tap arriving twice at once is applied once
        if tap_key in _applied_taps or tap_key in _taps_in_flight:
            return None, False, {**ack(match), 'duplicate': True}
        _taps_in_flight.add(tap_key)
        # (claimed first: this lookup is I/O, so another greenlet may run)
        if _applied_before(tap_key[0], match_id, tap_id):
            _taps_in_flight.discard(tap_key)
            _remember_tap(tap_key)
            match = db.session.get(Match, match_id)
            if match is None:
                return None, False, refusal('not_found')
            return None, False, {**ack(match), 'duplicate': True}
    try:
        result = _apply(match_id, values, team_tap, mode, tap_id=tap_id)
    finally:
        if tap_key is not None:
            _taps_in_flight.discard(tap_key)
    if tap_key is not None and result[2] is None:
        _remember_tap(tap_key)  # refused taps aren't remembered: a resend is judged again
    return result


def _apply(match_id, values, team_tap, mode, retry=True, tap_id=None):
    match = db.session.get(Match, match_id)
    reason = _why_not(match)
    if reason:
        return None, False, reason
    before = (match.team1_score, match.team2_score)
    side_check = []
    if team_tap is not None:
        team_id, delta = team_tap
        if team_id not in (match.team1_id, match.team2_id):
            return None, False, refusal('invalid', ERRORS['not_in_match'])
        n = 1 if team_id == match.team1_id else 2
        values = {f'team{n}_score': _clamped(getattr(Match, f'team{n}_score'), delta)} if delta else {}
        # The team must still be on that side when the UPDATE runs
        side_check = [getattr(Match, f'team{n}_id') == team_id]
    if not values:  # nothing sent, or a delta of 0: nothing to change
        return match, False, None

    changed = db.session.execute(
        db.update(Match)
        .where(Match.id == match.id,
               Match.is_completed == False,  # noqa: E712
               Match.is_current == True,  # noqa: E712
               Match.team1_id.isnot(None), Match.team2_id.isnot(None),
               *side_check)
        .values(**values)
        .execution_options(synchronize_session=False)
    ).rowcount
    if changed != 1:
        # Finished, switched, swapped or deleted between the check and the update
        db.session.rollback()
        match = db.session.get(Match, match_id)
        if match is not None:
            db.session.refresh(match)
        if team_tap is not None and retry and _why_not(match) is None:
            # Sides switched meanwhile: the point goes to the team's new side
            return _apply(match_id, {}, team_tap, mode, retry=False, tap_id=tap_id)
        return None, False, _why_not(match) or refusal('not_current')
    db.session.refresh(match)
    audit.record_score(match, before, source=None, tap_id=tap_id)
    db.session.commit()
    return match, (match.team1_score, match.team2_score) != before or mode == 'absolute', None


def ack(match):
    """Success acknowledgement for a scored match."""
    # team ids say which team each score belongs to, so an iPad that missed a
    # Switch Sides on another device never shows a score under the wrong name
    return {'ok': True, 'match_id': match.id,
            'team1_id': match.team1_id, 'team2_id': match.team2_id,
            'team1_score': match.team1_score or 0, 'team2_score': match.team2_score or 0}
