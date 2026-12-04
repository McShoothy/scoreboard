"""
Undo last result: brackets.undo_match_result is safe in every format and
position, find_last_result ignores byes, and the iPad endpoints
(/api/tournament/<id>/last-result and /undo-last) only undo the result the
operator confirmed, exactly once, and put the reopened match on the screens.
"""
import json
import pathlib
import re
import shutil
import subprocess

import pytest

from app import db, socketio
from app.brackets import (
    PLAYOFF_ROUND, ResultAlreadyUndone, complete_match_with_winner, create_next_swiss_round,
    find_last_result, generate_bracket, seed_playoffs, undo_blocker, undo_match_result,
)
from app.models import AuditLog, DisplayState, Match, Team, Tournament

ROOT = pathlib.Path(__file__).resolve().parent.parent
HARNESS = ROOT / 'tests' / 'js' / 'page_harness.js'
NODE = shutil.which('node')
needs_node = pytest.mark.skipif(not NODE, reason='node not installed')
PAGE_CONFIG_RE = re.compile(r'<script id="page-config" type="application/json">(.*?)</script>', re.S)


# ---------------------------------------------------------------- helpers

def make(fmt, n, name=None):
    t = Tournament(name=name or f'{fmt} {n}', format=fmt, status='in_progress')
    db.session.add(t)
    db.session.commit()
    teams = [Team(name=f'Team {i}', player1='a', player2='b', tournament_id=t.id) for i in range(n)]
    db.session.add_all(teams)
    db.session.commit()
    generate_bracket(t.id, fmt, [x.id for x in teams])
    return t.id


def current(tid):
    cur = Match.query.filter_by(tournament_id=tid, is_current=True).all()
    assert len(cur) <= 1
    return cur[0] if cur else None


def win(m, slot=1, scores=None):
    """Complete match m; `slot` (1/2) wins, scores default 3-1 for the winner."""
    winner = m.team1_id if slot == 1 else m.team2_id
    m.team1_score, m.team2_score = scores or ((3, 1) if slot == 1 else (1, 3))
    complete_match_with_winner(m, winner)
    db.session.commit()
    return m


def play_current(tid, slot=1):
    return win(current(tid), slot)


def teams_of(m):
    return {t for t in (m.team1_id, m.team2_id) if t}


def undo_ok(m, **kw):
    ok, reason = undo_match_result(m, **kw)
    assert ok, reason
    db.session.commit()


def undo_refused(m, fragment):
    reason = undo_blocker(m)
    assert reason and fragment in reason, reason
    ok, again = undo_match_result(m)
    assert not ok and again == reason
    db.session.rollback()
    return reason


# ---------------------------------------------------------------- engine: single elimination

class TestSingleElimination:
    def test_first_round_undo_pulls_winner_and_keeps_scores(self, app):
        tid = make('single_elimination', 4)
        m = play_current(tid)
        winner = m.winner_id
        nxt = db.session.get(Match, m.next_match_id)
        assert winner in teams_of(nxt) and m.completed_at is not None
        assert find_last_result(tid).id == m.id
        undo_ok(m, keep_scores=True)
        assert not m.is_completed and m.winner_id is None and m.completed_at is None
        assert (m.team1_score, m.team2_score) == (3, 1)
        assert winner not in teams_of(nxt)

    def test_default_undo_clears_scores(self, app):
        tid = make('single_elimination', 4)
        m = play_current(tid)
        undo_ok(m)
        assert (m.team1_score, m.team2_score) == (0, 0)

    def test_refused_once_the_next_match_was_played(self, app):
        tid = make('single_elimination', 4)
        first = play_current(tid)
        play_current(tid)
        final = play_current(tid)
        assert final.next_match_id is None
        undo_refused(first, 'reset it first')
        # The final itself (the last result) can be undone
        assert find_last_result(tid).id == final.id
        assert undo_blocker(final) is None

    def test_refused_once_the_next_match_has_a_score(self, app):
        tid = make('single_elimination', 4)
        play_current(tid)
        second = play_current(tid)
        final = current(tid)
        final.team1_score = 1
        db.session.commit()
        reason = undo_refused(second, 'already started')
        assert '1–0' in reason

    def test_undoing_the_final_reopens_a_completed_tournament(self, app):
        tid = make('single_elimination', 2)
        final = play_current(tid)
        t = db.session.get(Tournament, tid)
        t.status = 'completed'
        db.session.commit()
        undo_ok(final, keep_scores=True)
        assert t.status == 'in_progress'

    def test_swapped_next_match_is_unswapped(self, app):
        tid = make('single_elimination', 4)
        a = play_current(tid)
        b = play_current(tid)
        final = current(tid)
        final.team1_id, final.team2_id = final.team2_id, final.team1_id  # iPad "switch sides"
        db.session.commit()
        undo_ok(a)
        # b's winner is back in its own slot, a's slot is empty again
        slot_b = b.next_slot
        assert (final.team1_id if slot_b == 1 else final.team2_id) == b.winner_id
        assert (final.team2_id if slot_b == 1 else final.team1_id) is None


# ---------------------------------------------------------------- engine: double elimination

class TestDoubleElimination:
    def test_winners_bracket_undo_pulls_winner_and_loser(self, app):
        tid = make('double_elimination', 4)
        m = play_current(tid)
        winner, loser = m.winner_id, m.loser_id
        wb_next = db.session.get(Match, m.next_match_id)
        lb = db.session.get(Match, m.loser_next_match_id)
        assert winner in teams_of(wb_next) and loser in teams_of(lb)
        undo_ok(m)
        assert winner not in teams_of(wb_next) and loser not in teams_of(lb)

    def test_losers_bracket_undo(self, app):
        tid = make('double_elimination', 4)
        while current(tid).match_type != 'losers_bracket':
            play_current(tid)
        lb = play_current(tid)
        assert lb.match_type == 'losers_bracket'
        nxt = db.session.get(Match, lb.next_match_id)
        assert lb.winner_id in teams_of(nxt)
        assert find_last_result(tid).id == lb.id
        winner = lb.winner_id
        undo_ok(lb, keep_scores=True)
        assert lb.winner_id is None and not lb.is_completed
        assert winner not in teams_of(nxt)

    def _to_grand_final(self, tid):
        while current(tid).match_type != 'finals':
            play_current(tid)
        return current(tid)

    def test_grand_final_won_by_winners_champion(self, app):
        tid = make('double_elimination', 4)
        gf = self._to_grand_final(tid)
        win(gf, 1)
        reset = Match.query.filter_by(tournament_id=tid, match_type='finals_reset').one()
        assert reset.is_completed and reset.team2_id is None  # skipped
        assert find_last_result(tid).id == gf.id  # the skipped reset is not a result
        undo_ok(gf, keep_scores=True)
        assert (reset.team1_id, reset.team2_id, reset.winner_id, reset.is_completed) == (None, None, None, False)
        assert not gf.is_completed

    def test_grand_final_won_by_losers_champion_then_reset(self, app):
        tid = make('double_elimination', 4)
        gf = self._to_grand_final(tid)
        win(gf, 2)
        reset = current(tid)
        assert reset.match_type == 'finals_reset'
        # GF undo while the reset is unplayed: the reset is emptied
        assert undo_blocker(gf) is None
        win(reset, 1)
        assert find_last_result(tid).id == reset.id
        undo_refused(gf, 'reset has already been played')
        undo_ok(reset, keep_scores=True)
        assert not reset.is_completed and reset.team1_id and reset.team2_id
        # The reset now has a score: the GF can't be undone until it's cleared
        undo_refused(gf, 'reset has already started')
        reset.team1_score = reset.team2_score = 0
        db.session.commit()
        undo_ok(gf)
        assert reset.team1_id is None and reset.team2_id is None

    def test_bye_created_by_the_result_is_reopened(self, app):
        """3 teams: the losers-bracket match fed by the winners-round-1 bye only
        ever gets one team, so it is completed automatically as a bye when the
        real match finishes. Undoing that match reopens the bye too."""
        tid = make('double_elimination', 3)
        assert find_last_result(tid) is None  # first-round bye isn't a result
        m = play_current(tid)
        assert m.round_number == 1
        lb1 = db.session.get(Match, m.loser_next_match_id)
        assert lb1.is_completed and lb1.winner_id == m.loser_id  # auto bye
        lb2 = db.session.get(Match, lb1.next_match_id)
        assert m.loser_id in teams_of(lb2)
        assert find_last_result(tid).id == m.id  # the bye isn't a result either
        loser = m.loser_id
        undo_ok(m)
        assert not lb1.is_completed and lb1.winner_id is None and not teams_of(lb1)
        assert loser not in teams_of(lb2)
        # Replaying it works the same way again
        win(m, 2)
        db.session.refresh(lb1)
        assert lb1.is_completed and lb1.winner_id == m.loser_id


# ---------------------------------------------------------------- engine: group formats

class TestGroupFormats:
    def test_round_robin_undo(self, app):
        tid = make('round_robin', 4)
        a = play_current(tid)
        b = play_current(tid)
        assert find_last_result(tid).id == b.id
        undo_ok(b, keep_scores=True)
        assert find_last_result(tid).id == a.id
        undo_ok(a)

    def test_round_robin_playoffs_before_and_after_seeding(self, app):
        tid = make('round_robin_playoffs', 4)
        while current(tid) and current(tid).match_type == 'group':
            last = play_current(tid)
        assert undo_blocker(last) is None  # before seeding
        ok, err = seed_playoffs(tid)
        assert ok, err
        db.session.get(Tournament, tid).current_phase = 'playoffs'
        db.session.commit()
        undo_refused(last, 'playoffs have already been seeded')
        semi = play_current(tid)
        assert semi.round_number == PLAYOFF_ROUND
        assert find_last_result(tid).id == semi.id
        undo_ok(semi, keep_scores=True)  # playoff results can still be undone
        final = Match.query.filter_by(tournament_id=tid, round_number=PLAYOFF_ROUND + 1).one()
        assert semi.winner_id is None and not teams_of(final)

    def test_seeded_semis_block_group_undo_even_without_phase(self, app):
        tid = make('round_robin_playoffs', 4)
        while current(tid) and current(tid).match_type == 'group':
            last = play_current(tid)
        seed_playoffs(tid)
        db.session.commit()
        undo_refused(last, 'playoffs have already been seeded')

    def test_swiss_before_and_after_next_round(self, app):
        tid = make('swiss', 5)  # odd: round 1 has a bye
        bye = Match.query.filter_by(tournament_id=tid, team2_id=None).one()
        assert bye.is_completed
        assert find_last_result(tid) is None  # the bye isn't a result
        while current(tid):
            last = play_current(tid)
        assert find_last_result(tid).id == last.id
        assert undo_blocker(last) is None
        ok, msg = create_next_swiss_round(tid)
        assert ok, msg
        assert find_last_result(tid).id == last.id
        undo_refused(last, 'Swiss round 2 has already been paired')


class TestLastResultOrdering:
    def test_latest_completion_wins_over_higher_id(self, app):
        tid = make('round_robin', 4)
        a = play_current(tid)
        b = play_current(tid)
        # An admin re-records match a after b: it is now the last result
        undo_ok(a)
        win(a, 2)
        assert find_last_result(tid).id == a.id
        assert b.id != a.id

    def test_results_without_timestamp_come_last(self, app):
        tid = make('round_robin', 4)
        a = play_current(tid)
        b = play_current(tid)
        b.completed_at = None  # a result from before the column existed
        db.session.commit()
        assert find_last_result(tid).id == a.id


# ---------------------------------------------------------------- claim

def test_concurrent_undo_claim_only_once(app):
    """Another request reopens the match between our checks and our write."""
    tid = make('single_elimination', 4)
    m = play_current(tid)
    db.session.execute(db.update(Match).where(Match.id == m.id).values(is_completed=False)
                       .execution_options(synchronize_session=False))
    assert m.is_completed  # this request still sees it completed
    with pytest.raises(ResultAlreadyUndone):
        undo_match_result(m, keep_scores=True, claim=True)


# ---------------------------------------------------------------- API

def _setup_api(app, fmt='single_elimination', n=4, plays=1):
    with app.app_context():
        tid = make(fmt, n)
        played = [play_current(tid).id for _ in range(plays)]
    return tid, played


class TestLastResultApi:
    def test_requires_login(self, app, client):
        tid, _ = _setup_api(app)
        assert client.get(f'/api/tournament/{tid}/last-result').status_code == 401
        assert client.post(f'/api/tournament/{tid}/undo-last', json={'match_id': 1}).status_code == 401

    def test_nothing_to_undo(self, app, authenticated_client):
        tid, _ = _setup_api(app, plays=0)
        data = authenticated_client.get(f'/api/tournament/{tid}/last-result').get_json()
        assert data['match'] is None and data['can_undo'] is False

    def test_summary(self, app, authenticated_client):
        tid, (mid,) = _setup_api(app)
        data = authenticated_client.get(f'/api/tournament/{tid}/last-result').get_json()
        assert data['can_undo'] is True and data['reason'] is None
        m = data['match']
        assert m['id'] == mid and m['winner']['id'] == m['team1']['id']
        assert (m['winner_score'], m['loser_score'], m['team1_score'], m['team2_score']) == (3, 1, 3, 1)
        assert m['round_label'] == 'Round 1' and m['loser']['id'] == m['team2']['id']

    def test_refused_reason(self, app, authenticated_client):
        tid, played = _setup_api(app, 'swiss', 4, plays=2)
        with app.app_context():
            assert create_next_swiss_round(tid)[0]
        data = authenticated_client.get(f'/api/tournament/{tid}/last-result').get_json()
        assert data['can_undo'] is False and 'Swiss round 2' in data['reason']
        r = authenticated_client.post(f'/api/tournament/{tid}/undo-last', json={'match_id': played[-1]})
        assert r.status_code == 400 and 'Swiss round 2' in r.get_json()['error']
        with app.app_context():
            assert db.session.get(Match, played[-1]).is_completed

    def test_undo_success(self, app, authenticated_client):
        tid, (mid,) = _setup_api(app)
        with app.app_context():
            m = db.session.get(Match, mid)
            winner = m.winner_id
            nxt_id = current(tid).id
            state = DisplayState.for_tournament(tid)
            state.mode, state.winner_team_id = 'winner', winner
            state.start_timer(150)
            db.session.commit()
        tv = socketio.test_client(app)
        other_ipad = socketio.test_client(app, flask_test_client=authenticated_client)
        tv.get_received()
        # The next match's clock runs: refused unless forced (C14)
        r = authenticated_client.post(f'/api/tournament/{tid}/undo-last', json={'match_id': mid})
        assert r.status_code == 409 and r.get_json()['code'] == 'next_match_started'
        r = authenticated_client.post(f'/api/tournament/{tid}/undo-last',
                                      json={'match_id': mid, 'force': True})
        assert r.status_code == 200, r.get_json()
        with app.app_context():
            m = db.session.get(Match, mid)
            assert not m.is_completed and m.winner_id is None
            assert (m.team1_score, m.team2_score) == (3, 1)
            cur = Match.query.filter_by(tournament_id=tid, is_current=True).all()
            assert [c.id for c in cur] == [mid]
            assert nxt_id != mid
            state = DisplayState.for_tournament(tid)
            assert (state.mode, state.match_id, state.winner_team_id) == ('scoreboard', mid, None)
            assert state.timer_started_at is None and state.timer_duration is None
            row = AuditLog.query.filter_by(action='match.undo').one()
            assert (row.actor, row.source, row.tournament_id, row.match_id) == ('testadmin', 'ipad', tid, mid)
            assert 'beat' in row.summary and '3–1' in row.summary
            details = json.loads(row.details)
            assert details['before']['winner_id'] == winner and details['after']['winner_id'] is None
        names = {}
        for e in tv.get_received():
            names.setdefault(e['name'], []).append(e['args'][0])
        changed = names['current_match_changed'][-1]
        assert (changed['match_id'], changed['tournament_id']) == (mid, tid)
        assert names['bracket_update'][-1] == {'tournament_id': tid}
        assert names['score_update'][-1]['match_id'] == mid
        disp = names['display_update'][-1]
        assert disp['mode'] == 'scoreboard' and disp['current_match']['id'] == mid
        assert any(e['name'] == 'current_match_changed' for e in other_ipad.get_received())

    def test_winner_display_of_another_team_is_kept(self, app, authenticated_client):
        tid, (mid,) = _setup_api(app)
        with app.app_context():
            other = Team.query.filter_by(tournament_id=tid).filter(
                Team.id != db.session.get(Match, mid).winner_id).first().id
            DisplayState.for_tournament(tid).winner_team_id = other
            db.session.commit()
        authenticated_client.post(f'/api/tournament/{tid}/undo-last', json={'match_id': mid})
        with app.app_context():
            assert DisplayState.for_tournament(tid).winner_team_id == other

    def test_stale_match_id_is_409(self, app, authenticated_client):
        tid, (first,) = _setup_api(app)
        seen = authenticated_client.get(f'/api/tournament/{tid}/last-result').get_json()['match']['id']
        assert seen == first
        with app.app_context():
            play_current(tid)  # another result arrives (robot API, other iPad)
        r = authenticated_client.post(f'/api/tournament/{tid}/undo-last', json={'match_id': seen})
        assert r.status_code == 409 and 'last result changed' in r.get_json()['error']
        with app.app_context():
            assert db.session.get(Match, first).is_completed

    def test_double_undo_second_gets_409(self, app, authenticated_client):
        tid, (a, b) = _setup_api(app, 'round_robin', 4, plays=2)
        ipad2 = app.test_client()
        with ipad2.session_transaction() as s:
            s['admin_id'], s['admin_username'] = 1, 'testadmin'
        r1 = authenticated_client.post(f'/api/tournament/{tid}/undo-last', json={'match_id': b})
        r2 = ipad2.post(f'/api/tournament/{tid}/undo-last', json={'match_id': b})
        assert r1.status_code == 200 and r2.status_code == 409
        with app.app_context():
            assert not db.session.get(Match, b).is_completed
            assert db.session.get(Match, a).is_completed  # the earlier result stays
            assert AuditLog.query.filter_by(action='match.undo').count() == 1

    def test_bad_match_id(self, app, authenticated_client):
        tid, _ = _setup_api(app)
        for body in ({}, {'match_id': 'x'}, {'match_id': True}, []):
            r = authenticated_client.post(f'/api/tournament/{tid}/undo-last', json=body)
            assert r.status_code == 400
        assert authenticated_client.post('/api/tournament/999999/undo-last',
                                         json={'match_id': 1}).status_code == 404

    def test_undo_final_reopens_tournament(self, app, authenticated_client):
        tid, played = _setup_api(app, 'single_elimination', 2)
        with app.app_context():
            db.session.get(Tournament, tid).status = 'completed'
            db.session.commit()
        r = authenticated_client.post(f'/api/tournament/{tid}/undo-last', json={'match_id': played[0]})
        assert r.status_code == 200
        with app.app_context():
            assert db.session.get(Tournament, tid).status == 'in_progress'
            assert current(tid).id == played[0]

    def test_admin_may_correct_a_paired_swiss_result(self, app, authenticated_client):
        # The iPad undo stays refused once the next Swiss round is paired, but
        # an admin can still correct the result (the pairings stay)
        tid, played = _setup_api(app, 'swiss', 4, plays=2)
        with app.app_context():
            assert create_next_swiss_round(tid)[0]
            m = db.session.get(Match, played[0])
            form = {'team1_id': str(m.team1_id), 'team2_id': str(m.team2_id), 'action': 'reset'}
        r = authenticated_client.get(f'/api/tournament/{tid}/last-result')
        assert 'Ask an admin' in (r.get_json()['reason'] or '')
        r = authenticated_client.post(f'/admin/match/{played[0]}/edit', data=form, follow_redirects=True)
        assert 'reset to 0' in r.get_data(as_text=True)
        with app.app_context():
            assert not db.session.get(Match, played[0]).is_completed


# ---------------------------------------------------------------- iPad page

def _page_config(client, url):
    html = client.get(url).get_data(as_text=True)
    return json.loads(PAGE_CONFIG_RE.search(html).group(1)), html


def run_ipad(tmp_path, config, steps, responses, run_timeouts=False):
    scenario = tmp_path / f'scenario_{len(list(tmp_path.iterdir()))}.json'
    scenario.write_text(json.dumps({'pageConfig': config, 'responses': responses, 'steps': steps,
                                    'runTimeouts': run_timeouts}))
    result = subprocess.run([NODE, str(HARNESS), str(ROOT / 'app' / 'static' / 'js' / 'ipad.js'),
                             str(scenario)], capture_output=True, text=True, timeout=60)
    assert result.returncode == 0, result.stderr
    return json.loads(result.stdout)


BASE_RESPONSES = {'/api/display/state': {'mode': 'waiting', 'theme': 'dark-orange'},
                  '/api/tv/sessions': [], '/api/tournament/': {}}


def test_ipad_page_has_the_undo_button_and_dialog(app, authenticated_client):
    tid, _ = _setup_api(app)
    _, html = _page_config(authenticated_client, f'/input/tournament/{tid}/ipad')
    assert 'id="undo-last-btn"' in html and 'onclick="openUndoLast()"' in html
    assert 'bi-arrow-counterclockwise' in html and 'id="undo-overlay"' in html
    assert 'Undo Last Result' in html


@needs_node
class TestIpadUndoFlow:
    def test_confirm_and_undo(self, app, authenticated_client, tmp_path):
        tid, (mid,) = _setup_api(app)
        config, _ = _page_config(authenticated_client, f'/input/tournament/{tid}/ipad')
        last = authenticated_client.get(f'/api/tournament/{tid}/last-result').get_json()
        page = run_ipad(tmp_path, config, [['call', 'openUndoLast', []]],
                        {**BASE_RESPONSES, f'/api/tournament/{tid}/last-result': last})
        el = page['elements']
        assert 'active' in el['undo-overlay']['classes']
        assert el['undo-title']['text'] == 'Undo the last result?'
        winner, loser = last['match']['winner']['name'], last['match']['loser']['name']
        assert el['undo-result']['text'] == f'{winner} beat {loser} 3–1'
        assert el['undo-round']['text'] == '(Round 1)'
        assert el['undo-message']['text'] == 'The match reopens with its scores so you can correct it.'
        assert 'd-none' not in el['undo-confirm-btn']['classes']
        assert el['undo-cancel-btn']['text'] == 'Cancel'
        assert not page['reloaded']

        page = run_ipad(tmp_path, config, [['call', 'openUndoLast', []], ['call', 'confirmUndoLast', []]],
                        {**BASE_RESPONSES, f'/api/tournament/{tid}/last-result': last,
                         f'/api/tournament/{tid}/undo-last': {'success': True}})
        posts = [f for f in page['fetches'] if f['method'] == 'POST']
        assert posts == [{'url': f'/api/tournament/{tid}/undo-last', 'method': 'POST',
                          'body': {'match_id': mid, 'winner_id': last['match']['winner_id'],
                                   'completed_at': last['match']['completed_at']}}]
        assert last['match']['winner_id'] and last['match']['completed_at']
        assert page['reloaded'] and page['alerts'] == [] and page['confirms'] == []
        # The real server accepts exactly that request
        r = authenticated_client.post(posts[0]['url'], json=posts[0]['body'])
        assert r.status_code == 200
        with app.app_context():
            assert not db.session.get(Match, mid).is_completed

    def test_refused_shows_reason_and_close_only(self, app, authenticated_client, tmp_path):
        tid, _ = _setup_api(app, 'swiss', 4, plays=2)
        with app.app_context():
            assert create_next_swiss_round(tid)[0]
        config, _ = _page_config(authenticated_client, f'/input/tournament/{tid}/ipad')
        last = authenticated_client.get(f'/api/tournament/{tid}/last-result').get_json()
        assert last['can_undo'] is False
        page = run_ipad(tmp_path, config, [['call', 'openUndoLast', []], ['call', 'confirmUndoLast', []]],
                        {**BASE_RESPONSES, f'/api/tournament/{tid}/last-result': last})
        el = page['elements']
        assert 'active' in el['undo-overlay']['classes']
        assert el['undo-message']['text'] == last['reason']
        assert 'undo-refused' in el['undo-message']['classes']
        assert 'd-none' in el['undo-confirm-btn']['classes']
        assert el['undo-cancel-btn']['text'] == 'Close'
        assert not [f for f in page['fetches'] if f['method'] == 'POST']
        assert not page['reloaded'] and page['alerts'] == [] and page['confirms'] == []

    def test_nothing_to_undo(self, app, authenticated_client, tmp_path):
        tid, _ = _setup_api(app, plays=0)
        config, _ = _page_config(authenticated_client, f'/input/tournament/{tid}/ipad')
        last = authenticated_client.get(f'/api/tournament/{tid}/last-result').get_json()
        page = run_ipad(tmp_path, config, [['call', 'openUndoLast', []]],
                        {**BASE_RESPONSES, f'/api/tournament/{tid}/last-result': last})
        el = page['elements']
        assert el['undo-title']['text'] == 'Nothing to undo'
        assert 'd-none' in el['undo-confirm-btn']['classes']
        assert el['undo-cancel-btn']['text'] == 'Close'

    def test_server_refusal_after_confirm_is_shown(self, app, authenticated_client, tmp_path):
        tid, (mid,) = _setup_api(app)
        config, _ = _page_config(authenticated_client, f'/input/tournament/{tid}/ipad')
        last = authenticated_client.get(f'/api/tournament/{tid}/last-result').get_json()
        page = run_ipad(tmp_path, config, [['call', 'openUndoLast', []], ['call', 'confirmUndoLast', []]],
                        {**BASE_RESPONSES, f'/api/tournament/{tid}/last-result': last,
                         f'/api/tournament/{tid}/undo-last': {
                             '__status': 409, 'error': 'The last result changed; check it again before undoing'}})
        el = page['elements']
        assert not page['reloaded']
        assert el['undo-message']['text'] == 'The last result changed; check it again before undoing'
        assert 'd-none' in el['undo-confirm-btn']['classes']
        assert 'active' in el['undo-overlay']['classes']

    def test_cancel_closes(self, app, authenticated_client, tmp_path):
        tid, _ = _setup_api(app)
        config, _ = _page_config(authenticated_client, f'/input/tournament/{tid}/ipad')
        last = authenticated_client.get(f'/api/tournament/{tid}/last-result').get_json()
        page = run_ipad(tmp_path, config, [['call', 'openUndoLast', []], ['call', 'closeUndoLast', []]],
                        {**BASE_RESPONSES, f'/api/tournament/{tid}/last-result': last})
        assert 'active' not in page['elements']['undo-overlay']['classes']
        assert not [f for f in page['fetches'] if f['method'] == 'POST']

    def test_other_ipads_reload_on_current_match_changed(self, app, authenticated_client, tmp_path):
        tid, (mid,) = _setup_api(app)
        config, _ = _page_config(authenticated_client, f'/input/tournament/{tid}/ipad')
        assert config['currentMatchId'] != mid
        page = run_ipad(tmp_path, config,
                        [['event', 'current_match_changed', {'match_id': mid, 'tournament_id': tid}]],
                        BASE_RESPONSES, run_timeouts=True)
        assert page['reloaded']
        other = run_ipad(tmp_path, config,
                         [['event', 'current_match_changed', {'match_id': mid, 'tournament_id': tid + 1}]],
                         BASE_RESPONSES, run_timeouts=True)
        assert not other['reloaded']


# ---------------------------------------------------------------- review regressions

class TestUndoRaces:
    """An undo and a result/score on the next match at the same moment must
    not corrupt the bracket: both sides are checked in the database."""

    def test_complete_refused_when_winner_was_pulled_meanwhile(self, app):
        from app.brackets import MatchAlreadyCompleted
        tid = make('single_elimination', 4)
        play_current(tid)
        semi2 = play_current(tid)
        final = current(tid)
        pulled = semi2.winner_id
        assert pulled in teams_of(final)
        # A simultaneous undo pulled the winner out; this request's copy is stale
        column = Match.team1_id if final.team1_id == pulled else Match.team2_id
        db.session.execute(db.update(Match).where(Match.id == final.id).values({column: None})
                           .execution_options(synchronize_session=False))
        with pytest.raises(MatchAlreadyCompleted):
            complete_match_with_winner(final, pulled)
        final = db.session.get(Match, final.id)
        assert not final.is_completed and final.winner_id is None

    def _complete_next_after_plan(self, monkeypatch, next_id, winner_id):
        import app.brackets as brackets
        real = brackets._undo_plan

        def plan_then_race(m):
            result = real(m)
            # Another request completes the next match before our writes
            db.session.execute(db.update(Match).where(Match.id == next_id)
                               .values(is_completed=True, winner_id=winner_id)
                               .execution_options(synchronize_session=False))
            return result
        monkeypatch.setattr(brackets, '_undo_plan', plan_then_race)

    def test_undo_rolls_back_when_next_match_completed_meanwhile(self, app, monkeypatch):
        from app.brackets import BracketChanged
        tid = make('single_elimination', 4)
        play_current(tid)
        semi2 = play_current(tid)
        final = current(tid)
        semi2_id, final_id, winner = semi2.id, final.id, semi2.winner_id
        self._complete_next_after_plan(monkeypatch, final_id, winner)
        with pytest.raises(BracketChanged):
            undo_match_result(semi2, keep_scores=True, claim=True)
        db.session.commit()
        semi2, final = db.session.get(Match, semi2_id), db.session.get(Match, final_id)
        assert semi2.is_completed and semi2.winner_id == winner  # undo fully rolled back
        # (the simulated other request shares this transaction, so it is
        # rolled back too; in reality it was committed by its own request)
        assert winner in teams_of(final)

    def test_api_answers_409_when_bracket_changed(self, app, authenticated_client, monkeypatch):
        tid, (_, semi2_id) = _setup_api(app, plays=2)
        with app.app_context():
            final = current(tid)
            final_id, winner = final.id, db.session.get(Match, semi2_id).winner_id
        self._complete_next_after_plan(monkeypatch, final_id, winner)
        r = authenticated_client.post(f'/api/tournament/{tid}/undo-last', json={'match_id': semi2_id})
        assert r.status_code == 409 and r.get_json()['code'] == 'bracket_changed'
        with app.app_context():
            assert db.session.get(Match, semi2_id).is_completed
            assert AuditLog.query.filter_by(action='match.undo').count() == 0

    def test_undo_and_audit_saved_in_one_commit(self, app, authenticated_client):
        """No DisplayState exists yet: creating it must not commit the undo
        separately from its audit row."""
        from sqlalchemy import event
        tid, (mid,) = _setup_api(app)
        with app.app_context():
            assert DisplayState.query.filter_by(tournament_id=tid).count() == 0
        events = []

        def on_sql(conn, cursor, statement, *args):
            events.append(statement.strip().split('\n')[0].upper().replace('"', ''))

        def on_commit(session):
            events.append('COMMIT')
        engine = db.engine
        event.listen(engine, 'before_cursor_execute', on_sql)
        event.listen(db.session, 'after_commit', on_commit)
        try:
            r = authenticated_client.post(f'/api/tournament/{tid}/undo-last', json={'match_id': mid})
        finally:
            event.remove(engine, 'before_cursor_execute', on_sql)
            event.remove(db.session, 'after_commit', on_commit)
        assert r.status_code == 200
        commits = [i for i, e in enumerate(events) if e == 'COMMIT']
        last_tx = events[commits[-2] + 1 if len(commits) > 1 else 0:commits[-1]]
        earlier = events[:commits[-2]] if len(commits) > 1 else []
        assert any(e.startswith('UPDATE MATCH') for e in last_tx)
        assert any(e.startswith('INSERT INTO AUDIT_LOG') for e in last_tx)
        assert not any(e.startswith('UPDATE MATCH') for e in earlier)


class TestByeGuard:
    def _bye(self, tid):
        return next(m for m in Match.query.filter_by(tournament_id=tid, is_completed=True)
                    if bool(m.team1_id) != bool(m.team2_id))

    @pytest.mark.parametrize('fmt,n', [('single_elimination', 3), ('double_elimination', 5),
                                       ('swiss', 5)])
    def test_bye_cannot_be_reset(self, app, fmt, n):
        tid = make(fmt, n)
        bye = self._bye(tid)
        undo_refused(bye, 'This was a bye')
        assert bye.is_completed and bye.winner_id

    def test_admin_reset_of_bye_refused(self, app, authenticated_client):
        with app.app_context():
            tid = make('single_elimination', 3)
            bye = self._bye(tid)
            bye_id, nxt_id, winner = bye.id, bye.next_match_id, bye.winner_id
        r = authenticated_client.post(f'/admin/match/{bye_id}/edit', data={'action': 'reset'},
                                      follow_redirects=True)
        assert 'This was a bye' in r.get_data(as_text=True)
        with app.app_context():
            assert db.session.get(Match, bye_id).is_completed
            assert winner in teams_of(db.session.get(Match, nxt_id))


class TestConfirmedResult:
    def test_redecided_result_is_409(self, app, authenticated_client):
        """iPad B saw M won by X; iPad A undid M and re-recorded it won by Y.
        B's Undo must not undo Y's result, which B never saw."""
        tid, (mid,) = _setup_api(app)
        seen = authenticated_client.get(f'/api/tournament/{tid}/last-result').get_json()['match']
        ipad_a = app.test_client()
        with ipad_a.session_transaction() as s:
            s['admin_id'], s['admin_username'] = 1, 'testadmin'
        assert ipad_a.post(f'/api/tournament/{tid}/undo-last', json={'match_id': mid}).status_code == 200
        with app.app_context():
            win(db.session.get(Match, mid), 2)
        body = {'match_id': mid, 'winner_id': seen['winner_id'], 'completed_at': seen['completed_at']}
        r = authenticated_client.post(f'/api/tournament/{tid}/undo-last', json=body)
        assert r.status_code == 409 and r.get_json()['code'] == 'last_result_changed'
        with app.app_context():
            m = db.session.get(Match, mid)
            assert m.is_completed and m.winner_id != seen['winner_id']

    def test_same_winner_redecided_is_409_too(self, app, authenticated_client):
        tid, (mid,) = _setup_api(app)
        seen = authenticated_client.get(f'/api/tournament/{tid}/last-result').get_json()['match']
        with app.app_context():
            m = db.session.get(Match, mid)
            undo_ok(m, keep_scores=True)
            win(m, 1)
        body = {'match_id': mid, 'winner_id': seen['winner_id'], 'completed_at': seen['completed_at']}
        assert authenticated_client.post(f'/api/tournament/{tid}/undo-last',
                                         json=body).status_code == 409


class TestUndoTwice:
    def test_undo_two_results_in_a_row(self, app, authenticated_client):
        tid, played = _setup_api(app, 'single_elimination', 4, plays=3)
        final_id, semi2_id = played[2], played[1]
        r = authenticated_client.post(f'/api/tournament/{tid}/undo-last', json={'match_id': final_id})
        assert r.status_code == 200
        last = authenticated_client.get(f'/api/tournament/{tid}/last-result').get_json()
        assert last['match']['id'] == semi2_id and last['can_undo'] is True, last
        r = authenticated_client.post(f'/api/tournament/{tid}/undo-last', json={'match_id': semi2_id})
        assert r.status_code == 200
        with app.app_context():
            final = db.session.get(Match, final_id)
            # The final lost a team; its old (kept) score went with it
            assert (final.team1_score, final.team2_score) == (0, 0)
            assert len(teams_of(final)) == 1
            assert current(tid).id == semi2_id

    def test_scored_again_after_undo_asks_first(self, app, authenticated_client):
        tid, played = _setup_api(app, 'single_elimination', 4, plays=3)
        final_id, semi2_id = played[2], played[1]
        authenticated_client.post(f'/api/tournament/{tid}/undo-last', json={'match_id': final_id})
        # The operator plays the final again: its score is a game in progress.
        # Undoing the semifinal that fed it asks first (QA3 f0.2): the live
        # final goes back to waiting and its score is cleared
        authenticated_client.post(f'/api/match/{final_id}/score', json={'team1_score': 1, 'team2_score': 0})
        last = authenticated_client.get(f'/api/tournament/{tid}/last-result').get_json()
        assert last['match']['id'] == semi2_id and last['can_undo'] is True
        assert 'its score (1–0) is cleared' in last['warning']

    def test_double_elimination_reset_then_grand_final(self, app):
        tid = make('double_elimination', 4)
        while True:
            m = current(tid)
            if m.match_type == 'finals':
                break
            play_current(tid)
        gf = play_current(tid, slot=2)        # losers champion wins: reset is played
        reset = play_current(tid, slot=1)
        assert reset.match_type == 'finals_reset'
        db.session.add(AuditLog(actor='t', source='ipad', action='match.undo', match_id=reset.id,
                                tournament_id=tid, summary='undo'))
        undo_ok(reset, keep_scores=True)
        assert (reset.team1_score, reset.team2_score) == (3, 1)
        assert undo_blocker(gf) is None
        undo_ok(gf, keep_scores=True)
        assert (reset.team1_score, reset.team2_score) == (0, 0) and not reset.team1_id


def test_refusal_names_the_match_like_an_operator_would(app):
    tid = make('single_elimination', 8)
    quarters = [play_current(tid) for _ in range(4)]
    semi = current(tid)
    semi.team1_score = 1
    db.session.commit()
    feeder = next(q for q in quarters if q.next_match_id == semi.id)
    reason = undo_refused(feeder, 'has already started')
    assert reason.startswith(f'{semi.group_name} (')       # e.g. "Semifinal 1 (A vs B)"
    assert ' vs ' in reason and 'match 1 of' not in reason.lower()
    assert 'set its score back to 0–0 first' in reason
