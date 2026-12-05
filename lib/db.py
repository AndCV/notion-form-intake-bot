"""Postgres access (Neon). The connection string comes from DATABASE_URL;
never hardcode it (see .env.example).

Plain SQL over psycopg, one function per operation the app needs. Rows come
back as dicts.
"""

from __future__ import annotations

import os
import uuid
from datetime import date, datetime
from typing import Any

import psycopg
from psycopg.rows import dict_row

from .ledger import client_key
from .financing import receipt_amount
from .service_form import ServiceInput

# Columns the processing steps may stamp; anything else is refused so a
# caller can't turn mark_step into arbitrary SQL.
_STEP_COLUMNS = {
    "calendar_event_id",
    "confirmation_sent_at",
    "invoice_sent_at",
    "receipt_sent_at",
}

LOGIN_WINDOW_MINUTES = 15
LOGIN_MAX_FAILURES = 5


class InvoicingNotInitialized(RuntimeError):
    """counters has no 'invoice' row yet (scripts/migrate.py --seed-invoice-counter)."""


class ReceiptLocked(ValueError):
    """The collaborator or their pay can't change once the receipt went out."""


def database_url() -> str:
    url = os.environ.get("DATABASE_URL")
    if not url:
        raise RuntimeError("Missing environment variable DATABASE_URL")
    return url


def connect(url: str | None = None, autocommit: bool = False) -> psycopg.Connection:
    """autocommit=True for the web app: each write commits on its own and
    conn.transaction() opens a real transaction. Scripts keep the default so
    `with connect() as conn:` is one all-or-nothing transaction."""
    # prepare_threshold=None: Neon's pooler (PgBouncer, transaction mode)
    # can hand each statement a different server connection.
    return psycopg.connect(
        url or database_url(), connect_timeout=15, prepare_threshold=None, autocommit=autocommit
    )


def format_invoice_number(number: int) -> str:
    # Same 7-digit format as lib.invoicing.format_invoice_number, kept here so
    # the scripts don't import WeasyPrint just to format a number.
    return f"{number:07d}"


def _one(conn: psycopg.Connection, sql: str, params: Any = None) -> dict[str, Any] | None:
    with conn.cursor(row_factory=dict_row) as cur:
        cur.execute(sql, params)
        return cur.fetchone()


def _all(conn: psycopg.Connection, sql: str, params: Any = None) -> list[dict[str, Any]]:
    with conn.cursor(row_factory=dict_row) as cur:
        cur.execute(sql, params)
        return cur.fetchall()


# --- collaborators ---------------------------------------------------------


class DuplicateEmail(ValueError):
    """Another collaborator already uses that email."""


def list_collaborators(conn: psycopg.Connection, active_only: bool = True) -> list[dict[str, Any]]:
    where = "WHERE active" if active_only else ""
    return _all(
        conn,
        f"SELECT id, name, email, active, payout_name FROM collaborators {where} ORDER BY active DESC, name",
    )


def get_collaborator(conn: psycopg.Connection, collaborator_id: int) -> dict[str, Any] | None:
    return _one(
        conn,
        "SELECT id, name, email, active, payout_name FROM collaborators WHERE id = %s",
        (collaborator_id,),
    )


def create_collaborator(
    conn: psycopg.Connection, name: str, email: str, payout_name: str | None = None
) -> int:
    try:
        row = _one(
            conn,
            "INSERT INTO collaborators (name, email, payout_name) VALUES (%s, %s, %s) RETURNING id",
            (name, email, payout_name),
        )
    except psycopg.errors.UniqueViolation as exc:
        raise DuplicateEmail(email) from exc
    conn.commit()
    return row["id"]


def update_collaborator(
    conn: psycopg.Connection, collaborator_id: int, name: str, email: str, payout_name: str | None = None
) -> None:
    """Receipts already sent keep the name/email they were issued to
    (services.receipt_to_*); only future receipts use the new values."""
    try:
        conn.execute(
            "UPDATE collaborators SET name = %s, email = %s, payout_name = %s WHERE id = %s",
            (name, email, payout_name, collaborator_id),
        )
    except psycopg.errors.UniqueViolation as exc:
        raise DuplicateEmail(email) from exc
    conn.commit()


def set_collaborator_active(conn: psycopg.Connection, collaborator_id: int, active: bool) -> None:
    conn.execute(
        "UPDATE collaborators SET active = %s WHERE id = %s", (active, collaborator_id)
    )
    conn.commit()


# --- services ---------------------------------------------------------------

_SERVICE_SELECT = """
    SELECT s.*, c.name AS collaborator_name, c.email AS collaborator_email,
           COALESCE(
             (SELECT array_agg(e.email ORDER BY e.email) FROM service_emails e WHERE e.service_id = s.id),
             '{}'
           ) AS emails
    FROM services s
    LEFT JOIN collaborators c ON c.id = s.collaborator_id
"""


def reissue_invoice(
    conn: psycopg.Connection, service_id: int, old_number: str, old_price: Any
) -> str:
    """A billed service's price changed: its invoice is cancelled and a new
    one takes the next number. invoice_sent_at is cleared so the new invoice
    counts as unsent until it really goes out. Returns the new number."""
    with conn.transaction():
        invoice = _one(
            conn,
            "UPDATE counters SET last_value = last_value + 1 WHERE name = 'invoice' RETURNING last_value",
        )
        if invoice is None:
            raise InvoicingNotInitialized()
        new_number = format_invoice_number(invoice["last_value"])
        conn.execute(
            "INSERT INTO cancelled_invoices (service_id, invoice_number, price) VALUES (%s, %s, %s)",
            (service_id, old_number, old_price),
        )
        conn.execute(
            "UPDATE services SET invoice_number = %s, invoice_sent_at = NULL, updated_at = now() "
            "WHERE id = %s",
            (new_number, service_id),
        )
    return new_number


def list_cancelled_invoices(conn: psycopg.Connection, service_id: int) -> list[dict[str, Any]]:
    return _all(
        conn,
        "SELECT invoice_number, price, cancelled_at FROM cancelled_invoices "
        "WHERE service_id = %s ORDER BY cancelled_at",
        (service_id,),
    )


def set_extra_due_on(conn: psycopg.Connection, service_id: int, due: date) -> None:
    """The client chose to pay a price increase's extra later (lib/deferred.py)."""
    conn.execute(
        "UPDATE services SET extra_due_on = %s, updated_at = now() WHERE id = %s AND deleted_at IS NULL",
        (due, service_id),
    )


def find_service_by_token(conn: psycopg.Connection, token: uuid.UUID) -> int | None:
    row = _one(conn, "SELECT id FROM services WHERE submission_token = %s", (token,))
    return row["id"] if row else None


def create_service(conn: psycopg.Connection, data: ServiceInput, token: uuid.UUID) -> int:
    """Inserts the service, its emails and its invoice (and receipt) number
    in one transaction. Raises InvoicingNotInitialized before the cutover."""
    with conn.transaction():
        invoice = _one(
            conn,
            "UPDATE counters SET last_value = last_value + 1 WHERE name = 'invoice' RETURNING last_value",
        )
        if invoice is None:
            raise InvoicingNotInitialized()
        receipt_number = None
        if data.collaborator_id is not None:
            receipt = _one(
                conn,
                "UPDATE counters SET last_value = last_value + 1 WHERE name = 'receipt' RETURNING last_value",
            )
            receipt_number = format_invoice_number(receipt["last_value"])

        row = _one(
            conn,
            """
            INSERT INTO services (service_date, client_name, client_names, job, kind,
                                  scheduled_at, deadline, price, collaborator_id,
                                  collaborator_pay, notes, invoice_number, receipt_number,
                                  submission_token, financing, source)
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, 'app')
            RETURNING id
            """,
            (
                data.service_date,
                data.client_name,
                names_column(data),
                data.job,
                data.kind,
                data.scheduled_at,
                data.deadline,
                data.price,
                data.collaborator_id,
                data.collaborator_pay,
                data.notes,
                format_invoice_number(invoice["last_value"]),
                receipt_number,
                token,
                data.financing,
            ),
        )
        _replace_emails(conn, row["id"], data.emails)
        remember_contact(conn, data.client_name, data.emails)
    return row["id"]


def names_column(data: ServiceInput) -> list[str] | None:
    """client_names is stored only when there's more than one name."""
    return data.client_names if len(data.client_names) > 1 else None


def client_names(service: dict[str, Any]) -> list[str]:
    """Every client name of a service row (older rows: just client_name)."""
    return list(service.get("client_names") or [service["client_name"]])


def _replace_emails(conn: psycopg.Connection, service_id: int, emails: list[str]) -> None:
    conn.execute("DELETE FROM service_emails WHERE service_id = %s", (service_id,))
    with conn.cursor() as cur:
        cur.executemany(
            "INSERT INTO service_emails (service_id, email) VALUES (%s, %s)",
            [(service_id, email) for email in emails],
        )


def remember_contact(
    conn: psycopg.Connection, name: str, emails: list[str], at: datetime | None = None
) -> None:
    """Stores these as the client's emails, unless a newer entry exists."""
    key = client_key(name)
    if not key or not emails:
        return
    conn.execute(
        """
        INSERT INTO client_contacts (client_key, name, emails, updated_at)
        VALUES (%s, %s, %s, COALESCE(%s, now()))
        ON CONFLICT (client_key) DO UPDATE
          SET name = EXCLUDED.name, emails = EXCLUDED.emails, updated_at = EXCLUDED.updated_at
          WHERE client_contacts.updated_at <= EXCLUDED.updated_at
        """,
        (key, name.strip(), list(emails), at),
    )


def list_contacts(conn: psycopg.Connection) -> list[dict[str, Any]]:
    """Every known client with their latest emails, by name."""
    return _all(conn, "SELECT client_key, name, emails FROM client_contacts ORDER BY name")


def get_service(conn: psycopg.Connection, service_id: int) -> dict[str, Any] | None:
    return _one(conn, _SERVICE_SELECT + " WHERE s.id = %s AND s.deleted_at IS NULL", (service_id,))


def list_services(conn: psycopg.Connection, start: date, end: date) -> list[dict[str, Any]]:
    """Services with start <= service_date < end, oldest first."""
    return _all(
        conn,
        _SERVICE_SELECT
        + " WHERE s.deleted_at IS NULL AND s.service_date >= %s AND s.service_date < %s"
        " ORDER BY s.service_date, s.id",
        (start, end),
    )


def upcoming_services(conn: psycopg.Connection, from_day: date, limit: int = 1) -> list[dict[str, Any]]:
    """The next services from `from_day` on, soonest first (the home page's "próximo trabajo")."""
    return _all(
        conn,
        _SERVICE_SELECT
        + " WHERE s.deleted_at IS NULL AND s.service_date >= %s"
        " ORDER BY s.service_date, s.id LIMIT %s",
        (from_day, limit),
    )


def totals(conn: psycopg.Connection, start: date, end: date) -> dict[str, Any]:
    return _one(
        conn,
        """
        SELECT count(*) AS count,
               COALESCE(sum(price), 0) AS price,
               COALESCE(sum(collaborator_pay), 0) AS collaborator_pay,
               COALESCE(sum(profit), 0) AS profit
        FROM services
        WHERE deleted_at IS NULL AND service_date >= %s AND service_date < %s
        """,
        (start, end),
    )


def update_service(conn: psycopg.Connection, service_id: int, data: ServiceInput) -> str | None:
    """Edits data only; never resends anything. Returns the new receipt number
    when a sent receipt was reissued (the collaborator's pay changed), else None.
    The collaborator itself can't change once the receipt went out."""
    with conn.transaction():
        current = _one(
            conn,
            "SELECT collaborator_id, collaborator_pay, price, financing, receipt_sent_at, receipt_number "
            "FROM services WHERE id = %s AND deleted_at IS NULL FOR UPDATE",
            (service_id,),
        )
        if current is None:
            raise LookupError(service_id)
        if current["receipt_sent_at"] and current["collaborator_id"] != data.collaborator_id:
            raise ReceiptLocked()
        # The receipt is reissued when the amount the collaborator gets changes:
        # their pay, the price (their financing share is on it) or financing itself.
        old_amount = receipt_amount(
            current["price"],
            current["collaborator_pay"],
            current["financing"],
            current["collaborator_id"] is not None,
        )
        new_amount = receipt_amount(
            data.price,
            data.collaborator_pay,
            data.financing,
            data.collaborator_id is not None,
        )
        reissue_receipt = bool(current["receipt_sent_at"] and old_amount != new_amount)

        receipt_number = current["receipt_number"]
        if data.collaborator_id is not None and (receipt_number is None or reissue_receipt):
            receipt = _one(
                conn,
                "UPDATE counters SET last_value = last_value + 1 WHERE name = 'receipt' RETURNING last_value",
            )
            if reissue_receipt:
                conn.execute(
                    "INSERT INTO cancelled_receipts (service_id, receipt_number, collaborator_pay) "
                    "VALUES (%s, %s, %s)",
                    (service_id, receipt_number, current["collaborator_pay"]),
                )
            receipt_number = format_invoice_number(receipt["last_value"])

        conn.execute(
            """
            UPDATE services SET service_date = %s, client_name = %s, client_names = %s,
                   job = %s, kind = %s,
                   scheduled_at = %s, deadline = %s, price = %s, collaborator_id = %s,
                   collaborator_pay = %s, notes = %s, receipt_number = %s, financing = %s,
                   updated_at = now()
            WHERE id = %s
            """,
            (
                data.service_date,
                data.client_name,
                names_column(data),
                data.job,
                data.kind,
                data.scheduled_at,
                data.deadline,
                data.price,
                data.collaborator_id,
                data.collaborator_pay,
                data.notes,
                receipt_number,
                data.financing,
                service_id,
            ),
        )
        _replace_emails(conn, service_id, data.emails)
        remember_contact(conn, data.client_name, data.emails)
        if reissue_receipt:
            # The new receipt is unsent until it really goes out (lib/pipeline.py).
            conn.execute(
                "UPDATE services SET receipt_sent_at = NULL WHERE id = %s", (service_id,)
            )
            return receipt_number
        return None


def list_cancelled_receipts(conn: psycopg.Connection, service_id: int) -> list[dict[str, Any]]:
    return _all(
        conn,
        "SELECT receipt_number, collaborator_pay, cancelled_at FROM cancelled_receipts "
        "WHERE service_id = %s ORDER BY cancelled_at",
        (service_id,),
    )


def soft_delete_service(conn: psycopg.Connection, service_id: int) -> None:
    """Hides the service; its invoice/receipt numbers stay taken."""
    conn.execute(
        "UPDATE services SET deleted_at = now(), updated_at = now() WHERE id = %s", (service_id,)
    )
    conn.commit()


# --- processing steps -------------------------------------------------------


def acquire_lease(conn: psycopg.Connection, service_id: int, seconds: int = 180) -> bool:
    row = _one(
        conn,
        """
        UPDATE services SET processing_until = now() + make_interval(secs => %s)
        WHERE id = %s AND (processing_until IS NULL OR processing_until < now())
        RETURNING id
        """,
        (seconds, service_id),
    )
    conn.commit()
    return row is not None


def release_lease(conn: psycopg.Connection, service_id: int) -> None:
    conn.execute("UPDATE services SET processing_until = NULL WHERE id = %s", (service_id,))
    conn.commit()


def mark_step(conn: psycopg.Connection, service_id: int, column: str, value: Any) -> None:
    if column not in _STEP_COLUMNS:
        raise ValueError(f"not a step column: {column}")
    conn.execute(f"UPDATE services SET {column} = %s WHERE id = %s", (value, service_id))
    conn.commit()


def mark_receipt_sent(conn: psycopg.Connection, service_id: int, name: str, email: str) -> None:
    """Stamps the receipt as sent together with who it went to, so later
    edits to the collaborator don't rewrite whom this receipt was issued to."""
    conn.execute(
        "UPDATE services SET receipt_sent_at = now(), receipt_to_name = %s, receipt_to_email = %s "
        "WHERE id = %s",
        (name, email, service_id),
    )
    conn.commit()


def set_last_error(conn: psycopg.Connection, service_id: int, message: str | None) -> None:
    conn.execute("UPDATE services SET last_error = %s WHERE id = %s", (message, service_id))
    conn.commit()


# --- login throttling -------------------------------------------------------


def login_locked(conn: psycopg.Connection) -> bool:
    """Global (not per-IP) lock: 5 failures in the last 15 minutes."""
    row = _one(
        conn,
        "SELECT count(*) AS n FROM login_attempts "
        "WHERE NOT success AND at > now() - make_interval(mins => %s)",
        (LOGIN_WINDOW_MINUTES,),
    )
    return row["n"] >= LOGIN_MAX_FAILURES


def record_login_attempt(conn: psycopg.Connection, ip: str, success: bool) -> None:
    conn.execute("INSERT INTO login_attempts (ip, success) VALUES (%s, %s)", (ip, success))
    conn.commit()
