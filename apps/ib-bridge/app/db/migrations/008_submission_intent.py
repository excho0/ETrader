from app.db.migrations.runner import MigrationContext, migration
from app.db.models import SubmissionIntent


@migration("008_submission_intent")
def upgrade(context: MigrationContext) -> None:
    SubmissionIntent._meta.database = context.database
    SubmissionIntent.create_table(safe=True)


MIGRATION = upgrade
