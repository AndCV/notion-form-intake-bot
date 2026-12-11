"""Parsing of BN statement debits and BAC transaction emails. Synthetic data
only: the real statements and notifications hold the owner's own spend
details (merchant, amount) that don't need to live in the repo."""

from datetime import date
from decimal import Decimal

from lib.payment_mail import (
    parse_apple_receipt,
    parse_bac_transaction,
    parse_bn_statement_debits,
    parse_bn_voucher,
    parse_coopenae_transaction,
    parse_wink_bill_payment,
    parse_wink_send,
    parse_wink_transaction,
)

STATEMENT_WITH_DEBITS = """Datos del cliente
Nombre: ANDRES DAVID CUBILLO VILLALOBOS
Número de cuenta:
200-01-153-082164-8
Fecha último estado: 18/09/2026
Fecha éste estado: 16/10/2026
FECHA NÚMERO DESCRIPCIÓN MONTO SALDO DIARIO
21-09 601118 18-09-26 R INSTITUCIONAL TEC CA CARTAGO CRI 500.00- 2,575.29
21-09 94988933 19-09-26 PEREZ SOLANO MARIA/LO QUE DEB A 6075918 10,000.00+ 11,175.29
21-09 71220099 20-09-26 SUPERMERCADO XYZ SAN JOSE CRI 8,250.50- 20,175.29
21-09 88112233 21-09-26 CUBILLO VILLALOBOS A/RECARGA DE DINERO 5,000.00- 15,175.29
"""

BAC_HTML = """<table>
<tr><td>Comercio:</td><td><b>LIBRERIA UNIVERSAL</b></td></tr>
<tr><td>Ciudad y pa&iacute;s:</td><td>San Jos&eacute;, Costa Rica</td></tr>
<tr><td>Fecha:</td><td><b>Oct 15, 2026, 14:05</b></td></tr>
<tr><td>MASTER:</td><td>************1234</td></tr>
<tr><td>Autorizaci&oacute;n:</td><td>009988</td></tr>
<tr><td>Referencia:</td><td>112233445566</td></tr>
<tr><td>Tipo de Transacci&oacute;n:</td><td>COMPRA</td></tr>
<tr><td>Monto:</td><td><b>CRC 8,500.00</b></td></tr>
</table>"""


def test_bn_statement_debits_are_the_owners_own_spend():
    """protects: every "-" line becomes a debit with amount/date/description, credits ignored,
      the statement owner is returned, and a self-transfer line (NAME/CONCEPT) splits its
      payer into counterparty the same way a credit does;
    fails_when: a credit leaks in, a debit is lost, the owner is wrong, or a self-transfer's
      name lands in description instead of counterparty (so it can't be filtered later);
    no_claim: verified only against synthetic lines matching the real statement's layout."""
    owner, debits = parse_bn_statement_debits(STATEMENT_WITH_DEBITS)

    assert owner == "ANDRES DAVID CUBILLO VILLALOBOS"
    assert [(d.counterparty, d.description, d.amount, d.occurred_on) for d in debits] == [
        ("", "R INSTITUCIONAL TEC CA CARTAGO CRI", Decimal(500), date(2026, 9, 18)),
        ("", "SUPERMERCADO XYZ SAN JOSE CRI", Decimal("8250.50"), date(2026, 9, 20)),
        ("CUBILLO VILLALOBOS A", "RECARGA DE DINERO", Decimal(5000), date(2026, 9, 21)),
    ]
    assert all(d.source == "bn_statement_debit" for d in debits)
    assert len({d.external_ref for d in debits}) == 3


WINK_TRANSACTION = """Notificación de transacción

¡Hola Winker!

Se registró una transacción con tu tarjeta. Estos son los detalles de la transacción:

Tarjeta utilizada: Terminada en 9900
Monto de la compra: 5,000.00
Comercio: RESTAURANTE DEMO SAN JOSE CR
Fecha y hora: 15/10/2026, 01:30 PM (hora de Costa Rica)
"""


def test_wink_transaction_reads_merchant_amount_and_date():
    """protects: a Wink card-purchase email's Comercio/Monto de la compra/Fecha y hora
      fields become a Movement, separately from parse_wink_send's transfer emails;
    fails_when: the merchant, amount or date is missing or misparsed;
    no_claim: verified once against a real Wink card-transaction email's field layout
      (values here are synthetic)."""
    m = parse_wink_transaction(WINK_TRANSACTION, "<winktxn1@x>")

    assert m.counterparty == "RESTAURANTE DEMO SAN JOSE CR"
    assert m.amount == Decimal("5000.00")
    assert m.occurred_on == date(2026, 10, 15)
    assert m.source == "wink_transaction" and m.external_ref == "<winktxn1@x>"


def test_wink_transaction_missing_fields_returns_none():
    """protects: a Wink "Notificación de envío" (transfer) or unrelated email doesn't
      become a phantom card-purchase Movement;
    fails_when: a required field (Comercio/Monto de la compra/Fecha y hora) is missing
      but a Movement is built anyway."""
    assert parse_wink_transaction("Hola Winker, gracias por usar Wink.", "<winktxn2@x>") is None


WINK_BILL_PAYMENT = """Se ha procesado tu pago

¡Hola Andres!

Tu pago ha sido procesado correctamente. Acá te dejamos los detalles de la transacción:
*Servicio:* Liberty Postpago &amp; Servicios
*Monto debitado:* 51,592.58 colones
*Cuenta de origen:* CR19081400011036090690
*Número de comprobante:* 261102125
*Fecha del pago:* 02/11/2026

*Importante:* Este mensaje se genera de forma automática, por favor no respondás a este correo.
"""


def test_wink_bill_payment_reads_service_amount_and_date():
    """protects: a Wink "Pago de servicios públicos" email's Servicio/Monto debitado/Fecha
      del pago fields become a Movement, separately from parse_wink_send's transfer emails
      and parse_wink_transaction's card purchases; an HTML entity in the service name
      (&amp;) is unescaped;
    fails_when: the service, amount or date is missing or misparsed, or the service name
      keeps its raw HTML entity;
    no_claim: verified once against a real Wink bill-pay email's field layout (values here
      are synthetic)."""
    m = parse_wink_bill_payment(WINK_BILL_PAYMENT, "<winkbill1@x>")

    assert m.counterparty == "Liberty Postpago & Servicios"
    assert m.amount == Decimal("51592.58")
    assert m.occurred_on == date(2026, 11, 2)
    assert m.source == "wink_bill_payment" and m.external_ref == "<winkbill1@x>"
    assert "261102125" in m.description


def test_wink_bill_payment_missing_fields_returns_none():
    """protects: a Wink "Notificación de envío" (transfer) or "Notificación de transacción"
      (card purchase) email doesn't become a phantom bill-payment Movement;
    fails_when: a required field (Servicio/Monto debitado/Fecha del pago) is missing but a
      Movement is built anyway."""
    assert parse_wink_bill_payment("Hola Winker, gracias por usar Wink.", "<winkbill2@x>") is None


def test_bac_transaction_reads_merchant_amount_and_date():
    """protects: the HTML table's Comercio/Fecha/Monto fields become a Movement in CRC;
    fails_when: a non-CRC amount is counted, or a reversal type isn't filtered out;
    no_claim: verified once against a real BAC email's field layout (values are synthetic)."""
    m = parse_bac_transaction(BAC_HTML, "<bac1@x>")

    assert m.counterparty == "LIBRERIA UNIVERSAL"
    assert m.amount == Decimal("8500.00")
    assert m.occurred_on == date(2026, 10, 15)
    assert m.description == "Compra"
    assert m.source == "bac_transaction" and m.external_ref == "<bac1@x>"


def test_bac_transaction_skips_non_crc_and_reversals():
    """protects: a USD charge or a reversal doesn't silently inflate the CRC expense total;
    fails_when: either slips through as a counted Movement;
    no_claim: 'ANULACION' is a guess at BAC's reversal wording, not confirmed from a real sample."""
    usd = BAC_HTML.replace("CRC 8,500.00", "USD 16.00")
    reversal = BAC_HTML.replace("COMPRA", "ANULACION")

    assert parse_bac_transaction(usd, "<bac2@x>") is None
    assert parse_bac_transaction(reversal, "<bac3@x>") is None


def test_bac_transaction_missing_fields_returns_none():
    """protects: a malformed or unrelated HTML email doesn't become a phantom Movement;
    fails_when: a required field (Comercio/Fecha/Monto) is missing but a Movement is built anyway."""
    assert parse_bac_transaction("<p>Hola, gracias por su visita.</p>", "<bac4@x>") is None


BN_VOUCHER = """Estimado señor(a): CUBILLO VILLALOBOS ANDRES DAVID

Reciba un cordial saludo de parte del Banco Nacional.

Por este medio le hacemos llegar el comprobante de Compra realizada en SODA DEMO CARTAGO CRI el 4 de Noviembre de 2026 a las 1:25 p.m.
SODA DEMO CARTAGO CRI
Nov 4, 2026 - 1:25 p.m.
MASTERCARD    ************9117
NRO. AUT:    459615
REF:    630813361230
TOTAL:    CRC 1900,00
"""


def test_bn_voucher_reads_merchant_amount_and_date():
    """protects: BN's same-day "Voucher Digital" purchase receipt (same sender as the
      monthly statement, but sent immediately) becomes a Movement -- the merchant line
      right before the English-abbreviated date, NRO. AUT/REF/TOTAL fields, and the
      comma-decimal CRC amount (``1900,00``, opposite of the statement's dot-decimal);
    fails_when: the merchant swallows the date token, the comma/dot amount is misread,
      or the date is parsed in the wrong order;
    no_claim: verified against two real voucher emails' field layout (merchant/amount
      here are synthetic, per this file's module docstring)."""
    m = parse_bn_voucher(BN_VOUCHER, "<bnvoucher1@x>")

    assert m.counterparty == "SODA DEMO CARTAGO CRI"
    assert m.amount == Decimal("1900.00")
    assert m.occurred_on == date(2026, 11, 4)
    assert m.source == "bn_voucher" and m.external_ref == "<bnvoucher1@x>"
    assert "630813361230" in m.description
    assert "9117" in m.description


BN_VOUCHER_USD = """Estimado señor(a): CUBILLO VILLALOBOS ANDRES DAVID

Reciba un cordial saludo de parte del Banco Nacional.

Por este medio le hacemos llegar el comprobante de Compra realizada en MERPAGO MARQUESITAS SOLIDARIDAD MEX el 11 de Noviembre de 2026 a las 9:00 p.m.
MERPAGO MARQUESITAS SOLIDARIDAD MEX
Nov 11, 2026 - 9:00 p.m.
MASTERCARD    ************6852
NRO. AUT:    688275
REF:    111145859583
TOTAL:    USD 3,27
"""


def test_bn_voucher_in_usd_is_tagged_as_foreign_currency():
    """protects: a BN voucher billed straight in USD (card charges a foreign
      merchant directly, no CRC conversion line) still becomes a Movement,
      tagged currency="USD" so lib.expenses.close keeps it out of the CRC
      total instead of dropping it;
    fails_when: the parser only recognizes "TOTAL: CRC ..." and returns None
      for a "TOTAL: USD ..." voucher, silently losing the expense."""
    m = parse_bn_voucher(BN_VOUCHER_USD, "<bnvoucher3@x>")

    assert m is not None
    assert m.currency == "USD"
    assert m.amount == Decimal("3.27")
    assert m.counterparty == "MERPAGO MARQUESITAS SOLIDARIDAD MEX"
    assert m.occurred_on == date(2026, 11, 11)


BN_VOUCHER_SPANISH_MONTH = """STARBUCKS LA TRINIDAD ALAJUELA CRI
Dic 4, 2026 - 09:22 a.m.
MASTERCARD    ************6000
NRO. AUT:    508017
REF:    54715353
TOTAL:    CRC 9900,00
"""


def test_bn_voucher_accepts_spanish_month_abbreviation():
    """protects: a BN "Voucher Digital" whose date uses the Spanish abbreviation
      ("Dic" for diciembre) is still read as a Movement, not silently dropped;
    fails_when: the month regex only accepts the English abbreviations and
      parse_bn_voucher returns None for a valid Spanish-month voucher."""
    m = parse_bn_voucher(BN_VOUCHER_SPANISH_MONTH, "<bnvoucher4@x>")

    assert m is not None
    assert m.counterparty == "STARBUCKS LA TRINIDAD ALAJUELA CRI"
    assert m.amount == Decimal("9900.00")
    assert m.occurred_on == date(2026, 12, 4)
    assert "54715353" in m.description
    assert "6000" in m.description


def test_bn_voucher_missing_fields_returns_none():
    """protects: BN's monthly statement email or an unrelated message doesn't become a
      phantom same-day voucher Movement;
    fails_when: a required field (merchant+date block, NRO. AUT, TOTAL) is missing but a
      Movement is built anyway."""
    assert parse_bn_voucher("Reciba un cordial saludo de parte del Banco Nacional.", "<bnvoucher2@x>") is None


APPLE_RECEIPT = """Recibo

3 de noviembre de 2026

ID del pedido:

MQ5T615SKG

Documento:

774213871473

Cuenta de Apple:

demo@example.com

iCloud

iCloud+ con 2 TB (mensual)

Se renovará el 30 de noviembre de 2026

USD 9,99

Facturación y pago

Nombre Demo

Costa Rica

Mastercard ************9117

USD 9,99
"""


def test_apple_receipt_reads_item_amount_currency_and_date():
    """protects: Apple's "Tu recibo de Apple" email's item name, comma-decimal USD total
      and receipt date (not the "Se renovará el ..." renewal date, which has the same
      shape but a prefix) become a Movement with currency="USD";
    fails_when: the renewal date is read instead of the receipt date, the item name
      swallows the "iCloud" category line above it, or the comma-decimal amount is
      misread;
    no_claim: verified against two real Apple receipt emails' field layout (the account
      email and name here are synthetic, per this file's module docstring)."""
    m = parse_apple_receipt(APPLE_RECEIPT, "<apple1@x>")

    assert m.counterparty == "iCloud+ con 2 TB (mensual)"
    assert m.amount == Decimal("9.99")
    assert m.currency == "USD"
    assert m.occurred_on == date(2026, 11, 3)
    assert m.source == "apple_receipt" and m.external_ref == "<apple1@x>"
    assert "MQ5T615SKG" in m.description


def test_apple_receipt_missing_fields_returns_none():
    """protects: an unrelated Apple email (e.g. a sign-in alert) doesn't become a
      phantom Movement;
    fails_when: a required field (receipt date, item+amount) is missing but a Movement
      is built anyway."""
    assert parse_apple_receipt("Tu ID de Apple se usó para iniciar sesión.", "<apple2@x>") is None


WINK_CARD_PAYMENT = """¡Pago de tarjeta de crédito exitoso!

Hola Winker, te informamos que se ha efectuado exitosamente el pago de la tarjeta de crédito:

Tarjeta de crédito: XXXX XXXX XXXX 4880
Titular: Andres Cubillo Villalobos
Tipo de pago: Pago de contado
Monto: ₡50,888.29
"""


def test_wink_card_payment_is_not_an_expense():
    """protects: Wink's "Pago de tarjeta de crédito" (paying the card's balance) isn't read
      as a Movement, since the card's purchases are already counted one by one;
    fails_when: a Wink parser builds a Movement from the balance-payment email, which
      would count the same spend twice."""
    assert parse_wink_bill_payment(WINK_CARD_PAYMENT, "<winkcardpay@x>") is None
    assert parse_wink_transaction(WINK_CARD_PAYMENT, "<winkcardpay@x>") is None
    assert parse_wink_send(WINK_CARD_PAYMENT, "<winkcardpay@x>") is None


def _coopenae_html(body: str) -> str:
    return (
        '<html><head><title>Coopenae</title></head><body>'
        '<h2 style="text-align:center;">Transacci&oacute;n COOPENAE</h2>'
        f'<p style="text-align:left;">    COOPENAE informa que {body}</p>'
        "<p>Importante: Si desea mas informacion comuniquese al 2257-0000.</p>"
        "</body></html>"
    )


COOPENAE_CRC_HTML = _coopenae_html(
    "se ha realizado una transaccion en SUPER EJEMPLO             Curridabat   CR, "
    "el 10-12-2026 a las 17:03 con su tarjeta Visa terminada en 1234, "
    "autorizacion 965178, referencia 634423656653, por COLONES 4,000.00."
)
COOPENAE_USD_HTML = _coopenae_html(
    "se ha realizado una transaccion en TIENDA EJEMPLO CANCUN QROO MX, "
    "el 15-11-2026 a las 13:32 con su tarjeta Visa terminada en 1234, "
    "autorizacion 665203, referencia 631919506203, por DOLARES 53.26."
)


def test_coopenae_transaction_reads_crc_purchase():
    """protects: a COOPENAE "Notificacion de transaccion" (the issuer behind the Wink
      Visa card) becomes a CRC Movement with the merchant, day and card's last four;
    fails_when: the HTML-only body, the dd-mm-yyyy date or the COLONES amount isn't
      read, so that card's purchases never reach the nightly total."""
    m = parse_coopenae_transaction(COOPENAE_CRC_HTML, "<coop1@x>")
    assert m is not None
    assert m.source == "coopenae_transaction"
    assert m.occurred_on == date(2026, 12, 10)
    assert m.amount == Decimal("4000.00")
    assert m.currency == "CRC"
    assert m.counterparty == "SUPER EJEMPLO Curridabat CR"
    assert "1234" in m.description
    assert m.external_ref == "<coop1@x>"


def test_coopenae_transaction_reads_usd_purchase():
    """protects: a purchase COOPENAE billed in DOLARES is kept as a USD Movement
      instead of being dropped or added to the colones total;
    fails_when: DOLARES isn't mapped to USD."""
    m = parse_coopenae_transaction(COOPENAE_USD_HTML, "<coop2@x>")
    assert m is not None
    assert m.currency == "USD"
    assert m.amount == Decimal("53.26")
    assert m.occurred_on == date(2026, 11, 15)


def test_coopenae_unrelated_email_returns_none():
    """protects: COOPENAE's monthly "Estado de cuenta" email (same sender) isn't read as
      a purchase;
    fails_when: a Movement is built without the transaction sentence."""
    html = "<p>Adjunto encontrara el Estado de Cuenta de su Tarjeta de Credito.</p>"
    assert parse_coopenae_transaction(html, "<coop3@x>") is None
