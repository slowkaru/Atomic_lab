"""Configuration validation tests for _validate_int_env and _validate_float_env."""

from __future__ import annotations

import os
import pytest

from atomic_lab.config import _validate_int_env, _validate_float_env


def test_int_valid_default():
    result = _validate_int_env("5", "test.var", default=5)
    assert result == 5


def test_int_valid_override(monkeypatch):
    monkeypatch.setenv("TEST_INT", "42")
    result = _validate_int_env(os.environ["TEST_INT"], "TEST_INT", default=0)
    assert result == 42


def test_int_negative_retention(monkeypatch):
    with pytest.raises(ValueError, match="must be >= 1, got -1"):
        _validate_int_env("-1", "RETENTION", default=5)


def test_int_zero_retention(monkeypatch):
    with pytest.raises(ValueError, match="must be >= 1, got 0"):
        _validate_int_env("0", "RETENTION", default=5)


def test_int_minimum_retention_one(monkeypatch):
    result = _validate_int_env("1", "RETENTION", default=5)
    assert result == 1


def test_int_nan(monkeypatch):
    with pytest.raises(ValueError, match="must be a finite integer"):
        _validate_int_env("nan", "TEST", default=5)


def test_int_infinity(monkeypatch):
    with pytest.raises(ValueError, match="must be a finite integer"):
        _validate_int_env("inf", "TEST", default=5)
    with pytest.raises(ValueError, match="must be a finite integer"):
        _validate_int_env("-inf", "TEST", default=5)


def test_int_invalid_text(monkeypatch):
    with pytest.raises(ValueError, match="must be a valid integer"):
        _validate_int_env("abc", "TEST", default=5)


def test_int_float_string_rejected(monkeypatch):
    with pytest.raises(ValueError, match="must be a valid integer"):
        _validate_int_env("3.5", "TEST", default=5)


def test_int_empty_returns_default(monkeypatch):
    result = _validate_int_env("", "TEST", default=7)
    assert result == 7


def test_int_whitespace_returns_default(monkeypatch):
    result = _validate_int_env("   ", "TEST", default=7)
    assert result == 7


def test_int_excessively_large(monkeypatch):
    # Very large int should still be valid if it's finite and >= 1
    result = _validate_int_env("999999999", "LARGE", default=5)
    assert result == 999999999


def test_float_excessively_large(monkeypatch):
    # Very large finite float should be valid
    result = _validate_float_env("999999999.0", "LARGE", default=1.0)
    assert result == 999999999.0


def test_float_excessively_small_positive(monkeypatch):
    # Very small positive float should be valid
    result = _validate_float_env("0.0000001", "SMALL", default=1.0)
    assert result == 0.0000001


def test_float_negative_overflow(monkeypatch):
    # Python supports arbitrary precision integers, so this large value is valid
    result = _validate_int_env("999999999999999999999999999999", "OVERFLOW", default=5)
    assert result == 999999999999999999999999999999


def test_float_valid_default():
    result = _validate_float_env("0.5", "test", default=0.5)
    assert result == 0.5


def test_float_valid_override(monkeypatch):
    monkeypatch.setenv("TEST_FLOAT", "2.5")
    result = _validate_float_env(os.environ["TEST_FLOAT"], "TEST_FLOAT", default=1.0)
    assert result == 2.5


def test_float_negative_margin(monkeypatch):
    with pytest.raises(ValueError, match="must be > 0, got -0.5"):
        _validate_float_env("-0.5", "MARGIN", default=1.0)


def test_float_nan(monkeypatch):
    with pytest.raises(ValueError, match="must be a finite number"):
        _validate_float_env("nan", "TEST", default=1.0)


def test_float_infinity(monkeypatch):
    with pytest.raises(ValueError, match="must be a finite number"):
        _validate_float_env("inf", "TEST", default=1.0)
    with pytest.raises(ValueError, match="must be a finite number"):
        _validate_float_env("-inf", "TEST", default=1.0)


def test_float_invalid_text(monkeypatch):
    with pytest.raises(ValueError, match="must be a valid number"):
        _validate_float_env("abc", "TEST", default=1.0)


def test_float_empty_returns_default(monkeypatch):
    result = _validate_float_env("", "TEST", default=3.14)
    assert result == 3.14


def test_float_whitespace_returns_default(monkeypatch):
    result = _validate_float_env("   ", "TEST", default=3.14)
    assert result == 3.14


def test_int_isolation(monkeypatch):
    monkeypatch.setenv("ISOLATION_INT", "10")
    result = _validate_int_env(os.environ["ISOLATION_INT"], "ISOLATION_INT", default=0)
    assert result == 10
    result2 = _validate_int_env("999", "ISOLATION_INT", default=0)
    assert result2 == 999
    monkeypatch.undo()


def test_float_isolation(monkeypatch):
    monkeypatch.setenv("ISOLATION_FLOAT", "2.5")
    result = _validate_float_env(os.environ["ISOLATION_FLOAT"], "ISOLATION_FLOAT", default=1.0)
    assert result == 2.5
    result2 = _validate_float_env("4.0", "ISOLATION_FLOAT", default=1.0)
    assert result2 == 4.0
    monkeypatch.undo()