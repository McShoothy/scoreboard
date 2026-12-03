"""
Lightweight schema upgrades.

`db.create_all()` creates missing tables but never alters existing ones, so a
database created by an older version of the app would be missing newly added
columns and every query on that table would fail. `upgrade_schema()` adds any
missing columns (always as nullable, so it is safe on existing rows) and runs
one-off data migrations exactly once, recording them in the AppMeta table.

This keeps deployments working without a migration tool. If the schema starts
needing renames/drops or constraint changes, switch to Flask-Migrate.
"""
import html
import logging

from sqlalchemy import inspect, text

from app import db

logger = logging.getLogger(__name__)


def _add_missing_columns():
    engine = db.engine
    inspector = inspect(engine)
    existing_tables = set(inspector.get_table_names())
    preparer = engine.dialect.identifier_preparer

    for table in db.metadata.sorted_tables:
        if table.name not in existing_tables:
            continue  # create_all() just made it, so it's complete
        present = {c['name'] for c in inspector.get_columns(table.name)}
        for column in table.columns:
            if column.name in present:
                continue
            col_type = column.type.compile(dialect=engine.dialect)
            ddl = (f'ALTER TABLE {preparer.quote(table.name)} '
                   f'ADD COLUMN {preparer.quote(column.name)} {col_type}')
            with engine.begin() as conn:
                conn.execute(text(ddl))
            logger.info('Schema upgrade: added %s.%s', table.name, column.name)


def _add_missing_indexes():
    """Create indexes declared on the models that an older database lacks."""
    for table in db.metadata.sorted_tables:
        for index in table.indexes:
            index.create(bind=db.engine, checkfirst=True)


def _migration_done(key):
    from app.models import AppMeta
    return db.session.get(AppMeta, key) is not None


def _mark_done(key):
    from app.models import AppMeta
    db.session.add(AppMeta(key=key, value='done'))
    db.session.commit()


def _unescape_stored_text():
    """Older versions HTML-escaped user text before saving it, so e.g. "R&D"
    was stored as "R&amp;D" and displayed that way. Templates and the
    front-end escape on output now, so restore the original text once."""
    from app.models import Team, Tournament, TVSession, DisplayState
    fields = {
        Team: ('name', 'player1', 'player2'),
        Tournament: ('name', 'description', 'location'),
        TVSession: ('custom_message',),
        DisplayState: ('custom_message',),
    }
    changed = 0
    for model, attrs in fields.items():
        for obj in model.query.all():
            for attr in attrs:
                value = getattr(obj, attr)
                if value and '&' in value:
                    restored = html.unescape(value)
                    if restored != value:
                        setattr(obj, attr, restored)
                        changed += 1
    db.session.commit()
    if changed:
        logger.info('Data migration: un-escaped %d stored text values', changed)


DATA_MIGRATIONS = [
    ('unescape_stored_text_v1', _unescape_stored_text),
]


def upgrade_schema():
    _add_missing_columns()
    _add_missing_indexes()
    for key, func in DATA_MIGRATIONS:
        if not _migration_done(key):
            func()
            _mark_done(key)
