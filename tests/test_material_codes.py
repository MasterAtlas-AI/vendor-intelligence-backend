"""An organization's own SAP material and service codes: loaded, searched, and private to it."""

from typing import Any

from httpx import AsyncClient

from app.core.container import Container
from app.db.session import open_session
from app.domain.principal import TenantContext
from app.modules.materials.service import load_codes
from app.modules.materials.spe_import import Code
from tests.conftest import Factory

API = "/api/v1"


def _codes() -> list[Code]:
    return [
        Code("material", "INEBSW213161A", short_text='BS&W 3161"150#RF', discipline="Instrument", item="BS&W",
             material_group="BS&W", material_group_name="BS&W ANALYZER", uom="Nos", category="instrumentation.analyzers",
             attributes={"moc_wetted": "316", "size": '1"', "rating": "150#", "end_connection": "RF"},
             source_file="Format MM_SPOG Inst inputs - SAP Codes - Instruments.xlsx", source_row=6),
        Code("material", "INEU14C12F", short_text='ULTRASONIC FLW MTR CS 12"1500#RTJ', discipline="Instrument",
             item="ULTRASONIC FLW MTR", material_group="ULTRASONI", material_group_name="ULTRASONIC FLOW METER",
             category="instrumentation.flow", attributes={"moc_wetted": "CS", "size": '12"', "rating": "1500#"}),
        Code("service", "4050722", short_text="Class Certification / Approval_MOPU", discipline="Services",
             material_group="CLASS", material_group_name="CLASS", sap_type="ZSPG", uom="LS"),
    ]  # fmt: skip


async def test_material_codes_are_searched_and_private(
    client: AsyncClient, factory: Factory, container: Container
) -> None:
    tenant, other = await factory.tenant(), await factory.tenant()
    engineer = await factory.user(tenant, ["engineer"])
    outsider = await factory.user(other, ["engineer"])
    async with open_session(container.sessionmaker, TenantContext.platform()) as s:
        assert await load_codes(s, tenant, _codes(), ["test"]) == (0, 3)
    async with open_session(container.sessionmaker, TenantContext.platform()) as s:  # a re-load replaces them
        assert await load_codes(s, tenant, _codes(), ["test"]) == (3, 3)

    async def search(headers: dict[str, str], **params: str) -> dict:  # type: ignore[type-arg]
        r = await client.get(f"{API}/material-codes", headers=headers, params=params)
        assert r.status_code == 200, r.text
        return r.json()  # type: ignore[no-any-return]

    exact = await search(engineer.headers, q="INEBSW213161A")
    assert [c["code"] for c in exact["items"]] == ["INEBSW213161A"]
    item = exact["items"][0]
    assert (item["category_code"], item["material_group_name"], item["attributes"]["rating"]) == (
        "instrumentation.analyzers", "BS&W ANALYZER", "150#",
    )  # fmt: skip
    assert [c["code"] for c in (await search(engineer.headers, q="INEU"))["items"]] == [
        "INEU14C12F"
    ]  # its beginning
    assert [c["code"] for c in (await search(engineer.headers, q='ultrasonic 12"'))["items"]] == [
        "INEU14C12F"
    ]
    assert (await search(engineer.headers, kind="service"))["total"] == 1
    assert (await search(engineer.headers, discipline="Instrument"))["total"] == 2

    one = await client.get(f"{API}/material-codes/4050722", headers=engineer.headers)
    assert one.status_code == 200 and one.json()["short_text"] == "Class Certification / Approval_MOPU"
    summary = (await client.get(f"{API}/material-codes/summary", headers=engineer.headers)).json()
    assert summary["total"] == 3 and {g["material_group"] for g in summary["groups"]} == {
        "BS&W",
        "ULTRASONI",
        "CLASS",
    }

    # Another organization sees none of them.
    assert (await search(outsider.headers))["total"] == 0
    assert (
        await client.get(f"{API}/material-codes/INEBSW213161A", headers=outsider.headers)
    ).status_code == 404


def test_codes_fit_an_equipment_line_by_its_ranges() -> None:
    from app.modules.materials.fit import fit

    line = {"capacity": 5250.0, "design_pressure": 8.0}
    best = fit(
        "SWLP Sub,SDSS,>3001m3/hr@6-10bar Seawater lift pump >3001 m3/hr @ 6-10 bar", line, "SDSS pump"
    )
    assert best.score == 6 and best.reasons == [
        "capacity 5,250 m3/h is >3001m3/hr",
        "design pressure 8 bar is 6-10bar",
        "material SDSS",
    ]  # fmt: skip  (the long text repeats the ranges: counted once)
    assert fit("SWLP Sub,SDSS,<500m3/hr@11-15bar", line, "pump").score == 0
    assert fit("C EDG 0.1-1.0 MW,440V,3P,60Hz", {"power": 850.0}, "").reasons == ["power 850 kW is 0.1-1.0MW"]
    assert fit("FWG,RO 26-50 m3/day", {"capacity": 1.5}, "").score == 3  # 36 m3/day
    assert fit("Helifuel, Storage tank capacity, 3000 liter", {"volume": 3.0}, "").score == 2
    assert fit("Centrifugal pump,BR,<20m3/hr@<5bar", {}, "").score == 0  # nothing on record to compare


async def test_equipment_line_lists_its_sap_codes(
    client: AsyncClient, factory: Factory, container: Container
) -> None:
    tenant = await factory.tenant()
    admin = await factory.user(tenant, ["tenant_admin"])
    codes = [
        Code("material", f"MAPSLP{n}", short_text=f"SWLP Sub,SDSS,{r}m3/hr@6-10bar", discipline="Marine",
             material_group="SLP", material_group_name="SEA WATER LIFT PUMP", category="pumps.centrifugal.seawater_lift")
        for n, r in enumerate(["<500", "501-1000", ">3001"])
    ]  # fmt: skip
    async with open_session(container.sessionmaker, TenantContext.platform()) as s:
        await load_codes(s, tenant, codes, ["test"])
    pid = (
        await client.post(
            f"{API}/projects", headers=admin.headers, json={"name": "FPSO", "kind": "historical"}
        )
    ).json()["id"]
    line = await client.post(f"{API}/equipment", headers=admin.headers, json={
        "project_id": pid, "name": "No.1 Seawater Lift Pump", "category_code": "pumps.centrifugal.seawater_lift",
        "attributes": {"capacity": 5250, "design_pressure": 8, "sap_material_group": "SLP - SEA WATER LIFT PUMP"},
    })  # fmt: skip
    assert line.status_code == 201, line.text
    r = await client.get(f"{API}/equipment/{line.json()['id']}/material-codes", headers=admin.headers)
    assert r.status_code == 200, r.text
    body = r.json()
    assert (body["basis"], body["material_group"], body["total"]) == ("group", "SLP", 3)
    assert body["items"][0]["code"] == "MAPSLP2" and body["items"][0]["score"] == 5  # >3001 m3/h at 6-10 bar
    other = await factory.user(await factory.tenant(), ["tenant_admin"])
    assert (
        await client.get(f"{API}/equipment/{line.json()['id']}/material-codes", headers=other.headers)
    ).status_code == 404


def test_code_questions_are_read_in_spe_terms() -> None:
    from app.modules.materials.answer import CODE_QUESTION, CODE_TOKEN, parse_question

    q = "What is the SAP code for a 12 inch class 1500 ultrasonic flow meter in carbon steel?"
    a = parse_question(q)
    assert CODE_QUESTION.search(q) and (a.size, a.rating) == ('12"', "1500#")
    assert ("cs",) in a.terms and ("flow", "flw") in a.terms and ("meter", "mtr", "metering") in a.terms
    assert parse_question("material code for seawater lift pump above 3000 m3/hr").capacity == 3001
    assert parse_question('SAP code for 4" 300# control valve').size == '4"'
    assert CODE_TOKEN.search("what is INEBSW213161A?") and CODE_TOKEN.search("service 4050730")
    assert not CODE_QUESTION.search("Who makes API 610 BB2 pumps?") and not CODE_TOKEN.search(
        "API 610 BB2 pumps"
    )


def test_code_answer_always_names_the_codes() -> None:
    from types import SimpleNamespace

    from app.modules.assistant.service import _with_codes

    codes: Any = {
        "M1": SimpleNamespace(code="INEU14C12F", short_text='ULTRASONIC FLW MTR CS 12"1500#RTJ', uom="Nos")
    }
    assert _with_codes("The code is INEU14C12F [M1].", codes, shared=True) == "The code is INEU14C12F [M1]."
    out = _with_codes("Here is what I found.", codes, shared=False)
    assert out.endswith(
        'SAP codes in your material master that match:\n- INEU14C12F: ULTRASONIC FLW MTR CS 12"1500#RTJ (Nos) [M1]'
    )


def test_code_question_answered_from_the_codes() -> None:
    from types import SimpleNamespace

    from app.modules.assistant.service import _code_text

    def code(c: str, text: str, **attrs: str) -> Any:
        return SimpleNamespace(code=c, short_text=text, kind="material", discipline="Instrument", uom="Nos",
                               material_group="BS&W", material_group_name="BS&W ANALYZER", description="",
                               attributes=attrs)  # fmt: skip

    one = {"M1": code("INEBSW213161A", 'BS&W 3161"150#RF', moc_wetted="316", size='1"', rating="150#")}
    assert _code_text("Material Code: INEBSW213161A", one) == (
        "This code is in your material master:\n"
        '- INEBSW213161A: BS&W 3161"150#RF (BS&W ANALYZER; Instrument; 316, 1", 150#; unit Nos) [M1]'
    )
    two = {**one, "M2": code("INEBSW21316L1A", 'BS&W 316L 1"150#RF', moc_wetted="316L")}
    out = _code_text("SAP code for BS&W analyzer 1 inch 150#", two)
    assert out.startswith("Best match in your material master: INEBSW213161A") and "[M2]" in out
    assert _code_text("SAP code for a unicorn", {}).startswith("No SAP code in your material master matches")
