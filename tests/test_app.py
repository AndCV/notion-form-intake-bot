"""Integration tests: the real FastAPI app against a real, disposable Postgres.

Needs TEST_DATABASE_URL pointing at a throwaway database -- every test drops
and recreates its `public` schema. Locally:

    docker run -d --name forms-test-pg -e POSTGRES_PASSWORD=test -e POSTGRES_DB=forms_test \
        -p 127.0.0.1:55432:5432 postgres:17-alpine
    TEST_DATABASE_URL=postgresql://postgres:test@127.0.0.1:55432/forms_test pytest

Skipped when TEST_DATABASE_URL is unset. Google Calendar and Zoho are fakes
(FakeSenders): these tests prove what the app asks them to do, not that
Google or Zoho accept it.
"""

from __future__ import annotations

import os
import re
import threading
import uuid
from datetime import date, datetime
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace

import pytest

TEST_DB = os.environ.get("TEST_DATABASE_URL")
pytestmark = pytest.mark.skipif(not TEST_DB, reason="TEST_DATABASE_URL not set")

if TEST_DB:
    import psycopg
    from fastapi.testclient import TestClient

    from app.main import create_app
    from lib import db
    from lib.auth import hash_password
    from lib.pipeline import Senders
    from lib.service_form import ServiceInput

PASSWORD = "una contraseña larga"
SCHEMA = (Path(__file__).resolve().parent.parent / "db" / "schema.sql").read_text()


class FakeSenders:
    def __init__(self):
        self.calendar, self.confirmations, self.invoices = [], [], []
        self.receipts, self.receipt_pdfs = [], []
        self.calendar_error = self.receipt_error = None
        self.price_credits, self.price_credit_error = [], None
        self.refused = {}

    def senders(self):
        return Senders(
            create_calendar_event=self._calendar,
            send_confirmation_email=self._confirmation,
            send_invoice_email=self._invoice,
            build_ics=lambda sub, tz, minutes: b"ICS",
            build_invoice_pdf=lambda cfg, sub, number, issued: b"%PDF",
            send_receipt_email=self._receipt,
            build_receipt_pdf=self._receipt_pdf,
            send_price_credit_email=self._price_credit,
        )

    def _price_credit(self, config, to_emails, **details):
        if self.price_credit_error:
            raise RuntimeError(self.price_credit_error)
        self.price_credits.append(dict(emails=list(to_emails), **details))
        return {}

    def _receipt(self, config, to_name, to_email, details, pdf, number):
        if self.receipt_error:
            raise RuntimeError(self.receipt_error)
        self.receipts.append(dict(name=to_name, email=to_email, details=details, number=number))
        return {}

    def _receipt_pdf(self, config, name, description, amount, number, issued):
        self.receipt_pdfs.append(dict(name=name, description=description, amount=amount))
        return b"%PDF"

    def _calendar(self, config, sub):
        if self.calendar_error:
            raise RuntimeError(self.calendar_error)
        self.calendar.append(sub)
        return {"id": f"evt-{len(self.calendar)}"}

    def _confirmation(self, config, sub, ics):
        self.confirmations.append(sub)
        return self.refused

    def _invoice(self, config, sub, pdf, number):
        self.invoices.append((sub, number))
        return {}


@pytest.fixture
def pg():
    with psycopg.connect(TEST_DB, autocommit=True) as conn:
        conn.execute("DROP SCHEMA public CASCADE; CREATE SCHEMA public;")
        conn.execute(SCHEMA)
        conn.execute("INSERT INTO counters VALUES ('invoice', 41), ('receipt', 0)")
        conn.execute(
            "INSERT INTO collaborators (id, name, email) VALUES "
            "(1, 'Colaborador Uno', 'uno@example.com'), (2, 'Colaborador Dos', 'dos@example.com')"
        )
        conn.execute("UPDATE collaborators SET active = FALSE WHERE id = 2")
        conn.execute("SELECT setval('collaborators_id_seq', 2)")
    yield TEST_DB


@pytest.fixture
def fake():
    return FakeSenders()


@pytest.fixture
def client(pg, fake):
    config = SimpleNamespace(
        database_url=pg,
        app_password_hash=hash_password(PASSWORD),
        session_secret="test-secret",
        cookie_secure=True,
        timezone="America/Costa_Rica",
        class_duration_minutes=60,
        invoice_currency_symbol="₡",
        payment_sinpe_number="8888-0000",
        payment_account_owner="Titular Prueba",
        payment_bank_account="CR00 0000 0000 0000 0000 00",
        public_app_url="https://testserver",
    )
    app = create_app(config, fake.senders())
    with TestClient(app, base_url="https://testserver") as c:
        yield c


def _csrf(client, path="/login"):
    html = client.get(path).text
    return re.search(r'name="csrf" value="([^"]+)"', html).group(1)


def _login(client, password=PASSWORD):
    return client.post(
        "/login", data={"csrf": _csrf(client), "password": password}, follow_redirects=False
    )


def _service_fields(**overrides):
    base = dict(
        service_date="2026-10-20", client_name="Cliente A", job="Cálculo", kind="clase",
        scheduled_at="2026-10-21T15:30", deadline="", price="15000", notes="",
        hire="", collaborator_id="", collaborator_pay="",
    )  # fmt: skip
    base.update(overrides)
    return base


def _create(client, emails=("a@example.com", "b@example.com"), token=None, **overrides):
    data = _service_fields(**overrides)
    data["csrf"] = _csrf(client, "/servicios/nuevo")
    data["submission_token"] = token or str(uuid.uuid4())
    data["emails"] = list(emails)
    return client.post("/servicios", data=data, follow_redirects=False)


def _rows(sql, params=None):
    with psycopg.connect(TEST_DB) as conn, conn.cursor(row_factory=psycopg.rows.dict_row) as cur:
        cur.execute(sql, params)
        return cur.fetchall()


def _service_id(response):
    return int(response.headers["location"].rsplit("/", 1)[1])


# --- auth ---------------------------------------------------------------------


@pytest.mark.parametrize(
    "path", ["/", "/servicios", "/servicios/nuevo", "/servicios/1", "/servicios/1/editar"]
)
def test_pages_require_login(client, path):
    """protects: every page except /login and /healthz sits behind the password;
    fails_when: a page renders data without a session;
    no_claim: POST routes are covered by the CSRF test."""
    response = client.get(path, follow_redirects=False)

    assert response.status_code == 302
    assert response.headers["location"] == "/login"


def test_healthz_is_public_and_empty(client):
    """protects: Cloud Run's health check works without a session;
    fails_when: it redirects or leaks data;
    no_claim: none beyond protects."""
    response = client.get("/healthz")

    assert response.status_code == 200 and response.json() == {"ok": True}


def test_global_lockout_after_five_failures_even_with_the_right_password(client):
    """protects: brute force stops after 5 wrong passwords in 15 minutes;
    fails_when: a 6th attempt (right or wrong) gets through;
    no_claim: the 15-minute expiry itself is not time-travelled here."""
    for _ in range(5):
        assert _login(client, "wrong").status_code == 401

    response = _login(client)

    assert response.status_code == 429
    assert client.get("/", follow_redirects=False).headers["location"] == "/login"


def test_login_with_right_password_opens_the_app(client):
    """protects: the owner gets in with the configured password;
    fails_when: login fails or doesn't set a session;
    no_claim: none beyond protects."""
    assert _login(client).status_code == 303
    assert client.get("/").status_code == 200


def test_post_without_csrf_is_refused_and_creates_nothing(client):
    """protects: a forged cross-site POST can't create or email anything;
    fails_when: a POST without the session's CSRF token is processed;
    no_claim: none beyond protects."""
    _login(client)
    data = _service_fields() | {"submission_token": str(uuid.uuid4()), "emails": ["a@example.com"]}

    assert client.post("/servicios", data=data).status_code == 403
    assert client.post("/servicios", data=data | {"csrf": "forged"}).status_code == 403
    assert _rows("SELECT id FROM services") == []


# --- creating services ----------------------------------------------------------


def test_class_with_two_emails_runs_every_step_once(client, fake):
    """protects: criterion 7 -- one service, 2 emails, timed event, confirmation and
    invoice to both, next invoice number, no receipt;
    fails_when: a step is skipped, duplicated or sent to only one recipient;
    no_claim: FakeSenders stand in for Google Calendar and Zoho SMTP."""
    _login(client)
    response = _create(client)

    assert response.status_code == 303
    sid = _service_id(response)
    [row] = _rows("SELECT * FROM services WHERE id = %s", (sid,))
    assert row["invoice_number"] == "0000042" and row["receipt_number"] is None
    assert row["calendar_event_id"] == "evt-1"
    assert row["confirmation_sent_at"] and row["invoice_sent_at"] and row["receipt_sent_at"] is None
    assert row["last_error"] is None and row["processing_until"] is None
    assert len(_rows("SELECT * FROM service_emails WHERE service_id = %s", (sid,))) == 2
    [cal] = fake.calendar
    assert type(cal).__name__ == "ClassSubmission"
    assert cal.scheduled_at.strftime("%Y-%m-%d %H:%M %Z") == "2026-10-21 15:30 CST"
    [conf] = fake.confirmations
    assert conf.emails == ["a@example.com", "b@example.com"]
    [(inv, number)] = fake.invoices
    assert number == "0000042" and inv.emails == ["a@example.com", "b@example.com"]


def test_work_with_collaborator_stores_pay_profit_and_receipt_number(client, fake):
    """protects: criterion 8 data -- profit = price - pay, all-day event, receipt number taken;
    fails_when: profit or the receipt number is wrong, or the event is timed;
    no_claim: the receipt email itself is covered in test_receipt_goes_to_the_collaborator."""
    _login(client)
    response = _create(
        client, emails=["a@example.com"], kind="trabajo", scheduled_at="", deadline="2026-10-30",
        price="25000", hire="1", collaborator_id="1", collaborator_pay="15000",
    )  # fmt: skip

    [row] = _rows("SELECT * FROM services WHERE id = %s", (_service_id(response),))
    assert (row["price"], row["collaborator_pay"], row["profit"]) == (25000, 15000, 10000)
    assert row["collaborator_id"] == 1 and row["receipt_number"] == "0000001"
    assert type(fake.calendar[0]).__name__ == "AdvisorySubmission"
    assert fake.calendar[0].deadline == date(2026, 10, 30)


def test_inactive_collaborator_is_refused(client):
    """protects: criterion 8b -- a tampered POST can't hire a deactivated collaborator;
    fails_when: the service is created;
    no_claim: none beyond protects."""
    _login(client)
    response = _create(client, hire="1", collaborator_id="2", collaborator_pay="100")

    assert response.status_code == 400
    assert "desactivado" in response.text
    assert _rows("SELECT id FROM services") == []


def test_invalid_form_returns_400_in_spanish_and_saves_nothing(client):
    """protects: criterion 12 at the HTTP level;
    fails_when: an invalid form is saved or answers 200;
    no_claim: each individual rule is covered in test_service_form.py."""
    _login(client)
    response = _create(client, emails=[], price="0")

    assert response.status_code == 400
    assert "al menos un correo" in response.text and "precio" in response.text
    assert _rows("SELECT id FROM services") == []


def test_double_submit_with_same_token_creates_one_service(client, fake):
    """protects: edge rule 2 -- a double-tapped Confirm sends nothing twice;
    fails_when: a second row or a second email appears;
    no_claim: none beyond protects."""
    _login(client)
    token = str(uuid.uuid4())
    first = _create(client, token=token)
    second = _create(client, token=token)

    assert second.headers["location"] == first.headers["location"]
    assert len(_rows("SELECT id FROM services")) == 1
    assert len(fake.confirmations) == 1


def test_before_cutover_creation_is_refused_with_503(client, fake):
    """protects: edge rule 1 -- no invoice number is handed out before the counter is seeded;
    fails_when: a service is created or emailed without counters.invoice;
    no_claim: none beyond protects."""
    with psycopg.connect(TEST_DB, autocommit=True) as conn:
        conn.execute("DELETE FROM counters WHERE name = 'invoice'")
    _login(client)

    response = _create(client)

    assert response.status_code == 503
    assert _rows("SELECT id FROM services") == [] and fake.confirmations == []


def test_ten_concurrent_creations_get_ten_consecutive_invoice_numbers(pg):
    """protects: criterion 10 -- the counter row lock serializes numbering;
    fails_when: two services share a number or a number is skipped;
    no_claim: exercises lib.db directly, not HTTP."""
    data = ServiceInput(
        service_date=date(2026, 10, 20), client_name="C", job="J", kind="trabajo",
        scheduled_at=None, deadline=date(2026, 10, 30), price=Decimal(1000), notes=None,
        emails=["a@example.com"],
    )  # fmt: skip
    errors = []

    def worker():
        try:
            with db.connect(pg, autocommit=True) as conn:
                db.create_service(conn, data, uuid.uuid4())
        except Exception as exc:  # pragma: no cover - surfaced by the assert below
            errors.append(exc)

    threads = [threading.Thread(target=worker) for _ in range(10)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    assert errors == []
    numbers = sorted(r["invoice_number"] for r in _rows("SELECT invoice_number FROM services"))
    assert numbers == [f"{n:07d}" for n in range(42, 52)]


# --- failures and retries ------------------------------------------------------------


def test_calendar_failure_keeps_emails_and_retry_only_creates_the_event(client, fake):
    """protects: criterion 9 -- one failing step doesn't block the others, and a retry
    redoes only what's missing;
    fails_when: emails wait on the calendar, or a retry resends them;
    no_claim: FakeSenders stand in for Google and Zoho."""
    _login(client)
    fake.calendar_error = "Google caído"
    sid = _service_id(_create(client))

    [row] = _rows("SELECT * FROM services WHERE id = %s", (sid,))
    assert row["calendar_event_id"] is None and "Google caído" in row["last_error"]
    assert row["confirmation_sent_at"] and row["invoice_sent_at"]
    assert "❌ Calendario" in client.get(f"/servicios/{sid}").text

    fake.calendar_error = None
    csrf = _csrf(client, f"/servicios/{sid}")
    assert client.post(f"/servicios/{sid}/reintentar", data={"csrf": csrf}).status_code == 200

    [row] = _rows("SELECT * FROM services WHERE id = %s", (sid,))
    assert row["calendar_event_id"] == "evt-1" and row["last_error"] is None
    assert len(fake.confirmations) == 1 and len(fake.invoices) == 1


def test_retry_while_another_request_holds_the_lease_is_409(client, fake):
    """protects: edge rule 3 -- two simultaneous retries can't double-send;
    fails_when: the second retry runs the steps;
    no_claim: the lease is taken directly in the database to simulate the race."""
    _login(client)
    fake.calendar_error = "x"
    sid = _service_id(_create(client))
    with db.connect(TEST_DB, autocommit=True) as conn:
        assert db.acquire_lease(conn, sid)

    csrf = _csrf(client, f"/servicios/{sid}")
    response = client.post(f"/servicios/{sid}/reintentar", data={"csrf": csrf})

    assert response.status_code == 409
    assert len(fake.calendar) == 0


def test_partially_refused_recipients_are_recorded_but_step_counts_as_sent(client, fake):
    """protects: edge rule 5 -- partial SMTP refusal is visible without resending;
    fails_when: the refusal is swallowed or the step stays pending;
    no_claim: Zoho's real refusal format is not exercised."""
    _login(client)
    fake.refused = {"b@example.com": (550, b"no such user")}
    sid = _service_id(_create(client))

    [row] = _rows("SELECT * FROM services WHERE id = %s", (sid,))
    assert row["confirmation_sent_at"] is not None
    assert "b@example.com" in row["last_error"]


# --- edit and delete -----------------------------------------------------------------


def test_edit_never_resends_or_renumbers(client, fake):
    """protects: criterion 11 -- editing changes data, and a price change on an invoiced service
    reissues its invoice (the old number is cancelled, not reused);
    fails_when: confirmation or invoice is resent, or the old number stays active;
    no_claim: none beyond protects."""
    _login(client)
    sid = _service_id(_create(client))
    data = _service_fields(client_name="Cliente B", price="18000", scheduled_at="2026-10-22T10:00")
    data |= {"csrf": _csrf(client, f"/servicios/{sid}/editar"), "emails": ["c@example.com"]}

    response = client.post(f"/servicios/{sid}/editar", data=data, follow_redirects=False)

    assert "aviso=calendario" in response.headers["location"]
    [row] = _rows("SELECT * FROM services WHERE id = %s", (sid,))
    assert (row["client_name"], row["price"]) == ("Cliente B", 18000)
    assert row["invoice_number"] != "0000042"
    assert [c["invoice_number"] for c in _rows("SELECT invoice_number FROM cancelled_invoices WHERE service_id = %s", (sid,))] == ["0000042"]
    assert [r["email"] for r in _rows("SELECT email FROM service_emails")] == ["c@example.com"]
    # Confirmation and the original invoice never resend; the price email carries the new invoice.
    assert len(fake.confirmations) == 1 and len(fake.invoices) == 1
    assert len(fake.price_credits) == 1 and fake.price_credits[0]["new_price"] == "₡18.000"
    assert fake.price_credits[0]["replaces_invoice"] == "0000042"
    assert "precio=precio" in response.headers["location"]


def test_price_change_on_an_invoiced_service_sends_a_credit_note_with_the_new_price(client, fake):
    """protects: the client learns the new price by email when a billed price changes;
    fails_when: no note is sent, or the note carries the old price or the wrong difference;
    no_claim: the email's HTML layout is not checked here."""
    _login(client)
    sid = _service_id(_create(client, price="12000"))
    data = _service_fields(price="15000")
    data |= {"csrf": _csrf(client, f"/servicios/{sid}/editar"), "emails": ["c@example.com"]}

    response = client.post(f"/servicios/{sid}/editar", data=data, follow_redirects=False)

    assert "precio=precio" in response.headers["location"]
    [note] = fake.price_credits
    assert note["emails"] == ["c@example.com"]
    assert (note["old_price"], note["new_price"], note["difference"]) == ("₡12.000", "₡15.000", "+₡3.000")


def test_unchanged_price_sends_no_credit_note(client, fake):
    """protects: saving other fields does not bill the client again;
    fails_when: a note is sent without a price change;
    no_claim: none beyond protects."""
    _login(client)
    sid = _service_id(_create(client))
    data = _service_fields(client_name="Otro nombre")
    data |= {"csrf": _csrf(client, f"/servicios/{sid}/editar"), "emails": ["c@example.com"]}

    response = client.post(f"/servicios/{sid}/editar", data=data, follow_redirects=False)

    assert "precio" not in response.headers["location"]
    assert fake.price_credits == []


def test_price_increase_note_offers_sinpe_and_a_pay_later_link(client, fake):
    """protects: a price increase tells the client how to pay the extra and links to pay it one or two days later;
    fails_when: the note omits the SINPE details, the amount to pay, or the link;
    no_claim: the email's HTML layout is not checked here."""
    _login(client)
    sid = _service_id(_create(client, price="12000"))
    data = _service_fields(price="15000")
    data |= {"csrf": _csrf(client, f"/servicios/{sid}/editar"), "emails": ["c@example.com"]}

    client.post(f"/servicios/{sid}/editar", data=data, follow_redirects=False)

    [note] = fake.price_credits
    assert note["extra_to_pay"] == "₡3.000"
    assert note["sinpe_number"] == "8888-0000"
    assert note["defer_url"].startswith(f"https://testserver/pago-diferido/{sid}/")


def test_price_decrease_note_offers_no_payment(client, fake):
    """protects: a lower price is not billed again, so the note has no payment options;
    fails_when: the note asks the client to pay or carries a pay-later link;
    no_claim: none beyond protects."""
    _login(client)
    sid = _service_id(_create(client, price="15000"))
    data = _service_fields(price="12000")
    data |= {"csrf": _csrf(client, f"/servicios/{sid}/editar"), "emails": ["c@example.com"]}

    client.post(f"/servicios/{sid}/editar", data=data, follow_redirects=False)

    [note] = fake.price_credits
    assert note["extra_to_pay"] is None and note["defer_url"] == ""


def test_pay_later_link_sets_the_due_date_two_days_out(client, fake):
    """protects: choosing "pagar después" records a due date two days after the click;
    fails_when: no date is stored, or it is not two days out;
    no_claim: the confirmation page's wording is not checked here."""
    from datetime import timedelta
    from zoneinfo import ZoneInfo

    _login(client)
    sid = _service_id(_create(client, price="12000"))
    data = _service_fields(price="15000")
    data |= {"csrf": _csrf(client, f"/servicios/{sid}/editar"), "emails": ["c@example.com"]}
    client.post(f"/servicios/{sid}/editar", data=data, follow_redirects=False)
    path = fake.price_credits[0]["defer_url"].replace("https://testserver", "")
    client.cookies.clear()  # the link is opened from the inbox, not by a logged-in session

    assert client.get(path).status_code == 200
    response = client.post(path)

    assert response.status_code == 200
    expected = datetime.now(ZoneInfo("America/Costa_Rica")).date() + timedelta(days=2)
    [row] = _rows("SELECT extra_due_on FROM services WHERE id = %s", (sid,))
    assert row["extra_due_on"] == expected


def test_pay_later_link_with_a_forged_token_changes_nothing(client, fake):
    """protects: only the link from the email can set a due date;
    fails_when: a made-up token is accepted or changes the service;
    no_claim: none beyond protects."""
    _login(client)
    sid = _service_id(_create(client, price="12000"))
    client.cookies.clear()

    response = client.post(f"/pago-diferido/{sid}/{'0' * 64}")

    assert response.status_code == 404
    [row] = _rows("SELECT extra_due_on FROM services WHERE id = %s", (sid,))
    assert row["extra_due_on"] is None


def test_collaborator_cannot_change_after_receipt_was_sent(client, fake):
    """protects: edge rule 6 -- a sent receipt's collaborator is frozen;
    fails_when: the edit is saved;
    no_claim: the pay is covered by the reissue test below."""
    _login(client)
    hired = dict(hire="1", collaborator_id="1", collaborator_pay="5000")
    sid = _service_id(_create(client, **hired))
    assert len(fake.receipts) == 1
    data = _service_fields(**(hired | {"hire": "", "collaborator_id": "", "collaborator_pay": ""}))
    data |= {"csrf": _csrf(client, f"/servicios/{sid}/editar"), "emails": ["a@example.com"]}

    response = client.post(f"/servicios/{sid}/editar", data=data)

    assert response.status_code == 400 and "recibo" in response.text
    assert _rows("SELECT collaborator_pay FROM services")[0]["collaborator_pay"] == 5000


def test_delete_hides_the_service_and_its_number_is_not_reused(client):
    """protects: criterion 11 -- a deleted service leaves lists and totals, and its
    invoice number stays burned;
    fails_when: it still shows, or the next service reuses 0000042;
    no_claim: the CSV export (part 5) is not covered yet."""
    _login(client)
    sid = _service_id(_create(client))
    csrf = _csrf(client, f"/servicios/{sid}/borrar")
    client.post(f"/servicios/{sid}/borrar", data={"csrf": csrf})

    assert client.get(f"/servicios/{sid}").status_code == 404
    assert "Cliente A" not in client.get("/servicios?anio=2026&mes=10").text
    nxt = _service_id(_create(client, client_name="Cliente Z"))
    assert _rows("SELECT invoice_number FROM services WHERE id = %s", (nxt,))[0]["invoice_number"] == "0000043"


def test_month_page_lists_services_and_totals(client):
    """protects: the home/month page shows each service and the month's sums;
    fails_when: a service or the totals are missing;
    no_claim: layout and styling are not checked."""
    _login(client)
    _create(client, price="15000")
    _create(client, client_name="Cliente B", price="25000", hire="1", collaborator_id="1",
            collaborator_pay="5000")  # fmt: skip

    html = client.get("/servicios?anio=2026&mes=10").text
    assert "Cliente A" in html and "Cliente B" in html

    # The money totals live on Resumen, not on the month page.
    summary = client.get("/resumen?anio=2026").text
    assert "₡40.000" in summary and "₡35.000" in summary


# --- collaborator receipts (part 4) ---------------------------------------------------


def test_receipt_goes_to_the_collaborator_without_the_client_price(client, fake):
    """protects: criterion 8 -- the hired collaborator gets a receipt with its number,
    client, job, date and their amount, never what the client paid;
    fails_when: the receipt is missing, misaddressed, or shows the client's price;
    no_claim: FakeSenders stand in for WeasyPrint and Zoho."""
    _login(client)
    sid = _service_id(_create(
        client, emails=["a@example.com"], kind="trabajo", scheduled_at="", deadline="2026-10-30",
        price="25000", hire="1", collaborator_id="1", collaborator_pay="15000",
    ))  # fmt: skip

    [receipt] = fake.receipts
    assert (receipt["name"], receipt["email"], receipt["number"]) == (
        "Colaborador Uno", "uno@example.com", "0000001",
    )
    assert receipt["details"] == [
        ("Cliente", "Cliente A"), ("Trabajo", "Cálculo"), ("Entrega", "30/10/2026"), ("Monto", "₡15.000"),
    ]  # fmt: skip
    [pdf] = fake.receipt_pdfs
    assert pdf["amount"] == 15000 and "25" not in pdf["description"]
    [row] = _rows("SELECT * FROM services WHERE id = %s", (sid,))
    assert row["receipt_sent_at"] is not None
    assert (row["receipt_to_name"], row["receipt_to_email"]) == ("Colaborador Uno", "uno@example.com")
    assert "✅ Recibo a Colaborador Uno" in client.get(f"/servicios/{sid}").text


def test_no_receipt_without_a_hired_collaborator(client, fake):
    """protects: receipts only go out when "Contratar colaborador" was checked;
    fails_when: a receipt is sent for a solo service;
    no_claim: none beyond protects."""
    _login(client)
    _create(client)

    assert fake.receipts == []


def test_failed_receipt_is_retried_alone(client, fake):
    """protects: a failed receipt shows ❌ and a retry sends only the receipt;
    fails_when: the client gets a second confirmation or invoice;
    no_claim: none beyond protects."""
    _login(client)
    fake.receipt_error = "Zoho caído"
    sid = _service_id(_create(client, hire="1", collaborator_id="1", collaborator_pay="5000"))
    assert "Recibo: Zoho caído" in _rows("SELECT last_error FROM services")[0]["last_error"]

    fake.receipt_error = None
    client.post(f"/servicios/{sid}/reintentar", data={"csrf": _csrf(client, f"/servicios/{sid}")})

    assert len(fake.receipts) == 1
    assert len(fake.confirmations) == 1 and len(fake.invoices) == 1
    assert _rows("SELECT last_error FROM services")[0]["last_error"] is None


def test_add_collaborator_appears_in_the_service_form(client):
    """protects: criterion 8b -- "+ Agregar colaborador" makes them hireable right away;
    fails_when: the new collaborator isn't offered in the form;
    no_claim: none beyond protects."""
    _login(client)
    response = client.post(
        "/colaboradores/nuevo",
        data={"csrf": _csrf(client, "/colaboradores/nuevo"), "name": "Nueva Persona", "email": "Nueva@Example.com"},
        follow_redirects=False,
    )

    assert response.status_code == 303
    assert _rows("SELECT email FROM collaborators WHERE name = 'Nueva Persona'")[0]["email"] == "nueva@example.com"
    assert "Nueva Persona" in client.get("/servicios/nuevo").text


@pytest.mark.parametrize(
    "name, email, message",
    [("Otro", "uno@example.com", "Ya hay un colaborador"), ("Otro", "no-es-correo", "no es válido"),
     ("", "x@example.com", "Falta el nombre")],
)  # fmt: skip
def test_invalid_collaborator_is_refused(client, name, email, message):
    """protects: criterion 8b -- duplicate or invalid emails answer 400 in Spanish;
    fails_when: the collaborator is saved;
    no_claim: none beyond protects."""
    _login(client)
    response = client.post(
        "/colaboradores/nuevo",
        data={"csrf": _csrf(client, "/colaboradores/nuevo"), "name": name, "email": email},
    )

    assert response.status_code == 400 and message in response.text
    assert len(_rows("SELECT id FROM collaborators")) == 2


def test_deactivated_collaborator_leaves_the_form_but_keeps_history(client):
    """protects: criterion 8b -- deactivating hides them from new services only;
    fails_when: they stay hireable, or their past service loses the name;
    no_claim: none beyond protects."""
    _login(client)
    sid = _service_id(_create(client, hire="1", collaborator_id="1", collaborator_pay="5000"))

    client.post("/colaboradores/1/desactivar", data={"csrf": _csrf(client, "/colaboradores")})

    new_form = client.get("/servicios/nuevo").text
    assert "Colaborador Uno" not in new_form and "No hay colaboradores activos" in new_form
    assert "Colaborador Uno" in client.get(f"/servicios/{sid}").text
    assert "inactivo" in client.get("/colaboradores").text


def test_editing_a_collaborator_keeps_whom_a_sent_receipt_was_issued_to(client):
    """protects: edge rule 7 -- a sent receipt keeps the original name and email;
    fails_when: renaming the collaborator rewrites the past receipt;
    no_claim: none beyond protects."""
    _login(client)
    sid = _service_id(_create(client, hire="1", collaborator_id="1", collaborator_pay="5000"))

    client.post(
        "/colaboradores/1/editar",
        data={"csrf": _csrf(client, "/colaboradores/1/editar"), "name": "Nombre Nuevo", "email": "nuevo@example.com"},
    )

    [row] = _rows("SELECT receipt_to_name, receipt_to_email FROM services WHERE id = %s", (sid,))
    assert (row["receipt_to_name"], row["receipt_to_email"]) == ("Colaborador Uno", "uno@example.com")
    assert "Recibo a Colaborador Uno" in client.get(f"/servicios/{sid}").text


# --- summary and export (part 5) -------------------------------------------------------


@pytest.mark.parametrize("path", ["/resumen", "/exportar.csv"])
def test_summary_and_export_require_login(client, path):
    """protects: earnings data is never public;
    fails_when: either page answers without a session;
    no_claim: none beyond protects."""
    response = client.get(path, follow_redirects=False)

    assert response.status_code == 302 and response.headers["location"] == "/login"


def test_summary_and_export_reflect_services_and_skip_deleted(client):
    """protects: criteria 11 and 13 -- the summary and CSV come from the database and
    leave deleted services out;
    fails_when: a deleted service is counted or exported;
    no_claim: the real workbook comparison lives in tests/test_ledger.py."""
    _login(client)
    _create(client, price="15000")
    _create(client, client_name="Cliente B", price="25000", hire="1", collaborator_id="1",
            collaborator_pay="5000")  # fmt: skip
    gone = _service_id(_create(client, client_name="Cliente Borrado", price="99000"))
    client.post(f"/servicios/{gone}/borrar", data={"csrf": _csrf(client, f"/servicios/{gone}/borrar")})

    html = client.get("/resumen?anio=2026").text
    assert "₡40.000" in html and "₡35.000" in html and "Octubre" in html

    response = client.get("/exportar.csv?anio=2026")
    assert response.status_code == 200
    assert response.headers["content-disposition"] == 'attachment; filename="Ganancias_2026_completo.csv"'
    text = response.content.decode("utf-8")
    assert "Cliente Borrado" not in text
    sheets = {line.split(",", 1)[0] for line in text.lstrip("\ufeff").splitlines()}
    assert "II Cuatrimestre" not in sheets and "III Cuatrimestre,,,Total,40000,35000" in text


# --- payments (BN statement / Wink) ---------------------------------------------------

from lib import payments as pay  # noqa: E402
from lib.payment_mail import Movement  # noqa: E402


def _ingest(source, payer, amount, on=date(2026, 10, 25), owner="ANDRES DAVID CUBILLO VILLALOBOS", ref=None):
    with db.connect(TEST_DB, autocommit=True) as conn:
        m = Movement(source, on, Decimal(amount), payer, "TRANSFERENCIA SINPE", ref or f"{payer}{amount}{on}")
        pay.ingest(conn, m, owner)
        return pay.rematch(conn)


def test_statement_credit_with_matching_name_and_amount_marks_the_client_paid(client):
    """protects: end to end -- a BN credit from the client for the stored price marks the
    service paid on the transfer date and shows under "Pagos registrados";
    fails_when: it stays pending, pays the wrong service, or the page doesn't show it;
    no_claim: the Gmail/PDF reading is covered in test_payments.py."""
    _login(client)
    sid = _service_id(_create(client, client_name="Catalina", price="7000"))
    _create(client, client_name="Jimena", price="7000")

    assert _ingest("bn_statement", "ANA CATALINA RODRIGU", 7000) == {"matched": 1, "pending": 0, "ignored": 0}

    [row] = _rows("SELECT client_paid_on FROM services WHERE id = %s", (sid,))
    assert row["client_paid_on"] == date(2026, 10, 25)
    html = client.get("/pagos").text
    assert "ANA CATALINA RODRIGU" in html and "₡7.000" in html
    assert "Por cobrar (1)" in html  # Jimena still owes
    assert "Pagado el 25/10/2026" in client.get(f"/servicios/{sid}").text


def test_amount_without_name_waits_for_confirmation_and_assigning_remembers_the_payer(client):
    """protects: amount-only coincidences are never auto-paid; confirming one pays it and
    teaches the app that payer, so the next statement matches alone;
    fails_when: it's auto-paid, or the alias isn't reused;
    no_claim: none beyond protects."""
    _login(client)
    sid = _service_id(_create(client, client_name="Jimena", price="12000"))
    assert _ingest("bn_statement", "PEREZ SOLANO MARIA", 12000)["pending"] == 1
    [event] = _rows("SELECT id FROM payment_events WHERE status = 'pending'")
    html = client.get("/pagos").text
    assert "Por confirmar (1)" in html and "nombre no" in html

    client.post(f"/pagos/movimientos/{event['id']}/asignar",
                data={"csrf": _csrf(client, "/pagos"), "service_id": str(sid), "remember": "1"})  # fmt: skip

    assert _rows("SELECT client_paid_on FROM services WHERE id = %s", (sid,))[0]["client_paid_on"]
    sid2 = _service_id(_create(client, client_name="Jimena", job="Otro", price="8000"))
    assert _ingest("bn_statement", "PEREZ SOLANO MARIA", 8000, ref="second")["matched"] == 1
    assert _rows("SELECT client_paid_on FROM services WHERE id = %s", (sid2,))[0]["client_paid_on"]


def test_own_and_ignored_movements_stay_out(client):
    """protects: the owner's own transfers and movements ignored by hand are never
    matched later, even when a service with that amount appears;
    fails_when: a later sync marks a service paid from them;
    no_claim: none beyond protects."""
    _login(client)
    _ingest("bn_statement", "CUBILLO VILLALOBOS A", 5000, ref="own")
    _ingest("bn_statement", "ALGUIEN MAS", 6000, ref="x")
    [stranger] = _rows("SELECT id FROM payment_events WHERE counterparty = 'ALGUIEN MAS'")
    client.post(f"/pagos/movimientos/{stranger['id']}/ignorar", data={"csrf": _csrf(client, "/pagos")})
    _create(client, client_name="Cubillo", price="5000")
    _create(client, client_name="Alguien", price="6000")

    with db.connect(TEST_DB, autocommit=True) as conn:
        assert pay.rematch(conn)["matched"] == 0
    assert _rows("SELECT count(*) AS n FROM services WHERE client_paid_on IS NOT NULL")[0]["n"] == 0


def test_wink_send_pays_the_collaborator_and_unmarking_returns_it_to_confirm(client):
    """protects: a Wink send to the collaborator's SINPE name marks their pay as paid;
    undoing it puts the movement back in "Por confirmar";
    fails_when: the payout isn't recognized or the undo loses the movement;
    no_claim: none beyond protects."""
    _login(client)
    with db.connect(TEST_DB, autocommit=True) as conn:
        conn.execute("UPDATE collaborators SET payout_name = 'Angel Eduardo Fallas Valverde' WHERE id = 1")
    sid = _service_id(_create(client, hire="1", collaborator_id="1", collaborator_pay="15000"))
    assert "Colaborador Uno" in client.get("/pagos").text  # owed

    assert _ingest("wink_send", "ANGEL EDUARDO FALLAS", 15000)["matched"] == 1
    assert _rows("SELECT collaborator_paid_on FROM services WHERE id = %s", (sid,))[0]["collaborator_paid_on"]
    assert "No le debes nada" in client.get("/pagos").text

    client.post(f"/pagos/servicios/{sid}/colaborador/pendiente", data={"csrf": _csrf(client, f"/servicios/{sid}")})
    assert _rows("SELECT collaborator_paid_on FROM services WHERE id = %s", (sid,))[0]["collaborator_paid_on"] is None
    assert _rows("SELECT status FROM payment_events")[0]["status"] == "pending"


def test_mark_paid_by_hand_and_imported_services_are_never_owed(client):
    """protects: "Marcar pagado" works without any email; services imported from the
    workbook never show as owed;
    fails_when: the button does nothing or old services appear in "Por cobrar";
    no_claim: none beyond protects."""
    _login(client)
    with db.connect(TEST_DB, autocommit=True) as conn:
        conn.execute("INSERT INTO services (service_date, client_name, job, price, source) "
                     "VALUES ('2026-09-01', 'Viejo', 'Excel', 9000, 'import')")  # fmt: skip
    sid = _service_id(_create(client, client_name="Nuevo", price="4000"))
    assert "Viejo" not in client.get("/pagos").text and "Nuevo" in client.get("/pagos").text

    r = client.post(f"/pagos/servicios/{sid}/cliente/pagado", data={"csrf": _csrf(client, "/pagos")},
                    headers={"referer": "https://evil.example/x"}, follow_redirects=False)  # fmt: skip

    assert r.headers["location"] == f"/servicios/{sid}"
    assert _rows("SELECT client_paid_on FROM services WHERE id = %s", (sid,))[0]["client_paid_on"]
    assert "Nadie te debe" in client.get("/pagos").text


def test_payments_page_requires_login(client):
    """protects: payment data is private;
    fails_when: /pagos answers without a session;
    no_claim: none beyond protects."""
    assert client.get("/pagos", follow_redirects=False).headers["location"] == "/login"


def test_collaborator_payout_name_is_saved(client):
    """protects: the SINPE/Wink name used to recognize payouts can be set in the form;
    fails_when: it isn't stored;
    no_claim: none beyond protects."""
    _login(client)
    client.post("/colaboradores/1/editar", data={"csrf": _csrf(client, "/colaboradores/1/editar"),
                "name": "Colaborador Uno", "email": "uno@example.com", "payout_name": " Angel  Eduardo Fallas "})  # fmt: skip

    assert _rows("SELECT payout_name FROM collaborators WHERE id = 1")[0]["payout_name"] == "Angel Eduardo Fallas"


def test_installable_on_a_phone(client):
    """protects: the app can be added to a phone's home screen: manifest, icons and the
    iPhone meta tags are served without a session and linked from every page;
    fails_when: any of them 404s or requires login;
    no_claim: how each phone's browser renders the install prompt is not tested."""
    manifest = client.get("/manifest.webmanifest")
    assert manifest.status_code == 200 and manifest.json()["display"] == "standalone"
    for icon in manifest.json()["icons"]:
        r = client.get(icon["src"])
        assert r.status_code == 200 and r.headers["content-type"] == "image/png"
    assert client.get("/static/apple-touch-icon.png").status_code == 200
    page = client.get("/login").text
    assert 'rel="manifest"' in page and 'rel="apple-touch-icon"' in page


def test_notion_services_are_tracked_but_never_resent(client, fake):
    """protects: a service added from the old Notion form shows in "Por cobrar" but the
    app never sends its emails again, even on retry;
    fails_when: retry emails the client or the service isn't owed;
    no_claim: none beyond protects."""
    _login(client)
    with db.connect(TEST_DB, autocommit=True) as conn:
        [row] = conn.execute(
            "INSERT INTO services (service_date, client_name, job, kind, deadline, price, invoice_number, source) "
            "VALUES ('2026-10-19', 'María Jesús', 'Examen', 'trabajo', '2026-10-24', 12000, '0000071', 'notion') RETURNING id"
        ).fetchall()
        conn.execute("INSERT INTO service_emails VALUES (%s, 'mj@example.com')", (row[0],))
    sid = row[0]

    assert "María Jesús" in client.get("/pagos").text
    detail = client.get(f"/servicios/{sid}").text
    assert "Reintentar" not in detail and "Notion" in detail
    client.post(f"/servicios/{sid}/reintentar", data={"csrf": _csrf(client, f"/servicios/{sid}")})
    assert fake.confirmations == [] and fake.invoices == [] and fake.calendar == []


def test_form_offers_a_known_clients_latest_emails(client):
    """protects: the form fills a client's email from their name -- a created
    or edited service stores its emails for that client, the newest wins, and
    accents/case/spaces don't split a client in two;
    fails_when: the form lacks the client or shows stale emails;
    no_claim: the browser-side fill itself (JavaScript, not run here)."""
    _login(client)
    _create(client, emails=("vieja@example.com",), client_name="María  José")
    sid = _service_id(_create(client, emails=("nueva@example.com",), client_name="maria jose"))
    _create(client, emails=("otra@example.com",), client_name="Otro Cliente")

    rows = _rows("SELECT client_key, name, emails FROM client_contacts ORDER BY client_key")
    assert [(r["client_key"], r["emails"]) for r in rows] == [
        ("maria jose", ["nueva@example.com"]),
        ("otro cliente", ["otra@example.com"]),
    ]

    data = _service_fields(client_name="Otro Cliente")
    data |= {"csrf": _csrf(client, f"/servicios/{sid}/editar"), "emails": ["x@example.com", "y@example.com"]}
    client.post(f"/servicios/{sid}/editar", data=data, follow_redirects=False)
    [row] = _rows("SELECT emails FROM client_contacts WHERE client_key = 'otro cliente'")
    assert row["emails"] == ["x@example.com", "y@example.com"]

    html = client.get("/servicios/nuevo").text
    assert '<option value="Otro Cliente">' in html
    assert '"key": "otro cliente"' in html and "y@example.com" in html
    assert "vieja@example.com" not in html


def test_contacts_import_keeps_the_newest_entry(pg):
    """protects: scripts/import_contacts.py -- an older Notion request never
    overwrites a client's newer emails, and Spanish 'Creado' dates parse;
    fails_when: the stored emails come from the older row;
    no_claim: the real Notion export's columns (checked by hand)."""
    from datetime import datetime
    from zoneinfo import ZoneInfo

    from lib import db
    from scripts.import_contacts import parse_created

    tz = "America/Costa_Rica"
    assert parse_created("26 de julio de 2026 18:57", tz) == datetime(2026, 7, 26, 18, 57, tzinfo=ZoneInfo(tz))
    assert parse_created("sin fecha", tz) is None
    with db.connect(TEST_DB, autocommit=True) as conn:
        db.remember_contact(conn, "Ana", ["nueva@example.com"], datetime(2026, 10, 1, tzinfo=ZoneInfo(tz)))
        db.remember_contact(conn, "ANA", ["vieja@example.com"], parse_created("3 de agosto de 2026", tz))
        db.remember_contact(conn, "Ana", [], None)
        assert [(x["name"], x["emails"]) for x in db.list_contacts(conn)] == [("Ana", ["nueva@example.com"])]


def test_a_service_for_several_people_greets_and_bills_them_all(client, fake):
    """protects: two or more names, like two or more emails -- the emails and
    invoice go to the joined names, the names survive the confirm page and
    the edit form, and editing down to one name clears the list;
    fails_when: a name is dropped anywhere along the way;
    no_claim: the browser-side "+ Agregar nombre" button (JavaScript)."""
    _login(client)
    data = _service_fields(client_name="")
    data |= {"csrf": _csrf(client, "/servicios/nuevo"), "emails": ["a@example.com", "b@example.com"],
             "client_names": ["Ana Mora", "Luis Quesada"]}  # fmt: skip
    confirm = client.post("/servicios/confirmar", data=data)
    assert "Ana Mora y Luis Quesada" in confirm.text
    hidden = re.findall(r'name="client_names" value="([^"]+)"', confirm.text)
    assert hidden == ["Ana Mora", "Luis Quesada"]

    data |= {"submission_token": str(uuid.uuid4())}
    sid = _service_id(client.post("/servicios", data=data, follow_redirects=False))

    [row] = _rows("SELECT client_name, client_names FROM services WHERE id = %s", (sid,))
    assert (row["client_name"], row["client_names"]) == ("Ana Mora y Luis Quesada", ["Ana Mora", "Luis Quesada"])
    assert fake.confirmations[0].name == "Ana Mora y Luis Quesada"
    assert fake.invoices[0][0].name == "Ana Mora y Luis Quesada"
    edit = client.get(f"/servicios/{sid}/editar").text
    assert re.findall(r'name="client_names" type="text" value="([^"]*)"', edit) == ["Ana Mora", "Luis Quesada"]

    data = _service_fields(client_name="")
    data |= {"csrf": _csrf(client, f"/servicios/{sid}/editar"), "emails": ["a@example.com"],
             "client_names": ["Ana Mora", ""]}  # fmt: skip
    client.post(f"/servicios/{sid}/editar", data=data, follow_redirects=False)
    [row] = _rows("SELECT client_name, client_names FROM services WHERE id = %s", (sid,))
    assert (row["client_name"], row["client_names"]) == ("Ana Mora", None)


def test_price_change_cancels_the_invoice_and_sends_a_new_one_with_the_pdf(client, fake):
    """protects: a price change on an invoiced service cancels the old invoice, issues a new number and sends it attached;
    fails_when: the old number is reused, not recorded as cancelled, or the new invoice is not sent;
    no_claim: the PDF's content is not checked, only that one is attached."""
    _login(client)
    sid = _service_id(_create(client, price="12000"))
    data = _service_fields(price="15000")
    data |= {"csrf": _csrf(client, f"/servicios/{sid}/editar"), "emails": ["c@example.com"]}

    client.post(f"/servicios/{sid}/editar", data=data, follow_redirects=False)

    [row] = _rows("SELECT invoice_number, invoice_sent_at FROM services WHERE id = %s", (sid,))
    assert row["invoice_number"] != "0000042" and row["invoice_sent_at"] is not None
    [cancelled] = _rows("SELECT invoice_number, price FROM cancelled_invoices WHERE service_id = %s", (sid,))
    assert (cancelled["invoice_number"], cancelled["price"]) == ("0000042", 12000)
    [note] = fake.price_credits
    assert note["invoice_number"] == row["invoice_number"] and note["replaces_invoice"] == "0000042"
    assert note["invoice_pdf"] == b"%PDF"


def test_unchanged_price_keeps_the_invoice_number(client, fake):
    """protects: saving without a price change does not reissue the invoice;
    fails_when: the number changes or a cancelled invoice is recorded;
    no_claim: none beyond protects."""
    _login(client)
    sid = _service_id(_create(client, price="12000"))
    data = _service_fields(client_name="Otro nombre", price="12000")
    data |= {"csrf": _csrf(client, f"/servicios/{sid}/editar"), "emails": ["c@example.com"]}

    client.post(f"/servicios/{sid}/editar", data=data, follow_redirects=False)

    [row] = _rows("SELECT invoice_number FROM services WHERE id = %s", (sid,))
    assert row["invoice_number"] == "0000042"
    assert _rows("SELECT * FROM cancelled_invoices WHERE service_id = %s", (sid,)) == []


def test_resend_invoice_sends_the_current_invoice_again(client, fake):
    """protects: the detail page can send the current invoice again without changing it;
    fails_when: the invoice is not sent, or its number changes;
    no_claim: the email's wording is not checked."""
    _login(client)
    sid = _service_id(_create(client, price="12000"))
    before = len(fake.invoices)

    response = client.post(
        f"/servicios/{sid}/reenviar-factura",
        data={"csrf": _csrf(client, f"/servicios/{sid}")},
        follow_redirects=False,
    )

    assert "aviso=factura_reenviada" in response.headers["location"]
    assert len(fake.invoices) == before + 1 and fake.invoices[-1][1] == "0000042"


def test_price_change_is_allowed_after_receipt_was_sent_when_collaborator_and_pay_stay(client, fake):
    """protects: after a receipt went out, the price can still change (the invoice is reissued)
    while the collaborator and their pay stay the same;
    fails_when: the edit is refused with the receipt message;
    no_claim: the receipt itself is not resent."""
    _login(client)
    hired = dict(hire="1", collaborator_id="1", collaborator_pay="5000")
    sid = _service_id(_create(client, **hired))
    data = _service_fields(**(hired | {"price": "18000"}))
    data |= {"csrf": _csrf(client, f"/servicios/{sid}/editar"), "emails": ["a@example.com"]}

    response = client.post(f"/servicios/{sid}/editar", data=data, follow_redirects=False)

    assert response.status_code == 303, response.text[:300]
    [row] = _rows("SELECT price, collaborator_pay FROM services WHERE id = %s", (sid,))
    assert (row["price"], row["collaborator_pay"]) == (18000, 5000)
    assert len(fake.receipts) == 1


def test_changing_price_and_pay_reissues_invoice_and_receipt_and_emails_both(client, fake):
    """protects: after a receipt went out, a price and pay change cancels both documents, issues new numbers,
    and emails the client the new invoice and the collaborator the new receipt;
    fails_when: an old number stays active, the new receipt is not sent, or the pay is not saved;
    no_claim: the PDFs' content is not checked, only that they are sent."""
    _login(client)
    hired = dict(hire="1", collaborator_id="1", collaborator_pay="5000")
    sid = _service_id(_create(client, price="15000", **hired))
    assert len(fake.receipts) == 1 and fake.receipts[0]["number"] == "0000001"
    data = _service_fields(**(hired | {"price": "18000", "collaborator_pay": "6000"}))
    data |= {"csrf": _csrf(client, f"/servicios/{sid}/editar"), "emails": ["a@example.com"]}

    response = client.post(f"/servicios/{sid}/editar", data=data, follow_redirects=False)

    assert response.status_code == 303, response.text[:300]
    assert "recibo=recibo" in response.headers["location"]
    [row] = _rows("SELECT price, collaborator_pay, receipt_number, receipt_sent_at FROM services WHERE id = %s", (sid,))
    assert (row["price"], row["collaborator_pay"]) == (18000, 6000)
    assert row["receipt_number"] == "0000002" and row["receipt_sent_at"] is not None
    [old] = _rows("SELECT receipt_number, collaborator_pay FROM cancelled_receipts WHERE service_id = %s", (sid,))
    assert (old["receipt_number"], old["collaborator_pay"]) == ("0000001", 5000)
    assert len(fake.receipts) == 2 and fake.receipts[-1]["number"] == "0000002"
    assert fake.receipts[-1]["details"][-1] == ("Monto", "₡6.000")
    assert fake.price_credits[-1]["replaces_invoice"] == "0000042"


def test_financing_is_saved_and_the_collaborator_receipt_shows_the_8_percent(client, fake):
    """protects: a financed hired service pays the collaborator 8% of the price more, and the business keeps the rest;
    fails_when: the receipt amount or its lines are wrong, or the profit ignores the business's 7%;
    no_claim: the PDF's content is not checked, only the amounts sent."""
    _login(client)
    hired = dict(hire="1", collaborator_id="1", collaborator_pay="5000", financing="1")
    sid = _service_id(_create(client, price="15000", **hired))

    [row] = _rows("SELECT profit, financing FROM services WHERE id = %s", (sid,))
    assert (row["profit"], row["financing"]) == (11050, True)
    details = fake.receipts[0]["details"]
    assert ("Monto", "₡6.200") in details
    assert ("Pago base", "₡5.000") in details and ("Financiamiento 8%", "₡1.200") in details


def test_turning_financing_on_reissues_the_invoice_with_the_client_total(client, fake):
    """protects: financing changes what the client owes, so an invoiced service gets a new invoice with the total;
    fails_when: the old invoice stays active or the new total is not sent;
    no_claim: the invoice PDF's layout is not checked."""
    _login(client)
    sid = _service_id(_create(client, price="15000"))
    data = _service_fields(price="15000", financing="1")
    data |= {"csrf": _csrf(client, f"/servicios/{sid}/editar"), "emails": ["c@example.com"]}

    response = client.post(f"/servicios/{sid}/editar", data=data, follow_redirects=False)

    assert response.status_code == 303 and "precio=precio" in response.headers["location"]
    [cancelled] = _rows("SELECT invoice_number, price FROM cancelled_invoices WHERE service_id = %s", (sid,))
    assert cancelled["invoice_number"] == "0000042" and cancelled["price"] == 15000
    assert fake.price_credits[-1]["old_price"] == "₡15.000"
    assert fake.price_credits[-1]["new_price"] == "₡17.250"


def test_turning_financing_on_reissues_the_receipt_with_the_collaborator_share(client, fake):
    """protects: a sent receipt is reissued when financing raises the collaborator's amount;
    fails_when: the collaborator is not sent the new amount, or the old receipt stays active;
    no_claim: the receipt PDF's layout is not checked."""
    _login(client)
    hired = dict(hire="1", collaborator_id="1", collaborator_pay="5000")
    sid = _service_id(_create(client, price="15000", **hired))
    data = _service_fields(**(hired | {"price": "15000", "financing": "1"}))
    data |= {"csrf": _csrf(client, f"/servicios/{sid}/editar"), "emails": ["a@example.com"]}

    response = client.post(f"/servicios/{sid}/editar", data=data, follow_redirects=False)

    assert "recibo=recibo" in response.headers["location"]
    assert ("Monto", "₡6.200") in fake.receipts[-1]["details"]
    [old] = _rows("SELECT receipt_number FROM cancelled_receipts WHERE service_id = %s", (sid,))
    assert old["receipt_number"] == "0000001"


def test_financed_service_sends_an_invoice_with_the_financing(client, fake):
    """protects: the invoice carries the financing so its PDF shows the client's fee;
    fails_when: the invoice is built from the plain price only;
    no_claim: the PDF's rendering is covered in test_invoicing."""
    _login(client)
    _create(client, price="15000", hire="1", collaborator_id="1", collaborator_pay="5000", financing="1")

    [(submission, _number)] = fake.invoices
    assert submission.financing is True


def test_financed_service_without_a_collaborator_keeps_all_the_fee_as_profit(client, fake):
    """protects: with no collaborator hired, the whole 15% financing fee is the business's profit;
    fails_when: the collaborator's 8% is subtracted from profit although nobody is paid it;
    no_claim: none beyond protects."""
    _login(client)
    sid = _service_id(_create(client, price="15000", financing="1"))

    [row] = _rows("SELECT profit FROM services WHERE id = %s", (sid,))
    assert row["profit"] == 17250
