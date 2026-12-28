"""Search the organization's own material and service codes, and load them from its code sheets."""

import uuid
from pathlib import Path
from typing import Any

from pydantic import BaseModel
from sqlalchemy import and_, delete, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.exceptions import NotFound
from app.domain.principal import Principal
from app.modules.audit.service import record_audit
from app.modules.equipment.models import ProjectEquipment
from app.modules.equipment.spe_material_groups import ATTRIBUTE_KEY
from app.modules.materials.fit import fit
from app.modules.materials.models import MaterialCode
from app.modules.materials.spe_import import Code, read_spe_codes
from app.modules.taxonomy.models import EquipmentCategory, ServiceCategory

CANDIDATES = (
    3000  # codes scored for one equipment line (a whole group or category; instruments run to thousands)
)


class MaterialCodeRead(BaseModel):
    id: uuid.UUID
    kind: str
    code: str
    short_text: str
    description: str
    discipline: str
    item: str
    material_group: str
    material_group_name: str
    sap_type: str
    uom: str
    category_code: str | None
    category_name: str | None
    service_category_code: str | None = None  # service codes: the kind of service
    service_category_name: str | None = None
    attributes: dict[str, Any]
    source_file: str
    source_row: int | None


class MaterialCodePage(BaseModel):
    items: list[MaterialCodeRead]
    total: int


class MaterialGroupCount(BaseModel):
    discipline: str
    material_group: str
    material_group_name: str
    count: int


class EquipmentMaterialCode(MaterialCodeRead):
    score: int  # how well it fits the line (capacity / pressure / power in range, same material)
    reasons: list[str]


class EquipmentMaterialCodes(BaseModel):
    """SAP codes for one equipment line: those of its SPE material group (else of its equipment category), best
    fit first."""

    basis: str  # "group" | "category" | "none"
    material_group: str | None
    material_group_name: str | None
    total: int
    items: list[EquipmentMaterialCode]


class MaterialSummary(BaseModel):
    total: int
    groups: list[MaterialGroupCount]


class MaterialCodeService:
    def __init__(self, session: AsyncSession, principal: Principal) -> None:
        self.s = session
        self.principal = principal

    def _tenant(self) -> uuid.UUID:
        if self.principal.tenant_id is None:
            raise NotFound("Choose an organization to see its material codes")
        return self.principal.tenant_id

    async def search(
        self,
        q: str = "",
        discipline: str | None = None,
        group: str | None = None,
        kind: str | None = None,
        limit: int = 50,
        offset: int = 0,
    ) -> MaterialCodePage:
        """Codes whose code, short text, long text, item or group contain every word of `q` (a code is also found
        by its beginning: "INEBSW" lists every BS&W analyzer)."""
        conds: list[Any] = [MaterialCode.tenant_id == self._tenant()]
        for word in q.split()[:8]:
            like = f"%{word}%"
            conds.append(
                or_(
                    MaterialCode.code.ilike(f"{word}%"),
                    MaterialCode.code.ilike(like),
                    MaterialCode.short_text.ilike(like),
                    MaterialCode.description.ilike(like),
                    MaterialCode.item.ilike(like),
                    MaterialCode.material_group.ilike(like),
                    MaterialCode.material_group_name.ilike(like),
                )
            )
        if discipline:
            conds.append(MaterialCode.discipline == discipline)
        if group:
            conds.append(MaterialCode.material_group == group)
        if kind:
            conds.append(MaterialCode.kind == kind)
        where = and_(*conds)
        total = await self.s.scalar(select(func.count()).select_from(MaterialCode).where(where)) or 0
        rows = (
            await self.s.execute(
                select(
                    MaterialCode,
                    EquipmentCategory.code,
                    EquipmentCategory.name,
                    ServiceCategory.code,
                    ServiceCategory.name,
                )
                .outerjoin(EquipmentCategory, EquipmentCategory.id == MaterialCode.category_id)
                .outerjoin(ServiceCategory, ServiceCategory.id == MaterialCode.service_category_id)
                .where(where)
                .order_by(MaterialCode.discipline, MaterialCode.material_group, MaterialCode.code)
                .limit(max(1, min(limit, 200)))
                .offset(max(0, offset))
            )
        ).all()
        return MaterialCodePage(items=[_read(*r) for r in rows], total=total)

    async def get(self, code: str) -> MaterialCodeRead:
        row = (
            await self.s.execute(
                select(
                    MaterialCode,
                    EquipmentCategory.code,
                    EquipmentCategory.name,
                    ServiceCategory.code,
                    ServiceCategory.name,
                )
                .outerjoin(EquipmentCategory, EquipmentCategory.id == MaterialCode.category_id)
                .outerjoin(ServiceCategory, ServiceCategory.id == MaterialCode.service_category_id)
                .where(MaterialCode.tenant_id == self._tenant(), MaterialCode.code == code)
            )
        ).first()
        if row is None:
            raise NotFound(f"Material code {code} not found")
        return _read(*row)

    async def for_equipment(self, equipment_id: uuid.UUID, limit: int = 8) -> EquipmentMaterialCodes:
        tid = self._tenant()
        line = await self.s.get(ProjectEquipment, equipment_id)
        if line is None or line.tenant_id != tid:
            raise NotFound("Equipment not found")
        attrs = dict(line.attributes or {})
        label = str(attrs.get(ATTRIBUTE_KEY) or "")
        group = label.split(" - ", 1)[0].strip() if label else ""
        base = select(MaterialCode, EquipmentCategory.code, EquipmentCategory.name).outerjoin(
            EquipmentCategory, EquipmentCategory.id == MaterialCode.category_id
        )
        if group:
            basis, where = "group", and_(MaterialCode.tenant_id == tid, MaterialCode.material_group == group)
        elif line.category_id:
            basis, where = (
                "category",
                and_(MaterialCode.tenant_id == tid, MaterialCode.category_id == line.category_id),
            )
        else:
            return EquipmentMaterialCodes(
                basis="none", material_group=None, material_group_name=None, total=0, items=[]
            )
        total = await self.s.scalar(select(func.count()).select_from(MaterialCode).where(where)) or 0
        rows = (await self.s.execute(base.where(where).order_by(MaterialCode.code).limit(CANDIDATES))).all()
        words = " ".join(
            [line.name, line.service, line.model, str(attrs.get("material") or ""), line.specs_text[:500]]
        )
        ranked = []
        for m, cc, cn in rows:
            f = fit(f"{m.short_text} {m.description}", attrs, words)
            ranked.append(
                EquipmentMaterialCode(**_read(m, cc, cn).model_dump(), score=f.score, reasons=f.reasons)
            )
        ranked.sort(key=lambda r: (-r.score, r.code))
        first = rows[0][0] if rows else None
        return EquipmentMaterialCodes(
            basis=basis,
            material_group=group or (first.material_group if first else None),
            material_group_name=(label.split(" - ", 1)[1] if " - " in label else None)
            or (first.material_group_name if first else None),
            total=total,
            items=ranked[: max(1, min(limit, 50))],
        )

    async def summary(self) -> MaterialSummary:
        tid = self._tenant()
        rows = (
            await self.s.execute(
                select(
                    MaterialCode.discipline,
                    MaterialCode.material_group,
                    func.max(MaterialCode.material_group_name),
                    func.count(),
                )
                .where(MaterialCode.tenant_id == tid)
                .group_by(MaterialCode.discipline, MaterialCode.material_group)
                .order_by(MaterialCode.discipline, MaterialCode.material_group)
            )
        ).all()
        groups = [MaterialGroupCount(discipline=d, material_group=g, material_group_name=n or "", count=c)
                  for d, g, n, c in rows]  # fmt: skip
        return MaterialSummary(total=sum(g.count for g in groups), groups=groups)


def _read(
    m: MaterialCode,
    category_code: str | None,
    category_name: str | None,
    service_code: str | None = None,
    service_name: str | None = None,
) -> MaterialCodeRead:
    return MaterialCodeRead(
        id=m.id, kind=m.kind, code=m.code, short_text=m.short_text, description=m.description,
        discipline=m.discipline, item=m.item, material_group=m.material_group,
        material_group_name=m.material_group_name, sap_type=m.sap_type, uom=m.uom, category_code=category_code,
        category_name=category_name, service_category_code=service_code, service_category_name=service_name,
        attributes=m.attributes or {}, source_file=m.source_file,
        source_row=m.source_row,
    )  # fmt: skip


async def load_codes(
    s: AsyncSession,
    tenant_id: uuid.UUID,
    codes: list[Code],
    files: list[str],
    actor_id: uuid.UUID | None = None,
) -> tuple[int, int]:
    """Replaces the organization's material and service codes with `codes` in one transaction (a re-load of the
    sheets gives the same result). Returns (codes before, codes after)."""
    before = await s.scalar(
        select(func.count()).select_from(MaterialCode).where(MaterialCode.tenant_id == tenant_id)
    )
    categories = {
        code: cid for cid, code in (await s.execute(select(EquipmentCategory.id, EquipmentCategory.code)))
    }
    services = {
        code: cid for cid, code in (await s.execute(select(ServiceCategory.id, ServiceCategory.code)))
    }
    await s.execute(delete(MaterialCode).where(MaterialCode.tenant_id == tenant_id))

    def cut(text: str, n: int) -> str:
        return text[:n]

    s.add_all(
        MaterialCode(
            tenant_id=tenant_id,
            kind=c.kind,
            code=cut(c.code, 40),
            short_text=cut(c.short_text, 200),
            description=cut(c.description, 600),
            discipline=cut(c.discipline, 30),
            item=cut(c.item, 120),
            material_group=cut(c.material_group, 30),
            material_group_name=cut(c.material_group_name, 120),
            sap_type=cut(c.sap_type, 10),
            uom=cut(c.uom, 10),
            category_id=categories.get(c.category),
            service_category_id=services.get(c.service_category),
            attributes=c.attributes,
            source_file=cut(c.source_file, 200),
            source_row=c.source_row,
        )
        for c in codes
    )
    record_audit(s, "material_codes.loaded", tenant_id=tenant_id, actor_id=actor_id, entity_type="tenant",
                 entity_id=tenant_id, metadata={"before": before or 0, "after": len(codes), "files": files})  # fmt: skip
    await s.commit()
    return before or 0, len(codes)


async def load_spe_codes(s: AsyncSession, tenant_id: uuid.UUID, folder: Path) -> tuple[int, int]:
    codes, files = read_spe_codes(folder)
    return await load_codes(s, tenant_id, codes, files)
