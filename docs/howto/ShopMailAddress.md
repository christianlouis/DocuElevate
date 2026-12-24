# Use your DocuElevate address at online shops

Give shops and service providers a DocuElevate address instead of your own. Every invoice they send becomes a document,
and a copy of every mail still lands in your own mailbox. You need no mail rules and no forwarding.

This works only if the operator has set it up. You then see **An address for shops and invoices** under
**Account → Mail address**.

## Set it up

1. Open **Account → Mail address** and create the address for shops and invoices. Keep the random part, so nobody can
   guess the address.
2. Enter your own mail address under **Send a copy to** and press **Send copies**.
3. **Confirm your mailbox.** You get a mail from **Cloudflare**, the company that receives the mail for this instance. It
   is in English, does not mention DocuElevate, and asks you to verify your email address for Email Routing. This is the
   one you are waiting for: click the link in it. Look in the spam folder if it does not arrive, or press **Send the
   confirmation again**.
4. The page notices the confirmation by itself. From then on it says that copies go to your mailbox.
5. Enter the address at a shop. Change it at one shop first and wait for the next mail.

Do this only with a mailbox that belongs to you. Its owner has to agree by clicking the link.

## Good to know

- **You do not need a list of senders.** Mail from every sender is taken in if Cloudflare can confirm that it really comes
  from there. Other mail gets no copy and waits under *Mail that arrived* until you decide.
- **A mail without an attachment creates no document.** You get the copy, and the list shows one line for 30 days. The
  mail itself is not kept.
- **Invoices that are only a link** ("Your invoice is ready in your account") have nothing attached. You still have to
  download those yourself.
- **Answer from your own mailbox.** The copy looks like the original, and your answer goes to the shop from your own
  address, not from the DocuElevate address.
- **If your mailbox refuses three copies in a row**, for example because it is full, copies stop. The start page tells
  you, and **Send copies again** turns them back on. Your documents keep arriving.
- There is a daily limit of copies per address, normally 200, as a protection against floods of mail.
- **Do not use it for accounts you cannot afford to lose**, such as your bank or your main mail account. If this instance
  is switched off one day, no mail reaches the address any more, and with it no password reset.
- **New random part** and **Give up address** make the address invalid at once. Change it at the shops first.
- **Stop copies** removes your mailbox at Cloudflare as well. The same happens when you delete your account.

For operators: [set up copies with Cloudflare](InboundMail.md#copies-to-the-users-own-mailbox).
