# Recommend DocuElevate

Whoever recommends DocuElevate gets **one month free** for every person who becomes a paying customer. The program is
**off** by default.

## For users

1. Open **Account → Recommend DocuElevate** and copy or share your link.
2. The other person creates an account through it and gets the normal free trial. The sign-up page tells them that you
   get a free month if they stay.
3. When they pay for a plan and still have it 14 days later, you get your month:
    - You pay for a plan: your next payment moves back by one month. This works for monthly and yearly plans.
    - You are still in your trial: it lasts one month longer.
    - Your Tribe has no running plan at the moment, or its payment failed or was cancelled: the month waits for you.

The month counts for the plan of your Tribe. You see how many people came and how it stands, but never who they are.

These do not count: a second address of your own mailbox, a plan for a Tribe you are in yourself, a Tribe that existed
before, and more than 12 months within a year (further ones wait).

## For operators

```bash
TRIBE_BILLING_ENABLED=true
REFERRAL_PROGRAM_ENABLED=true
```

- Sign-up must be open, see [Sign-up with a trial](SignUpWithTrial.md). A link does **not** replace an invitation code
  from `SIGNUP_INVITE_CODES`.
- In the Stripe Dashboard the webhook needs the event `invoice.paid`, see [Billing Setup](../BillingSetup.md). Without it
  no payment is noticed and nobody gets a month.
- The daily task `give_referral_months` gives the months. For a paid plan it sets the end of a free period in Stripe
  (`trial_end`, without proration). No money moves and no amount has to be booked. If Stripe does not answer, the task
  tries again the next day.
- DocuElevate sends no recommendation mails on purpose. German courts treat such mails as advertising without consent
  by the provider (BGH, 12 September 2013, I ZR 208/12).
- Switching the program off closes the page and the links. Months that people have earned already are still given.
- A refund alone does not stop a free month. End the subscription as well.
