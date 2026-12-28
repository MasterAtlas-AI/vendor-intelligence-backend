import uuid
from datetime import date, datetime
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from app.modules.search.schemas import SearchIntent

# ---------------------------------------------------------------- API


class ChatMessage(BaseModel):
    model_config = ConfigDict(extra="forbid")
    role: Literal["user", "assistant"]
    content: str = Field(min_length=1, max_length=4000)


class ChatRequest(BaseModel):
    """The conversation so far, newest last (kept by the client; the last message is the user's question)."""

    model_config = ConfigDict(extra="forbid")
    messages: list[ChatMessage] = Field(min_length=1, max_length=20)
    # Vendors the previous answer cited, so follow-ups ("which of them has ISO 9001?") can refer back.
    context_vendor_ids: list[uuid.UUID] = Field(default_factory=list, max_length=10)
    # The saved chat to add this question and its answer to; empty starts a new saved chat.
    conversation_id: uuid.UUID | None = None


class CitedVendor(BaseModel):
    ref: str  # "V1"
    vendor_id: uuid.UUID
    name: str
    country: str | None
    avl_status: str | None  # the organization's own status, if the vendor is on its list
    sources: list[str] = Field(default_factory=list)  # web pages behind the facts used
    # Based elsewhere, with a site in the country asked for ("Factory in Vadodara"): listed apart, after those based there
    present_in: str | None = None


class WebSource(BaseModel):
    """A web page the answer cites as [W1], [W2]: found by the AI's web search, not verified like knowledge-base facts."""

    ref: str  # "W1"
    title: str
    url: str


class WebVendor(BaseModel):
    """A supplier the AI's web search found for the request that isn't on the shortlist: shown beside it, unscored
    (nothing about it is verified yet). `known_vendor_id` is set when it is already in the knowledge base."""

    name: str
    website: str | None = None
    country: str | None = None
    vendor_type: str | None = None  # OEM, Distributor, Stockist... when a page shows it
    supplies: str = ""  # what it makes or offers that fits the request
    fit: Literal["high", "medium", "low"] = "medium"  # the AI's own view of how well it matches; not a score
    source: WebSource  # the page that shows it
    known_vendor_id: uuid.UUID | None = None
    known_vendor_name: str | None = None
    # Based elsewhere, with a site in the country asked for ("Factory in Vadodara"): listed apart, after those based there
    present_in: str | None = None


class ChatAction(BaseModel):
    """Something the app can do next, shown as a button. Nothing runs until the user clicks (and confirms)."""

    kind: Literal["research_vendor", "discover_vendors"]
    label: str
    vendor_id: uuid.UUID | None = None  # research_vendor
    vendor_name: str | None = None
    website: str | None = None  # research_vendor: a website to use when the vendor has none on record
    brief: str | None = None  # discover_vendors: what to look for (prefills the Discover form)


class AgentStep(BaseModel):
    """One step the assistant took for a message, shown as the agent's plan and in the activity log."""

    key: Literal[
        "understand", "search_kb", "load_records", "history", "documents", "codes", "answer", "check", "rank"
    ]
    label: str
    detail: str
    ms: int


class DimensionScores(BaseModel):
    """0-1 per dimension; None when the request didn't ask about it (the app then leaves it out of the ranking)."""

    relevance: float | None  # wording and meaning match (full-text / semantic)
    equipment: float | None  # requested equipment types
    standards: float | None  # requested standards and certifications
    industry: float | None  # requested industries
    track_record: float  # project references on record
    data_quality: float  # how complete and verified the vendor's record is
    approved_vendor: float  # the organization's own AVL status (0.3 when not assessed)
    our_experience: float | None = (
        None  # used on the organization's own projects (None: no access to its history)
    )


class WebFinding(BaseModel):
    """A page the web search returned for a vendor already on the shortlist, with what it shows the vendor offers."""

    title: str
    url: str
    supplies: str = ""


class ShortlistRow(BaseModel):
    vendor_id: uuid.UUID
    ref: str | None  # "V1" when the answer could cite it
    name: str
    country: str | None
    city: str | None
    website: str | None
    avl_status: str | None
    scores: DimensionScores
    matched: list[str]  # why it matched ("API 610 BB2 pump: HX-2")
    products: int
    references: int
    fpso_references: int
    certifications: int
    our_projects: int = (
        0  # the organization's own projects it was used on (matched locally, never sent to the AI)
    )
    our_equipment: int = 0
    our_po_lines: int = 0  # purchase order lines from those projects
    flags: list[str]  # gaps worth checking ("No project references on record")
    # Whether its record shows everything the question asked for (equipment, standards, certifications); if not, what
    # isn't on record. Partial matches are listed apart: the gap may be missing data rather than a real lack.
    meets_requirements: bool = True
    missing: list[str] = Field(default_factory=list)
    web_findings: list[WebFinding] = Field(
        default_factory=list
    )  # what this question's web search found for it
    # Based elsewhere, with a site in the country asked for ("Factory in Vadodara"): listed apart, after those based there
    present_in: str | None = None


class CodeMatch(BaseModel):
    """One of the organization's SAP material / service codes that matches the question, cited as [M1], [M2]..."""

    ref: str
    code: str
    kind: str  # material | service
    short_text: str
    discipline: str
    material_group: str
    material_group_name: str
    uom: str
    description: str = ""  # SAP long text
    specification: str = ""  # material, size, rating, end connection... in a few words
    category_name: str | None = None  # the MasterAtlas equipment category
    attributes: dict[str, str] = Field(default_factory=dict)


class DocumentMatch(BaseModel):
    """One of the organization's project documents (report, letter, datasheet...) whose words match the request
    (SOW 25.4: unstructured information beside the structured records)."""

    ref: str  # "D1": cited in the answer only when the organization shares its data with the AI
    document_id: uuid.UUID
    project_id: uuid.UUID
    project_name: str
    doc_type: str
    doc_number: str
    title: str
    snippet: str  # matched words wrapped in [[ ]]


class PurchaseMatch(BaseModel):
    """One of the organization's own purchase order lines matching the question ("what did we buy from Hawa")."""

    ref: str  # "P1": cited in the answer only when the organization shares its data with the AI
    record_id: uuid.UUID
    project_id: uuid.UUID
    project_name: str
    po_number: str
    po_date: date | None
    vendor_id: uuid.UUID | None
    vendor_name: str
    item: (
        str  # the line's description as SAP has it ("Centrifugal pump 610-H · SAP material ... · qty 1 NOS")
    )
    equipment_id: uuid.UUID | None


class HistoryMatch(BaseModel):
    """One of the organization's own equipment lines matching the request (SOW 10: internal knowledge first)."""

    ref: str  # "H1": cited in the answer only when the organization shares its data with the AI
    equipment_id: uuid.UUID
    tag: str
    name: str
    category_name: str | None
    project_name: str
    project_year: int | None
    vendor_id: uuid.UUID | None
    vendor_name: str
    verification: str


class ChatResponse(BaseModel):
    answer: str  # plain text with "- " lists; vendors cited as [V1], [V2]
    vendors: list[CitedVendor]
    web_sources: list[WebSource] = Field(default_factory=list)  # pages cited as [W1], [W2]
    # Suppliers found on the web for this request, beyond the knowledge-base shortlist (unverified, unscored).
    web_vendors: list[WebVendor] = Field(default_factory=list)
    follow_ups: list[str]
    actions: list[ChatAction] = Field(default_factory=list)
    searched: list[str]  # what the assistant looked up, for transparency
    removed_refs: int = 0  # citations dropped: vendors outside the records, or pages the search didn't return
    conversation_id: uuid.UUID | None = None  # the saved chat it was added to (none for API keys)
    # The workspace beside the chat: what was understood, the vendors considered (with scores per dimension, re-ranked
    # live by the user's weights in the app), and the steps taken.
    requirement: SearchIntent | None = None
    shortlist: list[ShortlistRow] = Field(default_factory=list)
    steps: list[AgentStep] = Field(default_factory=list)
    started_at: datetime | None = None
    # SOW 12, 21: what the answer is and what it was allowed to use.
    notice: str = (
        "AI-generated suggestions from the knowledge base and public sources. They are not approved engineering "
        "decisions; final technical and commercial decisions remain with the responsible engineer."
    )
    private_data_shared: bool = False  # the organization's own data was included in the AI prompt
    web_limited_to: list[str] = Field(default_factory=list)  # web search limited to these approved domains
    history_matches: list[HistoryMatch] = Field(
        default_factory=list
    )  # the organization's own matching equipment
    document_matches: list[DocumentMatch] = Field(default_factory=list)
    purchase_matches: list[PurchaseMatch] = Field(
        default_factory=list
    )  # its matching PO lines (newest first)
    purchase_lines: int = 0  # all matching PO lines (purchase_matches lists the first of them)
    purchase_orders: int = 0  # the distinct POs among them
    material_codes: list[CodeMatch] = Field(
        default_factory=list
    )  # its SAP codes the answer may cite  # and its matching project documents


# ---------------------------------------------------------------- saved chats


class ConversationRead(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    id: uuid.UUID
    title: str
    created_at: datetime
    updated_at: datetime


class SavedMessage(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    id: uuid.UUID
    role: Literal["user", "assistant"]
    content: str
    reply: ChatResponse | None
    created_at: datetime


class ConversationDetail(ConversationRead):
    messages: list[SavedMessage]


class ConversationRename(BaseModel):
    model_config = ConfigDict(extra="forbid")
    title: str = Field(min_length=1, max_length=200)


# ---------------------------------------------------------------- AI outputs (flat, for strict Structured Outputs)


class AssistantPlan(BaseModel):
    intent: str  # find_vendors | vendor_details | compare | knowledge_question | out_of_scope
    search_queries: list[str]  # plain-language vendor searches to run (at most 3 are used)
    vendor_names: list[str]  # specific vendors the user names or refers to (at most 5 are used)
    my_vendors_only: bool  # the user asks about their own organization's vendors / AVL


class SuggestedAction(BaseModel):
    kind: str  # research_vendor | discover_vendors
    ref: str  # research_vendor: the vendor's ref (V1); else empty
    website: str  # research_vendor: a website the user gave for it; else empty
    brief: str  # discover_vendors: what to search the web for; else empty


class WebPage(BaseModel):
    ref: str  # W1
    title: str
    url: str


class WebVendorFound(BaseModel):
    name: str
    website: str  # its own homepage, else empty
    country: str  # where it is headquartered, else empty
    presence: str  # when headquartered outside the countries asked for: its site there ("Factory in Vadodara"), else empty
    vendor_type: str  # OEM | Distributor | Stockist | Trader | Fabricator | System integrator | EPC | Service provider, or empty
    supplies: str  # what it makes or offers that fits the request (a few words)
    source_ref: str  # the W ref (from web_sources) of a page that shows it
    fit: str  # high | medium | low


class WebSupplierSearch(BaseModel):
    """One supplier search on the web from one angle (makers in the country, global makers' local sites, distributors),
    run beside the answer so the web supplier list covers more than the answer's own few searches."""

    web_sources: list[WebPage]
    suppliers: list[WebVendorFound]


class AssistantAnswer(BaseModel):
    answer: str
    cited_refs: list[str]
    web_sources: list[WebPage]
    web_vendors: list[WebVendorFound]
    follow_ups: list[str]
    actions: list[SuggestedAction]
