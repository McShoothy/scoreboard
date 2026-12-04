"""
QA round 2, group H1: match integrity on the server.

Taps are idempotent (tap_id, C9) and may name the team instead of the side
(team_id, C10); every page learns the server's code version on connect
(C11); a finished tournament puts its screens on the champion screen and an
undo takes them off it (C12); a reloaded iPad gets the open winner prompt
again (C13); undo refuses (unless forced) while another match is being
played and never undoes a withdrawal's forfeit (C14); admin corrections are
not announced as new results (C15); a tie for first is said plainly when
finishing (C16); a stale iPad can't confirm a winner for a match that is no
longer current; left-out group matches can't be played; the cut-tie warning
names every place it decides.
"""
from datetime import timedelta

import pytest

from app import db, socketio, scoring
from app.blueprints import socket_events
from app.brackets import (
    calculate_standings, complete_match_with_winner, cut_tie_text, generate_bracket,
    playoff_cut_tie, undo_blocker,
)
from app.models import AuditLog, DisplayState, Match, Team, Tournament, utc_now


@pytest.fixture(autouse=True)
def _fresh_memory():
    socket_events._winner_prompts.clear()
    scoring.forget_taps()
    yield
    socket_events._winner_prompts.clear()
    scoring.forget_taps()


def make(fmt='single_elimination', n=4, names=None):
    t = Tournament(name=f'H1 {fmt}', format=fmt)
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
    return t.id, ids


def current(tid):
    return Match.query.filter_by(tournament_id=tid, is_current=True).first()


def play_current(tid, t1=3, t2=1):
    m = current(tid)
    m.team1_score, m.team2_score = t1, t2
    complete_match_with_winner(m, m.team1_id if t1 >= t2 else m.team2_id)
    db.session.commit()
    return m


def ipad(app, client, tid=None, page=None):
    sock = socketio.test_client(app, flask_test_client=client)
    if tid is not None:
        sock.emit('join_tournament', {'tournament_id': tid, **({'page': page} if page else {})})
    return sock


def received(sock, name):
    return [e['args'][0] for e in sock.get_received() if e['name'] == name]


def scores(mid):
    m = db.session.get(Match, mid)
    return (m.team1_score or 0, m.team2_score or 0)


# ------------------------------------------------------------ C9 tap_id

class TestTapIdempotency:
    def test_same_tap_id_is_applied_once(self, app, authenticated_client):
        with app.app_context():
            tid, _ = make()
            mid = current(tid).id
        sock = ipad(app, authenticated_client)
        first = sock.emit('update_score', {'match_id': mid, 'team1_delta': 2, 'tap_id': 'a1'},
                          callback=True)
        assert _no_ids(first) == {'ok': True, 'match_id': mid, 'team1_score': 2, 'team2_score': 0}
        again = sock.emit('update_score', {'match_id': mid, 'team1_delta': 2, 'tap_id': 'a1'},
                          callback=True)
        assert _no_ids(again) == {'ok': True, 'duplicate': True, 'match_id': mid,
                         'team1_score': 2, 'team2_score': 0}
        other = sock.emit('update_score', {'match_id': mid, 'team1_delta': 1, 'tap_id': 'a2'},
                          callback=True)
        assert other['team1_score'] == 3 and 'duplicate' not in other
        with app.app_context():
            assert scores(mid) == (3, 0)
            assert AuditLog.query.filter_by(action='match.score', match_id=mid).count() == 2

    def test_resend_after_a_second_ipad_scored_reports_the_real_score(self, app, authenticated_client):
        with app.app_context():
            tid, _ = make()
            mid = current(tid).id
        a, b = ipad(app, authenticated_client), ipad(app, authenticated_client)
        a.emit('update_score', {'match_id': mid, 'team1_delta': 1, 'tap_id': 'x'}, callback=True)
        b.emit('update_score', {'match_id': mid, 'team2_delta': 1, 'tap_id': 'y'}, callback=True)
        ack = a.emit('update_score', {'match_id': mid, 'team1_delta': 1, 'tap_id': 'x'}, callback=True)
        assert ack['duplicate'] is True and (ack['team1_score'], ack['team2_score']) == (1, 1)

    def test_resend_after_the_match_finished_is_still_a_duplicate(self, app, authenticated_client):
        with app.app_context():
            tid, _ = make()
            mid = current(tid).id
        sock = ipad(app, authenticated_client)
        sock.emit('update_score', {'match_id': mid, 'team1_delta': 1, 'tap_id': 't'}, callback=True)
        with app.app_context():
            m = db.session.get(Match, mid)
            complete_match_with_winner(m, m.team1_id)
            db.session.commit()
        ack = sock.emit('update_score', {'match_id': mid, 'team1_delta': 1, 'tap_id': 't'}, callback=True)
        # It was applied: never an ok:false that would make the iPad take it back
        assert ack['ok'] is True and ack['duplicate'] is True and ack['team1_score'] == 1
        new = sock.emit('update_score', {'match_id': mid, 'team1_delta': 1, 'tap_id': 'u'}, callback=True)
        assert new['ok'] is False and new['code'] == 'completed'

    def test_refused_tap_is_judged_again_on_resend(self, app, authenticated_client):
        with app.app_context():
            tid, _ = make()
            m = current(tid)
            m.is_current = False
            db.session.commit()
            mid = m.id
        sock = ipad(app, authenticated_client)
        ack = sock.emit('update_score', {'match_id': mid, 'team1_delta': 1, 'tap_id': 'r'}, callback=True)
        assert ack['ok'] is False and ack['code'] == 'not_current'
        with app.app_context():
            db.session.get(Match, mid).is_current = True
            db.session.commit()
        ack = sock.emit('update_score', {'match_id': mid, 'team1_delta': 1, 'tap_id': 'r'}, callback=True)
        assert ack['ok'] is True and 'duplicate' not in ack and ack['team1_score'] == 1

    @pytest.mark.parametrize('tap_id', [5, '', 'x' * 65, ['a']])
    def test_malformed_tap_id_is_refused(self, app, authenticated_client, tap_id):
        with app.app_context():
            tid, _ = make()
            mid = current(tid).id
        ack = ipad(app, authenticated_client).emit(
            'update_score', {'match_id': mid, 'team1_delta': 1, 'tap_id': tap_id}, callback=True)
        assert ack['ok'] is False and ack['code'] == 'invalid'
        with app.app_context():
            assert scores(mid) == (0, 0)

    def test_rest_duplicate_is_200(self, app, authenticated_client):
        with app.app_context():
            tid, _ = make()
            mid = current(tid).id
        body = {'team1_delta': 1, 'tap_id': 'rest-1'}
        assert authenticated_client.post(f'/api/match/{mid}/score', json=body).status_code == 200
        r = authenticated_client.post(f'/api/match/{mid}/score', json=body)
        assert r.status_code == 200 and r.get_json()['duplicate'] is True
        with app.app_context():
            assert scores(mid) == (1, 0)

    def test_external_add_point_with_tap_id(self, app, api_token):
        with app.app_context():
            tid, _ = make()
            mid = current(tid).id
        c = app.test_client()
        headers = {'Authorization': f'Bearer {api_token}'}
        for _ in range(2):
            r = c.post(f'/ext/v1/match/{mid}/add-point', json={'team': 2, 'tap_id': 'robot-7'},
                       headers=headers)
            assert r.status_code == 200, r.get_json()
        with app.app_context():
            assert scores(mid) == (0, 1)


# ------------------------------------------------------------ C10 team_id

class TestTapsNameTheTeam:
    def test_tap_follows_the_team_after_switch_sides(self, app, authenticated_client):
        with app.app_context():
            tid, _ = make()
            m = current(tid)
            mid, left_team = m.id, m.team1_id
        sock = ipad(app, authenticated_client)
        assert sock.emit('update_score', {'match_id': mid, 'team_id': left_team, 'delta': 1},
                         callback=True)['team1_score'] == 1
        # Another iPad switches sides: left_team is now team 2
        assert authenticated_client.post(f'/api/match/{mid}/swap-teams').status_code == 200
        ack = sock.emit('update_score', {'match_id': mid, 'team_id': left_team, 'delta': 1},
                        callback=True)
        assert ack['ok'] and (ack['team1_score'], ack['team2_score']) == (0, 2)
        with app.app_context():
            m = db.session.get(Match, mid)
            assert m.team2_id == left_team and m.team2_score == 2 and (m.team1_score or 0) == 0

    def test_switch_between_check_and_update_still_scores_the_right_team(
            self, app, authenticated_client, monkeypatch):
        with app.app_context():
            tid, _ = make()
            m = current(tid)
            mid, t1, t2 = m.id, m.team1_id, m.team2_id
        real = scoring._why_not
        swapped = []

        def swap_once(match):
            reason = real(match)
            if not swapped and match is not None:
                swapped.append(True)
                db.session.execute(db.update(Match).where(Match.id == mid)
                                   .values(team1_id=t2, team2_id=t1)
                                   .execution_options(synchronize_session=False))
                db.session.commit()
            return reason
        monkeypatch.setattr(scoring, '_why_not', swap_once)
        ack = ipad(app, authenticated_client).emit(
            'update_score', {'match_id': mid, 'team_id': t1, 'delta': 1}, callback=True)
        assert ack['ok'] and (ack['team1_score'], ack['team2_score']) == (0, 1)

    def test_team_not_in_match_is_refused(self, app, authenticated_client):
        with app.app_context():
            tid, ids = make()
            m = current(tid)
            mid = m.id
            outsider = next(i for i in ids if i not in (m.team1_id, m.team2_id))
        ack = ipad(app, authenticated_client).emit(
            'update_score', {'match_id': mid, 'team_id': outsider, 'delta': 1}, callback=True)
        assert ack['ok'] is False and ack['code'] == 'invalid' and 'NOT saved' in ack['error']
        with app.app_context():
            assert scores(mid) == (0, 0)

    @pytest.mark.parametrize('payload', [{'team_id': 'x', 'delta': 1}, {'team_id': 1, 'delta': 'x'},
                                         {'team_id': 1}])
    def test_bad_team_payload_is_invalid(self, app, authenticated_client, payload):
        with app.app_context():
            tid, _ = make()
            mid = current(tid).id
        ack = ipad(app, authenticated_client).emit('update_score', {'match_id': mid, **payload},
                                                   callback=True)
        assert ack['ok'] is False and ack['code'] == 'invalid'

    def test_rest_and_external_accept_team_id(self, app, authenticated_client, api_token):
        with app.app_context():
            tid, _ = make()
            m = current(tid)
            mid, t2 = m.id, m.team2_id
        r = authenticated_client.post(f'/api/match/{mid}/score', json={'team_id': t2, 'delta': 2})
        assert r.status_code == 200 and r.get_json()['team2_score'] == 2
        r = app.test_client().post(f'/ext/v1/match/{mid}/add-point', json={'team_id': t2},
                                   headers={'Authorization': f'Bearer {api_token}'})
        assert r.status_code == 200 and r.get_json()['team2_score'] == 3


# ------------------------------------------------------------ C11 server_info

class TestServerInfo:
    def test_every_connect_gets_the_version(self, app, client):
        a = socketio.test_client(app)
        b = socketio.test_client(app, flask_test_client=client)
        va, vb = received(a, 'server_info'), received(b, 'server_info')
        assert len(va) == 1 and len(vb) == 1
        assert isinstance(va[0]['version'], str) and va[0]['version']
        assert va[0]['version'] == vb[0]['version']

    def test_version_changes_with_the_code(self, monkeypatch, tmp_path):
        from app import realtime
        first = realtime.server_version()
        assert first == realtime.server_version()  # stable within a process
        monkeypatch.setattr(realtime, '_server_version', [])
        (tmp_path / 'app.py').write_text('x = 1')
        monkeypatch.setattr(realtime.os.path, 'dirname', lambda p: str(tmp_path))
        one = realtime.server_version()
        monkeypatch.setattr(realtime, '_server_version', [])
        (tmp_path / 'app.py').write_text('x = 2')
        assert realtime.server_version() != one


# ------------------------------------------------------------ C12 champion screen

class TestChampionScreen:
    def _to_final(self, app):
        with app.app_context():
            tid, _ = make()
            play_current(tid)
            play_current(tid)
            final = current(tid)
            final.team1_score, final.team2_score = 2, 0
            db.session.commit()
            return tid, final.id, final.team1_id

    def test_final_from_the_ipad_shows_the_champion(self, app, authenticated_client):
        tid, final_id, winner = self._to_final(app)
        tv = socketio.test_client(app)
        tv.get_received()
        r = authenticated_client.post(f'/api/match/{final_id}/complete', json={'winner_id': winner})
        assert r.status_code == 200
        with app.app_context():
            state = DisplayState.for_tournament(tid)
            assert state.mode == 'winner' and state.timer_started_at is None
            assert db.session.get(Tournament, tid).status == 'completed'
        updates = [u for u in received(tv, 'display_update') if u['tournament_id'] == tid]
        assert updates and updates[-1]['mode'] == 'winner'
        # Health reports the screens' mode as the champion one
        card = next(c for c in authenticated_client.get('/api/health').get_json()['tournaments']
                    if c['id'] == tid)
        assert 'winner' in str(card)

    def test_undo_of_the_final_leaves_the_champion_screen(self, app, authenticated_client):
        tid, final_id, winner = self._to_final(app)
        authenticated_client.post(f'/api/match/{final_id}/complete', json={'winner_id': winner})
        r = authenticated_client.post(f'/api/tournament/{tid}/undo-last', json={'match_id': final_id})
        assert r.status_code == 200
        with app.app_context():
            assert DisplayState.for_tournament(tid).mode == 'scoreboard'
            assert db.session.get(Tournament, tid).status == 'in_progress'

    def test_admin_reset_of_the_final_leaves_the_champion_screen(self, app, authenticated_client):
        tid, final_id, winner = self._to_final(app)
        authenticated_client.post(f'/api/match/{final_id}/complete', json={'winner_id': winner})
        tv = socketio.test_client(app)
        tv.get_received()
        authenticated_client.post(f'/admin/match/{final_id}/edit', data={'action': 'reset'})
        with app.app_context():
            assert DisplayState.for_tournament(tid).mode == 'scoreboard'
        updates = [u for u in received(tv, 'display_update') if u['tournament_id'] == tid]
        assert updates and updates[-1]['mode'] == 'scoreboard'

    def test_external_api_final_shows_the_champion(self, app, api_token):
        tid, final_id, winner = self._to_final(app)
        tv = socketio.test_client(app)
        tv.get_received()
        r = app.test_client().post(f'/ext/v1/match/{final_id}/complete', json={'winner_id': winner},
                                   headers={'Authorization': f'Bearer {api_token}'})
        assert r.status_code == 200
        with app.app_context():
            assert DisplayState.for_tournament(tid).mode == 'winner'
        assert any(u['mode'] == 'winner' for u in received(tv, 'display_update'))

    def test_withdrawal_that_ends_the_tournament_shows_the_champion(self, app, authenticated_client):
        tid, final_id, winner = self._to_final(app)
        with app.app_context():
            loser = next(t for t in (db.session.get(Match, final_id).team1_id,
                                     db.session.get(Match, final_id).team2_id) if t != winner)
        authenticated_client.post(f'/admin/tournament/{tid}/team/{loser}/withdraw')
        with app.app_context():
            assert db.session.get(Tournament, tid).status == 'completed'
            assert DisplayState.for_tournament(tid).mode == 'winner'

    def test_swiss_finish_and_next_round(self, app, authenticated_client):
        with app.app_context():
            tid, _ = make('swiss', 4)
            while current(tid):
                play_current(tid)
        authenticated_client.post(f'/admin/tournaments/{tid}/finish')
        with app.app_context():
            assert DisplayState.for_tournament(tid).mode == 'winner'
        authenticated_client.post(f'/admin/tournaments/{tid}/swiss/next-round')
        with app.app_context():
            assert DisplayState.for_tournament(tid).mode == 'waiting'
            assert db.session.get(Tournament, tid).status == 'in_progress'


# ------------------------------------------------------------ C13 winner prompt again

class TestWinnerPromptAfterReload:
    def _time_up(self, app, client):
        with app.app_context():
            tid, _ = make()
            m = current(tid)
            m.team1_score, m.team2_score = 1, 3
            state = DisplayState.for_tournament(tid)
            state.timer_started_at = utc_now() - timedelta(seconds=100)
            state.timer_duration = 90
            state.match_id = m.id
            db.session.commit()
            info = (tid, m.id, m.team2_id)
        client.get(f'/display/live/{info[0]}')  # the browser is a monitor too
        return info

    def test_reloaded_ipad_gets_the_open_prompt(self, app, client):
        tid, mid, leader = self._time_up(app, client)
        tv = socketio.test_client(app, flask_test_client=client)
        tv.emit('winner_pending', {'match_id': mid})
        pad = ipad(app, client, tid, page='ipad')
        got = received(pad, 'winner_pending')
        assert len(got) == 1 and got[0]['match_id'] == mid and got[0]['winner_id'] == leader
        # Only to that iPad: the TV did not get a second broadcast
        other = ipad(app, client, tid)  # a TV page joining (no page='ipad')
        assert not received(other, 'winner_pending')

    def test_no_prompt_when_none_was_sent_or_it_was_resolved(self, app, client, authenticated_client):
        tid, mid, leader = self._time_up(app, client)
        assert not received(ipad(app, client, tid, page='ipad'), 'winner_pending')  # TV never asked
        tv = socketio.test_client(app, flask_test_client=client)
        tv.emit('winner_pending', {'match_id': mid})
        authenticated_client.post(f'/api/match/{mid}/complete', json={'winner_id': leader})
        assert not received(ipad(app, client, tid, page='ipad'), 'winner_pending')


# ------------------------------------------------------------ C14 undo while another match is played

class TestUndoWhileNextMatchIsPlayed:
    def test_running_clock_at_zero_zero_needs_force(self, app, authenticated_client):
        with app.app_context():
            tid, _ = make('single_elimination', 4)
            first = play_current(tid)
            first_id = first.id
        sock = ipad(app, authenticated_client)
        assert sock.emit('start_countdown', {'tournament_id': tid}, callback=True)['ok']
        last = authenticated_client.get(f'/api/tournament/{tid}/last-result').get_json()
        assert last['can_undo'] is True and 'already being played' in last['warning']
        r = authenticated_client.post(f'/api/tournament/{tid}/undo-last', json={'match_id': first_id})
        body = r.get_json()
        assert r.status_code == 409 and body['code'] == 'next_match_started'
        assert body['error'].endswith('is already being played (clock running or points scored). '
                                      'Undo anyway? That match goes back to waiting.')
        with app.app_context():
            assert db.session.get(Match, first_id).is_completed
            assert DisplayState.for_tournament(tid).timer_started_at is not None
        r = authenticated_client.post(f'/api/tournament/{tid}/undo-last',
                                      json={'match_id': first_id, 'force': True})
        body = r.get_json()
        assert r.status_code == 200 and body['message'].startswith('Result undone – ')
        assert 'is live again with scores 3–1' in body['message']
        with app.app_context():
            assert current(tid).id == first_id
            assert DisplayState.for_tournament(tid).timer_started_at is None
            entry = AuditLog.query.filter_by(action='match.undo').one()
            assert entry.details_dict()['stopped_live_match']['match_id'] == body['stopped_match_id']

    def test_unrelated_live_match_with_points_needs_force(self, app, authenticated_client):
        with app.app_context():
            tid, _ = make('round_robin', 4)
            first_id = play_current(tid).id
            live = current(tid)
            live.team1_score = 1
            db.session.commit()
            live_id = live.id
        r = authenticated_client.post(f'/api/tournament/{tid}/undo-last', json={'match_id': first_id})
        assert r.status_code == 409 and r.get_json()['live_match_id'] == live_id
        r = authenticated_client.post(f'/api/tournament/{tid}/undo-last',
                                      json={'match_id': first_id, 'force': True})
        assert r.status_code == 200
        with app.app_context():
            assert not db.session.get(Match, live_id).is_current
            assert db.session.get(Match, live_id).team1_score == 1  # kept

    def test_next_match_not_started_needs_no_force(self, app, authenticated_client):
        with app.app_context():
            tid, _ = make('single_elimination', 4)
            first_id = play_current(tid).id
        last = authenticated_client.get(f'/api/tournament/{tid}/last-result').get_json()
        assert 'warning' not in last
        r = authenticated_client.post(f'/api/tournament/{tid}/undo-last', json={'match_id': first_id})
        assert r.status_code == 200


# ------------------------------------------------------------ R2.1 withdrawal and undo

class TestUndoAfterWithdrawal:
    def test_forfeit_is_not_the_last_result(self, app, authenticated_client):
        with app.app_context():
            tid, ids = make('round_robin', 6)
            played = play_current(tid)
            played_id = played.id
            live = current(tid)
            live_id = live.id
            gone = next(t for t in ids if t not in (live.team1_id, live.team2_id,
                                                    played.team1_id, played.team2_id))
        authenticated_client.post(f'/admin/tournament/{tid}/team/{gone}/withdraw')
        with app.app_context():
            forfeit_ids = {e.match_id for e in AuditLog.query.filter_by(action='match.forfeit')}
            forfeits = [db.session.get(Match, i) for i in sorted(forfeit_ids)]
            assert forfeits
            forfeit_id = forfeits[0].id
            assert undo_blocker(forfeits[0]).startswith('This was a forfeit (')
            assert 'reinstate' in undo_blocker(forfeits[0])
        # The operator's own last result is offered, not a forfeit
        last = authenticated_client.get(f'/api/tournament/{tid}/last-result').get_json()
        assert last['match']['id'] == played_id
        r = authenticated_client.post(f'/api/tournament/{tid}/undo-last', json={'match_id': forfeit_id})
        assert r.status_code == 409  # never "the last result"
        with app.app_context():
            assert db.session.get(Match, forfeit_id).is_completed
            assert current(tid).id == live_id  # the live match stays live

    def test_withdrawn_team_cannot_win(self, app, authenticated_client):
        with app.app_context():
            tid, ids = make('round_robin', 4)
            live = current(tid)
            mid, t1 = live.id, live.team1_id
            from app import audit
            audit.record('team.withdraw', 'x', tournament_id=tid, details={'team_id': t1})
            db.session.commit()
        r = authenticated_client.post(f'/api/match/{mid}/complete', json={'winner_id': t1})
        assert r.status_code == 400 and 'withdrawn' in r.get_json()['error']
        with app.app_context():
            assert not db.session.get(Match, mid).is_completed


# ------------------------------------------------------------ C15 corrections

class TestCorrectionsAreNotAnnounced:
    def test_correcting_an_old_result_with_nothing_live(self, app, authenticated_client):
        with app.app_context():
            tid, _ = make('swiss', 4)
            while current(tid):
                play_current(tid)
            old = Match.query.filter(Match.tournament_id == tid, Match.team2_id.isnot(None)).first()
            old_id, t2 = old.id, old.team2_id
        tv = socketio.test_client(app)
        tv.get_received()
        r = authenticated_client.post(f'/admin/match/{old_id}/edit',
                                      data={'action': 'mark_complete', 'winner_id': str(t2),
                                            'team1_score': '1', 'team2_score': '3'})
        assert r.status_code == 302
        with app.app_context():
            assert db.session.get(Match, old_id).winner_id == t2
        events = tv.get_received()
        names = [e['name'] for e in events]
        assert 'match_complete' not in names
        updates = [e['args'][0] for e in events if e['name'] == 'score_update']
        assert updates and updates[-1]['correction'] is True
        assert 'bracket_update' in names

    def test_first_result_with_nothing_live_is_still_announced(self, app, authenticated_client):
        with app.app_context():
            tid, _ = make('round_robin', 4)
            m = current(tid)
            m.is_current = False
            db.session.commit()
            mid, t1 = m.id, m.team1_id
        tv = socketio.test_client(app)
        tv.get_received()
        authenticated_client.post(f'/admin/match/{mid}/edit',
                                  data={'action': 'mark_complete', 'winner_id': str(t1),
                                        'team1_score': '2', 'team2_score': '0'})
        assert received(tv, 'match_complete')


# ------------------------------------------------------------ C16 tie for first

class TestTieForFirst:
    def _circular_swiss(self, app):
        with app.app_context():
            # Round 1: both winners 2-1, so both are 1-0, +1, 2 points: tied
            tid, _ = make('swiss', 4, names=['Alpha', 'Bravo', 'Charlie', 'Delta'])
            while current(tid):
                play_current(tid, 2, 1)
            return tid

    def test_finish_with_a_tie_says_so(self, app, authenticated_client):
        tid = self._circular_swiss(app)
        with app.app_context():
            standings = calculate_standings(tid)
        tied = [e for e in standings if e['rank'] == standings[0]['rank'] and not e['withdrawn']]
        assert len(tied) == 2 and all(e['tied'] for e in tied)
        html = authenticated_client.get(f'/admin/tournaments/{tid}').get_data(as_text=True)
        assert 'TIED for first' in html and 'SHARED first place' in html
        assert 'friendly' in html
        r = authenticated_client.post(f'/admin/tournaments/{tid}/finish', follow_redirects=True)
        text = r.get_data(as_text=True)
        assert 'Shared first place' in text
        assert 'Tied for 1st' in text  # the note on the finished tournament's page
        with app.app_context():
            entry = AuditLog.query.filter_by(action='tournament.finish').one()
            assert len(entry.details_dict()['tied_for_first']) >= 2


# ------------------------------------------------------------ R3.2 stale iPad confirm

class TestConfirmRequiresCurrent:
    def test_not_current_is_refused_with_the_flag(self, app, authenticated_client):
        with app.app_context():
            tid, _ = make('round_robin', 4)
            stale = current(tid)
            other = Match.query.filter(Match.tournament_id == tid, Match.id != stale.id).first()
            stale_id, t1, other_id = stale.id, stale.team1_id, other.id
        assert authenticated_client.post(f'/api/match/{other_id}/set-current').status_code == 200
        r = authenticated_client.post(f'/api/match/{stale_id}/complete',
                                      json={'winner_id': t1, 'require_current': True})
        assert r.status_code == 409 and r.get_json()['code'] == 'not_current'
        with app.app_context():
            assert not db.session.get(Match, stale_id).is_completed
        # The match list (no flag) may still record it
        r = authenticated_client.post(f'/api/match/{stale_id}/complete', json={'winner_id': t1})
        assert r.status_code == 200

    def test_race_with_set_current_is_caught_in_the_update(self, app):
        from app.brackets import MatchNotCurrent
        with app.app_context():
            tid, _ = make('round_robin', 4)
            m = current(tid)
            # Loaded as current; another request moves the current match away
            db.session.execute(db.update(Match).where(Match.id == m.id).values(is_current=False)
                               .execution_options(synchronize_session=False))
            db.session.commit()
            with pytest.raises(MatchNotCurrent):
                complete_match_with_winner(m, m.team1_id, require_current=True)
            assert not db.session.get(Match, m.id).is_completed


# ------------------------------------------------------------ r2.0 / r2.2 playoffs

class TestPlayoffSeeding:
    def test_left_out_group_match_cannot_be_made_current(self, app, authenticated_client):
        with app.app_context():
            tid, _ = make('round_robin_playoffs', 4)
            for _ in range(4):
                play_current(tid)
        authenticated_client.post(f'/admin/tournaments/{tid}/advance-to-playoffs',
                                  data={'force': '1', 'confirm_tie': '1'})
        with app.app_context():
            assert db.session.get(Tournament, tid).current_phase == 'playoffs'
            left = Match.query.filter_by(tournament_id=tid, match_type='group', is_completed=False).first()
            assert left is not None
            left_id = left.id
            semi_id = current(tid).id
        r = authenticated_client.post(f'/api/match/{left_id}/set-current')
        assert r.status_code == 400 and r.get_json()['code'] == 'left_out'
        authenticated_client.post(f'/admin/match/{left_id}/edit', data={'action': 'set_current'})
        with app.app_context():
            assert current(tid).id == semi_id

    def test_left_out_group_match_gets_no_result(self, app, authenticated_client, api_token):
        # The match page (no require_current) and the external API can't
        # record a result that would change the group standings afterwards
        with app.app_context():
            tid, _ = make('round_robin_playoffs', 4)
            for _ in range(4):
                play_current(tid)
        authenticated_client.post(f'/admin/tournaments/{tid}/advance-to-playoffs',
                                  data={'force': '1', 'confirm_tie': '1'})
        with app.app_context():
            left = Match.query.filter_by(tournament_id=tid, match_type='group', is_completed=False).first()
            left_id, winner = left.id, left.team1_id
        r = authenticated_client.post(f'/api/match/{left_id}/complete', json={'winner_id': winner})
        assert r.status_code == 400 and r.get_json()['code'] == 'left_out'
        r = app.test_client().post(f'/ext/v1/match/{left_id}/complete', json={'winner_id': winner},
                                   headers={'Authorization': f'Bearer {api_token}'})
        assert r.status_code == 400 and r.get_json()['code'] == 'left_out'
        with app.app_context():
            assert not db.session.get(Match, left_id).is_completed

    def test_cut_tie_text_names_every_place(self, app):
        class T:
            def __init__(self, name):
                self.name = name
        tied = [{'position': p, 'team': T(n)} for p, n in ((3, 'Ceres'), (4, 'Dione'), (5, 'Eos'))]
        assert cut_tie_text(tied) == ('3rd–5th place are tied (Ceres, Dione, Eos): the order shown '
                                      'decides seeds 3 and 4 and who goes out')
        assert cut_tie_text(tied[1:]).startswith('4th–5th place are tied')
        assert 'decides seed 4 and' in cut_tie_text(tied[1:])
        assert cut_tie_text([]) == ''

    def test_admin_page_and_refusal_name_the_tied_places(self, app, authenticated_client):
        with app.app_context():
            tid, _ = make('round_robin_playoffs', 5)
            for m in Match.query.filter_by(tournament_id=tid, match_type='group').all():
                complete_match_with_winner(m, m.team1_id)
            db.session.commit()
            tied = playoff_cut_tie(calculate_standings(tid))
            expected = cut_tie_text(tied)
        if not tied:
            pytest.skip('no tie at the cut in this schedule')
        place = expected.split(' place')[0]
        html = authenticated_client.get(f'/admin/tournaments/{tid}').get_data(as_text=True)
        assert f'{place} place are TIED' in html
        r = authenticated_client.post(f'/admin/tournaments/{tid}/advance-to-playoffs',
                                      follow_redirects=True)
        assert f'{place} place are tied' in r.get_data(as_text=True)


def _no_ids(answer):
    """A score answer without the team ids it also carries."""
    return {k: v for k, v in answer.items() if k not in ('team1_id', 'team2_id')}
