"""
Render every page and syntax-check each inline <script> with Node.

A single stray bracket in an inline script stops the whole block from running
(this once disabled every control on the iPad page), and nothing on the
server side notices. Skipped when node is not installed.
"""
import json
import re
import shutil
import subprocess

import pytest

from app import db
from app.brackets import generate_bracket
from app.models import Match, Team, Tournament

NODE = shutil.which('node')
pytestmark = pytest.mark.skipif(not NODE, reason='node not installed')

SCRIPT_RE = re.compile(r'<script(?![^>]*\b(?:src=|type="application/json"))[^>]*>(.*?)</script>', re.S | re.I)
JSON_BLOCK_RE = re.compile(r'<script[^>]*\btype="application/json"[^>]*>(.*?)</script>', re.S | re.I)


@pytest.fixture
def pages(app, authenticated_client):
    with app.app_context():
        urls = ['/', '/login', '/register/', '/display/', '/input/', '/admin/', '/admin/teams',
                '/admin/tournaments', '/admin/users', '/admin/api-tokens', '/admin/health']
        for fmt in ('single_elimination', 'double_elimination', 'round_robin_playoffs', 'swiss'):
            t = Tournament(name=fmt, format=fmt, registration_code=fmt[:6].upper())
            db.session.add(t)
            db.session.commit()
            ids = []
            for i in range(5):
                team = Team(name=f"It's {i} <b>", player1="O'Brien", player2='x', tournament_id=t.id)
                db.session.add(team)
                db.session.commit()
                ids.append(team.id)
            generate_bracket(t.id, fmt, ids)
            mid = Match.query.filter_by(tournament_id=t.id, is_current=True).first().id
            urls += [f'/admin/tournaments/{t.id}', f'/admin/tournament/{t.id}/registrations',
                     f'/input/tournament/{t.id}', f'/input/tournament/{t.id}/ipad',
                     f'/input/tournament/{t.id}/remote', f'/input/match/{mid}',
                     f'/display/tournament/{t.id}', f'/display/bracket/{t.id}',
                     f'/display/scoreboard/{t.id}', f'/display/live/{t.id}',
                     f'/register/tournament/{t.registration_code}']
    return urls


def test_inline_scripts_parse(authenticated_client, pages, tmp_path):
    failures = []
    for url in pages:
        resp = authenticated_client.get(url)
        assert resp.status_code == 200, url
        html = resp.get_data(as_text=True)
        for block in JSON_BLOCK_RE.findall(html):
            try:
                json.loads(block)
            except ValueError as e:
                failures.append(f'{url} page-config is not valid JSON: {e}')
        for i, script in enumerate(SCRIPT_RE.findall(html)):
            if not script.strip():
                continue
            f = tmp_path / f'script_{len(failures)}_{i}.js'
            f.write_text(script)
            result = subprocess.run([NODE, '--check', str(f)], capture_output=True, text=True)
            if result.returncode:
                failures.append(f'{url} script #{i}: {result.stderr.strip().splitlines()[-1]}')
    assert not failures, '\n'.join(failures)


STATIC_JS_RE = re.compile(r'<script[^>]*\bsrc="(/static/[^"?]+)(?:\?[^"]*)?"', re.I)
STATIC_CSS_RE = re.compile(r'<link[^>]*\bhref="(/static/[^"?]+\.css)(?:\?[^"]*)?"', re.I)


def test_static_js_files_parse():
    """Every JavaScript file in app/static must parse."""
    import pathlib
    root = pathlib.Path(__file__).resolve().parent.parent / 'app' / 'static'
    failures = []
    for f in sorted(root.rglob('*.js')):
        result = subprocess.run([NODE, '--check', str(f)], capture_output=True, text=True)
        if result.returncode:
            failures.append(f'{f.relative_to(root)}: {result.stderr.strip().splitlines()[-1]}')
    assert not failures, '\n'.join(failures)


def test_referenced_static_assets_exist(authenticated_client, pages):
    """Every /static script or stylesheet a page links to must be served."""
    missing = set()
    for url in pages:
        html = authenticated_client.get(url).get_data(as_text=True)
        for asset in STATIC_JS_RE.findall(html) + STATIC_CSS_RE.findall(html):
            if authenticated_client.get(asset).status_code != 200:
                missing.add(f'{url} -> {asset}')
    assert not missing, '\n'.join(sorted(missing))


def test_no_space_mangled_selectors():
    """A formatter once turned `.mode-btn[data-mode=...]` into `.mode - btn[data - mode=...]`,
    which throws at runtime (invalid selector). Catch that in any page's JavaScript."""
    import pathlib
    root = pathlib.Path(__file__).resolve().parent.parent / 'app'
    bad = re.compile(r'''(?:querySelector(?:All)?|closest|matches)\(\s*[`'"][^`'"]*?\w \- \w''')
    hits = []
    for f in list(root.rglob('*.js')) + list(root.rglob('*.html')):
        for n, line in enumerate(f.read_text().splitlines(), 1):
            if bad.search(line):
                hits.append(f'{f.relative_to(root)}:{n}: {line.strip()}')
    assert not hits, '\n'.join(hits)
