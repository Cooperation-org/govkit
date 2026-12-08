"""GovKit's own left sidebar (base.html, built from nav_tabs) and the accounts/me
fields the cohort top bar reads."""

import re

from apps.accounts.models import DashLayout
from apps.orgs.models import MembershipRole


def _side(html):
    m = re.search(r'<nav class="gk-side".*?</nav>', html, re.S)
    return m.group(0) if m else ""


def _labels(side):
    return re.findall(r"<span>([^<]+)</span></a>", side)


def _page(client, user, org):
    client.force_login(user)
    return client.get(f"/o/{org.slug}/pie/").content.decode()


def test_member_sees_ownership_only(client, user_factory, org_factory, membership_factory):
    user, org = user_factory(), org_factory(slug="side-m")
    membership_factory(org=org, user=user)
    side = _side(_page(client, user, org))
    assert _labels(side) == ["Founders Pool", "Drops", "Cap table", "Votes", "Committee"]


def test_admin_sees_every_group_in_order(client, user_factory, org_factory, membership_factory):
    user, org = user_factory(), org_factory(slug="side-a")
    membership_factory(org=org, user=user, role=MembershipRole.ADMIN)
    side = _side(_page(client, user, org))
    assert _labels(side) == [
        "Founders Pool",
        "Drops",
        "Cap table",
        "Votes",
        "Committee",
        "Members",
        "Your page",
        "Access",
        "Task sources",
        "Import / export",
    ]
    assert re.findall(r"<summary>([^<]+)</summary>", side) == ["Ownership", "Team", "Data"]


def test_steward_gets_data_links(client, user_factory, org_factory, membership_factory):
    user, org = user_factory(), org_factory(slug="side-s")
    membership_factory(org=org, user=user, role=MembershipRole.STEWARD)
    labels = _labels(_side(_page(client, user, org)))
    assert "Task sources" in labels and "Import / export" in labels
    assert "Members" not in labels


def test_current_page_marked_and_its_group_open(
    client, user_factory, org_factory, membership_factory
):
    user, org = user_factory(), org_factory(slug="side-c")
    membership_factory(org=org, user=user, role=MembershipRole.ADMIN)
    client.force_login(user)
    side = _side(client.get(f"/o/{org.slug}/access/").content.decode())
    assert re.search(r'aria-current="page"><svg[^>]*>.*?<span>Access</span>', side, re.S)
    assert re.search(r'data-group="team" open', side)
    assert re.search(r'data-group="data">', side)


def test_fold_choice_is_kept_on_the_account(client, user_factory, org_factory, membership_factory):
    user, org = user_factory(), org_factory(slug="side-f")
    membership_factory(org=org, user=user, role=MembershipRole.ADMIN)
    client.force_login(user)
    r = client.put(
        "/api/v1/accounts/me/layouts/nav/",
        {"layout": {"open": {"data": True, "team": False}}},
        content_type="application/json",
        HTTP_X_GOVKIT_EMBED="1",
    )
    assert r.status_code == 200
    assert DashLayout.objects.get(user=user, dashboard="nav").layout["open"]["data"] is True
    side = _side(client.get(f"/o/{org.slug}/pie/").content.decode())
    assert re.search(r'data-group="data" open', side)
    assert re.search(r'data-group="team">', side)


def test_no_header_tabs(client, user_factory, org_factory, membership_factory):
    user, org = user_factory(), org_factory(slug="side-h")
    membership_factory(org=org, user=user, role=MembershipRole.ADMIN)
    assert 'class="gk-tab"' not in _page(client, user, org).split("<main")[0]


def test_me_carries_team_places_and_last_org(
    client, user_factory, org_factory, membership_factory, settings
):
    settings.COHORT_HOME_URL = "https://hq.example/"
    user, org = user_factory(), org_factory(slug="side-me")
    org.chat_url = "https://chat.example/"
    org.save()
    membership_factory(org=org, user=user)
    _page(client, user, org)
    body = client.get("/api/v1/accounts/me/").json()
    m = body["memberships"][0]
    assert m["chat_url"] == "https://chat.example/"
    assert m["raising"] is False
    assert body["last_org"] == "side-me"
    assert body["home_url"] == "https://hq.example/"


def test_phone_menu_button_names_org_and_page(
    client, user_factory, org_factory, membership_factory
):
    user, org = user_factory(), org_factory(slug="side-p", display_name="Side P")
    membership_factory(org=org, user=user)
    side = _side(_page(client, user, org))
    assert re.search(
        r'<button type="button" class="gk-side-toggle" aria-expanded="false" '
        r'aria-controls="gk-side-body"><span class="gk-side-org">Side P</span>'
        r'<span class="gk-side-here">Founders Pool</span></button>',
        side,
    )
