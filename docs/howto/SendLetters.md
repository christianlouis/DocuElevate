# Send a Document as a Printed Letter

DocuElevate can hand a document to a letter service that prints it, puts it in an envelope, adds the stamp and posts it.
The service is [LetterXpress](https://www.letterxpress.de/). Every person uses their own account there. Letters cost
money and cannot be taken back once they are printed, so each letter goes out only after you have seen it with its price
and confirmed it.

## Set it up

1. Create an account at LetterXpress and put some credit on it. There is no monthly fee; see the
   [price list](https://www.letterxpress.de/preise).
2. Copy the API key there under **Mein Konto > Zugangsdaten > LXP API**.
3. In DocuElevate open **Account > Send letters**. Enter the user name, the key and your address as sender.
4. Leave **Really print and post letters** off for a first try, then click **Check and save**.

The key is checked at LetterXpress first and then stored encrypted. It is never shown again.

## Try it without paper

While **Really print and post letters** is off, a letter only lands in your "Postbox" at LetterXpress. Nothing is
printed or charged, and LetterXpress deletes it there after seven days. Look at it there once. Then switch real letters
on.

## Send a letter

1. Open a document of yours and choose **Send as a letter**.
2. Enter the recipient. For a letter abroad also fill in the country.
   When DocuElevate [wrote the letter](WriteLetters.md), the address is filled in already and the extra sheet is off.
3. Choose how it is printed:
    - **Sheet with the address in front** is on by default. Switch it off only when the document is a letter with the
      address in the right place for the window.
    - Both sides, colour, and registered letter (within Germany only).
4. Click **Show letter and price**. You see the first page with the window of the envelope marked in blue.
5. Click **Send for …**. The price comes from LetterXpress and may be shown without VAT. Your list shows what was charged.

Pages of another size are fitted onto upright A4. A letter holds at most 94 sheets and 20 MB.

## Afterwards

Right after sending, DocuElevate offers to wait for the reply. Choose a day and **Remind me**. If nothing has arrived by
then, you get [one reminder](Matters.md#when-a-reply-does-not-arrive).

**Account > Send letters** lists your letters. Their state is updated every half hour. You can take a letter back for
15 minutes.

| What you see | What it means |
|---|---|
| Handed over, will be printed | LetterXpress has the letter |
| Printed and posted | It is on its way |
| LetterXpress did not answer | It may or may not have arrived. Do not send it again; DocuElevate finds out by itself |
| Stopped, another address was read | LetterXpress read an address that differs from the recipient, so DocuElevate took the letter back |

## What is protected

- Only the owner of a document can send it, and only with a full sign-in or an API token without limits. Assistants
  connected through MCP cannot send letters.
- Documents of [protection level E](ProtectionLevels.md) are never sent.
- A confirmed letter is handed over once. When the document, the sender, the mode or the price has changed since the
  preview, nothing is sent and you see the letter again.
- LetterXpress gets the finished letter, including name and address of the recipient, but not the name of the file. The
  contract about it is between you and LetterXpress.
