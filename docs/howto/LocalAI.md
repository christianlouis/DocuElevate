# Use DocuElevate with Your Own AI

You can run DocuElevate so that no letter leaves your home network: text recognition, metadata, similar documents and
search by meaning all work with programs on your own machines. This page says which local model to take, on which
hardware, and what does not work well.

## The short answer

- **With a graphics card that has 12 GB of memory or more: `gemma4:12b`.** In our test it filled 97 % of the fields correctly,
  made up no date and took about 6 seconds per letter.
- **With 8 GB: `gemma4:e4b`.** Twice as fast and nearly as good, but it recognises fewer letters that matter for taxes.
- **Without a graphics card, for example on a NAS: better no local AI.** The small models need 2 to 6 minutes per letter there and
  get more wrong. DocuElevate still reads the text, splits at separator sheets and delivers without AI.
- **For splitting stacks: use [separator sheets](MissingPagesAndRescans.md).** No local model we tried is reliable enough.

The machine with the model must be on whenever DocuElevate is to read letters.

## Set it up

1. Install [Ollama](https://ollama.com/download) on the machine that has the most memory or a graphics card. It does not
   have to be the machine that runs DocuElevate.
2. Load a model there, for example `ollama pull gemma4:12b`.
3. Let Ollama accept connections from your home network: start it with `OLLAMA_HOST=0.0.0.0`. Do not open port 11434 to
   the internet, because Ollama has no password.
4. In the first-run steps of DocuElevate choose **Local (Ollama)** and enter the address, for example
   `http://192.168.1.20:11434`. DocuElevate asks Ollama for its models before it saves anything. Later you find the same
   values under **Admin → Settings**.

The same as environment variables:

```bash
AI_PROVIDER=ollama
OLLAMA_BASE_URL=http://192.168.1.20:11434
AI_MODEL=gemma4:12b
SPLIT_AI_MODEL=qwen3.5:9b        # optional: a larger model only for splitting scanned stacks
```

**Similar documents and search by meaning** need a second, small model.

- *One-container image:* it is built in (`EMBEDDING_PROVIDER=local`), and the first-run steps switch it on for you.
- *Compose stack:* let Ollama do it. Run `ollama pull nomic-embed-text` and set `OPENAI_BASE_URL=http://<ollama>:11434/v1`,
  `OPENAI_API_KEY=ollama` and `EMBEDDING_MODEL=nomic-embed-text`. Without this DocuElevate leaves the feature out. It
  never sends text to OpenAI while `AI_PROVIDER=ollama` is set, even if an old OpenAI key is still stored.

## What we measured

Measured on 22 and 23 December 2026 with Ollama 0.40.22 on a Windows PC with an NVIDIA RTX 4060 Ti (16 GB), with other
programs open. The test set has 46 invented letters in German and English and 10 invented stacks. With so few letters a
difference of two or three points says little.

| Model | Fields right | Letter completely right | Made-up dates | Tax letters found (of 14) | Seconds per letter | Stacks split exactly (of 10) |
|---|---|---|---|---|---|---|
| **`gemma4:12b`** | 97 % | 54 % | 0 | 13 | 6.4 | 2 |
| `gemma4:e4b` | 96 % | 48 % | 0 | 6 | 3.2 | 1 |
| `qwen3.5:4b` | 91 % | 41 % | 5 | 9 | 7.4 | 1 |
| `qwen3.5:9b` | 89 % | 35 % | 1 | 8 | 11.9 | 3 |
| `gpt-oss:20b` | 87 % | 39 % | 0 | 6 | 13.0 | 2 |
| `granite4.2:3b` | 75 % | 22 % | 0 | 2 | 3.3 | 0 |

- **Graphics memory:** `gemma4:12b` took about 8 GB and `gemma4:e4b` about 5 GB. `gpt-oss:20b` filled the 16 GB card almost
  completely, and one letter was given up after 15 minutes.
- **On a NAS without a graphics card** (QNAP TS-873A, Ryzen V1500B) the median was 2 to 6 minutes per letter, tested with
  `granite4.2:3b`, `qwen3.5:2b` and `qwen3.5:4b` on 6 letters.
- **Tax and deadlines:** even the best model called an electricity bill a tax-relevant household service. Check what it finds.

[Extraction evaluation](../ExtractionEvaluation.md) describes how we compare.

## Text recognition without a cloud

DocuElevate reads text with Tesseract on your machine, with or without AI. We compared it with other free engines on 18
invented pages: clean, badly scanned and photographed with a phone. The numbers are wrong characters in percent.

| Engine | Clean | Poor scan | Phone photo | Seconds per page | In DocuElevate |
|---|---|---|---|---|---|
| **Tesseract 5** | 1.0 | 1.1 | **79** | 0.9 (CPU) | yes, the default |
| EasyOCR | 1.7 | 8.4 | 27 | 8 (CPU) | yes, extra installation of 1.3 GB |
| **RapidOCR** (PP-OCRv5), as built into DocuElevate | 0.7 | 0.9 | 1.1 | 1.2 (CPU) | yes, for photos |
| RapidOCR 3.10 (PP-OCRv5), original package | 0.7 | 1.1 | 6.8 | 1.8 (CPU) | no |
| PaddleOCR 3.8 (PP-OCRv6) | 0.9 | 1.5 | 6.0 | 28 to 38 (CPU) | no |
| `glm-ocr` through Ollama | 0.5 | 0.5 | 0.5 | 3.8 (graphics card) | no |
| `gemma4:e4b` through Ollama | 0.8 | 0.9 | 0.8 | 3.1 (graphics card) | no |
| `qwen3.5:4b` through Ollama | 0.6 | 0.6 | 0.2 | 9.1 (graphics card) | no |
| `qwen3-vl:8b` through Ollama | 17 | 13 | 17 | 65 (graphics card) | no |

`qwen3-vl:8b` read 15 of the 18 pages well and failed on 3, two of them with an empty answer.
CPU numbers come from 4 cores without a graphics card. All CPU engines are under the Apache 2.0 licence.

**Tesseract is right for scans and wrong for plain phone photos.** The one-container image therefore reads photos a second time
with RapidOCR and keeps the better text. Other installations can
[switch this on](../ConfigurationGuide.md#rapidocr-self-hosted). A scanning app, such as the DocuElevate app or the one of
your phone, still gives the best pictures: it straightens the page and evens out the light.

## Good to know

- **Long documents.** DocuElevate tells Ollama how much room each request needs. Ollama's own default is small, and it
  silently drops the beginning of a longer text. You do not have to change anything in Ollama.
- **"Thinking" models.** DocuElevate switches the thinking off, because some small models otherwise think until the
  answer limit is reached and never answer.
- **Models without pictures.** Describing photos needs a model that can see. With a text-only model DocuElevate skips
  that step and says so on the document's processing page.
- **Slow machines.** One request may take up to 10 minutes. Documents wait in the queue meanwhile; nothing is lost.
- **Splitting scanned stacks.** The best local model split 3 of 10 stacks exactly, the others 0 to 2. An answer that
  contradicts itself is refused, and the stack waits for you. [Separator sheets](MissingPagesAndRescans.md) need no AI at all.
