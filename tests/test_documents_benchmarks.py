"""Project documents (SOW 3.13 drawings, 3.14 correspondence, 3.17 / 14.6 schedules) and lead-time / cost
benchmarks from procurement records (SOW 29.5)."""

import uuid

from httpx import AsyncClient

from tests.conftest import Factory

API = "/api/v1"
BB2 = "pumps.centrifugal.api610.bb2"


async def _project_with_line(client: AsyncClient, admin_headers: dict[str, str], tag: str) -> tuple[str, str]:
    project = await client.post(f"{API}/projects", headers=admin_headers, json={
        "name": f"FPSO Docs {tag}", "kind": "historical", "year": 2022, "location": "offshore",
    })  # fmt: skip
    assert project.status_code == 201, project.text
    pid = project.json()["id"]
    line = await client.post(f"{API}/equipment", headers=admin_headers, json={
        "project_id": pid, "name": "Seawater lift pump", "tag": f"P-{tag}", "category_code": BB2, "quantity": 2,
    })  # fmt: skip
    assert line.status_code == 201, line.text
    return pid, line.json()["id"]


async def test_project_documents_register(client: AsyncClient, factory: Factory) -> None:
    tag = uuid.uuid4().hex[:6]
    tenant = await factory.tenant()
    admin = await factory.user(tenant, ["tenant_admin"])
    viewer = await factory.user(tenant, ["viewer"])
    outsider = await factory.user(await factory.tenant(), ["tenant_admin"])
    pid, line_id = await _project_with_line(client, admin.headers, tag)

    drawing = b"%PDF-1.4 GA drawing"
    added = await client.post(
        f"{API}/projects/{pid}/documents",
        headers=admin.headers,
        files={"file": ("GA-P101.pdf", drawing, "application/pdf")},
        data={
            "doc_type": "drawing",
            "doc_number": f"20171-NETZ-{tag}-DW-0001",
            "revision": "Z1",
            "equipment_id": line_id,
            "doc_date": "2021-05-04",
        },
    )
    assert added.status_code == 201, added.text
    doc = added.json()
    assert doc["title"] == "GA-P101.pdf" and doc["equipment_label"] == f"P-{tag} · Seawater lift pump"
    letter = await client.post(f"{API}/projects/{pid}/documents", headers=admin.headers,
                               files={"file": ("letter.msg", b"From: vendor", "application/vnd.ms-outlook")},
                               data={"doc_type": "correspondence", "title": "Delay notice"})  # fmt: skip
    assert letter.status_code == 201, letter.text
    schedule = await client.post(f"{API}/projects/{pid}/documents", headers=admin.headers,
                                 files={"file": ("schedule.xlsx", b"PK..", "application/octet-stream")},
                                 data={"doc_type": "schedule", "title": "Package schedule", "equipment_id": line_id})  # fmt: skip
    assert schedule.status_code == 201

    # Filters: by type, by line, by number text. A viewer reads; only data administrators add or delete.
    async def titles(**query: str) -> list[str]:
        r = await client.get(f"{API}/projects/{pid}/documents", headers=viewer.headers, params=query)
        assert r.status_code == 200, r.text
        return sorted(d["title"] for d in r.json())

    assert await titles() == ["Delay notice", "GA-P101.pdf", "Package schedule"]
    assert await titles(doc_type="correspondence") == ["Delay notice"]
    assert await titles(equipment_id=line_id) == ["GA-P101.pdf", "Package schedule"]
    assert await titles(q=f"NETZ-{tag}") == ["GA-P101.pdf"]
    file = await client.get(f"{API}/project-documents/{doc['id']}/file", headers=viewer.headers)
    assert file.status_code == 200 and file.content == drawing
    denied = await client.post(f"{API}/projects/{pid}/documents", headers=viewer.headers,
                               files={"file": ("x.pdf", b"x", "application/pdf")}, data={"doc_type": "other"})  # fmt: skip
    assert denied.status_code == 403

    # A line from another project can't be linked; another organization sees nothing.
    other_pid, other_line = await _project_with_line(client, admin.headers, tag + "b")
    wrong = await client.patch(f"{API}/project-documents/{doc['id']}", headers=admin.headers,
                               json={"equipment_id": other_line})  # fmt: skip
    assert wrong.status_code == 422
    assert (
        await client.get(f"{API}/project-documents/{doc['id']}/file", headers=outsider.headers)
    ).status_code == 404
    assert (await client.get(f"{API}/projects/{pid}/documents", headers=outsider.headers)).status_code == 404

    renamed = await client.patch(f"{API}/project-documents/{doc['id']}", headers=admin.headers,
                                 json={"title": "GA drawing, P-101A", "revision": "Z2"})  # fmt: skip
    assert renamed.json()["title"] == "GA drawing, P-101A" and renamed.json()["revision"] == "Z2"
    gone = await client.delete(f"{API}/project-documents/{letter.json()['id']}", headers=admin.headers)
    assert gone.status_code == 204
    assert await titles() == ["GA drawing, P-101A", "Package schedule"]
    _ = other_pid


async def test_lead_time_and_cost_benchmarks(client: AsyncClient, factory: Factory) -> None:
    tag = uuid.uuid4().hex[:6]
    tenant = await factory.tenant()
    admin = await factory.user(tenant, ["tenant_admin"])  # sees commercial data
    viewer = await factory.user(tenant, ["viewer"])
    pid, line_id = await _project_with_line(client, admin.headers, tag)
    for weeks, amount in ((18, "100000"), (22, "120000"), (26, "140000"), (30, None)):
        r = await client.post(f"{API}/procurement-records", headers=admin.headers, json={
            "project_id": pid, "equipment_id": line_id, "vendor_name": f"Fjord {tag}", "po_number": f"PO-{weeks}",
            "lead_time_weeks": weeks, "amount": amount, "currency": "USD" if amount else None,
        })  # fmt: skip
        assert r.status_code == 201, r.text

    data = (await client.get(f"{API}/equipment/benchmarks", headers=admin.headers,
                             params={"category_code": "pumps"})).json()  # fmt: skip
    row = next(b for b in data["rows"] if b["key"] == BB2)
    assert row["records"] == 4 and row["lead_records"] == 4 and row["lead_median"] == 24.0
    assert row["lead_p25"] <= 22 <= row["lead_p80"] and row["expected"].startswith("Expect ")
    # Per unit: the line has 2 units, so 120,000 -> 60,000.
    assert [(p["currency"], p["records"], float(p["median"])) for p in row["prices"]] == [("USD", 3, 60000.0)]

    hidden = (await client.get(f"{API}/equipment/benchmarks", headers=viewer.headers)).json()
    assert hidden["commercial_hidden"] is True and all(b["prices"] == [] for b in hidden["rows"])
    by_vendor = (await client.get(f"{API}/equipment/benchmarks", headers=viewer.headers,
                                  params={"group_by": "vendor"})).json()  # fmt: skip
    assert [b["label"] for b in by_vendor["rows"]] == [f"Fjord {tag}"]


async def test_procurement_records_page_and_search(client: AsyncClient, factory: Factory) -> None:
    tag = uuid.uuid4().hex[:6]
    tenant = await factory.tenant()
    admin = await factory.user(tenant, ["tenant_admin"])
    pid, line_id = await _project_with_line(client, admin.headers, tag)
    for i in range(7):
        r = await client.post(f"{API}/procurement-records", headers=admin.headers, json={
            "project_id": pid, "equipment_id": line_id if i == 0 else None, "vendor_name": f"Vendor {i} {tag}",
            "po_number": f"8700{i:06d}", "po_date": f"2024-01-{i + 1:02d}",
            "notes": f"Line 10: {'Mechanical seal' if i % 2 else 'Gasket'} · SAP material MS{i}",
        })  # fmt: skip
        assert r.status_code == 201, r.text

    def page(**params: object) -> dict:
        return {"project_id": pid, **params}

    first = (await client.get(f"{API}/procurement-records/page", headers=admin.headers,
                              params=page(limit=3))).json()  # fmt: skip
    assert first["total"] == 7 and [r["po_number"] for r in first["items"]] == [
        "8700000006",
        "8700000005",
        "8700000004",
    ]
    last = (await client.get(f"{API}/procurement-records/page", headers=admin.headers,
                             params=page(limit=3, offset=6))).json()  # fmt: skip
    assert last["total"] == 7 and [r["po_number"] for r in last["items"]] == ["8700000000"]
    seals = (await client.get(f"{API}/procurement-records/page", headers=admin.headers,
                              params=page(q="mechanical seal"))).json()  # fmt: skip
    assert seals["total"] == 3 and all("Mechanical seal" in r["notes"] for r in seals["items"])
    by_code = (await client.get(f"{API}/procurement-records/page", headers=admin.headers,
                                params=page(q="MS4"))).json()  # fmt: skip
    assert [r["po_number"] for r in by_code["items"]] == ["8700000004"]
    linked = (await client.get(f"{API}/procurement-records/page", headers=admin.headers,
                               params=page(with_equipment="true"))).json()  # fmt: skip
    assert linked["total"] == 1 and linked["items"][0]["equipment_id"] == line_id

    outsider = await factory.user(await factory.tenant(), ["tenant_admin"])
    theirs = (await client.get(f"{API}/procurement-records/page", headers=outsider.headers,
                               params=page())).json()  # fmt: skip
    assert theirs["total"] == 0


async def test_procurement_orders_group_lines_by_po(client: AsyncClient, factory: Factory) -> None:
    """One row per purchase order, its lines in SAP line order; a record without a PO number stands alone."""
    tag = uuid.uuid4().hex[:6]
    tenant = await factory.tenant()
    admin = await factory.user(tenant, ["tenant_admin"])
    pid, _ = await _project_with_line(client, admin.headers, tag)
    lines = [("8700001530", 20, 'WITH 1" NPT(F) SCREWED ENDS'), ("8700001530", 10, 'WITH 1/2" NPT(F) SCREWED END'),
             ("8700001529", 10, "Autodesk subscription")]  # fmt: skip
    for po, line, detail in lines:
        r = await client.post(f"{API}/procurement-records", headers=admin.headers, json={
            "project_id": pid, "vendor_name": f"Fluid Controls {tag}", "po_number": po,
            "po_date": "2024-08-01" if po.endswith("30") else "2024-07-30",
            "notes": f"Line {line}: Colour Flow Needle Valves · qty 10 NOS\n{detail}",
        })  # fmt: skip
        assert r.status_code == 201, r.text
    r = await client.post(f"{API}/procurement-records", headers=admin.headers,
                          json={"project_id": pid, "vendor_name": f"Hand entered {tag}"})  # fmt: skip
    assert r.status_code == 201, r.text

    got = (await client.get(f"{API}/procurement-records/orders", headers=admin.headers,
                            params={"project_id": pid})).json()  # fmt: skip
    assert (got["total"], got["total_lines"]) == (3, 4)
    first = got["items"][0]
    assert (first["po_number"], first["line_count"]) == ("8700001530", 2)
    assert [ln["notes"].split(":")[0] for ln in first["lines"]] == ["Line 10", "Line 20"]
    assert first["vendor_name"] == f"Fluid Controls {tag}"
    assert got["items"][1]["po_number"] == "8700001529"
    assert got["items"][2]["po_number"] == "" and got["items"][2]["line_count"] == 1

    one = (await client.get(f"{API}/procurement-records/orders", headers=admin.headers,
                            params={"project_id": pid, "q": "1/2"})).json()  # fmt: skip
    assert (one["total"], one["total_lines"]) == (1, 1) and one["items"][0]["lines"][0]["notes"].startswith(
        "Line 10"
    )
