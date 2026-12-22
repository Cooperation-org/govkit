"""
Pre-incorporation subscription agreements: fill in, sign, countersign, send wire instructions.

    draft  ->  promoter signs (text frozen, hashed)  ->  investor signs the same hash
           ->  the investor's link also shows the wire instructions  ->  received

The signature method is the one cooperation.org/letters uses (repo ``act``, app
``letters``): a drawn signature kept as a PNG with the name, the time and the IP address.
"""

import base64
import binascii
import hashlib
import json
from decimal import Decimal, InvalidOperation

from django.core.exceptions import ValidationError
from django.core.validators import validate_email
from django.db import transaction
from django.template.loader import render_to_string
from django.utils import timezone

from . import services
from .models import Agreement, AgreementSignature, EventKind, SignerRole
from .services import CapTableError

MAX_DRAWN_BYTES = 200_000
PNG = b"\x89PNG\r\n\x1a\n"

TEXT_FIELDS = (
    "corporate_name",
    "working_name",
    "promoter_name",
    "promoter_address",
    "investor_name",
    "investor_address",
    "investor_email",
    "payment_method",
    "payee",
)
MONEY_FIELDS = ("purchase_amount", "valuation_cap")
# What a US or international wire needs, in the order a bank's form asks for it.
WIRE_FIELDS = (
    ("bank_name", "Beneficiary bank"),
    ("bank_address", "Bank address"),
    ("routing_number", "Routing number (ABA)"),
    ("swift", "SWIFT / BIC"),
    ("account_name", "Beneficiary (account name)"),
    ("beneficiary_address", "Beneficiary address"),
    ("account_number", "Account number"),
    ("other", "Other payment details"),
    ("phone", "Phone to confirm these details"),
)
REQUIRED = (
    ("working_name", "Working name"),
    ("promoter_name", "Promoter name"),
    ("investor_name", "Investor name"),
    ("purchase_amount", "Purchase amount"),
    ("valuation_cap", "Valuation cap"),
    ("payment_method", "Payment method"),
    ("payee", "Paid to"),
)


def wire_details(agreement) -> dict:
    return json.loads(agreement.wire) if agreement.wire else {}


def wire_lines(agreement):
    """[(label, value)] for the fields that are filled in."""
    details = wire_details(agreement)
    return [(label, details[key]) for key, label in WIRE_FIELDS if details.get(key)]


def missing(agreement) -> list:
    """What has to be filled in before anyone signs, by its label on the page."""
    out = [label for key, label in REQUIRED if not getattr(agreement, key)]
    details = wire_details(agreement)
    if not details.get("other") and not (
        details.get("account_number") and (details.get("routing_number") or details.get("swift"))
    ):
        out.append("Account and routing number, or other payment details")
    return out


def render_text(agreement) -> str:
    amount, cap = agreement.purchase_amount, agreement.valuation_cap
    share = format((amount / cap * 100).normalize(), "f") if amount and cap else ""
    if "." in share:
        share = share[: share.index(".") + 5]
    return render_to_string(
        "captable/agreement_text.html",
        {
            "a": agreement,
            "share": share,
            "founders_pct": format(Decimal(agreement.founders_pool_pct).normalize(), "f"),
            "investor_pct": format(
                (Decimal(100) - Decimal(agreement.founders_pool_pct)).normalize(), "f"
            ),
        },
    ).strip()


def current_text(agreement) -> str:
    """The signed text once there is one, the live rendering before that."""
    return agreement.text or render_text(agreement)


def signature(agreement, role):
    return next((s for s in agreement.signatures.all() if s.role == role), None)


def drawn_src(sig) -> str:
    return "data:image/png;base64," + base64.b64encode(bytes(sig.drawn)).decode()


def is_complete(agreement) -> bool:
    return len({s.role for s in agreement.signatures.all()}) == len(SignerRole.values)


@transaction.atomic
def create(org, by=None) -> Agreement:
    """A draft that starts from what the cap table already says."""
    cfg = services.get_settings(org)
    offer = services.offering(org) or {}
    agreement = Agreement.objects.create(
        org=org,
        date=timezone.localdate(),
        corporate_name=cfg.legal_name,
        working_name=org.display_name,
        promoter_name=(by.get_full_name() if by else "") or "",
        valuation_cap=offer.get("post_money"),
        founders_pool_pct=cfg.founders_pool_pct,
        currency=cfg.currency,
        created_by=by,
    )
    services._added(org, by, agreement)
    return agreement


def _amount(value):
    value = str(value or "").replace(",", "").replace("$", "").strip()
    if not value:
        return None
    try:
        amount = Decimal(value)
    except InvalidOperation:
        raise CapTableError("That is not a number.")
    if not amount.is_finite() or amount <= 0 or amount >= Decimal("1e16"):
        raise CapTableError("An amount is more than zero.")
    return amount.quantize(Decimal("0.01"))


def _locked(agreement) -> Agreement:
    return Agreement.objects.select_for_update().get(pk=agreement.pk)


@transaction.atomic
def update(agreement, data, by=None) -> Agreement:
    """Terms change until someone signs; wire instructions and the received date after too."""
    agreement = _locked(agreement)
    before = services._snap(agreement)
    terms = [k for k in (*TEXT_FIELDS, *MONEY_FIELDS, "founders_pool_pct", "date") if k in data]
    if terms and agreement.signatures.exists():
        raise CapTableError("The agreement is signed. Remove your signature to change it.")
    for key in terms:
        value = data[key]
        if key in MONEY_FIELDS:
            value = _amount(value)
        elif key == "founders_pool_pct":
            value = services._pct(value)
        elif key == "date":
            value = services._date(value)
            if value is None:
                raise CapTableError("The agreement needs a date.")
        else:
            value = str(value).strip()
            if len(value) > Agreement._meta.get_field(key).max_length:
                raise CapTableError("That is too long.")
            if key == "investor_email" and value:
                try:
                    validate_email(value)
                except ValidationError:
                    raise CapTableError("That is not an email address.")
        setattr(agreement, key, value)
    if "received_on" in data:
        if data["received_on"] and not is_complete(agreement):
            raise CapTableError("Both signatures come before the payment.")
        agreement.received_on = services._date(data["received_on"])
    details = wire_details(agreement)
    changed = {
        key: str(data[f"wire_{key}"]).strip()[:300]
        for key, _ in WIRE_FIELDS
        if f"wire_{key}" in data
    }
    if changed:
        details.update(changed)
        agreement.wire = json.dumps({k: v for k, v in details.items() if v})
        if agreement.signatures.exists() and any(
            "payment details" in m for m in missing(agreement)
        ):
            raise CapTableError("The investor needs these to pay.")
    agreement.save()
    services._record(
        agreement.org, by, EventKind.UPDATE, agreement, before, services._snap(agreement)
    )
    return agreement


def _png(data: str) -> bytes:
    prefix = "data:image/png;base64,"
    if not data:
        raise CapTableError("Draw your signature.")
    try:
        if not data.startswith(prefix):
            raise ValueError
        raw = base64.b64decode(data[len(prefix) :], validate=True)
    except (binascii.Error, ValueError):
        raise CapTableError("The signature could not be read.")
    if len(raw) > MAX_DRAWN_BYTES or not raw.startswith(PNG):
        raise CapTableError("The signature could not be read.")
    return raw


@transaction.atomic
def sign(agreement, role, drawn, sha="", address="", by=None, ip=None, user_agent=""):
    """``sha`` is the hash of the text the signer was looking at."""
    agreement = _locked(agreement)
    raw = _png(drawn)
    if signature(agreement, role):
        raise CapTableError("Already signed.")
    if role == SignerRole.PROMOTER:
        blanks = missing(agreement)
        if blanks:
            raise CapTableError("Still blank: " + ", ".join(blanks) + ".")
        agreement.text = render_text(agreement)
        agreement.text_sha256 = sha256(agreement.text)
    elif not signature(agreement, SignerRole.PROMOTER):
        raise CapTableError("The promoter signs first.")
    if sha != agreement.text_sha256:
        raise CapTableError("The agreement changed while this page was open. Read it again.")
    address = (address or "").strip()[:300]
    if role == SignerRole.INVESTOR and not (address or agreement.investor_address):
        raise CapTableError("Enter your address.")
    agreement.save()
    sig = AgreementSignature.objects.create(
        agreement=agreement,
        role=role,
        name=(agreement.promoter_name if role == SignerRole.PROMOTER else agreement.investor_name),
        address=address,
        drawn=raw,
        text_sha256=agreement.text_sha256,
        user=by,
        ip=ip,
        user_agent=(user_agent or "")[:300],
    )
    services._record(
        agreement.org,
        by,
        EventKind.UPDATE,
        agreement,
        {f"{role}_signed": None},
        {f"{role}_signed": sig.signed_at.isoformat(timespec="seconds")},
    )
    return sig


@transaction.atomic
def unsign(agreement, by=None):
    """The promoter takes their signature back, before the investor has signed."""
    agreement = _locked(agreement)
    if signature(agreement, SignerRole.INVESTOR):
        raise CapTableError("Both have signed.")
    sig = signature(agreement, SignerRole.PROMOTER)
    if sig is None:
        return
    signed = sig.signed_at.isoformat(timespec="seconds")
    sig.delete()
    agreement.text = agreement.text_sha256 = ""
    agreement.save()
    services._record(
        agreement.org,
        by,
        EventKind.UPDATE,
        agreement,
        {"promoter_signed": signed},
        {"promoter_signed": None},
    )


def sha256(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()
