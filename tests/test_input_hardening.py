"""
Malformed input must never produce a server error (500) or crash a socket
handler: huge or boolean ids, JSON bodies that aren't objects, odd payloads.
"""
import pytest

from app import socketio
from app.utils import parse_id

HUGE = 10 ** 20


@pytest.mark.parametrize('value, expected', [
    (1, 1), ('7', 7), (' 7 ', 7), (3.0, 3), (2**31 - 1, 2**31 - 1),
    (None, None), ('', None), (True, None), (False, None), (1.5, None), (0, None),
    (-4, None), (HUGE, None), (str(HUGE), None), ('abc', None), ([1], None), ({'a': 1}, None),
])
def test_parse_id(value, expected):
    assert parse_id(value) == expected


@pytest.mark.parametrize('tid', [HUGE, str(HUGE), True, 1.5, -1, 'x', [1]])
def test_display_endpoints_reject_bad_tournament_ids(app, authenticated_client, tid):
    assert authenticated_client.get(f'/api/display/state?tournament_id={tid}').status_code in (400, 404)
    for url, body in [('/api/display/mode', {'mode': 'waiting', 'tournament_id': tid}),
                      ('/api/display/theme', {'theme': 'neon', 'tournament_id': tid})]:
        assert authenticated_client.post(url, json=body).status_code in (400, 404), (url, tid)


def test_anonymous_huge_id_is_not_a_server_error(client):
    assert client.get(f'/api/display/state?tournament_id={HUGE}').status_code == 400


@pytest.mark.parametrize('url', [f'/display/live/{HUGE}', f'/display/bracket/{HUGE}',
                                 f'/api/match/{HUGE}'])
def test_huge_ids_in_urls_are_404(authenticated_client, url):
    assert authenticated_client.get(url).status_code == 404


@pytest.mark.parametrize('body', ['[1, 2]', '"text"', '42', 'null', '{not json'])
def test_non_object_json_bodies(authenticated_client, test_match, body):
    h = {'Content-Type': 'application/json'}
    for url in ['/api/display/mode', '/api/display/theme', f'/api/match/{test_match}/score',
                f'/api/match/{test_match}/complete', '/api/tv/pair', '/api/tv/ABCDEF/control',
                '/api/register/team', '/api/register/validate-code']:
        r = authenticated_client.post(url, data=body, headers=h)
        assert r.status_code < 500, (url, body, r.status_code)


@pytest.mark.parametrize('body', ['[1, 2]', '"text"', 'null'])
def test_external_api_non_object_json(client, api_token, test_match, body):
    h = {'Content-Type': 'application/json', 'Authorization': f'Bearer {api_token}'}
    for url in [f'/ext/v1/match/{test_match}/score', f'/ext/v1/match/{test_match}/add-point',
                f'/ext/v1/match/{test_match}/set-winner', '/ext/v1/display/mode', '/ext/v1/countdown/start']:
        r = client.post(url, data=body, headers=h)
        assert r.status_code < 500, (url, body, r.status_code)


@pytest.mark.parametrize('tid', [HUGE, True, 'x', -1])
def test_external_api_bad_tournament_ids(client, api_token, tid):
    h = {'Authorization': f'Bearer {api_token}'}
    for url, body in [('/ext/v1/display/mode', {'mode': 'waiting', 'tournament_id': tid}),
                      ('/ext/v1/countdown/start', {'tournament_id': tid})]:
        assert client.post(url, json=body, headers=h).status_code in (400, 403), (url, tid)


@pytest.mark.parametrize('payload', [None, [1, 2], 'text', 42, {'code': 123}, {'code': None},
                                     {'tv_code': ['x']}, {'match_id': HUGE, 'winner_id': True},
                                     {'tournament_id': HUGE}, {'match_id': 'abc', 'team1_score': 1}])
def test_socket_handlers_survive_malformed_payloads(app, authenticated_client, payload):
    sock = socketio.test_client(app, flask_test_client=authenticated_client)
    for event in ['join_tv', 'leave_tv', 'join_tournament', 'update_score', 'start_countdown',
                  'winner_pending', 'refresh_tv', 'refresh_display']:
        sock.emit(event, payload)
    assert sock.is_connected()
