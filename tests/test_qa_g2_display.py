"""
QA fixes for the TV and display pages (group G2).

- /display/outcome/<id>: finished, champion, standings, what the tournament
  waits for (computed from the matches)
- the TV page (live.js, run in Node with tests/js/page_harness.js):
  pre-start text, champion screen, countdown self-heal, resync on reconnect,
  cleared clock, deleted tournament, controller badge, no lone '&'
- the TV bracket pages: only a real final is styled as the final, byes say
  BYE, standings for group formats, an explanation before the start
"""
import json
import pathlib
import re
import shutil
import subprocess
from datetime import timedelta

import pytest

from app import db, presence, socketio
from app.brackets import complete_match_with_winner, create_next_swiss_round, generate_bracket, \
    seed_playoffs, set_next_current_match
from app.models import Match, Team, Tournament, utc_now
from app import tournament_state

ROOT = pathlib.Path(__file__).resolve().parent.parent
HARNESS = ROOT / 'tests' / 'js' / 'page_harness.js'
NODE = shutil.which('node')
needs_node = pytest.mark.skipif(not NODE, reason='node not installed')


# ------------------------------------------------------------------ helpers

def _tournament(fmt='single_elimination', teams=4, name='Cup', players=True, start=True):
    t = Tournament(name=name, format=fmt, status='in_progress' if start else 'registration')
    db.session.add(t)
    db.session.commit()
    ids = []
    for i in range(teams):
        team = Team(name=f'Bot{i + 1}', player1=f'P{i}a' if players else '',
                    player2=f'P{i}b' if players else '', tournament_id=t.id, is_confirmed=True)
        db.session.add(team)
        db.session.commit()
        ids.append(team.id)
    if start:
        generate_bracket(t.id, fmt, ids)
    return t.id, ids


def _finish(match, winner_id, score=(3, 1)):
    if winner_id == match.team1_id:
        match.team1_score, match.team2_score = score
    else:
        match.team2_score, match.team1_score = score
    complete_match_with_winner(match, winner_id)
    db.session.commit()


def _play_all(tid, pick=None):
    """Play every match the tournament offers, in order; `pick(match)` chooses the winner."""
    pick = pick or (lambda m: m.team1_id)
    for _ in range(200):
        current = set_next_current_match(tid)
        if not current:
            db.session.commit()
            return
        _finish(current, pick(current))
    raise AssertionError('tournament never ended')


def _outcome(tid):
    return tournament_state.outcome(db.session.get(Tournament, tid))


# ------------------------------------------------------------------ outcome

class TestOutcome:
    def test_not_started(self, app, client):
        with app.app_context():
            tid, _ = _tournament(start=False)
        o = client.get(f'/display/outcome/{tid}').get_json()
        assert o['finished'] is False and o['champion'] is None
        assert o['waiting_for'] == 'start'
        assert o['display_message'] == 'Tournament starts soon'
        for key in ('tournament_id', 'name', 'format', 'status', 'finished', 'champion',
                    'runner_up', 'standings', 'waiting_for', 'message'):
            assert key in o

    def test_unknown_tournament_is_404_json(self, client):
        r = client.get('/display/outcome/99999')
        assert r.status_code == 404 and r.get_json()['code'] == 'not_found'

    def test_single_elimination_champion(self, app):
        with app.app_context():
            tid, ids = _tournament(teams=5)
            o = _outcome(tid)
            assert o['finished'] is False and o['waiting_for'] is None
            _play_all(tid)
            final = Match.query.filter_by(tournament_id=tid, next_match_id=None).one()
            o = _outcome(tid)
            assert o['finished'] is True
            assert o['champion']['id'] == final.winner_id
            assert o['runner_up']['id'] in (final.team1_id, final.team2_id)
            assert o['runner_up']['id'] != final.winner_id
            assert 'Champion' in o['message'] and o['champion']['name'] in o['message']
            # Even though nothing stored status='completed'
            assert db.session.get(Tournament, tid).status == 'in_progress'

    def test_double_elimination_without_reset(self, app):
        with app.app_context():
            tid, _ = _tournament('double_elimination', teams=4)
            _play_all(tid)  # team1 always wins: the winners-bracket champion wins the grand final
            gf = Match.query.filter_by(tournament_id=tid, match_type='finals').one()
            o = _outcome(tid)
            assert o['finished'] and o['champion']['id'] == gf.winner_id
            assert o['deciding_match_id'] == gf.id

    def test_double_elimination_with_reset(self, app):
        with app.app_context():
            tid, _ = _tournament('double_elimination', teams=4)
            state = {'gf_played': False}

            def pick(m):
                if m.match_type == 'finals':
                    state['gf_played'] = True
                    return m.team2_id  # the losers-bracket champion forces the reset
                return m.team1_id

            for _ in range(50):
                current = set_next_current_match(tid)
                if not current or current.match_type == 'finals_reset':
                    db.session.commit()
                    break
                _finish(current, pick(current))
            assert state['gf_played']
            assert _outcome(tid)['finished'] is False  # the reset is still to play
            reset = Match.query.filter_by(tournament_id=tid, match_type='finals_reset').one()
            _finish(reset, reset.team2_id)
            o = _outcome(tid)
            assert o['finished'] and o['champion']['id'] == reset.winner_id
            assert o['deciding_match_id'] == reset.id

    def test_round_robin_champion_and_standings(self, app):
        with app.app_context():
            tid, ids = _tournament('round_robin', teams=4)
            o = _outcome(tid)
            assert [r['played'] for r in o['standings']] == [0, 0, 0, 0]  # unplayed teams are listed
            assert o['finished'] is False
            # Bot1 wins everything, then the lower id wins
            _play_all(tid, pick=lambda m: min(m.team1_id, m.team2_id))
            o = _outcome(tid)
            assert o['finished'] is True
            assert o['champion']['id'] == ids[0]
            assert o['standings'][0]['team']['id'] == ids[0]
            assert o['standings'][0]['rank'] == 1 and o['standings'][0]['wins'] == 3
            assert {'rank', 'team', 'played', 'wins', 'losses', 'points_for', 'points_against'} <= set(o['standings'][0])

    def test_round_robin_tie_for_first_names_no_champion(self, app):
        with app.app_context():
            tid, ids = _tournament('round_robin', teams=3)
            # A beats B, B beats C, C beats A, all 3-1: a three-way tie
            beats = {(ids[0], ids[1]), (ids[1], ids[2]), (ids[2], ids[0])}
            _play_all(tid, pick=lambda m: m.team1_id if (m.team1_id, m.team2_id) in beats else m.team2_id)
            o = _outcome(tid)
            assert o['finished'] is True and o['champion'] is None
            assert len(o['tied']) == 3 and 'tied for first' in o['message']
            assert o['display_message'] == 'Final standings'

    def test_swiss_between_rounds_and_end(self, app):
        with app.app_context():
            tid, ids = _tournament('swiss', teams=4)
            _play_all(tid)
            o = _outcome(tid)
            assert o['finished'] is False
            assert o['waiting_for'] == 'next_swiss_round'
            assert 'Round 1 finished' in o['message'] and 'Next Swiss Round' in o['message']
            assert o['display_message'] == 'Round 1 complete – next round coming up'
            ok, _ = create_next_swiss_round(tid)
            assert ok
            assert _outcome(tid)['waiting_for'] is None
            _play_all(tid)
            # An admin (or G1's completion logic) marks the end
            db.session.get(Tournament, tid).status = 'completed'
            db.session.commit()
            o = _outcome(tid)
            assert o['finished'] is True and o['champion']['id'] == o['standings'][0]['team']['id']

    def test_round_robin_playoffs_phases(self, app):
        with app.app_context():
            tid, ids = _tournament('round_robin_playoffs', teams=4)
            for _ in range(20):
                current = set_next_current_match(tid)
                if not current or current.match_type != 'group':
                    break
                _finish(current, current.team1_id)
            o = _outcome(tid)
            assert o['waiting_for'] == 'playoff_seeding' and o['finished'] is False
            assert 'playoffs' in o['message'] and o['display_message'] == 'Group stage complete – playoffs next'
            ok, _ = seed_playoffs(tid)
            assert ok
            db.session.commit()
            assert _outcome(tid)['waiting_for'] is None
            _play_all(tid)
            final = Match.query.filter_by(tournament_id=tid, round_number=101).one()
            o = _outcome(tid)
            assert o['finished'] and o['champion']['id'] == final.winner_id
            assert o['standings']  # the group table is still shown

    def test_stored_completed_status_counts_once_nothing_is_left(self, app):
        with app.app_context():
            tid, _ = _tournament()
            db.session.get(Tournament, tid).status = 'completed'  # stale, matches still open
            db.session.commit()
            assert _outcome(tid)['finished'] is False

    def test_players_text_never_shows_a_lone_ampersand(self, app):
        with app.app_context():
            tid, ids = _tournament(players=False, teams=2)
            assert tournament_state.players_text(db.session.get(Team, ids[0])) == ''
            team = db.session.get(Team, ids[1])
            team.player1 = 'Ann'
            assert tournament_state.players_text(team) == 'Ann'
            team.player2 = 'Bob'
            assert tournament_state.players_text(team) == 'Ann & Bob'
            _play_all(tid)
            assert _outcome(tid)['champion']['players'] in ('', 'Ann & Bob')


# ------------------------------------------------------------------ bracket pages

class TestBracketPages:
    def _html(self, client, url):
        r = client.get(url)
        assert r.status_code == 200
        return r.get_data(as_text=True)

    @pytest.mark.parametrize('page', ['bracket', 'tournament'])
    def test_round_robin_last_round_is_not_a_final(self, app, client, page):
        with app.app_context():
            tid, _ = _tournament('round_robin', teams=4)
            _play_all(tid)
        html = self._html(client, f'/display/{page}/{tid}')
        assert not re.search(r'class="match(-card)? [^"]*champion', html)
        assert not re.search(r'class="round-(title|header) finals', html)

    @pytest.mark.parametrize('page', ['bracket', 'tournament'])
    def test_swiss_bye_says_bye_and_is_no_champion(self, app, client, page):
        with app.app_context():
            tid, _ = _tournament('swiss', teams=5)
        html = self._html(client, f'/display/{page}/{tid}')
        assert 'BYE' in html
        assert not re.search(r'class="match(-card)? [^"]*champion', html)
        assert not re.search(r'class="round-(title|header) finals', html)

    @pytest.mark.parametrize('page', ['bracket', 'tournament'])
    def test_single_elimination_final_is_still_the_final(self, app, client, page):
        with app.app_context():
            tid, _ = _tournament(teams=4)
            _play_all(tid)
            final_id = Match.query.filter_by(tournament_id=tid, next_match_id=None).one().id
        html = self._html(client, f'/display/{page}/{tid}')
        assert re.search(r'class="round-(title|header) finals', html)
        champions = re.findall(r'class="match(?:-card)? [^"]*champion[^"]*"\s+data-match-id="(\d+)"', html)
        assert champions == [str(final_id)]

    @pytest.mark.parametrize('page', ['bracket', 'tournament'])
    def test_double_elimination_unneeded_reset(self, app, client, page):
        with app.app_context():
            tid, _ = _tournament('double_elimination', teams=4)
            _play_all(tid)
            gf_id = Match.query.filter_by(tournament_id=tid, match_type='finals').one().id
        html = self._html(client, f'/display/{page}/{tid}')
        assert 'Not needed' in html
        champions = re.findall(r'class="match(?:-card)? [^"]*champion[^"]*"\s+data-match-id="(\d+)"', html)
        assert champions == [str(gf_id)]

    def test_byes_do_not_count_as_matches(self, app, client):
        with app.app_context():
            tid, _ = _tournament(teams=5)  # 3 byes in round 1, 4 real matches in all
        html = self._html(client, f'/display/bracket/{tid}')
        assert '0/4' in html

    @pytest.mark.parametrize('page', ['bracket', 'tournament'])
    def test_before_the_start_explains_itself(self, app, client, page):
        with app.app_context():
            tid, _ = _tournament(start=False, teams=3)
        html = self._html(client, f'/display/{page}/{tid}')
        assert 'appears when the tournament starts' in html and '3 teams registered' in html

    def test_group_formats_show_standings_and_one_round(self, app, client):
        with app.app_context():
            tid, _ = _tournament('round_robin', teams=6)  # 5 rounds
            first = set_next_current_match(tid)
            _finish(first, first.team1_id)
        html = self._html(client, f'/display/bracket/{tid}')
        assert 'standings-panel' in html
        assert html.count('class="round"') == 1 and 'data-round="1"' in html

    def test_scoreboard_page_has_no_lone_ampersand(self, app, client):
        with app.app_context():
            tid, _ = _tournament(players=False, teams=2)
        html = self._html(client, f'/display/scoreboard/{tid}')
        assert re.search(r'class="team-players">\s*</div>', html)
        assert '> & <' not in html and '>&<' not in html


# ------------------------------------------------------------------ controller presence

class TestControllerPresence:
    def test_badge_endpoint_sees_a_controller_of_this_tournament(self, app, authenticated_client, client):
        presence.reset()
        with app.app_context():
            a, _ = _tournament(name='A', start=False)
            b, _ = _tournament(name='B', start=False)
        assert client.get(f'/display/controllers/{a}').get_json()['online'] is False
        ipad = socketio.test_client(app, flask_test_client=authenticated_client)
        ipad.emit('join_tournament', {'tournament_id': a, 'page': 'ipad'})
        assert client.get(f'/display/controllers/{a}').get_json()['online'] is True
        assert client.get(f'/display/controllers/{b}').get_json()['online'] is False
        ipad.disconnect()
        assert client.get(f'/display/controllers/{a}').get_json()['online'] is False

    def test_a_tv_is_not_a_controller(self, app, client):
        presence.reset()
        with app.app_context():
            a, _ = _tournament(start=False)
        client.get(f'/display/live/{a}')
        tv = socketio.test_client(app, flask_test_client=client)
        tv.emit('join_tournament', {'tournament_id': a})
        assert client.get(f'/display/controllers/{a}').get_json()['online'] is False
        tv.disconnect()


# ------------------------------------------------------------------ the TV page (live.js)

def run_live(tmp_path, steps, responses, page_config=None):
    scenario = tmp_path / f'scenario_{len(list(tmp_path.iterdir()))}.json'
    config = page_config or {'tournamentId': 1, 'tvCode': 'ABC123', 'timerDuration': 150,
                             'format': 'single_elimination'}
    scenario.write_text(json.dumps({'pageConfig': config, 'responses': responses, 'steps': steps}))
    result = subprocess.run([NODE, str(HARNESS), str(ROOT / 'app' / 'static' / 'js' / 'live.js'), str(scenario)],
                            capture_output=True, text=True, timeout=60)
    assert result.returncode == 0, result.stderr
    return json.loads(result.stdout)


def _iso(dt):
    return dt.isoformat()


def _team(i, players=True):
    return {'id': i, 'name': f'Bot{i}', 'player1': f'P{i}a' if players else '',
            'player2': f'P{i}b' if players else ''}


def _match(mid=7, s1=0, s2=0, players=True):
    return {'id': mid, 'tournament_id': 1, 'team1': _team(1, players), 'team2': _team(2, players),
            'team1_score': s1, 'team2_score': s2, 'is_current': True, 'is_completed': False}


def _state(mode, **extra):
    now = utc_now()
    state = {'mode': mode, 'tournament_id': 1, 'theme': 'dark-orange', 'server_time': _iso(now),
             'timer_started_at': None, 'timer_duration': None, 'winner_team_id': None,
             'tournament': {'id': 1, 'status': 'in_progress'}}
    state.update(extra)
    return state


def _outcome_json(**extra):
    o = {'tournament_id': 1, 'name': 'Cup', 'format': 'single_elimination', 'status': 'in_progress',
         'finished': False, 'champion': None, 'runner_up': None, 'standings': [], 'waiting_for': None,
         'message': '', 'display_message': None}
    o.update(extra)
    return o


def _texts(out):
    return {k: v['text'] for k, v in out['elements'].items()}


def _fetched(out, prefix, method='GET'):
    return [f for f in out['fetches'] if f['url'].startswith(prefix) and f['method'] == method]


@needs_node
class TestLivePage:
    def test_before_the_start_says_starts_soon_and_reloads_on_start(self, tmp_path):
        out = run_live(tmp_path, [['event', 'tournament_started', {'tournament_id': 1}]], {
            '/api/display/state': _state('waiting', tournament={'id': 1, 'status': 'registration'}),
            '/display/outcome/': _outcome_json(waiting_for='start', display_message='Tournament starts soon'),
        })
        texts = _texts(out)
        assert texts['next-match-label'] == 'Tournament starts soon'
        assert 'All matches complete' not in json.dumps(out)
        assert out['activeViews'] == ['view-waiting']
        # the VS card and "Get Ready!" are hidden for nothing-to-play screens
        # (shown again only before the start, as a teaser)
        # Page load + connect + tournament_started each load the state
        assert len(_fetched(out, '/api/display/state')) >= 3

    def test_bracket_update_reloads_but_not_during_the_match_winner_screen(self, tmp_path):
        responses = {'/api/display/state': _state('waiting', next_match=None), '/display/outcome/': _outcome_json()}
        out = run_live(tmp_path, [['event', 'bracket_update', {'tournament_id': 1}]], responses)
        before = len(_fetched(out, '/api/display/state'))
        out2 = run_live(tmp_path, [
            ['event', 'match_complete', {'tournament_id': 1, 'match_id': 7, 'winner': _team(1),
                                         'next_match': {'match_id': 8, 'team1': _team(3), 'team2': _team(4)}}],
            ['event', 'bracket_update', {'tournament_id': 1}],
        ], responses)
        assert out2['activeViews'] == ['view-match-winner']
        assert len(_fetched(out2, '/api/display/state')) == before - 1  # the bracket_update was skipped

    def test_reconnect_resyncs(self, tmp_path):
        out = run_live(tmp_path, [['event', 'connect', None], ['event', 'connect', None]],
                       {'/api/display/state': _state('scoreboard', current_match=_match(s1=4, s2=7))})
        # page load + 3 connects
        assert len(_fetched(out, '/api/display/state')) == 4
        texts = _texts(out)
        assert (str(texts['team1-score']), str(texts['team2-score'])) == ('4', '7')

    def test_end_of_tournament_shows_the_champion(self, tmp_path):
        champion = {'id': 1, 'name': 'Bot1', 'players': 'Ann & Bob'}
        out = run_live(tmp_path, [], {
            '/api/display/state': _state('waiting', tournament={'id': 1, 'status': 'in_progress'}),
            '/display/outcome/': _outcome_json(finished=True, champion=champion,
                                               display_message='Tournament complete'),
        })
        texts = _texts(out)
        assert out['activeViews'] == ['view-winner']
        assert texts['winner-name'] == 'Bot1' and texts['winner-label'] == 'Champion'
        assert texts['winner-players'] == 'Ann & Bob'
        assert 'GET READY' not in json.dumps(texts).upper()

    def test_last_match_result_goes_to_the_champion(self, tmp_path):
        champion = {'id': 1, 'name': 'Bot1', 'players': ''}
        out = run_live(tmp_path, [
            ['event', 'match_complete', {'tournament_id': 1, 'match_id': 7, 'winner': _team(1), 'next_match': None}],
        ], {
            '/api/display/state': _state('scoreboard', current_match=_match()),
            '/display/outcome/': _outcome_json(finished=True, champion=champion),
        })
        assert out['activeViews'] == ['view-winner']
        assert _texts(out)['winner-name'] == 'Bot1'

    def test_round_robin_between_rounds_shows_standings_and_next_step(self, tmp_path):
        standings = [{'rank': 1, 'team': {'id': 1, 'name': 'Bot1', 'players': ''}, 'played': 1, 'wins': 1,
                      'losses': 0, 'points_for': 3, 'points_against': 1, 'point_diff': 2},
                     {'rank': 2, 'team': {'id': 2, 'name': 'Bot2', 'players': ''}, 'played': 1, 'wins': 0,
                      'losses': 1, 'points_for': 1, 'points_against': 3, 'point_diff': -2}]
        out = run_live(tmp_path, [], {
            '/api/display/state': _state('waiting'),
            '/display/outcome/': _outcome_json(format='swiss', standings=standings, waiting_for='next_swiss_round',
                                               display_message='Round 1 complete – next round coming up'),
        }, page_config={'tournamentId': 1, 'tvCode': 'ABC123', 'timerDuration': 150, 'format': 'swiss'})
        assert out['activeViews'] == ['view-waiting']
        assert _texts(out)['next-match-label'] == 'Round 1 complete – next round coming up'
        cells = [c['text'] for c in out['created'] if c['tag'] == 'TD']
        assert 'Bot1' in cells and '+2' in cells and '-2' in cells

    def test_winner_mode_without_a_team_never_shows_champion_dash(self, tmp_path):
        out = run_live(tmp_path, [], {
            '/api/display/state': _state('winner'),
            '/display/outcome/': _outcome_json(display_message='Waiting for the next match'),
        })
        assert out['activeViews'] == ['view-waiting']
        assert _texts(out).get('winner-name', '') in ('', )

    def test_countdown_over_on_load_shows_the_scoreboard(self, tmp_path):
        now = utc_now()
        state = _state('countdown', current_match=_match(s1=2, s2=1), timer_duration=150,
                       timer_started_at=_iso(now - timedelta(seconds=30)), server_time=_iso(now))
        out = run_live(tmp_path, [], {'/api/display/state': state})
        assert out['activeViews'] == ['view-scoreboard']
        texts = _texts(out)
        assert str(texts['team1-score']) == '2' and texts['match-timer'] == '2:00'
        posts = _fetched(out, '/api/display/mode', 'POST')
        assert posts and posts[0]['body'] == {'mode': 'scoreboard', 'tournament_id': 1}

    def test_countdown_in_progress_on_load_plays_the_rest(self, tmp_path):
        now = utc_now()
        state = _state('countdown', current_match=_match(), timer_duration=150,
                       timer_started_at=_iso(now + timedelta(seconds=2.2)), server_time=_iso(now))
        out = run_live(tmp_path, [], {'/api/display/state': state})
        assert out['activeViews'] == ['view-countdown']
        assert out['elements']['countdown-number']['text'] in ('2', 2)
        assert not _fetched(out, '/api/display/mode', 'POST')

    def test_operator_start_with_stale_clock_waits_for_the_new_one(self, tmp_path):
        now = utc_now()
        stale = _state('countdown', current_match=_match(), timer_duration=150,
                       timer_started_at=_iso(now - timedelta(seconds=60)), server_time=_iso(now))
        out = run_live(tmp_path, [['event', 'display_update', stale]],
                       {'/api/display/state': _state('waiting', next_match={'match_id': 7, 'team1': _team(1),
                                                                           'team2': _team(2)})})
        assert out['activeViews'] == ['view-countdown']
        assert not _fetched(out, '/api/display/mode', 'POST')

    def test_cleared_clock_stops_the_screen_clock(self, tmp_path):
        now = utc_now()
        running = _state('scoreboard', current_match=_match(), timer_duration=150,
                         timer_started_at=_iso(now - timedelta(seconds=20)), server_time=_iso(now))
        stopped = _state('scoreboard', current_match=_match())
        out = run_live(tmp_path, [['call', 'updateDisplay', [running]]], {'/api/display/state': running})
        assert _texts(out)['match-timer'] == '2:10'
        out = run_live(tmp_path, [['call', 'updateDisplay', [stopped]]], {'/api/display/state': running})
        assert _texts(out)['match-timer'] == '2:30'

    def test_deleted_tournament_goes_back_to_pairing(self, tmp_path):
        out = run_live(tmp_path, [['timers']], {'/api/display/state': {'__status': 404, 'error': 'Tournament not found'}})
        assert out['activeViews'] == ['view-message']
        assert 'no longer available' in _texts(out)['message-text']
        assert out['location'] == '/display/'

    def test_badge_hides_when_a_controller_is_online(self, tmp_path):
        out = run_live(tmp_path, [], {'/api/display/state': _state('waiting'),
                                      '/display/controllers/': {'online': True}})
        assert 'connected' in out['elements']['tv-pairing-badge']['classes']
        out = run_live(tmp_path, [], {'/api/display/state': _state('waiting'),
                                      '/display/controllers/': {'online': False}})
        assert 'connected' not in out['elements']['tv-pairing-badge']['classes']
        # Any controlling event for this tournament hides it too
        out = run_live(tmp_path, [['event', 'score_update', {'tournament_id': 1, 'match_id': 7,
                                                              'team1_score': 1, 'team2_score': 0}]],
                       {'/api/display/state': _state('waiting'), '/display/controllers/': {'online': False}})
        assert 'connected' in out['elements']['tv-pairing-badge']['classes']

    def test_no_lone_ampersand_without_player_names(self, tmp_path):
        out = run_live(tmp_path, [['event', 'match_complete', {'tournament_id': 1, 'match_id': 7,
                                                              'winner': _team(1, players=False),
                                                              'next_match': {'match_id': 8, 'team1': _team(3, False),
                                                                             'team2': _team(4, False)}}]],
                       {'/api/display/state': _state('scoreboard', current_match=_match(players=False))})
        texts = _texts(out)
        for key in ('team1-players', 'team2-players', 'match-winner-players'):
            assert texts[key] == '', key

    def test_time_up_with_level_scores_reports_overtime_without_a_winner(self, tmp_path):
        out = run_live(tmp_path, [['call', 'updateMatch', [_match(s1=2, s2=2)]], ['call', 'checkTimeEnd', []]],
                       {'/api/display/state': _state('waiting')})
        pending = [p for name, p in out['emits'] if name == 'winner_pending']
        assert pending == [{'match_id': 7, 'team1_score': 2, 'team2_score': 2, 'winner_id': None, 'is_overtime': True}]
        assert _texts(out)['match-timer'] == 'OVERTIME'

    def test_countdown_almost_over_on_load_still_starts_the_clock(self, tmp_path):
        # Loaded in the last half second of the 3-2-1: play "GO!" and start
        # the clock, not a scoreboard whose clock never starts
        now = utc_now()
        state = _state('countdown', current_match=_match(), timer_duration=150,
                       timer_started_at=_iso(now + timedelta(seconds=0.3)), server_time=_iso(now))
        out = run_live(tmp_path, [], {'/api/display/state': state})
        assert out['activeViews'] == ['view-countdown']
        assert out['elements']['countdown-number']['text'] == 'GO!'

    def test_scoreboard_with_a_clock_about_to_start_checks_again(self, tmp_path):
        now = utc_now()
        state = _state('scoreboard', current_match=_match(), timer_duration=150,
                       timer_started_at=_iso(now + timedelta(seconds=0.4)), server_time=_iso(now))
        out = run_live(tmp_path, [], {'/api/display/state': state})
        before = len(_fetched(out, '/api/display/state'))
        out = run_live(tmp_path, [['timers']], {'/api/display/state': state})
        assert out['activeViews'] == ['view-scoreboard']
        assert len(_fetched(out, '/api/display/state')) > before
