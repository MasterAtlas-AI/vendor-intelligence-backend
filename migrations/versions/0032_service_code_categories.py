"""A service code's service category (engineering, third-party inspection, charter...)

Revision ID: 0032
Revises: 0031
Create Date: 2026-12-28

Material codes link to an equipment category; service codes now link to a service category.
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0032"
down_revision: str | None = "0031"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column("material_codes", sa.Column("service_category_id", sa.Uuid(), nullable=True))
    op.create_foreign_key(
        op.f("fk_material_codes_service_category_id_service_categories"),
        "material_codes",
        "service_categories",
        ["service_category_id"],
        ["id"],
        ondelete="SET NULL",
    )


def downgrade() -> None:
    op.drop_constraint(
        op.f("fk_material_codes_service_category_id_service_categories"), "material_codes", type_="foreignkey"
    )
    op.drop_column("material_codes", "service_category_id")
