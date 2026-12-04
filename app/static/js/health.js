// Event health page (/admin/health): polls /api/health and redraws the cards.
// All server data goes into the page with textContent, never as HTML.
'use strict';
const PAGE = JSON.parse(document.getElementById('page-config').textContent);
const POLL_MS = PAGE.pollMs || 3000;
// No answer for this long and the page says the connection is lost
const STALE_MS = Math.max(POLL_MS * 3, 10000);
// A request that hangs (stalled Wi-Fi, a server that accepts but never
// answers) is abandoned after this long, so polling keeps going
const FETCH_TIMEOUT_MS = 5000;

let lastOkAt = null;
let pollTimer = null;
let connection = 'connecting';   // connecting | live | lost | logged-out

const STATUS_LABELS = { green: 'OK', amber: 'Check', red: 'Problem', done: 'Finished', idle: 'Not started' };
// A break between stages that waits for an admin: the pill says which step
const PHASE_LABELS = { between_rounds: 'Next round?', between_phases: 'Seed playoffs' };
const STATUS_CLASSES = { green: 'status-green', amber: 'status-amber', red: 'status-red',
                         done: 'status-done', idle: 'status-idle' };
const BANNER_CLASSES = { green: 'alert-success', amber: 'alert-warning', red: 'alert-danger' };
const MODE_LABELS = {
    waiting: 'Waiting / next match', scoreboard: 'Scoreboard', bracket: 'Bracket',
    winner: 'Winner', message: 'Message', countdown: '3-2-1 countdown',
    champion: 'Champion',
};

function $(id) { return document.getElementById(id); }

function el(tag, className, text) {
    const node = document.createElement(tag);
    if (className) node.className = className;
    if (text !== undefined && text !== null) node.textContent = String(text);
    return node;
}

function clear(node) { node.textContent = ''; }

function fmtClock(seconds) {
    seconds = Math.max(0, Math.round(Number(seconds) || 0));
    const m = Math.floor(seconds / 60);
    const s = seconds % 60;
    return m + ':' + (s < 10 ? '0' : '') + s;
}

function fmtAgo(seconds) {
    if (seconds === null || seconds === undefined) return 'never';
    seconds = Math.max(0, Math.round(seconds));
    if (seconds < 60) return seconds + 's ago';
    if (seconds < 3600) return Math.floor(seconds / 60) + ' min ago';
    return Math.floor(seconds / 3600) + ' h ' + Math.floor((seconds % 3600) / 60) + ' min ago';
}

function fmtUptime(seconds) {
    seconds = Math.max(0, Math.round(Number(seconds) || 0));
    if (seconds < 60) return seconds + 's';
    if (seconds < 3600) return Math.floor(seconds / 60) + ' min';
    const days = Math.floor(seconds / 86400);
    const hours = Math.floor((seconds % 86400) / 3600);
    const mins = Math.floor((seconds % 3600) / 60);
    return (days ? days + ' d ' : '') + hours + ' h ' + mins + ' min';
}

function fmtSince(iso) {
    const t = Date.parse(iso || '');
    if (isNaN(t)) return '';
    return 'since ' + fmtAgo((Date.now() - t) / 1000).replace(' ago', '');
}

// The browser's local time (the venue's), e.g. "14:05:09" today or
// "3 Dec, 14:05" on another day; the server sends UTC ISO times
function fmtLocal(iso) {
    const t = new Date(iso || '');
    if (isNaN(t.getTime())) return '';
    const sameDay = t.toDateString() === new Date().toDateString();
    try {
        return sameDay
            ? t.toLocaleTimeString([], { hour: '2-digit', minute: '2-digit', second: '2-digit' })
            : t.toLocaleString([], { day: 'numeric', month: 'short', hour: '2-digit', minute: '2-digit' });
    } catch (e) {
        return t.toString();
    }
}

function tvText(tv) {
    return tv.tv_code + (tv.device === 'phone' ? ' (phone, not a TV?)' : '')
        + ' (' + fmtSince(tv.connected_since) + ')';
}

function setStatusClass(node, status, classes) {
    Object.keys(classes).forEach(function (k) { node.classList.remove(classes[k]); });
    if (classes[status]) node.classList.add(classes[status]);
}

// ---------------------------------------------------------------- rendering

function renderBanner(data) {
    const banner = $('health-banner');
    const status = data.status || 'green';
    setStatusClass(banner, status, BANNER_CLASSES);
    const warnings = data.warnings || [];
    $('banner-title').textContent = warnings.length
        ? warnings.length + (warnings.length === 1 ? ' thing needs' : ' things need') + ' attention'
        : 'All systems normal';
    const list = $('warnings-list');
    clear(list);
    warnings.forEach(function (w) { list.appendChild(el('li', null, w)); });
    // Notes don't change the status (e.g. this page was opened at localhost)
    const notes = data.notes || [];
    const box = $('health-notes');
    clear(box);
    notes.forEach(function (n) { box.appendChild(el('div', 'alert alert-info mb-2', n)); });
}

function renderServer(server) {
    server = server || {};
    $('srv-realtime').textContent = (server.realtime_ok ? 'OK' : 'FALLBACK') + ' (' + (server.async_mode || '?')
        + (server.dev_server ? ', development server' : '') + ')';
    setStatusClass($('srv-realtime'), !server.realtime_ok ? 'red' : (server.dev_server ? 'amber' : 'green'),
        STATUS_CLASSES);
    const backend = server.db_backend ? server.db_backend + ', ' : '';
    if (!server.db_ok) {
        $('srv-db').textContent = 'FAILED';
    } else if (server.db_ephemeral) {
        $('srv-db').textContent = 'TEMPORARY (' + backend + 'lost on restart)';
    } else {
        $('srv-db').textContent = 'OK (' + backend + server.db_latency_ms + ' ms)';
    }
    setStatusClass($('srv-db'), server.db_ok && !server.db_ephemeral ? 'green' : 'red', STATUS_CLASSES);
    $('srv-uptime').textContent = fmtUptime(server.uptime_s);
    $('srv-version').textContent = server.version || 'unknown';
    $('srv-pid').textContent = server.pid === undefined ? '' : String(server.pid);
    const c = server.connections || {};
    $('srv-connections').textContent = (c.tv || 0) + ' TV, ' + (c.controller || 0) + ' controller, '
        + (c.viewer || 0) + ' viewer';
}

function row(label, value, valueClass) {
    const r = el('div', 'hc-row');
    r.appendChild(el('span', 'hc-label', label));
    r.appendChild(el('span', 'hc-value' + (valueClass ? ' ' + valueClass : ''), value));
    return r;
}

function matchText(m) {
    if (!m) return 'No current match';
    const t1 = m.team1 ? m.team1.name : 'TBD';
    const t2 = m.team2 ? m.team2.name : 'TBD';
    return t1 + '  ' + m.team1_score + ' – ' + m.team2_score + '  ' + t2;
}

function clockText(clock, match) {
    // No clock but points scored: it was stopped (an undo, a reopened match),
    // as the iPad says
    if (!clock) return match && (match.team1_score || match.team2_score) ? 'Stopped' : 'Not started';
    if (clock.state === 'starting') return 'Starting (' + fmtClock(clock.duration_s) + ')';
    if (clock.state === 'running') return fmtClock(clock.remaining_s) + ' left';
    return 'Ended';
}

function tournamentCard(t) {
    const card = el('div', 'hc-card ' + (STATUS_CLASSES[t.status] || ''));
    const head = el('div', 'hc-head');
    head.appendChild(el('span', 'hc-name', t.name));
    const pill = (t.status !== 'red' && PHASE_LABELS[t.phase]) || STATUS_LABELS[t.status] || t.status;
    head.appendChild(el('span', 'hc-pill ' + (STATUS_CLASSES[t.status] || ''), pill));
    card.appendChild(head);

    const m = t.current_match;
    card.appendChild(el('div', 'hc-match', matchText(m)));
    if (m && m.round_label) card.appendChild(el('div', 'hc-round', m.round_label));

    const display = t.display || {};
    // 'shows': what the TVs really show (a finished tournament's champion)
    const shows = display.shows || display.mode;
    card.appendChild(row('Screens show', (MODE_LABELS[shows] || shows || '?')
        + ' · ' + (display.theme || '')));
    card.appendChild(row('Clock', clockText(t.clock, t.current_match)));
    const monitors = t.monitors || [];
    // A finished / not started tournament needs no screens: no red there
    const quiet = t.status === 'done' || t.status === 'idle';
    card.appendChild(row('TVs', monitors.length
        ? monitors.map(tvText).join(', ')
        : 'none connected', monitors.length || quiet ? '' : 'text-bad'));
    card.appendChild(row('Controllers', String(t.controllers || 0), t.controllers || quiet ? '' : 'text-warn'));
    card.appendChild(row('Last activity', fmtAgo(t.last_activity_age_s)));

    if ((t.warnings || []).length) {
        const list = el('ul', 'hc-warnings');
        t.warnings.forEach(function (w) { list.appendChild(el('li', null, w)); });
        card.appendChild(list);
    }
    if ((t.notes || []).length) {
        const notes = el('ul', 'hc-notes');
        t.notes.forEach(function (n) { notes.appendChild(el('li', null, n)); });
        card.appendChild(notes);
    }
    const links = el('div', 'hc-links');
    const audit = el('a', 'btn btn-sm btn-outline-light', 'History');
    audit.href = PAGE.auditUrl + '?tournament_id=' + encodeURIComponent(t.id);
    links.appendChild(audit);
    const view = el('a', 'btn btn-sm btn-outline-light', 'Manage');
    view.href = PAGE.tournamentUrlPrefix + encodeURIComponent(t.id);
    links.appendChild(view);
    card.appendChild(links);
    return card;
}

// Shown instead of "none" while the database can't be read: nothing is known
const UNAVAILABLE_TEXT = 'Unavailable: the database is unreachable.';

function renderTournaments(list, unavailable) {
    const box = $('tournament-cards');
    clear(box);
    if (unavailable && (!list || !list.length)) {
        box.appendChild(el('p', 'text-bad', 'Tournament status unavailable: the database is unreachable.'));
        return;
    }
    if (!list || !list.length) {
        box.appendChild(el('p', 'text-muted', 'No tournament is running.'));
        return;
    }
    list.forEach(function (t) { box.appendChild(tournamentCard(t)); });
}

function renderTvList(id, tvs, emptyText) {
    const box = $(id);
    clear(box);
    if (!tvs || !tvs.length) {
        box.appendChild(el('li', 'text-muted', emptyText));
        return;
    }
    tvs.forEach(function (tv) {
        let text = tvText(tv);
        if (tv.tournament_id) {
            text += ' showing ' + (tv.tournament_name || 'a deleted tournament');
        }
        box.appendChild(el('li', null, text));
    });
}

function renderAudit(rows, unavailable) {
    const body = $('audit-rows');
    clear(body);
    if (!rows || !rows.length) {
        const tr = el('tr');
        const td = el('td', 'text-muted', unavailable ? UNAVAILABLE_TEXT : 'Nothing recorded yet.');
        td.colSpan = 5;
        tr.appendChild(td);
        body.appendChild(tr);
        return;
    }
    rows.forEach(function (r) {
        const tr = el('tr');
        const when = el('td', 'text-nowrap', fmtAgo(r.age_s));
        when.title = fmtLocal(r.created_at);
        tr.appendChild(when);
        tr.appendChild(el('td', null, r.actor || ''));
        tr.appendChild(el('td', null, r.action || ''));
        const tCell = el('td');
        if (r.tournament_id) {
            const a = el('a', null, r.tournament_name || ('#' + r.tournament_id + ' (deleted)'));
            a.href = PAGE.auditUrl + '?tournament_id=' + encodeURIComponent(r.tournament_id);
            tCell.appendChild(a);
        }
        tr.appendChild(tCell);
        tr.appendChild(el('td', null, r.summary || ''));
        body.appendChild(tr);
    });
}

function render(data) {
    renderBanner(data);
    renderServer(data.server);
    const unavailable = !!data.tournaments_unavailable;
    renderTournaments(data.tournaments, unavailable);
    renderTvList('unassigned-tvs', data.unassigned_tvs, 'None');
    renderTvList('other-tvs', data.other_tvs, unavailable ? UNAVAILABLE_TEXT : 'None');
    renderAudit(data.recent_audit, unavailable);
}

// ---------------------------------------------------------------- polling

function setConnection(state, message) {
    connection = state;
    const box = $('connection-state');
    box.classList.remove('conn-live', 'conn-lost', 'conn-logged-out');
    box.classList.add('conn-' + state);
    $('connection-text').textContent = message;
    const lost = state === 'lost' || state === 'logged-out';
    if (lost) {
        $('connection-lost-text').textContent = message;
        $('connection-lost').classList.remove('d-none');
        $('health-content').classList.add('stale');
    } else {
        $('connection-lost').classList.add('d-none');
        $('health-content').classList.remove('stale');
    }
    if (state === 'logged-out') {
        $('login-link').classList.remove('d-none');
    } else {
        $('login-link').classList.add('d-none');
    }
}

const pageStartedAt = Date.now();

function tick() {
    const updated = $('updated-at');
    if (lastOkAt === null) {
        // The very first poll has not answered: don't sit on "loading…" forever
        if (connection === 'connecting' && Date.now() - pageStartedAt > STALE_MS) {
            setConnection('lost', 'Connection lost: the server has not answered yet. Retrying…');
        }
        updated.textContent = connection === 'connecting' ? 'loading…' : 'never updated';
        return;
    }
    const age = (Date.now() - lastOkAt) / 1000;
    updated.textContent = 'updated ' + fmtAgo(age);
    if (connection === 'live' && age * 1000 > STALE_MS) {
        setConnection('lost', 'Connection lost: no answer for ' + Math.round(age) + 's. Retrying…');
    }
}

function schedule() {
    clearTimeout(pollTimer);
    pollTimer = setTimeout(poll, POLL_MS);
}

function poll() {
    const controller = typeof AbortController === 'function' ? new AbortController() : null;
    const timeout = controller ? setTimeout(function () { controller.abort(); }, FETCH_TIMEOUT_MS) : null;
    const options = { credentials: 'same-origin', cache: 'no-store', headers: { Accept: 'application/json' } };
    if (controller) options.signal = controller.signal;
    return fetch(PAGE.apiUrl, options)
        .then(function (res) {
            if (res.status === 401) {
                setConnection('logged-out', 'Logged out: log in again to see live status.');
                return null;
            }
            if (!res.ok) throw new Error('HTTP ' + res.status);
            return res.json().then(function (data) {
                render(data);
                lastOkAt = Date.now();
                setConnection('live', 'Live');
            });
        })
        .catch(function (err) {
            const reason = err && err.name === 'AbortError' ? 'no answer in ' + (FETCH_TIMEOUT_MS / 1000) + 's'
                : (err && err.message ? err.message : 'network error');
            setConnection('lost', 'Connection lost (' + reason + '). Retrying…');
        })
        .then(function () {
            if (timeout) clearTimeout(timeout);
            tick();
            schedule();
        });
}

setInterval(tick, 1000);
poll();
