import itertools
"""
Play whole tournaments, in every format and for every team count from 2 to 33,
picking random winners, and check the invariants an event depends on:

- there is always exactly one current match until the tournament is over
  (never a deadlock where nothing is playable)
- no match is ever played by a team against itself or with an empty slot
- elimination formats crown exactly one champion, every other team is
  eliminated after the right number of losses, and the match count is right
- round robin plays every pair exactly once, one game per team per round
- Swiss never repeats a pairing while a fresh one is possible
"""
import random
from collections import Counter
from itertools import combinations

import pytest

from app import create_app, db
from app.brackets import (
    calculate_standings, complete_match_with_winner, create_double_elimination_bracket,
    create_next_swiss_round, create_round_robin, create_round_robin_playoffs,
    create_single_elimination_bracket, create_swiss_round, seed_playoffs, undo_match_result,
)
from app.models import Match, Team, Tournament

TEAM_COUNTS = list(range(2, 34))


@pytest.fixture
def ctx():
    from tests.conftest import TestConfig
    app = create_app(TestConfig)
    with app.app_context():
        db.create_all()
        yield app
        db.session.remove()
        db.drop_all()


def make_teams(n, fmt):
    t = Tournament(name=f'{fmt}-{n}', format=fmt)
    db.session.add(t)
    db.session.commit()
    teams = [Team(name=f'T{i}', player1='a', player2='b', tournament_id=t.id) for i in range(n)]
    db.session.add_all(teams)
    db.session.commit()
    return t.id, [x.id for x in teams]


def current_matches(tid):
    return Match.query.filter_by(tournament_id=tid, is_current=True).all()


def play_out(tid, rng, max_steps=2000, scores=True):
    """Complete the current match with a random winner until none remain.
    Returns the list of (match, winner, loser) actually played."""
    played = []
    for _ in range(max_steps):
        cur = current_matches(tid)
        assert len(cur) <= 1, f'{len(cur)} current matches'
        if not cur:
            break
        m = cur[0]
        assert m.team1_id and m.team2_id, 'current match is missing a team'
        assert m.team1_id != m.team2_id, 'team scheduled against itself'
        assert not m.is_completed
        winner = rng.choice([m.team1_id, m.team2_id])
        loser = m.team2_id if winner == m.team1_id else m.team1_id
        if scores:
            m.team1_score, m.team2_score = (3, 1) if winner == m.team1_id else (1, 3)
        complete_match_with_winner(m, winner)
        db.session.commit()
        played.append((m, winner, loser))
    else:
        pytest.fail('tournament never finished')
    # Nothing playable may be left behind
    stuck = Match.query.filter(Match.tournament_id == tid, Match.is_completed == False,  # noqa: E712
                               Match.team1_id.isnot(None), Match.team2_id.isnot(None)).all()
    assert not stuck, f'{len(stuck)} playable matches were never made current'
    return played


@pytest.mark.parametrize('n', TEAM_COUNTS)
def test_single_elimination_full_run(ctx, n):
    rng = random.Random(n)
    tid, ids = make_teams(n, 'single_elimination')
    create_single_elimination_bracket(tid, ids)
    played = play_out(tid, rng)

    assert len(played) == n - 1, 'single elimination is exactly n-1 real games'
    losses = Counter(l for _, _, l in played)
    assert all(c == 1 for c in losses.values())
    assert len(losses) == n - 1
    champion = set(ids) - set(losses)
    assert len(champion) == 1
    final = Match.query.filter_by(tournament_id=tid).order_by(Match.round_number.desc()).first()
    assert final.winner_id == champion.pop()
    assert Match.query.filter_by(tournament_id=tid, is_completed=False).count() == 0


@pytest.mark.parametrize('n', TEAM_COUNTS)
def test_double_elimination_full_run(ctx, n):
    for seed in range(3):  # different winners exercise the reset/no-reset paths
        rng = random.Random(n * 100 + seed)
        tid, ids = make_teams(n, 'double_elimination')
        create_double_elimination_bracket(tid, ids)
        played = play_out(tid, rng)

        losses = Counter(l for _, _, l in played)
        undefeated = [t for t in ids if losses[t] == 0]
        eliminated = [t for t in ids if losses[t] == 2]
        assert all(losses[t] <= 2 for t in ids), 'a team lost three times'
        assert len(eliminated) == n - 1, f'expected {n-1} teams out on two losses'

        gf = Match.query.filter_by(tournament_id=tid, match_type='finals').one()
        reset = Match.query.filter_by(tournament_id=tid, match_type='finals_reset').one()
        assert gf.is_completed and reset.is_completed
        champion = reset.winner_id
        assert champion and losses[champion] <= 1
        if reset.team2_id:   # reset was played
            assert len(played) == 2 * n - 1
            assert losses[champion] == 1
        else:                # winners-bracket champion won the grand final
            assert len(played) == 2 * n - 2
            assert gf.winner_id == champion and undefeated == [champion]
        assert Match.query.filter_by(tournament_id=tid, is_completed=False).count() == 0
        # every played match had two distinct teams and a winner from them
        for m, w, l in played:
            assert {w, l} == {m.team1_id, m.team2_id}


@pytest.mark.parametrize('n', TEAM_COUNTS)
def test_round_robin_full_run(ctx, n):
    rng = random.Random(n)
    tid, ids = make_teams(n, 'round_robin')
    create_round_robin(tid, ids)
    matches = Match.query.filter_by(tournament_id=tid).all()

    pairs = Counter(frozenset((m.team1_id, m.team2_id)) for m in matches)
    assert set(pairs) == {frozenset(p) for p in combinations(ids, 2)}
    assert all(c == 1 for c in pairs.values())
    by_round = {}
    for m in matches:
        by_round.setdefault(m.round_number, []).extend([m.team1_id, m.team2_id])
    for r, teams in by_round.items():
        assert len(teams) == len(set(teams)), f'a team plays twice in round {r}'
    assert len(by_round) == (n - 1 if n % 2 == 0 else n)

    played = play_out(tid, rng)
    assert len(played) == n * (n - 1) // 2
    standings = calculate_standings(tid)
    assert len(standings) == n
    assert sum(s['wins'] for s in standings) == len(played)


@pytest.mark.parametrize('n', [4, 5, 6, 7, 8, 12, 16])
def test_round_robin_playoffs_full_run(ctx, n):
    rng = random.Random(n)
    tid, ids = make_teams(n, 'round_robin_playoffs')
    create_round_robin_playoffs(tid, ids)
    group_games = play_out(tid, rng)
    assert len(group_games) == n * (n - 1) // 2

    ok, err = seed_playoffs(tid)
    assert ok, err
    db.session.commit()
    top4 = [s['team_id'] for s in calculate_standings(tid)[:4]]
    playoff_games = play_out(tid, rng)
    assert len(playoff_games) == 3
    final = Match.query.filter_by(tournament_id=tid, match_type='finals').one()
    assert final.is_completed and final.winner_id in top4
    # Playoff games must not change group standings
    assert [s['team_id'] for s in calculate_standings(tid)[:4]] == top4


def test_playoffs_refused_with_too_few_teams(ctx):
    tid, ids = make_teams(3, 'round_robin_playoffs')
    create_round_robin_playoffs(tid, ids)
    play_out(tid, random.Random(1))
    ok, err = seed_playoffs(tid)
    assert not ok and 'at least 4' in err


def test_playoffs_cannot_be_reseeded_after_starting(ctx):
    tid, ids = make_teams(4, 'round_robin_playoffs')
    create_round_robin_playoffs(tid, ids)
    rng = random.Random(2)
    play_out(tid, rng)
    assert seed_playoffs(tid)[0]
    db.session.commit()
    m = current_matches(tid)[0]
    complete_match_with_winner(m, m.team1_id)
    db.session.commit()
    ok, err = seed_playoffs(tid)
    assert not ok


def _has_perfect_matching(nodes, allowed):
    """Can `nodes` be split into pairs using only `allowed` pairings?"""
    if not nodes:
        return True
    a, rest = nodes[0], nodes[1:]
    return any(frozenset((a, b)) in allowed and
               _has_perfect_matching([x for x in rest if x != b], allowed) for b in rest)


@pytest.mark.parametrize('seed', range(5))
@pytest.mark.parametrize('n', [2, 3, 4, 5, 7, 8, 9, 16, 17])
def test_swiss_many_rounds(ctx, n, seed):
    random.seed(seed)  # first-round shuffle
    rng = random.Random(n * 100 + seed)
    tid, ids = make_teams(n, 'swiss')
    create_swiss_round(tid, ids)
    rounds = min(n - 1 if n % 2 == 0 else n, 6)
    played = set()
    byes = Counter()
    for r in range(1, rounds + 1):
        fresh_round_possible = True
        if r > 1:
            if n % 2 == 0 and n <= 10:
                remaining = {frozenset(p) for p in itertools.combinations(ids, 2)} - played
                # Earlier results can leave no rematch-free round at all, e.g. with
                # 8 teams after 5 rounds the unplayed pairings may form a 3-cycle
                # and a 5-cycle. Rematches are only wrong when avoidable.
                fresh_round_possible = _has_perfect_matching(list(ids), remaining)
            ok, msg = create_next_swiss_round(tid)
            assert ok, msg
        rnd = Match.query.filter_by(tournament_id=tid, round_number=r).all()
        teams_this_round = [t for m in rnd for t in (m.team1_id, m.team2_id) if t]
        assert sorted(teams_this_round) == sorted(ids), f'round {r}: not every team scheduled once'
        pairs = [frozenset((m.team1_id, m.team2_id)) for m in rnd if m.team2_id]
        if fresh_round_possible and n % 2 == 0:
            assert not any(p in played for p in pairs), f'round {r}: avoidable rematch'
        played |= set(pairs)
        for m in rnd:
            if not m.team2_id:
                byes[m.team1_id] += 1
        play_out(tid, rng)
    assert len(played) >= len(ids) // 2 * rounds - rounds, 'too many rematches'
    assert all(c == 1 for c in byes.values()), 'a team got a second bye too early'


def test_swiss_next_round_refused_while_matches_open(ctx):
    tid, ids = make_teams(6, 'swiss')
    create_swiss_round(tid, ids)
    ok, msg = create_next_swiss_round(tid)
    assert not ok and 'Finish' in msg


def test_swiss_exhausted_pairings_allow_rematch(ctx):
    tid, ids = make_teams(4, 'swiss')
    create_swiss_round(tid, ids)
    rng = random.Random(0)
    play_out(tid, rng)
    for _ in range(4):  # 3 rounds use up all pairings, then rematches
        ok, msg = create_next_swiss_round(tid)
        assert ok, msg
        play_out(tid, rng)


# ---------------------------------------------------------------- undo / reset

def test_undo_pulls_winner_back(ctx):
    tid, ids = make_teams(4, 'single_elimination')
    create_single_elimination_bracket(tid, ids)
    m = current_matches(tid)[0]
    winner = m.team1_id
    complete_match_with_winner(m, winner)
    db.session.commit()
    nxt = db.session.get(Match, m.next_match_id)
    assert winner in (nxt.team1_id, nxt.team2_id)
    ok, err = undo_match_result(m)
    assert ok, err
    db.session.commit()
    assert winner not in (nxt.team1_id, nxt.team2_id)
    assert not m.is_completed and m.winner_id is None


def test_undo_refused_when_next_match_played(ctx):
    tid, ids = make_teams(4, 'single_elimination')
    create_single_elimination_bracket(tid, ids)
    rng = random.Random(3)
    first = current_matches(tid)[0]
    play_out(tid, rng)  # whole bracket played
    db.session.refresh(first)
    ok, err = undo_match_result(first)
    assert not ok and 'reset it first' in err


def test_undo_double_elim_removes_loser_from_losers_bracket(ctx):
    tid, ids = make_teams(8, 'double_elimination')
    create_double_elimination_bracket(tid, ids)
    m = current_matches(tid)[0]
    loser = m.team2_id
    complete_match_with_winner(m, m.team1_id)
    db.session.commit()
    lb = db.session.get(Match, m.loser_next_match_id)
    assert loser in (lb.team1_id, lb.team2_id)
    ok, _ = undo_match_result(m)
    db.session.commit()
    assert ok and loser not in (lb.team1_id, lb.team2_id)


def test_grand_final_undo_clears_reset(ctx):
    tid, ids = make_teams(2, 'double_elimination')
    create_double_elimination_bracket(tid, ids)
    wb = current_matches(tid)[0]
    complete_match_with_winner(wb, wb.team1_id)
    db.session.commit()
    gf = current_matches(tid)[0]
    assert gf.match_type == 'finals'
    complete_match_with_winner(gf, gf.team2_id)  # losers-bracket champ wins -> reset
    db.session.commit()
    reset = Match.query.filter_by(tournament_id=tid, match_type='finals_reset').one()
    assert reset.team1_id and reset.team2_id and not reset.is_completed
    ok, err = undo_match_result(gf)
    db.session.commit()
    assert ok, err
    assert reset.team1_id is None and reset.team2_id is None


def test_concurrent_completion_only_advances_once(ctx):
    """Simulate a second request finishing the match between our read and write."""
    from app.brackets import MatchAlreadyCompleted
    tid, ids = make_teams(4, 'single_elimination')
    create_single_elimination_bracket(tid, ids)
    m = current_matches(tid)[0]
    # The "other request" wins the race directly in the database
    db.session.execute(db.update(Match).where(Match.id == m.id).values(is_completed=True))
    with pytest.raises(MatchAlreadyCompleted):
        complete_match_with_winner(m, m.team1_id)
    nxt = db.session.get(Match, db.session.get(Match, m.id).next_match_id)
    assert nxt.team1_id is None and nxt.team2_id is None
