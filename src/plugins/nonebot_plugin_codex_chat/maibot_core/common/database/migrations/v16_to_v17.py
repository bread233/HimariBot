"""Add the persistent affinity decay anchor."""
from .models import MigrationExecutionContext
from .schema import SQLiteSchemaInspector


def migrate_v16_to_v17(context: MigrationExecutionContext) -> None:
    inspector = SQLiteSchemaInspector()
    connection = context.connection
    if inspector.table_exists(connection, "himaribot_affinity"):
        if not inspector.get_table_schema(connection, "himaribot_affinity").has_column("affinity_decay_at"):
            connection.exec_driver_sql("ALTER TABLE himaribot_affinity ADD COLUMN affinity_decay_at DATETIME NULL")
