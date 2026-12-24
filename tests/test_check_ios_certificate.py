"""Tests for scripts/check_ios_certificate.py (issue #1512)."""

import base64
import importlib.util
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from cryptography import x509
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.serialization import BestAvailableEncryption, pkcs12
from cryptography.x509.oid import NameOID

_PATH = Path(__file__).resolve().parents[1] / "scripts" / "check_ios_certificate.py"
_SPEC = importlib.util.spec_from_file_location("check_ios_certificate", _PATH)
assert _SPEC and _SPEC.loader
check = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(check)

PASSWORD = "test-only"
NOW = datetime(2027, 1, 1, tzinfo=timezone.utc)


def _p12(expires: datetime) -> str:
    key = ec.generate_private_key(ec.SECP256R1())
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "Test")])
    certificate = (
        x509.CertificateBuilder()
        .subject_name(name)
        .issuer_name(name)
        .public_key(key.public_key())
        .serial_number(1)
        .not_valid_before(expires - timedelta(days=365))
        .not_valid_after(expires)
        .sign(key, hashes.SHA256())
    )
    data = pkcs12.serialize_key_and_certificates(
        b"test", key, certificate, None, BestAvailableEncryption(PASSWORD.encode())
    )
    return base64.b64encode(data).decode()


@pytest.mark.unit
class TestCheckIosCertificate:
    def test_reads_the_expiry_date(self, monkeypatch):
        monkeypatch.setenv("IOS_DIST_CERT_PASSWORD", PASSWORD)
        expires = datetime(2027, 3, 4, 12, 30, tzinfo=timezone.utc)
        assert check.read_expiry(_p12(expires)) == expires

    def test_wrong_password_and_missing_certificate_fail(self, monkeypatch, capsys):
        monkeypatch.setenv("IOS_DIST_CERT_PASSWORD", "wrong")
        monkeypatch.setenv("IOS_DIST_CERT_P12_BASE64", _p12(NOW))
        assert check.main() == 1
        assert "wrong password" in capsys.readouterr().out
        monkeypatch.setenv("IOS_DIST_CERT_P12_BASE64", "")
        assert check.main() == 1

    @pytest.mark.parametrize(
        ("days", "warn", "urgent"),
        [
            (45, "false", "false"),
            (44, "true", "false"),
            (30, "true", "false"),
            (29, "true", "true"),
            (-1, "true", "true"),
        ],
    )
    def test_thresholds(self, days, warn, urgent):
        result = check.evaluate(NOW + timedelta(days=days), NOW)
        assert (result["warn"], result["urgent"], result["days_left"]) == (warn, urgent, str(days))

    def test_writes_step_outputs_without_secrets(self, monkeypatch, tmp_path, capsys):
        output = tmp_path / "output"
        monkeypatch.setenv("GITHUB_OUTPUT", str(output))
        monkeypatch.setenv("IOS_DIST_CERT_PASSWORD", PASSWORD)
        monkeypatch.setenv("IOS_DIST_CERT_P12_BASE64", _p12(datetime.now(timezone.utc) + timedelta(days=10)))
        assert check.main() == 0
        assert "urgent=true" in output.read_text().splitlines()
        assert PASSWORD not in capsys.readouterr().out + output.read_text()
