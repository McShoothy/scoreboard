"""
Score changes from the iPad (socket 'update_score') and the internal REST
API (POST /api/match/<id>/score).

A tap is a change ({"team1_delta": +1}), applied in one SQL UPDATE on the
stored score and clamped to 0..MAX_SCORE, so two iPads, quick taps on a slow
network or taps replayed after a reconnect add up instead of overwriting each
other. The legacy absolute form ({"team1_score": 5}) still works.

Only the tournament's current, unfinished match with two teams can be scored
(the conditions are part of the UPDATE, so a match finished a moment ago is
never changed). Finished results are corrected in the admin match editor.
"""
from app import db, audit
from app.models import Match
from app.utils import MAX_SCORE, parse_id, parse_score

ERRORS = {
    'not_found': 'This match no longer exists. Reload.',
    'completed': 'This match is already finished. Use Undo last result to reopen it.',
    'not_current': 'This match is no longer the current match. Reload.',
    'no_teams': "This match doesn't have two teams yet.",
}

# HTTP status for each refusal (REST)
HTTP_STATUS = {'not_found': 404, 'completed': 409, 'not_current': 409, 'invalid': 400}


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


def change_score(match_id, data):
    """Apply a score change. Returns (match, changed, None) on success or
    (None, False, refusal) where refusal is {'ok': False, 'code', 'error'}.
    Commits on success (with the audit entry); never broadcasts."""
    data = data if isinstance(data, dict) else {}
    match_id = parse_id(match_id)
    if match_id is None:
        return None, False, refusal('invalid', 'match_id is required')

    values = {}
    try:
        if 'team1_delta' in data or 'team2_delta' in data:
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

    match = db.session.get(Match, match_id)
    reason = _why_not(match)
    if reason:
        return None, False, reason
    before = (match.team1_score, match.team2_score)
    if not values:  # nothing sent, or a delta of 0: nothing to change
        return match, False, None

    changed = db.session.execute(
        db.update(Match)
        .where(Match.id == match.id,
               Match.is_completed == False,  # noqa: E712
               Match.is_current == True,  # noqa: E712
               Match.team1_id.isnot(None), Match.team2_id.isnot(None))
        .values(**values)
        .execution_options(synchronize_session=False)
    ).rowcount
    if changed != 1:
        # Finished, switched or deleted between the check and the update
        db.session.rollback()
        match = db.session.get(Match, match_id)
        if match is not None:
            db.session.refresh(match)
        return None, False, _why_not(match) or refusal('not_current')
    db.session.refresh(match)
    audit.record_score(match, before, source=None)
    db.session.commit()
    return match, (match.team1_score, match.team2_score) != before or mode == 'absolute', None


def ack(match):
    """Success acknowledgement for a scored match."""
    return {'ok': True, 'match_id': match.id,
            'team1_score': match.team1_score or 0, 'team2_score': match.team2_score or 0}
