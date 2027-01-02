## 2027-01-02 - A document deleted for good left its upload on the server (#2170)
**Vulnerability:** The worker copied an upload to the archive of originals and never removed the received file. No row named it, so deleting the document for good left a full copy in the work directory. About 6,000 such files were found on a running system.
**Learning:** Whoever copies a file also decides what happens to the source. A file that no row names is invisible to every deletion.
**Prevention:** `app/utils/received_files.py` removes the received file once the original has the same checksum, and `docuelevate received-files` lists old leftovers. `tests/test_received_files.py` looks for any file left in the work directory after a permanent deletion.

## 2027-01-01 - A stored setting became part of a button's script (#2156)
**Vulnerability:** The settings log put the old value of a setting between quotes in an Alpine `@click`. HTML escaping is undone before Alpine reads the attribute, so a value with an apostrophe broke the button, and a crafted value ran as script for the next administrator who clicked it.
**Learning:** `'{{ value }}'` inside `@click`, `x-data` or `onclick` is code, and HTML escaping does not protect code.
**Prevention:** Write `{{ value | tojson | forceescape }}` without quotes of your own. `tests/test_page_buttons_browser.py` clicks the button with such a value.

## 2027-01-01 - Removing a member took their own documents from them (#2113)
**Vulnerability:** Removing somebody from a Tribe deleted only the membership. Owners read their documents inside a current membership, so the person lost their own documents while the other members went on reading them.
**Learning:** When access depends on a membership, ending the membership is a change of access to every document in it, not only to those of others. Three places deleted the row, each on its own.
**Prevention:** `app/utils/tribe_departure.py` is the only way to end a membership: it moves the person's documents to their personal space in the same transaction and records them. The vector index payload now follows the Tribe too. `tests/test_tribe_departure.py` checks it with a second user and a second Tribe.

## 2026-12-29 - Deleting an account left the files of its trashed documents (#2083)
**Vulnerability:** The account deletion collected the files to remove with an ordinary query. Documents in the trash are hidden from those, so their rows went and their files stayed in `WORKDIR` with nobody knowing about them.
**Learning:** A filter that hides rows everywhere also hides them from the code that has to remove everything.
**Prevention:** `account_deletion` asks with `with_trashed`, for the person's own files and for files that others share. `tests/test_kept_originals.py` checks trashed documents and kept originals.

## 2026-12-29 - A mail that stays as proof still holds a deleted attachment (#2083)
**Vulnerability:** (prevented while building) A stored mail may be read by whoever owns all documents from it. Once one of them is deleted for good its owner is no longer known, so the owner of the rest could have read the deleted attachment in the mail.
**Learning:** When a container outlives a part, the access rule must not be computed from the parts that are left.
**Prevention:** `InboundMail.document_deleted` limits such a mail to the person who received it.

## 2026-12-28 - A refused final delete still removed the original mail
**Vulnerability:** `trash.delete_permanently` unlinked the processing history and the original mails of all chosen documents before the savepoint of each document. When one document was refused, it stayed in the trash but its original mail and history were gone. An unexpected error in a batch brought back the rows of documents whose files were already deleted.
**Learning:** Catching an error per document is only safe when everything that belongs to the document is inside the same savepoint, and files can only be deleted for rows whose removal is committed right away.
**Prevention:** Each document is cleaned up in its own savepoint and committed on its own; mail originals are removed after that commit. `tests/test_trash_references.py` refuses a document on purpose and checks its mail, history and references.

## 2026-12-28 - Documents could not be deleted for good on PostgreSQL
**Vulnerability:** A document with a review question, share, link, comment, annotation or twin stayed in the trash for ever: the foreign key refused the delete, "Delete now" answered 500, and one such document would have stopped the whole nightly purge.
**Learning:** The tests ran on SQLite, which does not enforce foreign keys. A delete that works there says nothing about production.
**Prevention:** `trash._release_references` reads every reference without a deletion rule from the models. `tests/test_trash_references.py` runs with enforced foreign keys, on SQLite and on PostgreSQL.

## 2026-12-24 - Files of deleted documents stayed on disk (#1972)
**Vulnerability:** Deleting a document for good removed the database row, but not its original, processed and working file in `WORKDIR`, although the API docs promised it.
**Learning:** "Deleted" has to be checked on disk, not only in the database. Tests looked at the row alone.
**Prevention:** `trash.delete_permanently` removes a document's files together with its row, only inside `WORKDIR` and only when no other document uses them. If a file cannot be removed, the document stays in the trash and the next purge tries again.

## 2026-12-24 - Pushover address in the start-up log (#1915)
**Vulnerability:** At start-up every notification address went through a list of patterns that hide tokens. Pushover (`pover://user@token`) matched none of them and was logged in full, on the API and in the workers. The configuration check logged a wrong address as it was, and Apprise's own warnings quote tokens.
**Learning:** A mask that knows some formats lets every other one through. Log lines from INFO up also reach Sentry as breadcrumbs.
**Prevention:** Log the name of the service, never a masked address. Read addresses inside `silent_apprise_setup()` (`app/utils/log_safety.py`). Test: `TestNotificationAddressesStayOutOfLogs`.

## 2026-12-22 - Dropbox app secret passed through the browser (#1729, CodeQL 356)
**Vulnerability:** The setup page wrote the app secret to `sessionStorage` and posted it back from the callback page, the
admin page rendered the stored secret and refresh token, and the sign-in had no `state`, so a foreign code could be
bound to someone's integration (login CSRF).
**Learning:** A provider added before the server-side OAuth transactions existed was never moved over.
**Prevention:** Start every OAuth sign-in with `store_pending_oauth` and finish it with `consume_pending_oauth`
(`app/utils/oauth_transactions.py`). Pages get booleans such as `app_secret_set`, never the value.
`tests/test_dropbox_oauth.py` checks the pages, a wrong and a reused state and a second user.

## 2026-12-22 - Carve-out handed over letters that were also addressed to the owner (#1142)
**Vulnerability:** The recipient check only knows the people who have a profile. When the owner of the documents had none, a health or bank letter to the owner and one member counted as clearly the member's and was released for delivery without a review.
**Learning:** "Exactly one person found" is only as good as the list of people searched for. A missing profile must not raise the certainty.
**Prevention:** The dry run adds the owner by their account name (`_with_owner` in `app/tasks/carveout.py`). Tests in `tests/test_carveout.py`.

## 2026-12-22 - Tax folder ignored the private flag for older shares
**Vulnerability:** A document shared with somebody and made private later kept showing its title, sender, date and tax entries in that person's tax folder and export. Merged files were public until their proposal was opened, and parts cut out of a private stack started without the private flag.
**Learning:** A query that joins `FileShare` itself does not get the checks of `apply_owner_filter`, and a document made from others starts with the defaults.
**Prevention:** Add `is_private` to every query on `FileShare`. Create files made from other files through `protect_new_file`, before the first commit.

## 2026-12-21 - Keep the parts of a private scan private
**Vulnerability:** Splitting a stack scan placed each part in the owner's Tribe with the default visibility. Parts of a scan marked private became readable for the whole Tribe, and the AI lock of a deleted source was lost.
**Learning:** A document made from another document is a copy of its content and needs the same protection, even though it is a new row.
**Prevention:** `_with_parent_privacy` in `process_document` passes `is_private` and `ai_source_locked` on to parts. New code that derives documents must do the same. Test in `test_split_edit.py`.

## 2026-12-21 - Reset link could run a script (password_reset_form.html)
**Vulnerability:** The reset page put the `token` query parameter into an Alpine `x-data` attribute as `'{{ token }}'`. HTML escaping turns `'` into `&#39;`, the browser turns it back before Alpine evaluates the attribute, so a prepared link could run a script on the page (reflected XSS).
**Learning:** HTML escaping does not protect a value inside JavaScript in an attribute.
**Prevention:** Write values into `x-data`, `x-init` and `@click` with `| tojson | forceescape`, or read them from a `data-` attribute.

## 2026-12-21 - Hide exception text on the error page and escape names in account mails
**Vulnerability:** The 500 page showed the exception text to every visitor, which can hold paths, hosts or SQL. The sign-up, password and username mails put the user name into HTML without escaping.
**Learning:** Error pages and mails are templates too, but they are written once and skipped when pages get reviewed.
**Prevention:** Show exception text only when `DEBUG` is on. Build account mails with `_mail_html()` in `app/utils/local_auth.py` and escape every user-supplied value.

## 2026-12-21 - Escape error text on the document page
**Vulnerability:** `file_detail.html` put `data.detail` and `error.message` into `innerHTML` when a reprocess or retry failed.
**Learning:** Older template literals survive every XSS sweep that looks at one page at a time.
**Prevention:** Search all templates for `${data.detail` and `${error.message` instead of fixing the reported line only.

## 2026-12-21 - Restrict global credential and work-directory routes to administrators
**Vulnerability:** Any signed-in account could open `/dropbox-setup` without an `integration_id` and read the global Dropbox app secret and refresh token, call `/api/google-drive/get-token-info` for a live access token of the global Google Drive, and pass any path in the work directory to `/api/process/`, `/api/processall` and `/api/send_to_*`. The provider test routes were open to every account as well.
**Learning:** `@require_login` only proves that somebody signed in. Routes from the single-user time act on the operator's credentials or on the files of every account, so they became a cross-account leak once several people had accounts.
**Prevention:** Put `dependencies=[Depends(require_admin_when_auth_enabled)]` on every route that uses global credentials or a raw work-directory path. `tests/test_global_credential_routes.py` checks each of them with a normal account.

## 2026-12-21 - Serve PDF.js from our own host and switch off eval
**Vulnerability:** The document pages loaded PDF.js 3.11.174 from a CDN without an integrity check, and that version can run script from a crafted PDF font (CVE-2024-4367).
**Learning:** A library that opens files from outside needs the same attention as the server parsers. Dependabot does not see a version in a script tag.
**Prevention:** Keep PDF.js under `frontend/static/vendor/` and pass `isEvalSupported: false` to every `getDocument` call.

## 2026-12-21 - Keep the mobile sign-in token out of the debug log
**Vulnerability:** The mobile SSO redirect logged the full URL, including the plaintext API token, at debug level.
**Learning:** Debug logs end up in the same log store as everything else.
**Prevention:** Log scheme, host and path of a redirect only, never its query string.

## 2026-12-16 - Require editors for failed document retries
**Vulnerability:** The single and bulk reprocess routes checked visibility alone, allowing a viewer to start processing.
**Learning:** A file visible through a share or Tribe can be read without permission to modify it.
**Prevention:** Check the editor role for every selected record before queueing work. Test both routes with a viewer.

## 2026-06-01 - [Fix XSS in status_dashboard.html]
**Vulnerability:** A Cross-Site Scripting (XSS) vulnerability existed in `frontend/templates/status_dashboard.html` where untrusted configuration settings (`value`), external service messages (`data.message`), and token expirations (`data.token_info.expires_in_human`) were injected directly into the DOM via `.innerHTML` without sanitization.
**Learning:** Even internal or admin-focused dashboards can be vulnerable if they display external or user-configurable data without escaping. Constructing HTML strings dynamically from unvalidated sources is a common vector for DOM-based XSS.
**Prevention:** Always use a sanitization function like `escapeHtml` to escape dangerous characters (`<`, `>`, `&`, `"`, `'`) before assigning dynamic content to `.innerHTML`, or prefer `.textContent` when only plaintext is intended.

## 2026-06-23 - [Fix XSS in file_view.html error handling]
**Vulnerability:** A Cross-Site Scripting (XSS) vulnerability existed in `frontend/templates/file_view.html` where unescaped error messages (`err.message`) from failed fetch requests were directly appended to `.innerHTML`.
**Learning:** Error messages from external or API sources should not be trusted, as they can reflect user-controlled input (like filename or target language). Concatenating `err.message` into raw HTML is a common vector for DOM-based XSS when requests fail.
**Prevention:** Always use a global sanitization function like `escapeHtml` to sanitize error messages before assigning them to `.innerHTML`, or use `.textContent` instead if no HTML formatting is needed.

## 2026-06-25 - [Fix DOM-based XSS in google_drive_callback.html]
**Vulnerability:** A DOM-based Cross-Site Scripting (XSS) vulnerability existed in `frontend/templates/google_drive_callback.html` where `folderName` received from the `google.picker.Document.NAME` API was directly inserted into `innerHTML` without sanitization.
**Learning:** Third-party APIs that return user-controlled data, such as folder or file names from Google Drive Picker, are untrusted and must be sanitized before DOM insertion. Do not trust external data blindly even if it comes from reputable providers.
**Prevention:** Use a sanitization function like `escapeHtml` to escape dangerous characters (`<`, `>`, `&`, `"`, `'`) before assigning dynamic content to `.innerHTML`, or assign text specifically via `.textContent`.

## 2026-06-26 - Fix Path Traversal in Automation Upload Endpoint

**Vulnerability:** The endpoint `/api/automation/actions/upload` relied solely on `os.path.basename()` to sanitize file names. This is insufficient to prevent path traversal since it may not correctly strip OS-specific paths (like Windows paths evaluated on Linux) or certain special characters, allowing malicious users to write files outside the intended upload directory.

**Learning:** Relying solely on `os.path.basename` is an incomplete protection mechanism against path traversal in file uploads.

**Prevention:** Always use a dedicated filename sanitization utility (such as `sanitize_filename` from `app.utils.filename_utils`) to rigorously strip directory components, path separators, and `..` patterns from untrusted input before using it to write files to disk.

## 2026-06-27 - [Fix DOM-based XSS in upload.js]
**Vulnerability:** A DOM-based Cross-Site Scripting (XSS) vulnerability existed in `frontend/static/js/upload.js` because a locally defined `_escapeHtml` function was used to sanitize file names. This local function failed to escape double (`"`) and single (`'`) quotes, which allowed attackers to break out of HTML attributes (e.g., `title="${safeFileName}"`) and execute arbitrary JavaScript during file uploads.
**Learning:** Locally redefining security-critical functions like HTML sanitizers is risky and often leads to incomplete implementations. Even if `<`, `>`, and `&` are escaped, unescaped quotes remain highly dangerous when injected into HTML attributes.
**Prevention:** Always use a single, centrally defined and well-tested global sanitization function (`window.escapeHtml` in this codebase) that properly handles all dangerous characters (`<`, `>`, `&`, `"`, `'`) for any DOM insertion, especially when dealing with attributes.

## 2026-06-27 - [Fix DOM-based XSS by unifying escapeHtml]
**Vulnerability:** A minor functional issue existed in `frontend/static/js/upload.js` because a locally defined `_escapeHtml` function was used to sanitize file names instead of the global `window.escapeHtml`. Although it successfully escaped quotes, `window.escapeHtml` offers unified robust handling across all elements. Also, null inputs may have thrown exceptions in some functions.
**Learning:** Having local duplicates of HTML escaping functions risks maintenance headaches and missing improvements applied to the centralized implementation.
**Prevention:** Use a central `escapeHtml` definition, specifically `window.escapeHtml`, across all vanilla JS files to ensure consistent sanitization.

## 2026-07-07 - [Fix XSS in queue_dashboard.html]
**Vulnerability:** A DOM-based Cross-Site Scripting (XSS) vulnerability existed in `frontend/templates/queue_dashboard.html` due to a locally defined `escapeHtml` function that relied on `document.createElement('div').textContent` and `.innerHTML`. This method fails to escape quotes (both single and double), allowing attackers to break out of HTML attributes (e.g., `title="${escapeHtml(t.args)}"`) and execute arbitrary JavaScript.
**Learning:** Locally redefining security-critical functions like HTML sanitizers is risky. Furthermore, using DOM manipulation (`textContent` to `innerHTML`) for sanitization is insufficient for attribute contexts where quotes must be escaped.
**Prevention:** Rely on a centralized, robust escaping function (such as `window.escapeHtml` in `common.js`) that uses regex to escape all dangerous characters (`<`, `>`, `&`, `"`, `'`). Do not redefine sanitization logic locally within templates.

## 2026-07-08 - [Fix DOM-based XSS by unifying escapeHtml]
**Vulnerability:** A DOM-based Cross-Site Scripting (XSS) vulnerability existed in several templates because they used a locally defined `escapeHtml` function that did not properly escape quotes or fell out of sync with the global standard. This allowed attackers to break out of HTML attributes in contexts like `queue_dashboard.html`.
**Learning:** Locally redefining security-critical functions like HTML sanitizers is risky. They can fail to properly escape attributes or become out-of-date compared to centralized functions.
**Prevention:** Rely on a centralized, robust escaping function (such as `window.escapeHtml` in `common.js`) that uses regex to escape all dangerous characters (`<`, `>`, `&`, `"`, `'`). Do not redefine sanitization logic locally within templates.

## 2026-07-09 - [Fix DOM-based XSS in search.html encodeActionValue]
**Vulnerability:** A DOM-based Cross-Site Scripting (XSS) vulnerability existed in `frontend/templates/search.html` where `encodeActionValue` used `encodeURIComponent` which does not escape single quotes. Since the encoded value was injected into `onclick` attributes enclosed in single quotes, an attacker could break out of the string literal and execute arbitrary JavaScript.
**Learning:** `encodeURIComponent` does not escape single quotes. If you inject its output into HTML attributes delimited by single quotes, it leads to XSS.
**Prevention:** Explicitly escape single quotes after using `encodeURIComponent` by appending `.replace(/'/g, '%27')` when the value will be injected into single-quoted HTML attributes.

## 2026-07-15 - [Fix DOM-based XSS in similarity_dashboard.html]
**Vulnerability:** A DOM-based Cross-Site Scripting (XSS) vulnerability existed in `frontend/templates/similarity_dashboard.html` where `escapeAttr` was locally defined to only replace quotes (`"` and `'`), failing to escape `<` and `>`. Because these values were injected into `innerHTML`, attributes could contain payload that would render improperly, although the attribute context XSS vector via unescaped quotes was somewhat handled, escaping `<` and `>` is critical.
**Learning:** Locally redefining HTML escape functions is dangerous. `escapeAttr` missed critical characters like `<` and `>` leading to potential vulnerabilities.
**Prevention:** Rely on a centralized, robust escaping function (`window.escapeHtml` in `common.js`) that uses regex to escape all dangerous characters (`<`, `>`, `&`, `"`, `'`). Do not redefine sanitization logic locally.

## 2026-07-24 - [Fix DOM-based XSS in onedrive_callback.html]
**Vulnerability:** A DOM-based Cross-Site Scripting (XSS) vulnerability existed in `frontend/templates/onedrive_callback.html` where `tenantId` (derived from URL parameters or session storage) was directly concatenated into an HTML string and injected into the DOM via `.innerHTML`.
**Learning:** Even though `tenantId` is seemingly just a UUID or domain, it is unvalidated input that can be maliciously crafted by an attacker (e.g., via a phishing link containing an injected script). Assigning it directly to `.innerHTML` exposes the page to XSS.
**Prevention:** To prevent DOM-based XSS when displaying user-controlled text in vanilla JavaScript, prefer safe DOM manipulation (e.g., `document.createElement()` and `.textContent`) over string concatenation with `.innerHTML`. Even if global sanitization functions like `escapeHtml` are available, using native `.textContent` prevents XSS inherently by design.

## 2026-08-22 - [Fix DOM-based XSS in status_dashboard.html]
**Vulnerability:** A Cross-Site Scripting (XSS) vulnerability existed in `frontend/templates/status_dashboard.html` where unescaped external API data (`data.message` and `data.token_info.expires_in_human`) was directly concatenated and injected into the DOM via `.innerHTML`.
**Learning:** Even if some variables in a string are wrapped in `escapeHtml()`, assigning the final concatenated string to `.innerHTML` can still be vulnerable if any part of the string contains untrusted data or if the structure allows escaping boundaries. It is safer to use native DOM methods.
**Prevention:** Always use safe DOM manipulation techniques like `document.createElement()`, `document.createTextNode()`, and `.textContent` instead of `.innerHTML` when handling untrusted data, even if it comes from an internal API.

## 2026-11-28 - [Fix admin guards bypassing session revocation, refuse the published demo SESSION_SECRET]
**Vulnerability:** About ten admin API dependencies and five admin views authorized requests by reading `request.session["user"]["is_admin"]` directly. That trusts the signed cookie alone and skips the server-side session check in `get_current_user()`, so revoked sessions and demoted admins kept admin access until the cookie expired (30 days by default). Separately, `.env.demo` shipped a concrete `SESSION_SECRET` and the README quickstart copies that file to `.env`. Anyone with the public key could forge an admin cookie, and that cookie passed those guards.
**Learning:** A signed session cookie proves who issued it, not that the session is still valid. Every authorization decision has to go through the central helper that checks revocation. Example config files must never contain real-looking secrets, because people deploy them unchanged.
**Prevention:** Use `app.auth.require_admin` / `get_admin_user` (or `get_current_user`) for every admin check, and never `request.session.get("user")`. `PUBLICLY_KNOWN_SESSION_SECRETS` in `app/config.py` stops the known value from being used as the active key; it is still accepted as `SESSION_SECRET_PREVIOUS` so operators can rotate away from it.

## 2026-11-30 - [Stripe webhook fails closed without STRIPE_WEBHOOK_SECRET]
**Vulnerability:** `POST /api/billing/webhook` verified the Stripe signature only when `STRIPE_WEBHOOK_SECRET` was set. Without it, the handler logged a warning and built the event from the raw request body, so anyone who could reach the endpoint could send forged `checkout.session.completed` or `customer.subscription.*` events and change any user's subscription tier.
**Learning:** A "warn and continue" fallback on a public endpoint is the same as no check at all, because the warning is only seen after the damage.
**Prevention:** Public endpoints that rely on a verifying secret reject requests (503) while the secret is unset. Never parse an unverified payload as a trusted event.

## 2026-11-30 - [Auth endpoints throttled, SSRF checks for user integrations]
**Vulnerability:** (1) Rate limiting was configured but never applied: `slowapi` was set up in `app/main.py`, yet no endpoint carried a limit and no middleware enforced the default, so login, signup and password-reset endpoints accepted unlimited attempts. (2) User integrations (WebDAV, Nextcloud, S3 endpoint, FTP, SFTP, SMTP, Paperless) and WebDAV/Nextcloud/S3 watch folders could point at private or internal hosts. Only the "test connection" buttons checked this, so saving such a config and letting the worker connect reached internal services (SSRF). IMAP accounts were checked when polling but not when saved.
**Learning:** A limiter object on `app.state` does nothing until a route uses it; check that a control actually fires, not that it is configured. An SSRF check in a "test" endpoint does not protect the code path that really connects.
**Prevention:** Auth endpoints depend on `require_auth_rate_limit` (or call `check_auth_rate_limit`), keyed by client IP and path. Every user-supplied integration host goes through `app.utils.network.find_blocked_integration_host` both when saved and right before the worker connects; operators can allow specific internal hosts with `INTEGRATION_ALLOWED_PRIVATE_HOSTS`.

## 2026-12-05 - [Patch mobile tooling dependencies within Expo SDK 54]
**Vulnerability:** Advisory ranges covered locked copies of brace-expansion, js-yaml, postcss, tar and undici in the mobile dependency graph. The registry audit also identified advisories for cross-spawn (including the Windows-only CVE-2026-137199), node-forge, terser and ws.
**Learning:** A single package can appear at several lockfile paths and require different patched versions. Tar 7.5.24 fixes CVE-2026-140242, while five other tar alerts require 8.0.0 or removal of tar from the dependency graph.
**Prevention:** Compare every locked version with its advisory range and rerun clean-install, lint and type checks after regenerating the lockfile. Track SDK-level dependency changes through a coordinated Expo upgrade.

## 2026-12-07 - [Update glob and minimatch in mobile tooling]

- **Vulnerability.** The mobile tooling resolved `glob` and `minimatch` versions affected by CVE-2026-137196 and CVE-2026-118764.
- **Learning.** Expo and React Native request different generations of `glob`. Expo's modern callers and the TypeScript tooling can use the patched releases within SDK 54.
- **Prevention.** Check every locked copy against the current advisory ranges. Verify clean installation on the pinned Node version and export iOS and Android bundles after changing the overrides.

## 2026-12-08 - [Remove the affected image-size dependency from mobile tooling]

- **Vulnerability.** The mobile lockfile contained `image-size` 1.2.1 through Metro's asset tooling.
- **Learning.** Metro 0.83.8 removes the dependency within the Expo SDK 54 bundler series.
- **Prevention.** Keep Metro's packages aligned on the same patch release, confirm the affected package is absent from the lockfile, and test asset bundling for both mobile platforms.

## 2026-12-10 - [Move mobile tooling to Expo SDK 55 to remove tar]

- **Vulnerability.** Expo SDK 54's CLI required `tar` 7.x, while the remaining advisories require removing `tar` rather than forcing incompatible tar 8 APIs into the SDK 54 CLI.
- **Learning.** SDK 55 removes `tar` and introduces Zod through Expo CLI. The Expo CLI 55.0.37 override uses patched Zod 4.6.7. The published CLI's plugin metadata, output and MCP command schemas pass validation with this version.
- **Prevention.** Keep Expo, React Native, native modules, Metro, Node and the EAS Xcode image on the SDK's supported versions. Audit the regenerated lockfile for both remaining and newly introduced advisories. Declare the SDK-matched Babel preset directly because the app's Babel configuration resolves it by name.

## 2026-12-20 - Patch the Sentry CLI's HTTP client in mobile builds (#1498)

- **Vulnerability.** The mobile override pinned Undici 6.29.1, which has four [Snyk advisories](https://security.snyk.io/package/npm/undici/6.29.1).
- **Learning.** Adding the Sentry CLI activated that previously unused override in the build toolchain.
- **Prevention.** Pin Undici 6.29.2 and check the resolved dependency tree and Snyk results when adding build tools.

## 2026-12-15 - [Scope the home page statistics to the signed-in user]

- **Vulnerability.** In multi-user mode the home page counted all `FileRecord` rows without an owner filter and showed the instance totals (all files, files with OCR, today, this month) to every signed-in user. The admin decision for the platform row read `request.session["user"]` directly.
- **Learning.** Aggregate counts are tenant data too. A dashboard number that is harmless on a single-user install tells every customer of a hosted instance how much the others upload.
- **Prevention.** Counts on `FileRecord` go through `apply_owner_filter()` like any other query. Instance-wide numbers are computed only for administrators resolved through `get_admin_user()`, and are passed to the template under a separate name (`platform_stats`).

## 2026-12-15 - [Require an administrator for queue statistics]

- **Vulnerability.** `GET /api/queue/stats` and `GET /api/queue/pending-count` had no authentication dependency. Anyone who could reach the instance could read queue lengths, the names and arguments of running tasks, and the file names of documents in processing, across all accounts.
- **Learning.** The dashboard page `/admin/queue` was protected, but the API it loads its data from was not. Protecting the HTML route says nothing about the JSON route behind it.
- **Prevention.** Every router under `app/api/` declares its access on the route (`require_admin`, an owner dependency, or an explicit public marker). Queue internals need an administrator; the pending count needs a signed-in user. Tests call both endpoints anonymously with authentication enabled.

## 2026-12-15 - [Serve the database wizard page to administrators only]

- **Vulnerability.** `GET /database-wizard` rendered for anonymous visitors and included the masked database URL, which still shows the database host, name and user.
- **Learning.** The wizard's API routes each checked for an administrator, the page that embeds server-side values did not. A masked secret is still configuration detail.
- **Prevention.** A page that renders configuration values checks `get_admin_user()` before building its context. An anonymous sweep over all GET routes with authentication enabled lists what answers 200; anything outside the public pages and health probes is a finding.

## 2026-12-15 - [Serve the plan designer and Stripe wizard pages to administrators only]

- **Vulnerability.** `/admin/plans` and `/admin/stripe-wizard` only required a login. Their APIs were admin-only, so nothing could be changed, but every signed-in user could open the admin pages.
- **Learning.** A path under `/admin` does not protect itself, and a test that expects 200 without an administrator had fixed the gap in place.
- **Prevention.** Every page in the admin frame is covered by one parametrised test (`tests/test_admin_layout_pages.py`) that expects the sidebar for an administrator and a redirect for everyone else. A new admin page is added to that list.

## 2026-12-15 - [Per-account switch for AI processing]

- **Vulnerability.** Document text of every account went to the AI provider (metadata, translation, AI checks, embeddings), and admin batch runs such as the split dry run could send page text of several accounts to an external model without any per-account choice.
- **Learning.** AI calls are spread over many tasks and helpers. An explicit check at each call site misses new ones, and a global flag cannot express one account's choice.
- **Prevention.** `UserProfile.ai_processing_enabled` (NULL = `AI_PROCESSING_DEFAULT_ENABLED`). Tasks skip AI steps for accounts with AI off, and a Celery `task_prerun` guard blocks every AI chat call, embedding call and cloud OCR call in tasks whose `file_id`/`owner_id` belongs to such an account. Lookups fail closed. Batch jobs over several owners (split dry run, embedding backfill, knowledge research) check each file's owner. New AI call sites must go through `get_ai_provider()`, `generate_embeddings()` or call `ensure_ai_allowed()`.

## 2026-12-15 - [Own AI key per account]

- **Vulnerability.** Not a fix but a new credential store: accounts can now save their own OpenAI or Anthropic key, which the workers use for that account's AI calls.
- **Learning.** A per-account key travels through Celery workers that run many accounts' tasks in one process. A context variable that is only set when an owner is found would leak one account's key into the next task.
- **Prevention.** Keys are stored only when `encrypt_value` really encrypts (`enc:` prefix), are never returned (only `…1234`) and never logged. Only providers with a fixed public endpoint are allowed (no user-supplied base URL, so no SSRF). The Celery guard sets the task's owner on every task (also to `None`) and resets it after the task.

## 2026-12-15 - [Per-source switch for AI processing]

- **Vulnerability.** A shared intake (for example a household scanner that feeds one person's account) could send other people's mail to the AI provider, because the AI switch only followed the account that owns the file.
- **Learning.** Who a document is about is not always who ingested it. The source is the earliest reliable signal before any recipient detection runs.
- **Prevention.** Source integrations accept `"ai_processing": false` (validated as boolean). `ai_enabled_for_file`, `ai_enabled_file_condition` and the Celery guard (tasks with `source_integration_id` or `file_id`) also check the file's source. Unreadable source configs fail closed.

## 2026-12-15 - [Tribe-level AI settings and Tribe sources]

- **Vulnerability.** Not a fix but new controls: a Tribe admin can set the AI default for members and the AI rule for the Tribe's shared sources, and a source can be bound to a Tribe.
- **Learning.** Binding a source to a Tribe changes whose consent governs its documents. Letting any member (or anyone who guesses a Tribe ID) do that would let them override other people's AI choices, and settings must never leak across Tribes.
- **Prevention.** Only an admin of the Tribe can bind a source to it (checked on save); settings endpoints require membership (404 for others) and admin rights to change. `ai_enabled_file_condition` mirrors `ai_enabled_for_file` exactly (parity test over all combinations), and lookups fail closed.

## 2026-12-15 - [Deleting a source dropped its AI block]

- **Vulnerability.** The per-source AI switch (#1428) was read from the live source config. `files.source_integration_id` is `ON DELETE SET NULL`, so deleting a source turned its files into "no source" files, and queued work or retries could send them to AI or cloud OCR if the owner allowed AI. Found by an external review on 2026-12-15; no data flow observed.
- **Learning.** A restriction that lives on a referenced row disappears with that row. Decisions that keep data away from third parties must survive deletes of what they were derived from.
- **Prevention.** `files.ai_source_locked` (migration 083). Before a source is deleted, `lock_files_of_source` marks its files when the source blocks AI (own switch or Tribe policy), in the same transaction, failing closed when the decision cannot be read. Locked files are blocked in `ai_enabled_for_file`, `ai_enabled_file_condition` and the split check. Test: queue, delete source (real FK), fresh session, retry: no AI or OCR call.

## 2026-12-15 - [AI key per Tribe]

- **Vulnerability.** Not a fix but a new stored credential: a Tribe can hold an AI key that its members' AI calls use.
- **Learning.** A key for the instance's own AI endpoint can point at any route the gateway offers, so a Tribe admin must not be able to set it; keys must never leak across Tribes or back to the browser.
- **Prevention.** `instance` keys only by instance admins (Tribe admins can neither overwrite nor remove them); provider keys only by Tribe admins, only for offered providers/models, fixed public endpoints. A file's Tribe key is only used when the owner is a member of that Tribe. Keys are encrypted, responses carry a hint only, and an undecryptable key raises instead of falling back.

## 2026-12-16 - Delivery retries

- **Vulnerability.** A read-only viewer could request an upload through the subtask endpoint. Concurrent bulk requests could also queue a failed delivery twice.
- **Learning.** A file visible through a share may be read-only. Another request may claim a failed delivery between selection and dispatch.
- **Prevention.** Check editor permission on every retry path and claim eligible steps before publication. In multi-user mode require the stored file path and keep global Notion unavailable. Apply strict routing to retries as well as initial uploads. Suppress replay if page creation is uncertain.

## 2026-12-15 - [Operator page for shared Tribes]

- **Vulnerability.** Not a fix but a new privileged path: the instance admin can add accounts to a shared Tribe without an invitation.
- **Learning.** Membership decides who sees shared documents, so a direct add must stay with the operator and be traceable, and must never touch personal Tribes or the intake quarantine.
- **Prevention.** `/api/admin/tribes` uses `require_admin` (through `get_current_user`); only known accounts can be added; personal Tribes and the quarantine answer 404; the last Tribe admin cannot be removed; every change is written to the audit log (`tribe.create`, `tribe.member_add`, `tribe.member_remove`). The `/tribe` page only renders for admins of that Tribe and uses the existing Tribe-scoped API.

## 2026-12-16 - File summary processing and retry controls

- **Vulnerability.** A viewer could submit processing or delivery retries directly to the single-file API.
- **Learning.** Visibility in a Tribe or a named share can grant read access without editing rights.
- **Prevention.** Require the editor role on the scoped record for processing, forced cloud OCR and subtask retries. Verify viewers get 404 even when submitting requests directly.

## 2026-12-16 - [Database outage logged users out]

- **Vulnerability.** Not a hole but an availability failure of a security control: when the server-side session check could not reach the database (connections exhausted by a burst of page-thumbnail requests, each holding a lifecycle-lock connection), `get_current_user` cleared the session cookie, so every user was logged out by a short outage.
- **Learning.** Fail closed means denying the request, not destroying the credential. Revocation still holds as long as every request is validated again.
- **Prevention.** On a validation error the request is denied (`None`) and the cookie is kept; an invalid or revoked session is still cleared. The split-review page loads at most three thumbnails at a time and only when visible, thumbnails are cached on disk, and the endpoint releases its database session before rendering.

## 2026-12-16 - Metadata API translation paths

- **Vulnerability.** CodeQL flagged a path from request language preferences to translation filenames in the new metadata endpoints. Existing membership checks already restricted accepted languages.
- **Learning.** A validated input can still carry request data into a filesystem operation.
- **Prevention.** Look up the preference in the supported language catalog and use the catalog's own code or the default. Tests cover a valid preference and an unsupported path.

## 2026-12-16 - OCR repair history in metadata

- **Vulnerability.** A correction response and a queued refile could include the original OCR text and internal repair state.
- **Learning.** Manual editing and refiling read the same stored metadata as the repair worker.
- **Prevention.** Filter both outgoing payloads. Before a retry reuses repaired input, verify ownership and the versions of the source and temporary PDF.

## 2026-12-16 - File filters and OCR history

- **Vulnerability.** A user with a shared document could infer words from its archived text by filtering the file list by tag.
- **Learning.** Searching the entire metadata column also searches private fields omitted from the response.
- **Prevention.** Both file lists search only the tags field. Regression tests exercise a viewer, a malformed row and an unshared document.
## 2026-12-16 - Review queue ownership

- **Vulnerability.** A named document editor could close an item in another user's personal review queue through the single-item endpoint.
- **Learning.** A shared document can grant editing rights while its review stays in the owner's work list.
- **Prevention.** Limit both single and bulk resolutions to the same owned documents as the list. Test a shared editor and an unknown review ID alongside normal metadata corrections.

## 2026-12-16 - Newly readable private content

- **Vulnerability.** A repaired text layer can reveal a keyword that should make a shared file private. Backlog repairs bypass the normal metadata embedding step.
- **Learning.** Privacy rules must run when the new text becomes readable, including when later extraction fails.
- **Prevention.** Check the owner's existing rules and revoke affected links in the repair transaction. Refresh derived visibility after commit and respect manual overrides.

## 2026-12-16 - [Editor-selected metadata quality]

- **Vulnerability.** A stored level, a replayed message or a stale batch snapshot could authorize a more expensive provider call. Gateway errors can also expose internal routes.
- **Learning.** Some Celery retries deliberately retain their retry counter. A batch commit releases locks on other documents.
- **Prevention.** Check editor access, consent and the adjacent level for each document at dispatch. Recheck the stored key on the worker, clear the choice on retries, and redact provider details from terminal user messages. Keep the alias map server-side.

## 2026-12-16 - One-time PDF unlocking

- **Vulnerability.** A password submitted to unlock a document could be reflected in a validation error, passed to a worker or retried across accounts. Removing a protected file by name alone could also destroy an unrelated original.
- **Learning.** Input validation can echo entire invalid objects. A successful decryption does not prove that the broker accepted a job or that the filed copy was completed.
- **Prevention.** Validate the JSON separately with redacted input errors. Require editor access, check ownership for batches and limit each owner to 100 attempts per 5 minutes, including individual batch entries. Pass only the durable copy and document identifiers to the worker. Commit the new file reference before queuing. Verify the current processed output, both file hashes, work-directory paths and legal hold before removing a protected sibling. Tests cover partial batches, credential redaction, write and broker failures, and interrupted or stale finalization.

## 2026-12-16 - Saved PDF passwords

- **Vulnerability.** A reusable secret could leak through validation, task arguments or parser diagnostics. A shared file could expose another account's password labels or let an editor select that account's credentials.
- **Learning.** The general encryption helper can return its input. Document access alone does not grant access to personal credentials. Processing logs can also be promoted to visible steps.
- **Prevention.** Refuse plaintext fallback, scope every entry to its owner and return only explicit public fields. Include ciphertext in key rotation and remove entries during account deletion. Validate bodies without reflecting errors. Keep labels and attempts out of shared views and step backfills. Send saved sets through a private pipe, count manual requests once per document, kill a stalled check at the common deadline and retain the encrypted source until successful processing. Require account opt-in for automatic saving. Save only after successful owner unlocks, never on a shared editor’s behalf. Prevent SQLite from reusing deleted password IDs, serialize per-account changes and capture the public response before commit. Remove private password logs before a document is detached or reassigned. Show only allowlisted protection properties on the owner’s file page. Never retain the PDF encryption dictionary or key material.

## 2026-12-19 - Paperless destination address was not checked when saved from the form
**Vulnerability:** The destination form stores a Paperless address as `url`, but the host check
(`_INTEGRATION_HOST_KEYS`) and the upload both read `host`. An integration saved from the form skipped the
private-address check, and the upload failed with "missing host".
**Learning:** A check keyed by field name silently passes when the form and the backend name the field differently.
**Prevention:** `PAPERLESS` now lists both `host` and `url`, and the upload accepts either. A test sends a metadata
address through both keys.

## 2026-12-20 - Restrict OCR scan archives to their document owner

**Vulnerability:** A scan archive contains the full document. A shared file role or a stale database pointer could
otherwise expose a copy belonging to a different account.
**Learning:** A file that appears in search can be shared read-only. Visibility alone is insufficient to serve a scan.
**Prevention:** Verify the owner and working copy before capture and publication. Check the owner again on download,
require a regular file bound to this owner and document under the archive directory, and reject links. Return the same
404 for a missing archive and a denied request. Validation output and OCR text stay out of archive logs.
Before optional AI correction, verify the same working copy, owner and current consent again. Treat the response
as untrusted, accept only bounded aligned edits and discard provider errors without logging document content.

## 2026-12-19 - Calendar feed is a public endpoint with a secret URL (#1526)
**Vulnerability:** Calendar apps cannot log in, so `GET /calendar/{token}.ics` has no session. Anyone with the URL reads
the owner's open due dates; a leaked URL (access log, proxy log, browser history) would expose them.
**Learning:** A secret in a path ends up in every log line unless it is masked, and a stored plain token turns a
database read into access to every feed.
**Prevention:** The token is 32 random bytes, stored only as a SHA-256 hash, one per owner; a new link replaces the
old one and "switch off" deletes it. The feed carries label, amount, correspondent and a login-protected document
link, never document text, IBAN, evidence or file names, and only for the owner's own documents. Every failure is a
bare 404, requests are limited to 60 per hour and client address, and the path is masked in the audit log and in the
`uvicorn.access` log (`app/utils/log_masking.py`). The response is `no-store`. Reverse proxies in front of the
instance still log the URL; operators should mask `/calendar/*.ics` there too.

## 2026-12-20 - Routing split documents by QR separator sheet (#1654)
**Vulnerability:** Restoring recipient routing could let an unrelated sheet redirect a scan or expose
internal routing data in a split proposal.
**Learning:** A QR code identifies a sheet. The database determines the authorized recipients when a
worker applies it. A scanner can also supply malformed payloads.
**Prevention:** Pass only supported sheet IDs. Check the actual owner, tenant, Tribe intake and
current memberships before routing. Keep the existing private document delivery checks. Omit the
worker outbox and sheet map from API responses. Redact task arguments and error details from external
failure alerts for recipient handoffs. Test real QR decoding and the worker handoff together.

## 2026-12-19 - Tax folder export: ZIP of sensitive documents with a public download link (#1530)
**Vulnerability:** The tax folder gathers health, donation and income documents into one ZIP, and the tax adviser
gets a link that needs no login. A leaked link or a crafted file name inside the ZIP would be serious.
**Learning:** `SharedLink` belongs to a single document, so the ZIP could not reuse it without becoming a fake
document in every list. A ZIP builder that trusts stored paths or names can read files outside the work directory or
write `../` entries.
**Prevention:** The ZIP is a `tax_exports` row owned by one user. The download token is 32 random bytes stored only as
a SHA-256 hash, valid for at most 24 hours and never longer than the file; the file and the row are deleted hourly
once past that. Only files that resolve inside the work directory are read, every name in the ZIP goes through
`sanitize_filename`, and CSV cells that start with a formula character get a leading quote. The folder shows only
items on the user's own documents and documents shared with them, so a Tribe admin has no extra view. Failures on the
public route are a bare 404, requests are rate limited, and `/tax-export/<token>` is masked in the audit and access
logs. Reverse proxies in front of the instance should mask that path too.

## 2026-12-20 - Multiple sign-ins in single-user mode (#1592)
**Vulnerability:** Anyone who signs in can see all documents when owner filtering is off.
**Learning:** A saved database setting can override the environment. Session subject IDs and audit
usernames can differ for one person, and revoked sessions still establish a prior login.
**Prevention:** Check the effective mode after settings load and on the admin status page. Check
retained sessions and successful login events separately, and check membership within each Tribe.
Warn without disclosing identities. Test that document lists and totals stay isolated across Tribes
in multi-user mode. Operators should verify document ownership before changing the setting.

## 2026-12-20 - Unclaimed document access across Tribes (#1592)
**Vulnerability:** With unowned visibility enabled, a direct role check could grant viewer access to
an unclaimed document in another Tribe of the same tenant even when the document list hid it.
**Learning:** Tenant membership alone cannot establish access to a Tribe's unclaimed documents.
**Prevention:** Require the same Tribe or an explicit same-tenant share for non-private documents.
Compare list visibility and file roles with unowned visibility both enabled and disabled.

## 2026-12-20 - Watch Folder connection checks (#1045)
**Vulnerability:** Saved Watch Folder tests could dispatch to unrelated destination testers. FTP and SFTP
Watch Folder hosts were absent from the shared host checks, and bare IPv6 addresses could lose their hostname.
**Learning:** A folder check must stay bound to the owner's provider and endpoint even when the form changes.
**Prevention:** Allow only known Watch Folder checks, validate hosts on save and before connecting, and keep
stored credentials server-side. Test private IPv4 and IPv6 hosts, changed endpoints and a second owner.

## 2026-12-21 - IBAN of payment facts shown to Tribe members (#1527)
**Vulnerability:** `GET /api/files/{id}/facts` decrypted the stored IBAN of a payment fact for everyone with
viewer access to the document, so other Tribe members of a shared bill saw the owner's bank details.
**Learning:** Viewer access to a document is not consent to read the encrypted fields it produced.
**Prevention:** Decrypt the IBAN only for the document's owner (`fact_to_dict(owner_view=...)`); the payment
dialog endpoint answers `404` to everyone else. Tested with a Tribe admin who can see the document.
## 2026-12-21 - Members could redirect a destination that uses an admin's cloud account (#1596)
**Vulnerability:** A destination set up for a Tribe member with the admin's Dropbox credentials belonged to
the member, who could change its folder (or swap credentials) and so write into any folder of the admin's
Dropbox. The saved-connection test could also probe other folders with the stored grant.
**Learning:** Owning an integration row is not the same as owning the account its credentials open.
**Prevention:** `UserIntegration.credentials_owner_id` records the lender. Changes to location config keys,
credentials, OAuth re-sign-in and stored-credential tests are refused (403) unless the caller is the lender
or an admin of a Tribe both share (`app/utils/borrowed_credentials.py`). Tests in `test_borrowed_credentials.py`.
## 2026-12-21 - API tokens could do everything their owner can (#1580)
**Vulnerability:** An API token handed to an external agent (MCP, harness plugin) carried the owner's full
rights: it could delete documents, confirm tax items, change settings or mint further tokens.
**Learning:** A credential given to software needs its own, smaller set of rights than the person behind it.
**Prevention:** `ApiToken.scopes` (default `["*"]` for old tokens). `_resolve_bearer_user` checks every bearer
request against `app/utils/token_scopes.py` (`ROUTE_SCOPES`); routes not listed are denied for limited tokens
(default deny), unreadable stored scopes fail closed. Limited tokens need an expiry of at most 365 days,
cannot use the token API and only propose tax items. Tests in `test_token_scopes.py`.

## 2026-12-21 - Agents got the same contents for every kind of document (#1577)
**Vulnerability:** A limited API token, an MCP connection or a companion file treated a therapy bill like an electricity bill. Whoever allowed "contents" released every document.
**Learning:** A scope says what an agent may do, not which documents are too sensitive for it. Each way out (REST, MCP, files in the cloud) had its own idea of what is harmless.
**Prevention:** `files.protection_level` with one view for agents, `app.utils.protection.agent_view`. D2 and unclassified documents give header data only unless `read_sensitive` was granted, level E gives nothing. REST routes that return contents call `require_content`; `apply_owner_filter` hides level E from limited tokens. AI and rules only raise a level, only the owner lowers it. Tests in `test_protection.py`.

## 2026-12-22 - Embedded PDF mistaken for the uploaded document (#1703)
**Vulnerability:** PDF recovery tools could pick a PDF embedded in a mislabelled ZIP archive or XML file
and process that document on its own.
**Learning:** A PDF header near the start of an upload can belong to a nested file.
**Prevention:** Identify the outer format before page counting, repair, fallback extraction and forced OCR.
Reject archives without unpacking them. Test with an uncompressed PDF inside a ZIP and XML containing a PDF header.

## 2026-12-22 - Paperless name lookup and DNS errors (#1735)
**Vulnerability:** A failed DNS check logged the user-supplied hostname, which could identify a private destination.
**Learning:** The address checker logs failures before the caller can handle them.
**Prevention:** Keep blocking unresolved hosts and record only the exception type. A mocked DNS failure in
`test_paperless_known_names.py` checks that the destination and error details stay out of logs.

## 2026-12-22 - Kept mobile session must stay with its server
**Vulnerability:** The app no longer deletes its token when the server is unreachable at start. Without a further check,
choosing another server afterwards and leaving the sign-in would have sent the old token to the new server.
**Learning:** A token that outlives a failed start needs the same server binding as an active session. Uploads on a
locked phone also need the token, so it is now readable after the first unlock instead of only while unlocked.
**Prevention:** `forgetOtherServer` in `AuthContext.tsx` deletes token and owner before the server address changes.

## 2026-12-22 - Rejected request bodies echo secrets (#1633)
**Vulnerability:** FastAPI's 422 answer repeats the rejected input. For the new bank routes that could be the whole body
with the banking PIN. Found by a test before release.
**Learning:** `SecretStr` protects a value only after validation succeeded.
**Prevention:** Routes that take a secret use a route class that drops `input` from validation errors
(`_NoEchoRoute` in `app/api/bank_connections.py`).

## 2026-12-22 - Research answers told admins how many private documents match (#1147)
**Vulnerability:** For an instance admin the full-text part of a research question searched the whole index. The hits were
filtered afterwards, but the reported number of matches also counted private documents of other people.
**Learning:** A count is content too, and a branch on `session["user"]["is_admin"]` widens access without going through
`apply_owner_filter`.
**Prevention:** Pass the accessible ids to the search service for every account in multi-user mode.
`tests/test_privacy_live_e2e.py` checks the search surfaces with real Meilisearch and Qdrant and an admin as the other person.

## 2026-12-22 - First login for a profile that already holds documents (#1593, #1594)
**Vulnerability:** An invitation link is shown to the Tribe admin as well as mailed. If any holder of the link could
connect a login to an existing profile, a Tribe admin could open the documents of that profile. Accepting only a
matching address does not help either: some providers let people set an unverified address.
**Learning:** Two people know the same link, but only one of them reads the mailbox.
**Prevention:** The mailed link carries an extra HMAC (`mail_proof`) that the API never returns. Only with it a sign-in
is connected (`connect_login`), only after the person chose the provider on the invitation page, only for a profile that
never had a login, and only for a provider account without own data. The token moves from the address into the session
and is masked in access logs. Tests in `test_tribe_invite_page.py`.

## 2026-12-22 - A QR code could be claimed twice at the same moment (#1626)
**Vulnerability:** `claim_qr_challenge` read `is_claimed` and set it later. Two phones that scanned in the same moment
could both get a token.
**Learning:** "Mark as used first" protects only when reading and marking are one statement.
**Prevention:** The claim is one conditional UPDATE; whoever changes no row gets nothing.

## 2026-12-22 - A Tribe admin signs a phone in as a member (#1626)
**Vulnerability:** By design an admin gets a token for another person. With a normal token that would include settings,
new tokens and deleting the account, and the member would never learn of it.
**Learning:** Acting for someone needs its own, smaller right, checked again at the moment of use.
**Prevention:** Only for members without any login; scope `app` (`APP_ROUTES`, everything else refused, not selectable
for own tokens); the right is checked when the code is created and when it is claimed; audit entries name both people;
the member gets a mail; documents of protection level E stay hidden. Tests in `test_member_app_login.py`.

## 2026-12-22 - App sign-in with only a mailed code (#1595)
**Vulnerability:** A mailbox as the only factor, and a link that opens an app can be caught by another app that
registers the same scheme.
**Learning:** The app's own browser window already is a safe way back. A code typed there needs no link into the app.
**Prevention:** Codes are stored as keyed hashes, work once for 30 minutes and only inside the app's sign-in window,
attempts are rate limited, and the answer to "send me a new code" never tells whether an address was invited. The
token has the limited scope `app`, the browser gets no session, and the notice mail can disconnect the phone.

## 2026-12-22 - Pages ran a floating script version from a CDN
**Vulnerability:** Every page, including sign-in, loaded `alpinejs@3.x.x` from a CDN without an integrity hash. Whoever controls that package or CDN could run code in a signed-in session. Each page view also told the CDN the visitor's IP address, and an installation without internet had no icons and no working menus.
**Learning:** A version range in a CDN address cannot have an integrity hash, so it is never checked.
**Prevention:** Scripts, styles and fonts live in `frontend/static/vendor/<name>/<version>/`. `tests/test_no_third_party_assets.py` fails when a template loads something from another host.

## 2026-12-23 - Confirming an SFTP server in the app (#1812)
**Vulnerability:** An unknown SFTP server could only be trusted through a file on the command line, which invites people to
switch the check off. The delivery also offered the SSH agent and the key files of the worker to whatever host a user entered.
**Learning:** Trust on first use is safe only when a person sees the fingerprint and says yes, and when the yes is tied to one
address and port.
**Prevention:** `app/utils/sftp_client.py` is the only way to sign in to a person's SFTP destination. It checks the key before
it sends credentials, refuses unknown and changed keys, never uses local keys, and does not let a user overrule the operator's
`known_hosts` file. The test sends a stored password only to the address it was saved for. Tests in
`test_file_server_connection.py`.

## 2026-12-23 - Answering a question from a link without signing in (#1586)
**Vulnerability:** By design a link acts for a person who is not signed in. Mail programs open links on their own,
links end up in logs and forwarded mails, and an ordinary CSRF token would need a session.
**Learning:** A right that travels in a link must be as small as possible and checked again at the moment of use.
**Prevention:** One link is one person, one question, one answer, 14 days. Only the hash is stored, opening never changes
anything, the claim is one conditional UPDATE, and `can_answer`, blocked accounts and deletion are checked again. The CSRF
token is derived from the secret, so `/a/` is exempt from the session middleware and creates no cookie. Every unusable
link gets the same page, the secret is masked in access and audit logs, and sensitive documents are not named. Tests in
`test_answer_links.py`.

## 2026-12-23 - Links in the daily mail (#1587)
**Vulnerability:** By design the daily mail carries rights: one answer link per question and a link that switches the mail
off. It also travels through mail servers, so its content is readable by others.
**Learning:** A mail must not say more than its reader could lose, and a link for one purpose must not serve another.
**Prevention:** Private documents and those from level D1 on are only counted and get no answer link. Recipients come from
`visible_items`, so nobody gets a question they may not answer. The stop link is an HMAC over the plan's id, can only switch
the mail off, needs a click and the page's CSRF token, and is masked in logs like every `/a/` path. A push holds counts only.
Tests in `test_attention_digest.py`.

## 2026-12-24 - Emergency sign-in for the operator (#1827)
**Vulnerability:** By design a password now exists that gives admin rights without single sign-on.
**Learning:** An emergency entrance must not be usable by anybody who could not get in anyway. A prepared emergency account
would be a permanent password; a row in the database would end up in every backup.
**Prevention:** Only `docuelevate emergency-login`, run in a shell of the application, creates the password. It works once for
15 minutes and one named admin. Redis holds a keyed hash signed with `SESSION_SECRET`, so write access to Redis is not enough.
The claim is one DELETE, the account is checked again, the session ends after 8 hours and no app token is issued. Without an
audit record there is neither a password nor a sign-in. Tests in `test_emergency_login.py`.

## 2026-12-23 - Answering from the calendar and from other tools (#1589)
**Vulnerability:** By design the calendar feed, so far read-only, now carries one link per date that ticks it off without
a sign-in, and questions leave DocuElevate in webhooks.
**Learning:** A link that is rebuilt on every fetch must not leave a stored right behind each time, and it must end when
the person withdraws the feed.
**Prevention:** Calendar links are an HMAC over the feed's secret hash and one date. They can only mark that date done,
need a click and the page's CSRF token, check owner, blocked accounts and deletion again, and end with the feed. Events
are sent after the commit only, without document text, and do not name sensitive documents. The scope
`questions:answer` opens one route, and a token that may ask questions cannot answer those of assistants. Tests in
`test_attention_events.py`.

## 2026-12-24 - AI for shared intakes follows the recipients (#1431)
**Vulnerability:** Whether a document of a Tribe's shared source went to AI was decided by the Tribe default alone. A member
who had switched AI off could still have letters addressed to them sent to an AI provider or to cloud OCR.
**Learning:** For a shared source, neither the uploader nor the Tribe can consent for the recipient, and the recipient is
only known after the text was read. A decision taken once at task start is too early.
**Prevention:** `app/utils/intake_people.py` recognises the recipients from locally read text, without AI, before the first
AI call. `ai_enabled_for_file` and `ai_enabled_file_condition` then ask those people. While the recipient is open and the
answer could depend on them, AI and cloud OCR stay off. Tests in `test_tribe_ai_settings.py`.

## 2026-12-24 - Email Worker sent mail and secret without encryption (#1838)
**Vulnerability:** With DocuElevate in the same Cloudflare zone as the Worker, `fetch("https://…")` followed the SSL mode of the zone. In the mode "Flexible" Cloudflare connected to port 80, so the mail and `X-Inbound-Secret` travelled in plain text. The check for `https:` in the Worker did not notice.
**Learning:** In a Worker, the scheme of a URL in the own zone says nothing about the connection to the origin. It showed only in the first test with a real mail (status 418 from the proxy).
**Prevention:** `global_fetch_strictly_public` in `wrangler.toml`, with a test. Replace a secret that was used before.

## 2026-12-24 - Signed requests of Amazon SES, SendGrid and Mailgun (#1837, #1839, #1840)
**Vulnerability:** A genuine signature alone proves little: anybody can have Amazon sign a message of a topic of their own,
and Mailgun signs only a timestamp and a token, not the mail. Addresses inside a request (certificate, subscription, bucket)
could make the server fetch from a host of the sender's choice.
**Learning:** Check who the signature speaks for, and what exactly it covers.
**Prevention:** Topic, bucket and keys come from the settings only. Certificate and subscription addresses must be
`sns.<region of the topic>.amazonaws.com`, without redirects. Mailgun tokens work once and for twelve hours; without Redis
nothing is taken. An unusable SendGrid key closes the endpoint instead of falling back to the secret. SES and Mailgun
requests are read before they can be checked, within the size and rate limits. Tests in `test_inbound_providers.py`.

## 2026-12-24 - Copies of mail to a mailbox the user names (#1634)
**Vulnerability:** A copy address typed by a user could turn DocuElevate into a relay to strangers. The API token can also
change every destination address of the Cloudflare account, including those other people set up.
**Learning:** "Verified at Cloudflare" says that the owner agreed to some mail once, not to mail of this user.
**Prevention:** Cloudflare asks the owner of every new mailbox. One that already is a destination, or is used by somebody
else here, is refused unless it is the person's own sign-in address. DocuElevate removes only destinations it created.
Confirmation mails are limited to five per hour and account, copies to 200 per day and address, and a header stops loops.
Mail without a confirmed sender is never copied. Tests in `test_mail_copies.py` and `copies.test.mjs`.

## 2026-12-24 - Sender check for mail that comes through Cloudflare (#1838)
**Vulnerability:** An allowed sender's mail is processed at once. Passed on as plain raw mail, a forged sender would have
got through, because Cloudflare reports its SPF, DKIM and DMARC results only in `Authentication-Results`, and a sender can
add fields of that name too.
**Learning:** A field name or server name inside a mail proves nothing. Only the position does: the receiving server puts
its result above everything the sender wrote.
**Prevention:** Only the first field counts, comments and quoted text are removed before it is read, and a missing or
unreadable result makes the mail wait. The Worker refuses plain HTTP and follows no redirects, so the secret goes to one
host only. Tests in `test_inbound_mail.py`.

## 2026-12-24 - Cloud sign-ins of personal integrations (#1040)
**Vulnerability:** After a Dropbox or OneDrive sign-in, the answer handed a live access token to the page, which sent it
back with every folder request, so a script on the page could have read the whole account. A OneDrive sign-in through the
operator's app also copied the operator's client secret into the record of every person.
**Learning:** A folder browser does not need the token in the browser: the server already holds the grant.
**Prevention:** Folders are listed, created and chosen through `/api/integrations/{id}/folders` with the stored grant.
The endpoints that took a token are gone. Someone else's account (#1596) is never opened. The operator's OneDrive secret
is read from the settings at each use. Tests in `test_integration_folders.py`.

## 2026-12-24 - Tribe post needs the consent of the person whose storage it goes to (#1146)
**Vulnerability:** Any member could make documents arrive in another member's private storage: a sheet, a handover or the
Tribe inbox was enough, and the owner of that storage could only delete the destination.
**Learning:** Permission to distribute a document says nothing about permission to write into somebody's storage. The
consent has to sit on the destination and be read right before the upload, otherwise waiting copies ignore a withdrawal.
**Prevention:** `tribe_deliveries` in the destination's config, `tribe_blocked` in `app/utils/destination_rules.py`, checked
in `upload_to_user_integration` and for companion files. New destinations start with no. Tests in `tests/test_tribe_routing.py`.

## 2026-12-24 - Second factor and passkeys for local accounts (#1710)
**Vulnerability:** A local account was protected by its password alone, so a guessed or reused password opened everything.
**Learning:** The session cookie is signed, but the browser keeps it. State that must work only once (a passkey challenge,
a password that waits for its second step, a count of wrong codes) can be replayed from an old cookie. A limit per
sign-in is not enough either: whoever knows the password can start new sign-ins and guess on.
**Prevention:** `login_tickets` holds these steps in the database and uses them up in one statement. Authenticator codes
count failures per account and rest after five; recovery codes have 80 random bits, are stored hashed and work once.
Passkeys need the device's check of the person and are bound to the configured address, never to the `Host` header. Every
change needs the password and a browser session. Deleting an account must call `second_factor.remove_all`, because SQLite
gives ids away again. Tests in `tests/test_second_factor.py`.

## 2026-12-24 - Signed-in mailboxes were read completely and at once (#1536)
**Vulnerability:** After a Google or Microsoft sign-in the whole mailbox was read without a further question, Gmail mails
were starred and labelled, and deleting the mailbox in DocuElevate left the access at Google in place.
**Learning:** The sign-in grants more than the person has in mind. What is read has to be shown and chosen first.
**Prevention:** Such a mailbox starts switched off and is opened read-only (`MailRules` in `app/utils/mail_collect.py`).
Deleting it ends the Google access unless Google Drive uses it too. An ended sign-in is not asked about again. The fake
mailbox in `tests/test_mailbox_collect.py` fails on every command that could change something.

## 2026-12-24 - Questions about the archive could read documents of protection level E (#478)
**Vulnerability:** The document chat (off by default) and its research mode checked who may open a document and whether AI
is allowed, but not the protection level. Text of level E documents, such as passwords, could go to the AI. One account
could also queue any number of research runs.
**Learning:** The levels were built for connected assistants. An older path to the same AI did not know about them.
**Prevention:** Find documents for an AI answer with `find_evidence` (`app/services/archive_questions.py`), which uses the
rules of `mcp_tools`. Research leaves level E out when it starts and again when it runs, and is limited to three at once.
Tests in `tests/test_ask_archive.py`.

## 2026-12-24 - Ways around a closed sign-up and a switched-off account (#1507)
**Vulnerability:** With sign-up switched off, a Google or other provider sign-in still created an account for anybody.
A password reset or a new confirmation mail switched an account on again that the operator had switched off. The link in
the confirmation mail signed in whoever opened it, also long after the account was confirmed, and links in these mails
were built from the `Host` header of the request.
**Learning:** "Sign-up is off" was only checked on the form. `is_active=False` means two things: waiting for the
confirmation, or switched off by the operator.
**Prevention:** Every way to a new account asks `app/utils/signup.py`; `ALLOW_SOCIAL_SIGNUP` closes provider sign-ins for
new people. `_switched_off` in `app/api/local_auth.py` tells the two meanings apart. A confirmation link works once and
ends in `finish_local_login`, which keeps the second step. Mail links use `PUBLIC_BASE_URL` first. Tests in
`tests/test_trial_signup.py`.

## 2026-12-25 - Guessing an unknown PDF password with UPPPDF (abozaralizadeh/UPPPDF)
**Vulnerability (design risk):** A password-guessing and brute-force path can be pointed at other people's
documents, can leak a discovered password into a log or a stray file, and can block the processing workers
if it runs unbounded (the December capacity incidents). The UPPPDF PyPI package also depends on the
abandoned, vulnerable PyPDF2 (PYSEC-2026-1835) that this project deliberately left for pypdf.
**Learning:** A new unlock method must obey the same rails as the hardened saved-password path: owner-only,
isolated, bounded, and silent about secrets.
**Prevention:** `PDF_PASSWORD_GUESS_ENABLED` is off by default; `PDF_PASSWORD_BRUTEFORCE_ENABLED` gates pdfcrack.
Guessing is owner-only (`_unlock_once` owner check), single-document only (rejected in `unlock-batch`), size-capped
(`PDF_PASSWORD_GUESS_MAX_MB`) and runs in a fresh `python -I` child (`app/utils/pdf_guess_worker.py`) with stdout
and stderr muted and UPPPDF's password-memory file confined to a temp dir that is deleted. The parent
(`guess_for_request` in `app/utils/pdf_unlock.py`) starts the child in its own session and kills the whole process
group at `PDF_PASSWORD_GUESS_BUDGET_SECONDS`, so pdfcrack cannot outlive the budget. The unlocked copy is verified
unencrypted and published with the existing atomic, no-overwrite path. No discovered password is stored. UPPPDF is
vendored (`app/vendor/upppdf.py`, MIT) and driven by pikepdf alone, so PyPDF2 and PyMuPDF are never installed
(pip-audit stays green). Tests in `tests/test_pdf_guess.py`.

**Update 2026-12-25 (CodeQL):** CodeQL flagged 14 high "Clear-text logging of sensitive information" alerts
in the vendored `app/vendor/upppdf.py` (ruff/mypy excludes do not stop CodeQL analysing the source).
Upstream UPPPDF `print()`s every discovered/tried password in clear text. Our worker already mutes stdout/stderr
at runtime, but the source-level flow is real and against the "never log passwords" rule, so the password values
were redacted in the vendored copy (replaced with a `[redacted]` placeholder; no logic changed, recorded in the
file's provenance header). This removes the finding at its source rather than suppressing it.

## 2026-12-29 - [Update node-forge in mobile tooling]
**Vulnerability:** node-forge 1.4.4 is in the range of GHSA-9qhm-wq3j-j774 (high): `forge.http` compares the host with the certificate's common name only and ignores subjectAltName. The package comes in through Expo's build tooling; the app code does not import it.
**Learning:** `mobile/package.json` pins node-forge exactly under `overrides`, so a lockfile refresh alone never moves it.
**Prevention:** Raise the override (now 1.5.0) together with the lockfile and check with `npm ls node-forge`.

## 2027-01-02 - Warn about unusual sign-ins and changed security settings
**Gap:** Sign-ins, new administrators, changed service addresses and downloads of database backups were recorded in part, but nobody was told about them.
**Learning:** A record that nobody reads does not stop anything. Hooks at single routes miss the other ways in, so the events are written where all ways meet: `save_setting_to_db`, the `local_users` table and `_record_login_event`.
**Prevention:** `app/services/security_events.py` writes the events (never a secret, never an unknown user name), `app/services/security_alerts.py` judges and sends them. A change that could silence the warnings is announced over the old addresses first. Write an event for every new way to sign in, to become an administrator or to take the whole database out.

## 2027-01-02 - [Admin rights only after a sign-in through the provider]
**Vulnerability:** Hardening, no defect: with an OpenID Connect provider in place, the password form could still give admin rights, so the provider's second factor and group did not protect the administration.
**Learning:** The admin flag was the same whichever way somebody signed in. Checking pages alone is not enough, because admin actions also run through `/api`.
**Prevention:** `ADMIN_REQUIRES_SSO` (off by default). `get_current_user()` takes the admin flag from every session whose `auth_method` is neither `oidc` nor `emergency`, sessions from before the switch included. A new way to sign in must set `auth_method`. Tests: `tests/test_admin_requires_sso.py`.

## 2027-01-02 - [First setup stays closed once an installation is in use]
**Vulnerability:** `/setup` decided from the configuration alone whether the first setup was still open, and a browser that had begun it kept access through its session cookie. The admin check read `request.session["user"]`, which skips session revocation.
**Learning:** "A required value is missing" does not mean "new installation": with sign-in through a provider there is no administrator password at all. The page also filled stored secrets into its password fields, so whoever could open it could read them in the HTML.
**Prevention:** `_setup_access_allowed()` checks on every request that nobody has signed in and no document exists (`installation_in_use()`), and uses `get_admin_user()`. Stored secrets are never sent to the browser, an empty field keeps them. Tests: `test_setup_closes_for_good_once_the_installation_is_in_use`, `test_setup_never_shows_a_stored_secret`.
