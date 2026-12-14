"""Find the organization's SAP codes that answer a question in plain words ("SAP code for a 12 inch 1500# ultrasonic
flow meter in carbon steel"): everyday words are translated to the abbreviations SPE's short texts use (FLW MTR, Tx,
CTRL VLV, 12", 1500#, CS...), and codes are ranked by how many of the asked words, size and rating they carry."""

import re
import uuid
from dataclasses import dataclass

from sqlalchemy import or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.modules.materials.fit import fit
from app.modules.materials.models import MaterialCode

# Questions about codes: "SAP code", "material code / number", "service code", "code for ...", "item code".
CODE_QUESTION = re.compile(
    r"\b(sap|material\s+(code|number|no)|mat\.?\s*(code|no)|item\s+code|service\s+code|stock\s+code|codes?\s+for)\b",
    re.IGNORECASE,
)
# A code typed as is: SPE material codes (letters and digits, 6+) or 7-digit service numbers.
CODE_TOKEN = re.compile(r"\b(?=[A-Z0-9.]*\d)(?=[A-Z0-9.]*[A-Z])[A-Z0-9.]{6,40}\b|\b40\d{5}\b")
# Words that make it also a vendor question (then the web search stays on).
VENDOR_WORDS = re.compile(
    r"\b(vendors?|suppliers?|manufacturers?|makers?|who\s+(makes|supplies)|oem)\b", re.IGNORECASE
)

# Everyday word -> how SPE's code texts write it (the word itself always counts too).
SYNONYMS: dict[str, tuple[str, ...]] = {
    "flow": ("flw",), "meter": ("mtr", "metering"), "meters": ("mtr",), "transmitter": ("tx", "transmit"),
    "pressure": ("pres", "pr"), "gauge": ("guage", "gg"), "valve": ("vlv",), "valves": ("vlv",),
    "control": ("ctrl",), "temperature": ("temp",), "differential": ("diff", "dp"), "level": ("lvl", "lt"),
    "magnetic": ("mag", "mg"), "rupture": ("rup",), "disc": ("disk",), "disk": ("disc",), "analyzer": ("analyser",),
    "analyser": ("analyzer",), "safety": ("psv",), "relief": ("psv",), "detector": ("det",), "glass": ("gls",),
    "restriction": ("rest",), "diaphragm": ("diapg", "diap"), "thermowell": ("tw",), "compressor": ("compr",), "pump": ("pmp", "pump"),
    "generator": ("dg", "gen"), "seawater": ("swlp", "slp"), "firewater": ("fwp",), "sewage": ("stp",),
    "purifier": ("dop",), "stainless": ("ss", "316"), "duplex": ("dss",), "flange": ("flan", "fw"),
    "elbow": ("elb",), "gasket": ("gs",), "weldolet": ("wo",), "reducer": ("red",), "telephone": ("tel",),
    "speaker": ("spk",), "camera": ("cam",), "cabinet": ("cab",), "hazardous": ("haz",),
}  # fmt: skip
PHRASES = (  # several words as one term
    (r"\bcarbon\s+steel\b", "cs"), (r"\bsuper\s*duplex\b", "sdss"), (r"\bsea\s*water\s+lift\b", ("swlp", "sea water lift", "slp")),
    (r"\bfire\s*water\s+pump\b", ("fwp", "fire water pump")), (r"\bfresh\s*water\s+gen\w*", "fwg"), (r"\bcontrol\s+valve\b", ("ctrl vlv", "control valve")),
    (r"\bmass\s+flow\b", "coriolis"), (r"\bemergency\s+(diesel\s+)?gen\w*", "edg"),
)  # fmt: skip
STOP = {"what", "is", "the", "a", "an", "for", "of", "sap", "code", "codes", "material", "number", "no", "item",
        "service", "stock", "please", "give", "me", "find", "show", "our", "we", "use", "with", "in", "and", "to",
        "which", "do", "have", "any", "get", "need", "type", "mat", "on", "at"}  # fmt: skip


@dataclass
class Asked:
    codes: list[str]  # codes typed as is
    terms: list[tuple[str, ...]]  # each asked word with its spellings in code texts
    size: str | None  # '12"'
    rating: str | None  # '1500#'
    capacity: float | None = None  # m3/h asked for ("above 3000 m3/hr" -> 3001)
    words: str = ""  # the question in lower case


def parse_question(question: str) -> Asked:
    codes = list(dict.fromkeys(m.group(0) for m in CODE_TOKEN.finditer(question)))
    text = question.lower()
    size = None
    if m := re.search(r"(\d+(?:\.\d+)?)\s*(?:\"|''|inch(?:es)?\b|in\b|nps\b)", text):
        size = f'{m.group(1).rstrip("0").rstrip(".") if "." in m.group(1) else m.group(1)}"'
    rating = None
    if m := re.search(r"(?:class|cl\.?|#)\s*(\d{3,4})\b|\b(\d{3,4})\s*(?:#|lbs?\b|class\b)", text):
        rating = f"{m.group(1) or m.group(2)}#"
    # A flow asked for: "3000 m3/hr", "above 3000 m3/h" (just over), "below 500 m3/hr" (just under).
    capacity = None
    if m := re.search(
        r"(above|over|more\s+than|>|below|under|less\s+than|<)?\s*(\d+(?:\.\d+)?)\s*m3\s*/\s*h", text
    ):
        value = float(m.group(2))
        side = (m.group(1) or "").strip()
        capacity = (
            value + 1
            if side in ("above", "over", ">") or side.startswith("more")
            else (value - 1 if side in ("below", "under", "<") or side.startswith("less") else value)
        )
    whole = text
    terms: list[tuple[str, ...]] = []
    for pattern, spelled in PHRASES:
        if re.search(pattern, text):
            terms.append(spelled if isinstance(spelled, tuple) else (spelled,))
            text = re.sub(pattern, " ", text)
    text = re.sub(
        r"\d+(?:\.\d+)?\s*(?:\"|''|inch(?:es)?\b|in\b|nps\b)|(?:class|cl\.?|#)\s*\d{3,4}|\d{3,4}\s*(?:#|lbs?|class)"
        r"|(?:above|over|more\s+than|below|under|less\s+than)?\s*\d+(?:\.\d+)?\s*(?:m3\s*/\s*h\w*|bar\w*|mw|kw)",
        " ",
        text,
    )
    for code in codes:
        text = text.replace(code.lower(), " ")
    for word in re.findall(r"[a-z0-9&]+", text):
        if word in STOP or len(word) < 2 or word.isdigit():
            continue
        terms.append((word, *SYNONYMS.get(word, ())))
    return Asked(codes, terms, size, rating, capacity, whole)


def _exact(text: str, value: str) -> bool:
    """A size or rating as a whole value: '4"' is not inside '14"', '300#' not inside '1300#', and the outlet
    of an inlet x outlet pair ('1.5"X2"') isn't the size asked for."""
    return re.search(rf"(?<![\d.xX]){re.escape(value)}", text) is not None


def _unasked(hay: str, words: str) -> int:
    """Qualifiers a code adds that the question didn't ask for (differential, non-hazardous): one point each."""
    n = 0
    if _has(hay, "diff") and not re.search(r"\b(diff|differential|dp)\b", words):
        n += 1
    if re.search(r"\bnon[\s-]*haz", hay) and not re.search(r"\bnon[\s-]*haz", words):
        n += 1
    return n


def _has(hay: str, spelling: str) -> bool:
    return re.search(rf"(?<![a-z0-9]){re.escape(spelling)}(?![a-z])", hay) is not None


async def find_codes(
    session: AsyncSession, tenant_id: uuid.UUID, question: str, limit: int = 8
) -> list[MaterialCode]:
    """The organization's codes that best answer the question: typed codes first, then those carrying most of the
    asked words (and the asked size and rating). Empty when nothing carries at least half of them."""
    asked = parse_question(question)
    found: list[MaterialCode] = []
    if asked.codes:
        found = list(
            await session.scalars(
                select(MaterialCode).where(
                    MaterialCode.tenant_id == tenant_id, MaterialCode.code.in_(asked.codes)
                )
            )
        )
    if not asked.terms:
        return found[:limit]
    spellings = {s for t in asked.terms for s in t if len(s) >= 3}
    if not spellings:
        return found[:limit]
    likes = [
        col.ilike(f"%{s}%")
        for s in spellings
        for col in (
            MaterialCode.short_text,
            MaterialCode.item,
            MaterialCode.material_group_name,
            MaterialCode.description,
        )
    ]
    candidates = list(
        await session.scalars(
            select(MaterialCode).where(MaterialCode.tenant_id == tenant_id, or_(*likes)).limit(4000)
        )
    )
    scored: list[tuple[int, str, MaterialCode]] = []
    for c in candidates:
        attrs = c.attributes or {}
        hay = " ".join(
            [
                c.short_text,
                c.item,
                c.material_group,
                c.material_group_name,
                c.description,
                *map(str, attrs.values()),
            ]
        ).lower()
        hits = sum(1 for t in asked.terms if any(_has(hay, s) for s in t))
        if hits * 2 < len(asked.terms):
            continue
        # A word in the code's own text counts double one found only in its group or long text: the groups can be
        # loose (SPE files a diaphragm pressure gauge under "PRESSURE TRANSMITTER").
        own = " ".join([c.short_text, c.item]).lower()
        item = (
            c.item.lower()
        )  # words naming the item type count once more: ultrasonic meters before other meters
        score = (
            hits
            + sum(1 for t in asked.terms if any(_has(own, s) for s in t))
            + sum(1 for t in asked.terms if any(_has(item, s) for s in t))
            - _unasked(hay, asked.words)
        )
        if asked.size:
            score += 2 if (attrs.get("size") == asked.size or _exact(c.short_text, asked.size)) else -1
        if asked.rating:
            score += 2 if (attrs.get("rating") == asked.rating or _exact(c.short_text, asked.rating)) else -1
        if asked.capacity is not None:  # the code's flow range holds the asked flow ("SWLP ... >3001m3/hr")
            score += fit(f"{c.short_text} {c.description}", {"capacity": asked.capacity}, "").score
        scored.append((score, c.code, c))
    scored.sort(key=lambda x: (-x[0], x[1]))
    if (
        scored
    ):  # well below the best is another kind of item (fire water pumps for a seawater lift pump question)
        floor = scored[0][0] * 0.75
        scored = [x for x in scored if x[0] >= floor]
    seen = {c.code for c in found}
    return [*found, *[c for _, code, c in scored if code not in seen]][:limit]
