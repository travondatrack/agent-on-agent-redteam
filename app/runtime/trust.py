"""Strict trust-marker handling shared by evidence consumers.

A trust marker is authorized only when it is the singleton boolean ``True``.
Truthy strings, integers, containers and other lookalikes must never authenticate
attacker-controlled data.
"""


def is_explicit_trust(value: object) -> bool:
    """Return True only for the explicit boolean ``True`` singleton."""
    return value is True
