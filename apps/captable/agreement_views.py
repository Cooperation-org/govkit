"""Agreement pages: the admin's (under the cap table) and the investor's (a private link)."""

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.http import Http404, JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_http_methods, require_POST

from apps.commons.mail import notify_agreement_signed

from . import agreements
from .api import is_cap_admin
from .models import Agreement, SignerRole
from .services import CapTableError


def _ip(request):
    forwarded = request.META.get("HTTP_X_FORWARDED_FOR", "")
    return (
        forwarded.split(",")[0].strip() if forwarded else request.META.get("REMOTE_ADDR")
    ) or None


def _mine(request, pk):
    if not is_cap_admin(request):
        raise Http404
    return get_object_or_404(Agreement.objects.for_org(request.org), pk=pk)


def _context(agreement):
    text = agreements.current_text(agreement)
    return {
        "a": agreement,
        "text": text,
        "sha": agreements.sha256(text),
        "signatures": [
            {
                "role": label,
                "sig": sig,
                "src": agreements.drawn_src(sig) if sig else "",
            }
            for role, label in (
                (SignerRole.INVESTOR, "Investor"),
                (SignerRole.PROMOTER, "Promoter"),
            )
            for sig in [agreements.signature(agreement, role)]
        ],
        "complete": agreements.is_complete(agreement),
        "wire_ready": agreements.wire_ready(agreement),
    }


@login_required
@require_POST
def add(request, org_slug):
    if not is_cap_admin(request):
        raise Http404
    agreement = agreements.create(request.org, by=request.user)
    return redirect("captable:agreement", org_slug=org_slug, pk=agreement.pk)


@login_required
@never_cache
def detail(request, org_slug, pk):
    agreement = _mine(request, pk)
    details = agreements.wire_details(agreement)
    return render(
        request,
        "captable/agreement.html",
        {
            **_context(agreement),
            "missing": agreements.missing(agreement),
            "wire_fields": [
                (f"wire_{key}", label, details.get(key, ""))
                for key, label in agreements.WIRE_FIELDS
            ],
            "promoter_signed": bool(agreements.signature(agreement, SignerRole.PROMOTER)),
            "wire_link": request.build_absolute_uri(
                reverse("agreement:wire", args=[agreement.token])
            ),
            "link": request.build_absolute_uri(reverse("agreement:read", args=[agreement.token])),
        },
    )


@login_required
@require_POST
def save(request, org_slug, pk):
    """One field as it is left; answers with the agreement as it now reads."""
    agreement = _mine(request, pk)
    try:
        agreement = agreements.update(agreement, request.POST.dict(), by=request.user)
    except CapTableError as exc:
        return JsonResponse({"error": str(exc)}, status=400)
    text = agreements.current_text(agreement)
    return JsonResponse(
        {
            "text": text,
            "sha": agreements.sha256(text),
            "missing": agreements.missing(agreement),
            "wire_ready": agreements.wire_ready(agreement),
        }
    )


@login_required
@require_POST
def sign(request, org_slug, pk):
    agreement = _mine(request, pk)
    try:
        agreements.sign(
            agreement,
            SignerRole.PROMOTER,
            request.POST.get("drawn", ""),
            sha=request.POST.get("sha", ""),
            by=request.user,
            ip=_ip(request),
            user_agent=request.META.get("HTTP_USER_AGENT", ""),
        )
    except CapTableError as exc:
        messages.error(request, str(exc))
    return redirect("captable:agreement", org_slug=org_slug, pk=pk)


@login_required
@require_POST
def unsign(request, org_slug, pk):
    try:
        agreements.unsign(_mine(request, pk), by=request.user)
    except CapTableError as exc:
        messages.error(request, str(exc))
    return redirect("captable:agreement", org_slug=org_slug, pk=pk)


def _shared(token):
    """An agreement by its private link: there once the promoter has signed it."""
    agreement = get_object_or_404(Agreement.objects.select_related("org"), token=token)
    if not agreements.signature(agreement, SignerRole.PROMOTER):
        raise Http404
    return agreement


def _private(response):
    response["X-Robots-Tag"] = "noindex, nofollow"
    response["Referrer-Policy"] = "same-origin"
    return response


@never_cache
@require_http_methods(["GET", "HEAD", "POST"])
def public(request, token):
    agreement = _shared(token)
    error = ""
    if request.method == "POST":
        try:
            agreements.sign(
                agreement,
                SignerRole.INVESTOR,
                request.POST.get("drawn", ""),
                sha=request.POST.get("sha", ""),
                address=request.POST.get("address", ""),
                ip=_ip(request),
                user_agent=request.META.get("HTTP_USER_AGENT", ""),
            )
        except CapTableError as exc:
            error = str(exc)
        else:
            notify_agreement_signed(agreement)
            page = "wire" if agreements.wire_ready(agreement) else "read"
            return redirect(f"agreement:{page}", token=token)
    return _private(
        render(
            request,
            "captable/agreement_public.html",
            {**_context(agreement), "error": error, "address": request.POST.get("address", "")},
            status=400 if error else 200,
        )
    )


@never_cache
def wire(request, token):
    agreement = get_object_or_404(Agreement.objects.select_related("org"), token=token)
    if not agreements.wire_ready(agreement):
        raise Http404
    return _private(
        render(
            request,
            "captable/wire.html",
            {
                "a": agreement,
                "lines": agreements.wire_lines(agreement),
                "shared": bool(agreements.signature(agreement, SignerRole.PROMOTER)),
            },
        )
    )
