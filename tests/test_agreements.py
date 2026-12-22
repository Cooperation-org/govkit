"""Pre-incorporation agreements: who sees what, when it freezes, and where wire details go."""

import base64
import json

import pytest
from cryptography.fernet import Fernet
from django.db import connection
from django.urls import reverse

from apps.captable import agreements
from apps.captable.models import Agreement, CapTableEvent
from apps.orgs.models import MembershipRole

PNG = "data:image/png;base64," + base64.b64encode(b"\x89PNG\r\n\x1a\n" + b"0" * 40).decode()
TERMS = {
    "investor_name": "Ada <Investor>",
    "promoter_name": "Pat Promoter",
    "purchase_amount": "$1,000",
    "valuation_cap": "2,000,000",
    "payment_method": "wire transfer",
    "payee": "Payee Inc.",
    "wire_account_number": "000111222",
    "wire_routing_number": "999888777",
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


def _url(name, org, a):
    return reverse(f"captable:{name}", kwargs={"org_slug": org.slug, "pk": a.pk})


def _sign(client, url, a, **extra):
    a.refresh_from_db()
    sha = agreements.sha256(agreements.current_text(a))
    return client.post(url, {"drawn": PNG, "sha": sha, **extra})


@pytest.mark.django_db
def test_draft_to_wire_instructions(org, client):
    from django.test import Client

    investor = Client()
    assert client.post(reverse("captable:add_agreement", args=[org.slug])).status_code == 302
    a = Agreement.objects.get()
    link = reverse("agreement:read", args=[a.token])
    wire = reverse("agreement:wire", args=[a.token])

    _sign(client, _url("sign_agreement", org, a), a)
    assert not a.signatures.exists(), "blanks refuse a signature"
    assert investor.get(link).status_code == 404, "a draft is not shared"
    assert investor.get(wire).status_code == 404, "nothing to pay into yet"

    saved = client.post(_url("save_agreement", org, a), TERMS).json()
    assert saved["missing"] == []
    assert "0.05% of the Company Capitalization" in saved["text"]
    assert "Ada &lt;Investor&gt;" in saved["text"]
    assert saved["wire_ready"] and "000111222" in investor.get(wire).content.decode()
    client.post(_url("save_agreement", org, a), {"received_on": "2026-12-23"})
    a.refresh_from_db()
    assert str(a.received_on) == "2026-12-23", "paid before anyone signed"

    _sign(client, _url("sign_agreement", org, a), a)
    assert client.get(_url("agreement", org, a)).status_code == 200
    page = investor.get(link).content.decode()
    assert "Pre-Incorporation Subscription Agreement" in page and "000111222" not in page
    assert client.post(_url("save_agreement", org, a), {"payee": "Other"}).status_code == 400

    assert _sign(investor, link, a).status_code == 400, "the investor's address is asked for"
    done = _sign(investor, link, a, address="1 Main St")
    assert done.url == wire
    body = investor.get(wire).content.decode()
    assert "Wire Instructions" in body and "000111222" in body and "$1,000" in body

    a.refresh_from_db()
    assert {s.text_sha256 for s in a.signatures.all()} == {agreements.sha256(a.text)}
    client.post(_url("unsign_agreement", org, a))
    assert a.signatures.count() == 2, "a completed agreement stays signed"
    assert client.get(reverse("captable:index", args=[org.slug])).status_code == 200


@pytest.mark.django_db
def test_signing_does_not_wait_for_bank_details(org, client):
    from django.test import Client

    terms = {k: v for k, v in TERMS.items() if not k.startswith("wire_")}
    a = agreements.update(agreements.create(org), terms)
    _sign(client, _url("sign_agreement", org, a), a)
    link = reverse("agreement:read", args=[a.token])
    assert _sign(Client(), link, a, address="1 Main St").url == link
    assert a.signatures.count() == 2


@pytest.mark.django_db
def test_signing_a_text_that_changed_is_refused(org, client):
    a = agreements.update(agreements.create(org), TERMS)
    client.post(_url("sign_agreement", org, a), {"drawn": PNG, "sha": "stale"})
    assert not a.signatures.exists()


@pytest.mark.django_db
def test_removing_the_promoters_signature_unlocks_and_hides(org, client):
    a = agreements.update(agreements.create(org), TERMS)
    _sign(client, _url("sign_agreement", org, a), a)
    client.post(_url("unsign_agreement", org, a))
    a.refresh_from_db()
    assert not a.text and not a.signatures.exists()
    assert client.get(reverse("agreement:read", args=[a.token])).status_code == 404


@pytest.mark.django_db
def test_wire_details_are_encrypted_and_absent_from_history(org):
    a = agreements.update(agreements.create(org), {**TERMS, "investor_email": "ada@example.com"})
    with connection.cursor() as c:
        c.execute("select wire from captable_agreement where id = %s", [a.pk])
        assert "000111222" not in c.fetchone()[0]
    history = json.dumps(list(CapTableEvent.objects.values_list("before", "after")))
    assert "000111222" not in history and "ada@example.com" not in history
    assert a.token not in history


@pytest.mark.django_db
def test_a_plain_member_sees_no_agreements(org, client, user_factory, membership_factory):
    a = agreements.update(agreements.create(org), TERMS)
    user = user_factory(email="member@example.com")
    membership_factory(org=org, user=user)
    client.force_login(user)
    assert client.get(_url("agreement", org, a)).status_code == 404
    assert client.post(_url("save_agreement", org, a), {"payee": "x"}).status_code == 404
    index = client.get(reverse("captable:index", args=[org.slug])).content.decode()
    assert 'id="agreements"' not in index
