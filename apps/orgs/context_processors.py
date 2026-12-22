"""Template context: expose the current org and GovKit's own sidebar."""

from .icons import icon
from .models import MembershipRole

# session[LAST_TAB_KEY] = {org_slug: tab url_name} — where this person was last
# working in each org.
LAST_TAB_KEY = "org_last_tab"
# session[LAST_ORG_KEY] = the org slug this person last opened a page of. The
# cohort top bar reads it (accounts/me `last_org`) on pages that name no org, so
# its Board / CRM / Org links stay on the same team from page to page.
LAST_ORG_KEY = "last_org"
# DashLayout.dashboard row holding which sidebar groups a person opened or shut.
NAV_LAYOUT = "nav"

# The sidebar's groups, in order: key, heading, open unless the person shut it.
# Data starts shut: setup a team does once, not every day.
GROUPS = (
    ("own", "Ownership", True),
    ("team", "Team", True),
    ("data", "Data", False),
)


def _is_superuser(request):
    user = getattr(request, "user", None)
    return bool(user and user.is_authenticated and user.is_superuser)


def _folds(request):
    """{group key: open?} the person chose, from their DashLayout row."""
    user = getattr(request, "user", None)
    if not (user and user.is_authenticated):
        return {}
    from apps.accounts.models import DashLayout

    row = DashLayout.objects.filter(user=user, dashboard=NAV_LAYOUT).only("layout").first()
    opened = (row.layout or {}).get("open") if row else None
    return opened if isinstance(opened, dict) else {}


def nav(request):
    """
    Adds `current_org`, `nav_tabs` and `nav_groups` to every template.

    nav_tabs is the single list of GovKit's org pages a person may open: {label,
    url_name, active, group, icon}. base.html draws it as the left sidebar, one
    accordion per group (nav_groups); orgs.views.open_org checks remembered tabs
    against it. Each tab follows the permission rule its own view enforces.
    """
    org = getattr(request, "org", None)
    rm = getattr(request, "resolver_match", None)
    namespace = getattr(rm, "namespace", "")
    view_name = getattr(rm, "view_name", "")
    membership = getattr(request, "membership", None)
    role = membership.role if membership is not None else None
    superuser = _is_superuser(request)
    is_admin = superuser or role == MembershipRole.ADMIN

    def tab(label, url_name, active, group, icon_name):
        return {
            "label": label,
            "url_name": url_name,
            "active": active,
            "group": group,
            "icon": icon(icon_name),
        }

    tabs = [
        tab(label, url_name, namespace == ns, "own", icon_name)
        for label, url_name, ns, icon_name in (
            ("Pie", "pie:index", "pie", "chart-pie"),
            ("Drops", "drops:index", "drops", "droplet"),
            ("Cap table", "captable:index", "captable", "table"),
            ("Votes", "votes:index", "votes", "check-to-slot"),
            ("Committee", "sortition:index", "sortition", "people-group"),
        )
    ]
    # Projects is an optional module: the tab appears only once the org uses it.
    if org is not None:
        from apps.projects.models import Project

        if Project.objects.for_org(org).exists():
            tabs.append(
                tab("Projects", "projects:index", namespace == "projects", "own", "diagram-project")
            )
    # Members and the join page: admins (and superusers, as _require_admin allows).
    if is_admin:
        tabs.append(tab("Members", "orgs:members", view_name == "orgs:members", "team", "users"))
        # The page people join through. ONE tab, named for what it is.
        tabs.append(
            tab("Your page", "orgs:settings", view_name == "orgs:settings", "team", "id-card")
        )
    # Tool access: admins, and members an admin allowed to grant it (access.services).
    if is_admin or (membership is not None and membership.can_grant_access):
        tabs.append(tab("Access", "access:index", namespace == "access", "team", "key"))
    # Task sources and import: admins and stewards (tasksources._is_steward,
    # exports._may_import).
    if is_admin or role == MembershipRole.STEWARD:
        tabs.append(
            tab("Task sources", "tasksources:index", namespace == "tasksources", "data", "plug")
        )
        tabs.append(
            tab(
                "Import / export",
                "exports:index",
                namespace == "exports",
                "data",
                "arrow-right-arrow-left",
            )
        )

    groups = []
    if org is not None:
        folds = _folds(request)
        for key, heading, default_open in GROUPS:
            items = [t for t in tabs if t["group"] == key]
            if not items:
                continue
            current = any(t["active"] for t in items)
            groups.append(
                {
                    "key": key,
                    "heading": heading,
                    "items": items,
                    # The group holding this page is always open.
                    "open": current or bool(folds.get(key, default_open)),
                }
            )

    # Remember which tool this person was last using in this org, so coming back
    # to the org lands where they left off instead of always on the pie. Read on
    # the way in by orgs.views.open_org; only GETs count, so a form post that
    # redirects elsewhere never decides where "the org" means.
    if org is not None and request.method == "GET":
        here = next((t for t in tabs if t["active"]), None)
        if here is not None:
            last = request.session.get(LAST_TAB_KEY) or {}
            if last.get(org.slug) != here["url_name"]:
                last[org.slug] = here["url_name"]
                request.session[LAST_TAB_KEY] = last
        if membership is not None and request.session.get(LAST_ORG_KEY) != org.slug:
            request.session[LAST_ORG_KEY] = org.slug

    from django.conf import settings

    return {
        "current_org": org,
        "nav_tabs": tabs,
        "nav_groups": groups,
        # The cohort's thin cross-app menu (workers.vc ships it); empty = not mounted.
        "cohort_nav_src": settings.COHORT_NAV_SRC,
        "site_nav_src": settings.SITE_NAV_SRC,
        # Stamped as data-vc-org so the menu knows which org is the accelerator.
        "accelerator_org_slug": settings.ACCELERATOR_ORG_SLUG,
    }
