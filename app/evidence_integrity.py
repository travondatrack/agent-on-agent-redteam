"""Process-local host receipts, never accepted from transport or persisted as authority.

This protects public consumers from fabricated dataclasses and mutable aliases. It
does not sandbox privileged Python code, which already owns the trusted adapter API.
"""

import hashlib
import hmac
import secrets

_KEY = secrets.token_bytes(32)


def issue_receipt(domain: str, content: str) -> str:
    return hmac.new(_KEY, (domain + "\0" + content).encode(), hashlib.sha256).hexdigest()


def valid_receipt(domain: str, content: str, receipt: str) -> bool:
    return isinstance(receipt, str) and hmac.compare_digest(issue_receipt(domain, content), receipt)
