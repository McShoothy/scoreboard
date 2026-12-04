"""
Regression tests for the issues found by the independent event-readiness review.
"""
import random

import pytest
from sqlalchemy import event

from app import create_app, db, socketio
from app.brackets import complete_match_with_winner, generate_bracket
from app.models import DisplayState, Match, Team, Tournament, TVSession


def _make(n, fmt='single_elimination', global_teams=False):
    t = Tournament(name='R', format=fmt)
    db.session.add(t)
    db.session.commit()
    ids = []
    for i in range(n):
        team = Team(name=f'R{i}', player1='a', player2='b',
                    tournament_id=None if global_teams else t.id)
        db.session.add(team)
        db.session.commit()
        ids.append(team.id)
    generate_bracket(t.id, fmt, ids)
    return t.id, ids


def _current(tid):
    return Match.query.filter_by(tournament_id=tid, is_current=True).first()


# ------------------------------------------------- monitors can't take over

class TestMonitorPermissions:
    def test_anonymous_tv_session_cannot_change_displays(self, app, client):
        with app.app_context():
            tid, _ = _make(4)
        client.get(f'/display/live/{tid}')
        for body in ({'mode': 'message', 'custom_message': 'HACKED', 'tournament_id': tid},
                     {'mode': 'winner', 'tournament_id': tid},
                     {'mode': 'scoreboard', 'tournament_id': tid, 'theme': 'neon'}):
            assert client.post('/api/display/mode', json=body).status_code == 403, body
        # Without a tournament the request is rejected before anything else
        assert client.post('/api/display/mode', json={'mode': 'scoreboard'}).status_code == 400

    def test_tv_cannot_touch_another_tournament(self, app, client):
        with app.app_context():
            tid, _ = _make(4)
            other, _ = _make(4)
            DisplayState.for_tournament(other).mode = 'countdown'
            db.session.commit()
        client.get(f'/display/live/{tid}')
        r = client.post('/api/display/mode', json={'mode': 'scoreboard', 'tournament_id': other})
        assert r.status_code == 403

    def test_tv_finishes_its_own_countdown(self, app, authenticated_client):
        client = app.test_client()  # the monitor: a separate, anonymous browser
        with app.app_context():
            tid, _ = _make(4)
        authenticated_client.post('/api/display/mode', json={'mode': 'countdown', 'tournament_id': tid})
        client.get(f'/display/live/{tid}')
        r = client.post('/api/display/mode', json={'mode': 'scoreboard', 'tournament_id': tid})
        assert r.status_code == 200 and r.get_json()['mode'] == 'scoreboard'

    def test_tv_cannot_override_a_mode_the_operator_chose(self, app, authenticated_client):
        client = app.test_client()  # the monitor: a separate, anonymous browser
        with app.app_context():
            tid, _ = _make(4)
        authenticated_client.post('/api/display/mode', json={'mode': 'bracket', 'tournament_id': tid})
        client.get(f'/display/live/{tid}')
        assert client.post('/api/display/mode', json={'mode': 'scoreboard', 'tournament_id': tid}) \
            .get_json()['mode'] == 'bracket'


# ------------------------------------------------- monitor "time's up" reaches the iPad

class TestWinnerPending:
    def _setup(self, app, client):
        from datetime import timedelta
        from app.models import utc_now
        with app.app_context():
            tid, _ = _make(4)
            m = _current(tid)
            m.team1_score = 3
            # The match clock has run out (winner prompts need that)
            state = DisplayState.for_tournament(tid)
            state.timer_started_at = utc_now() - timedelta(seconds=100)
            state.timer_duration = 90
            db.session.commit()
            info = (tid, m.id, m.team1_id)
        client.get(f'/display/live/{tid}')
        return info

    def _ipad(self, app, tid):
        ipad = socketio.test_client(app)
        ipad.emit('join_tournament', {'tournament_id': tid})
        ipad.get_received()
        return ipad

    def test_monitor_can_send_winner_pending(self, app, client):
        tid, mid, t1 = self._setup(app, client)
        tv = socketio.test_client(app, flask_test_client=client)
        ipad = self._ipad(app, tid)
        tv.emit('winner_pending', {'match_id': mid, 'winner_id': t1, 'team1_score': 99,
                                   'team2_score': 0, 'winner_name': 'spoof'})
        got = [e['args'][0] for e in ipad.get_received() if e['name'] == 'winner_pending']
        assert got and got[0]['tournament_id'] == tid
        assert got[0]['team1_score'] == 3, 'scores must come from the database'
        assert got[0]['winner_name'] != 'spoof'

    def test_random_visitor_without_tv_session_ignored(self, app, client):
        tid, mid, t1 = self._setup(app, client)
        stranger = socketio.test_client(app)
        ipad = self._ipad(app, tid)
        stranger.emit('winner_pending', {'match_id': mid, 'winner_id': t1})
        assert not [e for e in ipad.get_received() if e['name'] == 'winner_pending']

    @pytest.mark.parametrize('payload', [None, {}, {'match_id': 'x'}, {'match_id': 99999, 'winner_id': 1}])
    def test_bad_payloads(self, app, client, payload):
        self._setup(app, client)
        tv = socketio.test_client(app, flask_test_client=client)
        tv.emit('winner_pending', payload)
        assert tv.is_connected()

    def test_monitor_winner_id_is_ignored(self, app, client):
        # The winner is whoever leads in the database, whatever the monitor says
        tid, mid, t1 = self._setup(app, client)
        tv = socketio.test_client(app, flask_test_client=client)
        ipad = self._ipad(app, tid)
        tv.emit('winner_pending', {'match_id': mid, 'winner_id': 424242})
        got = [e['args'][0] for e in ipad.get_received() if e['name'] == 'winner_pending']
        assert len(got) == 1 and got[0]['winner_id'] == t1


# ------------------------------------------------- server-side match clock

class TestMatchClock:
    def test_countdown_records_clock_and_completion_clears_it(self, app, authenticated_client):
        with app.app_context():
            tid, _ = _make(4)
        ipad = socketio.test_client(app, flask_test_client=authenticated_client)
        ipad.emit('start_countdown', {'tournament_id': tid, 'timer_duration': 90})
        s = authenticated_client.get(f'/api/display/state?tournament_id={tid}').get_json()
        assert s['timer_duration'] == 90 and s['timer_started_at'] and s['server_time']
        with app.app_context():
            m = _current(tid)
            mid, winner = m.id, m.team1_id
        authenticated_client.post(f'/api/match/{mid}/complete', json={'winner_id': winner})
        s = authenticated_client.get(f'/api/display/state?tournament_id={tid}').get_json()
        assert s['timer_started_at'] is None

    @pytest.mark.parametrize('bad', [None, {}, {'tournament_id': 'x'}, {'tournament_id': 99999},
                                     {'tournament_id': 1, 'timer_duration': 'abc'}])
    def test_bad_countdown_payloads(self, app, authenticated_client, bad):
        ipad = socketio.test_client(app, flask_test_client=authenticated_client)
        ipad.emit('start_countdown', bad)
        assert ipad.is_connected()

    def test_anonymous_cannot_start_countdown(self, app, client):
        with app.app_context():
            tid, _ = _make(4)
        anon = socketio.test_client(app, flask_test_client=client)
        monitor = socketio.test_client(app)
        anon.emit('start_countdown', {'tournament_id': tid})
        assert not [e for e in monitor.get_received() if e['name'] == 'start_countdown']


# ------------------------------------------------- admin editor with global teams

def test_match_editor_lists_global_teams(app, authenticated_client):
    with app.app_context():
        tid, ids = _make(4, global_teams=True)
        m = _current(tid)
        mid, t1, t2 = m.id, m.team1_id, m.team2_id
    html = authenticated_client.get(f'/admin/tournaments/{tid}').get_data(as_text=True)
    assert f'value="{t1}"' in html and f'value="{t2}"' in html
    authenticated_client.post(f'/admin/match/{mid}/edit', data={
        'team1_id': str(t1), 'team2_id': str(t2), 'action': 'set_current'})
    with app.app_context():
        m = db.session.get(Match, mid)
        assert (m.team1_id, m.team2_id) == (t1, t2)


# ------------------------------------------------- grand final undo doesn't stall

def test_undo_grand_final_after_reset_triggered(app, authenticated_client):
    with app.app_context():
        tid, ids = _make(4, 'double_elimination')
        while True:
            m = _current(tid)
            if m.match_type == 'finals':
                break
            complete_match_with_winner(m, m.team1_id)
            db.session.commit()
        gf_id, lb_champ = m.id, m.team2_id
        complete_match_with_winner(m, lb_champ)   # forces the reset match
        db.session.commit()
        assert _current(tid).match_type == 'finals_reset'
        gf = db.session.get(Match, gf_id)
        t1, t2 = gf.team1_id, gf.team2_id
    authenticated_client.post(f'/admin/match/{gf_id}/edit', data={
        'team1_id': str(t1), 'team2_id': str(t2), 'action': 'reset'})
    with app.app_context():
        cur = Match.query.filter_by(tournament_id=tid, is_current=True).all()
        assert len(cur) == 1 and cur[0].id == gf_id, 'tournament stalled on an empty reset match'


# ------------------------------------------------- next-match labels on monitors

def test_next_match_has_readable_round_label(app, authenticated_client):
    with app.app_context():
        tid, _ = _make(6, 'double_elimination')
    monitor = socketio.test_client(app)
    for _ in range(4):
        with app.app_context():
            m = _current(tid)
            mid, w = m.id, m.team1_id
        authenticated_client.post(f'/api/match/{mid}/complete', json={'winner_id': w})
    labels = [e['args'][0]['next_match']['round_label'] for e in monitor.get_received()
              if e['name'] == 'match_complete' and e['args'][0]['next_match']]
    assert labels and all(not any(ch.isdigit() and len(l.split()[-1]) == 3 for ch in l) for l in labels)
    assert all(l.split()[0] in ('Winners', 'Losers', 'Grand') for l in labels), labels


# ------------------------------------------------- TV discovery per tournament

def test_tv_discovery_filters_by_tournament(app, authenticated_client):
    from app.models import utc_now
    with app.app_context():
        a, _ = _make(2)
        b, _ = _make(2)
        db.session.add_all([TVSession(code='AAAAAA', tournament_id=a, last_seen=utc_now()),
                            TVSession(code='BBBBBB', tournament_id=b, last_seen=utc_now()),
                            TVSession(code='CCCCCC', tournament_id=None, last_seen=utc_now())])
        db.session.commit()
    codes = {s['code'] for s in authenticated_client.get(f'/api/tv/sessions?tournament_id={a}').get_json()}
    assert codes == {'AAAAAA', 'CCCCCC'}


# ------------------------------------------------- stored XSS via registration

def test_registration_name_cannot_inject_into_admin_handlers(app, client, authenticated_client):
    with app.app_context():
        t = Tournament(name='X', registration_code='XSS001')
        db.session.add(t)
        db.session.commit()
        tid = t.id
    evil = "x');alert(1)//"
    assert client.post('/api/register/team', json={'code': 'XSS001', 'team_name': evil}).status_code == 200
    html = authenticated_client.get(f'/admin/tournament/{tid}/registrations').get_data(as_text=True)
    assert "x&#39;);alert(1)//')" not in html
    assert 'data-team-name="x&#39;);alert(1)//"' in html


# ------------------------------------------------- foreign keys (Postgres behaviour)

@pytest.fixture
def fk_app():
    from tests.conftest import TestConfig
    app = create_app(TestConfig)
    with app.app_context():
        @event.listens_for(db.engine, 'connect')
        def _fk_on(dbapi_conn, _):
            dbapi_conn.execute('PRAGMA foreign_keys=ON')
        db.engine.dispose()
        db.drop_all()
        db.create_all()
        from app.models import Admin
        admin = Admin(username='fk')
        admin.set_password('password123')
        db.session.add(admin)
        db.session.commit()
        yield app
        db.session.remove()
        db.drop_all()


def _login(app):
    c = app.test_client()
    with c.session_transaction() as s:
        s['admin_id'] = 1
    return c


def test_delete_tournament_with_winner_on_display(fk_app):
    c = _login(fk_app)
    with fk_app.app_context():
        assert db.session.execute(db.text('PRAGMA foreign_keys')).scalar() == 1
        t = Tournament(name='FK', format='double_elimination')
        db.session.add(t)
        db.session.commit()
        ids = []
        for i in range(5):
            team = Team(name=f'F{i}', player1='a', player2='b', tournament_id=t.id)
            db.session.add(team)
            db.session.commit()
            ids.append(team.id)
        generate_bracket(t.id, 'double_elimination', ids)
        rng = random.Random(1)
        for _ in range(3):
            m = _current(t.id)
            complete_match_with_winner(m, rng.choice([m.team1_id, m.team2_id]))
            db.session.commit()
        tid = t.id
    c.post('/api/display/mode', json={'mode': 'winner', 'tournament_id': tid, 'winner_team_id': ids[0]})
    r = c.post(f'/admin/tournaments/{tid}/delete', data={'confirm_name': 'FK'})
    assert r.status_code == 302
    with fk_app.app_context():
        assert db.session.get(Tournament, tid) is None
        assert Match.query.count() == 0 and Team.query.count() == 0


def test_remove_registered_team_after_bracket_refused(fk_app):
    c = _login(fk_app)
    with fk_app.app_context():
        t = Tournament(name='FK2')
        db.session.add(t)
        db.session.commit()
        ids = []
        for i in range(4):
            team = Team(name=f'G{i}', player1='a', player2='b', tournament_id=t.id)
            db.session.add(team)
            db.session.commit()
            ids.append(team.id)
        generate_bracket(t.id, 'single_elimination', ids)
        tid = t.id
    r = c.post(f'/admin/tournament/{tid}/team/{ids[0]}/reject')
    assert r.status_code == 400
    with fk_app.app_context():
        assert db.session.get(Team, ids[0]) is not None


# ------------------------------------------------- round robin + playoffs needs 4

def test_rr_playoffs_needs_four_teams(app, authenticated_client):
    with app.app_context():
        ids = []
        for i in range(3):
            t = Team(name=f'P{i}', player1='a', player2='b')
            db.session.add(t)
            db.session.commit()
            ids.append(str(t.id))
        reg = Tournament(name='Small', format='round_robin_playoffs', min_teams=2)
        db.session.add(reg)
        db.session.commit()
        for i in range(3):
            db.session.add(Team(name=f'Q{i}', player1='a', player2='b', tournament_id=reg.id))
        db.session.commit()
        reg_id = reg.id
    authenticated_client.post('/admin/tournaments', data={
        'name': 'TooSmall', 'registration_mode': 'manual', 'format': 'round_robin_playoffs', 'teams': ids})
    assert authenticated_client.post(f'/admin/tournament/{reg_id}/start').status_code == 400
    with app.app_context():
        assert Tournament.query.filter_by(name='TooSmall').count() == 0


def test_refresh_display_handler(app, authenticated_client):
    ipad = socketio.test_client(app, flask_test_client=authenticated_client)
    monitor = socketio.test_client(app)
    ipad.emit('refresh_display', {'tournament_id': 1})
    got = [e for e in monitor.get_received() if e['name'] == 'refresh_display']
    assert got and got[0]['args'][0]['tournament_id'] == 1


def test_session_cookie_samesite(app):
    from config import Config
    assert Config.SESSION_COOKIE_SAMESITE == 'Lax' and Config.SESSION_COOKIE_HTTPONLY
    app.config['SESSION_COOKIE_SAMESITE'] = Config.SESSION_COOKIE_SAMESITE
    r = app.test_client().post('/login', data={'username': 'testadmin', 'password': 'testpassword'})
    cookie = r.headers.get('Set-Cookie', '')
    assert 'SameSite=Lax' in cookie and 'HttpOnly' in cookie


def test_empty_slots_not_shown_as_winners(app, authenticated_client):
    """An unplayed match with TBD slots has winner_id None == team_id None;
    it must not get a trophy or the winner colour."""
    with app.app_context():
        tid, _ = _make(8)
    for url in (f'/display/bracket/{tid}', f'/display/tournament/{tid}'):
        html = authenticated_client.get(url).get_data(as_text=True)
        assert 'trophy-fill trophy' not in html and 'class="team winner"' not in html, url
        assert 'team-row winner' not in html, url
    html = authenticated_client.get(f'/admin/tournaments/{tid}').get_data(as_text=True)
    assert 'text-success">' not in html.replace('py-1 text-success', 'XX') or 'py-1 text-success' not in html
