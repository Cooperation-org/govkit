"""LOGIN_STRAIGHT_TO_LINKEDTRUST: no sign-in page on the way in, and no loop on the way out."""

import pytest
from django.contrib.auth import get_user_model
from django.urls import reverse


@pytest.fixture
def straight(settings):
    settings.LINKEDTRUST_CLIENT_ID = "lt-client"
    settings.LINKEDTRUST_URL = "https://idp.example.com"
    settings.LOGIN_STRAIGHT_TO_LINKEDTRUST = True
    return settings


@pytest.mark.django_db
def test_login_goes_to_linkedtrust_and_keeps_next(client, straight):
    resp = client.get(reverse("accounts:login"), {"next": "/o/acme/pie/"})
    assert resp["Location"].startswith("https://idp.example.com/oauth/authorize")
    assert client.session["post_login_next"] == "/o/acme/pie/"


@pytest.mark.django_db
def test_front_page_signs_in(client, straight):
    assert client.get("/")["Location"] == reverse("accounts:login")


@pytest.mark.django_db
def test_signing_out_stays_signed_out(client, straight):
    client.force_login(get_user_model().objects.create_user(email="a@example.com"))
    resp = client.get(reverse("accounts:logout"), follow=True)
    assert resp.status_code == 200
    assert reverse("accounts:linkedtrust_start") in resp.content.decode()


@pytest.mark.django_db
def test_failed_sign_in_shows_the_page(client, straight):
    resp = client.get(reverse("accounts:linkedtrust_callback"), {"error": "access_denied"})
    assert resp.status_code == 400


@pytest.mark.django_db
def test_off_by_default(client, straight):
    straight.LOGIN_STRAIGHT_TO_LINKEDTRUST = False
    assert client.get("/").status_code == 200
    assert client.get(reverse("accounts:login")).status_code == 200


@pytest.mark.django_db
def test_no_linkedtrust_client_shows_the_page(client, straight):
    straight.LINKEDTRUST_CLIENT_ID = ""
    assert client.get(reverse("accounts:login")).status_code == 200
