"""
QA fixes (group G4b): tournament admin and public registration.

Covers the event-scenario findings: every admin sees every tournament, the
tournament page's TV/iPad buttons and empty state, team limits and an editable
settings card, pending teams at start, renaming teams, safer delete, the
registration code (characters, regenerate, stable status links), public page
counts, throttling, bulk reject, name sanitising and the lone '&'.
"""
import re

import pytest

from app import db, socketio
from app.brackets import generate_bracket, complete_match_with_winner
from app.models import Admin, AuditLog, Match, Team, Tournament


def _login(client, admin_id, username):
    with client.session_transaction() as sess:
        sess['admin_id'] = admin_id
        sess['admin_username'] = username
    return client


def _make(name='Cup', code='CUP001', n_teams=0, status='registration', fmt='single_elimination',
          confirmed=True, players=True, **kw):
    t = Tournament(name=name, registration_code=code, status=status, format=fmt,
                   registration_open=(status == 'registration'), **kw)
    db.session.add(t)
    db.session.commit()
    ids = []
    for i in range(n_teams):
        team = Team(name=f'{name[:10]} T{i}', player1='a' if players else '', player2='b' if players else '',
                    tournament_id=t.id, is_confirmed=confirmed)
        db.session.add(team)
        db.session.commit()
        ids.append(team.id)
    return t.id, ids


def _start(tid, ids):
    t = db.session.get(Tournament, tid)
    t.status = 'in_progress'
    t.registration_open = False
    db.session.commit()
    generate_bracket(tid, t.format, ids)


def _text(resp):
    return resp.get_data(as_text=True)


def _flashes(client):
    with client.session_transaction() as sess:
        return [m for _, m in sess.get('_flashes', [])]


# ------------------------------------------------------------ V0.1 / V5.3

class TestEveryAdminSeesEveryTournament:
    def test_second_admin_sees_tournaments_of_the_first(self, app, client):
        with app.app_context():
            ref = Admin(username='ref1')
            ref.set_password('password123')
            db.session.add(ref)
            db.session.commit()
            ref_id = ref.id
            _make('Spring Cup', 'SPRING', owner_id=1)
        html = _text(_login(client, ref_id, 'ref1').get('/admin/tournaments'))
        assert 'Spring Cup' in html
        assert 'No tournaments yet' not in html
        assert 'created by ' in html

    def test_tournament_of_a_deleted_admin_stays_listed(self, app, authenticated_client):
        with app.app_context():
            ghost = Admin(username='ghost')
            ghost.set_password('password123')
            db.session.add(ghost)
            db.session.commit()
            _make('Ghost Cup', 'GHOST1', owner_id=ghost.id)
            db.session.delete(ghost)   # owner_id now dangles (SQLite: no FK check)
            db.session.commit()
        assert 'Ghost Cup' in _text(authenticated_client.get('/admin/tournaments'))


# ------------------------------------------------------------ V0.6 / V0.7

class TestTournamentPage:
    def test_tv_and_ipad_buttons_open_the_event_pages(self, app, authenticated_client):
        with app.app_context():
            tid, ids = _make(n_teams=4)
            _start(tid, ids)
        html = _text(authenticated_client.get(f'/admin/tournaments/{tid}'))
        assert f'href="/display/live/{tid}"' in html
        assert f'href="/input/tournament/{tid}/ipad"' in html
        assert f'href="/display/tournament/{tid}"' not in html

    def test_empty_state_before_start_links_to_registrations(self, app, authenticated_client):
        with app.app_context():
            tid, _ = _make(n_teams=3)
        html = _text(authenticated_client.get(f'/admin/tournaments/{tid}'))
        assert 'Bracket not generated yet' in html
        assert '3 confirmed of 3 registered' in html
        assert f'/admin/tournament/{tid}/registrations' in html
        assert 'Go to Registrations to start the tournament' in html

    def test_standings_explain_the_tiebreak(self, app, authenticated_client):
        with app.app_context():
            tid, ids = _make(n_teams=4, fmt='round_robin')
            _start(tid, ids)
            m = Match.query.filter_by(tournament_id=tid, is_current=True).first()
            complete_match_with_winner(m, m.team1_id)
            db.session.commit()
        assert 'Ranked by wins, then point' in _text(authenticated_client.get(f'/admin/tournaments/{tid}'))


# ------------------------------------------------------------ V0.8 / V4.7 / L0.0

class TestTeamLimits:
    def _create(self, client, **form):
        data = {'name': 'Limits', 'format': 'single_elimination', 'registration_mode': 'open'}
        data.update(form)
        return client.post('/admin/tournaments', data=data)

    def test_min_above_max_is_refused(self, app, authenticated_client):
        self._create(authenticated_client, max_teams='2', min_teams='8')
        with app.app_context():
            assert Tournament.query.filter_by(name='Limits').count() == 0
        assert any("can't be more than max" in m for m in _flashes(authenticated_client))

    def test_min_is_raised_to_the_format_minimum(self, app, authenticated_client):
        self._create(authenticated_client, format='round_robin_playoffs', min_teams='2', max_teams='8')
        with app.app_context():
            t = Tournament.query.filter_by(name='Limits').one()
            assert t.min_teams == 4

    def test_default_min_lets_three_teams_start_single_elim(self, app, authenticated_client):
        self._create(authenticated_client)   # no min_teams sent
        with app.app_context():
            t = Tournament.query.filter_by(name='Limits').one()
            assert t.min_teams == 2
            for i in range(3):
                db.session.add(Team(name=f'S{i}', player1='', player2='', tournament_id=t.id))
            db.session.commit()
            tid = t.id
        assert authenticated_client.post(f'/admin/tournament/{tid}/start').get_json()['success']

    def test_max_is_capped(self, app, authenticated_client):
        self._create(authenticated_client, max_teams='99999')
        with app.app_context():
            assert Tournament.query.filter_by(name='Limits').one().max_teams == 128

    def test_create_form_has_the_server_minimums(self, authenticated_client):
        html = _text(authenticated_client.get('/admin/tournaments'))
        assert 'id="min-teams-text"' in html
        assert '"round_robin_playoffs": 4' in html
        assert 'Winner determined by total points' not in html

    def test_settings_raise_max_on_a_full_tournament(self, app, authenticated_client):
        with app.app_context():
            tid, _ = _make(n_teams=3, max_teams=3, min_teams=10)
        r = authenticated_client.post(f'/admin/tournament/{tid}/team/add', json={'name': 'Walk In'})
        assert r.status_code == 400 and 'full' in r.get_json()['error']
        authenticated_client.post(f'/admin/tournament/{tid}/settings', data={
            'name': 'Cup', 'min_teams': '2', 'max_teams': '8'})
        with app.app_context():
            t = db.session.get(Tournament, tid)
            assert (t.min_teams, t.max_teams) == (2, 8)
            assert AuditLog.query.filter_by(action='tournament.settings').count() == 1
        r = authenticated_client.post(f'/admin/tournament/{tid}/team/add', json={'name': 'Walk In'})
        assert r.status_code == 200

    def test_settings_refuse_bad_limits(self, app, authenticated_client):
        with app.app_context():
            tid, _ = _make(n_teams=3, max_teams=8, min_teams=2)
        authenticated_client.post(f'/admin/tournament/{tid}/settings', data={
            'name': 'Cup', 'min_teams': '2', 'max_teams': '2'})   # 3 already registered
        authenticated_client.post(f'/admin/tournament/{tid}/settings', data={
            'name': 'Cup', 'min_teams': '6', 'max_teams': '4'})
        with app.app_context():
            t = db.session.get(Tournament, tid)
            assert (t.min_teams, t.max_teams) == (2, 8)

    def test_settings_after_start_only_change_the_name(self, app, authenticated_client):
        with app.app_context():
            tid, ids = _make(n_teams=4, max_teams=8, min_teams=2)
            _start(tid, ids)
        authenticated_client.post(f'/admin/tournament/{tid}/settings', data={
            'name': 'Renamed Cup', 'min_teams': '6', 'max_teams': '6', 'require_email': 'on'})
        with app.app_context():
            t = db.session.get(Tournament, tid)
            assert t.name == 'Renamed Cup'
            assert (t.min_teams, t.max_teams, bool(t.require_email)) == (2, 8, False)

    def test_start_button_uses_the_server_rule(self, app, authenticated_client):
        with app.app_context():
            tid, _ = _make(n_teams=3, fmt='round_robin_playoffs', min_teams=2)
        html = _text(authenticated_client.get(f'/admin/tournament/{tid}/registrations'))
        assert 'Need 4 confirmed teams' in html
        assert 'onclick="startTournament()"' not in html


# ------------------------------------------------------------ V0.9 / V4.4

class TestPendingTeamsAtStart:
    def test_start_names_the_teams_left_out(self, app, authenticated_client):
        with app.app_context():
            tid, ids = _make(n_teams=4, require_confirmation=True)
            db.session.add(Team(name='Late Pending', player1='', player2='', tournament_id=tid,
                                is_confirmed=False))
            db.session.commit()
        html = _text(authenticated_client.get(f'/admin/tournament/{tid}/registrations'))
        assert 'const pendingNames = ["Late Pending"]' in html
        data = authenticated_client.post(f'/admin/tournament/{tid}/start').get_json()
        assert data['success'] and data['team_count'] == 4
        assert data['excluded'] == ['Late Pending']
        assert 'Late Pending' in data['message']
        with app.app_context():
            start = AuditLog.query.filter_by(action='tournament.start').one()
            assert 'Late Pending' in start.summary

    def test_confirm_after_start_is_refused(self, app, authenticated_client):
        with app.app_context():
            tid, ids = _make(n_teams=4)
            pending = Team(name='Delta', player1='', player2='', tournament_id=tid, is_confirmed=False)
            db.session.add(pending)
            db.session.commit()
            pid = pending.id
            _start(tid, ids)
        r = authenticated_client.post(f'/admin/tournament/{tid}/team/{pid}/confirm')
        assert r.status_code == 400 and 'match editor' in r.get_json()['error']
        with app.app_context():
            assert db.session.get(Team, pid).is_confirmed is False

    def test_registration_cannot_be_reopened_after_start(self, app, authenticated_client):
        with app.app_context():
            tid, ids = _make(n_teams=4)
            _start(tid, ids)
        r = authenticated_client.post(f'/admin/tournament/{tid}/registration/toggle')
        assert r.status_code == 400
        with app.app_context():
            assert db.session.get(Tournament, tid).registration_open is False

    def test_registrations_page_after_start_locks_the_controls(self, app, authenticated_client):
        with app.app_context():
            tid, ids = _make(n_teams=4)
            _start(tid, ids)
        html = _text(authenticated_client.get(f'/admin/tournament/{tid}/registrations'))
        assert 'Tournament started - the bracket is fixed' in html
        assert 'onclick="startTournament()"' not in html
        assert 'id="add-team-form"' not in html
        assert 'onclick="toggleRegistration()"' not in html


# ------------------------------------------------------------ V4.1 / V2.10

class TestRenameTeam:
    def test_rename_a_team_already_in_the_bracket(self, app, authenticated_client):
        with app.app_context():
            tid, ids = _make(n_teams=4)
            _start(tid, ids)
        sio = socketio.test_client(app, flask_test_client=authenticated_client)
        r = authenticated_client.post(f'/admin/tournament/{tid}/team/{ids[0]}/edit',
                                      json={'name': 'Robo Rangers', 'player1': 'Ann', 'player2': ''})
        assert r.status_code == 200, r.get_json()
        with app.app_context():
            assert db.session.get(Team, ids[0]).name == 'Robo Rangers'
            entry = AuditLog.query.filter_by(action='team.edit').one()
            assert 'renamed to "Robo Rangers"' in entry.summary
        events = {e['name'] for e in sio.get_received()}
        assert 'bracket_update' in events and 'team_updated' in events
        sio.disconnect()

    def test_duplicate_name_is_refused_but_own_case_change_is_fine(self, app, authenticated_client):
        with app.app_context():
            tid, ids = _make(n_teams=2)
            other = db.session.get(Team, ids[1]).name
        r = authenticated_client.post(f'/admin/tournament/{tid}/team/{ids[0]}/edit',
                                      json={'name': other.upper()})
        assert r.status_code == 400
        with app.app_context():
            own = db.session.get(Team, ids[0]).name
        r = authenticated_client.post(f'/admin/tournament/{tid}/team/{ids[0]}/edit',
                                      json={'name': own.upper()})
        assert r.status_code == 200

    def test_rename_refuses_a_team_of_another_tournament(self, app, authenticated_client):
        with app.app_context():
            tid, _ = _make(n_teams=1)
            _, other_ids = _make('Other', 'OTHER1', n_teams=1)
        r = authenticated_client.post(f'/admin/tournament/{tid}/team/{other_ids[0]}/edit', json={'name': 'X'})
        assert r.status_code == 400

    def test_rename_global_team_on_teams_page(self, app, authenticated_client):
        with app.app_context():
            team = Team(name='Robo Ranegrs', player1='a', player2='b')
            db.session.add(team)
            db.session.commit()
            team_id = team.id
        authenticated_client.post(f'/admin/teams/{team_id}/edit',
                                  data={'name': 'Robo Rangers', 'player1': 'a', 'player2': 'b'})
        with app.app_context():
            assert db.session.get(Team, team_id).name == 'Robo Rangers'
        assert f'/admin/teams/{team_id}/edit' in _text(authenticated_client.get('/admin/teams'))


# ------------------------------------------------------------ V0.14 / V5.7 (delete)

class TestDeleteTournament:
    def test_running_tournament_needs_its_name(self, app, authenticated_client):
        with app.app_context():
            tid, ids = _make('Robot Cup', n_teams=4)
            _start(tid, ids)
        authenticated_client.post(f'/admin/tournaments/{tid}/delete')
        authenticated_client.post(f'/admin/tournaments/{tid}/delete', data={'confirm_name': 'Robot Cup 2'})
        with app.app_context():
            assert db.session.get(Tournament, tid) is not None
        sio = socketio.test_client(app, flask_test_client=authenticated_client)
        authenticated_client.post(f'/admin/tournaments/{tid}/delete', data={'confirm_name': 'Robot Cup'})
        with app.app_context():
            assert db.session.get(Tournament, tid) is None
        assert any(m.startswith('Tournament "Robot Cup" deleted') for m in _flashes(authenticated_client))
        assert any(e['name'] == 'tournament_deleted' for e in sio.get_received())
        sio.disconnect()

    def test_list_delete_form_names_the_tournament(self, app, authenticated_client):
        with app.app_context():
            tid, ids = _make('Robot Cup', n_teams=4)
            _start(tid, ids)
        html = _text(authenticated_client.get('/admin/tournaments'))
        assert 'data-name="Robot Cup"' in html and 'data-live="1"' in html
        assert 'Delete this tournament and all its matches?' not in html
        assert 'js/admin-tournaments.js' in html
        # Registrations / check-in stays reachable after the start
        assert f'/admin/tournament/{tid}/registrations' in html

    def test_not_started_tournament_deletes_without_name(self, app, authenticated_client):
        with app.app_context():
            tid, _ = _make(n_teams=2)
        authenticated_client.post(f'/admin/tournaments/{tid}/delete')
        with app.app_context():
            assert db.session.get(Tournament, tid) is None


# ------------------------------------------------------------ V4.6 (code characters)

class TestRegistrationCode:
    @pytest.mark.parametrize('code', ['SUMO/26', '..', 'AB', 'x' * 21, 'A B C'])
    def test_bad_custom_codes_are_refused(self, app, authenticated_client, code):
        authenticated_client.post('/admin/tournaments', data={
            'name': 'Coded', 'registration_mode': 'open', 'registration_code': code})
        with app.app_context():
            assert Tournament.query.filter_by(name='Coded').count() == 0
        assert any('letters, numbers or dashes' in m for m in _flashes(authenticated_client))

    def test_dash_code_works_end_to_end(self, app, authenticated_client, client):
        authenticated_client.post('/admin/tournaments', data={
            'name': 'Coded', 'registration_mode': 'open', 'registration_code': 'sumo-26'})
        with app.app_context():
            assert Tournament.query.filter_by(name='Coded').one().registration_code == 'SUMO-26'
        r = client.post('/register/join', data={'code': 'sumo-26'})
        assert r.headers['Location'].endswith('/register/tournament/SUMO-26')
        assert client.get('/register/tournament/SUMO-26').status_code == 200


# ------------------------------------------------------------ V4.2 / V4.3 / L0.6

class TestRegenerateCode:
    def test_regenerate_returns_the_new_url_and_page_uses_a_local_qr(self, app, authenticated_client):
        with app.app_context():
            tid, _ = _make()
        data = authenticated_client.post(f'/admin/tournament/{tid}/regenerate-code').get_json()
        assert data['url'].endswith('/register/tournament/' + data['code'])
        html = _text(authenticated_client.get(f'/admin/tournament/{tid}/registrations'))
        assert 'api.qrserver.com' not in html
        assert 'src="data:image/png;base64,' in html
        assert data['code'] in html and 'CUP001' not in html
        assert 'location.reload()' in html.split('function regenerateCode')[1].split('function confirmTeam')[0]

    def test_status_link_survives_a_new_code(self, app, client, authenticated_client):
        with app.app_context():
            tid, _ = _make(require_confirmation=True)
        r = client.post('/register/team', data={'tournament_code': 'CUP001', 'team_name': 'Alpha'})
        status_url = r.headers['Location']
        assert '/register/success/' in status_url and 'CUP001' not in status_url
        authenticated_client.post(f'/admin/tournament/{tid}/regenerate-code')
        page = client.get(status_url)
        assert page.status_code == 200
        html = _text(page)
        assert 'Alpha' in html and 'Awaiting Admin Confirmation' in html
        assert 'Bookmark or screenshot this page' in html

    def test_open_form_with_the_old_code_explains_and_keeps_the_name(self, app, client, authenticated_client):
        with app.app_context():
            tid, _ = _make()
        authenticated_client.post(f'/admin/tournament/{tid}/regenerate-code')
        r = client.post('/register/team', data={'tournament_code': 'CUP001', 'team_name': 'Bravo'})
        assert '/register/' in r.headers['Location'] and 'team_name=Bravo' in r.headers['Location']
        html = _text(client.get(r.headers['Location']))
        assert 'registration code for this tournament has changed' in html
        assert 'name="team_name" value="Bravo"' in html

    def test_removed_team_gets_an_explanation(self, app, client, authenticated_client):
        with app.app_context():
            tid, _ = _make(require_confirmation=True)
        status_url = client.post('/register/team', data={'tournament_code': 'CUP001',
                                                         'team_name': 'Charlie'}).headers['Location']
        with app.app_context():
            team_id = Team.query.filter_by(name='Charlie').one().id
        authenticated_client.post(f'/admin/tournament/{tid}/team/{team_id}/reject')
        r = client.get(status_url, follow_redirects=True)
        assert 'no longer active' in _text(r)

    def test_old_style_link_checks_the_tournament(self, app, client):
        with app.app_context():
            _make('Sumo Open', 'SUMO01', n_teams=1)
            _make('Evil', 'EVIL01')
            team_id = Team.query.first().id
        r = client.get(f'/register/success/EVIL01/{team_id}')
        assert r.status_code == 302 and '/register/success/' not in r.headers['Location']
        r = client.get(f'/register/success/SUMO01/{team_id}')
        assert r.status_code == 302 and '/register/success/' in r.headers['Location']
        assert 'Sumo Open' in _text(client.get(r.headers['Location']))

    def test_forged_token_is_refused(self, client):
        r = client.get('/register/success/not-a-token')
        assert r.status_code == 302 and r.headers['Location'].endswith('/register/')


# ------------------------------------------------------------ V4.9 / V4.8 / L7.3 / L4.3

class TestPublicPage:
    def test_pending_teams_are_counted_not_hidden(self, app, client):
        with app.app_context():
            _make(n_teams=1, max_teams=4, require_confirmation=True, confirmed=False)
        html = _text(client.get('/register/tournament/CUP001'))
        assert 'Be the first' not in html
        assert '1 team registered, awaiting confirmation' in html
        assert 'Registered Teams (1/4)' in html
        assert '3 spots remaining' in html

    def test_one_spot_is_singular(self, app, client):
        with app.app_context():
            _make(n_teams=3, max_teams=4)
        assert '1 spot remaining' in _text(client.get('/register/tournament/CUP001'))

    def test_started_tournament_links_the_bracket(self, app, client):
        with app.app_context():
            tid, ids = _make(n_teams=4, max_teams=6)
            _start(tid, ids)
        html = _text(client.get('/register/tournament/CUP001'))
        assert f'/display/bracket/{tid}' in html
        assert 'spots remaining' not in html

    def test_no_lone_ampersand_without_player_names(self, app, client):
        with app.app_context():
            _make(n_teams=2, players=False)
        r = client.post('/register/team', data={'tournament_code': 'CUP001', 'team_name': 'Omega'})
        status_html = _text(client.get(r.headers['Location']))
        public_html = _text(client.get('/register/tournament/CUP001'))
        for html in (status_html, public_html):
            assert not re.search(r'>\s*&amp;\s*<', html)
            assert ' &amp; </' not in html

    def test_flash_is_shown_once(self, client):
        client.post('/register/join', data={'code': 'NOPE99'})
        assert _text(client.get('/register/')).count('Invalid tournament code') == 1


# ------------------------------------------------------------ V4.10 / L4.7

class TestPublicRegistrationAbuse:
    def test_registration_is_throttled_per_address(self, app, client):
        # Limits changed in QA round 2 (see test_qa2_h4b.py): successes and
        # failures are counted separately, 60 sign-ups per address per minute
        from app.registration import REGISTRATIONS_PER_MINUTE
        with app.app_context():
            _make(max_teams=128)
        codes = [client.post('/api/register/team', json={'code': 'CUP001', 'team_name': f'spam{i}'}).status_code
                 for i in range(REGISTRATIONS_PER_MINUTE + 2)]
        assert codes[:REGISTRATIONS_PER_MINUTE] == [200] * REGISTRATIONS_PER_MINUTE
        assert codes[REGISTRATIONS_PER_MINUTE] == 429
        # The form says so and keeps what the team typed
        r = client.post('/register/team', data={'tournament_code': 'CUP001', 'team_name': 'Real Team'})
        assert 'team_name=Real+Team' in r.headers['Location']
        assert 'Too many registrations' in _text(client.get(r.headers['Location']))
        # Another phone (another address) is not blocked
        r = client.post('/api/register/team', json={'code': 'CUP001', 'team_name': 'Other Phone'},
                        environ_base={'REMOTE_ADDR': '1.2.3.4'})
        assert r.status_code == 200

    def test_bulk_reject_removes_only_pending(self, app, authenticated_client):
        with app.app_context():
            tid, _ = _make(n_teams=2)
            for i in range(3):
                db.session.add(Team(name=f'spam{i}', player1='', player2='', tournament_id=tid,
                                    is_confirmed=False))
            db.session.commit()
        r = authenticated_client.post(f'/admin/tournament/{tid}/teams/reject-pending')
        assert r.get_json()['removed'] == 3
        with app.app_context():
            assert Team.query.filter_by(tournament_id=tid).count() == 2

    def test_bidi_controls_are_stripped(self, app, client):
        with app.app_context():
            _make()
        r = client.post('/api/register/team', json={'code': 'CUP001', 'team_name': 'RTL ‮evil'})
        assert r.get_json()['team']['name'] == 'RTL evil'

    @pytest.mark.parametrize('value', [['x'], 123, {'a': 1}])
    def test_non_text_names_are_refused(self, app, client, value):
        with app.app_context():
            _make()
        r = client.post('/api/register/team', json={'code': 'CUP001', 'team_name': value})
        assert r.status_code == 400
        with app.app_context():
            assert Team.query.count() == 0

    def test_api_registration_returns_the_status_link(self, app, client):
        with app.app_context():
            _make()
        data = client.post('/api/register/team', json={'code': 'CUP001', 'team_name': 'Api Bots'}).get_json()
        assert client.get(data['status_url']).status_code == 200


# ------------------------------------------------------------ L0.1 / V4.11 / V0.11 / L7.4

class TestAdminPages:
    def test_add_team_player_fields_optional_unless_required(self, app, authenticated_client):
        with app.app_context():
            tid, _ = _make()
            req_tid, _ = _make('Strict', 'STRICT', require_player_names=True)
        html = _text(authenticated_client.get(f'/admin/tournament/{tid}/registrations'))
        assert re.search(r'id="add-player1" maxlength="30"\s*>', html)
        assert '(optional)' in html
        html = _text(authenticated_client.get(f'/admin/tournament/{req_tid}/registrations'))
        assert re.search(r'id="add-player1" maxlength="30"\s*required', html)

    def test_live_updates_wait_for_an_idle_page(self, app, authenticated_client):
        with app.app_context():
            tid, _ = _make()
        html = _text(authenticated_client.get(f'/admin/tournament/{tid}/registrations'))
        script = html.split('function reloadWhenIdle')[0]
        assert "socket.on('team_registered'" not in html
        assert 'reloadWhenIdle' in html and 'function pageBusy' in script

    def test_nav_links_api_tokens_and_teams(self, authenticated_client):
        html = _text(authenticated_client.get('/admin/'))
        assert 'href="/admin/api-tokens"' in html
        assert 'href="/admin/teams"' in html

    def test_dashboard_has_event_day_links(self, app, authenticated_client):
        with app.app_context():
            tid, _ = _make()
        html = _text(authenticated_client.get('/admin/'))
        assert 'Event-day checklist' in html
        assert f'/display/live/{tid}' in html and f'/input/tournament/{tid}/ipad' in html


# ------------------------------------------------------------ review follow-ups

class TestReviewFollowUps:
    def test_confirm_refused_once_started_even_before_the_bracket_exists(self, app, authenticated_client):
        # Start commits the status before it generates the bracket
        with app.app_context():
            tid, _ = _make(n_teams=0)
            pending = Team(name='Late', player1='', player2='', tournament_id=tid, is_confirmed=False)
            db.session.add(pending)
            db.session.get(Tournament, tid).status = 'in_progress'
            db.session.commit()
            pid = pending.id
        r = authenticated_client.post(f'/admin/tournament/{tid}/team/{pid}/confirm')
        assert r.status_code == 400
        with app.app_context():
            assert db.session.get(Team, pid).is_confirmed is False

    def test_signed_token_with_a_bad_payload_is_refused(self, app, client):
        from itsdangerous import URLSafeSerializer
        with app.app_context():
            token = URLSafeSerializer(app.secret_key, salt='team-status').dumps({'x': 1})
            odd = URLSafeSerializer(app.secret_key, salt='team-status').dumps('just text')
        for t in (token, odd):
            r = client.get(f'/register/success/{t}')
            assert r.status_code == 302 and r.headers['Location'].endswith('/register/')
