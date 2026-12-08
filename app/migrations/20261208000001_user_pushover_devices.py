"""Add pushover_devices so a personal page reaches only the devices picked.

A Pushover user key reaches every device on the account. Someone who shares
that account (a family member on the same login) would get every page and
could acknowledge it in the user's name. The column holds Pushover device
names, comma-separated; empty keeps the old behaviour of all devices. See
app/notifiers/pushover/devices.py.
"""

from playhouse.migrate import migrate
from peewee import CharField

from app.db import init_database
from app.migrations.introspection import (
    get_columns as migration_get_columns,
)
from app.modules.db.migrator import get_migrator
from app.modules.db.models import User


db = init_database()
migrator = get_migrator(db)


def table_has_column(table_name, column_name):
    return any(
        column.name == column_name
        for column in migration_get_columns(db, table_name)
    )


def upgrade():
    """Add nullable Pushover device names to users."""
    user_table = User._meta.table_name

    if not table_has_column(user_table, "pushover_devices"):
        migrate(
            migrator.add_column(
                user_table,
                "pushover_devices",
                CharField(null=True),
            )
        )


def downgrade():
    """Remove Pushover device names from users."""
    user_table = User._meta.table_name

    if table_has_column(user_table, "pushover_devices"):
        migrate(
            migrator.drop_column(
                user_table,
                "pushover_devices",
            )
        )
