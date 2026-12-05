from alembic import context

from search_bot.models import Base


def render_item(kind, item, autogen_context):
    from search_bot.models import UTCDateTime

    if kind == "type" and isinstance(item, UTCDateTime):
        return "sa.DateTime(timezone=True)"
    return False


options = {"target_metadata": Base.metadata, "render_item": render_item}
if context.is_offline_mode():
    context.configure(dialect_name=context.config.attributes["dialect_name"], **options)
else:
    context.configure(connection=context.config.attributes["connection"], **options)
with context.begin_transaction():
    context.run_migrations()

