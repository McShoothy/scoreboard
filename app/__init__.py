import functools
import logging
import os
import secrets
import sys
import time

from flask import Flask
from flask_sqlalchemy import SQLAlchemy
from flask_migrate import Migrate
from flask_socketio import SocketIO
from flask_wtf.csrf import CSRFProtect
from config import Config

# The iPad replays the taps it queued while offline in one HTTP long-polling
# payload; engine.io's default refuses a payload of more than 16 packets
# ("Too many packets in payload") and every tap in it is lost.
from engineio.payload import Payload
Payload.max_decode_packets = 500


def _check_socket_session(event=None):
    """Re-check a socket's copy of the login session before each event (see
    app.blueprints.auth.session_admin): a deleted user, changed password or
    logout ends it, so every handler sees the admin as logged out.

    On connect the copy is stamped with the time it was taken, so changing
    your own password keeps the sockets this browser already had open (and
    only those). An unreachable database leaves the session as it is: the
    handler decides (one that needs the login fails, and is retried)."""
    from flask import session
    if 'admin_id' in session:
        from app.blueprints.auth import DB_UNAVAILABLE_ERRORS, session_admin
        if event == 'connect':
            session['socket_since'] = time.monotonic()
        try:
            session_admin()
        except DB_UNAVAILABLE_ERRORS:
            pass  # logged by session_admin


class _CheckedSocketIO(SocketIO):
    """SocketIO whose event handlers all start with _check_socket_session()."""

    def on(self, message, namespace=None):
        register = super().on(message, namespace)
        if message == 'disconnect':
            return register

        def decorator(handler):
            @functools.wraps(handler)
            def checked(*args):
                _check_socket_session(message)
                return handler(*args)
            register(checked)
            return handler
        return decorator


db = SQLAlchemy()
migrate = Migrate()
socketio = _CheckedSocketIO()
csrf = CSRFProtect()

log = logging.getLogger(__name__)

# The hash of the password that older versions gave the first admin when
# ADMIN_PASSWORD was not set. Nobody can be told that password, so an admin
# still holding it is reset from ADMIN_PASSWORD at startup (_ensure_admin).
BUILTIN_DEFAULT_HASH = (
    'scrypt:32768:8:1$D0zJEmIs28mRYCkq$26009d8dff433e1d903b8ee16f17e19429a3e8ce9eb1a7c6ecc77c4a854e0ea0b6'
    'bc4ea85b7b7420f22d23876b8781f21aeec8df7bad52562edf9f1296f8e9d4')

EPHEMERAL_SQLITE_MESSAGE = (
    'No DATABASE_URL: on Heroku the app would use SQLite on the dyno disk and lose all data '
    'at every restart. Add Heroku Postgres (heroku addons:create heroku-postgresql) or set '
    'ALLOW_EPHEMERAL_SQLITE=1.')


def _ephemeral_sqlite_message():
    """EPHEMERAL_SQLITE_MESSAGE, or, when DATABASE_URL IS set but to SQLite,
    the same advice without claiming it is missing."""
    url = os.environ.get('DATABASE_URL', '').strip()
    if not url:
        return EPHEMERAL_SQLITE_MESSAGE
    scheme = url.split(':', 1)[0][:40]  # never the rest: it may hold a password
    return (f'DATABASE_URL points to SQLite ({scheme}:...), not Postgres: on Heroku the app would '
            'keep its data on the dyno disk and lose all of it at every restart. Remove it '
            '(heroku config:unset DATABASE_URL) and add Heroku Postgres (heroku addons:create '
            'heroku-postgresql), or set ALLOW_EPHEMERAL_SQLITE=1.')


def _env_flag(name):
    return os.environ.get(name, '').strip().lower() in ('1', 'true', 'yes', 'on')


def _check_persistent_database(app):
    """On Heroku (DYNO is set) refuse to run on SQLite: the dyno disk is wiped
    at every restart and deploy, taking every tournament and score with it.
    This also fails the release phase (`flask db upgrade`)."""
    if not os.environ.get('DYNO'):
        return
    if not str(app.config.get('SQLALCHEMY_DATABASE_URI') or '').startswith('sqlite'):
        return
    if _env_flag('ALLOW_EPHEMERAL_SQLITE'):
        log.warning('ALLOW_EPHEMERAL_SQLITE is set: running on SQLite on the dyno disk. '
                    'ALL DATA IS LOST at every restart and deploy.')
        return
    message = _ephemeral_sqlite_message()
    log.critical(message)
    raise RuntimeError(message)


def _warn_missing_secret_key(app):
    if app.config.get('SECRET_KEY_FROM_ENV') is not False:
        return  # set in the environment, or a config class that sets it itself
    if os.environ.get('DYNO'):
        log.warning('SECRET_KEY is not set: on Heroku every restart and deploy makes a new one, '
                    'which logs out every admin and iPad. Set it once: '
                    'heroku config:set SECRET_KEY=<long random string>')
    else:
        log.warning('SECRET_KEY is not set: using the key saved in .secret_key. Keep that file '
                    '(a new key logs out every admin and iPad), or set SECRET_KEY.')


def _limit_postgres_waits(app):
    """PostgreSQL: every new connection gets the server-side time limits of
    config.POSTGRES_SESSION_SQL (the client-side ones are connect_args, see
    config.engine_options_for). Not psycogreen: making psycopg2 yield to
    other greenlets while it waits would let requests interleave in the
    middle of database work (SQLite never does), and libpq's connect_timeout
    is not applied then."""
    if not str(app.config.get('SQLALCHEMY_DATABASE_URI') or '').startswith('postgresql'):
        return
    from sqlalchemy import event
    from config import POSTGRES_SESSION_SQL
    with app.app_context():
        engine = db.engine

    @event.listens_for(engine, 'connect')
    def _set_time_limits(dbapi_connection, connection_record):
        cursor = dbapi_connection.cursor()
        try:
            cursor.execute(POSTGRES_SESSION_SQL)
        finally:
            cursor.close()
        # Committed: a SET inside a transaction that is rolled back (the
        # pool does that when a connection is returned) would be undone
        dbapi_connection.commit()


def _detect_async_mode():
    """Pick the Socket.IO async mode matching the server we're running under.

    The old check ("werkzeug.serving" in sys.modules) was always true because
    flask_socketio imports werkzeug.serving, so production ran in threading
    mode under the gevent worker and sent corrupt WebSocket frames: browsers
    silently fell back to HTTP long-polling.
    """
    forced = os.environ.get('SOCKETIO_ASYNC_MODE')
    if forced:
        return forced
    import sys
    if 'gevent' in sys.modules:  # gunicorn's gevent worker patches before importing us
        from gevent import monkey
        if monkey.is_module_patched('socket'):
            return 'gevent'
    if 'eventlet' in sys.modules:  # only if a server already loaded it
        import eventlet.patcher
        if eventlet.patcher.is_monkey_patched('socket'):
            return 'eventlet'
    return 'threading'


_asset_versions = {}


def _flask_cli_command():
    """The `flask` subcommand this process runs ('db', 'run', 'set-admin-password'...),
    or None when it isn't the flask command (gunicorn, pytest, python run.py)."""
    if os.environ.get('FLASK_RUN_FROM_CLI') != 'true':  # set by the flask command
        return None
    args = iter(sys.argv[1:])
    for arg in args:
        if arg in ('-A', '--app', '-e', '--env-file'):
            next(args, None)  # the option's value
        elif not arg.startswith('-'):
            return arg
    return None


def _is_flask_db_command():
    """True when this process is `flask [options] db ...` (Flask-Migrate).

    Those commands manage the schema themselves, so create_app must neither
    run the startup upgrade first (`db current` would upgrade, `db stamp`
    would be pointless) nor query the models: after a model change the
    database lacks the new column until the migration that `db migrate` is
    about to generate exists.
    """
    return _flask_cli_command() == 'db'


def _short_error(exc):
    """The first line of an exception's message (the DB driver's own text)."""
    text = str(getattr(exc, 'orig', None) or exc).strip()
    return (text.splitlines() or [type(exc).__name__])[0][:300]


# On Heroku a dyno that crashes at boot is restarted only after a growing
# cool-off (up to 20 min), so a database blip during a restart would become a
# long outage: keep trying this long first (well inside Heroku's 60 s boot
# limit and gunicorn's 30 s worker timeout, with connect_timeout 5 s).
BOOT_DB_RETRY_S = 18
BOOT_DB_RETRY_PAUSE_S = 2


def _connect_with_retry(check):
    """check() (open one connection); on Heroku retried for BOOT_DB_RETRY_S
    before the last error is raised. Elsewhere one try: the operator is
    watching the terminal."""
    deadline = time.monotonic() + (BOOT_DB_RETRY_S if os.environ.get('DYNO') else 0)
    attempt = 1
    while True:
        try:
            return check()
        except Exception as exc:
            if time.monotonic() + BOOT_DB_RETRY_PAUSE_S >= deadline:
                raise
            log.warning('Cannot connect to the database yet (attempt %d: %s). Trying again in %d s.',
                        attempt, _short_error(exc), BOOT_DB_RETRY_PAUSE_S)
        time.sleep(BOOT_DB_RETRY_PAUSE_S)
        attempt += 1


def _prepare_schema(app):
    """Bring the database schema up to date before anything queries it.

    Normally: run the Alembic migrations (migrations/versions) to head. With
    AUTO_MIGRATE False (the test suite, throwaway databases) the tables are
    created straight from the models with create_all() instead, which is
    faster but never alters an existing table.
    """
    if not app.config.get('AUTO_MIGRATE', True):
        db.create_all()
        return
    from app.db_upgrade import check_connection, upgrade_database
    # Refuse to start either way (gunicorn then exits "Worker failed to
    # boot"; a failed Heroku release phase keeps the old release running),
    # but say which problem it is: an unreachable database is not a failed
    # migration, and restoring a backup would only lose data.
    try:
        _connect_with_retry(check_connection)
    except Exception as exc:
        log.critical(
            'Cannot connect to the database, so the app will not start: %s. '
            'Check DATABASE_URL and that the database is running (Heroku: heroku pg:info). '
            'Do NOT restore a backup: nothing was changed.', _short_error(exc), exc_info=True)
        raise
    try:
        upgrade_database()
    except Exception as exc:
        # Running against a half-upgraded schema would corrupt data or fail mid-event
        log.critical(
            'Database schema upgrade FAILED, so the app will not start: %s. The upgrade was '
            'rolled back and the database is unchanged; restarting retries it safely. Fix the '
            'migration or deploy the previous release. Do NOT restore a backup.',
            _short_error(exc), exc_info=True)
        raise


def _asset_url(filename):
    """URL for a file in app/static with a content hash, so browsers (TVs that
    stay open all day) load the new file after a deploy instead of a cached one."""
    import hashlib
    from flask import current_app, url_for
    version = _asset_versions.get(filename)
    if version is None or current_app.debug:
        path = os.path.join(current_app.static_folder, filename)
        try:
            with open(path, 'rb') as f:
                version = hashlib.md5(f.read()).hexdigest()[:10]
        except OSError:
            version = '0'
        _asset_versions[filename] = version
    return url_for('static', filename=filename, v=version)


# A page that needs nothing from the database or the templates: shown when a
# request failed because the database is unreachable, or for a crash on a TV
# or iPad page. Those pages reload themselves, so a TV that was reloaded
# during an outage comes back on its own instead of staying on an error page.
RETRY_SECONDS = 5
SCREEN_PATHS = ('/display/', '/input/')

_ERROR_PAGE = """<!DOCTYPE html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">{refresh}
<title>{title} - Scoreboard</title>
<style>
html, body {{ height: 100%; margin: 0; }}
body {{ display: flex; align-items: center; justify-content: center; text-align: center;
  background: #111; color: #eee; font-family: system-ui, -apple-system, "Segoe UI", Roboto, sans-serif; }}
main {{ max-width: 42rem; padding: 2rem; }}
h1 {{ font-size: 2.2rem; margin: 0 0 1rem; }}
p {{ font-size: 1.25rem; line-height: 1.5; color: #bbb; }}
a {{ color: #8cf; }}
</style></head>
<body><main><h1>{title}</h1><p>{text}</p>{extra}</main></body></html>
"""


def _error_page(title, text, retry=False, extra=''):
    refresh = f'\n<meta http-equiv="refresh" content="{RETRY_SECONDS}">' if retry else ''
    return _ERROR_PAGE.format(refresh=refresh, title=title, text=text, extra=extra)


def _register_server_error_handlers(app, db_errors):
    """503 when the database is unreachable, and a readable 500 otherwise:
    JSON {error, code} for fetch calls, a page for a browser. A GET of any
    page during a database outage, and a crash on a TV or iPad page, get a
    page that retries every few seconds by itself."""
    from flask import jsonify, request
    from werkzeug.exceptions import InternalServerError

    def respond(status, code, error, title, text, retry=False, extra=''):
        from app.blueprints.auth import wants_json
        try:
            db.session.rollback()
        except Exception:  # noqa: BLE001 - the connection may be gone
            pass
        # /ext/v1 is the token API for scripts and overlays: always JSON
        if wants_json() or request.path.startswith('/ext/'):
            response = jsonify({'error': error, 'code': code})
        else:
            response = app.response_class(_error_page(title, text, retry, extra),
                                          mimetype='text/html')
        response.status_code = status
        response.headers['Cache-Control'] = 'no-store'
        if retry or status == 503:
            response.headers['Retry-After'] = str(RETRY_SECONDS)
        return response

    def database_unavailable(error):
        log.error('Database unreachable for %s %s: %s', request.method, request.path,
                  _short_error(error), exc_info=error)
        if request.method in ('GET', 'HEAD'):
            return respond(503, 'db_unavailable',
                           "The server can't reach its database right now. Try again in a moment.",
                           'Reconnecting to the server…',
                           "The server can't reach its database right now. This page tries "
                           f'again every {RETRY_SECONDS} seconds by itself.', retry=True)
        return respond(503, 'db_unavailable',
                       "The server can't reach its database right now, so this may not have been "
                       'saved. Try again in a moment.',
                       'Not saved: the database is unreachable',
                       "The server can't reach its database right now, so this may not have been "
                       'saved. Wait a moment, go back, check and try again.',
                       extra='<p><a href="javascript:history.back()">Go back</a></p>')

    for exc_class in db_errors:
        app.register_error_handler(exc_class, database_unavailable)

    def server_error(error):
        original = getattr(error, 'original_exception', None)
        if isinstance(original, db_errors):
            return database_unavailable(original)
        json_error = ('Server error: this may not have been done. Try again; if it keeps '
                      'happening, check the server log.')
        if request.method in ('GET', 'HEAD') and request.path.startswith(SCREEN_PATHS):
            return respond(500, 'server_error', json_error, 'Reconnecting to the server…',
                           'The server hit an error. This page tries again every '
                           f'{RETRY_SECONDS} seconds by itself.', retry=True)
        if request.method in ('GET', 'HEAD'):
            return respond(500, 'server_error', json_error, 'Something went wrong',
                           'The server hit an error (500). Reload the page; if it keeps '
                           'happening, check the server log.',
                           extra='<p><a href="">Reload</a></p>')
        return respond(500, 'server_error', json_error, 'Something went wrong',
                       'The server hit an error (500), so this may not have been saved. Go '
                       'back, check and try again; if it keeps happening, check the server log.',
                       extra='<p><a href="javascript:history.back()">Go back</a></p>')

    app.register_error_handler(InternalServerError, server_error)


def create_app(config_class=Config):
    app = Flask(__name__)
    app.config.from_object(config_class)
    from config import engine_options_for
    app.config['SQLALCHEMY_ENGINE_OPTIONS'] = engine_options_for(
        app.config.get('SQLALCHEMY_DATABASE_URI'), app.config.get('SQLALCHEMY_ENGINE_OPTIONS'))
    _check_persistent_database(app)
    _warn_missing_secret_key(app)

    # CSRF protection
    app.config['WTF_CSRF_CHECK_DEFAULT'] = True
    
    db.init_app(app)
    _limit_postgres_waits(app)
    from app.db_upgrade import MIGRATIONS_DIR
    migrate.init_app(app, db, directory=MIGRATIONS_DIR, render_as_batch=True, compare_type=True)
    
    # Import the Socket.IO handlers BEFORE init_app: handlers declared while no
    # server exists are recorded and re-attached on every init_app. Importing
    # them afterwards bound them only to the first server ever created, so a
    # second app instance (tests, CLI, worker reload) silently had none.
    from app.blueprints import socket_events  # noqa: F401
    socketio.init_app(app, cors_allowed_origins="*", async_mode=_detect_async_mode())
    # A new Socket.IO server starts with no connections (see app/presence.py)
    from app import presence, audit
    presence.reset()
    audit.reset_throttle()
    csrf.init_app(app)

    if os.environ.get('DYNO'):
        # Heroku's router puts the client's address in X-Forwarded-For; without
        # this every login attempt would seem to come from the router (one
        # lockout for everyone) and the audit log would show its address.
        from werkzeug.middleware.proxy_fix import ProxyFix
        app.wsgi_app = ProxyFix(app.wsgi_app, x_for=1, x_proto=1)

    # Register blueprints from the new modular structure
    from app.blueprints import register_blueprints
    register_blueprints(app)
    from app.blueprints.auth import DB_UNAVAILABLE_ERRORS, reset_auth_state, session_admin
    reset_auth_state()

    @app.before_request
    def _end_stale_admin_session():
        # A deleted user, a changed password or a logout elsewhere ends the
        # session here, before any route looks at session['admin_id']
        from flask import request, session
        if request.endpoint != 'static' and 'admin_id' in session:
            try:
                session_admin()
            except DB_UNAVAILABLE_ERRORS:
                pass  # the route decides: Health still answers, the rest gets a 503

    _register_cli(app)

    # Exempt API blueprints from CSRF protection
    from app.blueprints.api import api
    from app.blueprints.external_api import external_api
    from app.blueprints.input import input_bp
    
    csrf.exempt(api)
    csrf.exempt(external_api)
    csrf.exempt(input_bp)  # iPad input often uses AJAX/fetch without CSRF token
    
    # Error handlers
    from flask import render_template
    
    @app.errorhandler(404)
    def not_found_error(error):
        return render_template('404.html'), 404

    _register_server_error_handlers(app, DB_UNAVAILABLE_ERRORS)

    from app.brackets import round_title
    app.jinja_env.globals['round_title'] = round_title
    app.jinja_env.globals['asset_url'] = _asset_url

    @app.url_value_preprocessor
    def _reject_out_of_range_ids(endpoint, values):
        # /match/99999999999999 would crash the database query (500); it's a 404
        from flask import abort
        from app.utils import MAX_DB_INT
        if values and any(isinstance(v, int) and not isinstance(v, bool) and not 0 <= v <= MAX_DB_INT
                          for v in values.values()):
            abort(404)

    if _is_flask_db_command():
        return app

    with app.app_context():
        _prepare_schema(app)
        if _flask_cli_command() != 'set-admin-password':  # that command sets it itself
            _ensure_admin()

    return app


def _password_box(lines):
    """A WARNING box that stands out in a scrolling log."""
    width = max(len(line) for line in lines) + 4
    border = '*' * width
    return '\n'.join(['', border, *[f'* {line.ljust(width - 4)} *' for line in lines], border])


def _ensure_admin():
    """Runs after the schema exists, at every start.

    - New database: create user 'admin' with ADMIN_PASSWORD, or, when that
      is not set, with a random password printed once to the log.
    - ADMIN_PASSWORD set and an admin still has the old built-in default
      password (which nobody can be told): it becomes ADMIN_PASSWORD.
    - Old database where no admin has a password at all (f351f40 stored
      none): ADMIN_PASSWORD unlocks one of them.
    A password someone chose is never overwritten from ADMIN_PASSWORD; use
    `flask --app run set-admin-password` for that.
    """
    from app.models import Admin
    from app import audit
    initial_password = os.environ.get('ADMIN_PASSWORD')
    too_short = bool(initial_password) and len(initial_password) < MIN_PASSWORD_LENGTH
    if too_short:
        # The same rule as Admin > Users and set-admin-password
        log.warning('ADMIN_PASSWORD is too short (at least %d characters), so it is NOT used. '
                    'Set a longer one and restart, or run: %s', MIN_PASSWORD_LENGTH,
                    set_password_command('admin'))
        initial_password = None
    if not Admin.query.first():
        default_admin = Admin(username='admin')
        generated = None
        if initial_password:
            default_admin.set_password(initial_password)
        else:
            generated = secrets.token_urlsafe(12)
            default_admin.set_password(generated)
        db.session.add(default_admin)
        audit.record('user.create', 'Default admin "admin" created at startup',
                     details={'username': 'admin', 'from_env': bool(initial_password)})
        db.session.commit()
        if generated:
            why = ('ADMIN_PASSWORD was too short' if too_short
                   else 'no ADMIN_PASSWORD was set')
            log.warning(_password_box([
                f'FIRST LOGIN: {why}, so a random password was made.',
                '',
                '    username: admin',
                f'    password: {generated}',
                '',
                'It is shown only this once. Log in at /login and change it in the',
                'user menu (top right) > Manage Users. Lost it? Run:',
                f'    {set_password_command("admin")}',
            ]))
        else:
            log.warning("Created admin 'admin' with the password from ADMIN_PASSWORD")
        return

    if not Admin.query.filter(Admin.password_hash.isnot(None), Admin.password_hash != '').first():
        if not initial_password:
            log.warning('No admin account has a password, so nobody can log in: set '
                        'ADMIN_PASSWORD and restart, or run: %s', set_password_command())
            return
        admin = (Admin.query.filter_by(username='admin').first()
                 or Admin.query.order_by(Admin.id).first())
        admin.set_password(initial_password)
        audit.record('user.password', f'Password of "{admin.username}" set from ADMIN_PASSWORD '
                     'at startup (no admin had one)', details={'username': admin.username})
        db.session.commit()
        log.warning('No admin had a password: set the password of %r from ADMIN_PASSWORD',
                    admin.username)
        return

    on_default = Admin.query.filter_by(password_hash=BUILTIN_DEFAULT_HASH).order_by(Admin.id).all()
    if on_default and initial_password:
        for admin in on_default:
            admin.set_password(initial_password)
            audit.record('user.password', f'Password of "{admin.username}" set from ADMIN_PASSWORD '
                         'at startup (it still had the built-in default)',
                         details={'username': admin.username})
        db.session.commit()
        log.warning('Set the password of %s from ADMIN_PASSWORD (it was still the built-in default)',
                    ', '.join(repr(a.username) for a in on_default))
    elif on_default:
        log.warning('Admin %s still has the old built-in default password. Set ADMIN_PASSWORD and '
                    'restart, or run: %s',
                    ', '.join(repr(a.username) for a in on_default),
                    set_password_command(on_default[0].username))
    elif initial_password:
        admin = (Admin.query.filter_by(username='admin').first()
                 or Admin.query.order_by(Admin.id).first())
        if admin.check_password(initial_password):
            # The usual restart with the README's command: nothing to warn about
            log.info('ADMIN_PASSWORD is the current password of %r', admin.username)
            return
        # A warning, so it reaches the log (heroku logs): an operator who just
        # set ADMIN_PASSWORD expects it to work
        log.warning('ADMIN_PASSWORD is set but NOT used: every admin already has their own '
                    'password, and that password still works. ADMIN_PASSWORD only applies to a new '
                    'database (or an admin still on the old built-in default). To change a '
                    'password, use the user menu (top right) > Manage Users, or run: %s',
                    set_password_command(admin.username))


# The shortest password accepted (Admin > Users, set-admin-password, ADMIN_PASSWORD)
MIN_PASSWORD_LENGTH = 8


def set_password_command(username=''):
    """The set-admin-password command to suggest in a log line: on Heroku
    the `heroku run` form (the bare command run on a laptop would quietly
    change the laptop's own database instead)."""
    command = 'flask --app run set-admin-password' + (f' {username}' if username else '')
    return f'heroku run "{command}"' if os.environ.get('DYNO') else command


def _database_label(engine):
    """Which database this is, for a message (never the password):
    'postgresql ec2-1-2-3.compute.amazonaws.com:5432/d8abc' or 'sqlite /path/app.db'."""
    url = engine.url
    backend = url.get_backend_name()
    if backend == 'sqlite':
        return f'sqlite {url.database or "(in memory)"}'
    where = f'{url.host or "localhost"}' + (f':{url.port}' if url.port else '')
    return f'{backend} {where}/{url.database or ""}'


def _register_cli(app):
    import click

    @app.cli.command('set-admin-password')
    @click.argument('username', default='admin')
    @click.option('--password', help='The new password (asked for when left out).')
    def set_admin_password(username, password):
        """Set (or reset) an admin's password; creates the admin if missing.

        Works without the event server running, e.g. after a lost password:
        flask --app run set-admin-password admin
        (Heroku, keep the quotes: heroku run "flask --app run set-admin-password admin")
        Every browser and iPad logged in as that user is logged out.
        """
        from app.models import Admin
        from app import audit
        username = (username or '').strip()
        if not username or len(username) > 80:
            raise click.UsageError('USERNAME must be 1-80 characters.')
        too_short = f'The password must be at least {MIN_PASSWORD_LENGTH} characters.'

        def checked(value):
            # Checked before the confirmation prompt: click shows the
            # error and asks again instead of after typing it twice
            if len(value) < MIN_PASSWORD_LENGTH:
                # click hides the reason for a hidden input: say it here
                click.echo(too_short, err=True)
                raise click.UsageError(too_short)
            return value

        if password is None:
            password = click.prompt(f'New password for {username}', hide_input=True,
                                    confirmation_prompt=True, value_proc=checked)
        if len(password) < MIN_PASSWORD_LENGTH:
            raise click.UsageError(too_short)
        admin = Admin.query.filter_by(username=username).first()
        created = admin is None
        if created:
            admin = Admin(username=username)
            db.session.add(admin)
        admin.set_password(password)
        admin.is_active = True
        db.session.flush()
        if created:
            audit.record('user.create', f'Admin user "{username}" created with set-admin-password',
                         details={'user_id': admin.id, 'username': username})
        else:
            audit.record('user.password', f'Password of "{username}" set with set-admin-password',
                         details={'user_id': admin.id, 'username': username})
        db.session.commit()
        click.echo(f'{"Created admin" if created else "Password set for"} {username!r} in the '
                   f'database {_database_label(db.engine)}. Log in at /login.')
        if not os.environ.get('DYNO') and not os.environ.get('DATABASE_URL'):
            click.echo('That is the database on this computer. If the app runs on Heroku, use: '
                       f'heroku run "flask --app run set-admin-password {username}"')
