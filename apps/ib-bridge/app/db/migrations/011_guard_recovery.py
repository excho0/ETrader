from peewee import TextField

from app.db.migrations.runner import MigrationContext, migration


@migration('011_guard_recovery')
def upgrade(context: MigrationContext) -> None:
    # Existing or older-code guards have no proof of their execution phase.
    context.add_column_if_missing('execution_guard', 'phase', TextField(default='unknown'))
    context.add_column_if_missing('execution_guard', 'lock_device', TextField(null=True))
    context.add_column_if_missing('execution_guard', 'lock_inode', TextField(null=True))


MIGRATION = upgrade
