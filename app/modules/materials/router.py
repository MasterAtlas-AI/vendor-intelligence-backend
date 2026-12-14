"""The organization's own SAP material and service codes (read-only; loaded from its code sheets)."""

import uuid
from typing import Annotated

from fastapi import APIRouter, Depends, Query

from app.api.deps import PrincipalDep, SessionDep, require
from app.domain.permissions import P
from app.domain.principal import Principal
from app.modules.materials.service import (
    EquipmentMaterialCodes,
    MaterialCodePage,
    MaterialCodeRead,
    MaterialCodeService,
    MaterialSummary,
)

router = APIRouter(tags=["material codes"])


def _svc(session: SessionDep, principal: PrincipalDep) -> MaterialCodeService:
    return MaterialCodeService(session, principal)


Svc = Annotated[MaterialCodeService, Depends(_svc)]
Reader = Annotated[Principal, Depends(require(P.EQUIPMENT_READ))]


@router.get("/material-codes", response_model=MaterialCodePage)
async def search_material_codes(
    _: Reader,
    svc: Svc,
    q: str = "",
    discipline: str | None = None,
    group: Annotated[str | None, Query(description="SAP material group code, e.g. BS&W")] = None,
    kind: Annotated[str | None, Query(pattern="^(material|service)$")] = None,
    limit: Annotated[int, Query(ge=1, le=200)] = 50,
    offset: Annotated[int, Query(ge=0)] = 0,
) -> MaterialCodePage:
    """The organization's material and service codes: search by code (or its beginning), text, item or group."""
    return await svc.search(q, discipline, group, kind, limit, offset)


@router.get("/material-codes/summary", response_model=MaterialSummary)
async def material_code_summary(_: Reader, svc: Svc) -> MaterialSummary:
    """How many codes there are per discipline and SAP material group (for the filters)."""
    return await svc.summary()


@router.get("/material-codes/{code}", response_model=MaterialCodeRead)
async def get_material_code(code: str, _: Reader, svc: Svc) -> MaterialCodeRead:
    return await svc.get(code)


@router.get("/equipment/{equipment_id}/material-codes", response_model=EquipmentMaterialCodes)
async def equipment_material_codes(
    equipment_id: uuid.UUID, _: Reader, svc: Svc, limit: Annotated[int, Query(ge=1, le=50)] = 8
) -> EquipmentMaterialCodes:
    """SAP codes for an equipment line: those of its SPE material group (else of its category), best fit first,
    each with why it fits (capacity, pressure or power within the code's range; same material)."""
    return await svc.for_equipment(equipment_id, limit)
