"""HQ_URL: a person lands on their org's HQ when the install has one; GovKit's pages stay put."""

import pytest
from django.contrib.auth import get_user_model
from django.urls import reverse

from apps.orgs.models import Membership, Org, ValuationConfig


@pytest.fixture
def member(client, settings):
    settings.COHORT_FRONT_DOOR = ""
    org = Org.objects.create(slug="acme", display_name="Acme")
    ValuationConfig.objects.create(org=org)
    user = get_user_model().objects.create_user(email="a@example.com")
    Membership.objects.create(org=org, user=user)
    client.force_login(user)
    return client


@pytest.mark.django_db
def test_lands_on_hq(member, settings):
    settings.HQ_URL = "https://hq.example.org/o/{org_slug}/"
    assert member.get("/")["Location"] == "https://hq.example.org/o/acme/"
    assert member.get(reverse("orgs:dashboard", args=["acme"])).status_code == 200


@pytest.mark.django_db
def test_without_hq_lands_on_govkit(member, settings):
    settings.HQ_URL = ""
    assert member.get("/")["Location"] == reverse("orgs:dashboard", args=["acme"])
