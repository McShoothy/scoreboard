"""
QA round 2 fixes for the TV and display pages (group H2).

- the TV clock never keeps 'TIME!'/'OVERTIME'/a frozen time after a result,
  an undo or the next match (R1.1)
- a tie for first is shown as a tie, never as one gold champion (R2.2, C16)
- the RR + playoffs champion screen labels the group table (R2.3, C16)
- a lost connection shows on the TV (R3.4)
- phone, 4K and contrast fixes in live.css (R4.2, R5.1, R5.3, r5.0)
- big brackets show a readable part (R5.2), the bracket follows the theme
  (r5.3), forfeits and withdrawn teams are labelled (r2.1)
- the TV reloads after a deploy (C11), admin corrections are not announced
  (C15), a cleared message is the same on every TV (r5.1), the pairing
  badge is not over the bracket (r5.4), the plain scoreboard page of a
  finished tournament says so (r4.2)
"""
import json
import pathlib
import re
import shutil
import subprocess
from datetime import timedelta

import pytest

from app import audit, db
from app.brackets import complete_match_with_winner, forfeit_withdrawn, generate_bracket, \
    set_next_current_match
from app.models import DisplayState, Match, Team, Tournament, utc_now
from app import tournament_state

ROOT = pathlib.Path(__file__).resolve().parent.parent
HARNESS = ROOT / 'tests' / 'js' / 'page_harness.js'
NODE = shutil.which('node')
needs_node = pytest.mark.skipif(not NODE, reason='node not installed')
LIVE_CSS = (ROOT / 'app' / 'static' / 'css' / 'live.css').read_text()


# ------------------------------------------------------------------ helpers

def _tournament(fmt='single_elimination', teams=4, name='Cup'):
    t = Tournament(name=name, format=fmt, status='in_progress')
    db.session.add(t)
    db.session.commit()
    ids = []
    for i in range(teams):
        team = Team(name=f'Bot{i + 1:02d}', player1=f'P{i}a', player2='', tournament_id=t.id,
                    is_confirmed=True)
        db.session.add(team)
        db.session.commit()
        ids.append(team.id)
    generate_bracket(t.id, fmt, ids)
    db.session.commit()
    return t.id, ids


def _finish(match, winner_id, score=(3, 1)):
    if winner_id == match.team1_id:
        match.team1_score, match.team2_score = score
    else:
        match.team2_score, match.team1_score = score
    complete_match_with_winner(match, winner_id)
    db.session.commit()


def _play(tid, pick=None, limit=200):
    pick = pick or (lambda m: m.team1_id)
    for _ in range(limit):
        current = set_next_current_match(tid)
        if not current:
            db.session.commit()
            return
        _finish(current, pick(current))
    db.session.commit()


def _outcome(tid):
    return tournament_state.outcome(db.session.get(Tournament, tid))


def run_live(tmp_path, steps, responses, page_config=None):
    scenario = tmp_path / f'scenario_{len(list(tmp_path.iterdir()))}.json'
    config = page_config or {'tournamentId': 1, 'tvCode': 'ABC123', 'timerDuration': 150,
                             'format': 'single_elimination'}
    scenario.write_text(json.dumps({'pageConfig': config, 'responses': responses, 'steps': steps}))
    result = subprocess.run([NODE, str(HARNESS), str(ROOT / 'app' / 'static' / 'js' / 'live.js'), str(scenario)],
                            capture_output=True, text=True, timeout=60)
    assert result.returncode == 0, result.stderr
    return json.loads(result.stdout)


def _team(i):
    return {'id': i, 'name': f'Bot{i}', 'player1': f'P{i}a', 'player2': ''}


def _match(mid=7, s1=0, s2=0):
    return {'id': mid, 'tournament_id': 1, 'team1': _team(1), 'team2': _team(2),
            'team1_score': s1, 'team2_score': s2, 'is_current': True, 'is_completed': False}


def _state(mode, **extra):
    now = utc_now()
    state = {'mode': mode, 'tournament_id': 1, 'theme': 'dark-orange', 'server_time': now.isoformat(),
             'timer_started_at': None, 'timer_duration': None, 'winner_team_id': None,
             'custom_message': None,
             'tournament': {'id': 1, 'status': 'in_progress', 'timer_duration': 150}}
    state.update(extra)
    return state


def _outcome_json(**extra):
    o = {'tournament_id': 1, 'name': 'Cup', 'format': 'single_elimination', 'status': 'in_progress',
         'finished': False, 'champion': None, 'runner_up': None, 'tied': [], 'standings': [],
         'standings_label': None, 'waiting_for': None, 'message': '', 'display_message': None}
    o.update(extra)
    return o


def _row(rank, i, wins, diff, tied=False, withdrawn=False):
    return {'rank': rank, 'team': {'id': i, 'name': f'Bot{i}', 'players': ''}, 'played': 2, 'wins': wins,
            'losses': 2 - wins, 'points_for': 4, 'points_against': 4 - diff, 'point_diff': diff,
            'tied': tied, 'withdrawn': withdrawn}


def _texts(out):
    return {k: v['text'] for k, v in out['elements'].items()}


def _rows(out):
    return [c['className'] for c in out['created'] if c['tag'] == 'TR']


# ------------------------------------------------------------------ outcome and standings (C16)

class TestOutcomeTies:
    def _three_way_tie(self, fmt='round_robin'):
        tid, ids = _tournament(fmt, teams=3)
        beats = {(ids[0], ids[1]), (ids[1], ids[2]), (ids[2], ids[0])}
        _play(tid, pick=lambda m: m.team1_id if (m.team1_id, m.team2_id) in beats else m.team2_id)
        return tid, ids

    def test_tied_rows_say_so_and_the_message_says_what_to_do(self, app):
        with app.app_context():
            tid, _ = self._three_way_tie()
            o = _outcome(tid)
            assert o['finished'] and o['champion'] is None and len(o['tied']) == 3
            assert all(r['tied'] for r in o['standings'])
            assert o['display_message'] == 'Final standings – tied for 1st'
            # No "decide the winner" without a way to do it: concrete steps
            assert 'friendly' in o['message'] and 'Message' in o['message']
            assert o['standings_label'] is None

    def test_a_clear_winner_has_no_tied_rows(self, app):
        with app.app_context():
            tid, ids = _tournament('round_robin', teams=3)
            _play(tid, pick=lambda m: min(m.team1_id, m.team2_id))
            o = _outcome(tid)
            assert o['champion']['id'] == ids[0]
            assert not o['standings'][0]['tied']

    def test_withdrawn_flag_reaches_the_screens(self, app):
        with app.app_context():
            tid, ids = _tournament('round_robin', teams=4)
            audit.record('team.withdraw', 'withdrawn', tournament_id=tid, details={'team_id': ids[3]})
            db.session.flush()
            forfeit_withdrawn(tid)
            db.session.commit()
            rows = {r['team']['id']: r for r in tournament_state.display_standings(db.session.get(Tournament, tid))}
            assert rows[ids[3]]['withdrawn'] is True
            assert rows[ids[0]]['withdrawn'] is False
            # Its matches are forfeits, labelled on the TV bracket
            forfeits = tournament_state.forfeit_match_ids(tid)
            assert forfeits and all(
                ids[3] in (m.team1_id, m.team2_id) for m in Match.query.filter(Match.id.in_(forfeits)))

    def test_round_robin_playoffs_labels_the_group_table(self, app):
        with app.app_context():
            tid, _ = _tournament('round_robin_playoffs', teams=5)
            o = _outcome(tid)
            assert o['standings_label'] == 'Group stage'


# ------------------------------------------------------------------ the TV page (live.js)

@needs_node
class TestLivePage:
    def test_result_then_undo_shows_the_idle_clock_not_time_up(self, tmp_path):
        # The clock ran out ('TIME!'), the result came, then an undo put the
        # match back on the scoreboard without a clock
        steps = [
            ['call', 'updateMatch', [_match(s1=0, s2=3)]],
            ['call', '(() => { timerRemaining = 0; updateTimerDisplay(); })', []],
            ['event', 'match_complete', {'tournament_id': 1, 'match_id': 7, 'winner': _team(2),
                                         'next_match': {'match_id': 8, 'team1': _team(3), 'team2': _team(4)}}],
        ]
        out = run_live(tmp_path, steps, {'/api/display/state': _state('scoreboard', current_match=_match())})
        assert _texts(out)['match-timer'] == '2:30'
        assert 'finished' not in out['elements']['match-timer']['classes']

    def test_overtime_left_over_is_cleared_by_a_state_without_clock(self, tmp_path):
        # A screen that missed match_complete: 'OVERTIME' with its own clock
        # already stopped, then the state of the reopened match arrives
        stopped = _state('scoreboard', current_match=_match(s1=1, s2=1),
                         tournament={'id': 1, 'status': 'in_progress', 'timer_duration': 20})
        steps = [
            ['call', 'startOvertime', []],
            ['call', '(() => { isOvertime = false; })', []],
            ['call', 'updateDisplay', [stopped]],
        ]
        out = run_live(tmp_path, steps, {'/api/display/state': _state('waiting')})
        assert _texts(out)['match-timer'] == '0:20'  # the tournament's idle time, like the iPad
        assert 'overtime' not in out['elements']['match-timer']['classes']

    def test_tie_for_first_has_no_gold_row_and_every_tied_team_marked(self, tmp_path):
        standings = [_row(1, 1, 1, 0, tied=True), _row(1, 2, 1, 0, tied=True), _row(1, 3, 1, 0, tied=True),
                     _row(4, 4, 0, -2, withdrawn=True)]
        out = run_live(tmp_path, [], {
            '/api/display/state': _state('waiting', tournament={'id': 1, 'status': 'completed'}),
            '/display/outcome/': _outcome_json(format='round_robin', finished=True, standings=standings,
                                               tied=[r['team'] for r in standings[:3]],
                                               display_message='Final standings – tied for 1st'),
        }, page_config={'tournamentId': 1, 'tvCode': 'ABC123', 'timerDuration': 150, 'format': 'round_robin'})
        assert out['activeViews'] == ['view-waiting']
        assert _texts(out)['next-match-label'] == 'Final standings – tied for 1st'
        rows = _rows(out)
        assert not any('leader' in r for r in rows)
        assert [r for r in rows if 'tied-first' in r] and len([r for r in rows if 'tied-first' in r]) == 3
        assert any('withdrawn' in r for r in rows)
        tags = [c['text'] for c in out['created'] if c['className'] == 'standings-tag']
        assert tags.count('Tied 1st') == 3 and 'Withdrawn' in tags

    def test_sole_leader_is_still_gold(self, tmp_path):
        standings = [_row(1, 1, 2, 4), _row(2, 2, 1, 0), _row(3, 3, 0, -4)]
        out = run_live(tmp_path, [], {
            '/api/display/state': _state('waiting'),
            '/display/outcome/': _outcome_json(format='round_robin', finished=True, standings=standings,
                                               champion={'id': 1, 'name': 'Bot1', 'players': ''}),
        }, page_config={'tournamentId': 1, 'tvCode': 'ABC123', 'timerDuration': 150, 'format': 'round_robin'})
        assert out['activeViews'] == ['view-winner']
        rows = _rows(out)
        assert rows[1] == 'leader' and not any('tied-first' in r for r in rows)  # rows[0]: the header

    def test_playoff_champion_screen_labels_the_group_table(self, tmp_path):
        standings = [_row(1, 1, 2, 4), _row(2, 2, 1, 0), _row(3, 3, 1, 0), _row(4, 4, 0, -4)]
        out = run_live(tmp_path, [], {
            '/api/display/state': _state('waiting'),
            '/display/outcome/': _outcome_json(format='round_robin_playoffs', finished=True, standings=standings,
                                               champion={'id': 4, 'name': 'Bot4', 'players': ''},
                                               standings_label='Group stage'),
        }, page_config={'tournamentId': 1, 'tvCode': 'ABC123', 'timerDuration': 150,
                        'format': 'round_robin_playoffs'})
        assert out['activeViews'] == ['view-winner']
        assert _texts(out)['winner-name'] == 'Bot4'
        captions = [c['text'] for c in out['created'] if c['tag'] == 'CAPTION']
        assert captions == ['Group stage']
        assert not any('leader' in r for r in _rows(out))

    def test_lost_connection_shows_and_clears_after_the_resync(self, tmp_path):
        responses = {'/api/display/state': _state('scoreboard', current_match=_match())}
        out = run_live(tmp_path, [['event', 'disconnect', 'transport close'], ['timers']], responses)
        assert 'visible' in out['elements']['conn-lost']['classes']
        assert 'stale' in out['elements']['live-badge']['classes']
        out = run_live(tmp_path, [['event', 'disconnect', 'transport close'], ['timers'],
                                  ['event', 'connect', None]], responses)
        assert 'visible' not in out['elements']['conn-lost']['classes']
        assert 'stale' not in out['elements']['live-badge']['classes']
        # A quick reconnect (before the delay) never shows it
        out = run_live(tmp_path, [['event', 'disconnect', 'transport close'], ['event', 'connect', None],
                                  ['timers']], responses)
        assert 'visible' not in out['elements']['conn-lost']['classes']

    def test_reloads_when_the_server_version_changes(self, tmp_path):
        responses = {'/api/display/state': _state('waiting')}
        out = run_live(tmp_path, [['event', 'server_info', {'version': 'abc'}],
                                  ['event', 'server_info', {'version': 'abc'}]], responses)
        assert out['reloaded'] is False
        out = run_live(tmp_path, [['event', 'server_info', {'version': 'abc'}],
                                  ['event', 'server_info', {'version': None}],
                                  ['event', 'server_info', {'version': 'def'}]], responses)
        assert out['reloaded'] is True

    def test_admin_correction_is_not_announced(self, tmp_path):
        responses = {'/api/display/state': _state('scoreboard', current_match=_match(s1=2, s2=1))}
        out = run_live(tmp_path, [['event', 'match_complete', {
            'tournament_id': 1, 'match_id': 7, 'winner': _team(1), 'next_match': None, 'correction': True}]],
            responses)
        assert out['activeViews'] == ['view-scoreboard']
        assert 'Bot1' not in json.dumps(_texts(out).get('match-winner-name', ''))
        # ... and the same result without the flag is announced
        out = run_live(tmp_path, [['event', 'match_complete', {
            'tournament_id': 1, 'match_id': 7, 'winner': _team(1),
            'next_match': {'match_id': 8, 'team1': _team(3), 'team2': _team(4)}}]], responses)
        assert out['activeViews'] == ['view-match-winner']

    def test_cleared_message_shows_the_default_everywhere(self, tmp_path):
        out = run_live(tmp_path, [
            ['event', 'display_update', _state('message', custom_message='Break - back in 5')],
            ['event', 'display_update', _state('message', custom_message='')],
        ], {'/api/display/state': _state('waiting')})
        assert out['activeViews'] == ['view-message']
        assert _texts(out)['message-text'] == 'Welcome!'

    def test_pairing_badge_is_not_over_the_bracket(self, tmp_path):
        out = run_live(tmp_path, [['event', 'display_update', _state('bracket')]],
                       {'/api/display/state': _state('waiting'), '/display/controllers/': {'online': False}})
        assert out['activeViews'] == ['view-bracket']
        assert 'over-bracket' in out['elements']['tv-pairing-badge']['classes']


# ------------------------------------------------------------------ live.css

class TestLiveCss:
    def test_4k_grows_the_root_size_above_1080p(self):
        assert re.search(r'@media \(min-height: 1081px\)\s*{\s*html\s*{\s*font-size: calc\(100vh / 67\.5\)',
                         LIVE_CSS)
        assert 'max-width: 1400px' not in LIVE_CSS  # the match box grows too

    def test_overtime_and_time_up_text_is_white_with_a_shadow(self):
        overtime = re.search(r'\.timer-display\.overtime\s*{([^}]*)}', LIVE_CSS).group(1)
        finished = re.search(r'\.timer-display\.finished\s*{([^}]*)}', LIVE_CSS).group(1)
        assert 'color: #fff' in overtime and 'color: #fff' in finished
        timer = re.search(r'\n    \.timer-display\s*{([^}]*)}', LIVE_CSS).group(1)
        assert 'text-shadow' in timer and '!important' in timer

    def test_phones_get_their_own_layout(self):
        phone = LIVE_CSS[LIVE_CSS.index('@media (max-width: 600px)'):]
        assert '.next-match-preview' in phone and 'flex-direction: column' in phone
        assert '.playing-next-indicator' in phone and 'bottom: 0.5rem' in phone

    def test_long_names_wrap_to_two_lines_instead_of_being_cut(self):
        wrap = re.search(r'\.fit-name\.fit-wrap\s*{([^}]*)}', LIVE_CSS).group(1)
        assert 'white-space: normal' in wrap and '-webkit-line-clamp: 2' in wrap


# ------------------------------------------------------------------ bracket and scoreboard pages

class TestBracketPage:
    def _html(self, client, url):
        response = client.get(url)
        assert response.status_code == 200
        return response.get_data(as_text=True)

    def _cards(self, html):
        return re.findall(r'data-match-id="(\d+)"', html)

    def test_32_teams_round_one_shows_the_half_with_the_live_match(self, app, client):
        with app.app_context():
            tid, _ = _tournament('single_elimination', teams=32)
            html = self._html(client, f'/display/bracket/{tid}')
            assert 'Top half' in html
            # 8 + 4 + 2 + 1 (half of rounds 1-4) + the final
            assert len(self._cards(html)) == 16
            current = Match.query.filter_by(tournament_id=tid, is_current=True).first()
            assert f'data-match-id="{current.id}"' in html
            # The header still counts the whole tournament
            assert '0/31' in html

    def test_32_teams_after_round_one_hides_it(self, app, client):
        with app.app_context():
            tid, _ = _tournament('single_elimination', teams=32)
            _play(tid, limit=16)
            html = self._html(client, f'/display/bracket/{tid}')
            assert 'Finished rounds hidden' in html
            assert 'Top half' not in html and 'Bottom half' not in html
            assert len(self._cards(html)) == 15  # rounds 2-5

    def test_small_screens_ask_for_shorter_columns(self, app, client):
        with app.app_context():
            tid, _ = _tournament('single_elimination', teams=32)
            html = self._html(client, f'/display/bracket/{tid}?rows=4')
            assert 'Part 1 of 4' in html
            assert len(self._cards(html)) == 4 + 2 + 1 + 1 + 1
            tid16, _ = _tournament('single_elimination', teams=16, name='Sixteen')
            assert 'focus-note' not in self._html(client, f'/display/bracket/{tid16}').split('</style>')[-1]
            html = self._html(client, f'/display/bracket/{tid16}?rows=4')
            assert 'Top half' in html and len(self._cards(html)) == 4 + 2 + 1 + 1
            # The page itself asks for it on a small screen (elimination only)
            assert "params.set('rows', '4')" in html

    def test_small_brackets_are_shown_whole(self, app, client):
        with app.app_context():
            tid, _ = _tournament('single_elimination', teams=8)
            html = self._html(client, f'/display/bracket/{tid}')
            assert len(self._cards(html)) == 7
            assert 'focus-note' not in html.split('</style>')[-1]

    def test_bracket_uses_the_tournament_theme(self, app, client):
        with app.app_context():
            tid, _ = _tournament('single_elimination', teams=4)
            state = DisplayState.for_tournament(tid)
            state.theme = 'princess'
            db.session.commit()
            html = self._html(client, f'/display/bracket/{tid}')
            assert '--ru-primary: #ff1493' in html
            assert "socket.on('theme_change'" in html

    def test_double_elimination_side_note_does_not_claim_hidden_rounds(self, app, client):
        # Only the winners side is shown: the losers rounds left out are not
        # 'finished rounds' (nothing has been played yet)
        with app.app_context():
            tid, _ = _tournament('double_elimination', teams=16)
            html = self._html(client, f'/display/bracket/{tid}')
            assert 'Winners bracket' in html
            assert 'finished rounds hidden' not in html
            html = self._html(client, f'/display/bracket/{tid}?rows=4')
            assert 'Winners bracket, top half' in html

    def test_theme_colours_stay_readable(self, app, client):
        with app.app_context():
            tid, _ = _tournament('single_elimination', teams=4)
            state = DisplayState.for_tournament(tid)
            # Hacker: bright green round titles need dark text
            state.theme = 'hacker'
            db.session.commit()
            html = self._html(client, f'/display/bracket/{tid}')
            assert '--on-primary: #0a0a12' in html
            assert 'bracket-screen theme-light' not in html
            # Princess (light): white text on pink, darker winner colours
            state.theme = 'princess'
            db.session.commit()
            html = self._html(client, f'/display/bracket/{tid}')
            assert '--on-primary: #fff' in html
            assert 'bracket-screen theme-light' in html
            # The default theme keeps its look
            state.theme = 'dark-orange'
            db.session.commit()
            html = self._html(client, f'/display/bracket/{tid}')
            assert '--on-primary: #fff' in html and 'bracket-screen theme-light' not in html

    def test_bracket_page_does_not_create_a_display_state(self, app, client):
        with app.app_context():
            tid, _ = _tournament('single_elimination', teams=4)
            self._html(client, f'/display/bracket/{tid}')
            assert DisplayState.query.filter_by(tournament_id=tid).first() is None

    def test_forfeit_and_withdrawn_are_labelled(self, app, client):
        with app.app_context():
            tid, ids = _tournament('round_robin', teams=4)
            audit.record('team.withdraw', 'withdrawn', tournament_id=tid, details={'team_id': ids[3]})
            db.session.flush()
            forfeit_withdrawn(tid)
            db.session.commit()
            html = self._html(client, f'/display/bracket/{tid}')
            assert 'withdrawn</span>' in html
            assert 'Forfeit</div>' in html

    def test_tied_first_has_no_gold_row(self, app, client):
        with app.app_context():
            tid, ids = _tournament('round_robin', teams=3)
            beats = {(ids[0], ids[1]), (ids[1], ids[2]), (ids[2], ids[0])}
            _play(tid, pick=lambda m: m.team1_id if (m.team1_id, m.team2_id) in beats else m.team2_id)
            html = self._html(client, f'/display/bracket/{tid}')
            body = html.split('</style>')[-1]
            assert 'class="leader' not in body
            assert body.count('tied 1st</span>') == 3


class TestScoreboardPage:
    def test_finished_tournament_names_the_champion(self, app, client):
        with app.app_context():
            tid, ids = _tournament('single_elimination', teams=4)
            _play(tid)
            html = client.get(f'/display/scoreboard/{tid}').get_data(as_text=True)
            assert 'Waiting for Next Match' not in html
            assert 'Tournament complete' in html and 'Champion:' in html
            assert 'LIVE' not in html.split('</style>')[-1].split('<script')[0]
