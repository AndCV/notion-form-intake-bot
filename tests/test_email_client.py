from datetime import date, datetime
from email import message_from_string
from email.header import decode_header
from types import SimpleNamespace

from lib.email_client import send_confirmation_email, send_invoice_email, send_receipt_email
from lib.schemas import AdvisorySubmission, ClassSubmission

BUSINESS_NAME = "Test Co"


def _config(**overrides):
    base = dict(
        zoho_address="andres@zohomail.com",
        zoho_app_password="app-password",
        business_name=BUSINESS_NAME,
        invoice_issuer_name="Andrés Cubillo",
        invoice_tagline="Test Tagline",
        invoice_phone="555-1234",
        invoice_email="andres@zohomail.com",
        invoice_website="example.com",
    )
    base.update(overrides)
    return SimpleNamespace(**base)


def _advisory_submission():
    return AdvisorySubmission(
        page_id="page-1",
        name="Ana",
        email="ana@example.com",
        deadline=date(2026, 8, 1),
        calendar_event_id=None,
        email_sent=False,
    )


def _class_submission():
    return ClassSubmission(
        page_id="page-2",
        name="Beto",
        email="beto@example.com",
        scheduled_at=datetime(2026, 8, 2, 15, 30, 0),
        calendar_event_id=None,
        email_sent=False,
    )


def _decode_subject(message) -> str:
    parts = decode_header(message["Subject"])
    return "".join(
        chunk.decode(encoding or "utf-8") if isinstance(chunk, bytes) else chunk
        for chunk, encoding in parts
    )


def _decoded_html_body(message) -> str:
    for part in message.walk():
        if part.get_content_type() == "text/html":
            return part.get_payload(decode=True).decode("utf-8")
    raise AssertionError("No text/html part found in the message")


def _fake_smtp_ssl(mocker):
    fake_smtp = mocker.Mock()
    fake_smtp.__enter__ = mocker.Mock(return_value=fake_smtp)
    fake_smtp.__exit__ = mocker.Mock(return_value=False)
    smtp_ssl = mocker.patch("lib.email_client.smtplib.SMTP_SSL", return_value=fake_smtp)
    return smtp_ssl, fake_smtp


def _assert_sent_via_zoho(smtp_ssl, fake_smtp, recipient):
    smtp_ssl.assert_called_once_with("smtp.zoho.com", 465)
    fake_smtp.login.assert_called_once_with("andres@zohomail.com", "app-password")
    from_addr, to_addrs, message_str = fake_smtp.sendmail.call_args[0]
    assert from_addr == "andres@zohomail.com"
    assert to_addrs == [recipient]
    message = message_from_string(message_str)
    assert message["From"] == "andres@zohomail.com"
    return message


def _send_and_parse(mocker, submission):
    smtp_ssl, fake_smtp = _fake_smtp_ssl(mocker)

    send_confirmation_email(_config(), submission, b"ICS")

    return _assert_sent_via_zoho(smtp_ssl, fake_smtp, submission.email)


def test_advisory_email_mentions_deadline_business_name_and_signature(mocker):
    message = _send_and_parse(mocker, _advisory_submission())

    assert _decode_subject(message) == f"Confirmación de tu solicitud de asesoría — {BUSINESS_NAME}"
    body = _decoded_html_body(message)
    assert "01/08/2026" in body
    assert BUSINESS_NAME in body
    assert "Andrés Cubillo" in body


def test_class_email_mentions_datetime_and_business_name(mocker):
    message = _send_and_parse(mocker, _class_submission())

    assert _decode_subject(message) == f"Confirmación de tu clase — {BUSINESS_NAME}"
    body = _decoded_html_body(message)
    assert "02/08/2026" in body
    assert "15:30" in body


def test_ics_attachment_is_included(mocker):
    message = _send_and_parse(mocker, _advisory_submission())

    attachments = [part for part in message.walk() if part.get_filename() == "evento.ics"]
    assert len(attachments) == 1
    assert attachments[0].get_payload(decode=True) == b"ICS"


def test_invoice_email_is_sent_via_zoho_with_pdf_attached(mocker):
    smtp_ssl, fake_smtp = _fake_smtp_ssl(mocker)
    submission = _class_submission()

    send_invoice_email(_config(), submission, b"%PDF", "0000042")

    message = _assert_sent_via_zoho(smtp_ssl, fake_smtp, submission.email)
    assert _decode_subject(message) == "Factura 0000042"
    attachments = [part for part in message.walk() if part.get_filename() == "factura-0000042.pdf"]
    assert len(attachments) == 1
    assert attachments[0].get_payload(decode=True) == b"%PDF"


def test_receipt_email_goes_only_to_the_collaborator_with_pdf(mocker):
    """protects: the receipt reaches the collaborator alone, with its details and PDF;
    fails_when: the client is copied, details are missing, or the PDF isn't attached;
    no_claim: SMTP is mocked."""
    smtp_ssl, fake_smtp = _fake_smtp_ssl(mocker)
    details = [("Cliente", "Ana"), ("Trabajo", "Cálculo"), ("Monto", "₡15.000")]

    send_receipt_email(_config(), "Colaborador Uno", "uno@example.com", details, b"%PDF", "0000007")

    message = _assert_sent_via_zoho(smtp_ssl, fake_smtp, "uno@example.com")
    assert _decode_subject(message) == "Recibo de pago por servicios N.º 0000007"
    body = _decoded_html_body(message)
    assert "Hola Colaborador Uno" in body and "₡15.000" in body and "Cálculo" in body
    [pdf] = [p for p in message.walk() if p.get_filename() == "recibo-0000007.pdf"]
    assert pdf.get_payload(decode=True) == b"%PDF"


def test_price_increase_note_shows_how_to_pay_and_the_pay_later_link(mocker):
    """protects: a price increase tells the client how to pay the extra (SINPE or transfer) and links to pay one or two days later;
    fails_when: the SINPE number, the account, the amount, or the link is missing;
    no_claim: the HTML layout is not checked, only the content."""
    from lib.email_client import send_price_credit_email

    smtp_ssl, fake_smtp = _fake_smtp_ssl(mocker)

    send_price_credit_email(
        _config(),
        ["cliente@example.com"],
        client_name="Ana",
        job="Cálculo",
        service_date="10/10/2026",
        invoice_number="0000042",
        old_price="₡12.000",
        new_price="₡15.000",
        difference="+₡3.000",
        extra_to_pay="₡3.000",
        sinpe_number="8888-0000",
        account_owner="Titular Prueba",
        bank_account="CR00 0000 0000 0000 0000 00",
        defer_url="https://example.com/pago-diferido/7/abc",
    )

    message = _assert_sent_via_zoho(smtp_ssl, fake_smtp, "cliente@example.com")
    body = _decoded_html_body(message)
    assert "₡3.000" in body and "8888-0000" in body and "CR00 0000 0000 0000 0000 00" in body
    assert "Titular Prueba" in body
    assert 'href="https://example.com/pago-diferido/7/abc"' in body


def test_price_decrease_note_has_no_payment_section(mocker):
    """protects: a lower price asks the client for nothing;
    fails_when: payment details or a pay-later link appear in the note;
    no_claim: the HTML layout is not checked, only the absence of payment content."""
    from lib.email_client import send_price_credit_email

    smtp_ssl, fake_smtp = _fake_smtp_ssl(mocker)

    send_price_credit_email(
        _config(),
        ["cliente@example.com"],
        client_name="Ana",
        job="Cálculo",
        service_date="10/10/2026",
        invoice_number="0000042",
        old_price="₡15.000",
        new_price="₡12.000",
        difference="−₡3.000",
        sinpe_number="8888-0000",
        defer_url="https://example.com/pago-diferido/7/abc",
    )

    message = _assert_sent_via_zoho(smtp_ssl, fake_smtp, "cliente@example.com")
    body = _decoded_html_body(message)
    assert "8888-0000" not in body and "pago-diferido" not in body and "Para pagar" not in body
