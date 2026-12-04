"""
Tournament engine: bracket generation for every format, match progression
(advancing winners/losers, byes, grand-final reset), Swiss pairing, standings
and display labels.

Routes should call into this module instead of manipulating match links
themselves, so every entry point (iPad, internal API, external API, admin
editor) progresses a tournament the same way.
"""
import math
import random
from itertools import combinations  # noqa: F401  (kept for callers/tests)

from app import db
from app.models import Match, utc_now

ELIMINATION_TYPES = ('bracket', 'losers_bracket', 'finals', 'finals_reset')

FORMATS = {
    'single_elimination': 'Single Elimination',
    'double_elimination': 'Double Elimination',
    'round_robin': 'Round Robin',
    'round_robin_playoffs': 'Round Robin + Playoffs',
    'swiss': 'Swiss',
}

# Round numbers used outside the plain "1..n" range
PLAYOFF_ROUND = 100          # round robin + playoffs: semifinals (final = 101)
LOSERS_ROUND_BASE = 100      # double elimination: losers round r = 100 + r
GRAND_FINAL_ROUND = 200
GRAND_FINAL_RESET_ROUND = 201


# ==================== Progression ====================

def _slot_for(match, slot):
    """Slot a match feeds into: explicit, else legacy parity rule."""
    if slot in (1, 2):
        return slot
    return 1 if match.match_number % 2 == 1 else 2


def _place(target_id, slot, team_id):
    target = db.session.get(Match, target_id) if target_id else None
    if not target or not team_id:
        return None
    if slot == 1:
        target.team1_id = team_id
    else:
        target.team2_id = team_id
    return target


def advance_winner(match):
    """Send a completed match's winner (and, in double elimination, its loser)
    to the matches they feed. Returns the winner's next match (or None)."""
    if not match.is_completed and not match.winner_id:
        return None
    nxt = _place(match.next_match_id, _slot_for(match, match.next_slot), match.winner_id)
    _place(match.loser_next_match_id, match.loser_next_slot or 2, match.loser_id)
    return nxt


def _handle_grand_final(match):
    """Double elimination: if the losers-bracket champion (team2) wins the
    grand final, both teams have one loss and the reset match is played.
    Otherwise the reset is skipped."""
    if match.match_type != 'finals':
        return
    reset = Match.query.filter_by(tournament_id=match.tournament_id,
                                  match_type='finals_reset').first()
    if not reset:
        return
    if match.winner_id == match.team2_id:
        reset.team1_id, reset.team2_id = match.team1_id, match.team2_id
        reset.is_completed = False
        reset.winner_id = None
    else:
        reset.team1_id, reset.team2_id = match.winner_id, None
        reset.winner_id = match.winner_id
        reset.is_completed = True
        reset.is_current = False


def resolve_byes(tournament_id):
    """Auto-complete elimination matches that can never get a second team.

    A match whose feeder matches are all finished but which still has fewer
    than two teams is a bye: a lone team advances; an empty match is closed.
    This cascades (e.g. through the losers bracket when winners-bracket byes
    produce no loser). Matches without feeders are left alone.
    """
    matches = Match.query.filter(Match.tournament_id == tournament_id,
                                 Match.match_type.in_(ELIMINATION_TYPES)).all()
    feeders = {}
    for m in matches:
        if m.next_match_id:
            feeders.setdefault(m.next_match_id, []).append(m)
        if m.loser_next_match_id:
            feeders.setdefault(m.loser_next_match_id, []).append(m)

    changed = True
    while changed:
        changed = False
        for m in matches:
            if m.is_completed or m.match_type == 'finals_reset' or m.id not in feeders:
                continue
            if not all(f.is_completed for f in feeders[m.id]):
                continue
            teams = [t for t in (m.team1_id, m.team2_id) if t]
            if len(teams) == 2:
                continue
            m.is_completed = True
            m.is_current = False
            if teams:
                m.winner_id = teams[0]
                advance_winner(m)
            changed = True


def _play_order_key(match):
    """Order playable matches so the bracket flows naturally (losers-bracket
    rounds interleave with the winners rounds that feed them)."""
    r = match.round_number
    if match.match_type == 'losers_bracket':
        lr = r - LOSERS_ROUND_BASE
        if lr == 1:
            key = 1.5
        elif lr % 2 == 0:
            key = lr // 2 + 1.25
        else:
            key = lr // 2 + 1.5
    elif match.match_type in ('finals', 'finals_reset'):
        key = r * 10
    else:
        key = r
    return (key, match.match_number, match.id)


def _is_playable(match):
    return bool(not match.is_completed and match.team1_id and match.team2_id)


def _playable_matches(tournament_id, exclude_current=False):
    """Unfinished matches with both teams, minus group matches left over once
    a round robin + playoffs tournament has moved on to its playoffs."""
    query = Match.query.filter(
        Match.tournament_id == tournament_id,
        Match.is_completed == False,  # noqa: E712
        Match.team1_id.isnot(None),
        Match.team2_id.isnot(None),
    )
    if exclude_current:
        query = query.filter(Match.is_current == False)  # noqa: E712
    playable = query.all()
    if playable:
        from app.models import Tournament
        tournament = db.session.get(Tournament, tournament_id)
        if tournament and tournament.format == 'round_robin_playoffs' \
                and tournament.current_phase in ('playoffs', 'completed'):
            playable = [m for m in playable if m.match_type != 'group']
    return playable


def set_next_current_match(tournament_id):
    """Ensure exactly one playable match is current; return it (or None).

    A match flagged current that can't be played (already finished, or a team
    slot is empty) loses the flag, so a stale flag never blocks the bracket."""
    keep = None
    for match in Match.query.filter_by(tournament_id=tournament_id, is_current=True) \
            .order_by(Match.id).all():
        if keep is None and _is_playable(match):
            keep = match
        else:
            match.is_current = False
    if keep:
        return keep
    playable = _playable_matches(tournament_id)
    if not playable:
        return None
    nxt = min(playable, key=_play_order_key)
    nxt.is_current = True
    return nxt


def upcoming_match(tournament_id, current=None):
    """The match that will be played after `current`, in the same order
    set_next_current_match() picks matches. None when nothing is left, or when
    the next match to play is still waiting for `current`'s result (its winner
    or loser goes there), so screens never advertise the wrong match."""
    if current is None:
        current = Match.query.filter_by(tournament_id=tournament_id, is_current=True).first()
    playable = [m for m in _playable_matches(tournament_id, exclude_current=True)
                if current is None or m.id != current.id]
    candidate = min(playable, key=_play_order_key) if playable else None
    if current is not None:
        for fed_id in (current.next_match_id, current.loser_next_match_id):
            fed = db.session.get(Match, fed_id) if fed_id else None
            if fed is None or fed.is_completed or fed.match_type == 'finals_reset':
                continue
            if candidate is None or _play_order_key(fed) < _play_order_key(candidate):
                return None
    return candidate


class MatchAlreadyCompleted(Exception):
    """Another request finished this match first."""


class MatchNotCurrent(Exception):
    """The match is no longer the tournament's current match (another device
    picked another match meanwhile)."""


def left_out_reason(match):
    """Why `match` can't be played any more although it is unfinished (a
    group match left out when the playoffs were seeded), or None."""
    if match is None or match.is_completed or match.match_type != 'group':
        return None
    from app.models import Tournament
    tournament = db.session.get(Tournament, match.tournament_id)
    if tournament and tournament.format == 'round_robin_playoffs' \
            and tournament.current_phase in ('playoffs', 'completed'):
        return ('This group match was left out when the playoffs were seeded, '
                'so it is not played any more.')
    return None


def complete_match_with_winner(match, winner_id, stop_clock=True, require_current=False):
    """Finish a match: record the winner, route winner/loser onward, resolve
    resulting byes and pick the next current match. Does not commit.

    The tournament's match clock stops (stop_clock=False keeps it running:
    a forfeit of some other match must not stop the live match's clock).
    Matches a withdrawn team would now have to play are forfeited, and a
    tournament whose last match is decided is marked completed.

    The completion is claimed with a conditional UPDATE, so if two requests
    (say the iPad and the robot API) finish the same match at the same moment,
    only one wins and the other gets MatchAlreadyCompleted instead of
    advancing the winner twice. The claim also requires the winner to still
    be one of the match's teams (checked in the database, not on the copy
    loaded earlier), so a result can't be recorded for a team that a
    simultaneous undo just pulled out of this match.

    require_current=True (the iPad's winner confirm) also requires the match
    to still be the tournament's current match, else MatchNotCurrent.
    """
    db.session.flush()  # pending changes (e.g. an admin reopening the match) count
    conditions = [Match.id == match.id, Match.is_completed == False,  # noqa: E712
                  # The winner must still be in the match: an undo of the
                  # previous result may have just pulled them back out
                  db.or_(Match.team1_id == winner_id, Match.team2_id == winner_id)]
    if require_current:
        conditions.append(Match.is_current == True)  # noqa: E712
    claimed = db.session.execute(
        db.update(Match).where(*conditions)
        .values(is_completed=True)
        .execution_options(synchronize_session=False)
    ).rowcount
    if claimed != 1:
        db.session.rollback()
        if require_current:
            fresh = db.session.get(Match, match.id)
            if fresh is not None and not fresh.is_completed and not fresh.is_current:
                raise MatchNotCurrent(match.id)
        raise MatchAlreadyCompleted(match.id)
    match.winner_id = winner_id
    match.is_completed = True
    match.is_current = False
    match.completed_at = utc_now()
    advance_winner(match)
    _handle_grand_final(match)
    if stop_clock:
        from app.models import DisplayState  # the match clock stops with the match
        DisplayState.query.filter_by(tournament_id=match.tournament_id).update(
            {'timer_started_at': None, 'timer_duration': None}, synchronize_session='fetch')
    db.session.flush()
    resolve_byes(match.tournament_id)
    db.session.flush()
    forfeit_withdrawn(match.tournament_id)
    nxt = set_next_current_match(match.tournament_id)
    mark_finished_if_done(match.tournament_id)
    return nxt


# ==================== Tournament finished ====================

def tournament_is_finished(tournament_id):
    """True once every match that decides the tournament is played: the final
    (round robin + playoffs), or every match (elimination, round robin).
    Swiss never finishes on its own: an admin can always pair another round."""
    from app.models import Tournament
    tournament = db.session.get(Tournament, tournament_id)
    if not tournament or tournament.format == 'swiss':
        return False
    matches = Match.query.filter_by(tournament_id=tournament_id).all()
    if not matches:
        return False
    if tournament.format == 'round_robin_playoffs':
        finals = [m for m in matches if m.round_number > PLAYOFF_ROUND]
        return bool(finals) and all(m.is_completed for m in finals)
    return all(m.is_completed for m in matches)


def mark_finished_if_done(tournament_id):
    """Set status/phase 'completed' when the last deciding match is done
    (_reopen_tournament() undoes it when a result is undone), and put the
    tournament's screens on the champion screen."""
    from app.models import Tournament
    tournament = db.session.get(Tournament, tournament_id)
    if tournament and tournament.status != 'completed' and tournament_is_finished(tournament_id):
        tournament.status = 'completed'
        tournament.current_phase = 'completed'
        show_champion_screen(tournament_id)
        return True
    return False


def _display_state(tournament_id):
    """The tournament's DisplayState, created (not committed) if missing."""
    from app.models import DisplayState
    state = DisplayState.query.filter_by(tournament_id=tournament_id).first()
    if state is None:
        state = DisplayState(mode='waiting', tournament_id=tournament_id)
        db.session.add(state)
    return state


def show_champion_screen(tournament_id):
    """The tournament is over: its screens show the champion ('winner' mode
    without a team: the TVs look the champion, or a tie for first, up from
    the outcome). No clock, no live match. Does not commit or broadcast:
    the caller sends display_update after its commit."""
    state = _display_state(tournament_id)
    state.mode = 'winner'
    state.winner_team_id = None
    state.match_id = None
    state.clear_timer()
    return state


def _hide_champion_screen(tournament_id):
    """An undo reopened the tournament: leave the champion screen."""
    from app.models import DisplayState
    state = DisplayState.query.filter_by(tournament_id=tournament_id).first()
    if state is not None and state.mode == 'winner':
        state.mode = 'scoreboard'
        state.winner_team_id = None


# ==================== Withdrawn teams ====================

def history_floor(tournament_id):
    """The id of the newest 'tournament.delete' audit row for this tournament
    id (0 if none). The audit log outlives a deleted tournament, and SQLite
    hands the ids of the newest deleted rows out again, so a new tournament
    (and its teams and matches) can have the ids of a deleted one. Audit
    rows up to this id belong to the deleted tournament: state derived from
    the audit log (withdrawals, forfeits, undos) only reads rows after it."""
    from app.models import AuditLog
    floor = (db.session.query(db.func.max(AuditLog.id))
             .filter(AuditLog.tournament_id == tournament_id,
                     AuditLog.action == 'tournament.delete').scalar())
    return floor or 0


def withdrawn_team_ids(tournament_id):
    """Teams withdrawn from this tournament (admin 'Withdraw' and not
    reinstated since). Kept in the audit log, so no schema change is needed."""
    from app.models import AuditLog
    rows = (AuditLog.query
            .filter(AuditLog.tournament_id == tournament_id,
                    AuditLog.id > history_floor(tournament_id),
                    AuditLog.action.in_(('team.withdraw', 'team.reinstate')))
            .order_by(AuditLog.id).all())
    withdrawn = set()
    for row in rows:
        details = row.details_dict() or {}
        team_id = details.get('team_id') if isinstance(details, dict) else None
        if not isinstance(team_id, int):
            continue
        if row.action == 'team.withdraw':
            withdrawn.add(team_id)
        else:
            withdrawn.discard(team_id)
    return withdrawn


def forfeit_withdrawn(tournament_id, withdrawn=None):
    """Complete every unfinished match with a withdrawn team: the opponent
    wins by forfeit. The score is set to 0-0 (a forfeit counts only as a win
    and a loss, never in the +/- tiebreak); a score the match had when the
    team withdrew is kept in the audit entry. When both teams withdrew,
    nobody plays it: a group match is closed without a winner, and in a
    bracket team 1 moves on (its next match is then forfeited in turn), so
    such a match never becomes the live match. Repeats, since a forfeit can
    move a team into another such match. Returns the matches completed.
    Does not commit."""
    withdrawn = withdrawn_team_ids(tournament_id) if withdrawn is None else set(withdrawn)
    done = []
    if not withdrawn:
        return done
    for _ in range(1000):  # a bracket never needs anywhere near this many passes
        target = None
        for m in Match.query.filter(Match.tournament_id == tournament_id,
                                    Match.is_completed == False,  # noqa: E712
                                    Match.team1_id.isnot(None),
                                    Match.team2_id.isnot(None)).all():
            if m.team1_id in withdrawn or m.team2_id in withdrawn:
                target = m
                break
        if target is None:
            break
        both = target.team1_id in withdrawn and target.team2_id in withdrawn
        if both:
            opponent = target.team1_id if target.match_type in ELIMINATION_TYPES else None
        else:
            opponent = target.team2_id if target.team1_id in withdrawn else target.team1_id
        partial = (target.team1_score or 0, target.team2_score or 0)
        target.team1_score = 0
        target.team2_score = 0
        target.winner_id = opponent
        target.is_completed = True
        target.completed_at = utc_now()
        was_current = target.is_current
        target.is_current = False
        if was_current:
            from app.models import DisplayState
            DisplayState.query.filter_by(tournament_id=tournament_id).update(
                {'timer_started_at': None, 'timer_duration': None}, synchronize_session='fetch')
        advance_winner(target)
        _handle_grand_final(target)
        db.session.flush()
        from app import audit
        if both:
            summary = (f'Not played: both {_team_label(target.team1_id)} and '
                       f'{_team_label(target.team2_id)} withdrew: {_match_label(target)}')
            withdrawn_ids = [target.team1_id, target.team2_id]
        else:
            summary = (f'{_team_label(opponent)} wins by forfeit ({_team_label(target.loser_id)} '
                       f'withdrew): {_match_label(target)}')
            withdrawn_ids = [target.loser_id]
        audit.record('match.forfeit', summary,
                     tournament_id=tournament_id, match_id=target.id,
                     details={'winner_id': opponent, 'withdrawn_team_id': withdrawn_ids[0],
                              'withdrawn_team_ids': withdrawn_ids,
                              'team1_score': partial[0], 'team2_score': partial[1]})
        resolve_byes(tournament_id)
        db.session.flush()
        done.append(target)
    return done


class ResultAlreadyUndone(Exception):
    """Another request reopened this match first."""


class BracketChanged(ResultAlreadyUndone):
    """A match the undo had to change was changed by someone else meanwhile
    (e.g. the next match was just completed or scored)."""


def _feeds(match):
    """(target_id, slot, team_id) for every team a completed match sent onward."""
    return [
        (match.next_match_id, _slot_for(match, match.next_slot), match.winner_id),
        (match.loser_next_match_id, match.loser_next_slot or 2, match.loser_id),
    ]


def _is_bye_result(match):
    """Completed automatically as a bye: exactly one team, who 'won'."""
    teams = [t for t in (match.team1_id, match.team2_id) if t]
    return bool(match.is_completed and match.winner_id and len(teams) == 1
                and match.winner_id == teams[0] and match.match_type != 'finals_reset')


def _team_label(team_id):
    from app.models import Team
    team = db.session.get(Team, team_id) if team_id else None
    return team.name if team else 'That team'


def _match_label(match):
    """How an operator would name a match: 'Semifinal 2 (A vs B)',
    'Winners Round 1, match 3 (A vs B)'. Names keep their capitals."""
    name = match.group_name or f'Round {match.round_number}'
    siblings = Match.query.filter_by(tournament_id=match.tournament_id,
                                     round_number=match.round_number,
                                     group_name=match.group_name).count()
    if siblings > 1:
        name += f', match {match.match_number}'
    teams = [_team_label(t) for t in (match.team1_id, match.team2_id) if t]
    if len(teams) == 2:
        name += f' ({teams[0]} vs {teams[1]})'
    return name


def match_label(match):
    """'Semifinal 2 (A vs B)', 'Swiss Round 1, match 3 (A vs B)',
    'Round Robin round 2, match 1 (A vs B)'."""
    label = _match_label(match)
    if match.group_name in ('Round Robin', 'Group Stage'):
        label = label.replace(match.group_name, f'{match.group_name} round {match.round_number}', 1)
    return label


def _untouched_since_undo(target):
    """True if `target` is a match that the last change to was an undo that
    kept its scores (so its score is the old result, not a game in progress).
    Its score can then be cleared when an earlier result is undone too."""
    from app.models import AuditLog
    if target.is_completed or target.completed_at is not None:
        return False
    try:
        last = (AuditLog.query.filter(AuditLog.match_id == target.id,
                                      AuditLog.tournament_id == target.tournament_id,
                                      AuditLog.id > history_floor(target.tournament_id))
                .order_by(AuditLog.id.desc()).first())
    except Exception:  # noqa: BLE001 - no history: be safe and refuse
        return False
    return last is not None and last.action == 'match.undo'


def _plan_undo(match, plan):
    """Work out how to pull a completed match's winner/loser back out of the
    bracket without changing anything. Fills `plan` and returns None, or
    returns the operator-readable reason it can't be done."""
    if match.match_type == 'finals':
        reset = Match.query.filter_by(tournament_id=match.tournament_id,
                                      match_type='finals_reset').first()
        if reset:
            if reset.is_completed and reset.team2_id:
                return 'The grand final reset has already been played; reset it first'
            if not reset.is_completed and (reset.team1_score or reset.team2_score):
                if reset.id == plan.get('clearable') or _untouched_since_undo(reset):
                    plan['clear_scores'].add(reset.id)
                else:
                    return ('The grand final reset has already started '
                            f'({reset.team1_score or 0}–{reset.team2_score or 0}); '
                            'set its score back to 0–0 first')
            plan['resets'].append(reset)
    for target_id, slot, team_id in _feeds(match):
        target = db.session.get(Match, target_id) if target_id and team_id else None
        if not target or team_id not in (target.team1_id, target.team2_id):
            continue
        if target.is_completed:
            if _is_bye_result(target) and target.winner_id == team_id:
                # A bye this result created: reopen it too (and whatever it fed)
                reason = _plan_undo(target, plan)
                if reason:
                    return reason
                plan['reopen'].append(target)
            else:
                return (f'{_team_label(team_id)} has already played {_match_label(target)}; '
                        f'reset it first')
        elif target.team1_score or target.team2_score:
            if target.id == plan.get('clearable') or _untouched_since_undo(target):
                # Its score is the result that was just undone (kept for
                # correcting), or it is the live match the operator agreed
                # to send back to waiting: pulling a team out makes it
                # meaningless
                plan['clear_scores'].add(target.id)
            else:
                return (f'{_match_label(target)} has already started '
                        f'({target.team1_score or 0}–{target.team2_score or 0}); '
                        f'set its score back to 0–0 first')
        plan['pulls'].append((target, slot, team_id))
    return None


def undo_blocker(match, allow_paired_swiss=False, clearable=None):
    """Why this match's result can't be undone right now (None if it can).
    Never changes anything. `clearable`: see undo_match_result."""
    return _undo_plan(match, allow_paired_swiss, clearable)[0]


def fed_matches(match):
    """Ids of the unfinished matches this result sent a team into (the team
    is still there): undoing it pulls that team back out."""
    ids = set()
    for target_id, _, team_id in _feeds(match):
        target = db.session.get(Match, target_id) if target_id and team_id else None
        if target and not target.is_completed and team_id in (target.team1_id, target.team2_id):
            ids.add(target.id)
    return ids


def _undo_plan(match, allow_paired_swiss=False, clearable=None):
    plan = {'pulls': [], 'reopen': [], 'resets': [], 'clear_scores': set(),
            'clearable': clearable}
    if not (match.is_completed and match.winner_id):
        return None, plan
    if not (match.team1_id and match.team2_id):
        # A bye (or a grand-final reset that wasn't needed): nothing was
        # played. Reopening it would leave a one-team match that nothing
        # ever completes again, stalling the bracket.
        return 'This was a bye; there is no result to reset', plan
    withdrawn = withdrawn_team_ids(match.tournament_id)
    gone = [t for t in (match.team1_id, match.team2_id) if t in withdrawn]
    if gone:
        # Reopened, this match would go live again with a team that is out
        # (and be forfeited again at the next result)
        name = _team_label(gone[0])
        forfeit = match.loser_id in withdrawn and _was_forfeited(match)
        return ((f'This was a forfeit ({name} withdrew). ' if forfeit else f'{name} has withdrawn. ')
                + f'To change it, reinstate {name} in Admin (Teams & check-in) first, then correct '
                  'this result in the admin match editor.'), plan
    from app.models import Tournament
    tournament = db.session.get(Tournament, match.tournament_id)
    fmt = tournament.format if tournament else None
    if fmt == 'swiss' and not allow_paired_swiss:
        # Nothing in a later round depends on this result except its pairing,
        # which stays. Only an admin may correct it (the iPad undo must not
        # jump the screens back to an old round in the middle of a round).
        later = Match.query.filter(Match.tournament_id == match.tournament_id,
                                   Match.round_number > match.round_number) \
            .order_by(Match.round_number).first()
        if later:
            return (f'Swiss round {later.round_number} has already been paired. Ask an admin to '
                    f'correct this result in Admin > tournament > edit match (pick the right '
                    f'winner and press Complete). Pairings already made stay as they are.'), plan
    if fmt == 'round_robin_playoffs' and match.match_type == 'group':
        seeded = (tournament.current_phase in ('playoffs', 'completed')) or Match.query.filter(
            Match.tournament_id == match.tournament_id,
            Match.round_number >= PLAYOFF_ROUND,
            (Match.team1_id.isnot(None)) | (Match.team2_id.isnot(None)),
        ).first() is not None
        if seeded:
            return ('The playoffs have already been seeded from the group standings, so group results '
                    'are locked. To change who plays a semifinal, edit that semifinal\'s teams '
                    'in the admin match editor.'), plan
    return _plan_undo(match, plan), plan


def _reopen_tournament(match):
    """Undoing a result means the tournament isn't over (if it was marked so):
    its screens leave the champion screen too."""
    from app.models import Tournament
    tournament = db.session.get(Tournament, match.tournament_id)
    if tournament and 'completed' in (tournament.status, tournament.current_phase):
        _hide_champion_screen(tournament.id)
    if tournament and tournament.status == 'completed':
        tournament.status = 'in_progress'
    if tournament and tournament.current_phase == 'completed':
        playoff = tournament.format == 'round_robin_playoffs' and match.match_type != 'group'
        tournament.current_phase = ('playoffs' if playoff else
                                    'group' if match.match_type == 'group' else 'bracket')


_GUARDED_FIELDS = ('is_completed', 'winner_id', 'team1_id', 'team2_id',
                   'team1_score', 'team2_score')


def _guarded_set(target, **values):
    """Change a match the undo planned on, but only if it is still exactly as
    the plan saw it (checked in the database in the UPDATE itself). If another
    request changed it meanwhile (completed or scored it), roll everything
    back and raise BracketChanged instead of corrupting the bracket."""
    conditions = [Match.id == target.id]
    for name in _GUARDED_FIELDS:
        column, value = getattr(Match, name), getattr(target, name)
        if name.endswith('_score'):
            conditions.append(db.func.coalesce(column, 0) == (value or 0))
        elif name == 'is_completed':
            conditions.append(column == bool(value))
        elif value is None:
            conditions.append(column.is_(None))
        else:
            conditions.append(column == value)
    changed = db.session.execute(
        db.update(Match).where(*conditions).values(**values)
        .execution_options(synchronize_session=False)
    ).rowcount
    if changed != 1:
        db.session.rollback()
        raise BracketChanged(target.id)
    for name, value in values.items():
        setattr(target, name, value)


def undo_match_result(match, keep_scores=False, claim=False, allow_paired_swiss=False,
                      clearable=None):
    """Reopen a completed match, pulling its winner/loser back out of the
    matches they were sent to (and reopening byes that result created).

    Refuses (returns (False, reason)) when the bracket has already built on
    the result: a team already played its next match or that match has a
    score, the grand-final reset was played, a later Swiss round was paired,
    the playoffs were seeded from the group stage, or the match was a bye.
    Returns (True, None).

    keep_scores=True keeps the match's scores (the iPad "undo last result",
    so the operator can correct the winner). claim=True reopens the match with
    a conditional UPDATE, so of two requests undoing the same result only one
    succeeds; the other gets ResultAlreadyUndone. Every other match the undo
    changes is changed with a conditional UPDATE too, so a simultaneous
    result/score on the next match makes this raise BracketChanged (a
    ResultAlreadyUndone) after rolling back. Does not commit.

    allow_paired_swiss=True (admin match editor only) lets an admin correct a
    Swiss result after the next round was paired; the pairings stay.

    clearable=<match id>: the live match the operator agreed to send back to
    waiting (iPad undo with force). If this result fed a team into it and it
    already has points, its score is cleared instead of refusing the undo
    (the caller keeps the old score in its audit entry).
    """
    if match.is_completed and match.winner_id:
        extra = (allow_paired_swiss, clearable) if allow_paired_swiss or clearable else ()
        reason, plan = _undo_plan(match, *extra)
        if reason:
            return False, reason
        db.session.flush()
        if claim:
            completed_at = match.completed_at
            claimed = db.session.execute(
                db.update(Match)
                .where(Match.id == match.id, Match.is_completed == True,  # noqa: E712
                       Match.winner_id == match.winner_id,
                       (Match.completed_at.is_(None) if completed_at is None
                        else Match.completed_at == completed_at))
                .values(is_completed=False)
                .execution_options(synchronize_session=False)
            ).rowcount
            if claimed != 1:
                db.session.rollback()
                raise ResultAlreadyUndone(match.id)
        clear = plan['clear_scores']
        for target, slot, team_id in plan['pulls']:
            team1, team2 = target.team1_id, target.team2_id
            if (team1 if slot == 1 else team2) == team_id:
                if slot == 1:
                    team1 = None
                else:
                    team2 = None
            elif slot == 1 and team2 == team_id:
                # Teams were swapped in that match: put the other team back in its slot
                team1, team2 = None, team1
            elif slot == 2 and team1 == team_id:
                team1, team2 = team2, None
            values = {'team1_id': team1, 'team2_id': team2, 'is_current': False}
            if target.id in clear:
                values.update(team1_score=0, team2_score=0)
            _guarded_set(target, **values)
        for bye in plan['reopen']:
            _guarded_set(bye, is_completed=False, winner_id=None, completed_at=None,
                         is_current=False)
        for reset in plan['resets']:
            values = {'team1_id': None, 'team2_id': None, 'winner_id': None,
                      'is_completed': False, 'is_current': False, 'completed_at': None}
            if reset.id in clear:
                values.update(team1_score=0, team2_score=0)
            _guarded_set(reset, **values)
        _reopen_tournament(match)
    match.is_completed = False
    match.winner_id = None
    match.completed_at = None
    if not keep_scores:
        match.team1_score = 0
        match.team2_score = 0
    return True, None


def _was_forfeited(match):
    """The match's current result is a forfeit (recorded by
    forfeit_withdrawn, not undone or edited since)."""
    from app.models import AuditLog
    last = (AuditLog.query.filter(AuditLog.match_id == match.id,
                                  AuditLog.tournament_id == match.tournament_id,
                                  AuditLog.id > history_floor(match.tournament_id),
                                  AuditLog.action.in_(('match.forfeit', 'match.complete',
                                                       'match.undo', 'match.reset')))
            .order_by(AuditLog.id.desc()).first())
    return last is not None and last.action == 'match.forfeit'


def find_last_result(tournament_id):
    """The most recently completed real match of a tournament (two teams and
    a winner; byes don't count), or None. Matches of a withdrawn team are
    skipped: their forfeits are not the operator's last result, and
    reopening one would make the withdrawn team's match live again."""
    query = Match.query.filter(
        Match.tournament_id == tournament_id,
        Match.is_completed == True,  # noqa: E712
        Match.winner_id.isnot(None),
        Match.team1_id.isnot(None),
        Match.team2_id.isnot(None),
    )
    withdrawn = withdrawn_team_ids(tournament_id)
    if withdrawn:
        query = query.filter(Match.team1_id.notin_(withdrawn), Match.team2_id.notin_(withdrawn))
    return query.order_by(
        Match.completed_at.is_(None),   # NULLs (older results) last
        Match.completed_at.desc(),
        Match.id.desc(),
    ).first()


# ==================== Elimination brackets ====================

def _seed_order(bracket_size):
    """Standard bracket seed order, e.g. 8 -> [1, 8, 4, 5, 2, 7, 3, 6].

    Pairing seeds this way spreads the top seeds (and therefore the byes,
    which go to the top seeds) evenly across the bracket.
    """
    order = [1]
    while len(order) < bracket_size:
        n = len(order) * 2
        order = [x for seed in order for x in (seed, n + 1 - seed)]
    return order


def _build_elimination_rounds(tournament_id, team_ids, match_type='bracket', label='Round'):
    """Create a linked single-elimination tree and seed round 1.

    Byes go to the top seeds via standard seed order, so no first-round match
    is ever empty and bye winners are spread across the next round. Byes are
    NOT completed here; call _complete_first_round_byes() once every link
    (including losers-bracket links) exists. Returns a list of rounds.
    """
    num_teams = len(team_ids)
    num_rounds = math.ceil(math.log2(num_teams))
    bracket_size = 2 ** num_rounds

    rounds = []
    for round_num in range(1, num_rounds + 1):
        matches_in_round = bracket_size // (2 ** round_num)
        rounds.append([
            Match(tournament_id=tournament_id, round_number=round_num, match_number=n,
                  match_type=match_type, group_name=f'{label} {round_num}')
            for n in range(1, matches_in_round + 1)
        ])
    db.session.add_all([m for r in rounds for m in r])
    db.session.flush()  # assign ids for linking

    for current_round, next_round in zip(rounds, rounds[1:]):
        for i, match in enumerate(current_round):
            match.next_match_id = next_round[i // 2].id
            match.next_slot = i % 2 + 1

    order = _seed_order(bracket_size)
    for i, match in enumerate(rounds[0]):
        s1, s2 = order[2 * i], order[2 * i + 1]
        match.team1_id = team_ids[s1 - 1] if s1 <= num_teams else None
        match.team2_id = team_ids[s2 - 1] if s2 <= num_teams else None
    return rounds


def _complete_first_round_byes(first_round):
    for match in first_round:
        teams = [t for t in (match.team1_id, match.team2_id) if t]
        if len(teams) == 1:
            match.winner_id = teams[0]
            match.is_completed = True
            advance_winner(match)


def create_single_elimination_bracket(tournament_id, team_ids):
    """Single elimination with byes for team counts that aren't a power of two."""
    if len(team_ids) < 2:
        return
    team_ids = [int(t) for t in team_ids]
    random.shuffle(team_ids)

    rounds = _build_elimination_rounds(tournament_id, team_ids)
    if len(rounds) > 1:
        for m in rounds[-1]:
            m.group_name = 'Final'
        if len(rounds) > 2:
            for i, m in enumerate(rounds[-2], 1):
                m.group_name = f'Semifinal {i}'
    _complete_first_round_byes(rounds[0])
    db.session.flush()
    resolve_byes(tournament_id)
    set_next_current_match(tournament_id)
    db.session.commit()


def create_double_elimination_bracket(tournament_id, team_ids):
    """Double elimination: a team is out after its second loss.

    Winners bracket rounds 1..k; losers bracket rounds 101..100+2(k-1), where
    odd losers rounds play losers-bracket survivors against each other and even
    rounds take the teams dropping from winners round (r/2 + 1); grand final
    (round 200) between the two bracket champions, plus a reset match
    (round 201) that is only played if the losers-bracket champion wins it.
    """
    num_teams = len(team_ids)
    if num_teams < 2:
        return
    team_ids = [int(t) for t in team_ids]
    random.shuffle(team_ids)

    wb = _build_elimination_rounds(tournament_id, team_ids, 'bracket', 'Winners Round')
    k = len(wb)
    bracket_size = 2 ** k

    lb = []
    for r in range(1, 2 * (k - 1) + 1):
        count = bracket_size // 2 ** (math.ceil(r / 2) + 1)
        lb.append([
            Match(tournament_id=tournament_id, round_number=LOSERS_ROUND_BASE + r,
                  match_number=n, match_type='losers_bracket', group_name=f'Losers Round {r}')
            for n in range(1, count + 1)
        ])
    grand_final = Match(tournament_id=tournament_id, round_number=GRAND_FINAL_ROUND,
                        match_number=1, match_type='finals', group_name='Grand Final')
    reset = Match(tournament_id=tournament_id, round_number=GRAND_FINAL_RESET_ROUND,
                  match_number=1, match_type='finals_reset', group_name='Grand Final Reset')
    db.session.add_all([m for r in lb for m in r] + [grand_final, reset])
    db.session.flush()

    wb_final = wb[-1][0]
    wb_final.group_name = 'Winners Final'
    wb_final.next_match_id, wb_final.next_slot = grand_final.id, 1

    if k == 1:
        wb_final.loser_next_match_id, wb_final.loser_next_slot = grand_final.id, 2
    else:
        # Winners round 1 losers pair up in losers round 1
        for i, m in enumerate(wb[0]):
            m.loser_next_match_id = lb[0][i // 2].id
            m.loser_next_slot = i % 2 + 1
        for j in range(1, k):
            drop_round = lb[2 * j - 1]          # losers round 2j
            # Losers from winners round j+1 drop in (reversed to avoid rematches)
            for i, m in enumerate(wb[j]):
                target = drop_round[len(drop_round) - 1 - i]
                m.loser_next_match_id, m.loser_next_slot = target.id, 2
            # Survivors of losers round 2j-1 meet the dropped teams
            for i, m in enumerate(lb[2 * j - 2]):
                m.next_match_id, m.next_slot = drop_round[i].id, 1
            # Winners of losers round 2j pair up in round 2j+1 (if any)
            if 2 * j < len(lb):
                for i, m in enumerate(drop_round):
                    m.next_match_id = lb[2 * j][i // 2].id
                    m.next_slot = i % 2 + 1
        lb_final = lb[-1][0]
        lb_final.group_name = 'Losers Final'
        lb_final.next_match_id, lb_final.next_slot = grand_final.id, 2

    _complete_first_round_byes(wb[0])
    db.session.flush()
    resolve_byes(tournament_id)
    set_next_current_match(tournament_id)
    db.session.commit()


# ==================== Round robin ====================

def _round_robin_schedule(team_ids):
    """Circle-method schedule: each round, every team plays at most once.

    (The old code chunked random pairings into "rounds", so a team could be
    scheduled twice in one round while another sat out.)
    """
    teams = list(team_ids)
    if len(teams) % 2:
        teams.append(None)
    n = len(teams)
    schedule = []
    for _ in range(n - 1):
        pairs = [(teams[i], teams[n - 1 - i]) for i in range(n // 2)]
        schedule.append([p for p in pairs if None not in p])
        teams = [teams[0]] + [teams[-1]] + teams[1:-1]
    return schedule


def _create_group_stage(tournament_id, team_ids, label):
    for round_num, pairs in enumerate(_round_robin_schedule(team_ids), 1):
        random.shuffle(pairs)
        for match_num, (t1, t2) in enumerate(pairs, 1):
            db.session.add(Match(
                tournament_id=tournament_id, round_number=round_num, match_number=match_num,
                team1_id=int(t1), team2_id=int(t2), match_type='group', group_name=label,
            ))


def create_round_robin(tournament_id, team_ids):
    """Round robin - every team plays every other team once."""
    if len(team_ids) < 2:
        return
    team_ids = list(team_ids)
    random.shuffle(team_ids)
    _create_group_stage(tournament_id, team_ids, 'Round Robin')
    db.session.flush()
    set_next_current_match(tournament_id)
    db.session.commit()


def create_round_robin_playoffs(tournament_id, team_ids):
    """Round robin group stage, then top-4 semifinals and a final.

    The semifinals are seeded from the standings by advance_to_playoffs().
    """
    if len(team_ids) < 2:
        return
    team_ids = list(team_ids)
    random.shuffle(team_ids)
    _create_group_stage(tournament_id, team_ids, 'Group Stage')

    semis = [Match(tournament_id=tournament_id, round_number=PLAYOFF_ROUND, match_number=n,
                   match_type='bracket', group_name=f'Semifinal {n}') for n in (1, 2)]
    final = Match(tournament_id=tournament_id, round_number=PLAYOFF_ROUND + 1, match_number=1,
                  match_type='finals', group_name='Finals')
    db.session.add_all(semis + [final])
    db.session.flush()  # ids are only assigned on flush
    for slot, semi in enumerate(semis, 1):
        semi.next_match_id, semi.next_slot = final.id, slot

    set_next_current_match(tournament_id)
    db.session.commit()


def playoff_cut_tie(standings, spots=4):
    """Teams tied (same wins, +/- and points for) across the playoff cut-off,
    e.g. 4th and 5th place level: their order is arbitrary, so an admin must
    decide. [] when the cut is clear."""
    eligible = [e for e in standings if not e.get('withdrawn')]
    if len(eligible) <= spots:
        return []
    key = standing_key(eligible[spots - 1])
    if standing_key(eligible[spots]) != key:
        return []
    return [e for e in eligible if standing_key(e) == key]


def _ordinal(n):
    suffix = 'th' if 10 <= n % 100 <= 20 else {1: 'st', 2: 'nd', 3: 'rd'}.get(n % 10, 'th')
    return f'{n}{suffix}'


def cut_tie_text(tied, spots=4):
    """'3rd–5th place are tied (A, B, C): the order shown decides seeds 3 and
    4 and who goes out' for playoff_cut_tie()'s teams ('' when no tie)."""
    if not tied:
        return ''
    positions = [e['position'] for e in tied]
    first, last = min(positions), max(positions)
    names = ', '.join(e['team'].name if e.get('team') else '?' for e in tied)
    seeds = (f'seed {spots}' if first == spots
             else f'seeds {first} and {spots}' if spots - first == 1
             else f'seeds {first}–{spots}')
    return (f'{_ordinal(first)}–{_ordinal(last)} place are tied ({names}): the order shown '
            f'decides {seeds} and who goes out')


def seed_playoffs(tournament_id):
    """Put the group stage's top 4 into the semifinals (1v4, 2v3).
    Withdrawn teams are skipped. Returns (ok, error_message). Does not commit."""
    standings = [e for e in calculate_standings(tournament_id) if not e.get('withdrawn')]
    if len(standings) < 4:
        return False, 'Need at least 4 teams in the standings to start the playoffs'
    semis = Match.query.filter_by(tournament_id=tournament_id, round_number=PLAYOFF_ROUND) \
        .order_by(Match.match_number).all()
    if len(semis) < 2:
        return False, 'This tournament has no playoff bracket'
    if any(s.is_completed for s in semis):
        return False, 'Playoffs have already started'
    semis[0].team1_id, semis[0].team2_id = standings[0]['team_id'], standings[3]['team_id']
    semis[1].team1_id, semis[1].team2_id = standings[1]['team_id'], standings[2]['team_id']
    Match.query.filter_by(tournament_id=tournament_id, is_current=True).update({'is_current': False})
    semis[0].is_current = True
    return True, None


# ==================== Swiss ====================

def create_swiss_round(tournament_id, team_ids, round_num=1):
    """Swiss round 1: random pairings; with an odd count the last team gets a bye."""
    if len(team_ids) < 2:
        return
    team_ids = [int(t) for t in team_ids]
    random.shuffle(team_ids)
    pairs = [(team_ids[i], team_ids[i + 1]) for i in range(0, len(team_ids) - 1, 2)]
    bye = team_ids[-1] if len(team_ids) % 2 else None
    _create_swiss_matches(tournament_id, round_num, pairs, bye)
    db.session.flush()
    set_next_current_match(tournament_id)
    db.session.commit()


def _create_swiss_matches(tournament_id, round_num, pairs, bye_team):
    match_num = 0
    for match_num, (t1, t2) in enumerate(pairs, 1):
        db.session.add(Match(
            tournament_id=tournament_id, round_number=round_num, match_number=match_num,
            team1_id=t1, team2_id=t2, match_type='group', group_name=f'Swiss Round {round_num}',
        ))
    if bye_team:
        db.session.add(Match(
            tournament_id=tournament_id, round_number=round_num, match_number=match_num + 1,
            team1_id=bye_team, team2_id=None, match_type='group',
            group_name=f'Swiss Round {round_num} (Bye)', is_completed=True, winner_id=bye_team,
        ))


def _pair_without_rematches(ranked, played, budget=20000):
    """Pair teams top-down, each with the closest-ranked opponent not yet
    played (backtracking). Returns None if impossible within budget."""
    attempts = [0]

    def solve(remaining):
        if not remaining:
            return []
        attempts[0] += 1
        if attempts[0] > budget:
            return None
        first, rest = remaining[0], remaining[1:]
        for i, opp in enumerate(rest):
            if frozenset((first, opp)) in played:
                continue
            tail = solve(rest[:i] + rest[i + 1:])
            if tail is not None:
                return [(first, opp)] + tail
        return None

    return solve(ranked)


def create_next_swiss_round(tournament_id, commit=True):
    """Pair the next Swiss round by record, avoiding rematches where possible.

    Everyone on the tournament's roster is paired (not only teams found in
    the matches, so a team an admin swapped out of a match is not lost),
    except withdrawn teams. With an odd count the bye goes to the
    lowest-ranked team among those with the fewest byes.

    Returns (ok, message). Commits on success unless commit=False (then the
    caller commits, e.g. together with its audit entry).
    """
    matches = Match.query.filter_by(tournament_id=tournament_id).all()
    if not matches:
        return False, 'This tournament has no matches yet'
    if any(not m.is_completed for m in matches):
        return False, 'Finish every match in the current round first'

    withdrawn = withdrawn_team_ids(tournament_id)
    teams, played, byes = set(tournament_roster(tournament_id)), set(), {}
    for m in matches:
        teams.update(t for t in (m.team1_id, m.team2_id) if t)
        if m.team1_id and m.team2_id:
            played.add(frozenset((m.team1_id, m.team2_id)))
        elif m.team1_id or m.team2_id:
            bye_team = m.team1_id or m.team2_id
            byes[bye_team] = byes.get(bye_team, 0) + 1
    teams -= withdrawn
    if len(teams) < 2:
        return False, 'Fewer than 2 teams are still in the tournament; nothing to pair'

    stats = {s['team_id']: s for s in calculate_standings(tournament_id)}
    ranked = list(teams)
    random.shuffle(ranked)  # random tie-break before the stable sort
    ranked.sort(key=lambda t: (stats.get(t, {}).get('wins', 0),
                               stats.get(t, {}).get('point_diff', 0)), reverse=True)

    bye = None
    if len(ranked) % 2:
        fewest = min(byes.get(t, 0) for t in ranked)
        bye = next(t for t in reversed(ranked) if byes.get(t, 0) == fewest)
        ranked.remove(bye)

    pairs = _pair_without_rematches(ranked, played)
    if pairs is None:  # everyone has played everyone: allow rematches
        pairs = [(ranked[i], ranked[i + 1]) for i in range(0, len(ranked), 2)]

    next_round = max(m.round_number for m in matches) + 1
    _create_swiss_matches(tournament_id, next_round, pairs, bye)
    db.session.flush()
    set_next_current_match(tournament_id)
    if commit:
        db.session.commit()
    return True, f'Swiss round {next_round} created'


# ==================== Standings & dispatch ====================

def tournament_roster(tournament_id):
    """Ids of the teams the tournament's bracket was generated for (from its
    'bracket.generate' audit entry), plus every team in one of its group
    matches. Teams that no longer exist are left out."""
    from app.models import AuditLog, Team
    ids = set()
    entry = (AuditLog.query.filter_by(tournament_id=tournament_id, action='bracket.generate')
             .filter(AuditLog.id > history_floor(tournament_id))
             .order_by(AuditLog.id.desc()).first())
    details = entry.details_dict() if entry else None
    if isinstance(details, dict) and isinstance(details.get('team_ids'), list):
        ids.update(t for t in details['team_ids'] if isinstance(t, int))
    for t1, t2 in db.session.query(Match.team1_id, Match.team2_id).filter(
            Match.tournament_id == tournament_id, Match.match_type == 'group'):
        ids.update(t for t in (t1, t2) if t)
    if not ids:
        return set()
    return {t for (t,) in db.session.query(Team.id).filter(Team.id.in_(ids))}


def standing_key(entry):
    """What standings are ranked by: wins, then +/-, then points for."""
    return (entry['wins'], entry['point_diff'], entry['points_for'])


def calculate_standings(tournament_id):
    """Standings from completed group-stage matches (playoff results excluded).

    Every team in the group stage is listed, also before it has played.
    Teams level on wins, +/- and points for share a rank ('rank'; 'tied' is
    True) and are listed by name; 'position' is the 1-based list position
    (what playoff seeding uses). Withdrawn teams ('withdrawn': True) are
    listed last."""
    from app.models import Team
    if not Match.query.filter_by(tournament_id=tournament_id, match_type='group').first():
        return []
    matches = Match.query.filter_by(
        tournament_id=tournament_id, is_completed=True, match_type='group'
    ).all()
    withdrawn = withdrawn_team_ids(tournament_id)

    team_stats = {}

    def entry(team_id, team):
        if team_id not in team_stats:
            team_stats[team_id] = {'wins': 0, 'losses': 0, 'points_for': 0, 'points_against': 0,
                                   'matches_played': 0, 'team': team}
        return team_stats[team_id]

    for match in matches:
        sides = ((match.team1_id, match.team1, match.team1_score, match.team2_score),
                 (match.team2_id, match.team2, match.team2_score, match.team1_score))
        for team_id, team, scored, conceded in sides:
            if not team_id:
                continue
            s = entry(team_id, team)
            s['points_for'] += scored or 0
            s['points_against'] += (conceded or 0) if (match.team1_id and match.team2_id) else 0
            s['matches_played'] += 1
            if match.winner_id == team_id:
                s['wins'] += 1
            elif match.winner_id:
                s['losses'] += 1

    missing = tournament_roster(tournament_id) - set(team_stats)
    if missing:
        for team in Team.query.filter(Team.id.in_(missing)).all():
            entry(team.id, team)

    standings = []
    for team_id, stats in team_stats.items():
        stats['team_id'] = team_id
        stats['point_diff'] = stats['points_for'] - stats['points_against']
        stats['withdrawn'] = team_id in withdrawn
        standings.append(stats)
    standings.sort(key=lambda x: ((x['team'].name if x['team'] else '').lower(), x['team_id']))
    standings.sort(key=lambda x: (not x['withdrawn'],) + standing_key(x), reverse=True)
    previous = None
    for i, e in enumerate(standings):
        e['position'] = i + 1
        e['tied'] = False
        key = (e['withdrawn'],) + standing_key(e)
        if previous is not None and key == previous[0]:
            e['rank'] = previous[1]['rank']
            e['tied'] = previous[1]['tied'] = True
        else:
            e['rank'] = i + 1
        previous = (key, e)
    return standings


GENERATORS = {
    'single_elimination': create_single_elimination_bracket,
    'double_elimination': create_double_elimination_bracket,
    'round_robin': create_round_robin,
    'round_robin_playoffs': create_round_robin_playoffs,
    'swiss': lambda tid, ids: create_swiss_round(tid, ids, round_num=1),
}


def generate_bracket(tournament_id, format_type, team_ids):
    """Create the matches for a tournament in the given format. A tournament
    that was still waiting to start is now in progress (saved with the
    matches)."""
    from app.models import Tournament
    tournament = db.session.get(Tournament, tournament_id)
    if tournament is not None:
        if tournament.status in (None, 'registration', 'ready'):
            tournament.status = 'in_progress'
        if tournament.current_phase in (None, 'registration'):
            tournament.current_phase = ('group' if format_type in ('round_robin', 'round_robin_playoffs',
                                                                   'swiss') else 'bracket')
    GENERATORS.get(format_type, create_single_elimination_bracket)(tournament_id, team_ids)


# ==================== Display labels ====================

def round_title(tournament, round_num, rounds):
    """Human title for a round, shared by every template.

    `tournament` may be a Tournament or a format string; `rounds` is every
    round number present in the tournament.
    """
    fmt = getattr(tournament, 'format', tournament) or 'single_elimination'
    rounds = sorted(set(rounds))
    if fmt == 'double_elimination':
        if round_num == GRAND_FINAL_RESET_ROUND:
            return 'Grand Final Reset'
        if round_num == GRAND_FINAL_ROUND:
            return 'Grand Final'
        if round_num > LOSERS_ROUND_BASE:
            return f'Losers Round {round_num - LOSERS_ROUND_BASE}'
        winners = [r for r in rounds if r < LOSERS_ROUND_BASE]
        if winners and round_num == max(winners) and len(winners) > 1:
            return 'Winners Final'
        return f'Winners Round {round_num}'
    if fmt == 'round_robin_playoffs':
        if round_num == PLAYOFF_ROUND:
            return 'Semifinals'
        if round_num > PLAYOFF_ROUND:
            return 'Final'
        return f'Group Round {round_num}'
    if fmt == 'round_robin':
        return f'Round {round_num}'
    if fmt == 'swiss':
        return f'Swiss Round {round_num}'
    if rounds and round_num == rounds[-1]:
        return 'Final'
    if len(rounds) > 2 and round_num == rounds[-2]:
        return 'Semifinals'
    return f'Round {round_num}'
