const PAGE = JSON.parse(document.getElementById('page-config').textContent);
    const tournamentId = PAGE.tournamentId;
    const tvCode = PAGE.tvCode;
    const GROUP_FORMATS = ['round_robin', 'round_robin_playoffs', 'swiss'];
    const isGroupFormat = GROUP_FORMATS.indexOf(PAGE.format) !== -1;
    const DEFAULT_MESSAGE = 'Welcome!';  // live.html's text in message mode
    const socket = io();
    let currentMatchId = null;
    let isControllerConnected = false;

    // Timer variables
    let timerDuration = PAGE.timerDuration;
    let timerRemaining = timerDuration;
    let timerInterval = null;
    let isOvertime = false;
    let overtimePromptTimer = null;

    // The server's match clock (DisplayState.timer_started_at): which one this
    // screen is running, and the server clock it was last seen with
    let activeClockStart = null;
    const clock = { startedAt: null, duration: null, offsetMs: 0 };

    // 3-2-1 countdown in progress on this screen
    let countdownRunning = false;
    let countdownInterval = null;
    let countdownGen = 0;       // bumped by every start and cancel of a 3-2-1
    let countdownHealTimer = null;
    let clockRetryTimer = null;

    // What the screen is showing, so late answers don't overwrite a newer view
    let matchWinnerShowing = false;
    let outcomeTarget = null;   // null | 'nothing' | 'winner-lookup' | 'match-winner' | 'champion-standings'
    let championShownId = null;
    let lastSignature = null;
    let stateSeq = 0;
    let outcomeSeq = 0;
    // C17: live score pushes for the match on screen. A state load sent
    // before the latest push must not paint its older scores over it.
    let scoreEpoch = 0;
    let lastLiveScore = null;   // {match_id, team1_score, team2_score}
    let tournamentGoneShown = false;

    // Controller presence: the badge hides while a controller was seen recently
    const CONTROLLER_GRACE_MS = 75000;
    let controllerSeenAt = 0;

    // Request fullscreen
    function goFullscreen() {
        const elem = document.documentElement;
        if (elem.requestFullscreen) {
            elem.requestFullscreen().catch(err => console.log('Fullscreen failed:', err));
        } else if (elem.webkitRequestFullscreen) {
            elem.webkitRequestFullscreen();
        } else if (elem.msRequestFullscreen) {
            elem.msRequestFullscreen();
        }
    }

    // Auto-fullscreen on page load if we came from pairing
    if (document.referrer.includes('/display')) {
        setTimeout(goFullscreen, 500);
    }

    // ------------------------------------------------------------ helpers

    function el(id) {
        return document.getElementById(id);
    }

    function setText(id, text) {
        const e = el(id);
        if (e) e.textContent = text;
    }

    function setShown(id, shown) {
        const e = el(id);
        if (e && e.style) e.style.display = shown ? '' : 'none';
    }

    function setStyleVar(e, name, value) {
        if (e && e.style && typeof e.style.setProperty === 'function') e.style.setProperty(name, value);
    }

    // 'Ann & Bob', 'Ann' or '' (never a lone '&' when player names are empty)
    function playersText(team) {
        if (!team) return '';
        if (typeof team.players === 'string') return team.players;
        return [team.player1, team.player2]
            .map(p => (typeof p === 'string' ? p.trim() : ''))
            .filter(Boolean)
            .join(' & ');
    }

    // Shrink a team name until it fits its box (long names must never overlap
    // or be cut off). Below the floor size a name goes on two lines (at word
    // breaks when it has spaces, e.g. on a phone), shrinking further down to
    // FIT_WRAP_MIN_PX; CSS cuts it off only as the very last resort.
    const FIT_MIN_PX = 22;
    const FIT_WRAP_MIN_PX = 14;
    function fitText(e) {
        if (!e || !e.style || typeof getComputedStyle !== 'function') return;
        e.style.fontSize = '';
        if (e.classList) e.classList.remove('fit-wrap');
        if (!e.clientWidth) return;  // hidden: fitted when its view is shown
        const full = parseFloat(getComputedStyle(e).fontSize) || 0;
        let size = full;
        const tooWide = () => e.scrollWidth > e.clientWidth + 1;
        const tooTall = () => e.scrollHeight > e.clientHeight + 1;
        const shrink = (floor, over) => {
            let guard = 0;
            while (over() && size > floor && guard++ < 60) {
                size = Math.max(floor, size * 0.92);
                e.style.fontSize = size + 'px';
            }
        };
        shrink(FIT_MIN_PX, tooWide);
        if (!tooWide() || !e.classList) return;
        if (/\s/.test((e.textContent || '').trim())) {
            // Several words: two lines, as large as they fit
            e.classList.add('fit-wrap');
            size = full;
            e.style.fontSize = '';
            shrink(FIT_WRAP_MIN_PX, tooTall);
        } else {
            // One long word: smaller on one line, split only if it must
            shrink(FIT_WRAP_MIN_PX, tooWide);
            if (tooWide()) e.classList.add('fit-wrap');
        }
    }

    function fitNames() {
        ['team1-name', 'team2-name', 'next-team1-name', 'next-team2-name',
            'match-winner-name', 'winner-name'].forEach(id => fitText(el(id)));
    }

    if (typeof window.addEventListener === 'function') {
        window.addEventListener('resize', fitNames);
    }

    // Show one view. A view that is already showing stays as it is (no
    // fade-in again), so a resync without changes doesn't flicker.
    function showView(viewId) {
        document.querySelectorAll('.view').forEach(v => {
            if (v.id !== viewId) v.classList.remove('active');
        });
        const view = el(viewId);
        if (view) view.classList.add('active');
        matchWinnerShowing = viewId === 'view-match-winner';
        if (viewId !== 'view-winner') championShownId = null;
        outcomeTarget = null;
        const badge = el('tv-pairing-badge');
        if (badge) {
            // Full badge (QR) only on the waiting screen; small elsewhere;
            // none over the bracket (it would cover a match's score)
            if (viewId === 'view-waiting') badge.classList.remove('compact');
            else badge.classList.add('compact');
            if (viewId === 'view-bracket') badge.classList.add('over-bracket');
            else badge.classList.remove('over-bracket');
        }
        fitNames();
    }

    function hideLiveExtras() {
        el('live-badge').style.display = 'none';
        el('playing-next-indicator').classList.remove('visible');
    }

    // ------------------------------------------------------------ socket

    let socketConnected = false;

    // Connect (and every reconnect): join the rooms, then resync, because
    // whatever was broadcast while this screen was offline is lost
    socket.on('connect', function () {
        socketConnected = true;
        socket.emit('join_tournament', { tournament_id: tournamentId });

        // Join TV-specific room for targeted control
        if (tvCode) {
            socket.emit('join_tv', { code: tvCode });
            // Send initial heartbeat
            sendHeartbeat();
        }

        // The "reconnecting" sign goes once the screen has caught up
        loadDisplayState().then(() => {
            if (socketConnected) showConnectionLost(false);
        });
        checkController();
        console.log('TV Display connected, code:', tvCode);
    });

    // Connection lost (server restart, Wi-Fi drop): what this screen shows
    // may be out of date. A small corner sign and a dimmed LIVE badge say
    // so, after a few seconds (a quick reconnect shows nothing).
    const CONNECTION_LOST_AFTER_MS = 3000;
    function showConnectionLost(lost) {
        const sign = el('conn-lost');
        if (sign && sign.classList) {
            if (lost) sign.classList.add('visible');
            else sign.classList.remove('visible');
        }
        const badge = el('live-badge');
        if (badge && badge.classList) {
            if (lost) badge.classList.add('stale');
            else badge.classList.remove('stale');
        }
    }

    function connectionLost() {
        socketConnected = false;
        setTimeout(() => {
            if (!socketConnected) showConnectionLost(true);
        }, CONNECTION_LOST_AFTER_MS);
    }

    socket.on('disconnect', connectionLost);
    socket.on('connect_error', connectionLost);
    if (typeof window.addEventListener === 'function') {
        window.addEventListener('offline', connectionLost);
        // Back before the socket even noticed the drop: catch up quietly
        window.addEventListener('online', () => {
            if (socket.connected) {
                socketConnected = true;
                showConnectionLost(false);
                resyncInBackground();
            }
        });
    }

    // C11: the server says which version it runs on every connect. A
    // different version after a reconnect means a deploy: this page's code
    // is outdated, so load the new one (the screen resumes from the server).
    let serverVersion = null;
    socket.on('server_info', function (data) {
        const version = data && data.version;
        if (!version) return;
        if (serverVersion === null) {
            serverVersion = version;
        } else if (version !== serverVersion) {
            console.log('New server version', version, '- reloading');
            location.reload();
        }
    });

    // Heartbeat to keep TV session alive
    function sendHeartbeat() {
        if (tvCode) {
            fetch('/api/tv/' + tvCode + '/heartbeat', {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' }
            }).catch(err => console.log('Heartbeat failed:', err));
        }
    }

    // Every 30 seconds: heartbeat, controller check, and a quiet resync (it
    // only redraws when something changed that this screen missed)
    setInterval(function () {
        sendHeartbeat();
        checkController();
        if (!countdownRunning && !matchWinnerShowing) loadDisplayState({ quiet: true });
    }, 30000);

    // Listen for fullscreen command
    socket.on('fullscreen', function (data) {
        if (!data.code || data.code === tvCode) {
            goFullscreen();
        }
    });

    // Listen for controller connected event
    socket.on('controller_connected', function (data) {
        console.log('Controller connected:', data);
        if (data.code === tvCode) {
            noteController();
            goFullscreen();
        }
    });

    // Listen for controller disconnected event
    socket.on('controller_disconnected', function (data) {
        console.log('Controller disconnected:', data);
        if (data.code === tvCode) {
            controllerSeenAt = 0;
            updatePairingStatus(false);
        }
    });

    // A controller sent this screen a device command: it is paired. What the
    // screen shows comes only from its tournament's display_update.
    socket.on('tv_control', function (data) {
        if (data.code === tvCode) {
            noteController();
        }
    });

    // This screen was assigned to another tournament: follow it
    socket.on('redirect_to_live', function (data) {
        if (data.code === tvCode && data.url && Number(data.tournament_id) !== tournamentId) {
            window.location.href = data.url;
        }
    });

    // A controller (iPad or admin page) for this tournament is online, or
    // something just controlled this tournament's screens
    function noteController() {
        controllerSeenAt = Date.now();
        updatePairingStatus(true);
    }

    function checkController() {
        if (!tvCode) return;
        fetch('/display/controllers/' + tournamentId)
            .then(r => (r.ok ? r.json() : null))
            .then(d => {
                if (d && d.online) noteController();
                else updatePairingStatus(Date.now() - controllerSeenAt < CONTROLLER_GRACE_MS);
            })
            .catch(() => {});
    }

    // Update pairing badge status
    function updatePairingStatus(connected) {
        isControllerConnected = connected;
        const badgeEl = el('tv-pairing-badge');
        const statusEl = el('pairing-status');

        if (badgeEl) {
            if (connected) {
                // Hide the entire badge when connected
                badgeEl.classList.add('connected');
            } else {
                badgeEl.classList.remove('connected');
            }
        }

        if (statusEl) {
            if (connected) {
                statusEl.classList.remove('waiting');
                statusEl.innerHTML = '<div class="status-dot"></div><span>Controller connected</span>';
            } else {
                statusEl.classList.add('waiting');
                statusEl.innerHTML = '<div class="status-dot"></div><span>No controller connected</span>';
            }
        }
    }

    // ------------------------------------------------------------ state

    // Load the tournament's display state. opts.quiet: only redraw if it
    // changed (periodic resync).
    function loadDisplayState(opts) {
        const seq = ++stateSeq;
        const epoch = scoreEpoch;
        return fetch('/api/display/state?tournament_id=' + tournamentId)
            .then(r => r.json().catch(() => ({})).then(data => ({ ok: r.ok, status: r.status, data })))
            .then(({ ok, status, data }) => {
                // A newer load is on its way, or a live event (mode, result,
                // 3-2-1) came after this load was sent: it is out of date
                if (seq !== stateSeq) return;
                if (status === 404) {
                    tournamentGone();
                    return;
                }
                // A server error (e.g. during a restart): keep what is shown
                if (!ok || !data || !data.mode) return;
                keepLiveScores(data, epoch);
                updateDisplay(data, opts);
            })
            .catch(err => console.log('Display state failed:', err));
    }

    // Any live event that changes the screen by itself makes the state
    // loads still on their way out of date (they would undo it)
    function dropLoadsInFlight() {
        stateSeq++;
    }

    // C17: a score pushed for this match after the load was sent is newer
    // than the load's: keep it (the load's mode, names and clock still apply)
    function keepLiveScores(state, epoch) {
        const m = state && state.current_match;
        if (epoch === scoreEpoch || !m || !lastLiveScore || m.id !== lastLiveScore.match_id) return;
        m.team1_score = lastLiveScore.team1_score;
        m.team2_score = lastLiveScore.team2_score;
    }

    // The tournament was deleted: say so, then go back to the pairing screen
    // so the TV can be given another tournament (a spectator's page goes back
    // to the list of tournaments to watch)
    function tournamentGone() {
        if (tournamentGoneShown) return;
        tournamentGoneShown = true;
        stopTimer();
        cancelWinnerScreenTimeout();
        cancelCountdown();
        showView('view-message');
        hideLiveExtras();
        setText('message-text', 'This tournament was deleted');
        setTimeout(() => { window.location.href = tvCode ? '/display/' : '/display/watch'; }, 8000);
    }

    // Apply theme CSS to the page
    function applyThemeCSS(css) {
        let styleEl = el('dynamic-theme');
        if (!styleEl) {
            styleEl = document.createElement('style');
            styleEl.id = 'dynamic-theme';
            document.head.appendChild(styleEl);
        }
        styleEl.textContent = css;

        // Light themes need dark text (see live.css .theme-light)
        if (document.body && document.body.classList) {
            if (/--theme-type:\s*light/.test(css)) document.body.classList.add('theme-light');
            else document.body.classList.remove('theme-light');
        }

        // Add or remove matrix rain effect for hacker theme
        let matrixRain = el('matrix-rain');
        if (css.includes('.matrix-rain')) {
            // Hacker theme - add matrix rain div if not exists
            if (!matrixRain) {
                matrixRain = document.createElement('div');
                matrixRain.id = 'matrix-rain';
                matrixRain.className = 'matrix-rain';
                document.body.insertBefore(matrixRain, document.body.firstChild);
            }
        } else {
            // Not hacker theme - remove matrix rain div if exists
            if (matrixRain) {
                matrixRain.remove();
            }
        }
    }

    // What on screen depends on (server_time excluded): a quiet resync with
    // the same signature changes nothing
    function stateSignature(state) {
        const m = state.current_match;
        return JSON.stringify([
            state.mode, state.custom_message, state.winner_team_id, state.theme,
            state.timer_started_at, state.timer_duration,
            m ? [m.id, m.team1 && m.team1.id, m.team2 && m.team2.id, m.team1_score, m.team2_score,
                m.team1 && m.team1.name, m.team2 && m.team2.name, playersText(m.team1), playersText(m.team2)] : null,
            state.next_match ? [state.next_match.match_id, state.next_match.team1 && state.next_match.team1.id,
                state.next_match.team2 && state.next_match.team2.id,
                state.next_match.team1 && state.next_match.team1.name,
                state.next_match.team2 && state.next_match.team2.name] : null,
            state.tournament ? state.tournament.status : null,
        ]);
    }

    // Seconds from the state's server time until its match clock starts
    // (positive during the 3-2-1), or null without a clock
    function clockLead(state) {
        if (!state.timer_started_at || !state.server_time) return null;
        return (Date.parse(state.timer_started_at) - Date.parse(state.server_time)) / 1000;
    }

    function rememberClock(state) {
        if (!state.timer_started_at) {
            clock.startedAt = null;  // no clock: never reuse an old one
            return;
        }
        clock.startedAt = state.timer_started_at;
        clock.duration = state.timer_duration || timerDuration;
        if (state.server_time) clock.offsetMs = Date.parse(state.server_time) - Date.now();
    }

    // Seconds left on the server clock now, or null if unknown
    function clockRemaining() {
        if (!clock.startedAt) return null;
        const elapsed = (Date.now() + clock.offsetMs - Date.parse(clock.startedAt)) / 1000;
        return Math.round(clock.duration - elapsed);
    }

    // Update display based on state. opts.modeChange: the operator just
    // switched the mode (a display_update), opts.quiet: periodic resync.
    function updateDisplay(state, opts) {
        opts = opts || {};
        if (!state || !state.mode) return;
        const signature = stateSignature(state);
        if (opts.quiet && signature === lastSignature) return;
        lastSignature = signature;
        const shownMatchId = currentMatchId;
        // The match this tournament is about now, whatever the mode shows
        if (state.current_match) currentMatchId = state.current_match.id;

        // Apply theme if present
        if (state.theme_css) {
            applyThemeCSS(state.theme_css);
        }

        // A running 3-2-1 finishes by itself (and then shows the scoreboard),
        // as long as the server still has a clock for the same match. An undo
        // or a match switch during it clears the clock: the 3-2-1 is off, or
        // this screen would run a clock the server has stopped.
        if (countdownRunning && (state.mode === 'countdown' || state.mode === 'scoreboard')
                && state.timer_started_at
                && !(state.current_match && shownMatchId !== null && state.current_match.id !== shownMatchId)) {
            if (state.current_match) updateMatch(state.current_match);
            rememberClock(state);
            activeClockStart = state.timer_started_at;
            return;
        }
        cancelWinnerScreenTimeout();
        // Anything else (a result, a message, an undo...) ends a running
        // 3-2-1 (a 'countdown' state with its clock plays the rest of it)
        cancelCountdown();

        // C3: no match clock on the server (not started yet, undo, match
        // switch, result): this screen shows the idle clock, whatever the
        // mode. Always, also when this screen's clock already stopped: a
        // 'TIME!', 'OVERTIME' or frozen time must never stay on screen.
        if (!state.timer_started_at) {
            stopTimer();
            activeClockStart = null;
            clock.startedAt = null;
            const idle = state.tournament && state.tournament.timer_duration;
            if (idle) timerDuration = idle;
            resetTimerDisplay();
        }

        let mode = state.mode;
        if (mode === 'countdown') {
            mode = countdownState(state, opts);
            if (mode === 'countdown') return;
        }

        // Update live badge visibility
        el('live-badge').style.display = (mode === 'scoreboard' && state.current_match) ? 'block' : 'none';

        if (mode === 'message') {
            showView('view-message');
            // Every screen the same, also after the message was cleared
            // (a new or reloaded TV shows the page's default too)
            setText('message-text', state.custom_message || DEFAULT_MESSAGE);
        } else if (mode === 'winner') {
            showWinnerMode(state);
        } else if (mode === 'scoreboard' && state.current_match) {
            updateMatch(state.current_match);
            showView('view-scoreboard');
            // Show "Playing Next" indicator if there's a next match and it's not finals
            updatePlayingNext(state.next_match);
            syncClock(state);
        } else if (mode === 'scoreboard' || mode === 'waiting') {
            // Show next match info in waiting mode
            if (state.next_match) {
                showWaitingWithNextMatch(state.next_match);
            } else {
                showNothingToPlay(state);
            }
        } else {
            showView('view-' + mode);
        }

        if (mode !== 'scoreboard' || !state.current_match) {
            // Hide Playing Next when not in scoreboard mode
            el('playing-next-indicator').classList.remove('visible');
        }
    }

    // Start (or resume) the server's match clock on this screen
    function syncClock(state) {
        if (!state.timer_started_at) return;
        rememberClock(state);
        if (state.timer_started_at === activeClockStart) return;  // already running it
        const elapsed = (Date.parse(state.server_time) - Date.parse(state.timer_started_at)) / 1000;
        if (!(elapsed >= 0)) {
            // Starts in a moment (the 3-2-1 is just ending): look again then,
            // or this screen's clock would stay frozen
            if (elapsed > -10 && !clockRetryTimer) {
                clockRetryTimer = setTimeout(() => {
                    clockRetryTimer = null;
                    loadDisplayState();
                }, Math.ceil(-elapsed * 1000) + 250);
            }
            return;
        }
        stopTimer();
        activeClockStart = state.timer_started_at;
        timerDuration = state.timer_duration || timerDuration;
        const remaining = Math.round(timerDuration - elapsed);
        if (remaining > 0) {
            startTimer(remaining);
        } else {
            // The clock ran out while this screen wasn't showing it
            timerRemaining = 0;
            updateTimerDisplay();
            if (remaining > -10) {
                checkTimeEnd();  // just now: winner prompt / overtime as usual
            } else if (scoresLevel()) {
                startOvertime();
            } else {
                // Decided after time-up (e.g. the golden point was scored
                // just before this screen reloaded): make sure the iPad is
                // asked to confirm. The server sends each prompt only once
                // per score, so this never repeats one already sent.
                checkAndCompleteMatch(false);
            }
        }
    }

    function scoresLevel() {
        return parseInt(el('team1-score').textContent) === parseInt(el('team2-score').textContent);
    }

    // The idle clock: full time, full bar, no 'TIME!'/'OVERTIME' left over
    function resetTimerDisplay() {
        const d = timerDuration || PAGE.timerDuration || 150;
        timerRemaining = d;
        setText('match-timer', formatTime(d));
        const progress = el('timer-progress');
        if (progress && progress.style) progress.style.width = '100%';
        setStyleVar(el('match-display'), '--timer-progress', '100%');
    }

    // The display mode is 'countdown'. Returns the mode to show instead
    // ('scoreboard' when the 3-2-1 is long over), or 'countdown' when this
    // function took care of the screen.
    function countdownState(state, opts) {
        const lead = clockLead(state);
        if (lead !== null && lead > 0) {
            // Joined during the 3-2-1: play the rest of it
            if (state.current_match) updateMatch(state.current_match);
            startCountdown(lead);
            rememberClock(state);
            activeClockStart = state.timer_started_at;
            return 'countdown';
        }
        if (lead !== null && !opts.modeChange) {
            // The 3-2-1 is over but the screens never moved on (the only TV
            // reloaded during it, or none was online): show the match
            reportScoreboard();
            return 'scoreboard';
        }
        // No clock yet, or the operator just pressed Start and the new clock
        // is on its way: "Get ready", and check again shortly
        cancelWinnerScreenTimeout();
        showView('view-countdown');
        hideLiveExtras();
        const number = el('countdown-number');
        number.textContent = '';
        number.className = '';
        if (state.current_match) updateMatch(state.current_match);
        if (!countdownHealTimer) {
            countdownHealTimer = setTimeout(() => {
                countdownHealTimer = null;
                loadDisplayState();
            }, lead === null ? 4000 : 2000);
        }
        return 'countdown';
    }

    // Tell the server the countdown is over (accepted from a TV only while
    // the mode is still 'countdown'; harmless otherwise)
    function reportScoreboard() {
        if (!tvCode) return;
        fetch('/api/display/mode', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ mode: 'scoreboard', tournament_id: tournamentId })
        }).catch(err => console.log('Mode report failed:', err));
    }

    // Update match display
    function updateMatch(match) {
        currentMatchId = match.id;

        [[match.team1, 'team1'], [match.team2, 'team2']].forEach(([team, key]) => {
            const nameEl = el(key + '-name');
            nameEl.textContent = team ? team.name : 'TBD';
            nameEl.dataset.teamId = team ? team.id : '';
            setText(key + '-players', playersText(team));
        });

        setText('team1-score', match.team1_score);
        setText('team2-score', match.team2_score);
        fitText(el('team1-name'));
        fitText(el('team2-name'));
    }

    // Update "Playing Next" indicator
    function updatePlayingNext(nextMatch) {
        const indicator = el('playing-next-indicator');

        // Hide if no next match or if the current match IS the finals
        if (!nextMatch || !nextMatch.team1 || !nextMatch.team2) {
            indicator.classList.remove('visible');
            return;
        }

        // Show the indicator with next match teams
        setText('playing-next-team1', nextMatch.team1.name);
        setText('playing-next-team2', nextMatch.team2.name);
        indicator.classList.add('visible');
    }

    // ------------------------------------------------------------ outcome

    // Waiting with no match to announce: before the start, between Swiss
    // rounds or phases, or at the end. Ask the server where the tournament
    // stands and show that (champion, standings, what comes next).
    function showNothingToPlay(state) {
        const showingChampion = championShownId !== null && el('view-winner').classList.contains('active');
        if (!showingChampion) {
            showView('view-waiting');
            hideLiveExtras();
            setShown('next-match-preview', false);
            setShown('waiting-subtext', false);
            const status = state && state.tournament && state.tournament.status;
            setText('next-match-label', status === 'completed' ? 'Tournament complete' : 'Waiting for the next match');
        }
        loadOutcome('nothing');
    }

    function loadOutcome(target) {
        outcomeTarget = target;
        const seq = ++outcomeSeq;
        return fetch('/display/outcome/' + tournamentId)
            .then(r => (r.ok ? r.json() : null))
            .then(outcome => {
                if (seq !== outcomeSeq || !outcome || outcomeTarget !== target) return;
                renderOutcome(outcome, target);
            })
            .catch(err => console.log('Outcome failed:', err));
    }

    function renderOutcome(o, target) {
        const champion = o.finished && o.champion;
        if (target === 'match-winner') {
            // The match just won was the last one: crown the champion now
            if (champion) showChampion(champion, o);
            return;
        }
        if (target === 'champion-standings') {
            renderStandings('winner-standings', o.standings, 5, standingsOptions(o));
            return;
        }
        if (champion) {
            showChampion(champion, o);
            return;
        }
        // Not finished (or no single winner): the waiting screen says what's next
        showView('view-waiting');
        hideLiveExtras();
        setShown('next-match-preview', false);
        setShown('waiting-subtext', o.waiting_for === 'start');
        setText('next-match-label', o.display_message || 'Waiting for the next match');
        renderStandings('waiting-standings', o.standings, 12, standingsOptions(o));
    }

    // With playoffs the standings are the group stage's: labelled so, and
    // its #1 is not styled as the winner (the champion won the playoffs)
    function standingsOptions(o) {
        const label = o.standings_label || (o.format === 'round_robin_playoffs' ? 'Group stage' : null);
        return { caption: label, noLeader: !!label };
    }

    function showChampion(champion, outcome) {
        cancelWinnerScreenTimeout();
        const sameChampion = championShownId === champion.id && el('view-winner').classList.contains('active');
        setText('winner-label', 'Champion');
        setText('winner-name', champion.name);
        setText('winner-players', playersText(champion));
        showView('view-winner');
        championShownId = champion.id;
        hideLiveExtras();
        if (outcome) renderStandings('winner-standings', outcome.standings, 5, standingsOptions(outcome));
        if (!sameChampion) createConfetti();
    }

    // Display mode 'winner': the team the operator (or the server) crowned;
    // without one, the tournament's champion if it has one
    function showWinnerMode(state) {
        if (state.winner_team) {
            showChampion(state.winner_team, null);
            renderStandings('winner-standings', [], 0);
            if (isGroupFormat) loadOutcome('champion-standings');
        } else {
            // Never show "Champion! -": look the champion up first
            showView('view-waiting');
            hideLiveExtras();
            setShown('next-match-preview', false);
            setShown('waiting-subtext', false);
            setText('next-match-label', '');
            loadOutcome('winner-lookup');
        }
    }

    // A compact standings table (built with textContent: names are user input).
    // opts.caption: what the table is (e.g. 'Group stage'); opts.noLeader:
    // no gold #1 row. A shared first place (C16) is never one gold row: every
    // tied team is highlighted the same and marked 'Tied 1st'.
    function renderStandings(containerId, rows, max, opts) {
        opts = opts || {};
        const box = el(containerId);
        if (!box) return;
        box.innerHTML = '';
        if (!rows || !rows.length || !max) {
            setShown(containerId, false);
            return;
        }
        const table = document.createElement('table');
        if (opts.caption) {
            const caption = document.createElement('caption');
            caption.textContent = opts.caption;
            table.appendChild(caption);
        }
        const head = document.createElement('tr');
        ['#', 'Team', 'W', 'L', '+/-'].forEach(h => {
            const th = document.createElement('th');
            th.textContent = h;
            head.appendChild(th);
        });
        table.appendChild(head);
        const top = rows[0];
        const firstTied = !!(top.played && (top.tied || (rows[1] && rows[1].rank === top.rank)));
        rows.slice(0, max).forEach((row, i) => {
            const tr = document.createElement('tr');
            const tiedFirst = firstTied && row.played && row.rank === top.rank && (row.tied || i === 0);
            const classes = [];
            if (i === 0 && row.played && !firstTied && !opts.noLeader) classes.push('leader');
            if (tiedFirst) classes.push('tied-first');
            if (row.withdrawn) classes.push('withdrawn');
            tr.className = classes.join(' ');
            const diff = row.point_diff || 0;
            [row.rank, row.team ? row.team.name : '', row.wins, row.losses, diff > 0 ? '+' + diff : String(diff)]
                .forEach((value, col) => {
                    const td = document.createElement('td');
                    td.textContent = value;
                    if (col === 1) {
                        td.className = 'team-cell';
                        const tag = tiedFirst ? 'Tied 1st' : row.withdrawn ? 'Withdrawn' : '';
                        if (tag) {
                            const span = document.createElement('span');
                            span.className = 'standings-tag';
                            span.textContent = tag;
                            td.appendChild(span);
                        }
                    }
                    tr.appendChild(td);
                });
            table.appendChild(tr);
        });
        box.appendChild(table);
        setShown(containerId, true);
    }

    // ------------------------------------------------------------ events

    // Every broadcast carries tournament_id; ignore other tournaments' events
    function isOtherTournament(data) {
        return data && data.tournament_id != null && Number(data.tournament_id) !== tournamentId;
    }

    socket.on('display_update', function (data) {
        // Only this tournament's display state (always carries tournament_id)
        if (!data || Number(data.tournament_id) !== tournamentId) return;
        console.log('Display update received:', data);
        noteController();
        if (data.mode === 'countdown') {
            dropLoadsInFlight();
            updateDisplay(data, { modeChange: true });
        } else if (data.mode && ['scoreboard', 'winner', 'waiting'].indexOf(data.mode) === -1) {
            // For simple modes (message, bracket), use direct data
            dropLoadsInFlight();
            updateDisplay(data);
        } else {
            // Modes that need the full state (or legacy payloads): fetch it
            loadDisplayState();
        }
    });

    socket.on('score_update', function (data) {
        if (isOtherTournament(data)) return;
        if (data.tournament_id != null) noteController();
        if (data.match_id !== currentMatchId) {
            // A match in this tournament changed that we aren't showing (an
            // admin correcting an old result, or our view is stale): resync
            // quietly, which redraws only if what this screen shows changed,
            // and never over a running 3-2-1 or a result announcement
            if (data.tournament_id != null) resyncInBackground();
            return;
        }
        {
            const score1 = el('team1-score');
            const score2 = el('team2-score');
            const oldScore1 = parseInt(score1.textContent);
            const oldScore2 = parseInt(score2.textContent);

            // Check which team scored (a side swap moves scores, nobody scored)
            if (data.swap) {
                score1.textContent = data.team1_score;
                score2.textContent = data.team2_score;
                // Loads sent before the swap have the old sides: drop them
                // (current_match_changed follows and loads the new sides)
                lastLiveScore = null;
                scoreEpoch++;
                dropLoadsInFlight();
                return;
            }
            lastLiveScore = { match_id: data.match_id, team1_score: data.team1_score,
                team2_score: data.team2_score };
            scoreEpoch++;
            if (data.team1_score > oldScore1) {
                score1.classList.add('score-changed');
                setTimeout(() => score1.classList.remove('score-changed'), 300);
                celebrateScore('team1');
            }
            if (data.team2_score > oldScore2) {
                score2.classList.add('score-changed');
                setTimeout(() => score2.classList.remove('score-changed'), 300);
                celebrateScore('team2');
            }

            score1.textContent = data.team1_score;
            score2.textContent = data.team2_score;

            // Overtime: the first point that breaks the tie wins. Overtime
            // lasts until the result is saved (a point taken back makes it
            // level again, and the next point must prompt again).
            if (isOvertime && data.team1_score !== data.team2_score) {
                console.log('Overtime winner!');
                // Show celebration briefly then ask the iPad to confirm
                if (overtimePromptTimer) clearTimeout(overtimePromptTimer);
                overtimePromptTimer = setTimeout(() => {
                    overtimePromptTimer = null;
                    if (isOvertime) checkAndCompleteMatch(true);
                }, 2000);
            }
        }
    });

    // Something changed that may affect this screen, but it isn't about the
    // match shown: check quietly (only redraws when something changed)
    function resyncInBackground() {
        if (countdownRunning || matchWinnerShowing) return;
        loadDisplayState({ quiet: true });
    }

    socket.on('match_complete', function (data) {
        if (isOtherTournament(data)) return;
        console.log('Match complete:', data);
        noteController();
        if (data && data.correction) {
            // C15: an admin corrected a result. Nothing to announce: only
            // the standings and what is shown are refreshed, quietly.
            lastSignature = null;  // standings aren't in the signature
            resyncInBackground();
            return;
        }
        if (currentMatchId !== null && data.match_id != null && data.match_id !== currentMatchId) {
            // Another match's result (an old match finished from the match
            // list, an admin correction): the match shown and its clock go on
            resyncInBackground();
            return;
        }

        // The result is newer than any state load on its way, and a 3-2-1
        // still running (a forfeit right at the start) is over
        dropLoadsInFlight();
        cancelCountdown();
        // The match clock stops with the match, and its 'TIME!' or
        // 'OVERTIME' must not come back with the next match or an undo
        stopTimer();
        activeClockStart = null;
        resetTimerDisplay();

        // Show match winner announcement
        if (data.winner) {
            showMatchWinner(data.winner, data.next_match);
        } else if (data.next_match) {
            showWaitingWithNextMatch(data.next_match);
        } else {
            setTimeout(() => loadDisplayState(), 1000);
        }
        if (!data.next_match) {
            // Was that the final? Then crown the champion right away
            loadOutcome('match-winner');
        }
    });

    // Pending "go back to waiting screen" after a result; cancelled when the
    // operator moves on (countdown, new mode) so it can't hijack the next match
    let winnerScreenTimeout = null;
    function cancelWinnerScreenTimeout() {
        if (winnerScreenTimeout) {
            clearTimeout(winnerScreenTimeout);
            winnerScreenTimeout = null;
        }
    }

    // Show match winner announcement with next teams
    function showMatchWinner(winner, nextMatch) {
        cancelWinnerScreenTimeout();
        cancelCountdown();
        // From now on this screen is about the next match (its result may
        // come before this announcement is over); none left: any result counts
        currentMatchId = nextMatch && nextMatch.match_id != null ? nextMatch.match_id : null;
        // Update winner info
        setText('match-winner-name', winner.name);
        setText('match-winner-players', playersText(winner));

        // Update up next section
        const upNextSection = el('up-next-section');
        if (nextMatch && nextMatch.team1 && nextMatch.team2) {
            setText('up-next-team1', nextMatch.team1.name);
            setText('up-next-team2', nextMatch.team2.name);
            upNextSection.style.display = 'block';
        } else {
            upNextSection.style.display = 'none';
        }

        // Show match winner view
        showView('view-match-winner');
        hideLiveExtras();

        // After 10 seconds, transition to waiting screen
        winnerScreenTimeout = setTimeout(() => {
            winnerScreenTimeout = null;
            matchWinnerShowing = false;
            if (nextMatch) {
                showWaitingWithNextMatch(nextMatch);
                // ... and whatever changed meanwhile (another result, a mode)
                lastSignature = null;
                loadDisplayState({ quiet: true });
            } else {
                loadDisplayState();
            }
        }, 10000);
    }

    // Show waiting screen with next match info
    function showWaitingWithNextMatch(nextMatch) {
        cancelCountdown();
        // The match this screen is about now (its result is the next one shown)
        if (nextMatch.match_id != null) currentMatchId = nextMatch.match_id;
        [[nextMatch.team1, 'next-team1'], [nextMatch.team2, 'next-team2']].forEach(([team, key]) => {
            setText(key + '-name', team ? team.name : 'TBD');
            setText(key + '-players', playersText(team));
        });

        // Update round label if available
        setText('next-match-label', (nextMatch.round_label || (nextMatch.round ? 'Round ' + nextMatch.round : 'Next Match'))
            + (nextMatch.round_label || nextMatch.round ? ' - Next Match' : ''));

        setShown('next-match-preview', true);
        setShown('waiting-subtext', true);
        renderStandings('waiting-standings', [], 0);

        // Hide all views and show waiting
        showView('view-waiting');
        hideLiveExtras();
    }

    socket.on('start_countdown', function(data) {
        if (isOtherTournament(data)) return;
        console.log('Countdown started!', data);
        noteController();
        timerDuration = data.timer_duration || PAGE.timerDuration;
        isOvertime = false;
        // A new clock: forget the old one until the state below arrives
        clock.startedAt = null;
        clock.duration = timerDuration;
        // State loads sent before the start show the match as it was
        dropLoadsInFlight();
        startCountdown();
        const gen = countdownGen;
        const epoch = scoreEpoch;
        fetch('/api/display/state?tournament_id=' + tournamentId)
            .then(r => r.json())
            .then(state => {
                if (gen !== countdownGen) return;  // this 3-2-1 was called off
                keepLiveScores(state, epoch);
                if (state.current_match) updateMatch(state.current_match);
                if (state.timer_started_at) {
                    rememberClock(state);
                    activeClockStart = state.timer_started_at;
                }
            })
            .catch(err => console.log('Display state failed:', err));
    });

    socket.on('current_match_changed', function (data) {
        if (isOtherTournament(data)) return;
        loadDisplayState();
    });

    // The bracket was generated (Start Tournament) or changed (next Swiss
    // round, playoffs, admin edits): what this screen shows may be outdated
    socket.on('tournament_started', function (data) {
        if (isOtherTournament(data)) return;
        loadDisplayState();
    });

    socket.on('bracket_update', function (data) {
        if (isOtherTournament(data)) return;
        // Every result also sends this: let the match-winner screen and a
        // running countdown finish (they reload the state themselves)
        if (matchWinnerShowing || countdownRunning) return;
        loadDisplayState();
    });

    // An admin deleted this tournament
    socket.on('tournament_deleted', function (data) {
        if (!data || Number(data.tournament_id) !== tournamentId) return;
        tournamentGone();
    });

    // A team was renamed (or its players changed): show the new names
    socket.on('team_updated', function (data) {
        if (isOtherTournament(data) || !data || !data.team) return;
        const team = data.team;
        // At once where the team is on screen (also during a 3-2-1)...
        ['team1', 'team2'].forEach(key => {
            const nameEl = el(key + '-name');
            if (nameEl && nameEl.dataset && String(nameEl.dataset.teamId) === String(team.id)) {
                nameEl.textContent = team.name;
                setText(key + '-players', playersText(team));
                fitText(nameEl);
            }
        });
        // ... then everything else (next match, standings) from the server
        lastSignature = null;  // standings aren't in the signature: redraw
        resyncInBackground();
    });

    socket.on('refresh_display', function (data) {
        if (isOtherTournament(data)) return;
        location.reload();
    });

    // Listen for theme changes
    socket.on('theme_change', function (data) {
        if (isOtherTournament(data)) return;
        console.log('Theme change received:', data);
        if (data.theme_css) {
            applyThemeCSS(data.theme_css);
        }
    });

    // ------------------------------------------------------------ clock

    // Glitch bar animation
    let glitchInterval = null;
    const glitchBars = [];

    function initGlitchBars() {
        for (let i = 1; i <= 5; i++) {
            glitchBars.push(el('glitch-bar-' + i));
        }
    }

    function animateGlitchBar(bar, intensity) {
        // Random position, size, and animation
        const top = Math.random() * 100;
        const height = 2 + Math.random() * 6;
        const width = 20 + Math.random() * 80;
        const xOffset = Math.random() * (100 - width);
        const duration = 50 + Math.random() * 150;

        bar.style.top = top + '%';
        bar.style.height = height + 'px';
        bar.style.width = width + '%';
        bar.style.left = xOffset + '%';
        bar.style.opacity = (0.3 + Math.random() * 0.5) * intensity;

        // Quick flash animation
        setTimeout(() => {
            bar.style.opacity = 0;
        }, duration);
    }

    function updateGlitch(progressPercent) {
        const glitchContainer = el('glitch-container');
        const edgeCorruption = el('edge-corruption');
        const staticNoise = el('static-noise');

        // Calculate what percent 10 seconds is of total duration
        const tenSecondPercent = (10 / timerDuration) * 100;

        if (progressPercent >= 100 || progressPercent <= 0) {
            glitchContainer.classList.remove('active');
            edgeCorruption.classList.remove('active');
            staticNoise.classList.remove('active');
            return;
        }

        // Edge corruption and static noise activate at 30% (warning phase)
        if (progressPercent <= 30) {
            edgeCorruption.classList.add('active');
            staticNoise.classList.add('active');
        } else {
            edgeCorruption.classList.remove('active');
            staticNoise.classList.remove('active');
        }

        // Glitch bars only activate in the last 10 seconds
        if (progressPercent <= tenSecondPercent) {
            glitchContainer.classList.add('active');
        } else {
            glitchContainer.classList.remove('active');
        }

        // Remove state classes
        glitchContainer.classList.remove('timer-warning', 'timer-danger', 'timer-finished');
        edgeCorruption.classList.remove('timer-warning', 'timer-danger', 'timer-finished');
        staticNoise.classList.remove('timer-warning', 'timer-danger', 'timer-finished');

        // Intensity increases as time runs out (0 to 1)
        const intensity = 1 - (progressPercent / 100);

        // Set color state for all layers
        if (progressPercent <= tenSecondPercent) {
            glitchContainer.classList.add('timer-danger');
            edgeCorruption.classList.add('timer-danger');
            staticNoise.classList.add('timer-danger');

            // Glitch bars only animate in the last 10 seconds
            glitchBars.forEach(bar => {
                if (Math.random() < intensity * 0.5) {
                    animateGlitchBar(bar, intensity);
                }
            });
        } else if (progressPercent <= 30) {
            glitchContainer.classList.add('timer-warning');
            edgeCorruption.classList.add('timer-warning');
            staticNoise.classList.add('timer-warning');
        }
    }

    // Format seconds to MM:SS
    function formatTime(seconds) {
        const mins = Math.floor(seconds / 60);
        const secs = seconds % 60;
        return mins + ':' + (secs < 10 ? '0' : '') + secs;
    }

    // Update timer display with warning colors and flashing
    function updateTimerDisplay() {
        const timerEl = el('match-timer');
        const timerProgress = el('timer-progress');
        const matchDisplay = el('match-display');
        const timerOverlay = el('timer-overlay');
        const glitchContainer = el('glitch-container');
        const edgeCorruption = el('edge-corruption');
        const staticNoise = el('static-noise');

        timerEl.textContent = formatTime(Math.max(0, timerRemaining));

        // Update progress bar width (percentage of time remaining)
        const progressPercent = Math.max(0, (timerRemaining / timerDuration) * 100);
        timerProgress.style.width = progressPercent + '%';

        // Update background timer progress (right to left)
        setStyleVar(matchDisplay, '--timer-progress', progressPercent + '%');

        // Update timer overlay - grows from right as time runs out
        timerOverlay.style.width = (100 - progressPercent) + '%';
        timerOverlay.classList.add('active');

        // Update glitch effect (handles all corruption layers)
        updateGlitch(progressPercent);

        // Remove all state classes
        timerEl.classList.remove('warning', 'danger', 'finished');
        timerProgress.classList.remove('warning', 'danger', 'finished');
        matchDisplay.classList.remove('scoreboard-flash', 'timer-warning', 'timer-danger', 'timer-finished');
        timerOverlay.classList.remove('timer-warning', 'timer-danger', 'timer-finished');

        if (timerRemaining <= 0) {
            timerEl.classList.add('finished');
            timerProgress.classList.add('finished');
            matchDisplay.classList.add('timer-finished');
            timerOverlay.classList.add('timer-finished');
            glitchContainer.classList.add('timer-finished');
            edgeCorruption.classList.add('timer-finished');
            staticNoise.classList.add('timer-finished');
            timerEl.textContent = "TIME!";
            // No flashing when time is up - just solid state
        } else if (timerRemaining <= 10) {
            timerEl.classList.add('danger');
            timerProgress.classList.add('danger');
            matchDisplay.classList.add('timer-danger');
            matchDisplay.classList.add('scoreboard-flash');
            timerOverlay.classList.add('timer-danger');
            // Speed up flashing as time runs out
            const flashSpeed = 0.2 + (timerRemaining / 10) * 0.8;
            setStyleVar(matchDisplay, '--flash-speed', flashSpeed + 's');
        } else if (timerRemaining <= 30) {
            timerEl.classList.add('warning');
            timerProgress.classList.add('warning');
            matchDisplay.classList.add('timer-warning');
            timerOverlay.classList.add('timer-warning');
        }
    }

    // Start the match timer
    function startTimer(remaining) {
        // Initialize glitch bars if needed
        if (glitchBars.length === 0) {
            initGlitchBars();
        }

        timerRemaining = (remaining > 0 && remaining < timerDuration) ? remaining : timerDuration;
        updateTimerDisplay();

        if (timerInterval) clearInterval(timerInterval);
        if (glitchInterval) clearInterval(glitchInterval);

        timerInterval = setInterval(() => {
            timerRemaining--;
            updateTimerDisplay();

            if (timerRemaining <= 0) {
                clearInterval(timerInterval);
                clearInterval(glitchInterval);
                timerInterval = null;
                glitchInterval = null;

                // Check scores to determine winner or overtime
                checkTimeEnd();
            }
        }, 1000);

        // Glitch animation runs more frequently for smoother effect
        glitchInterval = setInterval(() => {
            const progressPercent = (timerRemaining / timerDuration) * 100;
            updateGlitch(progressPercent);
        }, 100);
    }

    // Check what happens when time ends
    function checkTimeEnd() {
        if (scoresLevel()) {
            // Tie game - go to overtime (and tell the iPad: next point wins)
            startOvertime();
            emitWinnerPending(true);
        } else {
            // Someone won - ask the iPad to confirm
            checkAndCompleteMatch(false);
        }
    }

    // Start overtime mode
    function startOvertime() {
        isOvertime = true;
        const timerEl = el('match-timer');
        const timerProgress = el('timer-progress');
        const matchDisplay = el('match-display');
        const timerOverlay = el('timer-overlay');
        const glitchContainer = el('glitch-container');
        const edgeCorruption = el('edge-corruption');
        const staticNoise = el('static-noise');

        // Stop glitch animation
        if (glitchInterval) {
            clearInterval(glitchInterval);
            glitchInterval = null;
        }

        // Update display to show overtime
        timerEl.textContent = 'OVERTIME';
        timerEl.classList.remove('warning', 'danger', 'finished');
        timerEl.classList.add('overtime');
        timerProgress.classList.remove('warning', 'danger', 'finished');
        timerProgress.classList.add('overtime');

        // Hide all corruption effects during overtime
        timerOverlay.classList.remove('active', 'timer-warning', 'timer-danger');
        timerOverlay.classList.add('timer-finished');
        glitchContainer.classList.remove('active', 'timer-warning', 'timer-danger');
        glitchContainer.classList.add('timer-finished');
        edgeCorruption.classList.remove('active', 'timer-warning', 'timer-danger');
        edgeCorruption.classList.add('timer-finished');
        staticNoise.classList.remove('active', 'timer-warning', 'timer-danger');
        staticNoise.classList.add('timer-finished');

        // Keep the match display flashing orange
        matchDisplay.classList.add('scoreboard-flash');
        setStyleVar(matchDisplay, '--flash-speed', '1s');
    }

    // The clock ran out (or an overtime point was scored): the server checks
    // the clock and the scores and asks the iPad to confirm the winner. Who
    // won is decided on the server from the database, not by this screen.
    function emitWinnerPending(overtime) {
        if (!currentMatchId) return;
        const score1 = parseInt(el('team1-score').textContent);
        const score2 = parseInt(el('team2-score').textContent);
        const winnerId = score1 > score2 ? el('team1-name').dataset.teamId
            : score2 > score1 ? el('team2-name').dataset.teamId : null;
        socket.emit('winner_pending', {
            match_id: currentMatchId,
            team1_score: score1,
            team2_score: score2,
            winner_id: winnerId ? parseInt(winnerId) : null,
            is_overtime: !!overtime
        });
    }

    // Check and complete the match (called when there's a winner)
    function checkAndCompleteMatch(overtime) {
        if (scoresLevel()) {
            // Still tied, don't complete
            return;
        }
        emitWinnerPending(!!overtime);
    }

    // Stop the timer and hide all timer-related effects
    function stopTimer() {
        if (timerInterval) {
            clearInterval(timerInterval);
            timerInterval = null;
        }
        if (glitchInterval) {
            clearInterval(glitchInterval);
            glitchInterval = null;
        }
        isOvertime = false;

        const matchDisplay = el('match-display');
        const timerEl = el('match-timer');
        const timerProgress = el('timer-progress');
        const timerOverlay = el('timer-overlay');
        const glitchContainer = el('glitch-container');
        const edgeCorruption = el('edge-corruption');
        const staticNoise = el('static-noise');

        // Remove all timer state classes from display
        matchDisplay.classList.remove('scoreboard-flash', 'timer-warning', 'timer-danger', 'timer-finished');
        timerEl.classList.remove('overtime', 'warning', 'danger', 'finished');
        timerProgress.classList.remove('overtime', 'warning', 'danger', 'finished');

        // Hide timer overlay
        if (timerOverlay) {
            timerOverlay.classList.remove('active', 'timer-warning', 'timer-danger', 'timer-finished');
            timerOverlay.style.width = '0%';
        }

        // Hide all glitch effects
        if (glitchContainer) {
            glitchContainer.classList.remove('active', 'timer-warning', 'timer-danger', 'timer-finished');
        }
        if (edgeCorruption) {
            edgeCorruption.classList.remove('active', 'timer-warning', 'timer-danger', 'timer-finished');
        }
        if (staticNoise) {
            staticNoise.classList.remove('active', 'timer-warning', 'timer-danger', 'timer-finished');
        }

        // Reset glitch bars
        glitchBars.forEach(bar => {
            if (bar) {
                bar.style.opacity = '0';
            }
        });
    }

    function showCountdownNumber(count) {
        const countdownNumber = el('countdown-number');
        countdownNumber.textContent = count > 0 ? count : 'GO!';
        countdownNumber.className = '';
        void countdownNumber.offsetWidth; // Force reflow
        countdownNumber.className = count > 0 ? 'countdown-number' : 'countdown-go';
    }

    // Countdown animation. `lead`: seconds until the match clock starts
    // (a screen that joins during the 3-2-1 plays only the rest of it).
    function startCountdown(lead) {
        cancelWinnerScreenTimeout();
        stopTimer();
        cancelCountdown();
        countdownRunning = true;
        const gen = ++countdownGen;

        // Hide all views and show countdown
        showView('view-countdown');
        hideLiveExtras();

        let count = (typeof lead === 'number') ? Math.max(0, Math.min(3, Math.ceil(lead) - 1)) : 3;
        showCountdownNumber(count);

        countdownInterval = setInterval(() => {
            count--;
            if (count >= 0) {
                showCountdownNumber(count);
            } else {
                // Transition to scoreboard
                clearInterval(countdownInterval);
                countdownInterval = null;
                transitionToScoreboard(gen);
            }
        }, 1000);
    }

    // Stop a running 3-2-1 (a result, an undo or another mode came first):
    // its end must not switch to the scoreboard or start a clock
    function cancelCountdown() {
        if (!countdownRunning && !countdownInterval) return;
        if (countdownInterval) clearInterval(countdownInterval);
        countdownInterval = null;
        countdownRunning = false;
        countdownGen++;
        // Its match clock never started on this screen: the scoreboard,
        // when it comes back, starts it from the server's clock
        activeClockStart = null;
        const overlay = el('transition-overlay');
        if (overlay && overlay.classList) overlay.classList.remove('active');
    }

    // Smooth transition from countdown to scoreboard. `gen`: the 3-2-1 that
    // ended; nothing happens if it was called off meanwhile.
    function transitionToScoreboard(gen) {
        if (gen !== countdownGen) return;
        const overlay = el('transition-overlay');
        const matchDisplay = el('match-display');

        // Flash overlay
        overlay.classList.add('active');

        setTimeout(() => {
            if (gen !== countdownGen) return;  // called off during the flash
            countdownRunning = false;
            // Switch to scoreboard
            showView('view-scoreboard');
            el('live-badge').style.display = 'block';

            // Add entrance animation
            matchDisplay.classList.add('scoreboard-entrance');

            // Fade out overlay
            overlay.classList.remove('active');

            // Start the match timer (from the server's clock when known)
            if (clock.duration) timerDuration = clock.duration;
            const remaining = clockRemaining();
            startTimer(remaining);
            // The server's clock never reached this screen: ask for it (a
            // clock the server has stopped meanwhile stops here too)
            if (remaining === null) loadDisplayState();

            // Clean up
            setTimeout(() => {
                matchDisplay.classList.remove('scoreboard-entrance');
            }, 800);

            // Update server state to scoreboard
            reportScoreboard();
        }, 300);
    }

    // ------------------------------------------------------------ effects

    // Mini celebration when a team scores
    function celebrateScore(team) {
        const container = el('celebration-container');
        const teamSection = document.querySelector(`.${team === 'team1' ? 'team-1' : 'team-2'}`);
        const color = team === 'team1' ? '#4dabf7' : '#ff6b6b';

        // Flash the team section
        if (teamSection) {
            teamSection.classList.add('team-flash');
            setTimeout(() => teamSection.classList.remove('team-flash'), 500);
        }

        // Create burst particles
        const rect = teamSection ? teamSection.getBoundingClientRect() : { left: window.innerWidth / 2, top: window.innerHeight / 2, width: 100, height: 100 };
        const centerX = rect.left + rect.width / 2;
        const centerY = rect.top + rect.height / 2;

        // Add "+1" text
        const goalText = document.createElement('div');
        goalText.className = 'score-burst';
        goalText.textContent = '+1';
        goalText.style.color = color;
        goalText.style.left = `${centerX - 30}px`;
        goalText.style.top = `${centerY}px`;
        container.appendChild(goalText);

        // Create small burst particles
        for (let i = 0; i < 12; i++) {
            const particle = document.createElement('div');
            const angle = (i / 12) * Math.PI * 2;
            const distance = 80 + Math.random() * 40;

            particle.style.cssText = `
                position: absolute;
                width: 8px;
                height: 8px;
                background: ${color};
                border-radius: 50%;
                left: ${centerX}px;
                top: ${centerY}px;
                opacity: 1;
                animation: particleBurst 0.6s ease-out forwards;
                --tx: ${Math.cos(angle) * distance}px;
                --ty: ${Math.sin(angle) * distance}px;
            `;
            container.appendChild(particle);
        }

        // Add particle animation if not exists
        if (!el('particle-style')) {
            const style = document.createElement('style');
            style.id = 'particle-style';
            style.textContent = `
                @keyframes particleBurst {
                    0% { transform: translate(0, 0) scale(1); opacity: 1; }
                    100% { transform: translate(var(--tx), var(--ty)) scale(0); opacity: 0; }
                }
            `;
            document.head.appendChild(style);
        }

        // Clean up after animation
        setTimeout(() => {
            container.innerHTML = '';
        }, 1000);
    }

    // Confetti effect for winner
    function createConfetti() {
        const container = el('confetti');
        container.innerHTML = '';
        const colors = ['#ff6b00', '#ffd700', '#ff6b6b', '#4dabf7', '#69db7c'];

        for (let i = 0; i < 100; i++) {
            const confetti = document.createElement('div');
            confetti.style.cssText = `
                position: absolute;
                width: 10px;
                height: 10px;
                background: ${colors[Math.floor(Math.random() * colors.length)]};
                left: ${Math.random() * 100}%;
                top: -20px;
                animation: fall ${2 + Math.random() * 3}s linear infinite;
                animation-delay: ${Math.random() * 2}s;
            `;
            container.appendChild(confetti);
        }

        // Add CSS animation
        if (!el('confetti-style')) {
            const style = document.createElement('style');
            style.id = 'confetti-style';
            style.textContent = `
                @keyframes fall {
                    to {
                        transform: translateY(100vh) rotate(720deg);
                    }
                }
            `;
            document.head.appendChild(style);
        }
    }

    // Load initial state on page load
    loadDisplayState();
