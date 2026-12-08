from peewee import CharField

from app.db.migrations.runner import MigrationContext, migration


@migration("009_submission_correlation")
def upgrade(context: MigrationContext) -> None:
    context.add_column_if_missing("submission_intent", "account", CharField(max_length=64, null=True))
    context.add_column_if_missing("submission_intent", "broker_reference", CharField(max_length=32, null=True))
    context.database.execute_sql(
        "CREATE UNIQUE INDEX IF NOT EXISTS submission_intent_broker_reference_unique "
        "ON submission_intent(broker_reference)"
    )


MIGRATION = upgrade
