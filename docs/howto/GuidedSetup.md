# Guided setup: four questions, then you know what to do

DocuElevate asks where your documents are and how you want to file, and shows the steps that fit. You find it under
**Setup → Guided setup** (`/setup/guided`). New accounts get there right after the first sign-in. People who were
invited into a Tribe need it only when they also want to add post of their own, for example because they live at another
address: the button **Add my own post** on their welcome page leads here.

![The four questions and the result](../images/guided-setup.webp)

## The questions

1. **Where are your documents today?** On paper, in mails, in a cloud folder, as photos. Choose everything that fits.
2. **How should new mail come in?** The scanner sends a mail, the scanner saves to a folder, or only the phone.
3. **Are you self-employed?** Then private and business documents can be kept apart, and the AI suggests the purpose
   *business* for receipts you usually need for work: fuel, parking, hotel, office supplies, phone, software and so on.
   For that, the AI is told that you are self-employed and the name in your profile, so that it can tell an invoice you
   wrote from one you got. You confirm or reject each suggestion.
4. **How would you like to file?** *One folder per year* puts everything of a year together. *Year and permanent file*
   keeps contracts together and sorts the rest by year and topic. Only this one separates private from business. The
   preview uses your own newest documents where you have some.

## What you get

| Your answer | Next step |
|---|---|
| Scanner sends a mail | Set up the scanner |
| Scanner saves to a folder | Connect the scan folder |
| Only the phone, or photos | Get the app |
| Paper | Start with a small pile; separator sheets are optional |
| Mails | Connect a mailbox and forward invoices |
| Cloud folder | Read in old files; they stay where they are |

Open steps also wait on the start page until they are done or you hide them. You can change your answers at any time.

## Folders change only when you confirm

Below the steps you see each destination with its present and its new folder. **File this way** writes the ones you
ticked: `{Eingangsjahr}` for one folder per year, `{Standardablage}` for the recommended structure (see
[Folder templates](../FolderTemplates.md)). Templates you built yourself stay as they are, and so do destinations
without a folder path, such as Google Drive. Documents that are filed already do not move.

## Answer by voice, with your own assistant

DocuElevate does not listen itself. An assistant with a voice mode, such as Claude or ChatGPT, can hold the
conversation and write down the answers:

1. Connect it as described in [DocuElevate over MCP](../MCP.md) and tick **Read and fill in my context profile**.
2. Start the voice mode and read this to it, or paste it:

    ```text
    Help me set up DocuElevate. Call get_onboarding_questions and ask me the four questions one at a time, in my
    language and in your own words. Read out the options only if I hesitate. If I already have answers, tell me what
    is stored and ask what has changed. Do not guess: if something is unclear, ask again. At the end say my answers
    back in two sentences and wait for my yes. Then call save_onboarding_answers once and tell me the first open step.
    If confirm_folders_at is set, tell me that I still have to confirm the folders on that page myself.
    ```

The assistant stores the answers only. It cannot confirm the folders. What you say goes to the provider of your
assistant. Scripts can use `GET` and `PUT /api/onboarding/interview` with a token that has `profile:read` or
`profile:write`.
