"""
H3 – iPad controller fixes from the second QA run (contracts C9–C11, C13,
C14 on the iPad side; long names; Start with points; slow Confirm Winner;
phones on the TV URL).

The page script runs in Node through tests/js/ipad_harness.js (see
test_qa_g3_ipad.py for the helpers); the input blueprint and templates are
checked through the Flask test client.
"""
import json
import pathlib
import re

import pytest

from app import db, presence
from app.models import TVSession
from tests.test_qa_g3_ipad import (NOW, cfg, el, emitted, make, needs_node, page, posts, run, state, tv)

ROOT = pathlib.Path(__file__).resolve().parent.parent
IPAD_CSS = ROOT / 'app' / 'static' / 'css' / 'ipad.css'
ACK = {'ok': True, 'match_id': 10}


def ack(t1, t2, **extra):
    return dict(ACK, team1_score=t1, team2_score=t2, **extra)


def tap_ids(out):
    return [p['tap_id'] for p in emitted(out, 'update_score') if 'tap_id' in p]


# ---------------------------------------------------------------- C9/C10 taps

@needs_node
class TestIdempotentTaps:
    def test_each_tap_names_its_team_and_has_its_own_id(self, tmp_path):
        out = run(tmp_path, cfg(), [
            ['call', 'updateScore', [1, 1]],
            ['call', 'updateScore', [2, 1]],
            ['call', 'updateScore', [2, -1]],
        ])
        sent = emitted(out, 'update_score')
        assert [(p['match_id'], p['team_id'], p['delta']) for p in sent] == [(10, 101, 1), (10, 102, 1), (10, 102, -1)]
        # No side fields: a Switch Sides elsewhere can't redirect the point
        assert not any('team1_delta' in p or 'team2_delta' in p for p in sent)
        ids = tap_ids(out)
        assert len(set(ids)) == 3
        assert all(isinstance(i, str) and 0 < len(i) <= 64 for i in ids)

    def test_unanswered_tap_stays_on_screen_and_is_resent_with_the_same_id(self, tmp_path):
        """R3.0: a stalled server. The tap is not rolled back, the operator is
        told NOT to tap again, and the same tap_id goes out again; the
        server's duplicate answer settles it once."""
        out = run(tmp_path, cfg(team1Score=12), [
            ['call', 'updateScore', [2, 1]],
            ['call', 'updateScore', [2, 1]],
            ['ackTimeout', 'update_score'],
            ['ackTimeout', 'update_score'],
            ['eval', "document.getElementById('team2-score').textContent"],
            ['eval', "document.getElementById('team2-score').classList.contains('score-pending')"],
            ['eval', "document.getElementById('tap-status').textContent"],
            ['eval', "document.getElementById('ipad-toast-text').textContent"],
            # The stalled originals arrive and are applied ...
            ['ack', 'update_score', ack(12, 1)],
            ['ack', 'update_score', ack(12, 2)],
        ], responses={'/api/display/state': state(current={'id': 10, 'team1_score': 12, 'team2_score': 2})})
        ids = tap_ids(out)
        # Two taps, each sent twice with its own id
        assert len(ids) == 4 and ids[0] == ids[2] and ids[1] == ids[3] and ids[0] != ids[1]
        assert out['evals'][0] == 2  # kept, not rolled back to 0
        assert out['evals'][1] is True
        assert 'Sending 2 taps' in out['evals'][2] and 'Do NOT tap again' in out['evals'][2]
        assert 'do NOT tap again' in out['evals'][3]
        assert 'not confirmed' not in out['evals'][3]
        # The resends were answered by the first answers (same tap_id): +2, not +4
        assert el(out, 'team2-score')['text'] == '2'
        assert 'score-pending' not in el(out, 'team2-score')['classes']
        assert 'd-none' in el(out, 'tap-status')['classes']
        assert 'taps are saved' in el(out, 'ipad-toast-text')['text']

    def test_duplicate_answer_counts_as_saved(self, tmp_path):
        out = run(tmp_path, cfg(team1Score=3), [
            ['call', 'updateScore', [1, 1]],
            ['ackTimeout', 'update_score'],
            ['ack', 'update_score', ack(4, 0, duplicate=True)],
        ])
        assert el(out, 'team1-score')['text'] == '4'
        assert 'NOT saved' not in el(out, 'ipad-toast-text')['text']
        ids = tap_ids(out)
        assert len(ids) == 2 and ids[0] == ids[1]
        assert out['pendingAcks'] == []

    def test_offline_tap_is_resent_after_reconnect_with_the_same_id(self, tmp_path):
        out = run(tmp_path, cfg(team1Score=1), [
            ['call', 'updateScore', [1, 1]],
            ['disconnect'],
            ['ackTimeout', 'update_score'],
            ['eval', "document.getElementById('team1-score').textContent"],
            ['eval', 'JSON.stringify(pendingTaps.size)'],
            ['connect'],
            ['ack', 'update_score', ack(2, 0)],
        ], responses={'/api/display/state': state(current={'id': 10, 'team1_score': 2, 'team2_score': 0})})
        ids = tap_ids(out)
        # Not resent while offline; once after the reconnect, same id
        assert len(ids) == 2 and ids[0] == ids[1]
        assert out['evals'] == [2, '1']
        assert el(out, 'team1-score')['text'] == '2'

    def test_only_an_explicit_refusal_rolls_a_tap_back(self, tmp_path):
        out = run(tmp_path, cfg(team1Score=3), [
            ['call', 'updateScore', [1, 1]],
            ['ack', 'update_score', {'ok': False, 'code': 'invalid', 'error': 'That team is not in this match.'}],
        ], responses={'/api/display/state': state(current={'id': 10, 'team1_score': 3, 'team2_score': 0})})
        assert el(out, 'team1-score')['text'] == '3'
        assert el(out, 'ipad-toast-text')['text'] == 'Score NOT saved: That team is not in this match.'

    def test_winner_and_switch_wait_for_unanswered_taps(self, tmp_path):
        out = run(tmp_path, cfg(team1Score=3), [
            ['call', 'updateScore', [1, 1]],
            ['ackTimeout', 'update_score'],
            ['call', 'declareWinner', [1]],
        ])
        assert 'active' not in el(out, 'confirm-overlay')['classes']
        assert 'no answer from the server yet' in el(out, 'ipad-toast-text')['text']
        out = run(tmp_path, cfg(team1Score=3), [
            ['call', 'updateScore', [1, 1]],
            ['call', 'switchSides', []],
        ])
        assert not posts(out, '/api/match/10/swap-teams') and not out['confirms']


@needs_node
class TestSwitchSidesElsewhere:
    def test_taps_after_a_swap_wait_for_the_reload_and_old_acks_are_not_shown(self, tmp_path):
        """R3.1: B switched sides while A was tapping. A's tap in flight still
        names its team; A's next taps are refused until the reload; the
        in-flight answer (in the server's new order) is not shown under A's
        old names."""
        out = run(tmp_path, cfg(team1Name='Bravo 4', team2Name='Bravo 3', team1Score=8, team2Score=0), [
            ['call', 'updateScore', [1, 1]],
            ['event', 'score_update', {'match_id': 10, 'tournament_id': 1, 'team1_score': 0, 'team2_score': 8,
                                       'swap': True}],
            ['call', 'updateScore', [1, 1]],
            ['eval', "document.getElementById('ipad-toast-text').textContent"],
            ['ack', 'update_score', ack(0, 9)],
            ['timers'],
            ['timers'],
        ])
        assert len(emitted(out, 'update_score')) == 1
        assert emitted(out, 'update_score')[0]['team_id'] == 101
        assert 'switched on another device' in out['evals'][0]
        # The answer (server's new order: Bravo 3 first) is not put under
        # Bravo 4's name: it keeps its last known score until the reload
        assert el(out, 'team1-score')['text'] == '8'
        assert out['reloaded']


# ---------------------------------------------------------------- C11 deploy reload

@needs_node
class TestServerVersion:
    def test_first_version_is_remembered_and_a_new_one_reloads(self, tmp_path):
        out = run(tmp_path, cfg(), [
            ['event', 'server_info', {'version': 'abc'}],
            ['disconnect'], ['connect'],
            ['event', 'server_info', {'version': 'abc'}],
            ['eval', 'location.reloaded === true'],
            ['disconnect'], ['connect'],
            ['event', 'server_info', {'version': 'def'}],
        ])
        assert out['evals'] == [False]
        assert out['reloaded']

    def test_pending_tap_or_open_dialog_shows_a_banner_instead(self, tmp_path):
        out = run(tmp_path, cfg(team1Score=2), [
            ['event', 'server_info', {'version': 'abc'}],
            ['call', 'updateScore', [1, 1]],
            ['event', 'server_info', {'version': 'def'}],
        ])
        assert not out['reloaded']
        assert 'd-none' not in el(out, 'update-banner')['classes']
        out = run(tmp_path, cfg(team1Score=2), [
            ['event', 'server_info', {'version': 'abc'}],
            ['call', 'declareWinner', [1]],
            ['event', 'server_info', {'version': 'def'}],
        ])
        assert not out['reloaded']
        assert 'd-none' not in el(out, 'update-banner')['classes']

    def test_template_has_the_banner(self, app, authenticated_client):
        with app.app_context():
            tid = make()
        html = page(authenticated_client, f'/input/tournament/{tid}/ipad')
        assert 'id="update-banner"' in html and 'onclick="reloadPage()"' in html
        assert 'id="tap-status"' in html


# ---------------------------------------------------------------- C13 prompt after reload

@needs_node
def test_reemitted_time_up_prompt_opens_after_a_reload(tmp_path):
    expired = state(started_ms=NOW - 70_000, duration=60)
    out = run(tmp_path, cfg(team1Score=3, team2Score=1), [
        ['event', 'winner_pending', {'match_id': 10, 'tournament_id': 1, 'team1_score': 3, 'team2_score': 1,
                                     'winner_id': 101, 'winner_name': 'Delta Force', 'is_overtime': False}],
    ], responses={'/api/display/state': expired})
    assert 'active' in el(out, 'confirm-overlay')['classes']
    assert el(out, 'confirm-winner-name')['text'] == 'Delta Force'


# ---------------------------------------------------------------- C14 undo

LAST = {'match': {'id': 7, 'winner': {'name': 'Q1'}, 'loser': {'name': 'Q2'}, 'winner_score': 2, 'loser_score': 1,
                  'winner_id': 1, 'completed_at': '2026-12-01T10:00:00+00:00', 'round_label': 'Round 1'},
        'can_undo': True}
NEXT_STARTED = {'__status': 409, 'code': 'next_match_started',
                'error': 'Q5 vs Q1 is already being played (clock running or points scored). Undo anyway? '
                         'That match goes back to waiting.'}
UNDONE = {'success': True, 'match': {'id': 7, 'team1': {'name': 'Q2'}, 'team2': {'name': 'Q1'},
                                     'team1_score': 1, 'team2_score': 2}}


@needs_node
class TestUndo:
    def test_next_match_started_asks_then_forces(self, tmp_path):
        out = run(tmp_path, cfg(), [
            ['call', 'openUndoLast', []],
            ['call', 'confirmUndoLast', []],
            ['eval', "localStorage.getItem('ipadNotice_1')"],
        ], responses={'/api/tournament/1/last-result': LAST,
                      '/api/tournament/1/undo-last': [{'__seq': NEXT_STARTED}, {'__seq': UNDONE}]})
        bodies = [p['body'] for p in posts(out, '/api/tournament/1/undo-last')]
        assert len(bodies) == 2
        assert 'force' not in bodies[0] and bodies[1]['force'] is True
        assert bodies[1]['match_id'] == 7 and bodies[1]['winner_id'] == 1
        assert out['confirms'] == [NEXT_STARTED['error']]
        assert out['reloaded']
        notice = json.loads(out['evals'][0])
        assert notice['text'].startswith('Result undone – Q2 vs Q1 is live again with scores 1–2')

    def test_declined_force_changes_nothing(self, tmp_path):
        out = run(tmp_path, cfg(), [
            ['call', 'openUndoLast', []],
            ['call', 'confirmUndoLast', []],
        ], responses={'/api/tournament/1/last-result': LAST, '/api/tournament/1/undo-last': NEXT_STARTED},
            confirmAnswer=False)
        assert len(posts(out, '/api/tournament/1/undo-last')) == 1
        assert not out['reloaded']
        assert el(out, 'undo-title')['text'] == 'Not undone'
        assert 'Nothing was changed' in el(out, 'undo-message')['text']

    def test_confirmation_is_shown_after_the_reload(self, tmp_path):
        notice = json.dumps({'text': 'Result undone – Q2 vs Q1 is live again with scores 1–2.', 'at': NOW - 2000})
        out = run(tmp_path, cfg(team1Score=1, team2Score=2), [['eval', "localStorage.getItem('ipadNotice_1')"]],
                  localStorage={'ipadNotice_1': notice})
        assert el(out, 'ipad-toast-text')['text'].startswith('Result undone – Q2 vs Q1 is live again')
        assert 'toast-success' in el(out, 'ipad-toast')['classes']
        assert out['evals'] == [None]  # shown once
        # The cleared clock reads as stopped, not "not started"
        assert el(out, 'ipad-clock-label')['text'] == 'Clock stopped'
        # An old notice (another day) is not shown
        old = json.dumps({'text': 'Result undone – old', 'at': NOW - 3_600_000})
        out = run(tmp_path, cfg(), [], localStorage={'ipadNotice_1': old})
        assert 'Result undone' not in el(out, 'ipad-toast-text')['text']

    def test_forfeit_is_named_as_such(self, tmp_path):
        last = {'match': dict(LAST['match'], forfeit=True), 'can_undo': False,
                'reason': 'This was a forfeit (Q2 withdrew). Reinstate Q2 first.'}
        out = run(tmp_path, cfg(), [['call', 'openUndoLast', []]],
                  responses={'/api/tournament/1/last-result': last})
        assert el(out, 'undo-result')['text'] == 'Q1 won by forfeit (Q2 withdrew)'


# ---------------------------------------------------------------- clock labels (r0.4, r1.2)

@needs_node
class TestClockLabels:
    def test_time_up_names_the_button_to_tap(self, tmp_path):
        expired = state(started_ms=NOW - 70_000, duration=60)
        out = run(tmp_path, cfg(team1Score=1, team2Score=3), [], responses={'/api/display/state': expired})
        assert el(out, 'ipad-clock')['text'] == 'TIME'
        assert el(out, 'ipad-clock-label')['text'] == 'Time is up – tap "Zeta Wins" to confirm'

    def test_idle_clock_without_points_is_not_started(self, tmp_path):
        out = run(tmp_path, cfg(), [])
        assert el(out, 'ipad-clock-label')['text'] == 'Clock not started'


# ---------------------------------------------------------------- r1.1 Start with points

@needs_node
class TestStartWithPoints:
    def test_points_before_the_start_ask_first(self, tmp_path):
        out = run(tmp_path, cfg(team1Score=1), [['call', 'startCountdown', []]])
        assert not emitted(out, 'start_countdown')
        assert 'active' in el(out, 'start-score-overlay')['classes']
        assert el(out, 'start-score-title')['text'] == 'The score is 1–0 before the start'
        assert el(out, 'start-keep-label')['text'] == 'Keep 1–0 and start'

    def test_keep_starts_with_the_points(self, tmp_path):
        out = run(tmp_path, cfg(team1Score=1), [['call', 'startCountdown', []],
                                                ['call', 'startKeepingScore', []]])
        assert emitted(out, 'start_countdown') == [{'tournament_id': 1, 'timer_duration': 60}]
        assert not emitted(out, 'update_score')
        assert 'active' not in el(out, 'start-score-overlay')['classes']

    def test_reset_sets_zero_then_starts(self, tmp_path):
        out = run(tmp_path, cfg(team1Score=1), [
            ['call', 'startCountdown', []],
            ['call', 'startFromZero', []],
            ['ack', 'update_score', ack(0, 0)],
        ])
        assert emitted(out, 'update_score') == [{'match_id': 10, 'team1_score': 0, 'team2_score': 0}]
        assert emitted(out, 'start_countdown') == [{'tournament_id': 1, 'timer_duration': 60}]
        assert el(out, 'team1-score')['text'] == '0'

    def test_refused_reset_does_not_start(self, tmp_path):
        out = run(tmp_path, cfg(team1Score=1), [
            ['call', 'startCountdown', []],
            ['call', 'startFromZero', []],
            ['ack', 'update_score', {'ok': False, 'code': 'invalid', 'error': 'database is locked'}],
        ])
        assert not emitted(out, 'start_countdown')
        assert 'Score NOT reset: database is locked' in el(out, 'start-score-error')['text']
        assert 'active' in el(out, 'start-score-overlay')['classes']

    def test_running_clock_does_not_ask_about_points(self, tmp_path):
        out = run(tmp_path, cfg(team1Score=1), [['call', 'startCountdown', []]],
                  responses={'/api/display/state': state(started_ms=NOW - 10_000, duration=60)})
        assert 'active' not in el(out, 'start-score-overlay')['classes']
        assert emitted(out, 'start_countdown')


# ---------------------------------------------------------------- r3.0 slow Confirm Winner

@needs_node
class TestSlowConfirm:
    def test_saving_state_and_no_cancel_while_the_result_is_on_its_way(self, tmp_path):
        out = run(tmp_path, cfg(team1Score=3, team2Score=1), [
            ['call', 'declareWinner', [1]],
            ['call', 'confirmWinner', []],
            ['eval', "document.getElementById('confirm-winner-label').textContent"],
            ['eval', "document.getElementById('confirm-cancel-btn').classList.contains('d-none')"],
            ['eval', "document.getElementById('confirm-adjust-btn').classList.contains('d-none')"],
            ['timers'],
            ['eval', "document.getElementById('confirm-error').textContent"],
            ['eval', "document.getElementById('confirm-reload-btn').classList.contains('d-none')"],
            ['call', 'confirmWinner', []],
            ['release', '/api/match/10/complete', {'id': 10, 'is_completed': True}],
            ['timers'],
        ], responses={'/api/match/10/complete': {'__hang': True}})
        assert out['evals'][0] == 'Saving…'
        assert out['evals'][1] is True and out['evals'][2] is True
        assert out['evals'][3].startswith('No answer from the server yet. The result may still be saved – do NOT confirm again.')
        assert out['evals'][4] is False
        # A second tap on Confirm sent nothing more
        assert len(posts(out, '/api/match/10/complete')) == 1
        # The late answer is still taken: saved, next match loads
        assert 'Result saved' in el(out, 'ipad-toast-text')['text']
        assert out['reloaded']

    def test_failure_brings_cancel_back(self, tmp_path):
        out = run(tmp_path, cfg(team1Score=3, team2Score=1), [
            ['call', 'declareWinner', [1]],
            ['call', 'confirmWinner', []],
        ], responses={'/api/match/10/complete': {'__status': 500, 'error': 'boom'}})
        assert 'd-none' not in el(out, 'confirm-cancel-btn')['classes']
        assert 'd-none' not in el(out, 'confirm-adjust-btn')['classes']
        assert el(out, 'confirm-winner-label')['text'] == 'Confirm Winner'


# ---------------------------------------------------------------- r4.0 phones on the TV URL

@needs_node
class TestPhoneTVs:
    def test_phone_is_not_shown_as_an_online_tv(self, tmp_path):
        out = run(tmp_path, cfg(), [], responses={
            '/api/tv/sessions': [tv('PHONE1', 1), tv('REALTV', 1)],
            '/input/tv-devices': {'phones': ['PHONE1']}})
        html = el(out, 'tv-list')['html']
        phone_chip = re.search(r'<div class="tv-chip ([^"]*)" data-code="PHONE1">(.*?)</div>', html, re.S)
        assert 'phone' in phone_chip.group(1).split()
        assert '<span class="tv-state">Phone (not a TV)</span>' in phone_chip.group(2)
        real_chip = re.search(r'<div class="tv-chip ([^"]*)" data-code="REALTV">(.*?)</div>', html, re.S)
        assert '<span class="tv-state">Online</span>' in real_chip.group(2)

    def test_discover_does_not_add_phones(self, tmp_path):
        out = run(tmp_path, cfg(), [
            ['call', 'removeTV', ['PHONE1']],
            ['call', 'discoverTVs', []],
        ], responses={'/api/tv/sessions': [tv('PHONE1', None)], '/input/tv-devices': {'phones': ['PHONE1']}})
        assert not posts(out, '/api/tv/PHONE1/control')


class TestTvDevicesRoute:
    def test_lists_phone_codes_only(self, app, authenticated_client, monkeypatch):
        monkeypatch.setattr(presence, 'live_tvs', lambda: [
            {'tv_code': 'PHONE1', 'device': 'phone'}, {'tv_code': 'REALTV', 'device': None}, {'tv_code': None}])
        resp = authenticated_client.get('/input/tv-devices')
        assert resp.status_code == 200
        assert resp.get_json() == {'phones': ['PHONE1']}

    def test_needs_login(self, client):
        resp = client.get('/input/tv-devices')
        assert resp.status_code == 401
        assert resp.get_json()['code'] == 'auth'

    def test_landing_page_marks_the_phone(self, app, authenticated_client, monkeypatch):
        with app.app_context():
            make()
            db.session.add_all([TVSession(code='PHONE1', is_active=True), TVSession(code='REALTV', is_active=True)])
            db.session.commit()
        monkeypatch.setattr(presence, 'live_tvs', lambda: [
            {'tv_code': 'PHONE1', 'device': 'phone'}, {'tv_code': 'REALTV', 'device': None}])
        html = page(authenticated_client, '/input/')
        row = re.search(r'id="tv-row-PHONE1">(.*?)</select>', html, re.S).group(1)
        assert 'Phone (not a TV)' in row and '>Online<' not in row
        assert 'TVs (1 on right now)' in html


# ---------------------------------------------------------------- R5.0 long names

class TestLongNames:
    def test_team_names_wrap_inside_their_panel(self):
        css = IPAD_CSS.read_text()
        block = re.search(r'\.team-name \{(.*?)\}', css, re.S).group(1)
        assert 'overflow-wrap: anywhere' in block and 'min-width: 0' in block
        players = re.search(r'\.team-players \{(.*?)\}', css, re.S).group(1)
        assert 'overflow-wrap: anywhere' in players

    def test_confirm_dialog_keeps_names_apart_from_the_score(self, app, authenticated_client):
        css = IPAD_CSS.read_text()
        block = re.search(r'\.confirm-score \{(.*?)\}', css, re.S).group(1)
        assert 'display: grid' in block and 'grid-template-columns' in block
        with app.app_context():
            tid = make()
        html = page(authenticated_client, f'/input/tournament/{tid}/ipad')
        assert ('<span class="confirm-score-nums"><b id="confirm-team1-score">0</b> – '
                '<b id="confirm-team2-score">0</b></span>') in html


# ---------------------------------------------------------------- review follow-ups

@needs_node
class TestReviewFollowUps:
    def test_own_switch_sides_is_not_reported_as_another_device(self, tmp_path):
        out = run(tmp_path, cfg(team1Score=2, team2Score=5), [
            ['call', 'switchSides', []],
            ['event', 'score_update', {'match_id': 10, 'tournament_id': 1, 'team1_score': 5, 'team2_score': 2,
                                       'swap': True}],
            ['timers'],
        ], responses={'/api/match/10/swap-teams': {'__hang': True}})
        assert 'another device' not in el(out, 'ipad-toast-text')['text']
        assert out['reloaded']

    def test_new_version_waits_while_the_start_dialog_is_open(self, tmp_path):
        out = run(tmp_path, cfg(team1Score=1), [
            ['event', 'server_info', {'version': 'abc'}],
            ['call', 'startCountdown', []],
            ['event', 'server_info', {'version': 'def'}],
        ])
        assert 'active' in el(out, 'start-score-overlay')['classes']
        assert not out['reloaded']
        assert 'd-none' not in el(out, 'update-banner')['classes']

    def test_find_tvs_with_only_a_phone_says_so(self, tmp_path):
        out = run(tmp_path, cfg(), [
            ['call', 'removeTV', ['PHONE1']],
            ['call', 'discoverTVs', []],
        ], responses={'/api/tv/sessions': [tv('PHONE1', None)], '/input/tv-devices': {'phones': ['PHONE1']}})
        assert 'Only a phone has the TV page open' in el(out, 'ipad-toast-text')['text']
