"""Saved assistant chats for an API-key app's own users

Revision ID: 0031
Revises: 0030
Create Date: 2026-12-28

SPE-Valvesheet calls the API with an API key on behalf of its own users (header X-On-Behalf-Of). Their chats are
saved by (api_key_id, external_user) instead of a MasterAtlas user, so user_id becomes optional.
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0031"
down_revision: str | None = "0030"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

T = "assistant_conversations"


def upgrade() -> None:
    op.add_column(T, sa.Column("api_key_id", sa.Uuid(), nullable=True))
    op.add_column(T, sa.Column("external_user", sa.String(200), nullable=True))
    op.create_foreign_key(
        op.f("fk_assistant_conversations_api_key_id_api_keys"),
        T,
        "api_keys",
        ["api_key_id"],
        ["id"],
        ondelete="CASCADE",
    )
    op.alter_column(T, "user_id", existing_type=sa.Uuid(), nullable=True)
    op.create_check_constraint(
        "owner",
        T,
        "user_id IS NOT NULL OR (api_key_id IS NOT NULL AND external_user IS NOT NULL AND external_user <> '')",
    )
    op.create_index(
        "ix_assistant_conversations_external_updated", T, ["api_key_id", "external_user", "updated_at"]
    )


def downgrade() -> None:
    # Row-level security applies to the migration too: act as platform to see (and remove) every organization's rows.
    op.execute("SELECT set_config('app.is_platform', 'on', true)")
    op.execute(f"DELETE FROM {T} WHERE user_id IS NULL")
    op.drop_index("ix_assistant_conversations_external_updated", table_name=T)
    op.drop_constraint(op.f("ck_assistant_conversations_owner"), T, type_="check")
    op.alter_column(T, "user_id", existing_type=sa.Uuid(), nullable=False)
    op.drop_constraint(op.f("fk_assistant_conversations_api_key_id_api_keys"), T, type_="foreignkey")
    op.drop_column(T, "external_user")
    op.drop_column(T, "api_key_id")
