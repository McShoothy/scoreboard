"""
K3 – iPad controller fixes from the third QA run.

- C18: after a reconnect / resync / state load the iPad maps scores to the
  server's team order; a Switch Sides done elsewhere while it was offline
  never puts a score under the wrong name (F1.0).
- C17: a /api/display/state answer whose request left before a newer live
  update does not overwrite that update (F1.2).
- Phone layout with long names, re-sending a listed TV, result texts, the
  undo warning, the database-outage text and the controls after "Result
  saved".

The page script runs in Node through tests/js/ipad_harness.js (helpers in
test_qa_g3_ipad.py).
"""
import pathlib
import re

from tests.test_qa_g3_ipad import IPAD_JS, cfg, el, emitted, needs_node, posts, run, state

ROOT = pathlib.Path(__file__).resolve().parent.parent
IPAD_CSS = (ROOT / 'app' / 'static' / 'css' / 'ipad.css').read_text()
IPAD_HTML = (ROOT / 'app' / 'templates' / 'input' / 'ipad.html').read_text()


def team(tid, name):
    return {'id': tid, 'name': name, 'player1': '', 'player2': ''}


DELTA = team(101, 'Delta Force')
ZETA = team(102, 'Zeta')


def current(t1=DELTA, t2=ZETA, s1=0, s2=0, mid=10):
    return {'id': mid, 'team1': t1, 'team2': t2, 'team1_score': s1, 'team2_score': s2,
            'is_current': True, 'is_completed': False}


def seq(*bodies):
    return [{'__seq': b} for b in bodies]


def css_rule(selector):
    """Every declaration block whose selector is exactly `selector`."""
    bodies = re.findall(r'(?:^|[}/])\s*' + re.escape(selector) + r'\s*\{([^}]*)\}', IPAD_CSS)
    assert bodies, selector
    return '\n'.join(bodies)


# ---------------------------------------------------------------- C18 / F1.0

@needs_node
class TestServerTeamOrder:
    """Before: T1 (Delta) 35 left, T2 (Zeta) 181 right. While this iPad is
    offline another device switches sides: the server now has Zeta as team 1
    with 181 and Delta as team 2 with 35."""

    SWAPPED = current(t1=ZETA, t2=DELTA, s1=181, s2=35)

    def test_resync_after_reconnect_with_switched_sides_reloads_instead_of_mixing_scores(self, tmp_path):
        out = run(tmp_path, cfg(team1Score=35, team2Score=181), [
            ['disconnect'],
            ['connect'],
            ['eval', "document.getElementById('team1-score').textContent"],
            ['eval', "document.getElementById('team2-score').textContent"],
            # A tap now would be shown under the wrong name: refused until the reload
            ['call', 'updateScore', [1, 1]],
            ['timers'],
        ], responses={'/api/display/state': seq(state(current=current(s1=35, s2=181)), state(current=self.SWAPPED))})
        # Delta's 35 stays under Delta: never 181 under Delta's name
        assert str(out['evals'][0]) == '35' and str(out['evals'][1]) == '181'
        assert not emitted(out, 'update_score')
        assert 'switched' in el(out, 'ipad-toast-text')['text']
        assert out['reloaded']

    def test_resync_with_the_same_teams_takes_the_server_score(self, tmp_path):
        out = run(tmp_path, cfg(team1Score=35, team2Score=181), [
            ['disconnect'],
            ['connect'],
            ['timers'],
        ], responses={'/api/display/state': seq(state(current=current(s1=35, s2=181)),
                                                state(current=current(s1=36, s2=181)))})
        assert el(out, 'team1-score')['text'] == '36'
        assert not out['reloaded']

    def test_wake_up_resync_detects_switched_sides(self, tmp_path):
        """Screen lock without a socket drop: the visibility resync checks too."""
        out = run(tmp_path, cfg(team1Score=35, team2Score=181), [
            ['call', 'loadDisplayState', [{'resync': True}]],
            ['timers'],
        ], responses={'/api/display/state': seq(state(current=current(s1=35, s2=181)), state(current=self.SWAPPED))})
        assert el(out, 'team1-score')['text'] == '35'
        assert out['reloaded']

    def test_teams_changed_by_admin_while_offline_reload(self, tmp_path):
        other = team(105, 'Kite')
        out = run(tmp_path, cfg(), [
            ['disconnect'], ['connect'], ['timers'],
        ], responses={'/api/display/state': seq(state(current=current()), state(current=current(t2=other)))})
        assert out['reloaded']

    def test_dialog_open_explains_instead_of_reloading(self, tmp_path):
        out = run(tmp_path, cfg(team1Score=35, team2Score=181), [
            ['call', 'declareWinner', [2]],
            ['disconnect'], ['connect'], ['timers'],
        ], responses={'/api/display/state': seq(state(current=current(s1=35, s2=181)), state(current=self.SWAPPED))})
        assert 'active' in el(out, 'confirm-overlay')['classes']
        assert 'switched or changed on another device' in el(out, 'confirm-error')['text']
        assert 'd-none' not in el(out, 'confirm-reload-btn')['classes']
        assert 'd-none' in el(out, 'confirm-winner-btn')['classes']
        assert not out['reloaded']

    def test_pending_tap_is_answered_before_the_reload(self, tmp_path):
        """A tap sent before the resync names its team: it still counts for
        it, and the reload waits for its answer."""
        out = run(tmp_path, cfg(team1Score=35, team2Score=181), [
            ['call', 'updateScore', [1, 1]],
            ['call', 'loadDisplayState', [{'resync': True}]],
            ['timers'],
            ['eval', 'location.reloaded === true'],
            ['ack', 'update_score', {'ok': True, 'match_id': 10, 'team1_score': 181, 'team2_score': 36}],
            ['timers'], ['timers'],
        ], responses={'/api/display/state': seq(state(current=current(s1=35, s2=181)), state(current=self.SWAPPED))})
        assert emitted(out, 'update_score')[0]['team_id'] == 101
        assert out['evals'][0] is False
        # The swapped answer is not shown under our names
        assert el(out, 'team1-score')['text'] != '181'
        assert out['reloaded']

    def test_display_update_with_switched_teams_reloads(self, tmp_path):
        out = run(tmp_path, cfg(team1Score=35, team2Score=181), [
            ['event', 'display_update', dict(state(current=self.SWAPPED))],
            ['timers'],
        ])
        assert out['reloaded']

    def test_display_update_with_the_same_teams_does_not_reload(self, tmp_path):
        out = run(tmp_path, cfg(), [
            ['event', 'display_update', dict(state(mode='bracket', current=current()))],
            ['timers'],
        ])
        assert not out['reloaded']
        assert el(out, 'current-mode-badge')['text'] == 'Bracket'

    def test_tap_answer_naming_switched_teams_is_not_applied(self, tmp_path):
        """If the server's tap answer carries the team ids, a mismatch is a
        switch elsewhere: not shown under our names."""
        out = run(tmp_path, cfg(team1Score=35, team2Score=181), [
            ['call', 'updateScore', [1, 1]],
            ['ack', 'update_score', {'ok': True, 'match_id': 10, 'team1_score': 181, 'team2_score': 36,
                                     'team1_id': 102, 'team2_id': 101}],
            ['timers'],
        ])
        # Never the other team's 181 under Delta's name; the reload shows the truth
        assert el(out, 'team1-score')['text'] != '181'
        assert el(out, 'team2-score')['text'] != '36'
        assert out['reloaded']

    def test_tap_answer_without_team_ids_works_as_before(self, tmp_path):
        out = run(tmp_path, cfg(team1Score=35, team2Score=181), [
            ['call', 'updateScore', [1, 1]],
            ['ack', 'update_score', {'ok': True, 'match_id': 10, 'team1_score': 36, 'team2_score': 181}],
            ['timers'],
        ])
        assert el(out, 'team1-score')['text'] == '36'
        assert not out['reloaded']

    def test_score_update_naming_other_teams_is_not_applied(self, tmp_path):
        out = run(tmp_path, cfg(team1Score=35, team2Score=181), [
            ['event', 'score_update', {'match_id': 10, 'tournament_id': 1, 'team1_score': 181, 'team2_score': 35,
                                       'team1_id': 102, 'team2_id': 101}],
            ['timers'],
        ])
        assert el(out, 'team1-score')['text'] == '35'
        assert out['reloaded']

    def test_state_without_team_data_is_not_a_switch(self, tmp_path):
        out = run(tmp_path, cfg(), [
            ['disconnect'], ['connect'], ['timers'],
        ], responses={'/api/display/state': state(current={'id': 10, 'team1_score': 2, 'team2_score': 1})})
        assert el(out, 'team1-score')['text'] == '2'
        assert not out['reloaded']


# ---------------------------------------------------------------- C17 / F1.2

@needs_node
class TestStaleSnapshot:
    def test_slow_resync_does_not_overwrite_a_newer_score_update(self, tmp_path):
        """s16: the resync after a reconnect is slow; another iPad scores
        meanwhile. The late snapshot (177) must not replace the live 178."""
        out = run(tmp_path, cfg(team1Score=177), [
            ['disconnect'],
            ['connect'],
            ['event', 'score_update', {'match_id': 10, 'tournament_id': 1, 'team1_score': 178, 'team2_score': 0}],
            ['release', '/api/display/state', state(current=current(s1=177))],
            ['timers'],
        ], responses={'/api/display/state': seq(state(current=current(s1=177)), {'__hang': True})})
        assert el(out, 'team1-score')['text'] == '178'
        assert not out['reloaded']

    def test_slow_resync_does_not_overwrite_a_newer_tap_answer(self, tmp_path):
        out = run(tmp_path, cfg(team1Score=5), [
            ['call', 'loadDisplayState', [{'resync': True}]],
            ['call', 'updateScore', [1, 1]],
            ['ack', 'update_score', {'ok': True, 'match_id': 10, 'team1_score': 6, 'team2_score': 0}],
            ['release', '/api/display/state', state(current=current(s1=5))],
        ], responses={'/api/display/state': seq(state(current=current(s1=5)), {'__hang': True})})
        assert el(out, 'team1-score')['text'] == '6'

    def test_snapshot_without_newer_events_is_applied(self, tmp_path):
        out = run(tmp_path, cfg(team1Score=177), [
            ['disconnect'],
            ['connect'],
            ['release', '/api/display/state', state(current=current(s1=180))],
        ], responses={'/api/display/state': seq(state(current=current(s1=177)), {'__hang': True})})
        assert el(out, 'team1-score')['text'] == '180'

    def test_slow_snapshot_does_not_undo_a_newer_mode_change(self, tmp_path):
        out = run(tmp_path, cfg(), [
            ['disconnect'],
            ['connect'],
            ['event', 'display_update', dict(state(mode='bracket', current=current()))],
            ['release', '/api/display/state', state(mode='scoreboard', current=current())],
        ], responses={'/api/display/state': seq(state(current=current()), {'__hang': True})})
        assert el(out, 'current-mode-badge')['text'] == 'Bracket'


# ---------------------------------------------------------------- F2.2

@needs_node
class TestResultRecordedElsewhere:
    def test_forfeit_while_dialog_open_says_forfeit_and_not_undo(self, tmp_path):
        out = run(tmp_path, cfg(team1Score=1, team2Score=0), [
            ['call', 'declareWinner', [1]],
            ['event', 'match_complete', {'match_id': 10, 'tournament_id': 1, 'winner_id': 102, 'winner': ZETA,
                                         'team1_score': 1, 'team2_score': 0, 'forfeit': True, 'source': 'admin'}],
        ])
        text = el(out, 'confirm-error')['text']
        assert 'Zeta won by forfeit (Delta Force withdrew)' in text
        assert 'Undo' not in text
        assert 'reinstate Delta Force' in text

    def test_team2_win_shows_the_winners_score_first(self, tmp_path):
        out = run(tmp_path, cfg(), [
            ['call', 'declareWinner', [1]],
            ['event', 'match_complete', {'match_id': 10, 'tournament_id': 1, 'winner_id': 102, 'winner': ZETA,
                                         'team1_score': 1, 'team2_score': 3}],
        ])
        text = el(out, 'confirm-error')['text']
        assert 'Zeta beat Delta Force 3–1.' in text
        assert 'Use Undo Last Result if that is wrong.' in text

    def test_without_dialog_the_toast_has_the_same_wording(self, tmp_path):
        out = run(tmp_path, cfg(), [
            ['event', 'match_complete', {'match_id': 10, 'tournament_id': 1, 'winner_id': 102, 'winner': ZETA,
                                         'team1_score': 1, 'team2_score': 3}],
            ['timers'],
        ])
        assert 'Zeta beat Delta Force 3–1' in el(out, 'ipad-toast-text')['text']
        assert out['reloaded']


# ---------------------------------------------------------------- F0.2 TV list

@needs_node
class TestAddListedTV:
    def test_adding_a_listed_code_sends_the_tv_again(self, tmp_path):
        """A TV back on its pairing screen keeps its code: Add re-sends it."""
        session = {'code': 'VT9FG7', 'tournament_id': 1, 'online': True}
        out = run(tmp_path, cfg(), [
            ['set', 'tv-code-input', 'vt9fg7'],
            ['call', 'addTV', []],
        ], responses={'/api/tv/sessions': [session],
                      '/api/tv/VT9FG7/control': {'success': True, 'tv_session': session}},
            localStorage={'connectedTVs_1': '["VT9FG7"]'})
        sent = posts(out, '/api/tv/VT9FG7/control')
        assert len(sent) == 1 and sent[0]['body']['redirect_to_live'] is True
        assert 'already in the list' not in el(out, 'ipad-toast-text')['text']
        assert el(out, 'ipad-toast-text')['text'] == 'TV VT9FG7 sent to this tournament again.'
        assert el(out, 'tv-list')['html'].count('data-code="VT9FG7"') == 1


# ---------------------------------------------------------------- f0.0 after "Result saved"

@needs_node
class TestAfterResultSaved:
    def test_start_and_taps_do_nothing_until_the_reload(self, tmp_path):
        out = run(tmp_path, cfg(team1Score=0, team2Score=2), [
            ['call', 'declareWinner', [2]],
            ['call', 'confirmWinner', []],
            # The result's bracket_update re-renders the controls: they stay off
            ['event', 'bracket_update', {'tournament_id': 1}],
            ['call', 'startCountdown', []],
            ['call', 'updateScore', [1, 1]],
            ['call', 'switchSides', []],
        ], responses={'/api/match/10/complete': {'id': 10, 'is_completed': True}})
        assert 'active' not in el(out, 'start-score-overlay')['classes']
        assert not emitted(out, 'start_countdown') and not emitted(out, 'update_score')
        assert not posts(out, '/api/match/10/swap-teams')
        assert out['confirms'] == []
        assert 'loading the next match' in el(out, 'ipad-toast-text')['text']
        for elem in ('start-match-btn', 'win-btn-1-wrap', 'win-btn-2-wrap', 'switch-sides-btn'):
            assert el(out, elem)['disabled'], elem


# ---------------------------------------------------------------- f1.0 unsaved taps

@needs_node
class TestUnsavedTapsOnLeave:
    PRELUDE = ("window._handlers = {};\n"
               "window.addEventListener = (n, fn) => { window._handlers[n] = fn; };\n")
    PROBE = ("(() => { const e = {returnValue: null, preventDefault() { this.prevented = true; }};"
             " window._handlers.beforeunload(e); return !!e.prevented; })()")

    def script(self, tmp_path):
        f = tmp_path / 'ipad_with_probe.js'
        f.write_text(self.PRELUDE + IPAD_JS.read_text())
        return f

    def test_leaving_with_a_pending_tap_asks_first(self, tmp_path):
        out = run(tmp_path, cfg(), [
            ['eval', self.PROBE],
            ['call', 'updateScore', [1, 1]],
            ['eval', self.PROBE],
            ['ack', 'update_score', {'ok': True, 'match_id': 10, 'team1_score': 1, 'team2_score': 0}],
            ['eval', self.PROBE],
        ], script=self.script(tmp_path))
        assert out['evals'] == [False, True, False]

    def test_reloads_by_the_page_itself_are_not_blocked(self, tmp_path):
        out = run(tmp_path, cfg(), [
            ['call', 'updateScore', [1, 1]],
            ['call', 'reloadPage', []],
            ['eval', self.PROBE],
        ], script=self.script(tmp_path))
        assert out['evals'] == [False]

    def test_update_banner_waits_for_pending_taps(self, tmp_path):
        out = run(tmp_path, cfg(), [
            ['call', 'updateScore', [1, 1]],
            ['call', 'reloadFromBanner', []],
            ['timers'],
            ['eval', 'location.reloaded === true'],
            ['ack', 'update_score', {'ok': True, 'match_id': 10, 'team1_score': 1, 'team2_score': 0}],
            ['timers'], ['timers'],
        ])
        assert out['evals'] == [False]
        assert out['reloaded']
        assert 'onclick="reloadFromBanner()"' in IPAD_HTML


# ---------------------------------------------------------------- f4.0 undo warning up front

LAST = {'match': {'id': 7, 'winner': {'name': 'Q1'}, 'loser': {'name': 'Q2'}, 'winner_score': 2, 'loser_score': 1,
                  'winner_id': 1, 'completed_at': '2026-12-01T10:00:00+00:00', 'round_label': 'Round 1'},
        'can_undo': True}
WARNING = ('Q5 vs Q1 is already being played (clock running or points scored). Undo anyway? '
           'That match goes back to waiting.')
NEXT_STARTED = {'__status': 409, 'code': 'next_match_started', 'error': WARNING}
UNDONE = {'success': True, 'match': {'id': 7, 'team1': {'name': 'Q2'}, 'team2': {'name': 'Q1'},
                                     'team1_score': 1, 'team2_score': 2}}


@needs_node
class TestUndoWarning:
    def test_dialog_names_the_live_match_and_undo_needs_no_second_question(self, tmp_path):
        last = dict(LAST, warning=WARNING, live_match={'id': 9, 'team1_score': 2, 'team2_score': 3})
        out = run(tmp_path, cfg(), [
            ['call', 'openUndoLast', []],
            ['eval', "document.getElementById('undo-message').textContent"],
            ['call', 'confirmUndoLast', []],
        ], responses={'/api/tournament/1/last-result': last,
                      '/api/tournament/1/undo-last': seq(NEXT_STARTED, UNDONE)})
        message = out['evals'][0]
        assert message.startswith('Warning: Q5 vs Q1 is already being played')
        assert 'score 2–3' in message and 'goes back to waiting' in message
        assert out['confirms'] == []
        bodies = [p['body'] for p in posts(out, '/api/tournament/1/undo-last')]
        assert len(bodies) == 2 and bodies[1]['force'] is True
        assert out['reloaded']

    def test_a_different_live_match_still_asks(self, tmp_path):
        last = dict(LAST, warning='Q8 vs Q9 is already being played (clock running or points scored). '
                                  'Undo anyway? That match goes back to waiting.')
        out = run(tmp_path, cfg(), [
            ['call', 'openUndoLast', []],
            ['call', 'confirmUndoLast', []],
        ], responses={'/api/tournament/1/last-result': last,
                      '/api/tournament/1/undo-last': seq(NEXT_STARTED, UNDONE)})
        assert out['confirms'] == [WARNING]

    def test_no_warning_keeps_the_plain_text(self, tmp_path):
        out = run(tmp_path, cfg(), [['call', 'openUndoLast', []]],
                  responses={'/api/tournament/1/last-result': LAST})
        assert el(out, 'undo-message')['text'] == 'The match reopens with its scores so you can correct it.'


# ---------------------------------------------------------------- f5.3 database outage

@needs_node
def test_winner_not_saved_during_database_outage_reads_clearly(tmp_path):
    outage = {'__status': 503, 'code': 'db_unavailable',
              'error': "The server can't reach its database right now, so this may not have been saved. "
                       'Try again in a moment.'}
    out = run(tmp_path, cfg(team1Score=2), [
        ['call', 'declareWinner', [1]],
        ['call', 'confirmWinner', []],
    ], responses={'/api/match/10/complete': outage})
    text = el(out, 'confirm-error')['text']
    assert text == "Winner NOT saved: the server can't reach its database. Wait a few seconds, then tap Confirm again."


@needs_node
def test_other_failures_have_no_double_period(tmp_path):
    out = run(tmp_path, cfg(team1Score=2), [
        ['call', 'declareWinner', [1]],
        ['call', 'confirmWinner', []],
    ], responses={'/api/match/10/complete': {'__status': 500, 'error': 'Something broke.'}})
    text = el(out, 'confirm-error')['text']
    assert text == 'Winner NOT saved: Something broke. Try again.'


# ---------------------------------------------------------------- CSS: phone width, equal panels, 44px targets

def test_grids_can_shrink_below_long_team_names():
    """F4.1: `1fr` columns grow to the nowrap 'Shows: A vs B' text and push
    Waiting / Message off a phone screen."""
    assert 'repeat(2, minmax(0, 1fr))' in css_rule('.mode-grid')
    assert 'repeat(2, minmax(0, 1fr))' in css_rule('.control-grid')
    assert 'repeat(2, 1fr)' not in IPAD_CSS
    assert re.search(r'\.mode-btn,\s*\.control-btn\s*\{[^}]*min-width:\s*0', IPAD_CSS)
    assert '@media (max-width: 500px)' in IPAD_CSS


def test_both_teams_buttons_line_up():
    """f4.8: a name on two lines must not push one side's +/– lower."""
    assert 'display: flex' in css_rule('.team-panel') and 'height: 100%' in css_rule('.team-panel')
    assert 'margin-top: auto' in css_rule('.team-panel .score-display')
    assert 'row align-items-stretch g-3' in IPAD_HTML


def test_small_buttons_get_44px_tap_targets():
    assert re.search(r'\.confirm-panel \.btn,[^{]*\.ipad-quick-actions \.btn,[^{]*\{[^}]*min-height:\s*44px', IPAD_CSS)
    assert 'min-height: 44px' in css_rule('.tv-chip .remove-tv')
    assert 'ipad-quick-actions' in IPAD_HTML


# ---------------------------------------------------------------- review follow-ups

@needs_node
class TestReviewFollowUps:
    SWAPPED = current(t1=ZETA, t2=DELTA, s1=181, s2=35)

    def test_undo_warning_keeps_every_consequence_the_server_names(self, tmp_path):
        """The server may add that the live match's score is cleared: the
        dialog must say so, since Undo then goes ahead without a second ask."""
        warning = ('Q5 vs Q1 is already being played (clock running or points scored). Undo anyway? '
                   'That match goes back to waiting and its score (2–3) is cleared, because a team in it '
                   'goes back to the reopened match.')
        last = dict(LAST, warning=warning, live_match={'id': 9, 'team1_score': 2, 'team2_score': 3})
        out = run(tmp_path, cfg(), [
            ['call', 'openUndoLast', []],
            ['eval', "document.getElementById('undo-message').textContent"],
        ], responses={'/api/tournament/1/last-result': last})
        message = out['evals'][0]
        assert message.startswith('Warning: Q5 vs Q1 is already being played')
        assert 'If you tap Undo, that match goes back to waiting and its score (2–3) is cleared' in message
        assert 'Undo anyway?' not in message
        assert message.endswith('The undone match reopens with its scores so you can correct it.')

    def test_time_up_prompt_is_not_shown_under_switched_names(self, tmp_path):
        """After a switch elsewhere the TV's prompt has the server's order:
        the page reloads instead of showing it under this page's names."""
        out = run(tmp_path, cfg(team1Score=35, team2Score=181), [
            ['call', 'updateScore', [1, 1]],
            ['call', 'loadDisplayState', [{'resync': True}]],
            ['event', 'winner_pending', {'match_id': 10, 'tournament_id': 1, 'winner_id': 102,
                                         'team1_score': 181, 'team2_score': 36}],
            ['call', 'declareWinner', [1]],
        ], responses={'/api/display/state': seq(state(current=current(s1=35, s2=181)), state(current=self.SWAPPED))})
        assert 'active' not in el(out, 'confirm-overlay')['classes']
        assert 'switched' in el(out, 'ipad-toast-text')['text']

    def test_team_names_instead_of_objects_are_not_a_switch(self, tmp_path):
        out = run(tmp_path, cfg(), [
            ['event', 'display_update', dict(state(current=dict(current(), team1='Delta Force', team2='Zeta')))],
            ['event', 'display_update', dict(state(current=dict(current(), team2={'name': 'Zeta'})))],
            ['timers'],
        ])
        assert not out['reloaded']
