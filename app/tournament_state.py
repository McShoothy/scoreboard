"""
Where a tournament stands, for the screens: finished or not, the champion,
standings for group formats, and what it is waiting for between phases.

Everything is worked out from the matches, because Tournament.status is not
always kept up to date. A stored status of 'completed' is also accepted as a
"finished" signal, but only while no match is left to play.

Read-only: nothing here changes the database.
"""
from app import db
from app.brackets import calculate_standings, round_title, PLAYOFF_ROUND
from app.models import Match, Team, Tournament

GROUP_FORMATS = ('round_robin', 'round_robin_playoffs', 'swiss')
ELIMINATION_FORMATS = ('single_elimination', 'double_elimination')


def players_text(team):
    """'Ann & Bob', 'Ann', or '' (never a lone '&')."""
    if not team:
        return ''
    names = [(p or '').strip() for p in (team.player1, team.player2)]
    return ' & '.join(n for n in names if n)


def team_ref(team):
    if not team:
        return None
    return {'id': team.id, 'name': team.name, 'players': players_text(team)}


def _format(tournament):
    return tournament.format or 'single_elimination'


def deciding_match(tournament, matches):
    """The match whose winner is the champion, played or not (None for
    plain round robin and Swiss, which have no final)."""
    fmt = _format(tournament)
    if fmt in ('round_robin', 'swiss'):
        return None
    if fmt == 'double_elimination':
        reset = next((m for m in matches if m.match_type == 'finals_reset'), None)
        final = next((m for m in matches if m.match_type == 'finals'), None)
        # The reset only decides it when it is (or was) really played: both
        # teams in it. A reset that wasn't needed holds just the champion.
        if reset and reset.team1_id and reset.team2_id:
            return reset
        return final
    if fmt == 'round_robin_playoffs':
        playoff = [m for m in matches if m.round_number > PLAYOFF_ROUND]
        return max(playoff, key=lambda m: (m.round_number, m.match_number)) if playoff else None
    # Single elimination: the match nothing comes after
    last = [m for m in matches if m.match_type in ('bracket', 'finals') and not m.next_match_id]
    return max(last, key=lambda m: (m.round_number, m.match_number)) if last else None


def is_bye(match):
    """A match completed without being played: one team (or none) in it."""
    return bool(match.is_completed and not (match.team1_id and match.team2_id))


def display_standings(tournament, matches=None):
    """Group-stage standings for a screen, including teams that have not
    played yet (at the bottom)."""
    if matches is None:
        matches = Match.query.filter_by(tournament_id=tournament.id).all()
    rows = []
    seen = set()
    for s in calculate_standings(tournament.id):
        team = s.get('team') or db.session.get(Team, s['team_id'])
        seen.add(s['team_id'])
        rows.append({
            'rank': s.get('rank', len(rows) + 1),
            'team': team_ref(team),
            'played': s.get('matches_played', 0),
            'wins': s.get('wins', 0),
            'losses': s.get('losses', 0),
            'points_for': s.get('points_for', 0),
            'points_against': s.get('points_against', 0),
            'point_diff': s.get('point_diff', 0),
            # Shares its rank with another team (C16: a tie for first is
            # shown as such, never as one champion)
            'tied': bool(s.get('tied')),
            'withdrawn': bool(s.get('withdrawn')),
        })
    unplayed = []
    for m in matches:
        if m.match_type != 'group':
            continue
        for team in (m.team1, m.team2):
            if team and team.id not in seen:
                seen.add(team.id)
                unplayed.append(team)
    for team in sorted(unplayed, key=lambda t: t.name.lower()):
        rows.append({'rank': len(rows) + 1, 'team': team_ref(team), 'played': 0, 'wins': 0,
                     'losses': 0, 'points_for': 0, 'points_against': 0, 'point_diff': 0,
                     'tied': False, 'withdrawn': False})
    return rows


def forfeit_match_ids(tournament_id):
    """Matches won by forfeit (a team withdrew), from the audit log: the
    result was not played, so screens label it. A forfeit that was later
    reopened or replayed with another winner no longer counts."""
    from app.models import AuditLog
    entries = AuditLog.query.filter_by(tournament_id=tournament_id, action='match.forfeit') \
        .order_by(AuditLog.id).all()
    ids = {}
    for e in entries:
        details = e.details_dict()
        if e.match_id and isinstance(details, dict):
            ids[e.match_id] = details.get('winner_id')
    if not ids:
        return set()
    matches = Match.query.filter(Match.id.in_(ids)).all()
    return {m.id for m in matches if m.is_completed and m.winner_id == ids[m.id]}


def _top_is_tied(standings):
    if len(standings) < 2 or not standings[0]['played']:
        return False
    a, b = standings[0], standings[1]
    if a['rank'] == b['rank'] or a.get('tied'):
        return True
    key = ('wins', 'point_diff', 'points_for')
    return all(a[k] == b[k] for k in key)


def _other_team(match, team_id):
    if not match:
        return None
    other = match.team2 if match.team1_id == team_id else match.team1
    return other if other and other.id != team_id else None


def outcome(tournament):
    """The tournament's outcome for screens and the iPad (see /display/outcome)."""
    matches = Match.query.filter_by(tournament_id=tournament.id).all()
    fmt = _format(tournament)
    standings = display_standings(tournament, matches) if fmt in GROUP_FORMATS else []

    open_matches = [m for m in matches if not m.is_completed]
    playable = [m for m in open_matches if m.team1_id and m.team2_id]
    current = next((m for m in matches if m.is_current and not m.is_completed), None)
    decider = deciding_match(tournament, matches)

    finished = False
    champion = runner_up = None
    tied = []
    if fmt == 'round_robin':
        finished = bool(matches) and not open_matches
    elif fmt == 'swiss':
        # Swiss has no fixed number of rounds: it ends when an admin says so
        finished = bool(matches) and not playable and (
            tournament.status == 'completed' or tournament.current_phase == 'completed')
    else:
        finished = bool(decider and decider.is_completed and decider.winner_id)
    if not finished and matches and not playable and tournament.status == 'completed':
        finished = True

    if finished:
        if fmt in ('round_robin', 'swiss'):
            if _top_is_tied(standings):
                top = standings[0]
                tied = [r['team'] for r in standings
                        if not r.get('withdrawn') and r['wins'] == top['wins']
                        and r['point_diff'] == top['point_diff']
                        and r['points_for'] == top['points_for']] or [standings[0]['team'], standings[1]['team']]
                # Every row sharing first place says so (C16)
                tied_ids = {t['id'] for t in tied if t}
                for r in standings:
                    if r['team'] and r['team']['id'] in tied_ids:
                        r['tied'] = True
            elif standings and standings[0]['played']:
                champion = standings[0]['team']
                runner_up = standings[1]['team'] if len(standings) > 1 else None
        elif decider and decider.winner_id:
            champion = team_ref(decider.winner)
            runner_up = team_ref(_other_team(decider, decider.winner_id))

    waiting_for = None
    rounds = sorted({m.round_number for m in matches})
    if not finished:
        if not matches:
            waiting_for = 'start'
        elif not playable and not current:
            if fmt == 'swiss':
                waiting_for = 'next_swiss_round'
            elif fmt == 'round_robin_playoffs':
                group = [m for m in matches if m.match_type == 'group']
                seeded = any((m.team1_id or m.team2_id) for m in matches if m.round_number >= PLAYOFF_ROUND)
                if group and all(m.is_completed for m in group) and not seeded:
                    waiting_for = 'playoff_seeding'

    last_round = max((m.round_number for m in matches if m.is_completed and m.match_type == 'group'),
                     default=None)
    if finished and champion:
        message = f'Tournament complete – Champion: {champion["name"]}'
        display_message = 'Tournament complete'
    elif finished and tied:
        names = ' and '.join(t['name'] for t in tied)
        # The app can't add a decider match to these formats: say what works
        message = (f'Tournament complete – {names} are tied for 1st. To decide it, play a tiebreak '
                   'as a friendly match, then announce the champion on the TVs with Message'
                   + (' (or pair another round: Admin > tournament > Next Swiss Round)'
                      if fmt == 'swiss' else '') + '.')
        display_message = 'Final standings – tied for 1st'
    elif finished:
        message = 'Tournament complete'
        display_message = 'Tournament complete'
    elif waiting_for == 'start':
        message = 'Not started yet – start the tournament from its Registrations page in Admin'
        display_message = 'Tournament starts soon'
    elif waiting_for == 'next_swiss_round':
        message = (f'Round {last_round} finished – an admin must pair the next Swiss round, or end '
                   'the tournament after this round (Admin > tournament > Next Swiss Round or '
                   'Finish tournament)')
        display_message = f'Round {last_round} complete – next round coming up'
    elif waiting_for == 'playoff_seeding':
        message = ('Group stage finished – an admin must start the playoffs '
                   '(Admin > tournament > Advance Top 4 to Playoffs)')
        display_message = 'Group stage complete – playoffs next'
    elif current:
        message = f'{round_title(tournament, current.round_number, rounds)} in progress'
        display_message = None
    elif playable:
        message = 'Next match ready – select it on the iPad'
        display_message = 'Next match coming up'
    else:
        message = 'No match is ready to play – check the bracket in Admin'
        display_message = 'Waiting for the next match'

    return {
        'tournament_id': tournament.id,
        'name': tournament.name,
        'format': fmt,
        'status': tournament.status,
        'finished': finished,
        'champion': champion,
        'runner_up': runner_up,
        'tied': tied,
        'standings': standings,
        # What the standings table is, when it is not the final ranking
        # (with playoffs the group table's #1 is not the champion)
        'standings_label': 'Group stage' if fmt == 'round_robin_playoffs' and standings else None,
        'waiting_for': waiting_for,
        'message': message,
        'display_message': display_message,
        'deciding_match_id': decider.id if decider else None,
    }


def outcome_for(tournament_id):
    tournament = db.session.get(Tournament, tournament_id)
    return outcome(tournament) if tournament else None


def bracket_view(tournament, matches):
    """What the TV bracket page needs to style rounds honestly.

    final_round:       the round to style as the Final (None for round robin
                       and Swiss: their last round is not a final)
    champion_match_id: the match whose winner is the champion, once decided
    unneeded_reset_id: a double-elimination reset that was never played
    """
    fmt = _format(tournament)
    decider = deciding_match(tournament, matches)
    final_round = decider.round_number if decider else None
    champion_match_id = decider.id if decider and decider.is_completed and decider.winner_id else None
    unneeded_reset_id = None
    if fmt == 'double_elimination':
        reset = next((m for m in matches if m.match_type == 'finals_reset'), None)
        if reset and reset.is_completed and not reset.team2_id:
            unneeded_reset_id = reset.id
    return {'final_round': final_round, 'champion_match_id': champion_match_id,
            'unneeded_reset_id': unneeded_reset_id}
