"""SPE (Shapoorji Pallonji Oil & Gas) SAP material groups, matched to MEL equipment lines.

From SPE's material-code sheets (Material Template - SPOG - Marine / Instruments / Piping, Format MM_SPOG Inst inputs
- Instruments / Telecom, December 2026). Each group is SPE's SAP material group code and description, the MasterAtlas
equipment category it corresponds to, and the phrases that recognise it in an equipment line's name or service.

Order matters: the first group whose pattern matches wins, so specific groups come before general ones (a fire water
pump is FWP, not PMP "centrifugal pump"). Groups that aren't equipment (services, commissioning tools, PPE, fuel) are
not here: they never appear as MEL lines.
"""

import re
from dataclasses import dataclass

TENANT_SLUG = "spog"
ATTRIBUTE_KEY = "sap_material_group"
ATTRIBUTE_LABEL = "SPE material group (SAP)"


@dataclass(frozen=True)
class MaterialGroup:
    code: str  # SPE's SAP material group code, e.g. "SLP"
    description: str  # as in SPE's MAT GROUP sheet, e.g. "SEA WATER LIFT PUMP"
    discipline: str  # Marine, Instrument, Telecom, Piping
    category: str  # MasterAtlas equipment category code
    pattern: re.Pattern[str]
    strict: bool = False  # the match must end the name (a generic word like "valve" says nothing otherwise)

    @property
    def label(self) -> str:
        return f"{self.code} - {self.description}"


def _g(
    code: str, description: str, discipline: str, category: str, pattern: str, strict: bool = False
) -> MaterialGroup:
    return MaterialGroup(code, description, discipline, category, re.compile(pattern, re.IGNORECASE), strict)


GROUPS: list[MaterialGroup] = [
    # ---- Marine (Material Template - SPOG - Marine) ------------------------------------------------------------
    _g("FWP", "FIRE WATER PUMP", "Marine", "pumps.centrifugal.firewater",
       r"\bfire\s*-?\s*water\s+(booster\s+|jockey\s+)?pump|\bfirewater\s+pump|\bfire\s+pump|\bf\.?w\.?p\b"),
    _g("SLP", "SEA WATER LIFT PUMP", "Marine", "pumps.centrifugal.seawater_lift",
       r"\bsea\s*-?\s*water\s+lift|\bseawater\s+lift|\bs\.?w\.?l\.?p\b|\bcaisson\s+pump"),
    _g("DWP", "DEEP WELL PUMP", "Marine", "pumps.centrifugal.submersible", r"\bdeep\s*-?\s*well\s+pump"),
    _g("EDG", "EMERGENCY DIESEL GEN", "Marine", "electrical.generators",
       r"\bemergency\s+(diesel\s+)?gen(erator|set)?\b|\bemergency\s+d\.?g\b|\bedg\b"),
    _g("ESG", "ESSENTIAL DIESEL GEN", "Marine", "electrical.generators",
       r"\bessential\s+(diesel\s+)?gen(erator|set)?\b|\bessential\s+d\.?g\b|\besg\b"),
    _g("IAC", "INSTR AIR COMPRESSOR", "Marine", "compressors.air",
       r"\b(instrument|instr\.?|service|utility|plant)\s+air\s+compressor|\bair\s+compressor"),
    _g("HYP", "HYPOCHLORINATION PKG", "Marine", "utility_packages.cooling_water",
       r"\bhypo\s*-?\s*chlorinat|\belectro\s*-?\s*chlorinat"),
    _g("MGP", "MARINE GROWTH PREVENTION (MGPS)", "Marine", "utility_packages.cooling_water",
       r"\bmgps\b|\bmarine\s+growth\s+prevent|\banti\s*-?\s*fouling\s+system"),
    _g("SWT", "SLOP WATER TREATMENT", "Marine", "offshore_marine.marine_packages.bilge",
       r"\bslop\s+(water\s+)?treat|\boily\s+water\s+separat|\bbilge\s+(water\s+)?separat"),
    _g("STP", "SEWAGE TREATMENT PLT", "Marine", "offshore_marine.marine_packages.sewage",
       r"\bsewage\s+treat|\bsewage\s+plant|\bs\.?t\.?p\b"),
    _g("FWG", "FRESH WATER GEN", "Marine", "utility_packages.fresh_water",
       r"\bfresh\s*-?\s*water\s+gen|\bwater\s*maker|\bf\.?w\.?g\b|\breverse\s+osmosis"),
    _g("DOP", "DIESEL OIL PURIFIER", "Marine", "utility_packages.diesel_system",
       r"\b(diesel|fuel|heavy\s+fuel|m\.?d\.?o|h\.?f\.?o|d\.?o|f\.?o)\.?\s*(oil\s+)?purifier"),
    _g("HEL", "HELIFUEL PKG", "Marine", "utility_packages.diesel_system", r"\bheli\s*-?\s*fuel|\bhelicopter\s+refuel"),
    _g("DV", "DELUGE VALVE", "Marine", "safety.fire_fighting", r"\bdeluge\b"),
    _g("DF", "DECK FOAM", "Marine", "safety.fire_fighting", r"\b(deck\s+)?foam\b"),
    _g("FWC", "PLATE AND FRAME COOLER", "Marine", "heat_transfer.plate",
       r"\bplate\s*(and|&)\s*frame|\bplate\s+(type\s+)?(cooler|heat\s+exchanger)|\bp\.?h\.?e\b"),
    _g("PMP", "CENTRIFUGAL PUMP", "Marine", "pumps.centrifugal", r"\bcentrifugal\s+pump"),
    # ---- Instruments (Format MM_SPOG Inst inputs - SAP Codes; Material Template - SPOG - Instruments) ------------
    _g("BS&W", "BS&W ANALYZER", "Instrument", "instrumentation.analyzers", r"\bbs\s*&\s*w\b|\bbasic\s+sediment"),
    _g("OIW", "OIL IN WATER", "Instrument", "instrumentation.analyzers", r"\boil\s*-?\s*in\s*-?\s*water\b|\boiw\b"),
    _g("H2S", "H2S ANALYZER", "Instrument", "instrumentation.analyzers", r"\bh2s\s+analy[sz]er"),
    _g("HC", "HC ANALYZER", "Instrument", "instrumentation.analyzers",
       r"\b(hc|hydrocarbon|dew\s*point|gas)\s+analy[sz]er"),
    _g("CRUDE MTR", "CRUDE METERING", "Instrument", "mechanical_packages.metering",
       r"\b(crude|oil|liquid)\s+(fiscal\s+)?meter(ing)?\b"),
    _g("GAS MTR", "GAS METERING", "Instrument", "mechanical_packages.metering",
       r"\bgas\s+(fiscal\s+)?meter(ing)?\b|\bfiscal\s+meter"),
    _g("CORIOLIS", "MASS FLOW METER", "Instrument", "instrumentation.flow.coriolis", r"\bcoriolis\b|\bmass\s+flow\s*meter"),
    _g("MG FT", "MAGNETIC FLOW TRANSMITTER", "Instrument", "instrumentation.flow.magnetic",
       r"\bmag(netic)?\s+flow\s*(meter|transmitter)|\belectromagnetic\s+flow"),
    _g("TURBINE", "TURBINE FLOW METER", "Instrument", "instrumentation.flow.turbine", r"\bturbine\s+flow\s*meter"),
    _g("ULTRASONI", "ULTRASONIC FLOW METER", "Instrument", "instrumentation.flow.ultrasonic", r"\bultrasonic\s+flow"),
    _g("VENTURI", "VENTURI FLOW METER", "Instrument", "instrumentation.flow.dp", r"\bventuri\b"),
    _g("ORIFICE", "ORIFICE / RESTRICTION ORIFICE", "Instrument", "instrumentation.flow.dp", r"\borifice\b"),
    _g("ROTAMETER", "ROTAMETER", "Instrument", "instrumentation.flow.variable_area", r"\brotameter|\bvariable\s+area\s+flow"),
    _g("DP FLOW", "DP FLOW TRANSMITTER", "Instrument", "instrumentation.flow.dp",
       r"\b(dp|differential\s+pressure)\s+flow|\bflow\s*(meter|transmitter|element)\b"),
    _g("RADAR LT", "RADAR LEVEL TRANSMITTER", "Instrument", "instrumentation.pressure.level", r"\bradar\s+level"),
    _g("MAG LVL TX", "MAGNETOSTRICTIVE LEVEL TRANSMITTER", "Instrument", "instrumentation.pressure.level",
       r"\bmagnetostrictive"),
    _g("MG LVL GG", "MAGNETIC LEVEL GUAGE", "Instrument", "instrumentation.pressure.level",
       r"\bmagnetic\s+level\s+(gauge|guage|indicator)"),
    _g("SIGHT GLS", "SIGHT GLASS", "Instrument", "instrumentation.pressure.level", r"\bsight\s+glass|\blevel\s+glass"),
    _g("TGS", "TANK GAUGING SYSTEM", "Instrument", "instrumentation.pressure.level",
       r"\btank\s+gaug|\bcargo\s+(tank\s+)?gaug|\bradar\s+gaug|\bt\.?g\.?s\b"),
    _g("DPT", "DIFFERENTIAL PRESSURE TRANSMITTER", "Instrument", "instrumentation.pressure.transmitters",
       r"\b(differential\s+pressure|d\.?p\.?)\s+transmitter|\bdpt\b"),
    _g("DPG", "DIFFERENTIAL PRESSURE GUAGE", "Instrument", "instrumentation.pressure.gauges",
       r"\b(differential\s+pressure|d\.?p\.?)\s+(gauge|guage)|\bdpg\b"),
    _g("PT", "PRESSURE TRANSMITTER", "Instrument", "instrumentation.pressure.transmitters", r"\bpressure\s+transmitter"),
    _g("PG", "PRESSURE GUAGE", "Instrument", "instrumentation.pressure.gauges", r"\bpressure\s+(gauge|guage)"),
    _g("TEMP TX", "TEMPERATURE TRANSMITTER", "Instrument", "instrumentation.temperature",
       r"\btemp(erature)?\s+transmitter"),
    _g("TEMPGUAGE", "TEMPERATURE GUAGE", "Instrument", "instrumentation.temperature",
       r"\btemp(erature)?\s+(gauge|guage)|\bthermowell"),
    _g("PSV", "PRESSURE SAFETY VALVE", "Instrument", "valves.safety_relief.psv",
       r"\bpressure\s+(safety|relief)\s+valve|\bsafety\s+(relief\s+)?valve|\brelief\s+valve|\bpsv\b|\bprv\b"),
    _g("RUP DISC", "RUPTURE DISC", "Instrument", "valves.safety_relief.rupture_disc", r"\brupture\s+dis[ck]|\bbursting\s+dis[ck]"),
    _g("REGULATOR", "PRESSURE REGULATOR", "Instrument", "valves.control", r"\b(pressure\s+)?regulator\b"),
    _g("CTRL VLV", "CONTROL VALVE", "Instrument", "valves.control", r"\bcontrol\s+valve|\bctrl\s+vlv"),
    _g("AFDS", "ADDRESSABLE FIRE DETECTION SYSTEM", "Instrument", "instrumentation.fire_gas",
       r"\baddressable\s+fire|\bfire\s+(alarm|detection)\s+(system|panel)|\bafds\b"),
    _g("DETECTOR", "HC / H2S / FLAME / OPEN PATH / MANUAL CALL POINT / SMOKE / HEAT", "Instrument",
       "instrumentation.fire_gas",
       r"\b(gas|flame|smoke|heat|h2s|hc|open\s+path)\s+detector|\bmanual\s+call\s+point|\bfire\s*&\s*gas|\bf\s*&\s*g\b"),
    _g("ICSS", "ICSS", "Instrument", "instrumentation.dcs",
       r"\bicss\b|\bintegrated\s+control\s+and\s+safety|\bdcs\b|\bdistributed\s+control"),
    # ---- Telecom (Format MM_SPOG Inst inputs-Telecom) ------------------------------------------------------------
    _g("PA", "PAGA SYSTEM", "Telecom", "telecom.pa_ga",
       r"\bpaga\b|\bpublic\s+address|\bgeneral\s+alarm|\bp\.?a\.?\s*/\s*g\.?a\b"),
    _g("CCTV", "CCTV SYSTEM", "Telecom", "telecom.cctv", r"\bcctv\b|\bclosed\s+circuit\s+tele"),
    _g("PABX", "PABX SYSTEM", "Telecom", "telecom.telephone", r"\bpabx\b|\btelephone\s+(system|exchange)"),
    _g("LAN", "LAN SYSTEM", "Telecom", "telecom.telephone", r"\blan\s+system|\blocal\s+area\s+network"),
    _g("GMDSS", "GMDSS SYSTEM", "Telecom", "telecom.radio", r"\bgmdss\b"),
    _g("UHF", "UHF RADIO SYSTEM", "Telecom", "telecom.radio", r"\buhf\b"),
    _g("VHF", "VHF AM / VHF FM", "Telecom", "telecom.radio", r"\bvhf\b"),
    _g("CRANE RADIO", "CRANE RADIO SYSTEM", "Telecom", "telecom.radio", r"\bcrane\s+radio"),
    _g("NDB", "NON DIRECTIONAL BEACON", "Telecom", "telecom.radio", r"\bnon\s*-?\s*directional\s+beacon|\bndb\b"),
    _g("TELEMETRY", "OFFLOADING TELEMETRY SYSTEM", "Telecom", "telecom.radio", r"\btelemetry"),
    _g("VSAT", "VSAT SYSTEM", "Telecom", "telecom.satellite", r"\bvsat\b"),
    _g("FBB", "FLEET BROADBAND", "Telecom", "telecom.satellite", r"\bfleet\s*broad\s*band|\bfbb\b|\binmarsat"),
    _g("MICROWAVE", "MICROWAVE SYSTEM", "Telecom", "telecom.radio", r"\bmicrowave\s+(link|system|radio)"),
    _g("RADAR", "RADAR SYSTEM", "Telecom", "telecom", r"\b(x|s)\s*-?\s*band\s+radar|\bradar\s+(system|scanner)"),
    _g("MET", "METEOROLOGICAL SYSTEM", "Telecom", "telecom", r"\bmeteorolog|\bmet\s+(ocean\s+)?system|\bweather\s+station"),
    _g("U-LIGHT", "U-LIGHT SYSTEM (NAVAIDS)", "Telecom", "telecom",
       r"\bnav\s*-?\s*aid|\bfog\s*horn|\bmarine\s+lantern|\bu\s*-?\s*light"),
    _g("ENT", "ENTERTAINMENT SYSTEM", "Telecom", "telecom", r"\bentertainment\s+system|\btv\s+system"),
    _g("CLOCK", "MASTER CLOCK SYSTEM", "Telecom", "telecom", r"\bmaster\s+clock"),
    _g("TNMS", "TELECOM NETWORK MANAGEMENT SYSTEM", "Telecom", "telecom.telephone", r"\btnms\b|\bnetwork\s+management"),
    _g("VOICE REC", "MULTICHANNEL VOICE RECORDING", "Telecom", "telecom", r"\bvoice\s+record"),
    # ---- Piping (Material Template - SPOG - Piping; Marine bulk A25M / BUL) ---------------------------------------
    _g("DNFW", "DSS NACE FLANGE / FITTINGS", "Piping", "piping.fittings",
       r"\bflange|\belbow|\bweldolet|\breducer|\bspectacle\s+blind|\bspade\b|\bgasket|\btee\b"),
    _g("DNPS", "DSS NACE PIPE", "Piping", "piping.pipe", r"\bpipe\s+(smls|seamless|welded)|\bpiping\s+bulk"),
    # ---- General valves (last: anything named a valve but not a PSV, control or deluge valve) --------------------
    _g("VLV", "VALVE", "Marine", "valves", r"\bvalves?\b", strict=True),
]  # fmt: skip

BY_CODE = {g.code: g for g in GROUPS}


# Words that may follow the item's own name without changing what it is ("Deluge Valve Cabinet", "FWG Unit No.1").
GENERIC_TAIL = {"unit", "units", "package", "packages", "pkg", "skid", "skids", "system", "systems", "set", "sets",
                "panel", "panels", "cabinet", "cabinets", "station", "module", "assembly", "assy", "valve", "valves",
                "type", "no", "no.", "nos", "with", "c/w", "and", "&", "for", "plant", "equipment", "pump", "pumps",
                "complete", "aft", "fwd", "port", "stbd", "sb", "ps"}  # fmt: skip


def _core(name: str) -> str:
    """The item part of a name: without location or notes after " - ", in brackets or after "for" (an "Air Reservoir
    for Emergency Shut-off Valve" is a reservoir)."""
    return re.split(r"\s+[-" + chr(0x2013) + r"]\s+|\(|\s+for\s+", name, maxsplit=1, flags=re.IGNORECASE)[
        0
    ]  # hyphen or en dash


def _ends_item(text: str, end: int, strict: bool = False) -> bool:
    """Whether a match ending at `end` is the item itself, not a word describing another one ("L.O. Purifier
    Heater" is a heater): only numbers, single letters and generic words may follow."""
    rest = re.sub(
        r"^\w*", "", text[end:]
    )  # a pattern may stop inside a word ("Treat|ment"): finish that word
    words = re.findall(r"[a-z0-9./&]+", rest.lower())
    if strict:
        return all(w.strip(".").isdigit() or len(w.strip(".")) == 1 for w in words)
    return all(w in GENERIC_TAIL or w.strip(".").isdigit() or len(w.strip(".")) == 1 for w in words)


def match_group(name: str, *others: str) -> MaterialGroup | None:
    """The SPE material group an equipment line belongs to: the first group naming the item itself, in its name,
    else in its service or type (first match wins)."""
    for text in (_core(name), *others):
        if not text or not text.strip():
            continue
        for g in GROUPS:
            if any(_ends_item(text, m.end(), g.strict) for m in g.pattern.finditer(text)):
                return g
    return None
