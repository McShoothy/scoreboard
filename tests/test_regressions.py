"""
Regression tests for bugs found during the project review.
"""
from datetime import datetime, timedelta, timezone

from app import db
from app.models import APIToken, Match, Team, Tournament


def _auth(raw):
    return {'Authorization': f'Bearer {raw}'}


# ---------------------------------------------------------------- input pages

class TestInputPages:
    def test_input_routes_render(self, authenticated_client, test_tournament, test_match):
        for url in (f'/input/tournament/{test_tournament}',
                    f'/input/tournament/{test_tournament}/remote',
                    f'/input/tournament/{test_tournament}/ipad',
                    f'/input/match/{test_match}'):
            resp = authenticated_client.get(url)
            assert resp.status_code == 200, url


# ------------------------------------------------------------ internal API

class TestInternalApi:
    def test_display_mode_requires_auth(self, client):
        resp = client.post('/api/display/mode', json={'mode': 'message'})
        assert resp.status_code == 401

    def test_display_mode_custom_message(self, authenticated_client, test_tournament):
        resp = authenticated_client.post('/api/display/mode',
                                         json={'mode': 'message', 'custom_message': '<b>hi</b>',
                                               'tournament_id': test_tournament})
        assert resp.status_code == 200
        # Stored as typed (no double escaping); output escaping protects pages
        assert resp.get_json()['custom_message'] == '<b>hi</b>'

    def test_tv_control_ignores_display_fields(self, app, authenticated_client):
        # What a TV shows comes from its tournament's display state only
        from app.models import TVSession
        with app.app_context():
            tv = TVSession(code='ABCDEF')
            db.session.add(tv)
            db.session.commit()
        resp = authenticated_client.post('/api/tv/ABCDEF/control',
                                         json={'mode': 'message', 'custom_message': 'hello'})
        assert resp.status_code == 200
        assert 'mode' not in resp.get_json()['tv_session']

    def test_timer_requires_auth(self, client, test_tournament):
        resp = client.post(f'/api/tournament/{test_tournament}/timer', json={'timer_duration': 1})
        assert resp.status_code == 401

    def test_timer_rejects_garbage(self, authenticated_client, test_tournament):
        resp = authenticated_client.post(f'/api/tournament/{test_tournament}/timer',
                                         json={'timer_duration': 'abc'})
        assert resp.status_code == 400

    def test_complete_rejects_foreign_winner(self, authenticated_client, test_match, test_teams):
        resp = authenticated_client.post(f'/api/match/{test_match}/complete',
                                         json={'winner_id': test_teams[3]})
        assert resp.status_code == 400

    def test_complete_twice_rejected(self, authenticated_client, test_match, test_teams):
        ok = authenticated_client.post(f'/api/match/{test_match}/complete',
                                       json={'winner_id': test_teams[0]})
        assert ok.status_code == 200
        again = authenticated_client.post(f'/api/match/{test_match}/complete',
                                          json={'winner_id': test_teams[1]})
        assert again.status_code == 400

    def test_full_bracket_plays_through(self, app, authenticated_client, test_tournament):
        """Play a 5-team single-elim bracket to the end via the API."""
        from app.brackets import create_single_elimination_bracket
        with app.app_context():
            ids = []
            for i in range(5):
                t = Team(name=f'X{i}', player1='a', player2='b', tournament_id=test_tournament)
                db.session.add(t)
                db.session.commit()
                ids.append(t.id)
            create_single_elimination_bracket(test_tournament, ids)

        for _ in range(10):
            with app.app_context():
                cur = Match.query.filter_by(tournament_id=test_tournament, is_current=True).all()
                if not cur:
                    break
                assert len(cur) == 1
                m = cur[0]
                mid, winner = m.id, m.team1_id
            resp = authenticated_client.post(f'/api/match/{mid}/complete', json={'winner_id': winner})
            assert resp.status_code == 200

        with app.app_context():
            final = Match.query.filter_by(tournament_id=test_tournament).order_by(
                Match.round_number.desc()).first()
            assert final.is_completed and final.winner_id
            assert Match.query.filter_by(tournament_id=test_tournament, is_completed=False).count() == 0


# ------------------------------------------------------------ external API

class TestExternalApiTokens:
    def test_expiring_token_works(self, app, client, test_tournament):
        with app.app_context():
            token, raw = APIToken.create_token(
                name='exp', admin_id=1, permissions=['tournament:read'],
                expires_at=datetime.now(timezone.utc) + timedelta(days=1))
            db.session.add(token)
            db.session.commit()
        resp = client.get(f'/ext/v1/tournament/{test_tournament}', headers=_auth(raw))
        assert resp.status_code == 200

    def test_expired_token_rejected(self, app, client, test_tournament):
        with app.app_context():
            token, raw = APIToken.create_token(
                name='exp', admin_id=1, permissions=['tournament:read'],
                expires_at=datetime.now(timezone.utc) - timedelta(days=1))
            db.session.add(token)
            db.session.commit()
        resp = client.get(f'/ext/v1/tournament/{test_tournament}', headers=_auth(raw))
        assert resp.status_code == 401

    def test_tournament_scoped_token_cannot_touch_other_tournament(self, app, client, test_tournament):
        with app.app_context():
            other = Tournament(name='Other')
            db.session.add(other)
            db.session.commit()
            a = Team(name='A', player1='a', player2='b', tournament_id=other.id)
            b = Team(name='B', player1='a', player2='b', tournament_id=other.id)
            db.session.add_all([a, b])
            db.session.commit()
            m = Match(tournament_id=other.id, round_number=1, match_number=1,
                      team1_id=a.id, team2_id=b.id)
            db.session.add(m)
            token, raw = APIToken.create_token(
                name='scoped', admin_id=1, tournament_id=test_tournament)
            db.session.add(token)
            db.session.commit()
            other_id, match_id = other.id, m.id

        assert client.get(f'/ext/v1/tournament/{other_id}', headers=_auth(raw)).status_code == 403
        assert client.post(f'/ext/v1/match/{match_id}/add-point', json={'team': 1},
                           headers=_auth(raw)).status_code == 403
        assert client.get(f'/ext/v1/tournament/{test_tournament}', headers=_auth(raw)).status_code == 200

    def test_bad_score_is_400(self, client, test_match, api_token):
        resp = client.post(f'/ext/v1/match/{test_match}/score',
                           json={'team1_score': 'abc'}, headers=_auth(api_token))
        assert resp.status_code == 400


# ------------------------------------------------------------ admin flows

class TestAdminFlows:
    def test_start_tournament_twice_does_not_duplicate(self, app, authenticated_client,
                                                       test_tournament, test_teams):
        url = f'/admin/tournament/{test_tournament}/start'
        assert authenticated_client.post(url).status_code == 200
        with app.app_context():
            count = Match.query.filter_by(tournament_id=test_tournament).count()
        assert authenticated_client.post(url).status_code == 400
        with app.app_context():
            assert Match.query.filter_by(tournament_id=test_tournament).count() == count

    def test_add_user_requires_fields(self, app, authenticated_client):
        resp = authenticated_client.post('/admin/users/add', data={'username': '', 'password': ''})
        assert resp.status_code == 302
        with app.app_context():
            from app.models import Admin
            assert Admin.query.filter_by(username='').count() == 0

    def test_bad_timer_input_does_not_500(self, authenticated_client):
        resp = authenticated_client.post('/admin/tournaments', data={
            'name': 'T', 'timer_minutes': 'x', 'registration_mode': 'open'})
        assert resp.status_code == 302

    def test_advance_to_playoffs_single_current(self, app, authenticated_client):
        from app.brackets import create_round_robin_playoffs
        with app.app_context():
            t = Tournament(name='RR', format='round_robin_playoffs')
            db.session.add(t)
            db.session.commit()
            ids = []
            for i in range(4):
                team = Team(name=f'R{i}', player1='a', player2='b', tournament_id=t.id)
                db.session.add(team)
                db.session.commit()
                ids.append(team.id)
            create_round_robin_playoffs(t.id, ids)
            # Finish all but one group match so a group match is still current
            group = Match.query.filter_by(tournament_id=t.id, match_type='group').all()
            for m in group:
                m.is_current = False
                m.is_completed = True
                m.winner_id = m.team1_id
                m.team1_score = 3
            group[-1].is_completed = False
            group[-1].winner_id = None
            group[-1].is_current = True
            db.session.commit()
            t_id = t.id
        authenticated_client.post(f'/admin/tournaments/{t_id}/advance-to-playoffs')
        with app.app_context():
            assert Match.query.filter_by(tournament_id=t_id, is_current=True).count() == 1

    def test_delete_tournament_deactivates_scoped_tokens(self, app, authenticated_client, test_tournament):
        with app.app_context():
            token, raw = APIToken.create_token(name='s', admin_id=1, tournament_id=test_tournament)
            db.session.add(token)
            db.session.commit()
        authenticated_client.post(f'/admin/tournaments/{test_tournament}/delete')
        with app.app_context():
            tok = APIToken.query.filter_by(name='s').first()
            assert tok.is_active is False


# ------------------------------------------------------------ models

class TestRegistrationRules:
    def test_can_register_without_max_teams(self, app, test_tournament):
        with app.app_context():
            t = db.session.get(Tournament, test_tournament)
            t.max_teams = None
            db.session.commit()
            assert t.can_register()[0] is True
            assert t.to_public_dict()['spots_remaining'] is None

    def test_registration_deadline_comparison(self, app, test_tournament):
        with app.app_context():
            t = db.session.get(Tournament, test_tournament)
            t.registration_deadline = datetime.now(timezone.utc) - timedelta(hours=1)
            db.session.commit()
            db.session.expire_all()
            t = db.session.get(Tournament, test_tournament)
            ok, msg = t.can_register()
            assert ok is False and 'deadline' in msg
