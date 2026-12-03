    const PAGE = JSON.parse(document.getElementById('page-config').textContent);
    const tournamentId = PAGE.tournamentId;
    const socket = io();
    const serverTVCode = PAGE.serverTVCode;

    let currentMatchId = PAGE.currentMatchId;
    let team1Id = PAGE.team1Id;
    let team2Id = PAGE.team2Id;
    let team1Name = PAGE.team1Name;
    let team2Name = PAGE.team2Name;
    let team1Score = PAGE.team1Score;
    let team2Score = PAGE.team2Score;
    let currentMode = 'scoreboard';
    let pendingWinner = null;

    // Connected TVs (stored in localStorage for persistence)
    let connectedTVs = JSON.parse(localStorage.getItem('connectedTVs_' + tournamentId) || '[]');

    // Add server TV code if not already in list
    if (serverTVCode && !connectedTVs.includes(serverTVCode)) {
        connectedTVs.push(serverTVCode);
        localStorage.setItem('connectedTVs_' + tournamentId, JSON.stringify(connectedTVs));
    }

    // Initialize TV list on page load
    function initTVList() {
        // First fetch active TVs for this tournament from server
        fetchActiveTVs().then(() => {
            // Then validate which connected TVs are still active
            return validateConnectedTVs();
        }).then(() => {
            updateTVListDisplay();
            pingTVs();
        });
    }

    // Tell the paired screens a controller is active (hides their pairing
    // badge). Carries no display state: screens follow their tournament.
    function pingTVs() {
        connectedTVs.forEach(code => {
            socket.emit('controller_ping', { code: code });
        });
    }

    // A screen just assigned from the landing page reloads into the live page;
    // ping it once it is there so its badge hides.
    function pingTVsAfterAssign() {
        setTimeout(pingTVs, 3000);
    }

    // Fetch active TVs for this tournament from server
    function fetchActiveTVs() {
        return fetch('/api/tv/sessions?tournament_id=' + tournamentId)
            .then(r => {
                if (!r.ok) {
                    throw new Error('Failed to fetch TV sessions: ' + r.status);
                }
                return r.json();
            })
            .then(sessions => {
                // Filter to TVs for this tournament that we haven't already added
                sessions.forEach(tv => {
                    if (tv.tournament_id === tournamentId && tv.is_active && !connectedTVs.includes(tv.code)) {
                        connectedTVs.push(tv.code);
                    }
                });
                localStorage.setItem('connectedTVs_' + tournamentId, JSON.stringify(connectedTVs));
                console.log('Active TVs for tournament:', connectedTVs);
            })
            .catch(err => {
                console.error('Error fetching active TVs:', err);
            });
    }

    // Discover and add all active TVs for this tournament
    function discoverTVs() {
        fetch('/api/tv/sessions?tournament_id=' + tournamentId)
            .then(r => {
                if (!r.ok) throw new Error('Failed to fetch');
                return r.json();
            })
            .then(sessions => {
                let added = 0;
                let newTVs = [];
                sessions.forEach(tv => {
                    if (tv.is_active && !connectedTVs.includes(tv.code)) {
                        connectedTVs.push(tv.code);
                        newTVs.push(tv.code);
                        added++;
                    }
                });
                localStorage.setItem('connectedTVs_' + tournamentId, JSON.stringify(connectedTVs));

                // Send each new TV the command to redirect to this tournament's live display
                newTVs.forEach(code => {
                    fetch('/api/tv/' + code + '/control', {
                        method: 'POST',
                        headers: { 'Content-Type': 'application/json' },
                        body: JSON.stringify({
                            connected: true,
                            tournament_id: tournamentId,
                            redirect_to_live: true
                        })
                    });
                });
                if (newTVs.length > 0) pingTVsAfterAssign();

                if (added > 0) {
                    updateTVListDisplay();
                    alert(`Discovered ${added} active TV(s)! They will now show this tournament.`);
                } else if (sessions.length === 0) {
                    alert('No active TVs found. Make sure a TV display is open.');
                } else {
                    alert('All active TVs are already connected.');
                }
            })
            .catch(err => {
                console.error('Error discovering TVs:', err);
                alert('Failed to discover TVs. Please try entering the code manually.');
            });
    }

    // Validate connected TVs against server - remove stale ones
    function validateConnectedTVs() {
        if (connectedTVs.length === 0) {
            return Promise.resolve();
        }

        return fetch('/api/tv/validate', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ codes: connectedTVs })
        })
            .then(r => {
                if (!r.ok) {
                    throw new Error('Validation request failed: ' + r.status);
                }
                return r.json();
            })
            .then(data => {
                if (data.inactive && data.inactive.length > 0) {
                    console.log('Auto-removing inactive TVs:', data.inactive);
                    // Auto-remove inactive TVs from localStorage
                    connectedTVs = connectedTVs.filter(code => !data.inactive.includes(code));
                    localStorage.setItem('connectedTVs_' + tournamentId, JSON.stringify(connectedTVs));

                    // Reset selection if selected TV is now inactive
                    if (selectedScreen !== 'all' && data.inactive.includes(selectedScreen)) {
                        selectedScreen = 'all';
                    }
                }
            })
            .catch(err => {
                console.error('Error validating TVs:', err);
            });
    }

    // Periodically validate and remove inactive TVs (every 30 seconds)
    setInterval(() => {
        fetchActiveTVs().then(() => {
            return validateConnectedTVs();
        }).then(() => {
            updateTVListDisplay();
        });
    }, 30000);

    function addTV() {
        const input = document.getElementById('tv-code-input');
        const code = input.value.toUpperCase().trim();

        if (code.length !== 6) {
            alert('Please enter a 6-character TV code');
            return;
        }

        if (connectedTVs.includes(code)) {
            alert('This TV is already connected');
            return;
        }

        // Verify TV exists and add it
        fetch('/api/tv/' + code + '/state')
            .then(r => {
                if (!r.ok) throw new Error('Invalid code');
                return r.json();
            })
            .then(data => {
                connectedTVs.push(code);
                localStorage.setItem('connectedTVs_' + tournamentId, JSON.stringify(connectedTVs));
                updateTVListDisplay();
                input.value = '';

                // Pair TV with this tournament and tell it to show the live display
                fetch('/api/tv/' + code + '/control', {
                    method: 'POST',
                    headers: { 'Content-Type': 'application/json' },
                    body: JSON.stringify({
                        connected: true,
                        tournament_id: tournamentId,
                        redirect_to_live: true
                    })
                }).then(pingTVsAfterAssign);
            })
            .catch(err => {
                alert('Invalid TV code. Check the code on the TV screen.');
            });
    }

    function removeTV(code) {
        connectedTVs = connectedTVs.filter(c => c !== code);
        localStorage.setItem('connectedTVs_' + tournamentId, JSON.stringify(connectedTVs));
        updateTVListDisplay();
    }

    // Track which TVs are currently online
    let onlineTVs = new Set();

    function updateTVListDisplay() {
        const listEl = document.getElementById('tv-list');
        const noTVsEl = document.getElementById('no-tvs-message');

        if (connectedTVs.length === 0) {
            listEl.innerHTML = '';
            noTVsEl.style.display = 'block';
        } else {
            noTVsEl.style.display = 'none';
            listEl.innerHTML = connectedTVs.map(code => `
                <div class="tv-chip ${onlineTVs.has(code) ? '' : 'offline'}" data-code="${code}">
                    <span class="status-dot" title="${onlineTVs.has(code) ? 'Online' : 'Offline'}"></span>
                    <i class="bi bi-tv"></i>
                    <span class="tv-code">${code}</span>
                    <span class="remove-tv" onclick="removeTV('${code}')" title="Disconnect">
                        <i class="bi bi-x-circle"></i>
                    </span>
                </div>
            `).join('');
        }

        // Also update the screen selector dropdown
        updateScreenSelectorDropdown();

        // Check status of each TV
        checkTVStatuses();
    }

    // Check which TVs are online
    function checkTVStatuses() {
        if (connectedTVs.length === 0) return;

        fetch('/api/tv/validate', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ codes: connectedTVs })
        })
            .then(r => r.json())
            .then(data => {
                onlineTVs = new Set(data.active || []);
                const offlineCount = connectedTVs.length - onlineTVs.size;

                // Show/hide cleanup button based on offline count
                const cleanupBtn = document.getElementById('cleanup-btn');
                if (offlineCount > 0) {
                    cleanupBtn.style.display = 'inline-block';
                    cleanupBtn.title = `Remove ${offlineCount} offline TV${offlineCount > 1 ? 's' : ''}`;
                } else {
                    cleanupBtn.style.display = 'none';
                }

                // Update chip visuals
                document.querySelectorAll('.tv-chip').forEach(chip => {
                    const code = chip.dataset.code;
                    if (onlineTVs.has(code)) {
                        chip.classList.remove('offline');
                        chip.querySelector('.status-dot').title = 'Online';
                    } else {
                        chip.classList.add('offline');
                        chip.querySelector('.status-dot').title = 'Offline';
                    }
                });
                // Also update dropdown status indicators
                updateScreenSelectorDropdown();
            })
            .catch(err => console.error('Error checking TV status:', err));
    }

    // Remove all offline TVs
    function removeOfflineTVs() {
        const offlineTVs = connectedTVs.filter(code => !onlineTVs.has(code));
        if (offlineTVs.length === 0) return;

        connectedTVs = connectedTVs.filter(code => onlineTVs.has(code));
        localStorage.setItem('connectedTVs_' + tournamentId, JSON.stringify(connectedTVs));

        // Reset selection if needed
        if (selectedScreen !== 'all' && !connectedTVs.includes(selectedScreen)) {
            selectedScreen = 'all';
        }

        updateTVListDisplay();
        console.log('Removed offline TVs:', offlineTVs);
    }

    // Screen selection tracking
    let selectedScreen = 'all'; // 'all' or a specific TV code

    function updateScreenSelectorDropdown() {
        const menu = document.getElementById('screen-selector-menu');
        const noScreensOption = document.getElementById('no-screens-option');

        // Remove old TV options (keep "All Screens" and divider)
        const existingTVOptions = menu.querySelectorAll('.tv-screen-option');
        existingTVOptions.forEach(el => el.remove());

        if (connectedTVs.length === 0) {
            noScreensOption.style.display = 'block';
            // Reset to 'all' if no TVs
            selectedScreen = 'all';
            document.getElementById('selected-screen-label').textContent = 'Select';
        } else {
            noScreensOption.style.display = 'none';
            // Add each connected TV as an option with online status
            connectedTVs.forEach(code => {
                const isOnline = onlineTVs.has(code);
                const li = document.createElement('li');
                li.className = 'tv-screen-option';
                li.innerHTML = `<a class="dropdown-item ${selectedScreen === code ? 'active' : ''} ${isOnline ? '' : 'text-muted'}" href="#" onclick="selectScreen('${code}'); return false;">
                    <span class="status-dot-sm ${isOnline ? 'online' : 'offline'}"></span>
                    <i class="bi bi-tv me-1"></i>${code}
                    ${isOnline ? '' : '<small class="ms-1">(offline)</small>'}
                </a>`;
                menu.appendChild(li);
            });

            // Update the label based on selection
            updateScreenLabel();
        }
    }

    function selectScreen(screenId) {
        selectedScreen = screenId;

        // Update dropdown UI
        const menu = document.getElementById('screen-selector-menu');
        menu.querySelectorAll('.dropdown-item').forEach(item => {
            item.classList.remove('active');
        });

        // Find and activate the selected item
        if (screenId === 'all') {
            menu.querySelector('.dropdown-item').classList.add('active');
        } else {
            const tvOptions = menu.querySelectorAll('.tv-screen-option .dropdown-item');
            tvOptions.forEach(item => {
                if (item.textContent.trim() === screenId) {
                    item.classList.add('active');
                }
            });
        }

        updateScreenLabel();

        // Notify server if controlling all TVs
        if (screenId === 'all' && connectedTVs.length > 0) {
            fetch('/api/tv/pair-all', {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({ codes: connectedTVs })
            });
        }

        console.log('Selected screen:', screenId);
    }

    function updateScreenLabel() {
        const label = document.getElementById('selected-screen-label');
        if (selectedScreen === 'all') {
            label.textContent = connectedTVs.length > 0 ? 'All (' + connectedTVs.length + ')' : 'Select';
        } else {
            label.textContent = selectedScreen;
        }
    }

    // Initialize TV list
    initTVList();

    // Update win button labels
    if (PAGE.hasTeam1) {
    document.getElementById('win-btn-1').textContent = PAGE.team1Name + ' Wins';
    }
    if (PAGE.hasTeam2) {
    document.getElementById('win-btn-2').textContent = PAGE.team2Name + ' Wins';
    }

    // Socket connection
    socket.on('connect', function () {
        // page: the audit log labels this page's socket actions as 'ipad'
        socket.emit('join_tournament', { tournament_id: tournamentId, page: 'ipad' });
    });

    // Listen for winner pending event
    socket.on('winner_pending', function (data) {
        // Only this tournament's matches; several monitors send the same prompt
        if (data.tournament_id != null && Number(data.tournament_id) !== tournamentId) return;
        if (pendingWinner && pendingWinner.match_id === data.match_id) return;
        console.log('Winner pending:', data);
        pendingWinner = data;
        showWinnerConfirmation(data);
    });

    // Listen for score updates from TV or other sources
    socket.on('score_update', function (data) {
        if (data.match_id === currentMatchId) {
            team1Score = data.team1_score;
            team2Score = data.team2_score;
            document.getElementById('team1-score').textContent = team1Score;
            document.getElementById('team2-score').textContent = team2Score;
        }
    });

    // Listen for match completion
    socket.on('match_complete', function (data) {
        if (data.match_id === currentMatchId) {
            // Reload to get next match
            setTimeout(() => location.reload(), 2000);
        }
    });

    // Someone else (admin panel, API) changed this tournament's current match
    socket.on('current_match_changed', function (data) {
        if (Number(data.tournament_id) === tournamentId && data.match_id !== currentMatchId) {
            setTimeout(() => location.reload(), 300);
        }
    });

    // Load current display state
    fetch('/api/display/state?tournament_id=' + tournamentId)
        .then(r => r.json())
        .then(data => {
            currentMode = data.mode;
            updateModeButtons();
            document.getElementById('current-mode-badge').textContent = getModeLabel(data.mode);
        });

    function updateScore(team, delta) {
        if (!currentMatchId) {
            alert('No current match selected');
            return;
        }

        if (team === 1) {
            team1Score = Math.max(0, team1Score + delta);
            document.getElementById('team1-score').textContent = team1Score;
        } else {
            team2Score = Math.max(0, team2Score + delta);
            document.getElementById('team2-score').textContent = team2Score;
        }

        // Send update to server (will broadcast to TV)
        socket.emit('update_score', {
            match_id: currentMatchId,
            team1_score: team1Score,
            team2_score: team2Score
        });
    }

    function startCountdown() {
        if (!currentMatchId) {
            alert('No current match selected');
            return;
        }

        const minutes = parseInt(document.getElementById('timer-minutes').value) || 0;
        const seconds = parseInt(document.getElementById('timer-seconds').value) || 0;
        const timerDuration = minutes * 60 + seconds;

        fetch('/api/display/mode', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({
                mode: 'countdown',
                tournament_id: tournamentId
            })
        }).then(() => {
            socket.emit('start_countdown', {
                tournament_id: tournamentId,
                timer_duration: timerDuration
            });
            currentMode = 'scoreboard';
            updateModeButtons();
            document.getElementById('current-mode-badge').textContent = 'Live Scoreboard';
        });
    }

    async function switchSides() {
        if (!currentMatchId) return;

        if (!confirm('Switch teams (Red/Blue) and their scores?')) return;

        try {
            const response = await fetch(`/api/match/${currentMatchId}/swap-teams`, {
                method: 'POST',
                headers: {
                    'Content-Type': 'application/json'
                }
            });

            if (response.ok) {
                // Reload to reflect changes
                window.location.reload();
            } else {
                alert('Failed to switch sides');
            }
        } catch (error) {
            console.error('Error switching sides:', error);
            alert('Error switching sides');
        }
    }

    function declareWinner(team) {
        const winnerId = team === 1 ? team1Id : team2Id;
        const winnerName = team === 1 ?
            document.getElementById('team1-name').textContent :
            document.getElementById('team2-name').textContent;

        if (!winnerId) {
            alert('No team assigned');
            return;
        }

        pendingWinner = {
            match_id: currentMatchId,
            winner_id: winnerId,
            winner_name: winnerName,
            team1_score: team1Score,
            team2_score: team2Score,
            is_overtime: false
        };

        showWinnerConfirmation(pendingWinner);
    }

    function showWinnerConfirmation(data) {
        document.getElementById('confirm-winner-name').textContent = data.winner_name;
        document.getElementById('confirm-team1-score').textContent = data.team1_score;
        document.getElementById('confirm-team2-score').textContent = data.team2_score;
        document.getElementById('overtime-badge').style.display = data.is_overtime ? 'inline-block' : 'none';
        document.getElementById('confirm-overlay').classList.add('active');

        if (navigator.vibrate) {
            navigator.vibrate([200, 100, 200]);
        }
    }

    function confirmWinner() {
        if (!pendingWinner) return;

        fetch('/api/match/' + pendingWinner.match_id + '/complete', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ winner_id: pendingWinner.winner_id })
        }).then(() => {
            hideConfirmation();
            pendingWinner = null;
            // Reload to get next match
            setTimeout(() => location.reload(), 2000);
        });
    }

    function adjustScores() {
        hideConfirmation();
        pendingWinner = null;
        // Scores already visible, user can adjust
        setMode('scoreboard');
    }

    function cancelConfirmation() {
        hideConfirmation();
        setMode('scoreboard');
        pendingWinner = null;
    }

    function hideConfirmation() {
        document.getElementById('confirm-overlay').classList.remove('active');
    }

    function selectMatch(matchId) {
        fetch('/api/match/' + matchId + '/set-current', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' }
        }).then(() => {
            location.reload();
        });
    }

    function getModeLabel(mode) {
        const labels = {
            'scoreboard': 'Live Score',
            'bracket': 'Bracket',
            'winner': 'Winner',
            'message': 'Message',
            'waiting': 'Waiting',
            'countdown': 'Countdown'
        };
        return labels[mode] || mode;
    }

    // Track tournament state for smart suggestions
    let tournamentState = {
        hasCurrentMatch: false,
        currentMatchTeams: null,
        nextMatch: null,
        completedMatches: 0,
        totalMatches: 0
    };
    let suggestedMode = null;

    function updateModeButtons() {
        document.querySelectorAll('.mode-btn').forEach(btn => {
            btn.classList.remove('active', 'recommended');
            if (btn.dataset.mode === currentMode) {
                btn.classList.add('active');
            }
        });

        // Add recommendation highlight
        if (suggestedMode && suggestedMode !== currentMode) {
            const suggestedBtn = document.querySelector(`.mode-btn[data-mode="${suggestedMode}"]`);
            if (suggestedBtn) {
                suggestedBtn.classList.add('recommended');
            }
        }

        // Update scoreboard button state
        const scoreboardBtn = document.getElementById('mode-scoreboard');
        if (!currentMatchId) {
            scoreboardBtn.classList.add('disabled');
        } else {
            scoreboardBtn.classList.remove('disabled');
        }

        // Show/hide message panel
        document.getElementById('message-panel').classList.toggle('show', currentMode === 'message');
    }

    function updateModeInfo() {
        // Update scoreboard info
        const scoreboardInfo = document.getElementById('scoreboard-info');
        if (currentMatchId && team1Name && team2Name) {
            scoreboardInfo.textContent = `${team1Name} vs ${team2Name}`;
        } else {
            scoreboardInfo.textContent = 'No match selected';
        }

        // Fetch next match for waiting info
        fetch('/api/tournament/' + tournamentId + '/next-match')
            .then(r => r.json())
            .then(data => {
                const waitingInfo = document.getElementById('waiting-info');
                if (data.next_match) {
                    const t1 = data.next_match.team1 ? data.next_match.team1.name : 'TBD';
                    const t2 = data.next_match.team2 ? data.next_match.team2.name : 'TBD';
                    waitingInfo.textContent = `Next: ${t1} vs ${t2}`;
                    tournamentState.nextMatch = data.next_match;
                } else {
                    waitingInfo.textContent = 'No upcoming matches';
                    tournamentState.nextMatch = null;
                }
                updateSmartSuggestion();
            })
            .catch(() => {
                document.getElementById('waiting-info').textContent = 'Between matches';
            });

        // Update bracket info with match progress
        fetch('/api/tournament/' + tournamentId + '/stats')
            .then(r => r.json())
            .then(data => {
                const bracketInfo = document.getElementById('bracket-info');
                if (data.completed && data.total) {
                    bracketInfo.textContent = `${data.completed} / ${data.total} matches done`;
                    tournamentState.completedMatches = data.completed;
                    tournamentState.totalMatches = data.total;
                }
            })
            .catch(() => {
                document.getElementById('bracket-info').textContent = 'Full tournament view';
            });
    }

    function updateSmartSuggestion() {
        const suggestionEl = document.getElementById('smart-suggestion');
        const suggestionText = document.getElementById('suggestion-text');

        // Determine the best mode based on state
        if (!currentMatchId) {
            // No match selected
            if (tournamentState.nextMatch) {
                suggestedMode = 'waiting';
                suggestionText.textContent = 'Show waiting screen with next match preview';
                suggestionEl.style.display = 'flex';
            } else {
                suggestedMode = 'bracket';
                suggestionText.textContent = 'Show bracket - no active match';
                suggestionEl.style.display = 'flex';
            }
        } else if (currentMode === 'waiting' && currentMatchId) {
            suggestedMode = 'scoreboard';
            suggestionText.textContent = 'Match selected - switch to scoreboard?';
            suggestionEl.style.display = 'flex';
        } else if (currentMode === currentMode) {
            // Already in a good state, hide suggestion
            suggestionEl.style.display = 'none';
            suggestedMode = null;
        }

        updateModeButtons();
    }

    function applySuggestion() {
        if (suggestedMode) {
            setMode(suggestedMode);
            document.getElementById('smart-suggestion').style.display = 'none';
            suggestedMode = null;
        }
    }

    // Display changes go to the tournament's display state: every screen
    // following this tournament shows it, paired with this iPad or not.
    function setMode(mode) {
        currentMode = mode;
        updateModeButtons();
        document.getElementById('current-mode-badge').textContent = getModeLabel(mode);

        // Hide suggestion when user picks a mode
        document.getElementById('smart-suggestion').style.display = 'none';
        suggestedMode = null;

        fetch('/api/display/mode', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({
                mode: mode,
                tournament_id: tournamentId
            })
        });

        pingTVs();
    }

    // Initialize mode info on load
    setTimeout(updateModeInfo, 500);

    function sendMessage() {
        const message = document.getElementById('custom-message').value;

        fetch('/api/display/mode', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({
                mode: 'message',
                tournament_id: tournamentId,
                custom_message: message
            })
        });

        pingTVs();
    }

    function quickMessage(message) {
        document.getElementById('custom-message').value = message;
        setMode('message');
        setTimeout(() => sendMessage(), 100);
    }

    function updateTimer() {
        const minutes = parseInt(document.getElementById('timer-minutes').value) || 0;
        const seconds = parseInt(document.getElementById('timer-seconds').value) || 0;
        const timerDuration = minutes * 60 + seconds;

        fetch('/api/tournament/' + tournamentId + '/timer', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ timer_duration: timerDuration })
        }).then(() => {
            alert('Timer set to ' + minutes + ':' + (seconds < 10 ? '0' : '') + seconds);
        });
    }

    function refreshTV() {
        if (connectedTVs.length === 0) {
            alert('No TVs connected. Enter a TV code first.');
            return;
        }
        // Send refresh to each connected TV
        connectedTVs.forEach(code => {
            socket.emit('refresh_tv', { tv_code: code });
        });
    }

    // Theme management
    let currentTheme = 'dark-orange';
    const themeNames = {
        'dark-orange': 'Robot Orange',
        'hacker': 'Ultra Hacker',
        'midnight': 'Midnight Blue',
        'sunset': 'Warm Sunset',
        'princess': 'Royal Princess',
        'neon': 'Neon Arcade'
    };

    function setTheme(themeId) {
        currentTheme = themeId;

        // Update UI
        document.querySelectorAll('.theme-btn').forEach(btn => {
            btn.classList.remove('active');
            if (btn.dataset.theme === themeId) {
                btn.classList.add('active');
            }
        });
        document.getElementById('current-theme-badge').textContent = themeNames[themeId] || themeId;

        pingTVs();

        // Send to API
        fetch('/api/display/theme', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ theme: themeId, tournament_id: tournamentId })
        }).then(r => r.json()).then(data => {
            if (data.success) {
                console.log('Theme updated:', themeId);
            } else {
                console.error('Theme update failed:', data);
                alert('Theme update failed: ' + (data.error || 'Unknown error'));
            }
        }).catch(err => {
            console.error('Theme API error:', err);
        });
    }

    // Initialize theme on page load
    function initTheme() {
        fetch('/api/display/state?tournament_id=' + tournamentId)
            .then(r => r.json())
            .then(data => {
                if (data.theme) {
                    currentTheme = data.theme;
                    document.querySelectorAll('.theme-btn').forEach(btn => {
                        btn.classList.remove('active');
                        if (btn.dataset.theme === data.theme) {
                            btn.classList.add('active');
                        }
                    });
                    document.getElementById('current-theme-badge').textContent = themeNames[data.theme] || data.theme;
                }
            });
    }
    initTheme();

    // ==================== Undo last result ====================
    // Tap -> ask the server what the last result is -> the operator confirms
    // exactly that result (its match id goes with the request, so a result
    // recorded meanwhile is never undone by mistake).
    let undoMatchId = null;
    let undoConfirmed = null;
    let undoBusy = false;

    function setUndoDialog(opts) {
        document.getElementById('undo-title').textContent = opts.title;
        document.getElementById('undo-result').textContent = opts.result || '';
        document.getElementById('undo-round').textContent = opts.round || '';
        const message = document.getElementById('undo-message');
        message.textContent = opts.message || '';
        if (opts.refused) {
            message.classList.add('undo-refused');
        } else {
            message.classList.remove('undo-refused');
        }
        const undoBtn = document.getElementById('undo-confirm-btn');
        if (opts.canUndo) {
            undoBtn.classList.remove('d-none');
        } else {
            undoBtn.classList.add('d-none');
        }
        undoBtn.disabled = false;
        document.getElementById('undo-cancel-btn').textContent = opts.canUndo ? 'Cancel' : 'Close';
        document.getElementById('undo-overlay').classList.add('active');
    }

    function describeResult(match) {
        const winner = match.winner ? match.winner.name : '?';
        const loser = match.loser ? match.loser.name : '?';
        return winner + ' beat ' + loser + ' ' + match.winner_score + '–' + match.loser_score;
    }

    function openUndoLast() {
        undoMatchId = null;
        undoConfirmed = null;
        fetch('/api/tournament/' + tournamentId + '/last-result')
            .then(r => r.json().then(data => ({ ok: r.ok, data: data })))
            .then(({ ok, data }) => {
                if (!ok) {
                    setUndoDialog({ title: 'Undo not available', message: data.error || 'Could not load the last result',
                                    refused: true, canUndo: false });
                    return;
                }
                if (!data.match) {
                    setUndoDialog({ title: 'Nothing to undo',
                                    message: 'No match result has been recorded in this tournament yet.',
                                    canUndo: false });
                    return;
                }
                const round = data.match.round_label ? '(' + data.match.round_label + ')' : '';
                if (!data.can_undo) {
                    setUndoDialog({ title: "The last result can't be undone", result: describeResult(data.match),
                                    round: round, message: data.reason || 'The bracket has already moved on.',
                                    refused: true, canUndo: false });
                    return;
                }
                undoMatchId = data.match.id;
                // Sent back with the undo: the server refuses if this match was
                // undone and re-decided (by another iPad) since we showed it
                undoConfirmed = { winner_id: data.match.winner_id,
                                  completed_at: data.match.completed_at || null };
                setUndoDialog({ title: 'Undo the last result?', result: describeResult(data.match), round: round,
                                message: 'The match reopens with its scores so you can correct it.',
                                canUndo: true });
            })
            .catch(() => {
                setUndoDialog({ title: 'Undo not available', message: 'Could not reach the server. Try again.',
                                refused: true, canUndo: false });
            });
    }

    function confirmUndoLast() {
        if (!undoMatchId || undoBusy) return;
        undoBusy = true;
        document.getElementById('undo-confirm-btn').disabled = true;
        fetch('/api/tournament/' + tournamentId + '/undo-last', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify(Object.assign({ match_id: undoMatchId }, undoConfirmed || {}))
        })
            .then(r => r.json().then(data => ({ ok: r.ok, data: data })))
            .then(({ ok, data }) => {
                undoBusy = false;
                if (ok && data.success) {
                    closeUndoLast();
                    location.reload();
                    return;
                }
                undoMatchId = null;
                setUndoDialog({ title: 'Not undone', result: document.getElementById('undo-result').textContent,
                                round: document.getElementById('undo-round').textContent,
                                message: data.error || 'The result could not be undone.',
                                refused: true, canUndo: false });
            })
            .catch(() => {
                undoBusy = false;
                undoMatchId = null;
                setUndoDialog({ title: 'Undo not confirmed', message: 'Could not reach the server. Reload the page to see the current match.',
                                refused: true, canUndo: false });
            });
    }

    function closeUndoLast() {
        document.getElementById('undo-overlay').classList.remove('active');
    }
