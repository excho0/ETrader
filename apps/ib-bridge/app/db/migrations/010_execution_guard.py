from app.db.migrations.runner import MigrationContext, migration


@migration('010_execution_guard')
def upgrade(context: MigrationContext) -> None:
    context.database.execute_sql('''CREATE TABLE IF NOT EXISTS execution_guard (
        slot INTEGER PRIMARY KEY CHECK (slot = 1),
        token TEXT NOT NULL,
        operation TEXT NOT NULL,
        created_at TEXT NOT NULL
    )''')


MIGRATION = upgrade
