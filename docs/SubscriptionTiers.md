# Subscription Tiers

DocuElevate uses database-backed subscription plans that are fully configurable by admins via the **Plan Designer** at `/admin/plans`. Three default plans are seeded automatically on startup.

Plans are sold **per Tribe** in **EUR**, prices are gross (VAT included, "inkl. MwSt."). Document counts are fair-use limits. All plans include a **30-day free trial**; there is no free plan.

## Default Plans

| Plan | Seats | Monthly | Yearly | Docs/Month (fair use) | OCR Pages/Mo | Max File | Mailboxes | Destinations |
|------|-------|---------|--------|-----------------------|--------------|----------|-----------|--------------|
| **Solo** (`solo`) | 1 | €2.99 | €29 | 75 | 450 | 50 MB | 1 | 3 |
| **Family / Familie** (`family`) | 5 | €5.99 | €59 | 200 | 1,200 | 100 MB | 3 | 5 |
| **Family & Friends** (`friends`) | 10 | €9.99 | €99 | 400 | 2,400 | 100 MB | 5 | 10 |

The OCR, file size, mailbox and destination limits are starting values chosen with the document counts; operators can change them in the Plan Designer.

### Internal and former plans

- `free` is an internal id for accounts without a subscription (for example self-hosted installs without billing). It keeps its old limits (50 documents lifetime) and is never shown on the pricing page.
- The former per-user USD plans `starter`, `professional` and `business` ("Power") are no longer offered. Accounts that still use one keep it with its old limits. On startup an unused former plan is set inactive; a plan that an account uses stays active. Nothing an operator edited is changed.

## Packages per Tribe

With `TRIBE_BILLING_ENABLED=true` the plan belongs to the **Tribe**, not to a single account. The switch is off by default, needs multi-user mode and has no effect in home mode. While it is off, everything below does nothing.

- **Where it is stored:** one row per Tribe in `tribe_subscriptions` (plan, `trial`/`active`/`ended`, billing cycle, end of the trial, Stripe ids, free of charge). A Tribe without a row has no package, and its members keep the plan of their own account. Switching the option on therefore changes nothing for existing accounts.
- **New accounts** start the trial of the Solo plan in their personal Tribe. Whoever founds a shared Tribe during the setup takes that trial along; it does not start again. See [Sign-up with a trial](howto/SignUpWithTrial.md) for the steps.
- **Which Tribe a document counts for** (`files.billing_tribe_id`): a document from a shared source counts for the Tribe of that source. Everything else counts for the Tribe the person works in. People in several Tribes with a package choose it in the page header; without a choice the larger package counts. This only decides who pays. It never changes who can see a document or where it is filed.
- **Seats:** members and open invitations together must fit into `max_seats`. Otherwise an invitation is refused with HTTP 409.
- **Fair use:** all members share one count. What counts is the average of the last `FAIR_USE_MONTHS` months (30 days each, default 3). From 100 % of the number in the plan, the Tribe admins get one note and uploads go on. From 150 % new uploads are refused with HTTP 402 and the reason. Both need at least two months above the number, so a single busy month never counts. Nothing is deleted. Accounts with `allow_overage` are not counted and never stopped. The overage buffer below does not apply to Tribes.
- **Paying:** only Tribe admins can open the checkout or the customer portal, on **Account → Plan**. See [Billing Setup](BillingSetup.md#packages-per-tribe).
- **Operator:** on **Admin → Tribes** you set the plan of a shared Tribe and can mark it as free of charge. Such a Tribe is never billed and never runs out.

### Trial and what follows

Trials only end when Stripe is configured, because otherwise nobody could pay. A daily task (`advance_tribe_trials`) does the following. It can run any number of times; every message goes out once, by e-mail and in the app, to the Tribe admins.

| When | What happens |
|------|--------------|
| 7 days before, 1 day before, on the last day | Reminder. Tribe admins also see a banner with a link to the plan page during the last 7 days. |
| The day after | Read-only: members can sign in, search, view and download everything. New documents are refused with HTTP 402 and the reason. Mailboxes and watch folders are not read, so mails and files wait there and come in after the payment. |
| 60 and 83 days later | Warning |
| 90 days later | Offer to download the documents and delete the account. **DocuElevate deletes nothing by itself.** |

A payment lifts the pause at once. The same read-only state applies when a paid subscription ends. A Tribe that is free of charge never gets there. Nobody is reminded about their Solo trial while another Tribe of theirs has a running package.

### Usage and cost per Tribe

DocuElevate counts per Tribe and day what comes in and what it uses: documents, pages, pages per OCR engine, AI calls and tokens. The numbers are in the table `tribe_usage_daily`; titles, texts and file ids are not. Counting starts with the update that brings the table; older documents are not added.

- **Operators** see `/admin/usage`: this and last month per Tribe with documents, pages, estimated cost, revenue and margin. Enter your prices in `USAGE_AI_PRICES` and `USAGE_OCR_PRICES` first. Without a price, cost is shown as unknown.
- **Tribe admins** see the documents of this month next to the number their plan is made for on `/tribe`, but no cost.
- A document is counted once. Reprocessing adds the new AI calls, but not the document.
- Calls with an account's or a Tribe's own provider account count as usage without cost. A separate *instance* key for a Tribe is still paid by the operator and has a cost.
- Work that belongs to no Tribe is counted for its owner.

| Method | Path | Who | Description |
|--------|------|-----|-------------|
| `GET` / `PUT` | `/api/tribes/active` | Members | The Tribe the person works in: where their uploads on the web go and which plan counts them, and what lists and search show. `null` means all Tribes |
| `GET` | `/api/tribes/{id}/plan` | Members | Plan, seats and documents |
| `PUT` | `/api/tribes/{id}/plan` | Tribe admins | Choose another plan during the trial |
| `PUT` | `/api/admin/tribes/{id}/package` | Operator | Set the plan and "free of charge" |

## How Plans Are Stored

Plans are stored in the `subscription_plans` database table. On application startup, `seed_default_plans()` is called automatically — it inserts the catalogue plans that are missing and retires unused former plans (see above). Plans an operator edited are never changed.

Users are assigned a plan via `UserProfile.subscription_tier` (stores the `plan_id` string). The subscription utility functions (`get_tier`, `get_all_tiers`) query the database first and fall back to the hard-coded `TIER_DEFAULTS` dict if the database is unavailable or the plan doesn't exist.

## Overage Buffer

### Announced vs. Enforced Limit

DocuElevate uses a **soft-limit overage buffer** that is invisible to users:

- The **announced limit** is what appears on the pricing page (e.g., "150 docs/month").
- The **enforced limit** = announced × (1 + overage_percent / 100).
  - With the default 20% buffer: a 150-doc plan enforces at **180 docs**.
  - This prevents hard cutoffs at the exact announced limit, giving users a graceful landing.

### Per-Plan vs. Global Buffer

Each plan has its own `overage_percent` field (set in the Plan Designer). There is also a global fallback: `settings.subscription_overage_percent` (default: 20, range: 0–200), which applies when a plan does not have an explicit value.

Set `subscription_overage_percent=0` in your `.env` to enforce exactly at the announced limit with no buffer.

## Yearly Billing & Carry-Over

When a user's `subscription_billing_cycle` is set to `yearly`:

- Unused quota from earlier months **rolls forward automatically**.
- Enforcement = `monthly_limit × months_elapsed × overage_factor` (cumulative budget from the subscription start date).
- Example: A 50-doc/month Starter plan in month 3 of its annual period has a cumulative budget of 150 docs (plus overage buffer). If the user only used 20 docs in months 1–2, they can use 130 docs in month 3.
- The `subscription_period_start` field on `UserProfile` tracks the start of the annual period.

## No Daily Cap

`daily_upload_limit` is kept for display and future reference only — it is **never enforced**. All enforcement is lifetime (free tier) or monthly/cumulative-yearly (paid tiers).

## allow_overage Flag

Setting `UserProfile.allow_overage = True` bypasses monthly quota checks entirely for that user. Usage is still tracked so future billing integrations can charge retroactively. This field is not yet exposed in the admin UI.

## unlimited_destinations Flag

Setting `UserProfile.unlimited_destinations = True` lifts the storage-destination limit (`max_storage_destinations`) for that one account. Its plan and every other user's limits stay unchanged. The operator sets it directly in the database; it is not exposed in the admin UI.

## is_complimentary Flag (Complimentary Plans)

Setting `UserProfile.is_complimentary = True` marks a user as being on a **complimentary (uncharged) plan**. The user retains all quota benefits of their assigned subscription tier but is **never billed via Stripe**. This is useful for:

- **Admin accounts** — automatically set on every admin user profile at login time.
- **Gifted access** — granting full plan benefits to partners, testers, or sponsored users.

### Admin Auto-Provisioning

When an admin user logs in for the first time (via OAuth, local account, or the built-in admin credentials), DocuElevate automatically:

1. Creates a `UserProfile` row if one does not already exist.
2. Assigns the **highest available subscription tier** (currently `business`).
3. Sets `is_complimentary = True` so the account is never billed.
4. Sets `onboarding_completed = True` so admins skip the first-time setup wizard.

On subsequent logins for existing admin profiles:
- `is_complimentary` is ensured to be `True`.
- If the profile was still on the `free` tier it is upgraded to the highest tier.
- All other admin-managed settings (custom limits, notes, etc.) are preserved.

### Managing via Admin UI

The **User Management** page (`/admin/users`) shows a green gift icon (🎁) next to the plan badge for any user with `is_complimentary = True`. The toggle is available in the user edit modal under **Billing**.

### API Field

`is_complimentary` is exposed in the `PUT /api/admin/users/{user_id}` body and in all user detail responses.

## Plan Designer

Navigate to `/admin/plans` (admin only) to:

1. **View** all plans (active and inactive) with key stats.
2. **Create** a new plan with a custom `plan_id` slug.
3. **Edit** any plan's pricing, limits, overage buffer, features, and display settings.
4. **Reorder** plans using the up/down arrows (order reflects pricing page display order).
5. **Delete** a plan (does not affect existing users assigned to it).
6. **Restore Defaults** — adds the three catalogue plans that are missing and retires unused former plans.

### Overage Designer

The Plan Designer includes an overage slider (0–100%). The live preview shows:

> "Announce **X** docs, enforce at **Y** docs"

Overage billing and per-doc overage pricing are planned future features (currently disabled in the UI).

## API Endpoints

All plan endpoints are under `/api/plans/`.

| Method | Path | Auth | Description |
|--------|------|------|-------------|
| `GET` | `/api/plans/` | Public | List active plans in sort order |
| `GET` | `/api/plans/admin` | Admin | List all plans including inactive |
| `POST` | `/api/plans/?plan_id=<id>` | Admin | Create a new plan |
| `GET` | `/api/plans/{plan_id}` | Public | Get a single active plan |
| `PUT` | `/api/plans/{plan_id}` | Admin | Update an existing plan |
| `DELETE` | `/api/plans/{plan_id}` | Admin | Delete a plan |
| `POST` | `/api/plans/seed` | Admin | Seed default plans (no-op if non-empty) |
| `POST` | `/api/plans/reorder` | Admin | Update sort order; body: `{"order": ["free", "starter", ...]}` |

### Example: List Active Plans

```bash
curl http://localhost:8000/api/plans/
```

### Example: Update a Plan's Monthly Limit

```bash
curl -X PUT http://localhost:8000/api/plans/starter \
  -H "Content-Type: application/json" \
  -d '{
    "name": "Starter",
    "monthly_upload_limit": 75,
    "overage_percent": 15,
    ...
  }'
```

## Configuration

| Variable | Default | Description |
|----------|---------|-------------|
| `SUBSCRIPTION_OVERAGE_PERCENT` | `20` | Global overage buffer (0–200). Per-plan setting overrides this. |

See `docs/ConfigurationGuide.md` for all available settings.
