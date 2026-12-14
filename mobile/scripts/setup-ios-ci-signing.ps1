<#
.SYNOPSIS
  Sets the five GitHub secrets for .github/workflows/mobile-ios.yml (Windows).

.DESCRIPTION
  Windows counterpart of setup-ios-ci-signing.sh. It does not need an
  existing checkout. In PowerShell:

    $f = "$env:TEMP\setup-ios-ci-signing.ps1"
    irm https://raw.githubusercontent.com/christianlouis/DocuElevate/main/mobile/scripts/setup-ios-ci-signing.ps1 -OutFile $f
    powershell -ExecutionPolicy Bypass -File $f

  Steps:
    1. Installs missing tools with winget (Git, Node.js LTS, GitHub CLI) and
       logs gh in if needed.
    2. Clones the mobile app into a temp folder and installs its packages,
       because eas-cli needs the Expo project to find the credentials.
    3. Opens `eas credentials` once: you pick "Download credentials from EAS
       to credentials.json". The script reads the distribution certificate
       and its password from there and stores IOS_DIST_CERT_P12_BASE64 and
       IOS_DIST_CERT_PASSWORD.
    4. Takes the newest AuthKey_<KEYID>.p8 from Downloads, asks for the Issuer
       ID and stores ASC_KEY_ID, ASC_ISSUER_ID and ASC_KEY_P8_BASE64.
    5. Deletes the temp folder including the certificate copy.

  Secret values reach gh through a temporary file on stdin, never as
  command-line arguments.
#>
param(
  [string]$Repo = "christianlouis/DocuElevate",
  [string]$Branch = "main",
  [string]$KeyPath = "",
  [switch]$SkipCert,
  [switch]$SkipKey
)
# "Continue", because Windows PowerShell 5.1 turns any stderr output of a
# native command (git, npm, gh) into a terminating error under "Stop".
# Exit codes are checked explicitly instead.
$ErrorActionPreference = "Continue"

function Say($text) { Write-Host ""; Write-Host $text -ForegroundColor Cyan }
function Fail($text) { Write-Host "Fehler: $text" -ForegroundColor Red; throw $text }
function Refresh-Path {
  $env:Path = [Environment]::GetEnvironmentVariable("Path", "Machine") + ";" +
              [Environment]::GetEnvironmentVariable("Path", "User")
}
function Ensure-Tool($command, $wingetId) {
  if (Get-Command $command -ErrorAction SilentlyContinue) { return }
  Write-Host "  $command fehlt, installiere $wingetId ..."
  winget install --id $wingetId -e --silent --accept-package-agreements --accept-source-agreements | Out-Null
  Refresh-Path
  if (-not (Get-Command $command -ErrorAction SilentlyContinue)) {
    Fail "$command ist nach der Installation nicht im PATH. Bitte PowerShell neu oeffnen und das Skript erneut starten."
  }
}
function Set-Secret($name, [string]$value) {
  $tmp = [IO.Path]::GetTempFileName()
  try {
    # No BOM, no trailing newline: the value must arrive byte-exact.
    [IO.File]::WriteAllText($tmp, $value, (New-Object Text.UTF8Encoding($false)))
    cmd /c "gh secret set $name --repo $Repo < `"$tmp`"" | Out-Null
    if ($LASTEXITCODE -ne 0) { Fail "gh secret set $name ist fehlgeschlagen." }
    Write-Host "  OK  $name gesetzt" -ForegroundColor Green
  } finally {
    Remove-Item $tmp -Force -ErrorAction SilentlyContinue
  }
}
function FileToBase64($path) { [Convert]::ToBase64String([IO.File]::ReadAllBytes($path)) }

# --- 1. Tools ---------------------------------------------------------------
Say "1/4 Werkzeuge pruefen"
Ensure-Tool git Git.Git
Ensure-Tool node OpenJS.NodeJS.LTS
Ensure-Tool gh GitHub.cli
cmd /c "gh auth status >nul 2>&1"
if ($LASTEXITCODE -ne 0) {
  Write-Host "  GitHub-Login noetig, es oeffnet sich der Browser."
  gh auth login --hostname github.com --git-protocol https --web
  if ($LASTEXITCODE -ne 0) { Fail "gh auth login fehlgeschlagen." }
}
Write-Host "  OK  git, node, gh" -ForegroundColor Green

$work = Join-Path $env:TEMP ("docuelevate-secrets-" + [Guid]::NewGuid().ToString("N").Substring(0, 8))
try {
  # --- 2. Certificate from EAS ----------------------------------------------
  if (-not $SkipCert) {
    Say "2/4 App-Projekt holen (dauert ein paar Minuten)"
    # Only the mobile/ folder (sparse, shallow, no blobs outside it), with
    # retries: a full clone of the repository is large and can break off.
    $cloned = $false
    for ($try = 1; $try -le 3 -and -not $cloned; $try++) {
      if (Test-Path $work) { Remove-Item $work -Recurse -Force -ErrorAction SilentlyContinue }
      git -c http.postBuffer=524288000 clone --quiet --depth 1 --filter=blob:none --sparse --branch $Branch "https://github.com/$Repo.git" $work
      if ($LASTEXITCODE -eq 0) {
        git -C $work sparse-checkout set mobile
        if ($LASTEXITCODE -eq 0) { $cloned = $true }
      }
      if (-not $cloned) { Write-Host "  Download abgebrochen, Versuch $try von 3 ..."; Start-Sleep -Seconds 5 }
    }
    if (-not $cloned) { Fail "git clone fehlgeschlagen (Netzwerk). Bitte spaeter nochmal starten." }
    $mobile = Join-Path $work "mobile"
    Push-Location $mobile
    try {
      npm ci --ignore-scripts --no-audit --no-fund --loglevel=error
      if ($LASTEXITCODE -ne 0) { Fail "npm ci fehlgeschlagen." }

      Say "3/4 Zertifikat aus EAS holen"
      Write-Host @"
Gleich oeffnet sich das EAS-Menue (beim ersten Mal ggf. erst Expo-Login). Waehle:
  - Build profile: production
  - "credentials.json: Upload/Download credentials between EAS servers and your local json"
  - "Download credentials from EAS to credentials.json"
Danach mit "Go back" / "Exit" (oder Strg+C) raus.
"@
      Read-Host "Enter zum Starten" | Out-Null
      npx --yes eas-cli credentials -p ios
      if (-not (Test-Path "credentials.json")) { Fail "Es wurde keine credentials.json erzeugt." }

      $ios = (Get-Content "credentials.json" -Raw | ConvertFrom-Json).ios
      $target = $ios
      if (-not $ios.distributionCertificate) {
        $target = if ($ios.DocuElevate) { $ios.DocuElevate } else { $ios.PSObject.Properties | Select-Object -First 1 -ExpandProperty Value }
      }
      $dist = $target.distributionCertificate
      if (-not $dist) { Fail "Kein distributionCertificate in credentials.json." }
      $certPath = Join-Path $mobile $dist.path
      if (-not (Test-Path $certPath)) { Fail "Zertifikat $certPath nicht gefunden." }

      Set-Secret "IOS_DIST_CERT_P12_BASE64" (FileToBase64 $certPath)
      Set-Secret "IOS_DIST_CERT_PASSWORD" ([string]$dist.password)
    } finally {
      Pop-Location
    }
  }

  # --- 4. App Store Connect API key -----------------------------------------
  if ($SkipKey) { return }
  Say "4/4 App-Store-Connect-API-Key"
  # The Downloads folder can be moved (e.g. to another drive); ask the shell.
  $downloads = try { (New-Object -ComObject Shell.Application).NameSpace("shell:Downloads").Self.Path } catch { $null }
  if (-not $downloads) { $downloads = Join-Path $env:USERPROFILE "Downloads" }
  if (-not $KeyPath) {
    $KeyPath = Get-ChildItem $downloads -Filter "AuthKey_*.p8" -ErrorAction SilentlyContinue |
      Sort-Object LastWriteTime -Descending | Select-Object -First 1 -ExpandProperty FullName
  }
  while (-not $KeyPath -or -not (Test-Path $KeyPath)) {
    Write-Host @"
Keine AuthKey_*.p8 in $downloads gefunden. So legst du einen an:
  https://appstoreconnect.apple.com/access/integrations/api
  -> "Team-Schluessel" -> "+" -> Name "GitHub Actions", Zugriff "App Manager"
  -> "Generieren" -> beim neuen Key "Herunterladen" (geht nur einmal).
"@
    $answer = Read-Host "Pfad zur .p8 (Enter = nochmal in Downloads suchen)"
    $KeyPath = if ($answer) { $answer.Trim('"') } else {
      Get-ChildItem $downloads -Filter "AuthKey_*.p8" -ErrorAction SilentlyContinue |
        Sort-Object LastWriteTime -Descending | Select-Object -First 1 -ExpandProperty FullName
    }
  }
  $keyId = if ((Split-Path $KeyPath -Leaf) -match '^AuthKey_([A-Z0-9]+)\.p8$') { $Matches[1] } else { Read-Host "Key ID" }
  Write-Host "  Key: $KeyPath (ID $keyId)"

  $issuer = $env:ASC_ISSUER_ID
  while ($issuer -notmatch '^[0-9a-fA-F-]{36}$') {
    $issuer = (Read-Host "Issuer ID (steht in App Store Connect ueber der Key-Liste)").Trim()
  }

  Set-Secret "ASC_KEY_ID" $keyId
  Set-Secret "ASC_ISSUER_ID" $issuer
  Set-Secret "ASC_KEY_P8_BASE64" (FileToBase64 $KeyPath)

  Say "Fertig. Secrets in ${Repo}:"
  gh secret list --repo $Repo | Select-String -Pattern '^(ASC_|IOS_DIST_)'
  Write-Host ""
  Write-Host "Bewahr die .p8 sicher auf (z. B. im Passwortmanager) und loesch sie dann aus Downloads."
} finally {
  if (Test-Path $work) {
    Remove-Item $work -Recurse -Force -ErrorAction SilentlyContinue
    Write-Host "Temp-Ordner mit Zertifikatskopie geloescht."
  }
}
