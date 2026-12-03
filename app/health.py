"""
Event health: is everything that the event depends on working right now?

build_health() is what GET /api/health returns and what /admin/health polls
every few seconds, so it must stay cheap: a fixed handful of queries however
many tournaments, matches or screens there are (no per-tournament queries).
Live connections come from app.presence (in memory, single worker).
"""
from datetime import timedelta
import logging
import os
import time

from flask import current_app
from sqlalchemy import text
from sqlalchemy.orm import joinedload

from app import db, presence, socketio

logger = logging.getLogger(__name__)

# A TV that followed a tournament, was seen this recently and has no live
# socket is reported as disconnected
TV_RECENT_MINUTES = 15
RECENT_AUDIT_ROWS = 10

_version_cache = []


def db_check():
    """Run SELECT 1. Returns (ok, latency_ms). Never raises."""
    started = time.perf_counter()
    try:
        db.session.execute(text('SELECT 1'))
        return True, round((time.perf_counter() - started) * 1000, 1)
    except Exception:  # noqa: BLE001 - reported, not raised
        logger.exception('Database health check failed')
        try:
            db.session.rollback()
        except Exception:  # noqa: BLE001
            pass
        return False, None


def _git_sha():
    """The checked-out commit, read from .git without running git (cheap)."""
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    git_dir = os.path.join(root, '.git')
    try:
        with open(os.path.join(git_dir, 'HEAD')) as f:
            head = f.read().strip()
        if not head.startswith('ref: '):
            return head[:12] or None
        ref = head[5:].strip()
        ref_path = os.path.join(git_dir, *ref.split('/'))
        if os.path.isfile(ref_path):
            with open(ref_path) as f:
                return f.read().strip()[:12] or None
        with open(os.path.join(git_dir, 'packed-refs')) as f:
            for line in f:
                parts = line.split()
                if len(parts) == 2 and parts[1] == ref:
                    return parts[0][:12]
    except (OSError, ValueError):
        return None
    return None


def app_version():
    """SOURCE_VERSION or HEROKU_RELEASE_VERSION, else the git commit, else None."""
    env = os.environ.get('SOURCE_VERSION') or os.environ.get('HEROKU_RELEASE_VERSION')
    if env:
        return env
    if not _version_cache:
        _version_cache.append(_git_sha())
    return _version_cache[0]


def _iso(dt):
    from app.models import as_utc
    return as_utc(dt).isoformat(timespec='seconds') if dt else None


def _clock(state, now):
    """The match clock from the tournament's DisplayState, or None."""
    from app.models import as_utc
    if not state or not state.timer_started_at or not state.timer_duration:
        return None
    elapsed = (now - as_utc(state.timer_started_at)).total_seconds()
    duration = int(state.timer_duration)
    if elapsed < 0:  # the 3-2-1 countdown before the clock starts
        return {'duration_s': duration, 'remaining_s': duration, 'state': 'starting'}
    remaining = duration - elapsed
    if remaining > 0:
        return {'duration_s': duration, 'remaining_s': int(remaining + 0.999), 'state': 'running'}
    return {'duration_s': duration, 'remaining_s': 0, 'state': 'ended'}


def _team(team):
    return {'id': team.id, 'name': team.name} if team is not None else None


def _tv_entry(entry):
    return {'tv_code': entry.get('tv_code'),
            'connected_since': _iso(entry['connected_at']),
            'last_seen': _iso(entry['last_seen'])}


def build_health():
    """The /api/health payload (see the module docstring)."""
    from app.brackets import round_title
    from app.models import AuditLog, DisplayState, Match, Tournament, TVSession, as_utc, utc_now

    now = utc_now()
    now_ts = time.time()
    warnings = []
    async_mode = getattr(socketio, 'async_mode', None)
    realtime_ok = not (async_mode == 'threading' and not current_app.debug)
    db_ok, db_latency_ms = db_check()

    server = {
        'async_mode': async_mode,
        'realtime_ok': realtime_ok,
        'uptime_s': presence.uptime_s(),
        'pid': os.getpid(),
        'db_ok': db_ok,
        'db_latency_ms': db_latency_ms,
        'version': app_version(),
        'connections': presence.counts(),
    }
    if not db_ok:
        warnings.append('Database check failed')
    if not realtime_ok:
        # Monitors then fall back to slow HTTP long-polling (see _detect_async_mode)
        warnings.append('Real-time is running in fallback (threading) mode')

    live_tvs = presence.live_tvs()
    live_codes = {tv['tv_code'] for tv in live_tvs if tv.get('tv_code')}
    controllers = {}
    for entry in presence.connections():
        if entry['kind'] == 'controller' and entry.get('tournament_id') is not None:
            controllers[entry['tournament_id']] = controllers.get(entry['tournament_id'], 0) + 1
    activity = presence.last_activity()

    tournaments_out = []
    recent_audit = []
    shown_ids = set()
    tv_warnings = []
    load_failed = False

    if db_ok:
        try:
            current_ids = db.select(Match.tournament_id).where(Match.is_current.is_(True))
            tournaments = (Tournament.query
                           .filter(db.or_(Tournament.status == 'in_progress',
                                          Tournament.id.in_(current_ids)))
                           .order_by(Tournament.id).all())
            ids = [t.id for t in tournaments]
            shown_ids = set(ids)
            names = {t.id: t.name for t in tournaments}

            current = {}
            rounds = {}
            states = {}
            progress = {}  # tournament_id -> (unfinished matches, real results)
            if ids:
                unfinished = db.func.sum(db.case((Match.is_completed.is_(False), 1), else_=0))
                played = db.func.sum(db.case((db.and_(Match.is_completed.is_(True),
                                                      Match.team1_id.isnot(None),
                                                      Match.team2_id.isnot(None)), 1), else_=0))
                for tid, open_count, played_count in (
                        db.session.query(Match.tournament_id, unfinished, played)
                        .filter(Match.tournament_id.in_(ids)).group_by(Match.tournament_id)):
                    progress[tid] = (int(open_count or 0), int(played_count or 0))
                for m in (Match.query.options(joinedload(Match.team1), joinedload(Match.team2))
                          .filter(Match.tournament_id.in_(ids), Match.is_current.is_(True))
                          .order_by(Match.id)):
                    current.setdefault(m.tournament_id, m)
                for tid, rnd in (db.session.query(Match.tournament_id, Match.round_number)
                                 .filter(Match.tournament_id.in_(ids)).distinct()):
                    rounds.setdefault(tid, []).append(rnd)
                for s in (DisplayState.query.filter(DisplayState.tournament_id.in_(ids))
                          .order_by(DisplayState.id)):
                    states.setdefault(s.tournament_id, s)

            recent_tvs = (TVSession.query
                          .filter(TVSession.is_active.is_(True),
                                  TVSession.last_seen >= now - timedelta(minutes=TV_RECENT_MINUTES))
                          .order_by(TVSession.code).all())
            monitors = {}
            for tv in live_tvs:
                monitors.setdefault(tv.get('tournament_id'), []).append(tv)

            disconnected = {}  # tournament_id -> [messages]
            for tv in recent_tvs:
                # Screens that never followed a tournament (a pairing page
                # left open, a code replaced by a new one) are not worth an alarm
                if tv.code in live_codes or tv.tournament_id is None:
                    continue
                message = f'TV {tv.code} was seen in the last {TV_RECENT_MINUTES} min but is disconnected'
                if tv.tournament_id in names:
                    message += f' ({names[tv.tournament_id]})'
                    disconnected.setdefault(tv.tournament_id, []).append(message)
                else:
                    tv_warnings.append(message)

            for t in tournaments:
                match = current.get(t.id)
                state = states.get(t.id)
                tvs = sorted(monitors.get(t.id, []), key=lambda e: e.get('tv_code') or '')
                n_controllers = controllers.get(t.id, 0)
                last = activity.get(t.id)
                open_count, played_count = progress.get(t.id, (None, 0))
                red, amber, notes = [], [], []
                if open_count == 0 and match is None:
                    # Every match is decided: nothing to watch (no status
                    # 'completed' is ever stored, so this is how it shows)
                    phase = 'finished'
                elif (t.status != 'in_progress' and not played_count and last is None
                      and not tvs and not n_controllers):
                    # Created ahead of time (bracket ready), nobody on it yet
                    phase = 'not_started'
                else:
                    phase = 'running'
                    if not tvs:
                        red.append(f'{t.name} is running but no TV is connected')
                    if not n_controllers:
                        amber.append(f'{t.name} has no iPad or admin page connected')
                    if match is None:
                        amber.append(f'{t.name} has no current match')
                    if tvs:
                        # Another screen of it is up: worth knowing, not an alarm
                        notes += disconnected.get(t.id, [])
                    else:
                        amber += disconnected.get(t.id, [])
                if phase == 'finished':
                    status = 'done'
                elif phase == 'not_started':
                    status = 'idle'
                else:
                    status = 'red' if red else ('amber' if amber else 'green')
                tournaments_out.append({
                    'id': t.id,
                    'name': t.name,
                    'format': t.format,
                    'status_label': t.status,
                    'current_match': {
                        'id': match.id,
                        'team1': _team(match.team1),
                        'team2': _team(match.team2),
                        'team1_score': match.team1_score or 0,
                        'team2_score': match.team2_score or 0,
                        'round_label': round_title(t, match.round_number, rounds.get(t.id, [])),
                    } if match else None,
                    'display': {
                        'mode': state.mode if state else 'waiting',
                        'theme': (state.theme if state else None) or 'dark-orange',
                    },
                    'clock': _clock(state, now),
                    'monitors': [_tv_entry(tv) for tv in tvs],
                    'controllers': n_controllers,
                    'last_activity_age_s': int(max(0, now_ts - last)) if last else None,
                    'warnings': red + amber,
                    'notes': notes,
                    'phase': phase,
                    'status': status,
                })
                warnings += red + amber

            rows = AuditLog.query.order_by(AuditLog.id.desc()).limit(RECENT_AUDIT_ROWS).all()
            missing = {r.tournament_id for r in rows
                       if r.tournament_id is not None and r.tournament_id not in names}
            if missing:
                names.update(db.session.query(Tournament.id, Tournament.name)
                             .filter(Tournament.id.in_(missing)).all())
            for r in rows:
                recent_audit.append({
                    'id': r.id,
                    'created_at': _iso(r.created_at),
                    'age_s': int(max(0, (now - as_utc(r.created_at)).total_seconds()))
                    if r.created_at else None,
                    'actor': r.actor,
                    'source': r.source,
                    'action': r.action,
                    'tournament_id': r.tournament_id,
                    'tournament_name': names.get(r.tournament_id),
                    'match_id': r.match_id,
                    'summary': r.summary,
                })
        except Exception:  # noqa: BLE001 - the page must still show what it can
            logger.exception('Could not build the health report')
            load_failed = True
            try:
                db.session.rollback()
            except Exception:  # noqa: BLE001
                pass
            warnings.append('Could not load tournament status from the database')

    warnings += tv_warnings
    # Running tournaments first; finished / not started ones (grey) after
    tournaments_out.sort(key=lambda t: (t['phase'] != 'running', t['id']))
    unassigned = [_tv_entry(tv) for tv in live_tvs if tv.get('tournament_id') is None]
    other = [{**_tv_entry(tv), 'tournament_id': tv['tournament_id']}
             for tv in live_tvs
             if tv.get('tournament_id') is not None and tv['tournament_id'] not in shown_ids]

    if not db_ok or load_failed or not realtime_ok or any(t['status'] == 'red' for t in tournaments_out):
        status = 'red'
    elif warnings:
        status = 'amber'
    else:
        status = 'green'

    return {
        'status': status,
        'generated_at': now.isoformat(timespec='seconds'),
        'server': server,
        'tournaments': tournaments_out,
        'unassigned_tvs': sorted(unassigned, key=lambda e: e.get('tv_code') or ''),
        'other_tvs': sorted(other, key=lambda e: e.get('tv_code') or ''),
        'recent_audit': recent_audit,
        'warnings': warnings,
    }
