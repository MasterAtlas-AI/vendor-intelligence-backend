"""An organization's own SAP material and service codes, private to it

Revision ID: 0030
Revises: 0029
Create Date: 2026-12-09

Tenant-private with FORCE'd row-level security, like project history.
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB

revision: str = "0030"
down_revision: str | None = "0029"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

CURRENT_TENANT = "nullif(current_setting('app.tenant_id', true), '')::uuid"
IS_PLATFORM = "coalesce(current_setting('app.is_platform', true), 'off') = 'on'"
T = "material_codes"


def upgrade() -> None:
    op.create_table(
        T,
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.Column("created_by", sa.Uuid(), nullable=True),
        sa.Column("updated_by", sa.Uuid(), nullable=True),
        sa.Column("tenant_id", sa.Uuid(), nullable=False),
        sa.Column("kind", sa.String(10), nullable=False),
        sa.Column("code", sa.String(40), nullable=False),
        sa.Column("short_text", sa.String(200), nullable=False),
        sa.Column("description", sa.String(600), nullable=False),
        sa.Column("discipline", sa.String(30), nullable=False),
        sa.Column("item", sa.String(120), nullable=False),
        sa.Column("material_group", sa.String(30), nullable=False),
        sa.Column("material_group_name", sa.String(120), nullable=False),
        sa.Column("sap_type", sa.String(10), nullable=False),
        sa.Column("uom", sa.String(10), nullable=False),
        sa.Column("category_id", sa.Uuid(), nullable=True),
        sa.Column("attributes", JSONB(), nullable=False),
        sa.Column("source_file", sa.String(200), nullable=False),
        sa.Column("source_row", sa.Integer(), nullable=True),
        sa.ForeignKeyConstraint(
            ["tenant_id"], ["tenants.id"], name=f"fk_{T}_tenant_id_tenants", ondelete="CASCADE"
        ),
        sa.ForeignKeyConstraint(
            ["category_id"],
            ["equipment_categories.id"],
            name=f"fk_{T}_category_id_equipment_categories",
            ondelete="SET NULL",
        ),
        sa.CheckConstraint("kind IN ('material', 'service')", name="kind"),
        sa.UniqueConstraint("tenant_id", "code", name="uq_material_codes_tenant_code"),
        sa.PrimaryKeyConstraint("id", name=f"pk_{T}"),
    )
    op.create_index("ix_material_codes_tenant_id", T, ["tenant_id"])
    op.create_index("ix_material_codes_tenant_group", T, ["tenant_id", "material_group"])
    op.execute(f"ALTER TABLE {T} ENABLE ROW LEVEL SECURITY")
    op.execute(f"ALTER TABLE {T} FORCE ROW LEVEL SECURITY")
    op.execute(
        f"""
        CREATE POLICY tenant_isolation ON {T}
          USING (tenant_id = {CURRENT_TENANT} OR {IS_PLATFORM})
          WITH CHECK (tenant_id = {CURRENT_TENANT} OR {IS_PLATFORM})
        """
    )


def downgrade() -> None:
    op.drop_table(T)
