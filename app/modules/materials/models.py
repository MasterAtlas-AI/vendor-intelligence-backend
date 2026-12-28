"""An organization's own material and service codes (its SAP material master), private to it.

Loaded from the organization's code sheets (for SPE: Material Template - SPOG - *, Format MM_SPOG *, Service Codes -
SPOG), each code linked to the MasterAtlas equipment category it belongs to where one fits.
"""

import uuid
from typing import Any

from sqlalchemy import CheckConstraint, ForeignKey, Index, Integer, String, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base
from app.db.mixins import Entity, TenantScoped

KINDS = ("material", "service")


class MaterialCode(Entity, TenantScoped, Base):
    __tablename__ = "material_codes"
    __table_args__ = (
        UniqueConstraint("tenant_id", "code", name="uq_material_codes_tenant_code"),
        CheckConstraint("kind IN ('material', 'service')", name="kind"),
        Index("ix_material_codes_tenant_group", "tenant_id", "material_group"),
    )

    kind: Mapped[str] = mapped_column(String(10), default="material")
    code: Mapped[str] = mapped_column(String(40))  # the SAP material / service number, e.g. INEBSW213161A
    short_text: Mapped[str] = mapped_column(String(200), default="")  # SAP short text, e.g. BS&W 316 1"150#RF
    description: Mapped[str] = mapped_column(String(600), default="")  # long text, where the sheet has one
    discipline: Mapped[str] = mapped_column(String(30), default="")  # Instrument, Telecom, Marine, Piping...
    item: Mapped[str] = mapped_column(String(120), default="")  # the item type, e.g. BS&W, ULTRASONIC FLW MTR
    material_group: Mapped[str] = mapped_column(String(30), default="")  # SAP material group code, e.g. BS&W
    material_group_name: Mapped[str] = mapped_column(String(120), default="")  # e.g. BS&W ANALYZER
    sap_type: Mapped[str] = mapped_column(String(10), default="")  # SAP material type / service category
    uom: Mapped[str] = mapped_column(String(10), default="")
    category_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("equipment_categories.id", ondelete="SET NULL")
    )
    # a service code's service category (engineering, TPI, charter...); material codes have an equipment category
    service_category_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("service_categories.id", ondelete="SET NULL")
    )
    # MOC, size, rating, end connection, actuator, area classification, valuation class... as the sheet gives them
    attributes: Mapped[dict[str, Any]] = mapped_column(default=dict)
    source_file: Mapped[str] = mapped_column(String(200), default="")
    source_row: Mapped[int | None] = mapped_column(Integer)
