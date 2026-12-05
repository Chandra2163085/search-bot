"""Enforce append-only application events."""
from alembic import op

revision = "0002"
down_revision = "0001"
branch_labels = None
depends_on = None


def upgrade():
    if op.get_context().dialect.name == "postgresql":
        op.execute("""
            CREATE FUNCTION reject_application_event_mutation() RETURNS trigger
            LANGUAGE plpgsql AS $$
            BEGIN
                RAISE EXCEPTION 'application_events is append-only';
            END;
            $$
        """)
        op.execute("""
            CREATE TRIGGER application_events_append_only
            BEFORE UPDATE OR DELETE OR TRUNCATE ON application_events
            FOR EACH STATEMENT EXECUTE FUNCTION reject_application_event_mutation()
        """)
    else:
        op.execute("""
            CREATE TRIGGER application_events_no_update BEFORE UPDATE ON application_events
            BEGIN SELECT RAISE(ABORT, 'application_events is append-only'); END
        """)
        op.execute("""
            CREATE TRIGGER application_events_no_delete BEFORE DELETE ON application_events
            BEGIN SELECT RAISE(ABORT, 'application_events is append-only'); END
        """)


def downgrade():
    if op.get_context().dialect.name == "postgresql":
        op.execute("DROP TRIGGER application_events_append_only ON application_events")
        op.execute("DROP FUNCTION reject_application_event_mutation()")
    else:
        op.execute("DROP TRIGGER application_events_no_delete")
        op.execute("DROP TRIGGER application_events_no_update")

