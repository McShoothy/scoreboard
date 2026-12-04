"""
QA group G1: match integrity on the server.

Score taps are deltas applied atomically and refused for finished or
non-current matches; winner prompts are computed by the server; the clock
stops when the live match changes; the admin match editor keeps results
consistent; playoff seeding, Swiss pairing, standings, withdrawals, the
'playing next' order and TV moves behave as an operator expects.
"""
from datetime import timedelta

import pytest

from app import db, socketio
from app.blueprints import socket_events
from app.brackets import (
    calculate_standings, complete_match_with_winner, create_next_swiss_round, forfeit_withdrawn,
    generate_bracket,
    set_next_current_match, upcoming_match, withdrawn_team_ids,
)
from app.models import AuditLog, DisplayState, Match, Team, Tournament, TVSession, utc_now


@pytest.fixture(autouse=True)
def _fresh_prompts():
    socket_events._winner_prompts.clear()
    yield
    socket_events._winner_prompts.clear()


def make(fmt='single_elimination', n=4, names=None):
    t = Tournament(name=f'G1 {fmt}', format=fmt)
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


def ipad(app, client, tid=None):
    sock = socketio.test_client(app, flask_test_client=client)
    if tid is not None:
        sock.emit('join_tournament', {'tournament_id': tid})
    sock.get_received()
    return sock


def received(sock, name):
    return [e['args'][0] for e in sock.get_received() if e['name'] == name]


def score_rows(mid):
    return AuditLog.query.filter_by(action='match.score', match_id=mid).count()


# ------------------------------------------------------------ score deltas

class TestScoreDeltas:
    def test_two_ipads_tapping_different_teams_both_count(self, app, authenticated_client):
        with app.app_context():
            tid, _ = make()
            mid = current(tid).id
        a, b = ipad(app, authenticated_client), ipad(app, authenticated_client)
        for _ in range(5):
            assert a.emit('update_score', {'match_id': mid, 'team1_delta': 1}, callback=True)['ok']
            assert b.emit('update_score', {'match_id': mid, 'team2_delta': 1}, callback=True)['ok']
        with app.app_context():
            m = db.session.get(Match, mid)
            assert (m.team1_score, m.team2_score) == (5, 5)

    def test_stale_ipad_delta_adds_on_top_instead_of_overwriting(self, app, authenticated_client):
        with app.app_context():
            tid, _ = make()
            m = current(tid)
            m.team2_score = 5  # points scored by another device meanwhile
            db.session.commit()
            mid = m.id
        ack = ipad(app, authenticated_client).emit(
            'update_score', {'match_id': mid, 'team1_delta': 1}, callback=True)
        assert _no_ids(ack) == {'ok': True, 'match_id': mid, 'team1_score': 1, 'team2_score': 5}

    def test_combined_delta_and_clamp_at_zero(self, app, authenticated_client):
        with app.app_context():
            tid, _ = make()
            mid = current(tid).id
        sock = ipad(app, authenticated_client)
        assert sock.emit('update_score', {'match_id': mid, 'team1_delta': 3}, callback=True)['team1_score'] == 3
        ack = sock.emit('update_score', {'match_id': mid, 'team1_delta': -5, 'team2_delta': -1},
                        callback=True)
        assert (ack['team1_score'], ack['team2_score']) == (0, 0)

    def test_legacy_absolute_still_works(self, app, authenticated_client):
        with app.app_context():
            tid, _ = make()
            mid = current(tid).id
        ack = ipad(app, authenticated_client).emit(
            'update_score', {'match_id': mid, 'team1_score': 4, 'team2_score': 2}, callback=True)
        assert ack['ok'] and (ack['team1_score'], ack['team2_score']) == (4, 2)

    @pytest.mark.parametrize('payload', [{'team1_delta': 'x'}, {'team1_delta': True},
                                         {'team1_delta': 1.5}, {'team2_score': -1}])
    def test_invalid_input(self, app, authenticated_client, payload):
        with app.app_context():
            tid, _ = make()
            mid = current(tid).id
        ack = ipad(app, authenticated_client).emit('update_score', {'match_id': mid, **payload},
                                                   callback=True)
        assert ack['ok'] is False and ack['code'] == 'invalid'

    def test_finished_match_refused_on_socket_and_rest(self, app, authenticated_client):
        with app.app_context():
            tid, _ = make()
            m = current(tid)
            m.team1_score = 2
            complete_match_with_winner(m, m.team1_id)
            db.session.commit()
            mid = m.id
            rows = score_rows(mid)
        sock = ipad(app, authenticated_client, tid)
        ack = sock.emit('update_score', {'match_id': mid, 'team2_delta': 1}, callback=True)
        assert ack['ok'] is False and ack['code'] == 'completed'
        assert 'already finished' in ack['error']
        assert not received(sock, 'score_update')
        r = authenticated_client.post(f'/api/match/{mid}/score', json={'team2_score': 9})
        assert r.status_code == 409 and r.get_json()['code'] == 'completed'
        with app.app_context():
            m = db.session.get(Match, mid)
            assert (m.team1_score, m.team2_score) == (2, 0)
            assert score_rows(mid) == rows

    def test_not_current_match_refused(self, app, authenticated_client):
        with app.app_context():
            tid, _ = make('round_robin', 4)
            other = Match.query.filter_by(tournament_id=tid, is_current=False).first().id
        ack = ipad(app, authenticated_client).emit('update_score', {'match_id': other, 'team1_delta': 1},
                                                   callback=True)
        assert ack['code'] == 'not_current'
        r = authenticated_client.post(f'/api/match/{other}/score', json={'team1_delta': 1})
        assert r.status_code == 409 and r.get_json()['code'] == 'not_current'

    def test_missing_match(self, app, authenticated_client):
        ack = ipad(app, authenticated_client).emit('update_score', {'match_id': 9999, 'team1_delta': 1},
                                                   callback=True)
        assert ack['code'] == 'not_found'
        assert authenticated_client.post('/api/match/9999/score', json={'team1_delta': 1}).status_code == 404

    def test_rest_accepts_deltas(self, app, authenticated_client):
        with app.app_context():
            tid, _ = make()
            mid = current(tid).id
        r = authenticated_client.post(f'/api/match/{mid}/score', json={'team2_delta': 2})
        assert r.status_code == 200 and r.get_json()['team2_score'] == 2 and r.get_json()['ok']


# ------------------------------------------------------------ start countdown ack

class TestCountdownAck:
    def test_ack_and_clock_bound_to_match(self, app, authenticated_client):
        with app.app_context():
            tid, _ = make()
            mid = current(tid).id
        ack = ipad(app, authenticated_client).emit('start_countdown',
                                                   {'tournament_id': tid, 'timer_duration': 30},
                                                   callback=True)
        assert _no_ids(ack) == {'ok': True, 'tournament_id': tid, 'match_id': mid, 'timer_duration': 30}
        with app.app_context():
            assert DisplayState.for_tournament(tid).match_id == mid

    def test_refused_without_a_match(self, app, authenticated_client):
        with app.app_context():
            t = Tournament(name='Empty')
            db.session.add(t)
            db.session.commit()
            tid = t.id
        sock = ipad(app, authenticated_client)
        assert sock.emit('start_countdown', {'tournament_id': tid}, callback=True)['ok'] is False
        assert sock.emit('start_countdown', {'tournament_id': 4242}, callback=True)['code'] == 'not_found'


# ------------------------------------------------------------ winner_pending

class TestWinnerPending:
    def _setup(self, app, client, scores=(3, 1), expired=True):
        with app.app_context():
            tid, _ = make()
            m = current(tid)
            m.team1_score, m.team2_score = scores
            state = DisplayState.for_tournament(tid)
            state.timer_started_at = utc_now() - timedelta(seconds=100 if expired else 5)
            state.timer_duration = 90
            state.match_id = m.id
            db.session.commit()
            info = (tid, m.id, m.team1_id, m.team2_id)
        client.get(f'/display/live/{tid}')  # an anonymous monitor
        return info

    def _clients(self, app, client, tid):
        tv = socketio.test_client(app, flask_test_client=client)
        pad = socketio.test_client(app)
        pad.emit('join_tournament', {'tournament_id': tid})
        pad.get_received()
        return tv, pad

    def test_winner_is_the_database_leader(self, app, client):
        tid, mid, t1, t2 = self._setup(app, client, scores=(1, 3))
        tv, pad = self._clients(app, client, tid)
        tv.emit('winner_pending', {'match_id': mid, 'winner_id': t1, 'is_overtime': True})
        got = received(pad, 'winner_pending')
        assert len(got) == 1
        assert got[0]['winner_id'] == t2 and got[0]['is_overtime'] is False
        assert (got[0]['team1_score'], got[0]['team2_score']) == (1, 3)

    def test_level_scores_mean_overtime_with_no_winner(self, app, client):
        tid, mid, t1, t2 = self._setup(app, client, scores=(2, 2))
        tv, pad = self._clients(app, client, tid)
        tv.emit('winner_pending', {'match_id': mid})
        got = received(pad, 'winner_pending')
        assert got and got[0]['winner_id'] is None and got[0]['is_overtime'] is True
        # The overtime point decides it: the next prompt names the leader as overtime
        with app.app_context():
            db.session.get(Match, mid).team2_score = 3
            db.session.commit()
        tv.emit('winner_pending', {'match_id': mid})
        got = received(pad, 'winner_pending')
        assert got and got[0]['winner_id'] == t2 and got[0]['is_overtime'] is True

    def test_clock_not_run_out_is_ignored(self, app, client):
        tid, mid, *_ = self._setup(app, client, expired=False)
        tv, pad = self._clients(app, client, tid)
        tv.emit('winner_pending', {'match_id': mid})
        assert not received(pad, 'winner_pending')

    def test_no_clock_at_all_is_ignored(self, app, client):
        tid, mid, *_ = self._setup(app, client)
        with app.app_context():
            DisplayState.for_tournament(tid).clear_timer()
            db.session.commit()
        tv, pad = self._clients(app, client, tid)
        tv.emit('winner_pending', {'match_id': mid})
        assert not received(pad, 'winner_pending')

    def test_spam_and_non_current_matches_are_ignored(self, app, client):
        tid, mid, *_ = self._setup(app, client)
        with app.app_context():
            other = Match.query.filter(Match.tournament_id == tid, Match.id != mid,
                                       Match.is_completed == False).first().id  # noqa: E712
        tv, pad = self._clients(app, client, tid)
        for _ in range(10):
            tv.emit('winner_pending', {'match_id': mid})
        tv.emit('winner_pending', {'match_id': other})
        got = received(pad, 'winner_pending')
        assert len(got) == 1 and got[0]['match_id'] == mid

    def test_only_the_tournament_room_hears_it(self, app, client):
        tid, mid, *_ = self._setup(app, client)
        tv, _pad = self._clients(app, client, tid)
        outsider = socketio.test_client(app)
        tv.emit('winner_pending', {'match_id': mid})
        assert not received(outsider, 'winner_pending')

    def test_undo_while_next_clock_runs_sends_no_prompt(self, app, client, authenticated_client):
        with app.app_context():
            tid, _ = make()
            first = current(tid)
            first.team1_score = 3
            complete_match_with_winner(first, first.team1_id)
            db.session.commit()
            first_id, winner = first.id, first.winner_id
        sock = ipad(app, authenticated_client)
        assert sock.emit('start_countdown', {'tournament_id': tid, 'timer_duration': 1},
                         callback=True)['ok']
        # The next match's clock runs: the undo must be forced (C14)
        r = authenticated_client.post(f'/api/tournament/{tid}/undo-last',
                                      json={'match_id': first_id, 'winner_id': winner, 'force': True})
        assert r.status_code == 200
        with app.app_context():
            # Even if the old clock had run out, there is none any more
            assert DisplayState.for_tournament(tid).timer_started_at is None
        client.get(f'/display/live/{tid}')
        tv, pad = self._clients(app, client, tid)
        tv.emit('winner_pending', {'match_id': first_id})
        assert not received(pad, 'winner_pending')


# ------------------------------------------------------------ clock on set-current

class TestClockStopsOnMatchSwitch:
    def test_set_current_clears_clock_and_tells_screens(self, app, authenticated_client):
        with app.app_context():
            tid, _ = make('round_robin', 4)
            other = Match.query.filter_by(tournament_id=tid, is_current=False).first().id
        sock = ipad(app, authenticated_client)
        sock.emit('start_countdown', {'tournament_id': tid}, callback=True)
        screen = ipad(app, authenticated_client)
        assert authenticated_client.post(f'/api/match/{other}/set-current').status_code == 200
        updates = received(screen, 'display_update')
        assert updates and updates[-1]['timer_started_at'] is None
        assert updates[-1]['current_match']['id'] == other
        with app.app_context():
            assert DisplayState.for_tournament(tid).timer_started_at is None

    def test_admin_force_active_clears_clock(self, app, authenticated_client):
        with app.app_context():
            tid, _ = make('round_robin', 4)
            other = Match.query.filter_by(tournament_id=tid, is_current=False).first()
            form = {'team1_id': str(other.team1_id), 'team2_id': str(other.team2_id),
                    'team1_score': '0', 'team2_score': '0', 'action': 'set_current'}
            oid = other.id
        ipad(app, authenticated_client).emit('start_countdown', {'tournament_id': tid}, callback=True)
        authenticated_client.post(f'/admin/match/{oid}/edit', data=form)
        with app.app_context():
            assert current(tid).id == oid
            assert DisplayState.for_tournament(tid).timer_started_at is None


# ------------------------------------------------------------ admin match editor

def edit(client, mid, **form):
    data = {k: str(v) for k, v in form.items()}
    return client.post(f'/admin/match/{mid}/edit', data=data, follow_redirects=True)


class TestAdminEditor:
    def _finished(self, app, fmt='round_robin'):
        with app.app_context():
            tid, ids = make(fmt, 4)
            m = current(tid)
            m.team1_score, m.team2_score = 3, 1
            complete_match_with_winner(m, m.team1_id)
            db.session.commit()
            return tid, ids, m.id, m.team1_id, m.team2_id

    def test_force_active_refuses_finished_match(self, app, authenticated_client):
        tid, _, mid, t1, t2 = self._finished(app)
        r = edit(authenticated_client, mid, action='set_current', team1_score=3, team2_score=1)
        assert "can&#39;t be the live match" in r.get_data(as_text=True)
        with app.app_context():
            assert not db.session.get(Match, mid).is_current

    def test_force_active_refuses_tbd_match(self, app, authenticated_client):
        with app.app_context():
            tid, _ = make('single_elimination', 4)
            final = Match.query.filter_by(tournament_id=tid, group_name='Final').one()
            live = current(tid).id
            fid = final.id
        r = edit(authenticated_client, fid, action='set_current', team1_id='', team2_id='')
        assert 'needs two teams' in r.get_data(as_text=True)
        with app.app_context():
            assert current(tid).id == live

    def test_save_with_winner_completes(self, app, authenticated_client):
        with app.app_context():
            tid, _ = make()
            m = current(tid)
            mid, t1, t2 = m.id, m.team1_id, m.team2_id
        edit(authenticated_client, mid, team1_id=t1, team2_id=t2, team1_score=3, team2_score=1,
             winner_id=t1)
        with app.app_context():
            m = db.session.get(Match, mid)
            assert m.is_completed and m.winner_id == t1

    def test_save_without_action_never_makes_current(self, app, authenticated_client):
        with app.app_context():
            tid, _ = make('round_robin', 4)
            other = Match.query.filter_by(tournament_id=tid, is_current=False).first()
            oid, t1, t2 = other.id, other.team1_id, other.team2_id
            live = current(tid).id
        edit(authenticated_client, oid, team1_id=t1, team2_id=t2, team1_score=2, team2_score=0)
        with app.app_context():
            assert current(tid).id == live
            assert db.session.get(Match, oid).team1_score == 2

    def test_finished_match_team_change_refused(self, app, authenticated_client):
        tid, ids, mid, t1, t2 = self._finished(app)
        other = next(t for t in ids if t not in (t1, t2))
        r = edit(authenticated_client, mid, team1_id=t1, team2_id=other, team1_score=3, team2_score=1)
        assert 'press Reset first' in r.get_data(as_text=True)
        with app.app_context():
            assert db.session.get(Match, mid).team2_id == t2

    def test_finished_match_scores_that_flip_the_winner_refused(self, app, authenticated_client):
        tid, ids, mid, t1, t2 = self._finished(app)
        r = edit(authenticated_client, mid, team1_score=1, team2_score=3)
        assert 'the winner' in r.get_data(as_text=True)
        with app.app_context():
            m = db.session.get(Match, mid)
            assert (m.team1_score, m.team2_score, m.winner_id) == (3, 1, t1)
        # A typo fix that keeps the winner ahead is fine
        edit(authenticated_client, mid, team1_score=4, team2_score=1)
        with app.app_context():
            assert db.session.get(Match, mid).team1_score == 4

    def test_team_cannot_play_itself(self, app, authenticated_client):
        with app.app_context():
            tid, _ = make()
            m = current(tid)
            mid, t1 = m.id, m.team1_id
        r = edit(authenticated_client, mid, team1_id=t1, team2_id=t1)
        assert "can&#39;t play itself" in r.get_data(as_text=True)

    def test_team_from_another_tournament_refused(self, app, authenticated_client):
        with app.app_context():
            tid, _ = make()
            _, other_ids = make()
            m = current(tid)
            mid, t1 = m.id, m.team1_id
        r = edit(authenticated_client, mid, team1_id=t1, team2_id=other_ids[0])
        assert 'not in this tournament' in r.get_data(as_text=True)

    def test_team_twice_in_one_round_refused(self, app, authenticated_client):
        with app.app_context():
            tid, _ = make('round_robin', 4)
            m = current(tid)
            sibling = Match.query.filter(Match.tournament_id == tid, Match.id != m.id,
                                         Match.round_number == m.round_number).first()
            mid, t1, busy = m.id, m.team1_id, sibling.team1_id
        r = edit(authenticated_client, mid, team1_id=t1, team2_id=busy)
        assert 'already plays in' in r.get_data(as_text=True)

    def test_correction_updates_live_match_and_tells_ipads(self, app, authenticated_client):
        with app.app_context():
            tid, _ = make('single_elimination', 4)
            qf = current(tid)
            qf.team1_score = 1
            complete_match_with_winner(qf, qf.team1_id)
            db.session.commit()
            qf_id, loser = qf.id, qf.team2_id
        sock = ipad(app, authenticated_client)
        edit(authenticated_client, qf_id, team1_score=1, team2_score=3, winner_id=loser,
             action='mark_complete')
        changed = received(sock, 'current_match_changed')
        assert changed and 'team1_id' in changed[-1]
        with app.app_context():
            assert db.session.get(Match, qf_id).winner_id == loser

    def test_correcting_another_match_keeps_the_live_clock(self, app, authenticated_client):
        tid, ids, mid, t1, t2 = self._finished(app)
        ipad(app, authenticated_client).emit('start_countdown', {'tournament_id': tid}, callback=True)
        edit(authenticated_client, mid, winner_id=t2, team1_score=1, team2_score=3,
             action='mark_complete')
        with app.app_context():
            assert db.session.get(Match, mid).winner_id == t2
            assert DisplayState.for_tournament(tid).timer_started_at is not None

    def test_correcting_another_match_shows_no_winner_screen(self, app, authenticated_client):
        # Monitors stop their clock and show a winner on any match_complete,
        # so a correction of a non-live match must not send one
        tid, ids, mid, t1, t2 = self._finished(app)
        tv = ipad(app, authenticated_client, tid)
        edit(authenticated_client, mid, winner_id=t2, team1_score=1, team2_score=3,
             action='mark_complete')
        events = [e['name'] for e in tv.get_received()]
        assert 'match_complete' not in events and 'bracket_update' in events
        with app.app_context():
            assert db.session.get(Match, mid).winner_id == t2

    def test_completing_the_live_match_announces_it(self, app, authenticated_client):
        with app.app_context():
            tid, _ = make('round_robin', 4)
            m = current(tid)
            mid, t1 = m.id, m.team1_id
        tv = ipad(app, authenticated_client, tid)
        edit(authenticated_client, mid, winner_id=t1, team1_score=2, team2_score=0,
             action='mark_complete')
        assert [d['match_id'] for d in received(tv, 'match_complete')] == [mid]

    def test_stale_finished_current_match_heals(self, app):
        with app.app_context():
            tid, _ = make('round_robin', 4)
            m = current(tid)
            m.is_completed, m.winner_id = True, m.team1_id
            db.session.commit()
            nxt = set_next_current_match(tid)
            assert nxt.id != m.id and not db.session.get(Match, m.id).is_current

    def test_editor_renders(self, app, authenticated_client):
        tid, *_ = self._finished(app)
        page = authenticated_client.get(f'/admin/tournaments/{tid}').get_data(as_text=True)
        assert 'Finished: use Reset to replay it' in page
        assert 'name="action" value="save"' in page


# ------------------------------------------------------------ swiss correction & roster

class TestSwiss:
    def _round_done(self, tid):
        for m in Match.query.filter_by(tournament_id=tid, is_completed=False).all():
            if m.team1_id and m.team2_id:
                m.team1_score = 2
                complete_match_with_winner(m, m.team1_id)
        db.session.commit()

    def test_admin_corrects_result_after_next_round_paired(self, app, authenticated_client):
        with app.app_context():
            tid, _ = make('swiss', 4)
            self._round_done(tid)
            assert create_next_swiss_round(tid)[0]
            m = Match.query.filter_by(tournament_id=tid, round_number=1).first()
            mid, t1, t2 = m.id, m.team1_id, m.team2_id
            r2 = [x.id for x in Match.query.filter_by(tournament_id=tid, round_number=2)]
        edit(authenticated_client, mid, winner_id=t2, team1_score=0, team2_score=2,
             action='mark_complete')
        with app.app_context():
            assert db.session.get(Match, mid).winner_id == t2
            assert [x.id for x in Match.query.filter_by(tournament_id=tid, round_number=2)] == r2
            wins = {s['team_id']: s['wins'] for s in calculate_standings(tid)}
            assert wins[t2] == 1 and wins[t1] == 0

    def test_team_swapped_out_is_still_paired(self, app):
        with app.app_context():
            tid, ids = make('swiss', 4)
            from app.blueprints.admin import _audit_bracket_generated
            _audit_bracket_generated(db.session.get(Tournament, tid), ids)
            db.session.commit()
            m = Match.query.filter_by(tournament_id=tid, round_number=1).first()
            dropped = m.team2_id
            m.team2_id = None  # an admin cleared the slot
            db.session.commit()
            for x in Match.query.filter_by(tournament_id=tid, round_number=1):
                x.is_completed, x.winner_id = True, x.team1_id
            db.session.commit()
            assert create_next_swiss_round(tid)[0]
            r2 = {t for x in Match.query.filter_by(tournament_id=tid, round_number=2)
                  for t in (x.team1_id, x.team2_id) if t}
            assert dropped in r2

    def test_bye_goes_to_fewest_byes(self, app):
        with app.app_context():
            tid, ids = make('swiss', 3)
            byes = []
            for _ in range(3):
                self._round_done(tid)
                ok, _ = create_next_swiss_round(tid)
                assert ok
                rnd = db.session.query(db.func.max(Match.round_number)).filter(
                    Match.tournament_id == tid).scalar()
                bye = Match.query.filter(Match.tournament_id == tid, Match.round_number == rnd,
                                         Match.team2_id.is_(None)).one()
                byes.append(bye.team1_id)
            r1_bye = Match.query.filter(Match.tournament_id == tid, Match.round_number == 1,
                                        Match.team2_id.is_(None)).one().team1_id
            all_byes = [r1_bye] + byes
            # Rounds 1-3: three different teams; nobody gets a 2nd bye before everyone had one
            assert len(set(all_byes[:3])) == 3


# ------------------------------------------------------------ standings & playoffs

class TestStandingsAndPlayoffs:
    def test_unplayed_teams_listed_and_ties_share_rank(self, app):
        with app.app_context():
            tid, ids = make('round_robin', 4)
            s = calculate_standings(tid)
            assert len(s) == 4
            assert {e['rank'] for e in s} == {1} and all(e['tied'] for e in s)
            assert [e['position'] for e in s] == [1, 2, 3, 4]

    def _rrp(self, app, n=5):
        with app.app_context():
            tid, ids = make('round_robin_playoffs', n)
            return tid, ids

    def test_advance_refused_with_unfinished_group_matches(self, app, authenticated_client):
        tid, _ = self._rrp(app)
        r = authenticated_client.post(f'/admin/tournaments/{tid}/advance-to-playoffs',
                                      follow_redirects=True)
        assert 'not finished yet' in r.get_data(as_text=True)
        with app.app_context():
            assert db.session.get(Tournament, tid).current_phase != 'playoffs'

    def test_forced_advance_never_plays_leftover_group_matches(self, app, authenticated_client):
        tid, _ = self._rrp(app)
        with app.app_context():
            # Three results with distinct records
            for m in Match.query.filter_by(tournament_id=tid, match_type='group').limit(3):
                m.team1_score = 3
                complete_match_with_winner(m, m.team1_id)
            db.session.commit()
        r = authenticated_client.post(f'/admin/tournaments/{tid}/advance-to-playoffs',
                                      data={'force': '1', 'confirm_tie': '1'})
        assert r.status_code == 302
        with app.app_context():
            semi1 = current(tid)
            assert semi1.group_name == 'Semifinal 1'
            semi1.team1_score = 1
            nxt = complete_match_with_winner(semi1, semi1.team1_id)
            db.session.commit()
            assert nxt.group_name == 'Semifinal 2'

    def test_forced_advance_stops_the_left_out_matchs_clock(self, app, authenticated_client):
        tid, _ = self._rrp(app)
        tv = ipad(app, authenticated_client, tid)
        assert tv.emit('start_countdown', {'tournament_id': tid}, callback=True)['ok']
        tv.get_received()
        authenticated_client.post(f'/admin/tournaments/{tid}/advance-to-playoffs',
                                  data={'force': '1', 'confirm_tie': '1'})
        with app.app_context():
            assert current(tid).group_name == 'Semifinal 1'
            assert DisplayState.for_tournament(tid).timer_started_at is None
        updates = received(tv, 'display_update')
        assert updates and updates[-1]['timer_started_at'] is None

    def test_tie_at_the_cut_needs_confirmation(self, app, authenticated_client):
        tid, _ = self._rrp(app)
        with app.app_context():
            for m in Match.query.filter_by(tournament_id=tid, match_type='group').all():
                complete_match_with_winner(m, m.team1_id)  # winner-only, all 0-0
            db.session.commit()
            standings = calculate_standings(tid)
        from app.brackets import playoff_cut_tie
        with app.app_context():
            tied = playoff_cut_tie(calculate_standings(tid))
        if not tied:
            pytest.skip('this random schedule produced no tie at the cut')
        r = authenticated_client.post(f'/admin/tournaments/{tid}/advance-to-playoffs',
                                      follow_redirects=True)
        assert 'place are tied' in r.get_data(as_text=True)
        r = authenticated_client.post(f'/admin/tournaments/{tid}/advance-to-playoffs',
                                      data={'confirm_tie': '1'})
        with app.app_context():
            assert db.session.get(Tournament, tid).current_phase == 'playoffs'
        assert standings


# ------------------------------------------------------------ withdraw

class TestWithdraw:
    def test_round_robin_withdraw_forfeits_remaining(self, app, authenticated_client):
        with app.app_context():
            tid, ids = make('round_robin', 4)
            out = ids[0]
        r = authenticated_client.post(f'/admin/tournament/{tid}/team/{out}/withdraw',
                                      follow_redirects=True)
        assert 'withdrawn' in r.get_data(as_text=True)
        with app.app_context():
            assert out in withdrawn_team_ids(tid)
            for m in Match.query.filter(Match.tournament_id == tid,
                                        (Match.team1_id == out) | (Match.team2_id == out)):
                assert m.is_completed and m.winner_id != out
            assert AuditLog.query.filter_by(action='match.forfeit').count() == 3
            s = {e['team_id']: e for e in calculate_standings(tid)}
            assert s[out]['withdrawn'] and s[out]['position'] == 4

    def test_elimination_withdraw_forfeits_future_match(self, app, authenticated_client):
        with app.app_context():
            tid, _ = make('single_elimination', 4)
            first = current(tid)
            first.team1_score = 1
            complete_match_with_winner(first, first.team1_id)
            db.session.commit()
            advanced = first.team1_id
        authenticated_client.post(f'/admin/tournament/{tid}/team/{advanced}/withdraw')
        with app.app_context():
            semi2 = current(tid)
            semi2.team1_score = 2
            complete_match_with_winner(semi2, semi2.team1_id)
            db.session.commit()
            final = Match.query.filter_by(tournament_id=tid, group_name='Final').one()
            assert final.is_completed and final.winner_id != advanced
            assert db.session.get(Tournament, tid).status == 'completed'

    def test_swiss_withdrawn_team_not_paired(self, app, authenticated_client):
        with app.app_context():
            tid, ids = make('swiss', 5)
            out = ids[0]
        authenticated_client.post(f'/admin/tournament/{tid}/team/{out}/withdraw')
        with app.app_context():
            for m in Match.query.filter_by(tournament_id=tid, is_completed=False).all():
                complete_match_with_winner(m, m.team1_id)
            db.session.commit()
            assert create_next_swiss_round(tid)[0]
            r2 = [t for x in Match.query.filter_by(tournament_id=tid, round_number=2)
                  for t in (x.team1_id, x.team2_id) if t]
            assert out not in r2 and len(r2) == 4

    def test_withdrawing_both_teams_of_a_match(self, app, authenticated_client):
        # Two withdrawn teams never become the live match: a group match is
        # closed without a winner, a bracket match passes team 1 on (and is
        # forfeited again there)
        with app.app_context():
            tid, ids = make('round_robin', 4)
            m = Match.query.filter(Match.tournament_id == tid, Match.team1_id.in_(ids[:2]),
                                   Match.team2_id.in_(ids[:2])).one()
            forfeit_withdrawn(tid, withdrawn=ids[:2])
            set_next_current_match(tid)
            db.session.commit()
            assert m.is_completed and m.winner_id is None
            cur = current(tid)
            assert cur is None or not ({cur.team1_id, cur.team2_id} & set(ids[:2]))
            s = {e['team_id']: e for e in calculate_standings(tid)}
            assert s[ids[0]]['wins'] + s[ids[1]]['wins'] == 0

        with app.app_context():
            tid, ids = make('double_elimination', 4)
            firsts = Match.query.filter_by(tournament_id=tid, round_number=1).all()
            out = [m.team1_id for m in firsts]  # one team from each first-round match
        for t in out:
            authenticated_client.post(f'/admin/tournament/{tid}/team/{t}/withdraw')
        with app.app_context():
            for m in Match.query.filter_by(tournament_id=tid, is_completed=False).all():
                assert not (m.team1_id in out and m.team2_id in out)
            cur = current(tid)
            assert cur is not None and not ({cur.team1_id, cur.team2_id} & set(out))

    def test_withdraw_of_a_team_not_playing_now_leaves_the_live_match_alone(
            self, app, authenticated_client):
        with app.app_context():
            tid, ids = make('round_robin', 4)
            live = current(tid)
            out = next(t for t in ids if t not in (live.team1_id, live.team2_id))
            live_id = live.id
        tv = ipad(app, authenticated_client, tid)
        tv.emit('start_countdown', {'tournament_id': tid}, callback=True)
        tv.get_received()
        authenticated_client.post(f'/admin/tournament/{tid}/team/{out}/withdraw')
        events = [e['name'] for e in tv.get_received()]
        assert 'match_complete' not in events and 'bracket_update' in events
        with app.app_context():
            assert current(tid).id == live_id
            assert DisplayState.for_tournament(tid).timer_started_at is not None

    def test_reinstate(self, app, authenticated_client):
        with app.app_context():
            tid, ids = make('swiss', 4)
        authenticated_client.post(f'/admin/tournament/{tid}/team/{ids[0]}/withdraw')
        authenticated_client.post(f'/admin/tournament/{tid}/team/{ids[0]}/reinstate')
        with app.app_context():
            assert ids[0] not in withdrawn_team_ids(tid)


# ------------------------------------------------------------ playing next & status

def _play_through(tid, check):
    for _ in range(200):
        cur = current(tid)
        if cur is None:
            return
        check(tid, cur)
        cur.team1_score = 1
        complete_match_with_winner(cur, cur.team1_id)
        db.session.commit()


class TestPlayingNextAndStatus:
    @pytest.mark.parametrize('fmt,n', [('double_elimination', 6), ('double_elimination', 8),
                                       ('single_elimination', 5), ('round_robin', 5)])
    def test_playing_next_is_what_is_played_next(self, app, fmt, n):
        with app.app_context():
            tid, _ = make(fmt, n)
            promised = []

            def check(tid, cur):
                if promised and promised[-1] is not None:
                    assert promised[-1] == cur.id
                nxt = upcoming_match(tid, cur)
                promised.append(nxt.id if nxt else None)

            _play_through(tid, check)

    def test_display_state_uses_it(self, app, authenticated_client):
        with app.app_context():
            tid, _ = make('double_elimination', 6)
        authenticated_client.post('/api/display/mode', json={'mode': 'scoreboard', 'tournament_id': tid})
        with app.app_context():
            expected = upcoming_match(tid)
        state = authenticated_client.get(f'/api/display/state?tournament_id={tid}').get_json()
        assert (state.get('next_match') or {}).get('match_id') == (expected.id if expected else None)

    def test_next_match_endpoint_is_the_waiting_screen_match(self, app, authenticated_client):
        with app.app_context():
            tid, _ = make('round_robin', 4)
            cur = current(tid).id
        data = authenticated_client.get(f'/api/tournament/{tid}/next-match').get_json()
        assert data['next_match']['id'] == cur and data['next_match']['is_current'] is True

    def test_tournament_completed_and_reopened(self, app, authenticated_client):
        with app.app_context():
            tid, _ = make('single_elimination', 2)
            t = db.session.get(Tournament, tid)
            assert t.status == 'in_progress'  # generating the bracket starts it
            m = current(tid)
            complete_match_with_winner(m, m.team1_id)
            db.session.commit()
            assert t.status == 'completed' and t.current_phase == 'completed'
            mid, w = m.id, m.winner_id
        r = authenticated_client.post(f'/api/tournament/{tid}/undo-last', json={'match_id': mid, 'winner_id': w})
        assert r.status_code == 200
        with app.app_context():
            assert db.session.get(Tournament, tid).status == 'in_progress'


# ------------------------------------------------------------ TVs

class TestTvMoves:
    def _tv(self, tid=None):
        tv = TVSession(code='QQ8KJR', tournament_id=tid)
        db.session.add(tv)
        db.session.commit()

    def test_moving_a_tv_needs_force(self, app, authenticated_client):
        with app.app_context():
            a = Tournament(name='Swiss Open')
            b = Tournament(name='Mini Cup')
            db.session.add_all([a, b])
            db.session.commit()
            a_id, b_id = a.id, b.id
            self._tv(a_id)
        r = authenticated_client.post('/api/tv/QQ8KJR/control', json={'tournament_id': b_id})
        body = r.get_json()
        assert r.status_code == 409 and body['code'] == 'tv_in_use'
        assert body['current_tournament_id'] == a_id and body['current_tournament_name'] == 'Swiss Open'
        assert 'Swiss Open' in body['error']
        # Same tournament again is fine; force moves it
        assert authenticated_client.post('/api/tv/QQ8KJR/control', json={'tournament_id': a_id}).status_code == 200
        r = authenticated_client.post('/api/tv/QQ8KJR/control', json={'tournament_id': b_id, 'force': True})
        assert r.status_code == 200
        v = authenticated_client.post('/api/tv/validate', json={'codes': ['QQ8KJR'], 'tournament_id': a_id}).get_json()
        assert v['moved'] == ['QQ8KJR'] and v['moved_to'] == {'QQ8KJR': 'Mini Cup'}

    def test_sessions_online_comes_from_presence(self, app, authenticated_client):
        with app.app_context():
            self._tv()
        sessions = authenticated_client.get('/api/tv/sessions').get_json()
        assert sessions and sessions[0]['online'] is False
        tv = socketio.test_client(app)
        tv.emit('join_tv', {'code': 'QQ8KJR'})
        sessions = authenticated_client.get('/api/tv/sessions').get_json()
        assert sessions[0]['online'] is True
        tv.disconnect()


def _no_ids(answer):
    """A score answer without the team ids it also carries."""
    return {k: v for k, v in answer.items() if k not in ('team1_id', 'team2_id')}
