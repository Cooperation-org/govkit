"""Agreement pages: the admin's (under the cap table) and the investor's (a private link)."""

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.http import Http404, HttpResponse, JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.template.loader import render_to_string
from django.urls import reverse
from django.utils import timezone
from django.utils.crypto import constant_time_compare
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
                "name": getattr(agreement, f"{role}_name"),
                "sig": sig,
                "src": agreements.png_src(sig.drawn) if sig else "",
            }
            for role, label in (
                (SignerRole.INVESTOR, "Investor"),
                (SignerRole.PROMOTER, "Promoter"),
            )
            for sig in [agreements.signature(agreement, role)]
        ],
        "promoter_signed": bool(agreements.signature(agreement, SignerRole.PROMOTER)),
        "investor_signed": bool(agreements.signature(agreement, SignerRole.INVESTOR)),
    }


@login_required
@require_POST
def add(request, org_slug):
    if not is_cap_admin(request):
        raise Http404
    agreement = agreements.create(request.org, by=request.user)
    return redirect("captable:agreement", org_slug=org_slug, pk=agreement.pk)


def _agreement_context(request, agreement):
    """The agreement and, for an admin, each signer's link to send."""
    return {
        **_context(agreement),
        "missing": agreements.missing(agreement),
        "signed": agreement.signatures.exists(),
        "investor_link": _link(request, "read", agreement),
        "promoter_link": request.build_absolute_uri(_promoter_path("promoter", agreement)),
    }


def _request_status(agreement):
    blanks = agreements.request_missing(agreement)
    html = ""
    if not blanks:
        html = render_to_string("captable/_payment_request.html", _request_context(agreement))
    return {"request_missing": blanks, "request_html": html}


def _request_context(agreement):
    payee = agreement.paid_to
    return {
        "a": agreement,
        "ask": agreements.payment_request(agreement),
        "payee": payee,
        "company": agreements.company(agreement),
        "payee_address": agreements.payee_address(payee),
        "payee_contact": agreements.payee_contact(payee),
        "ways": agreements.way_lines(payee),
        "share": agreements.share_text(agreement),
        "reference": agreements.reference(agreement),
        "today": timezone.localdate(),
        "shared": not agreements.missing(agreement),
    }


@login_required
@never_cache
def detail(request, org_slug, pk):
    """The agreement by itself: read it, download it, send each signer their link."""
    agreement = _mine(request, pk)
    return render(request, "captable/agreement.html", _agreement_context(request, agreement))


@login_required
@never_cache
def request_page(request, org_slug, pk):
    """The payment request by itself, with its payments."""
    agreement = _mine(request, pk)
    return render(
        request,
        "captable/agreement_request.html",
        {
            **_request_status(agreement),
            "a": agreement,
            "payees": Payee.objects.for_org(request.org),
            "payments": agreement.payments.all(),
            "signed": agreement.signatures.exists(),
            "request_link": _link(request, "request", agreement),
        },
    )


@login_required
@never_cache
def payment_info(request, org_slug):
    """Who is paid and how: typed once, on every payment request of the org."""
    if not is_cap_admin(request):
        raise Http404
    payees = []
    for payee in Payee.objects.for_org(request.org):
        have = agreements.details(payee)
        groups = [
            (group, [(key, name, eg, have.get(key, "")) for key, name, eg in boxes])
            for group, boxes in agreements.PAYMENT_BOXES
        ]
        typed = [(key, label, have[key]) for key, label in agreements.AS_TEXT if have.get(key)]
        payees.append((payee, groups, typed, agreements.unfinished(payee)))
    return render(request, "captable/payment_info.html", {"payees": payees})


@login_required
@require_POST
def save_payee(request, org_slug, pk):
    if not is_cap_admin(request):
        raise Http404
    payee = get_object_or_404(Payee.objects.for_org(request.org), pk=pk)
    try:
        payee = agreements.update_payee(payee, request.POST.dict(), by=request.user)
    except CapTableError as exc:
        return JsonResponse({"error": str(exc)}, status=400)
    return JsonResponse({"unfinished": agreements.unfinished(payee)})


@login_required
@require_POST
def add_payee(request, org_slug):
    if not is_cap_admin(request):
        raise Http404
    agreements.add_payee(request.org, by=request.user)
    return redirect("captable:payment_info", org_slug=org_slug)


def _link(request, name, agreement):
    return request.build_absolute_uri(reverse(f"agreement:{name}", args=[agreement.token]))


@login_required
@require_POST
def save(request, org_slug, pk):
    """One field as it is left: of the agreement or one of its payments."""
    agreement = _mine(request, pk)
    data, by = request.POST.dict(), request.user
    try:
        if data.get("of") == "payment":
            payment = get_object_or_404(agreement.payments, pk=data.get("id"))
            agreements.update_payment(payment, data, by=by)
        elif "paid_to" in data:
            agreements.choose_payee(agreement, data["paid_to"], by=by)
        else:
            agreements.update(agreement, data, by=by)
    except CapTableError as exc:
        return JsonResponse({"error": str(exc)}, status=400)
    agreement = _mine(request, pk)
    context = _agreement_context(request, agreement)
    return JsonResponse(
        {
            **_request_status(agreement),
            "missing": context["missing"],
            "doc_html": render_to_string("captable/_agreement_doc.html", context),
            "signers_html": render_to_string("captable/_agreement_signers.html", context),
        }
    )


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
    url = "" if agreements.missing(agreement) else _link(request, "read", agreement)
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


def _promoter_path(name, agreement):
    return reverse(f"agreement:{name}", args=[agreement.pk, agreements.promoter_key(agreement)])


def _filled(agreement):
    """A link opens once nothing is blank: the agreement as its signer will sign it."""
    if not agreement.text and agreements.missing(agreement):
        raise Http404
    return agreement


def _shared(token):
    """The agreement by the investor's private link."""
    return _filled(get_object_or_404(Agreement.objects.select_related("org"), token=token))


def _promoters(pk, key):
    """The agreement by the promoter's private link."""
    agreement = get_object_or_404(Agreement.objects.select_related("org"), pk=pk)
    if not constant_time_compare(key, agreements.promoter_key(agreement)):
        raise Http404
    return _filled(agreement)


def _private(response):
    response["X-Robots-Tag"] = "noindex, nofollow"
    response["Referrer-Policy"] = "same-origin"
    return response


def _signing(request, agreement, role, name, pdf_url, **extra):
    """One signer's page: the agreement, and their signature until they have signed."""
    error = ""
    if request.method == "POST":
        try:
            sig = agreements.sign(
                agreement,
                role,
                request.POST.get("drawn", ""),
                sha=request.POST.get("sha", ""),
                address=request.POST.get("address", ""),
                by=request.user if request.user.is_authenticated else None,
                ip=_ip(request),
                user_agent=request.META.get("HTTP_USER_AGENT", ""),
            )
        except CapTableError as exc:
            error = str(exc)
        else:
            notify_agreement_signed(agreement, sig)
            return redirect(request.path)
    return _private(
        render(
            request,
            "captable/agreement_public.html",
            {
                **_context(agreement),
                "role": role,
                "signer": name,
                "has_signed": bool(agreements.signature(agreement, role)),
                "ask_address": not getattr(agreement, f"{role}_address"),
                "address": request.POST.get("address", ""),
                "error": error,
                "pdf_url": pdf_url,
                **extra,
            },
            status=400 if error else 200,
        )
    )


@never_cache
@require_http_methods(["GET", "HEAD", "POST"])
def public(request, token):
    """The investor's link."""
    agreement = _shared(token)
    ready = not agreements.request_missing(agreement)
    return _signing(
        request,
        agreement,
        SignerRole.INVESTOR,
        agreement.investor_name,
        reverse("agreement:pdf", args=[token]),
        request_url=reverse("agreement:request", args=[token]) if ready else "",
    )


@never_cache
def public_pdf(request, token):
    return _agreement_file(_shared(token))


@never_cache
@require_http_methods(["GET", "HEAD", "POST"])
def promoter(request, pk, key):
    """The promoter's link. It never shows the investor's."""
    agreement = _promoters(pk, key)
    return _signing(
        request,
        agreement,
        SignerRole.PROMOTER,
        agreement.promoter_name,
        _promoter_path("promoter_pdf", agreement),
    )


@never_cache
def promoter_pdf(request, pk, key):
    return _agreement_file(_promoters(pk, key))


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
