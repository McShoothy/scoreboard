"""
Event-readiness edge cases: API input validation, auth, scoping, real-time
broadcasts (via Socket.IO test clients), registration rules and admin flows.
"""
import pytest

from app import db, socketio
from app.brackets import create_single_elimination_bracket
from app.models import APIToken, DisplayState, Match, Team, Tournament, TVSession


def bearer(raw):
    return {'Authorization': f'Bearer {raw}'}


def make_tournament(n_teams=4, fmt='single_elimination', code=None, **kw):
    t = Tournament(name='Edge', format=fmt, registration_code=code, **kw)
    db.session.add(t)
    db.session.commit()
    ids = []
    for i in range(n_teams):
        team = Team(name=f'E{i}', player1='a', player2='b', tournament_id=t.id)
        db.session.add(team)
        db.session.commit()
        ids.append(team.id)
    return t.id, ids


@pytest.fixture
def bracket(app):
    with app.app_context():
        tid, ids = make_tournament(4)
        create_single_elimination_bracket(tid, ids)
        cur = Match.query.filter_by(tournament_id=tid, is_current=True).one()
        return {'tid': tid, 'ids': ids, 'mid': cur.id, 't1': cur.team1_id, 't2': cur.team2_id}


@pytest.fixture
def token(app):
    with app.app_context():
        tok, raw = APIToken.create_token('edge', admin_id=1)
        db.session.add(tok)
        db.session.commit()
        return raw


def sio_client(app, flask_client=None):
    return socketio.test_client(app, flask_test_client=flask_client)


def events(client, name):
    return [e['args'][0] for e in client.get_received() if e['name'] == name]


# =============================================================== scores

class TestScoreValidation:
    @pytest.mark.parametrize('bad', ['abc', -1, 10000, 1.5, True, None, [], {}])
    def test_internal_score_rejects(self, authenticated_client, bracket, bad):
        r = authenticated_client.post(f'/api/match/{bracket["mid"]}/score', json={'team1_score': bad})
        assert r.status_code == 400

    @pytest.mark.parametrize('good,expected', [(0, 0), ('7', 7), (9999, 9999), (3.0, 3)])
    def test_internal_score_accepts(self, authenticated_client, bracket, good, expected):
        r = authenticated_client.post(f'/api/match/{bracket["mid"]}/score', json={'team1_score': good})
        assert r.status_code == 200 and r.get_json()['team1_score'] == expected

    @pytest.mark.parametrize('bad', ['abc', -5, 10**12, False])
    def test_external_score_rejects(self, client, bracket, token, bad):
        r = client.post(f'/ext/v1/match/{bracket["mid"]}/score', json={'team2_score': bad},
                        headers=bearer(token))
        assert r.status_code == 400

    def test_score_without_body(self, authenticated_client, client, bracket, token):
        assert authenticated_client.post(f'/api/match/{bracket["mid"]}/score').status_code == 200
        assert client.post(f'/ext/v1/match/{bracket["mid"]}/score', headers=bearer(token),
                           data='not json').status_code == 200

    def test_add_point_bad_team(self, client, bracket, token):
        for bad in (0, 3, '1', None):
            r = client.post(f'/ext/v1/match/{bracket["mid"]}/add-point', json={'team': bad},
                            headers=bearer(token))
            assert r.status_code == 400

    def test_add_point_on_match_without_teams(self, app, client, bracket, token):
        with app.app_context():
            final = Match.query.filter_by(tournament_id=bracket['tid'], round_number=2).one()
            fid = final.id
        r = client.post(f'/ext/v1/match/{fid}/add-point', json={'team': 1}, headers=bearer(token))
        assert r.status_code == 400

    def test_unknown_match_ids(self, authenticated_client, client, token):
        assert authenticated_client.post('/api/match/99999/score', json={}).status_code == 404
        assert authenticated_client.post('/api/match/99999/complete', json={}).status_code == 404
        assert client.post('/ext/v1/match/99999/score', json={}, headers=bearer(token)).status_code == 404
        assert client.get('/ext/v1/match/99999', headers=bearer(token)).status_code == 404


# =============================================================== completion

class TestCompletion:
    def test_internal_complete_paths(self, authenticated_client, bracket):
        url = f'/api/match/{bracket["mid"]}/complete'
        assert authenticated_client.post(url).status_code == 400                       # no body
        assert authenticated_client.post(url, json={'winner_id': 'x'}).status_code == 400
        assert authenticated_client.post(url, json={'winner_id': str(bracket['t1'])}).status_code == 200
        assert authenticated_client.post(url, json={'winner_id': bracket['t1']}).status_code == 400  # twice

    def test_external_set_winner_tie_and_force(self, client, bracket, token):
        url = f'/ext/v1/match/{bracket["mid"]}/set-winner'
        r = client.post(url, headers=bearer(token))            # 0-0 tie, empty body
        assert r.status_code == 400 and 'tied' in r.get_json()['error']
        r = client.post(url, json={'force_team': 2}, headers=bearer(token))
        assert r.status_code == 200 and r.get_json()['winner_id'] == bracket['t2']

    def test_external_set_winner_by_score(self, client, bracket, token):
        client.post(f'/ext/v1/match/{bracket["mid"]}/score', json={'team1_score': 5, 'team2_score': 2},
                    headers=bearer(token))
        r = client.post(f'/ext/v1/match/{bracket["mid"]}/set-winner', json={}, headers=bearer(token))
        assert r.get_json()['winner_id'] == bracket['t1']

    def test_external_complete_validation(self, client, bracket, token):
        url = f'/ext/v1/match/{bracket["mid"]}/complete'
        assert client.post(url, json={}, headers=bearer(token)).status_code == 400
        assert client.post(url, json={'winner_id': 'abc'}, headers=bearer(token)).status_code == 400
        assert client.post(url, json={'winner_id': 999}, headers=bearer(token)).status_code == 400
        assert client.post(url, json={'winner_id': bracket['t2']}, headers=bearer(token)).status_code == 200
        assert client.post(url, json={'winner_id': bracket['t2']}, headers=bearer(token)).status_code == 400

    def test_completed_match_is_frozen_for_external_api(self, client, bracket, token):
        client.post(f'/ext/v1/match/{bracket["mid"]}/complete', json={'winner_id': bracket['t1']},
                    headers=bearer(token))
        for path, body in (('score', {'team1_score': 1}), ('add-point', {'team': 1}), ('set-winner', {})):
            r = client.post(f'/ext/v1/match/{bracket["mid"]}/{path}', json=body, headers=bearer(token))
            assert r.status_code == 400, path

    def test_swap_and_set_current_refused_on_completed(self, authenticated_client, bracket):
        authenticated_client.post(f'/api/match/{bracket["mid"]}/complete', json={'winner_id': bracket['t1']})
        assert authenticated_client.post(f'/api/match/{bracket["mid"]}/swap-teams').status_code == 400
        assert authenticated_client.post(f'/api/match/{bracket["mid"]}/set-current').status_code == 400

    def test_set_current_refused_without_teams(self, app, authenticated_client, bracket):
        with app.app_context():
            fid = Match.query.filter_by(tournament_id=bracket['tid'], round_number=2).one().id
        assert authenticated_client.post(f'/api/match/{fid}/set-current').status_code == 400

    def test_set_current_keeps_single_current(self, app, authenticated_client, bracket):
        with app.app_context():
            other = Match.query.filter(Match.tournament_id == bracket['tid'], Match.round_number == 1,
                                       Match.id != bracket['mid']).one().id
        assert authenticated_client.post(f'/api/match/{other}/set-current').status_code == 200
        with app.app_context():
            cur = Match.query.filter_by(tournament_id=bracket['tid'], is_current=True).all()
            assert [m.id for m in cur] == [other]

    def test_swap_teams_swaps_scores_too(self, authenticated_client, bracket):
        authenticated_client.post(f'/api/match/{bracket["mid"]}/score', json={'team1_score': 4, 'team2_score': 1})
        r = authenticated_client.post(f'/api/match/{bracket["mid"]}/swap-teams').get_json()
        assert r['team1']['id'] == bracket['t2'] and r['team1_score'] == 1 and r['team2_score'] == 4


# =============================================================== auth

class TestAuth:
    @pytest.mark.parametrize('method,url', [
        ('post', '/api/match/1/score'), ('post', '/api/match/1/complete'),
        ('post', '/api/match/1/swap-teams'), ('post', '/api/match/1/set-current'),
        ('post', '/api/tournament/1/timer'), ('post', '/api/display/mode'),
        ('get', '/api/match/1'), ('get', '/api/tournament/1/bracket'),
        ('post', '/api/test/generate-brackets'),
    ])
    def test_internal_api_requires_login(self, client, method, url):
        assert getattr(client, method)(url, json={}).status_code == 401

    @pytest.mark.parametrize('url', ['/admin/', '/admin/teams', '/admin/tournaments', '/admin/users',
                                     '/admin/api-tokens', '/input/', '/input/tournament/1'])
    def test_pages_redirect_to_login(self, client, url):
        r = client.get(url)
        assert r.status_code == 302 and '/login' in r.headers['Location']

    def test_tv_session_can_set_display_mode(self, app, client, bracket):
        client.get(f'/display/live/{bracket["tid"]}')  # creates a TV session in this browser
        r = client.post('/api/display/mode', json={'mode': 'scoreboard', 'tournament_id': bracket['tid']})
        assert r.status_code == 200

    def test_tv_session_cannot_score(self, client, bracket):
        client.get(f'/display/live/{bracket["tid"]}')
        assert client.post(f'/api/match/{bracket["mid"]}/score', json={'team1_score': 9}).status_code == 401

    @pytest.mark.parametrize('header', ['', 'Bearer', 'Bearer ', 'Basic abc', 'Bearer nope', 'bearer x'])
    def test_bad_auth_headers(self, client, bracket, header):
        r = client.get(f'/ext/v1/tournament/{bracket["tid"]}', headers={'Authorization': header})
        assert r.status_code == 401

    def test_revoked_token(self, app, client, bracket, token):
        with app.app_context():
            APIToken.query.update({'is_active': False})
            db.session.commit()
        assert client.get(f'/ext/v1/tournament/{bracket["tid"]}', headers=bearer(token)).status_code == 401

    def test_missing_scope(self, app, client, bracket):
        with app.app_context():
            tok, raw = APIToken.create_token('ro', admin_id=1, permissions=['tournament:read'])
            db.session.add(tok)
            db.session.commit()
        r = client.post(f'/ext/v1/match/{bracket["mid"]}/score', json={'team1_score': 1}, headers=bearer(raw))
        assert r.status_code == 403

    def test_legacy_python_repr_permissions_still_parse(self, app, client, bracket):
        with app.app_context():
            tok, raw = APIToken.create_token('old', admin_id=1)
            tok.permissions = "['tournament:read', 'match:read']"
            db.session.add(tok)
            db.session.commit()
        assert client.get(f'/ext/v1/tournament/{bracket["tid"]}', headers=bearer(raw)).status_code == 200

    def test_scoped_token_display_and_countdown(self, app, client, bracket):
        with app.app_context():
            other_tid, _ = make_tournament(2)
            tok, raw = APIToken.create_token('scoped', admin_id=1, tournament_id=bracket['tid'])
            db.session.add(tok)
            db.session.commit()
        h = bearer(raw)
        # Without tournament_id a scoped token means its own tournament
        assert client.post('/ext/v1/display/mode', json={'mode': 'bracket'}, headers=h).status_code == 200
        assert client.post('/ext/v1/display/mode', json={'mode': 'bracket', 'tournament_id': other_tid},
                           headers=h).status_code == 403
        assert client.post('/ext/v1/display/mode', json={'mode': 'bracket', 'tournament_id': bracket['tid']},
                           headers=h).status_code == 200
        assert client.post('/ext/v1/countdown/start', json={'tournament_id': other_tid},
                           headers=h).status_code == 403
        assert client.post('/ext/v1/countdown/start', json={'tournament_id': bracket['tid']},
                           headers=h).status_code == 200

    def test_open_redirect_blocked(self, client):
        for target in ('https://evil.com', '//evil.com', '/\\evil.com', 'javascript:alert(1)'):
            r = client.post(f'/login?next={target}', data={'username': 'testadmin', 'password': 'testpassword'})
            assert r.status_code == 302
            assert 'evil' not in r.headers['Location'] and 'javascript' not in r.headers['Location']
            client.get('/logout')

    def test_login_redirects_to_next(self, client):
        r = client.get('/admin/users')
        nxt = r.headers['Location'].split('next=')[1]
        r = client.post(f'/login?next={nxt}', data={'username': 'testadmin', 'password': 'testpassword'})
        assert r.headers['Location'].endswith('/admin/users')

    def test_wrong_password_and_inactive_user(self, app, client):
        assert 'admin_id' not in self._login(client, 'testadmin', 'wrong')
        with app.app_context():
            from app.models import Admin
            Admin.query.filter_by(username='testadmin').update({'is_active': False})
            db.session.commit()
        assert 'admin_id' not in self._login(client, 'testadmin', 'testpassword')

    @staticmethod
    def _login(client, user, pw):
        client.post('/login', data={'username': user, 'password': pw})
        with client.session_transaction() as s:
            return dict(s)


# =============================================================== real-time

class TestRealtime:
    def test_score_update_reaches_monitors_with_tournament(self, app, authenticated_client, bracket):
        monitor = sio_client(app)
        authenticated_client.post(f'/api/match/{bracket["mid"]}/score', json={'team1_score': 2})
        got = events(monitor, 'score_update')
        assert got and got[-1] == {'match_id': bracket['mid'], 'tournament_id': bracket['tid'],
                                   'team1_score': 2, 'team2_score': 0}

    def test_ipad_socket_score_broadcasts_to_all_monitors(self, app, authenticated_client, bracket):
        ipad = sio_client(app, authenticated_client)
        monitors = [sio_client(app) for _ in range(3)]
        ipad.emit('update_score', {'match_id': bracket['mid'], 'team1_score': 3, 'team2_score': 1})
        for m in monitors:
            got = events(m, 'score_update')
            assert got and got[-1]['team1_score'] == 3 and got[-1]['tournament_id'] == bracket['tid']
        with app.app_context():
            assert db.session.get(Match, bracket['mid']).team1_score == 3

    def test_unauthenticated_socket_score_ignored(self, app, client, bracket):
        anon = sio_client(app, client)
        monitor = sio_client(app)
        anon.emit('update_score', {'match_id': bracket['mid'], 'team1_score': 50})
        assert not events(monitor, 'score_update')
        with app.app_context():
            assert db.session.get(Match, bracket['mid']).team1_score == 0

    @pytest.mark.parametrize('payload', [None, {}, {'match_id': 'x'}, {'match_id': 99999},
                                         {'match_id': 1, 'team1_score': 'abc'},
                                         {'match_id': 1, 'team1_score': -3}])
    def test_bad_socket_payloads_do_not_crash(self, app, authenticated_client, bracket, payload):
        ipad = sio_client(app, authenticated_client)
        ipad.emit('update_score', payload)
        ipad.emit('join_tournament', payload)
        assert ipad.is_connected()

    def test_complete_broadcasts_winner_and_next_match(self, app, authenticated_client, bracket):
        monitor = sio_client(app)
        authenticated_client.post(f'/api/match/{bracket["mid"]}/complete', json={'winner_id': bracket['t1']})
        done = events(monitor, 'match_complete')
        assert done and done[-1]['winner']['id'] == bracket['t1']
        assert done[-1]['tournament_id'] == bracket['tid']
        nxt = done[-1]['next_match']
        assert nxt and nxt['team1'] and nxt['team2'], 'monitor needs the next pairing'

    def test_external_api_complete_sends_same_payload(self, app, client, bracket, token):
        monitor = sio_client(app)
        client.post(f'/ext/v1/match/{bracket["mid"]}/complete', json={'winner_id': bracket['t2']},
                    headers=bearer(token))
        done = events(monitor, 'match_complete')
        assert done and done[-1]['next_match'] and done[-1]['source'] == 'external_api'

    def test_admin_edit_broadcasts(self, app, authenticated_client, bracket):
        monitor = sio_client(app)
        authenticated_client.post(f'/admin/match/{bracket["mid"]}/edit',
                                  data={'team1_score': '6', 'team2_score': '2', 'action': 'mark_complete',
                                        'winner_id': str(bracket['t1']),
                                        'team1_id': str(bracket['t1']), 'team2_id': str(bracket['t2'])})
        received = monitor.get_received()
        names = [e['name'] for e in received]
        assert 'match_complete' in names and 'bracket_update' in names

    def test_display_mode_broadcast_is_per_tournament(self, app, authenticated_client, bracket):
        with app.app_context():
            other_tid, _ = make_tournament(2)
        monitor = sio_client(app)
        authenticated_client.post('/api/display/mode', json={'mode': 'message', 'custom_message': 'hi',
                                                             'tournament_id': bracket['tid']})
        authenticated_client.post('/api/display/mode', json={'mode': 'bracket', 'tournament_id': other_tid})
        updates = events(monitor, 'display_update')
        assert [u['tournament_id'] for u in updates] == [bracket['tid'], other_tid]
        a = authenticated_client.get(f'/api/display/state?tournament_id={bracket["tid"]}').get_json()
        b = authenticated_client.get(f'/api/display/state?tournament_id={other_tid}').get_json()
        assert a['mode'] == 'message' and a['custom_message'] == 'hi' and b['mode'] == 'bracket'

    def test_display_state_includes_current_match(self, authenticated_client, bracket):
        authenticated_client.post('/api/display/mode', json={'mode': 'scoreboard', 'tournament_id': bracket['tid']})
        s = authenticated_client.get(f'/api/display/state?tournament_id={bracket["tid"]}').get_json()
        assert s['current_match']['id'] == bracket['mid']

    def test_winner_and_theme_are_persisted(self, authenticated_client, bracket):
        authenticated_client.post('/api/display/mode', json={'mode': 'winner', 'tournament_id': bracket['tid'],
                                                             'winner_team_id': bracket['t1']})
        authenticated_client.post('/api/display/theme', json={'theme': 'neon', 'tournament_id': bracket['tid']})
        s = authenticated_client.get(f'/api/display/state?tournament_id={bracket["tid"]}').get_json()
        assert s['winner_team']['id'] == bracket['t1'] and s['theme'] == 'neon'
        assert '#ff00ff' in s['theme_css']

    def test_invalid_theme_rejected(self, authenticated_client):
        assert authenticated_client.post('/api/display/theme', json={'theme': 'nope'}).status_code == 400
        assert authenticated_client.post('/api/display/theme', json={}).status_code == 400

    def test_display_mode_unknown_tournament(self, authenticated_client):
        r = authenticated_client.post('/api/display/mode', json={'mode': 'bracket', 'tournament_id': 99999})
        assert r.status_code == 404

    def test_countdown_broadcast(self, app, client, bracket, token):
        monitor = sio_client(app)
        r = client.post('/ext/v1/countdown/start', json={'tournament_id': bracket['tid']}, headers=bearer(token))
        assert r.status_code == 200
        got = events(monitor, 'start_countdown')
        assert got and got[-1]['tournament_id'] == bracket['tid'] and got[-1]['timer_duration'] == 150

    def test_swap_sends_current_match_changed(self, app, authenticated_client, bracket):
        monitor = sio_client(app)
        authenticated_client.post(f'/api/match/{bracket["mid"]}/swap-teams')
        assert events(monitor, 'current_match_changed')


# =============================================================== registration

class TestRegistration:
    @pytest.fixture
    def open_t(self, app):
        with app.app_context():
            t = Tournament(name='Open', registration_code='OPEN01', max_teams=3)
            db.session.add(t)
            db.session.commit()
            return t.id

    def reg(self, client, **kw):
        body = {'code': 'OPEN01', 'team_name': 'Bots', 'player1': 'A', 'player2': 'B', **kw}
        return client.post('/api/register/team', json=body)

    def test_unicode_and_punctuation_kept_verbatim(self, app, client, open_t):
        r = self.reg(client, team_name="R&D <Bots>", player1="O'Brien", player2='Zoë 🤖')
        assert r.status_code == 200, r.get_json()
        team = r.get_json()['team']
        assert team['name'] == 'R&D <Bots>' and team['player1'] == "O'Brien" and team['player2'] == 'Zoë 🤖'

    def test_names_are_escaped_on_pages(self, app, client, open_t):
        self.reg(client, team_name='<script>x</script>')
        html = client.get('/register/tournament/OPEN01').get_data(as_text=True)
        assert '<script>x</script>' not in html and '&lt;script&gt;' in html

    def test_whitespace_and_control_chars(self, client, open_t):
        assert self.reg(client, team_name='   ').status_code == 400
        r = self.reg(client, team_name='  Big \t  Bots\x00 ')
        assert r.get_json()['team']['name'] == 'Big Bots'

    def test_length_limits(self, client, open_t):
        assert self.reg(client, team_name='x' * 21).status_code == 400
        assert self.reg(client, team_name='x' * 20).status_code == 200
        assert self.reg(client, team_name='y', player1='p' * 31).status_code == 400

    def test_duplicate_names_case_insensitive(self, client, open_t):
        assert self.reg(client, team_name='Bots').status_code == 200
        assert self.reg(client, team_name='BOTS').status_code == 400
        assert self.reg(client, team_name=' bots ').status_code == 400

    def test_capacity_and_closing(self, app, client, open_t):
        for i in range(3):
            assert self.reg(client, team_name=f'T{i}').status_code == 200
        r = self.reg(client, team_name='Late')
        assert r.status_code == 400 and 'full' in r.get_json()['error']

    def test_closed_or_started(self, app, client, open_t):
        with app.app_context():
            t = db.session.get(Tournament, open_t)
            t.registration_open = False
            db.session.commit()
        assert 'closed' in self.reg(client).get_json()['error']
        with app.app_context():
            t = db.session.get(Tournament, open_t)
            t.registration_open, t.status = True, 'in_progress'
            db.session.commit()
        assert 'started' in self.reg(client).get_json()['error']

    def test_bad_codes(self, client, open_t):
        for code in ('', 'NOPE', None, 123):
            r = client.post('/api/register/team', json={'code': code, 'team_name': 'x', 'player1': 'a', 'player2': 'b'})
            assert r.status_code == 400
        assert client.post('/api/register/team').status_code == 400

    def test_email_rules(self, app, client, open_t):
        with app.app_context():
            db.session.get(Tournament, open_t).require_email = True
            db.session.commit()
        assert self.reg(client).status_code == 400
        assert self.reg(client, email='not-an-email').status_code == 400
        assert self.reg(client, email='team@example.com').status_code == 200

    def test_players_optional_unless_required(self, app, client, open_t):
        assert self.reg(client, team_name='Solo', player1='', player2='').status_code == 200
        with app.app_context():
            db.session.get(Tournament, open_t).require_player_names = True
            db.session.commit()
        assert self.reg(client, team_name='Solo2', player1='', player2='').status_code == 400

    def test_html_form_registration_flow(self, client, open_t):
        r = client.post('/register/team', data={'tournament_code': 'open01', 'team_name': 'Form Bots',
                                                'player1': 'a', 'player2': 'b'})
        assert r.status_code == 302 and '/register/success/' in r.headers['Location']
        r = client.post('/register/team', data={'tournament_code': 'OPEN01', 'team_name': 'form bots'})
        assert r.status_code == 302 and '/register/tournament/' in r.headers['Location']

    def test_confirmation_required(self, app, client, open_t):
        with app.app_context():
            db.session.get(Tournament, open_t).require_confirmation = True
            db.session.commit()
        assert self.reg(client).get_json()['confirmed'] is False


# =============================================================== admin

class TestAdmin:
    def test_create_tournament_needs_two_teams(self, app, authenticated_client):
        with app.app_context():
            t = Team(name='Lonely', player1='a', player2='b')
            db.session.add(t)
            db.session.commit()
            tid = t.id
        r = authenticated_client.post('/admin/tournaments', data={
            'name': 'Tiny', 'registration_mode': 'manual', 'format': 'single_elimination',
            'teams': [str(tid), str(tid), 'junk', '99999']})
        assert r.status_code == 302
        with app.app_context():
            assert Tournament.query.filter_by(name='Tiny').count() == 0

    @pytest.mark.parametrize('fmt', ['single_elimination', 'double_elimination', 'round_robin',
                                     'round_robin_playoffs', 'swiss', 'bogus'])
    def test_create_each_format_directly(self, app, authenticated_client, fmt):
        with app.app_context():
            ids = []
            for i in range(5):
                t = Team(name=f'G{i}', player1='a', player2='b')
                db.session.add(t)
                db.session.commit()
                ids.append(str(t.id))
        r = authenticated_client.post('/admin/tournaments', data={
            'name': f'F-{fmt}', 'registration_mode': 'manual', 'format': fmt, 'teams': ids})
        assert r.status_code == 302
        with app.app_context():
            t = Tournament.query.filter_by(name=f'F-{fmt}').one()
            assert t.format == (fmt if fmt != 'bogus' else 'single_elimination')
            assert Match.query.filter_by(tournament_id=t.id, is_current=True).count() == 1
            page = authenticated_client.get(f'/admin/tournaments/{t.id}')
            assert page.status_code == 200
            for url in (f'/display/bracket/{t.id}', f'/display/tournament/{t.id}',
                        f'/display/live/{t.id}', f'/input/tournament/{t.id}/ipad'):
                assert authenticated_client.get(url).status_code == 200, url

    def test_duplicate_custom_registration_code(self, app, authenticated_client):
        for _ in range(2):
            authenticated_client.post('/admin/tournaments', data={
                'name': 'Dup', 'registration_mode': 'open', 'registration_code': 'same1'})
        with app.app_context():
            assert Tournament.query.filter_by(registration_code='SAME1').count() == 1

    def test_start_below_min_teams(self, app, authenticated_client):
        with app.app_context():
            tid, _ = make_tournament(2, min_teams=4)
        r = authenticated_client.post(f'/admin/tournament/{tid}/start')
        assert r.status_code == 400

    def test_start_excludes_unconfirmed(self, app, authenticated_client):
        with app.app_context():
            tid, ids = make_tournament(5, min_teams=2)
            db.session.get(Team, ids[0]).is_confirmed = False
            db.session.commit()
        r = authenticated_client.post(f'/admin/tournament/{tid}/start')
        assert r.get_json()['team_count'] == 4

    def test_admin_add_team_after_start_refused(self, app, authenticated_client, bracket):
        r = authenticated_client.post(f'/admin/tournament/{bracket["tid"]}/team/add',
                                      json={'name': 'Late', 'player1': 'a', 'player2': 'b'})
        assert r.status_code == 400

    def test_admin_add_team_keeps_full_name(self, app, authenticated_client):
        with app.app_context():
            tid, _ = make_tournament(0)
        r = authenticated_client.post(f'/admin/tournament/{tid}/team/add',
                                      json={'name': 'Robot Warriors', 'player1': "O'Brien", 'player2': 'b'})
        assert r.get_json()['team']['name'] == 'Robot Warriors'
        assert r.get_json()['team']['player1'] == "O'Brien"

    def test_edit_match_validation_and_rewinner(self, app, authenticated_client, bracket):
        url = f'/admin/match/{bracket["mid"]}/edit'
        base = {'team1_id': str(bracket['t1']), 'team2_id': str(bracket['t2'])}
        authenticated_client.post(url, data={**base, 'action': 'mark_complete', 'winner_id': ''})
        with app.app_context():
            assert not db.session.get(Match, bracket['mid']).is_completed
        authenticated_client.post(url, data={**base, 'action': 'mark_complete', 'winner_id': str(bracket['t1'])})
        # Change the winner: old winner must leave the next match, new one enters
        authenticated_client.post(url, data={**base, 'action': 'mark_complete', 'winner_id': str(bracket['t2'])})
        with app.app_context():
            m = db.session.get(Match, bracket['mid'])
            nxt = db.session.get(Match, m.next_match_id)
            assert m.winner_id == bracket['t2']
            assert bracket['t2'] in (nxt.team1_id, nxt.team2_id)
            assert bracket['t1'] not in (nxt.team1_id, nxt.team2_id)
        authenticated_client.post(url, data={**base, 'action': 'reset'})
        with app.app_context():
            m = db.session.get(Match, bracket['mid'])
            nxt = db.session.get(Match, m.next_match_id)
            assert not m.is_completed and bracket['t2'] not in (nxt.team1_id, nxt.team2_id)

    def test_edit_match_bad_scores_kept(self, app, authenticated_client, bracket):
        authenticated_client.post(f'/admin/match/{bracket["mid"]}/edit',
                                  data={'team1_score': '-4', 'team2_score': 'abc'})
        with app.app_context():
            m = db.session.get(Match, bracket['mid'])
            assert m.team1_score == 0 and m.team2_score == 0

    def test_delete_team_in_bracket_refused(self, app, authenticated_client, bracket):
        authenticated_client.post(f'/admin/teams/{bracket["t1"]}/delete')
        with app.app_context():
            assert db.session.get(Team, bracket['t1']) is not None

    def test_delete_tournament_cleans_up(self, app, authenticated_client, bracket):
        authenticated_client.post('/api/display/mode', json={'mode': 'bracket', 'tournament_id': bracket['tid']})
        authenticated_client.post(f'/admin/tournaments/{bracket["tid"]}/delete')
        with app.app_context():
            assert Match.query.filter_by(tournament_id=bracket['tid']).count() == 0
            assert Team.query.filter_by(tournament_id=bracket['tid']).count() == 0
            assert DisplayState.query.filter_by(tournament_id=bracket['tid']).count() == 0
        # Monitors for the deleted tournament don't crash
        assert authenticated_client.get(f'/display/live/{bracket["tid"]}').status_code == 404

    def test_swiss_next_round_route(self, app, authenticated_client):
        with app.app_context():
            tid, ids = make_tournament(4, fmt='swiss')
            from app.brackets import create_swiss_round
            create_swiss_round(tid, ids)
        r = authenticated_client.post(f'/admin/tournaments/{tid}/swiss/next-round', follow_redirects=True)
        assert b'Finish every match' in r.data   # flash shown (round 1 not played)
        with app.app_context():
            Match.query.filter_by(tournament_id=tid).update({'is_completed': True})
            for m in Match.query.filter_by(tournament_id=tid).all():
                m.winner_id = m.team1_id
            db.session.commit()
        r = authenticated_client.post(f'/admin/tournaments/{tid}/swiss/next-round', follow_redirects=True)
        assert b'Swiss round 2 created' in r.data

    def test_api_token_creation_validation(self, authenticated_client):
        ok = authenticated_client.post('/admin/api-tokens/create', json={
            'name': 'x', 'permissions': '["score:write"]', 'expires_days': '7'})
        assert ok.get_json()['success'] and ok.get_json()['token_info']['expires_at']
        bad = authenticated_client.post('/admin/api-tokens/create', json={'name': 'x', 'permissions': '["root"]'})
        assert bad.status_code == 400
        bad = authenticated_client.post('/admin/api-tokens/create', json={'name': 'x', 'tournament_id': 999})
        assert bad.status_code == 400


# =============================================================== schema upgrade

def test_schema_upgrade_adds_columns_and_unescapes(tmp_path):
    """An old database (missing tables and columns, HTML-escaped names) upgrades on start."""
    import sqlite3
    from tests.conftest import TestConfig
    from app import create_app

    path = tmp_path / 'old.db'
    con = sqlite3.connect(path)
    con.executescript("""
        CREATE TABLE tournament (id INTEGER PRIMARY KEY, name VARCHAR(100) NOT NULL, format VARCHAR(50),
            status VARCHAR(20), registration_open BOOLEAN, max_teams INTEGER, min_teams INTEGER,
            timer_duration INTEGER, is_active BOOLEAN, current_phase VARCHAR(50), created_at DATETIME,
            description TEXT, owner_id INTEGER, registration_code VARCHAR(20), registration_deadline DATETIME,
            require_confirmation BOOLEAN, require_email BOOLEAN, require_player_names BOOLEAN,
            event_date DATETIME, location VARCHAR(200));
        CREATE TABLE team (id INTEGER PRIMARY KEY, name VARCHAR(20) NOT NULL, player1 VARCHAR(30) NOT NULL,
            player2 VARCHAR(30) NOT NULL, tournament_id INTEGER, email VARCHAR(100), phone VARCHAR(20),
            registered_at DATETIME, registration_ip VARCHAR(45), is_confirmed BOOLEAN, is_checked_in BOOLEAN,
            seed INTEGER, created_at DATETIME);
        CREATE TABLE "match" (id INTEGER PRIMARY KEY, tournament_id INTEGER NOT NULL, round_number INTEGER NOT NULL,
            match_number INTEGER NOT NULL, team1_id INTEGER, team2_id INTEGER, team1_score INTEGER,
            team2_score INTEGER, winner_id INTEGER, is_current BOOLEAN, is_completed BOOLEAN,
            next_match_id INTEGER, match_type VARCHAR(50), group_name VARCHAR(50));
        CREATE TABLE display_state (id INTEGER PRIMARY KEY, mode VARCHAR(50), tournament_id INTEGER,
            match_id INTEGER, custom_message VARCHAR(500), show_players BOOLEAN, updated_at DATETIME);
        INSERT INTO tournament (id, name, format) VALUES (1, 'R&amp;D Cup', 'single_elimination');
        INSERT INTO team (id, name, player1, player2, tournament_id) VALUES (1, 'R&amp;D', 'O&#x27;Brien', 'x', 1);
        INSERT INTO "match" (id, tournament_id, round_number, match_number, team1_id, team1_score, team2_score)
            VALUES (1, 1, 1, 1, 1, 0, 0);
    """)
    con.commit()
    con.close()

    class OldDb(TestConfig):
        SQLALCHEMY_DATABASE_URI = f'sqlite:///{path}'
        AUTO_MIGRATE = True  # the real startup path: Alembic upgrade to head

    app = create_app(OldDb)
    with app.app_context():
        m = db.session.get(Match, 1)
        assert m.next_slot is None and m.loser_next_match_id is None
        assert db.session.get(Team, 1).name == 'R&D'
        assert db.session.get(Team, 1).player1 == "O'Brien"
        assert db.session.get(Tournament, 1).name == 'R&D Cup'
        assert DisplayState.for_tournament(1).theme is None
    # Restarting must not unescape twice
    with app.app_context():
        db.session.get(Team, 1).name = 'A &amp; B'
        db.session.commit()
    app2 = create_app(OldDb)
    with app2.app_context():
        assert db.session.get(Team, 1).name == 'A &amp; B'
