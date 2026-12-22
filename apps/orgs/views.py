"""
orgs views: landing / org picker, dashboard, the onboarding wizard, and the member/roles
admin (invites + role/rate management).

Org-scoped views (dashboard, members, invites, roles) live under /o/<org_slug>/ so
OrgContextMiddleware sets request.org / request.membership. Admin-only actions are gated
with `_require_admin`. Every UI action here has a matching DRF endpoint in api.py.
"""

from __future__ import annotations

import logging
from datetime import date

from django.conf import settings
from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.exceptions import PermissionDenied
from django.db import transaction
from django.db.models import Count, ProtectedError
from django.http import Http404
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.views.decorators.http import require_POST

from apps.accounts.views import straight_to_linkedtrust
from apps.commons import pictures, storage

from .amebo import provision_membership
from .doorway import wall_people_without_accounts
from .equity import (
    EquityLocked,
    EquityRefused,
    set_member_starting_total,
    set_sponsor_fixed_total,
    set_sponsor_pct_total,
)
from .forms import (
    GrantValueForm,
    InviteForm,
    MemberUpdateForm,
    OnboardingForm,
    OrgLinkForm,
    OrgPictureForm,
    OrgPostForm,
    OrgQuoteForm,
    OrgRateForm,
    OrgSettingsForm,
    SetSponsorStakeForm,
    SetStartingValueForm,
    SponsorGrantForm,
    TeamLinkForm,
)
from .genesis import MODULES, module_of, modules_for, start_genesis, toggle_item
from .sitepull import SiteUnreachable, fetch_profile
from .invites import (
    LINK_SESSION_KEY,
    SESSION_KEY,
    InviteError,
    accept_invite_for_user,
    accept_would_join,
    cohort_front_door_url,
    find_join_link,
    get_invite_for_accept,
    join_via_link,
    landing_after_accept,
    link_join_url,
    needs_linkedtrust,
)
from .models import (
    Cohort,
    ExternalHolder,
    Invite,
    InviteKind,
    InviteLink,
    InviteStatus,
    Membership,
    MembershipRole,
    POSTS_MINIMUM,
    OpeningBalance,
    Org,
    OrgLink,
    OrgPicture,
    OrgPost,
    OrgQuote,
    OrgStake,
    PiePhase,
)

logger = logging.getLogger(__name__)


def landing(request):
    """Public landing + org picker. Shows the current user's orgs if logged in.

    With exactly one org there is nothing to pick, so go straight to it: its HQ
    when there is one (settings.HQ_URL), else its dashboard (which bounces to the
    cohort front door if configured). Superusers,
    who see every org, keep the picker so they can reach cross-org oversight.
    """
    my_orgs = []
    if request.user.is_authenticated:
        my_orgs = list(
            Org.objects.all()
            if request.user.is_superuser
            else Org.objects.filter(memberships__user=request.user).distinct()
        )
        if not request.user.is_superuser and len(my_orgs) == 1:
            slug = my_orgs[0].slug
            if settings.HQ_URL:
                return redirect(settings.HQ_URL.format(org_slug=slug))
            return redirect("orgs:dashboard", org_slug=slug)
    elif straight_to_linkedtrust():
        return redirect("accounts:login")
    return render(
        request,
        "orgs/landing.html",
        {
            "my_orgs": my_orgs,
            "is_accelerator_admin": _is_accelerator_admin(request.user),
            # The mentors page is for the people who book mentors.
            "is_org_admin": _is_any_org_admin(request.user),
        },
    )


def about_org(request, org_slug):
    """Public "About <org>" stub. A non-member who reaches an org's internal
    pages is redirected here (by OrgContextMiddleware) instead of a raw 403 —
    a friendly page with the org's name and a way to ask to join. Exempt from
    the org membership gate (it IS the page non-members land on)."""
    org = get_object_or_404(Org, slug=org_slug)
    apply_url = (
        settings.ORG_APPLY_URL
        or settings.COHORT_POOL_LANDING
        or settings.PUBLIC_BASE_URL
        or reverse("orgs:landing")
    )
    return render(request, "orgs/about.html", {"org": org, "apply_url": apply_url})


about_org.org_context_exempt = True  # non-members must be able to load it


def _is_accelerator_admin(user):
    """True for a superuser, or an admin of the accelerator org (the org whose
    slug is settings.ACCELERATOR_ORG_SLUG). Empty slug => superusers only."""
    if not user.is_authenticated:
        return False
    if user.is_superuser:
        return True
    slug = settings.ACCELERATOR_ORG_SLUG
    if not slug:
        return False
    return Membership.objects.filter(org__slug=slug, user=user, role=MembershipRole.ADMIN).exists()


def _is_any_org_admin(user):
    """True for someone who runs a team here (or a superuser).

    Deliberately narrower than membership: pool people and ordinary members do
    not see mentors' calendars yet (golda 2026-07-27). Widening this is a
    one-line change when the cohort is ready for it.
    """
    if not user.is_authenticated:
        return False
    if user.is_superuser:
        return True
    return Membership.objects.filter(user=user, role=MembershipRole.ADMIN).exists()


@login_required
def mentors(request):
    """The cohort's mentors, with the calendars they shared.

    A mentor's booking link is not on their public wall card: they offered time
    to this cohort, not to the internet. So it lives behind sign-in and is shown
    to the people who run teams — the ones who book mentors.
    """
    from .doorway import mentors as fetch_mentors

    if not _is_any_org_admin(request.user):
        raise PermissionDenied("Mentors' calendars are for team admins.")
    people, problem = fetch_mentors()
    return render(
        request,
        "orgs/mentors.html",
        {"mentors": people, "problem": problem, "lt_api": settings.LINKEDTRUST_URL},
    )


@login_required
def all_teams(request):
    """Cross-org oversight for accelerator admins: every team at a glance.
    Not a superuser tool — an admin of the accelerator org sees all orgs
    without being made a superuser. Others get 403."""
    if not _is_accelerator_admin(request.user):
        raise PermissionDenied("This overview is for accelerator admins.")
    orgs = Org.objects.annotate(member_count=Count("memberships")).order_by("display_name")
    return render(request, "orgs/all_teams.html", {"orgs": orgs})


@login_required
def open_org(request, org_slug):
    """Go to this org, meaning the tool this person was last using in it.

    Everything that points at "the org" from outside GovKit lands here, because
    outside menus cannot know where someone left off. Falls back to the pie,
    which is what those links used to hardcode.

    The remembered value is only ever used if it is still a real tab for this
    person: a name in a session is not permission, and a stale one (Members
    after losing admin, a module the org stopped using) must not survive.
    """
    from .context_processors import LAST_TAB_KEY, nav

    remembered = (request.session.get(LAST_TAB_KEY) or {}).get(org_slug)
    allowed = {t["url_name"] for t in nav(request)["nav_tabs"]}
    target = remembered if remembered in allowed else "pie:index"
    return redirect(target, org_slug=org_slug)


def dashboard(request, org_slug):
    """
    Org home. On a cohort deployment the workers.vc dash IS the org's home
    (golda 2026-07-22: /o/<slug>/ lands on the Dash) — the GovKit tool pages
    stay at their own tab URLs. Standalone GovKit keeps this page. Venture
    orgs get the module checklist; the pie shows once anything is issued.
    """
    from .invites import cohort_front_door_url

    front_door = cohort_front_door_url(request.org)
    if front_door:
        return redirect(front_door)

    from apps.pie.services import compute_pie
    from apps.pie.views import _svg_segments

    pie = compute_pie(request.org)
    return render(
        request,
        "orgs/dashboard.html",
        {
            "member_count": Membership.objects.filter(org=request.org).count(),
            "modules": modules_for(request.org),
            # The nudge to fill in the page people join through. Shown to
            # everyone: the whole team benefits from it being filled in, and
            # a member who cannot edit it can still tell an admin.
            "profile_todo": not request.org.profile_ready,
            "profile_checklist": request.org.profile_checklist(),
            "join_page_url": _join_page_url(request.org),
            "pie": pie if pie.total > 0 else None,
            "segments": _svg_segments(pie) if pie.total > 0 else [],
            # GovKit's own origin + base path, for the <govkit-welcome> card's data-up.
            "embed_up": request.build_absolute_uri(reverse("orgs:landing")).rstrip("/"),
        },
    )


@login_required
@require_POST
def checklist_toggle(request, org_slug, item_key):
    """Check/uncheck a genesis item. Any member; records who and when."""
    if request.membership is None and not request.user.is_superuser:
        raise PermissionDenied("Only members may work the checklist.")
    done, _entry = toggle_item(request.org, item_key, request.user)
    if done is None:
        raise Http404("No such checklist item.")
    return redirect(
        f"{reverse('orgs:dashboard', kwargs={'org_slug': request.org.slug})}"
        f"#module-{module_of(item_key)}"
    )


@login_required
@require_POST
def checklist_seed(request, org_slug):
    """Admin starts the path for an org that is not on it yet (only
    founder-created ventures start automatically)."""
    _require_admin(request)
    if request.org.genesis_started_at is None:
        start_genesis(request.org)
        messages.success(request, "The path is ready. Start anywhere.")
    return redirect("orgs:dashboard", org_slug=request.org.slug)


@login_required
def cohort_progress_view(request, cohort_slug):
    """
    Every team in one cohort, as program staff and mentors see it.

    Not org-scoped: the URL carries a cohort, not an org, so the middleware sets
    no request.org and access is decided in apps.orgs.cohorts (staff by
    membership, mentors by their accepted invite — never by a governance role).
    """
    from .cohorts import can_view_cohort, cohort_progress, item_skip_counts

    cohort = get_object_or_404(Cohort, slug=cohort_slug)
    if not can_view_cohort(request.user, cohort):
        raise PermissionDenied("This overview is for the program's staff and mentors.")
    rows = cohort_progress(cohort)
    return render(
        request,
        "orgs/cohort_progress.html",
        {
            "cohort": cohort,
            "rows": rows,
            "module_keys": [key for key, _label, _week, _items in MODULES],
            "modules_meta": [
                {"key": key, "label": label, "week": week} for key, label, week, _i in MODULES
            ],
            "skips": item_skip_counts(cohort),
        },
    )


@login_required
def onboarding(request):
    """One-flow org setup: create Org + ValuationConfig + admin Membership, land on Members.

    This is the deliberate, self-serve way to mint a venture — the path for
    someone in the applicant pool who is bringing their own thing rather than
    waiting on a BYOV invite (golda 2026-07-25). It therefore has to finish the
    SAME two steps the invite path does in create_venture_org(), or the founder
    ends up an admin of a GovKit shell with nothing behind it:

      * start_genesis(org) — without it genesis_started_at is NULL, and the
        whole module checklist is inert (toggle_item refuses every item).
      * provision_membership(...) — the ping that tells amebo the org exists,
        which is what queues earnkit add-team: the team's Odoo CRM database,
        Taiga project, amebo instance and route. Skipping it was why a
        self-serve org had no tools at all while an invited one did.
    """
    if request.method == "POST":
        form = OnboardingForm(request.POST)
        if form.is_valid():
            org = form.save(request.user)
            start_genesis(org)
            # After commit, outside any transaction — network I/O never holds one
            # open (same rule as invites.accept_invite_for_user). Never raises.
            user = request.user
            transaction.on_commit(lambda: provision_membership(org, user, MembershipRole.ADMIN))
            messages.success(
                request,
                f"{org.display_name} is ready. Now the important part: invite your members.",
            )
            return redirect("orgs:members", org_slug=org.slug)
    else:
        form = OnboardingForm()
    return render(request, "orgs/onboarding.html", {"form": form})


# --- Member / roles admin --------------------------------------------------------------


def _is_org_admin(request):
    """True for org admins and superusers."""
    if request.user.is_authenticated and request.user.is_superuser:
        return True
    membership = request.membership
    return membership is not None and membership.role == MembershipRole.ADMIN


def _require_admin(request):
    """Allow org admins (and superusers). Raise PermissionDenied otherwise."""
    if not _is_org_admin(request):
        raise PermissionDenied("Only organization admins may manage members.")


def _invite_share_link(request, invite):
    """The one shareable URL for an invite — doorway page or direct accept."""
    if invite.doorway and settings.DOORWAY_BASE_URL:
        return f"{settings.DOORWAY_BASE_URL}{invite.code}/"
    return request.build_absolute_uri(reverse("orgs:accept_invite", kwargs={"code": invite.code}))


@login_required
def members(request, org_slug):
    """Admin UI: list members with role + rate controls, org-wide rate, and an invite form."""
    _require_admin(request)
    wall_people, wall_problem = wall_people_without_accounts()
    memberships = (
        Membership.objects.filter(org=request.org)
        .select_related("user", "org")
        .order_by("user__email")
    )
    # Current pie stake per member, so the admin sees the effect of a grant
    # (share %) and each member's granted starting value in the same row.
    from apps.pie.services import compute_pie

    pie = compute_pie(request.org)
    # Members only: a sponsor slice has no membership_id and belongs to the sponsor
    # panel below, not to a member row.
    slice_by_member = {s.membership_id: s for s in pie.slices if s.membership_id is not None}
    for m in memberships:
        pie_slice = slice_by_member.get(m.id)
        m.share_pct = pie_slice.share_pct if pie_slice else None
        m.opening_total = pie_slice.opening_total if pie_slice else None
    invites = list(Invite.objects.filter(org=request.org).order_by("-created_at"))
    for invite in invites:
        # Live links stay copyable from the ledger; dead ones show none.
        invite.share_link = _invite_share_link(request, invite) if invite.can_accept else ""
    # If we just minted one, surface it directly so the inviter copies its exact link
    # here — not by hunting the ledger below.
    minted_code = request.GET.get("minted")
    minted_invite = (
        next((i for i in invites if i.code == minted_code), None) if minted_code else None
    )
    # Shared links: one URL for a whole group. Every one of this org's, newest
    # first, so an admin sees what is out there and can shut any of them.
    team_links = list(
        InviteLink.objects.filter(org=request.org).annotate(use_count=Count("invites"))
    )
    for link in team_links:
        link.join_url = link_join_url(link, request)
    return render(
        request,
        "orgs/members.html",
        {
            "memberships": memberships,
            "roles": MembershipRole.choices,
            "unit_name": request.org.unit_name,
            "invite_form": InviteForm(),
            "team_links": team_links,
            "team_link_form": TeamLinkForm(),
            "new_link_code": request.GET.get("link", ""),
            "invites": invites,
            "minted_invite": minted_invite,
            # Whether a picture can be uploaded here at all — see _picture_field.html.
            "uploads_on": storage.configured(),
            # People already on the wall who have no account yet. Picking one
            # fills the form from what they wrote there and ties the invite to
            # the claim they made, so nobody is asked to attest twice.
            "wall_people": wall_people,
            "wall_problem": wall_problem,
            # Sponsors of THIS org, if any. They hold equity here but no membership, so
            # they have no row in the table above and would otherwise be invisible to
            # the admin looking at who owns what.
            "sponsor_slices": [s for s in pie.slices if s.is_sponsor],
            "sponsor_form": SponsorGrantForm(org=request.org),
            # The grant forms speak differently before and after lock-in: part of the
            # starting split vs new equity that dilutes.
            "pie_locked": request.org.pie_phase == PiePhase.LOCKED,
            # Nothing to grant to until a company exists; the panel says so rather
            # than showing a form whose only choice is empty.
            "has_external_holders": ExternalHolder.objects.exists(),
            "pie_total": pie.total,
            "doorway_enabled": bool(settings.DOORWAY_BASE_URL),
            "rate_form": OrgRateForm(
                initial={"default_hourly_rate": request.org.default_hourly_rate}
            ),
            # GovKit's own origin + base path, for the <govkit-access> card's data-up.
            "embed_up": request.build_absolute_uri(reverse("orgs:landing")).rstrip("/"),
        },
    )


def _settings_initial(org):
    """Prefill the settings form from the stored profile (list fields → textareas)."""
    socials = "\n".join(
        (s.get("label", "") + " " + s.get("url", "")).strip()
        for s in (org.socials or [])
        if isinstance(s, dict) and s.get("url")
    )
    repos = [r for r in (org.repos or []) if isinstance(r, dict) and r.get("url")]
    main = next((r["url"] for r in repos if r.get("is_main")), "")
    if not main and repos:
        main = repos[0]["url"]
    other = "\n".join(r["url"] for r in repos if r["url"] != main)
    return {
        "display_name": org.display_name,
        "website": org.website,
        "tagline": org.tagline,
        "pitch": org.pitch,
        "looking_for": "\n".join(
            f"{a['role']}: {a['detail']}" if a["detail"] else a["role"] for a in org.asks
        ),
        "logo_url": org.logo_url,
        "cover_image_url": org.cover_image_url,
        "socials": socials,
        "main_repo": main,
        "other_repos": other,
        "calendar_url": org.calendar_url,
        "calendar_public": org.calendar_public,
        "chat_url": org.chat_url,
        "pie_url": org.pie_url,
        "pie_as_of": org.pie_as_of,
    }


@login_required
def org_settings(request, org_slug):
    """The team's join page: name, site, what you are building, who you need.

    Admins edit it. Any member may LOOK — the team's dash points everyone here,
    and a member who followed that link should see their team's page and the
    link to share, not a permission error. Saving stays admin-only.
    """
    org = request.org
    if not _is_org_admin(request):
        return _render_settings(request, org, OrgSettingsForm(initial=_settings_initial(org)))
    if request.method == "POST":
        form = OrgSettingsForm(request.POST, request.FILES)
        if form.is_valid():
            # An uploaded picture replaces whatever URL was in the field beside
            # it: the admin just chose the picture, and two answers to one
            # question would have to be resolved by guessing.
            pics = {
                "logo_url": form.cleaned_data["logo_url"],
                "cover_image_url": form.cleaned_data["cover_image_url"],
            }
            for field, url_field, folder, what in (
                ("logo", "logo_url", "org-logos", "Your logo"),
                ("cover_image", "cover_image_url", "org-pictures", "Your picture"),
            ):
                upload = form.cleaned_data.get(field)
                if not upload:
                    continue
                stored = pictures.store(upload, prefix=f"{folder}/{org.slug}", what=what)
                if not stored:
                    messages.error(request, pictures.failed_message(what))
                    return _render_settings(request, org, form)
                pics[url_field] = stored
            org.display_name = form.cleaned_data["display_name"].strip() or org.display_name
            org.website = form.cleaned_data["website"]
            org.tagline = form.cleaned_data["tagline"].strip()
            org.pitch = form.cleaned_data["pitch"].strip()
            org.looking_for = form.looking_for_list()
            org.logo_url = pics["logo_url"]
            org.cover_image_url = pics["cover_image_url"]
            org.socials = form.socials_list()
            org.repos = form.repos_list()
            org.calendar_url = form.cleaned_data["calendar_url"]
            org.calendar_public = form.cleaned_data["calendar_public"]
            org.chat_url = form.cleaned_data["chat_url"]
            org.pie_url = form.cleaned_data["pie_url"]
            org.pie_as_of = form.cleaned_data["pie_as_of"]
            org.save(
                update_fields=[
                    "display_name",
                    "website",
                    "tagline",
                    "pitch",
                    "looking_for",
                    "logo_url",
                    "cover_image_url",
                    "socials",
                    "repos",
                    "calendar_url",
                    "calendar_public",
                    "chat_url",
                    "pie_url",
                    "pie_as_of",
                    "updated_at",
                ]
            )
            messages.success(request, "Org settings saved.")
            return redirect("orgs:settings", org_slug=org.slug)
        messages.error(request, "Please check the settings and try again.")
        return _render_settings(request, org, form)
    else:
        form = OrgSettingsForm(initial=_settings_initial(org))
    return _render_settings(request, org, form)


def _join_page_initial(org):
    """Prefill the join-page form from the stored profile."""
    return {
        "display_name": org.display_name,
        "tagline": org.tagline,
        "pitch": org.pitch,
        "looking_for": "\n".join(
            f"{a['role']}: {a['detail']}" if a["detail"] else a["role"] for a in org.asks
        ),
        "website": org.website,
        "logo_url": org.logo_url,
        "cover_image_url": org.cover_image_url,
        "socials": "\n".join(
            (s.get("label", "") + " " + s.get("url", "")).strip()
            for s in (org.socials or [])
            if isinstance(s, dict) and s.get("url")
        ),
    }


def _join_page_url(org):
    """The one link the team shares. It lives on workers.vc, not here."""
    base = (settings.VENTURE_PAGE_BASE_URL or "").rstrip("/")
    return f"{base}/{org.slug}/" if base else ""


def _render_settings(request, org, form, pulled_from=""):
    return render(
        request,
        "orgs/settings.html",
        {
            "form": form,
            "org": org,
            "checklist": org.profile_checklist(),
            "profile_ready": org.profile_ready,
            "join_page_url": _join_page_url(org),
            "pulled_from": pulled_from,
            "can_edit": _is_org_admin(request),
            # No bucket configured means no upload control — better than a
            # picker that always answers "uploads are not set up".
            "uploads_on": storage.configured(),
            # The three lists a team adds to one at a time, each with its own
            # little form. They are not part of OrgSettingsForm: a list of rows
            # with an order is not a text field, and an admin adding a picture
            # should not be re-saving their pitch to do it.
            "pictures": org.pictures.all(),
            "links": org.links.all(),
            "posts": org.posts.all()[:12],
            "quotes": org.quotes.all(),
            "picture_form": OrgPictureForm(),
            "link_form": OrgLinkForm(),
            "post_form": OrgPostForm(),
            "quote_form": OrgQuoteForm(),
            "posts_minimum": POSTS_MINIMUM,
        },
    )


def _next_sort(rows):
    """Put a new row at the end of the list it joins."""
    return max((r.sort for r in rows), default=0) + 1


@login_required
@require_POST
def picture_add(request, org_slug):
    """Add one picture to the team's page. Uploaded, or a link to one."""
    org = request.org
    if not _is_org_admin(request):
        raise PermissionDenied
    form = OrgPictureForm(request.POST, request.FILES)
    if not form.is_valid():
        messages.error(request, _first_problem(form) or "Choose a picture or paste a link to one.")
        return redirect("orgs:settings", org_slug=org.slug)
    url = form.cleaned_data["picture_url"]
    thumb = ""
    upload = form.cleaned_data.get("picture")
    if upload:
        url, thumb = pictures.store_pair(
            upload, prefix=f"org-pictures/{org.slug}", what="Your picture"
        )
        if not url:
            messages.error(request, pictures.failed_message("Your picture"))
            return redirect("orgs:settings", org_slug=org.slug)
    OrgPicture.objects.create(
        org=org,
        url=url,
        thumb_url=thumb,
        caption=form.cleaned_data["caption"].strip(),
        sort=_next_sort(org.pictures.all()),
    )
    messages.success(request, "Picture added.")
    return redirect("orgs:settings", org_slug=org.slug)


@login_required
@require_POST
def picture_remove(request, org_slug, picture_id):
    """Take a picture off the page. The file stays in the bucket."""
    if not _is_org_admin(request):
        raise PermissionDenied
    OrgPicture.objects.filter(org=request.org, pk=picture_id).delete()
    messages.success(request, "Picture removed.")
    return redirect("orgs:settings", org_slug=request.org.slug)


@login_required
@require_POST
def link_add(request, org_slug):
    """Add something the team made to the row of cards on their page."""
    org = request.org
    if not _is_org_admin(request):
        raise PermissionDenied
    form = OrgLinkForm(request.POST, request.FILES)
    if not form.is_valid():
        messages.error(request, _first_problem(form) or "That link needs a name and a URL.")
        return redirect("orgs:settings", org_slug=org.slug)
    image_url = form.cleaned_data["image_url"]
    upload = form.cleaned_data.get("image")
    if upload:
        image_url = pictures.store(upload, prefix=f"org-links/{org.slug}", what="That picture")
        if not image_url:
            messages.error(request, pictures.failed_message("That picture"))
            return redirect("orgs:settings", org_slug=org.slug)
    OrgLink.objects.create(
        org=org,
        title=form.cleaned_data["title"].strip(),
        url=form.cleaned_data["url"],
        image_url=image_url,
        sort=_next_sort(org.links.all()),
    )
    messages.success(request, "Added.")
    return redirect("orgs:settings", org_slug=org.slug)


@login_required
@require_POST
def link_remove(request, org_slug, link_id):
    if not _is_org_admin(request):
        raise PermissionDenied
    OrgLink.objects.filter(org=request.org, pk=link_id).delete()
    messages.success(request, "Removed.")
    return redirect("orgs:settings", org_slug=request.org.slug)


@login_required
@require_POST
def post_add(request, org_slug):
    """Say what happened. Their words, dated the day it happened."""
    org = request.org
    if not _is_org_admin(request):
        raise PermissionDenied
    form = OrgPostForm(request.POST, request.FILES)
    if not form.is_valid():
        messages.error(request, _first_problem(form) or "Say what happened.")
        return redirect("orgs:settings", org_slug=org.slug)
    image_url, thumb = "", ""
    upload = form.cleaned_data.get("image")
    if upload:
        image_url, thumb = pictures.store_pair(
            upload, prefix=f"org-posts/{org.slug}", what="That picture"
        )
        if not image_url:
            messages.error(request, pictures.failed_message("That picture"))
            return redirect("orgs:settings", org_slug=org.slug)
    OrgPost.objects.create(
        org=org,
        words=form.cleaned_data["words"].strip(),
        happened_on=form.cleaned_data.get("happened_on") or date.today(),
        image_url=image_url,
        thumb_url=thumb,
        link_url=form.cleaned_data["link_url"],
    )
    messages.success(request, "Posted.")
    return redirect("orgs:settings", org_slug=org.slug)


@login_required
@require_POST
def post_remove(request, org_slug, post_id):
    if not _is_org_admin(request):
        raise PermissionDenied
    OrgPost.objects.filter(org=request.org, pk=post_id).delete()
    messages.success(request, "Removed.")
    return redirect("orgs:settings", org_slug=request.org.slug)


@login_required
@require_POST
def quote_add(request, org_slug):
    """Add something said about the team. Stored as typed, never edited by us."""
    org = request.org
    if not _is_org_admin(request):
        raise PermissionDenied
    form = OrgQuoteForm(request.POST)
    if not form.is_valid():
        messages.error(request, _first_problem(form) or "Say what was said.")
        return redirect("orgs:settings", org_slug=org.slug)
    OrgQuote.objects.create(
        org=org,
        words=form.cleaned_data["words"].strip(),
        said_by=form.cleaned_data["said_by"].strip(),
        source_url=form.cleaned_data["source_url"],
        sort=_next_sort(org.quotes.all()),
    )
    messages.success(request, "Added.")
    return redirect("orgs:settings", org_slug=org.slug)


@login_required
@require_POST
def quote_remove(request, org_slug, quote_id):
    if not _is_org_admin(request):
        raise PermissionDenied
    OrgQuote.objects.filter(org=request.org, pk=quote_id).delete()
    messages.success(request, "Removed.")
    return redirect("orgs:settings", org_slug=request.org.slug)


def _first_problem(form) -> str:
    """The first thing wrong, in the words the form used. Nothing invented."""
    for errors in form.errors.values():
        if errors:
            return errors[0]
    return ""


@login_required
@require_POST
def profile_pull(request, org_slug):
    """Read the team's own site and put the drafts in the form, unsaved.

    Nothing is written here. The admin sees their own words in editable fields
    and presses save, or does not. A pull never overwrites a field they have
    already filled in on this screen.
    """
    _require_admin(request)
    org = request.org
    typed = OrgSettingsForm(request.POST)
    typed.is_valid()
    current = {**_settings_initial(org), **{k: v for k, v in typed.data.items()}}
    source = (typed.data.get("website") or org.website or "").strip()

    try:
        drafted = fetch_profile(source)
    except SiteUnreachable as exc:
        messages.error(request, str(exc))
        return _render_settings(request, org, OrgSettingsForm(initial=current))

    for field in ("display_name", "tagline", "pitch", "website", "logo_url", "cover_image_url"):
        if not (current.get(field) or "").strip() and drafted.get(field):
            current[field] = drafted[field]
    if not (current.get("socials") or "").strip() and drafted.get("socials"):
        current["socials"] = "\n".join(f"{s['label']} {s['url']}" for s in drafted["socials"])

    messages.success(request, "Pulled from your site. Edit anything, then save.")
    return _render_settings(
        request, org, OrgSettingsForm(initial=current), pulled_from=drafted.get("website", "")
    )


@login_required
@require_POST
def invite_create(request, org_slug):
    """
    Admin mints a magic-link invite. Doorway invites link to the public commitment page
    (which resolves the code via the S2S API); direct invites link straight to accept.
    """
    _require_admin(request)
    form = InviteForm(request.POST, request.FILES)
    if not form.is_valid():
        messages.error(request, "Please correct the invite details.")
        return redirect("orgs:members", org_slug=request.org.slug)

    data = form.cleaned_data
    image_url = data.get("image_url", "")
    if data.get("image"):
        image_url = pictures.store(
            data["image"], prefix=f"invite-pictures/{request.org.slug}", what="Their picture"
        )
        if not image_url:
            messages.error(request, pictures.failed_message("Their picture"))
            return redirect("orgs:members", org_slug=request.org.slug)
    invite = Invite.objects.create(
        org=request.org,
        # BYOV overrides this to Admin on save: a founder owns the venture they bring.
        role=data["role"],
        audience=data["audience"],
        kind=data["kind"],
        name=data.get("name", ""),
        email=data.get("email", ""),
        link=data.get("link", ""),
        image_url=image_url,
        venture_name=data.get("venture_name", ""),
        venture_url=data.get("venture_url", ""),
        drafted_statement=data.get("drafted_statement", ""),
        drafted_social_post=data.get("drafted_social_post", ""),
        doorway=bool(settings.DOORWAY_BASE_URL),  # one flow: doorway whenever configured
        created_by=request.user,
    )
    if data.get("already_committed"):
        # Special case: skip the attestation entirely. Born committed so the doorway
        # shows the accept step directly — no new claim is written. The org is still
        # provisioned on accept, and login attaches them to their existing account.
        invite.mark_committed(claim_id=data.get("committed_claim_id"))
    skipped = " (attestation skipped — already committed)" if data.get("already_committed") else ""
    messages.success(
        request,
        f"Invite minted for {invite.name or invite.email or 'your invitee'}{skipped} — "
        f"here is the link to share.",
    )
    url = reverse("orgs:members", kwargs={"org_slug": request.org.slug})
    return redirect(f"{url}?minted={invite.code}")


@login_required
@require_POST
def team_link_create(request, org_slug):
    """Admin opens a shared team link: anyone with it joins as a member until it lapses."""
    _require_admin(request)
    form = TeamLinkForm(request.POST)
    if not form.is_valid():
        for error in form.non_field_errors() or ["Please correct the link details."]:
            messages.error(request, error)
        return redirect(
            reverse("orgs:members", kwargs={"org_slug": request.org.slug}) + "#team-link"
        )
    data = form.cleaned_data
    link = InviteLink.objects.create(
        org=request.org,
        kind=InviteKind.ORG,
        role=MembershipRole.MEMBER,
        label=data.get("label", ""),
        max_uses=data.get("max_uses"),
        expires_at=data["expires_at"],
        created_by=request.user,
    )
    return redirect(
        reverse("orgs:members", kwargs={"org_slug": request.org.slug})
        + f"?link={link.code}#team-link"
    )


@login_required
@require_POST
def team_link_close(request, org_slug, link_id):
    """Admin shuts a shared link. Nobody new gets in; everyone already in stays."""
    _require_admin(request)
    link = InviteLink.objects.filter(org=request.org, id=link_id).first()
    if link is None:
        messages.error(request, "That link was not found.")
    else:
        link.active = False
        link.save(update_fields=["active"])
        messages.success(
            request, f"Link {link.label or link.code} closed. Members who joined stay."
        )
    return redirect(reverse("orgs:members", kwargs={"org_slug": request.org.slug}) + "#team-link")


@login_required
@require_POST
def invite_revoke(request, org_slug, invite_id):
    """Admin kills a live invite link. Accepted invites are past revoking."""
    _require_admin(request)
    invite = Invite.objects.filter(org=request.org, id=invite_id).first()
    if invite is None:
        messages.error(request, "That invite was not found.")
    elif invite.status == InviteStatus.ACCEPTED:
        messages.error(request, "That invite was already accepted — remove the member instead.")
    else:
        invite.mark_revoked()
        messages.success(
            request, f"Invite for {invite.name or invite.email or invite.code} revoked."
        )
    return redirect("orgs:members", org_slug=request.org.slug)


@login_required
@require_POST
def invite_delete(request, org_slug, invite_id):
    """Admin permanently removes an invite row — for junk/test invites that
    should not linger in the list. Works on any status (revoking only hides a
    live link; deleting drops the record). Removing the invite never touches a
    membership: accept creates a Membership as its own row, so a member who
    already joined stays a member; this only clears the invite record."""
    _require_admin(request)
    invite = Invite.objects.filter(org=request.org, id=invite_id).first()
    if invite is None:
        messages.error(request, "That invite was not found.")
    else:
        who = invite.name or invite.email or invite.code
        invite.delete()
        messages.success(request, f"Invite for {who} deleted.")
    return redirect("orgs:members", org_slug=request.org.slug)


@login_required
@require_POST
def member_update(request, org_slug, membership_id):
    """Admin sets a member's role and per-member hourly-rate override."""
    _require_admin(request)
    membership = Membership.objects.filter(org=request.org, id=membership_id).first()
    if membership is None:
        messages.error(request, "That member was not found.")
        return redirect("orgs:members", org_slug=request.org.slug)

    form = MemberUpdateForm(request.POST)
    if not form.is_valid():
        messages.error(request, "Please correct the member details.")
        return redirect("orgs:members", org_slug=request.org.slug)

    new_role = form.cleaned_data["role"]
    if (
        membership.role == MembershipRole.ADMIN
        and new_role != MembershipRole.ADMIN
        and not _has_other_admin(request.org, membership)
    ):
        messages.error(request, "An organization must keep at least one admin.")
        return redirect("orgs:members", org_slug=request.org.slug)

    membership.role = new_role
    membership.hourly_rate = form.cleaned_data.get("hourly_rate")
    membership.can_grant_access = form.cleaned_data.get("can_grant_access", False)
    membership.save(update_fields=["role", "hourly_rate", "can_grant_access"])
    messages.success(request, "Member updated.")
    return redirect("orgs:members", org_slug=request.org.slug)


@login_required
@require_POST
def member_grant_value(request, org_slug, membership_id):
    """Admin grants a member a starting stake for work done before the pie —
    e.g. co-founders who already built the thing. Recorded as an OpeningBalance
    (the historical-equity model), so it enters the pie exactly like imported
    equity and adjusts everyone's share proportionally. Additive by design: each
    grant is its own row, so granting again tops the member up."""
    _require_admin(request)
    membership = Membership.objects.filter(org=request.org, id=membership_id).first()
    if membership is None:
        messages.error(request, "That member was not found.")
        return redirect("orgs:members", org_slug=request.org.slug)

    form = GrantValueForm(request.POST)
    if not form.is_valid():
        messages.error(request, "Enter a starting value greater than zero.")
        return redirect("orgs:members", org_slug=request.org.slug)

    OpeningBalance.objects.create(
        org=request.org,
        membership=membership,
        value=form.cleaned_data["value"],
        source_note=form.cleaned_data.get("source_note") or "Starting value (pre-pie work)",
    )
    messages.success(
        request,
        f"Granted {form.cleaned_data['value']} {request.org.unit_name} "
        f"to {membership.user.email} as a starting stake.",
    )
    return redirect("orgs:members", org_slug=request.org.slug)


def _back_to(request, org_slug):
    """Return to the page the edit was made on — the pie or the members list.

    The same control sits on both, and an edit that bounced someone to the other
    page would lose their place. Only these two are possible, so the field names a
    page rather than carrying a URL to redirect to.
    """
    if request.POST.get("back") == "pie":
        return redirect("pie:index", org_slug=org_slug)
    return redirect("orgs:members", org_slug=org_slug)


@login_required
@require_POST
def member_set_starting(request, org_slug, membership_id):
    """Admin sets a member's starting stake TO a number, up or down.

    The starting stake is the sum of append-only OpeningBalance rows, so this appends
    one more for the difference rather than editing or deleting any of them
    (apps.orgs.equity). Nothing is said back on success: the number on the page is
    the answer.
    """
    _require_admin(request)
    membership = Membership.objects.filter(org=request.org, id=membership_id).first()
    if membership is None:
        messages.error(request, "That member was not found.")
        return _back_to(request, request.org.slug)

    form = SetStartingValueForm(request.POST)
    if not form.is_valid():
        messages.error(request, "Enter a starting value of zero or more.")
        return _back_to(request, request.org.slug)

    try:
        set_member_starting_total(
            request.org, membership, form.cleaned_data["value"], by_user=request.user
        )
    except (EquityLocked, EquityRefused) as exc:
        messages.error(request, str(exc))
    return _back_to(request, request.org.slug)


@login_required
@require_POST
def sponsor_set_starting(request, org_slug, holder_slug):
    """Admin sets what a sponsor holds TO a number, in the kind their stake is in.

    An amount for a fixed stake, a percent for a share of the starting split — a
    percent is re-resolved on every pie computation, so typing an amount over one
    would not stay put. Appends the difference as its own row, like every other
    correction here.
    """
    _require_admin(request)
    holder = ExternalHolder.objects.filter(slug=holder_slug).first()
    if holder is None or not OrgStake.objects.filter(org=request.org, holder=holder).exists():
        messages.error(request, "That company holds no share of this org.")
        return _back_to(request, request.org.slug)

    form = SetSponsorStakeForm(request.POST)
    if not form.is_valid():
        messages.error(request, form.errors.as_text().lstrip("* "))
        return _back_to(request, request.org.slug)

    pct = form.cleaned_data.get("target_pct")
    try:
        if pct is not None:
            set_sponsor_pct_total(request.org, holder, pct, by_user=request.user)
        else:
            set_sponsor_fixed_total(
                request.org, holder, form.cleaned_data["value"], by_user=request.user
            )
    except (EquityLocked, EquityRefused) as exc:
        messages.error(request, str(exc))
    return _back_to(request, request.org.slug)


@login_required
@require_POST
def sponsor_grant(request, org_slug):
    """
    Admin records an outside company's share of this org. What the record MEANS
    depends on where the pie is in its life:

    Before lock-in (setup or launched), this is part of the starting split — a bet
    already placed, money or an idea already put at risk. A percentage means a share
    of the starting split, stored as ``target_pct`` and re-resolved against the whole
    starting set every time the pie is computed, so the order the team enters people
    in never matters (apps.pie.services.resolved_stake_values).

    After lock-in, the starting split is the record, and the only honest way in is
    new equity: a percentage is minted against the live pie so the holder lands at
    that share and everyone else dilutes (value_for_target_share).

    Additive: granting again tops the company up. To correct a mistake, remove the row.
    """
    _require_admin(request)
    locked = request.org.pie_phase == PiePhase.LOCKED
    form = SponsorGrantForm(request.POST, org=request.org)
    if not form.is_valid():
        messages.error(request, form.errors.as_text().lstrip("* "))
        return redirect("orgs:members", org_slug=request.org.slug)

    data = form.cleaned_data
    value = data.get("value")
    target_pct = data.get("target_pct")

    if value is None and locked:
        from apps.pie.services import value_for_target_share

        try:
            value = value_for_target_share(request.org, target_pct)
        except ValueError as exc:
            messages.error(request, str(exc))
            return redirect("orgs:members", org_slug=request.org.slug)

    # target_pct is stored only when the percent IS the record (a pre-lock share of
    # the starting split). A minted post-lock grant and an amount-given grant are
    # fixed values; keeping a percent on them would misread as percent-of-start.
    stake = OrgStake.objects.create(
        org=request.org,
        holder=data["sponsor"],
        value=value,
        target_pct=target_pct if value is None else None,
        source_note=data.get("source_note") or "",
        granted_by=request.user,
    )
    # Say the resulting share back from the recomputed pie, not from what was asked
    # for: rounding and any other holder's stake both move it.
    from apps.pie.services import compute_pie

    landed = next(
        (
            s.share_pct
            for s in compute_pie(request.org).slices
            if s.holder_slug == stake.holder.slug
        ),
        None,
    )
    if locked:
        messages.success(
            request,
            f"{stake.holder.display_name} now holds {landed}% of "
            f"{request.org.display_name}. This created new equity: everyone else's "
            "share shrank. It dilutes as members earn, and it does not vote.",
        )
    else:
        messages.success(
            request,
            f"{stake.holder.display_name} holds {landed}% of the split as it stands. "
            "Part of the starting split — adjustable until the team locks it in. "
            "It does not vote.",
        )
    return redirect("orgs:members", org_slug=request.org.slug)


@login_required
@require_POST
def pie_launch(request, org_slug):
    """Launch the pie: start earning on top of the starting split.

    Nothing is written to the pie and nothing is final: the starting numbers stay
    adjustable until the team locks them in by majority decision (apps.pie lock-in
    vote). Launching only moves the org out of setup so drops read as earning on top
    of a declared start.
    """
    _require_admin(request)
    if request.org.pie_phase == PiePhase.SETUP:
        request.org.pie_phase = PiePhase.LAUNCHED
        request.org.save(update_fields=["pie_phase", "updated_at"])
        messages.success(
            request,
            "Launched. Earning starts on top of this split — the starting numbers stay "
            "adjustable until the team locks them in by majority decision.",
        )
    return redirect("pie:index", org_slug=request.org.slug)


@login_required
@require_POST
def sponsor_stake_remove(request, org_slug, stake_id):
    """Undo a grant. Removing the row is how a wrong number is corrected."""
    _require_admin(request)
    stake = OrgStake.objects.filter(org=request.org, id=stake_id).first()
    if stake is None:
        messages.error(request, "That grant was not found.")
        return redirect("orgs:members", org_slug=request.org.slug)
    holder, value = stake.holder.display_name, stake.value
    stake.delete()
    messages.success(request, f"Removed {value} {request.org.unit_name} from {holder}.")
    return redirect("orgs:members", org_slug=request.org.slug)


@login_required
@require_POST
def member_remove(request, org_slug, membership_id):
    """
    Admin removes a member from the org. The user account survives (it is
    global); only the membership goes. Ballots cascade; issued drop lines and
    project splits/payouts PROTECT the membership — earned history is
    immutable, so those members cannot be deleted, only (one day) deactivated.
    """
    _require_admin(request)
    membership = Membership.objects.filter(org=request.org, id=membership_id).first()
    if membership is None:
        messages.error(request, "That member was not found.")
        return redirect("orgs:members", org_slug=request.org.slug)
    if membership.role == MembershipRole.ADMIN and not _has_other_admin(request.org, membership):
        messages.error(request, "An organization must keep at least one admin.")
        return redirect("orgs:members", org_slug=request.org.slug)

    removing_self = membership.user_id == request.user.id
    email = membership.user.email
    try:
        membership.delete()
    except ProtectedError:
        messages.error(
            request,
            f"{email} has earned equity or payouts on the record, so their "
            "membership cannot be deleted — the earnings record is immutable.",
        )
        return redirect("orgs:members", org_slug=request.org.slug)

    messages.success(request, f"{email} removed from {request.org.display_name}.")
    if removing_self and not request.user.is_superuser:
        return redirect("orgs:landing")
    return redirect("orgs:members", org_slug=request.org.slug)


@login_required
@require_POST
def org_rate(request, org_slug):
    """Admin sets the org-wide default hourly rate."""
    _require_admin(request)
    form = OrgRateForm(request.POST)
    if form.is_valid():
        request.org.default_hourly_rate = form.cleaned_data.get("default_hourly_rate")
        request.org.save(update_fields=["default_hourly_rate"])
        messages.success(request, "Org-wide default rate updated.")
    else:
        messages.error(request, "Please enter a valid rate.")
    return redirect("orgs:members", org_slug=request.org.slug)


def _has_other_admin(org, excluding):
    return (
        Membership.objects.filter(org=org, role=MembershipRole.ADMIN)
        .exclude(id=excluding.id)
        .exists()
    )


# --- Invite acceptance -----------------------------------------------------------------


def _finish_accept(request, invite, user):
    """Join + land: the shared tail of every accept path."""
    try:
        membership, venture_org = accept_invite_for_user(invite, user)
    except InviteError as exc:
        messages.error(request, str(exc))
        return redirect("orgs:landing")
    request.session.pop(SESSION_KEY, None)
    if membership is None and venture_org is None:
        # Pool/supporter invite: no org joined AND no venture created. Land on the
        # cohort's pool landing when configured, else GovKit's own landing.
        # NOTE: a BYOV accept returns (None, venture_org) — membership is None but
        # the founder DID get a venture to land on. It must fall through to the
        # front-door below, not be swept into the pool branch (that bug sent
        # founders to the accelerator/pool page instead of their own venture).
        return redirect(settings.COHORT_POOL_LANDING or "orgs:landing")
    front_door = cohort_front_door_url(venture_org or membership.org)
    if front_door:
        # Cohort deployment: land on the dash's connect route. No django message —
        # it would only render on a later GovKit page, out of context.
        return redirect(front_door)
    if venture_org is not None:
        messages.success(
            request,
            f"{venture_org.display_name} is set up. Start anywhere on the checklist.",
        )
        return redirect("orgs:dashboard", org_slug=venture_org.slug)
    messages.success(request, f"You have joined {membership.org.display_name}.")
    return redirect("orgs:dashboard", org_slug=membership.org.slug)


def accept_invite(request, code):
    """
    Land here from a magic link (directly, or via the doorway after commit). Signed-in
    visitors join immediately — except, where LinkedTrust is configured, someone signed
    in another way whom this accept would join to a team: they go through LinkedTrust
    first, so the membership belongs to an identity the team's tools can serve. Anonymous visitors get the door: the invite code is a
    bearer capability (see apps/orgs/invites.py), so one button creates their account
    and membership — zero friction, we trust the inviter. Existing sign-ins remain a
    side path (code stashed in session; consume_pending_invite finishes after login).
    The one hard rule: link possession never signs you into an EXISTING account.
    """
    from django.contrib.auth import get_user_model, login
    from django.core.exceptions import ValidationError
    from django.core.validators import validate_email

    try:
        invite = get_invite_for_accept(code)  # validate before doing anything
    except InviteError as exc:
        messages.error(request, str(exc))
        return redirect("orgs:landing")

    if request.user.is_authenticated:
        if accept_would_join(invite, request.user) and needs_linkedtrust(request.user):
            # Signed in some other way (Google, an email-only account): a membership
            # made for this account would have no LinkedTrust sub, so the team's
            # tools could not be set up for it. Sign out and take the same road as
            # an anonymous visitor: code stashed, LinkedTrust, join on the way back.
            # Signing out first matters — logging a different user in afterwards
            # flushes the session, and the stashed code with it.
            from django.contrib.auth import logout

            logout(request)
            request.session[SESSION_KEY] = code
            return redirect("accounts:linkedtrust_start")
        return _finish_accept(request, invite, request.user)

    # Anonymous: stash the code so the "use my existing sign-in" side door (or any
    # OAuth button) completes the join right after login.
    request.session[SESSION_KEY] = code

    # LinkedTrust is the only door (golda, 2026-08-08). Every tool behind this
    # invite hangs off the member's LinkedTrust OIDC `sub`: the per-team Odoo CRM
    # user is provisioned by matching it, so an email-only account (no sub) never
    # gets CRM access — no user, no sales team, no pipeline. It used to be gated
    # for BYOV founders only and everyone else got an email door that quietly
    # produced an account the rest of the stack could not use. Now nobody is
    # offered a door that does not work: one click, OIDC, back, everything works.
    # The code is already stashed above, so consume_pending_invite finishes the
    # join (with a sub) after the round-trip. Gate on a configured provider so
    # standalone GovKit (no LinkedTrust) still falls through to the email door.
    if settings.LINKEDTRUST_CLIENT_ID:
        return redirect("accounts:linkedtrust_start")

    door_context = {
        "invite": invite,
        "org": invite.org,
        "needs_email": not invite.email,
        "linkedtrust_configured": bool(settings.LINKEDTRUST_CLIENT_ID),
        "google_configured": bool(settings.GOOGLE_OAUTH_CLIENT_ID),
    }

    if request.method == "POST":
        User = get_user_model()
        email = (invite.email or request.POST.get("email", "")).strip()
        if not email:
            door_context["error"] = "Enter your email — it becomes your sign-in here."
            return render(request, "orgs/invite_door.html", door_context, status=400)
        try:
            validate_email(email)
        except ValidationError:
            door_context["error"] = "That email doesn't look right."
            door_context["email_value"] = email
            return render(request, "orgs/invite_door.html", door_context, status=400)

        existing = User.objects.filter(email__iexact=email).first()
        if existing is not None:
            # Possession of the link must never unlock an account that already exists.
            messages.info(
                request,
                "That email already has an account here — sign in and you're in.",
            )
            return redirect("accounts:login")

        user = User.objects.create_user(email=email, display_name=invite.name)
        login(request, user)  # sole backend: ModelBackend
        return _finish_accept(request, invite, user)

    return render(request, "orgs/invite_door.html", door_context)


def join_link(request, code):
    """
    One step in through a shared link: sign in with LinkedTrust, and you are in.

    The link is handed to a whole group (one URL in a Slack channel). Nobody is
    asked for a wall card on the way (golda 2026-11-12: decouple the attestation
    from the signup). A team link makes the person a member; a pool link screens
    them into the applicant pool, exactly as a pool invite always has.

    Opening the URL signed out spends nothing — the code waits in the session
    across the LinkedTrust round-trip, so a link preview or a bot fetching it
    leaves no rows behind. The join itself (join_via_link) is keyed on the
    person, so clicking again is harmless.
    """
    from django.contrib.auth import logout

    try:
        link = find_join_link(code)
    except InviteError as exc:
        messages.error(request, str(exc))
        return redirect("orgs:landing")

    user = request.user
    if user.is_authenticated:
        joining_team = (
            link.kind == InviteKind.ORG
            and not Membership.objects.filter(org=link.org, user=user).exists()
        )
        if not (joining_team and needs_linkedtrust(user)):
            try:
                membership, venture_org = join_via_link(link, user)
            except InviteError as exc:
                messages.error(request, str(exc))
                return redirect("orgs:landing")
            request.session.pop(LINK_SESSION_KEY, None)
            return redirect(landing_after_accept(membership, venture_org))

    if not link.is_open:
        messages.error(request, f"This invite link is {link.closed_reason}.")
        return redirect("orgs:landing")
    if user.is_authenticated:
        # Signed in without LinkedTrust: same reason, and same order, as accept_invite.
        logout(request)
    request.session[LINK_SESSION_KEY] = code
    if settings.LINKEDTRUST_CLIENT_ID:
        return redirect("accounts:linkedtrust_start")
    return redirect("accounts:login")
