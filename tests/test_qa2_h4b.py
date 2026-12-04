"""
QA round 2 fixes (group H4b): tournament admin and public registration.

Withdrawn teams shown with a Reinstate button, double-submitted registration
forms, invisible team names, the registration throttle (only outcomes count,
no X-Forwarded-For), the All Teams add form, byes/forfeits on the admin
cards, Remove only where it can work, the finished status page and the
phone-sized registration page.
"""
import re
from datetime import timedelta

from app import db
from app.brackets import generate_bracket, complete_match_with_winner
from app.models import AuditLog, Match, Team, Tournament, utc_now
from app.registration import (
    FAILED_REGISTRATIONS_PER_MINUTE, REGISTRATIONS_PER_MINUTE, clean_name, name_key, name_taken,
    validate_team,
)


def _text(resp):
    return resp.get_data(as_text=True)


def _make(name='Cup', code='CUP001', n_teams=0, status='registration', fmt='single_elimination',
          **kw):
    t = Tournament(name=name, registration_code=code, status=status, format=fmt,
                   registration_open=(status == 'registration'), **kw)
    db.session.add(t)
    db.session.commit()
    ids = []
    for i in range(n_teams):
        team = Team(name=f'{name[:10]} T{i}', player1='a', player2='b', tournament_id=t.id,
                    is_confirmed=True)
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


def _row(html, team_id):
    m = re.search(r'<tr id="team-row-%d">(.*?)</tr>' % team_id, html, re.S)
    assert m, f'no row for team {team_id}'
    return m.group(1)


def _flashes(client):
    with client.session_transaction() as sess:
        return [m for _, m in sess.get('_flashes', [])]


# ------------------------------------------------------------ R0.0

class TestWithdrawnOnTeamsPage:
    def test_withdrawn_badge_and_reinstate_button(self, app, authenticated_client):
        with app.app_context():
            tid, ids = _make(n_teams=4)
            _start(tid, ids)
        out = ids[0]
        authenticated_client.post(f'/admin/tournament/{tid}/team/{out}/withdraw',
                                  data={'back': 'registrations'})
        html = _text(authenticated_client.get(f'/admin/tournament/{tid}/registrations'))
        row = _row(html, out)
        assert 'Withdrawn' in row
        assert f'/admin/tournament/{tid}/team/{out}/reinstate' in row
        assert 'name="back" value="registrations"' in row
        assert '/withdraw' not in row
        # Other teams keep Withdraw and no Reinstate
        other = _row(html, ids[1])
        assert '/withdraw' in other and 'reinstate' not in other and 'Withdrawn' not in other

        # Reinstate from the page's form works and the page goes back to normal
        r = authenticated_client.post(f'/admin/tournament/{tid}/team/{out}/reinstate',
                                      data={'back': 'registrations'})
        assert r.headers['Location'].endswith(f'/admin/tournament/{tid}/registrations')
        row = _row(_text(authenticated_client.get(f'/admin/tournament/{tid}/registrations')), out)
        assert 'Withdrawn' not in row and '/withdraw' in row

    def test_reinstate_offered_after_a_forfeit_finished_the_tournament(self, app, authenticated_client):
        with app.app_context():
            tid, ids = _make(n_teams=2)
            _start(tid, ids)
        authenticated_client.post(f'/admin/tournament/{tid}/team/{ids[0]}/withdraw')
        with app.app_context():
            assert db.session.get(Tournament, tid).status == 'completed'
        row = _row(_text(authenticated_client.get(f'/admin/tournament/{tid}/registrations')), ids[0])
        assert 'Withdrawn' in row and '/reinstate' in row

    def test_withdraw_confirm_says_how_to_undo(self, app, authenticated_client):
        with app.app_context():
            tid, ids = _make(n_teams=4)
            _start(tid, ids)
        row = _row(_text(authenticated_client.get(f'/admin/tournament/{tid}/registrations')), ids[0])
        assert 'Reinstate' in row and 'Reset' in row


# ------------------------------------------------------------ R4.0

class TestDoubleSubmit:
    FORM = {'tournament_code': 'CUP001', 'team_name': 'Double Tap', 'player1': 'Ann', 'player2': 'Bob',
            'email': 'ann@example.com'}

    def test_second_identical_submit_gets_the_status_page(self, app, client):
        with app.app_context():
            _make(require_confirmation=True, require_email=True, require_player_names=True)
        first = client.post('/register/team', data=self.FORM)
        second = client.post('/register/team', data=self.FORM)
        assert '/register/success/' in first.headers['Location']
        assert second.headers['Location'] == first.headers['Location']
        page = _text(client.get(second.headers['Location']))
        assert 'Double Tap' in page and 'already registered' not in page
        with app.app_context():
            assert Team.query.filter_by(name='Double Tap').count() == 1

    def test_api_retry_is_not_an_error(self, app, client):
        with app.app_context():
            _make()
        body = {'code': 'CUP001', 'team_name': 'Retry Bots'}
        a = client.post('/api/register/team', json=body).get_json()
        b = client.post('/api/register/team', json=body)
        assert b.status_code == 200 and b.get_json()['duplicate'] is True
        assert b.get_json()['status_url'] == a['status_url']
        with app.app_context():
            assert Team.query.filter_by(name='Retry Bots').count() == 1

    def test_other_team_with_the_same_name_is_still_refused(self, app, client):
        with app.app_context():
            _make(require_player_names=True)
        client.post('/register/team', data={**self.FORM, 'email': ''})
        # Same address (venue Wi-Fi), same name, different players
        r = client.post('/register/team', data={**self.FORM, 'email': '', 'player1': 'Cat'})
        assert '/register/tournament/CUP001' in r.headers['Location']
        assert 'A team with this name is already registered' in _flashes(client)
        # Another address with exactly the same form: not the same phone
        r = client.post('/register/team', data={**self.FORM, 'email': ''},
                        environ_base={'REMOTE_ADDR': '10.9.9.9'})
        assert '/register/tournament/CUP001' in r.headers['Location']

    def test_old_registration_is_not_a_resubmit(self, app, client):
        with app.app_context():
            _make()
        client.post('/register/team', data={'tournament_code': 'CUP001', 'team_name': 'Late Bots'})
        with app.app_context():
            team = Team.query.filter_by(name='Late Bots').one()
            team.registered_at = utc_now() - timedelta(minutes=10)
            db.session.commit()
        r = client.post('/register/team', data={'tournament_code': 'CUP001', 'team_name': 'Late Bots'})
        assert '/register/tournament/CUP001' in r.headers['Location']

    def test_team_ip_is_the_client_address(self, app, client):
        with app.app_context():
            _make()
        client.post('/register/team', data={'tournament_code': 'CUP001', 'team_name': 'Ip Bots'},
                    environ_base={'REMOTE_ADDR': '10.1.2.3'}, headers={'X-Forwarded-For': '9.9.9.9'})
        with app.app_context():
            assert Team.query.filter_by(name='Ip Bots').one().registration_ip == '10.1.2.3'

    def test_form_has_a_submit_guard(self, app, client):
        with app.app_context():
            _make()
        html = _text(client.get('/register/tournament/CUP001'))
        assert 'id="register-submit"' in html
        assert 'form.dataset.sent' in html and 'button.disabled = true' in html
        assert "addEventListener('pageshow'" in html


class TestEmailKept:
    def test_email_survives_an_error_but_not_in_the_url(self, app, client):
        with app.app_context():
            _make(require_email=True)
            db.session.add(Team(name='Taken', player1='', player2='',
                                tournament_id=Tournament.query.one().id))
            db.session.commit()
        r = client.post('/register/team', data={'tournament_code': 'CUP001', 'team_name': 'Taken',
                                                'email': 'ann@example.com'})
        assert 'ann' not in r.headers['Location']
        html = _text(client.get(r.headers['Location']))
        assert 'value="ann@example.com"' in html
        assert 'value="Taken"' in html
        # Used once: a plain reload doesn't keep offering it
        assert 'value="ann@example.com"' not in _text(client.get('/register/tournament/CUP001'))

    def test_email_input_uses_the_server_rule(self, app, client):
        with app.app_context():
            _make(require_email=True)
        html = _text(client.get('/register/tournament/CUP001'))
        m = re.search(r'<input type="email"[^>]*pattern="([^"]+)"', html)
        assert m
        pattern = re.compile(m.group(1))
        assert pattern.fullmatch('ann@gmail.com') and not pattern.fullmatch('ann@gmail')


# ------------------------------------------------------------ R4.1

class TestInvisibleNames:
    INVISIBLE = ['\u200b', '\u2060', '\ufeff', '\u3164', '\u200b \u200b', '\u200d', '\xad', '\u2800']

    def test_invisible_names_are_refused(self, app, client):
        with app.app_context():
            _make(max_teams=64)
        for name in self.INVISIBLE:
            r = client.post('/api/register/team', json={'code': 'CUP001', 'team_name': name})
            assert r.status_code == 400, repr(name)
            assert r.get_json()['error'] == 'Team name is required'
        with app.app_context():
            assert Team.query.count() == 0

    def test_invisible_player_names_count_as_empty(self, app):
        fields, error = validate_team('Bots', '\u200b', 'Bob', require_players=True)
        assert error == 'Player 1 name is required'
        fields, error = validate_team('Bots', '\u200b', '\u2060', require_players=False)
        assert error is None and fields['player1'] == '' and fields['player2'] == ''

    def test_invisible_characters_are_removed_and_ignored_for_duplicates(self, app):
        assert clean_name('Robo One\u200b') == 'Robo One'
        assert clean_name('Robo\u2060One') == 'RoboOne'
        assert name_key('Robo One') == name_key('ROBO ONE\u200b') == name_key('Ｒｏｂｏ Ｏｎｅ')
        with app.app_context():
            tid, _ = _make()
            db.session.add(Team(name='Robo One', player1='', player2='', tournament_id=tid))
            db.session.commit()
            assert name_taken('robo one\ufeff', tid)
            assert name_taken('Robo\u200d One', tid)
            assert not name_taken('Robo Two', tid)

    def test_admin_paths_refuse_lookalikes_too(self, app, authenticated_client):
        with app.app_context():
            tid, ids = _make(n_teams=2)
            first = db.session.get(Team, ids[0]).name
        r = authenticated_client.post(f'/admin/tournament/{tid}/team/add',
                                      json={'name': first + '\u200b'})
        assert r.status_code == 400 and 'already exists' in r.get_json()['error']
        r = authenticated_client.post(f'/admin/tournament/{tid}/team/{ids[1]}/edit',
                                      json={'name': '\u3164'})
        assert r.status_code == 400

    def test_real_names_are_kept_unchanged(self, app, client):
        with app.app_context():
            _make()
        for name in ('\U0001F468\u200d\U0001F469\u200d\U0001F467 Bots', 'Ünïcødé', 'R&D', '❤\ufe0f Bots'):
            r = client.post('/api/register/team', json={'code': 'CUP001', 'team_name': name})
            assert r.status_code == 200, (name, r.get_json())
            assert r.get_json()['team']['name'] == name


# ------------------------------------------------------------ R4.3 / r4.4

class TestThrottle:
    def test_failed_attempts_do_not_lock_out_real_teams(self, app, client):
        with app.app_context():
            _make(require_email=True)
        for i in range(25):
            r = client.post('/register/team', data={'tournament_code': 'CUP001', 'team_name': f'T{i}',
                                                    'email': 'ann@gmail'})
            assert 'Please enter a valid email address' in _flashes(client)
        r = client.post('/register/team', data={'tournament_code': 'CUP001', 'team_name': 'Real',
                                                'email': 'ann@gmail.com'})
        assert '/register/success/' in r.headers['Location']

    def test_more_than_twenty_teams_per_address(self, app, client):
        with app.app_context():
            _make(max_teams=64)
        codes = [client.post('/api/register/team', json={'code': 'CUP001', 'team_name': f'Phone {i}'}).status_code
                 for i in range(30)]
        assert codes == [200] * 30
        assert REGISTRATIONS_PER_MINUTE >= 30

    def test_a_flood_of_failures_is_still_stopped(self, app, client):
        with app.app_context():
            _make()
        for _ in range(FAILED_REGISTRATIONS_PER_MINUTE):
            assert client.post('/api/register/team', json={'code': 'CUP001', 'team_name': ''}).status_code == 400
        r = client.post('/api/register/team', json={'code': 'CUP001', 'team_name': 'Good'})
        assert r.status_code == 429
        # Another address is not affected
        r = client.post('/api/register/team', json={'code': 'CUP001', 'team_name': 'Good'},
                        environ_base={'REMOTE_ADDR': '10.0.0.7'})
        assert r.status_code == 200

    def test_x_forwarded_for_does_not_reset_the_limit(self, app, client):
        with app.app_context():
            _make(max_teams=128)
        for i in range(REGISTRATIONS_PER_MINUTE):
            assert client.post('/api/register/team',
                               json={'code': 'CUP001', 'team_name': f'S{i}'}).status_code == 200
        r = client.post('/api/register/team', json={'code': 'CUP001', 'team_name': 'Spoof'},
                        headers={'X-Forwarded-For': '9.9.9.9'})
        assert r.status_code == 429

    def test_window_slides(self, app, client, monkeypatch):
        import time as time_mod
        with app.app_context():
            _make(max_teams=128)
        now = [1000.0]
        monkeypatch.setattr(time_mod, 'monotonic', lambda: now[0])
        for i in range(REGISTRATIONS_PER_MINUTE):
            client.post('/api/register/team', json={'code': 'CUP001', 'team_name': f'W{i}'})
        assert client.post('/api/register/team', json={'code': 'CUP001', 'team_name': 'Wx'}).status_code == 429
        now[0] += 61
        assert client.post('/api/register/team', json={'code': 'CUP001', 'team_name': 'Wy'}).status_code == 200


# ------------------------------------------------------------ r0.1

class TestAllTeamsAdd:
    def test_add_straight_into_a_tournament(self, app, authenticated_client):
        with app.app_context():
            tid, _ = _make()
        html = _text(authenticated_client.get('/admin/teams'))
        assert f'<option value="{tid}">Cup</option>' in html
        r = authenticated_client.post('/admin/teams', data={'tournament_id': str(tid), 'name': 'Foxtrot'})
        assert r.status_code == 302
        with app.app_context():
            team = Team.query.filter_by(name='Foxtrot').one()
            assert team.tournament_id == tid and team.is_confirmed
        assert 'Foxtrot' in _text(authenticated_client.get(f'/admin/tournament/{tid}/registrations'))

    def test_pool_team_needs_no_player_names(self, app, authenticated_client):
        html = _text(authenticated_client.get('/admin/teams'))
        assert re.search(r'name="player1"[^>]*required', html) is None
        authenticated_client.post('/admin/teams', data={'tournament_id': '', 'name': 'Pool Bots'})
        with app.app_context():
            team = Team.query.filter_by(name='Pool Bots').one()
            assert team.tournament_id is None and team.player1 == ''
        assert 'Team pool' in _text(authenticated_client.get('/admin/teams'))

    def test_started_tournaments_are_not_offered_and_refused(self, app, authenticated_client):
        with app.app_context():
            tid, ids = _make(n_teams=2)
            _start(tid, ids)
        assert f'<option value="{tid}">' not in _text(authenticated_client.get('/admin/teams'))
        authenticated_client.post('/admin/teams', data={'tournament_id': str(tid), 'name': 'Late'})
        assert 'The bracket has already been generated' in _flashes(authenticated_client)

    def test_tournament_rules_apply(self, app, authenticated_client):
        with app.app_context():
            tid, _ = _make(require_player_names=True)
        authenticated_client.post('/admin/teams', data={'tournament_id': str(tid), 'name': 'NoPlayers'})
        assert 'Player 1 name is required' in _flashes(authenticated_client)


# ------------------------------------------------------------ r0.2 / r2.1

class TestAdminCards:
    def test_bye_is_labelled(self, app, authenticated_client):
        with app.app_context():
            tid, ids = _make(n_teams=5)
            _start(tid, ids)
        html = _text(authenticated_client.get(f'/admin/tournaments/{tid}'))
        assert '>Bye</span>' in html
        assert '>BYE<' in html.replace('\n', '')

    def test_swiss_bye_is_labelled(self, app, authenticated_client):
        with app.app_context():
            tid, ids = _make(n_teams=5, fmt='swiss')
            _start(tid, ids)
        html = _text(authenticated_client.get(f'/admin/tournaments/{tid}'))
        assert '>Bye</span>' in html

    def test_forfeit_and_withdrawn_are_labelled(self, app, authenticated_client):
        with app.app_context():
            tid, ids = _make(n_teams=4, fmt='round_robin')
            _start(tid, ids)
            out = ids[0]
            name = db.session.get(Team, out).name
        authenticated_client.post(f'/admin/tournament/{tid}/team/{out}/withdraw')
        html = _text(authenticated_client.get(f'/admin/tournaments/{tid}'))
        assert html.count('>Forfeit</span>') == 3
        assert f'{name} <span class="badge bg-secondary">Withdrawn</span>' in html

    def test_reset_forfeit_is_no_longer_labelled(self, app, authenticated_client):
        with app.app_context():
            tid, ids = _make(n_teams=4, fmt='round_robin')
            _start(tid, ids)
        authenticated_client.post(f'/admin/tournament/{tid}/team/{ids[0]}/withdraw')
        authenticated_client.post(f'/admin/tournament/{tid}/team/{ids[0]}/reinstate')
        with app.app_context():
            m = AuditLog.query.filter_by(action='match.forfeit').first().match_id
        authenticated_client.post(f'/admin/match/{m}/edit', data={'action': 'reset'})
        html = _text(authenticated_client.get(f'/admin/tournaments/{tid}'))
        assert html.count('>Forfeit</span>') == 2

    def test_played_match_still_says_done(self, app, authenticated_client):
        with app.app_context():
            tid, ids = _make(n_teams=4)
            _start(tid, ids)
            m = Match.query.filter_by(tournament_id=tid, is_current=True).one()
            m.team1_score = 3
            complete_match_with_winner(m, m.team1_id)
            db.session.commit()
        html = _text(authenticated_client.get(f'/admin/tournaments/{tid}'))
        assert '>Done</span>' in html and 'Forfeit' not in html.split('Edit Match Modal')[0]


# ------------------------------------------------------------ r0.3

class TestRemoveOnlyWhereItWorks:
    def test_bracket_teams_have_no_remove(self, app, authenticated_client):
        with app.app_context():
            tid, ids = _make(n_teams=2)
            pending = Team(name='Pending', player1='', player2='', tournament_id=tid, is_confirmed=False)
            db.session.add(pending)
            db.session.commit()
            pending_id = pending.id
            _start(tid, ids)
        html = _text(authenticated_client.get(f'/admin/tournament/{tid}/registrations'))
        assert 'rejectTeam(' not in _row(html, ids[0])
        assert 'rejectTeam(' in _row(html, pending_id)
        # A pending team that never played has no Withdraw either
        assert '/withdraw' not in _row(html, pending_id)

    def test_all_teams_page_has_no_delete_for_bracket_teams(self, app, authenticated_client):
        with app.app_context():
            tid, ids = _make(n_teams=2)
            _start(tid, ids)
            db.session.add(Team(name='Free', player1='', player2=''))
            db.session.commit()
            free = Team.query.filter_by(name='Free').one().id
        html = _text(authenticated_client.get('/admin/teams'))
        assert f'/admin/teams/{ids[0]}/delete' not in html
        assert f'/admin/teams/{free}/delete' in html
        assert 'In a bracket' in html


# ------------------------------------------------------------ r4.1

class TestFinishedStatusPage:
    def _register_and_finish(self, app, client):
        with app.app_context():
            _make(max_teams=4)
        r = client.post('/register/team', data={'tournament_code': 'CUP001', 'team_name': 'Alpha'})
        client.post('/register/team', data={'tournament_code': 'CUP001', 'team_name': 'Beta'})
        status_url = r.headers['Location']
        with app.app_context():
            t = Tournament.query.one()
            ids = [x.id for x in Team.query.order_by(Team.id)]
            _start(t.id, ids)
            m = Match.query.filter_by(tournament_id=t.id).one()
            m.team1_score = 3
            complete_match_with_winner(m, m.team1_id)
            db.session.commit()
            winner = m.team1.name
        return status_url, winner

    def test_shows_the_champion_not_watch_for_matches(self, app, client):
        status_url, winner = self._register_and_finish(app, client)
        html = _text(client.get(status_url))
        assert 'Tournament finished' in html
        assert 'Champion:' in html and winner in html
        assert 'Watch for your matches' not in html
        assert 'of 4' not in html and 'of 2' in html

    def test_before_the_start_shows_the_limit(self, app, client):
        with app.app_context():
            _make(max_teams=8)
        r = client.post('/register/team', data={'tournament_code': 'CUP001', 'team_name': 'Alpha'})
        html = _text(client.get(r.headers['Location']))
        assert 'Team #1 of up to 8' in html


# ------------------------------------------------------------ r4.3 / r5.2

def test_register_page_has_a_phone_layout(client):
    html = _text(client.get('/register/'))
    assert '@media (max-width: 576px)' in html
    assert 'overflow-wrap: anywhere' in html


# ------------------------------------------------------------ review follow-ups

class TestReviewFollowUps:
    def test_source_has_no_literal_invisible_characters(self):
        # Escapes, not the characters themselves: invisible and bidi
        # characters in source can't be reviewed and are easily lost
        import unicodedata
        from pathlib import Path
        src = Path(__file__).resolve().parents[1].joinpath('app', 'registration.py').read_text('utf-8')
        assert not [hex(ord(c)) for c in src if unicodedata.category(c) in ('Cf', 'Mn', 'Zs') and c != ' ']

    def test_other_invisible_marks_do_not_make_a_new_name(self, app):
        base = name_key('Robo One')
        # tag character, variation selector, no-break space
        for lookalike in ('Robo One\U000e0020', 'Robo One\ufe00', 'Robo\u00a0One'):
            assert name_key(lookalike) == base, ascii(lookalike)
        assert name_key('\U0001F468\u200d\U0001F469 Bots') != name_key('Bots')

    def test_stuck_submit_can_be_retried(self, app, client):
        with app.app_context():
            _make()
        html = _text(client.get('/register/tournament/CUP001'))
        assert 'setTimeout' in html and 'try again' in html

    def test_status_page_with_a_tie_for_first(self, app, client):
        with app.app_context():
            _make(max_teams=4, fmt='round_robin')
        urls = [client.post('/register/team', data={'tournament_code': 'CUP001', 'team_name': n}).headers['Location']
                for n in ('Ann Bots', 'Bob Bots', 'Cat Bots')]
        with app.app_context():
            t = Tournament.query.one()
            ids = [x.id for x in Team.query.order_by(Team.id)]
            _start(t.id, ids)
            # Each team beats one other 3-1: all three tied
            beats = {ids[0]: ids[1], ids[1]: ids[2], ids[2]: ids[0]}
            for m in Match.query.filter_by(tournament_id=t.id).all():
                winner = m.team1_id if beats[m.team1_id] == m.team2_id else m.team2_id
                m.team1_score, m.team2_score = (3, 1) if winner == m.team1_id else (1, 3)
                complete_match_with_winner(m, winner)
                db.session.commit()
        html = _text(client.get(urls[0]))
        assert 'Tournament finished' in html
        assert 'Tied for first' in html and 'Cat Bots' in html
        assert 'Champion:' not in html
