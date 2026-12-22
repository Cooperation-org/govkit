"""Agreement pages: the admin's (under the cap table) and the investor's (a private link)."""

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.http import Http404, HttpResponse, JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.template.loader import render_to_string
from django.urls import reverse
from django.utils import timezone
from django.utils.text import slugify
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_http_methods, require_POST

from apps.commons.mail import notify_agreement_signed

from . import agreements
from . import pdf as documents
from .api import is_cap_admin
from .models import Agreement, Payee, SignerRole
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
                "src": agreements.png_src(sig.drawn) if sig else "",
            }
            for role, label in (
                (SignerRole.INVESTOR, "Investor"),
                (SignerRole.PROMOTER, "Promoter"),
            )
            for sig in [agreements.signature(agreement, role)]
        ],
        "complete": agreements.is_complete(agreement),
        "request_ready": not agreements.request_missing(agreement),
    }


@login_required
@require_POST
def add(request, org_slug):
    if not is_cap_admin(request):
        raise Http404
    agreement = agreements.create(request.org, by=request.user)
    return redirect("captable:agreement", org_slug=org_slug, pk=agreement.pk)


def _status(agreement):
    """What the page shows about an agreement after any change to it."""
    text = agreements.current_text(agreement)
    return {
        "text": text,
        "sha": agreements.sha256(text),
        "missing": agreements.missing(agreement),
        "request_missing": agreements.request_missing(agreement),
        "request_html": (
            ""
            if agreements.request_missing(agreement)
            else render_to_string("captable/_payment_request.html", _request_context(agreement))
        ),
    }


def _request_context(agreement):
    payee = agreement.paid_to
    return {
        "a": agreement,
        "ask": agreements.payment_request(agreement),
        "payee": payee,
        "company": agreements.company(agreement),
        "payee_address": agreements.payee_address(payee),
        "payee_contact": agreements.payee_contact(payee),
        "ways": agreements.detail_lines(payee),
        "share": agreements.share_text(agreement),
        "reference": agreements.reference(agreement),
        "today": timezone.localdate(),
        "shared": bool(agreements.signature(agreement, SignerRole.PROMOTER)),
    }


@login_required
@never_cache
def detail(request, org_slug, pk):
    """The agreement by itself: read it, sign it, download it."""
    agreement = _mine(request, pk)
    return render(
        request,
        "captable/agreement.html",
        {
            **_context(agreement),
            "missing": agreements.missing(agreement),
            "promoter_signed": bool(agreements.signature(agreement, SignerRole.PROMOTER)),
            "link": _link(request, "read", agreement),
        },
    )


@login_required
@never_cache
def request_page(request, org_slug, pk):
    """The payment request by itself, with the payments and who is paid."""
    agreement = _mine(request, pk)
    payee = agreement.paid_to
    details = agreements.details(payee)
    return render(
        request,
        "captable/agreement_request.html",
        {
            **_status(agreement),
            "a": agreement,
            "payee": payee,
            "payees": Payee.objects.for_org(request.org),
            "methods": [
                (key, label, details.get(key, "")) for key, label in agreements.PAYMENT_METHODS
            ],
            "payments": agreement.payments.all(),
            "promoter_signed": bool(agreements.signature(agreement, SignerRole.PROMOTER)),
            "request_link": _link(request, "request", agreement),
        },
    )


def _link(request, name, agreement):
    return request.build_absolute_uri(reverse(f"agreement:{name}", args=[agreement.token]))


@login_required
@require_POST
def save(request, org_slug, pk):
    """One field as it is left: of the agreement, its payee or one of its payments."""
    agreement = _mine(request, pk)
    data, by = request.POST.dict(), request.user
    of = data.get("of")
    try:
        if of == "payee":
            agreements.update_payee(agreement.paid_to, data, by=by)
        elif of == "payment":
            payment = get_object_or_404(agreement.payments, pk=data.get("id"))
            agreements.update_payment(payment, data, by=by)
        elif "paid_to" in data:
            agreements.choose_payee(agreement, data["paid_to"], by=by)
        else:
            agreements.update(agreement, data, by=by)
    except CapTableError as exc:
        return JsonResponse({"error": str(exc)}, status=400)
    return JsonResponse(_status(_mine(request, pk)))


def _then(page):
    """POST, admin only, then back to ``page``; a refusal comes back as a message."""

    def decorate(fn):
        @login_required
        @require_POST
        def wrapped(request, org_slug, pk, **kwargs):
            try:
                fn(request, _mine(request, pk), **kwargs)
            except CapTableError as exc:
                messages.error(request, str(exc))
            return redirect(page, org_slug=org_slug, pk=pk)

        return wrapped

    return decorate


@_then("captable:agreement_request")
def add_payment(request, agreement):
    agreements.add_payment(agreement, by=request.user)


@_then("captable:agreement_request")
def delete_payment(request, agreement, payment_pk):
    payment = get_object_or_404(agreement.payments, pk=payment_pk)
    agreements.delete_payment(payment, by=request.user)


@_then("captable:agreement_request")
def add_payee(request, agreement):
    agreements.add_payee(agreement, by=request.user)


@_then("captable:agreement")
def sign(request, agreement):
    agreements.sign(
        agreement,
        SignerRole.PROMOTER,
        request.POST.get("drawn", ""),
        sha=request.POST.get("sha", ""),
        by=request.user,
        ip=_ip(request),
        user_agent=request.META.get("HTTP_USER_AGENT", ""),
    )


@_then("captable:agreement")
def unsign(request, agreement):
    agreements.unsign(agreement, by=request.user)


def _file(data, name):
    response = HttpResponse(data, content_type="application/pdf")
    response["Content-Disposition"] = f'inline; filename="{name}"'
    return _private(response)


def _agreement_file(agreement):
    who = slugify(agreement.investor_name) or "draft"
    return _file(documents.agreement(agreement), f"agreement-{who}.pdf")


def _request_file(request, agreement):
    if agreements.request_missing(agreement):
        raise Http404
    signed = agreements.signature(agreement, SignerRole.PROMOTER)
    url = _link(request, "read", agreement) if signed else ""
    who = slugify(agreement.investor_name)
    return _file(documents.payment_request(agreement, url), f"payment-request-{who}.pdf")


@login_required
@never_cache
def pdf(request, org_slug, pk):
    return _agreement_file(_mine(request, pk))


@login_required
@never_cache
def request_pdf(request, org_slug, pk):
    return _request_file(request, _mine(request, pk))


def _promoter(agreement):
    return agreements.signature(agreement, SignerRole.PROMOTER).user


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
            notify_agreement_signed(agreement, _promoter(agreement))
            return redirect("agreement:read", token=token)
    return _private(
        render(
            request,
            "captable/agreement_public.html",
            {**_context(agreement), "error": error, "address": request.POST.get("address", "")},
            status=400 if error else 200,
        )
    )


@never_cache
def public_pdf(request, token):
    return _agreement_file(_shared(token))


def _asked(token):
    """An agreement whose payment request is ready to pay. No signature needed."""
    agreement = get_object_or_404(Agreement.objects.select_related("org", "paid_to"), token=token)
    if agreements.request_missing(agreement):
        raise Http404
    return agreement


@never_cache
def payment_request(request, token):
    context = _request_context(_asked(token))
    return _private(render(request, "captable/payment_request.html", context))


@never_cache
def public_request_pdf(request, token):
    return _request_file(request, _asked(token))
