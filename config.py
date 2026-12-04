import os
import secrets

try:
    from dotenv import load_dotenv
    load_dotenv()
except ImportError:  # python-dotenv is optional
    pass

basedir = os.path.abspath(os.path.dirname(__file__))


def get_secret_key():
    """Get or generate a secure secret key"""
    # First check environment variable
    key = os.environ.get('SECRET_KEY')
    if key:
        return key
    
    # Check for a key file
    key_file = os.path.join(basedir, '.secret_key')
    if os.path.exists(key_file):
        with open(key_file, 'r') as f:
            return f.read().strip()
    
    # Generate a new key and save it
    key = secrets.token_hex(32)
    with open(key_file, 'w') as f:
        f.write(key)
    return key


def get_database_url():
    url = os.environ.get('DATABASE_URL')
    if not url:
        return 'sqlite:///' + os.path.join(basedir, 'tournament.db')
    # Heroku still hands out "postgres://", which SQLAlchemy 1.4+ rejects.
    # Name the driver too: psycopg2 is the one in requirements.txt, while
    # SQLAlchemy 2.1 would pick psycopg (v3) for a bare "postgresql://".
    for prefix in ('postgres://', 'postgresql://'):
        if url.startswith(prefix):
            return 'postgresql+psycopg2://' + url[len(prefix):]
    return url


# PostgreSQL only (create_app adds them when the database is PostgreSQL;
# sqlite3 rejects these arguments). psycopg2 waits for the database inside C,
# and the event server is ONE gevent worker: while one query waits, every TV,
# iPad and the Health page wait with it, and gunicorn kills the worker (and
# its in-memory state) after 30 s. So every wait is bounded and fails fast
# instead (a 503 or an unacknowledged tap that the iPad sends again):
POSTGRES_CONNECT_ARGS = {
    # a database host that doesn't answer (failover, network down)
    'connect_timeout': 5,
    # a connection whose other end silently went away (TCP keepalives, and
    # tcp_user_timeout for data the server never acknowledges; Linux)
    'keepalives': 1,
    'keepalives_idle': 10,
    'keepalives_interval': 5,
    'keepalives_count': 3,
    'tcp_user_timeout': 15000,
}
# Run on every new PostgreSQL connection (app._limit_postgres_waits; a SET,
# not a libpq "options" startup parameter, which PgBouncer refuses): a slow
# query, or one waiting behind a lock (an open `heroku pg:psql` transaction,
# a migration), is cancelled by the server. They apply to the startup and
# release-phase migrations too: migrations/env.py sets a longer lock_timeout,
# but statement_timeout still caps each migration statement at 10 s (plenty
# for this app's small tables; a failed upgrade is rolled back, so it can simply
# be run again).
POSTGRES_SESSION_SQL = "SET statement_timeout = '10s'; SET lock_timeout = '3s'"
POSTGRES_ENGINE_OPTIONS = {
    # waiting for a free pooled connection
    'pool_timeout': 10,
}


def engine_options_for(uri, options):
    """SQLALCHEMY_ENGINE_OPTIONS for the database at `uri`: `options`, plus
    the PostgreSQL time limits above when it is PostgreSQL. Arguments set
    in `options` itself win."""
    options = dict(options or {})
    if not str(uri or '').startswith('postgresql'):
        return options
    for key, value in POSTGRES_ENGINE_OPTIONS.items():
        options.setdefault(key, value)
    options['connect_args'] = {**POSTGRES_CONNECT_ARGS, **(options.get('connect_args') or {})}
    return options


class Config:
    SECRET_KEY = get_secret_key()
    # False: the key came from (or was just written to) the .secret_key file;
    # create_app logs a warning (on Heroku that file is new at every restart)
    SECRET_KEY_FROM_ENV = bool(os.environ.get('SECRET_KEY'))
    SQLALCHEMY_DATABASE_URI = get_database_url()
    SQLALCHEMY_TRACK_MODIFICATIONS = False
    # Test each pooled connection before use: after a Postgres restart or
    # failover (Heroku maintenance) the pool holds dead connections, and the
    # first score tap or page on each of them would fail instead of reconnecting.
    # On PostgreSQL create_app adds time limits (engine_options_for).
    SQLALCHEMY_ENGINE_OPTIONS = {'pool_pre_ping': True}
    # Run the Alembic migrations (migrations/) to the latest revision at
    # startup. Only the test suite turns this off (it builds its throwaway
    # databases with create_all() instead, see app._prepare_schema).
    AUTO_MIGRATE = True
    # Blocks cross-site form posts riding on the admin's login cookie
    SESSION_COOKIE_SAMESITE = 'Lax'
    SESSION_COOKIE_HTTPONLY = True
