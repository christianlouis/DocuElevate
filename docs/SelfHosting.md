# Run DocuElevate yourself

This page answers the questions a self-hoster asks first. Everything on it was tried in December 2026.

## What it is

DocuElevate reads your post: it takes in scans, photos and mail attachments, splits stacks into single letters, reads
them, gives each one a name and hands it to the right person's storage. It is **not an archive**. It files into the one
you already have, for example Paperless-ngx, Nextcloud, a NAS or a cloud drive.

## Quick start

You need Docker on a NAS, a Raspberry Pi 4 or 5 (64-bit) or any small server. One container, one volume:

```bash
docker run -d --name docuelevate \
  -p 8000:8000 \
  -v docuelevate:/data \
  --restart unless-stopped \
  -e EXTERNAL_HOSTNAME=192.168.1.20:8000 \
  ghcr.io/christianlouis/docuelevate:lite
```

Replace `192.168.1.20:8000` with the address you will type into the browser. DocuElevate refuses any other host name.

1. **Open** the address and sign in as `admin`. This prints the first password:

   ```bash
   docker exec docuelevate cat /data/secrets/admin_password
   ```

2. **Create your account.** The first-run setup asks for your name, the AI (or none) and a scanner or folder.
3. **Connect a destination** under *Sources and destinations*. The [recipes below](#connect-what-you-already-have) show
   how.
4. **Scan or upload a letter** and look for it in your destination.

To update, get the new image and replace the container. The volume keeps your data:

```bash
docker pull ghcr.io/christianlouis/docuelevate:lite
docker rm -f docuelevate
```

Then run the `docker run` command from above again. Back up the whole volume, including `/data/secrets`: without it
nobody can decrypt the stored passwords of your destinations.

## Lite or full?

| | Lite | Full |
|---|---|---|
| Containers | one | about 15 (`docker-compose.yaml`) |
| Good for | a household, up to about 10,000 documents | many people, larger archives |
| Database | SQLite | PostgreSQL |
| Memory | about 0.8 GB after start, about 2 GB at work | considerably more, there are several workers and servers |
| Full-text search | words in name, title and text | Meilisearch with ranking and typo tolerance |
| Similar documents, questions about your documents | off | Qdrant |
| Office files | off, PDFs and pictures only | converted by Gotenberg |

Start with lite. Move when you miss one of the last three rows or when several people work with it all day; the documents
come along ([how to move](SingleContainer.md#moving-from-lite-to-the-full-setup)). Details:
[one-container install](SingleContainer.md), [Docker Compose](DeploymentGuide.md), [Kubernetes](KubernetesDeployment.md).

## Connect what you already have

DocuElevate does not contact addresses in your own network until you list them. That keeps other people with an account
from probing your network. Give the container the names or addresses of your servers, separated by commas. As these are
start options, remove the container (`docker rm -f docuelevate`) and start it again with one more line:

```bash
docker run -d --name docuelevate \
  -p 8000:8000 \
  -v docuelevate:/data \
  --restart unless-stopped \
  -e EXTERNAL_HOSTNAME=192.168.1.20:8000 \
  -e INTEGRATION_ALLOWED_PRIVATE_HOSTS=192.168.1.30,cloud.home.lan \
  ghcr.io/christianlouis/docuelevate:lite
```

Then open *Sources and destinations*, look under *Available services* and press *Set up* at the one you use.

### Paperless-ngx

Paperless stays the archive; DocuElevate splits, reads and names the post before it arrives there. Follow
[DocuElevate in front of Paperless-ngx](howto/PaperlessCompanion.md).

### Nextcloud

1. In Nextcloud open *Settings → Security* and create an app password.
2. In DocuElevate choose *Nextcloud* and enter:
    - URL: `https://cloud.home.lan/remote.php/dav/files/<your user name>/`
    - Folder: for example `/Post`. It is created with the first document.
    - User name and the app password
3. Press *Test Connection*, then *Save*.

### A NAS share

DocuElevate delivers to a NAS over SFTP. Synology and QNAP have it built in; switch it on in the control panel and use an
account that may write only to the folder for your post.

1. Choose *SFTP* and enter the address, port, user name, password and folder. The folder path is the one an SFTP client
   shows, which can differ from the path on the NAS itself.
2. Press *Test Connection*. The first time DocuElevate shows the fingerprint of the server, before it sends your password.
   Compare it with the one your NAS shows (often in the SSH or terminal settings of the control panel). On the NAS itself
   this prints it: `ssh-keygen -lf /etc/ssh/ssh_host_ed25519_key.pub`. There can be several, for different key types.
3. Press *This is my server, trust it*. DocuElevate remembers the key with this destination and tests again.
4. Press *Save*.

If the server later shows another key, DocuElevate sends nothing and your documents wait. After you set up the NAS again,
edit the destination, test it and confirm the new fingerprint.

To take scans *from* a folder, mount it into the container and watch it: see
[watched folders](howto/WatchedFolderSetup.md).

### S3 storage

This works with Amazon S3 and with S3-compatible servers in your network.

1. Create the bucket and an access key that may write to it. DocuElevate does not create buckets.
2. Choose *S3* and enter the bucket, region, access key and secret key. For your own server also enter its address as
   endpoint, for example `http://192.168.1.30:9000`.
3. Press *Test Connection*, then *Save*.

## AI: none, at home or in the cloud

You choose during the first-run setup and can change it later under *Admin → Settings*.

| | No AI | A model at home | Your own cloud key |
|---|---|---|---|
| Text recognition (OCR) | yes | yes | yes |
| Splitting at [separator sheets](UserGuide.md) | yes | yes | yes |
| Splitting stacks without sheets | rules only; unclear stacks stay whole | rules plus the model | rules plus the model |
| Name, sender, date, type, tags | no, the file keeps the name it came with | yes | yes, the most reliable |
| Delivery to your destinations | yes | yes | yes |
| Document text leaves your network | never for AI | never for AI | yes, to the provider you chose |

- Automatic splitting of new scans is off at first. Switch it on with `SPLIT_ON_INGEST_ENABLED=true`.
- **At home** means a model server you run, such as Ollama. [Use DocuElevate with your own AI](howto/LocalAI.md) says
  which model fits your hardware; without a graphics card it is too slow.
- **Cloud keys** work with OpenAI, Azure, Anthropic, Google Gemini, OpenRouter and others. You pay the provider directly.
- Every person can switch AI off for their own documents.

## Privacy: what leaves your machine

DocuElevate sends no usage statistics, does not look for updates and loads no scripts, fonts or icons from other servers.
Without AI and without a cloud destination a running installation contacts nobody.

Everything it can contact, and when:

| When | Contacted | What is sent |
|---|---|---|
| You chose a cloud AI | that provider only | recognised text of the document; also for similarity search, unless `EMBEDDING_PROVIDER=local` |
| You switched on picture descriptions (`IMAGE_DESCRIPTION_ENABLED`, off) | that AI provider | small page images of documents without readable text |
| You chose a cloud service for OCR (the default is Tesseract, on your machine) | Azure, Mistral, Google or AWS | the pages |
| You installed and chose EasyOCR, first use | EasyOCR's download server | nothing, it downloads its models once |
| You added a source or destination | that server | sign-in data and the documents for it |
| Sign-in with Google, Microsoft, Apple, Dropbox or your own identity provider is set up | that provider | the sign-in |
| First phone photo (one-container image, or `OCR_PHOTO_FALLBACK=true`) | `huggingface.co` | nothing, it downloads two models once (13 MB) |
| `EMBEDDING_PROVIDER=local`, first use | `huggingface.co` | nothing, it downloads the model once |
| Somebody uses the iPhone app with notifications | `exp.host` (Expo), then Apple | device token, title and text of the notification |
| The Google Drive settings page is open | `apis.google.com` | your browser loads Google's file picker |
| Timestamps for PDF/A are on (`PDFA_TIMESTAMP_ENABLED`, off) | `freetsa.org` or the service you set | a checksum, not the document |
| Time stamps for new originals are on (`ARRIVAL_STAMP_ENABLED`, off) | `timestamp.sectigo.com` or the service you set, and the trusted lists of the EU | a checksum, not the document |
| Webhooks, mail server, Uptime Kuma or audit forwarding are set up | the address you entered | the event or mail |
| `SENTRY_DSN` or the Zammad help desk is set (both empty) | that service | error reports, or the messages people write |
| `HOME_MODE=false` (lite has it on) | `gravatar.com` | the browser asks for a profile picture by a checksum of the mail address |

The list comes from a search for every outside address in the code and the pages, and from a run of the lite image with all
name lookups recorded. More on data protection: [Privacy & GDPR](PrivacyCompliance.md).

## Which tool fits?

As of December 2026. The three overlap, and DocuElevate works well in front of an archive.

| | Best at | Splits stacks | AI | Licence |
|---|---|---|---|---|
| [Paperless-ngx](https://docs.paperless-ngx.com/) 3.6 | the archive itself: search, tags, custom fields, permissions, workflows, long-term storage as PDF/A | at barcode sheets, or by hand | optional, Ollama or OpenAI-compatible, plus its own learning rules without AI | GPL-3.0 |
| [Papra](https://docs.papra.app/) | a small, simple place to keep and find documents, with sharing and tagging rules | not described in its documentation | optional tagging, also with Ollama | AGPL-3.0 |
| DocuElevate | the way into the archive: stacks, missing pages, rescans, names and delivery per person | at sheets, by rules and with AI | optional, at home or in the cloud | Apache-2.0 |

- You scan single letters for yourself and want one place to keep them: use **Paperless-ngx**, alone.
- You want something light to store and share PDFs: look at **Papra**.
- You scan piles of post, for several people, or your documents have to end up in several places: use **DocuElevate**,
  with or without Paperless-ngx behind it.

## Licence

DocuElevate is under the [Apache License 2.0](https://github.com/christianlouis/DocuElevate/blob/main/LICENSE). You may use
it privately and at work, change it, pass it on and run it as a service for others, paid or unpaid. Keep the licence and
copyright notices and say what you changed. There is no warranty. The parts it uses have their own licences, see
[Licensing](LicensingCompliance.md).

## Help and contributing

- Something does not work: [Troubleshooting](Troubleshooting.md), then an
  [issue](https://github.com/christianlouis/DocuElevate/issues). `docker logs docuelevate` usually shows the reason. Remove
  names and addresses before you post it.
- Questions and ideas: [discussions](https://github.com/christianlouis/DocuElevate/discussions).
- Found a security problem: please report it as described in
  [SECURITY.md](https://github.com/christianlouis/DocuElevate/blob/main/SECURITY.md), not in a public issue.
- Want to help: [CONTRIBUTING.md](https://github.com/christianlouis/DocuElevate/blob/main/CONTRIBUTING.md).
