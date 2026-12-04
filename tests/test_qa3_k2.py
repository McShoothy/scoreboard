"""
QA round 3 fixes for the TV and display pages (group K2).

- an undo, a result or another mode during the 3-2-1 calls the 3-2-1 off:
  no phantom clock, no 'TIME!', no LIVE scoreboard of a finished match
  (F0.0, F0.1); a normal start still ends on the running scoreboard
- C17: a state load sent before a live score, mode or result never paints
  its older data over it (F1.2)
- the pairing QR codes are dark on light with a quiet zone, so any scanner
  reads them (F3.1)
- phone scores never run together (F4.0), light-theme contrast (f4.4),
  phone landscape (f4.2), long titles (f4.6), phone bracket header (f4.1),
  pairing card sizes (f4.5)
- the TV-facing pages never show the admin's flash messages (f2.1)
- a TV that loads after a decided overtime asks for the winner (f0.1)
"""
import base64
import io
import json
import pathlib
import re
import shutil
import subprocess
from datetime import timedelta

import pytest

from app import db
from app.models import Tournament, utc_now

ROOT = pathlib.Path(__file__).resolve().parent.parent
HARNESS = ROOT / 'tests' / 'js' / 'page_harness.js'
NODE = shutil.which('node')
ZBARIMG = shutil.which('zbarimg')
needs_node = pytest.mark.skipif(not NODE, reason='node not installed')
LIVE_CSS = (ROOT / 'app' / 'static' / 'css' / 'live.css').read_text()


# ------------------------------------------------------------------ helpers

def run_live(tmp_path, steps, responses):
    scenario = tmp_path / f'scenario_{len(list(tmp_path.iterdir()))}.json'
    config = {'tournamentId': 1, 'tvCode': 'ABC123', 'timerDuration': 150, 'format': 'single_elimination'}
    scenario.write_text(json.dumps({'pageConfig': config, 'responses': responses, 'steps': steps}))
    result = subprocess.run([NODE, str(HARNESS), str(ROOT / 'app' / 'static' / 'js' / 'live.js'), str(scenario)],
                            capture_output=True, text=True, timeout=60)
    assert result.returncode == 0, result.stderr
    return json.loads(result.stdout)


def _team(i):
    return {'id': i, 'name': f'Bot{i}', 'player1': f'P{i}a', 'player2': ''}


def _match(mid=7, s1=0, s2=0, t1=1, t2=2):
    return {'id': mid, 'tournament_id': 1, 'team1': _team(t1), 'team2': _team(t2),
            'team1_score': s1, 'team2_score': s2, 'is_current': True, 'is_completed': False}


def _iso(dt):
    return dt.isoformat()


def _state(mode, **extra):
    now = utc_now()
    state = {'mode': mode, 'tournament_id': 1, 'theme': 'dark-orange', 'server_time': _iso(now),
             'timer_started_at': None, 'timer_duration': None, 'winner_team_id': None,
             'custom_message': None, 'current_match': _match(),
             'tournament': {'id': 1, 'status': 'in_progress', 'timer_duration': 150}}
    state.update(extra)
    return state


def _countdown_state(lead=4, **extra):
    now = utc_now()
    return _state('countdown', timer_started_at=_iso(now + timedelta(seconds=lead)), timer_duration=150,
                  **extra)


# Real intervals in the harness (it never runs setInterval callbacks):
# install them, then tick them one second at a time
INSTALL_INTERVALS = ["call", """() => {
    globalThis.__iv = [];
    globalThis.setInterval = fn => { globalThis.__iv.push(fn); return globalThis.__iv.length; };
    globalThis.clearInterval = id => { if (id) globalThis.__iv[id - 1] = null; };
}"""]
TICK = ["call", "() => globalThis.__iv.slice().forEach(f => f && f())"]
# Run the queued setTimeout callbacks (the 300 ms flash at the end of the 3-2-1)
TIMERS = ["timers"]
# What the screen's clock and badge are doing, for the output
PROBE = ["call", """() => { document.getElementById('probe').textContent = JSON.stringify({
    countdown: countdownRunning, timerRunning: !!timerInterval,
    live: document.getElementById('live-badge').style.display || '',
    clockStartedAt: clock.startedAt }); }"""]


def _probe(out):
    return json.loads(out['elements']['probe']['text'])


def _mode_posts(out):
    return [f for f in out['fetches'] if f['url'] == '/api/display/mode' and f['method'] == 'POST']


def _start_steps(state):
    """The operator presses Start: the server sends start_countdown, then the
    countdown display state with the new clock."""
    return [INSTALL_INTERVALS,
            ["event", "start_countdown", {"tournament_id": 1, "timer_duration": 150}],
            ["event", "display_update", state]]


# ------------------------------------------------------------------ the 3-2-1 (F0.0, F0.1)

@needs_node
class TestCountdownCalledOff:
    def test_a_normal_start_ends_on_the_live_scoreboard_with_the_server_clock(self, tmp_path):
        start = _countdown_state(lead=0.2)
        out = run_live(tmp_path, _start_steps(start) + [TICK] * 4 + [TIMERS, PROBE],
                       {'/api/display/state': _state('waiting')})
        assert out['activeViews'] == ['view-scoreboard']
        probe = _probe(out)
        assert probe == {'countdown': False, 'timerRunning': True, 'live': 'block',
                         'clockStartedAt': start['timer_started_at']}
        assert _mode_posts(out), 'the TV tells the server the 3-2-1 is over'
        assert out['elements']['match-timer']['text'] in ('2:30', '2:29', '2:28')

    def test_undo_during_the_3_2_1_leaves_the_reopened_match_with_a_stopped_clock(self, tmp_path):
        # F0.0: the next match (7) is started, then the last result (match 6)
        # is undone: the server reopens 6 and clears the clock
        reopened = _state('scoreboard', current_match=_match(mid=6, s1=2, s2=0, t1=3, t2=4))
        out = run_live(tmp_path, _start_steps(_countdown_state())
                       + [TICK, ["call", "updateDisplay", [reopened]]]
                       + [TICK] * 4 + [TIMERS, PROBE],
                       {'/api/display/state': _state('waiting')})
        probe = _probe(out)
        assert probe['countdown'] is False
        assert probe['timerRunning'] is False, 'no phantom clock on the reopened match'
        assert probe['clockStartedAt'] is None
        assert out['activeViews'] == ['view-scoreboard']
        assert out['elements']['team1-name']['text'] == 'Bot3'
        assert out['elements']['match-timer']['text'] == '2:30'   # the idle clock, never TIME!
        assert not _mode_posts(out)
        assert not [e for e in out['emits'] if e[0] == 'winner_pending']

    def test_the_server_clock_cleared_even_for_the_same_match_calls_it_off(self, tmp_path):
        stopped = _state('scoreboard')   # same match 7, no clock
        out = run_live(tmp_path, _start_steps(_countdown_state())
                       + [["call", "updateDisplay", [stopped]]] + [TICK] * 4 + [TIMERS, PROBE],
                       {'/api/display/state': _state('waiting')})
        probe = _probe(out)
        assert probe['timerRunning'] is False and probe['countdown'] is False
        assert out['elements']['match-timer']['text'] == '2:30'

    def test_a_result_during_the_3_2_1_keeps_the_winner_announcement(self, tmp_path):
        # F0.1: a forfeit confirmed during the 3-2-1
        result = {'match_id': 7, 'tournament_id': 1, 'winner_id': 1, 'winner': _team(1),
                  'team1_score': 0, 'team2_score': 0,
                  'next_match': {'match_id': 8, 'round': 1, 'team1': _team(3), 'team2': _team(4)}}
        out = run_live(tmp_path, _start_steps(_countdown_state())
                       + [TICK, ["event", "match_complete", result]] + [TICK] * 4 + [PROBE],
                       {'/api/display/state': _state('waiting')})
        assert out['activeViews'] == ['view-match-winner']
        probe = _probe(out)
        assert probe['countdown'] is False and probe['timerRunning'] is False
        assert probe['live'] != 'block'
        assert not _mode_posts(out)

    def test_a_cancel_during_the_final_flash_also_counts(self, tmp_path):
        # The 3-2-1 ended (300 ms flash queued), then a message arrives
        message = _state('message', custom_message='Lunch break')
        out = run_live(tmp_path, _start_steps(_countdown_state())
                       + [TICK] * 4 + [["event", "display_update", message], TIMERS, PROBE],
                       {'/api/display/state': _state('waiting')})
        assert out['activeViews'] == ['view-message']
        assert out['elements']['message-text']['text'] == 'Lunch break'
        assert _probe(out)['timerRunning'] is False
        assert 'active' not in out['elements']['transition-overlay']['classes']

    def test_a_message_during_the_3_2_1_stays_on_screen(self, tmp_path):
        message = _state('message', custom_message='Lunch break')
        out = run_live(tmp_path, _start_steps(_countdown_state())
                       + [TICK, ["event", "display_update", message]] + [TICK] * 4 + [TIMERS, PROBE],
                       {'/api/display/state': _state('waiting')})
        assert out['activeViews'] == ['view-message']
        assert _probe(out)['live'] != 'block'
        assert not _mode_posts(out)

    def test_back_to_the_scoreboard_after_such_a_message_runs_the_server_clock(self, tmp_path):
        start = _countdown_state(lead=-5)   # its clock started 5 s ago on the server
        message = _state('message', custom_message='Lunch break', timer_started_at=start['timer_started_at'],
                         timer_duration=150)
        back = _state('scoreboard', timer_started_at=start['timer_started_at'], timer_duration=150)
        out = run_live(tmp_path, _start_steps(start)
                       + [TICK, ["event", "display_update", message], ["call", "updateDisplay", [back]],
                          PROBE],
                       {'/api/display/state': _state('waiting')})
        assert out['activeViews'] == ['view-scoreboard']
        assert _probe(out)['timerRunning'] is True, 'the clock the server runs is shown running'

    def test_a_countdown_state_with_its_clock_does_not_restart_the_3_2_1(self, tmp_path):
        # The second display_update of the same start (or a resync) changes nothing
        start = _countdown_state()
        out = run_live(tmp_path, _start_steps(start) + [TICK, ["event", "display_update", start], PROBE],
                       {'/api/display/state': _state('waiting')})
        assert out['activeViews'] == ['view-countdown']
        assert out['elements']['countdown-number']['text'] == 2
        assert _probe(out)['countdown'] is True


# ------------------------------------------------------------------ C17: stale loads (F1.2)

# Hold every fetch answer until RELEASE (a slow network)
SLOW_FETCH = ["call", """() => {
    const fast = globalThis.fetch;
    globalThis.__held = [];
    globalThis.fetch = (url, opts) => fast(url, opts).then(r => new Promise(res => globalThis.__held.push(() => res(r))));
}"""]
RELEASE = ["call", "() => globalThis.__held.splice(0).forEach(f => f())"]


@needs_node
class TestStaleStateLoads:
    def test_a_slow_resync_does_not_take_a_point_back(self, tmp_path):
        stale = _state('scoreboard', current_match=_match(s1=21, s2=33))
        out = run_live(tmp_path, [
            SLOW_FETCH,
            ["call", "loadDisplayState", []],
            ["event", "score_update", {"match_id": 7, "tournament_id": 1, "team1_score": 22, "team2_score": 33}],
            RELEASE,
        ], {'/api/display/state': stale})
        assert out['elements']['team1-score']['text'] == 22
        assert out['elements']['team2-score']['text'] == 33

    def test_a_load_sent_after_the_point_is_applied_as_it_is(self, tmp_path):
        state = _state('scoreboard', current_match=_match(s1=5, s2=1))
        out = run_live(tmp_path, [
            ["event", "score_update", {"match_id": 7, "tournament_id": 1, "team1_score": 4, "team2_score": 1}],
            ["call", "loadDisplayState", []],
        ], {'/api/display/state': state})
        assert out['elements']['team1-score']['text'] == 5

    def test_a_slow_resync_does_not_undo_a_message(self, tmp_path):
        out = run_live(tmp_path, [
            SLOW_FETCH,
            ["call", "loadDisplayState", [{"quiet": True}]],
            ["event", "display_update", _state('message', custom_message='Lunch break')],
            RELEASE,
        ], {'/api/display/state': _state('scoreboard', current_match=_match(s1=1))})
        assert out['activeViews'] == ['view-message']

    def test_a_slow_resync_does_not_replace_the_winner_announcement(self, tmp_path):
        result = {'match_id': 7, 'tournament_id': 1, 'winner_id': 1, 'winner': _team(1),
                  'team1_score': 3, 'team2_score': 1, 'next_match': None}
        out = run_live(tmp_path, [
            ["call", "updateDisplay", [_state('scoreboard', current_match=_match(s1=3, s2=1))]],
            SLOW_FETCH,
            ["call", "loadDisplayState", [{"quiet": True}]],
            ["event", "match_complete", result],
            RELEASE,
        ], {'/api/display/state': _state('scoreboard', current_match=_match(s1=2, s2=1)),
            '/display/outcome/': {'finished': False, 'standings': []}})
        assert 'view-match-winner' in out['activeViews']

    def test_a_slow_resync_from_before_a_side_swap_is_dropped(self, tmp_path):
        before_swap = _state('scoreboard', current_match=_match(s1=4, s2=1))
        out = run_live(tmp_path, [
            ["call", "updateDisplay", [before_swap]],
            SLOW_FETCH,
            ["call", "loadDisplayState", []],
            ["event", "score_update", {"match_id": 7, "tournament_id": 1, "team1_score": 1, "team2_score": 4,
                                       "swap": True}],
            RELEASE,
        ], {'/api/display/state': before_swap})
        assert out['elements']['team1-score']['text'] == 1
        assert out['elements']['team2-score']['text'] == 4


# ------------------------------------------------------------------ golden point after a reload (f0.1)

@needs_node
class TestDecidedOvertimeAfterReload:
    def _ran_out(self, s1, s2):
        now = utc_now()
        return _state('scoreboard', current_match=_match(s1=s1, s2=s2),
                      timer_started_at=_iso(now - timedelta(seconds=200)), timer_duration=150)

    def test_a_decided_score_long_after_time_up_asks_for_the_winner(self, tmp_path):
        out = run_live(tmp_path, [], {'/api/display/state': self._ran_out(1, 2)})
        prompts = [e[1] for e in out['emits'] if e[0] == 'winner_pending']
        assert prompts and prompts[0]['match_id'] == 7
        assert out['elements']['match-timer']['text'] == 'TIME!'

    def test_level_scores_long_after_time_up_stay_in_overtime(self, tmp_path):
        out = run_live(tmp_path, [], {'/api/display/state': self._ran_out(2, 2)})
        assert out['elements']['match-timer']['text'] == 'OVERTIME'
        assert not [e for e in out['emits'] if e[0] == 'winner_pending']


# ------------------------------------------------------------------ pairing QR (F3.1)

def _qr_images(html):
    return [base64.b64decode(b) for b in re.findall(r'data:image/png;base64,([A-Za-z0-9+/=]+)', html)]


def _tournament_id():
    t = Tournament(name='Cup', format='single_elimination', status='in_progress')
    db.session.add(t)
    db.session.commit()
    return t.id


class TestPairingQr:
    def _pages(self, app, client):
        with app.app_context():
            tid = _tournament_id()
        pair = client.get('/display/').get_data(as_text=True)
        live = client.get(f'/display/live/{tid}').get_data(as_text=True)
        return pair, live

    def test_both_codes_are_dark_on_light_with_a_quiet_zone(self, app, client):
        from PIL import Image
        pair, live = self._pages(app, client)
        images = _qr_images(pair) + _qr_images(live)
        assert len(images) == 2
        for png in images:
            img = Image.open(io.BytesIO(png)).convert('L')
            corner = img.getpixel((0, 0))
            assert corner > 200, 'light background'
            # 4 modules of quiet zone (box 10 px), then the dark finder pattern
            assert img.getpixel((35, 35)) > 200
            assert img.getpixel((45, 45)) < 60, 'dark modules'

    @pytest.mark.skipif(not ZBARIMG, reason='zbarimg not installed')
    def test_a_standard_scanner_reads_them(self, app, client, tmp_path):
        pair, live = self._pages(app, client)
        for i, png in enumerate(_qr_images(pair) + _qr_images(live)):
            path = tmp_path / f'qr{i}.png'
            path.write_bytes(png)
            result = subprocess.run([ZBARIMG, '--raw', '-q', str(path)], capture_output=True, text=True)
            assert result.returncode == 0, result.stderr
            assert '/pair/' in result.stdout

    def test_the_frames_around_the_codes_are_light(self):
        index = (ROOT / 'app' / 'templates' / 'display' / 'index.html').read_text()
        container = re.search(r'\.qr-container \{([^}]*)\}', index).group(1)
        assert 'background: #fff' in container
        mini = re.search(r'\.tv-pairing-badge \.qr-mini \{([^}]*)\}', LIVE_CSS).group(1)
        assert 'background: #fff' in mini


# ------------------------------------------------------------------ admin messages (f2.1)

class TestNoAdminMessagesOnScreens:
    def test_the_tv_page_keeps_the_admins_message_for_the_admin_pages(self, app, client):
        with app.app_context():
            tid = _tournament_id()
        text = 'Min teams raised to 4: Round Robin + Playoffs needs at least 4.'
        with client.session_transaction() as s:
            s['_flashes'] = [('warning', text)]
        for url in (f'/display/live/{tid}', f'/display/live/{tid}?view=1', f'/display/bracket/{tid}',
                    f'/display/scoreboard/{tid}', f'/display/tournament/{tid}', '/display/'):
            page = client.get(url)
            assert page.status_code == 200, url
            assert text not in page.get_data(as_text=True), url
        with client.session_transaction() as s:
            assert s.get('_flashes') == [('warning', text)], 'still queued for the admin'


# ------------------------------------------------------------------ CSS (F4.0, f4.1, f4.2, f4.4, f4.5, f4.6)

def _media_block(css, query):
    start = css.index(query)
    depth, i = 0, css.index('{', start)
    for j in range(i, len(css)):
        if css[j] == '{':
            depth += 1
        elif css[j] == '}':
            depth -= 1
            if depth == 0:
                return css[i:j]
    raise AssertionError(query)


class TestScreenCss:
    def test_phone_scores_are_sized_by_the_width(self):
        base = re.search(r'\n    \.score-display \{([^}]*)\}', LIVE_CSS).group(1)
        assert 'min(18vh, 13vw)' in base and 'nowrap' in base
        phone = _media_block(LIVE_CSS, '@media (max-width: 600px)')
        assert re.search(r'\.scoreboard-view \.score-display \{\s*font-size: clamp\(2\.5rem, 15vw, 6rem\)', phone)
        assert 'min-width: 0' in phone

    def test_phone_landscape_hides_playing_next(self):
        block = _media_block(LIVE_CSS, '@media (max-height: 500px) and (orientation: landscape)')
        assert '.playing-next-indicator' in block and 'display: none' in block

    def test_light_theme_winner_name_is_dark_gold(self):
        assert '#a0700b' not in LIVE_CSS
        rule = re.search(r'body\.theme-light \.match-winner-view \.match-winner-name \{([^}]*)\}',
                         LIVE_CSS).group(1)
        assert '#6b4700' in rule
        assert 'body.theme-light .match-winner-view .up-next-label' in LIVE_CSS

    def test_long_titles_stop_at_two_lines(self):
        rule = re.search(r'\.scoreboard-view \.tournament-title h1,\s*\.waiting-title \{([^}]*)\}', LIVE_CSS)
        assert rule and '-webkit-line-clamp: 2' in rule.group(1)

    def test_phone_bracket_header_wraps(self):
        bracket = (ROOT / 'app' / 'templates' / 'display' / 'bracket.html').read_text()
        phone = _media_block(bracket, '@media (max-width: 600px)')
        assert '.bracket-header { height: auto' in phone and 'flex-basis: 100%' in phone

    def test_pairing_card_scales_with_the_screen(self):
        index = (ROOT / 'app' / 'templates' / 'display' / 'index.html').read_text()
        assert 'main.container' in index
        code = re.search(r'\.tv-code \{([^}]*)\}', index).group(1)
        assert 'vh' in code
