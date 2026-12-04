"""
Round-2 seams between groups: an ended login pushes "Logged out" to that
user's open sockets at once (logout, user deleted, password changed), and the
iPad only confirms a winner for the match that is still live.
"""
import re
from pathlib import Path

import pytest

from app import db, presence
from app.models import Admin

ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture
def calls(monkeypatch):
    seen = []
    monkeypatch.setattr(presence, 'end_live_sockets', lambda **kw: seen.append(kw) or [])
    return seen


def _login(client, username, password):
    return client.post('/login', data={'username': username, 'password': password})


@pytest.fixture
def second_admin(app):
    with app.app_context():
        user = Admin(username='helper')
        user.set_password('helper-pass-1')
        db.session.add(user)
        db.session.commit()
        return user.id


def test_logout_ends_this_logins_sockets(app, calls, second_admin):
    c = app.test_client()
    assert _login(c, 'helper', 'helper-pass-1').status_code == 302
    with c.session_transaction() as sess:
        login_id = sess.get('login_id')
    assert login_id
    c.get('/logout')
    assert {'login_id': login_id} in calls


def test_deleting_a_user_ends_their_sockets(authenticated_client, calls, second_admin):
    authenticated_client.post(f'/admin/users/{second_admin}/delete')
    assert {'admin_id': second_admin} in calls


def test_password_change_ends_every_socket_of_that_user(authenticated_client, calls, second_admin):
    authenticated_client.post(f'/admin/users/{second_admin}/change-password',
                              data={'password': 'a-new-password-2'})
    # Another admin's password: none of their sockets is kept
    assert calls == [{'admin_id': second_admin, 'keep_login_id': None}]


def test_own_password_change_keeps_this_browsers_sockets(app, calls, second_admin):
    c = app.test_client()
    _login(c, 'helper', 'helper-pass-1')
    with c.session_transaction() as sess:
        login_id = sess['login_id']
    c.post(f'/admin/users/{second_admin}/change-password', data={'password': 'a-new-password-2'})
    assert calls == [{'admin_id': second_admin, 'keep_login_id': login_id}]


def test_refused_password_change_ends_nothing(authenticated_client, calls, second_admin):
    authenticated_client.post(f'/admin/users/{second_admin}/change-password',
                              data={'password': 'short'})
    assert calls == []


def test_ipad_confirm_winner_requires_the_live_match():
    js = (ROOT / 'app/static/js/ipad.js').read_text()
    call = re.search(r"/complete',\s*\{.*?body:\s*\{([^}]*)\}", js, re.S)
    assert call and 'require_current: true' in call.group(1)


def test_score_answers_name_the_teams(app, authenticated_client, test_match):
    """An iPad that missed a Switch Sides elsewhere can tell from the answer."""
    from app import socketio
    from app.models import Match
    with app.app_context():
        m = db.session.get(Match, test_match)
        m.is_current = True
        db.session.commit()
        t1, t2 = m.team1_id, m.team2_id
    sock = socketio.test_client(app, flask_test_client=authenticated_client)
    answer = sock.emit('update_score', {'match_id': test_match, 'team_id': t2, 'delta': 1,
                                        'tap_id': 'ids-1'}, callback=True)
    assert answer['ok'] and (answer['team1_id'], answer['team2_id']) == (t1, t2)
    assert answer['team2_score'] == 1
