"""
Pre-incorporation subscription agreements and the payment requests that go with them.

    draft  ->  someone signs (text frozen, hashed)  ->  the other signs the same hash

Each signer has a private link: open it, sign, done, no account. Either can go first.

The payment request is a second private link and PDF, laid out like an invoice: the payee's
letterhead and payment details (typed once, on the Payee) and the payment schedule. Paying
and signing never wait for each other.

The signature method is the one cooperation.org/letters uses (repo ``act``, app
``letters``): a drawn signature kept as a PNG with the name, the time and the IP address.
"""

import base64
import binascii
import hashlib
import json
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from types import SimpleNamespace
from typing import Optional

from django.core.exceptions import ValidationError
from django.core.validators import validate_email
from django.db import transaction
from django.template.loader import render_to_string
from django.utils import timezone
from django.utils.crypto import salted_hmac

from . import services
from .models import (
    Agreement,
    AgreementPayment,
    AgreementSignature,
    EventKind,
    Payee,
    SignerRole,
)
from .services import CapTableError
from .templatetags.captable_fmt import money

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
)
MONEY_FIELDS = ("purchase_amount", "valuation_cap")
PAYEE_FIELDS = ("name", "tax_id", "website", "email", "phone", "address")
# The boxes on the payment info page: (group, ((key, label, example in grey), ...)).
# One bank account, whose ACH and wire routing numbers differ at many banks.
PAYMENT_BOXES = (
    (
        "Bank account",
        (
            ("bank_name", "Bank name", "e.g. First National Bank"),
            ("bank_account", "Account number", "e.g. 000123456789"),
            ("ach_routing", "Routing number for ACH", "e.g. 123456780"),
            ("wire_routing", "Routing number for wires", "e.g. 123456780"),
            ("swift", "SWIFT code, for wires from abroad", "e.g. ABCDUS33"),
        ),
    ),
    ("Zelle", (("zelle", "Phone number or email", "e.g. +1 520 555 0100"),)),
    ("PayPal", (("paypal", "Email", "e.g. name@example.com"),)),
    ("USDC", (("usdc", "Wallet address and network", "e.g. 0x1234…abcd on Base"),)),
    ("Check", (("check", "Mail to", "e.g. Name, street, city, state, ZIP"),)),
)
# ACH and wire details typed as one text before the account had boxes of its own.
AS_TEXT = (("ach", "ACH transfer"), ("wire", "Wire transfer"))
DETAIL_KEYS = tuple(k for _, boxes in PAYMENT_BOXES for k, _, _ in boxes) + ("ach", "wire")
REQUIRED = (
    ("working_name", "Working name"),
    ("promoter_name", "Promoter name"),
    ("investor_name", "Investor name"),
    ("purchase_amount", "Purchase amount"),
    ("valuation_cap", "Valuation cap"),
    ("payee", "Paid to"),
    ("payment_method", "Payment details"),
)


def missing(agreement) -> list:
    """What has to be filled in before anyone signs, by its label on the page."""
    return [label for key, label in REQUIRED if not getattr(agreement, key)]


# --------------------------------------------------------------------------- #
# The payee.
# --------------------------------------------------------------------------- #
def details(payee) -> dict:
    return json.loads(payee.details) if payee and payee.details else {}


def detail_lines(payee):
    """[(label, text)] for the ways to pay that are filled in."""
    have = details(payee)
    bank, account, swift = (have.get(k, "") for k in ("bank_name", "bank_account", "swift"))

    def lines(routing, swift=""):
        if not account or not (routing or swift):
            return ""
        parts = [
            bank,
            routing and f"Routing number {routing}",
            f"Account number {account}",
            swift and f"SWIFT {swift}",
        ]
        return "\n".join(filter(None, parts))

    out = [
        ("ACH transfer", lines(have.get("ach_routing", "")) or have.get("ach")),
        ("Wire transfer", lines(have.get("wire_routing", ""), swift) or have.get("wire")),
    ]
    out += [(group, have.get(boxes[0][0])) for group, boxes in PAYMENT_BOXES[1:]]
    return [(label, text) for label, text in out if text]


def unfinished(payee) -> str:
    """What a half-typed bank account still needs before a payment request shows it."""
    have = details(payee)
    routed = have.get("ach_routing") or have.get("wire_routing") or have.get("swift")
    if have.get("bank_account") and not routed:
        return "Still needs a routing number to show on payment requests."
    if not have.get("bank_account") and (routed or have.get("bank_name")):
        return "Still needs an account number to show on payment requests."
    return ""


def _routing(value) -> str:
    """Nine digits that pass the ABA checksum, so one wrong digit is caught here."""
    digits = value.replace(" ", "").replace("-", "")
    if not digits:
        return ""
    if len(digits) != 9 or not digits.isascii() or not digits.isdigit():
        raise CapTableError("A routing number is 9 digits.")
    if sum(int(d) * w for d, w in zip(digits, (3, 7, 1) * 3)) % 10:
        raise CapTableError("That routing number has a wrong digit.")
    return digits


def _account(value) -> str:
    digits = value.replace(" ", "").replace("-", "")
    if digits and not (digits.isascii() and digits.isdigit() and 4 <= len(digits) <= 17):
        raise CapTableError("An account number is 4 to 17 digits.")
    return digits


def way_lines(payee):
    """The same lines as an investor reads them, each saying what its value is."""
    out = []
    for label, text in detail_lines(payee):
        kind = {"PayPal": "email", "USDC": "wallet address"}.get(label, "")
        if label == "Zelle":
            kind = "email" if "@" in text else "phone number"
        out.append((f"{label} ({kind})" if kind else label, text))
    return out


def _methods_text(payee) -> str:
    """ "ACH transfer, Zelle or PayPal", as the agreement's payment clause reads."""
    labels = [label for label, _ in detail_lines(payee)]
    return " or ".join(filter(None, [", ".join(labels[:-1]), *labels[-1:]]))


def _sync_payee(agreement):
    agreement.payee = agreement.paid_to.name if agreement.paid_to_id else ""
    agreement.payment_method = _methods_text(agreement.paid_to)


def _unsigned(payee):
    return payee.agreements.filter(signatures__isnull=True)


@transaction.atomic
def add_payee(org, by=None) -> Payee:
    payee = Payee.objects.create(org=org)
    services._added(org, by, payee)
    return payee


def _usual_payee(org):
    """The newest payee with a way to pay, so a half-typed one never becomes the default."""
    payees = Payee.objects.for_org(org)
    return payees.exclude(details="").first() or payees.first()


@transaction.atomic
def choose_payee(agreement, payee_id, by=None) -> Agreement:
    agreement = _locked(agreement)
    if agreement.signatures.exists():
        raise CapTableError("The agreement is signed.")
    payee = Payee.objects.for_org(agreement.org).filter(pk=payee_id or None).first()
    if payee is None:
        raise CapTableError("That payee is not in this org.")
    before = services._snap(agreement)
    agreement.paid_to = payee
    _sync_payee(agreement)
    agreement.save()
    services._record(
        agreement.org, by, EventKind.UPDATE, agreement, before, services._snap(agreement)
    )
    return agreement


@transaction.atomic
def update_payee(payee, data, by=None) -> Payee:
    payee = Payee.objects.select_for_update().get(pk=payee.pk)
    before = services._snap(payee)
    for key in PAYEE_FIELDS:
        if key in data:
            setattr(payee, key, _text(Payee, key, data[key]))
    have = details(payee)
    for key in DETAIL_KEYS:
        if key in data:
            value = str(data[key]).replace("\r\n", "\n").strip()[:500]
            if key.endswith("_routing"):
                value = _routing(value)
            elif key == "bank_account":
                value = _account(value)
            have[key] = value
    payee.details = json.dumps({k: v for k, v in have.items() if v}) if any(have.values()) else ""
    payee.save()
    for agreement in _unsigned(payee).select_related("paid_to"):
        _sync_payee(agreement)
        agreement.save(update_fields=["payee", "payment_method"])
    services._record(payee.org, by, EventKind.UPDATE, payee, before, services._snap(payee))
    return payee


def payee_address(payee) -> str:
    return ", ".join(line.strip() for line in payee.address.splitlines() if line.strip())


def payee_contact(payee) -> str:
    tax = f"TIN {payee.tax_id}" if payee.tax_id else ""
    return " · ".join(filter(None, (tax, payee.email, payee.phone, payee.website)))


# --------------------------------------------------------------------------- #
# The payments and the payment request.
# --------------------------------------------------------------------------- #
def scheduled(agreement) -> Decimal:
    return sum((p.amount for p in agreement.payments.all()), services.ZERO)


@transaction.atomic
def add_payment(agreement, by=None) -> AgreementPayment:
    """A new row holds what the schedule has not covered yet."""
    agreement = _locked(agreement)
    if not agreement.purchase_amount:
        raise CapTableError("Enter the purchase amount first.")
    rest = agreement.purchase_amount - scheduled(agreement)
    if rest <= 0:
        raise CapTableError("The payments already add up to the purchase amount.")
    payment = AgreementPayment.objects.create(agreement=agreement, amount=rest)
    services._added(agreement.org, by, payment)
    return payment


@transaction.atomic
def update_payment(payment, data, by=None) -> AgreementPayment:
    payment = AgreementPayment.objects.select_for_update().get(pk=payment.pk)
    before = services._snap(payment)
    if "amount" in data:
        payment.amount = _amount(data["amount"])
        if payment.amount is None:
            raise CapTableError("A payment needs an amount.")
    for key in ("due", "received_on"):
        if key in data:
            setattr(payment, key, services._date(data[key]))
    payment.save()
    services._record(
        payment.agreement.org, by, EventKind.UPDATE, payment, before, services._snap(payment)
    )
    return payment


@transaction.atomic
def delete_payment(payment, by=None):
    if payment.received_on:
        raise CapTableError("That payment is received.")
    services._deleted(payment.agreement.org, by, payment)


@dataclass
class PaymentRequest:
    payments: list
    total: Decimal
    paid: Decimal
    next: Optional[object]

    @property
    def balance(self) -> Decimal:
        return self.total - self.paid

    @property
    def due_label(self) -> str:
        """The first payment not yet in: due now, or on its date."""
        if self.next is None:
            return ""
        if self.next.due is None or self.next.due <= timezone.localdate():
            return "Due Now"
        return f"Due {day(self.next.due)}"


def payment_request(agreement) -> PaymentRequest:
    payments = list(agreement.payments.all()) or [
        SimpleNamespace(due=None, amount=agreement.purchase_amount, received_on=None)
    ]
    return PaymentRequest(
        payments=payments,
        total=agreement.purchase_amount,
        paid=sum((p.amount for p in payments if p.received_on), services.ZERO),
        next=next((p for p in payments if not p.received_on), None),
    )


def request_missing(agreement) -> list:
    """What the payment request still needs. A signature is never on this list."""
    out = [
        label
        for key, label in REQUIRED
        if key in ("investor_name", "purchase_amount", "payee", "payment_method")
        and not getattr(agreement, key)
    ]
    total = scheduled(agreement)
    if total and agreement.purchase_amount and total != agreement.purchase_amount:
        cur = agreement.currency
        out.append(
            f"Payments add up to {money(total, cur)} of {money(agreement.purchase_amount, cur)}"
        )
    return out


def company(agreement) -> str:
    """What the investor is buying into: its corporate name once it has one."""
    return agreement.corporate_name or agreement.working_name


def reference(agreement) -> str:
    return f"{agreement.investor_name}, {agreement.working_name}"


def day(value) -> str:
    return f"{value:%d/%b/%Y}" if value else ""


def listed(org):
    rows = list(Agreement.objects.for_org(org).prefetch_related("signatures", "payments"))
    for a in rows:
        a.received = (
            sum((p.amount for p in a.payments.all() if p.received_on), services.ZERO) or None
        )
    return rows


# --------------------------------------------------------------------------- #
# The agreement.
# --------------------------------------------------------------------------- #
def share_text(agreement) -> str:
    amount, cap = agreement.purchase_amount, agreement.valuation_cap
    share = format((amount / cap * 100).normalize(), "f") if amount and cap else ""
    return share[: share.index(".") + 5] if "." in share else share


def render_text(agreement) -> str:
    return render_to_string(
        "captable/agreement_text.html",
        {
            "a": agreement,
            "share": share_text(agreement),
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


def promoter_key(agreement) -> str:
    """The secret in the promoter's own link. Made from the agreement and their name, so a
    link sent to one person stops working when someone else is named."""
    value = f"{agreement.pk}:{agreement.token}:{agreement.promoter_name}"
    return salted_hmac("captable.agreement.promoter", value, algorithm="sha256").hexdigest()


def png_src(data) -> str:
    return "data:image/png;base64," + base64.b64encode(bytes(data)).decode()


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
        paid_to=_usual_payee(org) or add_payee(org, by=by),
    )
    _sync_payee(agreement)
    agreement.save()
    services._added(org, by, agreement)
    return agreement


@transaction.atomic
def draft(org, data) -> Agreement:
    """A whole draft at once, from an agent, for an admin to read and sign.

    ``data``: the agreement's own fields, ``payments`` [{due, amount}] and ``payee``. The
    payee is only ever filled in, never changed: once it has a way to pay, an agent's
    ``payee`` is ignored, so a leaked token cannot redirect anyone's money.
    """
    agreement = create(org)
    payee = data.get("payee") or {}
    if payee and not agreement.paid_to.details:
        update_payee(agreement.paid_to, payee)
    terms = (*TEXT_FIELDS, *MONEY_FIELDS, "founders_pool_pct", "date")
    agreement = update(agreement, {k: data[k] for k in terms if k in data})
    for row in data.get("payments") or []:
        update_payment(add_payment(agreement), {"amount": row.get("amount"), "due": row.get("due")})
    agreement = Agreement.objects.get(pk=agreement.pk)
    blanks = list(dict.fromkeys(missing(agreement) + request_missing(agreement)))
    if blanks:
        raise CapTableError("Still blank: " + ", ".join(blanks) + ".")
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


def _text(model, key, value) -> str:
    value = str(value).replace("\r\n", "\n").strip()
    if len(value) > model._meta.get_field(key).max_length:
        raise CapTableError("That is too long.")
    if key in ("investor_email", "email") and value:
        try:
            validate_email(value)
        except ValidationError:
            raise CapTableError("That is not an email address.")
    return value


def _locked(agreement) -> Agreement:
    return Agreement.objects.select_for_update().get(pk=agreement.pk)


@transaction.atomic
def update(agreement, data, by=None) -> Agreement:
    """Terms change until someone signs."""
    agreement = _locked(agreement)
    before = services._snap(agreement)
    terms = [k for k in (*TEXT_FIELDS, *MONEY_FIELDS, "founders_pool_pct", "date") if k in data]
    if terms and agreement.signatures.exists():
        raise CapTableError("The agreement is signed.")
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
            value = _text(Agreement, key, value)
        setattr(agreement, key, value)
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
    if not agreement.text:
        blanks = missing(agreement)
        if blanks:
            raise CapTableError("Still blank: " + ", ".join(blanks) + ".")
        agreement.text = render_text(agreement)
        agreement.text_sha256 = sha256(agreement.text)
    if sha != agreement.text_sha256:
        raise CapTableError("The agreement changed while this page was open. Read it again.")
    address = (address or "").strip()[:300]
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
        raise CapTableError("The investor has signed.")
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
