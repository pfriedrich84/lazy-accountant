import asyncio
import re
import socket
import threading
import time
from pathlib import Path
from unittest.mock import patch

import httpx2
import pytest
import uvicorn
from asgiref.sync import sync_to_async
from mcp import Client
from mcp.client.streamable_http import streamable_http_client

from accounting import jobs, storage
from accounting.auth import issue_token
from accounting.demo import sample_camt, sample_image, sample_pdf
from accounting.models import Account, Category, Document, Job, Mailbox, Membership


@pytest.fixture(scope="module")
def mcp_url(django_db_setup):
    from config.asgi import application

    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    server = uvicorn.Server(uvicorn.Config(application, log_level="error", lifespan="on"))
    thread = threading.Thread(target=server.run, kwargs={"sockets": [sock]}, daemon=True)
    thread.start()
    deadline = time.monotonic() + 10
    while not server.started and thread.is_alive() and time.monotonic() < deadline:
        time.sleep(0.02)
    assert server.started
    yield f"http://127.0.0.1:{port}"
    server.should_exit = True
    thread.join(timeout=10)
    assert not thread.is_alive()


@pytest.mark.django_db(transaction=True)
def test_category_creation_requires_company_admin_and_reuses_same_name(mcp_url, actor, companies):
    company, other = companies[:2]
    admin = issue_token(actor, "category-admin", [company.id], ["read", "admin"])["token"]
    process = issue_token(actor, "category-process", [company.id], ["read", "process"])["token"]
    args = {"company_id": company.id, "name": "  Software & Abos  "}

    async def scenario():
        async with httpx2.AsyncClient(headers={"Authorization": "Bearer " + process}) as http:
            async with Client(streamable_http_client(mcp_url + "/mcp/", http_client=http)) as client:
                assert (await client.call_tool("create_category", args)).is_error
            denied = await http.post(
                mcp_url + f"/api/companies/{company.id}/categories/", json={"name": args["name"]}
            )
            assert denied.status_code == 404
        async with httpx2.AsyncClient(headers={"Authorization": "Bearer " + admin}) as http:
            async with Client(streamable_http_client(mcp_url + "/mcp/", http_client=http)) as client:
                tools = await client.list_tools()
                assert "create_category" in {tool.name for tool in tools.tools}
                assert (await client.call_tool("create_category", {**args, "company_id": other.id})).is_error
                for invalid in ("   ", "a" * 101, "bad\x00name"):
                    assert (await client.call_tool("create_category", {**args, "name": invalid})).is_error
                created = await client.call_tool("create_category", args)
                assert not created.is_error, created
                data = created.structured_content
                assert data["name"] == "Software & Abos" and data["created"] is True
                again = await client.call_tool("create_category", {**args, "name": data["name"]})
                assert not again.is_error and again.structured_content == {**data, "created": False}
                result = await client.call_tool("list_assignments", {"company_id": company.id})
                assert {"id": data["id"], "name": data["name"]} in result.structured_content["categories"]
                rest = await http.post(
                    mcp_url + f"/api/companies/{company.id}/categories/", json={"name": data["name"]}
                )
                assert rest.status_code == 200 and rest.json()["id"] == data["id"]
                await Membership.objects.filter(user_id=actor.user_id, company=company).aupdate(
                    can_admin=False
                )
                denied = await client.call_tool("create_category", {**args, "name": "Nicht angelegt"})
                assert denied.is_error

    asyncio.run(scenario())
    assert Category.objects.filter(company=company, name="Software & Abos").count() == 1
    assert not Category.objects.filter(company=other, name="Software & Abos").exists()


@pytest.mark.django_db(transaction=True)
def test_removal_over_real_mcp_and_rest(mcp_url, actor, companies):
    from accounting import packages

    company = companies[0]
    package = packages.create_package(actor, company.id, ["2026-10"], "synthetic-empty")
    token = issue_token(actor, "remove", [company.id], ["read", "process"])["token"]
    readonly = issue_token(actor, "readonly", [company.id], ["read"])["token"]
    args = dict(
        company_id=company.id,
        package_id=package["id"],
        expected_version=package["version"],
        reason="Explicit synthetic removal",
        idempotency_key="remove",
    )

    async def scenario():
        async with httpx2.AsyncClient(headers={"Authorization": "Bearer " + token}) as http:
            async with Client(streamable_http_client(mcp_url + "/mcp/", http_client=http)) as client:

                async def call(name, arguments):
                    response = await client.call_tool(name, arguments)
                    assert not response.is_error, response
                    data = response.structured_content
                    return data["result"] if data and set(data) == {"result"} else data

                tools = await client.list_tools()
                schema = next(tool.input_schema for tool in tools.tools if tool.name == "remove_package")
                assert set(args) <= set(schema["required"])
                preview = await call(
                    "preview_package_removal", {"company_id": company.id, "package_id": package["id"]}
                )
                assert preview["can_remove"]
                assert (await call("remove_package", args))["status"] == "completed"
                body = {key: value for key, value in args.items() if key != "package_id"}
                response = await http.post(mcp_url + f"/api/packages/{package['id']}/remove/", json=body)
                assert response.status_code == 200 and response.json()["status"] == "completed"
                assert await call("list_packages", {"company_id": company.id}) == []
                detail = await call("get_package", {"package_id": package["id"]})
                assert detail["removed"] and "download_url" not in detail
                assert (
                    await http.get(mcp_url + f"/api/packages/{package['id']}/download/")
                ).status_code == 410
                assert (await client.call_tool("remove_package", {**args, "reason": "different"})).is_error
        async with httpx2.AsyncClient(headers={"Authorization": "Bearer " + readonly}) as http:
            async with Client(streamable_http_client(mcp_url + "/mcp/", http_client=http)) as client:
                assert (await client.call_tool("remove_package", args)).is_error

    asyncio.run(scenario())


@pytest.mark.django_db(transaction=True)
def test_real_streamable_http_month_and_skill_contract(mcp_url, actor, companies):
    company = companies[0]
    token = issue_token(actor, "mcp-test", [company.id], ["read", "process", "inbox"])["token"]
    readonly = issue_token(actor, "mcp-readonly", [company.id], ["read"])["token"]
    accounts = {a.kind: a.id for a in Account.objects.filter(company=company)}
    identifiers = []

    async def scenario():
        async with httpx2.AsyncClient(headers={"Authorization": "Bearer " + token}, timeout=30) as http:
            assert (await http.get(mcp_url + "/mcp/", headers={"Host": "evil.example"})).status_code in {
                400,
                403,
                421,
            }
            async with Client(streamable_http_client(mcp_url + "/mcp/", http_client=http)) as client:
                tools = await client.list_tools()
                names = {t.name for t in tools.tools}
                for skill in Path("skills").glob("*/SKILL.md"):
                    text = skill.read_text()
                    invoked = set(re.findall(r"`([a-z][a-z_]+)\(", text))
                    assert invoked <= names, (skill, invoked - names)
                schema = next(t.input_schema for t in tools.tools if t.name == "save_document_result")
                assert "result" in schema["properties"]

                async def call(name, arguments):
                    response = await client.call_tool(name, arguments)
                    assert not response.is_error, response
                    data = response.structured_content
                    return data["result"] if data and set(data) == {"result"} else data

                assigned = await call("list_assignments", {"company_id": company.id})
                assert len(assigned["accounts"]) == 2
                run = await call(
                    "start_agent_run",
                    {"company_id": company.id, "period": "2026-10", "idempotency_key": "mcp-month"},
                )
                fixtures = [
                    "outgoing_invoice",
                    "incoming_invoice",
                    "incoming_credit",
                    "bank_camt",
                    "bank_pdf",
                    "security_pdf",
                    "receipt",
                ]
                for index, kind in enumerate(fixtures):
                    data = (
                        sample_camt()
                        if kind == "bank_camt"
                        else sample_image()
                        if kind == "receipt"
                        else sample_pdf(["MCP synthetic", kind, "EUR 120.00"])
                    )
                    filename = kind + (
                        ".xml" if kind == "bank_camt" else ".png" if kind == "receipt" else ".pdf"
                    )
                    ticket = await call(
                        "prepare_upload",
                        {
                            "filename": filename,
                            "size": len(data),
                            "sha256": storage.checksum(data),
                            "company_id": company.id,
                        },
                    )
                    r = await http.put(
                        mcp_url + ticket["url"],
                        content=data,
                        headers={"Content-Type": "application/octet-stream"},
                    )
                    assert r.status_code == 200, r.text
                    doc = await call("complete_upload", {"upload_id": ticket["upload_id"]})
                    assert (await call("complete_upload", {"upload_id": ticket["upload_id"]}))["id"] == doc[
                        "id"
                    ]
                    identifiers.append(doc["id"])
                    await call(
                        "claim_document",
                        {"document_id": doc["id"], "run_id": run["id"], "base_version": doc["version"]},
                    )
                    readable = await call("read_document", {"document_id": doc["id"]})
                    if kind == "bank_camt":
                        assert readable["structured"]["statements"][0]["entries"][0]["amount"] == "120.00"
                    elif kind == "receipt":
                        response = await client.call_tool("read_page_image", {"document_id": doc["id"]})
                        assert not response.is_error
                        assert any(c.type == "image" for c in response.content)
                    else:
                        assert "MCP synthetic" in readable["text"]
                    access = await call("get_file_access", {"document_id": doc["id"]})
                    original = await http.get(mcp_url + access["original_url"])
                    assert original.content == data
                    bank = kind in {"bank_camt", "bank_pdf", "security_pdf"}
                    metadata = (
                        {"period_start": "2026-10-01", "period_end": "2026-10-28"}
                        if bank
                        else {}
                        if kind == "receipt"
                        else {
                            "issuer": "Lieferant",
                            "recipient": company.name,
                            "number": f"MCP-{index}",
                            "date": "2026-10-15",
                            "net": "100.00",
                            "tax": "20.00",
                            "gross": "120.00",
                            "currency": "EUR",
                        }
                    )
                    result = {
                        "document_id": doc["id"],
                        "base_version": doc["version"],
                        "company_id": company.id,
                        "kind": kind,
                        "period": "2026-10",
                        "metadata": metadata,
                        "category_id": assigned["categories"][0]["id"] if index == 0 else None,
                        "account_id": accounts["depot" if kind == "security_pdf" else "bank"]
                        if bank
                        else None,
                        "approve": True,
                    }
                    saved = await call("save_document_result", {"result": result, "run_id": run["id"]})
                    assert saved["status"] == "ready"
                    conflict = await client.call_tool(
                        "save_document_result", {"result": result, "run_id": run["id"]}
                    )
                    assert conflict.is_error
                # Names use the same versioned service as REST; manual overrides survive backfill.
                doc = await call("get_document", {"document_id": identifiers[1]})
                assert doc["name_source"] == "generated" and doc["proposed_name"] == doc["effective_name"]
                renamed = await call(
                    "set_document_name",
                    {
                        "document_id": doc["id"],
                        "base_version": doc["version"],
                        "name": "MCP Übergabe.pdf",
                    },
                )
                assert renamed["status"] == "ready" and renamed["original_name"] == doc["original_name"]
                conflict = await client.call_tool(
                    "set_document_name",
                    {
                        "document_id": doc["id"],
                        "base_version": doc["version"],
                        "name": "Stale.pdf",
                    },
                )
                assert conflict.is_error
                names_preview = await call("preview_document_names", {"document_ids": [doc["id"]]})
                assert (
                    names_preview[0]["manual_protected"]
                    and names_preview[0]["new_name"] == "MCP Übergabe.pdf"
                )
                backfilled = await call(
                    "backfill_document_names",
                    {
                        "entries": [
                            {
                                "document_id": doc["id"],
                                "base_version": renamed["version"],
                            }
                        ]
                    },
                )
                assert backfilled[0]["effective_name"] == "MCP Übergabe.pdf"
                assert backfilled[0]["version"] == renamed["version"]
                # Paginates the complete month without skipping any UUID, including during repeat runs.
                cursor, found = None, []
                while True:
                    page = await call(
                        "list_documents",
                        {
                            "company_id": company.id,
                            "period": "2026-10",
                            "status": None,
                            "limit": 2,
                            "cursor": cursor,
                        },
                    )
                    found.extend(d["id"] for d in page["results"])
                    cursor = page["next_cursor"]
                    if not cursor:
                        break
                assert set(found) == set(identifiers)
                assert (await call("list_documents", {"company_id": company.id, "status": "open"}))[
                    "total"
                ] == 0
                folders = await call("list_month_folders", {"company_id": company.id, "period": "2026-10"})
                assert {f["name"] for f in folders["folders"]} == set(storage.FOLDERS)
                preview = await call("preview_package", {"company_id": company.id, "periods": ["2026-10"]})
                assert preview["count"] == 7 and not preview["excluded"]
                package_job = await call(
                    "create_package",
                    {"company_id": company.id, "periods": ["2026-10"], "idempotency_key": "mcp-package"},
                )

                def run_and_close():
                    from django.db import connections

                    try:
                        return jobs.run_job(package_job["id"])
                    finally:
                        connections.close_all()

                await sync_to_async(run_and_close)()
                completed = await call("get_job", {"job_id": package_job["id"]})
                assert completed["status"] == "done", completed
                package = await call("get_package", {"package_id": completed["result"]["id"]})
                archive = await http.get(mcp_url + package["download_url"])
                assert storage.checksum(archive.content) == package["sha256"]
                again = await call(
                    "create_package",
                    {"company_id": company.id, "periods": ["2026-10"], "idempotency_key": "mcp-package"},
                )
                assert again["id"] == package_job["id"]
                await call(
                    "report_agent_run",
                    {"job_id": run["id"], "result": {"package_id": package["id"], "documents": identifiers}},
                )
                assert (await call("get_job", {"job_id": run["id"]}))["status"] == "done"
                # Proposal-only reporting needs process, not admin; it must not
                # create categories or recategorize already approved documents.
                assert not assigned["permissions"]["admin"]
                before = {id: await call("get_document", {"document_id": id}) for id in identifiers}
                category_run = await call(
                    "start_agent_run",
                    {"company_id": company.id, "period": "2026-10", "idempotency_key": "category-analysis"},
                )
                suggestions = [
                    {
                        "company_id": company.id,
                        "name": "Synthetische Testbelege",
                        "existing_category_id": None,
                        "reason": "Die gelesenen Beispieldokumente enthalten die Kennzeichnung MCP synthetic.",
                        "document_ids": identifiers[:2],
                    }
                ]
                report = {
                    "analysis_only": True,
                    "documents": identifiers,
                    "category_suggestions": suggestions,
                }
                await call(
                    "report_agent_run", {"job_id": category_run["id"], "status": "running", "result": report}
                )
                progress = await call("get_job", {"job_id": category_run["id"]})
                assert progress["result"] == report
                await call(
                    "report_agent_run",
                    {"job_id": category_run["id"], "status": "done", "result": progress["result"]},
                )
                finished = await call("get_job", {"job_id": category_run["id"]})
                assert finished["status"] == "done" and finished["result"] == report
                assert (await call("list_assignments", {"company_id": company.id}))["categories"] == assigned[
                    "categories"
                ]
                for id in identifiers:
                    after = await call("get_document", {"document_id": id})
                    assert after == before[id]
                assert before[identifiers[0]]["category_id"] == assigned["categories"][0]["id"]
                assert (await call("get_package", {"package_id": package["id"]}))["sha256"] == package[
                    "sha256"
                ]
                # Token has no permission on the other company or on SMTP.
                forbidden = await client.call_tool("list_assignments", {"company_id": companies[1].id})
                assert forbidden.is_error
                forbidden = await client.call_tool(
                    "send_package", {"package_id": package["id"], "idempotency_key": "no-send-right"}
                )
                assert forbidden.is_error
        async with httpx2.AsyncClient() as http:
            assert (await http.get(mcp_url + "/mcp/")).status_code == 401
        async with httpx2.AsyncClient(headers={"Authorization": "Bearer " + readonly}) as http:
            async with Client(streamable_http_client(mcp_url + "/mcp/", http_client=http)) as client:
                denied = await client.call_tool(
                    "prepare_upload",
                    {"filename": "x.pdf", "size": 1, "sha256": "a" * 64, "company_id": company.id},
                )
                assert denied.is_error
                preview = await client.call_tool("preview_document_names", {"document_ids": [identifiers[1]]})
                assert not preview.is_error
                denied = await client.call_tool(
                    "set_document_name",
                    {
                        "document_id": identifiers[1],
                        "base_version": 3,
                        "name": "Forbidden.pdf",
                    },
                )
                assert denied.is_error
                denied = await client.call_tool(
                    "backfill_document_names",
                    {
                        "entries": [
                            {
                                "document_id": identifiers[1],
                                "base_version": 3,
                            }
                        ]
                    },
                )
                assert denied.is_error

    with patch("accounting.jobs._publish"):
        asyncio.run(scenario())
    assert Document.objects.count() == 7


@pytest.mark.django_db(transaction=True)
def test_explicit_mcp_imap_works_with_checkbox_off_but_requires_process_scope(mcp_url, actor, companies):
    company = companies[0]
    mailbox = Mailbox.objects.create(company=company, enabled=False)
    token = issue_token(actor, "manual-imap", [company.id], ["read", "process"])["token"]
    readonly = issue_token(actor, "no-imap", [company.id], ["read"])["token"]

    async def scenario():
        async with httpx2.AsyncClient(headers={"Authorization": "Bearer " + token}) as http:
            async with Client(streamable_http_client(mcp_url + "/mcp/", http_client=http)) as client:
                response = await client.call_tool(
                    "start_imap_import", {"company_id": company.id, "idempotency_key": "explicit-mcp"}
                )
                assert not response.is_error
                job_id = response.structured_content["id"]
                result = await sync_to_async(jobs.run_job)(job_id)
                assert result["status"] == "done" and result["result"]["messages"] == 0
                await sync_to_async(Job.objects.filter(id=job_id).update)(status="failed")
                response = await client.call_tool("resume_job", {"job_id": job_id})
                assert not response.is_error
                result = await sync_to_async(jobs.run_job)(job_id)
                assert result["status"] == "done"
        async with httpx2.AsyncClient(headers={"Authorization": "Bearer " + readonly}) as http:
            async with Client(streamable_http_client(mcp_url + "/mcp/", http_client=http)) as client:
                denied = await client.call_tool(
                    "start_imap_import", {"company_id": company.id, "idempotency_key": "forbidden-mcp"}
                )
                assert denied.is_error

    with (
        patch("accounting.jobs._publish"),
        patch("accounting.mail.scan_mailbox", return_value={"messages": 0, "remaining": 0}) as scan,
    ):
        asyncio.run(scenario())
    assert scan.call_count == 2 and Job.objects.filter(kind="imap").count() == 1
    mailbox.refresh_from_db()
    assert not mailbox.enabled


@pytest.mark.django_db(transaction=True)
def test_bank_reconciliation_over_real_mcp(mcp_url, actor, companies):
    from accounting.models import BankTransaction, PaymentAllocation
    from test_reconciliation import invoice, statement

    company = companies[0]
    inv = invoice(actor, company)
    doc = statement(actor, company)
    token = issue_token(actor, "bank", [company.id], ["read", "process"])["token"]
    admin_token = issue_token(actor, "bank-admin", [company.id], ["read", "admin"])["token"]
    readonly = issue_token(actor, "read", [company.id], ["read"])["token"]

    async def scenario():
        async with httpx2.AsyncClient(headers={"Authorization": "Bearer " + token}) as http:
            async with Client(streamable_http_client(mcp_url + "/mcp/", http_client=http)) as client:

                async def call(name, arguments):
                    response = await client.call_tool(name, arguments)
                    assert not response.is_error, response
                    value = response.structured_content
                    return value["result"] if value and set(value) == {"result"} else value

                result = await call(
                    "reconcile_bank_document",
                    {
                        "request": {
                            "document_id": doc["id"],
                            "base_version": doc["version"],
                            "auto_confirm": False,
                            "idempotency_key": "mcp-normalize",
                        }
                    },
                )
                txid = result["transaction_ids"][0]
                rows = await call("list_bank_transactions", {"company_id": company.id})
                tx = rows["items"][0]
                assert tx["id"] == txid
                policy = await call("get_bank_automation_policy", {"company_id": company.id})
                assert policy["enabled"] and policy["version"] == 0
                overview = await call(
                    "get_bank_account_coverage", {"company_id": company.id, "period": "2026-10"}
                )
                assert overview["items"][0]["coverage"]["effective_state"] == "confirmed"
                coverage = await call(
                    "set_bank_month_coverage",
                    {
                        "request": {
                            "company_id": company.id,
                            "account_id": doc["account_id"],
                            "period": "2026-10",
                            "expected_version": 0,
                            "state": "confirmed",
                            "document_ids": [doc["id"]],
                            "document_versions": {doc["id"]: doc["version"]},
                            "reason": "Originalmonat geprüft",
                            "idempotency_key": "mcp-coverage",
                        }
                    },
                )
                assert coverage["version"] == 1
                denied_policy = await client.call_tool(
                    "set_bank_automation_policy",
                    {
                        "request": {
                            "company_id": company.id,
                            "expected_version": 0,
                            "enabled": False,
                            "reason": "Adminrecht erforderlich",
                            "idempotency_key": "policy-denied",
                        }
                    },
                )
                assert denied_policy.is_error
                await call(
                    "confirm_payment_allocation",
                    {
                        "request": {
                            "transaction_id": txid,
                            "document_id": inv["id"],
                            "amount": "40.00",
                            "bank_version": tx["version"],
                            "document_version": inv["version"],
                            "reason": "Originalquelle manuell geprüft",
                            "idempotency_key": "mcp-allocate",
                        }
                    },
                )
                status = await call(
                    "get_invoice_payment_status", {"document_id": inv["id"], "as_of": "2026-10-21"}
                )
                assert status["status"] == "partially_paid" and status["overdue"]
                filtered = await call(
                    "list_invoice_payment_statuses",
                    {
                        "company_id": company.id,
                        "state": "overdue",
                        "as_of": "2026-10-21",
                        "search": "INV-001",
                        "limit": 1,
                    },
                )
                assert filtered["items"][0]["document_id"] == inv["id"]
                assert filtered["as_of"] == "2026-10-21"
                assert not (
                    await call("list_bank_transactions", {"company_id": company.id, "state": "pending"})
                )["items"]
                invalid = await client.call_tool(
                    "list_invoice_payment_statuses", {"company_id": company.id, "state": "invented"}
                )
                assert invalid.is_error and "400" in str(invalid)
                assert status["allocations"][0]["evidence"]["document_version"] == inv["version"]
                for source in (inv, doc):
                    denied = await client.call_tool(
                        "exclude_document",
                        {
                            "document_id": source["id"],
                            "base_version": source["version"],
                            "reason": "Finanzreferenz darf nicht verschwinden",
                            "idempotency_key": "exclude-financial-" + source["id"],
                        },
                    )
                    assert denied.is_error
                    assert "Korrekturworkflow" in str(denied)
                await call(
                    "reverse_payment_allocation",
                    {
                        "request": {
                            "allocation_id": status["allocations"][0]["id"],
                            "bank_version": 2,
                            "reason": "Rückbuchung im Original geprüft",
                            "idempotency_key": "mcp-reverse",
                        }
                    },
                )
        async with httpx2.AsyncClient(headers={"Authorization": "Bearer " + readonly}) as http:
            async with Client(streamable_http_client(mcp_url + "/mcp/", http_client=http)) as client:
                denied = await client.call_tool(
                    "reconcile_bank_document",
                    {
                        "request": {
                            "document_id": doc["id"],
                            "base_version": doc["version"],
                            "idempotency_key": "denied",
                        }
                    },
                )
                assert denied.is_error

        async with httpx2.AsyncClient(headers={"Authorization": "Bearer " + admin_token}) as http:
            async with Client(streamable_http_client(mcp_url + "/mcp/", http_client=http)) as client:
                policy = await client.call_tool(
                    "set_bank_automation_policy",
                    {
                        "request": {
                            "company_id": company.id,
                            "expected_version": 0,
                            "enabled": False,
                            "reason": "Explizit deaktiviert",
                            "idempotency_key": "mcp-policy",
                        }
                    },
                )
                assert not policy.is_error

    asyncio.run(scenario())
    assert BankTransaction.objects.count() == 1
    assert PaymentAllocation.objects.get().reversed_at


@pytest.mark.django_db(transaction=True)
def test_real_mcp_exclusion_restore_and_rest_share_contract(mcp_url, actor, companies):
    from accounting import services

    company = companies[0]
    doc = services.ingest(actor, "image001.png", sample_image(), company.id)["document"]
    token = issue_token(actor, "exclusions", [company.id], ["read", "process"])["token"]
    readonly = issue_token(actor, "readonly", [company.id], ["read"])["token"]
    arguments = {
        "document_id": doc["id"],
        "base_version": 1,
        "reason": "Sichtbar reine Signaturgrafik",
        "idempotency_key": "exclude-http",
    }

    async def scenario():
        async with httpx2.AsyncClient(headers={"Authorization": "Bearer " + token}) as http:
            async with Client(streamable_http_client(mcp_url + "/mcp/", http_client=http)) as client:

                async def call(name, args):
                    response = await client.call_tool(name, args)
                    assert not response.is_error, response
                    data = response.structured_content
                    return data["result"] if data and set(data) == {"result"} else data

                excluded = await call("exclude_document", arguments)
                assert excluded["changed"] and excluded["document"]["is_excluded"]
                assert await call("exclude_document", arguments) == excluded
                assert (await call("list_documents", {"company_id": company.id}))["total"] == 0
                listing = await call("list_documents", {"company_id": company.id, "exclusion": "excluded"})
                assert listing["total"] == 1
                detail = await call("get_document", {"document_id": doc["id"]})
                assert detail["exclusion_reason"] == arguments["reason"]
                assert (
                    await http.get(mcp_url + f"/api/documents/{doc['id']}/original/")
                ).content == sample_image()
                # REST rejects stale versions, then restores the same MCP-created exclusion.
                body = {
                    "base_version": 1,
                    "reason": "Restore through REST",
                    "idempotency_key": "restore-http",
                }
                url = mcp_url + f"/api/documents/{doc['id']}/restore/"
                assert (await http.post(url, json=body)).status_code == 409
                body["base_version"] = detail["version"]
                response = await http.post(url, json=body)
                assert response.status_code == 200 and not response.json()["document"]["is_excluded"]
                # An old exclusion retry must never undo the restore.
                assert await call("exclude_document", arguments) == excluded
                assert not (await call("get_document", {"document_id": doc["id"]}))["is_excluded"]
                noop = await call(
                    "restore_document",
                    {
                        "document_id": doc["id"],
                        "base_version": 3,
                        "reason": "Already restored",
                        "idempotency_key": "restore-noop",
                    },
                )
                assert not noop["changed"]
                for invalid in ({"reason": "  "}, {"base_version": True}, {"base_version": "1"}):
                    denied = await client.call_tool("exclude_document", {**arguments, **invalid})
                    assert denied.is_error
        async with httpx2.AsyncClient(headers={"Authorization": "Bearer " + readonly}) as http:
            async with Client(streamable_http_client(mcp_url + "/mcp/", http_client=http)) as client:
                assert (await client.call_tool("exclude_document", arguments)).is_error

    asyncio.run(scenario())
    assert Document.objects.get(id=doc["id"]).revisions.count() == 3


@pytest.mark.django_db(transaction=True)
def test_identity_resolution_real_mcp_preserves_sources_and_scopes(mcp_url, actor, companies):
    from test_bank_identity import pair
    from accounting.models import BankIdentityResolution, BankTransactionSource

    _, _, duplicate_id, canonical_id = pair(actor, companies[0])
    token = issue_token(actor, "identity", [companies[0].id], ["read", "process"])["token"]
    readonly = issue_token(actor, "identity-readonly", [companies[0].id], ["read"])["token"]

    async def scenario():
        async with httpx2.AsyncClient(headers={"Authorization": "Bearer " + token}) as http:
            async with Client(streamable_http_client(mcp_url + "/mcp/", http_client=http)) as client:

                async def call(name, arguments):
                    response = await client.call_tool(name, arguments)
                    assert not response.is_error, response
                    value = response.structured_content
                    return value["result"] if value and set(value) == {"result"} else value

                candidates = await call("get_bank_identity_candidates", {"duplicate_id": duplicate_id})
                assert candidates["items"][0]["canonical_id"] == canonical_id
                preview = await call(
                    "preview_bank_identity_merge",
                    {"duplicate_id": duplicate_id, "canonical_id": canonical_id},
                )
                payload = {
                    k: preview[k]
                    for k in [
                        "duplicate_id",
                        "canonical_id",
                        "duplicate_version",
                        "canonical_version",
                        "document_versions",
                    ]
                }
                payload.update(reason="Originale explizit geprüft", idempotency_key="mcp-identity-merge")
                async with httpx2.AsyncClient(headers={"Authorization": "Bearer " + readonly}) as read_http:
                    async with Client(
                        streamable_http_client(mcp_url + "/mcp/", http_client=read_http)
                    ) as read_client:
                        assert (
                            await read_client.call_tool(
                                "merge_bank_transaction_identity", {"request": payload}
                            )
                        ).is_error
                merged = await call("merge_bank_transaction_identity", {"request": payload})
                assert await call("merge_bank_transaction_identity", {"request": payload}) == merged
                assert merged["payment_effect"] == "none"
                await call(
                    "dispute_bank_transaction_identity",
                    {
                        "request": {
                            "duplicate_id": duplicate_id,
                            "duplicate_version": merged["duplicate_version"],
                            "canonical_version": merged["canonical_version"],
                            "reason": "Bezug nachträglich zur Prüfung",
                            "idempotency_key": "mcp-identity-dispute",
                        }
                    },
                )
                history = await call("get_bank_identity_history", {"transaction_id": canonical_id})
                assert len(history["items"]) == 2

    asyncio.run(scenario())
    assert BankIdentityResolution.objects.get().disputed_at
    assert BankTransactionSource.objects.count() == 2
