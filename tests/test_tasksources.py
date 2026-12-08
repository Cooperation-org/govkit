"""
Tasksources tests: Taiga adapter (mocked HTTP), both valuation modes, sync idempotency,
explicit assignee identity mapping, the missing-value queue, encrypted-token round-trip,
and the DRF endpoints.

Taiga HTTP is mocked at the true boundary (``urllib.request.urlopen``) via a small URL
router, so URL/param building, pagination, status mapping, tag parsing and custom-attribute
resolution are all exercised without a live tracker.
"""

import json
from contextlib import contextmanager
from decimal import Decimal
from unittest.mock import patch

import pytest
from cryptography.fernet import Fernet
from rest_framework.test import APIClient

from apps.orgs.models import MembershipRole, ValuationMode
from apps.tasksources import adapters, services
from apps.tasksources.models import TaskSourceConfig, TrackedTask

FERNET_KEY = Fernet.generate_key().decode()


# --- HTTP mock ------------------------------------------------------------------------


class _FakeHeaders:
    def __init__(self, data):
        self._data = data or {}

    def items(self):
        return self._data.items()


class _FakeResponse:
    def __init__(self, body, headers=None):
        self._body = json.dumps(body).encode("utf-8")
        self.headers = _FakeHeaders(headers)

    def read(self):
        return self._body

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


@contextmanager
def mock_taiga(routes):
    """Patch urlopen to serve canned responses. `routes`: list of (url_substr, body, headers).

    First matching substring wins, so order more specific entries first.
    """

    def fake_urlopen(request, *args, **kwargs):
        url = request.full_url
        for substr, body, headers in routes:
            if substr in url:
                return _FakeResponse(body, headers)
        raise AssertionError(f"No mock route for URL: {url}")

    with patch.object(adapters.urllib.request, "urlopen", side_effect=fake_urlopen):
        yield


def _story(sid, status_id, tags=None, assigned_to=None, username=None, points=None):
    return {
        "id": sid,
        "subject": f"Story {sid}",
        "status": status_id,
        "permalink": f"https://taiga.example/us/{sid}",
        "tags": tags or [],
        "assigned_to": assigned_to,
        "assigned_to_extra_info": {"username": username} if username else None,
        "total_points": points,
    }


# --- fixtures -------------------------------------------------------------------------


@pytest.fixture
def taiga_source(db, org_factory):
    def make(org=None, mode=ValuationMode.DIRECT_VALUE, **cfg):
        org = org or org_factory()
        org.valuation_config.valuation_mode = mode
        org.valuation_config.save()
        defaults = dict(
            org=org,
            base_url="https://taiga.example/",
            project_selector="proj",
            value_tag_pattern=r"(\d+)\s*cook",
            done_statuses=["done", "archived", "historical"],
        )
        defaults.update(cfg)
        return TaskSourceConfig.objects.create(**defaults)

    return make


# --- valuation: tag parse -------------------------------------------------------------


@pytest.mark.parametrize(
    "tags,expected",
    [
        (["5 cook"], Decimal(5)),
        (["3cook", "2 COOK"], Decimal(5)),  # summed, case-insensitive
        (["7  Cook", "urgent"], Decimal(7)),
        (["urgent", "backend"], None),  # no match -> None (goes to missing-value queue)
        ([], None),
    ],
)
def test_parse_direct_value(tags, expected):
    assert services.parse_direct_value(tags, r"(\d+)\s*cook") == expected


def test_parse_direct_value_bad_pattern_returns_none():
    assert services.parse_direct_value(["5 cook"], r"(\d+") is None


def test_parse_direct_value_empty_pattern_returns_none():
    # No greedy default: an unset pattern never matches, so nothing is auto-valued.
    assert services.parse_direct_value(["5 cook"], "") is None


def test_direct_value_unset_pattern_does_not_assign_value(
    taiga_source, user_factory, membership_factory
):
    """An unset value_tag_pattern must NOT silently assign a value; tasks go missing-value
    and the steward gets a clear config warning to set a unit-specific pattern."""
    src = taiga_source(value_tag_pattern="")
    org = src.org
    membership_factory(org=org, user=user_factory(), taiga_user_id=9)
    # A tag with a bare number ("3 priority") would be miscounted by a greedy pattern.
    stories = [_story(101, DONE, tags=[["3 priority", None]], assigned_to=9, username="alpha")]
    with mock_taiga(_base_routes(stories)):
        result = services.sync_source(src)

    task = TrackedTask.objects.get(external_id="101")
    assert task.claimed_value is None
    assert task.is_missing_value is True
    # The sync surfaces the misconfiguration rather than silently guessing.
    assert any("value_tag_pattern" in e for e in result.errors)


# --- encrypted token round-trip -------------------------------------------------------


def test_encrypted_token_roundtrip(settings, db, org_factory):
    settings.GOVKIT_SECRET_KEY = FERNET_KEY
    org = org_factory()
    src = TaskSourceConfig.objects.create(
        org=org, base_url="https://taiga.example/", api_token="s3cr3t-token"
    )
    reloaded = TaskSourceConfig.objects.get(pk=src.pk)
    assert reloaded.api_token == "s3cr3t-token"

    # Raw column is ciphertext, not the plaintext token.
    with __import__("django.db", fromlist=["connection"]).connection.cursor() as cur:
        cur.execute("SELECT api_token FROM tasksources_tasksourceconfig WHERE id=%s", [src.pk])
        raw = cur.fetchone()[0]
    assert raw != "s3cr3t-token"
    assert "s3cr3t-token" not in raw


# --- adapter: fetch + status filtering + pagination -----------------------------------


DONE = 1
NEW = 2


def _member_routes(members=None):
    """Taiga's two member endpoints: emails on /memberships, usernames on /users."""
    members = members or []
    return [
        (
            "/api/v1/memberships?project=7",
            [
                {"id": 900 + i, "user": m["id"], "user_email": m.get("email", "")}
                for i, m in enumerate(members)
            ],
            None,
        ),
        (
            "/api/v1/users?project=7",
            [{"id": m["id"], "username": m.get("username", "")} for m in members],
            None,
        ),
    ]


def _base_routes(stories, extra=None, next_page_stories=None, members=None):
    routes = [
        ("/api/v1/projects/by_slug", {"id": 7}, None),
        *_member_routes(members),
        (
            "/api/v1/userstory-statuses",
            [
                {"id": DONE, "slug": "done"},
                {"id": NEW, "slug": "new"},
            ],
            None,
        ),
    ]
    if extra:
        routes = extra + routes
    if next_page_stories is not None:
        routes.append(("page=1", stories, {"x-pagination-next": "yes"}))
        routes.append(("page=2", next_page_stories, None))
    else:
        routes.append(("/api/v1/userstories?project=7", stories, None))
    return routes


def test_adapter_filters_by_done_status(taiga_source):
    src = taiga_source()
    stories = [
        _story(101, DONE, tags=[["5 cook", None]], assigned_to=9, username="alpha"),
        _story(102, NEW, tags=[["3 cook", None]], assigned_to=9, username="alpha"),
    ]
    with mock_taiga(_base_routes(stories)):
        dtos = adapters.get_adapter(src).fetch_tasks()
    assert [d.external_id for d in dtos] == ["101"]
    assert dtos[0].tags == ["5 cook"]
    assert dtos[0].assignee_user_id == 9
    assert dtos[0].assignee_username == "alpha"
    assert dtos[0].status_slug == "done"


def test_adapter_paginates(taiga_source):
    src = taiga_source()
    page1 = [_story(200 + i, DONE, tags=[["1 cook", None]]) for i in range(2)]
    page2 = [_story(300, DONE, tags=[["1 cook", None]])]
    with mock_taiga(_base_routes(page1, next_page_stories=page2)):
        dtos = adapters.get_adapter(src).fetch_tasks()
    assert {d.external_id for d in dtos} == {"200", "201", "300"}


def test_adapter_hours_native_points(taiga_source):
    src = taiga_source(mode=ValuationMode.HOURS_RATE, hours_field="points")
    stories = [_story(101, DONE, points="8", assigned_to=9, username="alpha")]
    with mock_taiga(_base_routes(stories)):
        dtos = adapters.get_adapter(src).fetch_tasks()
    assert dtos[0].hours == Decimal("8")


def test_adapter_hours_and_cash_custom_attribute(taiga_source):
    src = taiga_source(mode=ValuationMode.HOURS_RATE, hours_field="Hours", cash_field="Cash")
    stories = [_story(101, DONE, assigned_to=9, username="alpha")]
    extra = [
        (
            "/api/v1/userstory-custom-attributes?project=7",
            [{"id": 50, "name": "Hours"}, {"id": 51, "name": "Cash"}],
            None,
        ),
        (
            "/api/v1/userstories/custom-attributes-values/101",
            {"attributes_values": {"50": "6", "51": "120"}},
            None,
        ),
    ]
    with mock_taiga(_base_routes(stories, extra=extra)):
        dtos = adapters.get_adapter(src).fetch_tasks()
    assert dtos[0].hours == Decimal("6")
    assert dtos[0].cash == Decimal("120")


# --- sync: valuation modes, identity mapping, idempotency -----------------------------


def _member(org, user_factory, membership_factory, **identity):
    return membership_factory(org=org, user=user_factory(), **identity)


def test_sync_direct_value_maps_by_user_id(taiga_source, user_factory, membership_factory):
    src = taiga_source()
    org = src.org
    m = _member(org, user_factory, membership_factory, taiga_user_id=9)
    stories = [_story(101, DONE, tags=[["5 cook", None]], assigned_to=9, username="alpha")]
    with mock_taiga(_base_routes(stories)):
        result = services.sync_source(src)

    assert result.created == 1 and result.updated == 0 and result.unassigned == 0
    task = TrackedTask.objects.get(external_id="101")
    assert task.claimed_value == Decimal(5)
    assert task.hours is None
    assert task.assignee_id == m.pk


def test_sync_maps_by_username_when_no_user_id(taiga_source, user_factory, membership_factory):
    src = taiga_source()
    org = src.org
    m = _member(org, user_factory, membership_factory, taiga_username="Alpha")
    stories = [_story(101, DONE, tags=[["5 cook", None]], assigned_to=9, username="alpha")]
    with mock_taiga(_base_routes(stories)):
        services.sync_source(src)
    assert TrackedTask.objects.get(external_id="101").assignee_id == m.pk


def test_sync_unmapped_assignee_stays_unassigned(taiga_source):
    src = taiga_source()
    stories = [_story(101, DONE, tags=[["5 cook", None]], assigned_to=99, username="ghost")]
    with mock_taiga(_base_routes(stories)):
        result = services.sync_source(src)
    assert result.unassigned == 1
    assert TrackedTask.objects.get(external_id="101").assignee_id is None


# --- identity: the email match --------------------------------------------------------


def test_sync_matches_by_email_and_stores_the_pairing(
    taiga_source, user_factory, membership_factory
):
    """A member who never had a Taiga id typed in still gets their done task.

    This is the whole point: nobody fills the tracker identity map by hand, so without
    the email match every real member's work arrives unassigned and drops nothing.
    """
    src = taiga_source()
    m = membership_factory(org=src.org, user=user_factory(email="zakia@example.org"))
    assert m.taiga_user_id is None
    stories = [_story(101, DONE, tags=[["5 cook", None]], assigned_to=9, username="zakia-t")]
    members = [{"id": 9, "email": "Zakia@Example.org", "username": "zakia-t"}]

    with mock_taiga(_base_routes(stories, members=members)):
        result = services.sync_source(src)

    assert result.unassigned == 0
    assert TrackedTask.objects.get(external_id="101").assignee_id == m.pk
    # The match is written back, so it is a visible value from here on, not a re-guess.
    m.refresh_from_db()
    assert m.taiga_user_id == 9
    assert m.taiga_username == "zakia-t"


def test_sync_email_match_does_not_override_existing_map(
    taiga_source, user_factory, membership_factory
):
    """A steward's typed pairing wins over the tracker's email."""
    src = taiga_source()
    typed = membership_factory(
        org=src.org, user=user_factory(email="typed@example.org"), taiga_user_id=9
    )
    other = membership_factory(org=src.org, user=user_factory(email="other@example.org"))
    stories = [_story(101, DONE, tags=[["5 cook", None]], assigned_to=9, username="whoever")]
    members = [{"id": 9, "email": "other@example.org", "username": "whoever"}]

    with mock_taiga(_base_routes(stories, members=members)):
        services.sync_source(src)

    assert TrackedTask.objects.get(external_id="101").assignee_id == typed.pk
    other.refresh_from_db()
    assert other.taiga_user_id is None


def test_sync_email_match_skips_an_ambiguous_email(taiga_source, user_factory, membership_factory):
    """Two accounts on one address is not an answer — match nobody rather than guess.

    Two rows can differ only in the case of the local part (the login is unique, and
    only the domain is normalized), which the match folds together.
    """
    src = taiga_source()
    membership_factory(org=src.org, user=user_factory(email="shared@example.org"))
    membership_factory(org=src.org, user=user_factory(email="Shared@example.org"))
    stories = [_story(101, DONE, tags=[["5 cook", None]], assigned_to=9, username="shared")]
    members = [{"id": 9, "email": "shared@example.org", "username": "shared"}]

    with mock_taiga(_base_routes(stories, members=members)):
        result = services.sync_source(src)

    assert result.unassigned == 1
    assert TrackedTask.objects.get(external_id="101").assignee_id is None


def test_sync_survives_a_tracker_that_will_not_list_members(
    taiga_source, user_factory, membership_factory
):
    """No member list = no email match, but the tasks still sync."""
    src = taiga_source()
    m = membership_factory(org=src.org, user=user_factory(), taiga_user_id=9)
    stories = [_story(101, DONE, tags=[["5 cook", None]], assigned_to=9, username="alpha")]

    with mock_taiga(_base_routes(stories)):
        with patch.object(adapters.TaigaAdapter, "fetch_members", side_effect=RuntimeError("403")):
            result = services.sync_source(src)

    assert TrackedTask.objects.get(external_id="101").assignee_id == m.pk
    assert any("member list" in e for e in result.errors)


def test_adapter_fetch_members_joins_email_and_username(taiga_source):
    src = taiga_source()
    members = [{"id": 9, "email": "a@example.org", "username": "alpha"}]
    with mock_taiga(_base_routes([], members=members)):
        dtos = adapters.get_adapter(src).fetch_members()
    assert [(d.user_id, d.email, d.username) for d in dtos] == [(9, "a@example.org", "alpha")]


def test_adapter_fetch_members_skips_pending_invitations(taiga_source):
    """A membership row with no user is an invitation nobody accepted — not an account."""
    src = taiga_source()
    routes = [
        (
            "/api/v1/memberships?project=7",
            [{"id": 900, "user": None, "email": "invited@example.org"}],
            None,
        ),
        ("/api/v1/users?project=7", [], None),
        ("/api/v1/projects/by_slug", {"id": 7}, None),
        ("/api/v1/userstories?project=7", [], None),
    ]
    with mock_taiga(routes):
        assert adapters.get_adapter(src).fetch_members() == []


def test_sync_is_idempotent(taiga_source, user_factory, membership_factory):
    src = taiga_source()
    _member(src.org, user_factory, membership_factory, taiga_user_id=9)
    stories = [_story(101, DONE, tags=[["5 cook", None]], assigned_to=9, username="alpha")]

    with mock_taiga(_base_routes(stories)):
        first = services.sync_source(src)
    with mock_taiga(_base_routes(stories)):
        second = services.sync_source(src)

    assert first.created == 1
    assert second.created == 0 and second.updated == 1
    assert TrackedTask.objects.filter(external_id="101").count() == 1


def test_sync_hours_rate_mode_sets_hours(taiga_source, user_factory, membership_factory):
    src = taiga_source(mode=ValuationMode.HOURS_RATE, hours_field="points")
    _member(src.org, user_factory, membership_factory, taiga_user_id=9)
    stories = [_story(101, DONE, points="8", assigned_to=9, username="alpha")]
    with mock_taiga(_base_routes(stories)):
        services.sync_source(src)
    task = TrackedTask.objects.get(external_id="101")
    assert task.hours == Decimal("8")
    assert task.claimed_value is None


def test_sync_hours_rate_mode_defaults_hours(taiga_source, user_factory, membership_factory):
    """A done task with no hours gets the org's default hours, so it is never missing."""
    src = taiga_source(mode=ValuationMode.HOURS_RATE, hours_field="points")
    _member(src.org, user_factory, membership_factory, taiga_user_id=9)
    stories = [_story(101, DONE, assigned_to=9, username="alpha")]
    with mock_taiga(_base_routes(stories)):
        services.sync_source(src)
    task = TrackedTask.objects.get(external_id="101")
    assert task.hours == src.org.valuation_config.default_task_hours == Decimal("1.00")
    assert task.is_missing_value is False


# --- missing-value queue --------------------------------------------------------------


def test_missing_value_queue(taiga_source):
    src = taiga_source()
    org = src.org
    valued = [_story(101, DONE, tags=[["5 cook", None]])]
    unvalued = [_story(102, DONE, tags=[["urgent", None]])]
    with mock_taiga(_base_routes(valued + unvalued)):
        services.sync_source(src)

    missing = list(services.missing_value_tasks(org))
    assert [t.external_id for t in missing] == ["102"]
    assert TrackedTask.objects.get(external_id="102").is_missing_value is True
    assert TrackedTask.objects.get(external_id="101").is_missing_value is False


# --- DRF endpoints --------------------------------------------------------------------


def _seed_tasks(taiga_source, user_factory, membership_factory, role=MembershipRole.STEWARD):
    src = taiga_source()
    org = src.org
    user = user_factory()
    membership_factory(org=org, user=user, role=role, taiga_user_id=9)
    stories = [
        _story(101, DONE, tags=[["5 cook", None]], assigned_to=9, username="alpha"),
        _story(102, DONE, tags=[["urgent", None]], assigned_to=9, username="alpha"),
    ]
    with mock_taiga(_base_routes(stories)):
        services.sync_source(src)
    return org, user


def test_api_missing_value_endpoint(taiga_source, user_factory, membership_factory):
    org, user = _seed_tasks(taiga_source, user_factory, membership_factory)
    client = APIClient()
    client.force_login(user)
    resp = client.get(f"/api/v1/tasksources/orgs/{org.slug}/tasks/missing_value/")
    assert resp.status_code == 200
    ids = [row["external_id"] for row in resp.json()]
    assert ids == ["102"]


def test_api_unknown_org_404(taiga_source, user_factory, membership_factory):
    _org, user = _seed_tasks(taiga_source, user_factory, membership_factory)
    client = APIClient()
    client.force_login(user)
    assert client.get("/api/v1/tasksources/orgs/no-such-org/tasks/").status_code == 404


def test_api_non_member_forbidden(taiga_source, user_factory, membership_factory):
    org, _ = _seed_tasks(taiga_source, user_factory, membership_factory)
    outsider = user_factory()
    client = APIClient()
    client.force_login(outsider)
    resp = client.get(f"/api/v1/tasksources/orgs/{org.slug}/tasks/")
    assert resp.status_code == 403


def test_api_sync_requires_steward(taiga_source, user_factory, membership_factory):
    src = taiga_source()
    org = src.org
    member = user_factory()
    membership_factory(org=org, user=member, role=MembershipRole.MEMBER)
    client = APIClient()
    client.force_login(member)
    resp = client.post(f"/api/v1/tasksources/orgs/{org.slug}/sync/")
    assert resp.status_code == 403


def test_api_sync_action_runs(taiga_source, user_factory, membership_factory):
    src = taiga_source()
    org = src.org
    steward = user_factory()
    membership_factory(org=org, user=steward, role=MembershipRole.STEWARD, taiga_user_id=9)
    stories = [_story(101, DONE, tags=[["5 cook", None]], assigned_to=9, username="alpha")]
    client = APIClient()
    client.force_login(steward)
    with mock_taiga(_base_routes(stories)):
        resp = client.post(f"/api/v1/tasksources/orgs/{org.slug}/sync/")
    assert resp.status_code == 200
    assert resp.json()["sources"][0]["created"] == 1


# --- M3: api_token is never rendered in the admin change form -------------------------


@pytest.mark.django_db
def test_admin_change_form_masks_api_token(settings, org_factory, client):
    """The decrypted Fernet token must not appear in the admin change-form HTML (M3)."""
    settings.GOVKIT_SECRET_KEY = FERNET_KEY
    from django.contrib.auth import get_user_model

    User = get_user_model()
    admin_user = User.objects.create_superuser(email="root@example.com", password="pw12345!")
    org = org_factory()
    src = TaskSourceConfig.objects.create(
        org=org, base_url="https://taiga.example/", api_token="pl41nt3xt-secret-token"
    )

    client.force_login(admin_user)
    resp = client.get(f"/admin/tasksources/tasksourceconfig/{src.pk}/change/")
    assert resp.status_code == 200
    html = resp.content.decode()
    # Cleartext token is absent; the write-only input + status indicator are present.
    assert "pl41nt3xt-secret-token" not in html
    assert "api_token_input" in html
    assert "set (hidden)" in html


@pytest.mark.django_db
def test_admin_form_sets_new_token_and_keeps_old_when_blank(settings, org_factory):
    """The write-only admin form SETS a new token when provided and PRESERVES the existing
    one when left blank — so staff can rotate the token without ever reading it (M3)."""
    settings.GOVKIT_SECRET_KEY = FERNET_KEY
    from apps.tasksources.admin import TaskSourceConfigForm

    org = org_factory()
    src = TaskSourceConfig.objects.create(
        org=org, base_url="https://taiga.example/", api_token="old-token"
    )

    # Blank input leaves the existing token untouched.
    form = TaskSourceConfigForm(
        data={
            "org": org.pk,
            "adapter_type": "taiga",
            "base_url": "https://taiga.example/",
            "done_statuses": '["done"]',
            "api_token_input": "",
        },
        instance=src,
    )
    assert form.is_valid(), form.errors
    form.save()
    src.refresh_from_db()
    assert src.api_token == "old-token"

    # A non-blank input replaces it.
    form = TaskSourceConfigForm(
        data={
            "org": org.pk,
            "adapter_type": "taiga",
            "base_url": "https://taiga.example/",
            "done_statuses": '["done"]',
            "api_token_input": "rotated-token",
        },
        instance=src,
    )
    assert form.is_valid(), form.errors
    form.save()
    src.refresh_from_db()
    assert src.api_token == "rotated-token"


# --- L9: decrypt failure never returns ciphertext-as-plaintext ------------------------


@pytest.mark.django_db
def test_encrypted_field_returns_none_on_decrypt_failure(settings, org_factory, caplog):
    """If the stored ciphertext can't be decrypted (key rotated/lost), reads must NOT hand
    back the raw ciphertext as if it were the token — they return None + log an error (L9)."""
    settings.GOVKIT_SECRET_KEY = FERNET_KEY
    org = org_factory()
    src = TaskSourceConfig.objects.create(
        org=org, base_url="https://taiga.example/", api_token="s3cr3t-token"
    )

    # Simulate key rotation/loss: read under a DIFFERENT Fernet key.
    settings.GOVKIT_SECRET_KEY = Fernet.generate_key().decode()
    import logging

    with caplog.at_level(logging.ERROR):
        reloaded = TaskSourceConfig.objects.get(pk=src.pk)
        value = reloaded.api_token

    assert value is None  # fail safe: never the ciphertext, never the plaintext
    assert any("could not be decrypted" in r.message for r in caplog.records)


# --- adapter: open (not-closed) tasks -------------------------------------------------


def _open_routes(stories):
    """Routes whose status rows carry name + is_closed (what fetch_open_tasks reads)."""
    return [
        ("/api/v1/projects/by_slug", {"id": 7}, None),
        (
            "/api/v1/userstory-statuses",
            [
                {"id": DONE, "slug": "done", "name": "Done", "is_closed": True},
                {"id": NEW, "slug": "in-progress", "name": "In progress", "is_closed": False},
            ],
            None,
        ),
        ("/api/v1/userstories?project=7", stories, None),
    ]


def test_fetch_open_tasks_filters_closed_and_carries_deeplink_fields(taiga_source):
    src = taiga_source()
    open_story = dict(
        _story(201, NEW, username="alpha"),
        ref=45,
        project_extra_info={"slug": "proj"},
    )
    closed_story = _story(202, DONE)
    with mock_taiga(_open_routes([open_story, closed_story])):
        tasks = adapters.get_adapter(src).fetch_open_tasks()

    assert [t.external_id for t in tasks] == ["201"]
    task = tasks[0]
    assert task.subject == "Story 201"
    assert task.status == "In progress"  # human-readable name, not the slug
    assert task.assignee_label == "alpha"
    assert task.external_url == "https://taiga.example/us/201"
    assert task.ref == 45
    assert task.project_slug == "proj"


def test_fetch_open_tasks_unknown_status_counts_as_open(taiga_source):
    """A story whose status row is missing must not be hidden by accident."""
    src = taiga_source()
    with mock_taiga(_open_routes([_story(301, 99)])):
        tasks = adapters.get_adapter(src).fetch_open_tasks()
    assert [t.external_id for t in tasks] == ["301"]
    assert tasks[0].ref is None
    assert tasks[0].project_slug is None


# --- org-admin connect form (HTML UI) -------------------------------------------------


from django.urls import reverse  # noqa: E402


def _index_url(org):
    return reverse("tasksources:index", kwargs={"org_slug": org.slug})


def _save_url(org):
    return reverse("tasksources:save_source", kwargs={"org_slug": org.slug})


def _org_with(org_factory, user_factory, membership_factory, role):
    org = org_factory()
    user = user_factory()
    membership_factory(org=org, user=user, role=role)
    return org, user


def _valid_post(**overrides):
    data = {
        "adapter_type": "taiga",
        "base_url": "https://taiga.example/",
        "project_selector": "proj",
        "api_token_input": "",
        "value_tag_pattern": "",
        "hours_field": "",
        "cash_field": "",
        "done_statuses_input": "",
    }
    data.update(overrides)
    return data


@pytest.mark.django_db
def test_index_connect_form_admin_only(org_factory, user_factory, membership_factory, client):
    org, admin_user = _org_with(org_factory, user_factory, membership_factory, MembershipRole.ADMIN)
    member = user_factory()
    membership_factory(org=org, user=member, role=MembershipRole.MEMBER)

    client.force_login(member)
    resp = client.get(_index_url(org))
    assert resp.status_code == 200
    assert 'name="base_url"' not in resp.content.decode()

    client.force_login(admin_user)
    resp = client.get(_index_url(org))
    assert resp.status_code == 200
    html = resp.content.decode()
    assert 'name="base_url"' in html
    assert 'name="api_token_input"' in html


@pytest.mark.django_db
def test_save_source_forbidden_for_member_and_steward(
    org_factory, user_factory, membership_factory, client
):
    org, _ = _org_with(org_factory, user_factory, membership_factory, MembershipRole.ADMIN)
    for role in (MembershipRole.MEMBER, MembershipRole.STEWARD):
        user = user_factory()
        membership_factory(org=org, user=user, role=role)
        client.force_login(user)
        resp = client.post(_save_url(org), _valid_post())
        assert resp.status_code == 403
    assert TaskSourceConfig.objects.count() == 0


@pytest.mark.django_db
def test_save_source_creates_with_token_and_default_statuses(
    settings, org_factory, user_factory, membership_factory, client
):
    settings.GOVKIT_SECRET_KEY = FERNET_KEY
    org, admin_user = _org_with(org_factory, user_factory, membership_factory, MembershipRole.ADMIN)
    client.force_login(admin_user)
    resp = client.post(_save_url(org), _valid_post(api_token_input="tok-123"))
    assert resp.status_code == 302

    src = TaskSourceConfig.objects.get(org=org)
    assert src.base_url == "https://taiga.example/"
    assert src.project_selector == "proj"
    assert src.api_token == "tok-123"
    # Empty done-statuses input falls back to the model default.
    assert src.done_statuses == ["done", "archived", "historical"]


@pytest.mark.django_db
def test_save_source_update_blank_token_keeps_existing(
    settings, org_factory, user_factory, membership_factory, client
):
    settings.GOVKIT_SECRET_KEY = FERNET_KEY
    org, admin_user = _org_with(org_factory, user_factory, membership_factory, MembershipRole.ADMIN)
    src = TaskSourceConfig.objects.create(
        org=org, base_url="https://old.example/", api_token="old-token"
    )
    client.force_login(admin_user)

    # Blank token input keeps the stored token; other fields update.
    resp = client.post(
        _save_url(org),
        _valid_post(
            source_id=str(src.pk),
            base_url="https://new.example/",
            done_statuses_input="done, shipped",
        ),
    )
    assert resp.status_code == 302
    src.refresh_from_db()
    assert src.base_url == "https://new.example/"
    assert src.api_token == "old-token"
    assert src.done_statuses == ["done", "shipped"]
    assert TaskSourceConfig.objects.count() == 1

    # A non-blank token input replaces it.
    client.post(_save_url(org), _valid_post(source_id=str(src.pk), api_token_input="rotated"))
    src.refresh_from_db()
    assert src.api_token == "rotated"


@pytest.mark.django_db
def test_save_source_cross_org_pk_404(
    settings, org_factory, user_factory, membership_factory, client
):
    settings.GOVKIT_SECRET_KEY = FERNET_KEY
    org, admin_user = _org_with(org_factory, user_factory, membership_factory, MembershipRole.ADMIN)
    other = org_factory()
    foreign = TaskSourceConfig.objects.create(
        org=other, base_url="https://other.example/", api_token="other-token"
    )
    client.force_login(admin_user)
    resp = client.post(_save_url(org), _valid_post(source_id=str(foreign.pk)))
    assert resp.status_code == 404
    foreign.refresh_from_db()
    assert foreign.base_url == "https://other.example/"


@pytest.mark.django_db
def test_index_never_echoes_saved_token(
    settings, org_factory, user_factory, membership_factory, client
):
    settings.GOVKIT_SECRET_KEY = FERNET_KEY
    org, admin_user = _org_with(org_factory, user_factory, membership_factory, MembershipRole.ADMIN)
    src = TaskSourceConfig.objects.create(
        org=org, base_url="https://taiga.example/", api_token="sup3r-secret-token"
    )
    client.force_login(admin_user)

    for url in (_index_url(org), f"{_index_url(org)}?source={src.pk}"):
        resp = client.get(url)
        assert resp.status_code == 200
        html = resp.content.decode()
        assert "sup3r-secret-token" not in html
    # The edit view shows a set/replace affordance instead of the token.
    assert "set (hidden)" in html


# --- sync_org: one bad source must not stop the others --------------------------------


def test_sync_org_keeps_going_when_one_source_fails(taiga_source, monkeypatch):
    """Regression: sync_org had no per-source guard, so the first tracker that raised
    aborted every remaining source — one dead tracker silently stopped an org's whole
    task pull, and the caller only saw a single failure."""
    first = taiga_source()
    org = first.org
    second = taiga_source(org=org, project_selector="proj2")

    def flaky(source):
        if source.pk == first.pk:
            raise RuntimeError("tracker is down")
        return services.SyncResult(source_id=source.pk, created=3)

    monkeypatch.setattr(services, "sync_source", flaky)

    results = services.sync_org(org)

    assert len(results) == 2
    by_source = {r.source_id: r for r in results}
    assert by_source[first.pk].errors == ["tracker is down"]
    assert by_source[first.pk].synced == 0
    assert by_source[second.pk].created == 3
    assert by_source[second.pk].errors == []
