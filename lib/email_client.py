"""Sends the confirmation email via Zoho Mail (SMTP over SSL + App
Password), with the .ics attached.

Sent from a personal Zoho Mail account instead of a transactional provider
(e.g. Resend) because there's no verified custom domain: Zoho doesn't
require one to send to any recipient, only an App Password for the sending
account (see README, "Zoho Mail (sending email)" section).

The email copy itself is isolated in _advisory_email and _class_email below
so it's easy to edit without touching the rest of the send logic. The copy
stays in Spanish on purpose: it's real content sent to real Spanish-speaking
clients, not code.
"""

from __future__ import annotations

import smtplib
from dataclasses import dataclass, field
from email import encoders
from html import escape
from email.mime.base import MIMEBase
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText

from . import zoho_api
from .config import Config
from .schemas import AdvisorySubmission, Submission, recipients

# Same palette as the invoice letterhead (see templates/invoice.html), so the
# email signature matches the PDF branding.
_NAVY = "#0F226F"
_TEAL = "#3CCACF"
_GRAY = "#6A6F86"

# Personal (@zohomail.com) and free-plan accounts use smtp.zoho.com; paid
# organization accounts on a custom domain use smtppro.zoho.com instead.
_SMTP_HOST = "smtp.zoho.com"
_SMTP_PORT = 465


def _wrap_email_html(content: str) -> str:
    """Wraps the email body in an explicit white card.

    Gmail's dark theme repaints any color it judges "close to black" (like
    our navy) to a lighter shade for contrast, and light backgrounds
    (#EEF0F6 pills) to a darker one -- silently breaking the brand palette.
    An explicit bgcolor (attribute, not just CSS) on every colored cell,
    plus the color-scheme meta tags, tells Gmail to leave it alone.
    """
    return f"""<!doctype html>
<html>
<head>
<meta charset="utf-8">
<meta name="color-scheme" content="light">
<meta name="supported-color-schemes" content="light">
</head>
<body style="margin:0;padding:0;background-color:#ffffff;" bgcolor="#ffffff">
<table role="presentation" width="100%" cellpadding="0" cellspacing="0"
       style="background-color:#ffffff;" bgcolor="#ffffff">
    <tr>
        <td align="center" style="padding:24px 12px;">
            <table role="presentation" width="100%" cellpadding="0" cellspacing="0"
                   style="max-width:560px;background-color:#ffffff;" bgcolor="#ffffff">
                <tr>
                    <td style="font-family:Arial,Helvetica,sans-serif;font-size:14px;color:#1a1a1a;">
                        {content}
                    </td>
                </tr>
            </table>
        </td>
    </tr>
</table>
</body>
</html>"""


def _signature_html(config: Config) -> str:
    tagline_row = (
        f'<p style="margin:3px 0 0 0;font-size:12px;color:{_GRAY};background-color:#ffffff;">'
        f"{config.invoice_tagline}</p>"
        if config.invoice_tagline
        else ""
    )
    website_display = config.invoice_website.removeprefix("https://").removeprefix("http://")
    badge_links = (
        (config.invoice_phone, f"tel:{config.invoice_phone}"),
        (config.invoice_email, f"mailto:{config.invoice_email}"),
        (website_display, config.invoice_website),
    )
    # Gmail's dark theme repaints any "dark text on white" or "light bg" pair
    # it judges unstyled -- even past an explicit bgcolor on a parent <td>.
    # The mitigation that actually holds is pairing color: with a
    # background-color: in the SAME style attribute as the text itself, on
    # every element down to the leaf (span/a), not just the containing cell.
    badges = "".join(
        f"""
        <td style="background-color:#EEF0F6;border-radius:14px;padding:5px 12px;
                   font-size:11px;white-space:nowrap;" bgcolor="#EEF0F6">
            <a href="{href}" style="color:#1a1a1a;background-color:#EEF0F6;text-decoration:none;">
                <span style="color:{_TEAL};background-color:#EEF0F6;">&#9679;</span> {display}
            </a>
        </td>
        <td style="width:8px;"></td>
        """
        for display, href in badge_links
        if display
    )
    return f"""
        <table role="presentation" cellpadding="0" cellspacing="0"
               style="margin-top:24px;border-collapse:collapse;font-family:Arial,Helvetica,sans-serif;background-color:#ffffff;" bgcolor="#ffffff">
            <tr>
                <td style="background-color:{_NAVY};width:5px;" bgcolor="{_NAVY}"></td>
                <td style="background-color:{_TEAL};width:3px;" bgcolor="{_TEAL}"></td>
                <td style="padding:8px 0 10px 16px;background-color:#ffffff;" bgcolor="#ffffff">
                    <p style="margin:0;font-size:16px;font-weight:bold;color:{_NAVY};background-color:#ffffff;">{config.invoice_issuer_name}</p>
                    {tagline_row}
                    <table role="presentation" cellpadding="0" cellspacing="0" style="margin-top:8px;border-collapse:separate;">
                        <tr>{badges}</tr>
                    </table>
                </td>
            </tr>
        </table>
    """


def _advisory_email(submission: AdvisorySubmission, config: Config) -> tuple[str, str]:
    date_text = submission.deadline.strftime("%d/%m/%Y")
    subject = f"Confirmación de tu solicitud de asesoría — {config.business_name}"
    html = _wrap_email_html(f"""
        <p>Hola {submission.name},</p>
        <p>Recibimos tu solicitud de asesoría. Tu fecha límite registrada es el
        <strong>{date_text}</strong>.</p>
        <p>Te vamos a contactar antes de esa fecha para coordinar los detalles.
        Adjuntamos un evento de referencia para que lo agregues a tu
        calendario.</p>
        <p>Gracias por confiar en {config.business_name}.</p>
        {_signature_html(config)}
    """)
    return subject, html


def _class_email(submission: Submission, config: Config) -> tuple[str, str]:
    date_text = submission.scheduled_at.strftime("%d/%m/%Y a las %H:%M")
    subject = f"Confirmación de tu clase — {config.business_name}"
    html = _wrap_email_html(f"""
        <p>Hola {submission.name},</p>
        <p>Tu clase quedó agendada para el <strong>{date_text}</strong>.</p>
        <p>Adjuntamos el evento para que lo agregues a tu calendario. Cualquier
        cambio de horario avísanos con anticipación.</p>
        <p>Nos vemos pronto.</p>
        {_signature_html(config)}
    """)
    return subject, html


@dataclass
class OutgoingEmail:
    to: list[str]
    subject: str
    html: str
    # (filename, content, MIME type)
    attachments: list[tuple[str, bytes, str]] = field(default_factory=list)


def _to_mime(config: Config, email: OutgoingEmail) -> MIMEMultipart:
    message = MIMEMultipart("mixed")
    message["Subject"] = email.subject
    message["From"] = config.zoho_address
    message["To"] = ", ".join(email.to)
    message.attach(MIMEText(email.html, "html"))
    for filename, content, mime_type in email.attachments:
        maintype, subtype = mime_type.split("/", 1)
        attachment = MIMEBase(maintype, subtype)
        attachment.set_payload(content)
        encoders.encode_base64(attachment)
        attachment.add_header("Content-Disposition", "attachment", filename=filename)
        message.attach(attachment)
    return message


def _send_smtp(config: Config, email: OutgoingEmail) -> dict[str, tuple[int, bytes]]:
    """smtplib raises SMTPRecipientsRefused only when *every* recipient is
    refused; a partial refusal comes back as the returned dict instead."""
    with smtplib.SMTP_SSL(_SMTP_HOST, _SMTP_PORT) as server:
        server.login(config.zoho_address, config.zoho_app_password)
        return server.sendmail(config.zoho_address, email.to, _to_mime(config, email).as_string())


def _send(config: Config, email: OutgoingEmail) -> dict[str, tuple[int, bytes]]:
    """Sends through the Zoho Mail HTTPS API when its OAuth credentials are
    set (hosts like Render's free tier block outbound SMTP), else via SMTP.
    Returns the recipients the server refused (always empty for the API,
    which fails the whole call instead)."""
    if getattr(config, "zoho_refresh_token", ""):
        zoho_api.send(config, email)
        return {}
    return _send_smtp(config, email)


def send_confirmation_email(
    config: Config, submission: Submission, ics_bytes: bytes
) -> dict[str, tuple[int, bytes]]:
    if isinstance(submission, AdvisorySubmission):
        subject, html = _advisory_email(submission, config)
    else:
        subject, html = _class_email(submission, config)
    return _send(
        config,
        OutgoingEmail(
            recipients(submission), subject, html, [("evento.ics", ics_bytes, "text/calendar")]
        ),
    )


def send_invoice_email(
    config: Config, submission: Submission, pdf_bytes: bytes, invoice_number: str
) -> dict[str, tuple[int, bytes]]:
    html = _wrap_email_html(
        f"<p>Hola {submission.name},</p><p>Adjuntamos tu factura.</p>{_signature_html(config)}"
    )
    return _send(
        config,
        OutgoingEmail(
            recipients(submission),
            f"Factura {invoice_number}",
            html,
            [(f"factura-{invoice_number}.pdf", pdf_bytes, "application/pdf")],
        ),
    )


def send_receipt_email(
    config: Config,
    to_name: str,
    to_email: str,
    details: list[tuple[str, str]],
    pdf_bytes: bytes,
    receipt_number: str,
) -> dict[str, tuple[int, bytes]]:
    """Payment receipt for a collaborator. `details` are (label, value) rows
    shown in the body -- client, job, date, amount; never the client's price."""
    rows = "".join(
        f'<tr><td style="color:{_GRAY};padding:2px 14px 2px 0;">{escape(label)}</td>'
        f"<td><strong>{escape(value)}</strong></td></tr>"
        for label, value in details
    )
    html = _wrap_email_html(
        f"<p>Hola {escape(to_name)},</p>"
        "<p>Adjuntamos el recibo de pago por tus servicios en este trabajo:</p>"
        f'<table role="presentation" cellpadding="0" cellspacing="0">{rows}</table>'
        "<p>Gracias por tu colaboración.</p>"
        f"{_signature_html(config)}"
    )
    return _send(
        config,
        OutgoingEmail(
            [to_email],
            f"Recibo de pago por servicios N.º {receipt_number}",
            html,
            [(f"recibo-{receipt_number}.pdf", pdf_bytes, "application/pdf")],
        ),
    )


def _payment_block_html(
    extra_to_pay: str | None,
    sinpe_number: str,
    account_owner: str,
    bank_account: str,
    defer_url: str,
) -> str:
    """How to pay an increase: SINPE or transfer now, or the link to pay in
    one or two days. Empty when the price went down or nothing is to pay."""
    if not extra_to_pay:
        return ""
    lines = [f"<p>Para pagar el ajuste de <strong>{escape(extra_to_pay)}</strong> puedes:</p>", "<ul>"]
    if sinpe_number:
        lines.append(f"<li>SINPE Móvil al <strong>{escape(sinpe_number)}</strong></li>")
    if bank_account:
        lines.append(f"<li>Transferencia a la cuenta <strong>{escape(bank_account)}</strong></li>")
    if account_owner:
        lines.append(f"<li>A nombre de <strong>{escape(account_owner)}</strong></li>")
    lines.append("</ul>")
    if defer_url:
        lines.append(
            "<p>Si no puedes pagarlo hoy, puedes pagarlo uno o dos días después. "
            f'<a href="{escape(defer_url)}" style="color:{_NAVY};font-weight:bold;">'
            "Quiero pagarlo después</a>.</p>"
        )
    return "".join(lines)


def send_price_credit_email(
    config: Config,
    to_emails: list[str],
    *,
    client_name: str,
    job: str,
    service_date: str,
    invoice_number: str,
    old_price: str,
    new_price: str,
    difference: str,
    extra_to_pay: str | None = None,
    sinpe_number: str = "",
    account_owner: str = "",
    bank_account: str = "",
    defer_url: str = "",
    replaces_invoice: str | None = None,
    invoice_pdf: bytes | None = None,
) -> dict[str, tuple[int, bytes]]:
    """Notice that a billed service's price changed.

    All amounts are already formatted strings (the same currency format the
    invoice uses), so this module stays free of money logic. `extra_to_pay`
    is set only for an increase; it adds how to pay it (SINPE or transfer)
    and, when `defer_url` is set, a link to pay one or two days later.

    `replaces_invoice` is the cancelled invoice's number: the invoice being
    sent (`invoice_number`, attached as `invoice_pdf`) takes its place."""
    if replaces_invoice:
        heading = "FACTURA CORREGIDA · AJUSTE DE PRECIO"
        intro = (
            "Te escribimos porque el precio de tu servicio cambió. Te enviamos la factura "
            "corregida adjunta; reemplaza a la anterior, que queda anulada. Este es el detalle:"
        )
        rows = [
            ("Factura anulada", replaces_invoice),
            ("Factura nueva", invoice_number),
        ]
        subject = f"Factura corregida {invoice_number} · reemplaza la {replaces_invoice}"
    else:
        heading = "NOTA DE CRÉDITO · AJUSTE DE PRECIO"
        intro = "Te escribimos para informarte que el precio de tu servicio cambió. Este es el detalle del ajuste:"
        rows = [("Factura", invoice_number)]
        subject = f"Nota de crédito · ajuste de precio, factura {invoice_number}"
    rows += [
        ("Cliente", client_name),
        ("Trabajo", job),
        ("Fecha", service_date),
        ("Precio anterior", old_price),
        ("Precio nuevo", new_price),
    ]
    rows_html = "".join(
        f'<tr><td style="color:{_GRAY};padding:6px 24px 6px 0;border-bottom:1px solid #DDE0EA;">{escape(label)}</td>'
        f'<td style="padding:6px 0;border-bottom:1px solid #DDE0EA;text-align:right;"><strong>{escape(value)}</strong></td></tr>'
        for label, value in rows
    )
    html = _wrap_email_html(
        f'<p style="margin:0 0 4px 0;font-size:12px;letter-spacing:.08em;color:{_GRAY};">{escape(heading)}</p>'
        f'<p style="margin:0 0 16px 0;font-size:20px;font-weight:bold;color:{_NAVY};">Precio actualizado</p>'
        f"<p>Hola {escape(client_name)},</p>"
        f"<p>{escape(intro)}</p>"
        f'<table role="presentation" cellpadding="0" cellspacing="0" style="width:100%;max-width:460px;">{rows_html}'
        f'<tr><td style="padding:10px 24px 0 0;color:{_NAVY};font-weight:bold;">Diferencia</td>'
        f'<td style="padding:10px 0 0 0;text-align:right;color:{_NAVY};font-weight:bold;">{escape(difference)}</td></tr>'
        "</table>"
        f"{_payment_block_html(extra_to_pay, sinpe_number, account_owner, bank_account, defer_url)}"
        "<p>Si tienes alguna duda sobre este ajuste, responde a este correo.</p>"
        f"{_signature_html(config)}"
    )
    return _send(
        config,
        OutgoingEmail(
            to_emails,
            subject,
            html,
            [(f"factura-{invoice_number}.pdf", invoice_pdf, "application/pdf")] if invoice_pdf else [],
        ),
    )
