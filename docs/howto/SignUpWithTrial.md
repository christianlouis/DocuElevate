# Sign-up with a trial

On an instance for many people, a stranger can create an account and get to the first filed document without help.
Sign-up is **off** by default.

## For new users

1. **Create your account** on `/signup` with your e-mail address and a password, or with Google, Microsoft, Apple or
   Dropbox if the page offers it. Confirm the address with the link in the mail. The link signs you in.
2. **You and your Tribe:** choose whether only your own letters arrive here, or those of a Tribe, and give it a name.
3. **Choose a plan.** The trial has started already. You need no payment details, and nothing is charged by itself.
4. **Connect a storage** with one click (Dropbox, Google Drive, OneDrive). *More options* leads to all the others.
   Choose *Later* if DocuElevate should keep the documents for now.
5. **Your first letter:** upload it, or send it to your own mail address. You watch how it is read and filed.
6. The **start page** lists what is left of the setup. Hide the list whenever you like.

You can leave at any point. The next sign-in goes on at the same step, and *Back* changes what you chose before.

If you came through an **invitation to a Tribe**, steps 2 and 3 are left out: the Tribe has its plan already.

## For operators

### Open sign-up

```bash
MULTI_USER_ENABLED=true
ALLOW_LOCAL_SIGNUP=true
TRIBE_BILLING_ENABLED=true         # new accounts start with a trial
UI_INTERFACE_MODE=default_new      # the short setup is part of the new interface
PUBLIC_BASE_URL=https://docs.example.com
```

Working mail delivery (`EMAIL_HOST` and so on) is required. In the classic interface the setup keeps its eight steps.

- A storage gets its button when you have set up its app: Dropbox (`DROPBOX_APP_KEY`, `DROPBOX_APP_SECRET` and
  `DROPBOX_ALLOW_GLOBAL_CREDENTIALS_FOR_INTEGRATIONS`), Google Drive and OneDrive (client ID and secret).
- The own mail address appears when [incoming mail](InboundMail.md) is set up.
- A trial only ends when a payment provider is configured, see [Subscription Tiers](../SubscriptionTiers.md).

### Limit it to invited people

Set `SIGNUP_INVITE_CODES=first-code,second-code`. `/signup` then asks for a code first, and a provider sign-in creates
no account without one. A code works for any number of people until you remove it from the list.

### Close it

Set `ALLOW_LOCAL_SIGNUP=false` **and** `ALLOW_SOCIAL_SIGNUP=false`. The page then says that sign-up is closed. Existing
accounts and people with an invitation to a Tribe can still sign in with a provider.
