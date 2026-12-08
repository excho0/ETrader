from app.db.migrations.runner import MigrationContext, migration


@migration('012_oca_leg_journal')
def upgrade(context: MigrationContext) -> None:
    context.database.execute_sql('''CREATE TABLE IF NOT EXISTS oca_leg_journal (
        request_id TEXT NOT NULL REFERENCES submission_intent(request_id) ON DELETE RESTRICT,
        leg_index INTEGER NOT NULL CHECK (leg_index IN (0, 1)),
        broker_reference TEXT NOT NULL,
        state TEXT NOT NULL CHECK (state IN ('planned', 'attempted')),
        updated_at TEXT NOT NULL,
        PRIMARY KEY (request_id, leg_index)
    )''')


MIGRATION = upgrade
