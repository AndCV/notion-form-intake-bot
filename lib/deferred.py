"""The "pagar en 1-2 días" link sent with a price-increase email.

The client clicks it from their inbox, so it can't sit behind the login.
The token is an HMAC of the service id, signed with SESSION_SECRET, so a
link can't be forged for another service. Its only effect is to set the
extra's due date DEFERRAL_DAYS after the click.
"""

from __future__ import annotations

import hashlib
import hmac

DEFERRAL_DAYS = 2


def token_for(service_id: int, secret: str) -> str:
    message = f"defer:{service_id}".encode()
    return hmac.new(secret.encode(), message, hashlib.sha256).hexdigest()


def is_valid(service_id: int, token: str, secret: str) -> bool:
    if not secret or not token:
        return False
    return hmac.compare_digest(token, token_for(service_id, secret))


def defer_path(service_id: int, secret: str) -> str:
    return f"/pago-diferido/{service_id}/{token_for(service_id, secret)}"
