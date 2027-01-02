# One-container install (lite)

DocuElevate lite is the whole application in **one container with one volume**. It is meant for a household on a NAS, a Raspberry Pi or a small Proxmox VM. Nothing else needs to run next to it.

```bash
docker run -d --name docuelevate \
  -p 8000:8000 \
  -v docuelevate:/data \
  --restart unless-stopped \
  ghcr.io/christianlouis/docuelevate:lite
```

Open `http://<host>:8000`. You land on the sign-in page, which also shows how to find the first password. Sign in as `admin` and read the password with:

```bash
docker exec docuelevate cat /data/secrets/admin_password
```

A short setup follows, in four steps:

1. **Your account.** You enter your name, email address and password. This account replaces the bootstrap `admin` login, which stops working at once. Documents, sources and settings the bootstrap admin already has move to your account. The step waits while documents are being processed.
2. **AI.** Your own key (OpenAI or Anthropic), a model on your own [Ollama](#local-ai), or no AI. DocuElevate checks the key or the address before it saves it. Other providers are under **Admin → Settings → AI**.
3. **Scanner or folder.** Connect a scanner, watch a folder, or skip the step. To watch a folder of the host, mount it into the container (`-v /share/scans:/scans`) and enter `/scans`.
4. **First document.** Upload a letter and see the result. Here you can also connect a storage of your own first, such as Dropbox, Nextcloud or a NAS, where DocuElevate files a copy of every document. You can do that later as well.

If you started with an older version and still sign in as `admin`, you get the same steps at the next sign-in. Create your account there and not under **Admin → Users**: only the setup moves the documents of `admin`.

## What is inside, and what is not

| Part | Full setup (`docker-compose.yaml`) | Lite |
|---|---|---|
| Web/API | own container | in the container |
| Workers and scheduler | six containers | one Celery worker for all queues, scheduler embedded |
| Queue, locks, cache | Redis container | Redis inside the container, bound to `127.0.0.1`, never published |
| Database | PostgreSQL | SQLite in `/data/db` (WAL mode, automatic backups in `/data/workdir/backups`) |
| OCR | Tesseract | Tesseract, and phone photos a second time with [RapidOCR](ConfigurationGuide.md#rapidocr-self-hosted) |
| AI | any provider | any provider; no language model is bundled, see [Local AI](#local-ai) |
| Full-text search | Meilisearch | Built-in: **Documents** finds words in the name, the title and the recognised text. No ranking, typo tolerance or `/search` page. |
| Similar documents, knowledge search | Qdrant | **off**. Exact duplicates are still available. |
| Office files (DOCX, XLSX, ...) | Gotenberg | **off**. The upload picker offers PDFs and images. |

Each part that is off can be switched back on by pointing lite at an external service, for example `-e GOTENBERG_URL=http://gotenberg:3000`, `-e ENABLE_SEARCH=true -e MEILISEARCH_URL=...` or `-e VECTOR_INDEX_ENABLED=true -e VECTOR_INDEX_URL=...`.

On start the container prints which features are on and off.

### Using lite without external services

- With `ENABLE_SEARCH=false`, **Advanced search** is hidden. Bookmarks to `/search` open the document list
  with the same search term. The document list then looks for every word in name, title and recognised text
  directly in the database.
- With `VECTOR_INDEX_ENABLED=false`, the similarity dashboard, similar documents, near-duplicate finder
  are hidden. The page **Ask your archive** requires `FEATURE_DOCUMENT_CHAT=true` and at least one of the two indexes.
- With an empty `GOTENBERG_URL`, open **Upload** and choose a PDF or a JPEG, PNG, TIFF, GIF, BMP or WebP image.
  The worker converts images to PDF locally with Pillow before OCR. Each page of a multipage TIFF
  becomes a separate page in the same PDF.
- Office, OpenDocument, text, HTML, Markdown, SVG, HEIC and HEIF files require Gotenberg. Without it,
  the upload API returns **415 Unsupported Media Type** before storing or queuing the file.
  Export the file as a PDF or a supported image and upload it again. Setting `GOTENBERG_URL` routes
  image conversion through Gotenberg as well.

### Why Redis is still inside

The code uses Redis for more than the task queue: locks, rate limits, the upload dispatcher, the settings cache and health markers. A Redis server is a few megabytes and needs no code change, so lite runs one internally instead of replacing it. Like in the full setup it keeps nothing on disk; uploads that were waiting survive a restart through the database outbox.

## The `/data` volume

| Path | Content |
|---|---|
| `/data/db/` | SQLite database |
| `/data/workdir/` | documents, previews, database backups (`backups/`) |
| `/data/secrets/` | `session_secret` (also the key for stored credentials) and the bootstrap `admin_password` |

**Back up all of `/data`.** If you lose `/data/secrets/session_secret`, stored integration credentials (Dropbox, IMAP, ...) cannot be decrypted any more. You can set `SESSION_SECRET` and `ADMIN_PASSWORD` yourself; then nothing is generated.

## Container settings

All normal settings from the [Configuration Guide](ConfigurationGuide.md) work as environment variables. These apply to lite only:

| Variable | Default | Meaning |
|---|---|---|
| `PUID` / `PGID` | `1000` / `1000` | User and group the processes run as, and owner of `/data`. On Synology often `1026` / `100`. |
| `LITE_WORKER_CONCURRENCY` | `2` | Documents processed at the same time. Use `1` on devices with 2 GB RAM. |
| `DOCUELEVATE_DATA_DIR` | `/data` | Where everything is stored. |
| `HOME_MODE` | `true` | Visitors go straight to the sign-in page. There are no plans and no plan limits, and prices, imprint, support page, terms, privacy policy and cookie notice of the hosted service are not shown (with open registration on, terms and privacy policy stay, because people must accept them). |
| `EXTERNAL_HOSTNAME` | `localhost:8000` | Host name and port users open; used for links in mails and the mobile app. Set it to the address in your browser, for example `192.168.1.20:8000`: any other host name is refused with `Invalid host header`. |

The container can also run with `--user 1000:1000`; then `/data` must already belong to that user.

## Hardware and CPU architectures

Images are published for **linux/amd64** and **linux/arm64** (one tag, Docker picks the right one).

| Platform | Works | Notes |
|---|---|---|
| Synology Plus / x86 models (Container Manager) | yes | Use **Container Manager → Project** with [`examples/lite/docker-compose.yaml`](https://github.com/christianlouis/DocuElevate/blob/main/examples/lite/docker-compose.yaml). Container Manager is not offered on most ARM "j"/value models. |
| QNAP x86 (Container Station) | yes | |
| QNAP / other ARM NAS with a 64-bit ARMv8 CPU | yes | needs a 64-bit OS and Docker |
| Raspberry Pi 4 / 5 | yes | **64-bit Raspberry Pi OS**, 4 GB RAM or more, SSD or USB disk instead of an SD card |
| Raspberry Pi 3 / Zero 2 W | not recommended | 1 GB RAM / 512 MB is too little |
| 32-bit ARM (armv7: Pi OS 32-bit, older NAS) | **no** | Several Python dependencies have no 32-bit ARM builds. |
| Proxmox | yes | Docker in a VM or in an unprivileged LXC container with `nesting=1` |
| Unraid, TrueNAS SCALE, CasaOS / ZimaOS | yes | with a [template](#templates-for-unraid-truenas-and-casaos) |
| Portainer | yes | plain Docker container with one volume |

The image has three content layers: system, Python packages and app. An update that only changes the app downloads the
last one, about 15 MB; updated Python packages or system packages add about 190 MB and 120 MB. PostgreSQL client tools
are not included, because lite stores its data in SQLite.

Measured on amd64 (December 2026): about 330 MB to download, about 1 GB on disk, about **0.8 GB RAM** after start with `LITE_WORKER_CONCURRENCY=2`.

Lite is designed for one household with up to about 10,000 documents. Beyond that, or for many users at once, use the full setup with PostgreSQL.

## Templates for Unraid, TrueNAS and CasaOS

DocuElevate is not in the app stores of these systems yet. You can use the templates from the repository. Each one runs
the lite image with one folder for all data.

In every template, set `EXTERNAL_HOSTNAME` to the address and port you type in your browser, for example
`192.168.1.20:8000`. Any other address is refused with `Invalid host header`. The first password is in
`secrets/admin_password` inside the data folder; sign in as `admin`.

| System | Template | How to install it | Data folder |
|---|---|---|---|
| Unraid | [`examples/unraid/docuelevate.xml`](https://github.com/christianlouis/DocuElevate/blob/main/examples/unraid/docuelevate.xml) | Save the file as `/boot/config/plugins/dockerMan/templates-user/my-docuelevate.xml`. Then open **Docker → Add Container** and choose it under **Template**. | `/mnt/user/appdata/docuelevate` |
| TrueNAS (24.10 or newer) | [`examples/truenas/docker-compose.yaml`](https://github.com/christianlouis/DocuElevate/blob/main/examples/truenas/docker-compose.yaml) | Create a dataset. Then open **Apps → Discover Apps**, the menu with the three dots, **Install via YAML**, paste the file and change the two marked lines. | your dataset |
| CasaOS, ZimaOS | [`examples/casaos/docker-compose.yml`](https://github.com/christianlouis/DocuElevate/blob/main/examples/casaos/docker-compose.yml) | Open **App Store → Custom Install → Import** and paste the file. | `/DATA/AppData/docuelevate` |

**Update.** Unraid: **Docker → Check for Updates**, then **Apply update**. TrueNAS: pull the image again and restart the
app. CasaOS: open the settings of the app and check for an update. The documents stay in the data folder; the database
is brought up to date at the start. Make a backup first.

**Backup.** Stop the app, copy the whole data folder, start it again. Documents, database and the key for stored
credentials belong together, see [the `/data` volume](#the-data-volume).

**What was tested (January 2027).** The settings of each template were started with Docker on Linux: first start,
sign-in, one processed document, a restart with the document still there. Nobody has tried the templates on a real
Unraid, TrueNAS or CasaOS system yet, so menu names may differ. Please report what does not fit.

## Local AI

DocuElevate does not bundle a language model. It talks to one you already run. The one exception is the small
[local embedding model](#local-embeddings-on-the-cpu) for similarity and search. There are five common kinds of local AI:

| Kind | Examples | How to connect |
|---|---|---|
| Ollama | Ollama on a PC, Mac or NAS | `AI_PROVIDER=ollama`, `OLLAMA_BASE_URL=http://<host>:11434`, `AI_MODEL=<model>` |
| OpenAI-compatible model servers | llama.cpp server, LM Studio, vLLM, LocalAI, Jan | `AI_PROVIDER=openai`, `OPENAI_BASE_URL=http://<host>:<port>/v1`, `OPENAI_API_KEY=<anything or the server key>` |
| Gateways | LiteLLM proxy, a company AI gateway | `AI_PROVIDER=litellm` or `openai` with the gateway URL and key |
| Agent runtimes | Hermes Agent, Open WebUI | These are not model servers. Connect DocuElevate to the model server they use (usually Ollama, vLLM or llama.cpp). The agent can use DocuElevate through its [MCP server](MCP.md). |
| NPU / vendor AI | Raspberry Pi AI HAT, NAS vendor AI packages | Not suitable for document text today. |

[Use DocuElevate with your own AI](howto/LocalAI.md) says which model fits which hardware, with measurements.

The AI runs on the other machine, not in the DocuElevate container. A Raspberry Pi is fine for DocuElevate itself, but too slow to run a useful language model.

The [LiteLLM](https://docs.litellm.ai/) Python library is already part of DocuElevate (providers `anthropic`, `gemini`, `litellm`). The LiteLLM *proxy* is a separate server and is not included.

### Local embeddings on the CPU

Similar documents, near-duplicates and semantic search need *embeddings*: a list of numbers per document.
By default they come from the embedding API (`EMBEDDING_MODEL`). With `EMBEDDING_PROVIDER=local` the lite image
computes them itself on the CPU, and no document text leaves the machine for this.

- Model: `multilingual-e5-small` (MIT licence, about 100 languages, 384 numbers per text), int8 ONNX file from a fixed
  revision. On first use the worker downloads about 135 MB from huggingface.co into
  `/data/workdir/models/embeddings` and checks each file against a pinned SHA-256. Without internet access, put the two
  files (`model_quantized.onnx`, `tokenizer.json`) into `<LOCAL_EMBEDDING_DIR>/multilingual-e5-small/761b726dd34f/`.
- `onnxruntime` is included in the lite image. For the full image install `requirements-local-ai.txt`.
- Switching the provider re-embeds every document in the background, in batches of `EMBEDDING_BACKFILL_BATCH_SIZE`
  every 5 minutes. Intake is not blocked, and the work resumes after a restart. Similarity only compares documents
  that were embedded by the same model, so results are incomplete until the backfill is through.
- The Qdrant vector index uses its own collection for local vectors (`<collection>__local_multilingual_e5_small`).
  After switching, start a reindex with `POST /api/knowledge/reindex?limit=100000` (each user for their documents) or the
  `reindex_document_vectors` task (operator). The old collection is kept.
- Near-duplicates use `LOCAL_NEAR_DUPLICATE_THRESHOLD` (default 0.95) instead of `NEAR_DUPLICATE_THRESHOLD`,
  because this model rates unrelated texts higher (about 0.82 to 0.86) than the API models do. Two scans of the
  same letter score about 0.96 to 0.98. Like every embedding model, it also rates last year's bill from the same
  sender as very similar (about 0.98), so near-duplicates stay suggestions, never automatic deletions.
- Local embeddings do not need an AI provider and are not affected by the per-account AI switch, because the text
  stays on the server.

Measured on amd64 (Intel Xeon 2.1 GHz, December 2026):

| | 1 thread | 4 threads |
|---|---|---|
| One document (first 512 tokens) | 0.14 s | 0.05 s |
| One search chunk (about 300 words) | 0.15 s | 0.03 s |
| Model load | 0.3 s | 0.4 s |

RAM: the worker needs about **0.45 GB** more once the model is loaded (0.2 GB model, 0.27 GB tokenizer) and about
0.1 GB more while it embeds. Plan for **2 to 2.5 GB in total** for lite with local embeddings and
`LITE_WORKER_CONCURRENCY=2`, and set a memory limit of 4 GB if the device has it.

Measured on a QNAP TS-873A (Ryzen V1500B, 8 threads, December 2026) with 9 short test PDFs and two documents at a time:
**2.06 GB RAM** after the run and about 1 % CPU when idle. OCR took 10 to 13 s per scanned page. The embedding step took
1 to 2 s per document, and 6 s for the first one because the model is loaded then.

arm64 was not measured yet. The quantised file needs no AVX-512 and runs on arm64; expect a Raspberry Pi 5 to be a
few times slower than the numbers above, which is still well under a second per document.
Set `LOCAL_EMBEDDING_THREADS` to leave cores free for OCR.

## Moving from lite to the full setup

Use matching releases and a **fresh** [Compose setup](DeploymentGuide.md#docker-compose-deployment).
Run these commands in one shell on the Docker host, from the directory containing the full `docker-compose.yaml`.
The example assumes the lite container is called `docuelevate` and uses the defaults above. Stop if any step fails.

### 1. Stop lite and back up the entire volume

Make sure you can sign in with a database admin account. The generated lite bootstrap login is separate.
Let active jobs finish. Keep the stopped container and its volume intact until you have verified the move.
The backup contains documents and secrets. Keep it private and outside the project directory.

```bash
docker stop -t 300 docuelevate
backup=$(mktemp -d "$HOME/docuelevate-lite.XXXXXX")
docker cp docuelevate:/data/. "$backup/"
```

### 2. Copy the workdir

Some database rows contain absolute document paths. In the shared `x-docuelevate-service` section of your full
`docker-compose.yaml`, change `working_dir`, `WORKDIR` and the destination of the `workdir-data` volume from
`/workdir` to `/data/workdir`. Keep these paths on future upgrades. This lets the API and all workers open old files.
Copy the contents of lite's `/data/workdir` into the empty full volume.

```bash
docker compose build api
docker compose run --rm --no-deps --entrypoint sh -v "$backup:/lite:ro" api -ec '
  test "$WORKDIR" = /data/workdir
  grep -q " $WORKDIR " /proc/mounts
  test -z "$(ls -A "$WORKDIR")"
  cp -a /lite/workdir/. "$WORKDIR/"
'
```

### 3. Preserve the encryption key

The full entrypoint sets `SESSION_SECRET` from the bootstrap volume. Put lite's `/data/secrets/session_secret`
there **before** starting PostgreSQL, or Compose will generate a new key. Leave `SESSION_SECRET` and `DATABASE_URL`
unset in the full `.env` so they do not override the bootstrap values.

```bash
docker compose run --rm --no-deps -v "$backup:/lite:ro" bootstrap sh -ec '
  test -s /lite/secrets/session_secret
  test ! -e /bootstrap/session_secret
  umask 077
  cat /lite/secrets/session_secret > /bootstrap/session_secret
'
```

If you supplied your own `SESSION_SECRET` on lite, skip this command and configure that exact value for all full
services instead. A different key makes stored credentials unreadable even when every row count matches.

### 4. Start PostgreSQL and copy the database

Keep the API and workers stopped. The command is `docuelevate db copy --from <sqlite-url> --to <postgresql-url>`.
The image runs it as `python -m app.cli`. Here `DOCUELEVATE_DB_COPY_TO` supplies `--to` from the entrypoint so the
password stays out of the command line. Use a temporary copy of `/data/db/docuelevate.db` and its write-ahead log
so SQLite can create any files it needs without changing the backup.

```bash
docker compose up -d --wait postgres
docker compose run --rm --no-deps -v "$backup:/lite:ro" api sh -ec '
  cp -a /lite/db /tmp/db
  export DOCUELEVATE_DB_COPY_TO="$DATABASE_URL"
  python -m app.cli db copy --from sqlite:////tmp/db/docuelevate.db
'
```

Append `--dry-run` to the Python command to check the source schema, foreign keys and current counts without writing.
The copy refuses a populated target. **`--force` replaces target rows.** Back up the target before using it.
The command upgrades the target schema with Alembic, copies the tables in batches and verifies every row count
before resetting PostgreSQL sequences. If any counts differ, it prints the comparison, rolls back the copy
and exits with an error. Resolve the problem before starting the full setup.

### 5. Start and verify the full setup

The copy includes users, settings and encrypted credentials. Reapply any settings you supplied through environment
variables. Meilisearch and Qdrant indexes are outside the database copy.

After a successful copy, run `docker compose up -d`. Sign in with an existing user, open an old document and test
a saved integration. If verification fails, stop the full setup with `docker compose down` before restarting lite.
Changes made on the full setup will stay there.

## Smoke test

`scripts/lite_smoke_test.py` signs in, uploads a PDF and waits until it is processed:

```bash
docker build --target lite -t docuelevate:lite .
docker run -d --name delite -p 8000:8000 -v delite:/data docuelevate:lite
python scripts/lite_smoke_test.py --password "$(docker exec delite cat /data/secrets/admin_password)"
```

Run it again after `docker restart delite` with `--expect-files 1` to check that documents, users and secrets survive
a restart. GitHub does both for every pull request that touches the app or the image
(`.github/workflows/lite-smoke.yml`).
