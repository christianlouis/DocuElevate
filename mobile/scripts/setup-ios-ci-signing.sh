#!/usr/bin/env bash
# Sets the five GitHub secrets that .github/workflows/mobile-ios.yml needs.
#
# Run on your Mac in the mobile/ folder:   ./scripts/setup-ios-ci-signing.sh
#
# Needs: gh (logged in, `gh auth login`), node, and eas-cli logged in
# (`npx eas-cli login`). What it does:
#   1. Downloads the Apple Distribution certificate EAS has been using
#      (one menu choice in `eas credentials`), base64-encodes it and stores
#      IOS_DIST_CERT_P12_BASE64 and IOS_DIST_CERT_PASSWORD.
#   2. Finds the App Store Connect API key (AuthKey_<KEYID>.p8) in ~/Downloads
#      or takes a path, and stores ASC_KEY_ID, ASC_KEY_P8_BASE64 and
#      ASC_ISSUER_ID.
#   3. Deletes the local credentials.json and certificate copy again.
#
# Secret values go to gh through stdin, never as command-line arguments.
set -euo pipefail

REPO="${REPO:-christianlouis/DocuElevate}"
MOBILE_DIR="$(cd "$(dirname "$0")/.." && pwd)"
cd "$MOBILE_DIR"

say() { printf '\n\033[1m%s\033[0m\n' "$*"; }
die() { printf '\033[31mFehler: %s\033[0m\n' "$*" >&2; exit 1; }
set_secret() { # name, value on stdin
  gh secret set "$1" --repo "$REPO" >/dev/null
  echo "  ✓ $1 gesetzt"
}
b64() { base64 < "$1" | tr -d '\n'; }

command -v gh >/dev/null || die "gh fehlt (brew install gh)"
command -v node >/dev/null || die "node fehlt"
gh auth status >/dev/null 2>&1 || die "gh ist nicht eingeloggt (gh auth login)"

# --- 1. Distribution certificate from EAS -----------------------------------
if [[ "${SKIP_CERT:-}" != "1" ]]; then
  if [[ -f credentials.json ]]; then
    die "credentials.json liegt schon in $MOBILE_DIR. Bitte erst wegräumen."
  fi
  say "1/2 Zertifikat aus EAS holen"
  cat <<'TXT'
Gleich öffnet sich das EAS-Menü. Wähle dort:
  • Build profile: production
  • "credentials.json: Upload/Download credentials between EAS servers and your local json"
  • "Download credentials from EAS to credentials.json"
Danach mit "Go back" / "Exit" (oder Ctrl+C) raus.
TXT
  read -r -p "Enter zum Starten … " _
  npx --yes eas-cli credentials -p ios || true
  [[ -f credentials.json ]] || die "Keine credentials.json erzeugt."

  # Works for single-target ({ios:{distributionCertificate}}) and multi-target
  # ({ios:{<Target>:{distributionCertificate}}}) layouts.
  CERT_INFO="$(node -e '
    const c = require("./credentials.json").ios || {};
    const t = c.distributionCertificate ? c : (c.DocuElevate || Object.values(c)[0] || {});
    const d = t.distributionCertificate;
    if (!d) process.exit(1);
    process.stdout.write(d.path + "\n" + d.password);
  ')" || die "Kein distributionCertificate in credentials.json."
  CERT_PATH="$(head -n1 <<<"$CERT_INFO")"
  CERT_PASSWORD="$(tail -n +2 <<<"$CERT_INFO")"
  [[ -f "$CERT_PATH" ]] || die "Zertifikat $CERT_PATH nicht gefunden."

  b64 "$CERT_PATH" | set_secret IOS_DIST_CERT_P12_BASE64
  printf '%s' "$CERT_PASSWORD" | set_secret IOS_DIST_CERT_PASSWORD
  unset CERT_PASSWORD CERT_INFO

  rm -f credentials.json
  rm -rf credentials/ios
  rmdir credentials 2>/dev/null || true
  echo "  ✓ lokale credentials.json und Zertifikatskopie gelöscht"
fi

# --- 2. App Store Connect API key -------------------------------------------
say "2/2 App-Store-Connect-API-Key"
KEY_PATH="${1:-}"
if [[ -z "$KEY_PATH" ]]; then
  KEY_PATH="$(ls -t "$HOME"/Downloads/AuthKey_*.p8 2>/dev/null | head -n1 || true)"
fi
if [[ -z "$KEY_PATH" ]]; then
  cat <<'TXT'
Keine AuthKey_*.p8 in ~/Downloads gefunden. So legst du einen an:
  https://appstoreconnect.apple.com/access/integrations/api
  → "Team Keys" → "+" → Name "GitHub Actions", Zugriff "App Manager"
  → "Generate" → bei dem neuen Key "Download" (geht nur einmal).
TXT
  read -r -p "Pfad zur .p8 (Enter = nochmal in ~/Downloads suchen): " KEY_PATH
  [[ -n "$KEY_PATH" ]] || KEY_PATH="$(ls -t "$HOME"/Downloads/AuthKey_*.p8 2>/dev/null | head -n1 || true)"
fi
KEY_PATH="${KEY_PATH/#\~/$HOME}"
[[ -f "$KEY_PATH" ]] || die "Key-Datei nicht gefunden: $KEY_PATH"

KEY_ID="$(basename "$KEY_PATH" | sed -n 's/^AuthKey_\([A-Z0-9]*\)\.p8$/\1/p')"
if [[ -z "$KEY_ID" ]]; then
  read -r -p "Key ID (steht in App Store Connect neben dem Key): " KEY_ID
fi
echo "  Key: $KEY_PATH (ID $KEY_ID)"

ISSUER_ID="${ASC_ISSUER_ID:-}"
if [[ -z "$ISSUER_ID" ]]; then
  echo "Die Issuer ID steht auf derselben Seite über der Key-Liste (Format xxxxxxxx-xxxx-…)."
  read -r -p "Issuer ID: " ISSUER_ID
fi
[[ "$ISSUER_ID" =~ ^[0-9a-fA-F-]{36}$ ]] || die "Issuer ID sieht nicht richtig aus: $ISSUER_ID"

printf '%s' "$KEY_ID" | set_secret ASC_KEY_ID
printf '%s' "$ISSUER_ID" | set_secret ASC_ISSUER_ID
b64 "$KEY_PATH" | set_secret ASC_KEY_P8_BASE64

say "Fertig. Gesetzte Secrets in $REPO:"
gh secret list --repo "$REPO" | grep -E '^(ASC_|IOS_DIST_)' || true
echo
echo "Bewahr die .p8 sicher auf (z. B. im Passwortmanager) und lösch sie dann aus ~/Downloads."
echo "Ersten Build starten (nach dem Merge): gh workflow run mobile-ios.yml --repo $REPO"
