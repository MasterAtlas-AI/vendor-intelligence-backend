"""The vendor assistant: plan -> look up -> answer, grounded in the knowledge base.

1. Plan (one small AI call): which searches to run and which named vendors to look up.
2. Look up (no AI): the hybrid search (local query understanding, so no extra AI cost) and vendor records with
   approved facts, sources and the organization's own AVL status.
3. Answer (one AI call, with web search) from those records, citing them as [V1], [V2], plus a separate "From the
   web" part citing the pages found as [W1], [W2]. Citations to records that weren't given, or to pages the search
   didn't return, are removed before the answer is returned.
4. Workspace (no AI): the requirement understood (the searches' merged intent), a shortlist of the records with a
   0-1 score per dimension and flags for gaps, and the steps taken with their timings.

Two AI calls per message (about US$0.01-0.02 with the web search), metered to the organization's AI budget.
Messages that aren't about vendors skip the web search.
The client sends the recent conversation with each question; each question and its answer are also saved to the
user's chat history (`AssistantConversation`), so chats can be reopened, renamed and deleted.
"""

import asyncio
import re
import time
import uuid
from collections import defaultdict
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime
from typing import Any

import structlog
from sqlalchemy import and_, func, or_, select
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.ai.ports import AIError, Citation, LLMResult
from app.ai.service import AINotAvailable, AiService, CallContext
from app.core.exceptions import NotFound
from app.db.session import open_session
from app.domain.enums import AvlStatus, LocationType, VendorStatus
from app.domain.normalization import normalize_country, normalize_name, normalize_website, registrable_domain
from app.domain.permissions import P
from app.domain.principal import Principal
from app.modules.assistant.models import AssistantConversation, AssistantMessage
from app.modules.assistant.prompts import ANSWER, PLAN, WEB_SUPPLIERS
from app.modules.assistant.schemas import (
    AgentStep,
    AssistantAnswer,
    AssistantPlan,
    ChatAction,
    ChatRequest,
    ChatResponse,
    CitedVendor,
    CodeMatch,
    ConversationDetail,
    DimensionScores,
    DocumentMatch,
    HistoryMatch,
    PurchaseMatch,
    SavedMessage,
    ShortlistRow,
    SuggestedAction,
    WebFinding,
    WebPage,
    WebSource,
    WebSupplierSearch,
    WebVendor,
    WebVendorFound,
)
from app.modules.equipment.documents import DocumentHit, find_documents
from app.modules.equipment.models import ProcurementRecord
from app.modules.equipment.schemas import EquipmentSearch, ProjectEquipmentRead
from app.modules.equipment.service import EquipmentService
from app.modules.materials.answer import (
    CODE_QUESTION,
    CODE_TOKEN,
    SYNONYMS,
    VENDOR_WORDS,
    find_codes,
    parse_question,
)
from app.modules.materials.models import MaterialCode
from app.modules.projects.models import Project
from app.modules.search.schemas import SearchFilters, SearchHit, SearchIntent, SearchRequest, SearchResponse
from app.modules.search.service import SearchService, taxonomy
from app.modules.taxonomy.models import EquipmentCategory
from app.modules.tenant_vendors.models import TenantVendorLink
from app.modules.tenants.policy import ai_controls
from app.modules.vendors.models import Vendor, VendorAlias, VendorDomain
from app.modules.vendors.schemas import VendorDetail
from app.modules.vendors.service import VendorQueryService

log = structlog.get_logger(__name__)

MAX_SEARCHES = 5  # knowledge-base searches per question
MAX_NAMED = 5
MAX_FAMILY = 12  # records of one named vendor shown (its group's companies and country branches)
HITS_PER_SEARCH = 50  # every match a search returns (the search's own maximum)
MAX_RECORDS = 99  # every matched vendor is loaded and scored (refs run V1..V99)
AI_RECORDS = 25  # the best-matching of them are sent to the AI in full; the rest are scored in the app only
PARALLEL = 12  # searches / record loads run at once, each on its own connection
WEB_SEARCHES = 12  # web searches the answer may run (OEMs, distributors, the country asked for, offshore...)
WEB_DEPTH = "high"  # how much of each result page the web search reads
HISTORY_MESSAGES = 10
REF = re.compile(r"\[(V\d{1,2})\]")
WEB_REF = re.compile(r"\[(W\d{1,2})\]")
HIST_REF = re.compile(r"\[(H\d{1,2})\]")  # the organization's own equipment lines
DOC_REF = re.compile(r"\[(D\d{1,2})\]")  # and its project documents
CODE_REF = re.compile(r"\[(M\d{1,2})\]")  # and its SAP material / service codes
PO_REF = re.compile(r"\[(P\d{1,2})\]")  # and its purchase order lines
# Questions about the organization's own purchases: "what did we buy from Hawa", "show PO 8700000113", "who supplied
# the crude transfer pumps on 98/2".
PO_QUESTION = re.compile(
    r"\b(po|pos|p\.o\.?|purchase\s+orders?|purchas(e|ed|es|ing)|bought|buy|ordered|procured)\b"
    r"|\b(who|which\s+vendors?)\s+(supplied|delivered)\b|\b\d{10}\b",
    re.IGNORECASE,
)
PO_NUMBER = re.compile(r"\b\d{10}\b")
PO_LINES = 15  # PO lines listed (and, when allowed, sent to the AI)
PO_STOPWORDS = frozenset(
    "a an and any all are at by did do does find for from give have how i in is it list many me much of on or our "
    "show tell that the their them there these this those to us was we were what when where which who whom with "
    "po pos p.o purchase purchased purchases purchasing order orders ordered bought buy procured supplied "
    "delivered vendor vendors supplier suppliers item items line lines project projects details detail please "
    "latest last recent ever place placed raise raised get got made had has have".split()
)
DOCUMENTS = 5
HISTORY_LINES = 10
WEB_PAGES = 99  # web pages the answer and the web-supplier list may point at
WEB_VENDORS = 80  # suppliers found on the web, beyond the shortlist
SUPPLIER_SEARCHES = 5  # web searches each supplier search (one per angle, run beside the answer) may run
WEB_FINDINGS = 3  # pages kept per shortlisted vendor that the web search also found
# What a web supplier is, as the answer prompt names them (anything else is left blank rather than guessed).
VENDOR_TYPES = {
    t.lower(): t
    for t in (
        "OEM",
        "Distributor",
        "Stockist",
        "Trader",
        "Fabricator",
        "System integrator",
        "EPC",
        "Service provider",
    )
}
_LINK = re.compile(r"\(?\[[^\]\[]+\]\(([^()\s]*(?:\([^()]*\))?[^()\s]*)\)\)?")
_CITE = re.compile(r"\[[VWHDM]\d+\]")


def _strip_links(text: str) -> str:
    """The answer cites pages as [W1], never as markdown links: a link the model wrote anyway is dropped, keeping the
    [W1]-style reference it carried (a search tool's "([site]([W3]?utm_source=openai))" becomes " [W3]")."""

    def swap(m: re.Match[str]) -> str:
        cite = _CITE.search(m.group(1))
        return f" {cite.group(0)}" if cite else ""

    return _LINK.sub(swap, text)


# Marketplaces, B2B portals, directories and social sites: a page there never counts as a supplier's own site, so a web
# supplier whose only site is one of these is a generic hit and is dropped.
GENERIC_WEB_DOMAINS = frozenset(
    {
        "alibaba.com",
        "aliexpress.com",
        "made-in-china.com",
        "indiamart.com",
        "tradeindia.com",
        "exportersindia.com",
        "globalsources.com",
        "dhgate.com",
        "ec21.com",
        "ecplaza.net",
        "tradekey.com",
        "thomasnet.com",
        "globalspec.com",
        "europages.com",
        "kompass.com",
        "yellowpages.com",
        "dnb.com",
        "zoominfo.com",
        "crunchbase.com",
        "linkedin.com",
        "facebook.com",
        "twitter.com",
        "x.com",
        "youtube.com",
        "instagram.com",
        "wikipedia.org",
        "amazon.com",
        "ebay.com",
        "mfg.com",
        "directindustry.com",
        "machinio.com",
        "bizvibe.com",
        "ensun.io",
    }
)
# "approved vendors / suppliers", "AVL", "approved vendor list": the organization's own approved vendors only.
APPROVED = re.compile(
    r"\b(approved\s+(vendors?|suppliers?|manufacturers?|makers?|oems?|sources?|list)|avl)\b",
    re.IGNORECASE,
)
# Follow-ups must be the user's next questions, not the assistant offering to do something.
OFFER = re.compile(r"^(do you want|would you like|should i|shall i|can i|may i|want me)\b", re.IGNORECASE)
TITLE_CHARS = 80


def _title(question: str) -> str:
    """A saved chat's first title: its first question, shortened at a word (no AI call; the user can rename it)."""
    text = " ".join(question.split())
    if len(text) <= TITLE_CHARS:
        return text
    return text[:TITLE_CHARS].rsplit(" ", 1)[0].rstrip(",.;:") + "…"


_SITE_LABELS = {
    LocationType.HQ: "Head office",
    LocationType.FACTORY: "Factory",
    LocationType.SERVICE_CENTER: "Service centre",
    LocationType.SALES: "Sales office",
    LocationType.RND: "R&D centre",
    LocationType.OTHER: "Office",
}


def _presence(sites: list[Any]) -> str:
    """A vendor's sites in the country asked for, in a few words: factories first ("Factory in Vadodara; Sales office
    in Mumbai")."""
    order = [LocationType.FACTORY, LocationType.SERVICE_CENTER, LocationType.HQ, LocationType.SALES,
             LocationType.RND, LocationType.OTHER]  # fmt: skip
    ranked = sorted(
        sites, key=lambda loc: order.index(loc.location_type) if loc.location_type in order else 9
    )
    parts = list(
        dict.fromkeys(
            f"{_SITE_LABELS.get(loc.location_type, 'Office')} in {loc.city or loc.country}" for loc in ranked
        )
    )
    return "; ".join(parts[:3])[:120]


def _supplier_angles(countries: list[str]) -> list[str]:
    """The angles the supplier searches cover, one search each, so the web list isn't limited to what the answer's own
    searches happen to turn up."""
    if countries:
        where = ", ".join(countries)
        return [
            f"manufacturers headquartered in {where}",
            f"global manufacturers headquartered elsewhere with their own factory, office or service centre in {where}",
            f"authorized distributors, stockists and local suppliers in {where}",
        ]
    return [
        "original equipment manufacturers (OEMs), global and regional",
        "specialist and niche manufacturers, including licensed and regional builders",
        "authorized distributors, stockists and packagers",
    ]


def _record(
    ref: str,
    v: VendorDetail,
    private: bool = False,
    history: tuple[int, int, int] | None = None,
    fit: "Fit | None" = None,
) -> dict[str, Any]:
    """What the answer model sees about one vendor: approved facts only, compact. The organization's own data (AVL
    status, tags, project history) is included only when it allows sharing private data with the AI provider."""
    record: dict[str, Any] = {
        "ref": ref,
        "name": v.display_name,
        "legal_name": v.legal_name if v.legal_name != v.display_name else None,
        "country": v.hq_country,
        "city": v.hq_city,
        "website": v.website,
        "description": v.description[:600] or None,
        "equipment": [
            " - ".join(
                x
                for x in (
                    e.category.name,
                    e.name if e.name != e.category.name else "",
                    e.model_series if e.model_series and e.model_series != e.name else "",
                    ", ".join(e.standards),
                )
                if x
            )
            for e in v.equipment[:25]
        ],
        "services": [
            s.category.name + (f" - {s.name}" if s.name != s.category.name else "") for s in v.services[:15]
        ],
        "certifications": [
            c.certification.name
            + (f" (no. {c.certificate_number})" if c.certificate_number else "")
            + (f", valid to {c.valid_to}" if c.valid_to else "")
            for c in v.certifications[:15]
        ],
        "industries": [i.name for i in v.industries],
        "projects": [
            ", ".join(str(x) for x in (p.project_name, p.facility_type, p.client, p.country, p.year) if x)
            for p in v.projects[:10]
        ],
    }
    if fit is not None:
        record["meets_requirements"] = not fit.missing
        if fit.missing:
            record["not_on_record"] = fit.missing
    if private:
        record["avl_status"] = v.tenant.avl_status.value if v.tenant else None
        record["tags"] = v.tenant.tags if v.tenant else []
        if history and history[0]:
            parts = [
                f"{history[1]} equipment lines" if history[1] else "",
                f"{history[2]} PO lines" if history[2] else "",
            ]
            record["our_history"] = (
                f"used on {history[0]} of our projects ({', '.join(x for x in parts if x)})"
            )
    return record


AVL_SCORE = {"approved": 1.0, "conditional": 0.6, "unassessed": 0.3, "not_approved": 0.0, "blacklisted": 0.0}
REFERENCES_FOR_FULL_SCORE = 5
OUR_PROJECTS_FOR_FULL_SCORE = (
    3  # used on this many of the organization's own projects = full experience score
)


def _code_item(m: MaterialCode) -> str:
    """What a code is, in words: its SAP group's name ("BS&W ANALYZER" -> "BS&W analyzer")."""
    name = (m.material_group_name or m.item or "").strip()
    if name.isupper():  # keep abbreviations ("BS&W", "HC") as written
        name = " ".join(w if len(w) <= 2 or not w.isalpha() else w.lower() for w in name.split())
    return name[:1].upper() + name[1:]


def _plan_summary(plan: AssistantPlan, previous: list[VendorDetail]) -> str:
    kind = {
        "find_vendors": "Find vendors",
        "vendor_details": "Vendor details",
        "compare": "Compare vendors",
        "knowledge_question": "Question",
        "out_of_scope": "Not about vendors",
    }.get(plan.intent, plan.intent.replace("_", " ").capitalize())
    parts = [kind]
    if plan.vendor_names:
        parts.append("named: " + ", ".join(plan.vendor_names[:MAX_NAMED]))
    if previous:
        parts.append(f"{len(previous)} vendor{'s' if len(previous) != 1 else ''} from the previous answer")
    if plan.my_vendors_only:
        parts.append("your vendors only")
    return "; ".join(parts)


# Words in category names that say nothing about the equipment itself.
GENERIC_WORDS = {"equipment", "other", "general", "system", "package", "auxiliarie", "auxiliary", "rotating", "static",
                 "service", "misc", "miscellaneou", "item", "part", "unit", "type"}  # fmt: skip


def _mentions(v: VendorDetail, words: re.Pattern[str] | None) -> bool:
    """Whether a vendor with no product filed under the asked equipment still says it supplies it: in its
    description, or in a product's or service's own name. A vendor whose filed products are all something else
    (a piping stockist for "ball valves") doesn't count, whatever its description says."""
    if words is None:
        return True  # no equipment asked for: nothing to check against
    if v.equipment:
        return any(words.search(e.name or "") for e in v.equipment)
    return bool(words.search(v.description or "")) or any(words.search(x.name or "") for x in v.services)


ANSWER_SECONDS = 320  # the answer with web search; past this, it is written from the records alone
# Where the AI sometimes spills its output fields into the answer text ("cited_refs: [...]", "web_vendors: [...]").
FIELD_SPILL = re.compile(
    r"^\s*(cited_refs|web_sources|web_vendors|follow_ups|actions)\s*:|^\s*actions you can take\b", re.I | re.M
)
CLOSING_OFFER = re.compile(
    r"^(if you (want|would like|'d like|need)|would you like|do you want|let me know|shall i|should i|i can also)\b",
    re.I,
)
MD_LINK = re.compile(r"\s*\(?\[([^\]]{1,120})\]\((https?://[^)\s]+)\)\)?")
NAME_NOTE = re.compile(
    r"\s*\((?=[^)]*\b(list|listed|listing|example|examples|directory|directories|market|refurb|formerly|family|"
    r"aggregator|distributors?)\b)[^)]*\)",
    re.I,
)


def _clean_name(name: str) -> str:
    """A web supplier's name without the AI's notes in brackets ("FS-Elliott (listed by industry directories)")."""
    return " ".join(NAME_NOTE.sub("", name).split()).strip(" -/")[:200]


def _repair(answer: AssistantAnswer, renamed: dict[str, str]) -> AssistantAnswer:
    """The answer text as the user should read it: the AI's own page ids renumbered to [W1]..., anything after an
    output field it spilled into the text cut off, and pasted markdown links dropped (the pages are listed apart)."""
    text = answer.answer
    if m := FIELD_SPILL.search(text):
        text = text[: m.start()].rstrip()
    for old, new in renamed.items():
        text = re.sub(rf"\[?{re.escape(old)}\]?", f"[{new}]", text)
    text = MD_LINK.sub("", text)
    # A closing offer ("If you want, I can: ...") promises things the assistant can't do from here: drop it.
    paragraphs = re.split(r"\n\s*\n", text.strip())
    while len(paragraphs) > 1 and CLOSING_OFFER.match(paragraphs[-1].strip()):
        paragraphs.pop()
    text = "\n\n".join(paragraphs)
    text = re.sub(r"[ \t]+\n", "\n", re.sub(r"\n{3,}", "\n\n", text)).strip()
    vendors = [
        w.model_copy(update={"source_ref": renamed.get(w.source_ref.strip().strip("[]"), w.source_ref)})
        for w in answer.web_vendors
    ]
    return answer.model_copy(update={"answer": text, "web_vendors": vendors})


def _code_record(ref: str, m: "MaterialCode") -> dict[str, Any]:
    """One of the organization's SAP codes, as the answer model sees it (only when sharing is allowed)."""
    return {
        "ref": ref, "code": m.code, "kind": m.kind, "short_text": m.short_text,
        "description": m.description[:300] or None, "group": f"{m.material_group} - {m.material_group_name}",
        "unit": m.uom or None, "details": {k: v for k, v in (m.attributes or {}).items() if v} or None,
    }  # fmt: skip


SPEC_LABELS = (("moc_wetted", ""), ("moc", ""), ("moc_internals", "internals "), ("size", ""), ("rating", ""),
               ("end_connection", ""), ("actuator", ""), ("valve_type", ""), ("area_classification", ""))  # fmt: skip


def _spec(m: "MaterialCode") -> str:
    a = m.attributes or {}
    return ", ".join(f"{label}{a[k]}" for k, label in SPEC_LABELS if a.get(k))


def _code_match(ref: str, m: "MaterialCode", category_name: str | None = None) -> CodeMatch:
    return CodeMatch(ref=ref, code=m.code, kind=m.kind, short_text=m.short_text, discipline=m.discipline,
                     material_group=m.material_group, material_group_name=m.material_group_name, uom=m.uom,
                     description=m.description, specification=_spec(m), category_name=category_name,
                     attributes={k: str(v) for k, v in (m.attributes or {}).items() if v})  # fmt: skip


def _code_text(question: str, codes: dict[str, "MaterialCode"]) -> str:
    """The answer to a code question, written from the codes themselves (no AI): the code that was named, or the
    closest codes with what tells them apart."""
    if not codes:
        return ("No SAP code in your material master matches that. Try other words (e.g. the item type, material, size "
                "or rating), or browse the Material codes page.")  # fmt: skip

    def line(ref: str, m: "MaterialCode") -> str:
        group = m.material_group_name or m.material_group
        bits = [b for b in (group, m.discipline if m.kind == "material" else "service", _spec(m),
                            f"unit {m.uom}" if m.uom else "") if b]  # fmt: skip
        return f"{m.code}: {m.short_text} ({'; '.join(bits)}) [{ref}]"

    # Codes typed in the question, all found: say what each is (with its long text when there is one).
    named = [(ref, m) for ref, m in codes.items() if m.code.upper() in question.upper()]
    if named and len(named) == len(CODE_TOKEN.findall(question)):
        intro = (
            "This code is in your material master:"
            if len(named) == 1
            else "These codes are in your material master:"
        )
        text = intro + "\n" + "\n".join(f"- {line(ref, m)}" for ref, m in named)
        only = named[0][1]
        return text + (f"\n\nLong text: {only.description}" if len(named) == 1 and only.description else "")
    items = list(codes.items())
    head = f"Best match in your material master: {line(*items[0])}"
    rest = "\n".join(f"- {line(ref, m)}" for ref, m in items[1:])
    return head + (
        f"\n\nOther close codes (they differ in material, size, rating or band):\n{rest}" if rest else ""
    )


def _po_item(notes: str) -> str:
    """A PO line's description from its notes ("Line 10: Centrifugal pump 610-H · SAP material ... · qty 1 NOS")."""
    first = next((ln for ln in notes.splitlines() if ln.strip() and not ln.startswith("[")), "")
    first = re.sub(r"^Line \d+:\s*", "", first)
    first = re.sub(r"\s*·\s*SAP vendor \S+.*$", "", first)
    # SPE's catch-all codes for one-off purchases ("MAOPKGDWN", group MARINOPS) say nothing about the item.
    first = re.sub(r"\s*·\s*SAP material MAOPKG\w*(\s*·\s*group \w+)?", "", first)
    return first.strip()[:200]


def _po_record(ref: str, r: "ProcurementRecord", project: str) -> dict[str, Any]:
    """One of the organization's PO lines, as the answer model sees it (only when sharing is allowed)."""
    return {
        "ref": ref, "po_number": r.po_number, "po_date": r.po_date.isoformat() if r.po_date else None,
        "vendor": r.vendor_name, "item": _po_item(r.notes), "project": project,
    }  # fmt: skip


def _with_po_lines(
    text: str,
    refs: dict[str, tuple["ProcurementRecord", str]],
    total: int,
    pos: int,
    vendors: list[tuple[str, int, int]] | None = None,
) -> str:
    """The matching PO lines, listed by the app above the AI's text (it may not be given them)."""
    head = f"From your purchase orders: {total} matching line{'s' if total != 1 else ''} on {pos} PO{'s' if pos != 1 else ''}:"
    lines = [
        f"- PO {r.po_number}{f' ({r.po_date.isoformat()})' if r.po_date else ''} · {r.vendor_name} · "
        f"{_po_item(r.notes)} · {name} [{ref}]"
        for ref, (r, name) in list(refs.items())[:8]
    ]
    more = total - len(lines)
    tail = (
        [f"…and {more} more line{'s' if more != 1 else ''} in the project's Procurement tab."]
        if more > 0
        else []
    )
    if vendors and len(vendors) > 1:
        shown = "; ".join(f"{v} ({n} PO{'s' if n != 1 else ''})" for v, n, _ in vendors)
        head += f"\nSuppliers: {shown}{'; and others' if len(vendors) == 8 else ''}.\nNewest lines:"
    return head + "\n" + "\n".join(lines + tail) + ("\n\n" + text if text.strip() else "")


def _with_purchases(text: str, bought: dict[uuid.UUID, str], refs: dict[str, VendorDetail]) -> str:
    """The suppliers the organization's own POs show for the item, ahead of the AI's text (it isn't given the POs
    when the organization keeps its data out of prompts)."""
    lines = [f"- {v.display_name} [{ref}]: {bought[v.id]}" for ref, v in refs.items() if v.id in bought]
    if not lines:
        return text
    return "From your purchase orders:\n" + "\n".join(lines) + ("\n\n" + text if text.strip() else "")


def _with_codes(text: str, codes: dict[str, "MaterialCode"], shared: bool) -> str:
    """A code question's answer always names the codes found: if the AI didn't cite them (or wasn't given them,
    when the organization keeps its data out of prompts), they are listed under the text."""
    if not codes or CODE_REF.search(text):
        return text
    lines = [
        f"- {m.code}: {m.short_text}{f' ({m.uom})' if m.uom else ''} [{ref}]" for ref, m in codes.items()
    ]
    head = (
        "Closest SAP codes in your material master:"
        if shared
        else "SAP codes in your material master that match:"
    )
    return (text.rstrip() + "\n\n" if text.strip() else "") + head + "\n" + "\n".join(lines)


def _with_best_matches(text: str, refs: dict[str, VendorDetail], fits: dict[uuid.UUID, "Fit"]) -> str:
    """When the answer names no record although some meet the request, list the best of them, so the user always
    gets the knowledge-base result in the text, not only in the shortlist."""
    if REF.search(text) or not refs:
        return text
    best = [(ref, v) for ref, v in refs.items() if not fits[v.id].missing][:8] or list(refs.items())[:5]
    lines = []
    for ref, v in best:
        where = ", ".join(x for x in (v.hq_city, v.hq_country) if x)
        lines.append(f"- {v.display_name}{f' ({where})' if where else ''} [{ref}]")
    head = (
        "Best matches in your records:"
        if not fits[best[0][1].id].missing
        else "Closest matches in your records:"
    )
    return (text.rstrip() + "\n\n" if text.strip() else "") + head + "\n" + "\n".join(lines)


def _asks(intent: SearchIntent) -> bool:
    return bool(intent.equipment_categories or intent.standards or intent.certifications or intent.countries)


# Relevance is a similarity (a strong match is about 0.6-0.7, unrelated text about 0.4), not a percentage: within an
# answer it is shown against the best match, so the best reads 100 and unrelated text close to 0.
RELEVANCE_FLOOR = 0.35


def _relative_relevance(rows: list[ShortlistRow]) -> list[ShortlistRow]:
    values = [r.scores.relevance for r in rows if r.scores.relevance is not None]
    if not values:
        return rows
    best = max(values)
    floor = min(RELEVANCE_FLOOR, best / 2)
    for r in rows:
        if r.scores.relevance is not None and best > floor:
            r.scores.relevance = round(max(0.0, min(1.0, (r.scores.relevance - floor) / (best - floor))), 3)
    return rows


def _squash(value: str) -> str:
    return re.sub(r"[^a-z0-9]", "", value.lower())


@dataclass
class Fit:
    """How a vendor's approved record meets exactly what the question asked (not what the AI's searches added)."""

    equipment: float | None  # 1 a product in an asked category (or under it), 0.5 only a broader one, 0 none
    standards: float | None  # share of the asked standards and certifications on record
    missing: list[str]  # what isn't on record, e.g. "API 610", "BB2 (only pumps in general on record)"


def _fit(v: VendorDetail, req: SearchIntent | None, labels: dict[str, str]) -> Fit:
    if req is None:
        return Fit(None, None, [])
    missing: list[str] = []
    equipment: float | None = None
    if req.equipment_categories:
        have = [e.category.code for e in v.equipment]
        exact = any(c == w or c.startswith(f"{w}.") for w in req.equipment_categories for c in have)
        broader = [c for w in req.equipment_categories for c in have if w.startswith(f"{c}.")]
        equipment = 1.0 if exact else 0.5 if broader else 0.0
        wanted = " / ".join(labels.get(w, w) for w in req.equipment_categories)
        if not exact:
            general = labels.get(broader[0], broader[0]) if broader else ""
            missing.append(f"{wanted} (only {general.lower()} in general on record)" if general else wanted)
    standards: float | None = None
    asked = [*req.standards]
    # A certification that only restates an asked standard ("API 610" and the API_610 certificate) is the same ask.
    asked += [
        c
        for c in req.certifications
        if not any(_squash(x) and _squash(x) in _squash(c) for x in req.standards)
    ]
    if asked:
        have_std = {_squash(x) for e in v.equipment for x in e.standards}
        have_std |= {_squash(c.certification.name) for c in v.certifications}
        have_std |= {_squash(c.certification.code) for c in v.certifications}
        lacking = [
            a for a in asked if not any(_squash(labels.get(a, a)) in h or _squash(a) in h for h in have_std)
        ]
        standards = round(1 - len(lacking) / len(asked), 3)
        missing += [labels.get(a, a) for a in lacking]
    return Fit(equipment, standards, missing)


def _merge_intents(intents: list[SearchIntent]) -> SearchIntent | None:
    """One requirement from the searches run: every equipment type, standard, country... any of them asked for."""
    if not intents:
        return None

    def union(field: str) -> list[str]:
        return list(dict.fromkeys(x for i in intents for x in getattr(i, field)))

    return SearchIntent(
        equipment_categories=union("equipment_categories"),
        service_categories=union("service_categories"),
        industries=union("industries"),
        certifications=union("certifications"),
        standards=union("standards"),
        countries=union("countries"),
        keywords=" · ".join(dict.fromkeys(i.keywords.strip() for i in intents if i.keywords.strip()))[:300],
    )


INDUSTRY_LABELS = {"fpso": "FPSO", "offshore": "offshore", "lng": "LNG", "marine": "marine"}


def _shortlist_row(
    ref: str,
    v: VendorDetail,
    hit: SearchHit | None,
    req: SearchIntent | None,
    history: tuple[int, int, int] | None = None,
    has_history: bool = False,
    fit: Fit | None = None,
) -> ShortlistRow:
    s = hit.scores if hit else None
    fit = fit or Fit(s.equipment if s else None, s.standards_certifications if s else None, [])
    relevance = [x for x in (s.semantic, s.text) if x is not None] if s else []
    references = len(v.projects)
    fpso = sum(1 for p in v.projects if p.facility_type and "fpso" in p.facility_type.lower())
    avl = v.tenant.avl_status.value if v.tenant else None
    data_quality = s.data_quality if s else float(v.data_quality_score or 0)

    flags: list[str] = []
    if avl == "blacklisted":
        flags.append("Blacklisted by your organization")
    elif avl == "not_approved":
        flags.append("Not approved on your vendor list")
    flags += [f"{m} not on record" for m in fit.missing]
    # Industry experience asked for ("…for FPSO", "offshore …"): a soft flag, not a requirement, since few records
    # list industries; FPSO project references count as FPSO experience.
    have_industries = {i.code for i in v.industries}
    for code in req.industries if req else []:
        if code not in have_industries and not (code == "fpso" and fpso):
            flags.append(f"No {INDUSTRY_LABELS.get(code, code.replace('_', ' '))} experience on record")
    if not references:
        flags.append("No project references on record")
    if not v.certifications:
        flags.append("No certifications on record")
    elif any(c.valid_to and c.valid_to < date.today() for c in v.certifications):
        flags.append("A certificate has expired")
    if not (v.website or v.domains):
        flags.append("No website on record")
    if data_quality < 0.4:
        flags.append("Sparse record")

    def clamp(x: float | None) -> float | None:
        return None if x is None else round(max(0.0, min(1.0, x)), 3)

    return ShortlistRow(
        vendor_id=v.id,
        ref=ref,
        name=v.display_name,
        country=v.hq_country,
        city=v.hq_city,
        website=v.website,
        avl_status=avl,
        scores=DimensionScores(
            relevance=clamp(max(relevance)) if relevance else None,
            equipment=clamp(fit.equipment),
            standards=clamp(fit.standards),
            industry=clamp(s.industries) if s else None,
            track_record=round(min(1.0, (references + fpso) / REFERENCES_FOR_FULL_SCORE), 3),
            data_quality=clamp(data_quality) or 0.0,
            approved_vendor=AVL_SCORE.get(avl or "unassessed", 0.3),
            our_experience=round(min(1.0, (history or (0, 0, 0))[0] / OUR_PROJECTS_FOR_FULL_SCORE), 3)
            if has_history
            else None,
        ),
        matched=[r.label[:160] for r in (hit.reasons if hit else [])][:4],
        products=len(v.equipment),
        references=references,
        fpso_references=fpso,
        certifications=len(v.certifications),
        our_projects=(history or (0, 0, 0))[0],
        our_equipment=(history or (0, 0, 0))[1],
        our_po_lines=(history or (0, 0, 0))[2],
        flags=flags,
        meets_requirements=not fit.missing,
        missing=fit.missing,
    )


def _history_record(ref: str, e: ProjectEquipmentRead) -> dict[str, Any]:
    """One of the organization's own equipment lines, as the answer model sees it (only when sharing is allowed)."""
    return {
        "ref": ref,
        "equipment": e.name,
        "tag": e.tag or None,
        "category": e.category_name,
        "vendor": e.vendor_name or None,
        "model": e.model or None,
        "project": f"{e.project.name} ({e.project.year})" if e.project.year else e.project.name,
        "attributes": e.attributes,
        "verification": e.verification,
    }


def _document_record(ref: str, d: DocumentHit) -> dict[str, Any]:
    """One of the organization's documents as the answer model sees it: the matching passage, not the file."""
    return {
        "ref": ref,
        "project": d.project_name,
        "type": d.doc_type,
        "number": d.doc_number,
        "title": d.title,
        "date": d.doc_date.isoformat() if d.doc_date else None,
        "equipment": d.equipment_label or None,
        "vendor": d.vendor_name or None,
        "passage": d.snippet.replace("[[", "").replace("]]", "") or None,
    }


class AssistantService:
    def __init__(
        self,
        session: AsyncSession,
        principal: Principal,
        ai: AiService,
        sessionmaker: async_sessionmaker[AsyncSession] | None = None,
        on_behalf_of: str | None = None,
    ) -> None:
        self.s = session
        self.principal = principal
        # An API-key caller's own user (X-On-Behalf-Of): their chats are saved and listed for them alone.
        who = (on_behalf_of or "").strip().lower()[:200]
        self.external_user = who if principal.kind == "api_key" and who else None
        self.ai = ai
        self.sm = sessionmaker  # lets look-ups run side by side; without it they run one by one

    async def _each[X, R](self, items: Sequence[X], fn: Callable[[AsyncSession, X], Awaitable[R]]) -> list[R]:
        """fn(session, item) for every item, results in order. Up to PARALLEL run at once, each on its own session
        bound to the caller's tenant: every look-up is several database round trips, so one-by-one adds up."""
        if self.sm is None or len(items) < 2:
            return [await fn(self.s, x) for x in items]
        sm, gate = self.sm, asyncio.Semaphore(PARALLEL)
        await self._release()  # the request's own connection would sit idle meanwhile

        async def one(x: X) -> R:
            for attempt in (1, 2):
                try:
                    async with (
                        gate,
                        open_session(sm, self.principal.tenant_context(), self.principal.user_id) as s,
                    ):
                        return await fn(s, x)
                except DBAPIError as exc:  # a dropped connection: once more on a fresh one
                    if attempt == 2 or not exc.connection_invalidated:
                        raise
            raise AssertionError("unreachable")

        return list(await asyncio.gather(*(one(x) for x in items)))

    async def _release(self) -> None:
        """Ends the request session's read-only transaction, handing its connection back to the pool, before a long
        wait (side-by-side look-ups, the AI answer). A connection left idle mid-transaction for minutes can be cut by
        the network between the API and the database; the next query takes a fresh, checked one."""
        if not (self.s.new or self.s.dirty or self.s.deleted):
            await self.s.commit()

    @property
    def _call(self) -> CallContext:
        return CallContext(self.principal.tenant_id, self.principal.user_id)

    async def _vendor_family(self, names: list[str]) -> list[uuid.UUID]:
        """Every active vendor record carrying a named vendor's name ("Sulzer" -> Sulzer, Sulzer Pump, Sulzer
        Pumps India...), the best match first; falls back to the closest single match."""
        ids: list[uuid.UUID] = []
        for name in names[:MAX_NAMED]:
            name = name.strip()
            if len(name) < 3:
                continue
            ids += [
                v
                for v in await self.s.scalars(
                    select(Vendor.id)
                    .where(
                        Vendor.status == VendorStatus.ACTIVE,
                        func.lower(Vendor.display_name).contains(name.lower()),
                    )
                    .order_by(func.length(Vendor.display_name))
                    .limit(MAX_FAMILY)
                )
                if v not in ids
            ]
        return ids or await self._vendors_named(names)

    async def _purchases(
        self, question: str, vendor_names: list[str]
    ) -> tuple[list[tuple[ProcurementRecord, str]], int, int, list[tuple[str, int, int]]]:
        """The organization's PO lines the question asks about: by PO number, vendor (its group's records too),
        project and item words, newest first -> (first lines with their project's name, all lines, distinct POs).
        Also who supplied them: [(vendor, POs, lines)], most POs first. Nothing when the question names none of these."""
        if self.principal.tenant_id is None:
            return [], 0, 0, []
        text = question.lower()
        conds: list[Any] = [ProcurementRecord.verification != "archived"]
        numbers = PO_NUMBER.findall(question)
        if numbers:
            conds.append(ProcurementRecord.po_number.in_(numbers))
        names = [n.strip() for n in vendor_names if n.strip()]
        skip = {w for n in names for w in re.findall(r"[a-z0-9&]+", n.lower())}
        vendor_ids = await self._vendor_family(names) if names else []
        if names:
            conds.append(
                or_(
                    ProcurementRecord.vendor_id.in_(vendor_ids),
                    *(ProcurementRecord.vendor_name.ilike(f"%{n[:40]}%") for n in names),
                )
            )
        wanted_projects = []
        for pid, name in (await self.s.execute(select(Project.id, Project.name))).all():
            first = name.split()[0].lower() if name.split() else ""
            named = name.lower() in text or (
                bool(first)
                and (any(ch.isdigit() for ch in first) or len(first) >= 4)
                and re.search(rf"(?<![\w/]){re.escape(first)}(?![\w/])", text) is not None
            )
            if named:
                wanted_projects.append(pid)
                skip |= set(re.findall(r"[a-z0-9&/]+", name.lower()))
        if wanted_projects:
            conds.append(ProcurementRecord.project_id.in_(wanted_projects))
        words: list[str] = []
        for raw in re.findall(r"[a-z0-9][a-z0-9&/.\-]*", text):
            w = raw.strip(".-")
            if len(w) < 3 or w in PO_STOPWORDS or w in skip or PO_NUMBER.fullmatch(w):
                continue
            w = w[:-1] if len(w) > 4 and w.endswith("s") and not w.endswith("ss") else w
            if w not in words:
                words.append(w)

        # Item words are matched on the line itself (its first line of notes) in the spellings SAP uses too
        # ("control valve" -> "CTRL VLV"); if no line says them, on the PO's long text ("crude transfer pump" is only
        # written there).
        def matching(text_col: Any) -> list[Any]:
            return [or_(*(text_col.ilike(f"%{x}%") for x in (w, *SYNONYMS.get(w, ())))) for w in words[:6]]

        if not (numbers or names or wanted_projects or words):
            return [], 0, 0, []

        async def count(where: list[Any]) -> tuple[int, int]:
            n, distinct = (
                await self.s.execute(
                    select(func.count(), func.count(func.distinct(ProcurementRecord.po_number))).where(*where)
                )
            ).one()
            return int(n), int(distinct)

        lines = pos = 0
        for item_conds in (
            (matching(func.split_part(ProcurementRecord.notes, "\n", 1)), matching(ProcurementRecord.notes))
            if words
            else ([],)
        ):
            lines, pos = await count([*conds, *item_conds])
            if lines:
                conds += item_conds
                break
        if not lines:  # nothing matches: list nothing rather than everything else the question named
            return [], 0, 0, []
        rows = await self.s.execute(
            select(ProcurementRecord, Project.name)
            .join(Project, Project.id == ProcurementRecord.project_id)
            .where(*conds)
            .order_by(ProcurementRecord.po_date.desc().nulls_last(), ProcurementRecord.po_number.desc())
            .limit(PO_LINES)
        )
        found = [(r, name) for r, name in rows.all()]
        by_vendor = (
            await self.s.execute(
                select(
                    func.max(ProcurementRecord.vendor_name),
                    func.count(func.distinct(ProcurementRecord.po_number)),
                    func.count(),
                )
                .where(*conds)
                .group_by(
                    func.upper(ProcurementRecord.vendor_name)
                )  # "EMERSON ..." and "Emerson ..." are one
                .order_by(func.count(func.distinct(ProcurementRecord.po_number)).desc(), func.count().desc())
                .limit(8)
            )
        ).all()
        return found, lines, pos, [(v, int(n), int(m)) for v, n, m in by_vendor]

    async def _bought_from(
        self, typed: list[tuple[MaterialCode, str | None, str | None]], approved_only: bool
    ) -> dict[uuid.UUID, str]:
        """Vendors the organization's purchase orders show supplying a typed code, else another code of the same SAP
        group (the same item in another size or rating): vendor -> "Supplied … on PO …, project"."""
        if self.principal.tenant_id is None or not self.principal.has(P.EQUIPMENT_READ):
            return {}
        out: dict[uuid.UUID, str] = {}
        for m, _, _ in typed:
            for pattern, what in (
                (f"%SAP material {m.code} %", f"this code ({m.code})"),
                (
                    f"% group {m.material_group} %",
                    f"{_code_item(m) or m.material_group} (SAP group {m.material_group})",
                ),
            ):
                if not m.material_group and "group" in pattern:
                    continue
                stmt = (
                    select(ProcurementRecord.vendor_id, ProcurementRecord.po_number, Project.name)
                    .join(Project, Project.id == ProcurementRecord.project_id)
                    .where(
                        ProcurementRecord.vendor_id.is_not(None),
                        ProcurementRecord.verification != "archived",
                        ProcurementRecord.notes.ilike(pattern),
                    )
                    .order_by(ProcurementRecord.po_date.desc().nulls_last())
                    .limit(200)
                )
                if approved_only:
                    stmt = stmt.join(
                        TenantVendorLink,
                        and_(
                            TenantVendorLink.vendor_id == ProcurementRecord.vendor_id,
                            TenantVendorLink.tenant_id == self.principal.tenant_id,
                        ),
                    ).where(TenantVendorLink.avl_status == AvlStatus.APPROVED)
                pos: dict[uuid.UUID, dict[str, str]] = defaultdict(dict)
                for vid, po, project in (await self.s.execute(stmt)).all():
                    if vid is not None:
                        pos[vid][po] = project
                for vid, by_po in pos.items():
                    if vid not in out:
                        listed = ", ".join(f"{po} ({proj})" for po, proj in list(by_po.items())[:3])
                        out[vid] = f"Supplied {what} on your PO {listed}"
                if pos:
                    break  # the exact code found: don't widen to the group
        return out

    async def _typed_codes(self, question: str) -> list[tuple[MaterialCode, str | None, str | None]]:
        """The organization's codes typed in the question, with their equipment category's code and name."""
        codes = parse_question(question).codes
        if self.principal.tenant_id is None or not codes:
            return []
        rows = await self.s.execute(
            select(MaterialCode, EquipmentCategory.code, EquipmentCategory.name)
            .outerjoin(EquipmentCategory, EquipmentCategory.id == MaterialCode.category_id)
            .where(MaterialCode.tenant_id == self.principal.tenant_id, MaterialCode.code.in_(codes[:5]))
        )
        return [(m, code, name) for m, code, name in rows.all()]

    async def _vendors_named(self, names: list[str]) -> list[uuid.UUID]:
        ids: list[uuid.UUID] = []
        for name in names[:MAX_NAMED]:
            name = name.strip()
            if len(name) < 2:
                continue
            vid = await self.s.scalar(
                select(Vendor.id)
                .where(
                    Vendor.status == VendorStatus.ACTIVE,
                    func.lower(Vendor.display_name).contains(name.lower()),
                )
                .order_by(func.length(Vendor.display_name))
                .limit(1)
            ) or await self.s.scalar(
                select(Vendor.id)
                .where(Vendor.status == VendorStatus.ACTIVE, func.similarity(Vendor.display_name, name) > 0.4)
                .order_by(func.similarity(Vendor.display_name, name).desc())
                .limit(1)
            )
            if vid and vid not in ids:
                ids.append(vid)
        return ids

    async def chat(self, req: ChatRequest) -> ChatResponse:
        if not self.ai.configured:
            raise AINotAvailable("AI is not configured on this server (set OPENAI_API_KEY)")
        # Checked before any AI call, so a stale or foreign chat id costs nothing.
        saved = await self._owned(req.conversation_id) if req.conversation_id else None
        history = req.messages[-HISTORY_MESSAGES:]
        # Earlier answers are shortened: they're context, and repeating them in full invites repetitive replies.
        conversation = [
            {
                "role": m.role,
                "content": m.content if m.role == "user" or m is history[-1] else m.content[:600],
            }
            for m in history
        ]
        vendors_q = VendorQueryService(self.s, self.principal)
        started_at = datetime.now(UTC)
        steps: list[AgentStep] = []
        clock = time.perf_counter()

        def step(key: str, label: str, detail: str) -> None:
            nonlocal clock
            now = time.perf_counter()
            steps.append(AgentStep(key=key, label=label, detail=detail, ms=round((now - clock) * 1000)))
            clock = now

        # A question only about the organization's SAP codes ("SAP code for a 12 inch ultrasonic flow meter", "What is
        # INEBSW213161A?") is answered straight from its material master: exact, instant and free. No vendor search,
        # no web, no AI. A question that also asks for vendors goes the whole way below.
        if direct := await self._code_answer(req.messages[-1].content, step):
            reply = ChatResponse(answer=direct[0], vendors=[], follow_ups=[], searched=[], steps=steps,
                                 started_at=started_at, material_codes=direct[1])  # fmt: skip
            return await self._save(saved, req.messages[-1].content, reply)

        previous: list[VendorDetail] = []
        for vid in req.context_vendor_ids:
            try:
                previous.append(await vendors_q.detail(vid))
            except NotFound:
                continue

        plan = (
            await self.ai.run(
                PLAN,
                AssistantPlan,
                self._call,
                conversation=conversation,
                previous=[v.display_name for v in previous],
            )
        ).output
        step("understand", "Understand the request", _plan_summary(plan, previous))

        ordered: list[uuid.UUID] = [v.id for v in previous]
        ordered += [v for v in await self._vendors_named(plan.vendor_names) if v not in ordered]
        hits: dict[uuid.UUID, SearchHit] = {}
        intents: list[SearchIntent] = []
        # What the question itself asks for, read locally so it holds even when the planned searches leave it out
        # ("ball valves approved vendors in Singapore" -> searches for "ball valves"): its countries, and whether it
        # asks for the organization's approved vendors only.
        question = req.messages[-1].content
        asked = (await SearchService(self.s, self.principal, self.ai).parse(question, "local")).intent
        countries = list(dict.fromkeys(asked.countries))
        approved_only = self.principal.tenant_id is not None and bool(APPROVED.search(question))
        own_only = self.principal.tenant_id is not None and (plan.my_vendors_only or approved_only)
        filters = SearchFilters(
            my_vendors_only=own_only,
            avl_status=[AvlStatus.APPROVED] if approved_only else [],
            countries=countries,
            countries_with_sites=True,  # makers based elsewhere with a site there are shown apart, below
        )
        searched = [q.strip() for q in plan.search_queries if q.strip()][:MAX_SEARCHES]
        # Vendors for one of the organization's codes ("approved vendor for material code INEBSW213161A"): no vendor
        # record carries SPE's codes, so search for what the code is (its equipment category and SAP group) instead.
        typed = await self._typed_codes(question) if VENDOR_WORDS.search(question) else []
        bought: dict[uuid.UUID, str] = {}  # vendor -> what the organization's POs show it supplied
        if typed:
            cats = list(dict.fromkeys(c for _, c, _ in typed if c))
            asked = asked.model_copy(
                update={
                    "equipment_categories": list(dict.fromkeys([*asked.equipment_categories, *cats])),
                    "keywords": ", ".join(dict.fromkeys(_code_item(m) or m.short_text for m, _, _ in typed)),
                }
            )
            names = list(dict.fromkeys(n for m, _, cat_name in typed for n in (cat_name, _code_item(m)) if n))
            searched = [*names, *(q for q in searched if not CODE_TOKEN.search(q))][:MAX_SEARCHES]
            step(
                "codes",
                "Look up the material code",
                "; ".join(
                    f"{m.code} is {_code_item(m) or m.short_text}" + (f" ({n})" if n else "")
                    for m, _, n in typed
                ),
            )
            bought = await self._bought_from(typed, approved_only)
            if bought:
                ordered = [*bought, *(v for v in ordered if v not in bought)]
            step(
                "history",
                "Search your purchase orders",
                f"{len(bought)} supplier{'s' if len(bought) != 1 else ''} of this item on your POs"
                if bought
                else "No purchase order for this item or its SAP group",
            )
        # A question about a vendor itself ("Sulzer certifications", "Does KSB hold API 610?"): the answer is about
        # that vendor and its own records (the group's other companies too), not a shortlist from searching the
        # rest of the words. A question that also names equipment, services or places still searches.
        about_vendor = bool(plan.vendor_names) and (
            plan.intent in ("vendor_details", "compare")
            or not (asked.equipment_categories or asked.service_categories or asked.industries or countries)
        )
        if about_vendor and (family := await self._vendor_family(plan.vendor_names)):
            ordered = list(dict.fromkeys([v.id for v in previous if v.id in family] + family))
            searched = []
            step("search_kb", "Look up the vendor", f"{len(family)} record{'s' if len(family) != 1 else ''} "
                 f"for {', '.join(plan.vendor_names[:MAX_NAMED])}; no shortlist search")  # fmt: skip
        if not searched and plan.intent != "out_of_scope" and not plan.vendor_names and not previous:
            searched = [question.strip()[:200]]  # the plan ran no search: look up the question as asked

        async def run_search(s: AsyncSession, query: str) -> SearchResponse:
            return await SearchService(s, self.principal, self.ai).search(
                SearchRequest(query=query, parser="local", filters=filters, limit=HITS_PER_SEARCH)
            )

        equipment_fit: dict[uuid.UUID, float | None] = {}
        for result in await self._each(searched, run_search):
            intents.append(result.intent)
            for h in result.results:
                fit = h.scores.equipment
                was = equipment_fit.get(h.vendor.id)
                equipment_fit[h.vendor.id] = fit if was is None else max(was, fit if fit is not None else was)
                if h.vendor.id not in hits or h.confidence > hits[h.vendor.id].confidence:
                    hits[h.vendor.id] = h
            ordered += [h.vendor.id for h in result.results if h.vendor.id not in ordered]
        if searched:
            step(
                "search_kb",
                "Search the knowledge base",
                f"{len(searched)} search{'es' if len(searched) > 1 else ''}, {len(hits)} vendor"
                f"{'s' if len(hits) != 1 else ''} matched",
            )

        async def load(s: AsyncSession, vid: uuid.UUID) -> VendorDetail | None:
            try:
                return await VendorQueryService(s, self.principal).detail(vid)
            except NotFound:
                return None

        details = [d for d in await self._each(ordered[:MAX_RECORDS], load) if d is not None]
        present: dict[uuid.UUID, str] = {}  # vendors based elsewhere -> their site in the country asked for
        if countries:
            # A country asked for: vendors headquartered there first ("ball valve vendors in Singapore" leads with
            # Singapore companies). Makers based elsewhere with a factory, office or service centre there follow,
            # apart, as global makers present in the country (Emerson for "control valves in India"). A site counts
            # as "based there" only when the headquarters country isn't on record. Named vendors are kept.
            keep = set(countries)
            named = {v.id for v in previous} | set(await self._vendors_named(plan.vendor_names))
            based: list[VendorDetail] = []
            elsewhere: list[VendorDetail] = []
            for d in details:
                sites = [loc for loc in d.locations if loc.country in keep]
                if d.id in named or d.hq_country in keep or (not d.hq_country and sites):
                    based.append(d)
                elif sites:
                    elsewhere.append(d)
                    present[d.id] = _presence(sites)
            details = based + elsewhere
        named_ids = {v.id for v in previous} | set(await self._vendors_named(plan.vendor_names))
        equipment_words = await self._equipment_words(intents, asked)
        off_topic = [
            d
            for d in details
            if d.id not in named_ids and equipment_fit.get(d.id) == 0 and not _mentions(d, equipment_words)
        ]
        if off_topic and len(off_topic) < len(details):
            details = [d for d in details if d not in off_topic]
        else:
            off_topic = []  # nothing would be left: keep them rather than answer with no vendors
        # The requirement is what the question asked: equipment (else what the searches found), and only the
        # standards, certifications and keywords the user wrote. Each vendor is checked against it; those that meet
        # all of it come first (and lead the answer), the others follow as partial matches with what's missing.
        requirement = _merge_intents(intents) or (asked if _asks(asked) else None)
        if requirement is not None:
            requirement = requirement.model_copy(
                update={
                    "equipment_categories": list(dict.fromkeys(asked.equipment_categories))
                    or requirement.equipment_categories,
                    "standards": list(dict.fromkeys(asked.standards)),
                    "certifications": list(dict.fromkeys(asked.certifications)),
                    "countries": list(dict.fromkeys(countries)),
                    "keywords": asked.keywords,
                }
            )
        labels = await self._labels(requirement)
        fits = {d.id: _fit(d, requirement, labels) for d in details}
        if bought and requirement is not None:
            without_equipment = requirement.model_copy(update={"equipment_categories": []})
            for vid in bought:
                if vid in fits:
                    rest = _fit(next(d for d in details if d.id == vid), without_equipment, labels)
                    fits[vid] = Fit(1.0, rest.standards, rest.missing)
        # Stable: search order kept within each group; based in the country first, then full matches first.
        details.sort(key=lambda d: (d.id in present, bool(fits[d.id].missing)))
        refs = {f"V{i}": v for i, v in enumerate(details, start=1)}
        scope = [f"in {', '.join(countries)}"] if countries else []
        if present:
            scope.append(
                f"{len(present)} global maker{'s' if len(present) != 1 else ''} based elsewhere with a site there, "
                "listed after those based there"
            )
        if off_topic:
            scope.append(f"{len(off_topic)} without a matching product left out")
        scope += (
            ["your approved vendors only"] if approved_only else ["your vendors only"] if own_only else []
        )
        step(
            "load_records",
            "Load vendor records",
            f"{len(details)} record{'s' if len(details) != 1 else ''} with approved facts and sources"
            + (f" ({'; '.join(scope)})" if scope else ""),
        )

        # The organization's own history is matched here, locally; it reaches the AI only if the organization allows.
        controls = await ai_controls(self.s, self.principal.tenant_id)
        has_history = self.principal.tenant_id is not None and self.principal.has(P.EQUIPMENT_READ)
        our_history = (
            await EquipmentService(self.s, self.principal).history_counts([v.id for v in details])
            if has_history
            else {}
        )
        # SOW 10: internal knowledge first. Equipment lines from the organization's own projects that match the request,
        # found locally; shown beside the answer, and sent to the AI only when the organization allows it.
        lines = await self._history_lines(requirement, details, our_history) if has_history else []
        hist_refs = {f"H{i}": e for i, e in enumerate(lines, start=1)}
        if has_history:
            step(
                "history",
                "Search your project history",
                f"{len(lines)} matching equipment line{'s' if len(lines) != 1 else ''} in your projects"
                + ("" if controls.share_private_data or not lines else " (kept on the server)"),
            )
        # SOW 25.4: the organization's documents (reports, letters, datasheets) whose words match, searched locally.
        found_docs: list[DocumentHit] = []
        if has_history:
            words = " ".join(searched) or req.messages[-1].content
            found_docs, _ = await find_documents(self.s, words[:400], any_word=True, limit=DOCUMENTS)
            step(
                "documents",
                "Search your project documents",
                f"{len(found_docs)} matching document{'s' if len(found_docs) != 1 else ''}"
                + ("" if controls.share_private_data or not found_docs else " (kept on the server)"),
            )
        doc_refs = {f"D{i}": d for i, d in enumerate(found_docs, start=1)}
        # The organization's own purchase orders, for questions about what it bought ("what did we buy from Hawa",
        # "show PO 8700000113"): found locally, listed above the answer, sent to the AI only when it's allowed.
        po_rows: list[tuple[ProcurementRecord, str]] = []
        po_vendors: list[tuple[str, int, int]] = []
        po_lines = po_count = 0
        if has_history and not bought and PO_QUESTION.search(question):
            po_rows, po_lines, po_count, po_vendors = await self._purchases(question, plan.vendor_names)
            step(
                "history",
                "Search your purchase orders",
                f"{po_lines} matching PO line{'s' if po_lines != 1 else ''} on {po_count} PO"
                f"{'s' if po_count != 1 else ''}"
                + ("" if controls.share_private_data or not po_rows else " (kept on the server)"),
            )
        po_refs = {f"P{i}": r for i, r in enumerate(po_rows, start=1)}
        shared_pos = po_refs if controls.share_private_data else {}
        shared = hist_refs if controls.share_private_data else {}
        shared_docs = doc_refs if controls.share_private_data else {}
        # The organization's SAP codes, when the question asks for one ("SAP code for a 12" ultrasonic flow meter") or
        # names one: found locally, sent to the AI only when the organization allows its own data in prompts.
        code_question = bool(CODE_QUESTION.search(question) or CODE_TOKEN.search(question))
        found_codes = (
            await find_codes(self.s, self.principal.tenant_id, question)
            if code_question and self.principal.tenant_id is not None
            else []
        )
        code_refs = {f"M{i}": m for i, m in enumerate(found_codes, start=1)}
        shared_codes = code_refs if controls.share_private_data else {}
        if code_question:
            step(
                "codes",
                "Search your SAP codes",
                f"{len(found_codes)} matching code{'s' if len(found_codes) != 1 else ''}"
                + ("" if controls.share_private_data or not found_codes else " (kept on the server)"),
            )
        # The web can't know the organization's own vendor list or its SAP codes: questions about them are answered
        # from the organization's records only.
        web = (
            plan.intent != "out_of_scope"
            and not own_only
            and not (code_question and not VENDOR_WORDS.search(question))
            and not po_rows  # a question about the organization's own purchases: the web can't know them
        )
        asked_for = [f"countries: {', '.join(countries)}"] if countries else []
        if own_only:
            asked_for.append(f"the organization's {'approved' if approved_only else 'own'} vendors only")
        if code_question:
            asked_for.append(
                "the user asks for SAP material / service codes: answer from our SAP codes"
                if shared_codes
                else f"the user also asks for SAP codes: {len(found_codes)} matching codes were found in our material "
                "master and the app lists them under your answer (they are not given to you): don't say there are none"
            )
        if po_rows:
            asked_for.append(
                f"the user asks about the organization's own purchase orders: {po_lines} matching PO lines on "
                f"{po_count} POs; the app lists them above your answer"
                + ("" if shared_pos else " (they are not given to you): don't say there are none")
            )
        asked_for.append(f"web search: {'on' if web else 'off'}")
        await self._release()
        records = [
            _record(ref, v, controls.share_private_data, our_history.get(v.id), fits[v.id])
            | ({"based_elsewhere_with_site_here": present[v.id]} if v.id in present else {})
            for ref, v in list(refs.items())[:AI_RECORDS]
        ]

        async def write(with_web: bool, scope: str) -> LLMResult[AssistantAnswer]:
            return await self.ai.run(
                ANSWER,
                AssistantAnswer,
                self._call,
                web_search=with_web,
                max_searches=WEB_SEARCHES,
                search_depth=WEB_DEPTH,
                attempts=1 if with_web else 2,
                allowed_domains=controls.allowed_domains(),
                conversation=conversation,
                scope=scope,
                records=records,
                history=[_history_record(ref, e) for ref, e in shared.items()],
                documents=[_document_record(ref, d) for ref, d in shared_docs.items()],
                codes=[_code_record(ref, m) for ref, m in shared_codes.items()],
                purchase_orders=[_po_record(ref, r, name) for ref, (r, name) in shared_pos.items()],
            )

        async def supplier_search(angle: str) -> LLMResult[WebSupplierSearch] | None:
            try:
                return await asyncio.wait_for(
                    self.ai.run(
                        WEB_SUPPLIERS,
                        WebSupplierSearch,
                        self._call,
                        web_search=True,
                        max_searches=SUPPLIER_SEARCHES,
                        search_depth=WEB_DEPTH,
                        attempts=1,
                        allowed_domains=controls.allowed_domains(),
                        question=question[:1000],
                        countries=", ".join(countries) or "none (search globally)",
                        angle=angle,
                    ),
                    ANSWER_SECONDS,
                )
            except (TimeoutError, AIError) as exc:
                log.warning("assistant.supplier_search_failed", angle=angle, error=str(exc)[:200])
                return None

        # Looking for vendors: supplier searches from several angles run beside the answer, so the web supplier list
        # covers more than the answer's own few searches.
        searching = (
            [asyncio.create_task(supplier_search(a)) for a in _supplier_angles(countries)]
            if web and plan.intent == "find_vendors"
            else []
        )
        try:
            try:
                answered = await asyncio.wait_for(
                    write(web, "; ".join(asked_for)), ANSWER_SECONDS if web else None
                )
            except (TimeoutError, AIError) as exc:
                if not web:
                    raise
                # The web search ran long or failed: answer from the records now rather than keep the user waiting.
                log.warning("assistant.web_answer_failed", error=str(exc)[:200])
                web = False
                asked_for[-1] = "web search: off"
                answered = await write(False, "; ".join(asked_for))
            more = [r for r in await asyncio.gather(*searching) if r is not None]
        except BaseException:
            for t in searching:
                t.cancel()
            raise
        answer = answered.output
        pages, renamed = self._web_pages(answer.web_sources, answered.citations)
        answer = _repair(answer, renamed)
        batches: list[tuple[list[WebVendorFound], dict[str, WebSource], list[Citation]]] = []
        if web and plan.intent in ("find_vendors", "compare", "knowledge_question"):
            batches.append((answer.web_vendors, pages, answered.citations))
        for found in more:
            # Their pages aren't cited in the answer: no W ref, so they never clash with the answer's own refs.
            found_pages, _ = self._web_pages(found.output.web_sources, found.citations)
            found_pages = {k: p.model_copy(update={"ref": ""}) for k, p in found_pages.items()}
            batches.append((found.output.suppliers, found_pages, found.citations))
        web_vendors, findings = await self._web_vendors(batches, refs, countries)
        text, removed = self._ground(
            _strip_links(answer.answer), refs, pages, {**shared, **shared_docs, **shared_codes, **shared_pos}
        )
        if bought:
            text = _with_purchases(text, bought, refs)
        if po_refs:
            text = _with_po_lines(text, po_refs, po_lines, po_count, po_vendors)
        if code_question:
            text = _with_codes(text, code_refs, shared=bool(shared_codes))
        else:
            text = _with_best_matches(text, refs, fits)
        cited = [r for r in dict.fromkeys(REF.findall(text)) if r in refs]
        web_cited = [pages[r] for r in dict.fromkeys(WEB_REF.findall(text)) if r in pages]
        step(
            "answer",
            "Search the web and write the answer" if web else "Write the answer",
            (f"{len(web_cited)} web page{'s' if len(web_cited) != 1 else ''} cited, " if web else "")
            + (
                f"{len(web_vendors)} more supplier{'s' if len(web_vendors) != 1 else ''} found on the web"
                + (f" ({len(more) + 1} searches from different angles), " if more else ", ")
                if web_vendors
                else ""
            )
            + f"{len(cited)} vendor record{'s' if len(cited) != 1 else ''} cited",
        )
        step(
            "check",
            "Check citations",
            f"Removed {removed} unsupported citation{'s' if removed != 1 else ''}"
            if removed
            else "Every citation points at a record or a page the search returned",
        )
        shortlist = _relative_relevance(
            [
                _shortlist_row(
                    ref, v, hits.get(v.id), requirement, our_history.get(v.id), has_history, fits[v.id]
                )
                for ref, v in refs.items()
            ]
        )
        for row in shortlist:
            row.present_in = present.get(row.vendor_id)
            row.web_findings = findings.get(row.vendor_id, [])
            if row.vendor_id in bought:
                row.matched = [bought[row.vendor_id], *row.matched][:4]
        if shortlist:
            full = sum(1 for r in shortlist if r.meets_requirements)
            step(
                "rank",
                "Rank the shortlist",
                f"{len(shortlist)} vendors scored: {full} meet every requirement on record"
                + (f", {len(shortlist) - full} partial matches" if full < len(shortlist) else ""),
            )
        reply = ChatResponse(
            answer=text,
            web_sources=web_cited
            + list(
                {
                    w.source.url: w.source
                    for w in web_vendors
                    if w.source.url not in {p.url for p in web_cited}
                }.values()
            ),
            web_vendors=web_vendors,
            vendors=[
                self._cited(r, refs[r]).model_copy(update={"present_in": present.get(refs[r].id)})
                for r in cited
            ],
            follow_ups=[
                f.strip()[:200] for f in answer.follow_ups if f.strip() and not OFFER.match(f.strip())
            ][:3],
            actions=self._actions(answer.actions, refs),
            searched=searched,
            removed_refs=removed,
            requirement=requirement,
            shortlist=shortlist,
            steps=steps,
            started_at=started_at,
            private_data_shared=controls.share_private_data,
            web_limited_to=controls.allowed_domains() or [],
            history_matches=[
                HistoryMatch(
                    ref=ref,
                    equipment_id=e.id,
                    tag=e.tag,
                    name=e.name,
                    category_name=e.category_name,
                    project_name=e.project.name,
                    project_year=e.project.year,
                    vendor_id=e.vendor_id,
                    vendor_name=e.vendor_name,
                    verification=e.verification,
                )
                for ref, e in hist_refs.items()
            ],
            document_matches=[
                DocumentMatch(
                    ref=ref,
                    document_id=d.id,
                    project_id=d.project_id,
                    project_name=d.project_name,
                    doc_type=d.doc_type,
                    doc_number=d.doc_number,
                    title=d.title,
                    snippet=d.snippet,
                )
                for ref, d in doc_refs.items()
            ],
            material_codes=await self._code_matches(code_refs),
            purchase_matches=[
                PurchaseMatch(
                    ref=ref,
                    record_id=r.id,
                    project_id=r.project_id,
                    project_name=name,
                    po_number=r.po_number,
                    po_date=r.po_date,
                    vendor_id=r.vendor_id,
                    vendor_name=r.vendor_name,
                    item=_po_item(r.notes),
                    equipment_id=r.equipment_id,
                )
                for ref, (r, name) in po_refs.items()
            ],
            purchase_lines=po_lines,
            purchase_orders=po_count,
        )
        return await self._save(saved, req.messages[-1].content, reply)

    async def _code_answer(
        self, question: str, step: Callable[[str, str, str], None]
    ) -> tuple[str, list[CodeMatch]] | None:
        """The answer to a question only about SAP codes, from the organization's own codes, or None when the
        question is something else (it also asks for vendors, or only looks like it names a code)."""
        asks = bool(CODE_QUESTION.search(question))
        names = bool(CODE_TOKEN.search(question))
        if self.principal.tenant_id is None or not (asks or names) or VENDOR_WORDS.search(question):
            return None
        codes = await find_codes(self.s, self.principal.tenant_id, question)
        if not codes and not asks:
            return None  # a code-like word ("API610X") that isn't one of ours: an ordinary question
        refs = {f"M{i}": m for i, m in enumerate(codes, start=1)}
        step("codes", "Search your SAP codes", f"{len(codes)} matching code{'s' if len(codes) != 1 else ''}")
        text = _code_text(question, refs)
        step(
            "answer",
            "Answer from your SAP codes",
            "Answered from your material master; no AI or web search used",
        )
        return text, await self._code_matches(refs)

    async def _code_matches(self, refs: dict[str, MaterialCode]) -> list[CodeMatch]:
        """The codes as the chat shows them: with their specification, long text and equipment category."""
        ids = {m.category_id for m in refs.values() if m.category_id}
        names = (
            dict(
                (
                    await self.s.execute(
                        select(EquipmentCategory.id, EquipmentCategory.name).where(
                            EquipmentCategory.id.in_(ids)
                        )
                    )
                )
                .tuples()
                .all()
            )
            if ids
            else {}
        )
        return [
            _code_match(ref, m, names.get(m.category_id) if m.category_id else None)
            for ref, m in refs.items()
        ]

    async def _history_lines(
        self,
        requirement: SearchIntent | None,
        details: list[VendorDetail],
        counts: dict[uuid.UUID, tuple[int, int, int]],
    ) -> list[ProjectEquipmentRead]:
        """The organization's equipment lines for the requested categories, else for the shortlisted vendors it used."""
        svc = EquipmentService(self.s, self.principal)
        found: dict[uuid.UUID, ProjectEquipmentRead] = {}
        for code in (requirement.equipment_categories if requirement else [])[:3]:
            for e in (await svc.search(EquipmentSearch(category_code=code, limit=HISTORY_LINES))).items:
                found.setdefault(e.id, e)
        if not found:
            for v in [v for v in details if counts.get(v.id, (0, 0))[0]][:3]:
                for e in (await svc.search(EquipmentSearch(vendor_id=v.id, limit=4))).items:
                    found.setdefault(e.id, e)
        return list(found.values())[:HISTORY_LINES]

    # ------------------------------------------------------------------ saved chats

    def _mine(self) -> Any:
        """Who owns the caller's chats: the signed-in user, or an API key's user (X-On-Behalf-Of); None when
        neither (an API key with no user named keeps no history)."""
        if self.principal.user_id is not None:
            # Also the chats an app saved for them by email before they signed in through it (SPE-Valvesheet).
            email = (self.principal.email or "").lower()
            if email:
                return or_(
                    AssistantConversation.user_id == self.principal.user_id,
                    AssistantConversation.external_user == email,
                )
            return AssistantConversation.user_id == self.principal.user_id
        if self.external_user:
            return and_(
                AssistantConversation.api_key_id == self.principal.id,
                AssistantConversation.external_user == self.external_user,
            )
        return None

    async def _owned(self, conversation_id: uuid.UUID) -> AssistantConversation:
        mine = self._mine()
        row = (
            await self.s.scalar(
                select(AssistantConversation).where(AssistantConversation.id == conversation_id, mine)
            )
            if mine is not None
            else None
        )
        if row is None:
            raise NotFound("Chat not found")
        return row

    async def _save(
        self, saved: AssistantConversation | None, question: str, reply: ChatResponse
    ) -> ChatResponse:
        """Adds the question and its answer to the user's chat (a new one if none was given). API keys have no
        user of their own, so their chats are saved only for the app user they name (X-On-Behalf-Of)."""
        if self._mine() is None:
            return reply
        if saved is None:
            saved = AssistantConversation(
                tenant_id=self.principal.tenant_id,
                user_id=self.principal.user_id,
                api_key_id=self.principal.id if self.external_user else None,
                external_user=self.external_user,
                title=_title(question),
            )
            self.s.add(saved)
            await self.s.flush()
        reply.conversation_id = saved.id
        self.s.add_all([
            AssistantMessage(conversation_id=saved.id, tenant_id=saved.tenant_id, role="user", content=question),
            AssistantMessage(conversation_id=saved.id, tenant_id=saved.tenant_id, role="assistant",
                             content=reply.answer, reply=reply.model_dump(mode="json")),
        ])  # fmt: skip
        saved.updated_at = datetime.now(UTC)  # most recently used chats first
        await self.s.commit()
        return reply

    async def conversations(self, limit: int) -> list[AssistantConversation]:
        mine = self._mine()
        if mine is None:
            return []
        return list(
            await self.s.scalars(
                select(AssistantConversation)
                .where(mine)
                .order_by(AssistantConversation.updated_at.desc())
                .limit(limit)
            )
        )

    async def conversation(self, conversation_id: uuid.UUID) -> ConversationDetail:
        row = await self._owned(conversation_id)
        messages = await self.s.scalars(
            select(AssistantMessage)
            .where(AssistantMessage.conversation_id == row.id)
            .order_by(AssistantMessage.created_at, AssistantMessage.id)
        )
        return ConversationDetail(
            id=row.id,
            title=row.title,
            created_at=row.created_at,
            updated_at=row.updated_at,
            messages=[SavedMessage.model_validate(m) for m in messages],
        )

    async def rename(self, conversation_id: uuid.UUID, title: str) -> AssistantConversation:
        row = await self._owned(conversation_id)
        row.title = " ".join(title.split())[:200] or row.title
        await self.s.commit()
        await self.s.refresh(row)
        return row

    async def delete(self, conversation_id: uuid.UUID) -> None:
        await self.s.delete(await self._owned(conversation_id))
        await self.s.commit()

    @staticmethod
    def _actions(suggested: list[SuggestedAction], refs: dict[str, VendorDetail]) -> list[ChatAction]:
        """Only actions the app can perform, on vendors that were in the records; at most one of each target."""
        out: list[ChatAction] = []
        seen: set[str] = set()
        for a in suggested[:4]:
            if a.kind == "research_vendor" and (v := refs.get(a.ref.strip())) is not None:
                website = normalize_website(a.website) if a.website.strip() else None
                has_site = bool(v.website or v.domains)
                if (not has_site and website is None) or f"r:{v.id}" in seen:
                    continue  # nothing to research
                seen.add(f"r:{v.id}")
                out.append(
                    ChatAction(
                        kind="research_vendor",
                        label=f"Research {v.display_name}'s website",
                        vendor_id=v.id,
                        vendor_name=v.display_name,
                        website=None if has_site else website,
                    )
                )
            elif a.kind == "discover_vendors" and a.brief.strip() and "d" not in seen:
                seen.add("d")
                out.append(
                    ChatAction(
                        kind="discover_vendors",
                        label="Add new suppliers to the knowledge base",
                        brief=a.brief.strip()[:1000],
                    )
                )
        return out

    @staticmethod
    def _cited(ref: str, v: VendorDetail) -> CitedVendor:
        return CitedVendor(
            ref=ref,
            vendor_id=v.id,
            name=v.display_name,
            country=v.hq_country,
            avl_status=v.tenant.avl_status.value if v.tenant else None,
            sources=[s.url for s in v.sources if s.url][:3],
        )

    async def _web_vendors(
        self,
        batches: list[tuple[list[WebVendorFound], dict[str, WebSource], list[Citation]]],
        refs: dict[str, VendorDetail],
        countries: list[str] | None = None,
    ) -> tuple[list[WebVendor], dict[uuid.UUID, list[WebFinding]]]:
        """Suppliers the web searches found beyond the shortlist, from the answer and each supplier search (its
        suppliers, the pages it returned, its citations). Each must point at a page its search returned (or have its own
        site among them); ones in the knowledge base are linked. Ones already on the shortlist aren't listed again:
        what the web shows about them is returned per vendor instead, to show on their shortlist rows."""
        by_name = {normalize_name(v.display_name): v.id for v in refs.values()}
        by_domain = {
            d: v.id for v in refs.values() if v.website and (d := registrable_domain(v.website)) is not None
        }
        shortlisted = {v.id for v in refs.values()}
        out: list[WebVendor] = []
        findings: dict[uuid.UUID, list[WebFinding]] = {}
        seen: set[str] = set()

        def found_for(vid: uuid.UUID, page: WebSource, supplies: str) -> None:
            have = findings.setdefault(vid, [])
            if len(have) < WEB_FINDINGS and page.url not in {f.url for f in have}:
                have.append(WebFinding(title=page.title[:200], url=page.url, supplies=supplies))

        for found, pages, citations in batches:
            searched = {registrable_domain(c.url) for c in citations} - {None}
            for f in found[: WEB_VENDORS * 2]:
                name = _clean_name(f.name)
                key = normalize_name(name)
                if len(key) < 2 or key in seen:
                    continue
                site = normalize_website(f.website.strip()) if f.website.strip() else None
                domain = registrable_domain(site) if site else None
                if domain and domain in GENERIC_WEB_DOMAINS:
                    continue  # a marketplace or directory page, not the supplier's own site
                page = pages.get(f.source_ref.strip().strip("[]"))
                if page is None:
                    if not domain or domain not in searched:
                        continue  # nothing the search returned shows this supplier
                    page = WebSource(ref="", title=name, url=site or f"https://{domain}")
                supplies = " ".join(f.supplies.split())[:200]
                on_list = by_name.get(key) or (by_domain.get(domain) if domain else None)
                if on_list:
                    found_for(on_list, page, supplies)
                    continue
                country = (
                    (normalize_country(f.country) or f.country.strip()[:60]) if f.country.strip() else None
                )
                presence = " ".join(f.presence.split())[:120] or None
                if countries and country and country not in countries and not presence:
                    continue  # based elsewhere than the country asked for, with no site shown there
                if not (countries and country and country not in countries):
                    presence = None  # based there (or no country asked): nothing to set apart
                known = await self._known_vendor(key, domain)
                if known and known[0] in shortlisted:
                    found_for(known[0], page, supplies)
                    continue
                seen.add(key)
                fit = f.fit.strip().lower()
                out.append(
                    WebVendor(
                        name=name,
                        website=site,
                        country=country,
                        vendor_type=VENDOR_TYPES.get(f.vendor_type.strip().lower()),
                        supplies=supplies,
                        fit=fit if fit in ("high", "medium", "low") else "medium",
                        source=page,
                        known_vendor_id=known[0] if known else None,
                        known_vendor_name=known[1] if known else None,
                        present_in=presence,
                    )
                )
                if len(out) >= WEB_VENDORS:
                    break
            if len(out) >= WEB_VENDORS:
                break
        order = {"high": 0, "medium": 1, "low": 2}
        return sorted(out, key=lambda w: (w.present_in is not None, order[w.fit])), findings

    async def _labels(self, req: SearchIntent | None) -> dict[str, str]:
        """Display names for the requirement's codes ("pumps.centrifugal.api610.bb2" -> "BB2"), and for the broader
        categories above them, so gaps read in plain words."""
        if req is None:
            return {}
        tax = await taxonomy(self.s)
        out: dict[str, str] = {}
        for code in req.equipment_categories:
            parts = code.split(".")
            for n in range(1, len(parts) + 1):
                c = ".".join(parts[:n])
                out[c] = tax.names.get(("equipment", c), c)
        for code in req.certifications:
            out[code] = tax.names.get(("certifications", code), code)
        return out

    async def _equipment_words(
        self, intents: list[SearchIntent], asked: SearchIntent
    ) -> re.Pattern[str] | None:
        """The asked equipment as words to look for in a vendor's description ("Ball valves" -> ball, valve), from
        the names of the requested categories and their parents."""
        codes = {c for i in [asked, *intents] for c in i.equipment_categories}
        if not codes:
            return None
        tax = await taxonomy(self.s)
        names: set[str] = set()
        for code in codes:
            parts = code.split(".")
            for n in range(1, len(parts) + 1):
                names.add(tax.names.get(("equipment", ".".join(parts[:n])), ""))
        words = {
            w.lower().removesuffix("es" if w.lower().endswith(("sses", "xes")) else "s")
            for name in names
            for w in re.findall(r"[A-Za-z]{4,}", name)
        } - GENERIC_WORDS
        if not words:
            return None
        return re.compile(r"\b(" + "|".join(sorted(map(re.escape, words))) + r")(e?s)?\b", re.IGNORECASE)

    async def _known_vendor(self, key: str, domain: str | None) -> tuple[uuid.UUID, str] | None:
        """A knowledge-base vendor with this website domain or this (normalized) name or alias."""
        active = Vendor.status == VendorStatus.ACTIVE
        if domain:
            row = (
                await self.s.execute(
                    select(Vendor.id, Vendor.display_name)
                    .join(VendorDomain, VendorDomain.vendor_id == Vendor.id)
                    .where(active, VendorDomain.domain == domain)
                    .limit(1)
                )
            ).first()
            if row:
                return row[0], row[1]
        row = (
            await self.s.execute(
                select(Vendor.id, Vendor.display_name)
                .outerjoin(VendorAlias, VendorAlias.vendor_id == Vendor.id)
                .where(active, or_(Vendor.normalized_name == key, VendorAlias.normalized_alias == key))
                .limit(1)
            )
        ).first()
        return (row[0], row[1]) if row else None

    @staticmethod
    def _web_pages(
        listed: list[WebPage], citations: list[Citation]
    ) -> tuple[dict[str, WebSource], dict[str, str]]:
        """The web pages the answer may cite: only those on a site the search actually returned. Refs not in the
        W1, W2... form (the AI sometimes uses its own ids) are renumbered; the second result maps old ref -> new."""
        searched = {registrable_domain(c.url) for c in citations} - {None}
        pages: dict[str, WebSource] = {}
        renamed: dict[str, str] = {}
        taken = {
            p.ref.strip().strip("[]") for p in listed if WEB_REF.fullmatch(f"[{p.ref.strip().strip('[]')}]")
        }
        n = 0
        for p in listed[:WEB_PAGES]:
            ref, url = p.ref.strip().strip("[]"), p.url.strip()
            if not url.startswith(("http://", "https://")) or registrable_domain(url) not in searched:
                continue
            if not WEB_REF.fullmatch(f"[{ref}]"):
                if not ref:
                    continue
                n += 1
                while f"W{n}" in taken:
                    n += 1
                new = f"W{n}"
                taken.add(new)
                renamed[ref] = new
                ref = new
            if ref in pages:
                continue
            title = p.title.strip() or next((c.title for c in citations if c.url == url), "") or url
            pages[ref] = WebSource(ref=ref, title=title[:200], url=url[:1000])
        return pages, renamed

    @staticmethod
    def _ground(
        text: str,
        refs: dict[str, VendorDetail],
        pages: dict[str, WebSource] | None = None,
        history: dict[str, Any] | None = None,
    ) -> tuple[str, int]:
        """Drops citations to records that weren't provided and to pages the search didn't return (the model must
        not point at anything else)."""
        removed = 0
        known = set(refs) | set(pages or {}) | set(history or {})

        def keep(m: re.Match[str]) -> str:
            nonlocal removed
            if m.group(1) in known:
                return m.group(0)
            removed += 1
            return ""

        text = PO_REF.sub(
            keep,
            CODE_REF.sub(keep, DOC_REF.sub(keep, HIST_REF.sub(keep, WEB_REF.sub(keep, REF.sub(keep, text))))),
        )
        return re.sub(r"[ \t]{2,}", " ", text).strip(), removed
