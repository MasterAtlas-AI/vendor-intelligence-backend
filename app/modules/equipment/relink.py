"""Link an organization's equipment lines to vendor records by the vendor / manufacturer name written on them.

MEL import links names when it reads the file, but only to vendors that existed then and only by exact or close
spelling. Lines imported before a vendor was added, or that use a short form ("Polarmarine" for "Polarmarine
Scandinavia AB"), stay unlinked, so the vendor's page doesn't show them as used on the organization's projects and
the project view can't list them. This fills the missing links with the same matching MEL import uses; it never
changes a link a person (or the import) already set.
"""

import uuid
from collections import defaultdict
from dataclasses import dataclass, field

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.modules.audit.service import record_audit
from app.modules.equipment.mel import _Matcher
from app.modules.equipment.models import ProjectEquipment
from app.modules.imports.importer import Taxonomy
from app.modules.projects.models import Project as TenantProject
from app.modules.tenants.models import Tenant
from app.modules.vendors.models import Vendor


@dataclass
class Link:
    role: str  # vendor | manufacturer
    name: str  # as written on the lines
    vendor: str  # the vendor record it links to
    how: str  # exact | similar
    lines: int


@dataclass
class Report:
    links: list[Link] = field(default_factory=list)
    unmatched: dict[str, int] = field(default_factory=dict)  # name -> lines

    @property
    def lines(self) -> int:
        return sum(link.lines for link in self.links)


async def relink(
    s: AsyncSession, tenant_slug: str, *, apply: bool = False, actor_id: uuid.UUID | None = None
) -> Report:
    tenant = await s.scalar(select(Tenant).where(Tenant.slug == tenant_slug))
    if tenant is None:
        raise ValueError(f"tenant {tenant_slug!r} not found")
    live = (
        select(ProjectEquipment)
        .join(TenantProject, TenantProject.id == ProjectEquipment.project_id)
        .where(
            ProjectEquipment.tenant_id == tenant.id,
            ProjectEquipment.verification != "archived",
            TenantProject.status != "archived",
        )
    )
    lines = list(await s.scalars(live))
    matcher = _Matcher(s, await Taxonomy.load(s))
    groups: dict[tuple[str, str], list[ProjectEquipment]] = defaultdict(list)
    for e in lines:
        if e.vendor_id is None and e.vendor_name.strip():
            groups[("vendor", e.vendor_name.strip())].append(e)
        if e.manufacturer_id is None and e.manufacturer_name.strip():
            groups[("manufacturer", e.manufacturer_name.strip())].append(e)

    report = Report()
    found: dict[str, tuple[uuid.UUID | None, str]] = {}
    for role, name in sorted(groups, key=lambda k: (-len(groups[k]), k)):
        if name not in found:
            found[name] = await matcher.vendor(name)
        vid, how = found[name]
        group = groups[(role, name)]
        if vid is None:
            report.unmatched[name] = report.unmatched.get(name, 0) + len(group)
            continue
        vendor = await s.get(Vendor, vid)
        report.links.append(Link(role, name, vendor.display_name if vendor else str(vid), how, len(group)))
        if apply:
            for e in group:
                if role == "vendor":
                    e.vendor_id = vid
                else:
                    e.manufacturer_id = vid
    if apply and report.links:
        record_audit(s, "equipment.vendors_relinked", tenant_id=tenant.id, actor_id=actor_id,
                     entity_type="tenant", entity_id=tenant.id,
                     metadata={"lines": report.lines, "names": len(report.links),
                               "links": [f"{x.role}: {x.name} -> {x.vendor} ({x.lines})" for x in report.links][:200]})  # fmt: skip
        await s.commit()
    return report
