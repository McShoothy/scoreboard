import logging
import os
import sys

from flask import Flask
from flask_sqlalchemy import SQLAlchemy
from flask_migrate import Migrate
from flask_socketio import SocketIO
from flask_wtf.csrf import CSRFProtect
from config import Config

db = SQLAlchemy()
migrate = Migrate()
socketio = SocketIO()
csrf = CSRFProtect()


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


def _is_flask_db_command():
    """True when this process is `flask [options] db ...` (Flask-Migrate).

    Those commands manage the schema themselves, so create_app must neither
    run the startup upgrade first (`db current` would upgrade, `db stamp`
    would be pointless) nor query the models: after a model change the
    database lacks the new column until the migration that `db migrate` is
    about to generate exists.
    """
    if os.environ.get('FLASK_RUN_FROM_CLI') != 'true':  # set by the flask command
        return False
    args = iter(sys.argv[1:])
    for arg in args:
        if arg in ('-A', '--app', '-e', '--env-file'):
            next(args, None)  # the option's value
        elif not arg.startswith('-'):
            return arg == 'db'
    return False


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
    from app.db_upgrade import upgrade_database
    try:
        upgrade_database()
    except Exception:
        # Running against a half-upgraded schema would corrupt data or fail
        # mid-event: refuse to start (gunicorn then exits "Worker failed to
        # boot"; a failed Heroku release phase keeps the old release running).
        logging.getLogger(__name__).critical(
            'Database schema upgrade FAILED; the app will not start. '
            'Restore the backup or fix the migration, then deploy again.', exc_info=True)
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


def create_app(config_class=Config):
    app = Flask(__name__)
    app.config.from_object(config_class)
    
    # CSRF protection
    app.config['WTF_CSRF_CHECK_DEFAULT'] = True
    
    db.init_app(app)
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

    # Register blueprints from the new modular structure
    from app.blueprints import register_blueprints
    register_blueprints(app)
    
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
        _ensure_admin()

    return app


def _ensure_admin():
    """Runs after the schema exists. Creates the default admin on a new
    database; on an old one where no admin has a password (f351f40 checked a
    hard-coded hash and stored none), ADMIN_PASSWORD unlocks one of them."""
    from app.models import Admin
    from app import audit
    log = logging.getLogger(__name__)
    initial_password = os.environ.get('ADMIN_PASSWORD')
    if not Admin.query.first():
        # Password hash is pre-computed using werkzeug.security.generate_password_hash
        # NEVER store plaintext passwords in code
        default_admin = Admin(username='admin')
        if initial_password:
            default_admin.set_password(initial_password)
        else:
            # Pre-computed hash of the built-in default password.
            default_admin.password_hash = 'scrypt:32768:8:1$D0zJEmIs28mRYCkq$26009d8dff433e1d903b8ee16f17e19429a3e8ce9eb1a7c6ecc77c4a854e0ea0b6bc4ea85b7b7420f22d23876b8781f21aeec8df7bad52562edf9f1296f8e9d4'
            log.warning(
                "Created default admin 'admin' with the built-in default password. "
                "Change it immediately, or set ADMIN_PASSWORD before first start.")
        db.session.add(default_admin)
        audit.record('user.create', 'Default admin "admin" created at startup',
                     details={'username': 'admin', 'from_env': bool(initial_password)})
        db.session.commit()
    elif not Admin.query.filter(Admin.password_hash.isnot(None), Admin.password_hash != '').first():
        if not initial_password:
            log.warning('No admin account has a password, so nobody can log in: '
                        'set ADMIN_PASSWORD and restart to set one.')
            return
        admin = (Admin.query.filter_by(username='admin').first()
                 or Admin.query.order_by(Admin.id).first())
        admin.set_password(initial_password)
        audit.record('user.password', f'Password of "{admin.username}" set from ADMIN_PASSWORD '
                     'at startup (no admin had one)', details={'username': admin.username})
        db.session.commit()
        log.warning('No admin had a password: set the password of %r from ADMIN_PASSWORD',
                    admin.username)
