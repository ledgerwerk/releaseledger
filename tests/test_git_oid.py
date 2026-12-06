"""Tests for format-neutral Git object-ID syntax."""

from __future__ import annotations

import pytest

from releaseledger.domain.git_oid import (
    is_full_git_oid,
    is_git_oid_token,
    normalize_full_git_oid,
)
from releaseledger.errors import LaunchError


@pytest.mark.parametrize("length", [40, 64])
def test_normalize_full_git_oid_accepts_supported_lengths(length: int) -> None:
    value = "A" * length
    assert is_full_git_oid(value)
    assert normalize_full_git_oid(value) == "a" * length


@pytest.mark.parametrize("length", [0, 7, 39, 41, 63, 65])
def test_normalize_full_git_oid_rejects_non_full_lengths(length: int) -> None:
    value = "a" * length
    assert not is_full_git_oid(value)
    with pytest.raises(LaunchError, match="40 or 64"):
        normalize_full_git_oid(value)


def test_normalize_full_git_oid_rejects_non_hex() -> None:
    with pytest.raises(LaunchError):
        normalize_full_git_oid("g" * 40)


@pytest.mark.parametrize("length", [7, 40, 64])
def test_is_git_oid_token_accepts_abbreviated_and_full(length: int) -> None:
    assert is_git_oid_token("A" * length)


@pytest.mark.parametrize("value", ["a" * 6, "a" * 65, "g" * 40, ""])
def test_is_git_oid_token_rejects_invalid_tokens(value: str) -> None:
    assert not is_git_oid_token(value)
