#!/usr/bin/env python3
"""Check how long the Apple distribution certificate of the iOS build is still valid (issue #1512).

Reads the certificate from the same two environment variables as the iOS build:
``IOS_DIST_CERT_P12_BASE64`` and ``IOS_DIST_CERT_PASSWORD``. The certificate stays in memory, the private key is never
extracted, and only the expiry date is printed.

Exit code 0: checked, also when a warning is due. Exit code 1: the certificate is missing or cannot be read.
In GitHub Actions the results ``expires``, ``days_left``, ``warn`` and ``urgent`` are written as step outputs.
"""

import base64
import binascii
import os
import subprocess  # nosec B404
import sys
from datetime import datetime, timezone

WARN_DAYS = 45
URGENT_DAYS = 30


class CertificateError(Exception):
    """The certificate is missing or cannot be read."""


def _run_openssl(args: list[str], data: bytes) -> subprocess.CompletedProcess[bytes]:
    """Run openssl with *data* on standard input."""
    return subprocess.run(["openssl", *args], input=data, capture_output=True, check=False, timeout=30)  # noqa: S603, S607  # nosec


def read_expiry(p12_base64: str) -> datetime:
    """Return the expiry date of the certificate in *p12_base64*; the password comes from the environment."""
    if not p12_base64.strip():
        raise CertificateError("IOS_DIST_CERT_P12_BASE64 is not set (see mobile/README.md)")
    try:
        p12 = base64.b64decode(p12_base64)
    except binascii.Error as exc:
        raise CertificateError("IOS_DIST_CERT_P12_BASE64 is not valid base64") from exc

    command = ["pkcs12", "-clcerts", "-nokeys", "-passin", "env:IOS_DIST_CERT_PASSWORD"]
    # Files exported by the macOS keychain or older tools use ciphers that OpenSSL 3 only reads with -legacy.
    for extra in ([], ["-legacy"]):
        pem = _run_openssl([*command, *extra], p12)
        if pem.returncode == 0 and b"BEGIN CERTIFICATE" in pem.stdout:
            break
    else:
        raise CertificateError("The certificate cannot be opened: wrong password or damaged file")

    end = _run_openssl(["x509", "-noout", "-enddate"], pem.stdout)
    if end.returncode != 0:
        raise CertificateError("The expiry date cannot be read")
    text = end.stdout.decode().strip().removeprefix("notAfter=")
    return datetime.strptime(text, "%b %d %H:%M:%S %Y %Z").replace(tzinfo=timezone.utc)


def evaluate(expires: datetime, now: datetime) -> dict[str, str]:
    """Return the step outputs for a certificate that ends at *expires*."""
    days_left = (expires - now).days
    return {
        "expires": expires.date().isoformat(),
        "days_left": str(days_left),
        "warn": str(days_left < WARN_DAYS).lower(),
        "urgent": str(days_left < URGENT_DAYS).lower(),
    }


def main() -> int:
    """Check the certificate and report the result."""
    try:
        expires = read_expiry(os.environ.get("IOS_DIST_CERT_P12_BASE64", ""))
    except CertificateError as exc:
        print(f"::error::{exc}")
        return 1
    result = evaluate(expires, datetime.now(timezone.utc))
    level = "::warning::" if result["warn"] == "true" else ""
    print(f"{level}The iOS distribution certificate expires on {result['expires']} ({result['days_left']} days left).")
    output_path = os.environ.get("GITHUB_OUTPUT")
    if output_path:
        with open(output_path, "a", encoding="utf-8") as handle:
            handle.writelines(f"{key}={value}\n" for key, value in result.items())
    return 0


if __name__ == "__main__":
    sys.exit(main())
