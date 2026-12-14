"""Re-match SPE's existing MEL lines with SPE's SAP material groups (see spe_material_groups).

For each live equipment line of the tenant: find its SPE material group from its name / service / type, and compare
the group's category with the line's own:
- fill:   the line has no category -> it gets the group's
- refine: the line's category is a broader one above the group's ("Pumps" -> "Seawater lift / caisson pumps")
- keep:   the line's category already is the group's, or a narrower one under it
- fix:    the line's category is in another branch than SPE's grouping ("Slop Water Treatment Unit" filed under
          storage tanks) -> it gets the group's category
The group itself is saved on the line as an organization attribute (`sap_material_group`).

Run with apply=False first: nothing is written, the report says what would change.
"""

import uuid
from collections import Counter, defaultdict
from dataclasses import dataclass, field

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.modules.audit.service import record_audit
from app.modules.equipment.models import EquipmentAttribute, ProjectEquipment
from app.modules.equipment.spe_material_groups import ATTRIBUTE_KEY, ATTRIBUTE_LABEL, match_group
from app.modules.projects.models import Project as TenantProject
from app.modules.taxonomy.models import EquipmentCategory
from app.modules.tenants.models import Tenant


@dataclass
class LineResult:
    id: uuid.UUID
    project: str
    tag: str
    name: str
    service: str
    current: str  # category code, "" if none
    group: str  # "SLP - SEA WATER LIFT PUMP", "" if none matched
    discipline: str
    proposed: str  # category code after the change ("" if unchanged)
    action: str  # fill | refine | keep | fix | none


@dataclass
class Report:
    lines: list[LineResult] = field(default_factory=list)
    repeats: list[tuple[str, str, str, str, int]] = field(
        default_factory=list
    )  # project, tag, name, service, count
    archived_project: tuple[str, int] | None = None  # name, lines archived

    @property
    def counts(self) -> Counter[str]:
        return Counter(r.action for r in self.lines)


def _decide(current: str, target: str) -> str:
    if not current:
        return "fill"
    if current == target or current.startswith(f"{target}."):
        return "keep"
    if target.startswith(f"{current}."):
        return "refine"
    return "fix"  # filed in another branch than SPE's own grouping of the item


async def rematch(
    s: AsyncSession,
    *,
    apply: bool = False,
    archive_project: str | None = None,
    actor_id: uuid.UUID | None = None,
) -> Report:
    from app.modules.equipment.spe_material_groups import TENANT_SLUG

    tenant = await s.scalar(select(Tenant).where(Tenant.slug == TENANT_SLUG))
    if tenant is None:
        raise ValueError(f"tenant {TENANT_SLUG!r} not found")
    codes = {c.id: c.code for c in await s.scalars(select(EquipmentCategory))}
    ids = {v: k for k, v in codes.items()}
    projects = {
        p.id: p for p in await s.scalars(select(TenantProject).where(TenantProject.tenant_id == tenant.id))
    }
    report = Report()

    # Archive a test project (and its lines): reversible, unlike a delete.
    skip: set[uuid.UUID] = set()
    if archive_project:
        target = next((p for p in projects.values() if p.name == archive_project), None)
        if target is None:
            raise ValueError(f"project {archive_project!r} not found")
        skip.add(target.id)
        n = 0
        for e in await s.scalars(
            select(ProjectEquipment).where(
                ProjectEquipment.project_id == target.id, ProjectEquipment.verification != "archived"
            )
        ):
            n += 1
            if apply:
                e.verification = "archived"
                e.version += 1
        if apply:
            target.status = "archived"
            record_audit(s, "project.archived", tenant_id=tenant.id, actor_id=actor_id, entity_type="project",
                         entity_id=target.id, metadata={"reason": "test import duplicating 98/2 FPSO", "lines": n})  # fmt: skip
        report.archived_project = (target.name, n)

    lines = list(
        await s.scalars(
            select(ProjectEquipment).where(
                ProjectEquipment.tenant_id == tenant.id, ProjectEquipment.verification != "archived"
            )
        )
    )
    seen: dict[tuple[uuid.UUID, str, str, str], int] = defaultdict(int)
    for e in lines:
        if e.project_id in skip:
            continue
        seen[(e.project_id, e.tag.strip(), e.name.strip(), e.service.strip())] += 1
        kind = str((e.attributes or {}).get("type") or (e.attributes or {}).get("equipment_type") or "")
        g = match_group(e.name, e.service, kind)
        current = codes.get(e.category_id, "") if e.category_id else ""
        action = _decide(current, g.category) if g else "none"
        proposed = g.category if g and action in ("fill", "refine", "fix") else ""
        report.lines.append(
            LineResult(
                e.id,
                projects[e.project_id].name if e.project_id in projects else "",
                e.tag,
                e.name,
                e.service,
                current,
                g.label if g else "",
                g.discipline if g else "",
                proposed,
                action,
            )
        )
        if apply and g and action in ("fill", "refine", "keep", "fix"):
            attrs = dict(e.attributes or {})
            attrs[ATTRIBUTE_KEY] = g.label
            e.attributes = attrs
            if proposed:
                e.category_id = ids[proposed]
            e.version += 1
    report.repeats = sorted(
        (projects[p].name, t, n, sv, c) for (p, t, n, sv), c in seen.items() if c > 1 and p in projects
    )

    if apply:
        exists = await s.scalar(
            select(EquipmentAttribute.id).where(
                EquipmentAttribute.tenant_id == tenant.id, EquipmentAttribute.key == ATTRIBUTE_KEY
            )
        )
        if exists is None:
            s.add(EquipmentAttribute(tenant_id=tenant.id, category_id=None, key=ATTRIBUTE_KEY, label=ATTRIBUTE_LABEL,
                                     data_type="text", unit="", quantity="", synonyms=["SAP material group"],
                                     sort_order=0))  # fmt: skip
        c = report.counts
        record_audit(s, "equipment.spe_material_groups_matched", tenant_id=tenant.id, actor_id=actor_id,
                     entity_type="tenant", entity_id=tenant.id,
                     metadata={k: c[k] for k in ("fill", "refine", "fix", "keep", "none")})  # fmt: skip
        await s.commit()
    return report
