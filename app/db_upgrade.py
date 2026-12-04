"""Database schema upgrades with Alembic (Flask-Migrate).

create_app() calls upgrade_database() at startup (unless AUTO_MIGRATE is
False), and the Heroku release phase runs `flask --app run db upgrade`
before new dynos start (that command skips create_app's startup upgrade,
see app._is_flask_db_command). Both run migrations/env.py, which runs the
whole upgrade in one transaction and on PostgreSQL holds an advisory lock
for it, so concurrent starts run it one at a time and the later ones find
nothing to do.
"""
import logging
import os

from alembic import command
from alembic.runtime.migration import MigrationContext
from alembic.script import ScriptDirectory
from flask import current_app

from app import db

logger = logging.getLogger(__name__)

MIGRATIONS_DIR = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                              'migrations')


def _alembic_config():
    config = current_app.extensions['migrate'].migrate.get_config(MIGRATIONS_DIR)
    # env.py must not run logging.fileConfig() inside a running app
    config.attributes['configure_logger'] = False
    return config


def check_connection():
    """Open (and close) one database connection. Raises if the database
    can't be reached: wrong DATABASE_URL or password, database down."""
    with db.engine.connect():
        pass


def current_revision():
    with db.engine.connect() as connection:
        return MigrationContext.configure(connection).get_current_revision()


def head_revision():
    return ScriptDirectory.from_config(_alembic_config()).get_current_head()


def upgrade_database():
    """Upgrade the schema to the latest revision. Raises on failure."""
    head = head_revision()
    if current_revision() == head:
        logger.info('Database schema is up to date (%s)', head)
        return
    config = _alembic_config()
    command.upgrade(config, 'head')
    after = current_revision()
    if after != head:
        raise RuntimeError(f'Database upgrade stopped at {after!r}, expected {head!r}')
    # Filled in by migrations/env.py under the migration lock: empty when
    # another process upgraded first and this one found nothing left to do
    applied = config.attributes.get('applied_revisions') or []
    if applied:
        logger.warning('Database schema upgraded to %s (applied %s)', after, ', '.join(applied))
    else:
        logger.info('Database schema is up to date (%s; upgraded by another process)', head)
