"""
Pie views — the org pie page (live shares + traceability drill-down) and the personal
standing page. Both read the computed pie from apps.pie.services; neither owns any model.

request.org / request.membership are populated by OrgContextMiddleware (every route here
is under /o/<org_slug>/), which also enforces membership.
"""

import math
from decimal import Decimal

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.http import Http404
from django.shortcuts import redirect, render
from django.utils import timezone

from apps.captable import services as captable
from apps.drops.models import DropRun
from apps.drops.views import _is_steward
from apps.orgs.models import MembershipRole, PiePhase

from .services import (
    LOCK_NO,
    LOCK_YES,
    LockError,
    cast_lock_ballot,
    close_lock_vote,
    compute_personal_standing,
    compute_pie,
    current_lock_vote,
    lock_progress,
    start_lock_vote,
)

# Categorical identity is the six-leaf palette (pattern 6 · SIX LEAVES), defined once in
# static/govkit.css as .gk-cat-0..5 with a validated set per color scheme. Views emit
# only the class index; beyond six members the cycle repeats and the label carries
# identity (color is never the only signal).
N_LEAF_COLORS = 6

# Pie geometry in the 0–100 viewBox. Wedges start at 12 o'clock and run clockwise, the
# order of the ledger below.
PIE_CX = 50.0
PIE_CY = 50.0
PIE_R = 48.0
# Wedges narrower than this carry their label outside, on a pointer line.
PIE_INSIDE_MIN_SWEEP = 30.0
PIE_OUT = 10.0
PIE_LABEL_GAP = 12.0
# viewBox top and the default height; the frame grows down to fit the lowest label.
PIE_VIEW_TOP = -16.0
PIE_VIEW_H = 132.0
# Slices smaller than this are named only in the table and on hover.
PIE_LABEL_MIN_PCT = 0


def _cat_for(index):
    return index % N_LEAF_COLORS


def _pie_point(angle_deg, r=PIE_R):
    rad = math.radians(angle_deg - 90.0)  # 0° = 12 o'clock
    return (PIE_CX + r * math.cos(rad), PIE_CY + r * math.sin(rad))


def _wedges(items):
    """
    Turn (label, pct, leaf-class index[, short label]) items into circular wedges (SVG
    path data), one per item with a positive share. A lone ~100% item gets
    is_full_circle instead of a path (a wedge whose two edges coincide would not
    render). Every wedge of PIE_LABEL_MIN_PCT or more gets show_label and a label point (label_x, label_y); the short
    label defaults to the first word of the label.
    """
    segments = []
    angle = 0.0
    for label, pct, cat, *short in items:
        if pct <= 0:
            continue
        sweep = float(pct) * 3.6
        seg = {
            "label": label,
            "cat": cat,
            "share_pct": pct,
            "is_full_circle": sweep >= 359.99,
            "path": "",
        }
        if not seg["is_full_circle"]:
            x1, y1 = _pie_point(angle)
            x2, y2 = _pie_point(angle + sweep)
            large = 1 if sweep > 180.0 else 0
            seg["path"] = (
                f"M {PIE_CX:.3f} {PIE_CY:.3f} L {x1:.3f} {y1:.3f} "
                f"A {PIE_R:.3f} {PIE_R:.3f} 0 {large} 1 {x2:.3f} {y2:.3f} Z"
            )
        seg["label_anchor"] = "middle"
        if seg["is_full_circle"]:
            seg["label_x"], seg["label_y"] = PIE_CX, PIE_CY
        else:
            # A wedge too thin to hold its label gets it outside, placed by _spread_outside.
            mid = angle + sweep / 2.0
            if sweep < PIE_INSIDE_MIN_SWEEP:
                seg["outside_mid"] = mid
            x, y = _pie_point(mid, PIE_R * (0.5 if sweep > 90.0 else 0.62))
            seg["label_x"], seg["label_y"] = round(x, 3), round(y, 3)
        seg["short_label"] = short[0] if short else (str(label).split() or [""])[0]
        segments.append(seg)
        angle += sweep
    for seg in segments:
        seg["show_label"] = seg["share_pct"] > PIE_LABEL_MIN_PCT
    _spread_outside([s for s in segments if s["show_label"] and "outside_mid" in s])
    lowest = max((s["label_y"] for s in segments if s["show_label"]), default=0.0)
    view_h = max(PIE_VIEW_H, lowest + 12.0 - PIE_VIEW_TOP)
    for seg in segments:
        seg["view_box"] = f"-40 {PIE_VIEW_TOP:g} 180 {view_h:g}"
    return segments


def _spread_outside(segs):
    """Outside labels sit in a column left or right of the pie, at least PIE_LABEL_GAP
    apart vertically, each joined to the middle of its wedge's rim by a pointer line."""
    for right in (True, False):
        side = []
        for seg in segs:
            rx, ry = _pie_point(seg["outside_mid"], PIE_R + 0.5)
            if (rx >= PIE_CX) == right:
                side.append((ry, rx, seg))
        side.sort(key=lambda t: t[0])
        ys = []
        for ry, _, _ in side:
            ys.append(ry if not ys else max(ry, ys[-1] + PIE_LABEL_GAP))
        for (ry, rx, seg), y in zip(side, ys):
            x = PIE_CX + (PIE_R + PIE_OUT) * (1 if right else -1)
            seg["label_x"], seg["label_y"] = round(x, 3), round(y, 3)
            seg["label_anchor"] = "start" if right else "end"
            elbow = x - 1.5 if right else x + 1.5
            seg["line"] = [round(v, 3) for v in (rx, ry, elbow, y - 1.5)]


def _vote_pcts(pie):
    """Each member's share of the vote: their pie share among members only. A sponsor
    holds equity but did no tasks, so it has no vote and gets None."""
    members = sum((s.share for s in pie.slices if not s.is_sponsor), Decimal(0))
    return [
        None if s.is_sponsor or not members else (s.share * 100 / members).quantize(Decimal("0.01"))
        for s in pie.slices
    ]


def _svg_segments(pie):
    """The governance pie as wedges: one per member, sized by vote; sponsors left out."""
    votes = _vote_pcts(pie)
    return _wedges(
        (s.member_label, votes[i], _cat_for(i))
        for i, s in enumerate(pie.slices)
        if votes[i] is not None
    )


POOL_KINDS = (captable.KIND_FOUNDER, captable.KIND_SPONSOR, captable.KIND_POOL_UNEARNED)
VIEW_GOVERNANCE = "governance"
VIEW_EQUITY = "equity"
INVESTOR_POOL_LABEL = "Investor Pool"
RECENT_RUNS = 5


def _equity(org):
    """The whole company from the cap table service: founders pool lines, then the
    investor side (each investor, then "Not yet sold" or the outside line)."""
    table = captable.compute_cap_table(org)
    rows = [{"line": ln, "cat": _cat_for(i)} for i, ln in enumerate(table.lines)]
    return {
        "table": table,
        "pool_rows": [r for r in rows if r["line"].kind in POOL_KINDS],
        "investor_rows": [r for r in rows if r["line"].kind not in POOL_KINDS],
        "pool_only": table.scope == captable.Scope.POOL_ONLY,
        "segments": _wedges(
            (
                r["line"].label,
                r["line"].pct_display,
                r["cat"],
                INVESTOR_POOL_LABEL if r["line"].kind == captable.KIND_UNSOLD else r["line"].label.split()[0],
            )
            for r in rows
        ),
    }


def _rows_with_cat(pie):
    """Pair each slice with its stable leaf class so the table swatches match the bar."""
    votes = _vote_pcts(pie)
    return [{"slice": s, "cat": _cat_for(i), "vote_pct": votes[i]} for i, s in enumerate(pie.slices)]


def _is_pie_admin(request) -> bool:
    membership = request.membership
    return request.user.is_superuser or (
        membership is not None and membership.role == MembershipRole.ADMIN
    )


@login_required
def index(request, org_slug):
    """Org pie: who holds what share of the org's issued equity, every slice traceable.

    The page also carries the pie's phase: the setup card while the starting split is
    being recorded, the lock-in vote while the pie is launched, and the lock-in date
    once the split is the record.
    """
    org = request.org
    pie = compute_pie(org)
    membership = request.membership
    view = VIEW_EQUITY if request.GET.get("view") == VIEW_EQUITY else VIEW_GOVERNANCE

    lock = current_lock_vote(org) if org.pie_phase == PiePhase.LAUNCHED else None
    progress = lock_progress(lock.vote) if lock else None
    my_choice = None
    if lock and membership:
        ballot = lock.vote.ballots.filter(membership=membership).first()
        my_choice = ballot.choice if ballot else None

    cohort = org.cohort
    cohort_ended = bool(cohort and cohort.ends_on and cohort.ends_on <= timezone.localdate())

    context = {
        "page_title": "Future Equity Shares" if view == VIEW_EQUITY else "Founders Pool",
        "org_slug": org_slug,
        "pie": pie,
        "rows": _rows_with_cat(pie),
        "view": view,
        "segments": _svg_segments(pie) if view == VIEW_GOVERNANCE else [],
        "equity": _equity(org) if view == VIEW_EQUITY else None,
        # Drop history under the pie; the run itself is the Drops page's open_run.
        "runs": DropRun.objects.for_org(org).order_by("-opened_at")[:RECENT_RUNS],
        "can_steward": _is_steward(request),
        "pie_phase": org.pie_phase,
        "is_pie_admin": _is_pie_admin(request),
        # The starting split is adjustable in place until the team locks it in. After
        # lock-in the control is gone AND the endpoint refuses (apps.orgs.equity), so
        # this only decides what is drawn.
        "can_set_starting": _is_pie_admin(request) and org.pie_phase != PiePhase.LOCKED,
        "is_member": membership is not None,
        # Live lock-in vote, if one is running.
        "lock": lock,
        "lock_progress": progress,
        "lock_my_choice": my_choice,
        "lock_yes": LOCK_YES,
        "lock_no": LOCK_NO,
        # Once the cohort has ended, the page prompts the team to lock in.
        "cohort_ended": cohort_ended,
        "pie_locked_at": org.pie_locked_at,
        # A team whose equity record started life elsewhere (Slicing Pie's Pie
        # Slicer) shows the pointer so starting values can be checked against it.
        "outside_pie_url": org.pie_url,
        "outside_pie_as_of": org.pie_as_of,
    }
    return render(request, "pie/index.html", context)


@login_required
def lock_start(request, org_slug):
    """Admin opens the lock-in vote (POST only)."""
    if request.method != "POST":
        return redirect("pie:index", org_slug=org_slug)
    if not _is_pie_admin(request):
        messages.error(request, "Only an admin can start the lock-in vote.")
        return redirect("pie:index", org_slug=org_slug)
    try:
        start_lock_vote(request.org)
        messages.success(
            request,
            "Lock-in vote open. A majority of the members' stake makes this split "
            "the record. Money doesn't vote; it gets preferred shares in the SAFE.",
        )
    except LockError as exc:
        messages.error(request, str(exc))
    return redirect("pie:index", org_slug=org_slug)


@login_required
def lock_cast(request, org_slug):
    """A member casts (or changes) their lock-in ballot (POST only)."""
    if request.method != "POST":
        return redirect("pie:index", org_slug=org_slug)
    lock = current_lock_vote(request.org)
    if lock is None:
        messages.error(request, "There is no lock-in vote running.")
        return redirect("pie:index", org_slug=org_slug)
    if request.membership is None:
        messages.error(request, "Only members vote on the lock-in.")
        return redirect("pie:index", org_slug=org_slug)
    choice = request.POST.get("choice", "")
    try:
        lock = cast_lock_ballot(lock, request.membership, choice)
    except Exception as exc:
        messages.error(request, str(exc))
        return redirect("pie:index", org_slug=org_slug)
    if lock.locked:
        messages.success(
            request,
            "That carried it. Locked in by majority decision — this split is the record.",
        )
    else:
        messages.success(request, "Ballot recorded.")
    return redirect("pie:index", org_slug=org_slug)


@login_required
def lock_close(request, org_slug):
    """Admin closes the lock-in vote early (POST only).

    If a majority is already there it locks; otherwise the pie stays launched and
    adjustable, and the team can start another vote whenever they are ready.
    """
    if request.method != "POST":
        return redirect("pie:index", org_slug=org_slug)
    if not _is_pie_admin(request):
        messages.error(request, "Only an admin can close the lock-in vote.")
        return redirect("pie:index", org_slug=org_slug)
    lock = current_lock_vote(request.org)
    if lock is None:
        messages.error(request, "There is no lock-in vote running.")
        return redirect("pie:index", org_slug=org_slug)
    lock = close_lock_vote(lock)
    if lock.locked:
        messages.success(request, "Locked in by majority decision — this split is the record.")
    else:
        messages.info(
            request,
            "Vote closed without a majority. The starting split stays adjustable — "
            "start another vote when the team is ready.",
        )
    return redirect("pie:index", org_slug=org_slug)


@login_required
def standing(request, org_slug):
    """The logged-in member's personal standing: pending vs issued, with provenance."""
    membership = request.membership
    if membership is None:
        # Superusers inspect via the org pie page; personal standing needs a membership.
        raise Http404("No membership in this org to show personal standing for.")
    standing_data = compute_personal_standing(request.org, membership)
    context = {
        "page_title": "My standing",
        "org_slug": org_slug,
        "standing": standing_data,
    }
    return render(request, "pie/standing.html", context)
