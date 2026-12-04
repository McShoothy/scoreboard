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


class Config:
    SECRET_KEY = get_secret_key()
    # False: the key came from (or was just written to) the .secret_key file;
    # create_app logs a warning (on Heroku that file is new at every restart)
    SECRET_KEY_FROM_ENV = bool(os.environ.get('SECRET_KEY'))
    SQLALCHEMY_DATABASE_URI = get_database_url()
    SQLALCHEMY_TRACK_MODIFICATIONS = False
    # Test each pooled connection before use: after a Postgres restart or
    # failover (Heroku maintenance) the pool holds dead connections, and the
    # first score tap or page on each of them would fail instead of reconnecting
    SQLALCHEMY_ENGINE_OPTIONS = {'pool_pre_ping': True}
    # Run the Alembic migrations (migrations/) to the latest revision at
    # startup. Only the test suite turns this off (it builds its throwaway
    # databases with create_all() instead, see app._prepare_schema).
    AUTO_MIGRATE = True
    # Blocks cross-site form posts riding on the admin's login cookie
    SESSION_COOKIE_SAMESITE = 'Lax'
    SESSION_COOKIE_HTTPONLY = True
