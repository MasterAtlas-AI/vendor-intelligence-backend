"""The vendor assistant with a scripted AI: it searches the knowledge base, answers only from the records it was
given, drops citations to anything else, carries cited vendors into follow-ups, and meters both AI calls."""

import json
import uuid
from typing import Any

from httpx import AsyncClient

from app.ai.ports import AIError, AIRetryable, Citation, Usage
from app.ai.providers.fake import FakeProvider
from app.core.container import Container
from app.domain.enums import ProposalItemAction
from app.modules.assistant.schemas import AssistantAnswer, AssistantPlan
from app.modules.assistant.service import AssistantService
from app.modules.proposals.service import NewItem
from app.modules.vendors.schemas import VendorDetail
from tests.conftest import Factory
from tests.test_search import _eq, _vendor

API = "/api/v1"


def test_grounding_drops_unknown_refs() -> None:
    refs: dict[str, VendorDetail] = {"V1": object()}  # type: ignore[dict-item]
    text, removed = AssistantService._ground("Alpha makes BB2 pumps [V1]. Beta too [V7].", refs)
    assert text == "Alpha makes BB2 pumps [V1]. Beta too ." and removed == 1


async def test_assistant_answers_from_the_knowledge_base(
    client: AsyncClient, factory: Factory, container: Container
) -> None:
    tag = uuid.uuid4().hex[:6]
    vid = await _vendor(container, f"Fjord Barrel Pumps {tag}", "NO", [
        _eq("pumps.centrifugal.api610.bb2", "HX-2", model_series="HX-2", standards=["API 610"]),
    ])  # fmt: skip
    seen: dict[str, list[str]] = {"plan": [], "answer": []}

    def plan(text: str) -> dict[str, Any]:
        seen["plan"].append(text)
        if "Do they hold ISO 9001?" in text:  # the follow-up refers back to the cited vendor: no new search
            return {
                "intent": "vendor_details",
                "search_queries": [],
                "vendor_names": [],
                "my_vendors_only": False,
            }
        return {"intent": "find_vendors", "search_queries": [f"BB2 pumps {tag}"], "vendor_names": [],
                "my_vendors_only": False}  # fmt: skip

    def answer(text: str) -> dict[str, Any]:
        seen["answer"].append(text)
        assert f"Fjord Barrel Pumps {tag}" in text and '"ref": "V1"' in text
        return {"answer": f"Fjord Barrel Pumps {tag} makes the HX-2 BB2 pump to API 610 [V1]. "
                          "Acme Pumps also does [V9].\nFrom the web: Nordic Pumps makes BB3 pumps [W1]. "
                          "Made-up Pumps does too [W2].",
                "cited_refs": ["V1", "V9"],
                "web_sources": [{"ref": "W1", "title": "Nordic Pumps BB3", "url": "https://www.nordicpumps-maitest.com/bb3"},
                                {"ref": "W2", "title": "Invented", "url": "https://invented-maitest.org/"}],
                "web_vendors": [
                    {"name": f"Nordic Pumps {tag}", "website": "https://www.nordicpumps-maitest.com", "country": "Norway",
                     "vendor_type": "OEM", "supplies": "BB3 barrel pumps", "presence": "", "source_ref": "W1", "fit": "high"},
                    {"name": "Made-up Pumps", "website": "", "country": "", "vendor_type": "", "supplies": "pumps", "presence": "", "source_ref": "W2",
                     "fit": "low"},  # its page wasn't returned by the search: dropped
                    {"name": f"Fjord Barrel Pumps {tag}", "website": "", "country": "NO", "vendor_type": "maker", "supplies": "BB2 pumps",
                     "presence": "", "source_ref": "W1", "fit": "high"},  # already on the shortlist: dropped
                ],
                "follow_ups": ["Which of them hold ISO 9001?", "Do you want me to search the web for BB3 pumps?"],
                "actions": [{"kind": "research_vendor", "ref": "V1", "website": "https://www.fjord-maitest.com",
                             "brief": ""},
                            {"kind": "research_vendor", "ref": "V9", "website": "", "brief": ""},
                            {"kind": "discover_vendors", "ref": "", "website": "", "brief": "BB2 pumps in Norway"},
                            {"kind": "send_email", "ref": "V1", "website": "", "brief": ""}]}  # fmt: skip

    fake = FakeProvider(usage=Usage(model="fake-model", input_tokens=2_000, output_tokens=300))
    fake.on(AssistantPlan, plan).on(AssistantAnswer, answer)
    fake.citations = [Citation(url="https://nordicpumps-maitest.com/products", title="Nordic Pumps")]
    previous, container.ai.provider = container.ai.provider, fake
    try:
        tenant = await factory.tenant()
        engineer = await factory.user(tenant, ["engineer"])
        first = await client.post(f"{API}/assistant/chat", headers=engineer.headers,
                                  json={"messages": [{"role": "user", "content": "Who makes BB2 pumps?"}]})  # fmt: skip
        assert first.status_code == 200, first.text
        body = first.json()
        assert "[V1]" in body["answer"] and "[V9]" not in body["answer"] and body["removed_refs"] == 2
        # Web facts cite only pages on sites the search returned; the answer call searched the web.
        assert "[W1]" in body["answer"] and "[W2]" not in body["answer"]
        assert body["web_sources"] == [
            {"ref": "W1", "title": "Nordic Pumps BB3", "url": "https://www.nordicpumps-maitest.com/bb3"}
        ]
        assert [c.web_search for c in fake.calls if c.schema == "AssistantAnswer"] == [True]
        # Suppliers found on the web beyond the shortlist: grounded in a returned page, unscored, not shortlisted twice.
        assert [
            (w["name"], w["country"], w["vendor_type"], w["fit"], w["source"]["url"], w["known_vendor_id"])
            for w in body["web_vendors"]
        ] == [(f"Nordic Pumps {tag}", "NO", "OEM", "high", "https://www.nordicpumps-maitest.com/bb3", None)]
        # The workspace: the requirement understood, the shortlist with per-dimension scores and gaps, the steps.
        assert body["requirement"] is not None
        row = body["shortlist"][0]
        assert (row["vendor_id"], row["ref"], row["products"], row["references"]) == (str(vid), "V1", 1, 0)
        assert "No project references on record" in row["flags"] and row["scores"]["track_record"] == 0
        assert [s["key"] for s in body["steps"]] == [
            "understand",
            "search_kb",
            "load_records",
            "history",
            "documents",
            "answer",
            "check",
            "rank",
        ]
        assert body["steps"][6]["detail"] == "Removed 2 unsupported citations" and body["started_at"]
        assert [v["vendor_id"] for v in body["vendors"]] == [str(vid)] and body["searched"] == [
            f"BB2 pumps {tag}"
        ]
        assert body["follow_ups"] == ["Which of them hold ISO 9001?"]
        # Only actions the app can perform, on vendors in the records: the unknown ref and kind are dropped, and the
        # website is carried because the vendor has none on record.
        assert body["actions"] == [
            {"kind": "research_vendor", "label": f"Research Fjord Barrel Pumps {tag}'s website",
             "vendor_id": str(vid), "vendor_name": f"Fjord Barrel Pumps {tag}",
             "website": "https://www.fjord-maitest.com", "brief": None},
            {"kind": "discover_vendors", "label": "Add new suppliers to the knowledge base", "vendor_id": None,
             "vendor_name": None, "website": None, "brief": "BB2 pumps in Norway"},
        ]  # fmt: skip

        follow = await client.post(f"{API}/assistant/chat", headers=engineer.headers, json={
            "messages": [
                {"role": "user", "content": "Who makes BB2 pumps?"},
                {"role": "assistant", "content": body["answer"]},
                {"role": "user", "content": "Do they hold ISO 9001?"},
            ],
            "context_vendor_ids": [str(vid)],
        })  # fmt: skip
        assert follow.status_code == 200, follow.text
        assert follow.json()["searched"] == []  # answered from the vendor carried over, no new search
        assert len(seen["answer"]) == 2

        usage = (await client.get(f"{API}/ai/usage", headers=engineer.headers)).json()
        prompts = {p["prompt"].split("@")[0]: p["calls"] for p in usage["by_prompt"]}
        assert prompts["assistant_plan"] == 2 and prompts["assistant_answer"] == 2
    finally:
        container.ai.provider = previous

    # The records the model saw are approved facts only, as JSON.
    records = json.loads(
        seen["answer"][0].split("Vendor records:\n", 1)[1].split("<<<DATA\n", 1)[1].split("\nDATA>>>")[0]
    )
    assert records[0]["equipment"] == ["BB2 - Between bearings, radially split, 1-2 stage - HX-2 - API 610"]


async def test_assistant_needs_ai(client: AsyncClient, factory: Factory, container: Container) -> None:
    previous, container.ai.provider = container.ai.provider, None
    try:
        engineer = await factory.user(await factory.tenant(), ["engineer"])
        resp = await client.post(f"{API}/assistant/chat", headers=engineer.headers,
                                 json={"messages": [{"role": "user", "content": "hi"}]})  # fmt: skip
        assert resp.status_code == 503
    finally:
        container.ai.provider = previous


async def test_assistant_saves_chats(client: AsyncClient, factory: Factory, container: Container) -> None:
    """Each question and answer goes into the user's saved chat; chats can be listed, reopened, renamed and deleted,
    and nobody else (not even a colleague) can open or add to them."""
    calls = {"answer": 0}

    def answer(text: str) -> dict[str, Any]:
        calls["answer"] += 1
        return {"answer": f"Answer {calls['answer']}", "cited_refs": [], "web_sources": [], "web_vendors": [], "follow_ups": ["And in Norway?"],
                "actions": []}  # fmt: skip

    fake = FakeProvider(usage=Usage(model="fake-model", input_tokens=100, output_tokens=20))
    fake.on(AssistantPlan, lambda _: {"intent": "knowledge_question", "search_queries": [], "vendor_names": [],
                                      "my_vendors_only": False})  # fmt: skip
    fake.on(AssistantAnswer, answer)
    previous, container.ai.provider = container.ai.provider, fake
    try:
        tenant = await factory.tenant()
        engineer = await factory.user(tenant, ["engineer"])
        colleague = await factory.user(tenant, ["engineer"])
        question = (
            "Which vendors supply   subsea christmas trees, wellheads and manifolds for deepwater fields?"
        )
        first = await client.post(f"{API}/assistant/chat", headers=engineer.headers,
                                  json={"messages": [{"role": "user", "content": question}]})  # fmt: skip
        assert first.status_code == 200, first.text
        chat_id = first.json()["conversation_id"]
        assert chat_id
        second = await client.post(f"{API}/assistant/chat", headers=engineer.headers, json={
            "messages": [{"role": "user", "content": question}, {"role": "assistant", "content": "Answer 1"},
                         {"role": "user", "content": "And in Norway?"}],
            "conversation_id": chat_id,
        })  # fmt: skip
        assert second.status_code == 200 and second.json()["conversation_id"] == chat_id

        listed = (await client.get(f"{API}/assistant/conversations", headers=engineer.headers)).json()
        assert [c["id"] for c in listed] == [chat_id]
        assert (
            listed[0]["title"] == "Which vendors supply subsea christmas trees, wellheads and manifolds for…"
        )
        detail = (
            await client.get(f"{API}/assistant/conversations/{chat_id}", headers=engineer.headers)
        ).json()
        assert [(m["role"], m["content"]) for m in detail["messages"]] == [
            ("user", question), ("assistant", "Answer 1"), ("user", "And in Norway?"), ("assistant", "Answer 2"),
        ]  # fmt: skip
        assert detail["messages"][0]["reply"] is None
        assert detail["messages"][3]["reply"]["follow_ups"] == ["And in Norway?"]

        # A colleague can't see, open, add to, rename or delete it; adding fails before any AI call.
        assert (await client.get(f"{API}/assistant/conversations", headers=colleague.headers)).json() == []
        url = f"{API}/assistant/conversations/{chat_id}"
        assert (await client.get(url, headers=colleague.headers)).status_code == 404
        assert (await client.patch(url, headers=colleague.headers, json={"title": "x"})).status_code == 404
        assert (await client.delete(url, headers=colleague.headers)).status_code == 404
        sneak = await client.post(f"{API}/assistant/chat", headers=colleague.headers, json={
            "messages": [{"role": "user", "content": "hi"}], "conversation_id": chat_id,
        })  # fmt: skip
        assert sneak.status_code == 404 and calls["answer"] == 2

        renamed = await client.patch(url, headers=engineer.headers, json={"title": "  Subsea   trees "})
        assert renamed.status_code == 200 and renamed.json()["title"] == "Subsea trees"
        assert (await client.delete(url, headers=engineer.headers)).status_code == 204
        assert (await client.get(url, headers=engineer.headers)).status_code == 404
        assert (await client.get(f"{API}/assistant/conversations", headers=engineer.headers)).json() == []
    finally:
        container.ai.provider = previous


async def test_ai_failures_are_explained(client: AsyncClient, factory: Factory, container: Container) -> None:
    """An AI timeout (after retries) or unusable answer comes back as a clear 502, not a bare 500."""

    def timeout(_: str) -> dict[str, Any]:
        raise AIRetryable("Request timed out")

    def unusable(_: str) -> dict[str, Any]:
        raise AIError("The answer didn't match the schema")

    engineer = await factory.user(await factory.tenant(), ["engineer"])
    previous, previous_sleep = container.ai.provider, container.ai._sleep

    async def no_sleep(_: float) -> None:
        return None

    container.ai._sleep = no_sleep
    try:
        for handler, status, code in ((timeout, 502, "ai_failed"), (unusable, 502, "ai_failed")):
            container.ai.provider = FakeProvider().on(AssistantPlan, handler)
            resp = await client.post(f"{API}/assistant/chat", headers=engineer.headers,
                                     json={"messages": [{"role": "user", "content": "BB2 pumps"}]})  # fmt: skip
            assert resp.status_code == status and resp.json()["code"] == code, resp.text
    finally:
        container.ai.provider, container.ai._sleep = previous, previous_sleep


def test_approved_vendor_questions_are_recognised() -> None:
    """Asking for approved vendors / the AVL limits the answer to the organization's approved vendors (and turns the
    web search off); a vendor approved by a class society is not that."""
    from app.modules.assistant.service import APPROVED

    asks = [
        "ball valves approved vendors in Singapore",
        "Which of our approved suppliers make pumps?",
        "our AVL for valves",
    ]
    other = ["vendors approved by ABS", "pump vendors in Singapore", "available ball valves", "AVLS"]
    assert all(APPROVED.search(q) for q in asks) and not any(APPROVED.search(q) for q in other)


def test_vendors_without_the_asked_equipment_are_recognised() -> None:
    """A vendor with no product filed under the asked equipment stays only if it says it supplies it."""
    import re
    from types import SimpleNamespace

    from app.modules.assistant.service import _mentions

    words = re.compile(r"\b(ball|valve)(e?s)?\b", re.IGNORECASE)

    def vendor(description: str = "", products: tuple[str, ...] = (), services: tuple[str, ...] = ()) -> Any:
        return SimpleNamespace(description=description, equipment=[SimpleNamespace(name=p) for p in products],
                               services=[SimpleNamespace(name=x) for x in services])  # fmt: skip

    assert _mentions(vendor("Supplies valves, actuators and flow-control systems"), words)
    assert _mentions(vendor(services=["Valve repair"]), words)
    assert not _mentions(vendor("Classification, certification and technical assurance"), words)
    assert not _mentions(vendor("Stockist of pipes, fittings and valves", products=["Pipe fittings"]), words)
    assert _mentions(vendor(products=["Trunnion ball valves"]), words)
    assert _mentions(vendor("anything"), None)  # no equipment asked for: nothing to check


def test_vendors_are_checked_against_exactly_what_was_asked() -> None:
    """API 610 BB2 pumps: a BB2 maker with API 610 meets it; a pump maker without BB2 or API 610 is a partial match
    that says what isn't on record."""
    from types import SimpleNamespace

    from app.modules.assistant.service import _fit
    from app.modules.search.schemas import SearchIntent

    def vendor(products: list[tuple[str, list[str]]], certs: tuple[str, ...] = ()) -> Any:
        return SimpleNamespace(
            equipment=[SimpleNamespace(category=SimpleNamespace(code=c), standards=s) for c, s in products],
            certifications=[SimpleNamespace(certification=SimpleNamespace(code=x, name=x.replace("_", " "))) for x in certs],
        )  # fmt: skip

    bb2 = "pumps.centrifugal.api610.bb2"
    labels = {"pumps": "Pumps", "pumps.centrifugal": "Centrifugal pumps", "pumps.centrifugal.api610": "API 610 pumps",
              bb2: "BB2", "ISO_9001": "ISO 9001"}  # fmt: skip
    req = SearchIntent(equipment_categories=[bb2], standards=["API 610"])

    full = _fit(vendor([(bb2, ["API 610"])]), req, labels)
    assert (full.equipment, full.standards, full.missing) == (1.0, 1.0, [])
    partial = _fit(vendor([("pumps", [])]), req, labels)
    assert (partial.equipment, partial.standards) == (0.5, 0.0)
    assert partial.missing == ["BB2 (only pumps in general on record)", "API 610"]
    # A certification asked for is met by the certificate; one that restates a standard isn't asked twice.
    req2 = SearchIntent(standards=["API 610"], certifications=["ISO_9001", "API_610"])
    assert _fit(vendor([("pumps", ["API 610"])], ("ISO_9001",)), req2, labels).missing == []
    assert _fit(vendor([("pumps", ["API 610"])]), req2, labels).missing == ["ISO 9001"]
    assert _fit(vendor([]), None, labels).missing == []  # nothing asked: nothing missing


def test_relevance_reads_against_the_best_match() -> None:
    from types import SimpleNamespace

    from app.modules.assistant.service import _relative_relevance

    rows: Any = [SimpleNamespace(scores=SimpleNamespace(relevance=r)) for r in (0.70, 0.66, 0.40, None)]
    out = [r.scores.relevance for r in _relative_relevance(rows)]
    assert out[0] == 1.0 and 0.85 < out[1] < 0.95 and out[2] < 0.2 and out[3] is None


def test_answer_is_repaired_when_the_ai_slips() -> None:
    """Seen with the real model: its own page ids, markdown links and output fields spilled into the answer text."""
    from app.ai.ports import Citation
    from app.modules.assistant.schemas import AssistantAnswer, WebPage, WebVendorFound
    from app.modules.assistant.service import AssistantService, _clean_name, _repair

    listed = [WebPage(ref="turn1search1", title="Kobelt", url="https://www.kobelt.com/classification"),
              WebPage(ref="W1", title="ABS", url="https://www.eagle.org/type-approval")]  # fmt: skip
    citations = [
        Citation(url="https://www.kobelt.com/", title=""),
        Citation(url="https://eagle.org/x", title=""),
    ]
    pages, renamed = AssistantService._web_pages(listed, citations)
    assert renamed == {"turn1search1": "W2"} and set(pages) == {"W1", "W2"}

    raw = AssistantAnswer(
        answer="Kobelt holds ABS type approval [turn1search1]. ([kobelt.com](https://www.kobelt.com/c?utm_source=openai))"
        "\n\nNotes [W1]\n\ncited_refs: [\"V1\"],\nweb_sources: [{\"ref\": \"turn1search1\"}]",
        cited_refs=[], web_sources=listed, follow_ups=[], actions=[],
        web_vendors=[WebVendorFound(name="Kobelt", website="", country="", vendor_type="OEM", supplies="pumps",
                                    source_ref="turn1search1", fit="high")],
    )  # fmt: skip
    fixed = _repair(raw, renamed)
    assert fixed.answer == "Kobelt holds ABS type approval [W2].\n\nNotes [W1]"
    assert fixed.web_vendors[0].source_ref == "W2"
    offer = raw.model_copy(
        update={"answer": "KSB makes them [V1].\n\nIf you want, I can:\n- narrow the list"}
    )
    assert _repair(offer, {}).answer == "KSB makes them [V1]."
    assert _clean_name("FS-Elliott (listed by industry directories)") == "FS-Elliott"
    assert (
        _clean_name("Spitzer Industries (Spitzer Engineering)") == "Spitzer Industries (Spitzer Engineering)"
    )


def test_answer_without_records_gets_the_best_matches() -> None:
    from types import SimpleNamespace

    from app.modules.assistant.service import Fit, _with_best_matches

    a = SimpleNamespace(id=1, display_name="KSB", hq_city="Frankenthal", hq_country="DE")
    b = SimpleNamespace(id=2, display_name="Grundfos", hq_city=None, hq_country="DK")
    refs: Any = {"V1": a, "V2": b}
    fits: Any = {1: Fit(1.0, None, []), 2: Fit(0.5, None, ["BB2"])}
    out = _with_best_matches("You asked for centrifugal pumps.", refs, fits)
    assert out.endswith("Best matches in your records:\n- KSB (Frankenthal, DE) [V1]")
    assert _with_best_matches("KSB makes them [V1].", refs, fits) == "KSB makes them [V1]."


async def test_question_about_a_vendor_lists_only_that_vendor(
    client: AsyncClient, factory: Factory, container: Container
) -> None:
    """ "Sulzer certifications" is about Sulzer: its own records (the group's companies too), not a shortlist from
    searching "certifications" across every vendor."""
    tag = uuid.uuid4().hex[:6]
    main = await _vendor(container, f"Quillon{tag}", "CH", [_eq("pumps.centrifugal", "Process pumps")])
    branch = await _vendor(container, f"Quillon{tag} Pumps India", "IN", [_eq("pumps.centrifugal", "Pumps")])
    other = await _vendor(
        container, f"Ravelin Certified Pumps {tag}", "NO", [_eq("pumps.centrifugal", "Pumps")]
    )

    fake = FakeProvider(usage=Usage(model="fake-model", input_tokens=100, output_tokens=50))
    fake.on(AssistantPlan, lambda _: {"intent": "vendor_details", "search_queries": [f"Quillon{tag} certifications",
                                      f"certified pumps {tag}"], "vendor_names": [f"Quillon{tag}"],
                                      "my_vendors_only": False})  # fmt: skip
    fake.on(AssistantAnswer, lambda _: {"answer": "No certifications on record [V1].", "cited_refs": ["V1"],
                                        "web_sources": [], "web_vendors": [], "follow_ups": [], "actions": []})  # fmt: skip
    previous, container.ai.provider = container.ai.provider, fake
    try:
        user = await factory.user(await factory.tenant(), ["engineer"])
        r = await client.post(f"{API}/assistant/chat", headers=user.headers,
                              json={"messages": [{"role": "user", "content": f"Quillon{tag} certifications"}]})  # fmt: skip
        assert r.status_code == 200, r.text
        body = r.json()
        ids = [row["vendor_id"] for row in body["shortlist"]]
        assert ids[:2] == [str(main), str(branch)] and str(other) not in ids
        assert body["searched"] == []  # looked the vendor up; no shortlist search
    finally:
        container.ai.provider = previous


async def test_api_key_app_saves_chats_per_its_own_user(
    client: AsyncClient, factory: Factory, container: Container
) -> None:
    """An app calling with an API key (SPE-Valvesheet) names its user in X-On-Behalf-Of: each of its users gets their
    own saved chats; without the header nothing is saved."""
    fake = FakeProvider(usage=Usage(model="fake-model", input_tokens=10, output_tokens=5))
    fake.on(AssistantPlan, lambda _: {"intent": "knowledge_question", "search_queries": [], "vendor_names": [],
                                      "my_vendors_only": False})  # fmt: skip
    fake.on(AssistantAnswer, lambda _: {"answer": "Answer", "cited_refs": [], "web_sources": [], "web_vendors": [],
                                        "follow_ups": [], "actions": []})  # fmt: skip
    previous, container.ai.provider = container.ai.provider, fake
    try:
        admin = await factory.user(await factory.tenant(), ["tenant_admin"])
        created = await client.post(f"{API}/api-keys", headers=admin.headers,
                                    json={"name": "Valvesheet", "scopes": ["search:run", "vendor:read"]})  # fmt: skip
        assert created.status_code == 201, created.text
        key = created.json()["key"]
        rajeev = {"X-API-Key": key, "X-On-Behalf-Of": "Rajeev@Example.com"}
        priya = {"X-API-Key": key, "X-On-Behalf-Of": "priya@example.com"}
        ask = {"messages": [{"role": "user", "content": "control valve 8 inch in India"}]}

        r = await client.post(f"{API}/assistant/chat", headers=rajeev, json=ask)
        assert r.status_code == 200, r.text
        chat_id = r.json()["conversation_id"]
        assert chat_id
        follow = {**ask, "conversation_id": chat_id}
        assert (await client.post(f"{API}/assistant/chat", headers=rajeev, json=follow)).status_code == 200

        same_user = {"X-API-Key": key, "X-On-Behalf-Of": " rajeev@example.com "}  # names are matched loosely
        listed = (await client.get(f"{API}/assistant/conversations", headers=same_user)).json()
        assert [c["id"] for c in listed] == [chat_id]
        opened = (await client.get(f"{API}/assistant/conversations/{chat_id}", headers=rajeev)).json()
        assert len(opened["messages"]) == 4

        assert (await client.get(f"{API}/assistant/conversations", headers=priya)).json() == []
        assert (
            await client.get(f"{API}/assistant/conversations/{chat_id}", headers=priya)
        ).status_code == 404
        assert (await client.post(f"{API}/assistant/chat", headers=priya, json=follow)).status_code == 404

        # A greeting has no word long enough to search documents by; it must still be answered, not fail.
        hi = await client.post(
            f"{API}/assistant/chat", headers=priya, json={"messages": [{"role": "user", "content": "hi"}]}
        )
        assert hi.status_code == 200, hi.text

        anonymous = await client.post(f"{API}/assistant/chat", headers={"X-API-Key": key}, json=ask)
        assert anonymous.status_code == 200 and anonymous.json()["conversation_id"] is None
        assert (await client.get(f"{API}/assistant/conversations", headers={"X-API-Key": key})).json() == []

        assert (
            await client.delete(f"{API}/assistant/conversations/{chat_id}", headers=rajeev)
        ).status_code == 204
        assert (await client.get(f"{API}/assistant/conversations", headers=rajeev)).json() == []
    finally:
        container.ai.provider = previous


async def test_a_country_lists_local_vendors_first_then_global_makers_with_a_site_there(
    client: AsyncClient, factory: Factory, container: Container
) -> None:
    """ "Control valves in India": companies headquartered in India first; makers headquartered elsewhere with a
    factory or office in India follow, marked with that site; makers with nothing in India are left out. The web
    supplier list is grouped the same way."""
    tag = uuid.uuid4().hex[:6]
    local = await _vendor(
        container, f"Pune Control Valves {tag}", "IN", [_eq("valves.control", "Globe control valves")]
    )
    global_maker = await _vendor(container, f"Atlantic Valve Corp {tag}", "US", [
        _eq("valves.control", "Control valves"),
        NewItem(ProposalItemAction.ADD_LOCATION, {"location_type": "factory", "city": "Vadodara", "country": "IN"}),
    ])  # fmt: skip
    absent = await _vendor(
        container, f"Rhine Control Valves {tag}", "DE", [_eq("valves.control", "Control valves")]
    )

    fake = FakeProvider(usage=Usage(model="fake-model", input_tokens=10, output_tokens=5))
    fake.on(AssistantPlan, lambda _: {"intent": "find_vendors", "search_queries": [f"control valves {tag}"],
                                      "vendor_names": [], "my_vendors_only": False})  # fmt: skip

    def answer(text: str) -> dict[str, Any]:
        assert "based_elsewhere_with_site_here" in text and "Factory in Vadodara" in text
        return {"answer": "Control valve makers in India.", "cited_refs": [],
                "web_sources": [{"ref": "W1", "title": "Valves", "url": "https://www.valves-maitest.com/list"}],
                "web_vendors": [
                    {"name": f"Global Flow {tag}", "website": "", "country": "United States", "vendor_type": "OEM",
                     "supplies": "control valves", "presence": "Factory in Chennai", "source_ref": "W1", "fit": "high"},
                    {"name": f"Bharat Valves {tag}", "website": "", "country": "India", "vendor_type": "OEM",
                     "supplies": "control valves", "presence": "", "source_ref": "W1", "fit": "medium"},
                    {"name": f"Far Away Valves {tag}", "website": "", "country": "Japan", "vendor_type": "OEM",
                     "supplies": "control valves", "presence": "", "source_ref": "W1", "fit": "high"},
                ],
                "follow_ups": [], "actions": []}  # fmt: skip

    fake.on(AssistantAnswer, answer)
    fake.citations = [Citation(url="https://www.valves-maitest.com/list", title="Valves")]
    previous, container.ai.provider = container.ai.provider, fake
    try:
        engineer = await factory.user(await factory.tenant(), ["engineer"])
        r = await client.post(f"{API}/assistant/chat", headers=engineer.headers,
                              json={"messages": [{"role": "user", "content": "control valves in India"}]})  # fmt: skip
        assert r.status_code == 200, r.text
        body = r.json()
        rows = [(row["vendor_id"], row["present_in"]) for row in body["shortlist"]]
        ids = [vid for vid, _ in rows]
        assert str(absent) not in ids
        assert ids.index(str(local)) < ids.index(str(global_maker))
        assert dict(rows)[str(local)] is None and dict(rows)[str(global_maker)] == "Factory in Vadodara"
        assert [(w["name"], w["present_in"]) for w in body["web_vendors"]] == [
            (f"Bharat Valves {tag}", None),
            (f"Global Flow {tag}", "Factory in Chennai"),
        ]
        answer_call = next(c for c in fake.calls if c.schema == "AssistantAnswer")
        assert answer_call.web_search
    finally:
        container.ai.provider = previous
