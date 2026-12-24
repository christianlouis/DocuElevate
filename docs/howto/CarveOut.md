# Give each person copies of their documents (carve-out)

Years of jointly scanned mail often hold letters that belong to someone else
in your Tribe. The carve-out finds them and puts a **copy** into each
person's own storage. Your documents stay exactly where and how they are.

You need to be an admin of the Tribe. Open **Account → Tribe**, pick the Tribe
and choose **Carve-out**.

1. **Profiles.** Add each person (and a household such as "Familie Krakau")
   with the names, e-mail addresses and customer or contract numbers that
   appear on their letters.
2. **Dry run.** Start the check. It reads only your own documents and
   proposes whom each one is for: *clear* (one person), *shared* (several),
   *review* (only weak signs, or a health or money document for several
   people) or *no match*. Nothing is delivered yet.
3. **Review.** Pick a list, tick documents and confirm whom they are for, or
   choose **Not for anyone else**. Only the ticked documents change, so health
   and money documents are never confirmed without you seeing them. Your
   decisions stay when you run the check again.
4. **Deliver copies.** Sends every clear or confirmed document to each
   person's own destinations. Running it again sends nothing twice. Each person
   needs at least one destination of their own that
   [takes documents from the Tribe](DestinationRules.md#documents-from-your-tribe).
5. **Report.** Shows per person what was delivered, what is waiting and what
   failed, with the reason. Download it as CSV. **Withdraw** marks a copy as
   withdrawn and stops further copies to that person; the file in their storage
   is not deleted, the report says where it is.

## A destination in your own cloud account for a member

If a member has no cloud storage of their own, a Tribe admin can give them a destination that writes into a
folder of the admin's account (for example `/Julia` in the admin's Dropbox). Mark it with
`credentials_owner_id` = the admin's user id on the integration. The member then sees "Uses <name>'s account"
and can still pause the destination or change options such as the size policy, but cannot change the folder,
the sign-in or test other folders with it. Only the admin who lent the account, or another admin of a Tribe
you both belong to, can change those. There is no button for this yet; an operator sets the value in the
database (`user_integrations.credentials_owner_id`).
