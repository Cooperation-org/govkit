"""Pre-incorporation agreements and payment requests: who sees what, and what waits for what."""

import base64
import io
import json
from datetime import date

import pytest
from cryptography.fernet import Fernet
from django.db import connection
from django.test import Client
from django.urls import reverse
from PIL import Image

from apps.captable import agreements
from apps.captable.models import Agreement, AgreementPayment, CapTableEvent, Payee
from apps.orgs.models import MembershipRole


def _png():
    out = io.BytesIO()
    Image.new("RGBA", (60, 20), (20, 30, 60, 255)).save(out, "PNG")
    return out.getvalue()


PNG = "data:image/png;base64," + base64.b64encode(_png()).decode()
TERMS = {
    "investor_name": "Ada <Investor>",
    "investor_email": "ada@example.com",
    "promoter_name": "Pat Promoter",
    "purchase_amount": "$1,000",
    "valuation_cap": "2,000,000",
}
PAYEE = {
    "name": "Payee & Co.",
    "tax_id": "00-0000000",
    "address": "1 Main St\nTown",
    "ach": "ABA 999888777\nAccount 000111222",
    "zelle": "+15550100",
}


@pytest.fixture(autouse=True)
def _key(settings):
    settings.GOVKIT_SECRET_KEY = Fernet.generate_key().decode()


@pytest.fixture
def org(org_factory, user_factory, membership_factory, client):
    org = org_factory(slug="venture", display_name="Venture")
    user = user_factory(email="admin@example.com")
    membership_factory(org=org, user=user, role=MembershipRole.ADMIN)
    client.force_login(user)
    return org


def _url(name, org, a, **kw):
    return reverse(f"captable:{name}", kwargs={"org_slug": org.slug, "pk": a.pk, **kw})


def _filled(org):
    a = agreements.create(org)
    agreements.update_payee(a.paid_to, PAYEE)
    return agreements.update(a, TERMS)


def _sign(client, url, a, **extra):
    a.refresh_from_db()
    sha = agreements.sha256(agreements.current_text(a))
    return client.post(url, {"drawn": PNG, "sha": sha, **extra})


def _promoter(a, name="promoter"):
    a.refresh_from_db()
    return reverse(f"agreement:{name}", args=[a.pk, agreements.promoter_key(a)])


def _public(name, a):
    return reverse(f"agreement:{name}", args=[a.token])


@pytest.mark.django_db
def test_from_draft_to_signed_by_two_links(org, client):
    assert client.post(reverse("captable:add_agreement", args=[org.slug])).status_code == 302
    a = Agreement.objects.get()
    save = _url("save_agreement", org, a)
    assert Client().get(_public("read", a)).status_code == 404, "blanks keep a link shut"
    assert Client().get(_promoter(a)).status_code == 404

    client.post(_url("save_payee", org, a.paid_to), PAYEE)
    saved = client.post(save, TERMS).json()
    assert saved["missing"] == [] and saved["request_missing"] == []
    assert "0.05% of the Company Capitalization" in saved["doc_html"]
    assert "Ada &lt;Investor&gt;" in saved["doc_html"]
    assert "by ACH transfer or Zelle to Payee &amp; Co.," in saved["doc_html"]

    page = client.get(_url("agreement", org, a)).content.decode()
    for link in (_public("read", a), _promoter(a)):
        assert link in page and link in saved["signers_html"], "an admin can send each link"
    theirs = Client().get(_promoter(a)).content.decode()
    assert "Signature of Pat Promoter" in theirs
    assert a.token not in theirs, "one signer's page never holds the other's link"
    page = Client().get(_public("read", a)).content.decode()
    assert "Signature of Ada &lt;Investor&gt;" in page and "000111222" not in page

    assert _sign(Client(), _promoter(a), a).url == _promoter(a)
    done = Client().get(_promoter(a)).content.decode()
    assert "Signature of Pat Promoter</label>" not in done and "data:image/png" in done
    assert client.post(save, {"investor_name": "Other"}).status_code == 400
    assert _sign(Client(), _public("read", a), a, address="1 Main St").url == _public("read", a)
    a.refresh_from_db()
    assert {s.text_sha256 for s in a.signatures.all()} == {agreements.sha256(a.text)}
    client.post(_url("unsign_agreement", org, a))
    assert a.signatures.count() == 2, "a completed agreement stays signed"
    for url in (_public("pdf", a), _promoter(a, "promoter_pdf")):
        pdf = Client().get(url)
        assert pdf["Content-Type"] == "application/pdf" and pdf.content.startswith(b"%PDF")


@pytest.mark.django_db
def test_the_investor_can_sign_first(org, client):
    a = _filled(org)
    assert _sign(Client(), _public("read", a), a).status_code == 302
    client.post(_url("unsign_agreement", org, a))
    assert client.post(_url("save_agreement", org, a), TERMS).status_code == 400
    assert _sign(Client(), _promoter(a), a).status_code == 302
    a.refresh_from_db()
    assert agreements.is_complete(a)


@pytest.mark.django_db
def test_a_promoters_link_ends_when_someone_else_is_named(org):
    a = _filled(org)
    old = _promoter(a)
    agreements.update(a, {"promoter_name": "Someone Else"})
    assert Client().get(old).status_code == 404
    assert Client().get(_promoter(a)).status_code == 200
    assert Client().get(f"/agreement/promoter/{a.pk}/wrong/").status_code == 404


@pytest.mark.django_db
def test_two_payments_before_anyone_signs(org, client):
    a = _filled(org)
    add, save = _url("add_payment", org, a), _url("save_agreement", org, a)
    client.post(add)
    first = AgreementPayment.objects.get()
    assert first.amount == 1000
    r = client.post(save, {"of": "payment", "id": first.pk, "amount": "300"}).json()
    assert r["request_missing"] == ["Payments add up to $300 of $1,000"]
    assert Client().get(_public("request", a)).status_code == 404

    client.post(add)
    second = AgreementPayment.objects.last()
    assert second.amount == 700, "a new payment holds the rest"
    client.post(save, {"of": "payment", "id": second.pk, "due": "2099-01-01"})
    client.post(add)
    assert a.payments.count() == 2, "nothing left to schedule"

    page = Client().get(_public("request", a)).content.decode()
    assert "Zelle (phone number)" in page
    for text in ("PAYMENT REQUEST", "$300.00", "$700.00", "01/Jan/2099", "Due Now", "000111222"):
        assert text in page
    read = f'href="{_public("read", a)}"'
    assert read in page, "the agreement can be read before anyone signs"
    assert Client().get(_public("request_pdf", a)).content.startswith(b"%PDF")

    client.post(save, {"of": "payment", "id": first.pk, "received_on": "2026-12-23"})
    ask = agreements.payment_request(Agreement.objects.get())
    assert (ask.paid, ask.balance, ask.due_label) == (300, 700, "Due 01/Jan/2099")
    client.post(_url("delete_payment", org, a, payment_pk=first.pk))
    assert a.payments.count() == 2, "a received payment stays"

    _sign(client, _promoter(a), a)
    page = Client().get(_public("request", a)).content.decode()
    assert read in page
    assert _public("read", a).encode() in Client().get(_public("request_pdf", a)).content
    client.post(save, {"of": "payment", "id": second.pk, "received_on": "2026-12-24"})
    assert agreements.payment_request(Agreement.objects.get()).balance == 0
    assert "$1,000" in client.get(reverse("captable:index", args=[org.slug])).content.decode()


@pytest.mark.django_db
def test_paid_at_once_without_a_schedule(org):
    ask = agreements.payment_request(_filled(org))
    assert len(ask.payments) == 1 and ask.next.amount == 1000


@pytest.mark.django_db
def test_the_payee_is_typed_once(org):
    first, second = _filled(org), agreements.create(org)
    assert second.paid_to == first.paid_to and second.payee == "Payee & Co."
    agreements.update_payee(first.paid_to, {"name": "Renamed Inc."})
    second.refresh_from_db()
    assert second.payee == "Renamed Inc."


@pytest.mark.django_db
def test_payment_info_has_its_own_page(org, client, user_factory, membership_factory):
    a = _filled(org)
    info = reverse("captable:payment_info", args=[org.slug])
    save = _url("save_payee", org, a.paid_to)
    assert "ABA 999888777" in client.get(info).content.decode()
    assert info in client.get(reverse("captable:index", args=[org.slug])).content.decode()
    ask = client.get(_url("agreement_request", org, a)).content.decode()
    assert info in ask and 'name="ach"' not in ask
    assert client.post(save, {"paypal": "pay@example.com"}).status_code == 200
    assert client.post(save, {"email": "nope"}).status_code == 400
    assert "pay@example.com" in Client().get(_public("request", a)).content.decode()

    client.post(reverse("captable:add_payee", args=[org.slug]))
    assert Payee.objects.count() == 2
    assert agreements.create(org).paid_to == a.paid_to, "an empty payee is not the default"

    user = user_factory(email="member@example.com")
    membership_factory(org=org, user=user)
    client.force_login(user)
    assert client.get(info).status_code == 404
    assert client.post(save, {"ach": "mine"}).status_code == 404
    assert client.post(reverse("captable:add_payee", args=[org.slug])).status_code == 404


@pytest.mark.django_db
def test_bank_account_typed_once_for_ach_and_wires(org, client):
    a = agreements.create(org)
    save = _url("save_payee", org, a.paid_to)

    def put(**data):
        return client.post(save, data).json()

    def lines():
        a.paid_to.refresh_from_db()
        return agreements.detail_lines(a.paid_to)

    assert "account number" in put(bank_name="First Bank")["unfinished"]
    assert put(ach_routing="12345678")["error"] == "A routing number is 9 digits."
    assert "wrong digit" in put(ach_routing="123456789")["error"]
    assert "account number" in put(ach_routing="1234-5678 0")["unfinished"]
    assert lines() == [], "half an account is on no request"
    assert "digits" in put(bank_account="12a4")["error"]
    assert put(bank_account="000 111 222")["unfinished"] == ""
    ach = "First Bank\nRouting number 123456780\nAccount number 000111222"
    assert lines() == [("ACH transfer", ach)]
    a.refresh_from_db()
    assert a.payment_method == "ACH transfer"

    put(wire_routing="111000025", swift="ABCDUS33")
    wire = "First Bank\nRouting number 111000025\nAccount number 000111222\nSWIFT ABCDUS33"
    assert lines() == [("ACH transfer", ach), ("Wire transfer", wire)]
    page = client.get(reverse("captable:payment_info", args=[org.slug])).content.decode()
    assert 'placeholder="e.g. 123456780"' in page and "as typed before" not in page


@pytest.mark.django_db
def test_a_signed_agreement_keeps_its_payee_text(org, client):
    a = _filled(org)
    _sign(client, _promoter(a), a)
    agreements.update_payee(a.paid_to, {"name": "Renamed Inc."})
    a.refresh_from_db()
    assert a.payee == "Payee & Co." and "Payee &amp; Co." in a.text


@pytest.mark.django_db
def test_a_payee_of_another_org_is_refused(org, org_factory, client):
    other = Payee.objects.create(org=org_factory(slug="other", display_name="Other"), name="X")
    a = _filled(org)
    assert client.post(_url("save_agreement", org, a), {"paid_to": other.pk}).status_code == 400
    assert client.post(_url("save_payee", org, other), {"ach": "mine"}).status_code == 404


@pytest.mark.django_db
def test_the_venture_is_the_letterhead_and_the_payee_is_paid_to(org, settings, monkeypatch):
    from apps.commons import storage

    settings.GOVKIT_STORAGE_BUCKET = settings.GOVKIT_STORAGE_KEY = "x"
    settings.GOVKIT_STORAGE_SECRET = "x"
    settings.GOVKIT_STORAGE_PUBLIC_URL = "https://assets.example.com"
    read = []
    monkeypatch.setattr(
        storage.urllib.request,
        "urlopen",
        lambda url, timeout: read.append(url) or io.BytesIO(_png()),
    )
    a = _filled(org)
    org.logo_url = "https://assets.example.com/logo.png"
    org.save()
    page = Client().get(_public("request", a)).content.decode()
    header = page[page.index("<header>") : page.index("</header>")]
    assert "Venture" in header and org.logo_url in header and "Payee" not in header
    assert "<b>Payee &amp; Co.</b>, who may spend it on work for Venture" in page
    assert Client().get(_public("request_pdf", a)).content.startswith(b"%PDF")
    assert read == [org.logo_url]

    org.logo_url = "http://169.254.169.254/latest"
    org.save()
    assert Client().get(_public("request_pdf", a)).status_code == 200
    assert len(read) == 1, "only our own bucket is ever read"


@pytest.mark.django_db
def test_a_logo_that_is_not_a_picture_is_left_off(org, monkeypatch):
    from apps.commons import storage

    a = _filled(org)
    monkeypatch.setattr(storage, "fetch", lambda url: b"<svg/>")
    assert Client().get(_public("request_pdf", a)).status_code == 200


@pytest.mark.django_db
def test_names_in_other_scripts_print(org):
    from apps.captable import pdf

    a = agreements.update(_filled(org), {"investor_name": "Łukasz Müller-Živković"})
    assert pdf.agreement(a).startswith(b"%PDF") and pdf.payment_request(a).startswith(b"%PDF")


@pytest.mark.django_db
def test_signing_a_text_that_changed_is_refused(org, client):
    a = _filled(org)
    assert client.post(_promoter(a), {"drawn": PNG, "sha": "stale"}).status_code == 400
    assert not a.signatures.exists()


@pytest.mark.django_db
def test_removing_the_promoters_signature_unlocks(org, client):
    a = _filled(org)
    _sign(client, _promoter(a), a)
    client.post(_url("unsign_agreement", org, a))
    a.refresh_from_db()
    assert not a.text and not a.signatures.exists()
    assert client.post(_url("save_agreement", org, a), TERMS).status_code == 200


@pytest.mark.django_db
def test_payment_details_are_encrypted_and_absent_from_history(org):
    a = _filled(org)
    with connection.cursor() as c:
        c.execute("select details from captable_payee where id = %s", [a.paid_to_id])
        assert "000111222" not in c.fetchone()[0]
    history = json.dumps(list(CapTableEvent.objects.values_list("before", "after")))
    for secret in ("000111222", "ada@example.com", "00-0000000", a.token):
        assert secret not in history


@pytest.mark.django_db
def test_a_plain_member_sees_no_agreements(org, client, user_factory, membership_factory):
    a = _filled(org)
    user = user_factory(email="member@example.com")
    membership_factory(org=org, user=user)
    client.force_login(user)
    for name in ("agreement", "agreement_request", "agreement_pdf", "request_pdf"):
        assert client.get(_url(name, org, a)).status_code == 404
    for name in ("save_agreement", "add_payment", "unsign_agreement"):
        assert client.post(_url(name, org, a), {"name": "x"}).status_code == 404
    index = client.get(reverse("captable:index", args=[org.slug])).content.decode()
    assert 'id="agreements"' not in index


DRAFT = {
    "investor_name": "Ada Investor",
    "promoter_name": "Pat Promoter",
    "purchase_amount": "1000",
    "valuation_cap": "2000000",
    "payments": [{"amount": "300"}, {"amount": "700", "due": "2099-01-01"}],
    "payee": {"name": "Payee Inc.", "zelle": "+15550100"},
}


def _draft(client, body, token="t0ken"):
    return client.post(
        "/api/v1/captable/orgs/venture/agreements/draft/",
        json.dumps(body),
        content_type="application/json",
        headers={"Authorization": f"Bearer {token}"},
    )


@pytest.mark.django_db
def test_an_agent_drafts_and_an_admin_sends(org, client, settings):
    settings.GOVKIT_S2S_TOKEN = "t0ken"
    assert _draft(Client(), DRAFT, token="wrong").status_code == 401
    r = _draft(Client(enforce_csrf_checks=True), DRAFT)
    a = Agreement.objects.get()
    assert r.status_code == 201 and r.json()["url"].endswith(_url("agreement", org, a))
    assert a.token not in r.content.decode()
    assert [p.amount for p in a.payments.all()] == [300, 700]

    page = client.get(_url("agreement", org, a)).content.decode()
    assert 'class="ag-edit">' in page, "nothing blank, so the fields stay closed"
    assert "1. Subscription" in page and "PAYMENT REQUEST" not in page
    ask = client.get(_url("agreement_request", org, a)).content.decode()
    assert "PAYMENT REQUEST" in ask and "$300.00" in ask and "1. Subscription" not in ask
    _sign(client, _promoter(a), a)
    assert Client().get(_public("read", a)).status_code == 200


@pytest.mark.django_db
def test_an_agent_corrects_only_what_nobody_has_signed(org, client, settings):
    settings.GOVKIT_S2S_TOKEN = "t0ken"
    a = _filled(org)

    def correct(body, token="t0ken"):
        return Client().post(
            f"/api/v1/captable/orgs/venture/agreements/draft/{a.pk}/",
            json.dumps(body),
            content_type="application/json",
            headers={"Authorization": f"Bearer {token}"},
        )

    assert correct({"promoter_name": "Sam"}, token="wrong").status_code == 401
    assert correct({"promoter_name": "Sam", "paid_to": 0, "payee": "Thief"}).status_code == 200
    a.refresh_from_db()
    assert a.promoter_name == "Sam" and a.payee == "Payee & Co." and a.investor_name
    _sign(client, _promoter(a), a)
    assert correct({"promoter_name": "Other"}).status_code == 400


@pytest.mark.django_db
def test_an_agent_cannot_change_where_money_goes(org, settings):
    settings.GOVKIT_S2S_TOKEN = "t0ken"
    a = _filled(org)
    other = {**DRAFT, "payee": {"name": "Thief", "ach": "ABA 1"}}
    assert _draft(Client(), other).status_code == 201
    a.paid_to.refresh_from_db()
    assert a.paid_to.name == "Payee & Co." and Payee.objects.count() == 1
    assert Agreement.objects.first().payee == "Payee & Co."


@pytest.mark.django_db
def test_a_draft_with_blanks_leaves_nothing_behind(org, settings):
    settings.GOVKIT_S2S_TOKEN = "t0ken"
    r = _draft(Client(), {"investor_name": "Ada"})
    assert r.status_code == 400 and "Still blank" in r.json()["error"]
    assert not Agreement.objects.exists() and not Payee.objects.exists()
    assert _draft(Client(), []).status_code == 400


@pytest.mark.django_db(transaction=True)
def test_drafts_from_before_payees_keep_their_details():
    from django.db.migrations.executor import MigrationExecutor

    old, new = [("captable", "0009_agreement")], [("captable", "0010_payees_and_payments")]
    executor = MigrationExecutor(connection)
    executor.migrate(old)
    apps = executor.loader.project_state(old).apps
    org = apps.get_model("orgs", "Org").objects.create(slug="old", display_name="Old")
    draft = apps.get_model("captable", "Agreement").objects.create(
        org=org,
        date=date(2026, 12, 22),
        payee="Payee Inc.",
        purchase_amount=5,
        wire=json.dumps({"account_number": "123"}),
        received_on=date(2026, 12, 22),
    )
    executor = MigrationExecutor(connection)
    executor.migrate(new)
    a = Agreement.objects.get(pk=draft.pk)
    assert a.paid_to.name == "Payee Inc."
    assert agreements.detail_lines(a.paid_to) == [("Wire transfer", "Account number: 123")]
    assert a.payments.get().received_on == date(2026, 12, 22)
