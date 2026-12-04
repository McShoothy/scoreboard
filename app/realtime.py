"""
Real-time (Socket.IO) broadcasts to monitors and controllers.

Every scoreboard-affecting change goes through these helpers so all monitors
receive the same payload no matter which path made the change (iPad socket,
internal API, external token API or the admin match editor).

Events are broadcast to every client; each payload carries ``tournament_id``
so a display can ignore other tournaments, and resync itself when it sees an
update for a match in its tournament that it is not currently showing.

Each helper also stamps the tournament's last activity in app.presence (shown
on the admin health page).
"""
import hashlib
import os

from app import presence, socketio

_server_version = []


def server_version():
    """What code this server runs, sent to every page on connect
    ('server_info'): a page that saw another version before its reconnect
    reloads itself. A hash of the app's code, templates and static files:
    it changes exactly when the deployed code changes, also where there is
    no .git (Heroku), and not when only a config var changes (so the screens
    don't reload for a config release)."""
    if not _server_version:
        root = os.path.dirname(os.path.abspath(__file__))
        digest = hashlib.sha1()
        for folder, dirs, files in os.walk(root):
            dirs[:] = sorted(d for d in dirs if d != '__pycache__')
            for name in sorted(files):
                if not name.endswith(('.py', '.js', '.css', '.html')):
                    continue
                path = os.path.join(folder, name)
                digest.update(os.path.relpath(path, root).encode())
                try:
                    with open(path, 'rb') as f:
                        digest.update(f.read())
                except OSError:
                    pass
        _server_version.append(digest.hexdigest()[:12])
    return _server_version[0]


def _team(team):
    return team.to_dict() if team else None


def _round_label(match):
    from app.brackets import round_title
    from app.models import Match
    rounds = [r for (r,) in Match.query.with_entities(Match.round_number)
              .filter_by(tournament_id=match.tournament_id).distinct()]
    return round_title(match.tournament, match.round_number, rounds)


def match_summary(match):
    """Compact match payload used for 'next match' announcements."""
    if not match:
        return None
    return {
        'match_id': match.id,
        'round': match.round_number,
        'round_label': _round_label(match),
        'match_type': match.match_type,
        'team1': _team(match.team1),
        'team2': _team(match.team2),
    }


def emit_score_update(match, **extra):
    presence.note_activity(match.tournament_id)
    socketio.emit('score_update', {
        'match_id': match.id,
        'tournament_id': match.tournament_id,
        'team1_score': match.team1_score,
        'team2_score': match.team2_score,
        **extra,
    })


def emit_match_complete(match, next_current=None, **extra):
    presence.note_activity(match.tournament_id)
    socketio.emit('match_complete', {
        'match_id': match.id,
        'tournament_id': match.tournament_id,
        'winner_id': match.winner_id,
        'winner': _team(match.winner),
        'team1_score': match.team1_score,
        'team2_score': match.team2_score,
        'next_match_id': match.next_match_id,
        'next_match': match_summary(next_current),
        **extra,
    })
    emit_bracket_update(match.tournament_id)


def emit_current_match_changed(match):
    """The tournament's current match is `match` (or its teams changed): the
    team ids let an iPad already on this match notice a team change."""
    presence.note_activity(match.tournament_id)
    socketio.emit('current_match_changed', {
        'match_id': match.id,
        'tournament_id': match.tournament_id,
        'team1_id': match.team1_id,
        'team2_id': match.team2_id,
    })


def emit_bracket_update(tournament_id):
    presence.note_activity(tournament_id)
    socketio.emit('bracket_update', {'tournament_id': tournament_id})


# ==================== Display state ====================

def display_payload(state):
    """Full display state for a monitor: mode, theme, current/next match."""
    from app import db
    from app.models import Match, Team, Tournament
    from app.utils import generate_theme_css

    result = state.to_dict()
    tournament = db.session.get(Tournament, state.tournament_id) if state.tournament_id else None
    if tournament:
        result['tournament'] = tournament.to_dict()
        current = Match.query.filter_by(tournament_id=tournament.id, is_current=True).first()
        if current:
            result['current_match'] = current.to_dict()
            if state.mode == 'waiting':
                result['next_match'] = match_summary(current)
            elif state.mode == 'scoreboard':
                # The match really played next (same order as the bracket
                # picks it); None while it waits on this match's result
                from app.brackets import upcoming_match
                upcoming = upcoming_match(tournament.id, current)
                if upcoming:
                    result['next_match'] = {**match_summary(upcoming),
                                            'is_finals': upcoming.match_type in ('finals', 'finals_reset')
                                            or (upcoming.match_type == 'bracket'
                                                and upcoming.next_match_id is None)}
    if state.winner_team_id:
        winner = db.session.get(Team, state.winner_team_id)
        if winner:
            result['winner_team'] = winner.to_dict()
    result['theme_css'] = generate_theme_css(result['theme'])
    return result


def emit_display_update(state):
    presence.note_activity(state.tournament_id)
    socketio.emit('display_update', display_payload(state))
