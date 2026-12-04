"""
QA round 3, group K1: the server (brackets, api, sockets, scoring).

- F2.0: a tournament created after the newest one was deleted (SQLite reuses
  ids) does not inherit the deleted one's withdrawals, forfeits and undos.
- F2.1: correcting a result of a finished Swiss tournament keeps it finished
  (champion recomputed); a reset says the tournament was reopened.
- F2.3: a forfeit is recorded 0-0 (the partial score stays in the audit log),
  so it never costs the team that wins it in the +/- tiebreak.
- F0.2: Refresh TV sends a screen stuck on the pairing page back to its
  tournament's live page.
- F1.1: a tap resent after a server restart is not counted again.
- f0.2: undo of a result whose winner already plays the live next match asks
  first, then clears that match's score (instead of refusing).
- f2.0: an admin correction keeps the match's completion time, so the iPad's
  Undo Last Result still finds the operator's last result.
- f2.2: the admin editor can't record a result for a group match left out at
  playoff seeding.
"""
import pytest

from app import db, socketio, scoring
from app.blueprints import socket_events
from app.blueprints.admin import _forfeited_match_ids
from app.brackets import (
    _was_forfeited, calculate_standings, complete_match_with_winner, find_last_result,
    generate_bracket, withdrawn_team_ids,
)
from app.models import AuditLog, DisplayState, Match, Team, Tournament, TVSession


@pytest.fixture(autouse=True)
def _fresh_memory():
    socket_events._winner_prompts.clear()
    scoring.forget_taps()
    yield
    socket_events._winner_prompts.clear()
    scoring.forget_taps()


def make(fmt='single_elimination', n=4, names=None, name=None):
    t = Tournament(name=name or f'K1 {fmt}', format=fmt)
    db.session.add(t)
    db.session.commit()
    ids = []
    for i in range(n):
        team = Team(name=(names[i] if names else f'T{i + 1}'), player1='a', player2='b',
                    tournament_id=t.id)
        db.session.add(team)
        db.session.commit()
        ids.append(team.id)
    generate_bracket(t.id, fmt, ids)
    db.session.commit()
    return t.id, ids


def current(tid):
    return Match.query.filter_by(tournament_id=tid, is_current=True).first()


def play_current(tid, t1=3, t2=1):
    m = current(tid)
    m.team1_score, m.team2_score = t1, t2
    complete_match_with_winner(m, m.team1_id if t1 >= t2 else m.team2_id)
    db.session.commit()
    return m


def flashes(client):
    with client.session_transaction() as sess:
        return [m for _, m in sess.get('_flashes', [])]


# ------------------------------------------------------------ F2.0 reused ids

class TestDeletedTournamentHistory:
    def _rehearsal(self, app, client):
        """Rehearsal with a withdrawn team (and its forfeits), then deleted."""
        with app.app_context():
            tid, ids = make('round_robin', 4, name='Rehearsal')
            gone = ids[1]
        client.post(f'/admin/tournament/{tid}/team/{gone}/withdraw')
        with app.app_context():
            assert withdrawn_team_ids(tid) == {gone}
            assert _forfeited_match_ids(tid)
        r = client.post(f'/admin/tournaments/{tid}/delete', data={'confirm_name': 'Rehearsal'})
        assert r.status_code == 302
        with app.app_context():
            assert db.session.get(Tournament, tid) is None
        return tid, gone

    def test_new_tournament_gets_a_new_id_and_a_clean_slate(self, app, authenticated_client):
        old_tid, old_gone = self._rehearsal(app, authenticated_client)
        with app.app_context():
            tid, ids = make('round_robin', 4, names=['Red', 'Green', 'Blue', 'Gold'],
                            name='Real Event')
            assert tid != old_tid
            assert withdrawn_team_ids(tid) == set()
            assert _forfeited_match_ids(tid) == set()
            m = current(tid)
            mid, winner = m.id, m.team1_id
        r = authenticated_client.post(f'/api/match/{mid}/complete', json={'winner_id': winner})
        assert r.status_code == 200, r.get_json()

    def test_a_tournament_that_already_reused_an_id_ignores_the_old_history(self, app,
                                                                              authenticated_client):
        """Databases where a deleted tournament's id was already handed out
        again (before this fix) still read only the new tournament's rows."""
        old_tid, old_gone = self._rehearsal(app, authenticated_client)
        with app.app_context():
            t = Tournament(id=old_tid, name='Real Event', format='round_robin')
            db.session.add(t)
            db.session.commit()
            ids = []
            for i, name in enumerate(['Red', 'Green', 'Blue', 'Gold']):
                team = Team(name=name, player1='a', player2='b', tournament_id=t.id)
                db.session.add(team)
                db.session.commit()
                ids.append(team.id)
            generate_bracket(t.id, 'round_robin', ids)
            db.session.commit()
            assert old_gone in ids  # SQLite handed out the old team ids again
            assert withdrawn_team_ids(old_tid) == set()
            assert _forfeited_match_ids(old_tid) == set()
            m = Match.query.filter_by(tournament_id=old_tid).first()
            m.team1_score, m.team2_score = 1, 0
            complete_match_with_winner(m, m.team1_id)
            db.session.commit()
            assert not _was_forfeited(m)
        # Withdrawing a team of the new tournament works (not "already withdrawn")
        authenticated_client.post(f'/admin/tournament/{old_tid}/team/{old_gone}/withdraw')
        assert any('withdrawn.' in f for f in flashes(authenticated_client))

    def test_ids_are_not_skipped_without_a_deletion(self, app):
        with app.app_context():
            a, _ = make('round_robin', 2)
            b, _ = make('round_robin', 2)
            assert b == a + 1


# ------------------------------------------------------------ F2.1 Swiss correction

class TestFinishedSwissCorrection:
    def _finished_swiss(self, app, client):
        with app.app_context():
            tid, _ = make('swiss', 4, names=['Ant', 'Bee', 'Cat', 'Dog'])
            while current(tid):
                play_current(tid)
        r = client.post(f'/admin/tournaments/{tid}/swiss/next-round')
        assert r.status_code == 302
        with app.app_context():
            while current(tid):
                play_current(tid)
        client.post(f'/admin/tournaments/{tid}/finish')
        with app.app_context():
            assert db.session.get(Tournament, tid).status == 'completed'
            assert DisplayState.for_tournament(tid).mode == 'winner'
            last_round = max(m.round_number for m in Match.query.filter_by(tournament_id=tid))
            m = Match.query.filter(Match.tournament_id == tid, Match.round_number == last_round,
                                   Match.team2_id.isnot(None)).first()
            return tid, m.id, m.loser_id

    def test_correction_keeps_it_finished(self, app, authenticated_client):
        from app.tournament_state import outcome
        tid, mid, other = self._finished_swiss(app, authenticated_client)
        flashes(authenticated_client)  # clear
        tv = socketio.test_client(app)
        tv.get_received()
        r = authenticated_client.post(f'/admin/match/{mid}/edit',
                                      data={'action': 'mark_complete', 'winner_id': str(other),
                                            'team1_score': '0', 'team2_score': '0'})
        assert r.status_code == 302
        with app.app_context():
            t = db.session.get(Tournament, tid)
            assert t.status == 'completed' and t.current_phase == 'completed'
            assert db.session.get(Match, mid).winner_id == other
            state = DisplayState.for_tournament(tid)
            assert state.mode == 'winner'
            assert outcome(t)['finished'] is True
            assert current(tid) is None
            entry = AuditLog.query.filter_by(tournament_id=tid, action='tournament.finish') \
                .order_by(AuditLog.id.desc()).first()
            assert 'still finished after correcting' in entry.summary
        assert any('The tournament stays finished' in f for f in flashes(authenticated_client))
        names = [e['name'] for e in tv.get_received()]
        assert 'display_update' in names and 'match_complete' not in names

    def test_reset_says_it_was_reopened(self, app, authenticated_client):
        tid, mid, _ = self._finished_swiss(app, authenticated_client)
        flashes(authenticated_client)
        authenticated_client.post(f'/admin/match/{mid}/edit', data={'action': 'reset'})
        with app.app_context():
            assert db.session.get(Tournament, tid).status == 'in_progress'
        assert any('press Finish tournament again' in f for f in flashes(authenticated_client))


# ------------------------------------------------------------ F2.3 forfeit score

class TestForfeitScore:
    def test_forfeit_of_a_live_match_is_0_0(self, app, authenticated_client):
        with app.app_context():
            tid, ids = make('round_robin', 5, names=['Alpha', 'Bravo', 'Charlie', 'Delta', 'Echo'])
            m = current(tid)
            mid, leaver, stayer = m.id, m.team1_id, m.team2_id
            # The team that leads 1-0 withdraws
            m.team1_score, m.team2_score = 1, 0
            db.session.commit()
        authenticated_client.post(f'/admin/tournament/{tid}/team/{leaver}/withdraw')
        with app.app_context():
            m = db.session.get(Match, mid)
            assert m.is_completed and m.winner_id == stayer
            assert (m.team1_score, m.team2_score) == (0, 0)
            entry = AuditLog.query.filter_by(action='match.forfeit', match_id=mid).one()
            details = entry.details_dict()
            assert (details['team1_score'], details['team2_score']) == (1, 0)
            rows = {r['team_id']: r for r in calculate_standings(tid)}
            # Every team that beat the withdrawn team by forfeit has +/- 0
            winners = [r for r in rows.values() if r['wins'] == 1]
            assert winners and all(r['point_diff'] == 0 for r in winners)
            assert len({r['rank'] for r in winners}) == 1


# ------------------------------------------------------------ F0.2 Refresh TV

class TestRefreshTvLeavesThePairingPage:
    def test_refresh_sends_an_assigned_tv_back_to_live(self, app, authenticated_client):
        with app.app_context():
            tid, _ = make()
            tv = TVSession(code='ABC123', tournament_id=tid)
            db.session.add(tv)
            db.session.commit()
        screen = socketio.test_client(app)
        screen.emit('join_tv', {'code': 'ABC123'})
        screen.get_received()
        ipad = socketio.test_client(app, flask_test_client=authenticated_client)
        ipad.emit('refresh_tv', {'tv_code': 'ABC123'})
        events = screen.get_received()
        redirect = [e['args'][0] for e in events if e['name'] == 'redirect_to_live']
        assert redirect == [{'code': 'ABC123', 'tournament_id': tid,
                             'url': f'/display/live/{tid}'}]
        assert 'refresh_display' in [e['name'] for e in events]

    def test_unassigned_tv_only_reloads(self, app, authenticated_client):
        with app.app_context():
            db.session.add(TVSession(code='XYZ789'))
            db.session.commit()
        screen = socketio.test_client(app)
        screen.emit('join_tv', {'code': 'XYZ789'})
        screen.get_received()
        ipad = socketio.test_client(app, flask_test_client=authenticated_client)
        ipad.emit('refresh_tv', {'tv_code': 'XYZ789'})
        names = [e['name'] for e in screen.get_received()]
        assert 'refresh_display' in names and 'redirect_to_live' not in names


# ------------------------------------------------------------ F1.1 taps after a restart

class TestTapAfterRestart:
    def test_socket_resend_after_restart_is_a_duplicate(self, app, authenticated_client):
        with app.app_context():
            tid, _ = make()
            mid = current(tid).id
        sock = socketio.test_client(app, flask_test_client=authenticated_client)
        first = sock.emit('update_score', {'match_id': mid, 'team1_delta': 1, 'tap_id': 'r-1'},
                          callback=True)
        assert first['team1_score'] == 1
        scoring.forget_taps()  # the server restarted: memory is empty
        again = sock.emit('update_score', {'match_id': mid, 'team1_delta': 1, 'tap_id': 'r-1'},
                          callback=True)
        assert _no_ids(again) == {'ok': True, 'duplicate': True, 'match_id': mid,
                         'team1_score': 1, 'team2_score': 0}
        other = sock.emit('update_score', {'match_id': mid, 'team1_delta': 1, 'tap_id': 'r-2'},
                          callback=True)
        assert other['team1_score'] == 2 and 'duplicate' not in other
        with app.app_context():
            assert db.session.get(Match, mid).team1_score == 2

    def test_rest_resend_after_restart_and_odd_tap_ids(self, app, authenticated_client):
        with app.app_context():
            tid, _ = make()
            m = current(tid)
            mid, team = m.id, m.team2_id
        odd = 'a%_"\\ü'
        for _ in range(2):
            r = authenticated_client.post(f'/api/match/{mid}/score',
                                          json={'team_id': team, 'delta': 1, 'tap_id': odd})
            assert r.status_code == 200
            scoring.forget_taps()
        # a tap id that only resembles it is a new tap
        r = authenticated_client.post(f'/api/match/{mid}/score',
                                      json={'team_id': team, 'delta': 1, 'tap_id': 'a'})
        assert r.status_code == 200
        with app.app_context():
            assert db.session.get(Match, mid).team2_score == 2

    def test_refused_tap_is_judged_again(self, app, authenticated_client):
        with app.app_context():
            tid, _ = make()
            m = current(tid)
            mid = m.id
            m.is_current = False
            db.session.commit()
        sock = socketio.test_client(app, flask_test_client=authenticated_client)
        no = sock.emit('update_score', {'match_id': mid, 'team1_delta': 1, 'tap_id': 'z'},
                       callback=True)
        assert no['ok'] is False
        with app.app_context():
            m = db.session.get(Match, mid)
            m.is_current = True
            db.session.commit()
        scoring.forget_taps()
        yes = sock.emit('update_score', {'match_id': mid, 'team1_delta': 1, 'tap_id': 'z'},
                        callback=True)
        assert yes['ok'] is True and yes['team1_score'] == 1 and 'duplicate' not in yes

    @pytest.mark.parametrize('restart', [False, True])
    def test_reused_match_id_is_a_new_match_for_taps(self, app, authenticated_client, restart):
        """A robot reusing tap id "1" in every match: after the newest
        tournament is deleted, SQLite hands its match ids out again. A tap on
        the new match is a new tap (in memory and after a restart)."""
        with app.app_context():
            tid, _ = make(name='Robot A')
            mid = current(tid).id
        r = authenticated_client.post(f'/api/match/{mid}/score',
                                      json={'team1_delta': 1, 'tap_id': '1'})
        assert r.status_code == 200 and r.get_json()['team1_score'] == 1
        authenticated_client.post(f'/admin/tournaments/{tid}/delete',
                                  data={'confirm_name': 'Robot A'})
        if restart:
            scoring.forget_taps()
        with app.app_context():
            tid2, _ = make(name='Robot B')
            assert tid2 != tid
            mid2 = current(tid2).id
        assert mid2 == mid  # the match id was handed out again
        r = authenticated_client.post(f'/api/match/{mid2}/score',
                                      json={'team1_delta': 1, 'tap_id': '1'})
        assert r.status_code == 200
        assert r.get_json()['team1_score'] == 1 and 'duplicate' not in r.get_json()
        with app.app_context():
            assert db.session.get(Match, mid2).team1_score == 1


# ------------------------------------------------------------ f0.2 undo while the next match is live

class TestUndoIntoLiveNextMatch:
    def _final_live(self, app):
        with app.app_context():
            tid, _ = make('single_elimination', 4)
            play_current(tid)
            semi2 = play_current(tid)
            final = current(tid)
            final.team1_score, final.team2_score = 1, 1
            db.session.commit()
            return tid, semi2.id, final.id

    def test_asks_then_clears_the_live_match(self, app, authenticated_client):
        tid, semi2_id, final_id = self._final_live(app)
        last = authenticated_client.get(f'/api/tournament/{tid}/last-result').get_json()
        assert last['match']['id'] == semi2_id and last['can_undo'] is True
        assert 'its score (1–1) is cleared' in last['warning']
        r = authenticated_client.post(f'/api/tournament/{tid}/undo-last', json={'match_id': semi2_id})
        assert r.status_code == 409 and r.get_json()['code'] == 'next_match_started'
        assert 'is cleared' in r.get_json()['error']
        r = authenticated_client.post(f'/api/tournament/{tid}/undo-last',
                                      json={'match_id': semi2_id, 'force': True})
        assert r.status_code == 200, r.get_json()
        assert 'its score was cleared' in r.get_json()['message']
        with app.app_context():
            semi2, final = db.session.get(Match, semi2_id), db.session.get(Match, final_id)
            assert not semi2.is_completed and semi2.is_current
            assert (final.team1_score, final.team2_score) == (0, 0) and not final.is_current
            assert semi2.winner_id is None and None in (final.team1_id, final.team2_id)
            entry = AuditLog.query.filter_by(action='match.undo', match_id=semi2_id).one()
            stopped = entry.details_dict()['stopped_live_match']
            assert (stopped['team1_score'], stopped['team2_score']) == (1, 1)
            assert stopped['score_cleared'] is True

    def test_a_scored_match_that_is_not_live_still_refuses(self, app, authenticated_client):
        tid, semi2_id, final_id = self._final_live(app)
        with app.app_context():
            final = db.session.get(Match, final_id)
            final.is_current = False
            db.session.commit()
        last = authenticated_client.get(f'/api/tournament/{tid}/last-result').get_json()
        assert last['can_undo'] is False and 'set its score back to 0–0 first' in last['reason']


# ------------------------------------------------------------ f2.0 last result after a correction

class TestCorrectionKeepsLastResult:
    def test_ipad_undo_still_targets_the_latest_result(self, app, authenticated_client):
        with app.app_context():
            tid, _ = make('round_robin', 4)
            first = play_current(tid)
            play_current(tid)
            latest = play_current(tid)
            first_id, latest_id, other = first.id, latest.id, first.team2_id
        r = authenticated_client.post(f'/admin/match/{first_id}/edit',
                                      data={'action': 'mark_complete', 'winner_id': str(other),
                                            'team1_score': '0', 'team2_score': '2'})
        assert r.status_code == 302
        with app.app_context():
            assert db.session.get(Match, first_id).winner_id == other
            assert find_last_result(tid).id == latest_id
        last = authenticated_client.get(f'/api/tournament/{tid}/last-result').get_json()
        assert last['match']['id'] == latest_id


# ------------------------------------------------------------ f2.2 left-out group match

class TestLeftOutMatchInEditor:
    def test_editor_refuses_a_result(self, app, authenticated_client):
        with app.app_context():
            tid, _ = make('round_robin_playoffs', 5)
            for _ in range(3):
                play_current(tid)
        authenticated_client.post(f'/admin/tournaments/{tid}/advance-to-playoffs',
                                  data={'force': '1', 'confirm_tie': '1'})
        with app.app_context():
            assert db.session.get(Tournament, tid).current_phase == 'playoffs'
            left = Match.query.filter(Match.tournament_id == tid, Match.match_type == 'group',
                                      Match.is_completed.is_(False),
                                      Match.team1_id.isnot(None)).first()
            left_id, winner = left.id, left.team1_id
        flashes(authenticated_client)
        authenticated_client.post(f'/admin/match/{left_id}/edit',
                                  data={'action': 'mark_complete', 'winner_id': str(winner),
                                        'team1_score': '1', 'team2_score': '0'})
        with app.app_context():
            assert not db.session.get(Match, left_id).is_completed
        assert any('left out when the playoffs were seeded' in f
                   for f in flashes(authenticated_client))


def _no_ids(answer):
    """A score answer without the team ids it also carries."""
    return {k: v for k, v in answer.items() if k not in ('team1_id', 'team2_id')}
