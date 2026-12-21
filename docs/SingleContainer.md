# One-container install (lite)

DocuElevate lite is the whole application in **one container with one volume**. It is meant for a household on a NAS, a Raspberry Pi or a small Proxmox VM. Nothing else needs to run next to it.

```bash
docker run -d --name docuelevate \
  -p 8000:8000 \
  -v docuelevate:/data \
  --restart unless-stopped \
  ghcr.io/christianlouis/docuelevate:lite
```

Open `http://<host>:8000`, sign in as `admin` and read the first password with:

```bash
docker exec docuelevate cat /data/secrets/admin_password
```

Then create your own admin account under **Admin → Users**. As soon as a database admin exists, the bootstrap `admin` login stops working.

## What is inside, and what is not

| Part | Full setup (`docker-compose.yaml`) | Lite |
|---|---|---|
| Web/API | own container | in the container |
| Workers and scheduler | six containers | one Celery worker for all queues, scheduler embedded |
| Queue, locks, cache | Redis container | Redis inside the container, bound to `127.0.0.1`, never published |
| Database | PostgreSQL | SQLite in `/data/db` (WAL mode, automatic backups in `/data/workdir/backups`) |
| OCR | Tesseract | Tesseract (same) |
| AI | any provider | any provider; none is bundled, see [Local AI](#local-ai) |
| Full-text search | Meilisearch | **off**. Search by filename in **Documents**. |
| Similar documents, knowledge search | Qdrant | **off**. Exact duplicates are still available. |
| Office files (DOCX, XLSX, ...) | Gotenberg | **off**. The upload picker offers PDFs and images. |

Each part that is off can be switched back on by pointing lite at an external service, for example `-e GOTENBERG_URL=http://gotenberg:3000`, `-e ENABLE_SEARCH=true -e MEILISEARCH_URL=...` or `-e VECTOR_INDEX_ENABLED=true -e VECTOR_INDEX_URL=...`.

On start the container prints which features are on and off.

### Using lite without external services

- With `ENABLE_SEARCH=false`, **Advanced search** is hidden. Bookmarks to `/search` open the document list
  with the same search term.
- With `VECTOR_INDEX_ENABLED=false`, the similarity dashboard, similar documents, near-duplicate finder
  and knowledge chat are hidden. Chat also requires `FEATURE_DOCUMENT_CHAT=true`.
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
| `EXTERNAL_HOSTNAME` | `localhost:8000` | Host name and port users open; used for links in mails and the mobile app. |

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
| Unraid, TrueNAS SCALE, Portainer | yes | plain Docker container with one volume |

Measured on amd64 (December 2026): image about 1.6 GB, about **0.8 GB RAM** after start with `LITE_WORKER_CONCURRENCY=2`.

Lite is designed for one household with up to about 10,000 documents. Beyond that, or for many users at once, use the full setup with PostgreSQL.

## Local AI

DocuElevate does not bundle an AI model. It talks to one you already run. There are five common kinds of local AI:

| Kind | Examples | How to connect |
|---|---|---|
| Ollama | Ollama on a PC, Mac or NAS | `AI_PROVIDER=ollama`, `OLLAMA_BASE_URL=http://<host>:11434`, `AI_MODEL=<model>` |
| OpenAI-compatible model servers | llama.cpp server, LM Studio, vLLM, LocalAI, Jan | `AI_PROVIDER=openai`, `OPENAI_BASE_URL=http://<host>:<port>/v1`, `OPENAI_API_KEY=<anything or the server key>` |
| Gateways | LiteLLM proxy, a company AI gateway | `AI_PROVIDER=litellm` or `openai` with the gateway URL and key |
| Agent runtimes | Hermes Agent, Open WebUI | These are not model servers. Connect DocuElevate to the model server they use (usually Ollama, vLLM or llama.cpp). The agent can use DocuElevate through its [MCP server](MCP.md). |
| NPU / vendor AI | Raspberry Pi AI HAT, NAS vendor AI packages | Not suitable for document text today. |

The AI runs on the other machine, not in the DocuElevate container. A Raspberry Pi is fine for DocuElevate itself, but too slow to run a useful language model.

The [LiteLLM](https://docs.litellm.ai/) Python library is already part of DocuElevate (providers `anthropic`, `gemini`, `litellm`). The LiteLLM *proxy* is a separate server and is not included.

## Moving from lite to the full setup

Lite and full use the same code and data model. To move, stop lite, copy `/data/workdir` and the secrets to the full setup and migrate the SQLite database to PostgreSQL (for example with `pgloader`). A built-in migration command is planned.

## Smoke test

`scripts/lite_smoke_test.py` signs in, uploads a PDF and waits until it is processed:

```bash
docker build --target lite -t docuelevate:lite .
docker run -d --name delite -p 8000:8000 -v delite:/data docuelevate:lite
python scripts/lite_smoke_test.py --password "$(docker exec delite cat /data/secrets/admin_password)"
```
