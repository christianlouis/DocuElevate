# Setting up Authentication

This guide explains how to configure authentication for DocuElevate to secure your installation.

## Required Configuration Parameters

| **Variable**                | **Description**                                           |
|----------------------------|----------------------------------------------------------|
| `AUTH_ENABLED`             | Enable or disable authentication (`True`/`False`)        |
| `SESSION_SECRET`           | Secret key for session encryption (min 32 characters)    |
| `ADMIN_USERNAME`           | Username for basic authentication                        |
| `ADMIN_PASSWORD`           | Password for basic authentication                        |
| `ADMIN_GROUP_NAME`         | OIDC group name that grants admin access (default: `admin`) |
| `AUTHENTIK_CLIENT_ID`      | Client ID for OpenID Connect authentication              |
| `AUTHENTIK_CLIENT_SECRET`  | Client secret for OpenID Connect authentication          |
| `AUTHENTIK_CONFIG_URL`     | OpenID Connect discovery URL                             |
| `OAUTH_PROVIDER_NAME`      | Display name for the OAuth provider button               |
| `SSO_AUTO_LOGIN`           | Auto-redirect to SSO login (skips the login page)        |

For a complete list of configuration options, see the [Configuration Guide](ConfigurationGuide.md).

## Authentication Methods

DocuElevate supports multiple authentication methods that can be used independently or together:

1. **Simple Authentication** - Basic username/password authentication managed by DocuElevate
2. **OpenID Connect** - Integration with identity providers like Authentik, Keycloak, or Auth0
3. **Social Login** - Sign in with Google, Microsoft, Apple, Dropbox, or GitHub accounts (see [Social Login Setup Guide](SocialLoginSetup.md))
4. **Keycloak SSO** - Self-hosted identity management via Keycloak
5. **Generic OAuth2** - Any OAuth2-compatible identity provider
6. **SAML2** - Enterprise SSO via SAML 2.0

> **Admin Connections Page:** You can configure all authentication providers through the admin **Connections** page at `/admin/connections`.

## Session Security

DocuElevate uses FastAPI's session management to maintain user sessions. The session data is stored in cookies that are encrypted and signed using your application's secret key. This prevents tampering with session data while ensuring users remain authenticated between requests.

The `SESSION_SECRET` is automatically used by the web framework to:

1. Encrypt and sign session cookies
2. Protect against cross-site request forgery (CSRF) attacks
3. Secure other session-related functionality

Always use a strong, randomly generated secret key of at least 32 characters for production environments.

### Generating a Secure Session Secret

You can generate a secure random string using Python:

```python
import secrets
print(secrets.token_hex(32))  # Outputs a 64-character hex string (32 bytes)
```

Or using OpenSSL:

```bash
openssl rand -hex 32
```

Make sure to keep this secret value confidential and don't reuse it across different applications.

## Setting up Simple Authentication

For smaller deployments or testing, simple authentication is easy to set up:

1. In your `.env` file, set:
   ```
   AUTH_ENABLED=True
   SESSION_SECRET=your-secure-random-string-at-least-32-chars
   ADMIN_USERNAME=your_admin_username
   ADMIN_PASSWORD=your_secure_password
   ADMIN_GROUP_NAME=admin
   ```

2. Restart DocuElevate to apply the changes

3. When you navigate to the application, you'll be prompted to log in with the credentials you set


## Setting up OpenID Connect with Authentik

For larger deployments or when you need more advanced authentication features, OpenID Connect (OIDC) is recommended:

### 1. Create an Application in Authentik

1. Log in to your Authentik admin interface
2. Navigate to "Applications" > "Applications"
3. Click "Create"
4. Fill in the following details:
   - **Name**: DocuElevate
   - **Slug**: docuelevate
   - **Provider**: Create a new OAuth2/OIDC Provider
   - **Launch URL**: The URL of your DocuElevate instance (e.g., https://docuelevate.example.com)

5. For the OAuth2/OIDC Provider settings:
   - **Client Type**: Confidential
   - **Redirect URIs**: https://docuelevate.example.com/auth (adjust for your domain)
   - **Signing Key**: Select an appropriate signing key
   - **Scopes**: Select "openid", "email", and "profile" at minimum

6. Save the provider and then the application

7. Note down the **Client ID** and **Client Secret** from the provider details

### 2. Configure DocuElevate

1. In your `.env` file, set:
   ```
   AUTH_ENABLED=True
   SESSION_SECRET=your-secure-random-string-at-least-32-chars
   AUTHENTIK_CLIENT_ID=your_client_id_from_authentik
   AUTHENTIK_CLIENT_SECRET=your_client_secret_from_authentik
   AUTHENTIK_CONFIG_URL=https://auth.example.com/application/o/docuelevate/.well-known/openid-configuration
   OAUTH_PROVIDER_NAME=Authentik SSO
   ```

2. Adjust the `AUTHENTIK_CONFIG_URL` to match your Authentik instance and application slug

3. Restart DocuElevate to apply the changes

### 3. Test the Authentication

1. Navigate to your DocuElevate instance
2. You should be redirected to the Authentik login page
3. After successful authentication, you'll be redirected back to DocuElevate

## Admin rights only through the provider

With `ADMIN_REQUIRES_SSO=true`, only people who signed in through the OpenID Connect provider and are in the group `ADMIN_GROUP_NAME` have admin rights, on the pages as well as in the API. Passwords, passkeys and social logins keep working for normal use, but without admin rights. The account from `ADMIN_USERNAME` and `ADMIN_PASSWORD` cannot sign in at all.

Before you switch it on, sign in through the provider and open `/admin`. If that works, you are in the right group. After switching it on, sign out and in again once: older sessions have no admin rights.

Somebody who opens an admin page after signing in another way is sent to the provider first.

**While the provider is down**, create a one-time password in a shell on the server with `docuelevate emergency-login` (in the Docker image: `python -m app.cli emergency-login`). It is valid for 15 minutes and for one sign-in. See the [CLI Guide](CLIGuide.md).

You can also let your reverse proxy ask the provider before a request reaches DocuElevate. Cover these paths with everything below them, which only administrators use: `/admin`, `/api/admin`, `/api/settings`, `/api/database` and `/api/audit-logs`. Cover `/setup`, `/setup/skip` and `/setup/undo-skip` as exact paths, because every user opens other pages below `/setup`. Do not cover `/api` as a whole, because the mobile app, the browser extension, webhooks and mail intake use it. While the provider is down, take this check out of the proxy before you use the one-time password.

## Using Other OpenID Connect Providers

DocuElevate can work with any OpenID Connect-compliant provider, not just Authentik:

### Keycloak Setup

1. Create a client in Keycloak with:
   - **Client ID**: your preferred client ID
   - **Access Type**: confidential
   - **Valid Redirect URIs**: https://docuelevate.example.com/auth

2. Get the client secret from the "Credentials" tab

3. Configure DocuElevate with:
   ```
   AUTHENTIK_CLIENT_ID=your_keycloak_client_id
   AUTHENTIK_CLIENT_SECRET=your_keycloak_client_secret
   AUTHENTIK_CONFIG_URL=https://keycloak.example.com/auth/realms/your-realm/.well-known/openid-configuration
   OAUTH_PROVIDER_NAME=Keycloak SSO
   ```

### Auth0 Setup

1. Create a new application in Auth0
2. Get your client ID and secret
3. Set the callback URL to https://docuelevate.example.com/auth
4. Configure DocuElevate with:
   ```
   AUTHENTIK_CLIENT_ID=your_auth0_client_id
   AUTHENTIK_CLIENT_SECRET=your_auth0_client_secret
   AUTHENTIK_CONFIG_URL=https://your-tenant.auth0.com/.well-known/openid-configuration
   OAUTH_PROVIDER_NAME=Auth0
   ```

## Server-Side Session Management

DocuElevate supports server-side session tracking. Every login creates a `UserSession` record that can be listed and revoked individually or all at once ("log off everywhere").

### Configuration

| Variable | Description | Default |
|----------|-------------|---------|
| `SESSION_LIFETIME_DAYS` | Number of days before a session expires | `30` |
| `SESSION_LIFETIME_CUSTOM_DAYS` | Override for `SESSION_LIFETIME_DAYS` when set | — |

### Managing Sessions

Users can manage their active sessions from the **Profile → Security** section:

- **View active sessions** — see browser, device, IP address, and last activity for each session.
- **Revoke a single session** — immediately invalidate one session.
- **Log off everywhere** — revoke all sessions (optionally keeping the current one) and all API tokens at once.

Expired sessions are automatically cleaned up by a periodic background task.

### API Endpoints

| Method | Path | Description |
|--------|------|-------------|
| `GET` | `/api/sessions` | List the current user's active sessions |
| `DELETE` | `/api/sessions/{id}` | Revoke a single session |
| `POST` | `/api/sessions/revoke-all` | Revoke all sessions for the current user |

## Passkeys and Second Factor

People with a local account (`MULTI_USER_ENABLED=True`) can protect it under **Account → Sign-in and security**
(`/account/security`). Both are voluntary, and there is nothing to configure.

- **Passkey:** sign in with fingerprint, face or device PIN instead of the password. No second step follows, because the
  device already checks the person. Each account can have up to 20 passkeys.
- **Second factor:** after the password, DocuElevate asks for a six-digit code from an authenticator app. Switching it on
  shows ten recovery codes once. Each works one time, for example after losing the phone.

Every change asks for the password again. API tokens cannot change these settings.

| What | Rule |
|------|------|
| Address for passkeys | Taken from `PUBLIC_BASE_URL`, otherwise `https://EXTERNAL_HOSTNAME`. It must be HTTPS with a host name; an IP address does not work. `localhost` works for development. If the host name changes, everybody has to add their passkeys again. |
| Wrong codes | Five wrong codes end the sign-in. After five in a row the authenticator codes rest for 15 minutes, later up to one hour. Recovery codes and passkeys keep working. |
| Lost phone, no recovery codes | An admin opens the account under **Administration → Users** and selects **Reset second step**. This removes the authenticator, the recovery codes and all passkeys. The password stays. |
| Changed `SESSION_SECRET` | The stored authenticator keys are encrypted with it. Rotate it as described in the [Credential Rotation Guide](CredentialRotationGuide.md); otherwise people need a recovery code or a reset. |

Some sign-ins do not ask for the second factor: Google, Apple and other providers (set it up there), `ADMIN_USERNAME`
with `ADMIN_PASSWORD`, and the operator's one-time password from `docuelevate emergency-login`. API tokens and phones
that are already connected also keep working.

| Method | Path | Description |
|--------|------|-------------|
| `GET` | `/api/account/security` | What is set up for the own account |
| `POST` | `/api/account/security/totp/start`, `/totp/confirm`, `/totp/disable` | Set the authenticator app up, switch it on or off |
| `POST` | `/api/account/security/recovery-codes` | Replace the recovery codes |
| `POST` | `/api/account/security/passkeys/options`, `/passkeys`, `/passkeys/{id}/remove` | Add or remove a passkey |
| `POST` | `/api/admin/users/local/{id}/reset-second-factor` | Reset an account (admin) |

## QR Code Login

QR code login allows users to authenticate a mobile device by scanning a QR code displayed in the web UI, without manually entering credentials on the phone.

### How It Works

1. The authenticated web user opens the **QR Login** page and a challenge QR code is displayed.
2. The user opens the DocuElevate mobile app and taps **Scan QR Code to Login**, which opens the device camera.
3. The mobile app scans the QR code. The QR code contains the HTTPS challenge URL. The app only accepts the server origin already selected during login and asks the user to confirm before claiming the one-time challenge.
4. An API token is issued for the mobile device and the web UI is notified via polling.

> **Note:** The countdown timer on the web page uses server-relative time (TTL in seconds) rather than absolute timestamps, so it works correctly even when the client's clock is not in sync with the server.

### Configuration

| Variable | Description | Default |
|----------|-------------|---------|
| `QR_LOGIN_CHALLENGE_TTL_SECONDS` | How long a QR challenge is valid (seconds) | `120` |

### API Endpoints

| Method | Path | Description |
|--------|------|-------------|
| `POST` | `/api/qr-auth/challenge` | Create a new QR login challenge (returns `ttl_seconds` for client countdown) |
| `GET` | `/api/qr-auth/challenge/{id}/status` | Poll the status of a challenge |
| `POST` | `/api/qr-auth/claim` | Claim a challenge from a mobile device |

## Security Considerations

1. **Always use HTTPS** in production to protect authentication tokens and passwords
2. Generate a strong, random `SESSION_SECRET` (at least 32 characters)
3. Use strong passwords for simple authentication
4. Consider using a password manager to generate and store your admin credentials
5. Restrict the scopes requested from your OIDC provider to only what's needed
6. Consider setting up user groups and permissions in your identity provider
7. If using simple authentication in production, consider implementing rate limiting for login attempts

## Troubleshooting Authentication Issues

- **Single sign-on is down and you need to get in as admin:** create a one-time password in a shell of the application with
  `python -m app.cli emergency-login`. See the [CLI guide](CLIGuide.md).

If you encounter issues with authentication:

1. **Login failures with simple authentication**:
   - Verify that the username and password exactly match the values in your `.env` file
   - Check if there are leading or trailing spaces in your credentials
   - Ensure your `.env` file is properly loaded by the application

2. **Session issues**:
   - Check that your `SESSION_SECRET` is set correctly
   - Clear browser cookies and cache if experiencing persistent login issues

3. **OIDC issues**:
   - **Redirect URI mismatch**: Ensure the redirect URI in your provider configuration exactly matches your DocuElevate URL + "/auth"
   - **SSL-related errors**: Make sure your certificates are valid and trusted
   - **Provider connectivity**: Ensure DocuElevate can reach your identity provider

4. **Token validation errors**:
   - Check that the clocks are synchronized between DocuElevate and the identity provider
   - Verify that the signing keys are correctly configured

5. **Debug OpenID information**:
   - For most providers, you can visit the `/.well-known/openid-configuration` endpoint to verify their settings

For more general configuration issues, see the [Configuration Troubleshooting Guide](ConfigurationTroubleshooting.md).

## Social Login

DocuElevate supports social login with Google, Microsoft, Apple, and Dropbox. Social login allows users to authenticate using their existing accounts with these providers, without needing a separate DocuElevate password.

Social login can be used alongside any other authentication method (simple auth, OIDC, local signup). Each social provider is independently configured.

For detailed setup instructions, prerequisites, and provider-specific configuration, see the **[Social Login Setup Guide](SocialLoginSetup.md)**.
