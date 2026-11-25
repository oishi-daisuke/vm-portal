"""TOTP の計算（RFC 6238 の付録 B の SHA-1 の値。8 桁の下 6 桁）。"""
import base64

import pytest

from vm_portal import totp

RFC_SECRET = base64.b32encode(b"12345678901234567890").decode()


@pytest.mark.parametrize(("now", "code"), [
    (59, "287082"),
    (1111111109, "081804"),
    (1111111111, "050471"),
    (1234567890, "005924"),
    (2000000000, "279037"),
    (20000000000, "353130"),
])
def test_rfc6238_vectors(now, code):
    assert totp.code_at(RFC_SECRET, totp.current_step(now)) == code


def test_accepts_one_step_of_clock_drift():
    now = 1234567890
    step = totp.current_step(now)
    for drift in (-1, 0, 1):
        assert totp.matching_step(RFC_SECRET, totp.code_at(RFC_SECRET, step + drift), 0, now) == step + drift
    assert totp.matching_step(RFC_SECRET, totp.code_at(RFC_SECRET, step + 2), 0, now) is None
    assert totp.matching_step(RFC_SECRET, totp.code_at(RFC_SECRET, step - 2), 0, now) is None


def test_used_step_cannot_be_reused():
    now = 1234567890
    step = totp.current_step(now)
    code = totp.code_at(RFC_SECRET, step)
    assert totp.matching_step(RFC_SECRET, code, step, now) is None
    assert totp.matching_step(RFC_SECRET, totp.code_at(RFC_SECRET, step + 1), step, now) == step + 1


@pytest.mark.parametrize("code", ["", "12345", "1234567", "12345a", " 123456", "１２３４５６", None])
def test_malformed_code_is_rejected(code):
    assert totp.matching_step(RFC_SECRET, code, 0, 1234567890) is None


def test_new_secret_is_random_base32():
    first, second = totp.new_secret(), totp.new_secret()
    assert first != second
    assert len(base64.b32decode(first)) == totp.SECRET_BYTES


def test_provisioning_uri_has_standard_parameters():
    uri = totp.provisioning_uri(RFC_SECRET, "root")
    assert uri.startswith("otpauth://totp/vm-portal:root?")
    assert f"secret={RFC_SECRET}" in uri
    assert "digits=6" in uri and "period=30" in uri and "algorithm=SHA1" in uri
