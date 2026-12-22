"""The agreement and the payment request as PDF files.

ReportLab, because it installs with pip alone; the fonts (Roboto, Apache 2.0) are in
``fonts/`` so that a name in any European script prints.
"""

import io
from html import escape
from html.parser import HTMLParser
from pathlib import Path

from django.utils import timezone
from reportlab.lib.colors import HexColor
from reportlab.lib.enums import TA_RIGHT
from reportlab.lib.pagesizes import letter
from reportlab.lib.styles import ParagraphStyle
from reportlab.lib.units import inch
from reportlab.lib.utils import ImageReader
from reportlab.pdfbase import pdfmetrics
from reportlab.pdfbase.ttfonts import TTFont
from reportlab.platypus import Image, KeepTogether, Paragraph, SimpleDocTemplate, Spacer, Table

from apps.commons import storage

from . import agreements
from .models import SignerRole
from .templatetags.captable_fmt import cents, money

FONTS = Path(__file__).parent / "fonts"
BLUE, LINE, SHADE = HexColor("#2183a9"), HexColor("#cccccc"), HexColor("#f4f4f4")

for name, file in (("Roboto", "Roboto-Regular"), ("Roboto-Bold", "Roboto-Bold")):
    pdfmetrics.registerFont(TTFont(name, FONTS / f"{file}.ttf"))
pdfmetrics.registerFontFamily(
    "Roboto", normal="Roboto", bold="Roboto-Bold", italic="Roboto", boldItalic="Roboto-Bold"
)

BODY = ParagraphStyle("body", fontName="Roboto", fontSize=9.5, leading=14)
RIGHT = ParagraphStyle("right", BODY, alignment=TA_RIGHT)
TEXT = ParagraphStyle("text", BODY, fontSize=10.5, leading=15, spaceAfter=6)
H1 = ParagraphStyle("h1", TEXT, fontName="Roboto-Bold", fontSize=16, leading=20, spaceAfter=8)
H2 = ParagraphStyle("h2", TEXT, fontName="Roboto-Bold", fontSize=11.5, spaceBefore=8, spaceAfter=3)
NAME = ParagraphStyle("name", BODY, fontSize=14, leading=19)
TITLE = ParagraphStyle("title", BODY, fontName="Roboto-Bold", fontSize=12, textColor=BLUE)


def _p(value, style=BODY, bold=False):
    text = escape(str(value), quote=False).replace("\n", "<br/>")
    return Paragraph(f"<b>{text}</b>" if bold else text, style)


def _logo(url, size):
    """The venture's logo, or None when there is none we can print (an SVG, a dead link)."""
    data = storage.fetch(url)
    try:
        return _image(data, size, size) if data else None
    except Exception:
        return None


def _image(data, width, height):
    """The PNG as large as fits in width x height."""
    w, h = ImageReader(io.BytesIO(bytes(data))).getSize()
    scale = min(width / w, height / h)
    return Image(io.BytesIO(bytes(data)), w * scale, h * scale, hAlign="LEFT")


def _table(rows, widths, *style, heights=None):
    base = [
        ("VALIGN", (0, 0), (-1, -1), "TOP"),
        ("LEFTPADDING", (0, 0), (-1, -1), 0),
        ("RIGHTPADDING", (0, 0), (-1, -1), 8),
        ("TOPPADDING", (0, 0), (-1, -1), 1),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 1),
    ]
    return Table(
        rows,
        colWidths=[w * inch for w in widths],
        rowHeights=heights,
        style=base + list(style),
        hAlign="LEFT",
    )


def _build(story, title, margin):
    out = io.BytesIO()
    SimpleDocTemplate(
        out,
        pagesize=letter,
        leftMargin=margin * inch,
        rightMargin=margin * inch,
        topMargin=0.6 * inch,
        bottomMargin=0.6 * inch,
        title=title,
    ).build(story)
    return out.getvalue()


def payment_request(agreement, agreement_url="") -> bytes:
    """The invoice layout: the venture on top, the schedule, then who is paid and how."""
    payee, ask = agreement.paid_to, agreements.payment_request(agreement)

    def usd(value):
        return cents(value, agreement.currency)

    company, org = agreements.company(agreement), agreement.org
    logo = _logo(org.logo_url, 0.8 * inch)
    head = [Paragraph(f"<b>{escape(company, quote=False)}</b>", NAME)]
    if org.website:
        head.append(_p(org.website))
    title = "Pre-Incorporation Subscription Agreement"
    if agreement_url:
        named = Paragraph(
            f'<link href="{escape(agreement_url)}" color="#2183a9"><u>{title}</u></link>', BODY
        )
    else:
        named = _p(title)
    facts = [
        [_p("Investing in"), _p(company, bold=True)],
        [
            _p("You receive"),
            _p("A SAFE (Simple Agreement for Future Equity), issued when the company is formed"),
        ],
        [_p("Agreement"), named],
        [_p("Agreement date"), _p(agreements.day(agreement.date))],
    ]
    if agreement.valuation_cap:
        facts += [
            [
                _p("Post-money valuation cap"),
                _p(money(agreement.valuation_cap, agreement.currency)),
            ],
            [_p("Your share"), _p(f"{agreements.share_text(agreement)}%")],
        ]
    items = [
        [
            _p("Item", bold=True),
            _p("Description", bold=True),
            _p("Due", bold=True),
            _p("Amount", RIGHT, True),
        ],
        [
            _p("SAFE investment", ParagraphStyle("item", BODY, textColor=BLUE)),
            _table(facts, (1.75, 4.1)),
            "",
            "",
        ],
    ]
    for i, payment in enumerate(ask.payments, 1):
        items.append(
            [
                "",
                _p(f"Payment {i}" if len(ask.payments) > 1 else "Purchase Amount"),
                _p(agreements.day(payment.due) or "Now"),
                _p(usd(payment.amount), RIGHT),
            ]
        )
    meta = [
        [_p("Request Date"), _p(agreements.day(timezone.localdate()))],
        [_p("Total"), _p(usd(ask.total))],
    ]
    totals = [
        [_p("Total"), _p(usd(ask.total), RIGHT)],
        [_p("Paid to Date"), _p(usd(ask.paid), RIGHT)],
        [_p("Balance"), _p(usd(ask.balance), RIGHT)],
    ]
    if ask.next:
        meta.append([_p(ask.due_label), _p(usd(ask.next.amount))])
        totals.append([_p(ask.due_label, bold=True), _p(usd(ask.next.amount), RIGHT, True)])
    to = [_p(agreement.investor_name, bold=True)]
    to += [_p(x) for x in (agreement.investor_address, agreement.investor_email) if x]
    to_pay = f"<b>{escape(payee.name, quote=False)}</b>, who may spend it on work for "
    paid_to = [Paragraph(to_pay + escape(company, quote=False), BODY)]
    paid_to += [
        _p(x) for x in (agreements.payee_address(payee), agreements.payee_contact(payee)) if x
    ]
    ways = [[_p("Paid to"), paid_to]]
    ways += [[_p(label), _p(text)] for label, text in agreements.detail_lines(payee)]
    ways.append([_p("Reference"), _p(agreements.reference(agreement))])
    rule = [
        ("LINEABOVE", (0, 0), (-1, 0), 0.75, LINE),
        ("LINEBELOW", (0, -1), (-1, -1), 0.75, LINE),
        ("TOPPADDING", (0, 0), (-1, -1), 7),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 7),
        ("LEFTPADDING", (0, 0), (-1, -1), 7),
    ]
    story = [
        _table(
            [[logo, head]] if logo else [[head]],
            (1.05, 6.45) if logo else (7.5,),
            ("LEFTPADDING", (0, 0), (0, 0), 7),
            ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
        ),
        Spacer(1, 14),
        _table([[_p("PAYMENT REQUEST", TITLE)]], (7.5,), ("LEFTPADDING", (0, 0), (-1, -1), 7)),
        Spacer(1, 4),
        _table([[_table(meta, (1.4, 1.8)), to]], (3.6, 3.9), *rule),
        _table(
            items,
            (1.3, 3.9, 1.1, 1.2),
            *rule,
            ("BACKGROUND", (0, 1), (-1, -1), SHADE),
            ("LINEABOVE", (0, 1), (-1, -1), 0.75, LINE),
            ("SPAN", (1, 1), (-1, 1)),
        ),
        Spacer(1, 12),
        KeepTogether(
            _table(
                [
                    [
                        _table(ways, (1.1, 3.6)),
                        _table(totals, (1.4, 1.2), ("RIGHTPADDING", (1, 0), (1, -1), 0)),
                    ]
                ],
                (4.8, 2.7),
                ("LEFTPADDING", (0, 0), (0, 0), 7),
            )
        ),
    ]
    return _build(story, f"Payment Request, {agreement.investor_name}", 0.5)


class _Flow(HTMLParser):
    """agreement_text.html as flowables. It holds h1, h2, p, b and two-column tables."""

    def __init__(self):
        super().__init__()
        self.story, self.rows, self.buffer = [], [], None

    def handle_starttag(self, tag, attrs):
        if tag in ("h1", "h2", "p", "td"):
            self.buffer = ""
        elif tag == "b" and self.buffer is not None:
            self.buffer += "<b>"
        elif tag == "table":
            self.rows = []
        elif tag == "tr":
            self.rows.append([])

    def handle_data(self, data):
        if self.buffer is not None:
            self.buffer += escape(data, quote=False)

    def handle_endtag(self, tag):
        if tag == "b" and self.buffer is not None:
            self.buffer += "</b>"
        elif tag == "td":
            self.rows[-1].append(Paragraph(self.buffer, TEXT))
            self.buffer = None
        elif tag in ("h1", "h2", "p"):
            self.story.append(Paragraph(self.buffer, {"h1": H1, "h2": H2, "p": TEXT}[tag]))
            self.buffer = None
        elif tag == "table":
            rule = ("LINEBELOW", (0, 0), (-1, -1), 0.5, LINE)
            self.story += [_table(self.rows, (3.6, 2.9), rule), Spacer(1, 8)]


def agreement(agreement) -> bytes:
    """The agreement as signed, or as it reads now, with a line for each signature."""
    flow = _Flow()
    flow.feed(agreements.current_text(agreement))
    columns = []
    for role, name in (
        (SignerRole.INVESTOR, agreement.investor_name),
        (SignerRole.PROMOTER, agreement.promoter_name),
    ):
        sig = agreements.signature(agreement, role)
        below = [sig.name, sig.address, f"{sig.signed_at:%B %d, %Y, %H:%M} UTC"] if sig else [name]
        columns.append(
            _table(
                [
                    [_p(role.label, bold=True)],
                    [_image(sig.drawn, 2.7 * inch, 0.8 * inch) if sig else Spacer(1, 0.8 * inch)],
                    [[_p(x) for x in below if x] or ""],
                ],
                (2.9,),
                ("LINEBELOW", (0, 1), (0, 1), 0.75, HexColor("#444444")),
                ("VALIGN", (0, 1), (0, 1), "BOTTOM"),
                heights=[None, 0.9 * inch, None],
            )
        )
    flow.story += [Spacer(1, 14), KeepTogether(_table([columns], (3.25, 3.25)))]
    return _build(flow.story, "Pre-Incorporation Subscription Agreement", 1)
