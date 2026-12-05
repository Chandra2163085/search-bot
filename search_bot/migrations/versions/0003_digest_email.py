"""Add SMTP digest tracking while preserving prior delivery history."""
import sqlalchemy as sa
from alembic import op

revision = "0003"
down_revision = "0002"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column("tech_digests", sa.Column("email_message_id", sa.Text()))
    op.add_column("tech_digests", sa.Column("delivery_channel", sa.String(16), nullable=False,
                                            server_default="email"))
    digests = sa.table(
        "tech_digests",
        sa.column("delivery_channel", sa.String()),
        sa.column("whatsapp_message_id", sa.String()),
        sa.column("provider_status", sa.String()),
        sa.column("delivery_claimed_at", sa.DateTime()),
        sa.column("delivery_status", sa.String()),
    )
    op.execute(digests.update().where(sa.or_(
        digests.c.whatsapp_message_id.is_not(None),
        digests.c.provider_status.is_not(None),
        digests.c.delivery_claimed_at.is_not(None),
        digests.c.delivery_status == op.inline_literal("sent"),
    )).values(delivery_channel=op.inline_literal("whatsapp")))


def downgrade():
    op.drop_column("tech_digests", "delivery_channel")
    op.drop_column("tech_digests", "email_message_id")

