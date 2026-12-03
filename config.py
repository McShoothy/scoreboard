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
    # Heroku still hands out "postgres://", which SQLAlchemy 1.4+ rejects
    if url.startswith('postgres://'):
        url = 'postgresql://' + url[len('postgres://'):]
    return url


class Config:
    SECRET_KEY = get_secret_key()
    SQLALCHEMY_DATABASE_URI = get_database_url()
    SQLALCHEMY_TRACK_MODIFICATIONS = False
    # Blocks cross-site form posts riding on the admin's login cookie
    SESSION_COOKIE_SAMESITE = 'Lax'
    SESSION_COOKIE_HTTPONLY = True
