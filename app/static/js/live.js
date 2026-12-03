const PAGE = JSON.parse(document.getElementById('page-config').textContent);
    const tournamentId = PAGE.tournamentId;
    const tvCode = PAGE.tvCode;
    const socket = io();
    let currentMatchId = null;
    let isControllerConnected = false;

    // Timer variables
    let timerDuration = PAGE.timerDuration;
    let timerRemaining = timerDuration;
    let timerInterval = null;
    let isOvertime = false;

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

    // Connect to socket
    socket.on('connect', function () {
        socket.emit('join_tournament', { tournament_id: tournamentId });

        // Join TV-specific room for targeted control
        if (tvCode) {
            socket.emit('join_tv', { code: tvCode });
            // Send initial heartbeat
            sendHeartbeat();
        }

        console.log('TV Display connected, code:', tvCode);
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

    // Send heartbeat every 30 seconds
    setInterval(sendHeartbeat, 30000);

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
            updatePairingStatus(true);
            goFullscreen();
        }
    });

    // Listen for controller disconnected event
    socket.on('controller_disconnected', function (data) {
        console.log('Controller disconnected:', data);
        if (data.code === tvCode) {
            updatePairingStatus(false);
        }
    });

    // A controller sent this screen a device command: it is paired. What the
    // screen shows comes only from its tournament's display_update.
    socket.on('tv_control', function (data) {
        if (data.code === tvCode) {
            updatePairingStatus(true);
        }
    });

    // This screen was assigned to another tournament: follow it
    socket.on('redirect_to_live', function (data) {
        if (data.code === tvCode && data.url && Number(data.tournament_id) !== tournamentId) {
            window.location.href = data.url;
        }
    });

    // Update pairing badge status
    function updatePairingStatus(connected) {
        isControllerConnected = connected;
        const badgeEl = document.getElementById('tv-pairing-badge');
        const statusEl = document.getElementById('pairing-status');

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
                statusEl.innerHTML = '<div class="status-dot"></div><span>Waiting for controller</span>';
            }
        }
    }

    // Load initial state
    function loadDisplayState() {
        fetch('/api/display/state?tournament_id=' + tournamentId)
            .then(r => r.json().then(data => ({ ok: r.ok, data })))
            .then(({ ok, data }) => {
                // e.g. the tournament was deleted: show the waiting screen, not a blank one
                if (!ok) data = { mode: 'waiting' };
                updateDisplay(data);
                // Apply theme if present
                if (data.theme_css) {
                    applyThemeCSS(data.theme_css);
                }
            });
    }

    // Apply theme CSS to the page
    function applyThemeCSS(css) {
        let styleEl = document.getElementById('dynamic-theme');
        if (!styleEl) {
            styleEl = document.createElement('style');
            styleEl.id = 'dynamic-theme';
            document.head.appendChild(styleEl);
        }
        styleEl.textContent = css;

        // Add or remove matrix rain effect for hacker theme
        let matrixRain = document.getElementById('matrix-rain');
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

    // Update display based on state
    function updateDisplay(state) {
        cancelWinnerScreenTimeout();
        // Apply theme if present
        if (state.theme_css) {
            applyThemeCSS(state.theme_css);
        }

        // Hide all views
        document.querySelectorAll('.view').forEach(v => v.classList.remove('active'));

        // Show the appropriate view
        const viewId = 'view-' + state.mode;
        const view = document.getElementById(viewId);
        if (view) {
            view.classList.add('active');
        }

        // Update live badge visibility
        document.getElementById('live-badge').style.display =
            (state.mode === 'scoreboard') ? 'block' : 'none';

        // Update view-specific content
        if (state.mode === 'message' && state.custom_message) {
            document.getElementById('message-text').textContent = state.custom_message;
        }

        if (state.mode === 'winner' && state.winner_team) {
            document.getElementById('winner-name').textContent = state.winner_team.name;
            document.getElementById('winner-players').textContent =
                state.winner_team.player1 + ' & ' + state.winner_team.player2;
            createConfetti();
        }

        if (state.mode === 'scoreboard' && state.current_match) {
            updateMatch(state.current_match);
            // Show "Playing Next" indicator if there's a next match and it's not finals
            updatePlayingNext(state.next_match);
        } else {
            // Hide Playing Next when not in scoreboard mode
            document.getElementById('playing-next-indicator').classList.remove('visible');
        }

        // Show next match info in waiting mode
        if (state.mode === 'waiting') {
            if (state.next_match) {
                showWaitingWithNextMatch(state.next_match);
            } else {
                // Nothing left to play: don't keep advertising the last match
                ['next-team1-name', 'next-team2-name'].forEach(id => document.getElementById(id).textContent = '—');
                ['next-team1-players', 'next-team2-players'].forEach(id => document.getElementById(id).textContent = '');
                document.getElementById('next-match-label').textContent = 'All matches complete';
            }
        }

        // Resume a running match clock (e.g. after this monitor was reloaded)
        if (state.mode === 'scoreboard' && state.timer_started_at && state.timer_duration && !timerInterval && !isOvertime) {
            const elapsed = (Date.parse(state.server_time) - Date.parse(state.timer_started_at)) / 1000;
            const remaining = Math.round(state.timer_duration - elapsed);
            if (elapsed >= 0 && remaining > 0) {
                timerDuration = state.timer_duration;
                startTimer(remaining);
            }
        }
    }

    // Update match display
    function updateMatch(match) {
        currentMatchId = match.id;

        if (match.team1) {
            document.getElementById('team1-name').textContent = match.team1.name;
            document.getElementById('team1-name').dataset.teamId = match.team1.id;
            document.getElementById('team1-players').textContent =
                match.team1.player1 + ' & ' + match.team1.player2;
        }
        if (match.team2) {
            document.getElementById('team2-name').textContent = match.team2.name;
            document.getElementById('team2-name').dataset.teamId = match.team2.id;
            document.getElementById('team2-players').textContent =
                match.team2.player1 + ' & ' + match.team2.player2;
        }

        document.getElementById('team1-score').textContent = match.team1_score;
        document.getElementById('team2-score').textContent = match.team2_score;
    }

    // Update "Playing Next" indicator
    function updatePlayingNext(nextMatch) {
        const indicator = document.getElementById('playing-next-indicator');

        // Hide if no next match or if the current match IS the finals
        if (!nextMatch || !nextMatch.team1 || !nextMatch.team2) {
            indicator.classList.remove('visible');
            return;
        }

        // Show the indicator with next match teams
        document.getElementById('playing-next-team1').textContent = nextMatch.team1.name;
        document.getElementById('playing-next-team2').textContent = nextMatch.team2.name;
        indicator.classList.add('visible');
    }

    // Socket event handlers
    // Every broadcast carries tournament_id; ignore other tournaments' events
    function isOtherTournament(data) {
        return data && data.tournament_id != null && Number(data.tournament_id) !== tournamentId;
    }

    socket.on('display_update', function (data) {
        // Only this tournament's display state (always carries tournament_id)
        if (!data || Number(data.tournament_id) !== tournamentId) return;
        console.log('Display update received:', data);
        if (data.mode) {
            // For modes that need extra data (scoreboard, winner), fetch from API
            if (data.mode === 'scoreboard' || data.mode === 'winner' || data.mode === 'waiting') {
                loadDisplayState();
            } else {
                // For simple modes (message, tournament, break), use direct data
                updateDisplay(data);
            }
        } else {
            // Otherwise fetch from API (legacy behavior)
            loadDisplayState();
        }
    });

    socket.on('score_update', function (data) {
        if (isOtherTournament(data)) return;
        if (data.match_id !== currentMatchId) {
            // A match in this tournament changed that we aren't showing:
            // our view is stale (e.g. loaded before the match started), resync.
            if (data.tournament_id != null) loadDisplayState();
            return;
        }
        {
            const score1 = document.getElementById('team1-score');
            const score2 = document.getElementById('team2-score');
            const oldScore1 = parseInt(score1.textContent);
            const oldScore2 = parseInt(score2.textContent);

            // Check which team scored (a side swap moves scores, nobody scored)
            if (data.swap) {
                score1.textContent = data.team1_score;
                score2.textContent = data.team2_score;
                return;
            }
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

            // Check for overtime winner - if in overtime and someone scores to take the lead
            if (isOvertime && data.team1_score !== data.team2_score) {
                console.log('Overtime winner!');
                isOvertime = false;
                // Determine winner and trigger auto-complete
                const winnerId = data.team1_score > data.team2_score ?
                    document.getElementById('team1-name').dataset.teamId :
                    document.getElementById('team2-name').dataset.teamId;
                // Show celebration briefly then complete
                setTimeout(() => {
                    checkAndCompleteMatch();
                }, 2000);
            }
        }
    });

    socket.on('match_complete', function (data) {
        if (isOtherTournament(data)) return;
        console.log('Match complete:', data);

        // Stop any running timer
        stopTimer();

        // Show match winner announcement
        if (data.winner) {
            showMatchWinner(data.winner, data.next_match);
        } else if (data.next_match) {
            showWaitingWithNextMatch(data.next_match);
        } else {
            // No more matches - reload state (might show tournament winner)
            setTimeout(() => loadDisplayState(), 1000);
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
        // Update winner info
        document.getElementById('match-winner-name').textContent = winner.name;
        document.getElementById('match-winner-players').textContent =
            winner.player1 + ' & ' + winner.player2;

        // Update up next section
        const upNextSection = document.getElementById('up-next-section');
        if (nextMatch && nextMatch.team1 && nextMatch.team2) {
            document.getElementById('up-next-team1').textContent = nextMatch.team1.name;
            document.getElementById('up-next-team2').textContent = nextMatch.team2.name;
            upNextSection.style.display = 'block';
        } else {
            upNextSection.style.display = 'none';
        }

        // Show match winner view
        document.querySelectorAll('.view').forEach(v => v.classList.remove('active'));
        document.getElementById('view-match-winner').classList.add('active');
        document.getElementById('live-badge').style.display = 'none';
        document.getElementById('playing-next-indicator').classList.remove('visible');

        // After 10 seconds, transition to waiting screen
        winnerScreenTimeout = setTimeout(() => {
            winnerScreenTimeout = null;
            if (nextMatch) {
                showWaitingWithNextMatch(nextMatch);
            } else {
                loadDisplayState();
            }
        }, 10000);
    }

    // Show waiting screen with next match info
    function showWaitingWithNextMatch(nextMatch) {
        // Update next match team info
        if (nextMatch.team1) {
            document.getElementById('next-team1-name').textContent = nextMatch.team1.name;
            document.getElementById('next-team1-players').textContent =
                nextMatch.team1.player1 + ' & ' + nextMatch.team1.player2;
        } else {
            document.getElementById('next-team1-name').textContent = 'TBD';
            document.getElementById('next-team1-players').textContent = '-';
        }

        if (nextMatch.team2) {
            document.getElementById('next-team2-name').textContent = nextMatch.team2.name;
            document.getElementById('next-team2-players').textContent =
                nextMatch.team2.player1 + ' & ' + nextMatch.team2.player2;
        } else {
            document.getElementById('next-team2-name').textContent = 'TBD';
            document.getElementById('next-team2-players').textContent = '-';
        }

        // Update round label if available
        if (nextMatch.round_label || nextMatch.round) {
            document.getElementById('next-match-label').textContent =
                (nextMatch.round_label || ('Round ' + nextMatch.round)) + ' - Next Match';
        }

        // Hide all views and show waiting
        document.querySelectorAll('.view').forEach(v => v.classList.remove('active'));
        document.getElementById('view-waiting').classList.add('active');
        document.getElementById('live-badge').style.display = 'none';
    }

    socket.on('start_countdown', function(data) {
        if (isOtherTournament(data)) return;
        console.log('Countdown started!', data);
        timerDuration = data.timer_duration || PAGE.timerDuration;
        isOvertime = false;
        startCountdown();
        fetch('/api/display/state?tournament_id=' + tournamentId)
            .then(r => r.json())
            .then(state => { if (state.current_match) updateMatch(state.current_match); });
    });

    socket.on('current_match_changed', function (data) {
        if (isOtherTournament(data)) return;
        loadDisplayState();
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

    // Glitch bar animation
    let glitchInterval = null;
    const glitchBars = [];

    function initGlitchBars() {
        for (let i = 1; i <= 5; i++) {
            glitchBars.push(document.getElementById('glitch-bar-' + i));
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
        const glitchContainer = document.getElementById('glitch-container');
        const edgeCorruption = document.getElementById('edge-corruption');
        const staticNoise = document.getElementById('static-noise');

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
        const timerEl = document.getElementById('match-timer');
        const timerProgress = document.getElementById('timer-progress');
        const matchDisplay = document.getElementById('match-display');
        const timerOverlay = document.getElementById('timer-overlay');
        const glitchContainer = document.getElementById('glitch-container');
        const edgeCorruption = document.getElementById('edge-corruption');
        const staticNoise = document.getElementById('static-noise');

        timerEl.textContent = formatTime(timerRemaining);

        // Update progress bar width (percentage of time remaining)
        const progressPercent = (timerRemaining / timerDuration) * 100;
        timerProgress.style.width = progressPercent + '%';

        // Update background timer progress (right to left)
        matchDisplay.style.setProperty('--timer-progress', progressPercent + '%');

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
            matchDisplay.style.setProperty('--flash-speed', flashSpeed + 's');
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
        const score1 = parseInt(document.getElementById('team1-score').textContent);
        const score2 = parseInt(document.getElementById('team2-score').textContent);

        if (score1 === score2) {
            // Tie game - go to overtime
            startOvertime();
        } else {
            // Someone won - auto complete the match
            checkAndCompleteMatch();
        }
    }

    // Start overtime mode
    function startOvertime() {
        isOvertime = true;
        const timerEl = document.getElementById('match-timer');
        const timerProgress = document.getElementById('timer-progress');
        const matchDisplay = document.getElementById('match-display');
        const timerOverlay = document.getElementById('timer-overlay');
        const glitchContainer = document.getElementById('glitch-container');
        const edgeCorruption = document.getElementById('edge-corruption');
        const staticNoise = document.getElementById('static-noise');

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
        matchDisplay.style.setProperty('--flash-speed', '1s');
    }

    // Check and complete the match (called when there's a winner)
    function checkAndCompleteMatch() {
        const score1 = parseInt(document.getElementById('team1-score').textContent);
        const score2 = parseInt(document.getElementById('team2-score').textContent);

        if (score1 === score2) {
            // Still tied, don't complete
            return;
        }

        // Emit pending winner event - iPad must confirm
        const winnerId = score1 > score2 ?
            document.getElementById('team1-name').dataset.teamId :
            document.getElementById('team2-name').dataset.teamId;
        const winnerName = score1 > score2 ?
            document.getElementById('team1-name').textContent :
            document.getElementById('team2-name').textContent;

        socket.emit('winner_pending', {
            match_id: currentMatchId,
            team1_score: score1,
            team2_score: score2,
            winner_id: parseInt(winnerId),
            winner_name: winnerName,
            is_overtime: isOvertime
        });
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

        const matchDisplay = document.getElementById('match-display');
        const timerEl = document.getElementById('match-timer');
        const timerProgress = document.getElementById('timer-progress');
        const timerOverlay = document.getElementById('timer-overlay');
        const glitchContainer = document.getElementById('glitch-container');
        const edgeCorruption = document.getElementById('edge-corruption');
        const staticNoise = document.getElementById('static-noise');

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

    // Countdown animation
    function startCountdown() {
        cancelWinnerScreenTimeout();
        const countdownView = document.getElementById('view-countdown');
        const countdownNumber = document.getElementById('countdown-number');

        // Hide all views and show countdown
        document.querySelectorAll('.view').forEach(v => v.classList.remove('active'));
        document.getElementById('live-badge').style.display = 'none';
        countdownView.classList.add('active');

        let count = 3;

        // Show initial number
        countdownNumber.textContent = count;
        countdownNumber.className = '';
        void countdownNumber.offsetWidth; // Force reflow
        countdownNumber.className = 'countdown-number';

        const countInterval = setInterval(() => {
            count--;

            if (count > 0) {
                // Show next number with fresh animation
                countdownNumber.textContent = count;
                countdownNumber.className = '';
                void countdownNumber.offsetWidth; // Force reflow
                countdownNumber.className = 'countdown-number';
            } else if (count === 0) {
                // Show GO!
                countdownNumber.textContent = 'GO!';
                countdownNumber.className = '';
                void countdownNumber.offsetWidth; // Force reflow
                countdownNumber.className = 'countdown-go';
            } else {
                // Transition to scoreboard
                clearInterval(countInterval);
                transitionToScoreboard();
            }
        }, 1000);
    }

    // Smooth transition from countdown to scoreboard
    function transitionToScoreboard() {
        const overlay = document.getElementById('transition-overlay');
        const scoreboardView = document.getElementById('view-scoreboard');
        const matchDisplay = document.getElementById('match-display');

        // Flash overlay
        overlay.classList.add('active');

        setTimeout(() => {
            // Switch to scoreboard
            document.querySelectorAll('.view').forEach(v => v.classList.remove('active'));
            scoreboardView.classList.add('active');
            document.getElementById('live-badge').style.display = 'block';

            // Add entrance animation
            matchDisplay.classList.add('scoreboard-entrance');

            // Fade out overlay
            overlay.classList.remove('active');

            // Start the match timer
            startTimer();

            // Clean up
            setTimeout(() => {
                matchDisplay.classList.remove('scoreboard-entrance');
            }, 800);

            // Update server state to scoreboard
            fetch('/api/display/mode', {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({ mode: 'scoreboard', tournament_id: tournamentId })
            });
        }, 300);
    }

    // Mini celebration when a team scores
    function celebrateScore(team) {
        const container = document.getElementById('celebration-container');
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
        if (!document.getElementById('particle-style')) {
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
        const container = document.getElementById('confetti');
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
        if (!document.getElementById('confetti-style')) {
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
