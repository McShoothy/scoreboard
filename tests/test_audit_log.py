"""
Audit log: every state-changing action is recorded with who did it (admin,
api:<token>, tv:<code>, public, system) and where from, atomically with the
change; nothing secret is ever stored; the /admin/audit page escapes and
filters it.
"""
import json
from datetime import timedelta

import pytest

from app import audit, db, socketio
from app.brackets import complete_match_with_winner, generate_bracket
from app.models import Admin, APIToken, AuditLog, DisplayState, Match, Team, Tournament, TVSession, utc_now


def rows(action=None, **filters):
    q = AuditLog.query
    if action:
        q = q.filter_by(action=action)
    if filters:
        q = q.filter_by(**filters)
    return q.order_by(AuditLog.id).all()


def all_text():
    """Every stored audit value, for 'never stores a secret' checks."""
    return ' '.join(f'{r.actor} {r.source} {r.action} {r.summary} {r.details}' for r in AuditLog.query.all())


@pytest.fixture
def bracket(app):
    """A started 4-team single elimination tournament."""
    with app.app_context():
        t = Tournament(name='Main Event', format='single_elimination', status='in_progress')
        db.session.add(t)
        db.session.commit()
        ids = []
        for name in ('Servo Squad', 'Gear Grinders', 'Bolt Bros', 'Chip Champs'):
            team = Team(name=name, player1='a', player2='b', tournament_id=t.id)
            db.session.add(team)
            db.session.commit()
            ids.append(team.id)
        generate_bracket(t.id, 'single_elimination', ids)
        cur = Match.query.filter_by(tournament_id=t.id, is_current=True).one()
        AuditLog.query.delete()
        db.session.commit()
        return {'tid': t.id, 'mid': cur.id, 't1': cur.team1_id, 't2': cur.team2_id}


# ---------------------------------------------------------------- record()

class TestRecord:
    def test_outside_a_request_is_system(self):
        # Not the `app` fixture: pytest-flask pushes a request context for it
        from app import create_app
        from tests.conftest import TestConfig
        with create_app(TestConfig).app_context():
            entry = audit.record('test.action', 'hello', tournament_id=5, details={'x': 1})
            db.session.commit()
            assert (entry.actor, entry.source, entry.tournament_id) == ('system', 'system', 5)
            assert json.loads(entry.details) == {'x': 1}

    def test_only_added_to_the_session(self, app):
        with app.app_context():
            audit.record('test.action', 'rolled back')
            db.session.rollback()
            assert AuditLog.query.filter_by(action='test.action').count() == 0

    def test_never_raises(self, app, monkeypatch):
        import app.models as models

        class Broken:
            def __init__(self, *a, **kw):
                raise RuntimeError('boom')
        monkeypatch.setattr(models, 'AuditLog', Broken)
        with app.app_context():
            assert audit.record('x', 'y') is None

    def test_broken_audit_does_not_break_scoring(self, app, authenticated_client, bracket, monkeypatch):
        monkeypatch.setattr(audit, 'current_actor', lambda: 1 / 0)
        r = authenticated_client.post(f'/api/match/{bracket["mid"]}/score', json={'team1_score': 2})
        assert r.status_code == 200
        with app.app_context():
            assert db.session.get(Match, bracket['mid']).team1_score == 2

    def test_secret_detail_keys_are_redacted(self, app):
        with app.app_context():
            entry = audit.record('x', 'y', details={'password': 'hunter22', 'nested': {'token': 'abc',
                                                    'password_hash': 'h', 'name': 'ok'}})
            d = json.loads(entry.details)
            assert d == {'password': '[redacted]', 'nested': {'token': '[redacted]',
                                                              'password_hash': '[redacted]', 'name': 'ok'}}

    def test_long_summary_is_clipped(self, app):
        with app.app_context():
            entry = audit.record('x', 'y' * 500)
            db.session.commit()
            assert len(entry.summary) == 300

    def test_history_has_no_foreign_key(self):
        assert not AuditLog.__table__.c.tournament_id.foreign_keys
        assert not AuditLog.__table__.c.match_id.foreign_keys


# ---------------------------------------------------------------- matches & display

class TestMatchActions:
    def test_rest_score_change_with_before_after(self, app, authenticated_client, bracket):
        authenticated_client.post(f'/api/match/{bracket["mid"]}/score', json={'team1_score': 3, 'team2_score': 1},
                                  headers={'Referer': f'http://localhost/input/tournament/{bracket["tid"]}/ipad'})
        authenticated_client.post(f'/api/match/{bracket["mid"]}/score', json={'team1_score': 3, 'team2_score': 1})
        with app.app_context():
            (r,) = rows('match.score')  # the no-op second update is not recorded
            assert (r.actor, r.source, r.tournament_id, r.match_id) == ('testadmin', 'ipad', bracket['tid'], bracket['mid'])
            assert r.summary.startswith('Score 3–1: ') and '(was 0–0)' in r.summary
            assert json.loads(r.details) == {'before': [0, 0], 'after': [3, 1]}

    def test_socket_score_change(self, app, authenticated_client, bracket):
        ipad = socketio.test_client(app, flask_test_client=authenticated_client)
        ipad.emit('update_score', {'match_id': bracket['mid'], 'team1_score': 1, 'team2_score': 0})
        with app.app_context():
            (r,) = rows('match.score')
            assert (r.actor, r.source) == ('testadmin', 'socket')

    def test_complete_swap_set_current(self, app, authenticated_client, bracket):
        tid, mid = bracket['tid'], bracket['mid']
        authenticated_client.post(f'/api/match/{mid}/swap-teams')
        with app.app_context():
            other = Match.query.filter(Match.tournament_id == tid, Match.round_number == 1,
                                       Match.id != mid).one().id
        authenticated_client.post(f'/api/match/{other}/set-current')
        authenticated_client.post(f'/api/match/{mid}/set-current')
        authenticated_client.post(f'/api/match/{mid}/score', json={'team1_score': 3, 'team2_score': 1})
        authenticated_client.post(f'/api/match/{mid}/complete', json={'winner_id': bracket['t2']})
        with app.app_context():
            (swap,) = rows('match.swap')
            t1, t2 = (db.session.get(Team, bracket[k]).name for k in ('t1', 't2'))
            assert swap.match_id == mid and swap.summary == f'Swapped sides: now {t2} vs {t1}'
            assert [r.match_id for r in rows('match.set_current')] == [other, mid]
            (done,) = rows('match.complete')
            details = json.loads(done.details)
            assert details['winner_id'] == bracket['t2'] and done.summary.startswith(details['winner'])

    def test_countdown_and_display_changes(self, app, authenticated_client, bracket):
        tid = bracket['tid']
        ipad = socketio.test_client(app, flask_test_client=authenticated_client)
        ipad.emit('start_countdown', {'tournament_id': tid, 'timer_duration': 90})
        authenticated_client.post('/api/display/mode', json={'tournament_id': tid, 'mode': 'bracket'})
        authenticated_client.post('/api/display/mode', json={'tournament_id': tid, 'mode': 'message',
                                                             'custom_message': 'Back in 5'})
        authenticated_client.post('/api/display/mode', json={'tournament_id': tid, 'mode': 'winner',
                                                             'winner_team_id': bracket['t1']})
        authenticated_client.post('/api/display/theme', json={'tournament_id': tid, 'theme': 'neon'})
        authenticated_client.post('/api/display/theme', json={'tournament_id': tid, 'theme': 'neon'})
        with app.app_context():
            (cd,) = rows('match.countdown')
            assert cd.match_id == bracket['mid'] and '1:30' in cd.summary and cd.source == 'socket'
            assert [r.action for r in AuditLog.query.filter(AuditLog.action.like('display.%'))
                    .order_by(AuditLog.id)] == ['display.mode', 'display.message', 'display.winner', 'display.theme']
            winner = rows('display.winner')[0]
            assert db.session.get(Team, bracket['t1']).name in winner.summary
            assert 'Back in 5' in rows('display.message')[0].summary

    def test_tv_countdown_finished_is_attributed_to_the_tv(self, app, bracket):
        tv = app.test_client()
        html = tv.get(f'/display/live/{bracket["tid"]}').get_data(as_text=True)
        with app.app_context():
            code = TVSession.query.one().code
            state = DisplayState.for_tournament(bracket['tid'])
            state.mode = 'countdown'
            db.session.commit()
        assert tv.post('/api/display/mode', json={'tournament_id': bracket['tid'],
                                                  'mode': 'scoreboard'}).status_code == 200
        with app.app_context():
            assert rows('display.mode')[-1].actor == f'tv:{code}'
            assert rows('tv.assign')[0].actor == f'tv:{code}'
        assert html

    def test_admin_match_edit_before_after(self, app, authenticated_client, bracket):
        url = f'/admin/match/{bracket["mid"]}/edit'
        base = {'team1_id': str(bracket['t1']), 'team2_id': str(bracket['t2'])}
        authenticated_client.post(url, data={**base, 'team1_score': '2', 'team2_score': '1',
                                             'action': 'mark_complete', 'winner_id': str(bracket['t1'])})
        authenticated_client.post(url, data={**base, 'action': 'reset'})
        authenticated_client.post(url, data={**base, 'team1_score': '5', 'team2_score': '4'})
        with app.app_context():
            (done,) = rows('match.complete')
            t1 = db.session.get(Team, bracket['t1']).name
            assert done.source == 'admin' and f'{t1} beat ' in done.summary and '2–1' in done.summary
            (reset,) = rows('match.reset')
            d = json.loads(reset.details)
            assert d['before']['is_completed'] is True and d['after']['is_completed'] is False
            (edit,) = rows('match.edit')
            assert '0–0 → 5–4' in edit.summary

    def test_external_api_actor_is_the_token(self, app, client, bracket, api_token):
        h = {'Authorization': f'Bearer {api_token}'}
        client.post(f'/ext/v1/match/{bracket["mid"]}/add-point', json={'team': 1}, headers=h)
        client.post(f'/ext/v1/match/{bracket["mid"]}/score', json={'team1_score': 4}, headers=h)
        client.post(f'/ext/v1/match/{bracket["mid"]}/complete', json={'winner_id': bracket['t1']}, headers=h)
        with app.app_context():
            entries = rows()
            assert [r.action for r in entries] == ['match.score', 'match.score', 'match.complete']
            assert {(r.actor, r.source) for r in entries} == {('api:Test Token', 'external_api')}
            assert api_token not in all_text()


# ---------------------------------------------------------------- tournaments & teams

class TestTournamentAndTeamActions:
    def test_tournament_lifecycle(self, app, authenticated_client):
        authenticated_client.post('/admin/tournaments', data={
            'name': 'Spring Cup', 'format': 'single_elimination', 'registration_mode': 'open'})
        with app.app_context():
            t = Tournament.query.filter_by(name='Spring Cup').one()
            tid, code = t.id, t.registration_code
            (created,) = rows('tournament.create')
            assert created.tournament_id == tid and created.actor == 'testadmin' and created.source == 'admin'
        # Public registration
        public = app.test_client()
        public.post('/register/team', data={'tournament_code': code, 'team_name': 'Walk Ins'})
        public.post('/api/register/team', json={'code': code, 'team_name': 'Robo Pals'})
        r = authenticated_client.post(f'/admin/tournament/{tid}/team/add', json={'name': 'Late Team'})
        assert r.status_code == 200
        with app.app_context():
            regs = rows('team.register')
            assert [(r.actor, r.source) for r in regs] == [('public', 'registration')] * 2
            assert rows('team.add')[0].tournament_id == tid
            walk_ins = Team.query.filter_by(name='Walk Ins').one().id
            extra = Team.query.filter_by(name='Robo Pals').one().id
        authenticated_client.post(f'/admin/tournament/{tid}/team/{walk_ins}/confirm')
        authenticated_client.post(f'/admin/tournament/{tid}/team/{walk_ins}/checkin')
        authenticated_client.post(f'/admin/tournament/{tid}/team/{extra}/reject')
        authenticated_client.post(f'/admin/tournament/{tid}/registration/toggle')
        authenticated_client.post(f'/admin/tournament/{tid}/regenerate-code')
        with app.app_context():
            for action in ('team.checkin', 'team.reject', 'tournament.registration',
                           'tournament.registration_code'):
                assert rows(action), action
            new_code = db.session.get(Tournament, tid).registration_code
            assert new_code not in all_text()
            for i in range(2):
                db.session.add(Team(name=f'Extra {i}', player1='a', player2='b', tournament_id=tid))
            db.session.commit()
        r = authenticated_client.post(f'/admin/tournament/{tid}/start')
        assert r.get_json()['success'], r.get_json()
        with app.app_context():
            assert rows('tournament.start')[0].tournament_id == tid
            (gen,) = rows('bracket.generate')
            assert gen.tournament_id == tid and 'matches' in gen.summary
        # A running tournament is deleted only with its name typed
        authenticated_client.post(f'/admin/tournaments/{tid}/delete', data={'confirm_name': 'Spring Cup'})
        with app.app_context():
            (deleted,) = rows('tournament.delete')
            assert deleted.tournament_id == tid and 'Spring Cup' in deleted.summary
            # History survives the tournament
            assert AuditLog.query.filter_by(tournament_id=tid).count() >= 8
        page = authenticated_client.get(f'/admin/audit?tournament_id={tid}').get_data(as_text=True)
        assert f'#{tid} (deleted)' in page

    def test_direct_tournament_with_bracket(self, app, authenticated_client):
        with app.app_context():
            ids = []
            for i in range(4):
                t = Team(name=f'Global {i}', player1='a', player2='b')
                db.session.add(t)
                db.session.commit()
                ids.append(t.id)
        authenticated_client.post('/admin/tournaments', data={
            'name': 'Quick', 'format': 'round_robin', 'registration_mode': 'closed',
            'teams': [str(i) for i in ids]})
        with app.app_context():
            tid = Tournament.query.filter_by(name='Quick').one().id
            assert rows('tournament.create')[0].tournament_id == tid
            assert rows('bracket.generate')[0].tournament_id == tid

    def test_global_team_add_and_delete(self, app, authenticated_client):
        authenticated_client.post('/admin/teams', data={'name': 'Lonely', 'player1': 'a', 'player2': 'b'})
        with app.app_context():
            team_id = Team.query.filter_by(name='Lonely').one().id
        authenticated_client.post(f'/admin/teams/{team_id}/delete')
        with app.app_context():
            assert rows('team.add') and rows('team.delete')

    def test_playoffs_and_swiss(self, app, authenticated_client):
        with app.app_context():
            tids = {}
            for fmt in ('round_robin_playoffs', 'swiss'):
                t = Tournament(name=fmt, format=fmt)
                db.session.add(t)
                db.session.commit()
                ids = []
                for i in range(4):
                    team = Team(name=f'{fmt[:5]} {i}', player1='a', player2='b', tournament_id=t.id)
                    db.session.add(team)
                    db.session.commit()
                    ids.append(team.id)
                generate_bracket(t.id, fmt, ids)
                while (m := Match.query.filter_by(tournament_id=t.id, is_current=True).first()) \
                        and m.match_type == 'group':
                    m.team1_score = 2
                    complete_match_with_winner(m, m.team1_id)
                    db.session.commit()
                tids[fmt] = t.id
        authenticated_client.post(f'/admin/tournaments/{tids["round_robin_playoffs"]}/advance-to-playoffs')
        authenticated_client.post(f'/admin/tournaments/{tids["swiss"]}/swiss/next-round')
        with app.app_context():
            (seed,) = rows('playoffs.seed')
            assert seed.tournament_id == tids['round_robin_playoffs'] and ' vs ' in seed.summary
            (swiss,) = rows('swiss.next_round')
            assert swiss.tournament_id == tids['swiss'] and json.loads(swiss.details) == {'round': 2}

    def test_tv_assigned(self, app, authenticated_client, bracket):
        with app.app_context():
            db.session.add(TVSession(code='ABCDEF'))
            db.session.commit()
        authenticated_client.post('/api/tv/ABCDEF/control', json={'tournament_id': bracket['tid']})
        authenticated_client.post('/api/tv/ABCDEF/control', json={'tournament_id': bracket['tid']})
        with app.app_context():
            (r,) = rows('tv.assign')
            assert 'ABCDEF' in r.summary and 'Main Event' in r.summary and r.actor == 'testadmin'

    def test_refresh_screens(self, app, authenticated_client, bracket):
        ipad = socketio.test_client(app, flask_test_client=authenticated_client)
        ipad.emit('refresh_display', {'tournament_id': bracket['tid']})
        with app.app_context():
            assert rows('display.refresh')[0].tournament_id == bracket['tid']


# ---------------------------------------------------------------- users, tokens, login

class TestSecurityActions:
    def test_users(self, app, authenticated_client):
        authenticated_client.post('/admin/users/add', data={'username': 'helper', 'password': 'Sup3rSecret!'})
        with app.app_context():
            uid = Admin.query.filter_by(username='helper').one().id
        authenticated_client.post(f'/admin/users/{uid}/change-password', data={'password': 'An0therSecret!'})
        authenticated_client.post(f'/admin/users/{uid}/delete')
        with app.app_context():
            assert [r.action for r in rows() if r.actor != 'system'] == ['user.create', 'user.password', 'user.delete']
            text = all_text()
            assert 'Sup3rSecret!' not in text and 'An0therSecret!' not in text and 'scrypt' not in text

    def test_api_tokens(self, app, authenticated_client):
        r = authenticated_client.post('/admin/api-tokens/create', json={'name': 'Robot'})
        raw = r.get_json()['token']
        token_id = r.get_json()['token_info']['id']
        authenticated_client.post(f'/admin/api-tokens/{token_id}/revoke')
        authenticated_client.post(f'/admin/api-tokens/{token_id}/delete')
        with app.app_context():
            assert [r.action for r in rows() if r.actor != 'system'] == ['api_token.create', 'api_token.revoke', 'api_token.delete']
            text = all_text()
            assert raw not in text and APIToken.hash_token(raw) not in text
            assert 'Robot' in rows('api_token.create')[0].summary

    def test_login_success_and_failure(self, app, client):
        client.post('/login', data={'username': 'testadmin', 'password': 'wrong-pass-123'})
        client.post('/login', data={'username': 'nobody', 'password': 'Guess1234'})
        client.post('/login', data={'username': 'testadmin', 'password': 'testpassword'})
        with app.app_context():
            failed = rows('auth.login_failed')
            assert [r.actor for r in failed] == ['testadmin', 'nobody']
            assert all(r.source == 'admin' for r in failed)
            (ok,) = rows('auth.login')
            assert ok.actor == 'testadmin'
            text = all_text()
            assert 'wrong-pass-123' not in text and 'Guess1234' not in text and 'testpassword' not in text


# ---------------------------------------------------------------- the page

class TestAuditPage:
    def test_requires_login(self, client):
        r = client.get('/admin/audit')
        assert r.status_code == 302 and '/login' in r.headers['Location']

    def test_escapes_everything(self, app, authenticated_client):
        evil = '<script>alert(1)</script>'
        with app.app_context():
            t = Tournament(name=f'T {evil}')
            db.session.add(t)
            db.session.commit()
            e = audit.record('x.' + evil, f'Summary {evil}', tournament_id=t.id, details={'note': evil})
            e.actor = f'actor {evil}'
            db.session.commit()
        page = authenticated_client.get('/admin/audit').get_data(as_text=True)
        assert evil not in page
        assert page.count('&lt;script&gt;alert(1)&lt;/script&gt;') >= 4

    def test_newest_first_ago_and_nav(self, app, authenticated_client):
        with app.app_context():
            old = audit.record('old.action', 'first entry')
            old.created_at = utc_now() - timedelta(minutes=5)
            audit.record('new.action', 'second entry')
            db.session.commit()
        page = authenticated_client.get('/admin/audit').get_data(as_text=True)
        assert page.index('second entry') < page.index('first entry')
        assert '5 min ago' in page and 'just now' in page
        assert '+00:00' in page
        assert 'href="/admin/audit"' in authenticated_client.get('/admin/').get_data(as_text=True)

    def test_filters(self, app, authenticated_client):
        with app.app_context():
            audit.record('match.score', 'A', tournament_id=1, match_id=10).actor = 'alice'
            audit.record('match.score', 'B', tournament_id=2, match_id=20).actor = 'bob'
            audit.record('match.complete', 'C', tournament_id=1, match_id=10).actor = 'api:Robot'
            audit.record('display.mode', 'D', tournament_id=1).actor = 'tv:ABC123'
            db.session.commit()

        def summaries(query):
            page = authenticated_client.get('/admin/audit' + query).get_data(as_text=True)
            marker = '<td class="small">\n                            {}\n'
            found = [s for s in 'ABCD' if marker.format(s) in page]
            return sorted(found, key=lambda s: page.index(marker.format(s)))

        # Score taps (match.score) are hidden unless asked for
        assert summaries('') == ['D', 'C']
        assert summaries('?scores=show') == ['D', 'C', 'B', 'A']
        assert summaries('?tournament_id=1&scores=show') == ['D', 'C', 'A']
        assert summaries('?action=match.score') == ['B', 'A']
        assert summaries('?match_id=10') == ['C', 'A']
        assert summaries('?actor=ROB') == ['C']  # case-insensitive "contains"
        assert summaries('?actor=BO&scores=show') == ['C', 'B']
        assert summaries('?actor=tv:') == ['D']
        assert summaries('?actor=%25') == []  # LIKE wildcards are literal
        assert summaries('?tournament_id=1&action=match.score&match_id=10&actor=ali') == ['A']
        assert summaries('?match_id=abc') == ['D', 'C']  # bad input: no filter, no 500

    def test_keyset_pagination(self, app, authenticated_client):
        with app.app_context():
            for i in range(150):
                audit.record('bulk', f'entry-{i:03d}', tournament_id=7)
            audit.record('other', 'not in filter', tournament_id=8)
            db.session.commit()
        page = authenticated_client.get('/admin/audit?tournament_id=7').get_data(as_text=True)
        assert page.count('entry-') == 100 and 'entry-149' in page and 'entry-049' not in page
        import re
        older = re.search(r'href="([^"]+)"[^>]*id="audit-older"', page).group(1).replace('&amp;', '&')
        assert 'tournament_id=7' in older and 'before=' in older
        page2 = authenticated_client.get(older).get_data(as_text=True)
        assert page2.count('entry-') == 50 and 'entry-049' in page2 and 'entry-050' not in page2
        assert 'id="audit-older"' not in page2 and 'not in filter' not in page2

    def test_history_link_on_tournament_view(self, app, authenticated_client, bracket):
        page = authenticated_client.get(f'/admin/tournaments/{bracket["tid"]}').get_data(as_text=True)
        assert f'href="/admin/audit?match_id={bracket["mid"]}"' in page and 'History' in page
        authenticated_client.post(f'/api/match/{bracket["mid"]}/score', json={'team1_score': 1})
        history = authenticated_client.get(f'/admin/audit?match_id={bracket["mid"]}').get_data(as_text=True)
        assert 'Score 1–0' in history and 'Main Event' in history


# ---------------------------------------------------------------- review regressions

def _commit_log(app):
    """Record SQL statements and commits (after_commit) in order."""
    from sqlalchemy import event
    events = []

    def on_sql(conn, cursor, statement, *args):
        events.append(statement.strip().split('\n')[0].upper().replace('"', ''))

    def on_commit(session):
        events.append('COMMIT')
    return events, on_sql, on_commit


def _same_commit(events, change_prefix):
    """The audit INSERT and the change's statement are in the same transaction."""
    tx, txs = [], []
    for e in events:
        if e == 'COMMIT':
            txs.append(tx)
            tx = []
        else:
            tx.append(e)
    with_change = [t for t in txs if any(s.startswith(change_prefix) for s in t)]
    assert with_change, events
    return any(any(s.startswith('INSERT INTO AUDIT_LOG') for s in t) for t in with_change)


class TestAtomicWithTheChange:
    def _run(self, app, fn):
        from sqlalchemy import event
        events, on_sql, on_commit = _commit_log(app)
        event.listen(db.engine, 'before_cursor_execute', on_sql)
        event.listen(db.session, 'after_commit', on_commit)
        try:
            fn()
        finally:
            event.remove(db.engine, 'before_cursor_execute', on_sql)
            event.remove(db.session, 'after_commit', on_commit)
        return events

    def test_swiss_next_round(self, app, authenticated_client):
        with app.app_context():
            t = Tournament(name='Sw', format='swiss')
            db.session.add(t)
            db.session.commit()
            ids = []
            for i in range(4):
                team = Team(name=f'Sw {i}', player1='a', player2='b', tournament_id=t.id)
                db.session.add(team)
                db.session.commit()
                ids.append(team.id)
            generate_bracket(t.id, 'swiss', ids)
            for m in Match.query.filter_by(tournament_id=t.id).all():
                complete_match_with_winner(m, m.team1_id)
            db.session.commit()
            tid = t.id
        events = self._run(app, lambda: authenticated_client.post(f'/admin/tournaments/{tid}/swiss/next-round'))
        assert _same_commit(events, 'INSERT INTO MATCH')

    def test_public_registration(self, app, client):
        with app.app_context():
            t = Tournament(name='Open', format='single_elimination', registration_open=True,
                           registration_code='OPEN01', status='registration', require_player_names=False)
            db.session.add(t)
            db.session.commit()
        events = self._run(app, lambda: client.post('/api/register/team', json={
            'code': 'OPEN01', 'team_name': 'Newcomers', 'player1': 'a', 'player2': 'b'}))
        with app.app_context():
            assert Team.query.filter_by(name='Newcomers').count() == 1
        assert _same_commit(events, 'INSERT INTO TEAM')

    def test_closed_tournament_create(self, app, authenticated_client):
        with app.app_context():
            ids = []
            for i in range(4):
                t = Team(name=f'G {i}', player1='a', player2='b')
                db.session.add(t)
                db.session.commit()
                ids.append(t.id)
        events = self._run(app, lambda: authenticated_client.post('/admin/tournaments', data={
            'name': 'Atomic', 'format': 'single_elimination', 'registration_mode': 'closed',
            'teams': [str(i) for i in ids]}))
        assert _same_commit(events, 'INSERT INTO TOURNAMENT')

    def test_closed_tournament_with_too_few_teams_leaves_nothing(self, app, authenticated_client):
        authenticated_client.post('/admin/tournaments', data={
            'name': 'Empty', 'format': 'single_elimination', 'registration_mode': 'closed', 'teams': []})
        with app.app_context():
            assert Tournament.query.filter_by(name='Empty').count() == 0
            assert not rows('tournament.create')

    def test_ipad_complete_records_the_display_change_in_the_same_commit(
            self, app, authenticated_client, bracket):
        with app.app_context():
            DisplayState.for_tournament(bracket['tid']).mode = 'scoreboard'
            db.session.commit()
        events = self._run(app, lambda: authenticated_client.post(
            f'/api/match/{bracket["mid"]}/complete', json={'winner_id': bracket['t1']}))
        with app.app_context():
            (display,) = rows('display.mode')
            assert display.tournament_id == bracket['tid'] and '→ waiting' in display.summary
            assert DisplayState.for_tournament(bracket['tid']).mode == 'waiting'
        # The result, the switch to 'waiting' and both audit rows: one commit
        assert _same_commit(events, 'UPDATE MATCH SET WINNER_ID')
        tx = []
        for e in events:
            if e == 'COMMIT':
                if any(s.startswith('UPDATE MATCH SET WINNER_ID') for s in tx):
                    assert any(s.startswith('UPDATE DISPLAY_STATE SET MODE') for s in tx), tx
                tx = []
            else:
                tx.append(e)


class TestSourcesAndSummaries:
    def test_ipad_socket_actions_are_labelled_ipad(self, app, authenticated_client, bracket):
        ipad = socketio.test_client(app, flask_test_client=authenticated_client)
        ipad.emit('join_tournament', {'tournament_id': bracket['tid'], 'page': 'ipad'})
        ipad.emit('update_score', {'match_id': bracket['mid'], 'team1_score': 1, 'team2_score': 0})
        remote = socketio.test_client(app, flask_test_client=authenticated_client)
        remote.emit('join_tournament', {'tournament_id': bracket['tid']})
        remote.emit('update_score', {'match_id': bracket['mid'], 'team1_score': 2, 'team2_score': 0})
        with app.app_context():
            assert [r.source for r in rows('match.score')] == ['ipad', 'socket']

    def test_remote_page_rest_calls_are_not_ipad(self, app, authenticated_client, bracket):
        tid, mid = bracket['tid'], bracket['mid']
        authenticated_client.post(f'/api/match/{mid}/score', json={'team1_score': 1, 'team2_score': 0},
                                  headers={'Referer': f'http://localhost/input/tournament/{tid}/remote'})
        with app.app_context():
            assert rows('match.score')[0].source == 'api'

    def test_completion_summary_puts_the_winners_score_first(self, app, authenticated_client, bracket):
        mid = bracket['mid']
        authenticated_client.post(f'/api/match/{mid}/score', json={'team1_score': 1, 'team2_score': 3})
        authenticated_client.post(f'/api/match/{mid}/complete', json={'winner_id': bracket['t2']})
        with app.app_context():
            t1, t2 = (db.session.get(Team, bracket[k]).name for k in ('t1', 't2'))
            assert rows('match.complete')[0].summary == f'{t2} beat {t1} 3–1'

    def test_refresh_of_unknown_tv_is_not_recorded(self, app, authenticated_client, bracket):
        ipad = socketio.test_client(app, flask_test_client=authenticated_client)
        ipad.emit('refresh_tv', {'tv_code': 'ZZZZZZ'})
        with app.app_context():
            assert not rows('display.refresh')
            db.session.add(TVSession(code='ABCDEF', tournament_id=bracket['tid']))
            db.session.commit()
        ipad.emit('refresh_tv', {'tv_code': 'ABCDEF'})
        with app.app_context():
            (r,) = rows('display.refresh')
            assert r.tournament_id == bracket['tid'] and 'ABCDEF' in r.summary

    def test_default_admin_creation_is_recorded_without_secrets(self, app):
        with app.app_context():
            created = [r for r in rows('user.create') if r.actor == 'system']
            assert len(created) == 1 and 'Default admin' in created[0].summary
            assert 'scrypt' not in all_text()


class TestAnonymousFlood:
    def test_failed_logins_are_rate_limited_per_address(self, app, client):
        # The login lockout stops the address after 5 failures (one lock row);
        # the refused attempts write nothing
        for i in range(25):
            client.post('/login', data={'username': f'guess{i}', 'password': 'x'})
        with app.app_context():
            assert len(rows('auth.login_failed')) == 5
            (locked,) = rows('auth.login_locked')
            assert json.loads(locked.details)['failed_total'] == 5

    def test_audit_rows_of_failed_logins_are_rate_limited_per_address(self, app, client, monkeypatch):
        from app.blueprints.auth import login_limiter
        monkeypatch.setattr(login_limiter, 'IP_LIMIT', 1000)
        monkeypatch.setattr(login_limiter, 'USER_LIMIT', 1000)
        for i in range(25):
            client.post('/login', data={'username': f'guess{i}', 'password': 'x'})
        with app.app_context():
            assert len(rows('auth.login_failed')) == 10

    def test_new_screens_are_rate_limited(self, app, bracket):
        for _ in range(15):
            app.test_client().get('/display/')
            app.test_client().get(f'/display/live/{bracket["tid"]}')
        with app.app_context():
            assert len(rows('tv.create')) == 10 and len(rows('tv.assign')) == 10
            assert TVSession.query.count() == 30  # the screens themselves still work

    def test_skipped_count_is_reported_after_the_window(self, app, client, monkeypatch):
        import time as _time
        from app.blueprints.auth import login_limiter
        monkeypatch.setattr(login_limiter, 'IP_LIMIT', 1000)  # the audit throttle, not the lockout
        monkeypatch.setattr(login_limiter, 'USER_LIMIT', 1000)
        now = [1000.0]
        monkeypatch.setattr(audit.time, 'monotonic', lambda: now[0])
        for i in range(12):
            client.post('/login', data={'username': 'u', 'password': 'x'})
        now[0] += 61
        client.post('/login', data={'username': 'u', 'password': 'x'})
        with app.app_context():
            failed = rows('auth.login_failed')
            assert len(failed) == 11
            assert json.loads(failed[-1].details)['skipped_before'] == 2
