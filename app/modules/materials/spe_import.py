"""Read SPE's material and service code sheets into MaterialCode rows.

The sheets (December 2026, "FW: Smart Vendor database POC"):
- Format MM_SPOG Inst inputs - SAP Codes - Instruments.xlsx   code builder: item, MOC, size, rating, end connection
- Format MM_SPOG Inst inputs-Telecom.xlsx                       code builder: telecom system, item, area class
- Format MM_SPOG PPE.xlsx                                       one PPE code
- Material Template - SPOG - Instruments.xlsx                   SAP master records (material group, UoM, SAP type)
- Material Template - SPOG - Marine_16062020.xlsx               SAP master records with long texts
- Material Template - SPOG - Piping -21.03.2021.XLSX            SAP master records (DSS NACE fittings and pipe)
- Material Template - SPOG - Commissioning.xlsx                 commissioning tool kits
- Service Codes - SPOG.XLSX                                     service activity numbers

A code found in a builder sheet and in a template is one row: the builder gives the item's make-up, the template its
SAP master fields. Each row is linked to the MasterAtlas equipment category of its SPE material group, if any.
"""

import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import openpyxl

from app.modules.equipment.spe_material_groups import BY_CODE, GROUPS, match_group

# SPE groups filed under a finer (or a non-equipment) category than their group's equipment match gives.
_REFINED = {
    "DIAPG PG": "instrumentation.pressure.gauges",
    "DIAPG DPG": "instrumentation.pressure.gauges",
    "DIAPG PT": "instrumentation.pressure.transmitters",
    "DIAPG DPT": "instrumentation.pressure.transmitters",
    "DNGS": "piping.gaskets",
    "DNGR": "piping.gaskets",
    "DO": "materials.fuels",
    "INSULATN": "materials.insulation",
    "TRACING": "structural.heat_tracing",
    "ELECTOOLS": "workshop.commissioning_tools",
    "INSTTOOLS": "workshop.commissioning_tools",
    "MARINETOOLS": "workshop.commissioning_tools",
    "MECHTOOLS": "workshop.commissioning_tools",
    "PROCESSTOOLS": "workshop.commissioning_tools",
}

# SPE's SAP service groups -> MasterAtlas service category. S0091 (office and site services) is split by its text.
SERVICE_GROUPS = {
    "ENGG": "engineering",
    "SPL STUDY": "engineering.studies",
    "PEER": "engineering.peer_review",
    "SURVEY": "inspection.survey",
    "TPI": "inspection.third_party",
    "IVB": "inspection.verification",
    "CLASS": "testing.class",
    "TESTING": "testing",
    "CALIBRATE": "calibration",
    "COMM": "installation.commissioning",
    "T&I": "installation.transport_installation",
    "FLANGEMGT": "maintenance.flange_management",
    "CONV&RNLE": "retrofit",
    "CHARTER": "charter",
    "MAN POWER": "manpower",
    "CLEANING": "cleaning",
    "FABRICATE": "fabrication",
    "INSULATN": "insulation_tracing",
    "TRACING": "insulation_tracing",
    "SOFTWARE": "it_services",
    "FLAG": "regulatory",
    "TRAINING": "training",
    "INSURANCE": "business.insurance",
    "LEGAL": "business.legal",
    "AGENCY": "business.agency",
    "TRAVEL": "business.travel",
    "MISC": "business",
}
_SERVICE_TEXT = (
    (re.compile(r"leak test", re.I), "testing.leak_testing"),
    (re.compile(r"lab(oratory)? test", re.I), "testing.lab_testing"),
    (re.compile(r"\bAMC\b|annual maintenance", re.I), "long_term_service"),
    (re.compile(r"\bIT\b|bandwidth|software|audio video", re.I), "it_services"),
    (re.compile(r"survey", re.I), "inspection.survey"),
    (re.compile(r"labou?r", re.I), "manpower"),
    (re.compile(r"A/C|air.?condition|pest|water purifier|housekeeping", re.I), "facility_services"),
)


def service_category(group: str, text: str) -> str:
    """The service category of an SPE service code: by its text where that is more specific than its group
    ("Nitrogen Helium Leak Testing" is leak testing, an "OG-" office service by what it is), else by its group."""
    for pattern, code in _SERVICE_TEXT:
        if pattern.search(text) and (group in ("S0091", "TESTING") or code.startswith("testing.")):
            return code
    return SERVICE_GROUPS.get(group, "")


def _clean(value: Any) -> str:
    return " ".join(str(value).split()) if value is not None else ""


@dataclass
class Code:
    kind: str
    code: str
    short_text: str = ""
    description: str = ""
    discipline: str = ""
    item: str = ""
    material_group: str = ""
    material_group_name: str = ""
    sap_type: str = ""
    uom: str = ""
    category: str = ""  # MasterAtlas equipment category code
    service_category: str = ""  # MasterAtlas service category code (service codes)
    attributes: dict[str, Any] = field(default_factory=dict)
    source_file: str = ""
    source_row: int | None = None


def _rows(path: Path, sheet: str) -> list[tuple[Any, ...]]:
    wb = openpyxl.load_workbook(path, read_only=True, data_only=True)
    return [tuple(r) for r in wb[sheet].iter_rows(values_only=True)]


def _cell(row: tuple[Any, ...], i: int) -> str:
    v = _clean(row[i]) if i < len(row) else ""
    return "" if v in ("#REF!", "#N/A", "None") else v


def _find(folder: Path, prefix: str) -> Path | None:
    return next((p for p in sorted(folder.iterdir()) if p.name.lower().startswith(prefix.lower())), None)


def _group_names(path: Path) -> dict[str, str]:
    """SAP material group code -> name, from a template's MAT GROUP sheet."""
    try:
        rows = _rows(path, "MAT GROUP")
    except KeyError:
        return {}
    return {_cell(r, 1): _cell(r, 2) for r in rows[1:] if _cell(r, 1) and _cell(r, 2)}


def read_spe_codes(folder: Path) -> tuple[list[Code], list[str]]:
    """Every code in SPE's sheets, de-duplicated by code; second result: the files read."""
    codes: dict[str, Code] = {}
    read: list[str] = []

    def put(c: Code) -> None:
        if not c.code:
            return
        have = codes.get(c.code)
        if have is None:
            codes[c.code] = c
            return
        # The same code in two sheets: keep what each knows (the builder's make-up, the template's SAP fields).
        for name in ("short_text", "description", "discipline", "item", "material_group", "material_group_name",
                     "sap_type", "uom", "category"):  # fmt: skip
            if not getattr(have, name) and getattr(c, name):
                setattr(have, name, getattr(c, name))
        have.attributes = {**c.attributes, **have.attributes}

    # -- instruments code builder ------------------------------------------------------------------------------------
    if p := _find(folder, "Format MM_SPOG Inst inputs - SAP Codes"):
        read.append(p.name)
        for n, r in enumerate(_rows(p, "Sheet1"), start=1):
            code = _cell(r, 23)
            if n < 4 or not code or not re.fullmatch(r"[A-Z0-9.&/\-]{4,40}", code):
                continue
            attrs = {k: _cell(r, i) for k, i in (("type", 3), ("item_group", 5), ("valve_type", 9), ("moc_wetted", 11),
                     ("moc_internals", 13), ("size", 15), ("actuator", 17), ("rating", 19), ("end_connection", 21))}  # fmt: skip
            item = _cell(r, 7)
            put(Code("material", code, short_text=_cell(r, 24), discipline="Instrument", item=item,
                     attributes={k: v for k, v in attrs.items() if v}, source_file=p.name, source_row=n))  # fmt: skip

    # -- telecom and PPE code builders (same layout) ------------------------------------------------------------------
    for prefix, discipline in (
        ("Format MM_SPOG Inst inputs-Telecom", "Telecom"),
        ("Format MM_SPOG PPE", "General"),
    ):
        if p := _find(folder, prefix):
            read.append(p.name)
            for n, r in enumerate(_rows(p, "Sheet2"), start=1):
                code = _cell(r, 14)
                if n < 4 or not code or not re.fullmatch(r"[A-Z0-9.&/\-]{3,40}", code):
                    continue
                system = _cell(r, 5)
                attrs = {k: _cell(r, i) for k, i in (("type", 3), ("system", 5), ("moc", 9), ("area_classification", 10),
                         ("rating", 13))}  # fmt: skip
                put(Code("material", code, short_text=_cell(r, 15), discipline=discipline,
                         item=_cell(r, 7) or system, material_group=_cell(r, 6), material_group_name=system,
                         attributes={k: v for k, v in attrs.items() if v}, source_file=p.name, source_row=n))  # fmt: skip

    # -- SAP material templates -----------------------------------------------------------------------------------------
    for prefix, discipline in (("Material Template - SPOG - Instruments", "Instrument"),
                               ("Material Template - SPOG - Marine", "Marine"),
                               ("Material Template - SPOG - Piping", "Piping"),
                               ("Material Template - SPOG - Commissioning", "Commissioning")):  # fmt: skip
        if not (p := _find(folder, prefix)):
            continue
        read.append(p.name)
        names = _group_names(p)
        rows = _rows(p, "HEADER")
        head = [_clean(h) for h in rows[1]]

        def col(name: str, head: list[str] = head) -> int:
            return head.index(name) if name in head else -1

        i_code, i_type, i_uom, i_desc = col("Material No"), col("Mat Type"), col("Bas UOM"), col("Mat Desc")
        i_group = col("Mat Group") if col("Mat Group") >= 0 else col("Material Grp Code")
        i_group_name, i_long, i_val, i_hsn = (
            col("Mat Group Desc"),
            col("Text_line"),
            col("Valuation class"),
            col("Ctrl_code (HSN CODE)"),
        )
        for n, r in enumerate(rows[2:], start=3):
            code = _cell(r, i_code)
            if not code or code.lower() == "material no":
                continue
            group = _cell(r, i_group)
            attrs = {"valuation_class": _cell(r, i_val), "hsn_code": _cell(r, i_hsn)}
            put(Code("material", code, short_text=_cell(r, i_desc), description=_cell(r, i_long) if i_long >= 0 else "",
                     discipline=discipline, item=names.get(group, "") or (_cell(r, i_group_name) if i_group_name >= 0 else ""),
                     material_group=group,
                     material_group_name=names.get(group, "") or (_cell(r, i_group_name) if i_group_name >= 0 else ""),
                     sap_type=_cell(r, i_type), uom=_cell(r, i_uom),
                     attributes={k: v for k, v in attrs.items() if v}, source_file=p.name, source_row=n))  # fmt: skip

    # -- service codes --------------------------------------------------------------------------------------------------
    if p := _find(folder, "Service Codes"):
        read.append(p.name)
        for n, r in enumerate(_rows(p, "Sheet1"), start=1):
            code = _cell(r, 2)
            if n == 1 or not code.isdigit():
                continue
            put(Code("service", code, short_text=_cell(r, 3), discipline="Services", item=_cell(r, 6),
                     material_group=_cell(r, 6), material_group_name=_cell(r, 6), sap_type=_cell(r, 1),
                     uom=_cell(r, 4), attributes={k: v for k, v in (("ean_category", _cell(r, 5)),
                     ("valuation_class", _cell(r, 7))) if v}, source_file=p.name, source_row=n))  # fmt: skip

    # -- the MasterAtlas category of each code ------------------------------------------------------------------------
    for c in codes.values():
        if c.kind != "material":
            continue
        g = BY_CODE.get(c.material_group) or match_group(c.item) or match_group(c.material_group_name)
        if g is None and c.discipline == "Piping":
            g = BY_CODE["DNPS"] if "PIPE" in c.material_group_name.upper() else BY_CODE["DNFW"]
        if (
            g is None
        ):  # a system or item name that mentions a group anywhere ("UHF RADIO SYSTEM", "UHF ANTENNA")
            g = next((x for x in GROUPS if x.pattern.search(f"{c.material_group_name} {c.item}")), None)
        if g is not None:
            c.category = g.category
        elif c.material_group in ("CABLE", "C") or c.attributes.get("item_group") == "Cables":
            c.category = "electrical.cables"
        elif c.material_group in ("A25M", "BUL"):  # marine piping bulk: pipe, bends, flanges
            c.category = "piping.pipe"
        elif c.discipline == "Telecom":  # complete telecom packages per facility, voice recording
            c.category = "telecom"
        elif c.material_group == "PPE":
            c.category = "hse.ppe"
        c.category = _REFINED.get(c.material_group, c.category)
    for c in codes.values():
        if c.kind == "service":
            c.service_category = service_category(c.material_group, c.short_text)
    return list(codes.values()), read
