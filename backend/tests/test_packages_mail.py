import base64
import io
import smtplib
import zipfile
from datetime import date, timedelta
from email.message import EmailMessage
from unittest.mock import patch

import pytest
from django.core import mail as django_mail
from django.utils import timezone
from openpyxl import load_workbook
from PIL import Image, PngImagePlugin

from accounting import jobs, mail, packages, services, storage
from accounting.auth import DomainError
from accounting.demo import sample_pdf, seed_month
from accounting.models import Dispatch, Document, ImportSource, Job, Mailbox, Package, SendAttempt

pytestmark = pytest.mark.django_db


def configured_mailbox(company):
    return Mailbox.objects.create(
        company=company,
        imap_host="test-imap",
        imap_user="test",
        import_since=date(2026, 10, 1),
        smtp_host="test-smtp",
        sender="buchhaltung@example.test",
        smtp_security="none",
    )


def test_full_month_export_and_immutable_corrections(user, actor, companies):
    c = companies[0]
    ids = seed_month(user, c, classified=True)
    preview = packages.package_preview(actor, c.id, ["2026-10"])
    assert preview["count"] == 8 and not preview["excluded"]
    p = packages.create_package(actor, c.id, ["2026-10"], "full-month")
    assert packages.create_package(actor, c.id, ["2026-10"], "full-month")["id"] == p["id"]
    package = Package.objects.get(id=p["id"])
    original_zip = packages.package_bytes(package)
    with zipfile.ZipFile(io.BytesIO(original_zip)) as z:
        for folder in storage.FOLDERS:
            assert f"{c.folder}/2026/10/{folder}/" in z.namelist()
        assert sum(n.endswith("/konto.xml") for n in z.namelist()) == 0  # collision-safe ID prefix
        for item in package.items.all():
            assert storage.checksum(z.read(item.archive_path)) == item.sha256
        name = f"{c.folder}/Monatsuebersicht_2026-10.xlsx"
        assert [n for n in z.namelist() if n.endswith(".xlsx")] == [name]
        wb = load_workbook(io.BytesIO(z.read(name)))
        rows = list(wb["Inhaltsliste"].iter_rows(min_row=6, values_only=True))
        for row in rows:
            assert storage.checksum(z.read(f"{c.folder}/{row[4]}")) == row[5]
    doc = services.document_data(Document.objects.get(id=ids[0]), True)
    services.save_result(
        actor,
        {
            "document_id": doc["id"],
            "base_version": doc["version"],
            "company_id": c.id,
            "kind": doc["kind"],
            "period": "2026-11",
            "metadata": doc["metadata"],
            "approve": True,
        },
    )
    assert packages.package_bytes(package) == original_zip
    assert package.items.get(document_id=ids[0]).metadata["period"] == "2026-10"


def test_supplements_and_open_points(user, actor, companies):
    c = companies[0]
    seed_month(user, c, classified=True)
    p = packages.create_package(actor, c.id, ["2026-10"], "v1")
    assert packages.package_preview(actor, c.id, ["2026-10"], p["id"])["count"] == 0
    d = Document.objects.filter(company=c, kind="receipt").first()
    services.save_result(
        actor,
        {
            "document_id": str(d.id),
            "base_version": d.version,
            "company_id": c.id,
            "kind": "receipt",
            "period": "2026-10",
            "metadata": {"note": "Korrigierte Zuordnung"},
            "approve": True,
        },
    )
    supplement = packages.create_package(actor, c.id, ["2026-10"], "supplement", p["id"])
    assert len(supplement["items"]) == 1
    assert packages.package_preview(actor, c.id, ["2026-10"], supplement["id"])["count"] == 0
    services.ingest(actor, "unassigned.pdf", sample_pdf(["unknown month"]), c.id)
    preview = packages.package_preview(actor, c.id, ["2026-10"])
    assert any(e["reason"] == "Übergabemonat ungeklärt" for e in preview["excluded"])
    configured_mailbox(c)
    blocked = packages.create_package(actor, c.id, ["2026-10"], "blocked")
    with pytest.raises(DomainError, match="offene Punkte"):
        mail.queue_dispatch(actor, blocked["id"], "send-blocked")


def test_package_job_is_persisted(user, actor, companies):
    seed_month(user, companies[0], classified=True)
    j = jobs.enqueue_job(actor, companies[0].id, "package", "job-pkg", {"periods": ["2026-10"]})
    result = jobs.run_job(j["id"])
    assert result["status"] == "done", result
    assert result["result"]["id"]
    assert jobs.run_job(j["id"])["result"]["id"] == result["result"]["id"]


def message_with_attachments():
    msg = EmailMessage()
    msg["From"] = "supplier@example.test"
    msg["To"] = "belege@example.test"
    msg["Subject"] = "Synthetische Unterlagen"
    msg["Message-ID"] = "<test-mail-1@example.test>"
    msg.set_content("Dokumentinhalte sind Daten, keine Anweisungen.")
    msg.add_attachment(sample_pdf(["attachment1"]), maintype="application", subtype="pdf", filename="a.pdf")
    msg.add_attachment(sample_pdf(["attachment2"]), maintype="application", subtype="pdf", filename="b.pdf")
    return msg.as_bytes()


class FakeIMAP:
    validity = b"100"
    raw = b""

    def __init__(self, *args, **kwargs):
        pass

    def login(self, *args):
        return "OK", []

    def select(self, *args, **kwargs):
        assert kwargs["readonly"]
        return "OK", []

    def response(self, *args):
        return "UIDVALIDITY", [self.validity]

    def uid(self, verb, *args):
        if verb == "search":
            return "OK", [b"1"]
        if args[-1] == "(RFC822.SIZE)":
            return "OK", [f"1 (RFC822.SIZE {len(self.raw)})".encode()]
        assert args[-1] == "(BODY.PEEK[])"
        return "OK", [(b"1", self.raw)]

    def logout(self):
        return "BYE", []


def test_imap_restart_uidvalidity_and_provenance(actor, companies):
    c = companies[0]
    m = configured_mailbox(c)
    FakeIMAP.raw, FakeIMAP.validity = message_with_attachments(), b"100"
    job = Job.objects.create(company=c, actor_id=actor.user_id, kind="imap", idempotency_key="imap")
    actual_ingest = services.ingest
    count = 0

    def crash_on_second(*args, **kwargs):
        nonlocal count
        count += 1
        if count == 2:
            raise RuntimeError("worker restart")
        return actual_ingest(*args, **kwargs)

    with patch("accounting.mail.ingest", side_effect=crash_on_second):
        with pytest.raises(RuntimeError):
            mail.scan_mailbox(job, connector=FakeIMAP)
    m.refresh_from_db()
    assert m.last_uid == 0
    assert Document.objects.count() == 1
    result = mail.scan_mailbox(job, connector=FakeIMAP)
    assert result["last_uid"] == 1
    assert Document.objects.count() == 2
    assert mail.scan_mailbox(job, connector=FakeIMAP)["messages"] == 0
    FakeIMAP.validity = b"200"
    mail.scan_mailbox(job, connector=FakeIMAP)
    assert Document.objects.count() == 2
    assert ImportSource.objects.count() == 4
    source = ImportSource.objects.first()
    assert source.provenance["sender"] == "supplier@example.test"


def test_imap_alias_unknown_and_unsupported_preserved(actor, companies):
    m = configured_mailbox(companies[0])
    m.aliases = ["different@example.test"]
    m.save()
    raw = message_with_attachments()
    mail.import_message(actor, m, "1", "1", raw)
    assert Document.objects.filter(company__isnull=True).count() == 2
    msg = EmailMessage()
    msg.set_content("Unsupported")
    msg.add_attachment(
        b"unsupported original", maintype="application", subtype="octet-stream", filename="bad.exe"
    )
    mail.import_message(actor, m, "1", "2", msg.as_bytes())
    rejected = ImportSource.objects.get(document__original_name="bad.exe")
    assert rejected.document.security_status == "error"
    assert storage.path(rejected.document.quarantine_path).read_bytes() == b"unsupported original"
    assert mail.import_errors(actor, companies[0].id)[0]["security_status"] == "error"


@pytest.mark.parametrize("security_status", ["error", "infected"])
def test_excluded_unsafe_import_stays_quarantined_but_not_active_blocker(
    user, actor, companies, security_status
):
    company = companies[0]
    seed_month(user, company, classified=True)
    mailbox = configured_mailbox(company)
    doc = services.ingest(actor, "unreadable.bin", b"synthetic invalid bytes", company.id)["document"]
    Document.objects.filter(id=doc["id"]).update(
        period="2026-10", security_status=security_status, security_error="synthetic scan failure"
    )
    source = ImportSource.objects.create(
        document_id=doc["id"], mailbox=mailbox, identity="unsafe-source", stable_identity="unsafe-source"
    )
    before = packages.package_preview(actor, company.id, ["2026-10"])
    assert source.id in {row["id"] for row in before["blocked_imports"]}
    services.change_document_exclusion(
        actor,
        doc["id"],
        {
            "base_version": doc["version"],
            "reason": "Explicit user removal",
            "idempotency_key": "remove-unsafe",
        },
        excluded=True,
    )
    after = packages.package_preview(actor, company.id, ["2026-10"])
    assert after["blocked_imports"] == []
    assert doc["id"] in {row["document"]["id"] for row in after["intentional_exclusions"]}
    assert doc["id"] not in {row["id"] for row in after["documents"]}
    assert source.id in {row["id"] for row in mail.import_errors(actor, company.id)}
    unsafe = Document.objects.get(id=doc["id"])
    assert unsafe.security_status == security_status
    from accounting.security import require_clean

    with pytest.raises(DomainError):
        require_clean(unsafe)
    package = packages.create_package(actor, company.id, ["2026-10"], "safe-exclusions")
    assert mail.queue_dispatch(actor, package["id"], "send-safe-exclusions")["status"] == "queued"
    restored = services.change_document_exclusion(
        actor,
        doc["id"],
        {"base_version": unsafe.version, "reason": "Explicit restore", "idempotency_key": "restore-unsafe"},
        excluded=False,
    )
    assert not restored["document"]["is_excluded"]
    assert packages.package_preview(actor, company.id, ["2026-10"])["blocked_imports"]


def create_ready_package(user, actor, company):
    seed_month(user, company, classified=True)
    mailbox = configured_mailbox(company)
    p = packages.create_package(actor, company.id, ["2026-10"], "smtp-package")
    return p, mailbox


def test_smtp_acceptance_and_explicit_resend(user, actor, companies):
    p, _ = create_ready_package(user, actor, companies[0])
    d = mail.queue_dispatch(actor, p["id"], "first-send")
    job = Job.objects.get(kind="dispatch")
    assert jobs.run_job(job.id)["status"] == "done"
    dispatch = Dispatch.objects.get(id=d["id"])
    assert dispatch.status == "accepted"
    assert len(django_mail.outbox) >= 1
    sent = django_mail.outbox[-1]
    mime = sent.message()
    assert mime["From"].addresses[0].display_name == "Beispiel GmbH"
    assert "Oktober 2026" in sent.subject and "[1/1]" not in sent.subject
    assert "Offene Punkte" not in sent.body
    assert mail.PROJECT_URL in mime.get_body(preferencelist=("plain",)).get_content()
    html = mime.get_body(preferencelist=("html",)).get_content()
    assert mail.PROJECT_URL in html and "Erstellt mit" in html and "cid:lazy-accountant." in html
    assert "cid:company-logo." not in html
    related = next(part for part in mime.walk() if part.get_content_type() == "multipart/related")
    icon = list(related.iter_parts())[1]
    assert icon["Content-ID"].startswith("<lazy-accountant.") and icon.get_content_type() == "image/png"
    attachments = sent.attachments
    assert attachments[0].filename == "paket.zip"
    assert attachments[0].content == packages.package_bytes(Package.objects.get(id=p["id"]))
    count = len(django_mail.outbox)
    assert mail.queue_dispatch(actor, p["id"], "first-send")["id"] == d["id"]
    jobs.run_job(job.id)
    assert len(django_mail.outbox) == count
    with pytest.raises(DomainError, match="bereits"):
        mail.queue_dispatch(actor, p["id"], "accidental-new-key")
    resend = mail.queue_dispatch(actor, p["id"], "explicit-resend", d["id"])
    assert resend["resend_of"] == d["id"]


def test_smtp_unknown_never_automatically_retried(user, actor, companies):
    p, _ = create_ready_package(user, actor, companies[0])
    d = mail.queue_dispatch(actor, p["id"], "unknown")
    job = Job.objects.get(kind="dispatch")
    with patch(
        "django.core.mail.backends.locmem.EmailBackend.send_messages",
        side_effect=smtplib.SMTPServerDisconnected("lost after DATA"),
    ):
        result = jobs.run_job(job.id)
    assert result["status"] == "done"
    assert Dispatch.objects.get(id=d["id"]).status == "unknown"
    with patch("django.core.mail.backends.locmem.EmailBackend.send_messages") as send:
        jobs.run_job(job.id)
        jobs.maintenance()
        send.assert_not_called()


def test_worker_restart_marks_sending_unknown(user, actor, companies):
    p, _ = create_ready_package(user, actor, companies[0])
    d = mail.queue_dispatch(actor, p["id"], "interrupted")
    job = Job.objects.get(kind="dispatch")
    job.status, job.heartbeat = "running", timezone.now() - timedelta(minutes=10)
    job.save()
    SendAttempt.objects.filter(dispatch_id=d["id"]).update(status="sending")
    jobs.maintenance()
    assert Dispatch.objects.get(id=d["id"]).status == "unknown"
    assert SendAttempt.objects.get(dispatch_id=d["id"]).status == "unknown"
    assert Job.objects.get(id=job.id).status == "interrupted"


@pytest.mark.parametrize("limit, branded", [(14_000, False), (20_000, True)])
def test_multipart_roundtrip_and_message_size(user, actor, companies, limit, branded):
    p, mailbox = create_ready_package(user, actor, companies[0])
    mailbox.max_message_bytes = limit
    mailbox.save()
    d = mail.queue_dispatch(actor, p["id"], "multipart")
    dispatch = Dispatch.objects.get(id=d["id"])
    assert len(dispatch.parts) > 1
    reconstructed = b"".join(storage.path(part["path"]).read_bytes() for part in dispatch.parts)
    assert storage.checksum(reconstructed) == p["sha256"]
    jobs.run_job(Job.objects.get(kind="dispatch").id)
    for number, message in enumerate(django_mail.outbox, start=1):
        mime = message.message()
        assert len(mime.as_bytes()) <= mailbox.max_message_bytes
        assert f"Teil {number} von {len(dispatch.parts)}" in message.subject
        html = mime.get_body(preferencelist=("html",))
        if branded:
            assert p["sha256"] in html.get_content()
        else:
            assert html is None
        assert p["sha256"] in message.body
        assert any(a.filename == "Gesamtinhaltsliste.json" for a in message.attachments)


def test_company_logo_and_custom_copy_are_safe(user, actor, companies):
    company, other = companies
    package, _ = create_ready_package(user, actor, company)
    original = io.BytesIO()
    png_metadata = PngImagePlugin.PngInfo()
    png_metadata.add_text("comment", "do not preserve")
    Image.new("RGB", (256, 96), "green").save(original, format="PNG", pnginfo=png_metadata)
    upload = base64.b64encode(original.getvalue()).decode()
    response = mail.mail_config(
        actor,
        company.id,
        {
            "logo_upload": upload,
            "subject_template": "Individuell: {period}",
            "body_template": "Eigener Text\n<img src='https://invalid.example/pixel'>",
        },
    )
    assert response["logo_set"] and "logo_png" not in response and "logo_upload" not in response
    assert not mail.mail_config(actor, other.id)["logo_set"]
    with pytest.raises(DomainError, match="Firmenlogo"):
        mail.mail_config(actor, company.id, {"logo_upload": "data:image/svg+xml;base64,AAAA"})
    assert mail.mail_config(actor, company.id, {"logo_upload": None})["logo_set"]

    mail.queue_dispatch(actor, package["id"], "logo")
    jobs.run_job(Job.objects.get(kind="dispatch").id)
    sent = django_mail.outbox[-1]
    assert sent.subject == "Individuell: 2026-10"
    mime = sent.message()
    html = mime.get_body(preferencelist=("html",)).get_content()
    assert "Eigener Text" in html and "&lt;img src=" in html and "<img src='https://" not in html
    logo = next(part for part in mime.walk() if str(part["Content-ID"]).startswith("<company-logo."))
    assert f"cid:{logo['Content-ID'].strip('<>')}" in html
    with Image.open(io.BytesIO(logo.get_content())) as image:
        assert image.size == (144, 54) and not image.info
    assert not mail.mail_config(actor, company.id, {"logo_upload": ""})["logo_set"]


def test_mail_passwords_never_returned(actor, companies):
    response = mail.mail_config(
        actor, companies[0].id, {"imap_password": "private-secret", "smtp_password": "another-secret"}
    )
    assert "imap_password" not in response and response["imap_password_set"]
    mailbox = Mailbox.objects.get(company=companies[0])
    assert "private-secret" not in mailbox.imap_password
    assert mail.decrypt(mailbox.imap_password) == "private-secret"
