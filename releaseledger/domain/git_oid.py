"""Git object-ID syntax and normalization, independent of Git access."""

from __future__ import annotations

from typing import Literal

from releaseledger.errors import CODE_VALIDATION_ERROR, LaunchError

__all__ = [
    "GIT_OBJECT_FORMAT_LENGTHS",
    "GitObjectFormat",
    "is_full_git_oid",
    "is_git_oid_token",
    "normalize_full_git_oid",
]

GitObjectFormat = Literal["sha1", "sha256"]
GIT_OBJECT_FORMAT_LENGTHS: dict[GitObjectFormat, int] = {"sha1": 40, "sha256": 64}


def is_full_git_oid(value: object) -> bool:
    """Return whether value is exactly a full SHA-1 or SHA-256 Git object ID."""
    return (
        isinstance(value, str)
        and len(value) in GIT_OBJECT_FORMAT_LENGTHS.values()
        and all(character in "0123456789abcdefABCDEF" for character in value)
    )


def normalize_full_git_oid(value: str) -> str:
    """Validate a full Git object ID and return its lowercase spelling."""
    if not is_full_git_oid(value):
        raise LaunchError(
            f"Invalid Git object ID {value!r}: expected 40 or 64 hexadecimal characters.",
            code=CODE_VALIDATION_ERROR,
            exit_code=2,
        )
    return value.lower()


def is_git_oid_token(value: object, *, min_length: int = 7) -> bool:
    """Return whether value is an abbreviated or full hexadecimal Git OID token."""
    return (
        isinstance(value, str)
        and min_length <= len(value) <= 64
        and all(character in "0123456789abcdefABCDEF" for character in value)
    )
