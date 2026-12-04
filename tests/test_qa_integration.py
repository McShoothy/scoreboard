"""
Integration gaps between the QA fix groups (merged on event-readiness-fixes).

Each class is one gap: a socket event one group emits and another group's
page must handle, a flow that spans the server and both pages, or a shared
template. The page scripts run in Node through tests/js/page_harness.js
(live.js) and tests/js/ipad_harness.js (ipad.js).
"""
import json
import pathlib
import re
import shutil
import subprocess
from datetime import timedelta

import pytest

from app import db, presence, socketio
from app.blueprints import socket_events
from app.brackets import complete_match_with_winner, generate_bracket
from app.models import APIToken, AuditLog, DisplayState, Match, Team, Tournament, TVSession, utc_now

ROOT = pathlib.Path(__file__).resolve().parent.parent
NODE = shutil.which('node')
needs_node = pytest.mark.skipif(not NODE, reason='node not installed')
LIVE_JS = ROOT / 'app' / 'static' / 'js' / 'live.js'
IPAD_JS = ROOT / 'app' / 'static' / 'js' / 'ipad.js'
PAGE_CONFIG_RE = re.compile(r'<script id="page-config" type="application/json">(.*?)</script>', re.S)
NOW = 1_800_000_000_000  # ms


# ---------------------------------------------------------------- helpers

def make(fmt='single_elimination', n=4, players=('a', 'b'), name=None):
    t = Tournament(name=name or f'Integ {fmt}', format=fmt, status='in_progress')
    db.session.add(t)
    db.session.commit()
    ids = []
    for i in range(n):
        team = Team(name=f'{t.name} T{i + 1}', player1=players[0], player2=players[1], tournament_id=t.id)
        db.session.add(team)
        db.session.commit()
        ids.append(team.id)
    generate_bracket(t.id, fmt, ids)
    return t.id


def current(tid):
    return Match.query.filter_by(tournament_id=tid, is_current=True).first()


def sock(app, client=None, tid=None):
    s = socketio.test_client(app, flask_test_client=client) if client else socketio.test_client(app)
    if tid is not None:
        s.emit('join_tournament', {'tournament_id': tid})
    s.get_received()
    return s


def received(s, name):
    return [e['args'][0] for e in s.get_received() if e['name'] == name]


def page_config(client, url):
    html = client.get(url).get_data(as_text=True)
    return json.loads(PAGE_CONFIG_RE.search(html).group(1))


def _run(tmp_path, harness, script, scenario):
    f = tmp_path / f'scenario_{len(list(tmp_path.iterdir()))}.json'
    f.write_text(json.dumps(scenario))
    result = subprocess.run([NODE, str(ROOT / 'tests' / 'js' / harness), str(script), str(f)],
                            capture_output=True, text=True, timeout=60)
    assert result.returncode == 0, result.stderr
    return json.loads(result.stdout)


def team(i, players=True):
    return {'id': i, 'name': f'Bot{i}', 'player1': f'P{i}a' if players else '',
            'player2': f'P{i}b' if players else ''}


def live_match(mid=7, s1=0, s2=0):
    return {'id': mid, 'tournament_id': 1, 'team1': team(1), 'team2': team(2),
            'team1_score': s1, 'team2_score': s2, 'is_current': True, 'is_completed': False}


def live_state(mode='scoreboard', **extra):
    now = utc_now()
    state = {'mode': mode, 'tournament_id': 1, 'theme': 'dark-orange', 'server_time': now.isoformat(),
             'timer_started_at': None, 'timer_duration': None, 'winner_team_id': None,
             'tournament': {'id': 1, 'status': 'in_progress'}}
    state.update(extra)
    return state


def run_live(tmp_path, steps, responses, tv_code='ABC123'):
    config = {'tournamentId': 1, 'tvCode': tv_code, 'timerDuration': 150, 'format': 'single_elimination'}
    return _run(tmp_path, 'page_harness.js', LIVE_JS,
                {'pageConfig': config, 'responses': responses, 'steps': steps})


def ipad_cfg(**over):
    base = {'tournamentId': 1, 'serverTVCode': '', 'serverTVUnassigned': False, 'currentMatchId': 10,
            'team1Id': 101, 'team2Id': 102, 'team1Name': 'Delta', 'team2Name': 'Zeta',
            'team1Score': 0, 'team2Score': 0, 'hasTeam1': True, 'hasTeam2': True,
            'timerDuration': 60, 'format': 'single_elimination', 'loginUrl': '/login'}
    base.update(over)
    return base


def run_ipad(tmp_path, steps, responses=None, config=None):
    base = {'/api/display/state': {'mode': 'scoreboard', 'theme': 'dark-orange', 'tournament_id': 1,
                                   'timer_started_at': None, 'timer_duration': None},
            '/api/tv/sessions': [], '/api/tournament/': {}, '/display/outcome/': {'__status': 404}}
    base.update(responses or {})
    return _run(tmp_path, 'ipad_harness.js', IPAD_JS,
                {'pageConfig': config or ipad_cfg(), 'responses': base, 'steps': steps, 'now': NOW})


def el(out, element_id):
    return out['elements'].get(element_id, {'text': '', 'classes': [], 'display': None, 'disabled': False})


def emitted(out, name):
    return [payload for n, payload in out['emits'] if n == name]


# ---------------------------------------------------------------- 1. tournament_deleted / team_updated

class TestDeleteAndRenameEvents:
    def test_delete_broadcasts_and_tv_session_is_freed(self, app, authenticated_client):
        with app.app_context():
            tid = make()
            name = db.session.get(Tournament, tid).name
            db.session.add(TVSession(code='DELTV1', tournament_id=tid, last_seen=utc_now()))
            db.session.commit()
        watcher = sock(app)
        r = authenticated_client.post(f'/admin/tournaments/{tid}/delete', data={'confirm_name': name})
        assert r.status_code == 302
        assert received(watcher, 'tournament_deleted') == [{'tournament_id': tid}]
        with app.app_context():
            assert TVSession.query.filter_by(code='DELTV1').one().tournament_id is None

    def test_rename_tells_every_tournament_the_team_plays_in(self, app, authenticated_client):
        with app.app_context():
            tid = make()
            t1 = current(tid).team1_id
        watcher = sock(app)
        r = authenticated_client.post(f'/admin/tournament/{tid}/team/{t1}/edit',
                                      json={'name': 'Renamed Bot', 'player1': '', 'player2': ''})
        assert r.status_code == 200, r.get_json()
        got = received(watcher, 'team_updated')
        assert got and got[0]['tournament_id'] == tid and got[0]['team']['name'] == 'Renamed Bot'

    def test_rename_of_a_global_team_reaches_its_tournament(self, app, authenticated_client):
        """Closed-registration tournaments use global teams (tournament_id NULL)."""
        with app.app_context():
            tid = make()
            m = current(tid)
            Team.query.filter_by(id=m.team1_id).update({'tournament_id': None})
            db.session.commit()
            t1 = m.team1_id
        watcher = sock(app)
        authenticated_client.post(f'/admin/teams/{t1}/edit', data={'name': 'Global New', 'player1': 'x',
                                                                   'player2': 'y'})
        got = received(watcher, 'team_updated')
        assert [g['tournament_id'] for g in got] == [tid]

    @needs_node
    def test_tv_leaves_a_deleted_tournament(self, tmp_path):
        responses = {'/api/display/state': live_state(current_match=live_match())}
        out = run_live(tmp_path, [['event', 'tournament_deleted', {'tournament_id': 2}]], responses)
        assert out['activeViews'] == ['view-scoreboard']  # another tournament: ignored
        out = run_live(tmp_path, [['event', 'tournament_deleted', {'tournament_id': 1}], ['timers']], responses)
        assert out['activeViews'] == ['view-message']
        assert out['elements']['message-text']['text'] == 'This tournament was deleted'
        assert out['location'] == '/display/'  # back to the pairing screen (same TV code)
        # A spectator's page goes back to the list of tournaments instead
        out = run_live(tmp_path, [['event', 'tournament_deleted', {'tournament_id': 1}], ['timers']],
                       responses, tv_code='')
        assert out['location'] == '/display/watch'

    @needs_node
    def test_tv_shows_a_new_team_name_at_once(self, tmp_path):
        renamed = {'id': 2, 'name': 'Zeta Prime', 'player1': '', 'player2': ''}
        # During a 3-2-1 (no resync then): patched on screen at once
        before = live_match()
        out = run_live(tmp_path, [['event', 'start_countdown', {'tournament_id': 1, 'timer_duration': 60}],
                                  ['event', 'team_updated', {'tournament_id': 1, 'team': renamed}]],
                       {'/api/display/state': live_state(current_match=before)})
        texts = {k: v['text'] for k, v in out['elements'].items()}
        assert out['activeViews'] == ['view-countdown']
        assert texts['team2-name'] == 'Zeta Prime'
        assert texts['team2-players'] == ''  # no lone '&'
        assert texts['team1-name'] == 'Bot1'
        # Otherwise the state is reloaded too (next match, standings)
        after = dict(before, team2=renamed)
        out = run_live(tmp_path, [['event', 'team_updated', {'tournament_id': 1, 'team': renamed}]],
                       {'/api/display/state': live_state(current_match=after)})
        assert out['elements']['team2-name']['text'] == 'Zeta Prime'
        assert len([f for f in out['fetches'] if f['url'].startswith('/api/display/state')]) >= 3

    @needs_node
    def test_ipad_says_the_tournament_was_deleted(self, tmp_path):
        out = run_ipad(tmp_path, [['event', 'tournament_deleted', {'tournament_id': 1}],
                                  ['eval', "document.getElementById('tournament-banner-link').href"],
                                  ['call', 'updateScore', [1, 1]]])
        assert el(out, 'tournament-banner-title')['text'] == 'This tournament was deleted'
        assert 'd-none' not in el(out, 'tournament-banner')['classes']
        assert out['evals'] == ['/input/']
        assert el(out, 'start-match-btn')['disabled'] is True
        assert not emitted(out, 'update_score')  # nothing can be scored any more

    @needs_node
    def test_ipad_ignores_other_tournaments_delete(self, tmp_path):
        out = run_ipad(tmp_path, [['event', 'tournament_deleted', {'tournament_id': 9}]])
        assert el(out, 'tournament-banner-title')['text'] != 'This tournament was deleted'

    @needs_node
    def test_ipad_shows_a_renamed_team(self, tmp_path):
        out = run_ipad(tmp_path, [['event', 'team_updated', {'tournament_id': 1, 'team': {
            'id': 102, 'name': 'Zeta Prime', 'player1': 'Ann', 'player2': ''}}]])
        assert el(out, 'team2-name')['text'] == 'Zeta Prime'
        assert el(out, 'team2-players')['text'] == 'Ann'
        assert el(out, 'win-btn-2')['text'] == 'Zeta Prime Wins'


# ---------------------------------------------------------------- 2. flash messages once

class TestFlashesOnce:
    def test_failed_login_message_once(self, app, client):
        r = client.post('/login', data={'username': 'testadmin', 'password': 'wrong'}, follow_redirects=True)
        html = r.get_data(as_text=True)
        assert html.count('Invalid username or password') == 1

    def test_users_page_message_once(self, app, authenticated_client):
        r = authenticated_client.post('/admin/users/add', data={'username': 'newbie', 'password': 'short'},
                                      follow_redirects=True)
        html = r.get_data(as_text=True)
        flashes = re.findall(r'<div class="alert alert-[a-z]+ alert-dismissible', html)
        assert len(flashes) == 1, html

    def test_every_page_renders_flashes_through_one_block(self):
        templates = ROOT / 'app' / 'templates'
        users = [p.relative_to(templates).as_posix() for p in templates.rglob('*.html')
                 if 'get_flashed_messages' in p.read_text()]
        # base.html for every page; the login card shows them itself and
        # turns base.html's block off
        assert sorted(users) == ['auth/login.html', 'base.html']
        assert '{% block flashes %}{% endblock %}' in (templates / 'auth' / 'login.html').read_text()


# ---------------------------------------------------------------- 3. finishing a tournament

def _play_round(tid):
    """Team 1 wins every match, each by a different margin (no tie for first)."""
    for i, m in enumerate(Match.query.filter_by(tournament_id=tid, is_completed=False)
                          .order_by(Match.id).all()):
        if m.team1_id and m.team2_id:
            Match.query.filter_by(tournament_id=tid, is_current=True).update({'is_current': False})
            m.is_current = True
            m.team1_score, m.team2_score = 3 + i, 1
            db.session.flush()
            complete_match_with_winner(m, m.team1_id)
    db.session.commit()


class TestFinishSwiss:
    def test_swiss_never_finishes_by_itself(self, app):
        with app.app_context():
            tid = make('swiss', n=4)
            _play_round(tid)
            t = db.session.get(Tournament, tid)
            assert t.status != 'completed'
            from app.tournament_state import outcome
            o = outcome(t)
            assert o['finished'] is False and o['waiting_for'] == 'next_swiss_round'
            assert 'Finish tournament' in o['message']

    def test_finish_button_is_offered_and_refused_mid_round(self, app, authenticated_client):
        with app.app_context():
            tid = make('swiss', n=4)
        html = authenticated_client.get(f'/admin/tournaments/{tid}').get_data(as_text=True)
        assert 'Finish tournament' in html
        assert re.search(r'<button type="submit" class="btn btn-success" disabled', html)
        r = authenticated_client.post(f'/admin/tournaments/{tid}/finish', follow_redirects=True)
        assert 'not finished yet' in r.get_data(as_text=True)
        with app.app_context():
            assert db.session.get(Tournament, tid).status != 'completed'

    def test_finish_marks_completed_and_shows_the_champion(self, app, authenticated_client):
        with app.app_context():
            tid = make('swiss', n=4)
            _play_round(tid)
            state = DisplayState.for_tournament(tid)
            state.mode = 'scoreboard'
            db.session.commit()
        screen = sock(app, tid=tid)
        r = authenticated_client.post(f'/admin/tournaments/{tid}/finish', follow_redirects=True)
        assert 'is finished' in r.get_data(as_text=True)
        with app.app_context():
            t = db.session.get(Tournament, tid)
            assert (t.status, t.current_phase) == ('completed', 'completed')
            assert DisplayState.for_tournament(tid).mode == 'winner'  # the champion screen (C12)
            assert AuditLog.query.filter_by(action='tournament.finish', tournament_id=tid).count() == 1
        events = screen.get_received()
        names = [e['name'] for e in events]
        assert 'display_update' in names and 'bracket_update' in names
        # TV and iPad: the outcome endpoint says it's over, with a champion
        o = authenticated_client.get(f'/display/outcome/{tid}').get_json()
        assert o['finished'] is True and o['champion'] is not None
        assert o['standings'] and o['waiting_for'] is None
        # Health: finished (grey), no "next round?" warning
        health = authenticated_client.get('/api/health').get_json()
        card = next(c for c in health['tournaments'] if c['id'] == tid)
        assert card['phase'] == 'finished'
        # The page shows it as finished; a second press changes nothing
        html = authenticated_client.get(f'/admin/tournaments/{tid}').get_data(as_text=True)
        assert 'Finished' in html
        r = authenticated_client.post(f'/admin/tournaments/{tid}/finish', follow_redirects=True)
        assert 'already finished' in r.get_data(as_text=True)

    def test_next_round_after_finish_reopens(self, app, authenticated_client):
        with app.app_context():
            tid = make('swiss', n=4)
            _play_round(tid)
        authenticated_client.post(f'/admin/tournaments/{tid}/finish')
        r = authenticated_client.post(f'/admin/tournaments/{tid}/swiss/next-round', follow_redirects=True)
        assert 'running again' in r.get_data(as_text=True)
        with app.app_context():
            t = db.session.get(Tournament, tid)
            assert (t.status, t.current_phase) == ('in_progress', 'group')
            assert current(tid) is not None

    def test_finish_is_only_for_swiss(self, app, authenticated_client):
        with app.app_context():
            tid = make('round_robin', n=3)
        r = authenticated_client.post(f'/admin/tournaments/{tid}/finish', follow_redirects=True)
        assert 'Only Swiss' in r.get_data(as_text=True)
        with app.app_context():
            assert db.session.get(Tournament, tid).status != 'completed'

    def test_round_robin_completes_with_its_last_match(self, app, authenticated_client):
        with app.app_context():
            tid = make('round_robin', n=3)
        for _ in range(10):
            with app.app_context():
                m = current(tid)
                if m is None:
                    break
                mid, winner = m.id, m.team1_id
            r = authenticated_client.post(f'/api/match/{mid}/complete', json={'winner_id': winner})
            assert r.status_code == 200
        with app.app_context():
            assert db.session.get(Tournament, tid).status == 'completed'
        o = authenticated_client.get(f'/display/outcome/{tid}').get_json()
        assert o['finished'] is True and o['champion'] is not None


# ---------------------------------------------------------------- 4. overtime end to end

class TestOvertime:
    def _setup(self, app, scores):
        with app.app_context():
            tid = make()
            m = current(tid)
            m.team1_score, m.team2_score = scores
            state = DisplayState.for_tournament(tid)
            state.timer_started_at = utc_now() - timedelta(seconds=100)
            state.timer_duration = 90
            state.match_id = m.id
            db.session.commit()
            return tid, m.id, m.team1_id, m.team2_id

    def test_level_then_golden_point_prompts_twice(self, app):
        tid, mid, t1, t2 = self._setup(app, (2, 2))
        tv_client = app.test_client()
        tv_client.get(f'/display/live/{tid}')  # a real monitor (TV session)
        tv = sock(app, tv_client)
        pad = sock(app, tid=tid)
        tv.emit('winner_pending', {'match_id': mid, 'is_overtime': True})
        level = received(pad, 'winner_pending')
        assert len(level) == 1 and level[0]['winner_id'] is None and level[0]['is_overtime'] is True
        with app.app_context():
            db.session.get(Match, mid).team1_score = 3
            db.session.commit()
        tv.emit('winner_pending', {'match_id': mid, 'is_overtime': True})
        decided = received(pad, 'winner_pending')
        assert len(decided) == 1 and decided[0]['winner_id'] == t1 and decided[0]['is_overtime'] is True

    def test_a_spectator_page_cannot_prompt(self, app):
        tid, mid, *_ = self._setup(app, (3, 1))
        viewer_client = app.test_client()
        viewer_client.get(f'/display/live/{tid}?view=1')
        viewer = sock(app, viewer_client)
        pad = sock(app, tid=tid)
        viewer.emit('winner_pending', {'match_id': mid})
        assert not received(pad, 'winner_pending')

    @needs_node
    def test_tv_prompts_at_level_time_up_and_after_the_golden_point(self, tmp_path):
        responses = {'/api/display/state': live_state(current_match=live_match(s1=2, s2=2))}
        out = run_live(tmp_path, [
            ['call', 'checkTimeEnd', []],
            ['event', 'score_update', {'tournament_id': 1, 'match_id': 7, 'team1_score': 3, 'team2_score': 2}],
            ['timers'],
        ], responses)
        sent = emitted(out, 'winner_pending')
        assert len(sent) == 2
        assert sent[0]['is_overtime'] is True and (sent[0]['team1_score'], sent[0]['team2_score']) == (2, 2)
        assert sent[1]['is_overtime'] is True and (sent[1]['team1_score'], sent[1]['team2_score']) == (3, 2)
        assert out['elements']['match-timer']['text'] == 'OVERTIME'

    @needs_node
    def test_point_taken_back_in_overtime_keeps_overtime(self, tmp_path):
        """A golden point that is undone (level again) must not end overtime:
        the next point prompts again."""
        responses = {'/api/display/state': live_state(current_match=live_match(s1=2, s2=2))}
        out = run_live(tmp_path, [
            ['call', 'checkTimeEnd', []],
            ['event', 'score_update', {'tournament_id': 1, 'match_id': 7, 'team1_score': 3, 'team2_score': 2}],
            ['event', 'score_update', {'tournament_id': 1, 'match_id': 7, 'team1_score': 2, 'team2_score': 2}],
            ['timers'],
            ['event', 'score_update', {'tournament_id': 1, 'match_id': 7, 'team1_score': 2, 'team2_score': 3}],
            ['timers'],
        ], responses)
        sent = emitted(out, 'winner_pending')
        assert [(s['team1_score'], s['team2_score']) for s in sent] == [(2, 2), (2, 3)]

    @needs_node
    def test_ipad_takes_the_decided_prompt_after_the_level_one(self, tmp_path):
        level = {'match_id': 10, 'tournament_id': 1, 'team1_score': 2, 'team2_score': 2,
                 'winner_id': None, 'winner_name': None, 'is_overtime': True}
        decided = dict(level, team2_score=3, winner_id=102, winner_name='Zeta')
        out = run_ipad(tmp_path, [['event', 'winner_pending', level]])
        assert el(out, 'confirm-level-text')['text'] == \
            'Scores are level – overtime: next point wins, or pick the winner'
        assert 'd-none' in el(out, 'confirm-winner-btn')['classes']
        # Still open, or closed with Cancel: the golden point prompt is shown
        for steps in ([], [['call', 'cancelConfirmation', []]]):
            out = run_ipad(tmp_path, [['event', 'winner_pending', level]] + steps +
                           [['event', 'winner_pending', decided]])
            assert el(out, 'confirm-title')['text'] == 'Confirm Winner?'
            assert el(out, 'confirm-winner-name')['text'] == 'Zeta'
            assert 'd-none' not in el(out, 'confirm-winner-btn')['classes']
            assert el(out, 'overtime-badge')['display'] == 'inline-block'
            assert 'active' in el(out, 'confirm-overlay')['classes']


# ---------------------------------------------------------------- 5. other matches' events on the TV

class TestOtherMatchEvents:
    @needs_node
    def test_result_of_another_match_does_not_flash_a_winner(self, tmp_path):
        state = live_state(current_match=live_match(mid=7, s1=1, s2=1))
        out = run_live(tmp_path, [
            ['event', 'match_complete', {'tournament_id': 1, 'match_id': 3, 'winner': team(5),
                                         'next_match': None}],
        ], {'/api/display/state': state})
        assert out['activeViews'] == ['view-scoreboard']
        assert not any(f['url'].startswith('/display/outcome') for f in out['fetches'])

    @needs_node
    def test_the_shown_match_result_still_shows_the_winner(self, tmp_path):
        state = live_state(current_match=live_match(mid=7, s1=3, s2=1))
        out = run_live(tmp_path, [
            ['event', 'match_complete', {'tournament_id': 1, 'match_id': 7, 'winner': team(1),
                                         'next_match': {'match_id': 8, 'team1': team(3), 'team2': team(4)}}],
        ], {'/api/display/state': state})
        assert out['activeViews'] == ['view-match-winner']

    @needs_node
    def test_waiting_screen_takes_the_result_of_the_announced_match(self, tmp_path):
        """The waiting screen announces the current match: its result (won
        without a clock) is still shown."""
        state = live_state('waiting', current_match=live_match(mid=7),
                           next_match={'match_id': 7, 'team1': team(1), 'team2': team(2)})
        out = run_live(tmp_path, [
            ['event', 'match_complete', {'tournament_id': 1, 'match_id': 7, 'winner': team(2),
                                         'next_match': None}],
        ], {'/api/display/state': state, '/display/outcome/': {'finished': False}})
        assert out['activeViews'] == ['view-match-winner']

    @needs_node
    def test_results_in_quick_succession_are_all_shown(self, tmp_path):
        """The next match's result can come while the previous winner is
        still announced (quick forfeits, results from the match list): it
        is about the match announced as next, so it is shown, and after the
        last one the champion."""
        state = live_state(current_match=live_match(mid=7, s1=3, s2=1))
        champion = {'id': 3, 'name': 'Bot3', 'players': ''}
        out = run_live(tmp_path, [
            ['event', 'match_complete', {'tournament_id': 1, 'match_id': 7, 'winner': team(1),
                                         'next_match': {'match_id': 8, 'team1': team(3), 'team2': team(4)}}],
            ['event', 'match_complete', {'tournament_id': 1, 'match_id': 8, 'winner': team(3),
                                         'next_match': None}],
        ], {'/api/display/state': state,
            '/display/outcome/': {'finished': True, 'champion': champion, 'standings': []}})
        assert out['activeViews'] == ['view-winner']
        assert out['elements']['winner-name']['text'] == 'Bot3'

    @needs_node
    def test_score_correction_of_an_old_match_resyncs_quietly(self, tmp_path):
        state = live_state(current_match=live_match(mid=7, s1=1, s2=0))
        out = run_live(tmp_path, [
            ['event', 'score_update', {'tournament_id': 1, 'match_id': 3, 'team1_score': 9, 'team2_score': 9,
                                       'source': 'admin'}],
        ], {'/api/display/state': state})
        assert out['activeViews'] == ['view-scoreboard']
        texts = {k: v['text'] for k, v in out['elements'].items()}
        assert (str(texts['team1-score']), str(texts['team2-score'])) == ('1', '0')

    def test_completing_another_match_keeps_the_live_clock(self, app, authenticated_client):
        with app.app_context():
            tid = make(n=4)
            live = current(tid)
            other = Match.query.filter(Match.tournament_id == tid, Match.id != live.id,
                                       Match.is_completed == False,  # noqa: E712
                                       Match.team1_id.isnot(None), Match.team2_id.isnot(None)).first()
            state = DisplayState.for_tournament(tid)
            state.mode = 'scoreboard'
            state.start_timer(150)
            db.session.commit()
            live_id, other_id, winner = live.id, other.id, other.team1_id
        r = authenticated_client.post(f'/api/match/{other_id}/complete', json={'winner_id': winner})
        assert r.status_code == 200
        with app.app_context():
            state = DisplayState.for_tournament(tid)
            assert state.mode == 'scoreboard' and state.timer_started_at is not None
            assert current(tid).id == live_id
        # The live match's own result still stops the clock and goes to waiting
        with app.app_context():
            winner = db.session.get(Match, live_id).team1_id
        authenticated_client.post(f'/api/match/{live_id}/complete', json={'winner_id': winner})
        with app.app_context():
            state = DisplayState.for_tournament(tid)
            assert state.mode == 'waiting' and state.timer_started_at is None


# ---------------------------------------------------------------- 6. start countdown

class TestStartCountdown:
    def test_start_sets_the_mode_with_the_clock(self, app, authenticated_client):
        with app.app_context():
            tid = make()
            DisplayState.for_tournament(tid).mode = 'waiting'
            db.session.commit()
        screen = sock(app, tid=tid)
        pad = sock(app, authenticated_client)
        ack = pad.emit('start_countdown', {'tournament_id': tid, 'timer_duration': 90}, callback=True)
        assert ack['ok'] is True
        with app.app_context():
            state = DisplayState.for_tournament(tid)
            assert state.mode == 'countdown' and state.timer_duration == 90
        names = [e['name'] for e in screen.get_received()]
        assert names.index('start_countdown') < names.index('display_update')

    def test_refused_start_changes_nothing(self, app, authenticated_client):
        with app.app_context():
            tid = make()
            Match.query.filter_by(tournament_id=tid).update({'is_current': False})
            DisplayState.for_tournament(tid).mode = 'waiting'
            db.session.commit()
        pad = sock(app, authenticated_client)
        ack = pad.emit('start_countdown', {'tournament_id': tid}, callback=True)
        assert ack['ok'] is False and ack['code'] == 'invalid'
        with app.app_context():
            state = DisplayState.for_tournament(tid)
            assert state.mode == 'waiting' and state.timer_started_at is None

    def test_external_api_start_also_sets_the_mode(self, app, client):
        with app.app_context():
            tid = make()
            token, raw = APIToken.create_token('robot', 1, permissions=['timer:write'])
            db.session.add(token)
            db.session.commit()
        r = client.post('/ext/v1/countdown/start', json={'tournament_id': tid},
                        headers={'Authorization': f'Bearer {raw}'})
        assert r.status_code == 200
        with app.app_context():
            assert DisplayState.for_tournament(tid).mode == 'countdown'

    @needs_node
    def test_ipad_start_is_one_request_and_reports_a_refusal(self, tmp_path):
        out = run_ipad(tmp_path, [['call', 'startCountdown', []],
                                  ['ack', 'start_countdown', {'ok': False, 'code': 'invalid',
                                                              'error': 'There is no match to start'}]])
        assert not [f for f in out['fetches'] if f['url'].startswith('/api/display/mode')]
        assert len(emitted(out, 'start_countdown')) == 1
        assert 'Start NOT sent' in el(out, 'ipad-toast-text')['text']
        assert 'TVs were not changed' in el(out, 'ipad-toast-text')['text']

    @needs_node
    def test_ipad_does_not_send_a_start_while_offline(self, tmp_path):
        out = _run(tmp_path, 'ipad_harness.js', IPAD_JS, {
            'pageConfig': ipad_cfg(), 'now': NOW, 'connected': False,
            'responses': {'/api/display/state': {'mode': 'scoreboard', 'tournament_id': 1},
                          '/api/tv/sessions': [], '/display/outcome/': {'__status': 404}},
            'steps': [['call', 'startCountdown', []]]})
        assert not emitted(out, 'start_countdown')
        assert 'Start was NOT sent' in el(out, 'ipad-toast-text')['text']


# ---------------------------------------------------------------- 7. spectators are not TVs

class TestSpectatorsAreNotTVs:
    def test_viewer_link_creates_no_tv_session(self, app):
        with app.app_context():
            tid = make()
        viewer = app.test_client()
        config = page_config(viewer, f'/display/live/{tid}?view=1')
        assert config['tvCode'] == '' and config['viewer'] is True
        html = viewer.get(f'/display/live/{tid}?view=1').get_data(as_text=True)
        assert 'tv-pairing-badge' not in html
        with app.app_context():
            assert TVSession.query.count() == 0
        # A real TV (no flag, e.g. the admin's TV Display button) still gets one
        tv = app.test_client()
        assert page_config(tv, f'/display/live/{tid}')['tvCode']
        with app.app_context():
            assert TVSession.query.count() == 1

    def test_a_viewer_is_not_counted_and_not_offered_to_the_ipad(self, app, authenticated_client):
        presence.reset()
        with app.app_context():
            tid = make()
        viewer_client = app.test_client()
        viewer_client.get(f'/display/live/{tid}?view=1')
        viewer = sock(app, viewer_client)
        viewer.emit('join_tournament', {'tournament_id': tid})
        assert not presence.live_tvs()
        assert authenticated_client.get(f'/api/tv/sessions?tournament_id={tid}').get_json() == []
        viewer.disconnect()

    def test_public_links_go_to_the_watch_page(self, app, client):
        with app.app_context():
            make(name='Arena Cup')
        for url in ('/', '/register'):
            html = client.get(url, follow_redirects=True).get_data(as_text=True)
            assert 'href="/display/watch"' in html, url
            assert 'href="/display"' not in html, url
        watch = client.get('/display/watch').get_data(as_text=True)
        assert 'Arena Cup' in watch and '?view=1' in watch
        assert 'href="/display/"' in watch  # how to set up a real TV
        with app.app_context():
            assert TVSession.query.count() == 0  # the watch page makes no TV

    def test_ipad_preview_link_is_watch_only(self, app, authenticated_client):
        with app.app_context():
            tid = make()
        html = authenticated_client.get(f'/input/tournament/{tid}/ipad').get_data(as_text=True)
        assert f'/display/live/{tid}?view=1' in html


# ---------------------------------------------------------------- 8. QR pairing from a phone

class TestQrPairing:
    def test_qr_lands_on_the_tournament_picker(self, app, authenticated_client):
        with app.app_context():
            tid = make(name='Pair Cup')
            db.session.add(TVSession(code='QRPAIR', last_seen=utc_now()))
            db.session.commit()
        r = authenticated_client.get('/pair/qrpair')
        assert r.status_code == 302 and r.headers['Location'].endswith('/input/?pair=QRPAIR')
        with authenticated_client.session_transaction() as sess:
            assert sess['tv_code'] == 'QRPAIR' and 'QRPAIR' in sess['tv_codes']
        html = authenticated_client.get('/input/?pair=QRPAIR').get_data(as_text=True)
        assert 'id="pair-banner"' in html and 'It shows no tournament yet' in html
        assert f"assignTVTo('QRPAIR', {tid}, true)" in html

    def test_assigned_tv_can_be_kept(self, app, authenticated_client):
        with app.app_context():
            tid = make(name='Keep Cup')
            db.session.add(TVSession(code='QRKEEP', tournament_id=tid, last_seen=utc_now()))
            db.session.commit()
        r = authenticated_client.get('/pair/QRKEEP')
        assert r.headers['Location'].endswith('/input/?pair=QRKEEP')
        html = authenticated_client.get('/input/?pair=QRKEEP').get_data(as_text=True)
        assert 'It shows Keep Cup' in html
        assert f'/input/tournament/{tid}/ipad' in html and 'Keep Keep Cup' in html

    def test_logged_out_phone_logs_in_first(self, app, client):
        with app.app_context():
            db.session.add(TVSession(code='QRLOGN', last_seen=utc_now()))
            db.session.commit()
        r = client.get('/pair/QRLOGN')
        assert r.status_code == 302 and '/login' in r.headers['Location'] and 'pair' in r.headers['Location']

    def test_pairing_page_heartbeats(self, app):
        html = app.test_client().get('/display/').get_data(as_text=True)
        assert "'/api/tv/' + tvCode + '/heartbeat'" in html
        assert 'setInterval(sendHeartbeat' in html


# ---------------------------------------------------------------- 9. no lone '&'

LONE_AMP = re.compile(r'>\s*&(?:amp;)?\s*<')


class TestNoLoneAmpersand:
    def test_pages_with_teams_without_player_names(self, app, authenticated_client):
        with app.app_context():
            tid = make(players=('', ''))
            mid = current(tid).id
            code = db.session.get(Tournament, tid).registration_code
        urls = [f'/display/scoreboard/{tid}', f'/display/bracket/{tid}', f'/display/tournament/{tid}',
                f'/display/live/{tid}', f'/input/tournament/{tid}/ipad', f'/input/match/{mid}',
                f'/input/tournament/{tid}', f'/input/tournament/{tid}/remote',
                f'/admin/tournaments/{tid}', f'/admin/tournament/{tid}/registrations', '/admin/teams']
        if code:
            urls.append(f'/register/tournament/{code}')
        for url in urls:
            r = authenticated_client.get(url, follow_redirects=True)
            assert r.status_code == 200, url
            html = r.get_data(as_text=True)
            assert not LONE_AMP.search(html), (url, LONE_AMP.search(html).group(0))

    def test_outcome_players_text(self, app, client):
        with app.app_context():
            tid = make('round_robin', n=3, players=('', ''))
        o = client.get(f'/display/outcome/{tid}').get_json()
        assert all(row['team']['players'] == '' for row in o['standings'])


# ---------------------------------------------------------------- 10. external API scoring

class TestExternalApiScoring:
    def _token(self, app):
        with app.app_context():
            token, raw = APIToken.create_token('robot', 1, permissions=['score:write', 'match:write'])
            db.session.add(token)
            db.session.commit()
        return {'Authorization': f'Bearer {raw}'}

    def test_add_point_is_a_delta_on_the_stored_score(self, app, client):
        with app.app_context():
            tid = make()
            m = current(tid)
            mid = m.id
        h = self._token(app)
        # Another device scored meanwhile (the robot's copy would be stale)
        with app.app_context():
            Match.query.filter_by(id=mid).update({'team1_score': 4})
            db.session.commit()
        watcher = sock(app)
        r = client.post(f'/ext/v1/match/{mid}/add-point', json={'team': 1}, headers=h)
        assert r.status_code == 200 and r.get_json()['team1_score'] == 5
        got = received(watcher, 'score_update')
        assert got and got[0]['team1_score'] == 5 and got[0]['source'] == 'external_api'
        r = client.post(f'/ext/v1/match/{mid}/score', json={'team2_delta': 2}, headers=h)
        assert r.status_code == 200 and r.get_json()['match']['team2_score'] == 2

    def test_not_current_and_finished_matches_are_refused(self, app, client):
        with app.app_context():
            tid = make()
            live = current(tid)
            other = Match.query.filter(Match.tournament_id == tid, Match.id != live.id,
                                       Match.team1_id.isnot(None), Match.team2_id.isnot(None)).first()
            live_id, other_id, winner = live.id, other.id, live.team1_id
        h = self._token(app)
        r = client.post(f'/ext/v1/match/{other_id}/add-point', json={'team': 1}, headers=h)
        assert r.status_code == 409 and r.get_json()['code'] == 'not_current'
        r = client.post(f'/ext/v1/match/{other_id}/score', json={'team1_score': 3}, headers=h)
        assert r.status_code == 409
        with app.app_context():
            assert db.session.get(Match, other_id).team1_score in (0, None)
        client.post(f'/ext/v1/match/{live_id}/complete', json={'winner_id': winner}, headers=h)
        r = client.post(f'/ext/v1/match/{live_id}/add-point', json={'team': 2}, headers=h)
        assert r.status_code == 400 and r.get_json()['code'] == 'completed'

    def test_bad_team_values(self, app, client):
        with app.app_context():
            mid = current(make()).id
        h = self._token(app)
        for bad in (True, 0, 3, '1', None):
            assert client.post(f'/ext/v1/match/{mid}/add-point', json={'team': bad}, headers=h).status_code == 400


# ---------------------------------------------------------------- 11/12. docs

class TestDocs:
    def test_env_example_matches_the_startup_rules(self):
        env = (ROOT / '.env.example').read_text()
        assert 'random password' in env.lower() and 'set-admin-password' in env
        assert 'ALLOW_EPHEMERAL_SQLITE' in env and 'heroku-postgresql' in env
        assert 'REFUSES to start on SQLite' in env
        assert 'only used when no admin exists yet' not in env
        assert 'auto-generated if not set' not in env

    def test_readme_covers_the_merged_behaviour(self):
        readme = (ROOT / 'README.md').read_text()
        for text in ('Finish tournament', '/display/watch', 'Withdraw', 'Edit', 'Undo last result',
                     'This tournament was deleted', 'Scores are level – overtime', 'set-admin-password',
                     'ALLOW_EPHEMERAL_SQLITE', 'not_current'):
            assert text in readme, text
        assert 'the iPad has no Winner button' not in readme
