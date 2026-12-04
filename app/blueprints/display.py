"""
Display blueprint - TV display routes.
"""
from flask import Blueprint, jsonify, render_template, request, session, url_for
import qrcode
import io
import base64

from app import db, audit, presence
from app.models import DisplayState, Tournament, Match, Team, TVSession
from app import tournament_state
from app.utils import generate_theme_css, get_theme

display = Blueprint('display', __name__)


@display.route('/')
def display_index():
    """TV display landing page - shows QR code for pairing."""
    
    # Create or get TV session for this display
    tv_session_id = session.get('tv_session_id')
    tv_session = None
    
    if tv_session_id:
        tv_session = db.session.get(TVSession, tv_session_id)
        if tv_session and not tv_session.is_active:
            tv_session = None
    
    if not tv_session:
        # Create new TV session
        tv_session = TVSession(code=TVSession.generate_code())
        db.session.add(tv_session)
        # Anyone can open this page: rate-limited per address so the log
        # can't be flooded
        skipped = audit.allow(('tv.create', request.remote_addr))
        if skipped is not None:
            audit.record('tv.create', f'New screen {tv_session.code} opened the display page',
                         details={'code': tv_session.code, 'ip': request.remote_addr,
                                  'skipped_before': skipped},
                         source='display', actor=f'tv:{tv_session.code}')
        db.session.commit()
        session['tv_session_id'] = tv_session.id
    
    # Generate QR code
    pair_url = request.url_root.rstrip('/') + url_for('auth.pair_tv', code=tv_session.code)
    
    qr = qrcode.QRCode(version=1, box_size=10, border=2)
    qr.add_data(pair_url)
    qr.make(fit=True)
    qr_img = qr.make_image(fill_color="#ff6b00", back_color="#14141f")
    
    buffer = io.BytesIO()
    qr_img.save(buffer, format='PNG')
    qr_base64 = base64.b64encode(buffer.getvalue()).decode()
    
    return render_template('display/index.html', 
                          tv_session=tv_session,
                          qr_code=qr_base64,
                          pair_url=pair_url)


@display.route('/tournament/<int:tournament_id>')
def display_tournament(tournament_id):
    """Display a tournament."""
    tournament = db.get_or_404(Tournament, tournament_id)
    matches = Match.query.filter_by(tournament_id=tournament_id).order_by(Match.round_number, Match.match_number).all()
    current_match = Match.query.filter_by(tournament_id=tournament_id, is_current=True).first()
    return render_template('display/tournament.html', tournament=tournament, matches=matches,
                           current_match=current_match,
                           view=tournament_state.bracket_view(tournament, matches))


# A bracket column taller than this many matches is unreadable on a 1080p
# TV once the whole tree is scaled to fit the screen height (a 720p screen
# asks for fewer: ?rows=4); more columns side by side than WIDE_BRACKET are
# too small across the width
BIG_ROUND = 8
WIDE_BRACKET = 8


def _open_focus(matches):
    """The match the bracket is about now: the live one, else the next one
    that can be played, else the next one still open."""
    order = sorted(matches, key=lambda m: (m.round_number, m.match_number, m.id))
    for test in (lambda m: m.is_current and not m.is_completed,
                 lambda m: not m.is_completed and m.team1_id and m.team2_id,
                 lambda m: not m.is_completed):
        found = next((m for m in order if test(m)), None)
        if found:
            return found
    return None


def _sections(match, count, parts):
    """Which of `parts` equal slices of the tree (1-based) a match belongs
    to: round r match n feeds round r+1 match ceil(n/2), so the first half
    of every round is one half of the tree, and so on."""
    c, n = count[match.round_number], match.match_number
    if c >= parts:
        return {-(-n * parts // c)}
    span = parts // c
    return set(range((n - 1) * span + 1, n * span + 1))


def elimination_focus(tournament, matches, rows=BIG_ROUND):
    """For a big elimination bracket (16+ teams), the part a TV can show
    readably: (matches to show, note for the header or None).

    - big rounds that are over are left out (their winners are in the next
      round);
    - a round still too tall (round 1 of 32 teams) shows only the half (or
      quarter) of the tree with the live match;
    - a double-elimination bracket too wide shows the winners or the losers
      side (with the grand final), whichever the live match is in.
    Smaller brackets are shown whole."""
    fmt = tournament.format or 'single_elimination'
    if fmt not in tournament_state.ELIMINATION_FORMATS or not matches:
        return matches, None
    count = {}
    for m in matches:
        count[m.round_number] = count.get(m.round_number, 0) + 1
    if max(count.values()) <= rows and len(count) <= WIDE_BRACKET:
        return matches, None

    notes = []
    focus = _open_focus(matches)
    shown = matches
    if fmt == 'double_elimination' and len(count) > WIDE_BRACKET and focus:
        losers = focus.match_type == 'losers_bracket'
        shown = [m for m in shown if m.match_type in ('finals', 'finals_reset')
                 or (m.match_type == 'losers_bracket') == losers]
        notes.append('Losers bracket' if losers else 'Winners bracket')

    # (only rounds still shown: the other side of a double elimination is
    # not 'finished' just because none of its matches are left in `shown`)
    done = {r for r in {m.round_number for m in shown} if count[r] > max(2, rows // 2)
            and all(m.is_completed for m in shown if m.round_number == r)}
    if done and any(m.round_number not in done for m in shown):
        shown = [m for m in shown if m.round_number not in done]
        notes.append('finished rounds hidden')

    splittable = [m for m in shown if m.match_type == 'bracket']
    parts = 1
    while splittable and max(count[m.round_number] for m in splittable) / parts > rows:
        parts *= 2
    if parts > 1:
        anchor = focus if focus in splittable else _open_focus(splittable)
        if anchor:
            part = min(_sections(anchor, count, parts))
            shown = [m for m in shown
                     if m.match_type != 'bracket' or part in _sections(m, count, parts)]
            notes.append(('top half' if part == 1 else 'bottom half') if parts == 2
                         else f'part {part} of {parts}')
    if not notes:
        return matches, None
    note = ', '.join(notes)
    return shown, note[0].upper() + note[1:]


def _text_on(color):
    """Text colour readable on a background of `color` (a theme's primary):
    white, unless the colour is very light (the hacker theme's green)."""
    c = (color or '').strip().lstrip('#')
    if len(c) == 3:
        c = ''.join(x * 2 for x in c)
    try:
        rgb = [int(c[i:i + 2], 16) / 255 for i in (0, 2, 4)]
    except ValueError:
        return '#fff'
    lin = [v / 12.92 if v <= 0.03928 else ((v + 0.055) / 1.055) ** 2.4 for v in rgb]
    luminance = 0.2126 * lin[0] + 0.7152 * lin[1] + 0.0722 * lin[2]
    return '#0a0a12' if luminance > 0.4 else '#fff'


@display.route('/bracket/<int:tournament_id>')
def display_bracket(tournament_id):
    """Dedicated bracket display - optimized for TV screens."""
    tournament = db.get_or_404(Tournament, tournament_id)
    matches = Match.query.filter_by(tournament_id=tournament_id).order_by(Match.round_number, Match.match_number).all()
    teams = Team.query.join(Match, (Match.team1_id == Team.id) | (Match.team2_id == Team.id)).filter(Match.tournament_id == tournament_id).distinct().all()
    standings = []
    shown = matches
    if (tournament.format or '') in tournament_state.GROUP_FORMATS and matches:
        # Every round of a group stage side by side is unreadable on a TV:
        # show the standings, the group round being played (or the last one)
        # and, with playoffs, the playoff tree.
        standings = tournament_state.display_standings(tournament, matches)
        group = [m for m in matches if m.match_type == 'group']
        live = [m for m in group if not m.is_completed]
        focus = min((m.round_number for m in live), default=None)
        if focus is None and group:
            focus = max(m.round_number for m in group)
        shown = [m for m in matches if m.match_type != 'group' or m.round_number == focus]
    # ?rows=N: the most matches a column may have on this screen (the page
    # asks for fewer on a small TV)
    rows = request.args.get('rows', type=int) or BIG_ROUND
    shown, focus_note = elimination_focus(tournament, shown, rows=max(2, min(rows, 16)))
    registered = Team.query.filter_by(tournament_id=tournament_id).count()
    # The TV's theme (the bracket is a page of its own inside the TV page);
    # read only: no display state is created for a page view
    state = DisplayState.query.filter_by(tournament_id=tournament_id).first()
    theme_id = (state.theme if state else None) or 'dark-orange'
    theme = get_theme(theme_id)
    return render_template('display/bracket.html', tournament=tournament, matches=shown, teams=teams,
                           all_matches=matches, standings=standings, registered=registered,
                           focus_note=focus_note,
                           forfeit_ids=tournament_state.forfeit_match_ids(tournament_id),
                           theme_id=theme_id, theme_css=generate_theme_css(theme_id),
                           theme_light=theme.get('type') == 'light',
                           text_on_primary=_text_on(theme.get('primary')),
                           view=tournament_state.bracket_view(tournament, matches))


@display.route('/scoreboard/<int:tournament_id>')
def display_scoreboard(tournament_id):
    """Display the scoreboard."""
    tournament = db.get_or_404(Tournament, tournament_id)
    current_match = Match.query.filter_by(tournament_id=tournament_id, is_current=True).first()
    # Nothing live: say where the tournament stands (finished: the champion)
    outcome = None if current_match else tournament_state.outcome(tournament)
    return render_template('display/scoreboard.html', tournament=tournament, current_match=current_match,
                           outcome=outcome)


def _viewer_request():
    """?view=1: a spectator watching (links on the public pages). Such a page
    is not an event TV: it gets no TV session, so it is not counted on the
    health page, not offered in the iPad's TV list and has no pairing code."""
    return (request.args.get('view') or '').strip().lower() in ('1', 'true', 'yes')


@display.route('/watch')
def display_watch():
    """Public page: pick a tournament to watch (spectators), or set this
    browser up as an event TV (the pairing screen)."""
    tournaments = Tournament.query.filter_by(is_active=True).order_by(Tournament.id.desc()).all()
    order = {'in_progress': 0, 'ready': 1, 'registration': 2, 'completed': 3}
    tournaments.sort(key=lambda t: order.get(t.status, 4))
    return render_template('display/watch.html', tournaments=tournaments)


@display.route('/live/<int:tournament_id>')
def display_live(tournament_id):
    """Dynamic TV display controlled by iPad remote. With ?view=1 the same
    page for a spectator (no TV session, see _viewer_request)."""
    tournament = db.get_or_404(Tournament, tournament_id)
    if _viewer_request():
        return render_template('display/live.html', tournament=tournament, tv_session=None,
                               qr_code=None, pair_url=None, viewer=True)
    
    # Create or get TV session
    tv_session_id = session.get('tv_session_id')
    tv_session = None
    
    if tv_session_id:
        tv_session = TVSession.query.filter_by(id=tv_session_id, is_active=True).first()
    
    if not tv_session:
        tv_session = TVSession(
            code=TVSession.generate_code(),
            tournament_id=tournament_id
        )
        db.session.add(tv_session)
        skipped = audit.allow(('tv.assign', request.remote_addr))  # public page: rate-limited
        if skipped is not None:
            audit.record('tv.assign', f'New screen {tv_session.code} opened {tournament.name}',
                         tournament_id=tournament_id,
                         details={'code': tv_session.code, 'before_tournament_id': None,
                                  'after_tournament_id': tournament_id,
                                  'ip': request.remote_addr, 'skipped_before': skipped},
                         source='display', actor=f'tv:{tv_session.code}')
        db.session.commit()
        session['tv_session_id'] = tv_session.id
    else:
        if tv_session.tournament_id != tournament_id:
            before = tv_session.tournament_id
            tv_session.tournament_id = tournament_id
            audit.record('tv.assign', f'Screen {tv_session.code} switched to {tournament.name}',
                         tournament_id=tournament_id,
                         details={'code': tv_session.code, 'before_tournament_id': before,
                                  'after_tournament_id': tournament_id}, source='display')
            db.session.commit()
    
    # Generate QR code
    pair_url = url_for('auth.pair_tv', code=tv_session.code, _external=True)
    qr = qrcode.QRCode(version=1, box_size=10, border=2)
    qr.add_data(pair_url)
    qr.make(fit=True)
    qr_img = qr.make_image(fill_color="#ff6b00", back_color="#14141f")
    
    buffered = io.BytesIO()
    qr_img.save(buffered, format="PNG")
    qr_base64 = base64.b64encode(buffered.getvalue()).decode()
    
    return render_template('display/live.html', 
                         tournament=tournament, 
                         tv_session=tv_session,
                         qr_code=qr_base64,
                         pair_url=pair_url)


@display.route('/outcome/<int:tournament_id>')
def display_outcome(tournament_id):
    """Where the tournament stands (public): finished, champion, standings and
    what it is waiting for. Used by the TVs and the iPad."""
    tournament = db.session.get(Tournament, tournament_id)
    if not tournament:
        return jsonify({'error': 'Tournament not found', 'code': 'not_found'}), 404
    return jsonify(tournament_state.outcome(tournament))


@display.route('/controllers/<int:tournament_id>')
def display_controllers(tournament_id):
    """Is a controller (a logged-in iPad or admin page following this
    tournament) connected right now? The TV hides its pairing badge then."""
    online = any(c.get('kind') == 'controller' and c.get('tournament_id') == tournament_id
                 for c in presence.connections())
    return jsonify({'tournament_id': tournament_id, 'online': online})
