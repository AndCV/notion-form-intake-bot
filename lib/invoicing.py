"""Builds the invoice PDF: renders templates/invoice.html with Jinja2, then
converts it to PDF with WeasyPrint.

Kept free of any database/email dependency so it's easy to test and to run
standalone (see scripts/generate_sample_invoice.py). The invoice number is
taken by the caller (lib/db.create_service) and passed in already formatted.
"""

from __future__ import annotations

from datetime import date
from decimal import Decimal
from pathlib import Path

from jinja2 import Environment, FileSystemLoader
from weasyprint import HTML

from .config import Config
from .financing import FEE_CLIENT, client_fee, client_total
from .schemas import Submission

_TEMPLATES_DIR = Path(__file__).resolve().parent.parent / "templates"
_env = Environment(loader=FileSystemLoader(_TEMPLATES_DIR), autoescape=True)


def format_invoice_number(number: int) -> str:
    return f"{number:07d}"


def format_currency(value: float, symbol: str) -> str:
    return f"{symbol}{value:,.0f}".replace(",", "")


def render_invoice_html(
    config: Config, submission: Submission, invoice_number: str, issue_date: date
) -> str:
    price = Decimal(str(submission.price or 0))
    symbol = config.invoice_currency_symbol
    fee = client_fee(price, submission.financing)
    template = _env.get_template("invoice.html")
    return template.render(
        issuer_name=config.invoice_issuer_name,
        invoice_number=invoice_number,
        issue_date=issue_date.strftime("%d / %m / %Y"),
        client_name=submission.name,
        item_description=submission.detail or "",
        item_price=format_currency(price, symbol),
        item_total=format_currency(price, symbol),
        grand_total=format_currency(client_total(price, submission.financing), symbol),
        financing_fee=format_currency(fee, symbol) if fee else None,
        financing_rate=int(FEE_CLIENT * 100),
        payment_method=config.invoice_payment_method,
        phone=config.invoice_phone,
        email=config.invoice_email,
        address=config.invoice_address,
        website=config.invoice_website,
    )


RECEIPT_TERMS = (
    "Recibo de pago por servicios profesionales prestados de forma independiente. "
    "Este documento no constituye una factura electrónica con validez fiscal ante el "
    "Ministerio de Hacienda."
)


def render_receipt_html(
    config: Config,
    collaborator_name: str,
    description: str,
    amount: float,
    receipt_number: str,
    issue_date: date,
) -> str:
    """Payment receipt for a collaborator: same letterhead as the invoice,
    with the business as payer and the collaborator as payee."""
    formatted_amount = format_currency(amount, config.invoice_currency_symbol)
    template = _env.get_template("invoice.html")
    return template.render(
        document_title="RECIBO DE PAGO",
        party_label="PAGADO A:",
        number_label="Recibo N.&ordm;:",
        terms=RECEIPT_TERMS,
        issuer_name=config.invoice_issuer_name,
        invoice_number=receipt_number,
        issue_date=issue_date.strftime("%d / %m / %Y"),
        client_name=collaborator_name,
        item_description=description,
        item_price=formatted_amount,
        item_total=formatted_amount,
        payment_method="",
        phone=config.invoice_phone,
        email=config.invoice_email,
        address=config.invoice_address,
        website=config.invoice_website,
    )


def build_receipt_pdf(
    config: Config,
    collaborator_name: str,
    description: str,
    amount: float,
    receipt_number: str,
    issue_date: date,
) -> bytes:
    html = render_receipt_html(
        config, collaborator_name, description, amount, receipt_number, issue_date
    )
    return render_invoice_pdf(html)


def render_invoice_pdf(html: str) -> bytes:
    return HTML(string=html).write_pdf()


def build_invoice_pdf(
    config: Config, submission: Submission, invoice_number: str, issue_date: date
) -> bytes:
    html = render_invoice_html(config, submission, invoice_number, issue_date)
    return render_invoice_pdf(html)
