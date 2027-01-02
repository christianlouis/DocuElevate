# New interface

DocuElevate has two web interfaces: the **new** one, which everybody gets, and the **classic** one to go back to. Both use
the same addresses, the same API and the same data. A page that has no new version keeps its content and stands in the new
frame: the header, menu and colours of the new interface. That holds for every page, with the administration, the setup
wizards, the pages for visitors and the error pages. Only the API and developer documentation bring their own look.

## Turn it on

`UI_INTERFACE_MODE` (or **Admin > Settings > UI**) decides for the whole instance:

| Value | Effect |
|---|---|
| `off` | Classic interface only. |
| `optional` | Classic by default. Every account can switch under **Account > Profile > Interface**. |
| `default_new` | New for everybody, visitors included. This is the default. Every account can switch back in the same place. |

A guide with pictures for the people who use it: [The new interface](howto/NewInterface.md).

## Ways back

From the smallest to the largest:

1. **One page:** add `?ui=classic` to the address. Only this one request uses the classic interface.
2. **Your account:** Account > Profile > Interface > *Classic interface*.
3. **This browser, even when the new interface does not load:** open `/classic`. It needs no script and no database, and
   keeps this browser in the classic interface for 30 days. The account's own choice stays as it is. `/classic?off=1`
   ends it early, and so does choosing an interface in the profile.

   Every classic page has the button *To the new interface* at the top. It ends the 30 days and, for an account that
   chose the classic interface, saves the new one (`way_to_new()`, `POST /interface/new`). After `?ui=classic` it opens
   the same page in the new interface. It is hidden while the mode is `off`, and for visitors with `optional`.
4. **Automatic:** if a new page or the new frame cannot be rendered, the server shows the classic page instead and logs
   one error (sent to Sentry when it is set up). If the files of the frame do not reach the browser, a classic page
   opens again without it. If a new page does not start in the browser within 8 seconds, it shows
   "Something is stuck here" with a button to the classic interface. Without JavaScript the same button appears.
5. **The whole instance:** set `UI_INTERFACE_MODE=off`. In the environment this value always wins over the one saved in
   the settings, so it also works when the settings page cannot be reached. Restart the API after changing the
   environment.

## Rolling it out

An instance without a setting of its own shows the new interface after the update. Accounts that chose the classic one
keep it. To introduce it step by step instead:

1. Set `UI_INTERFACE_MODE=optional`. Nobody sees a difference until they choose the new interface in their profile.
2. Let one account use it for a week, then its Tribe, then tell everybody.
3. Remove the setting, or set it to `default_new`. The classic interface stays either way.

**Admin > Status** shows, for this release and the four newest others, how often the classic page had to appear instead
of a new one (with the page's name) and how often a browser showed "Something is stuck here". Only these numbers are
kept, for up to 180 days after the last one: no account, address or document. A browser without JavaScript or without a
connection to the server cannot be counted.

`tests/test_core_path.py` walks through the core path in both interfaces in a real browser (add post, separate a stack,
say who a letter is for, find it, open it, give it to somebody) and tries every way back on every new page. It runs
with the other tests in CI.

## For developers

- The new version of `frontend/templates/<name>.html` is `frontend/templates/next/<name>.html`. It gets the same context.
  `app/views/base.py` picks it; the choice itself is made in `app/utils/ui_interface.py`.
- Every new page includes `next/_rescue.html` in its `<head>` and `next/_rescue_panel.html` as the first element of its
  `<body>`, and calls `window.uiReady()` once its script has started.
- New pages extend `next/_layout.html`, which brings the watchdog, header, menu, account dialog and the strip for undo.
  Shared pieces (icons, people, letter pictures, dialogs) are macros in `next/_ui.html`. The look is plain CSS in
  `frontend/static/next/`: `frame.css` has the tokens (every colour), header, menu and dialogs, `app.css` everything else.
  `window.ui` offers `api()`, `notice()` and `open()` from `frame.js`, and from `app.js` `view()` for the large view and
  `picture()`, which loads the picture of a page when it comes into view, three at a time.
- **Pages without a classic version:** the route calls `show_new_page(request)` (`app/utils/ui_interface.py`) first, and
  the page opens in the new interface for accounts that chose the classic one too. `off`, `/classic` and `?ui=classic`
  still win. The matters pages work this way.
- **Classic pages in the new frame:** `_render_framed()` in `app/views/base.py` renders a classic template with
  `ui_frame`; `base.html` then uses `next/_header.html`, `next/_account.html` and the theme `next` from
  `frontend/static/next/classic.css`. Next to Tailwind, `frame.css` may only name classes, never plain elements. The
  pages a storage provider sends people back to have `{% set opens_once = true %}` after their `extends`: the code in
  their address works once, so the watchdog must not load them again as classic pages.
- **Names:** a template in `next/` replaces the classic one of the same name. A new page for something else needs a name
  that no classic page has. `next/settings_home.html` is the settings page of an account, `settings.html` the operator's.
- **Settings pages** (`account/_layout.html`) have a link back to **Settings** in the new frame instead of the sidebar;
  the settings page itself lists all sections.
- **Visitors** get the menu `NEXT_PUBLIC_NAV` (`app/views/main_nav.py`), the way to sign in, and `next/_public_foot.html`
  with legal links, language and light or dark.
- **Error pages** (`_error_page()` in `app/main.py`) use the frame too. If it fails, the plain classic page appears.
- A page that needs other data than its classic counterpart uses `render_next_page()` in `app/views/base.py`. If it
  returns `None`, go on with the classic page. The start page (`app/views/next_start.py`) is the example.
- People and their colours come from `tribe_people()` in `app/utils/tribe_people.py`.
- `/interface/components` shows all components to administrators while the new interface is not `off`.

## Start page

One compartment per person holds the newest letters. A letter lies with its owner and with everyone it was also delivered
to. A letter that is addressed to somebody else lies with that person only. You only see letters you may open, so private
letters of others are neither shown nor counted.

Two numbers say what happened in the last seven days, and each opens its list (`novelty()` in `app/utils/shelf.py`):

- **Letters from this week** go by the date in the letter, not by the day it was scanned.
- **Newly imported** is everything else that came in: older letters, and documents without a date, such as photos.

A compartment names its letters from this week. If there are none, it names what was imported. Before PostgreSQL 16 the
date in a letter cannot be searched, so everything that came in counts as imported there.

The heading names the one thing to start with, and the button below it opens exactly that (`_lead()` in
`app/views/next_start.py`): open questions first, then payments and dates that are due, then the first of the other cards.
It counts only what stands behind the button, so an unreadable letter is never called a question. **To do** lists
everything, one card per kind. Every card says on its button what a tap does; a new kind needs a text
`next.start.act.<kind>`. The iPhone app gets the same heading, button and words from `/api/mobile/start` (`lead`).

## Stack page

`/files/splits` shows one scanned stack at a time, with every page inside its letter; `?scan=<id>` opens a certain one.
Scissors cut between two pages, the link joins a letter with the one before, and every step can be taken back. *That's
right* asks once more and then splits the scan, which itself is kept. *It is one letter* leaves the scan whole.

The owner of a scan sees on every letter whom it is for. The page asks `/people`, which looks for the names of the
Tribe's members at the top of each page (`app/utils/stack_people.py`, no AI). A letter goes by its first page that names
somebody. A letter without a name goes to the only person named anywhere in the scan, otherwise it stays with the owner.
A tap on the name opens the list of people to tick; a letter can be for several at once, the owner included. After
*That's right* the letter lies with everyone shown and goes to their storage. The owner of the scan stays its owner, can
open it and can bring it back (`address_to` in `app/utils/pass_on.py`).

**From the page of a document.** *Split into letters* under the paper of any PDF with several pages calls
`POST /api/document-splits/<id>/start` and opens `/files/splits?scan=<id>&cut=1`, also when no check took the document for
a stack. The page then asks where the next letter begins, shows every page (none is left out as blank) and leads back to
the document with *Cancel*. After the split, *View or delete the old version in one piece* leads to the old document,
where deleting asks about the copies in the storages. Nothing there is deleted by the split itself.

**Throwing pages away.** The page looks at the small pictures of the pages in the browser and offers to throw away those
that look empty (a faint fold line does not count as print, a page number does), one by one or all at once. The large
view offers it for every page. A page that was thrown away stays visible, pale, and can be taken back until the split.
It is stored in `dropped` of the proposal and goes into no letter; the scan itself keeps every page. A stack that stays
one letter keeps all its pages. The classic page does not know `dropped`: whoever changes or splits there keeps every page.

Titles, people and missing pages appear once the letters have been read. Until then a letter has the colour of the
scan's owner, who will get it, or asks "For whom?" when the scan came in through the shared intake of a Tribe. A Tribe
admin can correct and approve a member's stack; only its owner or an editor can split it.

Open stacks come in blocks of ten, with a bar that says how many are done. The page moves on by itself inside a block and
stays at its end, where **Next** opens the following block. A skipped stack does not count.

Recalculating a proposal and the lists of earlier decisions exist only on the classic page (`?ui=classic`).

## Decision cards

`/attention/cards` shows the open questions as cards, ten in a block, in both interfaces (`app/views/decisions.py`,
`components/decision_cards.html`, `decision-cards.css` and `decision-cards.js`). `?kind=review` shows one kind only,
`?first=<id>` puts one question first. The questions, their answers and the permission check are those of
`app/utils/attention_items.py`; the iPhone app shows the same words.

- `app/utils/decision_cards.py` adds what each answer does, what is known and, where something on record supports it, a
  recommendation with its reason. It uses no AI. A new kind of question needs a builder there; a test checks this.
- **Are the details right?** The card shows sender, date and type and marks the doubtful ones: not found, not in the text
  of the document, or hardly readable. The AI gives only one figure for all details together, so these checks compare
  the stored values with the text. The person corrects a detail on the card; **Save** uses
  `PATCH /api/files/{id}/metadata`, which also closes the question.
- **Not filed:** the card shows the cause in plain words, the message of the storage and only the ways that can help
  (`app/views/decision_delivery.py`). A document that is too large can be made smaller, split, or sent as a link, and a
  way that failed already is not offered again. When Notion did not confirm a page, the card asks to look there first.
  A question about several storages shows each cause and leads to the list of failed deliveries.
  Once the document got there, the question closes by itself; an hourly run (`close_settled`) catches the rest.
- **Dates** say whether they have passed, are today or still to come. The card shows amount, payee, reference and the
  passage of the letter, and says when DocuElevate is not sure. **Not needed** takes a wrong date off the list. **Pay**
  opens the code for the banking app (`/upcoming?pay=<id>`), if the letter names an account.
- **Stacks** show the first page of each letter found, what it is and which cuts are uncertain. **Split differently**
  opens the page where the cuts are set.
- When the date is missing or doubtful, the card lists the days that stand in the document, each with its meaning and
  the passage (`app/utils/date_candidates.py`). A tap fills the field; nothing is stored before **Save**.
- When a detail is missing, the answer is **Leave it like this** and not **Looks right**.
- More than three storages are counted at the two delete buttons and named once below them.
- A photo without a letter on it is not asked for a sender and a date.
- A waiting mail names its files. Without one, the card recommends to reject it.
- The daily mail and the page behind its links say the same as the card, except about private documents. Notifications
  have no answer buttons when an answer could not help; a tap opens the card.
- The yardstick for every question: all there is to know stands on it, every answer says what it does, and no answer is
  offered that cannot help. `tests/test_decision_yardstick.py` checks this for each kind in its situations; add a line
  there for a new kind or situation.
- A click on the picture or on **Look at the letter** opens the document large over the cards (`decision-viewer.js`):
  turn the pages, zoom (buttons, double click, two fingers, `+` and `-`), move around, close. What was typed stays.
  Private and sensitive documents have a picture too, because only a signed-in person who may open them sees the card.
- **Delete document** moves a document that is not worth keeping to the trash, like everywhere else. The card says for
  how long it can be brought back. When copies can be deleted too, there are two buttons instead: **Delete everywhere**
  and **Delete only in DocuElevate**. The page of a letter has **Delete** with the same question. Only the owner sees it,
  and not for a document under legal hold. Cards for two letters and for whom a letter is do not have it.
- A document opened from a card leads back to its question.
- The browser holds an answer back for ten seconds, so that **Undo** needs nothing on the server. It sends earlier when
  the person follows a link or leaves the page. A failed answer opens the card again.
- Every document has a card of its own, also when several come from the same sender. The API can still answer many
  questions at once (`app/utils/question_groups.py`, see [API](API.md)).
- A check without a doubtful detail never shows a percentage. When sender and date stand in the text, the card says so
  and recommends **Looks right**. When there is hardly any text, it asks to compare the details with the picture.
  A new document is not asked about at all when its sender and date stand in its text and its type is known.
- The type of a document is shown in the language of the reader, also when the AI stored it in English.
- Every question has one of three levels (`app/utils/question_levels.py`), worked out when it is needed and never stored:
  - **Now:** it has a date, a letter waits for its person, a mail is held back, or the emergency folder needs an answer.
  - **Important:** the document arrived in the last 14 days, or in the last 30 days with a letter date of the last 90;
    an assistant asked it; it is about a matter; or it was put off and is back.
  - **Can wait:** everything else, such as the documents of an old archive. Checking the details of a letter that is
    older than a year, or of a photo without sender and date, always can wait.
- Only the first two levels are counted, mailed and pushed, and never more than ten at once. A question
  that nobody answers can wait once its document is no longer new, and then stops coming back.
- The page shows a block of ten. When fewer questions of the first two levels are open, those that can wait fill it up,
  marked **Can wait**. The block stays the same until all of it is settled, also after a pause
  (`app/utils/question_block.py` keeps its numbers in the session until the end of the day, UTC). What arrives in the
  meantime comes first in the next block; only a tapped notification takes a place in the running one. The page never says
  how many questions are open altogether.
- A bar that stays in sight says "7 of 10 done". **Next 10** appears once the block is finished; every card can also be
  put off. While a block is unfinished, the heading of the start page says how much of it is missing and leads back to it.
- The questions of the tax year and the question page come in blocks of ten too (`ui.block()` in `static/next/app.js`,
  macro `progress` in `next/_ui.html`). There only the number done is kept, in the browser and for the day. **All 7 are
  right** on the tax page accepts the rest of the block and never more. When a block of the tax page is done and its
  answers have arrived, the page fires the event `round:end` on `document`. The iPhone app counts the same way
  (`mobile/src/utils/block.ts`).
- Order of what can wait: failed filings, stacks, letters with a known
  sender, and last what has no sender, such as photos.
- Order within the other levels: what is due, by its date; then questions about matters, because only five are open at once and
  others wait for them; then the letter that arrived last.
- The links above the bar show one kind only; each kind has a block of its own.
- **Split is right** splits the scan (`app/utils/split_start.py`). Parts that were filed or delivered cannot be fetched
  back, so the worker waits a minute, and **Undo** calls the split off until shortly before. When the split fails, the
  question comes back.
- Who a letter is for, stacks and failed filing keep their own pages on the start page, because these can do more. They
  are among the cards as well.

## Question page

`/attention/ask` shows one letter and one question at a time: who a letter of a shared intake is for, and what to do
about a missing page. In the classic interface this address leads to the start page.

- **Who is it for:** the likely people come from the identity profiles and learned numbers of the letter's own Tribe,
  without AI (`app/utils/letter_questions.py`). The page says what on the letter points to them and marks it, if the PDF
  has a text layer. When nobody is likely, it says so and offers every member.
- **A page is missing:** asked for your own letters of the last 60 days. *Leave it* means that nobody asks again.
- **Taking an answer back:** an answer is sent when its strip disappears, after ten seconds, with the next answer, or
  when you leave the page. Until then *Undo* costs nothing. This matters because handing a letter over also puts a copy
  into the other person's storage. If the browser crashes in that time, the question simply stays open.

The other kinds of questions still open their classic pages.

## New post

`/upload` takes files that are dropped anywhere on the page, chosen, or photographed on a phone.

- **Same upload queue as classic:** the page loads `upload.js` and `upload-bulk.js` unchanged. They find the elements
  named `globalUploadQueue…` and draw into them, so limits, the duplicate check and going on after an interruption are
  the same. Settings and texts come from `components/upload_config.html` and `components/upload_texts.html`, which both
  interfaces include. `next/add.js` only says in plain words how far the upload is.
- **Afterwards:** when one of the files turns out to be a stack, the page moves on to the stack page. It waits until
  every file is sent, because leaving earlier would stop the rest.
- **Scanner and mail:** DocuElevate cannot start a scanner, and the page says so. With a connected mailbox it shows the
  address that a scan or mail has to go to (`intake_addresses()` in `app/views/next_add.py`). Without one, the buttons
  lead to the setup.

Classic only: fetching a document from a web address, the upload diagnostics, and the first document of the guided
setup. Files that still have to be chosen again after an interruption are listed on this page, not on every page.

## Finding letters

`/files` is one search field, one button per person of your Tribes, and the letters below, newest first, 30 at a time.

- **What is found:** every typed word has to match the title, file name, sender, amount (`84,20`, `84.20 €`) or the name
  of a person. Letters that the full-text index finds are added; without an index the recognised text is searched in the
  database (`app/utils/letter_search.py`). You only find letters you may open. Doubles, replaced versions and scans that
  were split into letters are left out. Before PostgreSQL 16 only the full-text index knows the sender.
- **Person:** a person's letters are their own, those also delivered to them and those addressed to them, as on the start
  page.
- **Which letters:** *This week* and *Newly imported* (as on the start page), *To settle* (you are asked something about
  them) and *Shared* (they lie with several people) limit the list, `?show=new`, `added`, `open` or `shared`. Each button says how many there are, and one without letters is left out.
- **Who has it:** a letter that lies with several people shows the initial of each in their colour. Only people of your
  own Tribes appear. An open question stands below its letter and leads to the answer.
- **Classic list:** any other filter in the address (`status`, `tags`, dates, sorting …) opens the classic list, and so
  does the link at the end of the page. Working on several letters at once, saved searches and the trash are there.

## Questions about the archive

`/ask` (only with `FEATURE_DOCUMENT_CHAT`) has a template in each interface and one script, `static/js/ask-archive.js`.
The templates bring the markup in `<template>` elements marked with `data-…`; the script only fills in text.
`/ask?q=…` fills the field and never sends by itself, so that a link cannot cause AI costs.

## One letter

`/files/<id>` shows the paper and what was read from it. Whoever may edit the letter corrects title, sender, amount,
dates and folder in place. A correction is saved at once and can be undone.

- **Amount:** when the letter has exactly one open payment, a new amount changes that payment as well, so the letter and
  *What is coming up* agree. An empty amount goes back to what was read from the letter.
- **For whom:** only the owner can give a letter to another member of a shared Tribe. It then belongs to that person, who
  also gets a copy in their storage. This never widens who may read it: a private letter, or one from outside that Tribe,
  is only readable for the new owner afterwards. It is sent after the ten seconds for *Undo*, or when you leave the page.
- **Addressed to somebody else:** a letter from the owner's scan can be addressed to another member, on the stack page or
  by the source (*Integrations → edit source → Advanced options → Give letters to the member of my Tribe they are
  addressed to*, off by default). It then lies with that person, and *Copy for* names the owner. *Bring it back to me*
  (`POST /api/files/<id>/bring-back`) waits for *Undo*; afterwards the letter is not addressed to anybody on its own again.
- **Pass on:** the owner gives the letter to other members of their Tribes. It then also lies in that person's
  compartment and they can read it; the owner keeps it. Taking it back is one more tap. Nothing is copied. *Also file it
  in the storage of …* is a separate step that waits for *Undo*, because a delivered file cannot be taken back. Private
  letters and letters of protection level E cannot be passed on. A letter the whole Tribe can read stays readable for
  everyone after it was taken back; it only leaves the compartment. For people outside the Tribe the page links to the
  shared links of the classic page. Every step is in the audit log (`letter_passed_on`, `letter_taken_back`,
  `letter_filed_for_other`). `FEATURE_SHARING=false` switches passing on off.
- **Filed in:** the topic folder, if the owner or the Tribe has a list of them, and the copies in connected
  storages, each with the logo of its service and a green tick. The logos are in `frontend/templates/next/_brands.html`.
  After a correction the page offers to file the letter again, which waits for *Undo* in the same way.
- **Everything else** (tax, deadlines, projects, protection level, comments, text, processing steps, reading again, delete)
  is behind *All details and functions*, the classic page.

## Matters

`/matters` and `/matters/<id>` show letters that belong together (`app/views/next_matters.py`, `matter.js`). The guide for
the people who use it is [here](howto/Matters.md). In the classic interface both addresses lead to the list of letters.

- **Who sees what:** `visible_matters()` decides. A matter with one hidden letter looks like one that does not exist.
  Others only read, and they do not learn when a payment left the bank account.
- **Next step:** computed on every view, the earliest open fact of the letters. Nothing is stored.
- **Ways back:** name and state are saved at once and can be undone. Moving letters and merging are held in the browser
  until **Undo** is gone, because a merge cannot be taken apart again.
- **Choosing a letter:** `next/_letter_picker.html` and `letter-picker.js`, also on the page of a letter.

## Tribe

`/account/tribes` shows one compartment per member of a shared Tribe. The tag in it says where that person's post goes.

| | Tribe admin | Other members |
|---|---|---|
| Names and colours of everyone | yes | yes |
| Storage names | of everyone | only their own |
| Change a colour | of everyone | only their own |
| Change a name or a storage | only their own | only their own |
| Free compartment, open invitations | yes | no |

A storage needs the person's own sign-in there, so nobody can change it for somebody else. Roles, app access, removing a
member and the AI settings are on the classic page *Roles, app access and more* (`/tribe/<id>`). Somebody in several
Tribes chooses one above the panel. Old invitation links (`/account/tribes#invite=…`) go to the classic page.

## iPhone app

The app shows the start page, the questions and the Tribe compartments in the same look and follows the same switch. See
[Mobile App](MobileApp.md#new-interface), also for its own ways back.

## Settings, how post comes in, where it goes

`/account`, `/account/post-in` and `/account/post-out` say on every line what applies right now. Reading and changing are
separate: *Change* opens the existing page for that one thing. In the classic interface `/account` opens the profile, the
other two open `/integrations`.

- **Data:** `app/utils/post_routes.py` collects sources, destinations and stopped storages; `app/views/next_settings.py`
  turns them into the pages. A time that was never stored is shown as "nothing has arrived here yet", never guessed. For
  SFTP access, scan apps and phones only the last contact is known, and the page says exactly that.
- **Stopped storage:** the yellow strip names the storage, the reason and the person who can fix it. You see your own
  storages; Tribe admins also see those of their members. Raw error messages and credentials never reach the page.
- **Letters that were not filed:** the line opens the existing list, where a delivery can be tried again.

## Tax and what is coming up

`/upcoming` shows what is overdue or due within seven days in blocks of ten. Later dates stay folded and are no part of a
block, because nothing has to be done about them yet.

`/upcoming?view=calendar` shows the same open tasks as a month, in whole weeks from Monday. `month=2027-01` and
`day=2027-01-15` choose what is shown. A click on a day lists its tasks below the month with the same buttons as in the
list (`next/_due.html`). On phones a day shows only how many tasks it has. Overdue tasks from before these weeks and tasks
without a date have no place there, so the page counts them and links to the list. The classic interface has only the list.

`OwnDate` rows (`app/services/own_dates.py`) are dates without a letter: what a person adds, the last
day to cancel or withdraw from a contract entered by hand, and the day of a tax return. The list, the calendar, the
subscribed calendar and `due_now()` read them next to the facts. `ref` names where a date comes from and is unique per
person, so computing it again changes the row instead of adding one. The how-to is [here](howto/LivingOnYourOwn.md).

`app/views/living.py` has the pages for single letters: `/files/{id}/price`, `/files/{id}/statement`, `/purchases` and `/papers`.
They only read what is there; the items of a statement are kept in the metadata of its letter. The letter page links them
through `_helps()` in `app/views/next_letter.py`. Every detail the AI reads passes `app/utils/letter_details.py`, which
drops what does not stand in the letter.

The start page shows at most one tip (`app/services/tips.py`), never next to open tasks. A new tip is one entry in `TIPS`
with a condition; keep it to things that help right now.

`/tax/<year>` and `/upcoming` show the numbers of the classic pages, because `app/views/next_tax.py` calls the same
functions. Both belong to the feature `tax_and_deadlines` and are in the account dialog.

- **Ways back:** a confirmed receipt may go to the bookkeeping by mail at once, so an answer is held in the browser until
  **Undo** is gone. `ui.later()` in `app.js` does that for these pages and for the question page. The answer is sent when
  the strip disappears, with the next answer, or when the page is left.
- **What is due now:** `due_now()` in `app/utils/upcoming.py` counts overdue tasks and those of the next 7 days. The card
  on the start page, the iPhone app and the first two lists of the page use it, so they never differ.
- **One task, several letters:** `app/services/same_tasks.py` decides at read time which facts are the same task: same
  kind, day and amount, a common sender or payee, and no different payment reference or contract. Nothing is stored, so
  a corrected date or amount separates them again.
- **Tax:** letters you may only read are listed, but not asked about. *All are right* asks before it changes anything.
- **Learning:** `app/utils/tax_learning.py` changes open suggestions when the last answers (at least two, at most five) for
  one sender and kind of letter agree; `first_category` keeps what the model said first. A "no" only counts for letters
  suggested for the same group. `app/utils/tax_review.py` starts the AI look after every ten answers. The page takes over
  new suggestions after every answer, but never changes the question on the screen.
- **People and properties:** `app/utils/tax_places.py` compares the recipient and the addresses a letter is about with the
  user's own entries, without AI. Somebody without an account is `taxperson:<id>` in `tax_items.person_owner_id`, an
  association `property:<id>`. Only open suggestions are sorted again; a confirmed wage statement or tax assessment only
  moves to another person. The learning rules count each property on its own.
- **Handover:** makes the folder on this server and offers the download. A link for the tax adviser is a second, separate
  step, and DocuElevate does not send it.
- **Still classic:** payments, receipts month by month, the binder sheet, contracts, the DATEV export and the view by
  purpose.

## What did not work

`/attention/failed` and `/attention/delivery` show the same list: letters that could not be read, then letters that could
not be filed, grouped by reason. `app/views/next_failed.py` maps every cause of `app/utils/attention.py` to one main
action, and a test fails when a new cause has none.

- **Trying again** starts at once and uses the endpoints of the classic pages, always at the current AI level.
- **Leaving it** waits until **Undo** is gone. An unread letter goes to the trash, from where it can be restored; an
  unfiled one stays in DocuElevate and only leaves this list.
  Several unfiled letters of one group can be left with one tap. A storage that was deleted or is no longer used
  offers only this.
- Raw error messages stay on the classic page (`?ui=classic`).

## Without an account, and the first setup

Sign-in, sign-up, forgotten password, invitation, answer link, app sign-in link and shared link extend
`next/_visitor.html`. It has no menu, sends no error reports and stores nothing in the browser. The emergency folder, the
consent page for assistants and the page after a payment use it as well.

- **Which interface a visitor sees:** nobody has chosen for them, so the page follows the account the link belongs to:
  the invited person, the one who answers, the one who shared. `follow_account()` in `app/views/base.py` reads that
  choice, only for links that work, so a closed link looks the same for everyone. The choice of a signed-in person
  counts first. Sign-in and sign-up follow the instance: with `optional` they stay classic.
- **Without JavaScript:** a page works without scripts wherever the classic one does. Only a page that sets
  `needs_script` (after its `extends`) loads `visitor.js` and the watchdog.
- **First setup:** `next/first_steps.html` asks one thing at a time and keeps the step numbers of the classic wizard, so
  changing the interface halfway loses nothing. Going on without connecting anything is recorded as left out. Members
  who were invited see `onboarding_member.html`, a server at home `onboarding_home.html`.
- **Tour:** `next/_tour.html` and `tour.js` point at the parts of the header marked with `data-tour`. `app/utils/tour.py`
  decides whether it opens by itself (invited people, until they close it once); `/?tour=1` always opens it.
