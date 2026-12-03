    const PAGE = JSON.parse(document.getElementById('page-config').textContent);
    const tournamentId = PAGE.tournamentId;
    const socket = io();
    const serverTVCode = PAGE.serverTVCode;

    // How long the server has to confirm a score tap or a start
    const ACK_TIMEOUT_MS = 5000;
    // The monitors show 3-2-1-GO before the match clock starts
    const COUNTDOWN_LEAD_MS = 4000;

    let currentMatchId = PAGE.currentMatchId;
    let team1Id = PAGE.team1Id;
    let team2Id = PAGE.team2Id;
    let team1Name = PAGE.team1Name;
    let team2Name = PAGE.team2Name;
    // What the iPad shows: the server's score plus taps not yet confirmed
    let team1Score = PAGE.team1Score;
    let team2Score = PAGE.team2Score;
    let currentMode = 'scoreboard';
    let pendingWinner = null;
    // An admin deleted this tournament (socket 'tournament_deleted')
    let deleted = false;

    // ==================== Status banner and messages ====================
    // One persistent banner for "offline" / "logged out", and a short toast
    // for everything else. A tap must never look saved when it was not.
    let loggedOut = false;
    let offline = false;
    let hasConnected = false;

    function showConnBanner() {
        const banner = document.getElementById('conn-banner');
        const text = document.getElementById('conn-banner-text');
        if (loggedOut) {
            text.textContent = 'Logged out – tap here to log in again. Scores and results are NOT being saved.';
            banner.classList.remove('d-none', 'conn-offline');
            banner.classList.add('conn-auth');
        } else if (offline) {
            text.textContent = 'Connection lost – reconnecting… Score taps are NOT being sent. Wait for this bar to go away.';
            banner.classList.remove('d-none', 'conn-auth');
            banner.classList.add('conn-offline');
        } else {
            banner.classList.add('d-none');
            banner.classList.remove('conn-auth', 'conn-offline');
        }
    }

    function onBannerTap() {
        if (loggedOut) {
            window.location.href = PAGE.loginUrl || '/login';
        }
    }

    function setLoggedOut() {
        if (!loggedOut) {
            loggedOut = true;
            showConnBanner();
        }
    }

    function setOffline(isOffline) {
        offline = isOffline;
        showConnBanner();
    }

    let toastTimer = null;
    function showToast(message, kind, ms) {
        const toast = document.getElementById('ipad-toast');
        document.getElementById('ipad-toast-text').textContent = message;
        toast.classList.remove('d-none', 'toast-error', 'toast-info', 'toast-success');
        toast.classList.add('toast-' + (kind || 'error'));
        if (toastTimer) clearTimeout(toastTimer);
        toastTimer = setTimeout(hideToast, ms || 7000);
    }

    function hideToast() {
        document.getElementById('ipad-toast').classList.add('d-none');
    }

    function isConnected() {
        // Real Socket.IO sets `connected`; a missing flag means "assume yes"
        return socket.connected !== false;
    }

    // fetch() that never throws and never treats an error as success.
    // Resolves to {ok, status, data}; status 0 means no connection.
    function apiFetch(url, options) {
        const opts = Object.assign({}, options || {});
        if (opts.body !== undefined && typeof opts.body !== 'string') {
            opts.headers = Object.assign({ 'Content-Type': 'application/json' }, opts.headers || {});
            opts.body = JSON.stringify(opts.body);
        }
        return fetch(url, opts)
            .then(r => Promise.resolve(r.json()).catch(() => ({}))
                .then(data => ({ ok: r.ok, status: r.status, data: data || {} })))
            .catch(() => ({ ok: false, status: 0, data: { error: 'No connection to the server' } }))
            .then(res => {
                if (res.status === 401 || (res.data && res.data.code === 'auth')) {
                    setLoggedOut();
                }
                return res;
            });
    }

    // What to tell the operator when a request was refused
    function failureText(res, what) {
        if (res.status === 401 || (res.data && res.data.code === 'auth')) {
            return what + ' NOT saved: you are logged out. Log in again.';
        }
        if (res.status === 0) {
            return what + ' NOT saved: no connection to the server. Check Wi-Fi and try again.';
        }
        const reason = res.data && res.data.error ? res.data.error : 'server error (' + res.status + ')';
        return what + ' NOT saved: ' + reason;
    }

    // socket.emit with an acknowledgement and a timeout: cb(err, response)
    function emitWithAck(name, payload, cb) {
        if (typeof socket.timeout === 'function') {
            socket.timeout(ACK_TIMEOUT_MS).emit(name, payload, (err, res) => cb(err || null, res));
            return;
        }
        let done = false;
        const timer = setTimeout(() => {
            if (!done) {
                done = true;
                cb(new Error('timeout'));
            }
        }, ACK_TIMEOUT_MS);
        socket.emit(name, payload, res => {
            if (done) return;
            done = true;
            clearTimeout(timer);
            cb(null, res);
        });
    }

    function reloadPage() {
        location.reload();
    }

    // ==================== TVs ====================
    // Codes this iPad lists (kept per tournament in localStorage)
    const TV_CODE_RE = /^[A-Z0-9]{6}$/;
    let connectedTVs = JSON.parse(localStorage.getItem('connectedTVs_' + tournamentId) || '[]')
        .filter(code => typeof code === 'string' && TV_CODE_RE.test(code));
    // code -> {online, tournament_id, tournament_name} from /api/tv/sessions
    let tvInfo = {};

    function saveTVs() {
        localStorage.setItem('connectedTVs_' + tournamentId, JSON.stringify(connectedTVs));
    }

    // input.py only passes the session's TV when it follows this tournament
    // or no tournament yet
    if (serverTVCode && TV_CODE_RE.test(serverTVCode) && !connectedTVs.includes(serverTVCode)) {
        connectedTVs.push(serverTVCode);
        saveTVs();
    }

    // Initialize TV list on page load
    function initTVList() {
        refreshTVs().then(() => {
            pingTVs();
            // A TV paired by QR that shows no tournament yet: put it on this one
            if (PAGE.serverTVUnassigned && serverTVCode) {
                assignTV(serverTVCode, { quiet: true });
            }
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

    // Re-read every recent TV: which are online, which follow this tournament,
    // and which were moved to another tournament since.
    function refreshTVs() {
        return apiFetch('/api/tv/sessions').then(res => {
            if (!res.ok || !Array.isArray(res.data)) {
                updateTVListDisplay();
                return;
            }
            const byCode = {};
            res.data.forEach(tv => { byCode[tv.code] = tv; });
            // Screens already following this tournament and online belong here
            res.data.forEach(tv => {
                if (tv.tournament_id === tournamentId && tv.online !== false && !connectedTVs.includes(tv.code)) {
                    connectedTVs.push(tv.code);
                }
            });
            const moved = [];
            connectedTVs = connectedTVs.filter(code => {
                const tv = byCode[code];
                if (!tv) return false;  // not seen for 30+ minutes: gone
                if (tv.tournament_id != null && tv.tournament_id !== tournamentId) {
                    moved.push(tv);
                    return false;
                }
                return true;
            });
            tvInfo = byCode;
            saveTVs();
            updateTVListDisplay();
            if (moved.length) {
                showToast(moved.map(tv => 'TV ' + tv.code + ' now shows ' + (tv.tournament_name || 'another tournament'))
                    .join('; ') + '. Removed from this list.', 'info');
            }
        });
    }

    // Every 30 s: online/offline and moved TVs
    setInterval(refreshTVs, 30000);

    // Assign a TV to this tournament and send it to the live page. If it shows
    // another tournament, ask first (the server refuses with 409 otherwise).
    function assignTV(code, opts) {
        opts = opts || {};
        const send = force => apiFetch('/api/tv/' + code + '/control', {
            method: 'POST',
            body: Object.assign({ connected: true, tournament_id: tournamentId, redirect_to_live: true },
                force ? { force: true } : {}),
        });
        const known = tvInfo[code];
        let force = false;
        if (known && known.tournament_id != null && known.tournament_id !== tournamentId) {
            if (opts.quiet) return Promise.resolve(false);
            if (!confirm('TV ' + code + ' is showing ' + (known.tournament_name || 'another tournament') +
                         '. Move it to this tournament?')) {
                return Promise.resolve(false);
            }
            force = true;
        }
        return send(force).then(res => {
            if (res.status === 409 && res.data && res.data.code === 'tv_in_use') {
                if (opts.quiet) return false;
                if (!confirm(res.data.error || ('TV ' + code + ' is showing another tournament. Move it to this tournament?'))) {
                    return false;
                }
                return send(true).then(r2 => finishAssign(code, r2, opts));
            }
            return finishAssign(code, res, opts);
        });
    }

    function finishAssign(code, res, opts) {
        if (!res.ok) {
            if (!opts.quiet) {
                showToast(res.status === 404 ? 'No TV with code ' + code + '. Check the code on the TV screen.'
                                             : failureText(res, 'TV ' + code));
            }
            return false;
        }
        if (res.data && res.data.tv_session) {
            tvInfo[code] = res.data.tv_session;
        }
        if (!connectedTVs.includes(code)) {
            connectedTVs.push(code);
            saveTVs();
        }
        updateTVListDisplay();
        pingTVsAfterAssign();
        return true;
    }

    // Discover the TVs that are on right now and show no other tournament
    function discoverTVs() {
        apiFetch('/api/tv/sessions?tournament_id=' + tournamentId).then(res => {
            if (!res.ok || !Array.isArray(res.data)) {
                showToast(failureText(res, 'TV search'));
                return;
            }
            res.data.forEach(tv => { tvInfo[tv.code] = tv; });
            const fresh = res.data.filter(tv => tv.online !== false && !connectedTVs.includes(tv.code) &&
                (tv.tournament_id == null || tv.tournament_id === tournamentId));
            if (!fresh.length) {
                const online = res.data.filter(tv => tv.online !== false).length;
                showToast(online ? 'All TVs that are on are already in the list.'
                                 : 'No TV is on right now. Open the TV display page on the screen first.', 'info');
                return;
            }
            Promise.all(fresh.map(tv => assignTV(tv.code, { quiet: true }))).then(results => {
                const added = fresh.filter((tv, i) => results[i]).map(tv => tv.code);
                showToast(added.length ? 'Added ' + added.join(', ') + '. They now show this tournament.'
                                       : 'Could not add the TVs. Enter the code shown on the TV.',
                          added.length ? 'success' : 'error');
            });
        });
    }

    function addTV() {
        const input = document.getElementById('tv-code-input');
        const code = (input.value || '').toUpperCase().trim();

        if (!TV_CODE_RE.test(code)) {
            showToast('Enter the 6-character code shown on the TV.');
            return;
        }
        if (connectedTVs.includes(code)) {
            showToast('TV ' + code + ' is already in the list.', 'info');
            return;
        }
        assignTV(code).then(ok => {
            if (ok) {
                input.value = '';
                showToast('TV ' + code + ' now shows this tournament.', 'success');
            }
        });
    }

    function removeTV(code) {
        connectedTVs = connectedTVs.filter(c => c !== code);
        saveTVs();
        updateTVListDisplay();
    }

    function isTVOnline(code) {
        return !!(tvInfo[code] && tvInfo[code].online);
    }

    function updateTVListDisplay() {
        const listEl = document.getElementById('tv-list');
        const noTVsEl = document.getElementById('no-tvs-message');

        if (connectedTVs.length === 0) {
            listEl.innerHTML = '';
            noTVsEl.style.display = 'block';
        } else {
            noTVsEl.style.display = 'none';
            listEl.innerHTML = connectedTVs.map(code => {
                const online = isTVOnline(code);
                return `
                <div class="tv-chip ${online ? '' : 'offline'}" data-code="${code}">
                    <span class="status-dot" title="${online ? 'Online' : 'Offline'}"></span>
                    <i class="bi bi-tv"></i>
                    <span class="tv-code">${code}</span>
                    <span class="tv-state">${online ? 'Online' : 'Offline'}</span>
                    <span class="remove-tv" onclick="removeTV('${code}')" title="Remove from this list">
                        <i class="bi bi-x-circle"></i>
                    </span>
                </div>`;
            }).join('');
        }

        const offlineCount = connectedTVs.filter(code => !isTVOnline(code)).length;
        const cleanupBtn = document.getElementById('cleanup-btn');
        if (offlineCount > 0) {
            cleanupBtn.style.display = 'inline-block';
            cleanupBtn.title = `Remove ${offlineCount} offline TV${offlineCount > 1 ? 's' : ''}`;
        } else {
            cleanupBtn.style.display = 'none';
        }

        // Also update the screen selector dropdown
        updateScreenSelectorDropdown();
    }

    // Remove all offline TVs
    function removeOfflineTVs() {
        connectedTVs = connectedTVs.filter(code => isTVOnline(code));
        saveTVs();
        if (selectedScreen !== 'all' && !connectedTVs.includes(selectedScreen)) {
            selectedScreen = 'all';
        }
        updateTVListDisplay();
    }

    // Screen selection tracking (the selector is hidden; kept for its DOM)
    let selectedScreen = 'all'; // 'all' or a specific TV code

    function updateScreenSelectorDropdown() {
        const menu = document.getElementById('screen-selector-menu');
        const noScreensOption = document.getElementById('no-screens-option');

        // Remove old TV options (keep "All Screens" and divider)
        const existingTVOptions = menu.querySelectorAll('.tv-screen-option');
        existingTVOptions.forEach(el => el.remove());

        if (connectedTVs.length === 0) {
            noScreensOption.style.display = 'block';
            selectedScreen = 'all';
            document.getElementById('selected-screen-label').textContent = 'Select';
        } else {
            noScreensOption.style.display = 'none';
            connectedTVs.forEach(code => {
                const isOnline = isTVOnline(code);
                const li = document.createElement('li');
                li.className = 'tv-screen-option';
                li.innerHTML = `<a class="dropdown-item ${selectedScreen === code ? 'active' : ''} ${isOnline ? '' : 'text-muted'}" href="#" onclick="selectScreen('${code}'); return false;">
                    <span class="status-dot-sm ${isOnline ? 'online' : 'offline'}"></span>
                    <i class="bi bi-tv me-1"></i>${code}
                    ${isOnline ? '' : '<small class="ms-1">(offline)</small>'}
                </a>`;
                menu.appendChild(li);
            });
            updateScreenLabel();
        }
    }

    function selectScreen(screenId) {
        selectedScreen = screenId;
        const menu = document.getElementById('screen-selector-menu');
        menu.querySelectorAll('.dropdown-item').forEach(item => item.classList.remove('active'));
        if (screenId === 'all') {
            menu.querySelector('.dropdown-item').classList.add('active');
        } else {
            menu.querySelectorAll('.tv-screen-option .dropdown-item').forEach(item => {
                if (item.textContent.trim() === screenId) item.classList.add('active');
            });
        }
        updateScreenLabel();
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

    // ==================== Connection ====================
    socket.on('connect', function () {
        // page: the audit log labels this page's socket actions as 'ipad'
        socket.emit('join_tournament', { tournament_id: tournamentId, page: 'ipad' });
        const reconnected = hasConnected;
        hasConnected = true;
        setOffline(false);
        if (reconnected) {
            // Anything may have changed while this iPad was away
            loadDisplayState({ resync: true });
            loadOutcome();
            showToast('Connection back. Scores re-loaded from the server.', 'success', 4000);
        }
    });

    socket.on('disconnect', function () {
        setOffline(true);
    });

    socket.on('connect_error', function () {
        setOffline(true);
    });

    if (socket.io && typeof socket.io.on === 'function') {
        socket.io.on('reconnect_attempt', function () { setOffline(true); });
    }

    // The server refused a socket action because this browser is logged out
    socket.on('auth_required', function () {
        setLoggedOut();
    });

    window.addEventListener('offline', function () { setOffline(true); });
    window.addEventListener('online', function () {
        if (isConnected()) setOffline(false);
    });
    // Safari may restore this page from its cache with old scores
    window.addEventListener('pageshow', function (event) {
        if (event && event.persisted) reloadPage();
    });

    // ==================== Scores (taps are sent as +1/-1) ====================
    let serverScores = [PAGE.team1Score || 0, PAGE.team2Score || 0];
    let pendingDelta = [0, 0];
    let inflight = 0;
    let tapSeq = 0;
    let lastAppliedSeq = 0;
    let scoresDirty = false;

    function renderScores() {
        team1Score = Math.max(0, serverScores[0] + pendingDelta[0]);
        team2Score = Math.max(0, serverScores[1] + pendingDelta[1]);
        const el1 = document.getElementById('team1-score');
        const el2 = document.getElementById('team2-score');
        el1.textContent = team1Score;
        el2.textContent = team2Score;
        el1.classList[pendingDelta[0] ? 'add' : 'remove']('score-pending');
        el2.classList[pendingDelta[1] ? 'add' : 'remove']('score-pending');
        renderClock();
    }

    function setServerScores(s1, s2) {
        if (typeof s1 !== 'number' || typeof s2 !== 'number') return;
        serverScores = [s1, s2];
        renderScores();
    }

    function updateScore(team, delta) {
        if (!currentMatchId) {
            showToast('No match is being played. Pick a match under "Select Match".');
            return;
        }
        if (loggedOut) {
            showConnBanner();
            return;
        }
        if (!isConnected()) {
            setOffline(true);
            showToast('Offline: that tap was NOT sent. Tap again when the red bar is gone.');
            return;
        }
        const idx = team === 1 ? 0 : 1;
        const matchId = currentMatchId;
        const seq = ++tapSeq;
        pendingDelta[idx] += delta;
        inflight++;
        renderScores();

        const payload = { match_id: matchId };
        payload[team === 1 ? 'team1_delta' : 'team2_delta'] = delta;
        emitWithAck('update_score', payload, (err, res) => {
            inflight--;
            pendingDelta[idx] -= delta;
            if (matchId !== currentMatchId) return;
            if (!err && res && res.ok) {
                // Acks may overtake each other: never step back to an older one
                if (seq > lastAppliedSeq && typeof res.team1_score === 'number' &&
                    typeof res.team2_score === 'number') {
                    lastAppliedSeq = seq;
                    serverScores = [res.team1_score, res.team2_score];
                } else {
                    scoresDirty = true;
                }
            } else {
                scoresDirty = true;
                if (res && res.code === 'auth') {
                    setLoggedOut();
                } else if (res && (res.code === 'completed' || res.code === 'not_current')) {
                    matchGone(res.error || 'This match is no longer the current match.');
                } else if (err) {
                    showToast('A score tap was not confirmed by the server. Check the score on the TV.');
                } else {
                    showToast('Score NOT saved: ' + ((res && res.error) || 'the server refused it') + '.');
                }
            }
            renderScores();
            if (inflight === 0 && scoresDirty) {
                scoresDirty = false;
                loadDisplayState({ resync: true });
            }
        });
    }

    // The current match was finished or replaced elsewhere: say so, then load
    // the page again for the match that is current now
    let reloadScheduled = false;
    function matchGone(message) {
        if (reloadScheduled) return;  // keep the first explanation on screen
        reloadScheduled = true;
        showToast(message + ' Loading the current match…', 'error', 6000);
        setTimeout(reloadPage, 3500);
    }

    // ==================== Socket events from the server ====================
    // Listen for winner pending event (a monitor's clock ran out)
    socket.on('winner_pending', function (data) {
        if (!data) return;
        // Only this tournament's current match; several monitors send the same prompt
        if (data.tournament_id != null && Number(data.tournament_id) !== tournamentId) return;
        if (!currentMatchId || Number(data.match_id) !== currentMatchId) return;
        if (confirmBusy || resultRecordedElsewhere) return;
        if (isOverlayOpen() && pendingWinner && pendingWinner.source === 'manual') return;
        let winnerId = data.winner_id == null ? null : Number(data.winner_id);
        const s1 = Number(data.team1_score), s2 = Number(data.team2_score);
        // Never preselect the team with fewer (or equal) points
        if (winnerId !== null) {
            const w = winnerId === team1Id ? s1 : winnerId === team2Id ? s2 : null;
            const l = winnerId === team1Id ? s2 : s1;
            if (w === null || w <= l) winnerId = null;
        }
        if (isOverlayOpen() && pendingWinner && pendingWinner.match_id === currentMatchId &&
            pendingWinner.winner_id === winnerId && pendingWinner.team1_score === s1 &&
            pendingWinner.team2_score === s2) {
            return;  // the same prompt from another monitor
        }
        pendingWinner = {
            match_id: currentMatchId,
            winner_id: winnerId,
            winner_name: winnerId === null ? '' : (winnerId === team1Id ? team1Name : team2Name),
            team1_score: s1,
            team2_score: s2,
            is_overtime: !!data.is_overtime || winnerId === null || sawOvertime,
            source: 'tv',
        };
        if (inflight === 0) setServerScores(s1, s2);
        showWinnerConfirmation(pendingWinner);
    });

    // Score changes from any source (this iPad, other iPads, admin, API)
    socket.on('score_update', function (data) {
        if (!data || data.match_id !== currentMatchId) return;
        if (data.swap) {
            // Teams changed sides: this page's team 1/team 2 are now wrong
            reloadOrExplain('The teams were switched on another device.');
            return;
        }
        if (inflight > 0) {
            // A tap of ours is on its way; its answer carries the newer score
            scoresDirty = true;
            return;
        }
        setServerScores(data.team1_score, data.team2_score);
    });

    // Listen for match completion
    socket.on('match_complete', function (data) {
        if (!data || data.match_id !== currentMatchId) return;
        clearClock();
        // Our own result (saved, or its answer still on the way: that answer
        // decides what this iPad shows, see confirmWinner)
        if (completedHere || confirmBusy) return;
        const winner = data.winner && data.winner.name ? data.winner.name : 'A team';
        const text = 'Result recorded by another device: ' + winner + ' won ' +
            data.team1_score + '–' + data.team2_score + '.';
        if (isOverlayOpen()) {
            // Don't pull the dialog away from under the operator: show what happened
            showRecordedElsewhere(text + ' Use Undo Last Result if that is wrong.');
            return;
        }
        matchGone(text);
    });

    // Someone else (admin panel, API) changed this tournament's current match
    socket.on('current_match_changed', function (data) {
        if (!data || Number(data.tournament_id) !== tournamentId) return;
        const teamsChanged = data.match_id === currentMatchId &&
            (('team1_id' in data && data.team1_id !== team1Id) || ('team2_id' in data && data.team2_id !== team2Id));
        if (data.match_id === currentMatchId && !teamsChanged) return;
        if (completedHere || resultRecordedElsewhere || confirmBusy) return;
        reloadOrExplain(teamsChanged ? 'The teams of this match were changed on another device.'
                                     : 'The current match was changed on another device.');
    });

    // The page no longer matches the server: reload, unless the winner
    // dialog is open (say so there and let the operator tap OK)
    function reloadOrExplain(message) {
        if (isOverlayOpen()) {
            showRecordedElsewhere(message + ' Nothing was saved from this dialog.', 'Match changed');
            return;
        }
        setTimeout(reloadPage, 300);
    }

    // What the tournament's screens show changed (this or another iPad, the
    // admin page, a monitor finishing its 3-2-1)
    socket.on('display_update', function (data) {
        if (!data || Number(data.tournament_id) !== tournamentId) return;
        applyDisplayState(data);
    });

    // An admin deleted this tournament: nothing here can be saved any more
    socket.on('tournament_deleted', function (data) {
        if (!data || Number(data.tournament_id) !== tournamentId) return;
        tournamentDeleted();
    });

    // A team was renamed (or its players changed): show the new names
    socket.on('team_updated', function (data) {
        if (!data || Number(data.tournament_id) !== tournamentId || !data.team) return;
        const team = data.team;
        const id = Number(team.id);
        [[team1Id, 1], [team2Id, 2]].forEach(([teamId, n]) => {
            if (teamId == null || Number(teamId) !== id) return;
            if (n === 1) team1Name = team.name; else team2Name = team.name;
            document.getElementById('team' + n + '-name').textContent = team.name;
            document.getElementById('team' + n + '-players').textContent = playersText(team);
            document.getElementById('win-btn-' + n).textContent = team.name + ' Wins';
            if (pendingWinner && pendingWinner.winner_id === teamId) pendingWinner.winner_name = team.name;
        });
        updateModeInfo();
    });

    // Results, a new Swiss round, playoffs or "Finish tournament": the
    // tournament may be complete now, or waiting for a next step
    socket.on('bracket_update', function (data) {
        if (!data || Number(data.tournament_id) !== tournamentId) return;
        loadOutcome();
    });

    socket.on('start_countdown', function (data) {
        if (!data || Number(data.tournament_id) !== tournamentId) return;
        // Show the clock at once; the server's exact start follows
        clock.startedAt = Date.now() + COUNTDOWN_LEAD_MS;
        sawOvertime = false;
        clock.duration = Number(data.timer_duration) || PAGE.timerDuration || 150;
        renderClock();
        loadDisplayState();
    });

    // ==================== Display state and the match clock ====================
    let clock = { startedAt: null, duration: null };
    // This match went into overtime (level at time-up): the winner prompt says so
    let sawOvertime = false;

    function applyDisplayState(data) {
        if (data.mode) {
            currentMode = data.mode;
            document.getElementById('current-mode-badge').textContent = getModeLabel(data.mode);
            updateSmartSuggestion();
        }
        if ('timer_started_at' in data) {
            if (data.timer_started_at && data.timer_duration) {
                const skew = data.server_time ? Date.now() - Date.parse(data.server_time) : 0;
                clock.startedAt = Date.parse(data.timer_started_at) + (isNaN(skew) ? 0 : skew);
                clock.duration = data.timer_duration;
            } else {
                clock.startedAt = null;
                clock.duration = null;
            }
            renderClock();
        }
        if (data.theme) {
            showTheme(data.theme);
        }
    }

    // opts.resync: also take the current match and its score from the server
    // (after a reconnect or a refused tap)
    function loadDisplayState(opts) {
        return apiFetch('/api/display/state?tournament_id=' + tournamentId).then(res => {
            if (!res.ok) return;
            const data = res.data;
            applyDisplayState(data);
            if (opts && opts.resync && currentMatchId) {
                const current = data.current_match;
                if (!current || current.id !== currentMatchId) {
                    matchGone('The current match changed while this iPad was away.');
                } else if (inflight === 0) {
                    setServerScores(current.team1_score, current.team2_score);
                }
            }
        });
    }

    function clearClock() {
        clock.startedAt = null;
        clock.duration = null;
        sawOvertime = false;
        renderClock();
    }

    function formatTime(totalSeconds) {
        const s = Math.max(0, Math.round(totalSeconds));
        return Math.floor(s / 60) + ':' + String(s % 60).padStart(2, '0');
    }

    // idle | countdown | running | overtime | time
    function clockInfo() {
        if (!clock.startedAt || !clock.duration) return { state: 'idle' };
        const elapsed = (Date.now() - clock.startedAt) / 1000;
        if (elapsed < 0) return { state: 'countdown' };
        const remaining = Math.ceil(clock.duration - elapsed);
        if (remaining > 0) return { state: 'running', remaining: remaining };
        return { state: serverScores[0] === serverScores[1] ? 'overtime' : 'time' };
    }

    function renderClock() {
        const el = document.getElementById('ipad-clock');
        const label = document.getElementById('ipad-clock-label');
        const info = clockInfo();
        el.classList.remove('clock-running', 'clock-warning', 'clock-overtime', 'clock-time', 'clock-idle');
        if (!currentMatchId) {
            el.textContent = '–';
            label.textContent = '';
            el.classList.add('clock-idle');
            return;
        }
        if (info.state === 'idle') {
            el.textContent = formatTime(PAGE.timerDuration || 0);
            label.textContent = 'Clock not started';
            el.classList.add('clock-idle');
        } else if (info.state === 'countdown') {
            el.textContent = '3-2-1';
            label.textContent = 'Starting…';
            el.classList.add('clock-running');
        } else if (info.state === 'running') {
            el.textContent = formatTime(info.remaining);
            label.textContent = 'Time left';
            el.classList.add(info.remaining <= 10 ? 'clock-warning' : 'clock-running');
        } else if (info.state === 'overtime') {
            sawOvertime = true;
            el.textContent = 'OVERTIME';
            label.textContent = 'Scores level – next point wins';
            el.classList.add('clock-overtime');
        } else {
            el.textContent = 'TIME';
            label.textContent = 'Time is up – confirm the winner';
            el.classList.add('clock-time');
        }
    }
    setInterval(renderClock, 500);

    // Load current display state (mode, theme, clock)
    loadDisplayState();

    // ==================== Tournament outcome (finished / next step) ====================
    let outcome = null;

    function tournamentFinished() {
        return !!(outcome && outcome.finished);
    }

    function loadOutcome() {
        return apiFetch('/display/outcome/' + tournamentId).then(res => {
            outcome = res.ok && res.data && typeof res.data === 'object' && 'finished' in res.data ? res.data : null;
            renderOutcome();
        });
    }

    // The server's message as a sentence ("…round." ) to put text after it
    function sentence(message) {
        const m = (message || '').trim();
        return m ? (/[.!?]$/.test(m) ? m : m + '.') + ' ' : '';
    }

    // 'Ann & Bob', 'Ann' or '' (never a lone '&')
    function playersText(team) {
        if (!team) return '';
        if (typeof team.players === 'string') return team.players;
        return [team.player1, team.player2]
            .map(p => (typeof p === 'string' ? p.trim() : ''))
            .filter(Boolean)
            .join(' & ');
    }

    function tournamentDeleted() {
        deleted = true;
        currentMatchId = null;
        pendingWinner = null;
        hideConfirmation();
        clearClock();
        renderOutcome();
        // Every control would only answer "not found" now
        document.querySelectorAll('button').forEach(b => { b.disabled = true; });
        document.querySelectorAll('.mode-btn').forEach(b => b.classList.add('disabled'));
    }

    function renderOutcome() {
        const banner = document.getElementById('tournament-banner');
        const title = document.getElementById('tournament-banner-title');
        const text = document.getElementById('tournament-banner-text');
        const finished = tournamentFinished();
        const champion = finished && outcome.champion ? outcome.champion : null;
        const link = document.getElementById('tournament-banner-link');

        // The champion screen button
        const winnerBtn = document.getElementById('mode-winner');
        if (champion) {
            winnerBtn.classList.remove('d-none');
            document.getElementById('winner-info').textContent = champion.name;
        } else {
            winnerBtn.classList.add('d-none');
        }

        if (deleted) {
            banner.classList.remove('d-none', 'tournament-finished');
            title.textContent = 'This tournament was deleted';
            text.textContent = 'Nothing can be scored here any more. Go back and pick another tournament.';
            if (link) {
                link.href = '/input/';
                link.textContent = 'Back to the tournament list';
            }
            winnerBtn.classList.add('d-none');
        } else if (finished) {
            banner.classList.remove('d-none');
            banner.classList.add('tournament-finished');
            title.textContent = 'Tournament complete' + (champion ? ' – Champion: ' + champion.name : '');
            if (champion) {
                text.textContent = (outcome.runner_up ? 'Runner-up: ' + outcome.runner_up.name + '. ' : '') +
                    'Show the champion on the TVs with the Champion button below.';
            } else {
                // e.g. a tie for first place: the server's message says so
                text.textContent = (outcome.message && outcome.message !== 'Tournament complete'
                    ? sentence(outcome.message) : '') + 'Show the final result on the TVs with the buttons below.';
            }
        } else if (!currentMatchId) {
            banner.classList.remove('d-none', 'tournament-finished');
            if (outcome && outcome.waiting_for) {
                title.textContent = 'Waiting for the next step';
                text.textContent = sentence(outcome.message || 'No match is ready to play') +
                    'Open the Admin page to do it, then come back here.';
            } else {
                title.textContent = 'No match is being played';
                text.textContent = sentence(outcome && outcome.message) +
                    'Pick a match under "Select Match", or open the Admin page to start the next round.';
            }
        } else {
            banner.classList.add('d-none');
        }

        // Nothing to start or win without a current match
        const noMatch = deleted || finished || !currentMatchId;
        ['start-match-btn', 'win-btn-1-wrap', 'win-btn-2-wrap', 'switch-sides-btn'].forEach(id => {
            document.getElementById(id).disabled = noMatch;
        });
        document.getElementById('score-section').classList[noMatch ? 'add' : 'remove']('d-none');
        updateSmartSuggestion();
    }

    loadOutcome();

    // ==================== Match controls ====================
    let startBusy = false;
    function startCountdown() {
        if (!currentMatchId) {
            showToast('No match is being played. Pick a match under "Select Match" first.');
            return;
        }
        if (tournamentFinished()) {
            showToast('The tournament is complete. There is no match to start.');
            return;
        }
        if (startBusy) return;
        const info = clockInfo();
        if (info.state === 'running' &&
            !confirm('The match clock is running (' + formatTime(info.remaining) + ' left). ' +
                     'Restart the 3-2-1 and reset the clock?')) {
            return;
        }
        if ((info.state === 'countdown' || info.state === 'overtime' || info.state === 'time') &&
            !confirm('This match has already been started. Restart the 3-2-1 and a new clock?')) {
            return;
        }

        const minutes = parseInt(document.getElementById('timer-minutes').value) || 0;
        const seconds = parseInt(document.getElementById('timer-seconds').value) || 0;
        const timerDuration = minutes * 60 + seconds || PAGE.timerDuration;

        if (loggedOut) {
            showConnBanner();
            showToast('Start NOT sent: you are logged out. Log in again.');
            return;
        }
        if (!isConnected()) {
            // A start sent while offline would go out later, by surprise
            setOffline(true);
            showToast('Offline: Start was NOT sent. Tap Start again when the red bar is gone.');
            return;
        }

        // One request: the server starts the clock and switches the screens
        // to the 3-2-1 together (display_update tells this iPad the mode)
        startBusy = true;
        emitWithAck('start_countdown', { tournament_id: tournamentId, timer_duration: timerDuration }, (err, ack) => {
            startBusy = false;
            if (err) {
                showToast('The start was not confirmed by the server. Check the TV; tap Start again if it shows no 3-2-1.');
            } else if (ack && ack.ok === false) {
                if (ack.code === 'auth') setLoggedOut();
                showToast('Start NOT sent: ' + (ack.error || 'the server refused it').replace(/\.+$/, '') +
                          '. The TVs were not changed.');
                loadDisplayState();
            }
        });
    }

    function switchSides() {
        if (!currentMatchId) return;
        if (!confirm('Switch teams (Red/Blue) and their scores?')) return;
        apiFetch(`/api/match/${currentMatchId}/swap-teams`, { method: 'POST', body: {} }).then(res => {
            if (res.ok) {
                reloadPage();
            } else {
                showToast(failureText(res, 'Switch sides'));
            }
        });
    }

    function declareWinner(team) {
        const winnerId = team === 1 ? team1Id : team2Id;
        if (!currentMatchId || !winnerId) {
            showToast('No match is being played.');
            return;
        }
        if (inflight > 0) {
            showToast('Wait a moment: a score tap is still being saved.', 'info');
            return;
        }
        pendingWinner = {
            match_id: currentMatchId,
            winner_id: winnerId,
            winner_name: team === 1 ? team1Name : team2Name,
            team1_score: team1Score,
            team2_score: team2Score,
            is_overtime: clockInfo().state === 'overtime' || sawOvertime,
            source: 'manual',
        };
        showWinnerConfirmation(pendingWinner);
    }

    // ==================== Winner confirmation ====================
    let confirmBusy = false;
    let completedHere = false;
    let resultRecordedElsewhere = false;

    function isOverlayOpen() {
        return document.getElementById('confirm-overlay').classList.contains('active');
    }

    function setConfirmError(message) {
        const el = document.getElementById('confirm-error');
        el.textContent = message || '';
        el.style.display = message ? 'block' : 'none';
    }

    function showWinnerConfirmation(data) {
        setConfirmError('');
        document.getElementById('confirm-team1-name').textContent = team1Name || 'Team 1';
        document.getElementById('confirm-team2-name').textContent = team2Name || 'Team 2';
        document.getElementById('confirm-team1-score').textContent = data.team1_score;
        document.getElementById('confirm-team2-score').textContent = data.team2_score;
        document.getElementById('overtime-badge').style.display = data.is_overtime ? 'inline-block' : 'none';
        document.getElementById('confirm-reload-btn').classList.add('d-none');
        document.getElementById('confirm-adjust-btn').classList.remove('d-none');
        document.getElementById('confirm-cancel-btn').classList.remove('d-none');

        const level = data.winner_id == null;
        const levelBox = document.getElementById('confirm-level');
        const confirmBtn = document.getElementById('confirm-winner-btn');
        const warning = document.getElementById('confirm-score-warning');
        if (level) {
            // Nobody is ahead: the operator picks (or plays on), nothing is preselected
            document.getElementById('confirm-title').textContent = 'Scores are level';
            document.getElementById('confirm-winner-name').textContent = '';
            document.getElementById('confirm-level-text').textContent =
                'Scores are level – overtime: next point wins, or pick the winner';
            document.getElementById('pick-team1-btn').textContent = (team1Name || 'Team 1') + ' wins';
            document.getElementById('pick-team2-btn').textContent = (team2Name || 'Team 2') + ' wins';
            levelBox.style.display = 'block';
            confirmBtn.classList.add('d-none');
            warning.style.display = 'none';
        } else {
            document.getElementById('confirm-title').textContent = 'Confirm Winner?';
            document.getElementById('confirm-winner-name').textContent = data.winner_name;
            levelBox.style.display = 'none';
            confirmBtn.classList.remove('d-none');
            const winnerIsT1 = data.winner_id === team1Id;
            const w = winnerIsT1 ? data.team1_score : data.team2_score;
            const l = winnerIsT1 ? data.team2_score : data.team1_score;
            const label = document.getElementById('confirm-winner-label');
            if (w < l) {
                warning.textContent = data.winner_name + ' has FEWER points (' + w + ' vs ' + l + '). ' +
                    'Confirm only for a forfeit, disqualification or referee decision.';
                warning.className = 'alert alert-danger py-2 mb-3';
                warning.style.display = 'block';
                label.textContent = 'Confirm anyway';
            } else if (w === l) {
                warning.textContent = 'Scores are level (' + w + '–' + l + '). Confirm only if the referee decided.';
                warning.className = 'alert alert-warning py-2 mb-3';
                warning.style.display = 'block';
                label.textContent = 'Confirm anyway';
            } else {
                warning.style.display = 'none';
                label.textContent = 'Confirm Winner';
            }
        }
        confirmBtn.disabled = false;
        document.getElementById('confirm-overlay').classList.add('active');

        if (navigator.vibrate) {
            navigator.vibrate([200, 100, 200]);
        }
    }

    // Level scores: the operator picks the winner
    function pickWinner(team) {
        if (!pendingWinner) return;
        pendingWinner = Object.assign({}, pendingWinner, {
            winner_id: team === 1 ? team1Id : team2Id,
            winner_name: team === 1 ? team1Name : team2Name,
            source: 'manual',
        });
        showWinnerConfirmation(pendingWinner);
    }

    // Another device recorded the result: show it in the dialog and wait for OK
    function showRecordedElsewhere(message, title) {
        resultRecordedElsewhere = true;
        setConfirmError(message);
        document.getElementById('confirm-title').textContent = title || 'Already decided';
        // The choice made here was not saved: don't keep showing it
        document.getElementById('confirm-winner-name').textContent = '';
        document.getElementById('confirm-score-warning').style.display = 'none';
        document.getElementById('overtime-badge').style.display = 'none';
        document.getElementById('confirm-winner-btn').classList.add('d-none');
        document.getElementById('confirm-level').style.display = 'none';
        document.getElementById('confirm-adjust-btn').classList.add('d-none');
        document.getElementById('confirm-cancel-btn').classList.add('d-none');
        document.getElementById('confirm-reload-btn').classList.remove('d-none');
    }

    function confirmWinner() {
        if (!pendingWinner || pendingWinner.winner_id == null || confirmBusy) return;
        const btn = document.getElementById('confirm-winner-btn');
        const sent = pendingWinner;
        confirmBusy = true;
        btn.disabled = true;
        setConfirmError('');
        apiFetch('/api/match/' + sent.match_id + '/complete', {
            method: 'POST',
            body: { winner_id: sent.winner_id },
        }).then(res => {
            confirmBusy = false;
            btn.disabled = false;
            if (res.ok) {
                completedHere = true;
                hideConfirmation();
                pendingWinner = null;
                clearClock();
                showToast('Result saved: ' + sent.winner_name + ' won. Loading the next match…', 'success');
                setTimeout(reloadPage, 2000);
                return;
            }
            if (res.status === 401 || (res.data && res.data.code === 'auth')) {
                setConfirmError('Winner NOT saved: you are logged out. Log in again (red bar at the top), then confirm the winner again.');
                return;
            }
            if (res.status === 0) {
                setConfirmError('Winner NOT saved: no connection to the server. Check Wi-Fi and tap Confirm again.');
                return;
            }
            if (res.status === 400 || res.status === 409) {
                // Was it decided on another device meanwhile?
                apiFetch('/api/tournament/' + tournamentId + '/last-result').then(last => {
                    const m = last.ok && last.data ? last.data.match : null;
                    if (m && m.id === sent.match_id) {
                        showRecordedElsewhere('Winner NOT saved: this match was already decided on another device: ' +
                            describeResult(m) + '. Use Undo Last Result if that is wrong.');
                    } else {
                        setConfirmError(failureText(res, 'Winner') + '. Reload to see the current match.');
                        document.getElementById('confirm-reload-btn').classList.remove('d-none');
                    }
                });
                return;
            }
            setConfirmError(failureText(res, 'Winner') + '. Try again.');
        });
    }

    function adjustScores() {
        hideConfirmation();
        pendingWinner = null;
        // Scores already visible, user can adjust
        if (currentMode !== 'scoreboard' && currentMode !== 'countdown') setMode('scoreboard');
    }

    function cancelConfirmation() {
        hideConfirmation();
        if (currentMode !== 'scoreboard' && currentMode !== 'countdown') setMode('scoreboard');
        pendingWinner = null;
    }

    function hideConfirmation() {
        setConfirmError('');
        document.getElementById('confirm-overlay').classList.remove('active');
    }

    function selectMatch(matchId) {
        if (matchId === currentMatchId) return;
        apiFetch('/api/match/' + matchId + '/set-current', { method: 'POST', body: {} }).then(res => {
            if (res.ok) {
                reloadPage();
            } else {
                showToast(failureText(res, 'Match change'));
            }
        });
    }

    function getModeLabel(mode) {
        const labels = {
            'scoreboard': 'Live Score',
            'bracket': 'Bracket',
            'winner': 'Champion',
            'message': 'Message',
            'waiting': 'Waiting',
            'countdown': 'Countdown'
        };
        return labels[mode] || mode;
    }

    let suggestedMode = null;

    function updateModeButtons() {
        document.querySelectorAll('.mode-btn').forEach(btn => {
            btn.classList.remove('active', 'recommended');
            if (btn.dataset.mode === currentMode) {
                btn.classList.add('active');
            }
        });

        if (suggestedMode && suggestedMode !== currentMode) {
            const suggestedBtn = document.querySelector(`.mode-btn[data-mode="${suggestedMode}"]`);
            if (suggestedBtn) {
                suggestedBtn.classList.add('recommended');
            }
        }

        const scoreboardBtn = document.getElementById('mode-scoreboard');
        if (!currentMatchId) {
            scoreboardBtn.classList.add('disabled');
        } else {
            scoreboardBtn.classList.remove('disabled');
        }

        document.getElementById('message-panel').classList.toggle('show', currentMode === 'message');
    }

    function updateModeInfo() {
        const scoreboardInfo = document.getElementById('scoreboard-info');
        const waitingInfo = document.getElementById('waiting-info');
        if (currentMatchId && team1Name && team2Name) {
            scoreboardInfo.textContent = `${team1Name} vs ${team2Name}`;
            // The TV's waiting screen announces the current match
            waitingInfo.textContent = `Shows: ${team1Name} vs ${team2Name}`;
        } else {
            scoreboardInfo.textContent = 'No match selected';
            waitingInfo.textContent = 'Shows: no match ready';
        }

        apiFetch('/api/tournament/' + tournamentId + '/stats').then(res => {
            const bracketInfo = document.getElementById('bracket-info');
            if (res.ok && res.data.total) {
                bracketInfo.textContent = `${res.data.completed || 0} / ${res.data.total} matches done`;
            } else {
                bracketInfo.textContent = 'Full tournament view';
            }
        });
        updateSmartSuggestion();
    }

    function updateSmartSuggestion() {
        const suggestionEl = document.getElementById('smart-suggestion');
        const suggestionText = document.getElementById('suggestion-text');
        const showing = currentMode === 'countdown' ? 'scoreboard' : currentMode;

        let mode = null;
        let text = '';
        if (deleted) {
            mode = null;  // nothing to show any more
        } else if (tournamentFinished() && outcome.champion) {
            mode = 'winner';
            text = 'Tournament complete – show the champion on the TVs';
        } else if (!currentMatchId) {
            mode = 'bracket';
            text = 'No match is being played – show the bracket';
        } else if (showing === 'waiting') {
            mode = 'scoreboard';
            text = 'Match ready – switch the TVs to the scoreboard?';
        }

        if (mode && mode !== showing) {
            suggestedMode = mode;
            suggestionText.textContent = text;
            suggestionEl.style.display = 'flex';
        } else {
            suggestedMode = null;
            suggestionEl.style.display = 'none';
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
    // The buttons change only once the server has taken the change.
    function setMode(mode) {
        const extra = {};
        if (mode === 'winner') {
            if (!(outcome && outcome.champion)) {
                showToast('There is no champion yet.');
                return;
            }
            extra.winner_team_id = outcome.champion.id;
        }
        document.getElementById('smart-suggestion').style.display = 'none';
        suggestedMode = null;
        const btn = document.querySelector(`.mode-btn[data-mode="${mode}"]`);
        if (btn) btn.classList.add('pending');

        apiFetch('/api/display/mode', {
            method: 'POST',
            body: Object.assign({ mode: mode, tournament_id: tournamentId }, extra),
        }).then(res => {
            if (btn) btn.classList.remove('pending');
            if (!res.ok) {
                showToast(failureText(res, 'TV change'));
                updateSmartSuggestion();
                return;
            }
            currentMode = (res.data && res.data.mode) || mode;
            document.getElementById('current-mode-badge').textContent = getModeLabel(currentMode);
            updateSmartSuggestion();
        });

        pingTVs();
    }

    // Initialize mode info on load
    setTimeout(updateModeInfo, 500);

    function sendMessage() {
        const message = document.getElementById('custom-message').value;

        apiFetch('/api/display/mode', {
            method: 'POST',
            body: { mode: 'message', tournament_id: tournamentId, custom_message: message },
        }).then(res => {
            if (res.ok) {
                currentMode = 'message';
                document.getElementById('current-mode-badge').textContent = getModeLabel('message');
                updateSmartSuggestion();
                showToast('Message is on the TVs.', 'success', 3000);
            } else {
                showToast(failureText(res, 'Message'));
            }
        });

        pingTVs();
    }

    function quickMessage(message) {
        document.getElementById('custom-message').value = message;
        sendMessage();
    }

    function updateTimer() {
        const minutes = parseInt(document.getElementById('timer-minutes').value) || 0;
        const seconds = parseInt(document.getElementById('timer-seconds').value) || 0;
        const timerDuration = minutes * 60 + seconds;

        apiFetch('/api/tournament/' + tournamentId + '/timer', {
            method: 'POST',
            body: { timer_duration: timerDuration },
        }).then(res => {
            if (!res.ok) {
                showToast(failureText(res, 'Match length'));
                return;
            }
            PAGE.timerDuration = res.data.timer_duration || timerDuration;
            document.getElementById('timer-default-label').textContent =
                'Match length: ' + formatTime(PAGE.timerDuration);
            renderClock();
            showToast('Match length set to ' + formatTime(PAGE.timerDuration) + ' (from the next Start).', 'success', 4000);
        });
    }

    function refreshTV() {
        if (connectedTVs.length === 0) {
            showToast('No TVs in the list. Enter the code shown on the TV first.', 'info');
            return;
        }
        connectedTVs.forEach(code => {
            socket.emit('refresh_tv', { tv_code: code });
        });
        showToast('Reload sent to ' + connectedTVs.length + ' TV(s).', 'info', 3000);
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

    function showTheme(themeId) {
        currentTheme = themeId;
        document.querySelectorAll('.theme-btn').forEach(btn => {
            btn.classList.remove('active');
            if (btn.dataset.theme === themeId) {
                btn.classList.add('active');
            }
        });
        document.getElementById('current-theme-badge').textContent = themeNames[themeId] || themeId;
    }

    function setTheme(themeId) {
        const before = currentTheme;
        showTheme(themeId);
        pingTVs();

        apiFetch('/api/display/theme', {
            method: 'POST',
            body: { theme: themeId, tournament_id: tournamentId },
        }).then(res => {
            if (!(res.ok && res.data.success)) {
                showTheme(before);
                showToast(failureText(res, 'Theme'));
            }
        });
    }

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
            .then(r => r.json().then(data => ({ ok: r.ok, status: r.status, data: data })))
            .then(({ ok, status, data }) => {
                if (!ok) {
                    if (status === 401 || (data && data.code === 'auth')) setLoggedOut();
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
            .then(r => r.json().then(data => ({ ok: r.ok, status: r.status, data: data })))
            .then(({ ok, status, data }) => {
                undoBusy = false;
                if (ok && data.success) {
                    closeUndoLast();
                    location.reload();
                    return;
                }
                if (status === 401 || (data && data.code === 'auth')) setLoggedOut();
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

    renderScores();
