# Collect everything about a house in a project

A project brings together everything about one long-running topic: a rented flat, a renovation, a homeowners'
association. A document can belong to several projects. It stays where it is filed and keeps its owner.

For letters about one thing that ends, such as an invoice and its reminders, there are [matters](Matters.md).

Open **Sources and destinations → Projects** (`/projects`).

## Let DocuElevate suggest projects

Once a week DocuElevate looks for addresses that several senders write about, for example your property manager, your
insurer and the electricity company. **Look for projects** starts the search right away. At most five suggestions are
open at a time.

- **Yes, create project** makes it one of your projects. Give it another name under **Edit** if you like.
- **No, not a project** removes the suggestion. The same address is not suggested again.

No AI is used, and no project is created without your yes. Your own address and the letterhead of a sender are left
out, but a wrong suggestion can still happen.

## Add a project yourself

Choose **Add a project** and give it a name. With a street and house number DocuElevate looks through your archive for
matching documents. Under **Edit** you can add more marks:

| Mark | Finds a document when |
|---|---|
| Address | The street and house number are what the letter is about, in any spelling (`Gartenweg 5`, `Musterstr. 3`, `Musterstraße 3`) |
| Name | The name appears in the text |
| Contract, customer or meter number | The number appears in the text, with or without spaces |
| Co-owner or other person, Sender | Only together with a second mark |

A project can also be a property: rented out, own use, or the building of an owners' association. Tax receipts are then
sorted by it, see [Get the tax year together](NewInterface.md#get-the-tax-year-together).

## Say which documents belong

**Documents** shows what was found and why. Answer with **Belongs** or **Does not belong**, or accept the whole list
with **All of them belong**. On a document's own page you can add it to a project by hand.

DocuElevate learns from your answers:

- It remembers the sender and the contract number of documents that belong.
- After three confirmed documents with the same address, name or number it assigns new ones by itself. One "Does not
  belong" stops that until more documents are confirmed.
- A sender alone never assigns a document.
- When a project has at least five documents, a new document without any of its marks can still be suggested because the
  most similar documents are in that project ("Similar to ..."). This uses the comparison data DocuElevate has anyway.
- If your administrator switched on `PROJECT_AI_ENABLED`, the AI is asked when similar documents give a hint but no
  clear answer. It sees the project's name, address and description, short descriptions of up to three documents per
  project, and that of the new document. Off by default, and only for new documents.

Similarity and AI only ever suggest. Your answer decides.

## Share a project through its own folder

Co-owners do not need an account. Give the project a folder they can open:

1. Create the folder in your cloud storage and share it there.
2. Under **Sources and destinations** add a destination for it and tick the project under **Only for certain projects**.

From then on every document that belongs to the project is copied there, also when a mark assigned it by itself. Your
normal filing does not change. To send what was in the project before, open **Documents** on the project and choose
**Check for documents not sent yet**: you see the number first, then send up to 100 at a time.

- Private documents and level E never go there. A [protection level limit and rules for kinds of
  documents](DestinationRules.md) work as for any destination.
- The folder gets documents only: no companion files, overviews or notes, because these mention other documents too.
- A copy stays when you take a document out of the project or archive the project. Delete it in the folder if needed.

## Good to know

- The properties in **Account → Context for assistants** are projects of the kinds "Rented property" and "Property for
  own use". Change them in either place. A property you remove there is archived, not deleted.
- A project belongs to you alone. Members of your Tribe do not see it, even if they see the documents.
- [Companion files](AgentCompanionFiles.md) name the project in the field `projekt`.
