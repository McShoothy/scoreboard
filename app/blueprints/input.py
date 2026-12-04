"""
Input blueprint - iPad controller routes.
"""
from datetime import timedelta

from flask import Blueprint, jsonify, render_template, request, session

from app import db, presence
from app.models import Tournament, Match, Team, TVSession, as_utc, utc_now
from app.blueprints.auth import api_login_required, login_required

input_bp = Blueprint('input', __name__)

# TV codes not seen for this long are hidden on the landing page (a code is
# made for every new browser that opens /display, so old ones pile up)
STALE_TV_MINUTES = 15


def _online_tv_codes():
    """Codes of the TV pages connected right now (live Socket.IO presence)."""
    try:
        return {entry.get('tv_code') for entry in presence.live_tvs() if entry.get('tv_code')}
    except Exception:  # noqa: BLE001 - a status hint must never break the page
        return set()


def _phone_tv_codes():
    """Codes of the TV pages open right now on a phone (a spectator on the TV
    URL, not a real screen; Health flags them the same way)."""
    try:
        return {entry.get('tv_code') for entry in presence.live_tvs()
                if entry.get('tv_code') and entry.get('device') == 'phone'}
    except Exception:  # noqa: BLE001
        return set()


def _tv_rows(tv_codes):
    """Every active TV session as a row for the landing page: online first,
    then the most recently seen. Long-gone codes are left out (counted)."""
    online = _online_tv_codes()
    phones = _phone_tv_codes()
    now = utc_now()
    rows, hidden = [], 0
    for tv in TVSession.query.filter_by(is_active=True).all():
        last_seen = as_utc(tv.last_seen) if tv.last_seen else None
        minutes = int((now - last_seen).total_seconds() // 60) if last_seen else None
        is_online = tv.code in online
        if not is_online and tv.code not in tv_codes and (minutes is None or minutes >= STALE_TV_MINUTES):
            hidden += 1
            continue
        rows.append({
            'code': tv.code,
            'tournament_id': tv.tournament_id,
            'tournament_name': tv.tournament.name if tv.tournament else None,
            'online': is_online,
            'phone': tv.code in phones,
            'minutes_ago': minutes,
        })
    rows.sort(key=lambda r: (not r['online'], r['minutes_ago'] if r['minutes_ago'] is not None else 10 ** 9))
    return rows, hidden


@input_bp.route('/')
@login_required
def input_index():
    """Input controller landing page."""
    tournaments = Tournament.query.filter_by(is_active=True).all()
    tv_codes = session.get('tv_codes', [])
    tv_rows, hidden_tvs = _tv_rows(tv_codes)
    current_tv_code = session.get('tv_code')
    control_all = session.get('control_all_tvs', False)
    # A TV just paired (QR code or ?pair=CODE) that shows no tournament yet:
    # ask which tournament it should show
    pair_code = (request.args.get('pair') or current_tv_code or '').strip().upper()[:6]
    pair_tv = None
    if pair_code:
        tv = TVSession.query.filter_by(code=pair_code, is_active=True).first()
        if tv and (tv.tournament_id is None or request.args.get('pair')):
            pair_tv = tv
    return render_template('input/index.html',
                          tournaments=tournaments,
                          tv_rows=tv_rows,
                          hidden_tvs=hidden_tvs,
                          online_tv_count=sum(1 for r in tv_rows if r['online'] and not r['phone']),
                          current_tv_code=current_tv_code,
                          tv_codes=tv_codes,
                          control_all=control_all,
                          pair_tv=pair_tv)


@input_bp.route('/tv-devices')
@api_login_required
def tv_devices():
    """For the iPad's TV list: which of the TV pages open right now are on a
    phone, so they are not shown as a working TV."""
    return jsonify({'phones': sorted(_phone_tv_codes())})


@input_bp.route('/tournament/<int:tournament_id>')
@login_required
def input_tournament(tournament_id):
    """Input controller for a specific tournament."""
    tournament = db.get_or_404(Tournament, tournament_id)
    current_match = Match.query.filter_by(tournament_id=tournament_id, is_current=True).first()
    matches = Match.query.filter_by(tournament_id=tournament_id) \
        .order_by(Match.round_number, Match.match_number).all()
    open_matches = [m for m in matches if not m.is_completed]
    done_matches = [m for m in matches if m.is_completed]
    return render_template('input/tournament.html', tournament=tournament, current_match=current_match,
                           matches=open_matches, done_matches=done_matches)


@input_bp.route('/tournament/<int:tournament_id>/remote')
@login_required
def input_remote(tournament_id):
    """Remote control for a tournament."""
    tournament = db.get_or_404(Tournament, tournament_id)
    teams = Team.query.filter_by(tournament_id=tournament_id).all()
    return render_template('input/remote.html', tournament=tournament, teams=teams)


@input_bp.route('/tournament/<int:tournament_id>/ipad')
@login_required
def input_ipad(tournament_id):
    """Combined iPad control - scores + TV remote in one interface."""
    tournament = db.get_or_404(Tournament, tournament_id)
    current_match = Match.query.filter_by(tournament_id=tournament_id, is_current=True).first()
    matches = Match.query.filter_by(tournament_id=tournament_id).order_by(Match.round_number, Match.match_number).all()
    teams = Team.query.all()
    # The TV this browser paired with (QR code): listed here only if it shows
    # this tournament or none yet; never another tournament's screen
    tv_code, tv_unassigned = None, False
    code = session.get('tv_code')
    tv = TVSession.query.filter_by(code=code, is_active=True).first() if code else None
    if tv and tv.tournament_id in (None, tournament_id):
        tv_code = tv.code
        # Only a screen that is on right now is put on this tournament
        tv_unassigned = tv.tournament_id is None and tv.code in _online_tv_codes()
    return render_template('input/ipad.html', tournament=tournament, current_match=current_match, matches=matches,
                           teams=teams, tv_code=tv_code, tv_unassigned=tv_unassigned)


@input_bp.route('/match/<int:match_id>')
@login_required
def input_match(match_id):
    """Input for a specific match."""
    match = db.get_or_404(Match, match_id)
    return render_template('input/match.html', match=match)
